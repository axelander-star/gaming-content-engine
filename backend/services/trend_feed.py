"""Trend sources for the idea lab: what gets views right now, per language.

The idea lab should pitch topics that already pull an audience in the area's
country, not random facts. Each source turns its numbers into a reach value
("heat", 0–100) that ranks the ideas:

* YouTube charts (Data API v3 ``videos.list chart=mostPopular``, 1 quota unit
  per call): the area's category and the overall chart of Germany (``de``) or
  the USA (``en``). Heat from views per hour since upload. Needs
  ``YOUTUBE_API_KEY``.
* Twitch live streams in the area's language (Helix ``GET /streams?language=``,
  app token): viewers summed per category. Heat relative to the strongest
  category. Only for gaming and entertainment areas. Needs ``TWITCH_CLIENT_ID``
  and ``TWITCH_CLIENT_SECRET``.
* Google Trends "trending now" of the country (public RSS
  ``https://trends.google.com/trending/rss?geo=DE``): what people search for
  today, with approximate search volume and the news behind it. Free, no key.

Everything is read-only and free. A source without credentials is skipped
silently; errors are reported per source and never stop the run.
"""

from __future__ import annotations

import logging
import math
import re
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

import httpx
from defusedxml import ElementTree as SafeET

from core.config import Settings
from models.projects import ContentProject
from services import competitors, quota, research
from services.research import FeedEntry, FeedError, clean_text
from services.sources.base import QuotaExceededError, SourceResult
from services.sources.live import RateLimitedError, TwitchSource, describe_error

log = logging.getLogger("trend_feed")

GOOGLE_TRENDS = "https://trends.google.com/trending/rss?geo={geo}"
COUNTRY = {"de": "DE", "en": "US"}
COUNTRY_NAMES = {"DE": "Deutschland", "US": "USA"}
CHART_SIZE = 50
TWITCH_STREAMS = 100
TWITCH_CATEGORIES = 8
#: YouTube categories for which Twitch live numbers make sense
TWITCH_FOR = ("20", "24", "23")

#: Replaced by tests with ``httpx.MockTransport``; ``None`` = real network.
TRANSPORT: httpx.BaseTransport | None = None


def _n(value: float) -> str:
    return f"{round(value):,}".replace(",", ".")


def youtube_heat(views_per_hour: float) -> int:
    """100 views/h → 60, 1.000 → 75, 10.000 → 90, from ~46.000 → 100."""
    return max(0, min(100, round(30 + 15 * math.log10(max(views_per_hour, 1)))))


def search_heat(volume: int) -> int:
    """Google Trends search volume: 1.000+ → 66, 10.000+ → 78, 100.000+ → 90."""
    return max(0, min(100, round(30 + 12 * math.log10(max(volume, 1)))))


def _int(value: Any) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _time(value: Any) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


# --- YouTube ---------------------------------------------------------------------------


def youtube_entries(
    http: httpx.Client,
    settings: Settings,
    redis: Any,
    category: str | None,
    lang: str,
    now: datetime,
    errors: list[str],
) -> list[FeedEntry]:
    if not settings.youtube_api_key.get_secret_value():
        return []
    from services.topic_suggest import CATEGORIES

    region = COUNTRY.get(lang, "DE")
    seen: dict[str, FeedEntry] = {}
    for cat in [category, None] if category else [None]:
        params: dict[str, Any] = {
            "part": "snippet,statistics",
            "chart": "mostPopular",
            "regionCode": region,
            "maxResults": CHART_SIZE,
        }
        if cat:
            params["videoCategoryId"] = cat
        label = CATEGORIES.get(cat or "", "gesamt")
        try:
            if redis is not None:
                quota.consume(redis, "youtube", 1, settings.youtube_daily_quota_units)
            data = competitors._get(http, settings, "videos", **params)
        except QuotaExceededError:
            errors.append("YouTube: Tageskontingent erreicht")
            break
        except (competitors.RadarError, httpx.HTTPError, ValueError) as exc:
            if "404" not in str(exc):  # some categories have no chart in some regions
                errors.append(f"YouTube-Charts {region}/{label}: {exc}"[:200])
            continue
        for video in data.get("items") or []:
            if not isinstance(video, dict) or not video.get("id"):
                continue
            snippet = video.get("snippet") or {}
            stats = video.get("statistics") or {}
            published = _time(snippet.get("publishedAt"))
            views = _int(stats.get("viewCount"))
            hours = max(1.0, (now - published).total_seconds() / 3600) if published else 24.0
            vph = views / hours
            title = clean_text(str(snippet.get("title") or ""), 300)
            if not title:
                continue
            vid = str(video["id"])
            summary = clean_text(
                f"Kanal {snippet.get('channelTitle') or '?'} · {_n(views)} Aufrufe · "
                f"{_n(vph)} pro Stunde · {_n(_int(stats.get('likeCount')))} Likes · "
                f"{_n(_int(stats.get('commentCount')))} Kommentare. "
                + str(snippet.get("description") or "")[:400],
                research.MAX_SUMMARY,
            )
            entry = FeedEntry(
                guid=f"yt:{region}:{vid}",
                title=f"YouTube-Trend {COUNTRY_NAMES.get(region, region)} ({label}): {title}",
                url=f"https://www.youtube.com/watch?v={vid}",
                summary=summary,
                published_at=published,
                heat=youtube_heat(vph),
            )
            if vid not in seen or (entry.heat or 0) > (seen[vid].heat or 0):
                seen[vid] = entry
    return sorted(seen.values(), key=lambda e: e.heat or 0, reverse=True)[: research.TREND_ITEMS]


# --- Twitch ----------------------------------------------------------------------------


def twitch_entries(
    http: httpx.Client, settings: Settings, redis: Any, lang: str, now: datetime, errors: list[str]
) -> list[FeedEntry]:
    if redis is None or not (
        settings.twitch_client_id and settings.twitch_client_secret.get_secret_value()
    ):
        return []
    source = TwitchSource(settings, redis, http)
    try:
        headers = source._headers(SourceResult("twitch"))
        streams = source._get("/streams", headers, language=lang, first=TWITCH_STREAMS)
    except (httpx.HTTPError, KeyError, ValueError, QuotaExceededError, RateLimitedError) as exc:
        errors.append(f"Twitch: {describe_error(exc)}")
        return []
    games: dict[str, dict[str, Any]] = {}
    for stream in streams:
        if not isinstance(stream, dict):
            continue
        game = str(stream.get("game_name") or "").strip()
        if not game:
            continue
        viewers = _int(stream.get("viewer_count"))
        row = games.setdefault(game, {"viewers": 0, "streams": 0, "top": None, "top_v": -1})
        row["viewers"] += viewers
        row["streams"] += 1
        if viewers > row["top_v"]:
            row["top_v"], row["top"] = viewers, stream
    ranked = sorted(games.items(), key=lambda kv: kv[1]["viewers"], reverse=True)
    if not ranked:
        return []
    best = max(1, ranked[0][1]["viewers"])
    label = "deutschsprachig" if lang == "de" else "englischsprachig"
    entries: list[FeedEntry] = []
    for game, row in ranked[:TWITCH_CATEGORIES]:
        top = row["top"] or {}
        top_title = clean_text(str(top.get("title") or ""), 200) or "–"
        login = re.sub(r"[^A-Za-z0-9_]", "", str(top.get("user_login") or ""))
        entries.append(
            FeedEntry(
                guid=f"twitch:{lang}:{now:%Y-%m-%d}:{game}",
                title=(
                    f"Twitch live ({label}): {game} mit {_n(row['viewers'])} Zuschauern "
                    f"in {row['streams']} Streams"
                ),
                url=f"https://www.twitch.tv/{login}" if login else None,
                summary=(
                    f"Stärkster Stream: {top.get('user_name') or '?'} mit "
                    f"{_n(row['top_v'])} Zuschauern, Titel „{top_title}“."
                ),
                published_at=now,
                heat=round(50 + 45 * row["viewers"] / best),
            )
        )
    return entries


# --- Google Trends ---------------------------------------------------------------------


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def parse_google_trends(data: bytes, geo: str) -> list[FeedEntry]:
    """Google Trends "trending now" RSS: search term, volume and the news behind it."""
    try:
        root = SafeET.fromstring(data)
    except Exception as exc:  # defusedxml raises its own errors for forbidden constructs
        raise FeedError(f"Kein gültiger Feed ({type(exc).__name__})") from None
    entries: list[FeedEntry] = []
    for item in root.iter("item"):
        title = clean_text(item.findtext("title"), 200)
        if not title:
            continue
        volume, news, link = 0, [], None
        for child in item:
            name = _local(child.tag)
            if name == "approx_traffic":
                volume = _int(re.sub(r"[^0-9]", "", child.text or ""))
            elif name == "news_item":
                for sub in child:
                    if _local(sub.tag) == "news_item_title" and sub.text:
                        news.append(clean_text(sub.text, 200) or "")
                    elif _local(sub.tag) == "news_item_url" and sub.text and link is None:
                        link = research._safe_url(sub.text)
        published = research._date(item.findtext("pubDate"))
        day = f"{published:%Y-%m-%d}" if published else "?"
        country = COUNTRY_NAMES.get(geo, geo)
        entries.append(
            FeedEntry(
                guid=f"gtrends:{geo}:{day}:{title.lower()}",
                title=(
                    f"Google-Suchtrend {country}: „{title}“"
                    + (f" ({_n(volume)}+ Suchen)" if volume else "")
                ),
                url=link,
                summary=("Dazu in den Nachrichten: " + " | ".join(n for n in news if n)[:800])
                if news
                else None,
                published_at=published,
                heat=search_heat(volume) if volume else 55,
            )
        )
    return sorted(entries, key=lambda e: e.heat or 0, reverse=True)[: research.TREND_ITEMS]


# --- all sources -----------------------------------------------------------------------


def collect(
    settings: Settings,
    project: ContentProject,
    lang: str,
    now: datetime,
    errors: list[str],
    redis: Any = None,
) -> list[list[FeedEntry]]:
    """Trend entries of all sources for one area (one list per source)."""
    from services.topic_suggest import category_for

    subtopics = [str(s) for s in project.subtopics or []]
    # the area's own name decides first ("Unterhaltung" with a gaming sub-topic stays
    # entertainment), the sub-topics only when the name says nothing
    category = category_for(project.name, []) or category_for(project.name, subtopics)
    out: list[list[FeedEntry]] = []
    geo = COUNTRY.get(lang, "DE")
    try:
        out.append(
            parse_google_trends(research.fetcher(GOOGLE_TRENDS.format(geo=geo), settings), geo)
        )
    except FeedError as exc:
        errors.append(f"Google Trends: {exc}")
    jobs: list[Callable[[httpx.Client], list[FeedEntry]]] = [
        lambda http: youtube_entries(http, settings, redis, category, lang, now, errors)
    ]
    if category in TWITCH_FOR:
        jobs.append(lambda http: twitch_entries(http, settings, redis, lang, now, errors))
    with httpx.Client(timeout=settings.http_timeout_s, transport=TRANSPORT) as http:
        for job in jobs:
            try:
                out.append(job(http))
            except Exception as exc:  # one broken source must not stop the research run
                log.warning("trend source failed: %s", type(exc).__name__)
                errors.append(f"Trendquelle: {type(exc).__name__}")
    return out
