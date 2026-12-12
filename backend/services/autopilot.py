"""Production autopilot (agent 28): videos keep coming without anyone pressing a button.

For every active topic area with the autopilot on, and for every language that
has channels there, a run does three things:

1. **Advance** what it started: write missing series scripts, queue renders,
   turn finished videos into posts for the channels of the area (approval
   center). With automatic publishing on (``AUTO_PUBLISH_ENABLED`` and the
   runtime switch) the posts are approved right away; otherwise they wait for the
   person's one-click approval. Nothing here publishes; the Publishing Strategy
   Agent still decides how many posts a channel gets per day and when.
2. **Measure the stock**: videos that are ready or in production, against what
   the channels will need for the next ``AUTOPILOT_BUFFER_DAYS`` days. The need
   comes from each channel's posts per day as decided by the Publishing Strategy
   Agent (a new channel starts with one a day). The amount is never fixed here.
3. **Start one new piece** if the stock is too small: the best fresh idea of the
   idea lab (trend, fit and reach). An idea of the format ``long`` or
   ``explainer`` becomes a series whose number of parts the AI decides, as long
   as no other autopilot series of the area and language is still running;
   everything else becomes a single video.

The autopilot only produces with real media: a text AI that is not the test
model, a real voice and the image AI. Otherwise it records why it waits and makes
nothing, so the channels never get silent text-only videos.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from core.config import Settings
from core.enums import (
    ContentProjectStatus,
    IdeaStatus,
    Language,
    ProductionStatus,
    VideoStatus,
)
from models.channels import Channel
from models.library import OwnProduction, ProductionSeries
from models.production import Variant
from models.projects import ContentProject
from models.publishing import StrategyVersion
from models.research import Idea
from services import ai, approval, flow_clips, image_ai, own_production, series, voice
from services.channel_setup import is_placeholder
from services.controls import effective_controls, get_operations

log = logging.getLogger(__name__)

#: Posts that count as stock for a channel (waiting for approval, approved, planned).
STOCK_STATES = (
    VideoStatus.QUALITY_APPROVED,
    VideoStatus.READY_TO_PUBLISH,
    VideoStatus.SCHEDULED,
)
PUBLISHED_STATES = series.PUBLISHED_STATES
IN_PROGRESS = (ProductionStatus.DRAFT, ProductionStatus.QUEUED, ProductionStatus.RENDERING)
SERIES_FORMATS = ("long", "explainer")
#: A new channel without a strategy yet starts carefully with one post a day.
DEFAULT_PER_DAY = 1


@dataclass
class AreaReport:
    project_id: int
    project: str
    language: str
    channels: int = 0
    per_day: int = 0
    target: int = 0
    stock: int = 0
    queued: int = 0
    prepared: int = 0
    approved: int = 0
    scripts: int = 0
    #: Videos waiting for the operator's Google Flow clips (AUTOPILOT_CLIP_WAIT_HOURS).
    clips_wanted: int = 0
    started: str | None = None
    waiting: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return dict(self.__dict__)


@dataclass
class RunReport:
    areas: list[AreaReport] = field(default_factory=list)
    blockers: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {"areas": [a.as_dict() for a in self.areas], "blockers": self.blockers}

    def summary(self) -> str:
        if self.blockers:
            return "Autopilot wartet: " + "; ".join(self.blockers)
        started = [a.started for a in self.areas if a.started]
        queued = sum(a.queued for a in self.areas)
        prepared = sum(a.prepared for a in self.areas)
        parts = [f"{len(started)} neu gestartet" if started else "nichts Neues nötig"]
        if queued:
            parts.append(f"{queued} Videos zum Rendern")
        if prepared:
            parts.append(f"{prepared} Beiträge vorbereitet")
        clips = sum(a.clips_wanted for a in self.areas)
        if clips:
            parts.append(f"{clips} warten auf KI-Clips")
        return "Autopilot: " + ", ".join(parts)


# --- readiness ---------------------------------------------------------------------------


def blockers(session: Session, settings: Settings) -> list[str]:
    """Why the autopilot must not produce now (German), empty when it may."""
    out: list[str] = []
    if ai.selected_provider(session) == ai.MOCK and not ai.free_available(settings):
        out.append(
            "Keine Text-KI: Cloudflare-KI einrichten (IMAGE_AI_MODE=cloudflare + Token) "
            "oder in den Einstellungen einen KI-Anbieter wählen"
        )
    if voice.effective_name(get_operations(session).tts_provider, settings) == voice.MOCK:
        from app import piper_voices  # imported on demand (CLI module)

        reason = piper_voices.diagnose(settings) or "Stimme in den Einstellungen wählen"
        out.append(f"Keine Stimme: {reason}")
    if not image_ai.available(settings):
        out.append("Keine Bild-KI: IMAGE_AI_MODE=cloudflare mit Konto-ID und Token setzen")
    return out


def channels_of(session: Session, project_id: int) -> list[Channel]:
    return [
        c
        for c in session.scalars(
            select(Channel)
            .where(Channel.content_project_id == project_id, Channel.is_paused.is_(False))
            .order_by(Channel.id)
        )
        if c.platform.code in approval.RULES and c.platform.is_enabled and not is_placeholder(c)
    ]


def per_day(session: Session, channel: Channel) -> int:
    """Posts per day the Publishing Strategy Agent decided last (1 before its first run)."""
    amount = session.scalar(
        select(StrategyVersion.posts_per_day)
        .where(StrategyVersion.channel_id == channel.id)
        .order_by(StrategyVersion.version.desc())
        .limit(1)
    )
    return DEFAULT_PER_DAY if amount is None else int(amount)


# --- advance -----------------------------------------------------------------------------


def _queue(prod: OwnProduction) -> bool:
    from services.orchestrator import submit

    try:
        submit("own_production", {"entity_type": "own_productions", "entity_id": prod.id})
    except Exception:  # queue down: the next run tries again
        log.warning("autopilot render not queued", extra={"production_id": prod.id})
        return False
    return True


def _prepare(
    session: Session,
    settings: Settings,
    prod: OwnProduction,
    channels: list[Channel],
    auto_approve: bool,
    report: AreaReport,
) -> None:
    """Posts for every channel of the language that does not have this video yet."""
    assert prod.output_item_id is not None
    taken = set(
        session.scalars(
            select(Variant.channel_id).where(Variant.library_item_id == prod.output_item_id)
        )
    )
    open_ids = [c.id for c in channels if c.id not in taken]
    if not open_ids:
        return
    try:  # the text suggestions commit through the AI layer: no savepoint here
        variants = approval.prepare(
            session, settings, prod.output_item_id, open_ids, None, skip_unfit=True
        )
    except approval.ApprovalError as exc:
        report.waiting.append(f"„{prod.title}“: {exc}"[:300])
        return
    report.prepared += len(variants)
    for v in variants:
        v.concept = {**(v.concept or {}), "production_id": prod.id, "autopilot": True}
        if auto_approve:
            try:
                with session.begin_nested():
                    approval.approve(session, v, None)
                report.approved += 1
            except approval.ApprovalError as exc:
                report.waiting.append(f"„{prod.title}“: {exc}"[:300])


def advance(
    session: Session,
    settings: Settings,
    project: ContentProject,
    language: Language,
    channels: list[Channel],
    auto_approve: bool,
    report: AreaReport,
) -> None:
    for row in session.scalars(
        select(ProductionSeries).where(
            ProductionSeries.content_project_id == project.id,
            ProductionSeries.language == language,
            ProductionSeries.autopilot.is_(True),
        )
    ):
        if any(p.script_source == "pending" for p in series.parts(session, row.id)):
            try:
                series.write_scripts(session, settings, row, None)
                report.scripts += 1
            except own_production.ProductionError as exc:
                report.waiting.append(f"Serie „{row.title}“: {exc.detail}"[:300])
            except (ai.AIBlockedError, ai.AIRefusedError, ai.AIFailedError) as exc:
                report.waiting.append(f"Serie „{row.title}“: {exc}"[:300])
            session.flush()
    prods = list(
        session.scalars(
            select(OwnProduction)
            .where(
                OwnProduction.content_project_id == project.id,
                OwnProduction.language == language,
                OwnProduction.autopilot.is_(True),
            )
            .order_by(OwnProduction.series_id, OwnProduction.series_part, OwnProduction.id)
        )
    )
    for prod in prods:
        if (
            prod.status == ProductionStatus.DRAFT
            and prod.script_source != "pending"
            and prod.segments
        ):
            if flow_clips.waits_for_clips(session, settings, prod):
                report.clips_wanted += 1
                continue
            prod.status = ProductionStatus.QUEUED
            prod.error_message = None
            session.commit()  # the worker must see it
            if _queue(prod):
                report.queued += 1
            else:
                prod.status = ProductionStatus.DRAFT
                session.commit()
        elif prod.status == ProductionStatus.DONE and prod.output_item_id is not None:
            _prepare(session, settings, prod, channels, auto_approve, report)


# --- stock and new work ------------------------------------------------------------------


def stock(session: Session, project_id: int, language: Language, channels: list[Channel]) -> int:
    """Videos the channels of this language can still post: the channel with the
    fewest posts in stock counts, plus everything still in production."""
    ids = [c.id for c in channels if c.language == language]
    if not ids:
        return 0
    rows = dict(
        session.execute(
            select(Variant.channel_id, func.count(Variant.id))
            .where(Variant.channel_id.in_(ids), Variant.status.in_(STOCK_STATES))
            .group_by(Variant.channel_id)
        ).all()
    )
    posts = min(int(rows.get(i, 0)) for i in ids)
    busy = int(
        session.scalar(
            select(func.count(OwnProduction.id)).where(
                OwnProduction.content_project_id == project_id,
                OwnProduction.language == language,
                OwnProduction.autopilot.is_(True),
                OwnProduction.status.in_(IN_PROGRESS),
            )
        )
        or 0
    )
    return posts + busy


def series_running(session: Session, project_id: int, language: Language) -> bool:
    """An autopilot series of this area and language still has parts that are not out."""
    for row in session.scalars(
        select(ProductionSeries).where(
            ProductionSeries.content_project_id == project_id,
            ProductionSeries.language == language,
            ProductionSeries.autopilot.is_(True),
            ProductionSeries.paused.is_(False),
        )
    ):
        for prod in series.parts(session, row.id):
            if prod.status == ProductionStatus.FAILED:
                continue
            if prod.output_item_id is None:
                return True
            out = session.scalar(
                select(Variant.id)
                .where(
                    Variant.library_item_id == prod.output_item_id,
                    Variant.status.in_(PUBLISHED_STATES),
                )
                .limit(1)
            )
            if out is None:
                return True
    return False


def _used_idea_ids(session: Session, project_id: int) -> set[int]:
    singles = session.scalars(
        select(OwnProduction.idea_id).where(
            OwnProduction.content_project_id == project_id, OwnProduction.idea_id.is_not(None)
        )
    )
    rows = session.scalars(
        select(ProductionSeries.idea_id).where(
            ProductionSeries.content_project_id == project_id,
            ProductionSeries.idea_id.is_not(None),
        )
    )
    return {int(i) for i in [*singles, *rows] if i is not None}


def next_idea(
    session: Session, settings: Settings, project_id: int, now: datetime, *, series_ok: bool
) -> tuple[Idea, bool] | None:
    """Best fresh unused idea and whether it becomes a series."""
    used = _used_idea_ids(session, project_id)
    ideas = [
        i
        for i in session.scalars(
            select(Idea)
            .where(
                Idea.content_project_id == project_id,
                Idea.status.in_([IdeaStatus.NEW, IdeaStatus.ACCEPTED]),
                Idea.created_at >= now - timedelta(days=settings.autopilot_idea_days),
            )
            .order_by(Idea.score.desc(), Idea.id.desc())
            .limit(50)
        )
        if i.id not in used
    ]
    if not ideas:
        return None
    if series_ok:
        for idea in ideas:
            if idea.format in SERIES_FORMATS:
                return idea, True
    singles = [i for i in ideas if i.format not in SERIES_FORMATS] or ideas
    return singles[0], False


def pictures_exhausted_today(session: Session, project_id: int, now: datetime) -> bool:
    """The image AI ran out of its free allowance for a video today."""
    for prod in session.scalars(
        select(OwnProduction).where(
            OwnProduction.content_project_id == project_id,
            OwnProduction.autopilot.is_(True),
            OwnProduction.rendered_at >= now - timedelta(hours=20),
        )
    ):
        if ((prod.result or {}).get("pictures") or {}).get("errors"):
            return True
    return False


def start(
    session: Session,
    settings: Settings,
    project: ContentProject,
    language: Language,
    idea: Idea,
    as_series: bool,
) -> str:
    """Start a single video (queued) or a series (scripts follow); returns a label."""
    idea.status = IdeaStatus.ACCEPTED
    idea.decided_at = idea.decided_at or datetime.now(UTC)
    if as_series:
        row = series.create(
            session,
            settings,
            project,
            topic=idea.title,
            pitch=idea.pitch,
            language=language,
            parts=None,  # the AI decides how many parts the topic needs
            part_seconds=60,
            idea_id=idea.id,
            user_id=None,
        )
        row.autopilot = True
        for prod in series.parts(session, row.id):
            prod.autopilot = True
        session.flush()
        series.write_scripts(session, settings, row, None)
        return f"Serie „{row.title}“ ({len(row.outline)} Teile)"
    draft = own_production.draft_script(
        session, settings, project, topic=idea.title, pitch=idea.pitch, language=language,
        user_id=None,
    )  # fmt: skip
    prod = OwnProduction(
        content_project_id=project.id,
        idea_id=idea.id,
        title=" ".join(draft.title.split())[: own_production.TITLE_MAX],
        language=language,
        status=ProductionStatus.DRAFT,
        segments=draft.segments,
        script_source=draft.provider[:32],
        ai_call_id=draft.call_id,
        autopilot=True,
    )
    session.add(prod)
    session.flush()
    return f"Einzelvideo „{prod.title}“"


# --- run ---------------------------------------------------------------------------------


def run(session: Session, settings: Settings, *, now: datetime | None = None) -> RunReport:
    now = now or datetime.now(UTC)
    report = RunReport(blockers=blockers(session, settings))
    if report.blockers:
        return report
    auto_approve = effective_controls(session, settings).auto_publish_enabled
    projects = session.scalars(
        select(ContentProject)
        .where(
            ContentProject.status == ContentProjectStatus.ACTIVE,
            ContentProject.production_autopilot.is_(True),
        )
        .order_by(ContentProject.priority, ContentProject.id)
    )
    for project in list(projects):
        channels = channels_of(session, project.id)
        languages = sorted({c.language for c in channels}, key=lambda lang: lang.value)
        if not languages:
            area = AreaReport(project.id, project.name, "-")
            area.waiting.append("Kein verbundener, aktiver Kanal")
            report.areas.append(area)
            continue
        for language in languages:
            mine = [c for c in channels if c.language == language]
            area = AreaReport(project.id, project.name, language.value, channels=len(mine))
            report.areas.append(area)
            advance(session, settings, project, language, mine, auto_approve, area)
            area.per_day = max(per_day(session, c) for c in mine)
            area.target = area.per_day * settings.autopilot_buffer_days
            area.stock = stock(session, project.id, language, mine)
            session.commit()
            if area.stock >= area.target:
                continue
            if pictures_exhausted_today(session, project.id, now):
                area.waiting.append("Bild-KI-Kontingent für heute aufgebraucht – morgen weiter")
                continue
            choice = next_idea(
                session,
                settings,
                project.id,
                now,
                series_ok=not series_running(session, project.id, language),
            )
            if choice is None:
                area.waiting.append("Keine frische Idee im Ideenlabor – Recherche läuft weiter")
                continue
            idea, as_series = choice
            try:
                area.started = start(session, settings, project, language, idea, as_series)
            except own_production.ProductionError as exc:
                session.rollback()
                area.waiting.append(f"„{idea.title}“: {exc.detail}"[:300])
                continue
            except (ai.AIBlockedError, ai.AIRefusedError, ai.AIFailedError) as exc:
                session.rollback()
                area.waiting.append(f"„{idea.title}“: {exc}"[:300])
                continue
            session.commit()
            # a single video can render right away; series parts follow next run
            advance(session, settings, project, language, mine, auto_approve, area)
            session.commit()
    return report


def status(session: Session, settings: Settings) -> list[dict[str, Any]]:
    """Per topic area: switch, channels, stock and what the autopilot made (dashboard)."""
    out = []
    for project in session.scalars(
        select(ContentProject)
        .where(ContentProject.status != ContentProjectStatus.ARCHIVED)
        .order_by(ContentProject.priority, ContentProject.id)
    ):
        channels = channels_of(session, project.id)
        langs = sorted({c.language for c in channels}, key=lambda lang: lang.value)
        made = session.scalars(
            select(OwnProduction)
            .where(
                OwnProduction.content_project_id == project.id,
                OwnProduction.autopilot.is_(True),
            )
            .order_by(OwnProduction.id.desc())
            .limit(200)
        ).all()
        counts = {s.value: 0 for s in ProductionStatus}
        for p in made:
            counts[p.status.value] += 1
        out.append(
            {
                "project_id": project.id,
                "project": project.name,
                "enabled": project.production_autopilot,
                "active": project.status == ContentProjectStatus.ACTIVE,
                "channels": len(channels),
                "languages": [lang.value for lang in langs],
                "per_day": max((per_day(session, c) for c in channels), default=0),
                "stock": sum(stock(session, project.id, lang, channels) for lang in langs),
                "productions": counts,
                "series": int(
                    session.scalar(
                        select(func.count(ProductionSeries.id)).where(
                            ProductionSeries.content_project_id == project.id,
                            ProductionSeries.autopilot.is_(True),
                        )
                    )
                    or 0
                ),
            }
        )
    return out
