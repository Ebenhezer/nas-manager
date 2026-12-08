"""Where the two public folders live (Phase 18).

An admin chooses, independently, where the **upload drop folder** (anonymous
upload-only) and the **public share** (anonymous browse/download-only) are
stored:

* ``internal`` — the configured directory (``NAS_PUBLIC_UPLOAD_DIR`` /
  ``NAS_PUBLIC_SHARE_DIR``); the default.
* ``usb`` — a folder on a plugged-in USB drive. The drive is recognised by a
  hidden marker file (``.nas-manager-public-<feature>``) written into that
  folder when the admin picks it, holding a random id. Matching uses the id,
  never the label or mount folder, so relabelling or re-plugging does not
  matter, and a different stick with the same label is never picked up.
* ``nas`` — a subfolder of a configured file root (``NAS_FILE_ROOTS``), e.g.
  on a permanently mounted drive.

The choice is stored as JSON in ``app_settings``. ``resolve`` returns the
folder, or ``None`` while it is unavailable (drive unplugged, marker gone,
root no longer configured): uploads are then refused (503) and the share
answers 404 — nothing ever falls back to the SD card.

Overlap rules (checked when a location is set and again on every resolve):
the two folders may not be equal or nested in either direction (a share must
never expose uploads); a share may not equal or contain a file root; neither
may contain the data directory.
"""

from __future__ import annotations

import json
import os
import secrets
import stat
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Literal

from sqlalchemy.orm import Session

from app.core.config import Settings
from app.core.errors import BadRequestError, ConflictError, NotFoundError
from app.models import User
from app.services import audit, removable
from app.services.files import resolve_in_root, resolve_root, sanitize_entry_name
from app.services.settings_service import get_setting, set_setting

Feature = Literal["upload", "share"]
FEATURES: tuple[Feature, ...] = ("upload", "share")

KIND_INTERNAL = "internal"
KIND_USB = "usb"
KIND_NAS = "nas"

SETTING_KEYS: dict[Feature, str] = {
    "upload": "public_upload_location",
    "share": "public_share_location",
}
DEFAULT_FOLDERS: dict[Feature, str] = {"upload": "Public uploads", "share": "Public share"}
_EVENTS: dict[Feature, tuple[str, str]] = {
    "upload": (audit.PUBLIC_UPLOAD_LOCATION_CHANGED, audit.CATEGORY_PUBLIC_UPLOAD),
    "share": (audit.PUBLIC_SHARE_LOCATION_CHANGED, audit.CATEGORY_PUBLIC_SHARE),
}


def marker_name(feature: Feature) -> str:
    return f".nas-manager-public-{feature}"


@dataclass(frozen=True)
class Location:
    """A stored choice. ``folder`` is the path inside the USB drive and
    ``path`` the path inside the NAS root; both "/"-separated, may be empty
    for a USB drive (the whole drive)."""

    kind: str = KIND_INTERNAL
    id: str | None = None
    folder: str = ""
    label: str | None = None
    root: str | None = None
    path: str = ""

    def to_json(self) -> str:
        return json.dumps({k: v for k, v in asdict(self).items() if v not in (None, "")})

    @classmethod
    def from_json(cls, text: str | None) -> Location:
        if not text:
            return cls()
        try:
            data = json.loads(text)
        except ValueError:
            return cls()
        if not isinstance(data, dict) or data.get("kind") not in {
            KIND_INTERNAL,
            KIND_USB,
            KIND_NAS,
        }:
            return cls()
        fields = {
            k: data[k] for k in ("kind", "id", "folder", "label", "root", "path") if k in data
        }
        return cls(**{k: (str(v) if v is not None else None) for k, v in fields.items()})  # type: ignore[arg-type]

    def describe(self) -> str:
        if self.kind == KIND_USB:
            where = f"USB: {self.label or 'drive'}"
            return f"{where} / {self.folder}" if self.folder else where
        if self.kind == KIND_NAS:
            return f"{self.root}/{self.path}" if self.path else str(self.root)
        return "Internal"


@dataclass(frozen=True)
class LocationStatus:
    feature: str
    kind: str
    description: str
    folder: str
    label: str | None
    root: str | None
    path: str
    available: bool
    directory: str | None
    free_bytes: int | None
    total_bytes: int | None


def _clean_rel(value: str, *, field: str) -> str:
    """A "/"-separated relative folder: each component a safe, visible name."""
    parts = [part for part in (value or "").replace("\\", "/").split("/") if part.strip()]
    clean: list[str] = []
    for part in parts:
        name = sanitize_entry_name(part)
        if name.startswith("."):
            raise BadRequestError(f"{field}: hidden folder names are not allowed")
        clean.append(name)
    return "/".join(clean)


def get_location(session: Session, feature: Feature) -> Location:
    return Location.from_json(get_setting(session, SETTING_KEYS[feature]))


def _internal_dir(settings: Settings, feature: Feature) -> Path:
    if feature == "upload":
        return settings.resolved_public_upload_dir
    return settings.resolved_public_share_dir


def _usb_folder(settings: Settings, loc: Location, feature: Feature) -> Path | None:
    """The marked folder on whichever plugged-in drive carries ``loc.id``."""
    if not loc.id:
        return None
    for drive in removable.list_drives(settings):
        base = Path(drive.root)
        folder = base / loc.folder if loc.folder else base
        try:
            if stat.S_ISLNK(folder.lstat().st_mode):
                continue
            marker = folder / marker_name(feature)
            if not stat.S_ISREG(marker.lstat().st_mode):
                continue
            if marker.read_text(encoding="utf-8").strip() != loc.id:
                continue
        except OSError:
            continue
        resolved = folder.resolve(strict=False)
        if resolved.is_relative_to(base.resolve(strict=False)):
            return resolved
    return None


def _nas_folder(settings: Settings, loc: Location) -> Path | None:
    if not loc.root:
        return None
    try:
        root = resolve_root(settings, loc.root)
        folder = resolve_in_root(root, loc.path)
    except (NotFoundError, BadRequestError):
        return None
    return folder if folder.is_dir() else None


def _locate(settings: Settings, loc: Location, feature: Feature) -> Path | None:
    if loc.kind == KIND_USB:
        return _usb_folder(settings, loc, feature)
    if loc.kind == KIND_NAS:
        return _nas_folder(settings, loc)
    return _internal_dir(settings, feature).resolve(strict=False)


def _overlaps(a: Path, b: Path) -> bool:
    return a == b or a.is_relative_to(b) or b.is_relative_to(a)


def _conflict(settings: Settings, feature: Feature, folder: Path, other: Path | None) -> str | None:
    """Why ``folder`` may not hold ``feature`` (``None`` when it may)."""
    if other is not None and _overlaps(folder, other):
        return "the upload folder and the public share must be separate folders"
    if settings.data_dir.resolve(strict=False).is_relative_to(folder):
        return "the folder must not contain the application's data directory"
    if feature == "share":
        for root in settings.resolved_file_roots:
            if root.resolve(strict=False).is_relative_to(folder):
                return "the public share must be a folder inside a file root, not the root itself"
    return None


def locate(settings: Settings, location_json: str | None, feature: Feature) -> Path | None:
    """Where a location recorded earlier (e.g. on an upload row) is now."""
    return _locate(settings, Location.from_json(location_json), feature)


def resolve(session: Session, settings: Settings, feature: Feature) -> Path | None:
    """The folder ``feature`` uses now, or ``None`` while it is unavailable."""
    folder = _locate(settings, get_location(session, feature), feature)
    if folder is None:
        return None
    other_feature: Feature = "share" if feature == "upload" else "upload"
    other = _locate(settings, get_location(session, other_feature), other_feature)
    if _conflict(settings, feature, folder, other) is not None:
        return None
    return folder


def status(session: Session, settings: Settings, feature: Feature) -> LocationStatus:
    loc = get_location(session, feature)
    folder = resolve(session, settings, feature)
    free = total = None
    if folder is not None:
        try:
            usage = os.statvfs(folder)
            free, total = usage.f_bavail * usage.f_frsize, usage.f_blocks * usage.f_frsize
        except OSError:
            pass
    return LocationStatus(
        feature=feature,
        kind=loc.kind,
        description=loc.describe(),
        folder=loc.folder,
        label=loc.label,
        root=loc.root,
        path=loc.path,
        available=folder is not None,
        directory=str(folder) if folder is not None else None,
        free_bytes=free,
        total_bytes=total,
    )


def choices(settings: Settings) -> list[dict[str, object]]:
    """What an admin may pick: internal, each writable plugged-in USB drive,
    each configured file root."""
    result: list[dict[str, object]] = [{"kind": KIND_INTERNAL, "label": "Internal"}]
    for drive in removable.list_drives(settings):
        if drive.writable:
            result.append(
                {
                    "kind": KIND_USB,
                    "label": f"USB: {drive.label}",
                    "drive_root": drive.root,
                    "free_bytes": drive.free_bytes,
                    "total_bytes": drive.total_bytes,
                }
            )
    for root in settings.resolved_file_roots:
        result.append({"kind": KIND_NAS, "label": f"NAS: {root}", "root": str(root)})
    return result


def _prepare(
    session: Session,
    settings: Settings,
    feature: Feature,
    *,
    kind: str,
    drive_root: str | None,
    folder: str,
    root: str | None,
    path: str,
) -> tuple[Location, Path]:
    """Validate a requested location and create its folder (and marker)."""
    if kind == KIND_INTERNAL:
        directory = _internal_dir(settings, feature)
        directory.mkdir(parents=True, exist_ok=True, mode=0o750)
        return Location(), directory.resolve(strict=False)
    if kind == KIND_USB:
        drive = removable.find_drive(settings, drive_root or "")
        if drive is None:
            raise NotFoundError(
                "That USB drive is not connected", details={"drive_root": drive_root}
            )
        if not drive.writable:
            raise BadRequestError("That USB drive is read-only")
        rel = _clean_rel(folder, field="folder")
        base = Path(drive.root)
        directory = resolve_in_root(base, rel)
        directory.mkdir(parents=True, exist_ok=True, mode=0o750)
        current = get_location(session, feature)
        # Keep the id when the same drive and folder are chosen again.
        marker = directory / marker_name(feature)
        existing = None
        try:
            if stat.S_ISREG(marker.lstat().st_mode):
                existing = marker.read_text(encoding="utf-8").strip() or None
        except OSError:
            existing = None
        ident = existing if existing and existing == current.id else secrets.token_hex(16)
        return Location(kind=KIND_USB, id=ident, folder=rel, label=drive.label), directory
    if kind == KIND_NAS:
        try:
            base = resolve_root(settings, root or "")
        except NotFoundError:
            raise BadRequestError("Unknown file root", details={"root": root}) from None
        rel = _clean_rel(path, field="path")
        if not rel:
            raise BadRequestError("Choose a folder inside the file root")
        directory = resolve_in_root(base, rel)
        directory.mkdir(parents=True, exist_ok=True, mode=0o750)
        return Location(kind=KIND_NAS, root=str(base), path=rel), directory
    raise BadRequestError("Unknown location kind", details={"kind": kind})


def set_location(
    session: Session,
    settings: Settings,
    feature: Feature,
    *,
    kind: str,
    actor: User,
    drive_root: str | None = None,
    folder: str = "",
    root: str | None = None,
    path: str = "",
    context: dict[str, str | None] | None = None,
) -> LocationStatus:
    """Point ``feature`` at a new location (audited). Refused with 409 when
    it would overlap the other public folder or private data."""
    loc, directory = _prepare(
        session,
        settings,
        feature,
        kind=kind,
        drive_root=drive_root,
        folder=folder,
        root=root,
        path=path,
    )
    other_feature: Feature = "share" if feature == "upload" else "upload"
    other = resolve(session, settings, other_feature)
    reason = _conflict(settings, feature, directory, other)
    if reason is not None:
        raise ConflictError(
            f"Cannot use that folder: {reason}", details={"directory": str(directory)}
        )
    if loc.kind == KIND_USB:
        assert loc.id is not None  # noqa: S101 - set by _prepare
        (directory / marker_name(feature)).write_text(loc.id + "\n", encoding="utf-8")
    previous = get_location(session, feature)
    set_setting(session, SETTING_KEYS[feature], loc.to_json())
    event, category = _EVENTS[feature]
    audit.record_audit_event(
        session,
        event=event,
        category=category,
        actor=actor,
        target_type="setting",
        target_id=SETTING_KEYS[feature],
        details={"location": loc.describe(), "previous": previous.describe(), "kind": loc.kind},
        **audit.request_context(context),
    )
    return status(session, settings, feature)
