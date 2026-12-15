from __future__ import annotations

from datetime import timedelta

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.db.base import utcnow_naive
from app.models import AuthSession
from app.services.auth_service import token_digest

from .conftest import ADMIN_PASSWORD


def test_login_form_without_csrf_is_rejected(client: TestClient) -> None:
    # GET /login sets the csrf cookie; a POST without echoing it must fail.
    client.get("/login")
    response = client.post(
        "/login",
        data={"username": "admin", "password": ADMIN_PASSWORD},
        follow_redirects=False,
    )
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "csrf_failure"


def test_login_form_with_csrf_succeeds(client: TestClient) -> None:
    page = client.get("/login")
    assert "nas_csrf" in page.cookies
    token = client.cookies["nas_csrf"]
    response = client.post(
        "/login",
        data={"username": "admin", "password": ADMIN_PASSWORD, "_csrf": token},
        follow_redirects=False,
    )
    # There is no admin yet in this database, so expect a 401, not a redirect.
    assert response.status_code == 401


def test_authenticated_post_without_csrf_is_rejected(authed_client: TestClient) -> None:
    response = authed_client.post("/api/v1/auth/logout")
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "csrf_failure"


def test_authenticated_post_with_wrong_csrf_is_rejected(
    authed_client: TestClient, csrf_header: dict[str, str]
) -> None:
    response = authed_client.post("/api/v1/auth/logout", headers={"X-CSRF-Token": "not-the-token"})
    assert response.status_code == 403


def test_authenticated_post_with_csrf_succeeds(
    authed_client: TestClient, csrf_header: dict[str, str]
) -> None:
    response = authed_client.post("/api/v1/auth/logout", headers=csrf_header)
    assert response.status_code == 204


def test_api_login_without_cookies_is_not_blocked(client: TestClient) -> None:
    """A cookie-less API client is not CSRF-attackable and must not be blocked."""
    response = client.post(
        "/api/v1/auth/login", json={"username": "nobody", "password": "whatever-1234"}
    )
    assert response.status_code == 401  # credential failure, not 403


def test_forms_are_parsed_after_csrf_middleware_reads_body(
    authed_client: TestClient, csrf_header: dict[str, str]
) -> None:
    """The middleware re-injects buffered form bodies so routes can parse them."""
    response = authed_client.post(
        "/api/v1/auth/logout",
        data={"_csrf": csrf_header["X-CSRF-Token"]},
        follow_redirects=False,
    )
    assert response.status_code == 204  # the form token satisfied the double-submit check


def test_safe_methods_never_require_csrf(authed_client: TestClient) -> None:
    assert authed_client.get("/api/v1/auth/me").status_code == 200


def test_csrf_failure_response_carries_request_id(client: TestClient) -> None:
    client.get("/login")
    response = client.post(
        "/login", data={"username": "x", "password": "y"}, follow_redirects=False
    )
    assert response.status_code == 403
    assert response.headers["X-Request-ID"]
    assert response.json()["error"]["request_id"] == response.headers["X-Request-ID"]


# --- Leftover cookies of a dead session must not block a fresh login ---------


def _session_row_for(app: FastAPI, client: TestClient) -> tuple[object, object]:
    from sqlalchemy import select

    session = app.state.db.session_factory()
    row = session.execute(
        select(AuthSession).where(
            AuthSession.token_hash == token_digest(client.cookies["nas_session"])
        )
    ).scalar_one()
    return session, row


def _login_form_with_stale_session(client: TestClient) -> int:
    """Simulate a browser that dropped its (shorter-lived) CSRF cookie but
    still sends the old session cookie, then log in through the form."""
    client.cookies.delete("nas_csrf")
    assert "nas_session" in client.cookies
    page = client.get("/login")
    assert page.status_code == 200
    token = client.cookies["nas_csrf"]
    response = client.post(
        "/login",
        data={"username": "admin", "password": ADMIN_PASSWORD, "_csrf": token},
        follow_redirects=False,
    )
    return response.status_code


def test_login_with_leftover_expired_session_cookie_succeeds(
    app: FastAPI, authed_client: TestClient
) -> None:
    session, row = _session_row_for(app, authed_client)
    with session:
        row.expires_at = utcnow_naive() - timedelta(seconds=1)  # type: ignore[attr-defined]
        session.commit()
    assert _login_form_with_stale_session(authed_client) == 303


def test_login_with_leftover_revoked_session_cookie_succeeds(
    app: FastAPI, authed_client: TestClient
) -> None:
    session, row = _session_row_for(app, authed_client)
    with session:
        row.revoked_at = utcnow_naive()  # type: ignore[attr-defined]
        session.commit()
    assert _login_form_with_stale_session(authed_client) == 303


def test_live_session_still_enforces_bound_token(authed_client: TestClient) -> None:
    """A forged CSRF cookie that echoes itself must not pass while the
    session cookie belongs to a live session."""
    authed_client.cookies.delete("nas_csrf")
    authed_client.cookies.set("nas_csrf", "attacker-chosen-token")
    response = authed_client.post(
        "/api/v1/auth/logout", headers={"X-CSRF-Token": "attacker-chosen-token"}
    )
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "csrf_failure"


def test_login_csrf_cookie_lifetime_matches_session(app: FastAPI, admin_user: object) -> None:
    with TestClient(app) as test_client:
        response = test_client.post(
            "/api/v1/auth/login", json={"username": "admin", "password": ADMIN_PASSWORD}
        )
        assert response.status_code == 200
        max_ages: dict[str, str] = {}
        for header in response.headers.get_list("set-cookie"):
            name = header.split("=", 1)[0]
            for part in header.split(";"):
                key, _, value = part.strip().partition("=")
                if key.lower() == "max-age":
                    max_ages[name] = value
        assert max_ages["nas_csrf"] == max_ages["nas_session"]
        assert int(max_ages["nas_session"]) == app.state.settings.session_idle_max_seconds
