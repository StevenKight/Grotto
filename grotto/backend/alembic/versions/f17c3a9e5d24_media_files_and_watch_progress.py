"""Media files, watch progress, and player preferences

The three tables playback needs: what ffprobe found inside each file on disk,
how far each viewer got through it, and the player settings they want
remembered.

`media_files` is keyed on the path rather than on Sonarr's file id, because
Sonarr re-numbers episode files on a quality upgrade and keying on that id
would orphan the watch progress hanging off it every time a file was replaced.

Revision ID: f17c3a9e5d24
Revises: c92f5d7a4b16
Create Date: 2026-11-01 00:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "f17c3a9e5d24"
down_revision: str | None = "c92f5d7a4b16"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "media_files",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("title_id", sa.Integer(), nullable=False),
        sa.Column("episode_id", sa.Integer(), nullable=True),
        sa.Column("path", sa.String(), nullable=False),
        sa.Column("size", sa.BigInteger(), nullable=True),
        sa.Column("container", sa.String(), nullable=True),
        sa.Column("video_codec", sa.String(), nullable=True),
        sa.Column("audio_tracks", sa.JSON(), nullable=False),
        sa.Column("subtitle_tracks", sa.JSON(), nullable=False),
        sa.Column("duration_s", sa.Float(), nullable=True),
        sa.Column("intro_start_s", sa.Float(), nullable=True),
        sa.Column("intro_end_s", sa.Float(), nullable=True),
        sa.Column("credits_start_s", sa.Float(), nullable=True),
        sa.Column("probe_error", sa.Text(), nullable=True),
        sa.Column("probed_at", sa.DateTime(), nullable=True),
        sa.ForeignKeyConstraint(["title_id"], ["titles.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["episode_id"], ["episodes.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("path", name="uq_media_files_path"),
    )
    op.create_index(op.f("ix_media_files_id"), "media_files", ["id"], unique=False)
    op.create_index(
        op.f("ix_media_files_title_id"), "media_files", ["title_id"], unique=False
    )
    op.create_index(
        op.f("ix_media_files_episode_id"), "media_files", ["episode_id"], unique=False
    )

    op.create_table(
        "watch_progress",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("media_file_id", sa.Integer(), nullable=False),
        sa.Column("title_id", sa.Integer(), nullable=False),
        sa.Column("episode_id", sa.Integer(), nullable=True),
        sa.Column("position_s", sa.Float(), nullable=False),
        sa.Column("duration_s", sa.Float(), nullable=True),
        sa.Column("completed", sa.Boolean(), nullable=False),
        sa.Column(
            "updated_at", sa.DateTime(), server_default=sa.func.now(), nullable=False
        ),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(
            ["media_file_id"], ["media_files.id"], ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(["title_id"], ["titles.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["episode_id"], ["episodes.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "user_id", "media_file_id", name="uq_watch_progress_user_file"
        ),
    )
    op.create_index(op.f("ix_watch_progress_id"), "watch_progress", ["id"], unique=False)
    op.create_index(
        op.f("ix_watch_progress_user_id"), "watch_progress", ["user_id"], unique=False
    )
    op.create_index(
        op.f("ix_watch_progress_media_file_id"),
        "watch_progress",
        ["media_file_id"],
        unique=False,
    )
    op.create_index(
        op.f("ix_watch_progress_title_id"), "watch_progress", ["title_id"], unique=False
    )
    op.create_index(
        op.f("ix_watch_progress_episode_id"),
        "watch_progress",
        ["episode_id"],
        unique=False,
    )
    op.create_index(
        op.f("ix_watch_progress_updated_at"),
        "watch_progress",
        ["updated_at"],
        unique=False,
    )

    op.create_table(
        "user_preferences",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("audio_lang", sa.String(), nullable=True),
        sa.Column("subtitle_lang", sa.String(), nullable=True),
        sa.Column("subtitle_size", sa.String(), nullable=True),
        sa.Column("subtitle_bg", sa.Boolean(), nullable=True),
        sa.Column("autoplay_next", sa.Boolean(), nullable=True),
        sa.Column(
            "updated_at", sa.DateTime(), server_default=sa.func.now(), nullable=False
        ),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("user_id", name="uq_user_preferences_user"),
    )
    op.create_index(
        op.f("ix_user_preferences_id"), "user_preferences", ["id"], unique=False
    )
    op.create_index(
        op.f("ix_user_preferences_user_id"),
        "user_preferences",
        ["user_id"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index(op.f("ix_user_preferences_user_id"), table_name="user_preferences")
    op.drop_index(op.f("ix_user_preferences_id"), table_name="user_preferences")
    op.drop_table("user_preferences")

    op.drop_index(op.f("ix_watch_progress_updated_at"), table_name="watch_progress")
    op.drop_index(op.f("ix_watch_progress_episode_id"), table_name="watch_progress")
    op.drop_index(op.f("ix_watch_progress_title_id"), table_name="watch_progress")
    op.drop_index(op.f("ix_watch_progress_media_file_id"), table_name="watch_progress")
    op.drop_index(op.f("ix_watch_progress_user_id"), table_name="watch_progress")
    op.drop_index(op.f("ix_watch_progress_id"), table_name="watch_progress")
    op.drop_table("watch_progress")

    op.drop_index(op.f("ix_media_files_episode_id"), table_name="media_files")
    op.drop_index(op.f("ix_media_files_title_id"), table_name="media_files")
    op.drop_index(op.f("ix_media_files_id"), table_name="media_files")
    op.drop_table("media_files")
