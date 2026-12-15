"""Protected folders in the public share (Phase 19).

Visitor routes (``/public/protected``, no account) create a folder when
allowed, unlock one with its access code, and then have full control inside
it. Unlocking sets an HttpOnly grant cookie scoped to these routes; every
write also needs the CSRF token, like the rest of the site. Staff routes
(``/protected-folders``, ``public_share:protect``) list, protect, re-code,
resize, unprotect and delete folders. See ``app.services.protected_folders``
for the safety rules.

Uploads send the file as the raw request body (``?name=``), so the grant,
quota and free space are checked before a single byte is read.
"""

from __future__ import annotations

import logging
from pathlib import Path

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import FileResponse, StreamingResponse
from sqlalchemy import func, select
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool
from starlette.responses import Response

from app.api.v1.deps import (
    CurrentUser,
    DenialThrottle,
    request_audit_context,
    require_permission,
)
from app.api.v1.public_share import DOWNLOAD_HEADERS, _admit, _client_key
from app.core.config import Settings
from app.core.errors import NotFoundError, PayloadTooLargeError, QuotaExceededError
from app.db.dependencies import get_db
from app.models import ProtectedFolder, User
from app.schemas.protected_folders import (
    ProtectedAdminCode,
    ProtectedAdminCreate,
    ProtectedAdminFolder,
    ProtectedAdminOverview,
    ProtectedAdminUpdate,
    ProtectedCodeChange,
    ProtectedCreate,
    ProtectedDelete,
    ProtectedFolderSummary,
    ProtectedListing,
    ProtectedMkdir,
    ProtectedPolicy,
    ProtectedRename,
    ProtectedSweepResult,
    ProtectedUnlock,
)
from app.schemas.public_share import PublicShareEntry
from app.services import protected_folders as pf
from app.services import public_share, zip_stream
from app.services.settings_service import public_protected_enabled, public_protected_visitor_create

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/public/protected", tags=["public-protected"])
admin_router = APIRouter(prefix="/protected-folders", tags=["protected-folders"])

COOKIE_PATH = "/api/v1/public/protected"
PERMISSION = "public_share:protect"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _settings(request: Request) -> Settings:
    return request.app.state.settings  # type: ignore[no-any-return]


def _token(request: Request) -> str | None:
    return request.cookies.get(_settings(request).public_protected_grant_cookie_name)


def _ip(request: Request) -> str | None:
    client = request.client
    return client.host if client is not None else None


def _set_grant_cookie(request: Request, response: Response, token: str) -> None:
    settings = _settings(request)
    response.set_cookie(
        settings.public_protected_grant_cookie_name,
        token,
        max_age=settings.public_protected_grant_seconds,
        path=COOKIE_PATH,
        secure=settings.session_cookie_secure,
        httponly=True,
        samesite=settings.session_cookie_samesite,
    )


def _audit_throttle(request: Request) -> DenialThrottle:
    return request.app.state.public_share_audit_throttle  # type: ignore[no-any-return]


def _summary(settings: Settings, row: ProtectedFolder) -> ProtectedFolderSummary:
    return ProtectedFolderSummary(
        id=row.id,
        name=row.name,
        quota_bytes=row.quota_bytes,
        used_bytes=row.used_bytes,
        expires_at=pf.expires_at(settings, row),
    )


# ---------------------------------------------------------------------------
# Visitor routes
# ---------------------------------------------------------------------------


@router.get("/policy", response_model=ProtectedPolicy)
def policy(request: Request, db: Session = Depends(get_db)) -> ProtectedPolicy:
    settings = _settings(request)
    pf.ensure_feature(db, settings)
    return ProtectedPolicy(
        visitor_create=public_protected_visitor_create(db, settings),
        code_min_length=settings.public_protected_code_min_length,
        max_file_bytes=settings.public_protected_max_file_bytes,
        quota_bytes=settings.public_protected_quota_bytes,
        idle_days=settings.public_protected_idle_days,
    )


@router.post("", response_model=ProtectedFolderSummary, status_code=201)
def create_folder(
    payload: ProtectedCreate,
    request: Request,
    response: Response,
    db: Session = Depends(get_db),
) -> ProtectedFolderSummary:
    """A visitor makes their own protected folder and is let straight in."""
    settings = _settings(request)
    row = pf.create(
        db,
        settings,
        name=payload.name,
        code=payload.code,
        actor=None,
        ip_address=_ip(request),
        create_throttle=request.app.state.protected_create_throttle,
        context=request_audit_context(request),
    )
    token = pf.issue_grant(db, settings, row, token=_token(request), ip_address=_ip(request))
    db.commit()
    _set_grant_cookie(request, response, token)
    return _summary(settings, row)


@router.post("/{folder_id}/unlock", response_model=ProtectedFolderSummary)
def unlock_folder(
    folder_id: str,
    payload: ProtectedUnlock,
    request: Request,
    response: Response,
    db: Session = Depends(get_db),
) -> ProtectedFolderSummary:
    settings = _settings(request)
    ip = _ip(request)
    token, row = pf.unlock(
        db,
        settings,
        folder_id=folder_id,
        code=payload.code,
        token=_token(request),
        ip_address=ip,
        throttle=request.app.state.protected_unlock_throttle,
        audit_once=_audit_throttle(request).should_record(("unlock", folder_id, ip)),
        context=request_audit_context(request),
    )
    _set_grant_cookie(request, response, token)
    return _summary(settings, row)


@router.post("/{folder_id}/lock", status_code=204)
def lock_folder(folder_id: str, request: Request, db: Session = Depends(get_db)) -> Response:
    pf.lock(db, folder_id=folder_id, token=_token(request))
    return Response(status_code=204)


@router.get("/{folder_id}", response_model=ProtectedListing)
def list_folder(
    folder_id: str,
    request: Request,
    response: Response,
    path: str = Query(default="", max_length=4096),
    db: Session = Depends(get_db),
) -> ProtectedListing:
    settings = _settings(request)
    access = pf.require_access(db, settings, folder_id=folder_id, token=_token(request))
    _admit(request, db)
    rel, entries = pf.list_entries(access, path)
    response.headers["Cache-Control"] = "no-store"
    return ProtectedListing(folder=_summary(settings, access.row), path=rel, entries=entries)


@router.get("/{folder_id}/file", response_class=FileResponse)
def download_file(
    folder_id: str,
    request: Request,
    path: str = Query(..., min_length=1, max_length=4096),
    db: Session = Depends(get_db),
) -> FileResponse:
    access = pf.require_access(db, _settings(request), folder_id=folder_id, token=_token(request))
    target = pf.file_path(access, path)
    logger.info(
        "protected folder download",
        extra={"folder": folder_id, "path": path, "client": _client_key(request)},
    )
    return FileResponse(
        target,
        filename=target.name,
        media_type="application/octet-stream",
        headers=DOWNLOAD_HEADERS,
    )


@router.get("/{folder_id}/zip")
def download_zip(
    folder_id: str,
    request: Request,
    path: str = Query(default="", max_length=4096),
    db: Session = Depends(get_db),
) -> StreamingResponse:
    settings = _settings(request)
    access = pf.require_access(db, settings, folder_id=folder_id, token=_token(request))
    _admit(request, db)
    archive = pf.prepare_zip(settings, access, path)
    return StreamingResponse(
        archive.stream(),
        media_type="application/zip",
        headers={
            **DOWNLOAD_HEADERS,
            "Content-Disposition": zip_stream.attachment(archive.filename),
        },
    )


@router.post("/{folder_id}/upload", response_model=PublicShareEntry, status_code=201)
async def upload_file(
    folder_id: str,
    request: Request,
    name: str = Query(..., min_length=1, max_length=255),
    path: str = Query(default="", max_length=4096),
) -> PublicShareEntry:
    """Store the request body as ``name`` in ``path`` (never overwrites:
    a clash gets " (1)" added)."""
    settings = _settings(request)
    token = _token(request)
    factory = request.app.state.db.session_factory
    declared_header = request.headers.get("content-length", "")
    declared = int(declared_header) if declared_header.isdigit() else None
    context = request_audit_context(request)

    def prepare() -> tuple[Path, str, int]:
        with factory() as db:
            access = pf.require_access(db, settings, folder_id=folder_id, token=token)
            _admit(request, db)
            return pf.start_upload(
                db, settings, access, parent=path, filename=name, declared=declared
            )

    directory, safe_name, limit = await run_in_threadpool(prepare)
    staged = pf.staging_path(directory)
    total = 0
    try:
        out = await run_in_threadpool(staged.open, "wb")
        try:
            async for chunk in request.stream():
                total += len(chunk)
                if total > limit:
                    if total > settings.public_protected_max_file_bytes:
                        raise PayloadTooLargeError(
                            "The file is larger than the upload limit",
                            details={"max_file_bytes": settings.public_protected_max_file_bytes},
                        )
                    raise QuotaExceededError("The file does not fit in this folder")
                await run_in_threadpool(out.write, chunk)
        finally:
            await run_in_threadpool(out.close)
    except OSError as exc:
        staged.unlink(missing_ok=True)
        raise pf.friendly_os_error(exc) from exc
    except BaseException:
        staged.unlink(missing_ok=True)
        raise

    def finish() -> PublicShareEntry:
        with factory() as db:
            try:
                access = pf.require_access(db, settings, folder_id=folder_id, token=token)
            except BaseException:
                staged.unlink(missing_ok=True)
                raise
            return pf.finish_upload(
                db,
                settings,
                access,
                directory=directory,
                name=safe_name,
                staged=staged,
                size=total,
                context=context,
            )

    return await run_in_threadpool(finish)


@router.post("/{folder_id}/mkdir", response_model=PublicShareEntry, status_code=201)
def make_folder(
    folder_id: str, payload: ProtectedMkdir, request: Request, db: Session = Depends(get_db)
) -> PublicShareEntry:
    access = pf.require_access(db, _settings(request), folder_id=folder_id, token=_token(request))
    return pf.make_dir(
        db, access, parent=payload.path, name=payload.name, context=request_audit_context(request)
    )


@router.post("/{folder_id}/rename", response_model=PublicShareEntry)
def rename_entry(
    folder_id: str, payload: ProtectedRename, request: Request, db: Session = Depends(get_db)
) -> PublicShareEntry:
    access = pf.require_access(db, _settings(request), folder_id=folder_id, token=_token(request))
    return pf.rename_entry(
        db,
        access,
        path=payload.path,
        new_name=payload.new_name,
        context=request_audit_context(request),
    )


@router.delete("/{folder_id}/entry", status_code=204)
def delete_entry(
    folder_id: str,
    request: Request,
    path: str = Query(..., min_length=1, max_length=4096),
    db: Session = Depends(get_db),
) -> Response:
    access = pf.require_access(db, _settings(request), folder_id=folder_id, token=_token(request))
    pf.delete_entry(db, access, path=path, context=request_audit_context(request))
    return Response(status_code=204)


@router.post("/{folder_id}/code", response_model=ProtectedFolderSummary)
def change_code(
    folder_id: str,
    payload: ProtectedCodeChange,
    request: Request,
    response: Response,
    db: Session = Depends(get_db),
) -> ProtectedFolderSummary:
    """Change the code (the current one is asked again). Everyone else who
    had unlocked the folder is locked out; this browser stays in."""
    settings = _settings(request)
    ip = _ip(request)
    access = pf.require_access(db, settings, folder_id=folder_id, token=_token(request))
    pf.verify_code(
        db,
        settings,
        access.row,
        payload.current_code,
        ip_address=ip,
        throttle=request.app.state.protected_unlock_throttle,
        audit_once=_audit_throttle(request).should_record(("unlock", folder_id, ip)),
        context=request_audit_context(request),
    )
    pf.change_code(
        db,
        settings,
        access.row,
        new_code=payload.new_code,
        actor=None,
        context=request_audit_context(request),
    )
    token = pf.issue_grant(db, settings, access.row, token=_token(request), ip_address=ip)
    db.commit()
    _set_grant_cookie(request, response, token)
    return _summary(settings, access.row)


@router.post("/{folder_id}/delete", status_code=204)
def delete_folder(
    folder_id: str, payload: ProtectedDelete, request: Request, db: Session = Depends(get_db)
) -> Response:
    """Delete the whole folder and everything in it (the code is asked again)."""
    settings = _settings(request)
    ip = _ip(request)
    access = pf.require_access(db, settings, folder_id=folder_id, token=_token(request))
    pf.verify_code(
        db,
        settings,
        access.row,
        payload.code,
        ip_address=ip,
        throttle=request.app.state.protected_unlock_throttle,
        audit_once=_audit_throttle(request).should_record(("unlock", folder_id, ip)),
        context=request_audit_context(request),
    )
    pf.delete_folder(
        db,
        settings,
        access.row,
        actor=None,
        root=access.root,
        context=request_audit_context(request),
    )
    return Response(status_code=204)


# ---------------------------------------------------------------------------
# Staff routes
# ---------------------------------------------------------------------------


def _admin_folder(db: Session, info: pf.FolderInfo) -> ProtectedAdminFolder:
    row = info.row
    creator = db.get(User, row.created_by_user_id) if row.created_by_user_id else None
    return ProtectedAdminFolder(
        id=row.id,
        name=row.name,
        quota_bytes=row.quota_bytes,
        used_bytes=row.used_bytes,
        created_by_visitor=row.created_by_visitor,
        created_by=creator.username if creator is not None else None,
        created_ip=row.created_ip,
        created_at=row.created_at,
        last_access_at=row.last_access_at,
        expires_at=info.expires_at,
        locked_until=row.locked_until,
        exists=info.exists,
    )


@admin_router.get("", response_model=ProtectedAdminOverview)
def admin_overview(
    request: Request,
    current: CurrentUser = Depends(require_permission(PERMISSION)),
    db: Session = Depends(get_db),
) -> ProtectedAdminOverview:
    settings = _settings(request)
    infos = pf.overview(db, settings)
    used = db.execute(select(func.coalesce(func.sum(ProtectedFolder.used_bytes), 0))).scalar_one()
    return ProtectedAdminOverview(
        enabled=public_protected_enabled(db, settings),
        visitor_create=public_protected_visitor_create(db, settings),
        share_available=public_share.share_root(db, settings) is not None,
        total_bytes=settings.public_protected_total_bytes,
        total_used_bytes=int(used),
        max_folders=settings.public_protected_max_folders,
        folders=[_admin_folder(db, info) for info in infos],
    )


@admin_router.post("", response_model=ProtectedAdminFolder, status_code=201)
def admin_create(
    payload: ProtectedAdminCreate,
    request: Request,
    current: CurrentUser = Depends(require_permission(PERMISSION)),
    db: Session = Depends(get_db),
) -> ProtectedAdminFolder:
    settings = _settings(request)
    if payload.existing:
        row = pf.protect_existing(
            db,
            settings,
            name=payload.name,
            code=payload.code,
            actor=current.user,
            context=request_audit_context(request),
        )
    else:
        row = pf.create(
            db,
            settings,
            name=payload.name,
            code=payload.code,
            actor=current.user,
            ip_address=_ip(request),
            create_throttle=None,
            context=request_audit_context(request),
        )
    return _admin_folder(db, pf.FolderInfo(row, True, pf.expires_at(settings, row)))


def _admin_row(db: Session, folder_id: str) -> ProtectedFolder:
    return pf.folder_or_404(db, folder_id)


@admin_router.post("/{folder_id}/code", status_code=204)
def admin_reset_code(
    folder_id: str,
    payload: ProtectedAdminCode,
    request: Request,
    current: CurrentUser = Depends(require_permission(PERMISSION)),
    db: Session = Depends(get_db),
) -> Response:
    """Set a new code; everyone who had unlocked the folder is locked out."""
    pf.change_code(
        db,
        _settings(request),
        _admin_row(db, folder_id),
        new_code=payload.code,
        actor=current.user,
        context=request_audit_context(request),
    )
    return Response(status_code=204)


@admin_router.patch("/{folder_id}", response_model=ProtectedAdminFolder)
def admin_update(
    folder_id: str,
    payload: ProtectedAdminUpdate,
    request: Request,
    current: CurrentUser = Depends(require_permission(PERMISSION)),
    db: Session = Depends(get_db),
) -> ProtectedAdminFolder:
    settings = _settings(request)
    row = _admin_row(db, folder_id)
    pf.set_quota(
        db,
        row,
        quota_bytes=payload.quota_bytes,
        actor=current.user,
        context=request_audit_context(request),
    )
    info = next((i for i in pf.overview(db, settings) if i.row.id == row.id), None)
    if info is None:
        raise NotFoundError("Not found")
    return _admin_folder(db, info)


@admin_router.delete("/{folder_id}", status_code=204)
def admin_delete(
    folder_id: str,
    request: Request,
    delete_files: bool = Query(default=False),
    current: CurrentUser = Depends(require_permission(PERMISSION)),
    db: Session = Depends(get_db),
) -> Response:
    """``delete_files=false`` removes the protection and keeps the files
    (the folder becomes an ordinary public folder); ``true`` deletes it."""
    settings = _settings(request)
    row = _admin_row(db, folder_id)
    if delete_files:
        pf.delete_folder(
            db,
            settings,
            row,
            actor=current.user,
            root=public_share.share_root(db, settings),
            context=request_audit_context(request),
        )
    else:
        pf.remove_protection(db, row, actor=current.user, context=request_audit_context(request))
    return Response(status_code=204)


@admin_router.post("/sweep", response_model=ProtectedSweepResult)
def admin_sweep(
    request: Request,
    current: CurrentUser = Depends(require_permission(PERMISSION)),
    db: Session = Depends(get_db),
) -> ProtectedSweepResult:
    result = pf.sweep(
        db, _settings(request), actor=current.user, context=request_audit_context(request)
    )
    return ProtectedSweepResult(**result)
