"""Runtime key/value settings stored in the database (non-secret values only)."""

from __future__ import annotations

import uuid

from sqlalchemy.orm import Session

from app.core.config import Settings
from app.models import User
from app.models.app_setting import AppSetting
from app.services import audit

INSTANCE_ID_KEY = "instance_id"

# Runtime policy switches. Values are "1" / "0".
# When on, users holding the built-in `operator` role additionally see the
# File manager and Samba pages read-only (files:read + samba:read). Writes
# always require explicit grants and are unaffected.
OPERATOR_VIEW_FILES_SAMBA_KEY = "operator_view_files_samba"

# Master switch for the public upload folder. When unset the config value
# applies (NAS_PUBLIC_UPLOAD_ENABLED); once an admin touches it in Settings
# this runtime value wins until it is flipped again. Stored as "1" / "0".
PUBLIC_UPLOAD_ENABLED_KEY = "public_upload_enabled"

# Master switch for the public share folder (Phase 17), with the same
# precedence: the Settings value wins once set, else NAS_PUBLIC_SHARE_ENABLED.
PUBLIC_SHARE_ENABLED_KEY = "public_share_enabled"

# Protected folders in the public share (Phase 19): the feature switch and
# whether visitors (no account) may create their own folders. Same
# precedence: the Settings value wins once set, else the config default.
PUBLIC_PROTECTED_ENABLED_KEY = "public_protected_enabled"
PUBLIC_PROTECTED_VISITOR_CREATE_KEY = "public_protected_visitor_create"


def get_setting(session: Session, key: str) -> str | None:
    row = session.get(AppSetting, key)
    return None if row is None else row.value


def set_setting(session: Session, key: str, value: str) -> None:
    row = session.get(AppSetting, key)
    if row is None:
        session.add(AppSetting(key=key, value=value))
    else:
        row.value = value
    session.commit()


def get_bool_setting(session: Session, key: str, *, default: bool = False) -> bool:
    value = get_setting(session, key)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def set_bool_setting(session: Session, key: str, value: bool) -> None:
    set_setting(session, key, "1" if value else "0")


def operator_files_samba_view_enabled(session: Session) -> bool:
    """Whether the `operator` role may view the Files and Samba pages."""
    return get_bool_setting(session, OPERATOR_VIEW_FILES_SAMBA_KEY)


def set_operator_files_samba_view(
    session: Session,
    *,
    enabled: bool,
    actor: User,
    ip_address: str | None = None,
    user_agent: str | None = None,
    request_id: str | None = None,
) -> None:
    """Flip the runtime toggle and record the audit event (admin-only in the API)."""
    set_bool_setting(session, OPERATOR_VIEW_FILES_SAMBA_KEY, enabled)
    audit.record_audit_event(
        session,
        event=audit.SETTINGS_UPDATED,
        category=audit.CATEGORY_SETTINGS,
        actor=actor,
        target_type="setting",
        target_id=OPERATOR_VIEW_FILES_SAMBA_KEY,
        details={"operator_view_files_samba": enabled},
        ip_address=ip_address,
        user_agent=user_agent,
        request_id=request_id,
        commit=False,
    )
    session.commit()


def public_uploads_enabled(session: Session, settings: Settings) -> bool:
    """Whether the public drop folder accepts uploads.

    The Settings runtime override wins once an admin has set it; otherwise the
    ``NAS_PUBLIC_UPLOAD_ENABLED`` config default applies.
    """
    value = get_setting(session, PUBLIC_UPLOAD_ENABLED_KEY)
    if value is None:
        return settings.public_upload_enabled
    return value.strip().lower() in {"1", "true", "yes", "on"}


def set_public_uploads_enabled(
    session: Session,
    *,
    enabled: bool,
    actor: User,
    ip_address: str | None = None,
    user_agent: str | None = None,
    request_id: str | None = None,
) -> None:
    """Flip the runtime switch and record the audit event (admin-only in the API)."""
    set_bool_setting(session, PUBLIC_UPLOAD_ENABLED_KEY, enabled)
    audit.record_audit_event(
        session,
        event=audit.PUBLIC_UPLOAD_TOGGLE_CHANGED,
        category=audit.CATEGORY_PUBLIC_UPLOAD,
        actor=actor,
        target_type="setting",
        target_id=PUBLIC_UPLOAD_ENABLED_KEY,
        details={"public_upload_enabled": enabled},
        ip_address=ip_address,
        user_agent=user_agent,
        request_id=request_id,
        commit=False,
    )
    session.commit()


def public_share_enabled(session: Session, settings: Settings) -> bool:
    """Whether the public share folder is served to anonymous visitors.

    The Settings runtime override wins once an admin has set it; otherwise the
    ``NAS_PUBLIC_SHARE_ENABLED`` config default applies.
    """
    value = get_setting(session, PUBLIC_SHARE_ENABLED_KEY)
    if value is None:
        return settings.public_share_enabled
    return value.strip().lower() in {"1", "true", "yes", "on"}


def set_public_share_enabled(
    session: Session,
    *,
    enabled: bool,
    actor: User,
    ip_address: str | None = None,
    user_agent: str | None = None,
    request_id: str | None = None,
) -> None:
    """Flip the runtime switch and record the audit event (admin-only in the API)."""
    set_bool_setting(session, PUBLIC_SHARE_ENABLED_KEY, enabled)
    audit.record_audit_event(
        session,
        event=audit.PUBLIC_SHARE_TOGGLE_CHANGED,
        category=audit.CATEGORY_PUBLIC_SHARE,
        actor=actor,
        target_type="setting",
        target_id=PUBLIC_SHARE_ENABLED_KEY,
        details={"public_share_enabled": enabled},
        ip_address=ip_address,
        user_agent=user_agent,
        request_id=request_id,
        commit=False,
    )
    session.commit()


def _runtime_bool(session: Session, key: str, default: bool) -> bool:
    value = get_setting(session, key)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def public_protected_enabled(session: Session, settings: Settings) -> bool:
    """Whether protected folders are offered at all (Phase 19)."""
    return _runtime_bool(session, PUBLIC_PROTECTED_ENABLED_KEY, settings.public_protected_enabled)


def public_protected_visitor_create(session: Session, settings: Settings) -> bool:
    """Whether visitors without an account may create protected folders."""
    return _runtime_bool(
        session, PUBLIC_PROTECTED_VISITOR_CREATE_KEY, settings.public_protected_visitor_create
    )


def set_public_protected_switch(
    session: Session,
    *,
    key: str,
    enabled: bool,
    actor: User,
    ip_address: str | None = None,
    user_agent: str | None = None,
    request_id: str | None = None,
) -> None:
    """Flip one of the two protected-folder switches and audit it."""
    if key not in {PUBLIC_PROTECTED_ENABLED_KEY, PUBLIC_PROTECTED_VISITOR_CREATE_KEY}:
        raise ValueError(f"not a protected-folder switch: {key}")
    set_bool_setting(session, key, enabled)
    audit.record_audit_event(
        session,
        event=audit.PUBLIC_PROTECTED_TOGGLE_CHANGED,
        category=audit.CATEGORY_PUBLIC_PROTECTED,
        actor=actor,
        target_type="setting",
        target_id=key,
        details={key: enabled},
        ip_address=ip_address,
        user_agent=user_agent,
        request_id=request_id,
        commit=False,
    )
    session.commit()


def ensure_instance_id(session: Session) -> str:
    """Return this installation's stable identifier, creating it on first use."""
    existing = get_setting(session, INSTANCE_ID_KEY)
    if existing is not None:
        return existing
    instance_id = str(uuid.uuid4())
    set_setting(session, INSTANCE_ID_KEY, instance_id)
    return instance_id
