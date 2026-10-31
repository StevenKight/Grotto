"""Recent searches

Adds the one table the search start screen reads: the last few queries each
user finished, so the page has something to offer before anything is typed.

Revision ID: c92f5d7a4b16
Revises: b81d4a6c2f37
Create Date: 2026-10-30 00:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "c92f5d7a4b16"
down_revision: str | None = "b81d4a6c2f37"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "recent_searches",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("query", sa.String(), nullable=False),
        sa.Column(
            "searched_at", sa.DateTime(), server_default=sa.func.now(), nullable=False
        ),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(op.f("ix_recent_searches_id"), "recent_searches", ["id"], unique=False)
    op.create_index(
        op.f("ix_recent_searches_user_id"), "recent_searches", ["user_id"], unique=False
    )
    op.create_index(
        op.f("ix_recent_searches_searched_at"),
        "recent_searches",
        ["searched_at"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index(op.f("ix_recent_searches_searched_at"), table_name="recent_searches")
    op.drop_index(op.f("ix_recent_searches_user_id"), table_name="recent_searches")
    op.drop_index(op.f("ix_recent_searches_id"), table_name="recent_searches")
    op.drop_table("recent_searches")
