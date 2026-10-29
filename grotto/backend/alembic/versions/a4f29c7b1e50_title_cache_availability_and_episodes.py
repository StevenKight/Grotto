"""Title cache, availability, and episodes

Adds the three tables the title detail page reads: titles (Grotto's cached
copy of TMDB metadata), title_availability (one snapshot per title of where it
stands on the server), and episodes.

Revision ID: a4f29c7b1e50
Revises: 7c1e4b2a9d83
Create Date: 2026-10-28 00:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "a4f29c7b1e50"
down_revision: str | None = "7c1e4b2a9d83"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "titles",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("tmdb_id", sa.Integer(), nullable=False),
        sa.Column("tmdb_namespace", sa.String(), nullable=False),
        sa.Column("kind", sa.String(), nullable=False),
        sa.Column("tvdb_id", sa.Integer(), nullable=True),
        sa.Column("imdb_id", sa.String(), nullable=True),
        sa.Column("title", sa.String(), nullable=False),
        sa.Column("year", sa.Integer(), nullable=True),
        sa.Column("poster_path", sa.String(), nullable=True),
        sa.Column("backdrop_path", sa.String(), nullable=True),
        sa.Column("genres", sa.JSON(), nullable=False),
        sa.Column("tmdb_rating", sa.Float(), nullable=True),
        sa.Column("certification", sa.String(), nullable=True),
        sa.Column("runtime", sa.Integer(), nullable=True),
        sa.Column("overview", sa.Text(), nullable=True),
        sa.Column("tmdb_fetched_at", sa.DateTime(), nullable=True),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("tmdb_id", "tmdb_namespace", name="uq_titles_tmdb_id_namespace"),
    )
    op.create_index(op.f("ix_titles_id"), "titles", ["id"], unique=False)
    op.create_index(op.f("ix_titles_tmdb_id"), "titles", ["tmdb_id"], unique=False)
    op.create_index(op.f("ix_titles_tvdb_id"), "titles", ["tvdb_id"], unique=False)

    op.create_table(
        "title_availability",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("title_id", sa.Integer(), nullable=False),
        sa.Column("source", sa.String(), nullable=True),
        sa.Column("source_id", sa.Integer(), nullable=True),
        sa.Column("status", sa.String(), nullable=False),
        sa.Column("episodes_have", sa.Integer(), nullable=True),
        sa.Column("episodes_total", sa.Integer(), nullable=True),
        sa.Column("progress_pct", sa.Integer(), nullable=True),
        sa.Column("quality", sa.String(), nullable=True),
        sa.Column("audio_languages", sa.JSON(), nullable=False),
        sa.Column("subtitle_languages", sa.JSON(), nullable=False),
        sa.Column("monitored", sa.Boolean(), nullable=False),
        sa.Column("available_at", sa.DateTime(), nullable=True),
        sa.Column("synced_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.ForeignKeyConstraint(["title_id"], ["titles.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(op.f("ix_title_availability_id"), "title_availability", ["id"], unique=False)
    op.create_index(
        op.f("ix_title_availability_title_id"), "title_availability", ["title_id"], unique=True
    )

    op.create_table(
        "episodes",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("title_id", sa.Integer(), nullable=False),
        sa.Column("season", sa.Integer(), nullable=False),
        sa.Column("number", sa.Integer(), nullable=False),
        sa.Column("name", sa.String(), nullable=True),
        sa.Column("overview", sa.Text(), nullable=True),
        sa.Column("air_date", sa.Date(), nullable=True),
        sa.Column("runtime", sa.Integer(), nullable=True),
        sa.Column("still_path", sa.String(), nullable=True),
        sa.Column("sonarr_episode_id", sa.Integer(), nullable=True),
        sa.Column("has_file", sa.Boolean(), nullable=False),
        sa.Column("status", sa.String(), nullable=False),
        sa.Column("progress_pct", sa.Integer(), nullable=True),
        sa.Column("synced_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.ForeignKeyConstraint(["title_id"], ["titles.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("title_id", "season", "number", name="uq_episodes_title_season_number"),
    )
    op.create_index(op.f("ix_episodes_id"), "episodes", ["id"], unique=False)
    op.create_index(op.f("ix_episodes_title_id"), "episodes", ["title_id"], unique=False)
    op.create_index(
        op.f("ix_episodes_sonarr_episode_id"), "episodes", ["sonarr_episode_id"], unique=False
    )


def downgrade() -> None:
    op.drop_index(op.f("ix_episodes_sonarr_episode_id"), table_name="episodes")
    op.drop_index(op.f("ix_episodes_title_id"), table_name="episodes")
    op.drop_index(op.f("ix_episodes_id"), table_name="episodes")
    op.drop_table("episodes")

    op.drop_index(op.f("ix_title_availability_title_id"), table_name="title_availability")
    op.drop_index(op.f("ix_title_availability_id"), table_name="title_availability")
    op.drop_table("title_availability")

    op.drop_index(op.f("ix_titles_tvdb_id"), table_name="titles")
    op.drop_index(op.f("ix_titles_tmdb_id"), table_name="titles")
    op.drop_index(op.f("ix_titles_id"), table_name="titles")
    op.drop_table("titles")
