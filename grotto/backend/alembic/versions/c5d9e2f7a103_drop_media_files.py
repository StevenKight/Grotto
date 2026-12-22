"""Drop `media_files`

It cached what ffprobe found inside each file. Files are probed when they are
played now, and the answer is kept in memory. Nothing personal was in it:
progress belongs to the film or episode.

Revision ID: c5d9e2f7a103
Revises: f3a7c2d95e18
Create Date: 2026-12-21 00:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "c5d9e2f7a103"
down_revision: str | None = "f3a7c2d95e18"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.drop_table("media_files")


def downgrade() -> None:
    """Comes back empty, and fills again as files are played."""
    op.create_table(
        "media_files",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("path", sa.String(), nullable=False),
        sa.Column("size", sa.BigInteger(), nullable=True),
        sa.Column("container", sa.String(), nullable=True),
        sa.Column("video_codec", sa.String(), nullable=True),
        sa.Column("color_transfer", sa.String(), nullable=True),
        sa.Column("audio_tracks", sa.JSON(), nullable=False),
        sa.Column("subtitle_tracks", sa.JSON(), nullable=False),
        sa.Column("duration_s", sa.Float(), nullable=True),
        sa.Column("intro_start_s", sa.Float(), nullable=True),
        sa.Column("intro_end_s", sa.Float(), nullable=True),
        sa.Column("credits_start_s", sa.Float(), nullable=True),
        sa.Column("probe_error", sa.Text(), nullable=True),
        sa.Column("probed_at", sa.DateTime(), nullable=True),
        sa.Column("namespace", sa.String(), nullable=False),
        sa.Column("external_id", sa.Integer(), nullable=False),
        sa.Column("season", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("episode", sa.Integer(), nullable=False, server_default="0"),
        sa.UniqueConstraint("path", name="uq_media_files_path"),
    )
    op.create_index("ix_media_files_id", "media_files", ["id"])
