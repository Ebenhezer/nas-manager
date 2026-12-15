"""API contracts for protected folders in the public share (Phase 19).

Visitor responses carry only what the page needs: the folder's public id,
name, quota and listing. Never the code hash, the creator or addresses;
those appear only in the staff overview.
"""

from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, Field

from app.schemas.public_share import PublicShareEntry


class ProtectedPolicy(BaseModel):
    visitor_create: bool
    code_min_length: int
    max_file_bytes: int
    quota_bytes: int
    idle_days: int


class ProtectedCreate(BaseModel):
    name: str = Field(min_length=1, max_length=255)
    code: str = Field(min_length=1, max_length=256)


class ProtectedUnlock(BaseModel):
    code: str = Field(min_length=1, max_length=256)


class ProtectedCodeChange(BaseModel):
    current_code: str = Field(min_length=1, max_length=256)
    new_code: str = Field(min_length=1, max_length=256)


class ProtectedDelete(BaseModel):
    code: str = Field(min_length=1, max_length=256)


class ProtectedMkdir(BaseModel):
    path: str = Field(default="", max_length=4096)
    name: str = Field(min_length=1, max_length=255)


class ProtectedRename(BaseModel):
    path: str = Field(min_length=1, max_length=4096)
    new_name: str = Field(min_length=1, max_length=255)


class ProtectedFolderSummary(BaseModel):
    id: str
    name: str
    quota_bytes: int
    used_bytes: int
    # When an unused visitor folder will be removed; None for staff folders
    # or when expiry is off.
    expires_at: datetime | None


class ProtectedListing(BaseModel):
    folder: ProtectedFolderSummary
    path: str
    entries: list[PublicShareEntry]


# --- staff -----------------------------------------------------------------


class ProtectedAdminCreate(BaseModel):
    name: str = Field(min_length=1, max_length=255)
    code: str = Field(min_length=1, max_length=256)
    # True: protect a folder that already exists at the top of the share.
    existing: bool = False


class ProtectedAdminCode(BaseModel):
    code: str = Field(min_length=1, max_length=256)


class ProtectedAdminUpdate(BaseModel):
    quota_bytes: int = Field(ge=1024)


class ProtectedAdminFolder(BaseModel):
    id: str
    name: str
    quota_bytes: int
    used_bytes: int
    created_by_visitor: bool
    created_by: str | None
    created_ip: str | None
    created_at: datetime
    last_access_at: datetime
    expires_at: datetime | None
    locked_until: datetime | None
    exists: bool


class ProtectedAdminOverview(BaseModel):
    enabled: bool
    visitor_create: bool
    share_available: bool
    total_bytes: int
    total_used_bytes: int
    max_folders: int
    folders: list[ProtectedAdminFolder]


class ProtectedSweepResult(BaseModel):
    removed_idle: int
