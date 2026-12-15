"""Protected folders in the public share (Phase 19)."""

from __future__ import annotations

import io
import zipfile
from datetime import timedelta
from pathlib import Path

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.db.base import utcnow_naive
from app.models import AuditEvent, ProtectedFolder, ProtectedFolderGrant, User
from app.services import audit, settings_service

from .conftest import ADMIN_PASSWORD

SHARE = "/api/v1/public/share"
API = "/api/v1/public/protected"
ADMIN = "/api/v1/protected-folders"
CODE = "open-sesame"


def _share(app: FastAPI) -> Path:
    return Path(app.state.settings.resolved_public_share_dir)


def _switch(app: FastAPI, key: str, value: bool) -> None:
    with app.state.db.session_factory() as session:
        settings_service.set_bool_setting(session, key, value)


def _on(app: FastAPI, *, visitors: bool = True) -> None:
    _switch(app, settings_service.PUBLIC_SHARE_ENABLED_KEY, True)
    _switch(app, settings_service.PUBLIC_PROTECTED_ENABLED_KEY, True)
    _switch(app, settings_service.PUBLIC_PROTECTED_VISITOR_CREATE_KEY, visitors)


def _visitor(app: FastAPI) -> TestClient:
    """An anonymous browser: it has visited /public, so it holds nas_csrf."""
    client = TestClient(app)
    client.get("/public")
    return client


def _csrf(client: TestClient) -> dict[str, str]:
    return {"X-CSRF-Token": client.cookies["nas_csrf"]}


def _create(client: TestClient, name: str = "Holiday", code: str = CODE) -> str:
    response = client.post(API, json={"name": name, "code": code}, headers=_csrf(client))
    assert response.status_code == 201, response.text
    return str(response.json()["id"])


def _upload(client: TestClient, folder_id: str, name: str, data: bytes, path: str = "") -> object:
    return client.post(
        f"{API}/{folder_id}/upload",
        params={"name": name, "path": path},
        content=data,
        headers={**_csrf(client), "Content-Type": "application/octet-stream"},
    )


def _events(app: FastAPI, event: str) -> list[AuditEvent]:
    with app.state.db.session_factory() as session:
        return list(session.execute(select(AuditEvent).where(AuditEvent.event == event)).scalars())


# ---------------------------------------------------------------------------
# Switches
# ---------------------------------------------------------------------------


def test_off_by_default(app: FastAPI) -> None:
    _switch(app, settings_service.PUBLIC_SHARE_ENABLED_KEY, True)
    with _visitor(app) as client:
        assert client.get(f"{API}/policy").status_code == 404
        response = client.post(API, json={"name": "x", "code": CODE}, headers=_csrf(client))
        assert response.status_code == 404
        assert (
            client.post(f"{API}/abc/unlock", json={"code": CODE}, headers=_csrf(client)).status_code
            == 404
        )


def test_visitor_create_needs_its_own_switch_but_staff_can_create(
    app: FastAPI, authed_client: TestClient, csrf_header: dict[str, str]
) -> None:
    _on(app, visitors=False)
    with _visitor(app) as client:
        assert client.get(f"{API}/policy").json()["visitor_create"] is False
        response = client.post(API, json={"name": "Mine", "code": CODE}, headers=_csrf(client))
        assert response.status_code == 403
    response = authed_client.post(ADMIN, json={"name": "Staff", "code": CODE}, headers=csrf_header)
    assert response.status_code == 201, response.text
    assert (_share(app) / "Staff").is_dir()
    assert response.json()["created_by"] == "admin"
    assert response.json()["expires_at"] is None


# ---------------------------------------------------------------------------
# Creating
# ---------------------------------------------------------------------------


def test_visitor_creates_folder_and_is_let_in(app: FastAPI) -> None:
    _on(app)
    with _visitor(app) as client:
        folder_id = _create(client)
        assert (_share(app) / "Holiday").is_dir()
        assert "nas_public_grant" in client.cookies
        listing = client.get(f"{API}/{folder_id}")
        assert listing.status_code == 200
        assert listing.json()["folder"]["name"] == "Holiday"
        assert listing.json()["folder"]["expires_at"] is not None
    with app.state.db.session_factory() as session:
        row = session.get(ProtectedFolder, folder_id)
        assert row is not None and row.created_by_visitor
        assert CODE not in row.code_hash
        grant = session.execute(select(ProtectedFolderGrant)).scalar_one()
        assert len(grant.token_hash) == 64  # only the digest is stored
    assert len(_events(app, audit.PUBLIC_PROTECTED_CREATED)) == 1


def test_create_validation(app: FastAPI) -> None:
    _on(app)
    (_share(app) / "Existing").mkdir()
    with _visitor(app) as client:
        h = _csrf(client)
        assert client.post(API, json={"name": "Short", "code": "abc"}, headers=h).status_code == 400
        assert (
            client.post(API, json={"name": ".hidden", "code": CODE}, headers=h).status_code == 400
        )
        assert client.post(API, json={"name": "..", "code": CODE}, headers=h).status_code == 400
        assert client.post(API, json={"name": "a/b", "code": CODE}, headers=h).status_code == 400
        assert (
            client.post(API, json={"name": "Existing", "code": CODE}, headers=h).status_code == 409
        )
        _create(client, "Taken")
        # Names clash ignoring case (FAT/exFAT drives).
        assert client.post(API, json={"name": "TAKEN", "code": CODE}, headers=h).status_code == 409


def test_create_is_limited_per_address_and_in_total(
    app: FastAPI, authed_client: TestClient, csrf_header: dict[str, str]
) -> None:
    _on(app)
    with _visitor(app) as client:
        for index in range(3):
            _create(client, f"Box {index}")
        response = client.post(API, json={"name": "Box 9", "code": CODE}, headers=_csrf(client))
        assert response.status_code == 429
        assert "Retry-After" in response.headers
    app.state.settings.public_protected_max_folders = 3
    app.state.protected_create_throttle = None
    with _visitor(app) as client:
        response = client.post(API, json={"name": "Box 8", "code": CODE}, headers=_csrf(client))
        assert response.status_code == 409
    # Staff folders do not count against the visitor cap.
    response = authed_client.post(ADMIN, json={"name": "Staff", "code": CODE}, headers=csrf_header)
    assert response.status_code == 201


# ---------------------------------------------------------------------------
# Locked from the ordinary public share
# ---------------------------------------------------------------------------


def test_locked_folder_is_hidden_from_the_open_share(app: FastAPI) -> None:
    _on(app)
    root = _share(app)
    (root / "open.txt").write_bytes(b"open")
    with _visitor(app) as creator:
        folder_id = _create(creator, "Secret")
        assert _upload(creator, folder_id, "inside.txt", b"private").status_code == 201
    with _visitor(app) as stranger:
        entries = {e["name"]: e for e in stranger.get(SHARE).json()["entries"]}
        assert entries["Secret"]["protected"] is True
        assert entries["Secret"]["protected_id"] == folder_id
        assert entries["Secret"]["size"] == 0 and entries["Secret"]["modified"] is None
        for spelling in ("Secret", "secret", "SECRET", "/Secret/"):
            response = stranger.get(SHARE, params={"path": spelling})
            assert response.status_code == 403, spelling
            assert response.json()["error"]["code"] == "locked"
        assert (
            stranger.get(f"{SHARE}/file", params={"path": "Secret/inside.txt"}).status_code == 403
        )
        assert stranger.get(f"{SHARE}/zip", params={"path": "Secret"}).status_code == 403
        archive = zipfile.ZipFile(io.BytesIO(stranger.get(f"{SHARE}/zip").content))
        assert not any("inside.txt" in name for name in archive.namelist())
        assert any(name.endswith("open.txt") for name in archive.namelist())
        assert stranger.get(f"{API}/{folder_id}").status_code == 403


def test_switching_the_feature_off_hides_but_never_exposes(app: FastAPI) -> None:
    _on(app)
    with _visitor(app) as client:
        folder_id = _create(client, "Secret")
        _upload(client, folder_id, "inside.txt", b"private")
    _switch(app, settings_service.PUBLIC_PROTECTED_ENABLED_KEY, False)
    with _visitor(app) as stranger:
        names = [e["name"] for e in stranger.get(SHARE).json()["entries"]]
        assert "Secret" not in names
        assert stranger.get(SHARE, params={"path": "Secret"}).status_code == 403
        assert (
            stranger.get(f"{SHARE}/file", params={"path": "Secret/inside.txt"}).status_code == 403
        )


# ---------------------------------------------------------------------------
# Unlocking
# ---------------------------------------------------------------------------


def test_unlock_with_the_right_code_only(app: FastAPI) -> None:
    _on(app)
    with _visitor(app) as creator:
        folder_id = _create(creator, "Secret")
        other_id = _create(creator, "Other")
    with _visitor(app) as client:
        h = _csrf(client)
        response = client.post(f"{API}/{folder_id}/unlock", json={"code": "wrong-code"}, headers=h)
        assert response.status_code == 401
        assert client.get(f"{API}/{folder_id}").status_code == 403
        response = client.post(f"{API}/{folder_id}/unlock", json={"code": CODE}, headers=h)
        assert response.status_code == 200
        assert client.get(f"{API}/{folder_id}").status_code == 200
        # The grant opens that folder only.
        assert client.get(f"{API}/{other_id}").status_code == 403
        assert client.post(f"{API}/{folder_id}/lock", headers=h).status_code == 204
        assert client.get(f"{API}/{folder_id}").status_code == 403
    assert len(_events(app, audit.PUBLIC_PROTECTED_UNLOCK_FAILED)) == 1
    assert len(_events(app, audit.PUBLIC_PROTECTED_UNLOCKED)) == 1


def test_unlock_is_rate_limited_per_address(app: FastAPI) -> None:
    _on(app)
    with _visitor(app) as client:
        folder_id = _create(client, "Secret")
        h = _csrf(client)
        codes = [
            client.post(
                f"{API}/{folder_id}/unlock", json={"code": "nope-nope"}, headers=h
            ).status_code
            for _ in range(11)
        ]
        assert codes[:10] == [401] * 10
        assert codes[10] == 429


def test_folder_locks_after_repeated_failures(app: FastAPI) -> None:
    _on(app)
    app.state.settings.public_protected_lockout_failures = 3
    app.state.protected_unlock_throttle = None
    with _visitor(app) as client:
        folder_id = _create(client, "Secret")
        h = _csrf(client)
        for _ in range(3):
            assert (
                client.post(
                    f"{API}/{folder_id}/unlock", json={"code": "nope-nope"}, headers=h
                ).status_code
                == 401
            )
        response = client.post(f"{API}/{folder_id}/unlock", json={"code": CODE}, headers=h)
        assert response.status_code == 429  # even the right code waits
        assert "Retry-After" in response.headers
    assert len(_events(app, audit.PUBLIC_PROTECTED_LOCKED_OUT)) == 1


def test_grant_expires(app: FastAPI) -> None:
    _on(app)
    with _visitor(app) as client:
        folder_id = _create(client, "Secret")
        with app.state.db.session_factory() as session:
            for grant in session.execute(select(ProtectedFolderGrant)).scalars():
                grant.expires_at = utcnow_naive() - timedelta(seconds=1)
            session.commit()
        assert client.get(f"{API}/{folder_id}").status_code == 403


# ---------------------------------------------------------------------------
# Full control inside an unlocked folder
# ---------------------------------------------------------------------------


def test_full_control_inside(app: FastAPI) -> None:
    _on(app)
    root = _share(app)
    with _visitor(app) as client:
        folder_id = _create(client, "Box")
        h = _csrf(client)
        assert _upload(client, folder_id, "a.txt", b"alpha").status_code == 201
        assert _upload(client, folder_id, "a.txt", b"again").json()["name"] == "a (1).txt"
        assert (
            client.post(f"{API}/{folder_id}/mkdir", json={"name": "sub"}, headers=h).status_code
            == 201
        )
        assert _upload(client, folder_id, "b.txt", b"bravo", path="sub").status_code == 201
        listing = client.get(f"{API}/{folder_id}", params={"path": "sub"}).json()
        assert [e["path"] for e in listing["entries"]] == ["sub/b.txt"]
        download = client.get(f"{API}/{folder_id}/file", params={"path": "sub/b.txt"})
        assert download.content == b"bravo"
        assert download.headers["content-disposition"].startswith("attachment")
        assert download.headers["content-security-policy"] == "sandbox"
        archive = zipfile.ZipFile(io.BytesIO(client.get(f"{API}/{folder_id}/zip").content))
        assert sorted(archive.namelist()) == [
            "Box/a (1).txt",
            "Box/a.txt",
            "Box/sub/",
            "Box/sub/b.txt",
        ]
        response = client.post(
            f"{API}/{folder_id}/rename", json={"path": "a.txt", "new_name": "c.txt"}, headers=h
        )
        assert response.status_code == 200
        assert (root / "Box" / "c.txt").read_bytes() == b"alpha"
        assert (
            client.delete(f"{API}/{folder_id}/entry", params={"path": "sub"}, headers=h).status_code
            == 204
        )
        assert not (root / "Box" / "sub").exists()
        summary = client.get(f"{API}/{folder_id}").json()["folder"]
        assert summary["used_bytes"] == len(b"alpha") + len(b"again")


def test_inside_paths_cannot_escape_or_touch_the_folder_itself(app: FastAPI) -> None:
    _on(app)
    root = _share(app)
    (root / "outside.txt").write_bytes(b"x")
    with _visitor(app) as client:
        folder_id = _create(client, "Box")
        (root / "Box" / "link").symlink_to(root / "outside.txt")
        h = _csrf(client)
        assert client.get(f"{API}/{folder_id}", params={"path": "../"}).status_code == 400
        assert client.get(f"{API}/{folder_id}/file", params={"path": "link"}).status_code == 404
        assert (
            client.get(f"{API}/{folder_id}/file", params={"path": "../outside.txt"}).status_code
            == 400
        )
        assert client.delete(
            f"{API}/{folder_id}/entry", params={"path": "/"}, headers=h
        ).status_code in {400, 422}
        response = client.post(
            f"{API}/{folder_id}/rename", json={"path": ".", "new_name": "x"}, headers=h
        )
        assert response.status_code == 400
        assert _upload(client, folder_id, "../evil.txt", b"x").status_code == 400
        assert _upload(client, folder_id, ".hidden", b"x").status_code == 400
        assert (root / "Box").is_dir()


def test_upload_limits(app: FastAPI) -> None:
    _on(app)
    app.state.settings.public_protected_quota_bytes = 10_000
    app.state.settings.public_protected_max_file_bytes = 6_000
    with _visitor(app) as client:
        folder_id = _create(client, "Box")
        assert _upload(client, folder_id, "big.bin", b"x" * 7_000).status_code == 413
        assert _upload(client, folder_id, "one.bin", b"x" * 6_000).status_code == 201
        response = _upload(client, folder_id, "two.bin", b"x" * 5_000)
        assert response.status_code == 413
        assert response.json()["error"]["code"] == "quota_exceeded"
        assert not [p for p in (_share(app) / "Box").iterdir() if p.name.startswith(".nas-upload-")]


def test_writes_need_the_csrf_token(app: FastAPI) -> None:
    _on(app)
    with _visitor(app) as client:
        folder_id = _create(client, "Box")
        response = client.post(f"{API}/{folder_id}/mkdir", json={"name": "sub"})
        assert response.status_code == 403
        assert response.json()["error"]["code"] == "csrf_failure"


def test_change_code_and_delete_need_the_current_code(app: FastAPI) -> None:
    _on(app)
    with _visitor(app) as owner:
        folder_id = _create(owner, "Box")
    with _visitor(app) as friend:
        friend.post(f"{API}/{folder_id}/unlock", json={"code": CODE}, headers=_csrf(friend))
        assert friend.get(f"{API}/{folder_id}").status_code == 200
    with _visitor(app) as owner:
        h = _csrf(owner)
        owner.post(f"{API}/{folder_id}/unlock", json={"code": CODE}, headers=h)
        bad = owner.post(
            f"{API}/{folder_id}/code",
            json={"current_code": "nope-nope", "new_code": "new-code-1"},
            headers=h,
        )
        assert bad.status_code == 401
        ok = owner.post(
            f"{API}/{folder_id}/code",
            json={"current_code": CODE, "new_code": "new-code-1"},
            headers=h,
        )
        assert ok.status_code == 200
        assert owner.get(f"{API}/{folder_id}").status_code == 200  # the changer stays in
        with _visitor(app) as friend_again:
            # Every other grant was revoked (fresh client: no grant anyway).
            assert friend_again.get(f"{API}/{folder_id}").status_code == 403
        assert (
            owner.post(f"{API}/{folder_id}/delete", json={"code": CODE}, headers=h).status_code
            == 401
        )
        assert (
            owner.post(
                f"{API}/{folder_id}/delete", json={"code": "new-code-1"}, headers=h
            ).status_code
            == 204
        )
    assert not (_share(app) / "Box").exists()
    with app.state.db.session_factory() as session:
        assert session.get(ProtectedFolder, folder_id) is None


def test_code_change_revokes_other_browsers(app: FastAPI) -> None:
    _on(app)
    owner = _visitor(app)
    friend = _visitor(app)
    with owner, friend:
        folder_id = _create(owner, "Box")
        friend.post(f"{API}/{folder_id}/unlock", json={"code": CODE}, headers=_csrf(friend))
        assert friend.get(f"{API}/{folder_id}").status_code == 200
        owner.post(
            f"{API}/{folder_id}/code",
            json={"current_code": CODE, "new_code": "new-code-1"},
            headers=_csrf(owner),
        )
        assert friend.get(f"{API}/{folder_id}").status_code == 403
        assert owner.get(f"{API}/{folder_id}").status_code == 200


# ---------------------------------------------------------------------------
# Housekeeping
# ---------------------------------------------------------------------------


def test_sweep_removes_idle_visitor_folders_only(
    app: FastAPI, authed_client: TestClient, csrf_header: dict[str, str]
) -> None:
    _on(app)
    with _visitor(app) as client:
        folder_id = _create(client, "Old")
    authed_client.post(ADMIN, json={"name": "Staff", "code": CODE}, headers=csrf_header)
    with app.state.db.session_factory() as session:
        for row in session.execute(select(ProtectedFolder)).scalars():
            row.last_access_at = utcnow_naive() - timedelta(days=31)
        session.commit()
    response = authed_client.post(f"{ADMIN}/sweep", headers=csrf_header)
    assert response.json() == {"removed_idle": 1}
    assert not (_share(app) / "Old").exists()
    assert (_share(app) / "Staff").is_dir()
    with app.state.db.session_factory() as session:
        assert session.get(ProtectedFolder, folder_id) is None


def test_sweep_keeps_records_of_missing_folders(
    app: FastAPI, authed_client: TestClient, csrf_header: dict[str, str]
) -> None:
    """The share may have moved; if the old drive returns, its folders must
    still be protected."""
    _on(app)
    with _visitor(app) as client:
        _create(client, "Gone")
    (_share(app) / "Gone").rmdir()
    authed_client.post(f"{ADMIN}/sweep", headers=csrf_header)
    (_share(app) / "Gone").mkdir()
    with _visitor(app) as stranger:
        assert stranger.get(SHARE, params={"path": "Gone"}).status_code == 403


# ---------------------------------------------------------------------------
# Staff
# ---------------------------------------------------------------------------


def _make_user(app: FastAPI, admin: User, username: str, roles: list[str]) -> None:
    from app.services.users_service import create_user

    with app.state.db.session_factory() as session:
        create_user(
            session,
            username=username,
            password=ADMIN_PASSWORD,
            display_name=None,
            email=None,
            role_names=roles,
            groups=[],
            settings=app.state.settings,
            actor=admin,
        )


def test_staff_routes_need_the_protect_permission(app: FastAPI, admin_user: User) -> None:
    _on(app)
    _make_user(app, admin_user, "op", ["operator"])
    with TestClient(app) as client:
        client.post("/api/v1/auth/login", json={"username": "op", "password": ADMIN_PASSWORD})
        assert client.get(ADMIN).status_code == 403


def test_staff_protect_existing_reset_code_and_unprotect(
    app: FastAPI, authed_client: TestClient, csrf_header: dict[str, str]
) -> None:
    _on(app)
    root = _share(app)
    (root / "Reports").mkdir()
    (root / "Reports" / "q1.txt").write_bytes(b"12345")
    response = authed_client.post(
        ADMIN, json={"name": "Reports", "code": CODE, "existing": True}, headers=csrf_header
    )
    assert response.status_code == 201, response.text
    folder_id = response.json()["id"]
    assert response.json()["used_bytes"] == 5
    with _visitor(app) as visitor:
        assert visitor.get(f"{SHARE}/file", params={"path": "Reports/q1.txt"}).status_code == 403
        visitor.post(f"{API}/{folder_id}/unlock", json={"code": CODE}, headers=_csrf(visitor))
        assert visitor.get(f"{API}/{folder_id}").status_code == 200
        assert (
            authed_client.post(
                f"{ADMIN}/{folder_id}/code", json={"code": "other-code"}, headers=csrf_header
            ).status_code
            == 204
        )
        assert visitor.get(f"{API}/{folder_id}").status_code == 403
    overview = authed_client.get(ADMIN).json()
    assert [f["name"] for f in overview["folders"]] == ["Reports"]
    response = authed_client.patch(
        f"{ADMIN}/{folder_id}", json={"quota_bytes": 4096}, headers=csrf_header
    )
    assert response.json()["quota_bytes"] == 4096
    assert authed_client.delete(f"{ADMIN}/{folder_id}", headers=csrf_header).status_code == 204
    assert (root / "Reports" / "q1.txt").exists()  # unprotected, files kept
    with _visitor(app) as visitor:
        assert visitor.get(f"{SHARE}/file", params={"path": "Reports/q1.txt"}).status_code == 200


def test_file_manager_cannot_rename_or_move_a_protected_folder(
    app: FastAPI, authed_client: TestClient, csrf_header: dict[str, str]
) -> None:
    _on(app)
    root = _share(app)
    (root / "Docs").mkdir()
    authed_client.post(ADMIN, json={"name": "Vault", "code": CODE}, headers=csrf_header)
    public_root = next(
        loc["root"]
        for loc in authed_client.get("/api/v1/files/locations").json()
        if loc["kind"] == "public"
    )
    listing = authed_client.get("/api/v1/files/list", params={"root": public_root}).json()
    assert {e["name"]: e["protected"] for e in listing["entries"]} == {"Docs": False, "Vault": True}
    response = authed_client.patch(
        "/api/v1/files/rename",
        json={"root": public_root, "path": "Vault", "new_name": "Open"},
        headers=csrf_header,
    )
    assert response.status_code == 400
    response = authed_client.post(
        "/api/v1/files/transfers",
        json={
            "mode": "move",
            "sources": [{"root": public_root, "path": "Vault"}],
            "dest_root": public_root,
            "dest_path": "Docs",
        },
        headers=csrf_header,
    )
    assert response.status_code == 400
    assert (root / "Vault").is_dir()


def test_public_page_has_every_element_its_script_uses(app: FastAPI) -> None:
    import re

    from app.web.routes import STATIC_DIR

    with TestClient(app) as client:
        html = client.get("/public").text
    script = (STATIC_DIR / "js" / "public_share.js").read_text()
    ids = set(re.findall(r'getElementById\("([a-z0-9-]+)"\)', script))
    assert {"ps-unlock", "ps-new", "ps-dialog"} <= ids
    missing = sorted(i for i in ids if f'id="{i}"' not in html)
    assert missing == []
