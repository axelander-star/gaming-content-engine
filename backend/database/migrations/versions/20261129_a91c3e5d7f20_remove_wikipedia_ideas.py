"""remove the banal ideas of the first public-source run

Revision ID: a91c3e5d7f20
Revises: fabfa91789f8
Create Date: 2026-11-29 15:00:00

Data only. For a few minutes on 29.11.2026 the research read Wikipedia ("on this
day", most read) and the idea lab drafted evergreen ideas from the area
description. The operator rejected both as banal; the research now reads trend
sources (Google Trends, YouTube charts, Twitch). This removes:

* ideas that are still *new*, not used by a production or series, created on
  29.11.2026 and not based on trend data (no "Trenddaten" in the reasoning);
* the Wikipedia research items, so they never come back as material.

Accepted or rejected ideas stay. Downgrade does nothing (the rows are gone).
"""

from collections.abc import Sequence

from alembic import op

revision: str = 'a91c3e5d7f20'
down_revision: str | None = 'fabfa91789f8'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_STATEMENTS = (
    """
    DELETE FROM ideas i
     WHERE i.status = 'new'
       AND i.created_at >= '2026-11-29 00:00:00+00'
       AND i.reasoning NOT LIKE '%Trenddaten%'
       AND NOT EXISTS (SELECT 1 FROM own_productions o WHERE o.idea_id = i.id)
       AND NOT EXISTS (SELECT 1 FROM production_series s WHERE s.idea_id = i.id)
    """,
    "DELETE FROM research_items WHERE url LIKE 'https://%.wikipedia.org/%'",
)


def upgrade() -> None:
    for statement in _STATEMENTS:
        op.execute(statement)


def downgrade() -> None:
    pass
