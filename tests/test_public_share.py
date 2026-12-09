"""Public share folder (Phase 17): anonymous read-only browsing and download,
File manager access under ``public_share:*``, caps, rate limits and headers."""

from __future__ import annotations

import io
import os
import zipfile
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy import select

from app.core.config import Settings
from app.main import create_app
from app.models import AuditEvent, User
from app.services import settings_service

from .conftest import ADMIN_PASSWORD

API = "/api/v1/public/share"


def _share(app: FastAPI) -> Path:
    return Path(app.state.settings.resolved_public_share_dir)


def _enable(app: FastAPI, enabled: bool = True) -> None:
    with app.state.db.session_factory() as session:
        settings_service.set_bool_setting(
            session, settings_service.PUBLIC_SHARE_ENABLED_KEY, enabled
        )


def _populate(app: FastAPI) -> Path:
    root = _share(app)
    (root / "docs" / "nested").mkdir(parents=True)
    (root / "docs" / "a.txt").write_bytes(b"alpha")
    (root / "docs" / "nested" / "b.txt").write_bytes(b"bravo")
    (root / "docs" / "empty").mkdir()
    (root / "top.bin").write_bytes(b"\x00" * 10)
    (root / ".hidden").write_bytes(b"secret")
    (root / "docs" / ".nas-upload-123.part").write_bytes(b"partial")
    return root


def _csrf(client: TestClient) -> dict[str, str]:
    return {"X-CSRF-Token": client.cookies["nas_csrf"]}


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


# ---------------------------------------------------------------------------
# Off by default
# ---------------------------------------------------------------------------


def test_disabled_by_default_everything_404(client: TestClient, app: FastAPI) -> None:
    _populate(app)
    assert client.get(API).status_code == 404
    assert client.get(f"{API}/file?path=top.bin").status_code == 404
    assert client.get(f"{API}/zip?path=docs").status_code == 404
    # The page itself renders (and tells the visitor nothing is shared).
    page = client.get("/public")
    assert page.status_code == 200
    assert "Public files" in page.text


def test_settings_toggle_is_persisted_and_audited(
    authed_client: TestClient, app: FastAPI, csrf_header: dict[str, str]
) -> None:
    assert authed_client.get("/api/v1/settings").json()["public_share_enabled"] is False
    response = authed_client.put(
        "/api/v1/settings", json={"public_share_enabled": True}, headers=csrf_header
    )
    assert response.status_code == 200
    assert response.json()["public_share_enabled"] is True
    assert authed_client.get(API).status_code == 200
    with app.state.db.session_factory() as session:
        events = session.scalars(
            select(AuditEvent).where(AuditEvent.event == "public_share.toggle_changed")
        ).all()
    assert len(events) == 1
    assert events[0].category == "public_share"


def test_config_default_applies_until_settings_override(settings: Settings) -> None:
    enabled = settings.model_copy(update={"public_share_enabled": True})
    enabled.ensure_directories()
    from app.db.migrations import upgrade_to_head

    upgrade_to_head(enabled)
    app = create_app(enabled)
    with TestClient(app) as client:
        assert client.get(API).status_code == 200
        _enable(app, False)
        assert client.get(API).status_code == 404


# ---------------------------------------------------------------------------
# Anonymous browsing and downloads
# ---------------------------------------------------------------------------


def test_listing_hides_hidden_temp_and_links_and_never_leaks_paths(
    client: TestClient, app: FastAPI
) -> None:
    root = _populate(app)
    outside = root.parent / "outside.txt"
    outside.write_bytes(b"private")
    os.symlink(outside, root / "link.txt")
    os.symlink(root / "docs", root / "dirlink")
    _enable(app)

    response = client.get(API)
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    body = response.json()
    assert body["path"] == ""
    assert [entry["name"] for entry in body["entries"]] == ["docs", "top.bin"]
    assert str(root) not in response.text
    assert set(body["entries"][0]) == {
        "name",
        "path",
        "is_dir",
        "size",
        "modified",
        "protected",
        "protected_id",
    }

    nested = client.get(f"{API}?path=docs").json()
    assert [entry["name"] for entry in nested["entries"]] == ["empty", "nested", "a.txt"]
    assert nested["entries"][2]["path"] == "docs/a.txt"
    assert nested["entries"][2]["size"] == 5


@pytest.mark.parametrize(
    ("path", "status"),
    [
        ("../", 400),
        ("docs/../../", 400),
        ("/etc/passwd", 404),  # leading "/" is stripped: share-relative, missing
        ("docs\x00", 400),
        (".hidden", 404),
        ("docs/.nas-upload-123.part", 404),
        ("link.txt", 404),
        ("dirlink/a.txt", 404),
        ("missing.txt", 404),
        ("docs", 404),  # a folder is not a file
    ],
)
def test_file_download_refuses_escapes_hidden_and_links(
    client: TestClient, app: FastAPI, path: str, status: int
) -> None:
    root = _populate(app)
    outside = root.parent / "outside.txt"
    outside.write_bytes(b"private")
    os.symlink(outside, root / "link.txt")
    os.symlink(root / "docs", root / "dirlink")
    _enable(app)
    response = client.get(f"{API}/file", params={"path": path})
    assert response.status_code == status, response.text
    assert b"private" not in response.content
    assert b"secret" not in response.content


def test_listing_refuses_hidden_and_linked_folders(client: TestClient, app: FastAPI) -> None:
    root = _populate(app)
    (root / ".private").mkdir()
    os.symlink(root.parent, root / "up")
    _enable(app)
    assert client.get(f"{API}?path=.private").status_code == 404
    assert client.get(f"{API}?path=up").status_code == 404
    assert client.get(f"{API}?path=top.bin").status_code == 404
    assert client.get(f"{API}?path=../").status_code == 400


def test_download_headers_block_inline_rendering(client: TestClient, app: FastAPI) -> None:
    root = _share(app)
    (root / "page.html").write_bytes(b"<script>alert(1)</script>")
    _enable(app)
    response = client.get(f"{API}/file?path=page.html")
    assert response.status_code == 200
    assert response.content == b"<script>alert(1)</script>"
    assert response.headers["content-type"] == "application/octet-stream"
    assert response.headers["content-disposition"].startswith("attachment;")
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["content-security-policy"] == "sandbox"


def test_range_requests_are_supported(client: TestClient, app: FastAPI) -> None:
    (_share(app) / "video.bin").write_bytes(bytes(range(100)))
    _enable(app)
    response = client.get(f"{API}/file?path=video.bin", headers={"Range": "bytes=10-19"})
    assert response.status_code == 206
    assert response.content == bytes(range(10, 20))


# ---------------------------------------------------------------------------
# Folder ZIPs
# ---------------------------------------------------------------------------


def test_zip_contains_visible_tree_only(client: TestClient, app: FastAPI) -> None:
    root = _populate(app)
    os.symlink(root.parent / "data", root / "docs" / "escape")
    _enable(app)
    response = client.get(f"{API}/zip?path=docs")
    assert response.status_code == 200
    assert response.headers["content-type"] == "application/zip"
    assert response.headers["content-disposition"] == 'attachment; filename="docs.zip"'
    assert response.headers["content-security-policy"] == "sandbox"
    with zipfile.ZipFile(io.BytesIO(response.content)) as zf:
        assert zf.testzip() is None
        names = sorted(zf.namelist())
        assert names == [
            "docs/a.txt",
            "docs/empty/",
            "docs/nested/",
            "docs/nested/b.txt",
        ]
        assert zf.read("docs/nested/b.txt") == b"bravo"


def test_zip_of_whole_share(client: TestClient, app: FastAPI) -> None:
    _populate(app)
    _enable(app)
    response = client.get(f"{API}/zip")
    assert response.status_code == 200
    with zipfile.ZipFile(io.BytesIO(response.content)) as zf:
        assert "public/top.bin" in zf.namelist()
        assert not any(".hidden" in name for name in zf.namelist())


def test_zip_caps_are_checked_before_streaming(settings: Settings) -> None:
    capped = settings.model_copy(
        update={"public_share_enabled": True, "public_share_zip_max_files": 1}
    )
    capped.ensure_directories()
    from app.db.migrations import upgrade_to_head

    upgrade_to_head(capped)
    app = create_app(capped)
    _populate(app)
    with TestClient(app) as client:
        too_many = client.get(f"{API}/zip?path=docs")
        assert too_many.status_code == 413
        assert too_many.json()["error"]["code"] == "payload_too_large"
        # One file in the folder is fine.
        assert client.get(f"{API}/zip?path=docs/nested").status_code == 200

    by_bytes = settings.model_copy(
        update={"public_share_enabled": True, "public_share_zip_max_bytes": 1024}
    )
    app = create_app(by_bytes)
    (_share(app) / "big").mkdir(exist_ok=True)
    (_share(app) / "big" / "blob").write_bytes(b"x" * 2048)
    with TestClient(app) as client:
        assert client.get(f"{API}/zip?path=big").status_code == 413


def test_zip_download_is_audited_once_per_window(client: TestClient, app: FastAPI) -> None:
    _populate(app)
    _enable(app)
    for _ in range(3):
        assert client.get(f"{API}/zip?path=docs").status_code == 200
    with app.state.db.session_factory() as session:
        events = session.scalars(
            select(AuditEvent).where(AuditEvent.event == "public_share.zip_downloaded")
        ).all()
    assert len(events) == 1
    assert events[0].details["files"] == 2


# ---------------------------------------------------------------------------
# Rate limit
# ---------------------------------------------------------------------------


def test_listing_rate_limited_per_address(settings: Settings) -> None:
    limited = settings.model_copy(
        update={"public_share_enabled": True, "public_share_rate_max_requests": 2}
    )
    limited.ensure_directories()
    from app.db.migrations import upgrade_to_head

    upgrade_to_head(limited)
    app = create_app(limited)
    with TestClient(app) as client:
        assert client.get(API).status_code == 200
        assert client.get(API).status_code == 200
        blocked = client.get(API)
        assert blocked.status_code == 429
        assert int(blocked.headers["retry-after"]) >= 1
        # Single-file downloads (video seeking issues many) are not throttled.
        (_share(app) / "f.txt").write_bytes(b"f")
        assert client.get(f"{API}/file?path=f.txt").status_code == 200
        with app.state.db.session_factory() as session:
            events = session.scalars(
                select(AuditEvent).where(AuditEvent.event == "public_share.rate_limited")
            ).all()
        assert len(events) == 1


# ---------------------------------------------------------------------------
# File manager access (uploading into the share)
# ---------------------------------------------------------------------------


def test_admin_sees_public_location_and_uploads_nested_folders(
    authed_client: TestClient, app: FastAPI, csrf_header: dict[str, str]
) -> None:
    root = str(_share(app))
    locations = authed_client.get("/api/v1/files/locations").json()
    public = [loc for loc in locations if loc["kind"] == "public"]
    assert public == [
        {
            "root": root,
            "label": "Public",
            "kind": "public",
            "writable": True,
            "where": None,
            "fstype": None,
            "device": None,
            "total_bytes": None,
            "free_bytes": None,
        }
    ]

    # What the folder upload does: mkdir one level at a time, then upload.
    for parent, name in [("", "album"), ("album", "2026")]:
        response = authed_client.post(
            "/api/v1/files/mkdir",
            json={"root": root, "path": parent, "name": name},
            headers=csrf_header,
        )
        assert response.status_code == 200, response.text
    again = authed_client.post(
        "/api/v1/files/mkdir",
        json={"root": root, "path": "", "name": "album"},
        headers=csrf_header,
    )
    assert again.status_code == 409  # the UI treats this as "already there"
    upload = authed_client.post(
        "/api/v1/files/upload",
        files={"file": ("pic.jpg", b"jpeg", "image/jpeg")},
        data={"root": root, "path": "album/2026"},
        headers=csrf_header,
    )
    assert upload.status_code == 200, upload.text
    assert (_share(app) / "album" / "2026" / "pic.jpg").read_bytes() == b"jpeg"

    _enable(app)
    with TestClient(app) as anonymous:
        listing = anonymous.get(f"{API}?path=album/2026").json()
        assert [entry["name"] for entry in listing["entries"]] == ["pic.jpg"]


def test_public_root_is_not_a_regular_file_root(authed_client: TestClient, app: FastAPI) -> None:
    """The share is reachable only through the public_share:* gate, never as
    a configured NAS root (so it cannot become a Samba share or library)."""
    from app.services import files

    with pytest.raises(Exception):  # noqa: B017 - NotFoundError
        files.resolve_root(app.state.settings, str(_share(app)))
    roots = authed_client.get("/api/v1/files/roots").json()
    assert str(_share(app)) not in roots


def test_operator_can_read_but_not_write_public(app: FastAPI, admin_user: User) -> None:
    _make_user(app, admin_user, "op1", ["operator"])
    root = str(_share(app))
    (_share(app) / "seen.txt").write_bytes(b"seen")
    with TestClient(app) as client:
        assert (
            client.post(
                "/api/v1/auth/login", json={"username": "op1", "password": ADMIN_PASSWORD}
            ).status_code
            == 200
        )
        public = [
            loc for loc in client.get("/api/v1/files/locations").json() if loc["kind"] == "public"
        ]
        assert public and public[0]["writable"] is False
        listing = client.get("/api/v1/files/list", params={"root": root})
        assert listing.status_code == 200
        assert [entry["name"] for entry in listing.json()["entries"]] == ["seen.txt"]
        denied = client.post(
            "/api/v1/files/upload",
            files={"file": ("x.txt", b"x", "text/plain")},
            data={"root": root, "path": ""},
            headers=_csrf(client),
        )
        assert denied.status_code == 403
        assert denied.json()["error"]["details"]["permission"] == "public_share:write"


def test_files_write_alone_does_not_grant_public_write(app: FastAPI, admin_user: User) -> None:
    from app.services.roles_service import create_role

    with app.state.db.session_factory() as session:
        create_role(
            session,
            name="filer",
            description="",
            permissions=["files:read", "files:write"],
            actor=admin_user,
        )
    _make_user(app, admin_user, "filer1", ["filer"])
    root = str(_share(app))
    with TestClient(app) as client:
        assert (
            client.post(
                "/api/v1/auth/login", json={"username": "filer1", "password": ADMIN_PASSWORD}
            ).status_code
            == 200
        )
        kinds = {loc["kind"] for loc in client.get("/api/v1/files/locations").json()}
        assert "public" not in kinds
        assert client.get("/api/v1/files/list", params={"root": root}).status_code == 403
        assert (
            client.post(
                "/api/v1/files/mkdir",
                json={"root": root, "path": "", "name": "x"},
                headers=_csrf(client),
            ).status_code
            == 403
        )


def test_viewer_has_no_public_location_and_page_hides_nothing_private(
    app: FastAPI, admin_user: User
) -> None:
    _make_user(app, admin_user, "viewer1", ["viewer"])
    with TestClient(app) as client:
        assert (
            client.post(
                "/api/v1/auth/login", json={"username": "viewer1", "password": ADMIN_PASSWORD}
            ).status_code
            == 200
        )
        # Viewers reach only folders shared with them (Phase 23): no public share.
        assert client.get("/api/v1/files/locations").json() == []
        # The public page never renders the signed-in user's details.
        page = client.get("/public")
        assert page.status_code == 200
        assert "viewer1" not in page.text


def test_public_uploads_are_not_journaled_for_sync(
    authed_client: TestClient, app: FastAPI, csrf_header: dict[str, str]
) -> None:
    from app.models.file_change import FileChange

    authed_client.post(
        "/api/v1/files/upload",
        files={"file": ("j.txt", b"j", "text/plain")},
        data={"root": str(_share(app)), "path": ""},
        headers=csrf_header,
    )
    with app.state.db.session_factory() as session:
        assert session.scalars(select(FileChange)).all() == []


# ---------------------------------------------------------------------------
# Configuration safety
# ---------------------------------------------------------------------------


def test_share_dir_must_not_overlap_private_directories(tmp_path: Path) -> None:
    base = {
        "_env_file": None,
        "environment": "test",
        "data_dir": tmp_path / "data",
        "log_to_console": False,
        "log_to_file": False,
    }
    data = tmp_path / "data"
    for bad in [
        data / "uploads",  # the drop folder
        data / "uploads" / "x",
        data / "files",  # the default file root
        data / "secrets",
        data / "media" / "alice",
        data / "backups",
        tmp_path,  # would contain the data dir
    ]:
        with pytest.raises(ValidationError):
            Settings(**base, public_share_dir=bad)  # type: ignore[arg-type]
    ok = Settings(**base, public_share_dir=tmp_path / "srv" / "public")  # type: ignore[arg-type]
    assert ok.resolved_public_share_dir == (tmp_path / "srv" / "public").resolve()
    assert Settings(**base).resolved_public_share_dir == data / "public"  # type: ignore[arg-type]
