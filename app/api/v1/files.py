"""File manager endpoints.

NAS locations (the configured file roots) need ``files:read`` /
``files:write``; plugged-in USB drives (Phase 16) need ``removable:read`` /
``removable:write``; the public share folder (Phase 17) needs
``public_share:read`` / ``public_share:write``; a folder someone shared
with the caller (Phase 23) needs ``files:shared`` and is opened as its own
root. Which one applies depends on the ``root`` a request names, so the
check happens per request (``_access``) rather than in a route dependency.
Copy/move jobs (``/files/transfers``) need read access to every source and
write access to the destination (and to the sources for a move).

Inside a location, private and shared folders (Phase 22) narrow this
further: every route builds a ``folder_access.Scope`` for the caller, and a
folder they may not open is reported as not found.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, TypedDict

from fastapi import APIRouter, Depends, File, Form, Query, Request, UploadFile
from fastapi.responses import FileResponse, StreamingResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.v1.deps import (
    CurrentUser,
    check_permission,
    request_audit_context,
    require_any_permission,
    require_permission,
)
from app.core.config import Settings
from app.core.errors import BadRequestError, ConflictError, NotFoundError
from app.db.dependencies import get_db
from app.models.file_transfer import FileTransfer
from app.models.folder_rule import LOCATION_NAS, LOCATION_REMOVABLE
from app.schemas.files import (
    DeleteRequest,
    FileEntry,
    FileListing,
    FileLocation,
    FolderAccess,
    FolderAccessGrant,
    FolderAccessUpdate,
    FolderGrantIn,
    MkdirRequest,
    RenameRequest,
    SearchResult,
    ShareTargetGroup,
    ShareTargets,
    ShareTargetUser,
    TransferCreate,
    TransferItem,
    TransferOut,
    TransferProblem,
    ZipRequest,
    ZipSummary,
)
from app.services import (
    audit,
    file_thumbnails,
    file_transfers,
    files,
    folder_access,
    public_locations,
    public_share,
    removable,
    zip_stream,
)
from app.services.file_transfers import Location, TransferManager
from app.services.media.indexer import classify

router = APIRouter(prefix="/files", tags=["files"])

ANY_READ = require_any_permission(
    "files:read", "removable:read", "public_share:read", "files:shared"
)
ANY_WRITE = require_any_permission(
    "files:write", "removable:write", "public_share:write", "files:shared"
)


class LocationFlags(TypedDict):
    """What ``_access`` lets the file service open besides the NAS roots."""

    allow_removable: bool
    public_root: Path | None
    shared_root: Path | None


@dataclass(frozen=True)
class Access:
    """``_access``'s answer: the flags for the file service, and for a
    shared folder (Phase 23) the NAS root or USB drive it is on, which is
    where its private-folder rules live."""

    flags: LocationFlags
    shared: folder_access.SharedFolder | None = None


def _flags(
    *,
    allow_removable: bool = False,
    public_root: Path | None = None,
    shared_root: Path | None = None,
) -> LocationFlags:
    return {
        "allow_removable": allow_removable,
        "public_root": public_root,
        "shared_root": shared_root,
    }


def _access(
    request: Request, db: Session, current: CurrentUser, root: str, *, write: bool
) -> Access:
    """Check access to the location ``root`` names; returns the flags the
    file service needs to open it."""
    settings: Settings = request.app.state.settings
    access = "write" if write else "read"
    try:
        files.resolve_root(settings, root)
    except NotFoundError:
        # The public share (Phase 17) may sit on a USB drive or in a NAS
        # folder (Phase 18); it is checked first so its own permission
        # applies there, not removable:* or files:*.
        public = public_locations.resolve(db, settings, "share")
        if public is not None and Path(root or "").expanduser().resolve(strict=False) == public:
            check_permission(request, db, current, f"public_share:{access}")
            return Access(_flags(public_root=public))
        if removable.find_drive(settings, root) is None:
            # A folder shared with the caller (Phase 23): only their own
            # shared folders match, so no other path can be probed. Writes
            # are decided per folder by the scope (a grant may be view-only).
            shared = folder_access.find_shared(
                db, settings, current.user, current.permissions, root
            )
            if shared is not None:
                check_permission(request, db, current, "files:shared")
                return Access(_flags(shared_root=shared.folder), shared)
            if Path(root).parent == settings.removable_mount_dir:
                raise NotFoundError(
                    "That USB drive is no longer connected", details={"root": root}
                ) from None
            # Without NAS access, unknown roots stay 403 (no probing of paths).
            check_permission(request, db, current, f"files:{access}")
            raise
        check_permission(request, db, current, f"removable:{access}")
        return Access(_flags(allow_removable=True))
    check_permission(request, db, current, f"files:{access}")
    return Access(_flags())


def _scope(
    request: Request, db: Session, current: CurrentUser, root: str, loc: Access
) -> folder_access.Scope:
    """Private/shared folder answers for the caller in the location ``root``
    names. A shared folder's scope is built on the NAS root or drive it is
    on: built on the folder itself, it would see no rules at all."""
    settings: Settings = request.app.state.settings
    if loc.shared is not None:
        resolved = loc.shared.base
    else:
        resolved = files.resolve_location(settings, root, **loc.flags)
    return folder_access.scope_for(
        db, settings, user=current.user, permissions=current.permissions, root=resolved
    )


@router.get("/roots", response_model=list[str])
def list_roots(
    request: Request,
    current: CurrentUser = Depends(require_permission("files:read")),
) -> list[str]:
    settings: Settings = request.app.state.settings
    return [str(root) for root in settings.resolved_file_roots]


@router.get("/locations", response_model=list[FileLocation])
def list_locations(
    request: Request,
    current: CurrentUser = Depends(ANY_READ),
    db: Session = Depends(get_db),
) -> list[FileLocation]:
    """NAS roots (``files:read``), the public share (``public_share:read``),
    folders shared with the caller (``files:shared``) and plugged-in USB
    drives (``removable:read``)."""
    settings: Settings = request.app.state.settings
    result: list[FileLocation] = []
    if "files:read" in current.permissions:
        writable = "files:write" in current.permissions
        for root in settings.resolved_file_roots:
            result.append(
                FileLocation(
                    root=str(root), label=root.name or str(root), kind="nas", writable=writable
                )
            )
    if "public_share:read" in current.permissions:
        # Listed only while its drive is connected (Phase 18).
        public = public_locations.resolve(db, settings, "share")
        if public is not None:
            where = public_locations.get_location(db, "share")
            internal = where.kind == public_locations.KIND_INTERNAL
            result.append(
                FileLocation(
                    root=str(public),
                    label="Public" if internal else f"Public ({where.describe()})",
                    kind="public",
                    writable="public_share:write" in current.permissions,
                )
            )
    if "files:shared" in current.permissions:
        # Folders shared with the caller (Phase 23), unless the caller can
        # open the whole NAS root or USB drive they are on anyway.
        opens = {
            LOCATION_NAS: "files:read" in current.permissions,
            LOCATION_REMOVABLE: "removable:read" in current.permissions,
        }
        for shared in folder_access.shared_with(db, settings, current.user, current.permissions):
            if opens.get(shared.location_kind):
                continue
            result.append(
                FileLocation(
                    root=str(shared.folder),
                    label=shared.folder.name,
                    kind="shared",
                    writable=shared.can_edit,
                    where=shared.location_label,
                )
            )
    if "removable:read" in current.permissions:
        can_write = "removable:write" in current.permissions
        for drive in removable.list_drives(settings):
            result.append(
                FileLocation(
                    root=drive.root,
                    label=drive.label,
                    kind="removable",
                    writable=can_write and drive.writable,
                    fstype=drive.fstype,
                    device=drive.device,
                    total_bytes=drive.total_bytes,
                    free_bytes=drive.free_bytes,
                )
            )
    return result


@router.get("/list", response_model=FileListing)
def list_files(
    request: Request,
    root: str = Query(...),
    path: str = Query(default=""),
    current: CurrentUser = Depends(ANY_READ),
    db: Session = Depends(get_db),
) -> FileListing:
    settings: Settings = request.app.state.settings
    loc = _access(request, db, current, root, write=False)
    scope = _scope(request, db, current, root, loc)
    root_path, rel, entries = files.list_dir(
        db, settings, root_str=root, **loc.flags, rel_path=path, scope=scope
    )
    public_root = loc.flags["public_root"]
    if public_root is not None and rel.strip("/") in {"", "."}:
        protected = public_share.protected_in(db, public_root)
        for entry in entries:
            if entry.is_dir and protected.match(public_root / entry.name):
                entry.protected = True
    here = folder_access.normalize(path)
    info = scope.describe(here) if here else None
    return FileListing(
        root=root_path,
        path=rel,
        entries=entries,
        can_edit=scope.can_edit(here),
        can_manage=bool(info and info["can_manage"]),
        access=info["access"] if info else None,
    )


@router.get("/content", response_class=FileResponse)
def get_file_content(
    request: Request,
    root: str = Query(...),
    path: str = Query(...),
    inline: bool = Query(default=False),
    current: CurrentUser = Depends(ANY_READ),
    db: Session = Depends(get_db),
) -> FileResponse:
    settings: Settings = request.app.state.settings
    loc = _access(request, db, current, root, write=False)
    # Only images and videos may show inline (the viewer plays videos from
    # here); anything else, HTML included, stays a download so it can never
    # render on this site's origin.
    preview = classify(path) if inline and file_thumbnails.preview_kind(path) else None
    # A video player fetches the file in many Range requests while it plays
    # and seeks; only the one from the start is audited.
    ranged = request.headers.get("range", "").replace(" ", "")
    record = preview is None or not ranged or ranged.startswith("bytes=0-")
    target = files.download_path(
        db,
        settings,
        root_str=root,
        **loc.flags,
        rel_path=path,
        actor=current.user,
        context=request_audit_context(request),
        scope=_scope(request, db, current, root, loc),
        inline=preview is not None,
        record=record,
    )
    if preview is not None:
        return FileResponse(
            target, filename=target.name, media_type=preview[1], content_disposition_type="inline"
        )
    return FileResponse(target, filename=target.name, media_type="application/octet-stream")


@router.get("/thumbnail", response_class=FileResponse)
def get_file_thumbnail(
    request: Request,
    root: str = Query(...),
    path: str = Query(...),
    size: Literal["small", "large"] = Query(default="small"),
    current: CurrentUser = Depends(ANY_READ),
    db: Session = Depends(get_db),
) -> FileResponse:
    """A WebP preview of an image or video (404 when there is none). Not
    audited, like gallery thumbnails: listing a folder fetches many."""
    settings: Settings = request.app.state.settings
    loc = _access(request, db, current, root, write=False)
    _, target = files.readable_file(
        settings,
        root_str=root,
        **loc.flags,
        rel_path=path,
        scope=_scope(request, db, current, root, loc),
    )
    thumb = file_thumbnails.thumbnail(settings, target, size)
    return FileResponse(
        thumb,
        media_type="image/webp",
        headers={"Cache-Control": "private, max-age=86400"},
    )


def _prepare_zip(
    request: Request, db: Session, current: CurrentUser, root: str, paths: list[str]
) -> files.FilesZip:
    loc = _access(request, db, current, root, write=False)
    return files.prepare_zip(
        request.app.state.settings,
        root_str=root,
        **loc.flags,
        paths=paths,
        scope=_scope(request, db, current, root, loc),
    )


@router.post("/zip/check", response_model=ZipSummary)
def check_zip(
    payload: ZipRequest,
    request: Request,
    current: CurrentUser = Depends(ANY_READ),
    db: Session = Depends(get_db),
) -> ZipSummary:
    """What ``POST /files/zip`` would send, or the error it would give
    (the page asks first: an error there would replace the page)."""
    archive = _prepare_zip(request, db, current, payload.root, payload.paths)
    return ZipSummary(
        filename=archive.filename,
        items=len(archive.paths),
        files=archive.files,
        bytes=archive.bytes,
    )


@router.post("/zip", response_class=StreamingResponse)
def download_zip(
    request: Request,
    root: str = Form(...),
    paths: list[str] = Form(..., max_length=1000),
    current: CurrentUser = Depends(ANY_READ),
    db: Session = Depends(get_db),
) -> StreamingResponse:
    """Several files and folders as one streamed ZIP. A form post (with the
    ``_csrf`` field) so the browser downloads it natively, however long the
    selection."""
    archive = _prepare_zip(request, db, current, root, paths)
    files.record_zip_download(
        db, archive, actor=current.user, context=request_audit_context(request)
    )
    return StreamingResponse(
        archive.stream(),
        media_type="application/zip",
        headers={
            "Content-Disposition": zip_stream.attachment(archive.filename),
            "Cache-Control": "private, no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )


@router.get("/search", response_model=SearchResult)
def search_files(
    request: Request,
    root: str = Query(...),
    q: str = Query(min_length=1, max_length=255),
    limit: int | None = Query(default=None, ge=1, le=1000),
    current: CurrentUser = Depends(ANY_READ),
    db: Session = Depends(get_db),
) -> SearchResult:
    settings: Settings = request.app.state.settings
    loc = _access(request, db, current, root, write=False)
    root_path, query, matches = files.search(
        db,
        settings,
        root_str=root,
        **loc.flags,
        query=q,
        limit=limit,
        scope=_scope(request, db, current, root, loc),
    )
    return SearchResult(root=root_path, query=query, matches=matches)


@router.post("/upload", response_model=FileEntry)
def upload_file(
    request: Request,
    file: UploadFile = File(...),
    root: str = Form(...),
    path: str = Form(""),
    overwrite: bool = Form(False),
    current: CurrentUser = Depends(ANY_WRITE),
    db: Session = Depends(get_db),
) -> FileEntry:
    settings: Settings = request.app.state.settings
    loc = _access(request, db, current, root, write=True)
    return files.upload(
        db,
        settings,
        root_str=root,
        **loc.flags,
        rel_dir=path,
        filename=file.filename or "",
        source=file.file,
        overwrite=overwrite,
        actor=current.user,
        context=request_audit_context(request),
        scope=_scope(request, db, current, root, loc),
    )


@router.post("/mkdir", response_model=FileEntry)
def create_directory(
    payload: MkdirRequest,
    request: Request,
    current: CurrentUser = Depends(ANY_WRITE),
    db: Session = Depends(get_db),
) -> FileEntry:
    settings: Settings = request.app.state.settings
    loc = _access(request, db, current, payload.root, write=True)
    return files.mkdir(
        db,
        settings,
        root_str=payload.root,
        **loc.flags,
        rel_path=payload.path,
        name=payload.name,
        actor=current.user,
        context=request_audit_context(request),
        scope=_scope(request, db, current, payload.root, loc),
        visibility=payload.visibility,
        grants=_grants(payload.grants),
    )


@router.patch("/rename", response_model=FileEntry)
def rename_entry(
    payload: RenameRequest,
    request: Request,
    current: CurrentUser = Depends(ANY_WRITE),
    db: Session = Depends(get_db),
) -> FileEntry:
    settings: Settings = request.app.state.settings
    loc = _access(request, db, current, payload.root, write=True)
    return files.rename(
        db,
        settings,
        root_str=payload.root,
        **loc.flags,
        rel_path=payload.path,
        new_name=payload.new_name,
        actor=current.user,
        context=request_audit_context(request),
        scope=_scope(request, db, current, payload.root, loc),
    )


@router.delete("", status_code=204)
def delete_entry(
    payload: DeleteRequest,
    request: Request,
    current: CurrentUser = Depends(ANY_WRITE),
    db: Session = Depends(get_db),
) -> None:
    settings: Settings = request.app.state.settings
    loc = _access(request, db, current, payload.root, write=True)
    files.delete(
        db,
        settings,
        root_str=payload.root,
        **loc.flags,
        rel_path=payload.path,
        recursive=payload.recursive,
        actor=current.user,
        context=request_audit_context(request),
        scope=_scope(request, db, current, payload.root, loc),
    )


# ---------------------------------------------------------------------------
# Private and shared folders (Phase 22)
# ---------------------------------------------------------------------------


def _grants(items: list[FolderGrantIn]) -> list[folder_access.GrantSpec]:
    return [
        folder_access.GrantSpec(user_id=g.user_id, group_id=g.group_id, can_edit=g.can_edit)
        for g in items
    ]


def _folder_access_out(root: str, info: dict[str, object]) -> FolderAccess:
    return FolderAccess(
        root=root,
        path=str(info["path"]),
        visibility=info["visibility"],  # type: ignore[arg-type]
        owner=info["owner"],  # type: ignore[arg-type]
        owner_user_id=info["owner_user_id"],  # type: ignore[arg-type]
        grants=[FolderAccessGrant(**g) for g in info["grants"]],  # type: ignore[attr-defined]
        can_manage=bool(info["can_manage"]),
    )


@router.get("/access", response_model=FolderAccess)
def get_folder_access(
    request: Request,
    root: str = Query(...),
    path: str = Query(..., min_length=1),
    current: CurrentUser = Depends(ANY_READ),
    db: Session = Depends(get_db),
) -> FolderAccess:
    """Who can see a folder: everyone, only its owner, or chosen people and groups."""
    settings: Settings = request.app.state.settings
    loc = _access(request, db, current, root, write=False)
    scope = _scope(request, db, current, root, loc)
    resolved = files.resolve_location(settings, root, **loc.flags)
    folder = files.resolve_in_root(resolved, path)
    if not folder.is_dir():
        raise NotFoundError("Folder not found", details={"path": path})
    return _folder_access_out(str(resolved), folder_access.access_info(scope, folder))


@router.put("/access", response_model=FolderAccess)
def set_folder_access(
    payload: FolderAccessUpdate,
    request: Request,
    current: CurrentUser = Depends(ANY_WRITE),
    db: Session = Depends(get_db),
) -> FolderAccess:
    """Change who can see a folder (its owner, or ``files:admin``)."""
    settings: Settings = request.app.state.settings
    loc = _access(request, db, current, payload.root, write=True)
    scope = _scope(request, db, current, payload.root, loc)
    resolved = files.resolve_location(settings, payload.root, **loc.flags)
    folder = files.resolve_in_root(resolved, payload.path)
    if not folder.is_dir():
        raise NotFoundError("Folder not found", details={"path": payload.path})
    before, rule = folder_access.set_access(
        scope,
        folder,
        visibility=payload.visibility,
        grants=_grants(payload.grants),
        owner=current.user,
    )
    after = folder_access.snapshot(rule)
    rel = scope.rel_of(folder)
    audit.record_audit_event(
        db,
        event=audit.FILE_ACCESS_CHANGED,
        category=audit.CATEGORY_FILE,
        actor=current.user,
        target_type="directory",
        target_id=rel,
        details={"root": str(resolved), "path": rel, "before": before, "after": after},
        **request_audit_context(request),
        commit=False,
    )
    db.commit()
    scope.reload()
    return _folder_access_out(str(resolved), folder_access.access_info(scope, folder))


@router.get("/share-targets", response_model=ShareTargets)
def share_targets(
    current: CurrentUser = Depends(ANY_WRITE),
    db: Session = Depends(get_db),
) -> ShareTargets:
    """People and groups a folder can be shared with (names only, never email)."""
    from app.models import Group, User
    from app.services.security import effective_permissions_for_user

    users = []
    for user in db.execute(
        select(User).where(User.is_active.is_(True)).order_by(User.username)
    ).scalars():
        if user.id == current.user.id:
            continue
        permissions = effective_permissions_for_user(db, user)
        users.append(
            ShareTargetUser(
                id=user.id,
                username=user.username,
                display_name=user.display_name,
                can_use_files=bool({"files:read", "removable:read", "files:shared"} & permissions),
            )
        )
    groups = [
        ShareTargetGroup(id=group.id, name=group.name)
        for group in db.execute(select(Group).order_by(Group.name)).scalars()
    ]
    return ShareTargets(users=users, groups=groups)


# ---------------------------------------------------------------------------
# Copy / move jobs (Phase 16)
# ---------------------------------------------------------------------------


def _transfer_out(row: FileTransfer) -> TransferOut:
    return TransferOut(
        id=row.id,
        user_id=row.user_id,
        mode=row.mode,
        sources=[TransferItem(**item) for item in json.loads(row.sources)],
        dest_root=row.dest_root,
        dest_path=row.dest_path,
        conflict=row.conflict,
        state=row.state,
        total_bytes=row.total_bytes,
        done_bytes=row.done_bytes,
        total_files=row.total_files,
        done_files=row.done_files,
        skipped_files=row.skipped_files,
        current_name=row.current_name,
        message=row.message,
        errors=[TransferProblem(**item) for item in file_transfers.errors_of(row)],
        created_at=row.created_at,
        started_at=row.started_at,
        finished_at=row.finished_at,
    )


def _location(
    request: Request,
    db: Session,
    current: CurrentUser,
    root: str,
    path: str,
    *,
    write: bool,
    destination: bool = False,
) -> tuple[Location, folder_access.Scope]:
    """Resolve one end of a copy/move and check the caller may use it: read
    a source (edit it, for a move), edit the destination folder. A source
    folder holding private folders the caller can't open is refused."""
    settings: Settings = request.app.state.settings
    loc = _access(request, db, current, root, write=write)
    resolved = files.resolve_location(settings, root, **loc.flags).resolve()
    target = files.resolve_in_root(resolved, path)  # refuse escapes before queueing
    scope = _scope(request, db, current, root, loc)
    if loc.shared is not None:
        # Phase 23: jailed to the shared folder above, then expressed on the
        # NAS root or drive it is on, so a copy or move carries the rules of
        # private folders inside it (they live on that location).
        if write and not destination and target == resolved:
            raise BadRequestError(
                "A folder shared with you can't be moved; move what is inside it instead",
                details={"root": root},
            )
        resolved = loc.shared.base
        path = folder_access.normalize(f"{loc.shared.rel}/{path}")
    if destination:
        scope.require_edit(target)
    else:
        lexical = resolved / path.strip("/")
        if write:
            scope.require_edit(lexical.parent)
        scope.require_read(lexical)
        if lexical.is_dir() and not lexical.is_symlink():
            if write:
                scope.require_edit(lexical)
            scope.require_subtree(lexical, edit=write)
    return Location(root=resolved, rel=path.strip("/")), scope


def _own_transfer(db: Session, current: CurrentUser, transfer_id: int) -> FileTransfer:
    """Transfers are private to the user who started them (others get 404)."""
    row = db.get(FileTransfer, transfer_id)
    if row is None or row.user_id != current.user.id:
        raise NotFoundError("Transfer not found", details={"transfer_id": transfer_id})
    return row


@router.post("/transfers", response_model=TransferOut, status_code=202)
def create_transfer(
    payload: TransferCreate,
    request: Request,
    current: CurrentUser = Depends(ANY_WRITE),
    db: Session = Depends(get_db),
) -> TransferOut:
    """Copy or move files and folders between NAS folders and USB drives."""
    settings: Settings = request.app.state.settings
    move = payload.mode == "move"
    resolved_sources = [
        _location(request, db, current, item.root, item.path, write=move)
        for item in payload.sources
    ]
    destination, dest_scope = _location(
        request, db, current, payload.dest_root, payload.dest_path, write=True, destination=True
    )
    sources = [source for source, _ in resolved_sources]
    for source, scope in resolved_sources:
        # Phase 22: a private folder keeps its rules where it goes, so it
        # can't go where rules don't exist or be merged into another folder.
        if not (source.rel and scope.has_restricted(source.path)):
            continue
        if dest_scope.location is None:
            raise BadRequestError(
                "Private or shared folders can't be copied or moved into the public share",
                details={"path": source.rel},
            )
        if (destination.path / source.path.name).exists():
            raise ConflictError(
                "A folder with that name already exists there; private folders are never"
                " merged into another folder",
                details={"path": source.rel},
            )
    row = file_transfers.create(
        db,
        settings,
        actor=current.user,
        sources=sources,
        destination=destination,
        mode=payload.mode,
        conflict=payload.conflict,
        context=request_audit_context(request),
    )
    manager: TransferManager = request.app.state.transfers
    manager.submit(row.id)
    return _transfer_out(row)


@router.get("/transfers", response_model=list[TransferOut])
def list_transfers(
    limit: int = Query(default=20, ge=1, le=200),
    current: CurrentUser = Depends(ANY_READ),
    db: Session = Depends(get_db),
) -> list[TransferOut]:
    """The caller's most recent transfers, newest first."""
    rows = (
        db.execute(
            select(FileTransfer)
            .where(FileTransfer.user_id == current.user.id)
            .order_by(FileTransfer.id.desc())
            .limit(limit)
        )
        .scalars()
        .all()
    )
    return [_transfer_out(row) for row in rows]


@router.get("/transfers/{transfer_id}", response_model=TransferOut)
def get_transfer(
    transfer_id: int,
    current: CurrentUser = Depends(ANY_READ),
    db: Session = Depends(get_db),
) -> TransferOut:
    return _transfer_out(_own_transfer(db, current, transfer_id))


@router.post("/transfers/{transfer_id}/cancel", response_model=TransferOut)
def cancel_transfer(
    transfer_id: int,
    request: Request,
    current: CurrentUser = Depends(ANY_READ),
    db: Session = Depends(get_db),
) -> TransferOut:
    row = _own_transfer(db, current, transfer_id)
    file_transfers.request_cancel(db, row, current.user, request_audit_context(request))
    return _transfer_out(row)
