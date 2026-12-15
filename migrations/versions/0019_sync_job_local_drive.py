"""Sync jobs can sync into a folder on a USB drive (Phase 20).

Adds ``local_kind`` (``nas`` for a configured file root, as before, or
``usb``), ``local_drive_id`` (the id in the drive's
``.nas-manager-drive-id`` marker; the drive is found by it, never by its
mount folder) and ``local_drive_label`` (for display) to ``sync_jobs``.
Existing jobs become ``nas`` and behave exactly as before.

Revision ID: 0019
Revises: 0018
Create Date: 2026-12-09
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0019"
down_revision: str | None = "0018"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("sync_jobs", schema=None) as batch_op:
        batch_op.add_column(
            sa.Column("local_kind", sa.String(length=8), nullable=False, server_default="nas")
        )
        batch_op.add_column(sa.Column("local_drive_id", sa.String(length=32), nullable=True))
        batch_op.add_column(sa.Column("local_drive_label", sa.String(length=255), nullable=True))


def downgrade() -> None:
    # USB jobs cannot be expressed without these columns; drop them rather
    # than leave jobs that would sync into an unrelated path.
    # Delete their rows explicitly: SQLite may run without foreign keys here.
    usb_jobs = "SELECT id FROM sync_jobs WHERE local_kind = 'usb'"
    for table in ("sync_conflicts", "sync_runs", "sync_job_entries"):
        op.execute(f"DELETE FROM {table} WHERE job_id IN ({usb_jobs})")  # noqa: S608
    op.execute("DELETE FROM sync_jobs WHERE local_kind = 'usb'")
    with op.batch_alter_table("sync_jobs", schema=None) as batch_op:
        batch_op.drop_column("local_drive_label")
        batch_op.drop_column("local_drive_id")
        batch_op.drop_column("local_kind")
