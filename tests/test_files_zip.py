"""Files page: several selected files and folders downloaded as one ZIP."""

from __future__ import annotations

import io
import zipfile
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.models import AuditEvent, User

from .media_helpers import create_user, user_client

API = "/api/v1/files"


@pytest.fixture
def root(app: FastAPI) -> Path:
    path: Path = app.state.settings.resolved_file_roots[0]
    path.mkdir(parents=True, exist_ok=True)
    (path / "Holiday" / "Day 2" / "deeper").mkdir(parents=True)
    (path / "Holiday" / "a.jpg").write_bytes(b"A" * 1000)
    (path / "Holiday" / "b.jpg").write_bytes(b"B" * 2000)
    (path / "Holiday" / "notes.txt").write_text("trip")
    (path / "Holiday" / "Day 2" / "night.png").write_bytes(b"N" * 300)
    (path / "Holiday" / "Day 2" / "deeper" / "x.txt").write_text("x")
    (path / "Holiday" / "Day 2" / ".nas-upload-123").write_bytes(b"partial")
    (path / "Holiday" / "Day 2" / "link.txt").symlink_to(path / "Holiday" / "notes.txt")
    (path / "Holiday" / "Day 2" / "outside").symlink_to("/etc")
    return path


def _form(client: TestClient, root: Path, paths: list[str], **extra: str) -> Any:
    data: dict[str, Any] = {"root": str(root), "paths": paths, **extra}
    return client.post(f"{API}/zip", data=data)


def _csrf(client: TestClient) -> str:
    return client.cookies.get("nas_csrf", "") or ""


def _zip(client: TestClient, root: Path, paths: list[str]) -> zipfile.ZipFile:
    response = _form(client, root, paths, _csrf=_csrf(client))
    assert response.status_code == 200, response.text
    assert response.headers["content-type"] == "application/zip"
    assert response.headers["cache-control"] == "private, no-store"
    return zipfile.ZipFile(io.BytesIO(response.content))


def test_selection_downloads_as_one_zip(
    app: FastAPI, authed_client: TestClient, root: Path
) -> None:
    paths = ["Holiday/a.jpg", "Holiday/b.jpg", "Holiday/Day 2"]
    check = authed_client.post(
        f"{API}/zip/check",
        json={"root": str(root), "paths": paths},
        headers={"X-CSRF-Token": _csrf(authed_client)},
    )
    assert check.status_code == 200, check.text
    assert check.json() == {"filename": "Holiday.zip", "items": 3, "files": 4, "bytes": 3301}

    response = _form(authed_client, root, paths, _csrf=_csrf(authed_client))
    assert response.headers["content-disposition"] == 'attachment; filename="Holiday.zip"'
    archive = zipfile.ZipFile(io.BytesIO(response.content))
    # Temp uploads and symlinks (to files or folders) are left out.
    assert sorted(archive.namelist()) == [
        "Day 2/",
        "Day 2/deeper/",
        "Day 2/deeper/x.txt",
        "Day 2/night.png",
        "a.jpg",
        "b.jpg",
    ]
    assert archive.read("b.jpg") == b"B" * 2000
    assert archive.read("Day 2/deeper/x.txt") == b"x"

    with app.state.db.session_factory() as session:
        event = session.scalars(
            select(AuditEvent).where(AuditEvent.event == "file.zip_downloaded")
        ).one()
    assert event.details["items"] == 3
    assert event.details["files"] == 4
    assert event.details["size"] == 3301
    assert event.details["paths"] == paths


def test_one_folder_is_named_after_it(authed_client: TestClient, root: Path) -> None:
    response = _form(authed_client, root, ["Holiday/Day 2"], _csrf=_csrf(authed_client))
    assert response.status_code == 200
    assert response.headers["content-disposition"] == "attachment; filename*=utf-8''Day%202.zip"


def test_same_names_from_different_folders_stay_apart(
    authed_client: TestClient, root: Path
) -> None:
    (root / "Other").mkdir()
    (root / "Other" / "a.jpg").write_bytes(b"other")
    archive = _zip(authed_client, root, ["Holiday/a.jpg", "Other/a.jpg"])
    assert sorted(archive.namelist()) == ["a (1).jpg", "a.jpg"]
    assert archive.read("a (1).jpg") == b"other"
    response = _form(
        authed_client, root, ["Holiday/a.jpg", "Other/a.jpg"], _csrf=_csrf(authed_client)
    )
    # Items from several folders are named after the location.
    assert response.headers["content-disposition"] == f'attachment; filename="{root.name}.zip"'


def test_bad_selections_are_refused(
    authed_client: TestClient, client: TestClient, root: Path
) -> None:
    token = _csrf(authed_client)
    assert _form(authed_client, root, ["../etc/passwd"], _csrf=token).status_code == 400
    assert _form(authed_client, root, [""], _csrf=token).status_code == 400
    assert _form(authed_client, root, ["missing.jpg"], _csrf=token).status_code == 404
    # A link chosen directly is followed only while it stays inside the
    # location, as for a single download.
    assert _form(authed_client, root, ["Holiday/Day 2/outside"], _csrf=token).status_code == 400
    linked = _form(authed_client, root, ["Holiday/Day 2/link.txt", "Holiday/a.jpg"], _csrf=token)
    archive = zipfile.ZipFile(io.BytesIO(linked.content))
    assert archive.read("notes.txt") == b"trip"
    # The form must carry the session's CSRF token.
    assert _form(authed_client, root, ["Holiday/a.jpg"]).status_code == 403
    assert _form(authed_client, root, ["Holiday/a.jpg"], _csrf="forged").status_code == 403
    assert _form(client, root, ["Holiday/a.jpg"]).status_code == 401


def test_limits_are_checked_before_sending(
    app: FastAPI, authed_client: TestClient, root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = app.state.settings
    token = _csrf(authed_client)
    monkeypatch.setattr(settings, "file_zip_max_bytes", 2500)
    too_big = _form(authed_client, root, ["Holiday/a.jpg", "Holiday/b.jpg"], _csrf=token)
    assert too_big.status_code == 413
    assert "too large" in too_big.json()["error"]["message"]
    check = authed_client.post(
        f"{API}/zip/check",
        json={"root": str(root), "paths": ["Holiday"]},
        headers={"X-CSRF-Token": token},
    )
    assert check.status_code == 413
    monkeypatch.setattr(settings, "file_zip_max_bytes", 10**9)
    monkeypatch.setattr(settings, "file_zip_max_files", 2)
    assert _form(authed_client, root, ["Holiday"], _csrf=token).status_code == 413


@pytest.fixture
def people(app: FastAPI, admin_user: User, root: Path) -> Iterator[dict[str, TestClient]]:
    """admin keeps Holiday/Secret private; bob may use Files, vic may not."""
    from app.services.roles_service import create_role

    with app.state.db.session_factory() as session:
        create_role(
            session,
            name="member",
            description=None,
            permissions=["files:read", "files:write"],
            actor=session.merge(admin_user),
        )
        session.commit()
    create_user(app, admin_user, "bob", roles=["member"])
    create_user(app, admin_user, "vic")  # viewer: no NAS access
    with (
        user_client(app, "admin") as admin,
        user_client(app, "bob") as bob,
        user_client(app, "vic") as vic,
    ):
        made = admin.post(
            f"{API}/mkdir",
            json={"root": str(root), "path": "Holiday", "name": "Secret", "visibility": "private"},
        )
        assert made.status_code == 200, made.text
        (root / "Holiday" / "Secret" / "diary.txt").write_text("private")
        yield {"admin": admin, "bob": bob, "vic": vic}


def test_private_folders_stay_private(people: dict[str, TestClient], root: Path) -> None:
    def names(client: TestClient, paths: list[str]) -> list[str]:
        token = client.headers["X-CSRF-Token"]
        response = _form(client, root, paths, _csrf=token)
        assert response.status_code == 200, response.text
        return sorted(zipfile.ZipFile(io.BytesIO(response.content)).namelist())

    assert "Holiday/Secret/diary.txt" in names(people["admin"], ["Holiday"])
    bob_names = names(people["bob"], ["Holiday"])
    assert "Holiday/a.jpg" in bob_names
    assert not any("Secret" in name for name in bob_names)

    bob = people["bob"]
    token = bob.headers["X-CSRF-Token"]
    assert _form(bob, root, ["Holiday/Secret"], _csrf=token).status_code == 404
    assert _form(bob, root, ["Holiday/Secret/diary.txt"], _csrf=token).status_code == 404
    vic = people["vic"]
    assert _form(vic, root, ["Holiday/a.jpg"], _csrf=vic.headers["X-CSRF-Token"]).status_code == 403
