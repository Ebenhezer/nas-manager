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
    modified: datetime


class PublicShareListing(BaseModel):
    path: str
    entries: list[PublicShareEntry]
