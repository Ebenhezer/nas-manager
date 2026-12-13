"""Restart the NAS Manager systemd units from the web UI.

The web and worker units are unprivileged and sandboxed, so the restart goes
through the privileged helper's ``service.restart`` operation, which accepts
only ``RESTARTABLE_UNITS``. Every attempt is audited. The helper restarts
units only while it answers: a helper that is down needs SSH (systemd already
restarts it after a crash).
"""

from __future__ import annotations

import logging
from typing import Any

from app.core.config import Settings
from app.core.errors import BadRequestError
from app.helper.protocol import RESTARTABLE_UNITS, intent_digest, validate_restart_unit
from app.models import User
from app.schemas.disks import OperationResult
from app.services import audit
from app.services.helper_client import call_helper

logger = logging.getLogger(__name__)

_LABELS = {
    "nas-manager.service": "the web application",
    "nas-manager-worker.service": "the background worker",
    "nas-manager-helper.service": "the privileged helper",
}


def is_restartable(settings: Settings, unit: str) -> bool:
    return settings.helper_enabled and unit in RESTARTABLE_UNITS


def _context(context: dict[str, Any] | None) -> dict[str, Any]:
    source = context or {}
    return {
        "ip_address": source.get("ip_address"),
        "user_agent": source.get("user_agent"),
        "request_id": source.get("request_id"),
    }


def restart_unit(
    db: Any,
    settings: Settings,
    *,
    unit: str,
    confirm: bool,
    actor: User,
    context: dict[str, Any] | None = None,
) -> OperationResult:
    try:
        unit = validate_restart_unit(unit)
    except ValueError as exc:
        raise BadRequestError(str(exc)) from exc
    if not confirm:
        raise BadRequestError("explicit confirmation is required (confirm: true)")
    params = {"unit": unit}
    payload = {**params, "intent": intent_digest("service.restart", params)}
    try:
        result = call_helper(settings, "service.restart", payload)
    except Exception as exc:
        try:
            audit.record_audit_event(
                db,
                event=audit.SERVICE_RESTART_FAILED,
                category=audit.CATEGORY_SYSTEM,
                outcome=audit.OUTCOME_FAILURE,
                actor=actor,
                target_type="systemd_unit",
                target_id=unit,
                details={"error": str(exc)},
                **_context(context),
                commit=False,
            )
            db.commit()
        except Exception:  # auditing must never mask the original error
            logger.exception("failed to record audit event for a service restart")
        raise
    # Committed before the reply: restarting the web app stops this process.
    audit.record_audit_event(
        db,
        event=audit.SERVICE_RESTART_REQUESTED,
        category=audit.CATEGORY_SYSTEM,
        actor=actor,
        target_type="systemd_unit",
        target_id=unit,
        details={"queued": bool(result.get("queued"))},
        **_context(context),
        commit=False,
    )
    db.commit()
    return OperationResult(
        ok=True,
        message=f"Restarting {_LABELS.get(unit, unit)} ({unit})",
        details={"unit": unit, "queued": bool(result.get("queued"))},
    )
