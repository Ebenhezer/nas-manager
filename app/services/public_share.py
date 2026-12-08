"""Public share folder service (Phase 17).

The read-only opposite of the drop folder: users holding
``public_share:write`` fill ``NAS_PUBLIC_SHARE_DIR`` from the File manager,
and anyone with the link may browse it and download from it — no account.

What a visitor can reach is deliberately narrower than the File manager:

* The folder is internal (``NAS_PUBLIC_SHARE_DIR``) or the USB drive / NAS
  folder an admin chose (Phase 18, ``app.services.public_locations``); while
  that drive is unplugged the share answers 404, as when sharing is off.
* Paths are resolved with the File manager's jail (``resolve_in_root``) and,
  in addition, **no component may be a symlink** and **no component may start
  with a dot**. Hidden files and in-progress uploads (``.nas-upload-*``) are
  neither listed nor downloadable, even by a visitor who guesses the name.
* Only directories and regular files are listed; sockets, FIFOs and links
  never appear.
* Listings carry names, relative paths, sizes and dates — never absolute
  paths, owners or modes.
* Folder ZIPs are checked against ``NAS_PUBLIC_SHARE_ZIP_MAX_FILES`` and
  ``NAS_PUBLIC_SHARE_ZIP_MAX_BYTES`` *before* the first byte is sent, then
  streamed (``ZIP_STORED``, ZIP64) without a temporary file.

When sharing is off every lookup is a 404, so a disabled share does not
reveal that it exists.
"""

from __future__ import annotations

import os
import stat
import zipfile
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy.orm import Session

from app.core.config import Settings
from app.core.errors import BadRequestError, NotFoundError, PayloadTooLargeError
from app.schemas.public_share import PublicShareEntry
from app.services import public_locations
from app.services.files import resolve_in_root
from app.services.settings_service import public_share_enabled

_CHUNK_SIZE = 1024 * 1024
# Entries above this size are written with ZIP64 headers up front: a
# streamed entry cannot be patched afterwards.
_ZIP64_THRESHOLD = 1 << 31

_NOT_FOUND = "Not found"


def share_root(session: Session, settings: Settings) -> Path | None:
    """The share's folder now: internal, or the USB drive / NAS folder chosen
    in Settings (Phase 18); ``None`` while that drive is unavailable."""
    return public_locations.resolve(session, settings, "share")


def ensure_enabled(session: Session, settings: Settings) -> Path:
    """The share's folder; 404 while sharing is off or its drive is away."""
    if not public_share_enabled(session, settings):
        raise NotFoundError(_NOT_FOUND)
    root = share_root(session, settings)
    if root is None:
        raise NotFoundError(_NOT_FOUND)
    return root


def _hidden(name: str) -> bool:
    return name.startswith(".")


def resolve_public(root: Path, rel_path: str) -> Path:
    """Resolve a visitor-supplied path, refusing escapes (400) and hidden
    components or symlinks anywhere along the way (404, so nothing about
    them is confirmed)."""
    if "\x00" in rel_path:
        raise BadRequestError("Path contains a null byte")
    current = root
    for part in rel_path.strip("/").split("/"):
        if not part or part == ".":
            continue
        if part == "..":
            raise BadRequestError("Path escapes the managed root")
        if _hidden(part):
            raise NotFoundError(_NOT_FOUND)
        current = current / part
        try:
            st = current.lstat()
        except OSError:
            raise NotFoundError(_NOT_FOUND) from None
        if stat.S_ISLNK(st.st_mode):
            raise NotFoundError(_NOT_FOUND)
    # Defence in depth: the File manager's jail must agree.
    resolve_in_root(root, current.relative_to(root).as_posix())
    return current


def _entry(path: Path, root: Path, st: os.stat_result) -> PublicShareEntry:
    is_dir = stat.S_ISDIR(st.st_mode)
    return PublicShareEntry(
        name=path.name,
        path=path.relative_to(root).as_posix(),
        is_dir=is_dir,
        size=0 if is_dir else st.st_size,
        modified=datetime.fromtimestamp(st.st_mtime, tz=UTC),
    )


def list_public(
    session: Session, settings: Settings, rel_path: str
) -> tuple[str, list[PublicShareEntry]]:
    """``(relative path, entries)`` of a public folder, folders first."""
    root = ensure_enabled(session, settings)
    target = resolve_public(root, rel_path)
    if not target.is_dir():
        raise NotFoundError(_NOT_FOUND)
    entries: list[PublicShareEntry] = []
    for child in target.iterdir():
        if _hidden(child.name):
            continue
        try:
            st = child.lstat()  # never follow symlinks while listing
        except OSError:
            continue
        if stat.S_ISDIR(st.st_mode) or stat.S_ISREG(st.st_mode):
            entries.append(_entry(child, root, st))
    entries.sort(key=lambda entry: (not entry.is_dir, entry.name.lower()))
    rel = target.relative_to(root).as_posix()
    return ("" if rel == "." else rel), entries


def public_file(session: Session, settings: Settings, rel_path: str) -> Path:
    """The regular file a visitor asked for."""
    root = ensure_enabled(session, settings)
    target = resolve_public(root, rel_path)
    if not stat.S_ISREG(target.lstat().st_mode):
        raise NotFoundError(_NOT_FOUND)
    return target


def _walk(folder: Path) -> Iterator[tuple[Path, os.stat_result]]:
    """Every visible directory and regular file under ``folder`` (not itself),
    parents before children, never following symlinks."""
    for dirpath, dirnames, filenames in os.walk(folder, followlinks=False):
        base = Path(dirpath)
        # Prune hidden and symlinked directories in place so walk skips them.
        kept: list[str] = []
        for name in sorted(dirnames):
            if _hidden(name):
                continue
            path = base / name
            try:
                st = path.lstat()
            except OSError:
                continue
            if stat.S_ISDIR(st.st_mode):
                kept.append(name)
                yield path, st
        dirnames[:] = kept
        for name in sorted(filenames):
            if _hidden(name):
                continue
            path = base / name
            try:
                st = path.lstat()
            except OSError:
                continue
            if stat.S_ISREG(st.st_mode):
                yield path, st


class PublicZip:
    """A checked folder ready to stream: build with ``prepare_zip``."""

    def __init__(self, folder: Path, members: list[tuple[Path, os.stat_result]]) -> None:
        self.folder = folder
        self.members = members
        self.file_count = sum(1 for _, st in members if stat.S_ISREG(st.st_mode))
        self.total_bytes = sum(st.st_size for _, st in members if stat.S_ISREG(st.st_mode))

    @property
    def filename(self) -> str:
        name = self.folder.name or "public"
        return f"{name}.zip"

    def stream(self) -> Iterator[bytes]:
        """Yield the archive in chunks; members are named under the folder's
        own name so the ZIP unpacks into a single directory."""
        buffer = _ChunkBuffer()
        prefix = self.folder.name or "public"
        with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_STORED, allowZip64=True) as zf:
            for path, st in self.members:
                arcname = f"{prefix}/{path.relative_to(self.folder).as_posix()}"
                if stat.S_ISDIR(st.st_mode):
                    zf.writestr(zipfile.ZipInfo.from_file(path, arcname), b"")
                    yield from buffer.drain()
                    continue
                info = zipfile.ZipInfo.from_file(path, arcname)
                try:
                    # O_NOFOLLOW: a file swapped for a symlink since the walk is skipped.
                    source = os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), "rb")
                except OSError:
                    continue  # vanished, unreadable or now a link: skip it
                with source, zf.open(info, "w", force_zip64=st.st_size >= _ZIP64_THRESHOLD) as dest:
                    while chunk := source.read(_CHUNK_SIZE):
                        dest.write(chunk)
                        yield from buffer.drain()
                yield from buffer.drain()
        yield from buffer.drain()


class _ChunkBuffer:
    """Write-only, unseekable sink for ``ZipFile``: data is handed out by
    ``drain`` as it is produced, so memory stays at about one chunk."""

    def __init__(self) -> None:
        self._parts: list[bytes] = []

    def write(self, data: bytes, /) -> int:
        self._parts.append(bytes(data))
        return len(data)

    def flush(self) -> None:
        return None

    def close(self) -> None:
        return None

    def drain(self) -> Iterator[bytes]:
        if self._parts:
            data = b"".join(self._parts)
            self._parts.clear()
            yield data


def prepare_zip(session: Session, settings: Settings, rel_path: str) -> PublicZip:
    """Check a folder against the ZIP caps before anything is sent (413)."""
    root = ensure_enabled(session, settings)
    folder = resolve_public(root, rel_path)
    if not folder.is_dir():
        raise NotFoundError(_NOT_FOUND)
    members: list[tuple[Path, os.stat_result]] = []
    files = 0
    total = 0
    for path, st in _walk(folder):
        members.append((path, st))
        if stat.S_ISREG(st.st_mode):
            files += 1
            total += st.st_size
        if files > settings.public_share_zip_max_files:
            raise PayloadTooLargeError(
                "This folder has too many files to download as one ZIP",
                details={"max_files": settings.public_share_zip_max_files},
            )
        if total > settings.public_share_zip_max_bytes:
            raise PayloadTooLargeError(
                "This folder is too large to download as one ZIP",
                details={"max_bytes": settings.public_share_zip_max_bytes},
            )
    return PublicZip(folder, members)
