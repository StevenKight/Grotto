"""Remember when to follow up a season search

Revision ID: b9d4f6a21c73
Revises: a7c3e9d1b524
Create Date: 2026-12-23 00:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "b9d4f6a21c73"
down_revision: str | None = "a7c3e9d1b524"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("requests", sa.Column("episode_search_at", sa.DateTime(), nullable=True))


def downgrade() -> None:
    op.drop_column("requests", "episode_search_at")
