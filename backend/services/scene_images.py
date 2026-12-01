"""Pictures for own productions: one realistic AI picture per segment.

Before a production is rendered, every segment without a picture gets one from
the image AI (Cloudflare Workers AI, see :mod:`services.image_ai`). The script AI
writes a short English picture description per segment (``visual``); older
scripts without it fall back to headline and spoken text.

* Pictures are painted, never taken from the internet: no third-party rights.
* Each picture becomes a library image of the topic area (origin ``generated``,
  tag ``ki-bild``), so it shows in the editor, can be swapped and is reused when
  the video is rendered again (no second call for the same segment).
* The free daily allowance of the image AI can run out. Segments that get no new
  picture then reuse one of the pictures painted for this video; only a video
  without any picture keeps the plain colour backgrounds, and the result says why.
* Realistic AI pictures must be disclosed on the platforms; the library item
  carries ``ai_generated`` and the publishers set the platform's AI label.
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy.orm import Session

from core.config import Settings
from models.library import OwnProduction
from models.projects import ContentProject
from services import image_ai, library, storage

log = logging.getLogger(__name__)

TAG = "ki-bild"
VISUAL_MAX = 400

STYLE = (
    "Photorealistic photograph, shot on a full-frame camera with a 35mm lens, natural "
    "light, realistic textures and colours, sharp focus on the main subject, shallow depth "
    "of field, cinematic composition with the subject in the centre and calm space at the "
    "top and bottom. Documentary realism, no illustration, no cartoon. "
    "No text, no letters, no captions, no logos, no watermark, no recognisable real person, "
    "no celebrity."
)


@dataclass
class Filled:
    painted: int = 0
    reused: int = 0
    missing: int = 0
    note: str | None = None
    errors: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "painted": self.painted,
            "reused": self.reused,
            "missing": self.missing,
            "note": self.note,
            "errors": self.errors[:5],
        }


def prompt_for(segment: dict[str, Any], project: ContentProject | None) -> str:
    """What the picture shows plus the shared photo style."""
    visual = " ".join(str(segment.get("visual") or "").split())[:VISUAL_MAX]
    if not visual:
        visual = " ".join(f"{segment.get('headline') or ''}. {segment.get('text') or ''}".split())[
            :VISUAL_MAX
        ]
        visual = f"A scene that shows: {visual}"
    topic = f" Topic of the channel: {project.name}." if project is not None else ""
    return f"{visual}.{topic} {STYLE}"


def fill(
    session: Session,
    settings: Settings,
    prod: OwnProduction,
    *,
    client: Any = None,
) -> Filled:
    """Give every segment of ``prod`` a picture (in place); returns what happened."""
    segments = [dict(s) for s in prod.segments or [] if isinstance(s, dict)]
    out = Filled()
    # a segment with an uploaded AI clip needs no picture
    todo = [
        i
        for i, s in enumerate(segments)
        if s.get("image_item_id") is None and s.get("clip_item_id") is None
    ]
    if not todo:
        return out
    if not image_ai.available(settings):
        out.missing = len(todo)
        out.note = (
            "Bild-KI ist nicht eingerichtet (IMAGE_AI_MODE=cloudflare): das Video hat "
            "Farbflächen statt Bilder."
        )
        return out
    project = session.get(ContentProject, prod.content_project_id)
    painted: list[int] = [
        int(s["image_item_id"]) for s in segments if s.get("image_item_id") is not None
    ]
    quota_out = False
    for i in todo:
        seg = segments[i]
        if not quota_out:
            try:
                item_id = _paint(session, settings, prod, seg, i, project, client)
            except image_ai.ImageAIError as exc:
                out.errors.append(str(exc))
                # one failure is enough: the rest would fail the same way today
                quota_out = True
            else:
                seg["image_item_id"] = item_id
                painted.append(item_id)
                out.painted += 1
                continue
        if painted:
            seg["image_item_id"] = painted[i % len(painted)]
            out.reused += 1
        else:
            out.missing += 1
    if out.errors:
        out.note = f"Bild-KI: {out.errors[0]} " + (
            "Fehlende Bilder wurden aus diesem Video wiederverwendet."
            if out.reused
            else "Das Video hat Farbflächen statt Bilder."
        )
    prod.segments = segments
    session.flush()
    return out


def _paint(
    session: Session,
    settings: Settings,
    prod: OwnProduction,
    seg: dict[str, Any],
    index: int,
    project: ContentProject | None,
    client: Any,
) -> int:
    prompt = prompt_for(seg, project)
    picture = image_ai.paint(settings, prompt, client=client)
    path = storage.work_dir(settings) / f"scene-{uuid.uuid4().hex}.jpg"
    try:
        picture.save(path, "JPEG", quality=92)
        item = library.add_generated_image(
            session,
            settings,
            project_id=prod.content_project_id,
            path=path,
            title=f"{prod.title} – Bild {index + 1}"[:300],
            rights={
                "kind": "generated",
                "ai_generated": True,
                "model": settings.image_ai_model,
                "prompt": prompt[:1000],
                "production_id": prod.id,
                "third_party_material": False,
            },
            tags=[TAG],
        )
    finally:
        path.unlink(missing_ok=True)
    log.info("scene image painted", extra={"production_id": prod.id, "item_id": item.id})
    return item.id
