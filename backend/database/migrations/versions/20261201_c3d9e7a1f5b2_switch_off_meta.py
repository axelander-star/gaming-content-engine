"""switch off Instagram and Facebook (Meta banned the accounts, 01.12.2026)

The code stays; the operator can switch them on again under Einstellungen.

Revision ID: c3d9e7a1f5b2
Revises: 68717b5114bf
Create Date: 2026-12-01 16:00:00
"""

from collections.abc import Sequence

from alembic import op

revision: str = "c3d9e7a1f5b2"
down_revision: str | None = "68717b5114bf"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("UPDATE platforms SET is_enabled = false WHERE code IN ('instagram', 'facebook')")


def downgrade() -> None:
    op.execute("UPDATE platforms SET is_enabled = true WHERE code IN ('instagram', 'facebook')")
