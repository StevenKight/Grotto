"""Record each media file's transfer curve

Adds `media_files.color_transfer`, which is what decides whether a transcode
has to tone-map the picture. Converting an HDR file to 8-bit without remapping
the curve is what makes it play back grey and flat, and the transfer
characteristic is the only reliable way to tell HDR from a 10-bit SDR file
that needs nothing special.

Existing rows are marked unprobed rather than backfilled: the value only comes
from ffprobe, and nulling `probed_at` is what makes the probe job - and the
next play - read the file again and fill it in.

Revision ID: a2d85c6b9014
Revises: f17c3a9e5d24
Create Date: 2026-11-01 00:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "a2d85c6b9014"
down_revision: str | None = "f17c3a9e5d24"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("media_files", sa.Column("color_transfer", sa.String(), nullable=True))
    # Anything probed before this column existed has no transfer curve
    # recorded, and would keep transcoding without tone mapping forever -
    # nothing re-probes a file it has already read. Clearing the stamp is what
    # sends them back through ffprobe once.
    op.execute("UPDATE media_files SET probed_at = NULL")


def downgrade() -> None:
    op.drop_column("media_files", "color_transfer")
