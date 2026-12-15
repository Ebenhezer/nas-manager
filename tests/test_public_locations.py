"""Where the public drop folder and public share live (Phase 18): internal,
a USB drive (recognised by a marker file) or a NAS folder."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select, update

from app.models import AuditEvent, PublicUploadFile, User
from app.services import public_locations, removable, settings_service
from app.services.removable import RemovableDrive

from .conftest import ADMIN_PASSWORD

LOC_API = "/api/v1/settings/public-locations"
UPLOAD_API = "/api/v1/public/uploads"
SHARE_API = "/api/v1/public/share"


@pytest.fixture
def usb(app: FastAPI, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """A folder standing in for a plugged-in USB drive. ``state["root"]`` may
    be changed to simulate the same drive mounted under another folder."""
    base = tmp_path / "usb-mounts"
    stick = base / "STICK"
    stick.mkdir(parents=True)
    object.__setattr__(app.state.settings, "removable_mount_dir", base)
    state: dict[str, Any] = {"root": stick, "plugged": True, "label": "STICK"}

    def fake_list(settings: object, **_: object) -> list[RemovableDrive]:
        if not state["plugged"]:
            return []
        return [
            RemovableDrive(
                root=str(state["root"]),
                label=state["label"],
                device="/dev/sdz1",
                fstype="exfat",
                total_bytes=8 * 1024**3,
                free_bytes=4 * 1024**3,
                writable=True,
            )
        ]

    monkeypatch.setattr(removable, "list_drives", fake_list)
    return state


@pytest.fixture
def nas_root(app: FastAPI) -> Path:
    root: Path = app.state.settings.resolved_file_roots[0]
    root.mkdir(parents=True, exist_ok=True)
    return root.resolve()


def _put(client: TestClient, headers: dict[str, str], feature: str, **body: Any) -> Any:
    return client.put(f"{LOC_API}/{feature}", json=body, headers=headers)


def _anon_upload(client: TestClient, name: str, content: bytes) -> Any:
    headers = {}
    if "nas_csrf" in client.cookies:
        headers["X-CSRF-Token"] = client.cookies["nas_csrf"]
    return client.post(
        UPLOAD_API, files={"file": (name, content, "application/octet-stream")}, headers=headers
    )


def _rows(app: FastAPI) -> list[PublicUploadFile]:
    with app.state.db.session_factory() as session:
        return list(session.scalars(select(PublicUploadFile).order_by(PublicUploadFile.id)))


def _today() -> str:
    return datetime.now().astimezone().strftime("%Y-%m-%d")


# ---------------------------------------------------------------------------
# Choosing a location
# ---------------------------------------------------------------------------


def test_defaults_are_internal(authed_client: TestClient, app: FastAPI) -> None:
    body = authed_client.get(LOC_API).json()
    assert body["upload"]["kind"] == "internal" and body["upload"]["available"] is True
    assert body["upload"]["directory"] == str(app.state.settings.resolved_public_upload_dir)
    assert body["share"]["kind"] == "internal" and body["share"]["available"] is True
    assert body["choices"][0] == {
        "kind": "internal",
        "label": "Internal",
        "drive_root": None,
        "root": None,
        "free_bytes": None,
        "total_bytes": None,
    }


def test_usb_choice_writes_marker_and_survives_remount(
    authed_client: TestClient,
    csrf_header: dict[str, str],
    app: FastAPI,
    usb: dict[str, Any],
) -> None:
    choices = authed_client.get(LOC_API).json()["choices"]
    assert {"kind": "usb", "label": "USB: STICK"}.items() <= choices[1].items()

    response = _put(
        authed_client,
        csrf_header,
        "upload",
        kind="usb",
        drive_root=str(usb["root"]),
        folder="Public uploads",
    )
    assert response.status_code == 200, response.text
    status = response.json()["upload"]
    assert status["available"] is True
    assert status["description"] == "USB: STICK / Public uploads"
    marker = usb["root"] / "Public uploads" / ".nas-manager-public-upload"
    ident = marker.read_text().strip()
    assert len(ident) == 32

    # The same drive, mounted under another name with another label.
    moved = usb["root"].parent / "RENAMED"
    usb["root"].rename(moved)
    usb["root"], usb["label"] = moved, "RENAMED"
    status = authed_client.get(LOC_API).json()["upload"]
    assert status["available"] is True
    assert status["directory"] == str(moved / "Public uploads")

    # A different stick with the same folder but no (or another) marker: away.
    moved_marker = moved / "Public uploads" / ".nas-manager-public-upload"
    moved_marker.write_text("someone-else\n")
    assert authed_client.get(LOC_API).json()["upload"]["available"] is False
    moved_marker.unlink()
    assert authed_client.get(LOC_API).json()["upload"]["available"] is False


def test_choosing_the_same_drive_again_keeps_its_id(
    authed_client: TestClient, csrf_header: dict[str, str], usb: dict[str, Any]
) -> None:
    for _ in range(2):
        assert (
            _put(
                authed_client,
                csrf_header,
                "upload",
                kind="usb",
                drive_root=str(usb["root"]),
                folder="Drop",
            ).status_code
            == 200
        )
        ident = (usb["root"] / "Drop" / ".nas-manager-public-upload").read_text()
    assert (usb["root"] / "Drop" / ".nas-manager-public-upload").read_text() == ident


def test_nas_choice_and_validation(
    authed_client: TestClient,
    csrf_header: dict[str, str],
    app: FastAPI,
    nas_root: Path,
) -> None:
    ok = _put(
        authed_client, csrf_header, "share", kind="nas", root=str(nas_root), path="web/public"
    )
    assert ok.status_code == 200, ok.text
    assert ok.json()["share"]["directory"] == str(nas_root / "web" / "public")
    assert (nas_root / "web" / "public").is_dir()

    # No folder (the root itself), escapes, hidden names and unknown roots.
    for body, status in [
        ({"root": str(nas_root), "path": ""}, 400),
        ({"root": str(nas_root), "path": "../x"}, 400),
        ({"root": str(nas_root), "path": "a/.secret"}, 400),
        ({"root": "/etc", "path": "x"}, 400),
    ]:
        response = _put(authed_client, csrf_header, "share", kind="nas", **body)
        assert response.status_code == status, (body, response.text)
    assert _put(authed_client, csrf_header, "share", kind="floppy").status_code == 422


def test_upload_and_share_folders_must_not_overlap(
    authed_client: TestClient,
    csrf_header: dict[str, str],
    usb: dict[str, Any],
    nas_root: Path,
) -> None:
    drive = str(usb["root"])
    assert (
        _put(
            authed_client, csrf_header, "upload", kind="usb", drive_root=drive, folder="Drop"
        ).status_code
        == 200
    )
    # Same folder, a parent (whole drive) or a child: all refused for the share.
    for folder in ["Drop", "", "Drop/inner"]:
        refused = _put(
            authed_client, csrf_header, "share", kind="usb", drive_root=drive, folder=folder
        )
        assert refused.status_code == 409, folder
        assert "separate folders" in refused.json()["error"]["message"]
    # A sibling folder on the same drive is fine.
    assert (
        _put(
            authed_client, csrf_header, "share", kind="usb", drive_root=drive, folder="Share"
        ).status_code
        == 200
    )
    # And now the upload folder may not move into the share.
    assert (
        _put(
            authed_client, csrf_header, "upload", kind="usb", drive_root=drive, folder="Share/x"
        ).status_code
        == 409
    )


def test_changes_are_audited_and_need_settings_write(
    authed_client: TestClient,
    csrf_header: dict[str, str],
    app: FastAPI,
    admin_user: User,
    nas_root: Path,
) -> None:
    assert (
        _put(
            authed_client, csrf_header, "upload", kind="nas", root=str(nas_root), path="drop"
        ).status_code
        == 200
    )
    with app.state.db.session_factory() as session:
        event = session.scalars(
            select(AuditEvent).where(AuditEvent.event == "public_upload.location_changed")
        ).one()
    assert event.details == {
        "location": f"{nas_root}/drop",
        "previous": "Internal",
        "kind": "nas",
    }

    from app.services.users_service import create_user

    with app.state.db.session_factory() as session:
        create_user(
            session,
            username="op1",
            password=ADMIN_PASSWORD,
            display_name=None,
            email=None,
            role_names=["operator"],
            groups=[],
            settings=app.state.settings,
            actor=admin_user,
        )
    with TestClient(app) as op:
        op.post("/api/v1/auth/login", json={"username": "op1", "password": ADMIN_PASSWORD})
        assert op.get(LOC_API).status_code == 200  # settings:read
        denied = op.put(
            f"{LOC_API}/upload",
            json={"kind": "internal"},
            headers={"X-CSRF-Token": op.cookies["nas_csrf"]},
        )
        assert denied.status_code == 403


# ---------------------------------------------------------------------------
# Uploads on the chosen drive
# ---------------------------------------------------------------------------


def test_anonymous_upload_lands_on_usb_in_date_folder(
    authed_client: TestClient,
    csrf_header: dict[str, str],
    client: TestClient,
    app: FastAPI,
    usb: dict[str, Any],
) -> None:
    _put(
        authed_client,
        csrf_header,
        "upload",
        kind="usb",
        drive_root=str(usb["root"]),
        folder="Public uploads",
    )
    assert client.get(UPLOAD_API).json()["available"] is True
    for _ in range(2):
        response = _anon_upload(client, "report.pdf", b"pdf")
        assert response.status_code == 201, response.text
    day = usb["root"] / "Public uploads" / _today()
    assert sorted(p.name for p in day.iterdir()) == ["report (1).pdf", "report.pdf"]
    rows = _rows(app)
    assert [r.stored_path for r in rows] == [f"{_today()}/report.pdf", f"{_today()}/report (1).pdf"]
    assert all(r.location and '"kind": "usb"' in r.location for r in rows)
    # Nothing went to the internal folder.
    internal = Path(app.state.settings.resolved_public_upload_dir)
    assert not any(p.is_file() for p in internal.rglob("*"))

    files = authed_client.get(f"{UPLOAD_API}/files").json()["files"]
    assert {f["location"] for f in files} == {"USB: STICK / Public uploads"}
    assert all(f["available"] for f in files)


def test_unplugged_drive_refuses_uploads_with_503(
    authed_client: TestClient,
    csrf_header: dict[str, str],
    client: TestClient,
    app: FastAPI,
    usb: dict[str, Any],
) -> None:
    _put(
        authed_client, csrf_header, "upload", kind="usb", drive_root=str(usb["root"]), folder="Drop"
    )
    usb["plugged"] = False
    assert client.get(UPLOAD_API).json()["available"] is False
    refused = _anon_upload(client, "a.txt", b"a")
    assert refused.status_code == 503
    assert refused.json()["error"]["message"] == "Public uploads are temporarily unavailable"
    assert _rows(app) == []
    internal = Path(app.state.settings.resolved_public_upload_dir)
    assert not any(p.is_file() for p in internal.rglob("*"))
    status = authed_client.get(f"{UPLOAD_API}/status").json()
    assert status["available"] is False and status["dir"] == ""
    usb["plugged"] = True
    assert _anon_upload(client, "a.txt", b"a").status_code == 201


def test_low_free_space_refuses_with_507(
    authed_client: TestClient,
    csrf_header: dict[str, str],
    client: TestClient,
    app: FastAPI,
    usb: dict[str, Any],
) -> None:
    _put(
        authed_client, csrf_header, "upload", kind="usb", drive_root=str(usb["root"]), folder="Drop"
    )
    object.__setattr__(app.state.settings, "public_upload_min_free_bytes", 1 << 62)
    refused = _anon_upload(client, "a.txt", b"a")
    assert refused.status_code == 507
    assert refused.json()["error"]["code"] == "insufficient_storage"
    assert _rows(app) == []


def test_quota_still_applies_on_usb(
    authed_client: TestClient,
    csrf_header: dict[str, str],
    client: TestClient,
    app: FastAPI,
    usb: dict[str, Any],
) -> None:
    _put(
        authed_client, csrf_header, "upload", kind="usb", drive_root=str(usb["root"]), folder="Drop"
    )
    object.__setattr__(app.state.settings, "public_upload_default_quota_bytes", 4)
    assert _anon_upload(client, "a.txt", b"1234").status_code == 201
    assert _anon_upload(client, "b.txt", b"5").status_code == 413
    assert not (usb["root"] / "Drop" / _today() / "b.txt").exists()


def test_delete_needs_the_drive_and_cleanup_skips_it(
    authed_client: TestClient,
    csrf_header: dict[str, str],
    client: TestClient,
    app: FastAPI,
    usb: dict[str, Any],
) -> None:
    _put(
        authed_client, csrf_header, "upload", kind="usb", drive_root=str(usb["root"]), folder="Drop"
    )
    _anon_upload(client, "keep.txt", b"k")
    _anon_upload(client, "gone.txt", b"g")
    _keep, gone = _rows(app)
    usb["plugged"] = False
    listed = authed_client.get(f"{UPLOAD_API}/files").json()["files"]
    assert all(f["available"] is False for f in listed)
    away = authed_client.delete(f"{UPLOAD_API}/files/{gone.id}", headers=csrf_header)
    assert away.status_code == 409
    assert "not connected" in away.json()["error"]["message"]
    with app.state.db.session_factory() as session:
        session.execute(update(PublicUploadFile).values(created_at=datetime(2000, 1, 1)))
        session.commit()
    purge = authed_client.post(
        f"{UPLOAD_API}/cleanup", json={"older_than_days": 1}, headers=csrf_header
    )
    assert purge.status_code == 200 and purge.json()["removed_files"] == 0
    assert len(_rows(app)) == 2

    usb["plugged"] = True
    assert (
        authed_client.delete(f"{UPLOAD_API}/files/{gone.id}", headers=csrf_header).status_code
        == 204
    )
    assert not (usb["root"] / "Drop" / _today() / "gone.txt").exists()
    assert (usb["root"] / "Drop" / _today() / "keep.txt").exists()


def test_older_internal_files_stay_manageable_after_switching(
    authed_client: TestClient,
    csrf_header: dict[str, str],
    client: TestClient,
    app: FastAPI,
    usb: dict[str, Any],
) -> None:
    assert _anon_upload(client, "old.txt", b"o").status_code == 201
    (old,) = _rows(app)
    assert old.location is None and old.stored_path is None
    _put(
        authed_client, csrf_header, "upload", kind="usb", drive_root=str(usb["root"]), folder="Drop"
    )
    files = authed_client.get(f"{UPLOAD_API}/files").json()["files"]
    assert files[0]["location"] == "Internal" and files[0]["available"] is True
    assert (
        authed_client.delete(f"{UPLOAD_API}/files/{old.id}", headers=csrf_header).status_code == 204
    )


def test_resumable_public_upload_moves_onto_the_drive(
    authed_client: TestClient,
    csrf_header: dict[str, str],
    app: FastAPI,
    usb: dict[str, Any],
) -> None:
    _put(
        authed_client, csrf_header, "upload", kind="usb", drive_root=str(usb["root"]), folder="Drop"
    )
    created = authed_client.post(
        "/api/v1/uploads",
        json={"target": "public", "filename": "big.bin", "size": 3},
        headers=csrf_header,
    )
    assert created.status_code == 201, created.text
    upload_id = created.json()["id"]
    chunk = authed_client.patch(
        f"/api/v1/uploads/{upload_id}",
        content=b"abc",
        headers={
            **csrf_header,
            "Upload-Offset": "0",
            "Content-Type": "application/offset+octet-stream",
        },
    )
    assert chunk.status_code in (200, 204), chunk.text
    done = authed_client.post(f"/api/v1/uploads/{upload_id}/complete", json={}, headers=csrf_header)
    assert done.status_code == 200, done.text
    assert (usb["root"] / "Drop" / _today() / "big.bin").read_bytes() == b"abc"

    usb["plugged"] = False
    refused = authed_client.post(
        "/api/v1/uploads",
        json={"target": "public", "filename": "later.bin", "size": 1},
        headers=csrf_header,
    )
    assert refused.status_code == 503


# ---------------------------------------------------------------------------
# The public share on the chosen drive
# ---------------------------------------------------------------------------


def test_share_on_usb_serves_from_the_drive_and_hides_the_marker(
    authed_client: TestClient,
    csrf_header: dict[str, str],
    client: TestClient,
    app: FastAPI,
    usb: dict[str, Any],
) -> None:
    with app.state.db.session_factory() as session:
        settings_service.set_bool_setting(session, settings_service.PUBLIC_SHARE_ENABLED_KEY, True)
    # The whole drive.
    assert (
        _put(
            authed_client, csrf_header, "share", kind="usb", drive_root=str(usb["root"])
        ).status_code
        == 200
    )
    (usb["root"] / "song.mp3").write_bytes(b"la")

    listing = client.get(SHARE_API).json()
    assert [e["name"] for e in listing["entries"]] == ["song.mp3"]
    assert client.get(f"{SHARE_API}/file?path=song.mp3").content == b"la"
    assert (
        client.get(f"{SHARE_API}/file", params={"path": ".nas-manager-public-share"}).status_code
        == 404
    )

    locations = authed_client.get("/api/v1/files/locations").json()
    public = [loc for loc in locations if loc["kind"] == "public"]
    assert public[0]["root"] == str(usb["root"]) and public[0]["label"] == "Public (USB: STICK)"
    upload = authed_client.post(
        "/api/v1/files/upload",
        files={"file": ("new.txt", b"n", "text/plain")},
        data={"root": str(usb["root"]), "path": ""},
        headers=csrf_header,
    )
    assert upload.status_code == 200, upload.text

    usb["plugged"] = False
    assert client.get(SHARE_API).status_code == 404
    assert client.get(f"{SHARE_API}/file?path=song.mp3").status_code == 404
    kinds = [loc["kind"] for loc in authed_client.get("/api/v1/files/locations").json()]
    assert "public" not in kinds


def test_share_in_nas_folder(
    authed_client: TestClient,
    csrf_header: dict[str, str],
    client: TestClient,
    app: FastAPI,
    nas_root: Path,
) -> None:
    with app.state.db.session_factory() as session:
        settings_service.set_bool_setting(session, settings_service.PUBLIC_SHARE_ENABLED_KEY, True)
    (nas_root / "private.txt").write_bytes(b"secret")
    assert (
        _put(
            authed_client, csrf_header, "share", kind="nas", root=str(nas_root), path="public"
        ).status_code
        == 200
    )
    (nas_root / "public" / "flyer.pdf").write_bytes(b"pdf")
    assert [e["name"] for e in client.get(SHARE_API).json()["entries"]] == ["flyer.pdf"]
    assert client.get(SHARE_API, params={"path": "../"}).status_code == 400
    assert client.get(f"{SHARE_API}/file", params={"path": "../private.txt"}).status_code == 400


def test_marker_location_json_roundtrip() -> None:
    loc = public_locations.Location(kind="usb", id="ab", folder="X", label="L")
    assert public_locations.Location.from_json(loc.to_json()) == loc
    assert public_locations.Location.from_json("not json").kind == "internal"
    assert public_locations.Location.from_json('{"kind": "tape"}').kind == "internal"
