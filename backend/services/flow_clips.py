"""Real AI video clips from Google Flow, made by the operator (decision 01.12.2026).

No free video AI may be driven by a program: the free websites have no API, and
remote-controlling them breaks their terms (Meta banned the Instagram account
for automation). So the engine writes one ready-to-paste prompt per segment, the
operator generates the clip for free in Google Flow (about 50 credits a day, no
visible watermark in Germany, Google claims no ownership) and uploads it. The
clip then replaces the AI picture of that segment; every segment without a clip
keeps its moving picture, so a video never waits for clips for long.

* Uploaded clips are library videos tagged ``ki-clip`` with ``ai_generated`` in
  their rights, so the publishers set the platform's AI label.
* Autopilot productions wait ``AUTOPILOT_CLIP_WAIT_HOURS`` for clips, then they
  are rendered with the pictures they have.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy.orm import Session

from core.config import Settings
from core.enums import LibraryKind, LibraryStatus
from models.library import LibraryItem, OwnProduction

TAG = "ki-clip"
SOURCE = "google_flow"
TOOL_URL = "https://labs.google/flow"

STYLE = (
    "Vertical 9:16 video, 8 seconds, photorealistic, cinematic, smooth slow camera "
    "movement, natural light, realistic textures. No text, no captions, no subtitles, "
    "no logos, no watermark, no music, nobody talking to the camera, no celebrity."
)


def prompt_for(segment: dict[str, Any]) -> str:
    """The prompt to paste into Google Flow for one segment."""
    visual = " ".join(str(segment.get("visual") or "").split())
    if not visual:
        headline = " ".join(str(segment.get("headline") or "").split())
        text = " ".join(str(segment.get("text") or "").split())[:200]
        visual = f"A scene that shows: {headline}. {text}".strip()
    return f"{visual.rstrip('.')}. {STYLE}"


def prompts(prod: OwnProduction) -> list[str]:
    return [prompt_for(s) for s in prod.segments or [] if isinstance(s, dict)]


def clip_problem(session: Session, project_id: int, item_id: int, *, ready: bool) -> str | None:
    """Why ``item_id`` cannot be a clip of a production of ``project_id`` (None = fine).

    ``ready`` also demands finished processing (needed to render, not to attach)."""
    item = session.get(LibraryItem, item_id)
    if item is None or item.archived_at is not None:
        return f"Clip #{item_id} nicht in der Mediathek"
    if item.content_project_id != project_id:
        return f"Clip #{item_id} gehört zu einem anderen Themenbereich"
    if item.kind != LibraryKind.VIDEO:
        return f"Datei #{item_id} ist kein Video"
    if item.status == LibraryStatus.FAILED:
        return f"Clip #{item_id} ließ sich nicht verarbeiten"
    if ready and item.status != LibraryStatus.READY:
        return f"Clip #{item_id} wird noch verarbeitet"
    return None


def clip_uri(session: Session, item_id: int) -> str:
    """The file to cut from: the 9:16 rendition if there is one (originals expire)."""
    item = session.get(LibraryItem, item_id)
    if item is None:
        raise LookupError(f"Clip #{item_id} fehlt")
    return item.rendition_uri or item.original_uri


def clip_ids(prod: OwnProduction) -> list[int]:
    return [
        int(s["clip_item_id"])
        for s in prod.segments or []
        if isinstance(s, dict) and s.get("clip_item_id") is not None
    ]


def all_clips_ready(session: Session, prod: OwnProduction) -> bool:
    segs = [s for s in prod.segments or [] if isinstance(s, dict)]
    return bool(segs) and all(
        s.get("clip_item_id") is not None
        and clip_problem(session, prod.content_project_id, int(s["clip_item_id"]), ready=True)
        is None
        for s in segs
    )


def pending_clips(session: Session, prod: OwnProduction) -> bool:
    """A clip is attached but still being processed: rendering now would drop it."""
    return any(
        clip_problem(session, prod.content_project_id, i, ready=True) is not None
        and clip_problem(session, prod.content_project_id, i, ready=False) is None
        for i in clip_ids(prod)
    )


def waits_for_clips(
    session: Session, settings: Settings, prod: OwnProduction, now: datetime | None = None
) -> bool:
    """An autopilot production is still waiting for the operator's clips."""
    if pending_clips(session, prod):
        return True
    hours = settings.autopilot_clip_wait_hours
    if hours <= 0 or all_clips_ready(session, prod):
        return False
    now = now or datetime.now(UTC)
    since = prod.updated_at or prod.created_at
    return since is not None and now - since < timedelta(hours=hours)


def mark_upload(rights: dict[str, Any]) -> dict[str, Any]:
    """Rights of an uploaded Flow clip: own creation, made with AI."""
    return {**rights, "kind": "ai_clip", "source": SOURCE, "ai_generated": True}
