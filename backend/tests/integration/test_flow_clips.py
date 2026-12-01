"""AI clips from Google Flow, made and uploaded by the operator (decision 01.12.2026)."""

from __future__ import annotations

import shutil
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from PIL import Image
from sqlalchemy.orm import Session

from core.config import Settings, get_settings
from core.enums import Language, LibraryStatus, ProductionStatus
from models.library import LibraryItem, OwnProduction
from models.projects import ContentProject
from services import flow_clips, image_ai, library, media, orchestrator, own_production, storage

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="FFmpeg not installed"),
]


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return get_settings().model_copy(
        update={"media_root": str(tmp_path / "media"), "render_preset": "ultrafast"}
    )


@pytest.fixture
def area(db: Session) -> ContentProject:
    project = ContentProject(slug="unterhaltung", name="Unterhaltung", languages=["de"])
    db.add(project)
    db.flush()
    return project


@pytest.fixture
def painter(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    prompts: list[str] = []

    def paint(_settings: Settings, prompt: str, client: Any = None) -> Image.Image:
        prompts.append(prompt)
        return Image.new("RGB", (1024, 1024), (90, 120, 160))

    monkeypatch.setattr(image_ai, "available", lambda _s: True)
    monkeypatch.setattr(image_ai, "paint", paint)
    return prompts


def make_clip(db: Session, settings: Settings, area: ContentProject, tmp_path: Path) -> LibraryItem:
    """A 2-second landscape test clip with sound, as uploaded from Google Flow."""
    src = tmp_path / "flow.mp4"
    media.run([settings.ffmpeg_bin, "-v", "error", "-y", "-f", "lavfi", "-i",
               "testsrc=size=1280x720:rate=24:duration=2", "-f", "lavfi", "-i",
               "sine=frequency=440:duration=2", "-shortest", "-c:v", "libx264",
               "-pix_fmt", "yuv420p", "-c:a", "aac", str(src)])  # fmt: skip
    item = library.add_upload(db, settings, project_id=area.id, path=src, filename="flow.mp4",
                              content_type="video/mp4", title="Clip", note=None,
                              tags=[flow_clips.TAG], user_id=None)  # type: ignore[arg-type]  # fmt: skip
    item.rights = flow_clips.mark_upload(item.rights or {})
    item.status = LibraryStatus.READY
    db.flush()
    return item


def production(db: Session, area: ContentProject, clip_id: int | None) -> OwnProduction:
    seg0: dict[str, Any] = {"headline": "Honig", "text": "Honig verdirbt praktisch nie.",
                            "image_item_id": None, "visual": "a jar of golden honey"}  # fmt: skip
    if clip_id is not None:
        seg0["clip_item_id"] = clip_id
    prod = OwnProduction(
        content_project_id=area.id,
        title="Honig",
        language=Language.DE,
        status=ProductionStatus.QUEUED,
        segments=[
            seg0,
            {"headline": "Warum?", "text": "Zucker und wenig Wasser.", "image_item_id": None},
        ],
        script_source="cloudflare",
    )
    db.add(prod)
    db.flush()
    return prod


def test_prompt_per_segment() -> None:
    p = flow_clips.prompt_for({"visual": "a jar of golden honey.", "headline": "x"})
    assert p.startswith("a jar of golden honey. Vertical 9:16 video")
    assert "No text" in p and "no watermark" in p
    assert "A scene that shows: Warum?" in flow_clips.prompt_for({"headline": "Warum?"})


def test_clip_replaces_the_picture(
    db: Session, settings: Settings, area: ContentProject, painter: list[str], tmp_path: Path
) -> None:
    clip = make_clip(db, settings, area, tmp_path)
    prod = production(db, area, clip.id)
    run = orchestrator.run_agent(
        db, settings, "own_production", {"entity_type": "own_productions", "entity_id": prod.id}
    )
    assert run.status.value == "succeeded", run.output
    db.refresh(prod)
    assert prod.status == ProductionStatus.DONE, prod.error_message
    assert len(painter) == 1  # only the segment without a clip got a picture
    assert prod.segments[0]["clip_item_id"] == clip.id
    video = db.get(LibraryItem, prod.output_item_id)
    assert video is not None
    assert video.rights["ai_clips"] == [clip.id] and video.rights["ai_generated"] is True
    out = media.probe(settings, storage.resolve(settings, video.original_uri))
    assert (out.width, out.height) == (1080, 1920)
    # the clip is in use: it cannot be deleted while the production is open
    prod.status = ProductionStatus.DRAFT
    db.flush()
    assert "Clip wird noch verwendet" in (library.delete_problem(db, clip) or "")


def test_clip_must_be_a_finished_video_of_the_area(
    db: Session, settings: Settings, area: ContentProject, tmp_path: Path
) -> None:
    clip = make_clip(db, settings, area, tmp_path)
    clip.status = LibraryStatus.PROCESSING
    db.flush()
    segs = [{"text": "x", "image_item_id": None, "clip_item_id": clip.id}]
    own_production.check_images(db, area.id, segs)  # attaching while processing is fine
    with pytest.raises(own_production.ProductionError, match="noch verarbeitet"):
        own_production.check_images(db, area.id, segs, render=True)
    with pytest.raises(own_production.ProductionError, match="nicht in der Mediathek"):
        own_production.check_images(db, area.id, [{"text": "x", "clip_item_id": 999999}])


def test_autopilot_waits_for_clips_then_renders_with_pictures(
    db: Session, settings: Settings, area: ContentProject, tmp_path: Path
) -> None:
    prod = production(db, area, None)
    prod.status = ProductionStatus.DRAFT
    prod.autopilot = True
    db.flush()
    now = datetime.now(UTC)
    assert flow_clips.waits_for_clips(db, settings, prod, now)
    assert not flow_clips.waits_for_clips(db, settings, prod, now + timedelta(hours=7))
    no_wait = settings.model_copy(update={"autopilot_clip_wait_hours": 0})
    assert not flow_clips.waits_for_clips(db, no_wait, prod, now)
    # a clip still processing holds the video back even after the wait
    clip = make_clip(db, settings, area, tmp_path)
    clip.status = LibraryStatus.PROCESSING
    prod.segments = [{**prod.segments[0], "clip_item_id": clip.id}, prod.segments[1]]
    db.flush()
    assert flow_clips.waits_for_clips(db, settings, prod, now + timedelta(hours=7))
