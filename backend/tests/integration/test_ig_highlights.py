"""Instagram highlights: proposal, pictures, approval and publishing of the stories.

Meta is never contacted: every HTTP call goes to an ``httpx.MockTransport``.
"""

from __future__ import annotations

import io
import zipfile
from collections.abc import Callable
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from PIL import Image
from sqlalchemy.orm import Session

from core.config import Settings, get_settings
from core.enums import UserRole
from models import User
from models.projects import ContentProject
from services import ig_highlights, meta, platform
from tests.conftest import login
from tests.integration.test_facebook_page import instagram
from tests.integration.test_publishing import FakeGoogle

pytestmark = pytest.mark.integration

G = meta.GRAPH


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> FakeGoogle:
    f = FakeGoogle()
    monkeypatch.setattr(platform, "TRANSPORT", httpx.MockTransport(f))
    return f


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return get_settings().model_copy(update={"media_root": str(tmp_path / "media")})


def live(settings: Settings) -> Settings:
    return settings.model_copy(update={"publishing_mode": "live", "emergency_stop": False})


def fake_video(_s: Settings, _jpeg: Path, out: Path) -> Path:
    out.write_bytes(b"mp4")
    return out


def _subtopics(db: Session, channel_project: int, subs: list[str]) -> None:
    project = db.get(ContentProject, channel_project)
    assert project is not None
    project.subtopics = subs
    db.flush()


def test_proposal_follows_the_topic_area(db: Session, settings: Settings) -> None:
    ig, _ = instagram(db, settings)
    _subtopics(
        db,
        ig.content_project_id,
        ["Krasse Fakten", "Wusstest du", "Kuriose Rekorde", "Gaming-Kurioses", "Top 5"],
    )

    items = ig_highlights.ensure(db, settings, ig)

    titles = [r.title for r in items]
    assert titles[0] == "Start" and titles[1:] == [
        "Krasse Fakten",
        "Wusstest du",
        "Kuriose Rekorde",
        "Gaming-Kurioses",
    ]
    assert [r.symbol for r in items] == ["★", "!", "?", "#1", "GG"]
    assert all(len(t) <= ig_highlights.TITLE_MAX for t in titles)
    assert "Schockfakten" in items[0].blurb
    # Start has a second story (follow), the others one each; all are drawn
    assert [len(r.stories) for r in items] == [2, 1, 1, 1, 1]
    from services import storage

    story = Image.open(storage.resolve(settings, items[1].stories[0]["uri"]))
    assert story.size == ig_highlights.STORY_SIZE and story.format == "JPEG"
    cover = Image.open(storage.resolve(settings, str(items[1].cover_uri)))
    assert cover.size == ig_highlights.COVER_SIZE
    # asking again returns the same set, nothing is drawn twice
    assert [r.id for r in ig_highlights.ensure(db, settings, ig)] == [r.id for r in items]


def test_fillers_when_the_area_has_few_subtopics(db: Session, settings: Settings) -> None:
    ig, _ = instagram(db, settings)
    _subtopics(db, ig.content_project_id, ["Krasse Fakten"])

    titles = [r.title for r in ig_highlights.ensure(db, settings, ig)]

    assert titles == ["Start", "Krasse Fakten", "Neu", "Best of", "Fragen"]


def test_short_title_and_symbols() -> None:
    assert ig_highlights.short_title("Kuriose Weltrekorde aus aller Welt") == "Kuriose"
    assert len(ig_highlights.short_title("Donaudampfschifffahrt")) == ig_highlights.TITLE_MAX
    assert ig_highlights.symbol_for("Top 10 Spiele") == "TOP"
    assert ig_highlights.symbol_for("Mode") == "MO"


def test_edit_draws_again_and_checks_the_length(db: Session, settings: Settings) -> None:
    ig, _ = instagram(db, settings)
    row = ig_highlights.ensure(db, settings, ig)[1]
    before = row.cover_uri

    ig_highlights.edit(db, settings, row, title="Fakten", symbol="!!")

    assert row.title == "Fakten" and row.cover_uri != before
    with pytest.raises(ig_highlights.HighlightError):
        ig_highlights.edit(db, settings, row, title="x" * 16)


def test_mock_mode_simulates_and_sends_nothing(
    db: Session, settings: Settings, fake: FakeGoogle
) -> None:
    ig, _ = instagram(db, settings)
    items = ig_highlights.request_publish(db, settings, ig, None)

    res = ig_highlights.publish_queued(db, settings, ig)

    assert res.simulated == sum(len(r.stories) for r in items) and res.posted == 0
    assert all(r.status == "simulated" for r in items)
    assert fake.requests == []
    with pytest.raises(ig_highlights.HighlightError, match="schon veröffentlicht"):
        ig_highlights.request_publish(db, settings, ig, None)


def test_live_publishes_each_story_as_video_story(
    db: Session, settings: Settings, fake: FakeGoogle, monkeypatch: pytest.MonkeyPatch
) -> None:
    s = live(settings)
    ig, _ = instagram(db, s)
    monkeypatch.setattr(ig_highlights, "story_video", fake_video)
    fake.on("GET", f"{G}/1784/content_publishing_limit", httpx.Response(200, json={"data": []}))
    fake.on(
        "POST",
        f"{G}/1784/media?",
        httpx.Response(200, json={"id": "C1", "uri": "https://rupload.facebook.com/x"}),
    )
    fake.on("POST", "https://rupload.facebook.com/x", httpx.Response(200, json={"success": True}))
    fake.on("GET", f"{G}/C1?", httpx.Response(200, json={"status_code": "FINISHED"}))
    fake.on("POST", f"{G}/1784/media_publish", httpx.Response(200, json={"id": "M1"}))
    fake.on("GET", f"{G}/M1?", httpx.Response(200, json={"permalink": None}))
    items = ig_highlights.request_publish(db, s, ig, None)

    res = ig_highlights.publish_queued(db, s, ig)

    total = sum(len(r.stories) for r in items)
    assert res.posted == total and res.failed is None
    containers = fake.sent("POST", f"{G}/1784/media?")
    assert len(containers) == total
    assert all(c.url.params["media_type"] == "STORIES" for c in containers)
    assert all("caption" not in c.url.params for c in containers)
    assert all(r.status == "posted" for r in items)


def test_live_failure_keeps_what_is_out_and_stops(
    db: Session, settings: Settings, fake: FakeGoogle, monkeypatch: pytest.MonkeyPatch
) -> None:
    s = live(settings)
    ig, _ = instagram(db, s)
    monkeypatch.setattr(ig_highlights, "story_video", fake_video)
    fake.on("GET", f"{G}/1784/content_publishing_limit", httpx.Response(200, json={"data": []}))
    fake.on(
        "POST",
        f"{G}/1784/media?",
        httpx.Response(400, json={"error": {"message": "kaputt", "code": 100}}),
    )
    items = ig_highlights.request_publish(db, s, ig, None)

    res = ig_highlights.publish_queued(db, s, ig)

    assert res.failed and items[0].status == "failed" and items[0].error
    assert all(r.status == "draft" for r in items[1:])


def test_paused_channel_only_blocks_live(db: Session, settings: Settings) -> None:
    ig, _ = instagram(db, settings)
    ig.is_paused = True
    assert ig_highlights.request_publish(db, settings, ig, None)  # mock: simulation is fine
    with pytest.raises(ig_highlights.HighlightError, match="pausiert"):
        ig_highlights.request_publish(db, live(settings), ig, None)
    res = ig_highlights.publish_queued(db, live(settings), ig)
    assert res.failed and res.posted == 0
    assert all(r.status == "draft" for r in ig_highlights.rows(db, ig))


def test_live_needs_a_connected_account(db: Session, settings: Settings) -> None:
    s = live(settings)
    ig, _ = instagram(db, s, scopes=[])

    with pytest.raises(ig_highlights.HighlightError, match="Veröffentlichungsrecht"):
        ig_highlights.request_publish(db, s, ig, None)


def test_guide_creates_highlights_from_right_to_left(db: Session, settings: Settings) -> None:
    ig, _ = instagram(db, settings)
    items = ig_highlights.ensure(db, settings, ig)

    steps = ig_highlights.guide(ig, items, is_live=False)

    order = steps[2]
    assert order.index(f"„{items[-1].title}“") < order.index("„Start“")
    assert "Live-Modus" in steps[0]


def test_api_lists_edits_downloads_and_publishes(
    db: Session,
    settings: Settings,
    api: TestClient,
    make_user: Callable[..., User],
) -> None:
    api.app.dependency_overrides[get_settings] = lambda: settings  # type: ignore[attr-defined]
    ig, _ = instagram(db, settings)
    make_user("admin@example.com", UserRole.ADMIN)
    db.commit()
    h = login(api, "admin@example.com")

    res = api.get("/api/instagram-highlights", headers=h)
    assert res.status_code == 200, res.text
    pkg = next(p for p in res.json() if p["channel_id"] == ig.id)
    assert pkg["highlights"][0]["title"] == "Start" and pkg["live"] is False
    first = pkg["highlights"][1]

    res = api.patch(
        f"/api/instagram-highlights/items/{first['id']}", json={"title": "Fakten"}, headers=h
    )
    assert res.status_code == 200 and res.json()["highlights"][1]["title"] == "Fakten"
    res = api.patch(
        f"/api/instagram-highlights/items/{first['id']}", json={"title": "x" * 20}, headers=h
    )
    assert res.status_code == 422

    assert api.get(f"/api/instagram-highlights/items/{first['id']}/cover.png").status_code == 200
    story = api.get(f"/api/instagram-highlights/items/{first['id']}/stories/0.jpg")
    assert story.status_code == 200 and story.headers["content-type"] == "image/jpeg"
    zipped = api.get(f"/api/instagram-highlights/{ig.id}/download.zip")
    names = zipfile.ZipFile(io.BytesIO(zipped.content)).namelist()
    assert "1-Start-cover.png" in names and "1-Start-story-2.jpg" in names

    res = api.post(f"/api/instagram-highlights/{ig.id}/publish", headers=h)
    assert res.status_code == 200, res.text
    assert res.json()["queued"] == len(pkg["highlights"]) and res.json()["live"] is False
    assert all(x["status"] == "queued" for x in res.json()["package"]["highlights"])


def test_viewer_cannot_publish(
    db: Session, settings: Settings, api: TestClient, make_user: Callable[..., User]
) -> None:
    api.app.dependency_overrides[get_settings] = lambda: settings  # type: ignore[attr-defined]
    ig, _ = instagram(db, settings)
    make_user("viewer@example.com", UserRole.VIEWER)
    db.commit()
    h = login(api, "viewer@example.com")

    assert api.post(f"/api/instagram-highlights/{ig.id}/publish", headers=h).status_code == 403


def test_story_video_is_a_short_vertical_mp4(settings: Settings, tmp_path: Path) -> None:
    import shutil
    import subprocess

    if shutil.which(settings.ffmpeg_bin) is None:
        pytest.skip("ffmpeg not installed")
    jpeg = tmp_path / "s.jpg"
    jpeg.write_bytes(
        ig_highlights.intro_story("Start", "★", "Hallo", "@x", ((10, 120, 60), (5, 60, 30)), "x")
    )

    out = ig_highlights.story_video(settings, jpeg, tmp_path / "s.mp4")

    probe = subprocess.run(  # noqa: S603
        [  # noqa: S607
            "ffprobe",
            "-v",
            "error",
            "-show_entries",
            "stream=codec_name,width,height",
            "-of",
            "csv=p=0",
            str(out),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    assert "h264,1080,1920" in probe.stdout and "aac" in probe.stdout


def test_live_with_links_host_sends_pictures_via_image_url(
    db: Session, settings: Settings, fake: FakeGoogle, api: TestClient
) -> None:
    """Regression 29.11.2026: the video upload to rupload.facebook.com failed five times;
    with the public links host Meta fetches the JPEG itself."""
    s = live(settings).model_copy(update={"public_links_base_url": "https://links.example"})
    api.app.dependency_overrides[get_settings] = lambda: s  # type: ignore[attr-defined]
    ig, _ = instagram(db, s)
    items = ig_highlights.request_publish(db, s, ig, None)
    db.commit()
    url = ig_highlights.public_story_url(s, items[0], 0)
    assert url is not None and url.startswith("https://links.example/hl/")
    # while queued Meta can fetch the picture without login; a wrong token gets nothing
    path = url.removeprefix("https://links.example")
    assert api.get(f"/api/public{path}").headers["content-type"] == "image/jpeg"
    assert api.get(f"/api/public{path[:-6]}000.jpg").status_code == 404
    fake.on("POST", f"{G}/1784/media?", httpx.Response(200, json={"id": "C1"}))
    fake.on("GET", f"{G}/C1?", httpx.Response(200, json={"status_code": "FINISHED"}))
    fake.on("POST", f"{G}/1784/media_publish", httpx.Response(200, json={"id": "M1"}))

    res = ig_highlights.publish_queued(db, s, ig)

    assert res.failed is None and res.posted == sum(len(r.stories) for r in items)
    containers = fake.sent("POST", f"{G}/1784/media?")
    assert all(
        c.url.params["image_url"].startswith("https://links.example/hl/") for c in containers
    )
    assert fake.sent("POST", "https://rupload.facebook.com") == []
    # once out, the address is closed again
    assert api.get(f"/api/public{path}").status_code == 404


def test_upload_failure_names_the_last_answer(
    db: Session, settings: Settings, fake: FakeGoogle, monkeypatch: pytest.MonkeyPatch
) -> None:
    s = live(settings)
    ig, _ = instagram(db, s)
    monkeypatch.setattr(ig_highlights, "story_video", fake_video)
    monkeypatch.setattr("time.sleep", lambda _s: None)
    fake.on("GET", f"{G}/1784/content_publishing_limit", httpx.Response(200, json={"data": []}))
    fake.on(
        "POST",
        f"{G}/1784/media?",
        httpx.Response(200, json={"id": "C1", "uri": "https://rupload.facebook.com/x"}),
    )
    fake.on("POST", "https://rupload.facebook.com/x", httpx.Response(503, text="busy"))
    ig_highlights.request_publish(db, s, ig, None)

    res = ig_highlights.publish_queued(db, s, ig)

    assert res.failed and "HTTP 503: busy" in res.failed
