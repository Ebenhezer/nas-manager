"""API contracts for runtime (database-backed) settings (Phase 3/4)."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field


class RuntimeSettings(BaseModel):
    """The runtime policy switches an admin may flip."""

    operator_view_files_samba: bool
    public_upload_enabled: bool
    public_share_enabled: bool
    public_protected_enabled: bool
    public_protected_visitor_create: bool


class RuntimeSettingsUpdate(BaseModel):
    """Partial update: ``None`` fields are left unchanged."""

    operator_view_files_samba: bool | None = None
    public_upload_enabled: bool | None = None
    public_share_enabled: bool | None = None
    public_protected_enabled: bool | None = None
    public_protected_visitor_create: bool | None = None


class PublicLocationStatus(BaseModel):
    """Where one public folder lives now (Phase 18)."""

    feature: Literal["upload", "share"]
    kind: Literal["internal", "usb", "nas"]
    description: str
    folder: str
    label: str | None
    root: str | None
    path: str
    available: bool
    directory: str | None
    free_bytes: int | None
    total_bytes: int | None


class PublicLocationChoice(BaseModel):
    kind: Literal["internal", "usb", "nas"]
    label: str
    drive_root: str | None = None
    root: str | None = None
    free_bytes: int | None = None
    total_bytes: int | None = None


class PublicLocations(BaseModel):
    upload: PublicLocationStatus
    share: PublicLocationStatus
    choices: list[PublicLocationChoice]


class PublicLocationUpdate(BaseModel):
    """``usb``: ``drive_root`` (from the choices) and ``folder`` on the drive
    ("" = the whole drive). ``nas``: ``root`` and a non-empty ``path``."""

    kind: Literal["internal", "usb", "nas"]
    drive_root: str | None = Field(default=None, max_length=4096)
    folder: str = Field(default="", max_length=1024)
    root: str | None = Field(default=None, max_length=4096)
    path: str = Field(default="", max_length=1024)
