"""Instagram highlights per channel: proposal, pictures, publishing the stories."""

from __future__ import annotations

from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel, Field

from api.deps import Admin, AppSettings, DbSession, Viewer, csrf_protect
from models.channels import Channel
from models.highlights import InstagramHighlight
from services import ig_highlights, storage
from services.queue import enqueue_unique

router = APIRouter(
    prefix="/instagram-highlights", tags=["highlights"], dependencies=[Depends(csrf_protect)]
)


class StoryOut(BaseModel):
    index: int
    posted: bool
    posted_at: str | None


class HighlightOut(BaseModel):
    id: int
    position: int
    title: str
    symbol: str
    blurb: str
    status: str
    error: str | None
    posted_at: datetime | None
    stories: list[StoryOut]
    version: str


class PackageOut(BaseModel):
    channel_id: int
    channel_name: str
    language: str
    connected: bool
    live: bool
    highlights: list[HighlightOut]
    guide: list[str]
    title_max: int = ig_highlights.TITLE_MAX


class EditIn(BaseModel):
    title: str | None = Field(default=None, max_length=40)
    symbol: str | None = Field(default=None, max_length=12)
    blurb: str | None = Field(default=None, max_length=400)


class PublishOut(BaseModel):
    queued: int
    live: bool
    package: PackageOut


def _item(row: InstagramHighlight) -> HighlightOut:
    stories = row.stories or []
    return HighlightOut(
        id=row.id,
        position=row.position,
        title=row.title,
        symbol=row.symbol,
        blurb=row.blurb,
        status=row.status,
        error=row.error,
        posted_at=row.posted_at,
        stories=[
            StoryOut(index=i, posted=bool(s.get("media_id")), posted_at=s.get("posted_at"))
            for i, s in enumerate(stories)
        ],
        # changes whenever the pictures are drawn again (cache key for the images)
        version=(row.cover_uri or "")[-16:],
    )


def _package(db: DbSession, settings: AppSettings, channel: Channel) -> PackageOut:
    items = ig_highlights.ensure(db, settings, channel)
    is_live = ig_highlights.live(db, settings)
    return PackageOut(
        channel_id=channel.id,
        channel_name=channel.name,
        language=channel.language.value,
        connected=channel.auth_status.value == "authorized",
        live=is_live,
        highlights=[_item(r) for r in items],
        guide=ig_highlights.guide(channel, items, is_live),
    )


def _channel(db: DbSession, channel_id: int) -> Channel:
    channel = db.get(Channel, channel_id)
    if channel is None or not ig_highlights.is_instagram(channel):
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Instagram-Kanal nicht gefunden")
    return channel


def _row(db: DbSession, highlight_id: int) -> InstagramHighlight:
    row = db.get(InstagramHighlight, highlight_id)
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Highlight nicht gefunden")
    return row


@router.get("", response_model=list[PackageOut])
def list_packages(_: Viewer, db: DbSession, settings: AppSettings) -> list[PackageOut]:
    """Every Instagram channel with its highlights (prepared on first visit)."""
    out = [_package(db, settings, c) for c in ig_highlights.instagram_channels(db)]
    db.commit()
    return out


@router.post("/{channel_id}/regenerate", response_model=PackageOut)
def regenerate(channel_id: int, _: Admin, db: DbSession, settings: AppSettings) -> PackageOut:
    channel = _channel(db, channel_id)
    try:
        ig_highlights.regenerate(db, settings, channel)
    except ig_highlights.HighlightError as exc:
        raise HTTPException(422, detail=str(exc)) from exc
    out = _package(db, settings, channel)
    db.commit()
    return out


@router.patch("/items/{highlight_id}", response_model=PackageOut)
def edit(
    highlight_id: int, body: EditIn, _: Admin, db: DbSession, settings: AppSettings
) -> PackageOut:
    row = _row(db, highlight_id)
    try:
        ig_highlights.edit(db, settings, row, body.title, body.symbol, body.blurb)
    except ig_highlights.HighlightError as exc:
        raise HTTPException(422, detail=str(exc)) from exc
    out = _package(db, settings, _channel(db, row.channel_id))
    db.commit()
    return out


@router.post("/{channel_id}/publish", response_model=PublishOut)
def publish(channel_id: int, admin: Admin, db: DbSession, settings: AppSettings) -> PublishOut:
    """The operator's approval: publish the stories (simulated unless live)."""
    channel = _channel(db, channel_id)
    try:
        todo = ig_highlights.request_publish(db, settings, channel, admin.id)
    except ig_highlights.HighlightError as exc:
        raise HTTPException(422, detail=str(exc)) from exc
    db.commit()
    enqueue_unique(ig_highlights.publish_job, f"highlights-{channel.id}", channel.id)
    return PublishOut(
        queued=len(todo),
        live=ig_highlights.live(db, settings),
        package=_package(db, settings, channel),
    )


def _file(settings: AppSettings, uri: str | None, media: str, name: str) -> FileResponse:
    if not uri:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Kein Bild vorhanden")
    path = storage.resolve(settings, uri)
    if not path.exists():
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Bilddatei fehlt")
    return FileResponse(path, media_type=media, filename=name)


@router.get("/items/{highlight_id}/cover.png")
def cover(highlight_id: int, _: Viewer, db: DbSession, settings: AppSettings) -> FileResponse:
    row = _row(db, highlight_id)
    name = f"{row.position + 1}-{ig_highlights.safe_name(row.title)}-cover.png"
    return _file(settings, row.cover_uri, "image/png", name)


@router.get("/items/{highlight_id}/stories/{index}.jpg")
def story(
    highlight_id: int, index: int, _: Viewer, db: DbSession, settings: AppSettings
) -> FileResponse:
    row = _row(db, highlight_id)
    stories = row.stories or []
    if not 0 <= index < len(stories):
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Story nicht gefunden")
    name = f"{row.position + 1}-{ig_highlights.safe_name(row.title)}-story-{index + 1}.jpg"
    return _file(settings, str(stories[index]["uri"]), "image/jpeg", name)


@router.get("/{channel_id}/download.zip")
def download(channel_id: int, _: Viewer, db: DbSession, settings: AppSettings) -> Response:
    channel = _channel(db, channel_id)
    items = ig_highlights.ensure(db, settings, channel)
    db.commit()
    data = ig_highlights.zip_bytes(settings, items)
    name = f"highlights-{ig_highlights.safe_name(channel.name)}.zip"
    return Response(
        data,
        media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="{name}"'},
    )
