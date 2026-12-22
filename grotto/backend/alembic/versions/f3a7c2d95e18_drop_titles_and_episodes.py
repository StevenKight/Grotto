"""Drop `titles`, `title_availability` and `episodes`

Everything about a title comes from Sonarr and Radarr now, and the revision
before this one gave each row its TMDB/TVDB id. This removes the old tables and
the columns that pointed at them.

It refuses to run while a list item, rating, request or progress row still has
no id (a show with no TVDB id), because `titles` is the only thing that says
what that row was about. Nothing is changed when it refuses.

Revision ID: f3a7c2d95e18
Revises: e8b3f1a6c942
Create Date: 2026-12-21 00:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "f3a7c2d95e18"
down_revision: str | None = "e8b3f1a6c942"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

PERSONAL = ("list_items", "ratings", "requests", "watch_progress")


def upgrade() -> None:
    _refuse_if_anything_would_be_lost()

    # Only what ffprobe found, so an unusable row is simply probed again.
    op.execute("DELETE FROM media_files WHERE external_id IS NULL")

    # Postgres drops the indexes and constraints on a column along with it.
    op.drop_column("watch_progress", "media_file_id")
    for table in ("watch_progress", "media_files"):
        op.drop_column(table, "episode_id")
    for table in (*PERSONAL, "media_files"):
        op.drop_column(table, "title_id")
        op.alter_column(table, "external_id", nullable=False)

    op.drop_table("episodes")
    op.drop_table("title_availability")
    op.drop_table("titles")


def _refuse_if_anything_would_be_lost() -> None:
    found = []
    for table in PERSONAL:
        rows = op.get_bind().execute(
            sa.text(
                f"""
                SELECT t.title, count(*) FROM {table} x
                LEFT JOIN titles t ON t.id = x.title_id
                WHERE x.external_id IS NULL GROUP BY t.title ORDER BY t.title
                """
            )
        )
        found += [f"  {table}: {count} row(s) for {title!r}" for title, count in rows]
    if found:
        raise RuntimeError(
            "Not dropping `titles`: these rows have no TVDB id, and it is the only "
            "record of what they are about.\n"
            + "\n".join(found)
            + "\nSet their external_id to the show's TVDB id, or delete them with "
            "DELETE FROM <table> WHERE external_id IS NULL, then start again."
        )


def downgrade() -> None:
    raise NotImplementedError(
        "The dropped tables can't be rebuilt. Restore the backup taken before this."
    )
