"""Drop the password reset tokens

No email was ever sent with one, so nobody could use them. A password is set
with ``python manage.py set-password`` instead.

Revision ID: d4b7e1a95c36
Revises: c5d9e2f7a103
Create Date: 2026-12-22 00:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "d4b7e1a95c36"
down_revision: str | None = "c5d9e2f7a103"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.drop_constraint("uq_users_reset_token_hash", "users", type_="unique")
    op.drop_column("users", "reset_token_expires_at")
    op.drop_column("users", "reset_token_hash")


def downgrade() -> None:
    op.add_column("users", sa.Column("reset_token_hash", sa.String(), nullable=True))
    op.add_column("users", sa.Column("reset_token_expires_at", sa.DateTime(), nullable=True))
    op.create_unique_constraint("uq_users_reset_token_hash", "users", ["reset_token_hash"])
