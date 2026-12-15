"""Folders shared with a user (Phase 23).

Adds the ``files:shared`` permission token: it lets a user open the folders
an admin (or another user) shared with them on the Files page, without
access to the rest of the NAS root or USB drive the folder is on. Granted
to every seeded role. No tables: sharing uses the Phase 22 folder rules.

Revision ID: 0022
Revises: 0021
Create Date: 2026-12-09
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0022"
down_revision: str | None = "0021"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_PERMISSION = "files:shared"
_ROLES = ["admin", "operator", "viewer"]


def _roles_and_grants() -> tuple[sa.TableClause, sa.TableClause]:
    roles = sa.table("roles", sa.column("id", sa.Integer), sa.column("name", sa.String))
    grants = sa.table(
        "role_permissions",
        sa.column("role_id", sa.Integer),
        sa.column("permission", sa.String),
    )
    return roles, grants


def upgrade() -> None:
    """Grant the token with raw statements, so the migration never imports
    application code."""
    bind = op.get_bind()
    roles, grants = _roles_and_grants()
    for name in _ROLES:
        role_id = bind.execute(
            sa.select(roles.c.id).where(roles.c.name == name)
        ).scalar_one_or_none()
        if role_id is None:
            continue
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
