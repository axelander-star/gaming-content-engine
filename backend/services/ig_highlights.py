"""Instagram story highlights, prepared automatically for every Instagram channel.

What the official API allows (checked 29.11.2026 against Meta's "Content
Publishing" guide and the ``IG User Media`` reference; see docs/API_INTEGRATIONS.md):

* Stories can be published: ``POST /<IG_ID>/media`` with ``media_type=STORIES``
  (``image_url`` for a JPEG, or ``upload_type=resumable`` for a video with the
  Facebook login), then ``POST /<IG_ID>/media_publish``. Stickers are not
  supported. A story is visible for 24 hours and then stays in the archive.
* There is **no** endpoint to create highlights, add stories to them or set their
  covers. Unofficial ways (bots, app automation) are ruled out: they break Meta's
  terms and risk the account.

So the engine does everything up to the last few taps:

1. :func:`ensure` proposes 4–6 highlights from the channel's topic area (a
   "Start" highlight plus the area's subtopics), with names that fit under the
   circle, a symbol and one sentence each.
2. It draws a cover per highlight and the stories that fill it, all in the
   channel's colours (the same look as profile picture and banner). The first
   story of every highlight carries the cover motif in its centre, so Instagram's
   default cover (the middle of that story) already matches.
3. After the operator's click, :func:`publish_queued` publishes the stories
   (only with ``PUBLISHING_MODE=live``; otherwise it simulates and nothing leaves
   the system). The operator then groups them into highlights in the app,
   following :func:`guide`.
"""

from __future__ import annotations

import hashlib
import hmac
import io
import logging
import subprocess
import tempfile
import uuid
import zipfile
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw, ImageFilter
from sqlalchemy import select
from sqlalchemy.orm import Session

from core import crypto
from core.config import Settings
from core.enums import ChannelAuthStatus, Language, PlatformCode
from models.channel_setup import ChannelSetupTask
from models.channels import Channel, ChannelCredential
from models.highlights import InstagramHighlight
from models.projects import ContentProject
from services import (
    audit,
    branding,
    channel_setup,
    controls,
    instagram,
    meta,
    platform,
    profile_sync,
    r2,
    storage,
)

log = logging.getLogger("ig_highlights")

ACTOR = "ig_highlights"
#: Instagram cuts longer highlight names under the circle.
TITLE_MAX = 15
BLURB_MAX = 160
STORY_SIZE = (1080, 1920)
COVER_SIZE = (1080, 1080)
#: Radius of the cover disc on the first story; the circle crop shows it whole.
DISC_RADIUS = 330
#: A video story (Facebook login) shows the picture this long.
STORY_SECONDS = 6
MIN_HIGHLIGHTS, MAX_HIGHLIGHTS = 4, 6
FOLDER = "highlights"

#: Symbol per keyword (first match wins). DejaVu Sans Bold has all these glyphs.
SYMBOLS: tuple[tuple[tuple[str, ...], str], ...] = (
    (("start", "über", "about", "willkommen", "welcome"), "★"),
    (("wusstest", "did you know", "wissen", "know"), "?"),
    (("quiz", "rätsel", "frage", "question", "q&a"), "?!"),
    (("fakt", "fact", "krass", "schock", "shock"), "!"),
    (("rekord", "record", "best", "größt", "biggest"), "#1"),
    (("top",), "TOP"),
    (("gaming", "game", "spiel", "zock"), "GG"),
    (("neu", "new", "news", "aktuell"), "⚡"),
    (("tipp", "tip", "hack", "trick", "how"), "✓"),
    (("rezept", "recipe", "food", "essen", "ernährung", "liebe", "love"), "♥"),
    (("geschichte", "history", "story", "mythos", "myth"), "♛"),
)

#: Fillers when the topic area has fewer subtopics than needed.
FILLERS = {
    Language.DE: (("Neu", "⚡", "Die neuesten Clips zuerst – schau regelmäßig rein."),
                  ("Best of", "♛", "Unsere beliebtesten Clips an einem Ort."),
                  ("Fragen", "?", "Deine Fragen, unsere Antworten. Schreib uns!")),
    Language.EN: (("New", "⚡", "Our newest clips first – check back often."),
                  ("Best of", "♛", "Our most loved clips in one place."),
                  ("Questions", "?", "Your questions, our answers. Message us!")),
}  # fmt: skip

TEXTS = {
    Language.DE: {
        "start": "Start",
        "start_blurb": "Willkommen bei {name}! {bio}",
        "topic_blurb": "Alles zu „{topic}“ – kurz, verblüffend und immer neu.",
        "follow": "Folge {handle}",
        "follow_sub": "Jeden Tag neu: {topics}",
        "more": "Mehr in unseren Reels",
    },
    Language.EN: {
        "start": "Start",
        "start_blurb": "Welcome to {name}! {bio}",
        "topic_blurb": "Everything about “{topic}” – short, surprising and always new.",
        "follow": "Follow {handle}",
        "follow_sub": "New every day: {topics}",
        "more": "More in our Reels",
    },
}


class HighlightError(Exception):
    """Highlights could not be prepared or published (German message for the dashboard)."""


# --- proposal -----------------------------------------------------------------------


@dataclass(frozen=True)
class Proposal:
    title: str
    symbol: str
    blurb: str
    kind: str  # "start" | "topic"


def short_title(text: str, limit: int = TITLE_MAX) -> str:
    """At most ``limit`` characters, cut at a word where possible."""
    line = " ".join(text.split())
    if len(line) <= limit:
        return line
    cut = line[:limit].rsplit(" ", 1)[0]
    return (cut if len(cut) >= 4 else line[:limit]).rstrip(" ,.;:-–&")


def symbol_for(text: str) -> str:
    low = text.casefold()
    for keys, glyph in SYMBOLS:
        if any(k in low for k in keys):
            return glyph
    return branding.initials(text)


def _clip(text: str, limit: int) -> str:
    line = " ".join(text.split())
    if len(line) <= limit:
        return line
    return line[: limit - 1].rsplit(" ", 1)[0].rstrip(" ,.;:-–") + "…"


def _lang(channel: Channel) -> Language:
    return channel.language if channel.language in TEXTS else Language.EN


def propose(
    project: ContentProject | None, channel: Channel, task: ChannelSetupTask | None
) -> list[Proposal]:
    """4–6 highlights: "Start" first, then the topic area's subtopics, then fillers."""
    lang = _lang(channel)
    t = TEXTS[lang]
    name = task.display_name if task is not None else channel.name
    bio = _clip(task.bio if task is not None and task.bio else (project.description or "")
                if project is not None else "", 110)  # fmt: skip
    out = [Proposal(t["start"], "★", _clip(t["start_blurb"].format(name=name, bio=bio), BLURB_MAX),
                    "start")]  # fmt: skip
    seen = {t["start"].casefold()}
    subtopics = [str(s).strip() for s in (project.subtopics or [])] if project is not None else []
    for sub in subtopics:
        title = short_title(sub)
        if not title or title.casefold() in seen:
            continue
        seen.add(title.casefold())
        blurb = _clip(t["topic_blurb"].format(topic=sub), BLURB_MAX)
        out.append(Proposal(title, symbol_for(sub), blurb, "topic"))
        if len(out) >= MAX_HIGHLIGHTS - 1:
            break
    for title, glyph, blurb in FILLERS[lang]:
        if len(out) >= MIN_HIGHLIGHTS + 1:
            break
        if title.casefold() not in seen:
            seen.add(title.casefold())
            out.append(Proposal(title, glyph, blurb, "topic"))
    return out[:MAX_HIGHLIGHTS]


# --- drawing ------------------------------------------------------------------------


def _colours(
    task: ChannelSetupTask | None, look: str
) -> tuple[tuple[int, int, int], tuple[int, int, int]]:
    own = channel_setup._idea_colours(task.research or {}) if task is not None else ()
    if len(own) >= 2:
        return own[0], own[1]
    return branding.palette(look)


def _jpeg(img: Image.Image) -> bytes:
    buf = io.BytesIO()
    img.convert("RGB").save(buf, format="JPEG", quality=90, optimize=True)
    return buf.getvalue()


def _png(img: Image.Image) -> bytes:
    buf = io.BytesIO()
    img.convert("RGB").save(buf, format="PNG", optimize=True)
    return buf.getvalue()


def _disc(size: int, a: tuple[int, int, int], b: tuple[int, int, int], symbol: str) -> Image.Image:
    """Round badge: gradient, thin light ring and the symbol (RGBA, transparent corners)."""
    grad = branding._gradient((size, size), a, b).convert("RGBA")
    draw = ImageDraw.Draw(grad)
    ring = max(size // 40, 4)
    inset = size * 0.07
    draw.ellipse(
        (inset, inset, size - inset, size - inset), outline=(255, 255, 255, 120), width=ring
    )
    font = branding._fit(draw, symbol, int(size * 0.5), int(size * 0.42), int(size * 0.5))
    draw.text((size / 2, size / 2), symbol, font=font, fill="white", anchor="mm")
    mask = Image.new("L", (size, size), 0)
    ImageDraw.Draw(mask).ellipse((0, 0, size - 1, size - 1), fill=255)
    grad.putalpha(mask)
    return grad


def cover_image(symbol: str, colours: tuple[tuple[int, int, int], tuple[int, int, int]]) -> bytes:
    """Square cover (1080 x 1080) for "Titelbild bearbeiten"; Instagram cuts the circle."""
    a, b = colours
    img = branding._gradient(COVER_SIZE, b, a).convert("RGBA")
    disc = _disc(int(COVER_SIZE[0] * 0.86), a, b, symbol)
    off = ((COVER_SIZE[0] - disc.width) // 2, (COVER_SIZE[1] - disc.height) // 2)
    img.alpha_composite(disc, off)
    return _png(img)


def _background(
    colours: tuple[tuple[int, int, int], tuple[int, int, int]], look: str, art: Image.Image | None
) -> Image.Image:
    a, b = colours
    if art is not None:
        img = branding._cover(art, STORY_SIZE).filter(ImageFilter.GaussianBlur(18))
        shade = Image.new("RGB", STORY_SIZE, (0, 0, 0))
        img = Image.blend(img, shade, 0.45)
    else:
        img = branding._gradient(STORY_SIZE, b, a)
        branding._decorate(img, look)
    return img.convert("RGB")


def _wrap(draw: ImageDraw.ImageDraw, text: str, font: Any, width: int) -> list[str]:
    lines: list[str] = []
    line = ""
    for word in text.split():
        trial = f"{line} {word}".strip()
        if draw.textlength(trial, font=font) <= width or not line:
            line = trial
        else:
            lines.append(line)
            line = word
    if line:
        lines.append(line)
    return lines


def _text_block(img: Image.Image, text: str, top: int, size: int, max_lines: int) -> None:
    draw = ImageDraw.Draw(img)
    width = int(STORY_SIZE[0] * 0.84)
    font = branding._font(size, bold=False)
    lines = _wrap(draw, text, font, width)
    while len(lines) > max_lines and size > 30:
        size -= 4
        font = branding._font(size, bold=False)
        lines = _wrap(draw, text, font, width)
    y = top
    for line in lines[:max_lines]:
        branding._shadow_text(img, (STORY_SIZE[0] / 2, y), line, font, (245, 245, 245))
        y += int(size * 1.35)


def _title(img: Image.Image, text: str, y: int, start: int = 120) -> None:
    draw = ImageDraw.Draw(img)
    font = branding._fit(draw, text, int(STORY_SIZE[0] * 0.86), 180, start)
    branding._shadow_text(img, (STORY_SIZE[0] / 2, y), text, font, (255, 255, 255))


def intro_story(
    title: str,
    symbol: str,
    blurb: str,
    handle: str,
    colours: tuple[tuple[int, int, int], tuple[int, int, int]],
    look: str,
    art: Image.Image | None = None,
) -> bytes:
    """First story of a highlight: title on top, cover disc in the centre, text below.

    Only the disc sits inside the centre circle, so the default highlight cover
    (Instagram cuts the middle of the first story) shows exactly the cover motif."""
    img = _background(colours, look, art).convert("RGBA")
    a, b = colours
    disc = _disc(DISC_RADIUS * 2, a, b, symbol)
    cx, cy = STORY_SIZE[0] // 2, STORY_SIZE[1] // 2
    img.alpha_composite(disc, (cx - DISC_RADIUS, cy - DISC_RADIUS))
    rgb = img.convert("RGB")
    _title(rgb, title, 300)
    _text_block(rgb, blurb, 1440, 54, 4)
    if handle:
        _small(rgb, handle, 1800)
    return _jpeg(rgb)


def follow_story(
    handle: str,
    topics: str,
    sub: str,
    colours: tuple[tuple[int, int, int], tuple[int, int, int]],
    look: str,
    art: Image.Image | None = None,
) -> bytes:
    """Second story of "Start": the call to follow."""
    img = _background(colours, look, art)
    _title(img, handle, 820, 110)
    _text_block(img, sub.format(topics=topics), 1000, 56, 4)
    return _jpeg(img)


def _small(img: Image.Image, text: str, y: int) -> None:
    font = branding._font(44)
    branding._shadow_text(img, (STORY_SIZE[0] / 2, y), text, font, (230, 230, 230))


# --- package per channel ------------------------------------------------------------


def _task(session: Session, channel: Channel) -> ChannelSetupTask | None:
    task = profile_sync.setup_task(session, channel)
    if task is None:
        task = session.scalar(
            select(ChannelSetupTask)
            .where(ChannelSetupTask.channel_id == channel.id)
            .order_by(ChannelSetupTask.id.desc())
        )
    return task


def _handle(channel: Channel, task: ChannelSetupTask | None) -> str:
    cred_name = (channel.strategy or {}).get("handle")
    raw = task.handle if task is not None and task.handle else cred_name
    return f"@{str(raw).lstrip('@')}" if raw else ""


def _look(channel: Channel, task: ChannelSetupTask | None, project: ContentProject | None) -> str:
    look = (task.research or {}).get("look") if task is not None else None
    if look:
        return str(look)
    return project.slug if project is not None else f"channel-{channel.id}"


def _art(settings: Settings, task: ChannelSetupTask | None) -> Image.Image | None:
    """Painted banner artwork (no lettering) of the channel, if the image AI made one."""
    art = (task.research or {}).get("art") if task is not None else None
    uri = art.get("banner") or art.get("avatar") if isinstance(art, dict) else None
    if not isinstance(uri, str) or not uri:
        return None
    try:
        with Image.open(io.BytesIO(storage.resolve(settings, uri).read_bytes())) as img:
            return img.convert("RGB")
    except (storage.StorageError, OSError):
        return None


def _store(settings: Settings, data: bytes, content_type: str) -> str:
    return storage.store_document(settings, data, content_type, FOLDER).uri


@dataclass
class _Context:
    task: ChannelSetupTask | None
    project: ContentProject | None
    look: str
    colours: tuple[tuple[int, int, int], tuple[int, int, int]]
    handle: str
    art: Image.Image | None


def _context(session: Session, settings: Settings, channel: Channel) -> _Context:
    task = _task(session, channel)
    project = session.get(ContentProject, channel.content_project_id)
    look = _look(channel, task, project)
    return _Context(task, project, look, _colours(task, look), _handle(channel, task),
                    _art(settings, task))  # fmt: skip


def _render(settings: Settings, row: InstagramHighlight, ctx: _Context, kind: str) -> None:
    row.cover_uri = _store(settings, cover_image(row.symbol, ctx.colours), "image/png")
    stories = [
        intro_story(row.title, row.symbol, row.blurb, ctx.handle, ctx.colours, ctx.look, ctx.art)
    ]
    if kind == "start" and ctx.handle:
        lang = Language.DE if row.blurb.startswith("Willkommen") else Language.EN
        topics = ", ".join(str(s) for s in (ctx.project.subtopics or [])[:3]) if ctx.project else ""
        stories.append(
            follow_story(
                TEXTS[lang]["follow"].format(handle=ctx.handle),
                topics or (ctx.project.name if ctx.project else ""),
                TEXTS[lang]["follow_sub"],
                ctx.colours,
                ctx.look,
                ctx.art,
            )
        )
    row.stories = [
        {"uri": _store(settings, s, "image/jpeg"), "media_id": None, "posted_at": None}
        for s in stories
    ]
    row.look = ctx.look
    row.status, row.error, row.posted_at = "draft", None, None


def is_instagram(channel: Channel) -> bool:
    return channel.platform.code == PlatformCode.INSTAGRAM


def rows(session: Session, channel: Channel) -> list[InstagramHighlight]:
    return list(
        session.scalars(
            select(InstagramHighlight)
            .where(InstagramHighlight.channel_id == channel.id)
            .order_by(InstagramHighlight.position)
        )
    )


def ensure(session: Session, settings: Settings, channel: Channel) -> list[InstagramHighlight]:
    """The channel's highlights; proposed and drawn on first use."""
    if not is_instagram(channel):
        raise HighlightError("Highlights gibt es nur für Instagram-Kanäle")
    existing = rows(session, channel)
    if existing:
        return existing
    ctx = _context(session, settings, channel)
    out: list[InstagramHighlight] = []
    for i, p in enumerate(propose(ctx.project, channel, ctx.task)):
        row = InstagramHighlight(
            channel_id=channel.id, position=i, title=p.title, symbol=p.symbol, blurb=p.blurb,
            look=ctx.look,
        )  # fmt: skip
        _render(settings, row, ctx, p.kind)
        session.add(row)
        out.append(row)
    session.flush()
    audit.record(
        session,
        "highlights.prepared",
        entity_type="channels",
        entity_id=channel.id,
        after={"titles": [r.title for r in out]},
    )
    return out


def regenerate(session: Session, settings: Settings, channel: Channel) -> list[InstagramHighlight]:
    """Propose again from the current topic area and profile (e.g. after new subtopics)."""
    current = rows(session, channel)
    if any(r.status == "queued" for r in current):
        raise HighlightError("Die Stories werden gerade veröffentlicht; bitte kurz warten")
    for r in current:
        session.delete(r)
    session.flush()
    return ensure(session, settings, channel)


def edit(
    session: Session,
    settings: Settings,
    row: InstagramHighlight,
    title: str | None = None,
    symbol: str | None = None,
    blurb: str | None = None,
) -> InstagramHighlight:
    """Change name, symbol or text of one highlight; its pictures are drawn again."""
    if row.status == "queued":
        raise HighlightError("Die Stories werden gerade veröffentlicht; bitte kurz warten")
    if title is not None:
        clean = " ".join(title.split())
        if not clean:
            raise HighlightError("Der Name darf nicht leer sein")
        if len(clean) > TITLE_MAX:
            raise HighlightError(f"Instagram zeigt höchstens {TITLE_MAX} Zeichen")
        row.title = clean
    if symbol is not None:
        clean = symbol.strip()
        if not clean or len(clean) > 4:
            raise HighlightError("Das Symbol hat 1 bis 4 Zeichen")
        row.symbol = clean
    if blurb is not None:
        row.blurb = _clip(blurb, BLURB_MAX) or row.blurb
    channel = session.get(Channel, row.channel_id)
    assert channel is not None
    kind = "start" if row.position == 0 else "topic"
    _render(settings, row, _context(session, settings, channel), kind)
    session.flush()
    return row


# --- publishing ---------------------------------------------------------------------


def live(session: Session, settings: Settings) -> bool:
    """Stories leave the system only with PUBLISHING_MODE=live and no emergency stop.

    Auto-publish is not required: the operator's click on "Stories veröffentlichen"
    is the approval for exactly these stories."""
    eff = controls.effective_controls(session, settings)
    return eff.publishing_mode == "live" and not eff.emergency_stop


def _credential(session: Session, channel: Channel) -> ChannelCredential:
    cred = session.scalar(
        select(ChannelCredential).where(ChannelCredential.channel_id == channel.id)
    )
    if cred is None or channel.auth_status == ChannelAuthStatus.EXPIRED:
        raise HighlightError("Instagram ist nicht verbunden; bitte zuerst im Studio verbinden")
    if not cred.external_account_id:
        raise HighlightError("Kein Instagram-Konto gespeichert; bitte neu verbinden")
    scope = (
        instagram.PUBLISH_SCOPE
        if cred.provider == instagram.PROVIDER
        else meta.PUBLISH_SCOPE[PlatformCode.INSTAGRAM]
    )
    if scope not in (cred.scopes or []):
        raise HighlightError("Veröffentlichungsrecht fehlt; bitte Instagram neu verbinden")
    return cred


def request_publish(
    session: Session, settings: Settings, channel: Channel, user_id: int | None
) -> list[InstagramHighlight]:
    """Mark every highlight whose stories are not out yet for publishing."""
    if not channel.platform.is_enabled:
        raise HighlightError("Instagram ist im System abgeschaltet")
    if live(session, settings):
        if channel.is_paused:
            raise HighlightError("Der Kanal ist pausiert; erst fortsetzen, dann veröffentlichen")
        _credential(session, channel)
    todo = [r for r in ensure(session, settings, channel) if r.status in ("draft", "failed")]
    if not todo:
        raise HighlightError("Alle Stories sind schon veröffentlicht")
    for r in todo:
        r.status, r.error = "queued", None
    audit.record(
        session,
        "highlights.publish_requested",
        user_id=user_id,
        entity_type="channels",
        entity_id=channel.id,
        after={"titles": [r.title for r in todo], "live": live(session, settings)},
    )
    session.flush()
    return todo


def story_video(settings: Settings, jpeg: Path, out: Path) -> Path:
    """Still picture as a short MP4 (H.264 + silent AAC) for the resumable upload."""
    cmd = [
        settings.ffmpeg_bin, "-v", "error", "-y",
        "-loop", "1", "-t", str(STORY_SECONDS), "-i", str(jpeg),
        "-f", "lavfi", "-t", str(STORY_SECONDS), "-i", "anullsrc=r=44100:cl=stereo",
        "-c:v", "libx264", "-pix_fmt", "yuv420p", "-r", "30", "-vf", "scale=1080:1920",
        "-c:a", "aac", "-b:a", "64k", "-shortest", "-movflags", "+faststart", str(out),
    ]  # fmt: skip
    try:
        subprocess.run(cmd, check=True, capture_output=True, timeout=120)  # noqa: S603
    except (OSError, subprocess.SubprocessError) as exc:
        raise HighlightError("Story-Video konnte nicht erstellt werden (FFmpeg)") from exc
    return out


def _post_one(
    session: Session,
    settings: Settings,
    cred: ChannelCredential,
    uri: str,
    public_url: str | None = None,
) -> str:
    path = storage.resolve(settings, uri)
    ig_id = str(cred.external_account_id)
    if cred.provider == instagram.PROVIDER:
        if not r2.configured(settings):
            raise HighlightError("Instagram-Login braucht Cloudflare R2 für die Story-Bilder")
        token = instagram.access_token(session, settings, cred)
        key = f"outgoing/story-{uuid.uuid4().hex}.jpg"
        r2.put_file(settings, key, path, content_type="image/jpeg")
        try:
            url = r2.presign(settings, "GET", key, settings.r2_presign_seconds)
            res = instagram.publish_story(
                token, ig_id, url, polls=settings.publish_status_polls,
                interval=settings.publish_status_interval_seconds,
            )  # fmt: skip
        finally:
            r2.delete(settings, key)
        return res.external_id
    token = crypto.decrypt(settings, cred.access_token_enc or "")
    if public_url is not None:
        # Meta fetches the picture from the public address (links host); no video needed
        return meta.publish_story_image(
            token, ig_id, public_url, polls=settings.publish_status_polls,
            interval=min(settings.publish_status_interval_seconds, 10.0),
        ).external_id  # fmt: skip
    with tempfile.TemporaryDirectory() as tmp:
        video = story_video(settings, path, Path(tmp) / "story.mp4")
        res = meta.publish_instagram(
            token, ig_id, video, "", attempts=settings.publish_upload_attempts,
            polls=settings.publish_status_polls,
            interval=settings.publish_status_interval_seconds, media_type="STORIES",
        )  # fmt: skip
    return res.external_id


@dataclass
class PublishResult:
    posted: int = 0
    simulated: int = 0
    failed: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {"posted": self.posted, "simulated": self.simulated, "failed": self.failed}


def publish_queued(
    session: Session, settings: Settings, channel: Channel, now: datetime | None = None
) -> PublishResult:
    """Publish the stories of all queued highlights, in order (left to right)."""
    now = now or datetime.now(UTC)
    result = PublishResult()
    queued = [r for r in rows(session, channel) if r.status == "queued"]
    if not queued:
        return result
    is_live = live(session, settings)
    if (is_live and channel.is_paused) or not channel.platform.is_enabled:
        for row in queued:
            row.status = "draft"
        result.failed = "Der Kanal wurde pausiert; nichts veröffentlicht"
        session.commit()
        return result
    cred: ChannelCredential | None = None
    for row in queued:
        stories = [dict(s) for s in row.stories or []]
        try:
            for s in stories:
                if s.get("media_id"):
                    continue
                if is_live:
                    cred = cred or _credential(session, channel)
                    url = public_story_url(settings, row, stories.index(s))
                    s["media_id"] = _post_one(session, settings, cred, str(s["uri"]), url)
                    result.posted += 1
                else:
                    s["media_id"] = f"mock-story-{uuid.uuid4().hex[:8]}"
                    result.simulated += 1
                s["posted_at"] = now.isoformat()
                row.stories = [dict(x) for x in stories]
                session.commit()  # each story that is out stays marked as out
        except (HighlightError, platform.PlatformError, storage.StorageError) as exc:
            row.stories = stories
            row.status, row.error = "failed", str(exc)[:500]
            for later in queued:
                if later.status == "queued":
                    later.status = "draft"
            result.failed = f"{row.title}: {exc}"
            log.warning("highlight stories not published: %s", exc, extra={"channel": channel.id})
            session.commit()
            return result
        row.status = "posted" if is_live else "simulated"
        row.posted_at = now
        session.commit()
    audit.record(
        session,
        "highlights.published" if is_live else "highlights.simulated",
        entity_type="channels",
        entity_id=channel.id,
        after=result.as_dict(),
    )
    session.commit()
    return result


def publish_job(channel_id: int) -> dict[str, Any]:
    """Queue job: publish the queued stories of one channel."""
    from core.config import get_settings
    from database.session import get_sessionmaker

    with get_sessionmaker()() as session:
        channel = session.get(Channel, channel_id)
        if channel is None:
            return {"error": "channel not found"}
        return publish_queued(session, get_settings(), channel).as_dict()


def story_token(settings: Settings, row: InstagramHighlight, index: int) -> str:
    """Unguessable part of the public address of one story picture."""
    uri = str((row.stories or [])[index]["uri"])
    msg = f"highlight-story:{row.id}:{index}:{uri}".encode()
    key = settings.secret_key.get_secret_value().encode()
    return hmac.new(key, msg, hashlib.sha256).hexdigest()[:32]


def public_story_url(settings: Settings, row: InstagramHighlight, index: int) -> str | None:
    """Address Meta fetches the picture from; only served while the story is queued.

    Uses the public links host (``PUBLIC_LINKS_BASE_URL``); without it the story
    goes out as a short video through the resumable upload instead."""
    base = settings.public_links_base_url.rstrip("/")
    if not base:
        return None
    return f"{base}/hl/{row.id}/{index}/{story_token(settings, row, index)}.jpg"


def public_story_path(
    session: Session, settings: Settings, highlight_id: int, index: int, token: str
) -> Path | None:
    """The picture behind a public story address, or None (wrong token, not queued)."""
    row = session.get(InstagramHighlight, highlight_id)
    if row is None or row.status != "queued" or not 0 <= index < len(row.stories or []):
        return None
    if not hmac.compare_digest(story_token(settings, row, index), token):
        return None
    try:
        path = storage.resolve(settings, str(row.stories[index]["uri"]))
    except storage.StorageError:
        return None
    return path if path.exists() else None


# --- guide and download -------------------------------------------------------------


def guide(channel: Channel, items: list[InstagramHighlight], is_live: bool) -> list[str]:
    """Steps in the Instagram app (German, for the dashboard).

    Instagram shows the most recently created highlight on the left, so they are
    created from the last to the first."""
    order = list(reversed(items))
    names = " → ".join(f"„{r.title}“" for r in order)
    first = (
        "Auf „Stories veröffentlichen“ tippen. Die Engine stellt alle Stories nacheinander "
        "online; sie sind 24 Stunden sichtbar und landen danach automatisch im Archiv."
        if is_live
        else "Stories auf dein Handy laden (ZIP oder einzeln) und in der Instagram-App als "
        "Story posten, in der Reihenfolge der Dateinamen. Die Engine kann sie erst im "
        "Live-Modus selbst veröffentlichen."
    )
    return [
        first,
        "In der Instagram-App: Profil öffnen und unter der Bio auf „+ Neu“ tippen.",
        f"Die Highlights in dieser Reihenfolge anlegen: {names}. Instagram setzt das zuletzt "
        "angelegte nach links, so steht „Start“ am Ende ganz vorne.",
        "Für jedes Highlight die passenden Stories antippen (erkennbar am Namen oben), "
        "„Weiter“, den Namen von hier eintragen und „Hinzufügen“.",
        "Das Titelbild passt automatisch: die erste Story trägt das Symbol genau in der "
        "Mitte. Falls nicht: Highlight lange drücken → „Highlight bearbeiten“ → "
        "„Titelbild bearbeiten“ → Galerie → das heruntergeladene Cover wählen.",
    ]


def safe_name(text: str) -> str:
    keep = "".join(c if c.isalnum() or c in " -_" else "" for c in text).strip()
    return keep.replace(" ", "-") or "highlight"


def zip_bytes(settings: Settings, items: list[InstagramHighlight]) -> bytes:
    """Covers and stories, named in posting order (1-Start-story-1.jpg, ...)."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for i, row in enumerate(items, start=1):
            base = f"{i}-{safe_name(row.title)}"
            if row.cover_uri:
                zf.writestr(
                    f"{base}-cover.png", storage.resolve(settings, row.cover_uri).read_bytes()
                )
            for n, s in enumerate(row.stories or [], start=1):
                zf.writestr(
                    f"{base}-story-{n}.jpg", storage.resolve(settings, str(s["uri"])).read_bytes()
                )
    return buf.getvalue()


def instagram_channels(session: Session) -> list[Channel]:
    """Real Instagram channels (placeholders of a new topic area are left out)."""
    return [
        c
        for c in session.scalars(
            select(Channel)
            .where(Channel.platform.has(code=PlatformCode.INSTAGRAM))
            .order_by(Channel.id)
        )
        if not (c.strategy or {}).get("placeholder") and c.platform.is_enabled
    ]
