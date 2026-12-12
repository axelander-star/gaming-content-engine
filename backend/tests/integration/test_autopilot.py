"""Production autopilot (agent 28): singles and series from the idea lab, by stock."""

from __future__ import annotations

import shutil
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient
from PIL import Image
from sqlalchemy import select
from sqlalchemy.orm import Session

from core.config import Settings, get_settings
from core.enums import IdeaStatus, PlatformCode, ProductionStatus, UserRole, VideoStatus
from models import Channel, User
from models.library import OwnProduction, ProductionSeries
from models.production import Variant
from models.projects import ContentProject
from models.publishing import StrategyVersion
from models.research import Idea
from services import autopilot, image_ai, orchestrator
from tests.conftest import login
from tests.integration.test_approval import make_channel

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="FFmpeg not installed"),
]

MakeUser = Callable[..., User]


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return get_settings().model_copy(
        update={
            "media_root": str(tmp_path / "media"),
            "render_preset": "ultrafast",
            "autopilot_clip_wait_hours": 0,  # no Google Flow clips in these tests
        }
    )


@pytest.fixture
def area(db: Session) -> ContentProject:
    from services.seed import seed_base_data

    seed_base_data(db, demo_channels=False)
    project = ContentProject(slug="unterhaltung", name="Unterhaltung", languages=["de"])
    db.add(project)
    db.flush()
    return project


@pytest.fixture
def channel(db: Session, area: ContentProject) -> Channel:
    return make_channel(db, area, PlatformCode.YOUTUBE)


@pytest.fixture
def queued(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """Real media is "ready", renders are recorded instead of sent to Redis."""
    jobs: list[int] = []

    def submit(_agent: str, payload: dict[str, Any], **_kw: Any) -> SimpleNamespace:
        jobs.append(int(payload["entity_id"]))
        return SimpleNamespace(id="job")

    monkeypatch.setattr("services.orchestrator.submit", submit)
    monkeypatch.setattr(autopilot, "blockers", lambda _s, _c: [])
    monkeypatch.setattr(image_ai, "available", lambda _s: True)
    monkeypatch.setattr(
        image_ai,
        "paint",
        lambda _s, _p, client=None: Image.new("RGB", (1024, 1024), (120, 90, 60)),
    )
    return jobs


def idea(db: Session, project: ContentProject, title: str, fmt: str, score: int) -> Idea:
    row = Idea(content_project_id=project.id, title=title, pitch=f"{title}. Kurz und krass.",
               format=fmt, sources=[], trend_score=80, fit_score=80, effort_score=30,
               rights_risk=10, score=score, reasoning="Trend", status=IdeaStatus.NEW,
               provider="mock")  # fmt: skip
    db.add(row)
    db.flush()
    return row


def mine(report: autopilot.RunReport, project: ContentProject) -> autopilot.AreaReport:
    (a,) = [x for x in report.areas if x.project_id == project.id]
    return a


def render(db: Session, settings: Settings, ids: list[int]) -> None:
    for pid in ids:
        run = orchestrator.run_agent(
            db, settings, "own_production", {"entity_type": "own_productions", "entity_id": pid}
        )
        assert run.status.value == "succeeded", run.output


def test_single_videos_keep_coming_until_the_stock_is_full(
    db: Session, settings: Settings, area: ContentProject, channel: Channel, queued: list[int]
) -> None:
    first = idea(db, area, "Honig verdirbt nie", "short", 90)
    second = idea(db, area, "Der lauteste Ton der Welt", "short", 80)
    db.commit()

    report = autopilot.run(db, settings)
    (a,) = [x for x in report.areas if x.project_id == area.id]
    assert a.target == 3 and a.stock == 0 and a.started == "Einzelvideo „Honig verdirbt nie“"
    prod = db.scalar(select(OwnProduction).where(OwnProduction.idea_id == first.id))
    assert prod is not None and prod.autopilot and prod.status == ProductionStatus.QUEUED
    assert queued == [prod.id] and a.queued == 1
    assert db.get(Idea, first.id).status == IdeaStatus.ACCEPTED  # type: ignore[union-attr]

    render(db, settings, queued)
    db.refresh(prod)
    assert prod.status == ProductionStatus.DONE, prod.error_message
    assert prod.result["pictures"]["painted"] == len(prod.segments)

    report = autopilot.run(db, settings)
    (a,) = [x for x in report.areas if x.project_id == area.id]
    assert a.prepared == 1 and a.approved == 0  # waits for the person's approval
    post = db.scalar(select(Variant).where(Variant.library_item_id == prod.output_item_id))
    assert post is not None and post.status == VideoStatus.QUALITY_APPROVED
    assert post.concept["autopilot"] is True
    assert a.started == "Einzelvideo „Der lauteste Ton der Welt“"
    assert db.scalar(select(OwnProduction).where(OwnProduction.idea_id == second.id))

    # stock is enough (2 videos + 1 in production for 1 post a day ... target 3): wait
    report = autopilot.run(db, settings)
    assert mine(report, area).started is None


def test_the_strategy_agent_amount_sets_the_target(
    db: Session, settings: Settings, area: ContentProject, channel: Channel, queued: list[int]
) -> None:
    from datetime import date

    db.add(StrategyVersion(channel_id=channel.id, version=1, planned_for=date.today(),
                           posts_per_day=2, created_by="publishing_strategy"))  # fmt: skip
    db.commit()
    report = autopilot.run(db, settings)
    assert mine(report, area).target == 6
    assert "Keine frische Idee" in mine(report, area).waiting[0]


def test_long_idea_becomes_a_series_the_ai_sizes(
    db: Session, settings: Settings, area: ContentProject, channel: Channel, queued: list[int]
) -> None:
    big = idea(db, area, "Die krassesten Rekorde der Welt", "long", 70)
    idea(db, area, "Warum Katzen schnurren", "short", 95)
    db.commit()
    report = autopilot.run(db, settings)
    started = mine(report, area).started
    assert started is not None and started.startswith("Serie")
    row = db.scalar(select(ProductionSeries).where(ProductionSeries.idea_id == big.id))
    assert row is not None and row.autopilot and len(row.outline) >= 2
    parts = list(db.scalars(select(OwnProduction).where(OwnProduction.series_id == row.id)))
    assert all(p.autopilot for p in parts)
    assert len(queued) >= 3  # the first scripts are written and rendering
    assert autopilot.series_running(db, area.id, row.language)

    # while the series runs, the next new piece is a single video
    assert autopilot.next_idea(db, settings, area.id, datetime.now(UTC),
                               series_ok=False)[0].title == "Warum Katzen schnurren"  # type: ignore[index]  # fmt: skip
    autopilot.run(db, settings)  # writes the remaining scripts
    db.expire_all()
    assert all(p.script_source != "pending" for p in parts)


def test_auto_publish_approves_the_posts(
    db: Session,
    settings: Settings,
    area: ContentProject,
    channel: Channel,
    queued: list[int],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    idea(db, area, "Honig verdirbt nie", "short", 90)
    db.commit()
    autopilot.run(db, settings)
    render(db, settings, queued)
    monkeypatch.setattr(
        autopilot, "effective_controls", lambda _s, _c: SimpleNamespace(auto_publish_enabled=True)
    )
    report = autopilot.run(db, settings)
    assert mine(report, area).approved == 1
    post = db.scalar(select(Variant).where(Variant.channel_id == channel.id))
    assert post is not None and post.status == VideoStatus.READY_TO_PUBLISH


def test_without_real_media_nothing_is_made(
    db: Session, settings: Settings, area: ContentProject, channel: Channel
) -> None:
    idea(db, area, "Honig verdirbt nie", "short", 90)
    db.commit()
    report = autopilot.run(db, settings)  # test env: test AI, silent voice, no image AI
    assert len(report.blockers) == 3 and report.areas == []
    assert "Autopilot wartet" in report.summary()
    assert db.scalar(select(OwnProduction)) is None


@pytest.fixture
def client(api: TestClient, settings: Settings) -> Iterator[TestClient]:
    api.app.dependency_overrides[get_settings] = lambda: settings  # type: ignore[attr-defined]
    yield api


def test_api_shows_status_and_switches_per_area(
    client: TestClient,
    make_user: MakeUser,
    db: Session,
    area: ContentProject,
    channel: Channel,
) -> None:
    make_user("op@example.com", UserRole.OPERATOR)
    op = login(client, "op@example.com")
    r = client.get("/api/autopilot", headers=op)
    assert r.status_code == 200, r.text
    body = r.json()
    mine = next(a for a in body["areas"] if a["project_id"] == area.id)
    assert mine["enabled"] is True and mine["channels"] == 1 and mine["per_day"] == 1
    assert body["auto_publish"] is False and len(body["blockers"]) == 3
    r = client.patch(f"/api/autopilot/{area.id}", json={"enabled": False}, headers=op)
    assert r.status_code == 200
    assert not next(a for a in r.json()["areas"] if a["project_id"] == area.id)["enabled"]
    db.expire_all()
    assert db.get(ContentProject, area.id).production_autopilot is False  # type: ignore[union-attr]


def test_voice_status_and_load_button(
    client: TestClient, make_user: MakeUser, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app import piper_voices

    make_user("op@example.com", UserRole.OPERATOR)
    op = login(client, "op@example.com")
    body = client.get("/api/autopilot", headers=op).json()
    assert set(body["voices"]) == {"missing", "loading", "last_error", "last_attempt_at"}

    calls: list[bool] = []

    def fake_start(_settings: Settings) -> bool:
        calls.append(True)
        return True

    monkeypatch.setattr(piper_voices, "start_background", fake_start)
    r = client.post("/api/autopilot/voices", headers=op)
    assert r.status_code == 200, r.text
    assert calls == [True] and "missing" in r.json()
