"""Sync jobs that sync into a folder on a USB drive (Phase 20)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.core.secrets import CredentialCipher
from app.models import RemoteConnection, SyncJob, SyncRun, User
from app.models.remote import (
    DIRECTION_BIDIRECTIONAL,
    DIRECTION_PULL,
    DIRECTION_PUSH,
    RUN_FAILED,
    RUN_RUNNING,
    RUN_SUCCEEDED,
)
from app.services import remote_sync, removable
from app.services.config_transfer import export as config_export
from app.services.removable import DRIVE_ID_FILE, RemovableDrive
from tests.conftest import ADMIN_PASSWORD, login
from tests.remote_fakes import LocalDirProvider

JOBS = "/api/v1/sync-jobs"


@pytest.fixture
def usb(app: FastAPI, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Fake plugged-in drives: ``state["drives"]`` maps a mount folder to
    ``(label, writable)``; remove an entry to "unplug" it."""
    base = tmp_path / "usb-mounts"
    stick = base / "STICK"
    stick.mkdir(parents=True)
    object.__setattr__(app.state.settings, "removable_mount_dir", base)
    state: dict[str, Any] = {"base": base, "stick": stick, "drives": {stick: ("STICK", True)}}

    def fake_list(settings: object, **_: object) -> list[RemovableDrive]:
        return [
            RemovableDrive(
                root=str(root),
                label=label,
                device="/dev/sdz1",
                fstype="exfat",
                total_bytes=8 * 1024**3,
                free_bytes=4 * 1024**3,
                writable=writable,
            )
            for root, (label, writable) in state["drives"].items()
        ]

    monkeypatch.setattr(removable, "list_drives", fake_list)
    return state


@pytest.fixture
def connection_id(app: FastAPI) -> int:
    with app.state.db.session_factory() as session:
        conn = RemoteConnection(name="fake", provider="sftp")
        session.add(conn)
        session.commit()
        return conn.id


def _create(client: TestClient, headers: dict[str, str], connection_id: int, **body: Any) -> Any:
    payload = {
        "name": "to-usb",
        "connection_id": connection_id,
        "local_kind": "usb",
        "local_path": "",
        "remote_path": "",
        "direction": DIRECTION_PULL,
        **body,
    }
    return client.post(JOBS, json=payload, headers=headers)


def _run(app: FastAPI, job_id: int, remote: Path, provider: Any = None) -> SyncRun:
    settings = app.state.settings
    with app.state.db.session_factory() as session:
        run = SyncRun(job_id=job_id, status=RUN_RUNNING, trigger="manual")
        run.summary = {}
        session.add(run)
        session.commit()
        remote_sync.process_run(
            session,
            settings,
            run,
            cipher=CredentialCipher.from_settings(settings),
            provider=provider or LocalDirProvider(remote),
        )
        session.expunge(run)
        return run


# ---------------------------------------------------------------------------
# Creating jobs
# ---------------------------------------------------------------------------


def test_usb_job_binds_to_the_drive_marker(
    app: FastAPI,
    authed_client: TestClient,
    csrf_header: dict[str, str],
    usb: dict[str, Any],
    connection_id: int,
) -> None:
    (usb["stick"] / "Backups").mkdir()
    response = _create(
        authed_client,
        csrf_header,
        connection_id,
        drive_root=str(usb["stick"]),
        local_path="Backups/",
    )
    assert response.status_code == 201, response.text
    job = response.json()
    assert (job["local_kind"], job["local_root"], job["local_path"]) == ("usb", "", "Backups")
    assert job["local_drive_label"] == "STICK"
    assert job["local_available"] is True
    assert job["local_description"] == "USB: STICK / Backups"
    assert job["local_drive_root"] == str(usb["stick"])
    marker = (usb["stick"] / DRIVE_ID_FILE).read_text().strip()
    with app.state.db.session_factory() as session:
        row = session.get(SyncJob, job["id"])
        assert row is not None and row.local_drive_id == marker

    # A second job on the same drive reuses the marker.
    second = _create(
        authed_client, csrf_header, connection_id, name="two", drive_root=str(usb["stick"])
    )
    assert second.status_code == 201, second.text
    assert (usb["stick"] / DRIVE_ID_FILE).read_text().strip() == marker


def test_usb_job_validation(
    authed_client: TestClient,
    csrf_header: dict[str, str],
    usb: dict[str, Any],
    connection_id: int,
) -> None:
    gone = _create(authed_client, csrf_header, connection_id, drive_root=str(usb["base"] / "OTHER"))
    assert gone.status_code == 404
    escape = _create(
        authed_client, csrf_header, connection_id, drive_root=str(usb["stick"]), local_path="../x"
    )
    assert escape.status_code == 400
    missing = _create(
        authed_client, csrf_header, connection_id, drive_root=str(usb["stick"]), local_path="nope"
    )
    assert missing.status_code == 400
    no_root = authed_client.post(
        JOBS,
        json={"name": "n", "connection_id": connection_id, "direction": "push"},
        headers=csrf_header,
    )
    assert no_root.status_code == 400


def test_read_only_drive_allows_push_only(
    authed_client: TestClient,
    csrf_header: dict[str, str],
    usb: dict[str, Any],
    connection_id: int,
) -> None:
    (usb["stick"] / DRIVE_ID_FILE).write_text("ab" * 16 + "\n")  # marked earlier
    usb["drives"][usb["stick"]] = ("STICK", False)
    for direction in (DIRECTION_PULL, DIRECTION_BIDIRECTIONAL):
        refused = _create(
            authed_client,
            csrf_header,
            connection_id,
            name=direction,
            drive_root=str(usb["stick"]),
            direction=direction,
            confirm=True,
        )
        assert refused.status_code == 400, refused.text
        assert "read-only" in refused.json()["error"]["message"]
    push = _create(
        authed_client,
        csrf_header,
        connection_id,
        drive_root=str(usb["stick"]),
        direction=DIRECTION_PUSH,
    )
    assert push.status_code == 201, push.text
    # Turning it into a pull later is refused too.
    changed = authed_client.patch(
        f"{JOBS}/{push.json()['id']}",
        json={"direction": DIRECTION_PULL, "confirm": True},
        headers=csrf_header,
    )
    assert changed.status_code == 400


def test_unmarked_read_only_drive_cannot_be_chosen(
    authed_client: TestClient,
    csrf_header: dict[str, str],
    usb: dict[str, Any],
    connection_id: int,
) -> None:
    usb["drives"][usb["stick"]] = ("STICK", False)
    response = _create(
        authed_client,
        csrf_header,
        connection_id,
        drive_root=str(usb["stick"]),
        direction=DIRECTION_PUSH,
    )
    assert response.status_code == 400
    assert not (usb["stick"] / DRIVE_ID_FILE).exists()


def test_usb_jobs_need_removable_write(
    app: FastAPI,
    admin_user: User,
    authed_client: TestClient,
    csrf_header: dict[str, str],
    usb: dict[str, Any],
    connection_id: int,
) -> None:
    from app.services.roles_service import create_role
    from app.services.users_service import create_user

    with app.state.db.session_factory() as session:
        create_role(
            session,
            name="syncer",
            description=None,
            permissions=["remotes:read", "remotes:write", "files:read"],
            actor=admin_user,
        )
        create_user(
            session,
            username="syncer",
            password=ADMIN_PASSWORD,
            display_name=None,
            email=None,
            role_names=["syncer"],
            groups=[],
            settings=app.state.settings,
            actor=admin_user,
        )
    client = TestClient(app)
    login(client, "syncer", ADMIN_PASSWORD)
    headers = {"X-CSRF-Token": client.cookies.get("nas_csrf", "") or ""}
    refused = _create(client, headers, connection_id, drive_root=str(usb["stick"]))
    assert refused.status_code == 403
    assert not (usb["stick"] / DRIVE_ID_FILE).exists()

    # Nor may they edit an admin's USB job.
    created = _create(authed_client, csrf_header, connection_id, drive_root=str(usb["stick"]))
    assert created.status_code == 201
    edit = client.patch(
        f"{JOBS}/{created.json()['id']}", json={"schedule_minutes": 60}, headers=headers
    )
    assert edit.status_code == 403
    # Reading is fine.
    assert client.get(JOBS).status_code == 200


def test_switching_between_nas_and_usb(
    app: FastAPI,
    authed_client: TestClient,
    csrf_header: dict[str, str],
    usb: dict[str, Any],
    connection_id: int,
) -> None:
    root: Path = app.state.settings.resolved_file_roots[0]
    (root / "photos").mkdir(parents=True)
    created = authed_client.post(
        JOBS,
        json={
            "name": "nas",
            "connection_id": connection_id,
            "local_root": str(root),
            "local_path": "photos",
            "direction": DIRECTION_PULL,
        },
        headers=csrf_header,
    )
    assert created.status_code == 201, created.text
    job = created.json()
    assert (job["local_kind"], job["local_drive_label"]) == ("nas", None)
    assert job["local_description"] == f"{root.resolve()}/photos"

    moved = authed_client.patch(
        f"{JOBS}/{job['id']}",
        json={"local_kind": "usb", "drive_root": str(usb["stick"]), "confirm": True},
        headers=csrf_header,
    )
    assert moved.status_code == 200, moved.text
    assert (moved.json()["local_kind"], moved.json()["local_path"]) == ("usb", "")

    # Unplugged: the job lists as not connected and can still be edited, as
    # long as the location is left alone.
    usb["drives"].clear()
    listed = authed_client.get(f"{JOBS}/{job['id']}").json()
    assert listed["local_available"] is False
    assert listed["local_description"] == "USB: STICK (not connected)"
    assert listed["local_drive_root"] is None
    edit = authed_client.patch(
        f"{JOBS}/{job['id']}", json={"schedule_minutes": 30}, headers=csrf_header
    )
    assert edit.status_code == 200, edit.text
    path_change = authed_client.patch(
        f"{JOBS}/{job['id']}", json={"local_path": "x"}, headers=csrf_header
    )
    assert path_change.status_code == 404

    back = authed_client.patch(
        f"{JOBS}/{job['id']}",
        json={"local_kind": "nas", "local_root": str(root), "local_path": "photos"},
        headers=csrf_header,
    )
    assert back.status_code == 200, back.text
    assert back.json()["local_kind"] == "nas"
    with app.state.db.session_factory() as session:
        row = session.get(SyncJob, job["id"])
        assert row is not None and row.local_drive_id is None


# ---------------------------------------------------------------------------
# Running jobs
# ---------------------------------------------------------------------------


def _usb_job(
    authed_client: TestClient,
    csrf_header: dict[str, str],
    connection_id: int,
    usb: dict[str, Any],
    **body: Any,
) -> int:
    (usb["stick"] / "Backups").mkdir(exist_ok=True)
    response = _create(
        authed_client,
        csrf_header,
        connection_id,
        drive_root=str(usb["stick"]),
        local_path="Backups",
        **body,
    )
    assert response.status_code == 201, response.text
    job_id: int = response.json()["id"]
    return job_id


def test_run_syncs_into_the_drive_folder_wherever_it_is_mounted(
    app: FastAPI,
    authed_client: TestClient,
    csrf_header: dict[str, str],
    usb: dict[str, Any],
    connection_id: int,
    tmp_path: Path,
) -> None:
    remote = tmp_path / "remote"
    (remote / "docs").mkdir(parents=True)
    (remote / "docs" / "a.txt").write_text("alpha")
    job_id = _usb_job(authed_client, csrf_header, connection_id, usb)
    run = _run(app, job_id, remote)
    assert (run.status, run.downloaded) == (RUN_SUCCEEDED, 1), run.error
    assert (usb["stick"] / "Backups" / "docs" / "a.txt").read_text() == "alpha"

    # The same drive comes back under another folder (relabelled): it is
    # still found by its marker.
    moved = usb["base"] / "RENAMED"
    usb["stick"].rename(moved)
    usb["drives"] = {moved: ("RENAMED", True)}
    (remote / "b.txt").write_text("bravo")
    again = _run(app, job_id, remote)
    assert again.status == RUN_SUCCEEDED, again.error
    assert (moved / "Backups" / "b.txt").read_text() == "bravo"


def test_unplugged_drive_fails_the_run_and_writes_nothing(
    app: FastAPI,
    authed_client: TestClient,
    csrf_header: dict[str, str],
    usb: dict[str, Any],
    connection_id: int,
    tmp_path: Path,
) -> None:
    remote = tmp_path / "remote"
    remote.mkdir()
    (remote / "a.txt").write_text("alpha")
    job_id = _usb_job(authed_client, csrf_header, connection_id, usb)
    usb["drives"].clear()  # the folder stays behind, as on a real system disk
    run = _run(app, job_id, remote)
    assert run.status == RUN_FAILED
    assert run.error == "USB drive 'STICK' is not connected; plug it in and run again"
    assert not (usb["stick"] / "Backups" / "a.txt").exists()

    # Another drive with the same label but without the marker is not it.
    other = usb["base"] / "STICK_2"
    (other / "Backups").mkdir(parents=True)
    usb["drives"] = {other: ("STICK", True)}
    run = _run(app, job_id, remote)
    assert run.status == RUN_FAILED
    assert not (other / "Backups" / "a.txt").exists()


def test_drive_pulled_out_mid_run_stops_it(
    app: FastAPI,
    authed_client: TestClient,
    csrf_header: dict[str, str],
    usb: dict[str, Any],
    connection_id: int,
    tmp_path: Path,
) -> None:
    remote = tmp_path / "remote"
    remote.mkdir()
    for name in ("a.txt", "b.txt", "c.txt"):
        (remote / name).write_text(name)
    job_id = _usb_job(authed_client, csrf_header, connection_id, usb)

    class Unplugging(LocalDirProvider):
        def download(self, path: str, out: Any) -> None:
            super().download(path, out)
            usb["drives"].clear()

    run = _run(app, job_id, remote, provider=Unplugging(remote))
    assert run.status == RUN_FAILED
    assert run.error == "USB drive 'STICK' was disconnected during the sync"
    assert len(list((usb["stick"] / "Backups").iterdir())) == 1


def test_marker_files_are_never_synced(
    app: FastAPI,
    authed_client: TestClient,
    csrf_header: dict[str, str],
    usb: dict[str, Any],
    connection_id: int,
    tmp_path: Path,
) -> None:
    remote = tmp_path / "remote"
    remote.mkdir()
    (remote / DRIVE_ID_FILE).write_text("f" * 32)
    (remote / "keep.txt").write_text("keep")
    # The whole drive, two-way: the drive's own marker sits in the synced folder.
    response = _create(
        authed_client,
        csrf_header,
        connection_id,
        drive_root=str(usb["stick"]),
        direction=DIRECTION_BIDIRECTIONAL,
        confirm=True,
    )
    assert response.status_code == 201, response.text
    marker = (usb["stick"] / DRIVE_ID_FILE).read_text()
    run = _run(app, response.json()["id"], remote)
    assert run.status == RUN_SUCCEEDED, run.error
    assert (usb["stick"] / "keep.txt").read_text() == "keep"
    assert (usb["stick"] / DRIVE_ID_FILE).read_text() == marker
    assert (remote / DRIVE_ID_FILE).read_text() == "f" * 32


# ---------------------------------------------------------------------------
# Configuration export / import
# ---------------------------------------------------------------------------


def test_usb_job_survives_export_and_import_without_the_drive(
    app: FastAPI,
    authed_client: TestClient,
    csrf_header: dict[str, str],
    usb: dict[str, Any],
    connection_id: int,
) -> None:
    from app.services.config_transfer import importer

    job_id = _usb_job(authed_client, csrf_header, connection_id, usb)
    with app.state.db.session_factory() as session:
        sections = _export_sections(session, app)
    item = next(job for job in sections["sync_jobs"] if job["name"] == "to-usb")
    assert item["local_kind"] == "usb"
    assert item["local_drive_label"] == "STICK"
    original_id = item["local_drive_id"]

    usb["drives"].clear()
    with app.state.db.session_factory() as session:
        row = session.get(SyncJob, job_id)
        assert row is not None
        row.local_drive_id = "0" * 32
        row.local_path = "Elsewhere"
        session.commit()

    location = importer._sync_job_location(_ctx(app), item, "to-usb")
    assert location == {
        "local_kind": "usb",
        "local_root": "",
        "local_path": "Backups",
        "local_drive_id": original_id,
        "local_drive_label": "STICK",
    }
    bad = {**item, "local_drive_id": "../etc"}
    with pytest.raises(Exception, match="32 lowercase hex"):
        importer._sync_job_location(_ctx(app), bad, "to-usb")
    escape = {**item, "local_path": "../../etc"}
    with pytest.raises(Exception, match="stay inside the drive"):
        importer._sync_job_location(_ctx(app), escape, "to-usb")


class _FakePlan:
    def __init__(self) -> None:
        self.warnings: list[str] = []

    def warn(self, message: str) -> None:
        self.warnings.append(message)


class _FakeCtx:
    def __init__(self, app: FastAPI) -> None:
        self.settings = app.state.settings
        self.plan = _FakePlan()


def _ctx(app: FastAPI) -> Any:
    """Just what ``_sync_job_location`` reads of an import context."""
    return _FakeCtx(app)


def _export_sections(session: Any, app: FastAPI) -> dict[str, Any]:
    settings = app.state.settings
    sections, _secrets = config_export.collect(
        session, settings, CredentialCipher.from_settings(settings)
    )
    return sections


def test_jobs_listing_reports_each_destination(
    app: FastAPI,
    authed_client: TestClient,
    csrf_header: dict[str, str],
    usb: dict[str, Any],
    connection_id: int,
) -> None:
    _usb_job(authed_client, csrf_header, connection_id, usb)
    with app.state.db.session_factory() as session:
        jobs = list(session.execute(select(SyncJob)).scalars())
        assert [job.local_kind for job in jobs] == ["usb"]
    listed = authed_client.get(JOBS).json()
    assert [(job["local_kind"], job["local_available"]) for job in listed] == [("usb", True)]
