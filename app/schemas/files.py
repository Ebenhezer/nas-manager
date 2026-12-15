"""API contracts for the file manager (Phase 3; locations and transfers Phase 16)."""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field


class FileEntry(BaseModel):
    """A directory entry; ``path`` is always relative to the managed root."""

    name: str
    path: str
    is_dir: bool
    size: int
    modified: datetime | None = None
    mode: str
    # Phase 19: a protected folder at the top of the public share.
    protected: bool = False
    # Phase 22: "private" (owner only) or "shared" (owner + chosen people),
    # None for a folder everyone can see. ``owner`` is its owner's name.
    access: Literal["private", "shared"] | None = None
    owner: str | None = None
    # May change who sees this folder (its owner, or an admin).
    can_manage: bool = False
    # May change its contents (False inside a folder shared view-only).
    can_edit: bool = True
    # Files the page can preview (thumbnail and viewer); None otherwise.
    kind: Literal["image", "video"] | None = None


class FileListing(BaseModel):
    root: str
    path: str
    entries: list[FileEntry]
    # Phase 22: whether the opened folder's contents may be changed, and
    # its own sharing (for the breadcrumb's Sharing action).
    can_edit: bool = True
    can_manage: bool = False
    access: Literal["private", "shared"] | None = None


class SearchResult(BaseModel):
    root: str
    query: str
    matches: list[FileEntry]


class FolderGrantIn(BaseModel):
    """One person (``user_id``) or one group (``group_id``) a folder is shared with."""

    user_id: int | None = None
    group_id: int | None = None
    can_edit: bool = False


class MkdirRequest(BaseModel):
    root: str
    path: str = ""
    name: str = Field(min_length=1, max_length=255)
    # Phase 22: set by the New-folder dialog (the caller becomes the owner).
    # Left out, the folder is visible to everyone and has no owner.
    visibility: Literal["everyone", "private", "shared"] | None = None
    grants: list[FolderGrantIn] = Field(default_factory=list, max_length=200)


class FolderAccessGrant(BaseModel):
    kind: Literal["user", "group"]
    id: int
    name: str
    can_edit: bool


class FolderAccess(BaseModel):
    root: str
    path: str
    visibility: Literal["everyone", "private", "shared"]
    owner: str | None = None
    owner_user_id: int | None = None
    grants: list[FolderAccessGrant] = []
    can_manage: bool = False


class FolderAccessUpdate(BaseModel):
    root: str
    path: str = Field(min_length=1)
    visibility: Literal["everyone", "private", "shared"]
    grants: list[FolderGrantIn] = Field(default_factory=list, max_length=200)


class ShareTargetUser(BaseModel):
    id: int
    username: str
    display_name: str | None = None
    # False: they can't open the Files page here (no files:read / removable:read).
    can_use_files: bool = True


class ShareTargetGroup(BaseModel):
    id: int
    name: str


class ShareTargets(BaseModel):
    users: list[ShareTargetUser]
    groups: list[ShareTargetGroup]


class RenameRequest(BaseModel):
    root: str
    path: str
    new_name: str = Field(min_length=1, max_length=255)


class ZipRequest(BaseModel):
    """Several files and folders of one location, downloaded as one ZIP."""

    root: str
    paths: list[str] = Field(min_length=1, max_length=1000)


class ZipSummary(BaseModel):
    filename: str
    items: int
    files: int
    bytes: int


class DeleteRequest(BaseModel):
    root: str
    path: str
    recursive: bool = False


class FileLocation(BaseModel):
    """A place the Files page can open: a NAS root, the public share folder
    (Phase 17), a folder shared with the caller (Phase 23) or a plugged-in
    USB drive."""

    root: str
    label: str
    kind: Literal["nas", "public", "shared", "removable"]
    writable: bool
    # For a shared folder: the NAS root or USB drive it is on ("NAS: Data").
    where: str | None = None
    fstype: str | None = None
    device: str | None = None
    total_bytes: int | None = None
    free_bytes: int | None = None


class TransferItem(BaseModel):
    root: str
    path: str = Field(min_length=1, max_length=4096)


class TransferCreate(BaseModel):
    sources: list[TransferItem] = Field(min_length=1, max_length=1000)
    dest_root: str
    dest_path: str = Field(default="", max_length=4096)
    mode: Literal["copy", "move"] = "copy"
    conflict: Literal["keep_both", "skip", "replace"] = "keep_both"


class TransferProblem(BaseModel):
    path: str
    message: str


class TransferOut(BaseModel):
    id: int
    user_id: int | None
    mode: str
    sources: list[TransferItem]
    dest_root: str
    dest_path: str
    conflict: str
    state: str
    total_bytes: int
    done_bytes: int
    total_files: int
    done_files: int
    skipped_files: int
    current_name: str | None
    message: str | None
    errors: list[TransferProblem]
    created_at: datetime
    started_at: datetime | None
    finished_at: datetime | None
