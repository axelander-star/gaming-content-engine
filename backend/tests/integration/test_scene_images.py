"""Own production with AI pictures, motion and text that fits the frame (image AI mocked)."""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import Any

import pytest
from PIL import Image
from sqlalchemy import select
from sqlalchemy.orm import Session

from core.config import Settings, get_settings
from core.enums import Language, LibraryKind, LibraryOrigin, ProductionStatus
from models.library import LibraryItem, OwnProduction
from models.projects import ContentProject
from services import (
    image_ai,
    media,
    orchestrator,
    own_production,
    scene_images,
    storage,
    subtitles,
    textfit,
    voice,
)

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="FFmpeg not installed"),
]

LONG_TEXT = (
    "Wusstest du, dass Honig praktisch nie verdirbt? Archäologen haben in ägyptischen "
    "Grabkammern Töpfe mit Honig gefunden, der nach dreitausend Jahren noch essbar war."
)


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
    """Image AI that returns a test picture and records the prompts."""
    prompts: list[str] = []

    def paint(_settings: Settings, prompt: str, client: Any = None) -> Image.Image:
        prompts.append(prompt)
        shade = 40 + 30 * len(prompts)
        return Image.new("RGB", (1024, 1024), (shade, 120, 200 - shade // 2))

    monkeypatch.setattr(image_ai, "available", lambda _s: True)
    monkeypatch.setattr(image_ai, "paint", paint)
    return prompts


def _production(db: Session, area: ContentProject) -> OwnProduction:
    prod = OwnProduction(
        content_project_id=area.id,
        title="Krasse Fakten: Honig",
        language=Language.DE,
        status=ProductionStatus.QUEUED,
        segments=[
            {
                "headline": "Unverwüstlicher Honig aus Grabkammern",
                "text": LONG_TEXT,
                "image_item_id": None,
                "visual": "ancient clay jar of golden honey in a dim Egyptian tomb",
            },
            {"headline": "Warum?", "text": "Zucker und wenig Wasser.", "image_item_id": None},
            {"headline": "Folgen!", "text": "Folge für mehr Fakten.", "image_item_id": None},
        ],
        script_source="cloudflare",
    )
    db.add(prod)
    db.flush()
    return prod


def test_every_segment_gets_an_ai_picture_and_the_video_moves(
    db: Session, settings: Settings, area: ContentProject, painter: list[str]
) -> None:
    prod = _production(db, area)
    run = orchestrator.run_agent(
        db, settings, "own_production", {"entity_type": "own_productions", "entity_id": prod.id}
    )
    assert run.status.value == "succeeded", run.output
    db.refresh(prod)
    assert prod.status == ProductionStatus.DONE, prod.error_message
    assert len(painter) == 3
    assert painter[0].startswith("ancient clay jar of golden honey")
    assert "Photorealistic" in painter[0] and "No text" in painter[0]
    assert "A scene that shows: Warum?" in painter[1]
    ids = [s["image_item_id"] for s in prod.segments]
    assert all(isinstance(i, int) for i in ids) and len(set(ids)) == 3
    pics = list(db.scalars(select(LibraryItem).where(LibraryItem.id.in_(ids))))
    assert all(
        p.kind == LibraryKind.IMAGE
        and p.origin == LibraryOrigin.GENERATED
        and p.rights["ai_generated"]
        and scene_images.TAG in p.tags
        for p in pics
    )
    assert prod.result["pictures"]["painted"] == 3
    assert prod.result["subtitle_issues"] == []
    video = db.get(LibraryItem, prod.output_item_id)
    assert video is not None and video.rights["ai_generated"] is True
    assert sorted(video.rights["ai_images"]) == sorted(ids)
    path = storage.resolve(settings, video.original_uri)
    out = media.probe(settings, path)
    assert (out.width, out.height) == (1080, 1920)

    # the picture moves: two frames of the first segment differ
    frames = []
    for t in (0.4, 3.0):
        frame = path.with_name(f"frame-{t}.png")
        media.run([settings.ffmpeg_bin, "-v", "error", "-y", "-ss", str(t), "-i", str(path),
                   "-frames:v", "1", str(frame)])  # fmt: skip
        frames.append(Image.open(frame).convert("L").resize((54, 96)))
    diff = sum(abs(a - b) for a, b in zip(frames[0].tobytes(), frames[1].tobytes(), strict=True))
    assert diff > 0

    # rendering again reuses the pictures: no new AI call
    prod.status = ProductionStatus.QUEUED
    db.flush()
    orchestrator.run_agent(
        db, settings, "own_production", {"entity_type": "own_productions", "entity_id": prod.id}
    )
    assert len(painter) == 3


def test_quota_used_up_reuses_pictures_of_the_video(
    db: Session, settings: Settings, area: ContentProject, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[str] = []

    def paint(_settings: Settings, prompt: str, client: Any = None) -> Image.Image:
        calls.append(prompt)
        if len(calls) > 1:
            raise image_ai.ImageAIError("Das kostenlose Tageskontingent ist aufgebraucht.")
        return Image.new("RGB", (1024, 1024), (90, 90, 90))

    monkeypatch.setattr(image_ai, "available", lambda _s: True)
    monkeypatch.setattr(image_ai, "paint", paint)
    prod = _production(db, area)
    filled = scene_images.fill(db, settings, prod)
    assert (filled.painted, filled.reused, filled.missing) == (1, 2, 0)
    assert len(calls) == 2  # stops after the first failure
    assert filled.note and "wiederverwendet" in filled.note
    assert len({s["image_item_id"] for s in prod.segments}) == 1


def test_without_image_ai_the_reason_is_recorded(
    db: Session, settings: Settings, area: ContentProject
) -> None:
    prod = _production(db, area)
    filled = scene_images.fill(db, settings, prod)
    assert filled.missing == 3 and filled.note and "IMAGE_AI_MODE" in filled.note


def test_subtitles_and_headlines_fit_inside_the_frame() -> None:
    seg = voice.Segment(
        "segment", LONG_TEXT + " Donaudampfschifffahrtsgesellschaft!", 0, 9, 9, 1, 0
    )
    cues = subtitles.build_cues([seg], 10.0)
    for cue in cues:
        assert len(cue.lines) <= subtitles.MAX_LINES
        for line in cue.lines:
            assert textfit.width(line, subtitles.FONT_PX) <= subtitles.LINE_PX
    text = own_production._ass_text("Das ist eine wirklich sehr lange Überschrift für ein Short")
    size = own_production.HEADLINE_PX
    if text.startswith("{\\fs"):
        size = int(text[4 : text.index("}")])
        text = text[text.index("}") + 1 :]
    lines = text.split("\\N")
    assert len(lines) <= own_production.HEADLINE_MAX_LINES
    assert all(textfit.width(line, size) <= own_production.HEADLINE_LINE_PX for line in lines)


def test_mock_voice_is_replaced_by_piper_once_installed(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    live = settings.model_copy(update={"app_env": "production"})
    monkeypatch.setattr(voice.PiperVoice, "ready", lambda _self: True)
    assert voice.effective_name("mock", live) == "piper"
    assert voice.effective_name("mock", settings.model_copy(update={"app_env": "test"})) == "mock"
    monkeypatch.setattr(voice.PiperVoice, "ready", lambda _self: False)
    assert voice.effective_name("mock", live) == "mock"
