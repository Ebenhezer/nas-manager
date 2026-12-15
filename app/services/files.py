"""File manager service.

Every operation resolves the requested relative path against one of the
configured managed roots (the "jail") and refuses anything that would escape
it — absolute paths, ``..`` traversal, null bytes and symlinks that resolve
outside the root. All mutations (and downloads) are written to the audit log.

The service never follows symlinks while listing or searching (``lstat`` /
``os.walk`` without ``followlinks``), and uploads stream to a temporary file
in the destination directory before an atomic ``os.replace`` so a partial
upload never appears under the final name.
"""

from __future__ import annotations

import contextlib
import os
import shutil
import stat
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from dataclasses import field as dataclass_field
from datetime import UTC, datetime
from pathlib import Path, PurePath
from typing import TYPE_CHECKING, BinaryIO, TypedDict

from sqlalchemy.orm import Session

from app.core.config import Settings
from app.core.errors import BadRequestError, ConflictError, NotFoundError, PayloadTooLargeError
from app.models import User
from app.models.file_change import (
    CHANGE_CREATED,
    CHANGE_DELETED,
    CHANGE_MODIFIED,
    CHANGE_RENAMED,
)
from app.schemas.files import FileEntry
from app.services import audit, file_thumbnails, sync, zip_stream

if TYPE_CHECKING:
    from app.services.folder_access import GrantSpec, Scope

_CHUNK_SIZE = 1024 * 1024
_UPLOAD_TMP_PREFIX = ".nas-upload-"
RESUMABLE_TMP_PREFIX = ".nas-resumable-"
# Remote sync downloads (Phase 7) stage here before an atomic move into place.
REMOTE_TMP_PREFIX = ".nas-remote-"
TMP_PREFIXES = (_UPLOAD_TMP_PREFIX, RESUMABLE_TMP_PREFIX, REMOTE_TMP_PREFIX)


class _RequestContext(TypedDict, total=False):
    ip_address: str | None
    user_agent: str | None
    request_id: str | None


def _audit_ctx(context: dict[str, str | None] | None) -> _RequestContext:
    source = context or {}
    return {
        "ip_address": source.get("ip_address"),
        "user_agent": source.get("user_agent"),
        "request_id": source.get("request_id"),
    }


def resolve_root(settings: Settings, root_str: str) -> Path:
    """Return the configured root matching ``root_str`` (exact match only)."""
    candidate = Path(root_str or "").expanduser().resolve(strict=False)
    for root in settings.resolved_file_roots:
        resolved = root.resolve(strict=False)
        if candidate == resolved:
            return resolved
    raise NotFoundError("Unknown file root", details={"root": root_str})


def resolve_location(
    settings: Settings,
    root_str: str,
    *,
    allow_removable: bool = False,
    public_root: Path | None = None,
    shared_root: Path | None = None,
) -> Path:
    """A configured root, or (only when the caller checked ``removable:*``) a
    plugged-in USB drive (Phase 16), or (only when the caller checked
    ``public_share:*`` and passes the share's current folder as
    ``public_root``) the public share (Phase 17/18), or (only when the
    caller found it among the folders shared with them and passes it as
    ``shared_root``) one shared folder, which is then the jail (Phase 23).
    Other features keep using ``resolve_root``, so none of these can become
    a share or library."""
    try:
        return resolve_root(settings, root_str)
    except NotFoundError:
        candidate = Path(root_str or "").expanduser().resolve(strict=False)
        for extra in (public_root, shared_root):
            if extra is not None and candidate == extra.resolve(strict=False):
                return candidate
        if not allow_removable:
            raise
    from app.services import removable

    return removable.resolve_drive(settings, root_str)


def is_removable_root(settings: Settings, root: Path) -> bool:
    return root.parent == settings.removable_mount_dir


def is_synced_root(settings: Settings, root: Path) -> bool:
    """Whether changes under ``root`` go to the sync journal: only configured
    file roots — not USB drives (Phase 16) or the public share (Phase 17)."""
    resolved = root.expanduser().resolve(strict=False)
    return any(resolved == r.resolve(strict=False) for r in settings.resolved_file_roots)


def sync_root_of(settings: Settings, folder: Path) -> Path | None:
    """The configured file root that is or holds ``folder`` (or ``None``)."""
    resolved = folder.expanduser().resolve(strict=False)
    for root in settings.resolved_file_roots:
        base = root.resolve(strict=False)
        if resolved == base or resolved.is_relative_to(base):
            return base
    return None


def _journal(
    session: Session, settings: Settings, root: Path, *, nested: bool = False, **change: object
) -> None:
    """Record a change for mobile sync clients (``is_synced_root`` only).

    With ``nested`` (a shared folder opened as its own root, Phase 23) the
    change is recorded against the configured root holding ``root``, with
    the paths made relative to it, which is what sync clients mirror."""
    if not nested:
        if is_synced_root(settings, root):
            sync.record_change(session, root=str(root), **change)  # type: ignore[arg-type]
        return
    base = sync_root_of(settings, root)
    if base is None:
        return
    prefix = root.expanduser().resolve(strict=False).relative_to(base)
    for field in ("path", "old_path"):
        value = change.get(field)
        if isinstance(value, str):
            change[field] = (prefix / value).as_posix()
    sync.record_change(session, root=str(base), **change)  # type: ignore[arg-type]


def resolve_in_root(root: Path, rel_path: str) -> Path:
    """Resolve ``rel_path`` against ``root`` and refuse anything that escapes."""
    if "\x00" in rel_path:
        raise BadRequestError("Path contains a null byte")
    candidate = Path(rel_path)
    if candidate.is_absolute():
        raise BadRequestError("Absolute paths are not allowed")
    root_resolved = root.resolve(strict=False)
    target = (root_resolved / candidate).resolve(strict=False)
    if not target.is_relative_to(root_resolved):
        raise BadRequestError("Path escapes the managed root")
    return target


def sanitize_entry_name(name: str) -> str:
    """Validate a bare file/directory name (no separators, no traversal)."""
    if "\x00" in name:
        raise BadRequestError("Name contains a null byte")
    value = name.strip()
    if not value or value in {".", ".."}:
        raise BadRequestError("Invalid name")
    pure = PurePath(value)
    if pure.name != value or "/" in value or "\\" in value or value.startswith("~"):
        raise BadRequestError("Name must not contain path separators")
    if any(ord(c) < 32 for c in value):
        raise BadRequestError("Name contains control characters")
    return value


def _entry_for(path: Path, root: Path) -> FileEntry:
    st = path.lstat()  # never follow symlinks while listing
    return FileEntry(
        name=path.name,
        path=str(path.relative_to(root)),
        is_dir=stat.S_ISDIR(st.st_mode),
        size=st.st_size,
        modified=datetime.fromtimestamp(st.st_mtime, tz=UTC),
        mode=stat.filemode(st.st_mode),
        kind=file_thumbnails.preview_kind(path.name) if stat.S_ISREG(st.st_mode) else None,
    )


def list_dir(
    session: Session,
    settings: Settings,
    *,
    root_str: str,
    allow_removable: bool = False,
    public_root: Path | None = None,
    shared_root: Path | None = None,
    rel_path: str,
    scope: Scope | None = None,
) -> tuple[str, str, list[FileEntry]]:
    root = resolve_location(
        settings,
        root_str,
        allow_removable=allow_removable,
        public_root=public_root,
        shared_root=shared_root,
    )
    target = resolve_in_root(root, rel_path)
    if scope is not None:
        scope.require_read(target)
    if not target.is_dir():
        raise BadRequestError("Not a directory", details={"path": rel_path})
    children = [child for child in target.iterdir() if not child.name.startswith(TMP_PREFIXES)]
    if allow_removable and target == root.resolve(strict=False):
        from app.services.removable import DRIVE_ID_FILE

        # The drive's id marker (remote sync, private folders) is bookkeeping.
        children = [child for child in children if child.name != DRIVE_ID_FILE]
    entries: list[FileEntry] = []
    if scope is not None:
        scope.repair(target, children)
    for child in children:
        entry = _entry_for(child, root)
        if scope is not None and entry.is_dir:
            rel = scope.rel_of(child)
            if not scope.can_read(rel):
                continue  # private: not even its name is shown
            info = scope.describe(rel)
            entry.access = info["access"]
            entry.owner = info["owner"]
            entry.can_manage = info["can_manage"]
            entry.can_edit = info["can_edit"]
        entries.append(entry)
    entries.sort(key=lambda entry: (not entry.is_dir, entry.name.lower()))
    return str(root), rel_path, entries


def readable_file(
    settings: Settings,
    *,
    root_str: str,
    allow_removable: bool = False,
    public_root: Path | None = None,
    shared_root: Path | None = None,
    rel_path: str,
    scope: Scope | None = None,
) -> tuple[Path, Path]:
    """``(root, file)`` for a regular file the caller may read (not audited;
    downloads go through ``download_path``)."""
    root = resolve_location(
        settings,
        root_str,
        allow_removable=allow_removable,
        public_root=public_root,
        shared_root=shared_root,
    )
    target = resolve_in_root(root, rel_path)
    if scope is not None:
        scope.require_read(target)
    if not target.is_file():
        raise NotFoundError("File not found", details={"path": rel_path})
    return root, target


def download_path(
    session: Session,
    settings: Settings,
    *,
    root_str: str,
    allow_removable: bool = False,
    public_root: Path | None = None,
    shared_root: Path | None = None,
    rel_path: str,
    actor: User,
    context: dict[str, str | None] | None = None,
    scope: Scope | None = None,
    inline: bool = False,
    record: bool = True,
) -> Path:
    root, target = readable_file(
        settings,
        root_str=root_str,
        allow_removable=allow_removable,
        public_root=public_root,
        shared_root=shared_root,
        rel_path=rel_path,
        scope=scope,
    )
    details: dict[str, object] = {
        "root": str(root),
        "path": rel_path,
        "size": target.stat().st_size,
    }
    if inline:
        details["inline"] = True
    if not record:
        return target
    audit.record_audit_event(
        session,
        event=audit.FILE_DOWNLOADED,
        category=audit.CATEGORY_FILE,
        actor=actor,
        target_type="file",
        target_id=rel_path,
        details=details,
        **_audit_ctx(context),
        commit=False,
    )
    session.commit()
    return target


def prepare_upload_target(
    settings: Settings,
    *,
    root_str: str,
    allow_removable: bool = False,
    public_root: Path | None = None,
    shared_root: Path | None = None,
    rel_dir: str,
    filename: str,
    overwrite: bool,
    scope: Scope | None = None,
) -> tuple[Path, Path]:
    """Validate an upload destination and return ``(root, target)``."""
    root = resolve_location(
        settings,
        root_str,
        allow_removable=allow_removable,
        public_root=public_root,
        shared_root=shared_root,
    )
    directory = resolve_in_root(root, rel_dir)
    if scope is not None:
        scope.require_edit(directory)
    if not directory.is_dir():
        raise BadRequestError("Upload target is not a directory")
    name = sanitize_entry_name(filename)
    target = directory / name
    if target.exists() and not overwrite:
        raise ConflictError(
            "A file or directory with that name already exists", details={"name": name}
        )
    if target.exists() and target.is_dir():
        raise BadRequestError("Cannot overwrite a directory with a file")
    return root, target


def upload(
    session: Session,
    settings: Settings,
    *,
    root_str: str,
    allow_removable: bool = False,
    public_root: Path | None = None,
    shared_root: Path | None = None,
    rel_dir: str,
    filename: str,
    source: BinaryIO,
    overwrite: bool,
    actor: User,
    context: dict[str, str | None] | None = None,
    scope: Scope | None = None,
) -> FileEntry:
    root, target = prepare_upload_target(
        settings,
        root_str=root_str,
        allow_removable=allow_removable,
        public_root=public_root,
        shared_root=shared_root,
        rel_dir=rel_dir,
        filename=filename,
        overwrite=overwrite,
        scope=scope,
    )
    # A shared folder inside a NAS root journals against that root (Phase 23).
    journal_root = sync_root_of(settings, root) if shared_root is not None else None
    temporary = target.parent / f"{_UPLOAD_TMP_PREFIX}{uuid.uuid4().hex}.part"
    total = 0
    try:
        with temporary.open("wb") as out:
            while True:
                chunk = source.read(_CHUNK_SIZE)
                if not chunk:
                    break
                total += len(chunk)
                if total > settings.max_upload_bytes:
                    raise BadRequestError(
                        f"Upload exceeds the limit of {settings.max_upload_bytes} bytes",
                        details={"max_bytes": settings.max_upload_bytes},
                    )
                out.write(chunk)
    except Exception:
        temporary.unlink(missing_ok=True)
        raise
    return commit_staged(
        session,
        root=root,
        target=target,
        staged=temporary,
        size=total,
        overwrite=overwrite,
        actor=actor,
        context=context,
        journal=is_synced_root(settings, root) or journal_root is not None,
        journal_root=journal_root,
    )


def commit_staged(
    session: Session,
    *,
    root: Path,
    target: Path,
    staged: Path,
    size: int,
    overwrite: bool,
    actor: User,
    context: dict[str, str | None] | None = None,
    journal: bool = True,
    journal_root: Path | None = None,
) -> FileEntry:
    """Move a fully written temp file into place, then audit and journal it.

    Shared by the single-shot and the resumable upload paths. The overwrite
    rule and the jail are re-checked here because time has passed since the
    destination was validated; on any failure the staged file is removed.
    """
    try:
        existed = target.exists()
        if existed and not overwrite:
            raise ConflictError(
                "A file or directory with that name already exists",
                details={"name": target.name},
            )
        if existed and target.is_dir():
            raise BadRequestError("Cannot overwrite a directory with a file")
        # Defence in depth: re-check the final target stays inside the root.
        if not target.resolve(strict=False).is_relative_to(root.resolve(strict=False)):
            raise BadRequestError("Path escapes the managed root")
        os.replace(staged, target)
    except Exception:
        staged.unlink(missing_ok=True)
        raise

    rel_path = str(target.relative_to(root))
    audit.record_audit_event(
        session,
        event=audit.FILE_UPLOADED,
        category=audit.CATEGORY_FILE,
        actor=actor,
        target_type="file",
        target_id=rel_path,
        details={"root": str(root), "path": rel_path, "size": size, "overwrite": overwrite},
        **_audit_ctx(context),
        commit=False,
    )
    if journal:
        journal_path = rel_path
        if journal_root is not None:
            journal_path = target.resolve(strict=False).relative_to(journal_root).as_posix()
        sync.record_change(
            session,
            root=str(journal_root or root),
            path=journal_path,
            kind=CHANGE_MODIFIED if existed else CHANGE_CREATED,
            size_bytes=size,
            actor=actor,
        )
    session.commit()
    return _entry_for(target, root)


def mkdir(
    session: Session,
    settings: Settings,
    *,
    root_str: str,
    allow_removable: bool = False,
    public_root: Path | None = None,
    shared_root: Path | None = None,
    rel_path: str,
    name: str,
    actor: User,
    context: dict[str, str | None] | None = None,
    scope: Scope | None = None,
    visibility: str | None = None,
    grants: list[GrantSpec] | None = None,
) -> FileEntry:
    """Create a folder. With ``visibility`` (the New-folder dialog) the
    caller becomes its owner, and it can be made private or shared at once
    (Phase 22); a folder that can't be given the chosen visibility is
    removed again rather than left visible to everyone."""
    root = resolve_location(
        settings,
        root_str,
        allow_removable=allow_removable,
        public_root=public_root,
        shared_root=shared_root,
    )
    parent = resolve_in_root(root, rel_path)
    if scope is not None:
        scope.require_edit(parent)
    if not parent.is_dir():
        raise BadRequestError("Parent is not a directory")
    safe = sanitize_entry_name(name)
    target = parent / safe
    if target.exists():
        raise ConflictError(
            "A file or directory with that name already exists", details={"name": safe}
        )
    if (
        visibility is not None
        and visibility != "everyone"
        and (scope is None or scope.location is None)
    ):
        raise BadRequestError("Folders here can't be made private")
    target.mkdir()
    rule = None
    if visibility is not None and scope is not None and scope.location is not None:
        from app.services import folder_access

        try:
            _, rule = folder_access.set_access(
                scope,
                target,
                visibility=visibility,
                grants=grants or [],
                owner=actor,
                creating=True,
            )
        except Exception:
            session.rollback()
            with contextlib.suppress(OSError):
                target.rmdir()
            raise
    rel_path_new = str(target.relative_to(root))
    details: dict[str, object] = {"root": str(root), "path": rel_path_new}
    if visibility is not None:
        from app.services import folder_access

        details.update(folder_access.snapshot(rule) if rule is not None else {})
    audit.record_audit_event(
        session,
        event=audit.FILE_CREATED_DIR,
        category=audit.CATEGORY_FILE,
        actor=actor,
        target_type="directory",
        target_id=rel_path_new,
        details=details,
        **_audit_ctx(context),
        commit=False,
    )
    _journal(
        session,
        settings,
        root,
        nested=shared_root is not None,
        path=rel_path_new,
        kind=CHANGE_CREATED,
        is_dir=True,
        actor=actor,
    )
    session.commit()
    entry = _entry_for(target, root)
    if scope is not None:
        scope.reload()
        info = scope.describe(scope.rel_of(target))
        entry.access, entry.owner = info["access"], info["owner"]
        entry.can_manage, entry.can_edit = info["can_manage"], info["can_edit"]
    return entry


def rename(
    session: Session,
    settings: Settings,
    *,
    root_str: str,
    allow_removable: bool = False,
    public_root: Path | None = None,
    shared_root: Path | None = None,
    rel_path: str,
    new_name: str,
    actor: User,
    context: dict[str, str | None] | None = None,
    scope: Scope | None = None,
) -> FileEntry:
    root = resolve_location(
        settings,
        root_str,
        allow_removable=allow_removable,
        public_root=public_root,
        shared_root=shared_root,
    )
    source = resolve_in_root(root, rel_path)
    if source == root.resolve(strict=False):
        raise BadRequestError("Cannot rename the root directory")
    old_rule_rel = None
    if scope is not None:
        # The entry itself (a symlink is renamed, never followed) and its folder.
        lexical = root.resolve(strict=False) / rel_path
        scope.require_edit(lexical.parent)
        if lexical.is_dir() and not lexical.is_symlink():
            old_rule_rel = scope.require_edit(lexical)
    if not source.exists():
        raise NotFoundError("Not found", details={"path": rel_path})
    if public_root is not None:
        # Phase 19: renaming a protected folder would expose its files.
        from app.services import protected_folders

        protected_folders.refuse_if_protected(session, settings, source, action="renamed")
    safe = sanitize_entry_name(new_name)
    target = source.parent / safe
    if target.exists():
        raise ConflictError(
            "A file or directory with that name already exists", details={"name": safe}
        )
    is_dir = source.is_dir() and not source.is_symlink()
    source.rename(target)
    rel_path_new = str(target.relative_to(root))
    rel_path_old = str(source.relative_to(root))
    if scope is not None and old_rule_rel is not None:
        from app.services import folder_access

        folder_access.renamed(scope, old_rule_rel, scope.rel_of(target))
    audit.record_audit_event(
        session,
        event=audit.FILE_RENAMED,
        category=audit.CATEGORY_FILE,
        actor=actor,
        target_type="file",
        target_id=rel_path_new,
        details={"root": str(root), "from": rel_path, "to": rel_path_new},
        **_audit_ctx(context),
        commit=False,
    )
    _journal(
        session,
        settings,
        root,
        nested=shared_root is not None,
        path=rel_path_new,
        old_path=rel_path_old,
        kind=CHANGE_RENAMED,
        is_dir=is_dir,
        actor=actor,
    )
    session.commit()
    return _entry_for(target, root)


def delete(
    session: Session,
    settings: Settings,
    *,
    root_str: str,
    allow_removable: bool = False,
    public_root: Path | None = None,
    shared_root: Path | None = None,
    rel_path: str,
    recursive: bool,
    actor: User,
    context: dict[str, str | None] | None = None,
    scope: Scope | None = None,
) -> None:
    root = resolve_location(
        settings,
        root_str,
        allow_removable=allow_removable,
        public_root=public_root,
        shared_root=shared_root,
    )
    target = resolve_in_root(root, rel_path)
    if target == root.resolve(strict=False):
        raise BadRequestError("Cannot delete the root directory")
    rule_rel = None
    if scope is not None:
        lexical = root.resolve(strict=False) / rel_path
        scope.require_edit(lexical.parent)
        if lexical.is_dir() and not lexical.is_symlink():
            rule_rel = scope.require_edit(lexical)
            scope.require_subtree(lexical, edit=True)
    if not target.exists():
        raise NotFoundError("Not found", details={"path": rel_path})
    protected_id: str | None = None
    if public_root is not None:
        from app.services import protected_folders

        protected_id = protected_folders.is_protected_dir(session, settings, target)
    is_dir = target.is_dir() and not target.is_symlink()
    if is_dir:
        if recursive:
            shutil.rmtree(target)
        else:
            try:
                target.rmdir()  # succeeds only when the directory is empty
            except OSError as exc:
                raise BadRequestError(
                    "Directory is not empty; pass recursive=true to delete it and everything inside"
                ) from exc
    else:
        target.unlink()
    audit.record_audit_event(
        session,
        event=audit.FILE_DELETED,
        category=audit.CATEGORY_FILE,
        actor=actor,
        target_type="directory" if is_dir else "file",
        target_id=rel_path,
        details={"root": str(root), "path": rel_path, "recursive": recursive},
        **_audit_ctx(context),
        commit=False,
    )
    if protected_id is not None:
        from app.services import protected_folders

        protected_folders.forget_deleted(session, settings, protected_id)
    if scope is not None and rule_rel is not None:
        from app.services import folder_access

        folder_access.deleted(scope, rule_rel)
    _journal(
        session,
        settings,
        root,
        nested=shared_root is not None,
        path=str(target.relative_to(root.resolve(strict=False))),
        kind=CHANGE_DELETED,
        is_dir=is_dir,
        actor=actor,
    )
    session.commit()


def search(
    session: Session,
    settings: Settings,
    *,
    root_str: str,
    allow_removable: bool = False,
    public_root: Path | None = None,
    shared_root: Path | None = None,
    query: str,
    limit: int | None = None,
    scope: Scope | None = None,
) -> tuple[str, str, list[FileEntry]]:
    root = resolve_location(
        settings,
        root_str,
        allow_removable=allow_removable,
        public_root=public_root,
        shared_root=shared_root,
    )
    needle = query.strip().lower()
    if not needle:
        raise BadRequestError("Search query is required")
    cap = limit or settings.file_search_limit
    matches: list[FileEntry] = []
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        if scope is not None:
            scope.prune(Path(dirpath), dirnames)
        for name in dirnames + filenames:
            if name.startswith(TMP_PREFIXES):
                continue
            if needle in name.lower():
                matches.append(_entry_for(Path(dirpath) / name, root))
                if len(matches) >= cap:
                    return str(root), query, matches
    return str(root), query, matches


# ---------------------------------------------------------------------------
# Several items as one ZIP
# ---------------------------------------------------------------------------

ZIP_MAX_ITEMS = 1000


@dataclass
class FilesZip:
    """A checked selection ready to stream: build with ``prepare_zip``."""

    root: Path
    paths: list[str]
    filename: str
    members: list[zip_stream.Member] = dataclass_field(default_factory=list)
    files: int = 0
    bytes: int = 0

    def stream(self) -> Iterator[bytes]:
        return zip_stream.stream_zip(self.members)


def _unique_name(name: str, used: set[str]) -> str:
    candidate = name
    dot = name.rfind(".")
    stem, suffix = (name[:dot], name[dot:]) if dot > 0 else (name, "")
    counter = 1
    while candidate.lower() in used:
        candidate = f"{stem} ({counter}){suffix}"
        counter += 1
    used.add(candidate.lower())
    return candidate


def _zip_filename(root: Path, targets: list[Path]) -> str:
    """``<folder>.zip`` for one folder; otherwise named after the folder the
    items are in (the location when they come from several folders)."""
    if len(targets) == 1 and targets[0].is_dir():
        base = targets[0].name
    else:
        parents = {target.parent for target in targets}
        base = parents.pop().name if len(parents) == 1 else root.name
    return f"{base or 'files'}.zip"


def prepare_zip(
    settings: Settings,
    *,
    root_str: str,
    allow_removable: bool = False,
    public_root: Path | None = None,
    shared_root: Path | None = None,
    paths: list[str],
    scope: Scope | None = None,
) -> FilesZip:
    """Check a selection against the ZIP limits (413) before anything is sent.

    Selected items go at the top of the archive (folders keep their
    structure). Folders the caller can't open, symlinks, upload temp files
    and a USB drive's id file are left out.
    """
    selected = list(dict.fromkeys(path.strip("/") for path in paths))
    if not selected or "" in selected:
        raise BadRequestError("Choose the files or folders to download")
    if len(selected) > ZIP_MAX_ITEMS:
        raise BadRequestError(f"At most {ZIP_MAX_ITEMS} items per download")
    root = resolve_location(
        settings,
        root_str,
        allow_removable=allow_removable,
        public_root=public_root,
        shared_root=shared_root,
    ).resolve(strict=False)
    targets: list[Path] = []
    for rel_path in selected:
        target = resolve_in_root(root, rel_path)
        if scope is not None:
            scope.require_read(target)
        if target == root:
            raise BadRequestError("Choose the files or folders to download")
        try:
            st = target.lstat()
        except OSError:
            raise NotFoundError("File not found", details={"path": rel_path}) from None
        if not (stat.S_ISREG(st.st_mode) or stat.S_ISDIR(st.st_mode)):
            raise NotFoundError("File not found", details={"path": rel_path})
        targets.append(target)

    from app.services.removable import DRIVE_ID_FILE

    drive_id = root / DRIVE_ID_FILE if allow_removable else None
    archive = FilesZip(root=root, paths=selected, filename=_zip_filename(root, targets))

    def add(arcname: str, path: Path, st: os.stat_result) -> None:
        archive.members.append((arcname, path, st))
        if stat.S_ISREG(st.st_mode):
            archive.files += 1
            archive.bytes += st.st_size
        if archive.files > settings.file_zip_max_files:
            raise PayloadTooLargeError(
                "Too many files to download as one ZIP",
                details={"max_files": settings.file_zip_max_files},
            )
        if archive.bytes > settings.file_zip_max_bytes:
            raise PayloadTooLargeError(
                "The selection is too large to download as one ZIP",
                details={"max_bytes": settings.file_zip_max_bytes},
            )

    def skipped(path: Path, st: os.stat_result) -> bool:
        if path.name.startswith(TMP_PREFIXES) or path == drive_id:
            return True
        return not (stat.S_ISREG(st.st_mode) or stat.S_ISDIR(st.st_mode))

    used: set[str] = set()
    for target in targets:
        top = _unique_name(target.name, used)
        st = target.lstat()
        add(top, target, st)
        if not stat.S_ISDIR(st.st_mode):
            continue
        for dirpath, dirnames, filenames in os.walk(target, followlinks=False):
            base = Path(dirpath)
            dirnames.sort()
            if scope is not None:
                scope.prune(base, dirnames)
            prefix = f"{top}/{base.relative_to(target).as_posix()}".removesuffix("/.")
            for name in list(dirnames):
                child = base / name
                try:
                    child_st = child.lstat()
                except OSError:
                    dirnames.remove(name)
                    continue
                if skipped(child, child_st):
                    dirnames.remove(name)  # a symlink to a folder is not followed
                    continue
                add(f"{prefix}/{name}", child, child_st)
            for name in sorted(filenames):
                child = base / name
                try:
                    child_st = child.lstat()
                except OSError:
                    continue
                if not skipped(child, child_st):
                    add(f"{prefix}/{name}", child, child_st)
    return archive


def record_zip_download(
    session: Session,
    archive: FilesZip,
    *,
    actor: User,
    context: dict[str, str | None] | None = None,
) -> None:
    audit.record_audit_event(
        session,
        event=audit.FILE_ZIP_DOWNLOADED,
        category=audit.CATEGORY_FILE,
        actor=actor,
        target_type="file",
        target_id=archive.paths[0] if len(archive.paths) == 1 else None,
        details={
            "root": str(archive.root),
            "items": len(archive.paths),
            "files": archive.files,
            "size": archive.bytes,
            "paths": archive.paths[:100],
        },
        **_audit_ctx(context),
        commit=False,
    )
    session.commit()
