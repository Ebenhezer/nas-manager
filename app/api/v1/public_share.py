"""Anonymous, read-only routes for the public share folder (Phase 17).

``GET /public/share`` lists a folder, ``GET /public/share/file`` downloads a
file (with Range support) and ``GET /public/share/zip`` streams a folder as
a ZIP. No authentication: anyone with the link may use them while sharing is
on (Settings, or ``NAS_PUBLIC_SHARE_ENABLED``); when it is off they answer
404. Uploading and managing the folder happens in the File manager under
``public_share:write`` — there is deliberately no anonymous write here.

Downloads are always ``Content-Disposition: attachment`` with
``X-Content-Type-Options: nosniff`` and ``Content-Security-Policy: sandbox``,
so an uploaded HTML or SVG file can never run script on this origin.
Listing and ZIP requests are rate limited per client address
(``NAS_PUBLIC_SHARE_RATE_*``); the first rejection per address and window is
audited, as is the first ZIP download, so anonymous traffic cannot flood the
audit log. Single-file downloads are logged, not audited.
"""

from __future__ import annotations

import logging
from urllib.parse import quote

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import FileResponse, StreamingResponse
from sqlalchemy.orm import Session
from starlette.responses import Response

from app.api.v1.deps import DenialThrottle, request_audit_context
from app.core.config import Settings
from app.core.errors import TooManyRequestsError
from app.db.dependencies import get_db
from app.schemas.public_share import PublicShareListing
from app.services import audit, public_share
from app.services.throttle import SlidingWindowThrottle

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/public/share", tags=["public-share"])

DOWNLOAD_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "Content-Security-Policy": "sandbox",
    "Cache-Control": "private, no-cache",
}


def _attachment(filename: str) -> str:
    """``Content-Disposition`` the way Starlette's ``FileResponse`` builds it."""
    quoted = quote(filename)
    if quoted != filename:
        return f"attachment; filename*=utf-8''{quoted}"
    return f'attachment; filename="{filename}"'


def _client_key(request: Request) -> str:
    client = request.client
    return f"ip:{client.host if client is not None else 'unknown'}"


def _audited(request: Request) -> DenialThrottle:
    return request.app.state.public_share_audit_throttle  # type: ignore[no-any-return]


def _admit(request: Request, db: Session) -> None:
    """Per-address rate limit for listings and ZIPs (429 + Retry-After)."""
    throttle: SlidingWindowThrottle | None = request.app.state.public_share_throttle
    if throttle is None:
        return
    key = _client_key(request)
    state = throttle.check(key)
    if state.allowed:
        return
    if _audited(request).should_record(("rate", key)):
        audit.record_audit_event(
            db,
            event=audit.PUBLIC_SHARE_RATE_LIMITED,
            category=audit.CATEGORY_PUBLIC_SHARE,
            outcome=audit.OUTCOME_FAILURE,
            target_type="client",
            target_id=key,
            details={
                "max_requests": throttle.max_attempts,
                "window_seconds": throttle.window_seconds,
            },
            **audit.request_context(request_audit_context(request)),
        )
    raise TooManyRequestsError(
        "too many requests; try again later",
        details={"retry_after_seconds": state.retry_after_seconds},
        headers={"Retry-After": str(state.retry_after_seconds)},
    )


@router.get("", response_model=PublicShareListing)
def list_public(
    request: Request,
    response: Response,
    path: str = Query(default="", max_length=4096),
    db: Session = Depends(get_db),
) -> PublicShareListing:
    settings: Settings = request.app.state.settings
    public_share.ensure_enabled(db, settings)
    _admit(request, db)
    rel, entries = public_share.list_public(db, settings, path)
    response.headers["Cache-Control"] = "no-store"
    return PublicShareListing(path=rel, entries=entries)


@router.get("/file", response_class=FileResponse)
def download_public_file(
    request: Request,
    path: str = Query(..., min_length=1, max_length=4096),
    db: Session = Depends(get_db),
) -> FileResponse:
    settings: Settings = request.app.state.settings
    target = public_share.public_file(db, settings, path)
    logger.info(
        "public share download",
        extra={"path": path, "client": _client_key(request)},
    )
    return FileResponse(
        target,
        filename=target.name,
        media_type="application/octet-stream",
        headers=DOWNLOAD_HEADERS,
    )


@router.get("/zip")
def download_public_zip(
    request: Request,
    path: str = Query(default="", max_length=4096),
    db: Session = Depends(get_db),
) -> StreamingResponse:
    settings: Settings = request.app.state.settings
    public_share.ensure_enabled(db, settings)
    _admit(request, db)
    archive = public_share.prepare_zip(db, settings, path)
    key = _client_key(request)
    if _audited(request).should_record(("zip", key)):
        audit.record_audit_event(
            db,
            event=audit.PUBLIC_SHARE_ZIP_DOWNLOADED,
            category=audit.CATEGORY_PUBLIC_SHARE,
            target_type="folder",
            target_id=path.strip("/") or "/",
            details={"files": archive.file_count, "bytes": archive.total_bytes},
            **audit.request_context(request_audit_context(request)),
        )
    return StreamingResponse(
        archive.stream(),
        media_type="application/zip",
        headers={**DOWNLOAD_HEADERS, "Content-Disposition": _attachment(archive.filename)},
    )
