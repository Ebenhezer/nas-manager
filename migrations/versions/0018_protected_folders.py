"""Protected folders in the public share (Phase 19).

Adds ``protected_folders`` (one row per access-code protected top-level
folder of the public share) and ``protected_folder_grants`` (which folders
a visitor's browser has unlocked; only token digests are stored), and the
``public_share:protect`` permission, granted to the seeded admin role.

Revision ID: 0018
Revises: 0017
Create Date: 2026-12-08
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0018"
down_revision: str | None = "0017"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_PERMISSION = "public_share:protect"


def _roles_and_grants() -> tuple[sa.TableClause, sa.TableClause]:
    roles = sa.table("roles", sa.column("id", sa.Integer), sa.column("name", sa.String))
    grants = sa.table(
        "role_permissions",
        sa.column("role_id", sa.Integer),
        sa.column("permission", sa.String),
    )
    return roles, grants


def upgrade() -> None:
    op.create_table(
        "protected_folders",
        sa.Column("id", sa.String(length=16), primary_key=True),
        sa.Column("name", sa.String(length=255), nullable=False, unique=True),
        sa.Column("code_hash", sa.String(length=255), nullable=False),
        sa.Column("quota_bytes", sa.BigInteger(), nullable=False),
        sa.Column("used_bytes", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column(
            "created_by_user_id",
            sa.Integer(),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("created_by_visitor", sa.Boolean(), nullable=False, server_default="0"),
        sa.Column("created_ip", sa.String(length=64), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column(
            "last_access_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column(
            "code_changed_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column("failed_attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("first_failure_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("locked_until", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_table(
        "protected_folder_grants",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("token_hash", sa.String(length=64), nullable=False),
        sa.Column(
            "folder_id",
            sa.String(length=16),
            sa.ForeignKey("protected_folders.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_ip", sa.String(length=64), nullable=True),
    )
    op.create_index(
        "ix_protected_folder_grants_token_hash", "protected_folder_grants", ["token_hash"]
    )
    op.create_index(
        "ix_protected_folder_grants_folder_id", "protected_folder_grants", ["folder_id"]
    )

    bind = op.get_bind()
    roles, grants = _roles_and_grants()
    role_id = bind.execute(
        sa.select(roles.c.id).where(roles.c.name == "admin")
    ).scalar_one_or_none()
    if role_id is not None:
        exists = bind.execute(
            sa.select(grants.c.permission).where(
                grants.c.role_id == role_id, grants.c.permission == _PERMISSION
            )
        ).first()
        if exists is None:
            bind.execute(grants.insert(), {"role_id": role_id, "permission": _PERMISSION})


def downgrade() -> None:
    bind = op.get_bind()
    _, grants = _roles_and_grants()
    bind.execute(grants.delete().where(grants.c.permission == _PERMISSION))
    op.drop_index("ix_protected_folder_grants_folder_id", table_name="protected_folder_grants")
    op.drop_index("ix_protected_folder_grants_token_hash", table_name="protected_folder_grants")
    op.drop_table("protected_folder_grants")
    op.drop_table("protected_folders")
