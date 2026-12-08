"""Public upload folder service (Phase 4).

A dedicated drop folder that clients may write to without an account
(``public uploads``). It is *upload-only*: there is no public listing,
download or search endpoint. Usage is accounted per uploader — an API-token
request counts against ``token:<id>`` (Phase 6), a session request against
``user:<username>``, an anonymous one against ``ip:<client address>`` — and
enforced against a per-uploader quota.

Atomicity / concurrency
    The quota check and the file reservation live in the same database
    transaction that records the accepted file. Every upload first locks its
    uploader's quota row (an ``UPDATE`` of the row itself) and then re-reads
    the row under that lock: on SQLite (WAL, single writer) and on PostgreSQL
    (row lock) no other uploader transaction can commit a change for the same
    key while the lock is held, so concurrent uploads cannot collectively
    exceed the quota. A failed step rolls the reservation back and removes
    the temporary file, so a rejected upload never consumes quota.

Filesystem layout
    Internal (the default): ``<NAS_PUBLIC_UPLOAD_DIR>/<sha256(uploader_key)[:24]>/<filename>``
    — one digest-named subdirectory per uploader (collision-safe, leaks
    nothing about the key) and sanitized, auto-uniquified filenames inside it.
    On a USB drive or NAS folder chosen in Settings (Phase 18,
    ``app.services.public_locations``): ``<folder>/<YYYY-MM-DD>/<filename>``,
    readable on a PC; the uploader is recorded in the database. Each row
    stores the location and the path inside it, so files stay manageable
    after the setting changes. While the chosen drive is unplugged uploads
    are refused (503) — never written to the SD card instead — and a drive
    without ``NAS_PUBLIC_UPLOAD_MIN_FREE_BYTES`` to spare refuses them (507).
    Uploads stream to a ``.nas-upload-*.part`` temp file and are atomically
    renamed, so a partial upload never appears under the final name and the
    per-file cap cannot be bypassed.
"""

from __future__ import annotations

import errno
import hashlib
import os
import shutil
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import BinaryIO

from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.core.errors import (
    BadRequestError,
    ConflictError,
    ForbiddenError,
    InsufficientStorageError,
    NotFoundError,
    QuotaExceededError,
    ServiceUnavailableError,
)
from app.models import PublicUploadFile, PublicUploadQuota, User
from app.schemas.public_uploads import MAX_FILENAME_LENGTH, UploaderSummary
from app.services import audit, public_locations
from app.services.files import sanitize_entry_name
from app.services.settings_service import public_uploads_enabled

_CHUNK_SIZE = 1024 * 1024
_UPLOAD_TMP_PREFIX = ".nas-upload-"
_DIR_HASH_LENGTH = 24
_USER_PREFIX = "user:"
_IP_PREFIX = "ip:"
_TOKEN_PREFIX = "token:"  # noqa: S105 - a key namespace, not a credential


def uploader_key_for_user(username: str) -> str:
    """Quota key for an authenticated uploader (a session-carrying client)."""
    return f"{_USER_PREFIX}{username}"


def uploader_key_for_token(token_id: int) -> str:
    """Quota key for an API-token client (Phase 6): one quota per token."""
    return f"{_TOKEN_PREFIX}{token_id}"


def uploader_key_for_ip(ip_address: str | None) -> str:
    """Quota key for an anonymous uploader, derived from the client address."""
    return f"{_IP_PREFIX}{ip_address or 'unknown'}"


def validate_uploader_key(key: str) -> str:
    """Reject malformed uploader keys (server-generated; defence in depth)."""
    if not key or len(key) > 128 or not key.isascii():
        raise BadRequestError("Invalid uploader identifier", details={"uploader_key": key})
    if not all(char.isalnum() or char in "._:-" for char in key):
        raise BadRequestError("Invalid uploader identifier", details={"uploader_key": key})
    return key


def uploader_dir(settings: Settings, uploader_key: str) -> Path:
    """The (filesystem-safe, collision-resistant) per-uploader directory."""
    digest = hashlib.sha256(uploader_key.encode("utf-8")).hexdigest()[:_DIR_HASH_LENGTH]
    return settings.resolved_public_upload_dir / digest


@dataclass(frozen=True)
class Destination:
    """Where a new upload goes: ``directory`` to write into, plus — off the
    internal folder — the location JSON and the folder ``stored_path`` is
    relative to."""

    directory: Path
    location: str | None = None
    base: Path | None = None


UNAVAILABLE_MESSAGE = "Public uploads are temporarily unavailable"


def destination(session: Session, settings: Settings, uploader_key: str) -> Destination:
    """The destination for ``uploader_key``'s next upload (503 while the
    chosen drive is unavailable)."""
    loc = public_locations.get_location(session, "upload")
    folder = public_locations.resolve(session, settings, "upload")
    if folder is None:
        raise ServiceUnavailableError(UNAVAILABLE_MESSAGE, details={"location": loc.describe()})
    if loc.kind == public_locations.KIND_INTERNAL:
        return Destination(uploader_dir(settings, uploader_key))
    day = datetime.now().astimezone().strftime("%Y-%m-%d")
    return Destination(folder / day, loc.to_json(), folder)


def uploads_available(session: Session, settings: Settings) -> bool:
    return public_locations.resolve(session, settings, "upload") is not None


def ensure_free_space(settings: Settings, directory: Path, incoming: int = 0) -> None:
    """507 when storing ``incoming`` more bytes would leave the drive with
    less than ``NAS_PUBLIC_UPLOAD_MIN_FREE_BYTES``."""
    probe = directory
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    try:
        usage = os.statvfs(probe)
    except OSError:
        return
    free = usage.f_bavail * usage.f_frsize
    if free - max(incoming, 0) < settings.public_upload_min_free_bytes:
        raise InsufficientStorageError(
            "The upload drive is full",
            details={"free_bytes": free, "min_free_bytes": settings.public_upload_min_free_bytes},
        )


def _default_quota(settings: Settings, key: str) -> int:
    """Token clients get their own default; sessions and IPs share the folder's."""
    if key.startswith(_TOKEN_PREFIX):
        return settings.api_token_upload_quota_bytes
    return settings.public_upload_default_quota_bytes


def _get_or_create_quota(session: Session, settings: Settings, key: str) -> PublicUploadQuota:
    row = session.get(PublicUploadQuota, key)
    if row is None:
        row = PublicUploadQuota(
            uploader_key=key, quota_bytes=_default_quota(settings, key), used_bytes=0
        )
        session.add(row)
        session.flush()
    return row


def _truncate_to_fit(text: str, budget: int) -> str:
    """Cut ``text`` so it fits in at most ``budget`` UTF-8 bytes."""
    budget = max(budget, 0)
    while len(text.encode("utf-8")) > budget and text:
        text = text[:-1]
    return text


def unique_path(directory: Path, name: str) -> Path:
    """Return a free basename inside ``directory``, never overwriting.

    The first collision becomes ``stem (1).ext``, then ``(2)`` and so on.
    Names that would exceed the 255-byte filesystem limit are shortened
    (the stem is truncated; the extension is preserved).
    """
    candidate = directory / name
    if not candidate.exists():
        return candidate
    dot = name.rfind(".")
    stem, suffix = (name[:dot], name[dot:]) if dot > 0 else (name, "")
    counter = 1
    while True:
        label = f" ({counter})"
        budget = 255 - len(label.encode("utf-8")) - len(suffix.encode("utf-8"))
        candidate = directory / f"{_truncate_to_fit(stem, budget)}{label}{suffix}"
        if not candidate.exists():
            return candidate
        counter += 1


def validate_upload_request(
    session: Session, settings: Settings, *, uploader_key: str, filename: str
) -> tuple[str, str]:
    """Check the switch, key and filename; return ``(key, sanitized_name)``."""
    key = validate_uploader_key(uploader_key)
    if not public_uploads_enabled(session, settings):
        raise ForbiddenError("Public uploads are currently disabled")
    name = sanitize_entry_name(filename)
    if len(name.encode("utf-8")) > MAX_FILENAME_LENGTH:
        raise BadRequestError("Filename is too long")
    return key, name


def remaining_quota(session: Session, settings: Settings, uploader_key: str) -> int:
    """Bytes the uploader may still add (advisory; not a reservation)."""
    row = session.get(PublicUploadQuota, uploader_key)
    if row is None:
        return _default_quota(settings, uploader_key)
    return max(0, row.quota_bytes - row.used_bytes)


def upload(
    session: Session,
    settings: Settings,
    *,
    uploader_key: str,
    filename: str,
    source: BinaryIO,
    ip_address: str | None = None,
    actor: User | None = None,
    context: dict[str, str | None] | None = None,
) -> PublicUploadFile:
    """Accept one public upload against the caller's quota.

    The quota is checked and reserved atomically with the file's database
    record (see the module docstring); on any failure the reservation is
    rolled back and the temporary file removed.
    """
    key, name = validate_upload_request(
        session, settings, uploader_key=uploader_key, filename=filename
    )
    target = destination(session, settings, key)
    ensure_free_space(settings, target.directory)
    directory = target.directory
    directory.mkdir(parents=True, exist_ok=True, mode=0o750)
    temporary = directory / f"{_UPLOAD_TMP_PREFIX}{uuid.uuid4().hex}.part"
    total = 0
    try:
        with temporary.open("wb") as out:
            while True:
                chunk = source.read(_CHUNK_SIZE)
                if not chunk:
                    break
                total += len(chunk)
                if total > settings.public_upload_max_file_bytes:
                    cap = settings.public_upload_max_file_bytes
                    raise BadRequestError(
                        f"File exceeds the folder limit of {cap} bytes",
                        details={"max_file_bytes": cap},
                    )
                out.write(chunk)
    except OSError as exc:
        temporary.unlink(missing_ok=True)
        if exc.errno == errno.ENOSPC:
            raise InsufficientStorageError("The upload drive is full") from exc
        raise
    except Exception:
        temporary.unlink(missing_ok=True)
        raise
    return commit_staged(
        session,
        settings,
        uploader_key=key,
        filename=name,
        staged=temporary,
        size=total,
        ip_address=ip_address,
        actor=actor,
        context=context,
        target=target,
    )


def commit_staged(
    session: Session,
    settings: Settings,
    *,
    uploader_key: str,
    filename: str,
    staged: Path,
    size: int,
    ip_address: str | None = None,
    actor: User | None = None,
    context: dict[str, str | None] | None = None,
    target: Destination | None = None,
) -> PublicUploadFile:
    """Check + reserve quota and move a fully written temp file into place.

    Shared by the single-shot and the resumable upload paths. ``target``
    defaults to the current destination; a ``staged`` file elsewhere (the
    resumable path stages on the internal disk) is moved there first, across
    file systems if need be. ``staged`` is removed on any failure.
    """
    key = uploader_key
    name = filename
    total = size
    try:
        if target is None:
            target = destination(session, settings, key)
        directory = target.directory
        if staged.parent.resolve(strict=False) != directory.resolve(strict=False):
            ensure_free_space(settings, directory, total)
            directory.mkdir(parents=True, exist_ok=True, mode=0o750)
            moved = directory / f"{_UPLOAD_TMP_PREFIX}{uuid.uuid4().hex}.part"
            try:
                shutil.move(staged, moved)
            except OSError as exc:
                moved.unlink(missing_ok=True)
                if exc.errno == errno.ENOSPC:
                    raise InsufficientStorageError("The upload drive is full") from exc
                raise
            staged = moved
        # Quota check + reservation in one transaction. Touching the uploader
        # row with UPDATE takes the writer lock for this key (SQLite: the
        # single-writer WAL lock; PostgreSQL: the row lock), then refresh
        # re-reads the committed state under the lock so two concurrent
        # uploads cannot both pass a quota that only one of them fits in.
        quota = _get_or_create_quota(session, settings, key)
        session.execute(
            update(PublicUploadQuota)
            .where(PublicUploadQuota.uploader_key == key)
            .values(used_bytes=PublicUploadQuota.used_bytes)
        )
        session.flush()
        session.refresh(quota)
        if quota.used_bytes + total > quota.quota_bytes:
            # The quota check runs *inside* the reservation transaction; drop
            # the reservation (and anything else pending, e.g. a resumable
            # upload's "completed" event) and record the rejection with its
            # own commit so the failure is auditable.
            ctx = context or {}
            quota_bytes, used_bytes = quota.quota_bytes, quota.used_bytes
            session.rollback()
            audit.record_audit_event(
                session,
                event=audit.PUBLIC_UPLOAD_REJECTED,
                category=audit.CATEGORY_PUBLIC_UPLOAD,
                outcome=audit.OUTCOME_FAILURE,
                actor=actor,
                target_type="file",
                target_id=f"{key}/{name}",
                details={
                    "reason": "quota",
                    "uploader_key": key,
                    "filename": name,
                    "attempted_bytes": total,
                    "quota_bytes": quota_bytes,
                    "used_bytes": used_bytes,
                },
                ip_address=ip_address,
                user_agent=ctx.get("user_agent"),
                request_id=ctx.get("request_id"),
                commit=True,
            )
            raise QuotaExceededError(
                "Upload rejected: the per-uploader quota is exhausted",
                details={
                    "quota_bytes": quota_bytes,
                    "used_bytes": used_bytes,
                    "attempted_bytes": total,
                },
            )

        final = unique_path(directory, name)
        os.replace(staged, final)
        row = PublicUploadFile(
            uploader_key=key,
            filename=final.name,
            size_bytes=total,
            ip_address=ip_address,
            location=target.location,
            stored_path=(
                final.relative_to(target.base).as_posix() if target.base is not None else None
            ),
        )
        session.add(row)
        quota.used_bytes += total
        ctx = context or {}
        audit.record_audit_event(
            session,
            event=audit.PUBLIC_UPLOAD_UPLOADED,
            category=audit.CATEGORY_PUBLIC_UPLOAD,
            actor=actor,
            target_type="file",
            target_id=f"{key}/{final.name}",
            details={
                "uploader_key": key,
                "filename": final.name,
                "size": total,
                "quota_bytes": quota.quota_bytes,
                "used_bytes": quota.used_bytes,
            },
            ip_address=ip_address,
            user_agent=ctx.get("user_agent"),
            request_id=ctx.get("request_id"),
            commit=False,
        )
        session.commit()
        return row
    except Exception:
        staged.unlink(missing_ok=True)
        session.rollback()
        raise


def summary_for(session: Session, row: PublicUploadQuota) -> UploaderSummary:
    """The API summary of one quota row (including its live file count)."""
    count = session.execute(
        select(func.count(PublicUploadFile.id)).where(
            PublicUploadFile.uploader_key == row.uploader_key
        )
    ).scalar_one()
    return UploaderSummary(
        uploader_key=row.uploader_key,
        quota_bytes=row.quota_bytes,
        used_bytes=row.used_bytes,
        file_count=int(count),
        over_quota=row.used_bytes > row.quota_bytes,
    )


def list_uploaders(
    session: Session, *, limit: int = 100, offset: int = 0
) -> tuple[list[UploaderSummary], int]:
    """Paginated per-uploader summaries (newest activity first)."""
    limit = max(1, min(int(limit), 500))
    offset = max(0, int(offset))
    total = session.execute(select(func.count(PublicUploadQuota.uploader_key))).scalar_one()
    rows = (
        session.execute(
            select(PublicUploadQuota)
            .order_by(PublicUploadQuota.updated_at.desc(), PublicUploadQuota.uploader_key)
            .limit(limit)
            .offset(offset)
        )
        .scalars()
        .all()
    )
    return [summary_for(session, row) for row in rows], int(total)


def status(
    session: Session, settings: Settings, *, limit: int = 100, offset: int = 0
) -> dict[str, object]:
    """Full admin view of the drop folder (policy + per-uploader usage)."""
    uploaders, total_uploaders = list_uploaders(session, limit=limit, offset=offset)
    total_files = session.execute(select(func.count(PublicUploadFile.id))).scalar_one()
    total_used = session.execute(
        select(func.coalesce(func.sum(PublicUploadFile.size_bytes), 0))
    ).scalar_one()
    return {
        "enabled": public_uploads_enabled(session, settings),
        "dir": str(public_locations.resolve(session, settings, "upload") or ""),
        "location": public_locations.get_location(session, "upload").describe(),
        "available": uploads_available(session, settings),
        "max_file_bytes": settings.public_upload_max_file_bytes,
        "default_quota_bytes": settings.public_upload_default_quota_bytes,
        "total_uploaders": int(total_uploaders),
        "total_files": int(total_files),
        "total_used_bytes": int(total_used),
        "uploaders": uploaders,
        "limit": limit,
        "offset": offset,
    }


def list_files(
    session: Session,
    *,
    uploader_key: str | None = None,
    limit: int = 100,
    offset: int = 0,
) -> tuple[list[PublicUploadFile], int]:
    """Paginated file records, newest first; optionally filtered per uploader."""
    limit = max(1, min(int(limit), 500))
    offset = max(0, int(offset))
    stmt = select(PublicUploadFile)
    total_stmt = select(func.count(PublicUploadFile.id))
    if uploader_key is not None:
        key = validate_uploader_key(uploader_key)
        stmt = stmt.where(PublicUploadFile.uploader_key == key)
        total_stmt = total_stmt.where(PublicUploadFile.uploader_key == key)
    total = session.execute(total_stmt).scalar_one()
    rows = (
        session.execute(
            stmt.order_by(PublicUploadFile.created_at.desc(), PublicUploadFile.id.desc())
            .limit(limit)
            .offset(offset)
        )
        .scalars()
        .all()
    )
    return list(rows), int(total)


def quota_row_or_404(session: Session, uploader_key: str) -> PublicUploadQuota:
    key = validate_uploader_key(uploader_key)
    row = session.get(PublicUploadQuota, key)
    if row is None:
        raise NotFoundError("Unknown uploader", details={"uploader_key": key})
    return row


def set_quota(
    session: Session,
    *,
    uploader_key: str,
    quota_bytes: int,
    actor: User,
    context: dict[str, str | None] | None = None,
) -> PublicUploadQuota:
    """Raise or lower an uploader's quota (audited; lowering below current use
    simply blocks new uploads until usage drops)."""
    row = quota_row_or_404(session, uploader_key)
    previous = row.quota_bytes
    row.quota_bytes = quota_bytes
    ctx = context or {}
    audit.record_audit_event(
        session,
        event=audit.PUBLIC_UPLOAD_QUOTA_CHANGED,
        category=audit.CATEGORY_PUBLIC_UPLOAD,
        actor=actor,
        target_type="uploader",
        target_id=row.uploader_key,
        details={
            "uploader_key": row.uploader_key,
            "quota_bytes": quota_bytes,
            "previous_quota_bytes": previous,
            "used_bytes": row.used_bytes,
        },
        ip_address=ctx.get("ip_address"),
        user_agent=ctx.get("user_agent"),
        request_id=ctx.get("request_id"),
        commit=False,
    )
    session.commit()
    return row


def file_row_or_404(session: Session, file_id: int) -> PublicUploadFile:
    row = session.get(PublicUploadFile, file_id)
    if row is None:
        raise NotFoundError("Upload not found", details={"file_id": file_id})
    return row


DRIVE_AWAY_MESSAGE = "The drive holding this file is not connected"


def _stored_path(settings: Settings, row: PublicUploadFile) -> Path:
    """The absolute path of a stored file, verified to stay inside its folder.
    409 while the drive that holds it is not connected."""
    if row.location is None:
        root = settings.resolved_public_upload_dir.resolve(strict=False)
        path = (uploader_dir(settings, row.uploader_key) / row.filename).resolve(strict=False)
    else:
        folder = public_locations.locate(settings, row.location, "upload")
        if folder is None:
            raise ConflictError(DRIVE_AWAY_MESSAGE, details={"file_id": row.id})
        root = folder
        path = (folder / (row.stored_path or row.filename)).resolve(strict=False)
    if not path.is_relative_to(root):
        raise BadRequestError("Stored path escapes the upload root")
    return path


def file_location(
    settings: Settings, row: PublicUploadFile, cache: dict[str | None, bool]
) -> tuple[str, bool]:
    """``(description, available)`` of where ``row`` is stored; ``cache``
    keeps one drive lookup per distinct location."""
    loc = public_locations.Location.from_json(row.location)
    if row.location not in cache:
        cache[row.location] = (
            True
            if row.location is None
            else public_locations.locate(settings, row.location, "upload") is not None
        )
    return loc.describe(), cache[row.location]


def delete_file(
    session: Session,
    settings: Settings,
    *,
    file_id: int,
    actor: User,
    context: dict[str, str | None] | None = None,
) -> None:
    """Delete one stored file and decrement its uploader's usage (audited).

    The file is removed from disk first; the accounting row is deleted and
    the usage ledger decremented only after the file is gone, so a failed
    unlink never leaves the ledger below what exists on disk.
    """
    row = file_row_or_404(session, file_id)
    path = _stored_path(settings, row)
    try:
        path.unlink(missing_ok=True)
    except OSError as exc:  # pragma: no cover - permissions/IO on the host
        raise BadRequestError(
            "Could not remove the stored file", details={"file_id": file_id}
        ) from exc

    ctx = context or {}
    audit.record_audit_event(
        session,
        event=audit.PUBLIC_UPLOAD_FILE_DELETED,
        category=audit.CATEGORY_PUBLIC_UPLOAD,
        actor=actor,
        target_type="file",
        target_id=str(file_id),
        details={
            "uploader_key": row.uploader_key,
            "filename": row.filename,
            "size": row.size_bytes,
        },
        ip_address=ctx.get("ip_address"),
        user_agent=ctx.get("user_agent"),
        request_id=ctx.get("request_id"),
        commit=False,
    )
    quota = session.get(PublicUploadQuota, row.uploader_key)
    if quota is not None:
        quota.used_bytes = max(0, quota.used_bytes - row.size_bytes)
    session.delete(row)
    session.commit()


def cleanup(
    session: Session,
    settings: Settings,
    *,
    older_than_days: int | None = None,
    actor: User | None = None,
    context: dict[str, str | None] | None = None,
) -> dict[str, object]:
    """Remove stale temp files, optionally purge files older than N days, and
    reconcile every uploader's usage ledger with the remaining file records.

    Returns counts for reporting and audit. Temp removal never touches
    tracked files; the age purges only files that have a database record.
    """
    roots = [settings.resolved_public_upload_dir]
    current = public_locations.resolve(session, settings, "upload")
    if current is not None and current != settings.resolved_public_upload_dir.resolve():
        roots.append(current)  # the chosen drive, when it is connected
    removed_temp = 0
    for root in roots:
        for dirpath, _dirnames, filenames in os.walk(root, followlinks=False):
            for name in filenames:
                if name.startswith(_UPLOAD_TMP_PREFIX):
                    target = Path(dirpath) / name
                    if target.is_file():
                        try:
                            target.unlink()
                            removed_temp += 1
                        except OSError:  # pragma: no cover - host I/O during race
                            continue

    removed_files = 0
    removed_bytes = 0
    if older_than_days is not None:
        cutoff = datetime.now(UTC).replace(tzinfo=None) - timedelta(days=older_than_days)
        rows = (
            session.execute(select(PublicUploadFile).where(PublicUploadFile.created_at < cutoff))
            .scalars()
            .all()
        )
        for row in rows:
            try:
                _stored_path(settings, row).unlink(missing_ok=True)
            except ConflictError:
                continue  # on a drive that is not connected: kept for later
            except OSError:  # pragma: no cover - host I/O during race
                continue
            session.delete(row)
            removed_files += 1
            removed_bytes += row.size_bytes

    # The quota rows are the only thing left to reconcile: recompute their
    # ledger from the remaining file records (NULL-safe: 0 bytes when empty).
    used_by_key = dict(
        session.execute(
            select(
                PublicUploadFile.uploader_key,
                func.coalesce(func.sum(PublicUploadFile.size_bytes), 0),
            ).group_by(PublicUploadFile.uploader_key)
        ).all()
    )
    reconciled = 0
    for quota in session.execute(select(PublicUploadQuota)).scalars().all():
        quota.used_bytes = int(used_by_key.get(quota.uploader_key, 0))
        reconciled += 1

    ctx = context or {}
    audit.record_audit_event(
        session,
        event=audit.PUBLIC_UPLOAD_CLEANUP,
        category=audit.CATEGORY_PUBLIC_UPLOAD,
        actor=actor,
        target_type="folder",
        target_id="public_uploads",
        details={
            "removed_temp_files": removed_temp,
            "removed_files": removed_files,
            "removed_bytes": removed_bytes,
            "older_than_days": older_than_days,
            "reconciled_uploaders": reconciled,
        },
        ip_address=ctx.get("ip_address"),
        user_agent=ctx.get("user_agent"),
        request_id=ctx.get("request_id"),
        commit=False,
    )
    session.commit()
    return {
        "removed_temp_files": removed_temp,
        "removed_files": removed_files,
        "removed_bytes": removed_bytes,
        "reconciled_uploaders": reconciled,
        "message": "Cleanup finished",
    }
