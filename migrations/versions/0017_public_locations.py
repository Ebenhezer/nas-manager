"""Public folder locations (Phase 18).

The drop folder and the public share may now live on a USB drive or a NAS
folder chosen in Settings (stored in ``app_settings``). Each accepted upload
records where it was stored: ``location`` (the location JSON at upload time)
and ``stored_path`` (relative to that folder). Existing rows keep NULL, which
means the internal drop folder with its hashed per-uploader layout.

Revision ID: 0017
Revises: 0016
Create Date: 2026-12-07
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0017"
down_revision: str | None = "0016"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("public_upload_files", schema=None) as batch_op:
        batch_op.add_column(sa.Column("location", sa.Text(), nullable=True))
        batch_op.add_column(sa.Column("stored_path", sa.Text(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("public_upload_files", schema=None) as batch_op:
        batch_op.drop_column("stored_path")
        batch_op.drop_column("location")
