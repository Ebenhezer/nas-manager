"""Formatting USB drives from the Disks page.

Adds the ``disks:format`` permission token, granted to the seeded admin
role only: erasing a drive is never part of ``disks:write``.

Revision ID: 0020
Revises: 0019
Create Date: 2026-12-09
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0020"
down_revision: str | None = "0019"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_PERMISSION = "disks:format"
_ROLES = ["admin"]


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
