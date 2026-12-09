"""Phase 16: the helper's automatic mounting of USB / removable drives."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

from app.core.config import Settings
from app.core.mounts import MountEntry, mounts_under, parse_mounts
from app.helper import operations, removable

from .test_helper import make_settings


def disk(
    name: str,
    *,
    tran: str | None = "usb",
    rm: object = False,
    children: list[dict[str, Any]] | None = None,
    **extra: Any,
) -> dict[str, Any]:
    node: dict[str, Any] = {
        "name": name,
        "path": f"/dev/{name}",
        "type": "disk",
        "tran": tran,
        "rm": rm,
        "hotplug": False,
        "size": 8_000_000_000,
        "fstype": None,
        "mountpoint": None,
        "label": None,
        "uuid": None,
    }
    node.update(extra)
    if children is not None:
        node["children"] = children
    return node


def part(
    name: str,
    fstype: str | None = "vfat",
    *,
    label: str | None = "STICK",
    uuid: str | None = "AB12-CD34",
    mountpoint: str | None = None,
) -> dict[str, Any]:
    return {
        "name": name,
        "path": f"/dev/{name}",
        "type": "part",
        "size": 4_000_000_000,
        "fstype": fstype,
        "label": label,
        "uuid": uuid,
        "mountpoint": mountpoint,
    }


def lsblk(*disks: dict[str, Any]) -> str:
    return json.dumps({"blockdevices": list(disks)})


# ---------------------------------------------------------------------------
# Eligibility
# ---------------------------------------------------------------------------


def test_only_unmounted_supported_partitions_of_removable_disks_qualify() -> None:
    listing = lsblk(
        disk("sda", tran="sata", children=[part("sda1", "ext4", label="data")]),
        disk(
            "sdb",
            children=[
                part("sdb1"),
                part("sdb2", "swap"),
                part("sdb3", "ext4", mountpoint="/mnt/x"),
            ],
        ),
        disk("sdc", tran=None, rm=True, children=[part("sdc1", "exfat", label="CARD", uuid="1")]),
        disk("sdd", tran=None, hotplug="1", children=[part("sdd1", "linux_raid_member")]),
        disk("sde", fstype="ntfs", label="WHOLE", uuid="W"),  # no partition table
        disk("sdf", children=[part("sdf1", "vfat", label="IN_FSTAB", uuid="F1")]),
        disk("nvme0n1", tran="nvme", children=[part("nvme0n1p1", "vfat")]),
    )
    found = removable.candidates(listing, fstab={"UUID=F1"})
    assert [(c.name, c.fstype, c.device) for c in found] == [
        ("sdb1", "vfat", "/dev/sdb1"),
        ("sdc1", "exfat", "/dev/sdc1"),
        ("sde", "ntfs", "/dev/sde"),
    ]


def test_fstab_specs_ignore_comments(tmp_path: Path) -> None:
    fstab = tmp_path / "fstab"
    fstab.write_text(
        "# comment\nUUID=abc / ext4 defaults 0 1\n/dev/sdb1 /mnt/b vfat noauto 0 0 # x\n\n"
    )
    assert removable.fstab_specs(fstab) == {"UUID=abc", "/dev/sdb1"}
    assert removable.fstab_specs(tmp_path / "missing") == set()


def test_device_names_from_lsblk_are_validated() -> None:
    listing = lsblk(disk("sdb", children=[part("-oexec", "vfat")]))
    assert removable.candidates(listing, fstab=set()) == []


# ---------------------------------------------------------------------------
# Names and options
# ---------------------------------------------------------------------------


def _candidate(**kwargs: Any) -> removable.Candidate:
    base: dict[str, Any] = {
        "name": "sdb1",
        "device": "/dev/sdb1",
        "fstype": "vfat",
        "label": "My Stick!",
        "uuid": "AB12",
        "size_bytes": 1,
    }
    base.update(kwargs)
    return removable.Candidate(**base)


def test_folder_names_are_sanitized_and_unique(tmp_path: Path) -> None:
    assert removable.folder_name(_candidate()) == "My_Stick"
    assert removable.folder_name(_candidate(label="../..")) == "AB12"
    assert removable.folder_name(_candidate(label=None, uuid=None)) == "sdb1"
    (tmp_path / "My_Stick").mkdir()
    (tmp_path / "My_Stick" / "busy").write_text("x")
    assert removable.mount_target(tmp_path, _candidate()) == tmp_path / "My_Stick_2"
    (tmp_path / "Empty").mkdir()
    assert removable.mount_target(tmp_path, _candidate(label="Empty")) == tmp_path / "Empty"


def test_mount_options(tmp_path: Path) -> None:
    filesystems = tmp_path / "filesystems"
    filesystems.write_text("nodev\tsysfs\n\tvfat\n\tntfs3\n")
    assert removable.mount_arguments("vfat", 990, filesystems=filesystems) == (
        "vfat",
        "nosuid,nodev,noexec,relatime,uid=0,gid=990,dmask=0007,fmask=0117,flush,utf8",
    )
    assert removable.mount_arguments("exfat", 990, filesystems=filesystems)[1].endswith(
        "gid=990,dmask=0007,fmask=0117"
    )
    assert removable.mount_arguments("ntfs", 990, filesystems=filesystems)[0] == "ntfs3"
    filesystems.write_text("\tvfat\n")
    assert removable.mount_arguments("ntfs", 990, filesystems=filesystems)[0] == "ntfs"
    assert removable.mount_arguments("ext4", 990, filesystems=filesystems) == (
        "ext4",
        "nosuid,nodev,noexec,relatime",
    )


# ---------------------------------------------------------------------------
# Reconcile: mount on plug-in, lazy unmount on removal
# ---------------------------------------------------------------------------


class FakeSystem:
    """subprocess.run stand-in: lsblk answers ``listing``; mount/umount edit a fake mount table."""

    def __init__(self, mounts: Path) -> None:
        self.mounts = mounts
        self.listing = lsblk()
        self.calls: list[list[str]] = []
        self.fail_mount = False
        self.busy = False
        self.stdin: dict[str, str] = {}
        # mdadm: /sys/block stand-in, failures to inject.
        self.sysfs: Path | None = None
        self.stop_fails = False
        self.zero_failures = 0
        mounts.write_text("proc /proc proc rw 0 0\n")

    def __call__(self, argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        self.calls.append(list(argv))
        if kwargs.get("input") is not None:
            self.stdin[argv[0]] = str(kwargs["input"])
        if argv[0] in {"wipefs", "sfdisk", "mkfs.exfat", "udevadm"}:
            return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")
        if argv[:2] == ["mdadm", "--stop"]:
            if self.stop_fails:
                return subprocess.CompletedProcess(argv, 1, stdout="", stderr="Device busy")
            if self.sysfs is not None:
                shutil.rmtree(self.sysfs / Path(argv[2]).name, ignore_errors=True)
            return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")
        if argv[:2] == ["mdadm", "--zero-superblock"]:
            if self.zero_failures:
                self.zero_failures -= 1
                return subprocess.CompletedProcess(argv, 1, stdout="", stderr="busy")
            return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")
        if argv[0] == "umount" and self.busy:
            return subprocess.CompletedProcess(argv, 32, stdout="", stderr="target is busy")
        if argv[0] == "lsblk":
            return subprocess.CompletedProcess(argv, 0, stdout=self.listing, stderr="")
        if argv[0] == "mount":
            if self.fail_mount:
                return subprocess.CompletedProcess(argv, 32, stdout="", stderr="wrong fs type")
            device, target, options = argv[-2], argv[-1], argv[4]
            with self.mounts.open("a") as fh:
                fh.write(
                    f"{device} {target.replace(' ', chr(92) + '040')} {argv[2]} rw,{options} 0 0\n"
                )
            return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")
        if argv[0] == "umount":
            target = argv[-1]
            lines = [
                line for line in self.mounts.read_text().splitlines() if line.split()[1] != target
            ]
            self.mounts.write_text("\n".join(lines) + "\n")
            return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")
        if argv[0] == "sync":
            return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")
        return subprocess.CompletedProcess(argv, 1, stdout="", stderr="unexpected")


@pytest.fixture
def system(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> FakeSystem:
    removable.reset_state()
    fake = FakeSystem(tmp_path / "mounts")
    monkeypatch.setattr(subprocess, "run", fake)
    monkeypatch.setattr(removable, "PROC_MOUNTS", fake.mounts)
    monkeypatch.setattr(removable, "service_gid", lambda settings: os.getgid())
    yield fake
    removable.reset_state()


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return make_settings(tmp_path, removable_mount_dir=tmp_path / "media")


def test_reconcile_mounts_new_drives_and_unmounts_removed_ones(
    settings: Settings, system: FakeSystem, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fstab = tmp_path / "fstab"
    fstab.write_text("")
    base = settings.removable_mount_dir
    plugged = {"/dev/sdb1"}
    monkeypatch.setattr(removable, "device_exists", lambda device: device in plugged)
    system.listing = lsblk(disk("sdb", children=[part("sdb1", label="HOLIDAY")]))
    events = removable.reconcile(settings, mounts_path=system.mounts, fstab=fstab)
    assert [(e["action"], e["mountpoint"]) for e in events] == [("mounted", str(base / "HOLIDAY"))]
    mount_call = next(call for call in system.calls if call[0] == "mount")
    assert mount_call[:3] == ["mount", "-t", "vfat"]
    assert "nosuid,nodev,noexec" in mount_call[4] and mount_call[-2:] == [
        "/dev/sdb1",
        str(base / "HOLIDAY"),
    ]
    drives = mounts_under(base, parse_mounts(system.mounts.read_text()))
    assert [d.target for d in drives] == [str(base / "HOLIDAY")]

    # Already mounted (lsblk now reports the mount point): nothing new happens.
    system.listing = lsblk(
        disk("sdb", children=[part("sdb1", label="HOLIDAY", mountpoint=str(base / "HOLIDAY"))])
    )
    assert removable.reconcile(settings, mounts_path=system.mounts, fstab=fstab) == []

    # The stick is pulled out: /dev/sdb1 no longer exists, so it is lazily unmounted.
    plugged.clear()
    system.listing = lsblk()
    events = removable.reconcile(settings, mounts_path=system.mounts, fstab=fstab)
    assert [(e["action"], e["reason"]) for e in events] == [("unmounted", "removed")]
    assert ["umount", "-l", str(base / "HOLIDAY")] in system.calls
    assert not (base / "HOLIDAY").exists()
    assert [e["action"] for e in removable.drain_events()] == ["mounted", "unmounted"]
    assert removable.drain_events() == []


def test_reconcile_keeps_mounts_whose_device_still_exists(
    settings: Settings, system: FakeSystem, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    base = settings.removable_mount_dir
    base.mkdir(parents=True)
    (base / "LIVE").mkdir()
    with system.mounts.open("a") as fh:
        fh.write(f"/dev/sdz1 {base / 'LIVE'} vfat rw 0 0\n")
    monkeypatch.setattr(removable, "device_exists", lambda device: device == "/dev/sdz1")
    removable.reconcile(settings, mounts_path=system.mounts, fstab=tmp_path / "none")
    assert not any(call[0] == "umount" for call in system.calls)
    assert (base / "LIVE").is_dir()


def test_failed_mount_is_reported_once_and_retried_later(
    settings: Settings, system: FakeSystem, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    system.fail_mount = True
    system.listing = lsblk(disk("sdb", children=[part("sdb1", label="BROKEN")]))
    events = removable.reconcile(settings, mounts_path=system.mounts, fstab=tmp_path / "none")
    assert [e["action"] for e in events] == ["failed"]
    assert "wrong fs type" in events[0]["error"]
    assert not (settings.removable_mount_dir / "BROKEN").exists()
    assert removable.reconcile(settings, mounts_path=system.mounts, fstab=tmp_path / "none") == []
    monkeypatch.setattr(removable, "_RETRY_AFTER_SECONDS", 0.0)
    system.fail_mount = False
    events = removable.reconcile(settings, mounts_path=system.mounts, fstab=tmp_path / "none")
    assert [e["action"] for e in events] == ["mounted"]


def test_helper_operations(
    settings: Settings, system: FakeSystem, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(removable, "FSTAB", tmp_path / "none")
    status = operations.dispatch("removable.status", {}, settings)
    assert status == {
        "automount": True,
        "mount_dir": str(settings.removable_mount_dir),
        "poll_seconds": 3,
    }
    system.listing = lsblk(disk("sdb", children=[part("sdb1", label="DOCS")]))
    events = operations.dispatch("removable.reconcile", {}, settings)["events"]
    assert [e["action"] for e in events] == ["mounted"]
    target = str(settings.removable_mount_dir / "DOCS")
    assert (
        operations.dispatch("removable.flush", {"mountpoint": target}, settings)["flushed"] is True
    )
    assert ["sync", "-f", target] in system.calls
    with pytest.raises(operations.ValidationError):
        operations.dispatch("removable.flush", {"mountpoint": "/etc"}, settings)
    assert [
        e["action"] for e in operations.dispatch("removable.events", {}, settings)["events"]
    ] == ["mounted"]
    off = make_settings(tmp_path, removable_automount=False)
    with pytest.raises(operations.OperationFailedError):
        operations.dispatch("removable.reconcile", {}, off)


def test_mount_table_parsing_unescapes_paths() -> None:
    entries = parse_mounts(
        "/dev/sdb1 /media/nas-manager/My\\040Stick vfat ro,nosuid 0 0\nbad line\n"
    )
    assert entries[0].target == "/media/nas-manager/My Stick"
    assert entries[0].read_only
    assert mounts_under(Path("/media/nas-manager"), entries) == entries
    assert mounts_under(Path("/media"), entries) == []


# ---------------------------------------------------------------------------
# No udev: blkid fills in the file system; reasons for every partition
# ---------------------------------------------------------------------------


def test_blkid_fills_in_the_file_system_when_lsblk_has_none() -> None:
    probed: list[str] = []

    def probe(device: str) -> dict[str, str]:
        probed.append(device)
        return {"sda1": {"TYPE": "exfat", "LABEL": "UDISK", "UUID": "1234-ABCD"}}.get(
            device[5:], {}
        )

    listing = lsblk(
        disk(
            "sda",
            children=[
                part("sda1", None, label=None, uuid=None),
                part("sda2", None, label=None, uuid=None),
            ],
        ),
        disk("sdb", tran="sata", children=[part("sdb1", None, label=None, uuid=None)]),
    )
    statuses = {s.name: s for s in removable.inspect(listing, fstab=set(), probe=probe)}
    assert probed == ["/dev/sda1", "/dev/sda2"]  # never the internal disk
    assert (statuses["sda1"].fstype, statuses["sda1"].label, statuses["sda1"].state) == (
        "exfat",
        "UDISK",
        "pending",
    )
    assert statuses["sda2"].state == "unsupported"
    assert "not recognised" in statuses["sda2"].reason
    assert [c.name for c in removable.candidates(listing, fstab=set(), probe=probe)] == ["sda1"]


def test_every_removable_partition_gets_a_state_and_reason() -> None:
    listing = lsblk(
        disk(
            "sdb",
            children=[
                part("sdb1", "exfat", label="OK"),
                part("sdb2", "linux_raid_member"),
                part("sdb3", "zfs_member"),
                part("sdb4", "vfat", uuid="F1"),
                part("sdb5", "ext4", mountpoint="/mnt/elsewhere"),
                {**part("sdb6", None), "size": 1024},  # extended-partition placeholder
            ],
        )
    )
    statuses = {
        s.name: s for s in removable.inspect(listing, fstab={"UUID=F1"}, probe=lambda d: {})
    }
    assert statuses["sdb1"].state == "pending"
    assert statuses["sdb2"].state == "ignored"
    assert "RAID array" in (statuses["sdb2"].reason or "")
    assert "format the disk" in (statuses["sdb2"].reason or "")
    assert {status.disk for status in statuses.values()} == {"sdb"}
    assert (statuses["sdb3"].state, statuses["sdb3"].reason) == (
        "unsupported",
        "unsupported file system: zfs_member",
    )
    assert statuses["sdb4"].state == "ignored" and "fstab" in statuses["sdb4"].reason
    assert (statuses["sdb5"].state, statuses["sdb5"].mountpoint) == ("mounted", "/mnt/elsewhere")
    assert "sdb6" not in statuses


def test_mount_errors_are_explained() -> None:
    assert "install exfatprogs" in removable.explain_mount_error(
        "exfat", "mount: /x: unknown filesystem type 'exfat'."
    )
    assert "ntfs-3g" in removable.explain_mount_error("ntfs3", "unknown filesystem type 'ntfs3'")
    assert "may need repair" in removable.explain_mount_error(
        "vfat", "wrong fs type, bad option, bad superblock on /dev/sdb1"
    )
    assert removable.explain_mount_error("vfat", "") == "mount failed"


def test_failed_mount_reason_is_kept_and_retry_bypasses_the_backoff(
    settings: Settings, system: FakeSystem, tmp_path: Path
) -> None:
    system.fail_mount = True
    system.listing = lsblk(disk("sda", children=[part("sda1", "exfat", label="UDISK")]))
    removable.reconcile(settings, mounts_path=system.mounts, fstab=tmp_path / "none")
    devices = operations.dispatch("removable.devices", {}, settings)["devices"]
    assert [(d["name"], d["state"]) for d in devices] == [("sda1", "failed")]
    assert "wrong fs type" in devices[0]["reason"]
    # Within the back-off the reason stays visible and nothing is retried.
    calls_before = len([c for c in system.calls if c[0] == "mount"])
    removable.reconcile(settings, mounts_path=system.mounts, fstab=tmp_path / "none")
    assert len([c for c in system.calls if c[0] == "mount"]) == calls_before
    assert removable.device_statuses()[0]["state"] == "failed"
    system.fail_mount = False
    result = operations.dispatch("removable.reconcile", {"retry": True}, settings)
    assert [e["action"] for e in result["events"]] == ["mounted"]
    assert result["devices"][0]["state"] == "mounted"
    assert result["devices"][0]["mountpoint"] == str(settings.removable_mount_dir / "UDISK")


# ---------------------------------------------------------------------------
# fstab: stable identifiers count, kernel names only when they really mean us
# ---------------------------------------------------------------------------


def _fstab(tmp_path: Path, text: str) -> list[removable.FstabEntry]:
    path = tmp_path / "fstab"
    path.write_text(text)
    return removable.fstab_entries(path)


def test_kernel_name_of_another_disk_does_not_block_a_stick(tmp_path: Path) -> None:
    """The user's case: fstab mounts '/dev/sda' as / but the stick got sda."""
    fstab = _fstab(
        tmp_path, "# comment\n/dev/sda / ext4 defaults 0 1\n/dev/sda2 none swap sw 0 0\n"
    )
    mounts = parse_mounts("/dev/nvme0n1p2 / ext4 rw 0 0\n")
    listing = lsblk(disk("sda", fstype="exfat", label="UDISK", uuid="1234-ABCD"))
    [status] = removable.inspect(listing, fstab=fstab, mounts=mounts, probe=lambda d: {})
    assert status.state == "pending"


def test_stable_identifiers_in_fstab_are_respected_and_named(tmp_path: Path) -> None:
    fstab = _fstab(tmp_path, "\n\nUUID=1234-ABCD /mnt/x exfat noauto 0 0\n")
    listing = lsblk(disk("sdc", children=[part("sdc1", "exfat", uuid="1234-ABCD")]))
    [status] = removable.inspect(listing, fstab=fstab, mounts=[], probe=lambda d: {})
    assert status.state == "ignored"
    assert status.reason == (
        "listed in /etc/fstab, line 3: UUID=1234-ABCD /mnt/x (the system mounts it, not the NAS)"
    )
    by_label = _fstab(tmp_path, "/dev/disk/by-label/STICK /mnt/s vfat noauto 0 0\n")
    listing = lsblk(disk("sdc", children=[part("sdc1", "vfat", label="STICK")]))
    assert (
        removable.inspect(listing, fstab=by_label, mounts=[], probe=lambda d: {})[0].state
        == "ignored"
    )


def test_kernel_name_line_for_an_unused_mount_point_is_still_respected(tmp_path: Path) -> None:
    fstab = _fstab(tmp_path, "/dev/sdb1 /mnt/usb vfat noauto 0 0\n")
    listing = lsblk(disk("sdb", children=[part("sdb1", "vfat")]))
    [status] = removable.inspect(listing, fstab=fstab, mounts=[], probe=lambda d: {})
    assert status.state == "ignored" and "line 1: /dev/sdb1 /mnt/usb" in status.reason
    busy = parse_mounts("/dev/sdz9 /mnt/usb ext4 rw 0 0\n")
    assert (
        removable.inspect(listing, fstab=fstab, mounts=busy, probe=lambda d: {})[0].state
        == "pending"
    )


# ---------------------------------------------------------------------------
# Formatting a USB disk
# ---------------------------------------------------------------------------


def raid_part(name: str, label: str) -> dict[str, Any]:
    node = part(name, "linux_raid_member", label=label, uuid=None)
    node["size"] = 2_000_000_000
    return node


def asustor_disk(**extra: Any) -> dict[str, Any]:
    """A disk from an ASUSTOR NAS in a USB dock: stale RAID members, nothing assembled."""
    options: dict[str, Any] = {
        "model": "WDC WD10EFRX",
        "serial": "WD-123",
        "size": 1_000_204_886_016,
    }
    options.update(extra)
    children = [
        raid_part("sdb2", "AS1002T-22CB:0"),
        raid_part("sdb3", "STORAGE:126"),
        raid_part("sdb4", "AS1002T-22CB:1"),
    ]
    return disk("sdb", children=children, **options)


def facts(*disks: dict[str, Any], name: str = "sdb", **kwargs: Any) -> dict[str, Any]:
    options: dict[str, Any] = {
        "base": Path("/media/nas-manager"),
        "fstab": [],
        "mounts": [],
        "probe": lambda device: {},
        "holders": lambda disk, part=None: [],
        "swaps": set(),
        "slaves": lambda md: [],
        "md_holders": lambda md: [],
        "mdadm": lambda: True,
    }
    options.update(kwargs)
    return removable.disk_facts(lsblk(*disks), name, **options)


def test_a_disk_from_another_nas_can_be_formatted() -> None:
    found = facts(asustor_disk())
    assert found["blockers"] == []
    assert found["serial"] == "WD-123" and found["model"] == "WDC WD10EFRX"
    assert found["partition_table"] == "dos"
    assert [p["device"] for p in found["partitions"]] == ["/dev/sdb2", "/dev/sdb3", "/dev/sdb4"]
    assert {p["fstype"] for p in found["partitions"]} == {"linux_raid_member"}


ASUSTOR_ARRAYS = {"md126": "sdb2", "md125": "sdb3", "md127": "sdb4"}


def assembled_asustor_disk(**node: Any) -> dict[str, Any]:
    """The ASUSTOR disk after udev started its arrays: each member holds an md node."""
    found = asustor_disk()
    for child in found["children"]:
        md = next(md for md, member in ASUSTOR_ARRAYS.items() if member == child["name"])
        child["children"] = [
            {"name": md, "type": "raid1", "fstype": None, "mountpoint": None, **node}
        ]
    return found


def array_holders(disk: str, part: str | None = None) -> list[str]:
    return [md for md, member in ASUSTOR_ARRAYS.items() if member == part]


def array_slaves(md: str) -> list[str]:
    return [ASUSTOR_ARRAYS[md]]


def test_arrays_started_from_the_disk_alone_are_stopped_not_blockers() -> None:
    found = facts(assembled_asustor_disk(), holders=array_holders, slaves=array_slaves)
    assert found["blockers"] == []
    assert found["arrays"] == [
        {
            "name": "md125",
            "device": "/dev/md125",
            "members": ["/dev/sdb3"],
            "array_name": "STORAGE:126",
        },
        {
            "name": "md126",
            "device": "/dev/md126",
            "members": ["/dev/sdb2"],
            "array_name": "AS1002T-22CB:0",
        },
        {
            "name": "md127",
            "device": "/dev/md127",
            "members": ["/dev/sdb4"],
            "array_name": "AS1002T-22CB:1",
        },
    ]
    assert facts(asustor_disk())["arrays"] == []


def test_arrays_that_are_used_or_span_other_disks_block_formatting() -> None:
    def blockers(found: dict[str, Any] | None = None, **kwargs: Any) -> str:
        options: dict[str, Any] = {"holders": array_holders, "slaves": array_slaves}
        options.update(kwargs)
        result = facts(found or assembled_asustor_disk(), **options)
        return " | ".join(result["blockers"])

    spanning = blockers(
        slaves=lambda md: [ASUSTOR_ARRAYS[md], "sdc4"] if md == "md127" else array_slaves(md)
    )
    assert "/dev/md127 also uses /dev/sdc4 on another disk" in spanning
    mounted = blockers(assembled_asustor_disk(mountpoints=["/mnt/old"]))
    assert "/dev/md127 on /dev/sdb is mounted at /mnt/old" in mounted
    in_mounts = [MountEntry("/dev/md127", "/srv/old", "ext4", ("rw",))]
    assert "mounted at /srv/old" in blockers(mounts=in_mounts)
    assert "/dev/md125 on /dev/sdb is in use as swap" in blockers(swaps={"/dev/md125"})
    fstab = [removable.FstabEntry("/dev/md127", "/srv/old", "ext4", 7)]
    assert "/dev/md127 is listed in /etc/fstab (line 7" in blockers(fstab=fstab)
    lvm = blockers(md_holders=lambda md: ["dm-3"] if md == "md127" else [])
    assert "/dev/md127 is in use by dm-3" in lvm
    assert "mdadm is not installed" in blockers(mdadm=lambda: False)


def test_a_stick_without_a_partition_table_is_its_own_volume() -> None:
    found = facts(disk("sda", fstype="exfat", label="UDISK", uuid="A4EB-A75F"), name="sda")
    assert found["blockers"] == []
    assert [(p["device"], p["fstype"]) for p in found["partitions"]] == [("/dev/sda", "exfat")]


def test_format_blockers() -> None:
    def blockers(*disks: dict[str, Any], **kwargs: Any) -> str:
        return " | ".join(facts(*disks, **kwargs)["blockers"])

    internal = disk("sdb", tran="sata", children=[part("sdb1", "ext4")])
    assert "not a USB or removable disk" in blockers(internal)
    system = disk("sdb", children=[part("sdb1", "ext4", mountpoint="/")])
    assert "mounted at / by the system" in blockers(system)
    elsewhere = [MountEntry("/dev/sdb1", "/mnt/usb", "vfat", ("rw",))]
    assert "mounted at /mnt/usb" in blockers(disk("sdb", children=[part("sdb1")]), mounts=elsewhere)
    fstab = [removable.FstabEntry("UUID=AB12-CD34", "/mnt/usb", "vfat", 3)]
    text = blockers(disk("sdb", children=[part("sdb1")]), fstab=fstab)
    assert "/etc/fstab (line 3: UUID=AB12-CD34 /mnt/usb)" in text
    encrypted = blockers(
        asustor_disk(), holders=lambda disk, part=None: ["dm-0"] if part == "sdb4" else []
    )
    assert "/dev/sdb4 is in use by dm-0" in encrypted
    swap = blockers(disk("sdb", children=[part("sdb1", "swap")]), swaps={"/dev/sdb1"})
    assert "in use as swap" in swap
    with pytest.raises(operations.ValidationError):
        facts(asustor_disk(), name="sdz")


def test_nas_managed_mounts_are_not_blockers() -> None:
    node = part("sdb1", mountpoint="/media/nas-manager/STICK")
    found = facts(disk("sdb", children=[node]))
    assert found["blockers"] == []
    assert found["managed_mounts"] == ["/media/nas-manager/STICK"]


def test_partition_names_and_tables() -> None:
    assert removable.partition_device("sdb") == "/dev/sdb1"
    assert removable.partition_device("mmcblk0") == "/dev/mmcblk0p1"
    assert removable.partition_table_for(64 * 1024**3) == "dos"
    assert removable.partition_table_for(4 * 1024**4) == "gpt"


@pytest.fixture
def formatting(
    settings: Settings, system: FakeSystem, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Path:
    fstab = tmp_path / "fstab"
    fstab.write_text("")
    monkeypatch.setattr(removable, "device_exists", lambda device: True)
    monkeypatch.setattr(removable, "holders_of", lambda disk, part=None: [])
    monkeypatch.setattr(removable, "active_swaps", lambda path=None: set())
    monkeypatch.setattr(removable, "format_tools", lambda: {"exfat": True})
    monkeypatch.setattr(removable, "FSTAB", fstab)
    return fstab


def _format(settings: Settings, system: FakeSystem, **kwargs: Any) -> dict[str, Any]:
    options: dict[str, Any] = {
        "label": "Backup",
        "serial": "WD-123",
        "size_bytes": 1_000_204_886_016,
        "mounts_path": system.mounts,
    }
    options.update(kwargs)
    return removable.format_disk(settings, "sdb", **options)


def test_format_wipes_partitions_and_creates_one_exfat_volume(
    settings: Settings, system: FakeSystem, formatting: Path
) -> None:
    system.listing = lsblk(asustor_disk())
    result = _format(settings, system)
    assert result["partition"] == "/dev/sdb1" and result["fstype"] == "exfat"
    assert result["partition_table"] == "dos"
    work = [call for call in system.calls if call[0] in {"wipefs", "sfdisk", "mkfs.exfat"}]
    assert work == [
        ["wipefs", "-a", "/dev/sdb2"],
        ["wipefs", "-a", "/dev/sdb3"],
        ["wipefs", "-a", "/dev/sdb4"],
        ["wipefs", "-a", "/dev/sdb"],
        ["sfdisk", "--wipe", "always", "--wipe-partitions", "always", "/dev/sdb"],
        ["mkfs.exfat", "-L", "Backup", "/dev/sdb1"],
    ]
    assert system.stdin["sfdisk"] == "label: dos\n,,7\n"
    assert [e["action"] for e in removable.drain_events()] == ["formatted"]


def test_format_uses_gpt_on_big_disks(
    settings: Settings, system: FakeSystem, formatting: Path
) -> None:
    system.listing = lsblk(asustor_disk(size=4 * 1024**4))
    _format(settings, system, size_bytes=4 * 1024**4)
    assert system.stdin["sfdisk"].startswith("label: gpt\n")


def test_format_refuses_a_different_drive_or_a_blocked_one(
    settings: Settings, system: FakeSystem, formatting: Path
) -> None:
    system.listing = lsblk(asustor_disk())
    with pytest.raises(operations.OperationFailedError, match="not the one that was previewed"):
        _format(settings, system, serial="OTHER")
    formatting.write_text("UUID=AB12-CD34 /mnt/usb vfat noauto 0 0\n")
    stick = disk("sdb", serial="WD-123", size=8_000_000_000, children=[part("sdb1")])
    system.listing = lsblk(stick)
    with pytest.raises(operations.OperationFailedError, match="fstab"):
        _format(settings, system, size_bytes=8_000_000_000)
    assert not [call for call in system.calls if call[0] in {"wipefs", "sfdisk", "mkfs.exfat"}]


def test_format_unmounts_the_nas_mount_first_and_stops_when_busy(
    settings: Settings, system: FakeSystem, formatting: Path
) -> None:
    target = str(settings.removable_mount_dir / "STICK")
    with system.mounts.open("a") as fh:
        fh.write(f"/dev/sdb1 {target} vfat rw 0 0\n")
    listing = disk(
        "sdb", serial="WD-123", size=8_000_000_000, children=[part("sdb1", mountpoint=target)]
    )
    system.listing = lsblk(listing)
    system.busy = True
    with pytest.raises(operations.OperationFailedError, match="in use"):
        _format(settings, system, size_bytes=8_000_000_000)
    assert not [call for call in system.calls if call[0] == "wipefs"]
    system.busy = False
    _format(settings, system, size_bytes=8_000_000_000)
    umount = system.calls.index(["umount", target])
    assert umount < system.calls.index(["wipefs", "-a", "/dev/sdb1"])


@pytest.fixture
def assembled(system: FakeSystem, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A fake /sys/block where udev has started the ASUSTOR disk's arrays."""
    sysfs = tmp_path / "sys-block"
    for md, member in ASUSTOR_ARRAYS.items():
        (sysfs / md / "slaves").mkdir(parents=True)
        (sysfs / md / "slaves" / member).touch()
        (sysfs / "sdb" / member / "holders").mkdir(parents=True)
        (sysfs / "sdb" / member / "holders" / md).touch()
    monkeypatch.setattr(removable, "SYS_BLOCK", sysfs)
    monkeypatch.setattr(removable, "has_mdadm", lambda: True)
    system.sysfs = sysfs
    system.listing = lsblk(assembled_asustor_disk())
    return sysfs


def test_format_stops_the_arrays_from_another_nas_first(
    settings: Settings, system: FakeSystem, formatting: Path, assembled: Path
) -> None:
    result = _format(settings, system)
    assert result["stopped_arrays"] == ["/dev/md125", "/dev/md126", "/dev/md127"]
    work = [c for c in system.calls if c[0] in {"mdadm", "udevadm", "wipefs", "sfdisk"}]
    assert work[:9] == [
        ["mdadm", "--stop", "/dev/md125"],
        ["mdadm", "--stop", "/dev/md126"],
        ["mdadm", "--stop", "/dev/md127"],
        ["udevadm", "settle", "--timeout=10"],
        ["mdadm", "--zero-superblock", "--force", "/dev/sdb3"],
        ["mdadm", "--zero-superblock", "--force", "/dev/sdb2"],
        ["mdadm", "--zero-superblock", "--force", "/dev/sdb4"],
        ["wipefs", "-a", "/dev/sdb2"],
        ["wipefs", "-a", "/dev/sdb3"],
    ]
    events = removable.drain_events()
    assert [e["action"] for e in events] == ["stopped_array"] * 3 + ["formatted"]
    assert events[2]["name"] == "AS1002T-22CB:1"


def test_format_retries_when_udev_restarts_an_array(
    settings: Settings, system: FakeSystem, formatting: Path, assembled: Path
) -> None:
    system.zero_failures = 1
    _format(settings, system)
    assert system.calls.count(["udevadm", "settle", "--timeout=10"]) == 2
    assert [e["action"] for e in removable.drain_events()].count("stopped_array") == 3


def test_format_gives_up_when_the_arrays_keep_coming_back(
    settings: Settings, system: FakeSystem, formatting: Path, assembled: Path
) -> None:
    system.zero_failures = 100
    with pytest.raises(operations.OperationFailedError, match="keeps restarting"):
        _format(settings, system)
    assert not [c for c in system.calls if c[0] in {"wipefs", "sfdisk", "mkfs.exfat"}]


def test_format_stops_when_an_array_is_busy(
    settings: Settings, system: FakeSystem, formatting: Path, assembled: Path
) -> None:
    system.stop_fails = True
    with pytest.raises(operations.OperationFailedError, match="could not be stopped"):
        _format(settings, system)
    assert not [c for c in system.calls if c[0] in {"wipefs", "sfdisk", "mkfs.exfat"}]


def test_format_op_validates_label_and_intent(settings: Settings) -> None:
    from app.helper.protocol import intent_digest

    params: dict[str, Any] = {
        "name": "sdb",
        "serial": "WD-123",
        "size_bytes": 10,
        "fstype": "exfat",
        "label": "Backup",
    }
    for label in ("-x", "far too long a name", "a/b"):
        with pytest.raises(operations.ValidationError):
            operations.dispatch("removable.format", {**params, "label": label}, settings)
    with pytest.raises(operations.ValidationError):
        operations.dispatch("removable.format", {**params, "fstype": "ntfs"}, settings)
    with pytest.raises(operations.IntentMismatchError):
        operations.dispatch("removable.format", {**params, "intent": "x"}, settings)
    other = intent_digest("removable.format", {**params, "label": "Other"})
    with pytest.raises(operations.IntentMismatchError):
        operations.dispatch("removable.format", {**params, "intent": other}, settings)
