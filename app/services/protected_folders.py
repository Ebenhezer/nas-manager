"""Protected folders in the public share (Phase 19).

A protected folder is a **top-level** folder of the public share that opens
only with an access code. Visitors without an account may unlock one and
then have full control inside it: browse, download, ZIP, upload, new
folder, rename and delete. Staff holding ``public_share:protect`` protect
folders and manage them; when allowed in Settings, visitors may also create
their own.

Safety rules, in one place:

* Everything is off until an admin enables it (``NAS_PUBLIC_PROTECTED_*``
  or Settings). Turning it off never exposes a protected folder: the public
  share keeps refusing them (``app.services.public_share``).
* Codes are stored as Argon2id hashes. Unlocking is rate limited per client
  address, and a folder locks for a while after repeated failures from
  anywhere, so codes cannot be guessed quickly.
* An unlock is a *grant*: a random token in an HttpOnly cookie whose SHA-256
  digest is stored per folder, with an expiry. Changing a code, removing
  protection or deleting the folder revokes every grant for it.
* Visitor paths are resolved with the public share's jail
  (``public_share.resolve_public``): no ``..``, no hidden names, no symlinks.
  The protected folder itself cannot be renamed or deleted from inside.
* Storage is capped per file, per folder and for all protected folders
  together, and refused when the drive is nearly full. Visitor-created
  folders are capped in number and per address, and removed after
  ``NAS_PUBLIC_PROTECTED_IDLE_DAYS`` without use.
* The File manager cannot rename or move a protected folder (that would
  move its files out of protection); staff remove protection first.
"""

from __future__ import annotations

import errno
import os
import secrets
import shutil
import stat
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from sqlalchemy import delete, func, select, update
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.core.errors import (
    BadRequestError,
    ConflictError,
    FolderLockedError,
    ForbiddenError,
    InsufficientStorageError,
    NotFoundError,
    PayloadTooLargeError,
    QuotaExceededError,
    TooManyRequestsError,
    UnauthorizedError,
)
from app.db.base import utcnow_naive
from app.models import ProtectedFolder, ProtectedFolderGrant, User
from app.schemas.public_share import PublicShareEntry
from app.services import audit, public_share
from app.services.auth_service import _dummy_hash, generate_token, token_digest
from app.services.files import sanitize_entry_name
from app.services.passwords import hash_password, verify_password
from app.services.public_uploads import ensure_free_space, unique_path
from app.services.settings_service import (
    public_protected_enabled,
    public_protected_visitor_create,
)
from app.services.throttle import SlidingWindowThrottle

_NOT_FOUND = "Not found"
_UPLOAD_TMP_PREFIX = ".nas-upload-"
_MAX_CODE_LENGTH = 256
_MAX_NAME_BYTES = 255
_TOUCH_SECONDS = 60
_SWEEP_SECONDS = 3600

_sweep_lock = threading.Lock()
_last_sweep = 0.0


# ---------------------------------------------------------------------------
# Lookups
# ---------------------------------------------------------------------------


def share_root(session: Session, settings: Settings) -> Path:
    """The public share folder for staff operations (404 while it is unavailable)."""
    root = public_share.share_root(session, settings)
    if root is None:
        raise NotFoundError("The public share folder is not available")
    return root


def ensure_feature(session: Session, settings: Settings) -> Path:
    """The share root for visitor operations; 404 while the share or the
    protected-folder feature is off, so a disabled feature reveals nothing."""
    root = public_share.ensure_enabled(session, settings)
    if not public_protected_enabled(session, settings):
        raise NotFoundError(_NOT_FOUND)
    return root


def folder_or_404(session: Session, folder_id: str) -> ProtectedFolder:
    row = session.get(ProtectedFolder, folder_id) if len(folder_id) <= 16 else None
    if row is None:
        raise NotFoundError(_NOT_FOUND)
    return row


def folder_path(root: Path, row: ProtectedFolder) -> Path:
    """The protected folder on disk: a real directory, never a link (404)."""
    path = root / row.name
    try:
        st = path.lstat()
    except OSError:
        raise NotFoundError(_NOT_FOUND) from None
    if not stat.S_ISDIR(st.st_mode):
        raise NotFoundError(_NOT_FOUND)
    return path


def is_protected_dir(session: Session, settings: Settings, path: Path) -> str | None:
    """The protected folder id when ``path`` is one (a direct child of the
    share root, matched by name ignoring case or by identity on disk)."""
    root = public_share.share_root(session, settings)
    if root is None:
        return None
    try:
        if path.parent.resolve() != root.resolve():
            return None
    except OSError:
        return None
    return public_share.protected_in(session, root).match(path)


def refuse_if_protected(session: Session, settings: Settings, path: Path, *, action: str) -> None:
    """Used by the File manager: a protected folder cannot be renamed or
    moved, because its files would leave the protection with it."""
    if is_protected_dir(session, settings, path) is not None:
        raise BadRequestError(
            f"“{path.name}” is a protected folder and cannot be {action}. "
            "Remove its protection first (Settings → Protected folders)."
        )


def forget_deleted(session: Session, settings: Settings, folder_id: str) -> None:
    """The File manager deleted a protected folder: drop its record."""
    row = session.get(ProtectedFolder, folder_id)
    if row is not None:
        session.delete(row)


# ---------------------------------------------------------------------------
# Validation helpers
# ---------------------------------------------------------------------------


def validate_code(settings: Settings, code: str) -> str:
    if len(code) < settings.public_protected_code_min_length:
        raise BadRequestError(
            f"The access code must be at least {settings.public_protected_code_min_length} "
            "characters long",
            details={"min_length": settings.public_protected_code_min_length},
        )
    if len(code) > _MAX_CODE_LENGTH:
        raise BadRequestError("The access code is too long")
    if code != code.strip():
        raise BadRequestError("The access code may not start or end with a space")
    return code


def _clean_name(name: str) -> str:
    safe = sanitize_entry_name(name.strip())
    if safe.startswith("."):
        raise BadRequestError("Names may not start with a dot")
    if len(safe.encode("utf-8")) > _MAX_NAME_BYTES:
        raise BadRequestError("The name is too long")
    return safe


def _name_taken(session: Session, name: str) -> bool:
    key = public_share.name_key(name)
    return any(
        public_share.name_key(existing) == key
        for existing in session.execute(select(ProtectedFolder.name)).scalars()
    )


def _new_id(session: Session) -> str:
    while True:
        candidate = secrets.token_urlsafe(9)  # 12 URL-safe characters
        if session.get(ProtectedFolder, candidate) is None:
            return candidate


def _now() -> datetime:
    return utcnow_naive()


def _aware(value: datetime | None) -> datetime | None:
    """SQLite hands datetimes back naive; compare everything as naive UTC."""
    if value is None:
        return None
    return value.astimezone(UTC).replace(tzinfo=None) if value.tzinfo else value


def _measure(folder: Path) -> int:
    total = 0
    for dirpath, _dirnames, filenames in os.walk(folder, followlinks=False):
        for name in filenames:
            try:
                st = os.lstat(os.path.join(dirpath, name))
            except OSError:
                continue
            if stat.S_ISREG(st.st_mode):
                total += st.st_size
    return total


def _total_used(session: Session) -> int:
    return int(
        session.execute(select(func.coalesce(func.sum(ProtectedFolder.used_bytes), 0))).scalar_one()
    )


# ---------------------------------------------------------------------------
# Creating and protecting
# ---------------------------------------------------------------------------


def create(
    session: Session,
    settings: Settings,
    *,
    name: str,
    code: str,
    actor: User | None,
    ip_address: str | None,
    create_throttle: SlidingWindowThrottle | None,
    context: dict[str, str | None] | None = None,
) -> ProtectedFolder:
    """Make a new protected folder at the top of the share.

    ``actor`` is ``None`` for a visitor: that needs the visitor switch, and
    is capped by ``NAS_PUBLIC_PROTECTED_MAX_FOLDERS`` and per address.
    """
    root = ensure_feature(session, settings) if actor is None else share_root(session, settings)
    maybe_sweep(session, settings)
    ctx = audit.request_context(context or {})
    if actor is None:
        if not public_protected_visitor_create(session, settings):
            raise ForbiddenError("Creating protected folders is turned off")
        visitor_count = session.execute(
            select(func.count())
            .select_from(ProtectedFolder)
            .where(ProtectedFolder.created_by_visitor.is_(True))
        ).scalar_one()
        if visitor_count >= settings.public_protected_max_folders:
            audit.record_audit_event(
                session,
                event=audit.PUBLIC_PROTECTED_CREATE_REJECTED,
                category=audit.CATEGORY_PUBLIC_PROTECTED,
                outcome=audit.OUTCOME_FAILURE,
                target_type="client",
                target_id=f"ip:{ip_address or 'unknown'}"[:64],
                details={
                    "reason": "max_folders",
                    "max_folders": settings.public_protected_max_folders,
                },
                **ctx,
            )
            raise ConflictError("No more protected folders can be created right now")
    safe = _clean_name(name)
    validate_code(settings, code)
    if _name_taken(session, safe):
        raise ConflictError("A protected folder with that name already exists")
    target = root / safe
    if os.path.lexists(target):
        raise ConflictError("A folder with that name already exists", details={"name": safe})
    if actor is None and create_throttle is not None:
        # Counted only for requests that would create a folder.
        state = create_throttle.check(f"ip:{ip_address or 'unknown'}")
        if not state.allowed:
            raise TooManyRequestsError(
                "You have created too many protected folders; try again later",
                details={"retry_after_seconds": state.retry_after_seconds},
                headers={"Retry-After": str(state.retry_after_seconds)},
            )
    ensure_free_space(settings, root)
    try:
        target.mkdir()
    except FileExistsError:
        raise ConflictError(
            "A folder with that name already exists", details={"name": safe}
        ) from None
    now = _now()
    row = ProtectedFolder(
        id=_new_id(session),
        name=safe,
        code_hash=hash_password(code, settings),
        quota_bytes=settings.public_protected_quota_bytes,
        used_bytes=0,
        created_by_user_id=actor.id if actor is not None else None,
        created_by_visitor=actor is None,
        created_ip=(ip_address or None),
        created_at=now,
        last_access_at=now,
        code_changed_at=now,
    )
    session.add(row)
    session.flush()
    audit.record_audit_event(
        session,
        event=audit.PUBLIC_PROTECTED_CREATED,
        category=audit.CATEGORY_PUBLIC_PROTECTED,
        actor=actor,
        target_type="protected_folder",
        target_id=row.id,
        details={"name": safe, "by_visitor": actor is None},
        **ctx,
        commit=False,
    )
    session.commit()
    return row


def protect_existing(
    session: Session,
    settings: Settings,
    *,
    name: str,
    code: str,
    actor: User,
    context: dict[str, str | None] | None = None,
) -> ProtectedFolder:
    """Staff: put an access code on a folder that is already at the top of the share."""
    root = share_root(session, settings)
    safe = _clean_name(name)
    validate_code(settings, code)
    target = root / safe
    try:
        st = target.lstat()
    except OSError:
        raise NotFoundError("There is no folder with that name at the top of the share") from None
    if not stat.S_ISDIR(st.st_mode):
        raise BadRequestError("Only folders can be protected")
    if _name_taken(session, safe) or public_share.protected_in(session, root).match(target, st):
        raise ConflictError("That folder is already protected")
    now = _now()
    row = ProtectedFolder(
        id=_new_id(session),
        name=safe,
        code_hash=hash_password(code, settings),
        quota_bytes=settings.public_protected_quota_bytes,
        used_bytes=_measure(target),
        created_by_user_id=actor.id,
        created_by_visitor=False,
        created_at=now,
        last_access_at=now,
        code_changed_at=now,
    )
    session.add(row)
    session.flush()
    audit.record_audit_event(
        session,
        event=audit.PUBLIC_PROTECTED_CREATED,
        category=audit.CATEGORY_PUBLIC_PROTECTED,
        actor=actor,
        target_type="protected_folder",
        target_id=row.id,
        details={"name": safe, "by_visitor": False, "existing": True},
        **audit.request_context(context or {}),
        commit=False,
    )
    session.commit()
    return row


# ---------------------------------------------------------------------------
# Unlocking and grants
# ---------------------------------------------------------------------------


def _client_key(ip_address: str | None) -> str:
    return f"ip:{ip_address or 'unknown'}"


def check_unlock_rate(throttle: SlidingWindowThrottle | None, ip_address: str | None) -> None:
    if throttle is None:
        return
    state = throttle.check(_client_key(ip_address))
    if not state.allowed:
        raise TooManyRequestsError(
            "Too many attempts; try again later",
            details={"retry_after_seconds": state.retry_after_seconds},
            headers={"Retry-After": str(state.retry_after_seconds)},
        )


def _record_failure(
    session: Session,
    settings: Settings,
    row: ProtectedFolder,
    *,
    ip_address: str | None,
    should_audit: bool,
    ctx: audit.RequestContext,
) -> None:
    now = _now()
    first = _aware(row.first_failure_at)
    if first is None or (now - first).total_seconds() > settings.public_protected_lockout_seconds:
        row.failed_attempts = 0
        row.first_failure_at = now
    row.failed_attempts += 1
    if row.failed_attempts >= settings.public_protected_lockout_failures:
        row.locked_until = now + timedelta(seconds=settings.public_protected_lockout_seconds)
        row.failed_attempts = 0
        row.first_failure_at = None
        audit.record_audit_event(
            session,
            event=audit.PUBLIC_PROTECTED_LOCKED_OUT,
            category=audit.CATEGORY_PUBLIC_PROTECTED,
            outcome=audit.OUTCOME_FAILURE,
            target_type="protected_folder",
            target_id=row.id,
            details={
                "name": row.name,
                "lockout_seconds": settings.public_protected_lockout_seconds,
            },
            **ctx,
            commit=False,
        )
    if should_audit:
        audit.record_audit_event(
            session,
            event=audit.PUBLIC_PROTECTED_UNLOCK_FAILED,
            category=audit.CATEGORY_PUBLIC_PROTECTED,
            outcome=audit.OUTCOME_FAILURE,
            target_type="protected_folder",
            target_id=row.id,
            details={"name": row.name, "client": _client_key(ip_address)},
            **ctx,
            commit=False,
        )
    session.commit()


def _check_lockout(row: ProtectedFolder) -> None:
    until = _aware(row.locked_until)
    if until is not None and until > _now():
        retry = max(1, int((until - _now()).total_seconds()))
        raise TooManyRequestsError(
            "This folder is temporarily locked after too many wrong codes; try again later",
            details={"retry_after_seconds": retry},
            headers={"Retry-After": str(retry)},
        )


def verify_code(
    session: Session,
    settings: Settings,
    row: ProtectedFolder,
    code: str,
    *,
    ip_address: str | None,
    throttle: SlidingWindowThrottle | None,
    audit_once: bool,
    context: dict[str, str | None] | None = None,
) -> None:
    """Check a code against the folder, counting failures (401 when wrong)."""
    check_unlock_rate(throttle, ip_address)
    _check_lockout(row)
    if not verify_password(code, row.code_hash, settings):
        _record_failure(
            session,
            settings,
            row,
            ip_address=ip_address,
            should_audit=audit_once,
            ctx=audit.request_context(context or {}),
        )
        raise UnauthorizedError("Wrong access code")
    row.failed_attempts = 0
    row.first_failure_at = None


def unlock(
    session: Session,
    settings: Settings,
    *,
    folder_id: str,
    code: str,
    token: str | None,
    ip_address: str | None,
    throttle: SlidingWindowThrottle | None,
    audit_once: bool,
    context: dict[str, str | None] | None = None,
) -> tuple[str, ProtectedFolder]:
    """Check the code and grant this browser access; returns ``(token, folder)``.

    ``token`` is the visitor's existing grant cookie (one cookie covers every
    folder they unlock); a new one is made when they have none.
    """
    ensure_feature(session, settings)
    row = session.get(ProtectedFolder, folder_id) if len(folder_id) <= 16 else None
    if row is None:
        check_unlock_rate(throttle, ip_address)
        verify_password(code, _dummy_hash(settings), settings)  # equal timing
        raise NotFoundError(_NOT_FOUND)
    verify_code(
        session,
        settings,
        row,
        code,
        ip_address=ip_address,
        throttle=throttle,
        audit_once=audit_once,
        context=context,
    )
    raw = issue_grant(session, settings, row, token=token, ip_address=ip_address)
    audit.record_audit_event(
        session,
        event=audit.PUBLIC_PROTECTED_UNLOCKED,
        category=audit.CATEGORY_PUBLIC_PROTECTED,
        target_type="protected_folder",
        target_id=row.id,
        details={"name": row.name, "client": _client_key(ip_address)},
        **audit.request_context(context or {}),
        commit=False,
    )
    session.commit()
    return raw, row


def issue_grant(
    session: Session,
    settings: Settings,
    row: ProtectedFolder,
    *,
    token: str | None,
    ip_address: str | None,
) -> str:
    """Let this browser open ``row`` (the caller commits). Returns the raw
    cookie token: the visitor's existing one when they have one."""
    raw = token if token and 16 <= len(token) <= 128 else generate_token()
    digest = token_digest(raw)
    now = _now()
    session.execute(
        delete(ProtectedFolderGrant).where(
            ProtectedFolderGrant.token_hash == digest, ProtectedFolderGrant.folder_id == row.id
        )
    )
    session.add(
        ProtectedFolderGrant(
            token_hash=digest,
            folder_id=row.id,
            created_at=now,
            expires_at=now + timedelta(seconds=settings.public_protected_grant_seconds),
            created_ip=ip_address,
        )
    )
    row.last_access_at = now
    return raw


def lock(session: Session, *, folder_id: str, token: str | None) -> None:
    """Forget this browser's grant for one folder."""
    if not token:
        return
    session.execute(
        delete(ProtectedFolderGrant).where(
            ProtectedFolderGrant.token_hash == token_digest(token),
            ProtectedFolderGrant.folder_id == folder_id,
        )
    )
    session.commit()


def has_grant(session: Session, *, folder_id: str, token: str | None) -> bool:
    if not token or len(token) > 128:
        return False
    found = session.execute(
        select(ProtectedFolderGrant.id).where(
            ProtectedFolderGrant.token_hash == token_digest(token),
            ProtectedFolderGrant.folder_id == folder_id,
            ProtectedFolderGrant.expires_at > _now(),
        )
    ).first()
    return found is not None


def unlocked_ids(session: Session, token: str | None) -> set[str]:
    """Folders this browser has unlocked and may still open."""
    if not token or len(token) > 128:
        return set()
    return set(
        session.execute(
            select(ProtectedFolderGrant.folder_id).where(
                ProtectedFolderGrant.token_hash == token_digest(token),
                ProtectedFolderGrant.expires_at > _now(),
            )
        ).scalars()
    )


@dataclass
class Access:
    root: Path
    row: ProtectedFolder
    folder: Path


def require_access(
    session: Session, settings: Settings, *, folder_id: str, token: str | None
) -> Access:
    """The unlocked folder, or 403 ``locked`` when this browser has no grant."""
    root = ensure_feature(session, settings)
    row = folder_or_404(session, folder_id)
    if not has_grant(session, folder_id=row.id, token=token):
        raise FolderLockedError("This folder is locked; enter its access code")
    folder = folder_path(root, row)
    now = _now()
    last = _aware(row.last_access_at)
    if last is None or (now - last).total_seconds() >= _TOUCH_SECONDS:
        row.last_access_at = now
        session.commit()
    return Access(root, row, folder)


def _revoke_grants(session: Session, folder_id: str) -> None:
    session.execute(delete(ProtectedFolderGrant).where(ProtectedFolderGrant.folder_id == folder_id))


# ---------------------------------------------------------------------------
# Inside an unlocked folder
# ---------------------------------------------------------------------------


def _resolve(folder: Path, rel_path: str) -> Path:
    return public_share.resolve_public(folder, rel_path)


def _rel(folder: Path, path: Path) -> str:
    rel = path.relative_to(folder).as_posix()
    return "" if rel == "." else rel


def list_entries(access: Access, rel_path: str) -> tuple[str, list[PublicShareEntry]]:
    target = _resolve(access.folder, rel_path)
    if not target.is_dir():
        raise NotFoundError(_NOT_FOUND)
    entries: list[PublicShareEntry] = []
    for child in target.iterdir():
        if child.name.startswith("."):
            continue
        try:
            st = child.lstat()
        except OSError:
            continue
        if stat.S_ISDIR(st.st_mode) or stat.S_ISREG(st.st_mode):
            is_dir = stat.S_ISDIR(st.st_mode)
            entries.append(
                PublicShareEntry(
                    name=child.name,
                    path=_rel(access.folder, child),
                    is_dir=is_dir,
                    size=0 if is_dir else st.st_size,
                    modified=datetime.fromtimestamp(st.st_mtime, tz=UTC),
                )
            )
    entries.sort(key=lambda entry: (not entry.is_dir, entry.name.lower()))
    return _rel(access.folder, target), entries


def file_path(access: Access, rel_path: str) -> Path:
    target = _resolve(access.folder, rel_path)
    if not stat.S_ISREG(target.lstat().st_mode):
        raise NotFoundError(_NOT_FOUND)
    return target


def prepare_zip(settings: Settings, access: Access, rel_path: str) -> public_share.PublicZip:
    target = _resolve(access.folder, rel_path)
    if not target.is_dir():
        raise NotFoundError(_NOT_FOUND)
    return public_share.zip_folder(settings, target)


def _audit_inside(
    session: Session,
    event: str,
    access: Access,
    details: dict[str, object],
    context: dict[str, str | None] | None,
) -> None:
    audit.record_audit_event(
        session,
        event=event,
        category=audit.CATEGORY_PUBLIC_PROTECTED,
        target_type="protected_folder",
        target_id=access.row.id,
        details={"folder": access.row.name, **details},
        **audit.request_context(context or {}),
        commit=False,
    )


def make_dir(
    session: Session,
    access: Access,
    *,
    parent: str,
    name: str,
    context: dict[str, str | None] | None = None,
) -> PublicShareEntry:
    directory = _resolve(access.folder, parent)
    if not directory.is_dir():
        raise NotFoundError(_NOT_FOUND)
    safe = _clean_name(name)
    target = directory / safe
    if os.path.lexists(target):
        raise ConflictError(
            "A file or folder with that name already exists", details={"name": safe}
        )
    target.mkdir()
    _audit_inside(
        session,
        audit.PUBLIC_PROTECTED_FOLDER_CREATED,
        access,
        {"path": _rel(access.folder, target)},
        context,
    )
    session.commit()
    st = target.lstat()
    return PublicShareEntry(
        name=safe,
        path=_rel(access.folder, target),
        is_dir=True,
        size=0,
        modified=datetime.fromtimestamp(st.st_mtime, tz=UTC),
    )


def rename_entry(
    session: Session,
    access: Access,
    *,
    path: str,
    new_name: str,
    context: dict[str, str | None] | None = None,
) -> PublicShareEntry:
    source = _resolve(access.folder, path)
    if source == access.folder:
        raise BadRequestError("The protected folder itself cannot be renamed here")
    safe = _clean_name(new_name)
    target = source.parent / safe
    if os.path.lexists(target):
        raise ConflictError(
            "A file or folder with that name already exists", details={"name": safe}
        )
    old = _rel(access.folder, source)
    source.rename(target)
    _audit_inside(
        session,
        audit.PUBLIC_PROTECTED_ENTRY_RENAMED,
        access,
        {"from": old, "to": _rel(access.folder, target)},
        context,
    )
    session.commit()
    st = target.lstat()
    is_dir = stat.S_ISDIR(st.st_mode)
    return PublicShareEntry(
        name=safe,
        path=_rel(access.folder, target),
        is_dir=is_dir,
        size=0 if is_dir else st.st_size,
        modified=datetime.fromtimestamp(st.st_mtime, tz=UTC),
    )


def delete_entry(
    session: Session,
    access: Access,
    *,
    path: str,
    context: dict[str, str | None] | None = None,
) -> None:
    target = _resolve(access.folder, path)
    if target == access.folder:
        raise BadRequestError("The protected folder itself cannot be deleted here")
    st = target.lstat()
    if stat.S_ISDIR(st.st_mode):
        freed = _measure(target)
        shutil.rmtree(target)
    else:
        freed = st.st_size
        target.unlink()
    session.execute(
        update(ProtectedFolder)
        .where(ProtectedFolder.id == access.row.id)
        .values(used_bytes=func.max(ProtectedFolder.used_bytes - freed, 0))
    )
    _audit_inside(
        session,
        audit.PUBLIC_PROTECTED_ENTRY_DELETED,
        access,
        {"path": _rel(access.folder, target), "bytes": freed},
        context,
    )
    session.commit()


def upload_limit(session: Session, settings: Settings, access: Access) -> int:
    """The most bytes one upload into this folder may have right now (413 when 0)."""
    session.refresh(access.row)
    folder_left = access.row.quota_bytes - access.row.used_bytes
    total_left = settings.public_protected_total_bytes - _total_used(session)
    limit = min(settings.public_protected_max_file_bytes, folder_left, total_left)
    if limit <= 0:
        raise QuotaExceededError(
            "This folder is full" if folder_left <= 0 else "The protected area is full",
            details={"quota_bytes": access.row.quota_bytes, "used_bytes": access.row.used_bytes},
        )
    return limit


def start_upload(
    session: Session,
    settings: Settings,
    access: Access,
    *,
    parent: str,
    filename: str,
    declared: int | None,
) -> tuple[Path, str, int]:
    """Checks before any of the body is read: ``(directory, name, byte limit)``."""
    directory = _resolve(access.folder, parent)
    if not directory.is_dir():
        raise NotFoundError(_NOT_FOUND)
    name = _clean_name(filename)
    limit = upload_limit(session, settings, access)
    if declared is not None and declared > limit:
        if declared > settings.public_protected_max_file_bytes:
            raise PayloadTooLargeError(
                "The file is larger than the upload limit of "
                f"{settings.public_protected_max_file_bytes} bytes",
                details={"max_file_bytes": settings.public_protected_max_file_bytes},
            )
        raise QuotaExceededError("There is not enough room left in this folder for that file")
    ensure_free_space(settings, directory, declared or 0)
    return directory, name, limit


def staging_path(directory: Path) -> Path:
    return directory / f"{_UPLOAD_TMP_PREFIX}{secrets.token_hex(16)}.part"


def write_chunks(out_path: Path, chunks: Iterator[bytes], limit: int) -> int:
    """Synchronous variant for tests and scripts; the API streams itself."""
    total = 0
    with out_path.open("wb") as out:
        for chunk in chunks:
            total += len(chunk)
            if total > limit:
                raise QuotaExceededError("The file does not fit in this folder")
            out.write(chunk)
    return total


def finish_upload(
    session: Session,
    settings: Settings,
    access: Access,
    *,
    directory: Path,
    name: str,
    staged: Path,
    size: int,
    context: dict[str, str | None] | None = None,
) -> PublicShareEntry:
    """Reserve the space and move the staged file into place (never overwrites)."""
    try:
        result = session.execute(
            update(ProtectedFolder)
            .where(
                ProtectedFolder.id == access.row.id,
                ProtectedFolder.used_bytes + size <= ProtectedFolder.quota_bytes,
            )
            .values(used_bytes=ProtectedFolder.used_bytes + size)
        )
        if result.rowcount != 1:
            raise QuotaExceededError("There is not enough room left in this folder for that file")
        if _total_used(session) > settings.public_protected_total_bytes:
            raise QuotaExceededError("The protected area is full")
        final = unique_path(directory, name)
        os.replace(staged, final)
    except BaseException:
        session.rollback()
        staged.unlink(missing_ok=True)
        raise
    _audit_inside(
        session,
        audit.PUBLIC_PROTECTED_UPLOADED,
        access,
        {"path": _rel(access.folder, final), "bytes": size},
        context,
    )
    session.commit()
    st = final.lstat()
    return PublicShareEntry(
        name=final.name,
        path=_rel(access.folder, final),
        is_dir=False,
        size=st.st_size,
        modified=datetime.fromtimestamp(st.st_mtime, tz=UTC),
    )


def friendly_os_error(exc: OSError) -> Exception:
    if exc.errno == errno.ENOSPC:
        return InsufficientStorageError("The drive is full")
    return exc


# ---------------------------------------------------------------------------
# Managing a folder (code holder or staff)
# ---------------------------------------------------------------------------


def change_code(
    session: Session,
    settings: Settings,
    row: ProtectedFolder,
    *,
    new_code: str,
    actor: User | None,
    context: dict[str, str | None] | None = None,
) -> None:
    """Set a new code and revoke every grant (callers re-grant the visitor
    who changed it). The caller has already checked the current code or
    the staff permission."""
    validate_code(settings, new_code)
    row.code_hash = hash_password(new_code, settings)
    row.code_changed_at = _now()
    row.failed_attempts = 0
    row.first_failure_at = None
    row.locked_until = None
    _revoke_grants(session, row.id)
    audit.record_audit_event(
        session,
        event=audit.PUBLIC_PROTECTED_CODE_CHANGED,
        category=audit.CATEGORY_PUBLIC_PROTECTED,
        actor=actor,
        target_type="protected_folder",
        target_id=row.id,
        details={"name": row.name, "by_visitor": actor is None},
        **audit.request_context(context or {}),
        commit=False,
    )
    session.commit()


def set_quota(
    session: Session,
    row: ProtectedFolder,
    *,
    quota_bytes: int,
    actor: User,
    context: dict[str, str | None] | None = None,
) -> None:
    old = row.quota_bytes
    row.quota_bytes = quota_bytes
    audit.record_audit_event(
        session,
        event=audit.PUBLIC_PROTECTED_QUOTA_CHANGED,
        category=audit.CATEGORY_PUBLIC_PROTECTED,
        actor=actor,
        target_type="protected_folder",
        target_id=row.id,
        details={"name": row.name, "from": old, "to": quota_bytes},
        **audit.request_context(context or {}),
        commit=False,
    )
    session.commit()


def delete_folder(
    session: Session,
    settings: Settings,
    row: ProtectedFolder,
    *,
    actor: User | None,
    root: Path | None,
    reason: str = "deleted",
    context: dict[str, str | None] | None = None,
) -> None:
    """Delete the folder with everything in it, and its record and grants."""
    if root is not None:
        path = root / row.name
        try:
            st = path.lstat()
        except OSError:
            st = None
        if st is not None and stat.S_ISDIR(st.st_mode):
            shutil.rmtree(path)
    audit.record_audit_event(
        session,
        event=audit.PUBLIC_PROTECTED_DELETED,
        category=audit.CATEGORY_PUBLIC_PROTECTED,
        actor=actor,
        target_type="protected_folder",
        target_id=row.id,
        details={"name": row.name, "by_visitor": actor is None, "reason": reason},
        **audit.request_context(context or {}),
        commit=False,
    )
    session.delete(row)
    session.commit()


def remove_protection(
    session: Session,
    row: ProtectedFolder,
    *,
    actor: User,
    context: dict[str, str | None] | None = None,
) -> None:
    """Staff: drop the code and keep the files. The folder becomes an
    ordinary public share folder that anyone can browse."""
    audit.record_audit_event(
        session,
        event=audit.PUBLIC_PROTECTED_REMOVED,
        category=audit.CATEGORY_PUBLIC_PROTECTED,
        actor=actor,
        target_type="protected_folder",
        target_id=row.id,
        details={"name": row.name},
        **audit.request_context(context or {}),
        commit=False,
    )
    session.delete(row)
    session.commit()


# ---------------------------------------------------------------------------
# Housekeeping and the staff overview
# ---------------------------------------------------------------------------


@dataclass
class FolderInfo:
    row: ProtectedFolder
    exists: bool
    expires_at: datetime | None


def expires_at(settings: Settings, row: ProtectedFolder) -> datetime | None:
    if not row.created_by_visitor or not settings.public_protected_idle_days:
        return None
    last = _aware(row.last_access_at) or _now()
    return last + timedelta(days=settings.public_protected_idle_days)


def overview(session: Session, settings: Settings) -> list[FolderInfo]:
    root = public_share.share_root(session, settings)
    rows = session.execute(select(ProtectedFolder).order_by(ProtectedFolder.name)).scalars().all()
    infos: list[FolderInfo] = []
    for row in rows:
        exists = False
        if root is not None:
            try:
                exists = stat.S_ISDIR((root / row.name).lstat().st_mode)
            except OSError:
                exists = False
        infos.append(FolderInfo(row, exists, expires_at(settings, row)))
    return infos


def sweep(
    session: Session,
    settings: Settings,
    *,
    actor: User | None = None,
    context: dict[str, str | None] | None = None,
) -> dict[str, int]:
    """Remove idle visitor folders, recount usage and purge expired grants.

    A record whose folder is not there is **kept**: the share may have moved
    to another drive, and if the old one comes back its folders must still
    be protected. Staff delete such records explicitly.
    """
    root = public_share.share_root(session, settings)
    removed_idle = 0
    now = _now()
    session.execute(delete(ProtectedFolderGrant).where(ProtectedFolderGrant.expires_at <= now))
    if root is not None:
        for row in session.execute(select(ProtectedFolder)).scalars().all():
            path = root / row.name
            try:
                is_dir = stat.S_ISDIR(path.lstat().st_mode)
            except OSError:
                is_dir = False
            if not is_dir:
                continue
            expiry = expires_at(settings, row)
            if expiry is not None and expiry <= now:
                shutil.rmtree(path, ignore_errors=True)
                session.delete(row)
                removed_idle += 1
                continue
            row.used_bytes = _measure(path)
    result = {"removed_idle": removed_idle}
    if actor is not None or removed_idle:
        audit.record_audit_event(
            session,
            event=audit.PUBLIC_PROTECTED_SWEPT,
            category=audit.CATEGORY_PUBLIC_PROTECTED,
            actor=actor,
            target_type="protected_folder",
            target_id="*",
            details=dict(result),
            **audit.request_context(context or {}),
            commit=False,
        )
    session.commit()
    return result


def maybe_sweep(session: Session, settings: Settings) -> None:
    """Run ``sweep`` at most once an hour, piggy-backed on folder creation."""
    global _last_sweep
    with _sweep_lock:
        if time.monotonic() - _last_sweep < _SWEEP_SECONDS and _last_sweep:
            return
        _last_sweep = time.monotonic()
    sweep(session, settings)
