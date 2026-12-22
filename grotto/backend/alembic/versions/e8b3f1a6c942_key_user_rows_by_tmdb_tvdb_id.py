"""Key everything by TMDB/TVDB id instead of a `titles` row

Titles are read from Sonarr and Radarr now, so lists, ratings, requests,
progress and media files name a title by its id there: TMDB for films, TVDB
for series. Progress also moves from the file to the film or episode, so a
better copy of a file doesn't lose anybody's place.

Nothing old is dropped here. `titles`, `title_availability`, `episodes` and the
columns pointing at them stay until this has been checked against real data. A
row about a show with no TVDB id can't be converted: it keeps a null
`external_id`, is logged by name, and is ignored by the app.

Where two rows become one, the most recent is kept and the others are deleted.

Revision ID: e8b3f1a6c942
Revises: d61e0f4c8b27
Create Date: 2026-12-21 00:00:00.000000

"""

import logging
from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "e8b3f1a6c942"
down_revision: str | None = "d61e0f4c8b27"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

logger = logging.getLogger("alembic.runtime.migration")

KEYED = ("list_items", "ratings", "requests", "watch_progress", "media_files")
NAMED = ("list_items", "requests")
PER_EPISODE = ("watch_progress", "media_files")

# One row per user and key from here on: (constraint, table, key, newest first).
KEY = ["user_id", "namespace", "external_id"]
UNIQUE = (
    ("uq_list_items_user_key", "list_items", KEY, "added_at"),
    ("uq_ratings_user_key", "ratings", KEY, "updated_at"),
    (
        "uq_watch_progress_user_key",
        "watch_progress",
        [*KEY, "season", "episode"],
        "updated_at",
    ),
)


def upgrade() -> None:
    for table in KEYED:
        op.add_column(table, sa.Column("namespace", sa.String(), nullable=True))
        op.add_column(table, sa.Column("external_id", sa.Integer(), nullable=True))
        op.execute(
            f"""
            UPDATE {table} SET
                namespace = t.tmdb_namespace,
                external_id = CASE WHEN t.tmdb_namespace = 'movie'
                    THEN t.tmdb_id ELSE NULLIF(t.tvdb_id, 0) END
            FROM titles t WHERE t.id = {table}.title_id
            """
        )
        op.alter_column(table, "namespace", nullable=False)
        op.alter_column(table, "title_id", nullable=True)

    for table in NAMED:
        op.add_column(table, sa.Column("title", sa.String(), nullable=True))
        op.add_column(table, sa.Column("year", sa.Integer(), nullable=True))
        op.add_column(table, sa.Column("kind", sa.String(), nullable=True))
        op.execute(
            f"""
            UPDATE {table} SET title = t.title, year = t.year, kind = t.kind
            FROM titles t WHERE t.id = {table}.title_id
            """
        )
        op.alter_column(table, "title", nullable=False)
        op.alter_column(table, "kind", nullable=False)

    for table in PER_EPISODE:
        for column in ("season", "episode"):
            op.add_column(
                table,
                sa.Column(column, sa.Integer(), nullable=False, server_default="0"),
            )
        op.execute(
            f"""
            UPDATE {table} SET season = e.season, episode = e.number
            FROM episodes e WHERE e.id = {table}.episode_id
            """
        )
        # Part of a series but no telling which: as unusable as having no id.
        op.execute(
            f"""
            UPDATE {table} SET external_id = NULL
            WHERE namespace = 'tv' AND episode_id IS NULL
            """
        )
    op.alter_column("watch_progress", "media_file_id", nullable=True)

    # Nothing can be sent for these, so don't leave them open.
    op.execute(
        """
        UPDATE requests SET status = 'cancelled'
        WHERE external_id IS NULL AND status IN ('pending', 'sent', 'failed')
        """
    )
    _report_unconverted()

    for name, table, columns, newest in UNIQUE:
        op.execute(
            f"""
            DELETE FROM {table} WHERE id IN (
                SELECT id FROM (
                    SELECT id, row_number() OVER (
                        PARTITION BY {", ".join(columns)} ORDER BY {newest} DESC, id DESC
                    ) AS position
                    FROM {table} WHERE external_id IS NOT NULL
                ) ranked WHERE position > 1
            )
            """
        )
        op.create_unique_constraint(name, table, columns)
    op.create_index("ix_requests_key", "requests", ["namespace", "external_id"])


def _report_unconverted() -> None:
    for table in KEYED:
        rows = op.get_bind().execute(
            sa.text(
                f"""
                SELECT t.title, count(*) FROM {table} x JOIN titles t ON t.id = x.title_id
                WHERE x.external_id IS NULL GROUP BY t.title ORDER BY t.title
                """
            )
        )
        for title, count in rows:
            logger.warning(f"Not converted, no TVDB id: {count} {table} row(s) for {title!r}")


def downgrade() -> None:
    """
    Rows written since the upgrade have no `title_id`, so the old code ignores
    them, and that column stays nullable to let them.
    """
    op.drop_index("ix_requests_key", table_name="requests")
    for name, table, _, _ in UNIQUE:
        op.drop_constraint(name, table, type_="unique")
    for table in PER_EPISODE:
        op.drop_column(table, "episode")
        op.drop_column(table, "season")
    for table in NAMED:
        for column in ("kind", "year", "title"):
            op.drop_column(table, column)
    for table in KEYED:
        op.drop_column(table, "external_id")
        op.drop_column(table, "namespace")
