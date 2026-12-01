"""Switching a platform off (Meta ban, 01.12.2026): no posts, no plans, no calls."""

from __future__ import annotations

from collections.abc import Callable

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from agents.publishing_strategy import bounds_for, publish_block
from core.config import get_settings
from core.enums import PlatformCode, UserRole
from models import User
from models.channels import Platform
from models.projects import ContentProject
from services import accounts, approval, autopilot, channel_setup
from tests.conftest import login
from tests.integration.test_approval import make_channel

pytestmark = pytest.mark.integration


@pytest.fixture
def area(db: Session) -> ContentProject:
    from services.seed import seed_base_data

    seed_base_data(db, demo_channels=False)
    project = ContentProject(slug="fakten", name="Fakten", languages=["de"])
    db.add(project)
    db.flush()
    return project


def test_switched_off_platform_gets_nothing(db: Session, area: ContentProject) -> None:
    yt = make_channel(db, area, PlatformCode.YOUTUBE)
    ig = make_channel(db, area, PlatformCode.INSTAGRAM)
    meta = db.scalar(select(Platform).where(Platform.code == PlatformCode.INSTAGRAM))
    assert meta is not None
    meta.is_enabled = False
    db.flush()

    assert [c.id for c in autopilot.channels_of(db, area.id)] == [yt.id]
    assert bounds_for(db, ig).paused and not bounds_for(db, yt).paused
    block = publish_block(db, get_settings(), ig)
    assert block is not None and "abgeschaltet" in block
    plats = {s.platform for s in channel_setup.coverage(db, area).slots}
    assert PlatformCode.INSTAGRAM not in plats
    assert PlatformCode.INSTAGRAM not in channel_setup.enabled_targets(db)
    rows = {a.channel_id: a for a in accounts.overview(db, get_settings())}
    assert rows[ig.id].status == "switched_off"
    assert approval.RULES  # rules for Instagram stay: switching on again works


def test_admin_switches_platforms(
    api: TestClient, make_user: Callable[..., User], db: Session, area: ContentProject
) -> None:
    make_user("op@example.com", UserRole.OPERATOR)
    make_user("admin@example.com", UserRole.ADMIN)
    r = api.get("/api/platforms", headers=login(api, "op@example.com"))
    assert r.status_code == 200 and all(p["enabled"] for p in r.json())
    r = api.patch("/api/platforms/facebook", json={"enabled": False},
                  headers=login(api, "op@example.com"))  # fmt: skip
    assert r.status_code == 403
    admin = login(api, "admin@example.com")
    r = api.patch("/api/platforms/facebook", json={"enabled": False}, headers=admin)
    assert r.status_code == 200, r.text
    assert {p["code"]: p["enabled"] for p in r.json()}["facebook"] is False
    db.expire_all()
    fb = db.scalar(select(Platform).where(Platform.code == PlatformCode.FACEBOOK))
    assert fb is not None and fb.is_enabled is False


def test_young_channels_start_slowly_when_live(db: Session, area: ContentProject) -> None:
    from datetime import UTC, datetime, timedelta

    from agents.publishing_strategy import ramp_up_cap

    yt = make_channel(db, area, PlatformCode.YOUTUBE)
    yt.max_posts_per_day = 5
    db.flush()
    assert bounds_for(db, yt).max_posts == 5  # mock mode: no slow start
    assert bounds_for(db, yt, live=True).max_posts == 1
    assert ramp_up_cap(db, yt, datetime.now(UTC) + timedelta(days=31)) == 1  # no real post yet
