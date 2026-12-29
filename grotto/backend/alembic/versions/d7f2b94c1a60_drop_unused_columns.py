"""Drop columns nothing uses

`users.is_superuser` and `users.email_verified` decided nothing: only `role`
grants admin rights. `requests.seasons` was always empty on new requests.

Revision ID: d7f2b94c1a60
Revises: c3a8e5b71f42
Create Date: 2026-12-29 00:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "d7f2b94c1a60"
down_revision: str | None = "c3a8e5b71f42"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.drop_column("users", "is_superuser")
    op.drop_column("users", "email_verified")
    op.drop_column("requests", "seasons")


def downgrade() -> None:
    """The old values don't come back: rows get false, false and an empty list."""
    for name in ("is_superuser", "email_verified"):
        op.add_column("users", sa.Column(name, sa.Boolean(), server_default=sa.false()))
    op.add_column(
        "requests", sa.Column("seasons", sa.JSON(), nullable=False, server_default="[]")
    )
