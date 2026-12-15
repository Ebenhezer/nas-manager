"""Restarting the NAS Manager units from the Monitoring page."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.core.config import Settings
from app.db.base import utcnow_naive
from app.helper.protocol import intent_digest
from app.models import User
from app.models.monitoring import MonitorCheck
from app.services import service_control
from app.services.helper_client import HelperUnavailableError
from tests.conftest import ADMIN_PASSWORD, login

WORKER = "nas-manager-worker.service"
URL = f"/api/v1/monitoring/services/{WORKER}/restart"


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return Settings(
        _env_file=None,
        environment="test",
        data_dir=tmp_path / "data",
        log_to_console=False,
        log_to_file=False,
        argon2_time_cost=1,
        argon2_memory_cost=64,
        argon2_parallelism=1,
        helper_enabled=True,
        helper_socket=tmp_path / "hk" / "helper.sock",
    )


@pytest.fixture
def helper_calls(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, dict[str, Any]]]:
    calls: list[tuple[str, dict[str, Any]]] = []

    def fake(settings: Settings, op: str, params: dict[str, Any]) -> dict[str, Any]:
        calls.append((op, params))
        return {"unit": params["unit"], "queued": True}

    monkeypatch.setattr(service_control, "call_helper", fake)
    return calls


def _user_client(app: FastAPI, admin_user: User, username: str, role: str) -> TestClient:
    from app.services.users_service import create_user

    with app.state.db.session_factory() as session:
        create_user(
            session,
            username=username,
            password=ADMIN_PASSWORD,
            display_name=None,
            email=None,
            role_names=[role],
            groups=[],
            settings=app.state.settings,
            actor=admin_user,
        )
    client = TestClient(app)
    login(client, username, ADMIN_PASSWORD)
    return client


def _csrf(client: TestClient) -> dict[str, str]:
    return {"X-CSRF-Token": client.cookies.get("nas_csrf", "") or ""}


def _events(client: TestClient) -> list[dict[str, Any]]:
    body = client.get("/api/v1/audit/events?category=system").json()
    return [e for e in body["events"] if e["event"].startswith("system.service_restart")]


def test_admin_restarts_the_worker(
    authed_client: TestClient,
    csrf_header: dict[str, str],
    helper_calls: list[tuple[str, dict[str, Any]]],
) -> None:
    response = authed_client.post(URL, json={"confirm": True}, headers=csrf_header)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["ok"] is True
    assert WORKER in body["message"]
    assert helper_calls == [
        (
            "service.restart",
            {"unit": WORKER, "intent": intent_digest("service.restart", {"unit": WORKER})},
        )
    ]
    events = _events(authed_client)
    assert [(e["event"], e["outcome"], e["target_id"]) for e in events] == [
        ("system.service_restart_requested", "success", WORKER)
    ]


def test_confirmation_is_required(
    authed_client: TestClient,
    csrf_header: dict[str, str],
    helper_calls: list[tuple[str, dict[str, Any]]],
) -> None:
    for payload in ({}, {"confirm": False}):
        response = authed_client.post(URL, json=payload, headers=csrf_header)
        assert response.status_code == 400
    assert helper_calls == []


@pytest.mark.parametrize("unit", ["smbd.service", "sshd.service", "nas-manager"])
def test_only_nas_manager_units(
    authed_client: TestClient,
    csrf_header: dict[str, str],
    helper_calls: list[tuple[str, dict[str, Any]]],
    unit: str,
) -> None:
    response = authed_client.post(
        f"/api/v1/monitoring/services/{unit}/restart", json={"confirm": True}, headers=csrf_header
    )
    assert response.status_code == 400
    assert helper_calls == []


def test_helper_unavailable_is_reported_and_audited(
    authed_client: TestClient,
    csrf_header: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def boom(settings: Settings, op: str, params: dict[str, Any]) -> dict[str, Any]:
        raise HelperUnavailableError("the privileged helper is not reachable")

    monkeypatch.setattr(service_control, "call_helper", boom)
    response = authed_client.post(URL, json={"confirm": True}, headers=csrf_header)
    assert response.status_code == 503
    events = _events(authed_client)
    assert [(e["event"], e["outcome"]) for e in events] == [
        ("system.service_restart_failed", "failure")
    ]
    assert "not reachable" in events[0]["details"]["error"]


def test_needs_system_write(
    app: FastAPI,
    admin_user: User,
    helper_calls: list[tuple[str, dict[str, Any]]],
) -> None:
    anonymous = TestClient(app)
    assert anonymous.post(URL, json={"confirm": True}).status_code == 401
    operator = _user_client(app, admin_user, "olga", "operator")
    assert operator.get("/api/v1/monitoring/overview").status_code == 200
    response = operator.post(URL, json={"confirm": True}, headers=_csrf(operator))
    assert response.status_code == 403
    assert helper_calls == []


def test_api_tokens_cannot_restart(
    app: FastAPI,
    authed_client: TestClient,
    csrf_header: dict[str, str],
    helper_calls: list[tuple[str, dict[str, Any]]],
) -> None:
    created = authed_client.post(
        "/api/v1/tokens",
        json={"name": "script", "scopes": ["system:read", "system:write"]},
        headers=csrf_header,
    )
    assert created.status_code == 201, created.text
    raw = created.json()["token"]
    with TestClient(app) as script:
        headers = {"Authorization": f"Bearer {raw}"}
        assert script.get("/api/v1/monitoring/overview", headers=headers).status_code == 200
        response = script.post(URL, json={"confirm": True}, headers=headers)
    assert response.status_code in (401, 403)
    assert helper_calls == []


def test_restartable_units_are_reported(app: FastAPI, authed_client: TestClient) -> None:
    with app.state.db.session_factory() as session:
        for unit in ("smbd.service", WORKER):
            row = MonitorCheck(key=f"service:{unit}", kind="service", target=unit)
            row.status, row.summary, row.checked_at = "ok", "active (running)", utcnow_naive()
            row.details = {}
            session.add(row)
        session.commit()
    overview = authed_client.get("/api/v1/monitoring/overview").json()
    assert overview["restartable_units"] == [
        "nas-manager.service",
        "nas-manager-worker.service",
        "nas-manager-helper.service",
    ]
    services = authed_client.get("/api/v1/monitoring/services").json()
    assert {s["unit"]: s["restartable"] for s in services} == {
        "smbd.service": False,
        WORKER: True,
    }

    app.state.settings = app.state.settings.model_copy(update={"helper_enabled": False})
    assert authed_client.get("/api/v1/monitoring/overview").json()["restartable_units"] == []
    services = authed_client.get("/api/v1/monitoring/services").json()
    assert all(s["restartable"] is False for s in services)


def test_monitoring_page_shows_restart_only_to_admins(
    app: FastAPI, admin_user: User, authed_client: TestClient
) -> None:
    page = authed_client.get("/monitoring")
    assert page.status_code == 200
    assert 'data-can-restart="true"' in page.text
    operator = _user_client(app, admin_user, "olga", "operator")
    page = operator.get("/monitoring")
    assert page.status_code == 200
    assert 'data-can-restart="false"' in page.text
