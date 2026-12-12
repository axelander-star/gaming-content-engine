"""Production autopilot (agent 28): status per topic area, switch and "run now"."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, ConfigDict
from redis import Redis
from sqlalchemy import select

from api.deps import AppSettings, DbSession, Operator, Viewer, csrf_protect
from app import piper_voices
from models.control import AgentDecision
from models.projects import ContentProject
from services import agent_control, audit, autopilot
from services.controls import effective_controls
from services.orchestrator import submit
from services.queue import get_redis

router = APIRouter(prefix="/autopilot", tags=["autopilot"], dependencies=[Depends(csrf_protect)])


class AreaOut(BaseModel):
    project_id: int
    project: str
    enabled: bool
    active: bool
    channels: int
    languages: list[str]
    per_day: int
    stock: int
    productions: dict[str, int]
    series: int


class VoicesOut(BaseModel):
    missing: list[str]
    loading: bool
    last_error: str | None
    last_attempt_at: str | None


def voices_status(settings: AppSettings) -> VoicesOut:
    last = piper_voices.last_attempt(settings)
    return VoicesOut(
        missing=piper_voices.missing(settings),
        loading=piper_voices.is_running(),
        last_error=last.get("error"),
        last_attempt_at=last.get("at"),
    )


class AutopilotOut(BaseModel):
    areas: list[AreaOut]
    #: Why the autopilot cannot produce right now (empty = it can).
    blockers: list[str]
    auto_publish: bool
    buffer_days: int
    last_run_at: datetime | None
    last_summary: str | None
    last_report: dict[str, Any]
    #: Piper voices: missing names, a load running, outcome of the last attempt.
    voices: VoicesOut


@router.get("", response_model=AutopilotOut)
def get_autopilot(_: Viewer, db: DbSession, settings: AppSettings) -> AutopilotOut:
    last = db.scalar(
        select(AgentDecision)
        .where(AgentDecision.agent_name == "production_autopilot")
        .order_by(AgentDecision.id.desc())
        .limit(1)
    )
    return AutopilotOut(
        areas=[AreaOut(**a) for a in autopilot.status(db, settings)],
        blockers=autopilot.blockers(db, settings),
        auto_publish=effective_controls(db, settings).auto_publish_enabled,
        buffer_days=settings.autopilot_buffer_days,
        last_run_at=last.created_at if last else None,
        last_summary=last.reasoning if last else None,
        last_report=last.decision if last else {},
        voices=voices_status(settings),
    )


class SwitchIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: bool


@router.patch("/{project_id}", response_model=AutopilotOut)
def switch_autopilot(
    project_id: int, body: SwitchIn, user: Operator, db: DbSession, settings: AppSettings
) -> AutopilotOut:
    project = db.get(ContentProject, project_id)
    if project is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Themenbereich nicht gefunden")
    before = project.production_autopilot
    project.production_autopilot = body.enabled
    audit.record(db, "autopilot.switched", user_id=user.id, entity_type="content_projects",
                 entity_id=project.id, before={"enabled": before},
                 after={"enabled": body.enabled})  # fmt: skip
    db.commit()
    return get_autopilot(user, db, settings)


@router.post("/run")
def run_now(
    user: Operator,
    db: DbSession,
    settings: AppSettings,
    redis: Annotated[Redis, Depends(get_redis)],
) -> dict[str, str]:
    if effective_controls(db, settings).emergency_stop:
        raise HTTPException(status.HTTP_409_CONFLICT, detail="Not-Aus ist aktiv")
    if not agent_control.is_enabled(db, "production_autopilot"):
        raise HTTPException(status.HTTP_409_CONFLICT, detail="Agent pausiert: production_autopilot")
    job = submit("production_autopilot", {}, priority=True, connection=redis)
    audit.record(db, "autopilot.run_manual", user_id=user.id, entity_type="agents",
                 after={"job": job.id})  # fmt: skip
    db.commit()
    return {"job": job.id}


@router.post("/voices", response_model=VoicesOut)
def load_voices(user: Operator, db: DbSession, settings: AppSettings) -> VoicesOut:
    """Load the missing Piper voices now (in the background, about 1 to 3 minutes)."""
    started = piper_voices.start_background(settings)
    audit.record(db, "autopilot.voices_load", user_id=user.id, entity_type="agents",
                 after={"started": started})  # fmt: skip
    db.commit()
    return voices_status(settings)
