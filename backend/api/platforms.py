"""Platforms the engine works with; Instagram/Facebook can be switched off (Meta ban)."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, ConfigDict
from sqlalchemy import func, select

from api.deps import Admin, DbSession, Viewer, csrf_protect
from core.enums import PlatformCode
from models.channels import Channel, Platform
from services import audit

router = APIRouter(prefix="/platforms", tags=["platforms"], dependencies=[Depends(csrf_protect)])


class PlatformOut(BaseModel):
    code: PlatformCode
    name: str
    enabled: bool
    paused: bool
    channels: int


def _list(db: DbSession) -> list[PlatformOut]:
    counts: dict[int, int] = {
        pid: n
        for pid, n in db.execute(
            select(Channel.platform_id, func.count(Channel.id)).group_by(Channel.platform_id)
        )
    }
    return [
        PlatformOut(
            code=p.code,
            name=p.name,
            enabled=p.is_enabled,
            paused=p.is_paused,
            channels=counts.get(p.id, 0),
        )
        for p in db.scalars(select(Platform).order_by(Platform.id))
    ]


@router.get("", response_model=list[PlatformOut])
def list_platforms(_: Viewer, db: DbSession) -> list[PlatformOut]:
    return _list(db)


class SwitchIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: bool


@router.patch("/{code}", response_model=list[PlatformOut])
def switch_platform(
    code: PlatformCode, body: SwitchIn, user: Admin, db: DbSession
) -> list[PlatformOut]:
    plat = db.scalar(select(Platform).where(Platform.code == code))
    if plat is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Plattform nicht gefunden")
    before = plat.is_enabled
    plat.is_enabled = body.enabled
    audit.record(db, "platform.switched", user_id=user.id, entity_type="platforms",
                 entity_id=plat.id, before={"enabled": before},
                 after={"enabled": body.enabled})  # fmt: skip
    db.commit()
    return _list(db)
