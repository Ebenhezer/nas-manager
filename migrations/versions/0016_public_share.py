"""Public share folder (Phase 17).

Adds the ``public_share:read`` and ``public_share:write`` permission tokens:
the seeded admin role gets both, the operator role read only. No tables —
the folder lives on disk and its on/off switch in ``app_settings``.

Revision ID: 0016
Revises: 0015
Create Date: 2026-12-07
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0016"
down_revision: str | None = "0015"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_GRANTS: dict[str, list[str]] = {
    "admin": ["public_share:read", "public_share:write"],
    "operator": ["public_share:read"],
}
_TOKENS = ["public_share:read", "public_share:write"]


def _roles_and_grants() -> tuple[sa.TableClause, sa.TableClause]:
    roles = sa.table("roles", sa.column("id", sa.Integer), sa.column("name", sa.String))
    grants = sa.table(
        "role_permissions",
        sa.column("role_id", sa.Integer),
        sa.column("permission", sa.String),
    )
    return roles, grants


def upgrade() -> None:
    """Grant the Phase 17 tokens to the seeded roles (raw statements, so the
    migration never imports application code)."""
    bind = op.get_bind()
    roles, grants = _roles_and_grants()
    for name, tokens in _GRANTS.items():
        role_id = bind.execute(
            sa.select(roles.c.id).where(roles.c.name == name)
        ).scalar_one_or_none()
        if role_id is None:
            continue
        for token in tokens:
            exists = bind.execute(
                sa.select(grants.c.permission).where(
                    grants.c.role_id == role_id, grants.c.permission == token
                )
            ).first()
            if exists is None:
                bind.execute(grants.insert(), {"role_id": role_id, "permission": token})


def downgrade() -> None:
    bind = op.get_bind()
    _, grants = _roles_and_grants()
    bind.execute(grants.delete().where(grants.c.permission.in_(_TOKENS)))
