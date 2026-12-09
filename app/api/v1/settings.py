from __future__ import annotations

from dataclasses import asdict
from typing import Literal

from fastapi import APIRouter, Depends, Request
from sqlalchemy.orm import Session

from app.api.v1.deps import (
    CurrentUser,
    request_audit_context,
    require_permission,
    require_session_permission,
)
from app.core.config import Settings
from app.db.dependencies import get_db
from app.schemas.settings import (
    PublicLocationChoice,
    PublicLocations,
    PublicLocationStatus,
    PublicLocationUpdate,
    RuntimeSettings,
    RuntimeSettingsUpdate,
)
from app.services import public_locations, settings_service

router = APIRouter(prefix="/settings", tags=["settings"])


def _current(db: Session, settings: Settings) -> RuntimeSettings:
    return RuntimeSettings(
        operator_view_files_samba=settings_service.operator_files_samba_view_enabled(db),
        public_upload_enabled=settings_service.public_uploads_enabled(db, settings),
        public_share_enabled=settings_service.public_share_enabled(db, settings),
        public_protected_enabled=settings_service.public_protected_enabled(db, settings),
        public_protected_visitor_create=settings_service.public_protected_visitor_create(
            db, settings
        ),
    )


@router.get("", response_model=RuntimeSettings)
def get_runtime_settings(
    request: Request,
    current: CurrentUser = Depends(require_permission("settings:read")),
    db: Session = Depends(get_db),
) -> RuntimeSettings:
    settings: Settings = request.app.state.settings
    return _current(db, settings)


@router.put("", response_model=RuntimeSettings)
def update_runtime_settings(
    payload: RuntimeSettingsUpdate,
    request: Request,
    current: CurrentUser = Depends(require_permission("settings:write")),
    db: Session = Depends(get_db),
) -> RuntimeSettings:
    settings: Settings = request.app.state.settings
    if payload.operator_view_files_samba is not None:
        settings_service.set_operator_files_samba_view(
            db,
            enabled=payload.operator_view_files_samba,
            actor=current.user,
            **request_audit_context(request),
        )
    if payload.public_upload_enabled is not None:
        settings_service.set_public_uploads_enabled(
            db,
            enabled=payload.public_upload_enabled,
            actor=current.user,
            **request_audit_context(request),
        )
    if payload.public_share_enabled is not None:
        settings_service.set_public_share_enabled(
            db,
            enabled=payload.public_share_enabled,
            actor=current.user,
            **request_audit_context(request),
        )
    for key, value in (
        (settings_service.PUBLIC_PROTECTED_ENABLED_KEY, payload.public_protected_enabled),
        (
            settings_service.PUBLIC_PROTECTED_VISITOR_CREATE_KEY,
            payload.public_protected_visitor_create,
        ),
    ):
        if value is not None:
            settings_service.set_public_protected_switch(
                db, key=key, enabled=value, actor=current.user, **request_audit_context(request)
            )
    return _current(db, settings)


# ---------------------------------------------------------------------------
# Where the public drop folder and public share live (Phase 18)
# ---------------------------------------------------------------------------


def _locations(db: Session, settings: Settings) -> PublicLocations:
    return PublicLocations(
        upload=PublicLocationStatus(**asdict(public_locations.status(db, settings, "upload"))),
        share=PublicLocationStatus(**asdict(public_locations.status(db, settings, "share"))),
        choices=[PublicLocationChoice(**c) for c in public_locations.choices(settings)],
    )


@router.get("/public-locations", response_model=PublicLocations)
def get_public_locations(
    request: Request,
    current: CurrentUser = Depends(require_permission("settings:read")),
    db: Session = Depends(get_db),
) -> PublicLocations:
    return _locations(db, request.app.state.settings)


@router.put("/public-locations/{feature}", response_model=PublicLocations)
def set_public_location(
    feature: Literal["upload", "share"],
    payload: PublicLocationUpdate,
    request: Request,
    current: CurrentUser = Depends(require_session_permission("settings:write")),
    db: Session = Depends(get_db),
) -> PublicLocations:
    settings: Settings = request.app.state.settings
    public_locations.set_location(
        db,
        settings,
        feature,
        kind=payload.kind,
        actor=current.user,
        drive_root=payload.drive_root,
        folder=payload.folder,
        root=payload.root,
        path=payload.path,
        context=request_audit_context(request),
    )
    return _locations(db, settings)
