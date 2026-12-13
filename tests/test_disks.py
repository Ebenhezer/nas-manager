"""Tests for disk discovery, storage and RAID management (Phase 5)."""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.core.config import Settings
from app.db.migrations import upgrade_to_head
from app.main import create_app
from app.models import User
from app.services import disks as disks_service
from app.services.helper_client import HelperUnavailableError

from .conftest import ADMIN_PASSWORD, login

LSBLK_JSON = json.dumps(
    {
        "blockdevices": [
            {
                "name": "sda",
                "path": "/dev/sda",
                "type": "disk",
                "size": 1000204886016,
                "rota": 1,
                "tran": "sata",
                "model": "Samsung SSD 870",
                "serial": "S3Z1NX0M000001",
                "wwn": "0x5002538d",
                "mountpoint": None,
                "fstype": None,
                "label": None,
                "partlabel": None,
                "uuid": None,
                "children": [
                    {
                        "name": "sda1",
                        "path": "/dev/sda1",
                        "type": "part",
                        "size": 500107862016,
                        "rota": 1,
                        "tran": None,
                        "model": None,
                        "serial": None,
                        "wwn": None,
                        "mountpoint": "/mnt/media",
                        "fstype": "ext4",
                        "label": None,
                        "partlabel": "primary",
                        "uuid": "aaaa-bbbb",
                        "children": [],
                    }
                ],
            },
            {"name": "loop0", "path": "/dev/loop0", "type": "loop", "size": 100000},
        ]
    }
)

DISK_DETAIL_JSON = json.dumps(
    {
        "blockdevices": [
            {
                "name": "sda1",
                "path": "/dev/sda1",
                "type": "part",
                "size": 500107862016,
                "rota": 1,
                "tran": None,
                "model": None,
                "serial": None,
                "wwn": None,
                "mountpoint": "/mnt/media",
                "fstype": "ext4",
                "label": None,
                "partlabel": "primary",
                "uuid": "aaaa-bbbb",
                "children": [],
            }
        ]
    }
)

FINDMNT_JSON = json.dumps(
    {
        "filesystems": [
            {"target": "/", "source": "/dev/sda2", "fstype": "ext4", "options": "rw,relatime"},
            {
                "target": "/mnt/media",
                "source": "/dev/sda1",
                "fstype": "ext4",
                "options": "rw,noatime",
                "used": 1000,
                "avail": 999000,
                "size": 1000000,
                "children": [],
            },
        ]
    }
)

MDSTAT_ACTIVE = """Personalities : [raid1] [raid6] [raid5] [raid4]
md0 : active raid1 sdb1[1] sdc1[0]
      41934848 blocks super 1.2 [2/2] [UU]

unused devices: <none>
"""

MDSTAT_DEGRADED = """Personalities : [raid1] [raid6] [raid5] [raid4]
md1 : active raid5 sdd1[0] sde1[1] sdf1[3](S)
      8388608 blocks super 1.2 [2/3] [U_U]
      [>....................]  resync =  12.5% (1048576/8388608)

md2 : inactive sdh1[0]

unused devices: <none>
"""

SMART_JSON = json.dumps(
    {
        "smartctl": {"version": [7, 3]},
        "device": {"name": "/dev/sda", "type": "sat"},
        "model_name": "WDC WD40EFRX",
        "serial_number": "WD-WCC4E6",
        "firmware_version": "82.00A82",
        "smart_status": {"passed": True},
        "temperature": {"current": 41},
        "user_capacity": {"bytes": 4000787030016},
        "ata_smart_attributes": {
            "table": [
                {
                    "id": 5,
                    "name": "Reallocated_Sector_Ct",
                    "value": 100,
                    "worst": 100,
                    "thresh": 36,
                    "raw": {"value": 0, "string": "0"},
                }
            ]
        },
        "messages": [{"string": "SMART overall-health self-assessment test result: PASSED"}],
    }
)
# --------------------------------------------------------------------------
# Parsing
# --------------------------------------------------------------------------


def test_parse_lsblk_returns_only_physical_disks() -> None:
    disks = disks_service.parse_lsblk(LSBLK_JSON)
    assert [disk.name for disk in disks] == ["sda"]
    disk = disks[0]
    assert disk.path == "/dev/sda"
    assert disk.size_bytes == 1000204886016
    assert disk.rotational is True
    assert disk.transport == "sata"
    assert disk.model == "Samsung SSD 870"
    assert disk.partitions[0].name == "sda1"
    assert disk.partitions[0].mountpoints == ["/mnt/media"]
    assert disk.mountpoints == ["/mnt/media"]


def test_parse_lsblk_detail_uses_root_node() -> None:
    detail = disks_service.parse_lsblk_detail(DISK_DETAIL_JSON)
    assert detail.name == "sda1"
    assert detail.mountpoints == ["/mnt/media"]


def test_parse_findmnt_returns_volumes() -> None:
    volumes = disks_service.parse_findmnt(FINDMNT_JSON)
    by_target = {volume.target: volume for volume in volumes}
    assert set(by_target) == {"/", "/mnt/media"}
    assert by_target["/mnt/media"].fs_type == "ext4"
    assert by_target["/mnt/media"].used_bytes == 1000
    assert by_target["/mnt/media"].avail_bytes == 999000


def test_parse_mdstat_active_array() -> None:
    arrays = disks_service.parse_mdstat(MDSTAT_ACTIVE)
    assert len(arrays) == 1
    array = arrays[0]
    assert array.name == "md0"
    assert array.level == "raid1"
    assert array.state == "active"
    assert array.size_bytes == 41934848 * 1024
    assert array.active_disks == 2
    assert array.total_disks == 2
    assert array.degraded is False
    assert {m.device for m in array.members} == {"sdb1", "sdc1"}
    assert all(member.state == "active sync" for member in array.members)


def test_parse_mdstat_degraded_array_with_spare() -> None:
    arrays = disks_service.parse_mdstat(MDSTAT_DEGRADED)
    md1 = next(a for a in arrays if a.name == "md1")
    assert md1.degraded is True
    assert md1.active_disks == 2
    assert md1.total_disks == 3
    assert md1.sync_action == "resync"
    by_device = {m.device: m.state for m in md1.members}
    assert by_device["sdf1"] == "spare"
    assert by_device["sde1"] == "failed"
    md2 = next(a for a in arrays if a.name == "md2")
    assert md2.level is None
    assert md2.state == "inactive"


def test_parse_smartctl_health_and_attributes() -> None:
    smart = disks_service.parse_smartctl(SMART_JSON, device="/dev/sda", returncode=0)
    assert smart.available is True
    assert smart.health == "passed"
    assert smart.model == "WDC WD40EFRX"
    assert smart.temperature == 41
    assert smart.capacity_bytes == 4000787030016
    assert smart.attributes[0].name == "Reallocated_Sector_Ct"
    assert smart.messages


def test_parse_smartctl_tolerates_missing_smart() -> None:
    smart = disks_service.parse_smartctl("", device="/dev/sda", returncode=2)
    assert smart.available is False
    assert "exited with status 2" in (smart.error or "")


# --------------------------------------------------------------------------
# Fixtures
# --------------------------------------------------------------------------


@pytest.fixture
def helper_settings(tmp_path: Path, settings: Settings) -> Settings:
    overridden = settings.model_copy(
        update={
            "helper_enabled": True,
            "helper_socket": tmp_path / "hk" / "helper.sock",
            "samba_config_path": tmp_path / "smb" / "smb.conf",
            "samba_backup_dir": tmp_path / "smb" / "backups",
        }
    )
    overridden.ensure_directories()
    upgrade_to_head(overridden)
    return overridden


@pytest.fixture
def disks_app(helper_settings: Settings) -> FastAPI:
    return create_app(helper_settings)


@pytest.fixture
def disks_admin(disks_app: FastAPI) -> User:
    from app.services.bootstrap_service import bootstrap_admin

    with disks_app.state.db.session_factory() as session:
        return bootstrap_admin(
            session,
            username="admin",
            password=ADMIN_PASSWORD,
            settings=disks_app.state.settings,
        )


@pytest.fixture
def disks_client(disks_app: FastAPI, disks_admin: User) -> Iterator[TestClient]:
    with TestClient(disks_app) as client:
        login(client, "admin", ADMIN_PASSWORD)
        yield client


@pytest.fixture
def csrf_header(disks_client: TestClient) -> dict[str, str]:
    return {"X-CSRF-Token": disks_client.cookies["nas_csrf"]}


calls: list[tuple[str, dict[str, object]]] = []

# What the helper reports about an old NAS disk plugged in over USB.
USB_DISK_FACTS: dict[str, object] = {
    "name": "sdb",
    "device": "/dev/sdb",
    "model": "WDC WD10EFRX",
    "serial": "WD-123456",
    "size_bytes": 1_000_204_886_016,
    "tran": "usb",
    "partition_table": "dos",
    "partitions": [
        {
            "name": f"sdb{n}",
            "device": f"/dev/sdb{n}",
            "fstype": "linux_raid_member",
            "label": f"AS1002T:{n}",
            "uuid": None,
            "size_bytes": 2_000_000_000,
            "mountpoints": [],
        }
        for n in (2, 3, 4)
    ],
    "managed_mounts": [],
    "blockers": [],
    "tools": {"exfat": True},
}


@pytest.fixture
def fake_helper(monkeypatch: pytest.MonkeyPatch) -> None:
    """Substitute the helper client with canned discovery/action responses."""
    calls.clear()

    def call_helper(
        settings: Settings,
        op: str,
        params: dict[str, object],
        *,
        timeout: float | None = None,
    ) -> dict[str, object]:
        if op == "ping":
            return {"pong": True}
        if op == "disk.list":
            return {"stdout": LSBLK_JSON}
        if op == "disk.detail":
            return {"stdout": DISK_DETAIL_JSON}
        if op == "disk.smart":
            return {"stdout": SMART_JSON, "returncode": 0}
        if op == "volume.list":
            return {"stdout": FINDMNT_JSON}
        if op == "raid.list":
            return {"mdstat": MDSTAT_ACTIVE, "detail_scan": ""}
        if op == "mount":
            return {
                "device": f"/dev/{params['name']}",
                "mountpoint": str(params["mountpoint"]),
                "fstype": str(params["fstype"]),
                "options": str(params["options"]),
            }
        if op == "unmount":
            return {"device": f"/dev/{params['name']}", "mountpoint": str(params["mountpoint"])}
        if op == "raid.scrub":
            return {"name": str(params["name"]), "sync_action": "check", "previous_action": "idle"}
        if op == "removable.status":
            return {"automount": True, "mount_dir": "/media/nas-manager", "poll_seconds": 3}
        if op in {"removable.devices", "removable.reconcile"}:
            device = {
                "name": "sda1",
                "device": "/dev/sda1",
                "label": "UDISK",
                "uuid": "1234-ABCD",
                "fstype": "exfat",
                "size_bytes": 62_914_560_000,
                "state": "failed",
                "reason": "this system has no exFAT driver: install exfatprogs",
                "mountpoint": None,
            }
            calls.append((op, dict(params)))
            return {"automount": True, "events": [], "devices": [device]}
        if op == "removable.disk":
            calls.append((op, dict(params)))
            return dict(USB_DISK_FACTS, name=str(params["name"]))
        if op == "removable.format":
            calls.append((op, {**params, "timeout": timeout}))
            return {
                "device": "/dev/sdb",
                "partition": "/dev/sdb1",
                "fstype": "exfat",
                "label": params["label"],
                "uuid": "1A2B-3C4D",
                "partition_table": "dos",
                "mountpoint": f"/media/nas-manager/{params['label']}",
                "stopped_arrays": [a["device"] for a in USB_DISK_FACTS.get("arrays") or []],
            }
        raise AssertionError(f"fake_helper got unexpected op {op!r}")

    monkeypatch.setattr(disks_service, "call_helper", call_helper)
    monkeypatch.setattr(disks_service, "helper_ping", lambda settings: {"pong": True})


def _mount_payload(**overrides: object) -> dict[str, object]:
    payload: dict[str, object] = {
        "mountpoint": "/mnt/data",
        "fstype": "ext4",
        "options": "defaults",
        "confirm": False,
        "intent": "",
    }
    payload.update(overrides)
    return payload


# --------------------------------------------------------------------------
# API: permissions and discovery
# --------------------------------------------------------------------------


def test_disks_api_anonymous_gets_401(disks_app: FastAPI) -> None:
    with TestClient(disks_app) as client:
        assert client.get("/api/v1/disks").status_code == 401


def test_disks_api_viewer_is_denied(disks_app: FastAPI, disks_admin: User) -> None:
    from app.services.users_service import create_user

    with disks_app.state.db.session_factory() as session:
        create_user(
            session,
            username="peon",
            password=ADMIN_PASSWORD,
            display_name=None,
            email=None,
            role_names=["viewer"],
            groups=[],
            settings=disks_app.state.settings,
            actor=disks_admin,
        )
    with TestClient(disks_app) as client:
        response = client.post(
            "/api/v1/auth/login", json={"username": "peon", "password": ADMIN_PASSWORD}
        )
        assert response.status_code == 200
        assert client.get("/api/v1/disks").status_code == 403
        assert client.get("/disks", follow_redirects=False).status_code == 401


def test_operator_can_read_but_not_write(
    disks_app: FastAPI, disks_admin: User, fake_helper: None
) -> None:
    from app.services.users_service import create_user

    with disks_app.state.db.session_factory() as session:
        create_user(
            session,
            username="op1",
            password=ADMIN_PASSWORD,
            display_name=None,
            email=None,
            role_names=["operator"],
            groups=[],
            settings=disks_app.state.settings,
            actor=disks_admin,
        )
    with TestClient(disks_app) as client:
        response = client.post(
            "/api/v1/auth/login", json={"username": "op1", "password": ADMIN_PASSWORD}
        )
        assert response.status_code == 200
        headers = {"X-CSRF-Token": client.cookies["nas_csrf"]}
        assert client.get("/api/v1/disks").status_code == 200
        assert client.get("/api/v1/storage/raid").status_code == 200
        assert (
            client.post(
                "/api/v1/disks/sda1/mount", json=_mount_payload(), headers=headers
            ).status_code
            == 403
        )


def test_list_disks_and_volumes_and_raid(
    disks_client: TestClient, csrf_header: dict[str, str], fake_helper: None
) -> None:
    disks = disks_client.get("/api/v1/disks")
    assert disks.status_code == 200
    assert [disk["name"] for disk in disks.json()] == ["sda"]

    page = disks_client.get("/disks")
    assert page.status_code == 200

    volumes = disks_client.get("/api/v1/storage/volumes")
    assert volumes.status_code == 200
    assert {v["target"] for v in volumes.json()} == {"/", "/mnt/media"}

    raid = disks_client.get("/api/v1/storage/raid")
    assert raid.status_code == 200
    arrays = raid.json()["arrays"]
    assert arrays[0]["name"] == "md0"
    assert arrays[0]["level"] == "raid1"

    smart = disks_client.get("/api/v1/disks/sda/smart")
    assert smart.status_code == 200
    assert smart.json()["health"] == "passed"


def test_disks_status_reports_helper_unavailable(
    disks_client: TestClient, fake_helper: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(_settings: Settings) -> dict[str, object]:
        raise HelperUnavailableError("socket gone")

    monkeypatch.setattr(disks_service, "helper_ping", boom)
    status = disks_client.get("/api/v1/disks/status")
    assert status.status_code == 200
    body = status.json()
    assert body["available"] is False
    assert "socket" in body["error"]


# --------------------------------------------------------------------------
# API: mount / unmount / scrub confirm-then-execute flows
# --------------------------------------------------------------------------


def test_mount_requires_explicit_confirmation(
    disks_client: TestClient, csrf_header: dict[str, str], fake_helper: None
) -> None:
    response = disks_client.post(
        "/api/v1/disks/sda1/mount",
        json=_mount_payload(confirm=False),
        headers=csrf_header,
    )
    assert response.status_code == 400
    assert "confirmation" in response.json()["error"]["message"]


def test_mount_requires_matching_intent(
    disks_client: TestClient, csrf_header: dict[str, str], fake_helper: None
) -> None:
    response = disks_client.post(
        "/api/v1/disks/sda1/mount",
        json=_mount_payload(confirm=True, intent="not-the-preview-intent"),
        headers=csrf_header,
    )
    assert response.status_code == 400
    assert "intent" in response.json()["error"]["message"]


def test_mount_preview_then_confirm_succeeds_and_is_audited(
    disks_client: TestClient,
    csrf_header: dict[str, str],
    fake_helper: None,
) -> None:
    preview = disks_client.post(
        "/api/v1/disks/sda1/mount/preview",
        json={"mountpoint": "/mnt/data", "fstype": "ext4", "options": "defaults"},
        headers=csrf_header,
    )
    assert preview.status_code == 200
    body = preview.json()
    assert body["action"] == "mount"
    assert body["device"] == "/dev/sda1"
    assert body["intent"]

    mounted = disks_client.post(
        "/api/v1/disks/sda1/mount",
        json=_mount_payload(confirm=True, intent=body["intent"]),
        headers=csrf_header,
    )
    assert mounted.status_code == 200
    assert mounted.json()["message"].startswith("Mounted /dev/sda1")

    events = disks_client.get("/api/v1/audit/events?category=disk").json()["events"]
    assert "disk.mounted" in [e["event"] for e in events]


def test_unmount_preview_then_confirm_succeeds_and_is_audited(
    disks_client: TestClient,
    csrf_header: dict[str, str],
    fake_helper: None,
) -> None:
    preview = disks_client.post(
        "/api/v1/disks/sda1/unmount/preview",
        json={"mountpoint": None},
        headers=csrf_header,
    )
    assert preview.status_code == 200
    body = preview.json()
    assert body["mountpoint"] == "/mnt/media"  # resolved from the discovered mount point
    assert body["intent"]

    unmounted = disks_client.post(
        "/api/v1/disks/sda1/unmount",
        json={"mountpoint": "/mnt/media", "confirm": True, "intent": body["intent"]},
        headers=csrf_header,
    )
    assert unmounted.status_code == 200

    events = disks_client.get("/api/v1/audit/events?category=disk").json()["events"]
    assert "disk.unmounted" in [e["event"] for e in events]


def test_scrub_preview_requires_known_array(
    disks_client: TestClient, csrf_header: dict[str, str], fake_helper: None
) -> None:
    response = disks_client.post(
        "/api/v1/storage/raid/md9/scrub/preview", json={}, headers=csrf_header
    )
    assert response.status_code == 400


def test_scrub_confirm_succeeds_and_is_audited(
    disks_client: TestClient, csrf_header: dict[str, str], fake_helper: None
) -> None:
    preview = disks_client.post(
        "/api/v1/storage/raid/md0/scrub/preview", json={}, headers=csrf_header
    )
    assert preview.status_code == 200
    intent = preview.json()["intent"]

    scrubbed = disks_client.post(
        "/api/v1/storage/raid/md0/scrub",
        json={"confirm": True, "intent": intent},
        headers=csrf_header,
    )
    assert scrubbed.status_code == 200
    assert scrubbed.json()["details"]["sync_action"] == "check"

    events = disks_client.get("/api/v1/audit/events?category=raid").json()["events"]
    assert "raid.scrub_started" in [e["event"] for e in events]


def test_mount_with_unavailable_helper_returns_503_and_audits_failure(
    disks_client: TestClient,
    csrf_header: dict[str, str],
    fake_helper: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.helper.protocol import intent_digest

    def boom(settings: Settings, op: str, params: dict[str, object]) -> dict[str, object]:
        if op == "mount":
            raise HelperUnavailableError("helper is not reachable")
        raise AssertionError(f"unexpected op {op!r}")

    monkeypatch.setattr(disks_service, "call_helper", boom)
    params = {"name": "sda1", "mountpoint": "/mnt/data", "fstype": "ext4", "options": "defaults"}
    intent = intent_digest("mount", params)
    response = disks_client.post(
        "/api/v1/disks/sda1/mount",
        json=_mount_payload(confirm=True, intent=intent),
        headers=csrf_header,
    )
    assert response.status_code == 503
    events = disks_client.get("/api/v1/audit/events?category=disk").json()["events"]
    failures = [e for e in events if e["event"] == "disk.action_failed"]
    assert len(failures) == 1
    assert failures[0]["outcome"] == "failure"


# --------------------------------------------------------------------------
# Samba apply delegates to the helper when enabled
# --------------------------------------------------------------------------


def test_samba_apply_via_helper_writes_and_reloads(
    disks_client: TestClient,
    csrf_header: dict[str, str],
    disks_app: FastAPI,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import subprocess

    from app.services import samba as samba_service

    share_dir = tmp_path / "shares" / "media"
    share_dir.mkdir(parents=True)

    creation = disks_client.post(
        "/api/v1/samba/shares",
        json={
            "name": "media",
            "path": str(share_dir),
            "comment": "",
            "read_only": False,
            "browseable": True,
            "guest_ok": False,
            "valid_users": "",
            "write_list": "",
            "enabled": True,
        },
        headers=csrf_header,
    )
    assert creation.status_code == 201

    def fake_run(argv: list[str], **_: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)
    helper_calls: list[tuple[str, dict[str, object]]] = []

    def fake_apply(settings: Settings, op: str, params: dict[str, object]) -> dict[str, object]:
        assert op == "samba.apply"
        helper_calls.append((op, params))
        # Mimic the real helper: validate, back up, atomically write, reload.
        config_path = Path(str(params["config_path"]))
        config_path.parent.mkdir(parents=True, exist_ok=True)
        config_path.write_text(str(params["content"]), encoding="utf-8")
        return {
            "config_path": str(params["config_path"]),
            "backup_path": None,
            "validated": True,
            "reload_performed": True,
            "reload_message": None,
        }

    monkeypatch.setattr(samba_service, "call_helper", fake_apply)
    monkeypatch.setattr(samba_service, "helper_ping", lambda settings: {"pong": True})
    result = disks_client.post("/api/v1/samba/apply", headers=csrf_header)
    assert result.status_code == 200
    assert result.json()["reload_required"] is False
    assert result.json()["helper_available"] is True
    assert helper_calls
    assert "MANAGED BEGIN" in str(helper_calls[0][1]["content"])

    status = disks_client.get("/api/v1/samba/status").json()
    assert status["reload_required"] is False


# --------------------------------------------------------------------------
# USB drives (Phase 16)
# --------------------------------------------------------------------------


def test_removable_devices_and_retry(
    disks_app: FastAPI, disks_client: TestClient, csrf_header: dict[str, str], fake_helper: None
) -> None:
    status = disks_client.get("/api/v1/disks/status").json()
    assert status["removable_automount"] is True
    assert status["removable_mount_dir"] == "/media/nas-manager"
    listing = disks_client.get("/api/v1/disks/removable")
    assert listing.status_code == 200, listing.text
    device = listing.json()["devices"][0]
    assert device["fstype"] == "exfat" and device["state"] == "failed"
    assert "exFAT driver" in device["reason"]
    assert disks_client.post("/api/v1/disks/removable/rescan").status_code == 403  # no CSRF
    retried = disks_client.post("/api/v1/disks/removable/rescan", headers=csrf_header)
    assert retried.status_code == 200, retried.text
    assert ("removable.reconcile", {"retry": True}) in calls
    from sqlalchemy import select

    from app.models import AuditEvent

    with disks_app.state.db.session_factory() as session:
        events = session.execute(
            select(AuditEvent.event).where(AuditEvent.event == "disk.removable_rescan")
        ).all()
    assert len(events) == 1


def _format(client: TestClient, headers: dict[str, str], **body: object) -> Any:
    payload: dict[str, object] = {"label": "Backup", "fstype": "exfat"}
    payload.update(body)
    return client.post("/api/v1/disks/removable/sdb/format", json=payload, headers=headers)


def test_format_preview_then_confirm_erases_and_is_audited(
    disks_app: FastAPI, disks_client: TestClient, csrf_header: dict[str, str], fake_helper: None
) -> None:
    preview = disks_client.post(
        "/api/v1/disks/removable/sdb/format/preview",
        json={"label": "Backup"},
        headers=csrf_header,
    )
    assert preview.status_code == 200, preview.text
    body = preview.json()
    assert body["blockers"] == [] and body["intent"]
    assert body["label"] == "Backup" and body["fstype"] == "exfat"
    assert any("RAID" in warning for warning in body["warnings"])
    assert any("erased" in warning for warning in body["warnings"])

    # The typed name and the explicit confirmation are both required.
    assert _format(disks_client, csrf_header, intent=body["intent"]).status_code == 400
    wrong = _format(
        disks_client, csrf_header, confirm=True, confirm_name="sda", intent=body["intent"]
    )
    assert wrong.status_code == 400 and "sdb" in wrong.json()["error"]["message"]
    # A different label than previewed: the intent no longer matches.
    stale = _format(
        disks_client,
        csrf_header,
        label="Other",
        confirm=True,
        confirm_name="sdb",
        intent=body["intent"],
    )
    assert stale.status_code == 400
    assert not [call for call in calls if call[0] == "removable.format"]

    done = _format(
        disks_client, csrf_header, confirm=True, confirm_name="sdb", intent=body["intent"]
    )
    assert done.status_code == 200, done.text
    assert "/media/nas-manager/Backup" in done.json()["message"]
    sent = next(params for op, params in calls if op == "removable.format")
    assert sent["serial"] == "WD-123456" and sent["size_bytes"] == 1_000_204_886_016
    assert sent["timeout"] == disks_service.FORMAT_TIMEOUT_SECONDS
    assert sent["intent"] == body["intent"]

    from sqlalchemy import select

    from app.models import AuditEvent

    with disks_app.state.db.session_factory() as session:
        row = session.execute(
            select(AuditEvent).where(AuditEvent.event == "disk.formatted")
        ).scalar_one()
    assert row.target_id == "/dev/sdb"
    assert "WD-123456" in str(row.details)


def test_format_preview_lists_the_raid_arrays_it_will_stop(
    disks_app: FastAPI,
    disks_client: TestClient,
    csrf_header: dict[str, str],
    fake_helper: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    arrays = [
        {
            "name": "md127",
            "device": "/dev/md127",
            "members": ["/dev/sdb4"],
            "array_name": "AS1002T:4",
        },
        {"name": "md126", "device": "/dev/md126", "members": ["/dev/sdb2"], "array_name": None},
    ]
    monkeypatch.setitem(USB_DISK_FACTS, "arrays", arrays)
    body = disks_client.post(
        "/api/v1/disks/removable/sdb/format/preview", json={"label": "Backup"}, headers=csrf_header
    ).json()
    assert body["blockers"] == []
    assert [a["device"] for a in body["arrays"]] == ["/dev/md127", "/dev/md126"]
    assert any("stopped first" in w and "md127 (AS1002T:4), md126." in w for w in body["warnings"])
    done = _format(
        disks_client, csrf_header, confirm=True, confirm_name="sdb", intent=body["intent"]
    )
    assert done.status_code == 200, done.text

    from sqlalchemy import select

    from app.models import AuditEvent

    with disks_app.state.db.session_factory() as session:
        row = session.execute(
            select(AuditEvent).where(AuditEvent.event == "disk.formatted")
        ).scalar_one()
    assert row.details["stopped_arrays"] == ["/dev/md127", "/dev/md126"]


def test_format_is_refused_while_blocked_or_busy(
    disks_app: FastAPI,
    disks_client: TestClient,
    csrf_header: dict[str, str],
    fake_helper: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    preview = disks_client.post(
        "/api/v1/disks/removable/sdb/format/preview", json={"label": "Backup"}, headers=csrf_header
    ).json()
    monkeypatch.setitem(USB_DISK_FACTS, "blockers", ["/dev/sdb1 is listed in /etc/fstab (line 3)"])
    blocked = _format(
        disks_client, csrf_header, confirm=True, confirm_name="sdb", intent=preview["intent"]
    )
    assert blocked.status_code == 409
    assert "fstab" in blocked.json()["error"]["message"]
    assert not [call for call in calls if call[0] == "removable.format"]

    monkeypatch.setitem(USB_DISK_FACTS, "blockers", [])
    monkeypatch.setitem(USB_DISK_FACTS, "tools", {"exfat": False})
    missing = disks_client.post(
        "/api/v1/disks/removable/sdb/format/preview", json={}, headers=csrf_header
    ).json()
    assert any("exfatprogs" in blocker for blocker in missing["blockers"])
    assert missing["label"] == "USB"

    bad = disks_client.post(
        "/api/v1/disks/removable/sdb/format/preview",
        json={"label": "-rf /"},
        headers=csrf_header,
    )
    assert bad.status_code == 400


def test_format_needs_the_disks_format_permission(
    disks_app: FastAPI, disks_admin: User, fake_helper: None
) -> None:
    from app.services.users_service import create_user

    with disks_app.state.db.session_factory() as session:
        create_user(
            session,
            username="op2",
            password=ADMIN_PASSWORD,
            display_name=None,
            email=None,
            role_names=["operator"],
            groups=[],
            settings=disks_app.state.settings,
            actor=disks_admin,
        )
    with TestClient(disks_app) as client:
        login(client, "op2", ADMIN_PASSWORD)
        headers = {"X-CSRF-Token": client.cookies["nas_csrf"]}
        preview = client.post(
            "/api/v1/disks/removable/sdb/format/preview", json={}, headers=headers
        )
        assert preview.status_code == 403
        assert _format(client, headers, confirm=True, confirm_name="sdb").status_code == 403
        page = client.get("/disks")
        assert page.status_code == 200
        assert 'id="format-modal"' not in page.text
        assert 'data-can-format="false"' in page.text
        assert 'id="tab-format"' not in page.text
        assert 'id="pane-format"' not in page.text
        assert 'id="format-list"' not in page.text
        assert 'id="tab-usb"' in page.text
    assert not [call for call in calls if call[0].startswith("removable.")]


def test_format_waits_for_running_copies(
    disks_app: FastAPI,
    disks_client: TestClient,
    csrf_header: dict[str, str],
    fake_helper: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.models.file_transfer import FileTransfer

    mount = "/media/nas-manager/STICK"
    monkeypatch.setitem(USB_DISK_FACTS, "managed_mounts", [mount])
    with disks_app.state.db.session_factory() as session:
        session.add(
            FileTransfer(
                mode="copy",
                sources=json.dumps([{"root": "/srv/nas", "path": "a.txt"}]),
                dest_root=mount,
                conflict="skip",
                state="running",
            )
        )
        session.commit()
    preview = disks_client.post(
        "/api/v1/disks/removable/sdb/format/preview", json={}, headers=csrf_header
    ).json()
    assert any("copy" in blocker for blocker in preview["blockers"])
    assert any("unmounted first" in warning for warning in preview["warnings"])


def test_disks_page_is_tabbed_with_format_last(disks_client: TestClient) -> None:
    """USB drives is the default tab and has no format button; formatting lives
    on the last tab behind a danger-zone alert."""
    import re

    html = disks_client.get("/disks").text
    tabs = re.findall(r'<button class="nav-link[^"]*" id="tab-([a-z]+)"', html)
    assert tabs == ["usb", "disks", "volumes", "raid", "format"]
    assert re.search(r'class="nav-link active" id="tab-usb"[^>]*aria-selected="true"', html)
    assert 'class="tab-pane fade show active" id="pane-usb"' in html
    assert 'data-can-format="true"' in html

    usb_pane = html[html.index('id="pane-usb"') : html.index('id="pane-disks"')]
    assert 'id="usb-list"' in usb_pane
    assert "Format" not in usb_pane
    for key, body in (("disks", "disks-body"), ("volumes", "volumes-body"), ("raid", "raid-body")):
        assert f'id="pane-{key}"' in html and f'id="{body}"' in html

    format_pane = html[html.index('id="pane-format"') : html.index('id="confirm-modal"')]
    assert "alert-danger" in format_pane
    assert "Danger zone" in format_pane
    assert "cannot be undone" in format_pane
    assert 'id="format-list"' in format_pane
    assert "border-danger" in format_pane


def test_disks_script_keeps_format_out_of_the_usb_tab() -> None:
    """renderUsb draws information only; the Format… button is built by
    renderFormatList for the danger-zone tab."""
    from app.web.routes import STATIC_DIR

    source = (STATIC_DIR / "js" / "disks.js").read_text()
    start = source.index("function renderUsb(")
    end = source.index("\nfunction ", start + 1)
    assert "Format" not in source[start:end].replace("renderFormatList", "")
    start = source.index("function renderFormatList(")
    end = source.index("\nfunction ", start + 1)
    assert "openFormat(" in source[start:end]
