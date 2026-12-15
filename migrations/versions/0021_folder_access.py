"""Private and shared folders on the Files page (Phase 22).

Adds ``folder_rules`` (one row per folder restricted to its owner and the
people or groups it is shared with) and ``folder_rule_grants`` (who else may
view or edit it), and the ``files:admin`` permission (see and manage every
private folder), granted to the seeded admin role.

Revision ID: 0021
Revises: 0020
Create Date: 2026-12-09
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0021"
down_revision: str | None = "0020"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_PERMISSION = "files:admin"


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
        "folder_rules",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("location_kind", sa.String(length=16), nullable=False),
        sa.Column("location_key", sa.String(length=1024), nullable=False),
        sa.Column("path", sa.String(length=4096), nullable=False),
        sa.Column("inode", sa.BigInteger(), nullable=True),
        sa.Column("restricted", sa.Boolean(), nullable=False, server_default="1"),
        sa.Column(
            "owner_user_id",
            sa.Integer(),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.UniqueConstraint("location_kind", "location_key", "path", name="uq_folder_rules_path"),
    )
    op.create_index("ix_folder_rules_owner_user_id", "folder_rules", ["owner_user_id"])
    op.create_table(
        "folder_rule_grants",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "rule_id",
            sa.Integer(),
            sa.ForeignKey("folder_rules.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "user_id",
            sa.Integer(),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=True,
        ),
        sa.Column(
            "group_id",
            sa.Integer(),
            sa.ForeignKey("groups.id", ondelete="CASCADE"),
            nullable=True,
        ),
        sa.Column("can_edit", sa.Boolean(), nullable=False, server_default="0"),
        sa.CheckConstraint(
            "(user_id IS NULL) <> (group_id IS NULL)",
            name=op.f("ck_folder_rule_grants_one_target"),
        ),
    )
    op.create_index("ix_folder_rule_grants_rule_id", "folder_rule_grants", ["rule_id"])
    op.create_index("ix_folder_rule_grants_user_id", "folder_rule_grants", ["user_id"])
    op.create_index("ix_folder_rule_grants_group_id", "folder_rule_grants", ["group_id"])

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
    _, grants = _roles_and_grants()
    op.get_bind().execute(grants.delete().where(grants.c.permission == _PERMISSION))
    op.drop_index("ix_folder_rule_grants_group_id", table_name="folder_rule_grants")
    op.drop_index("ix_folder_rule_grants_user_id", table_name="folder_rule_grants")
    op.drop_index("ix_folder_rule_grants_rule_id", table_name="folder_rule_grants")
    op.drop_table("folder_rule_grants")
    op.drop_index("ix_folder_rules_owner_user_id", table_name="folder_rules")
    op.drop_table("folder_rules")
