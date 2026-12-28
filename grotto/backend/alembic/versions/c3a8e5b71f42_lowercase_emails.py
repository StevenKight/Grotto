"""Store emails in lowercase

Revision ID: c3a8e5b71f42
Revises: b9d4f6a21c73
Create Date: 2026-12-27 00:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "c3a8e5b71f42"
down_revision: str | None = "b9d4f6a21c73"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # Lowercased here as the app does it: Postgres lower() depends on the locale.
    bind = op.get_bind()
    accounts: dict[str, list] = {}
    for user in bind.execute(sa.text("SELECT id, username, email FROM users ORDER BY id")):
        accounts.setdefault(user.email.lower(), []).append(user)

    clashes = [
        f"  id {user.id}, username {user.username!r}, email {user.email!r}"
        for group in accounts.values()
        if len(group) > 1
        for user in group
    ]
    if clashes:
        raise RuntimeError(
            "Not lowercasing emails: these accounts differ only by capitals.\n"
            + "\n".join(clashes)
            + "\nStop the API and wait ACCESS_TOKEN_EXPIRE_MINUTES, or a token one "
            "account still holds could open the other. Then give all but one of "
            "each another address with "
            "UPDATE users SET email = '<another address>' WHERE id = <id>, "
            "and start again."
        )

    changed = [
        {"id": user.id, "email": email}
        for email, (user,) in accounts.items()
        if user.email != email
    ]
    if changed:
        bind.execute(sa.text("UPDATE users SET email = :email WHERE id = :id"), changed)


def downgrade() -> None:
    pass  # The old capitals aren't kept.
