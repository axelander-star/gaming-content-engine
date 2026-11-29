"""Instagram story highlights prepared for a channel.

The Instagram Graph API can publish stories but has no endpoint for highlights or
their covers. The engine therefore prepares a full set per Instagram channel:
names, cover pictures and the stories that fill each highlight. After the
operator's approval it publishes the stories; the operator then sorts them into
highlights in the app (a short guide is shown in the dashboard).
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import DateTime, ForeignKey, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from database.base import Base, IdMixin, TimestampMixin


class InstagramHighlight(IdMixin, TimestampMixin, Base):
    __tablename__ = "instagram_highlights"
    __table_args__ = (UniqueConstraint("channel_id", "position", name="uq_highlight_position"),)

    channel_id: Mapped[int] = mapped_column(
        ForeignKey("channels.id", ondelete="CASCADE"), index=True
    )
    #: Order on the profile, from the left (0 = first circle).
    position: Mapped[int] = mapped_column(Integer)
    #: Name under the circle (Instagram shows about 15 characters).
    title: Mapped[str] = mapped_column(String(40))
    #: Symbol in the middle of the cover (one glyph or a short word).
    symbol: Mapped[str] = mapped_column(String(12))
    #: One sentence that says what the highlight holds (on the first story).
    blurb: Mapped[str] = mapped_column(Text)
    #: Key the look is derived from (colours of the channel).
    look: Mapped[str] = mapped_column(String(120))
    cover_uri: Mapped[str | None] = mapped_column(String(500))
    #: ``[{"uri": "local://...jpg", "media_id": str | None, "posted_at": iso | None}]``
    stories: Mapped[list[Any]] = mapped_column(default=list, server_default="[]")
    #: draft, queued, posted, simulated or failed
    status: Mapped[str] = mapped_column(String(16), default="draft", server_default="draft")
    error: Mapped[str | None] = mapped_column(Text)
    posted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
