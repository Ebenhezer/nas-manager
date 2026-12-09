"""API contracts for the public share folder (Phase 17).

Visitors are anonymous, so these carry only what a download page needs:
names, folder-relative paths, sizes and dates. Never absolute paths,
owners or permission bits.
"""

from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel


class PublicShareEntry(BaseModel):
    name: str
    # Relative to the share root, "/"-separated.
    path: str
    is_dir: bool
    size: int
    # None for a protected folder (Phase 19): nothing about its contents is
    # shown until it is unlocked.
    modified: datetime | None
    protected: bool = False
    # The protected folder's public id, for the unlock call.
    protected_id: str | None = None


class PublicShareListing(BaseModel):
    path: str
    entries: list[PublicShareEntry]
