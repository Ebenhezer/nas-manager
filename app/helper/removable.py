"""Automatic mounting of USB / removable drives (Phase 16).

The helper (root) polls ``lsblk`` and mounts every hot-plugged USB or
removable partition with a supported file system under
``NAS_REMOVABLE_MOUNT_DIR``, the way a desktop does. When a drive is pulled
out, its now-dead mount is lazily unmounted and its folder removed. Internal
disks, RAID members, encrypted volumes and anything listed in ``/etc/fstab``
are never touched; those stay manual on the Disks page.

Mount options are chosen here, never by a client: always ``nosuid,nodev,
noexec``; file systems without Unix owners (FAT, exFAT, NTFS) are owned by
``root:<helper_socket_group>`` with group read/write, so the unprivileged
service user can copy to them. Every mount, unmount and failure is kept in
a small event buffer that the worker drains into the audit log.
"""

from __future__ import annotations

import contextlib
import grp
import json
import logging
import os
import re
import shutil
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from app.core.config import Settings
from app.core.mounts import PROC_MOUNTS, MountEntry, mounts_under, read_mounts
from app.helper.operations import (
    LSBLK_COLUMNS,
    SAFE_ENV,
    OperationFailedError,
    ValidationError,
    _run,
    _run_checked,
)
from app.helper.protocol import validate_device_name, validate_format_label

logger = logging.getLogger(__name__)

SUPPORTED_FSTYPES = frozenset(
    {"vfat", "exfat", "ntfs", "ntfs3", "ext2", "ext3", "ext4", "btrfs", "xfs", "hfsplus"}
)
# File systems without Unix ownership: owner/group/mode come from options.
FOREIGN_FSTYPES = frozenset({"vfat", "exfat", "ntfs", "ntfs3"})
BASE_OPTIONS = ("nosuid", "nodev", "noexec", "relatime")
FSTAB = Path("/etc/fstab")
PROC_FILESYSTEMS = Path("/proc/filesystems")
PROC_SWAPS = Path("/proc/swaps")
SYS_BLOCK = Path("/sys/block")

# A device that failed to mount is retried after this long, not every poll.
_RETRY_AFTER_SECONDS = 60.0
_NAME_RE = re.compile(r"[^A-Za-z0-9._-]+")

_events: deque[dict[str, Any]] = deque(maxlen=200)
_failed: dict[str, tuple[float, str]] = {}
# The latest pass's view of every removable partition (removable.devices).
_status: dict[str, DeviceStatus] = {}
_lock = threading.Lock()
# Held for a whole reconcile pass and for a whole format, so the auto-mounter
# never grabs a partition that is being created.
_work_lock = threading.Lock()


@dataclass(frozen=True)
class Candidate:
    name: str
    device: str
    fstype: str
    label: str | None
    uuid: str | None
    size_bytes: int


# ---------------------------------------------------------------------------
# Discovery
# ---------------------------------------------------------------------------


def _truthy(value: object) -> bool:
    # lsblk -J prints booleans in newer versions and "1"/"0" in older ones.
    return value is True or value in ("1", 1, "true")


def _mounted(node: dict[str, Any]) -> bool:
    if node.get("mountpoint"):
        return True
    return any(point for point in node.get("mountpoints") or [] if point)


def is_removable_disk(disk: dict[str, Any]) -> bool:
    return disk.get("tran") == "usb" or _truthy(disk.get("rm")) or _truthy(disk.get("hotplug"))


@dataclass(frozen=True)
class FstabEntry:
    spec: str
    target: str = ""
    fstype: str = ""
    line_no: int = 0


def fstab_entries(path: Path = FSTAB) -> list[FstabEntry]:
    """The non-comment lines of fstab."""
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    entries: list[FstabEntry] = []
    for number, line in enumerate(text.splitlines(), start=1):
        fields = line.split("#", 1)[0].split()
        if fields:
            entries.append(
                FstabEntry(
                    spec=fields[0],
                    target=fields[1] if len(fields) > 1 else "",
                    fstype=fields[2] if len(fields) > 2 else "",
                    line_no=number,
                )
            )
    return entries


def fstab_specs(path: Path = FSTAB) -> set[str]:
    """Devices named in fstab (``/dev/...``, ``UUID=``, ``LABEL=``, ...)."""
    return {entry.spec for entry in fstab_entries(path)}


FstabArg = set[str] | list[FstabEntry]


def _as_entries(fstab: FstabArg) -> list[FstabEntry]:
    if isinstance(fstab, set):
        return [FstabEntry(spec=spec) for spec in sorted(fstab)]
    return fstab


def fstab_match(
    node: dict[str, Any], fstab: FstabArg, mounts: list[MountEntry] | None = None
) -> FstabEntry | None:
    """The fstab line that really means this device, if any.

    Stable identifiers (UUID, LABEL, PARTUUID, ...) always count. Kernel names
    such as ``/dev/sda`` are handed out in detection order, so a plugged-in
    stick can get the name an fstab line uses for another disk; such a line
    only counts when it is not the root or swap and its mount point is not
    already in use by a different device.
    """
    name = node.get("name")
    stable: set[str] = set()
    for key, prefix, directory in (
        ("uuid", "UUID=", "by-uuid"),
        ("label", "LABEL=", "by-label"),
        ("partuuid", "PARTUUID=", "by-partuuid"),
        ("partlabel", "PARTLABEL=", "by-partlabel"),
    ):
        if node.get(key):
            stable.update({f"{prefix}{node[key]}", f"/dev/disk/{directory}/{node[key]}"})
    kernel = {f"/dev/{name}", node.get("path")}
    for entry in _as_entries(fstab):
        if entry.spec in stable:
            return entry
        if entry.spec not in kernel:
            continue
        if entry.fstype == "swap" or entry.target in {"/", "none", "swap"}:
            continue
        sources = {m.source for m in mounts or [] if m.target == entry.target}
        if sources and f"/dev/{name}" not in sources:
            continue  # that mount point belongs to another disk
        return entry
    return None


@dataclass
class DeviceStatus:
    """What the helper made of one removable partition (Disks page)."""

    name: str
    device: str
    label: str | None
    uuid: str | None
    fstype: str | None
    size_bytes: int
    # pending (about to be mounted) | mounted | failed | unsupported | ignored
    state: str
    reason: str | None = None
    mountpoint: str | None = None
    # The whole disk this partition is on (the Disks page groups by it).
    disk: str | None = None

    def candidate(self) -> Candidate:
        return Candidate(
            name=self.name,
            device=self.device,
            fstype=self.fstype or "",
            label=self.label,
            uuid=self.uuid,
            size_bytes=self.size_bytes,
        )


_IGNORED_FSTYPES = {
    "linux_raid_member": (
        "part of a RAID array, e.g. from another NAS (not mounted automatically:"
        " format the disk to reuse it, or assemble the array with mdadm to read it)"
    ),
    "crypto_luks": "encrypted (LUKS) volume",
    "swap": "swap space",
    "lvm2_member": "LVM volume",
}
# Partition-table placeholders (e.g. an extended partition) are not volumes.
_MIN_VOLUME_BYTES = 1024 * 1024


def probe_filesystem(device: str) -> dict[str, str]:
    """``blkid -p``: read the file system straight from the device.

    ``lsblk`` takes FSTYPE/LABEL/UUID from the udev database, which is empty
    in containers, under WSL, on minimal installs and while udev is still
    probing a freshly plugged stick; this low-level probe needs no udev.
    """
    result = _run(["blkid", "-p", "-o", "export", device])
    if result.returncode != 0:
        return {}
    found: dict[str, str] = {}
    for line in result.stdout.splitlines():
        key, sep, value = line.partition("=")
        if sep:
            found[key.strip()] = value.strip()
    return found


def inspect(
    lsblk_json: str,
    *,
    fstab: FstabArg,
    probe: Callable[[str], dict[str, str]] | None = None,
    mounts: list[MountEntry] | None = None,
) -> list[DeviceStatus]:
    """Every partition of every removable disk, with what to do about it."""
    probe = probe or probe_filesystem
    data = json.loads(lsblk_json)
    found: list[DeviceStatus] = []
    for disk in data.get("blockdevices") or []:
        if disk.get("type") != "disk" or not is_removable_disk(disk):
            continue
        parts = [child for child in disk.get("children") or [] if child.get("type") == "part"]
        for node in parts or [disk]:
            size = int(node.get("size") or 0)
            if parts and size < _MIN_VOLUME_BYTES:
                continue
            try:
                # Only ever hand mount a validated /dev/<name>, never a path from lsblk.
                device = validate_device_name(str(node.get("name") or ""))
            except ValueError:
                continue
            fstype = (node.get("fstype") or "").lower()
            label = node.get("label") or None
            uuid = node.get("uuid") or None
            if not fstype:
                details = probe(device)
                fstype = details.get("TYPE", "").lower()
                label = label or details.get("LABEL") or None
                uuid = uuid or details.get("UUID") or None
            status = DeviceStatus(
                name=str(node.get("name")),
                device=device,
                label=label,
                uuid=uuid,
                fstype=fstype or None,
                size_bytes=size,
                state="pending",
                disk=str(disk.get("name") or "") or None,
            )
            points = [p for p in [node.get("mountpoint"), *(node.get("mountpoints") or [])] if p]
            probed = {**node, "label": label, "uuid": uuid}
            if points:
                status.state, status.mountpoint = "mounted", points[0]
            elif not fstype:
                status.state = "unsupported"
                status.reason = "file system not recognised (empty or unformatted?)"
            elif fstype in _IGNORED_FSTYPES:
                status.state, status.reason = "ignored", _IGNORED_FSTYPES[fstype]
            elif fstype not in SUPPORTED_FSTYPES:
                status.state, status.reason = "unsupported", f"unsupported file system: {fstype}"
            elif (entry := fstab_match(probed, fstab, mounts)) is not None:
                where = f", line {entry.line_no}" if entry.line_no else ""
                status.state = "ignored"
                status.reason = (
                    f"listed in /etc/fstab{where}: {entry.spec} {entry.target}".rstrip()
                    + " (the system mounts it, not the NAS)"
                )
            found.append(status)
    return found


def candidates(
    lsblk_json: str,
    *,
    fstab: FstabArg,
    probe: Callable[[str], dict[str, str]] | None = None,
    mounts: list[MountEntry] | None = None,
) -> list[Candidate]:
    """Unmounted partitions of removable disks that may be auto-mounted."""
    return [
        status.candidate()
        for status in inspect(lsblk_json, fstab=fstab, probe=probe, mounts=mounts)
        if status.state == "pending"
    ]


_DRIVER_HINTS = {
    "exfat": (
        "this system has no exFAT driver: install exfatprogs (Linux 5.7 or newer) or exfat-fuse"
    ),
    "ntfs": "this system has no NTFS driver: install ntfs-3g (or use a kernel with ntfs3)",
    "ntfs3": "this system has no NTFS driver: install ntfs-3g (or use a kernel with ntfs3)",
    "hfsplus": "this system has no HFS+ driver (kernel module hfsplus)",
    "btrfs": "this system has no btrfs driver (kernel module btrfs)",
    "xfs": "this system has no XFS driver (kernel module xfs)",
}


def explain_mount_error(fstype: str, output: str) -> str:
    """A plain-language reason for a failed mount, with the raw message."""
    text = output.strip()
    lowered = text.lower()
    if "unknown filesystem type" in lowered or "no such device" in lowered:
        hint = _DRIVER_HINTS.get(fstype, f"this system has no driver for {fstype}")
        return f"{hint} ({text})" if text else hint
    if "wrong fs type" in lowered or "bad superblock" in lowered:
        return (
            "the drive could not be read; it may need repair "
            f"(check it on a Windows or Mac computer) ({text})"
        )
    if "read-only" in lowered or "write-protected" in lowered:
        return f"the drive is write-protected ({text})"
    return text or "mount failed"


# ---------------------------------------------------------------------------
# Mount points and options
# ---------------------------------------------------------------------------


def folder_name(candidate: Candidate) -> str:
    """A safe folder name: the volume label, else the UUID, else the device name."""
    for raw in (candidate.label, candidate.uuid, candidate.name):
        if raw:
            cleaned = _NAME_RE.sub("_", raw).strip("._-")[:64]
            if cleaned:
                return cleaned
    return "usb"


def mount_target(base: Path, candidate: Candidate) -> Path:
    """``base/<name>``; ``_2``, ``_3`` ... when that folder is in use."""
    name = folder_name(candidate)
    target = base / name
    counter = 2
    while target.exists() and (os.path.ismount(target) or any(target.iterdir())):
        target = base / f"{name}_{counter}"
        counter += 1
    return target


def _ntfs_driver(filesystems: Path = PROC_FILESYSTEMS) -> str:
    try:
        known = filesystems.read_text(encoding="utf-8")
    except OSError:
        known = ""
    return "ntfs3" if re.search(r"\bntfs3\b", known) else "ntfs"


def mount_arguments(
    fstype: str, gid: int, *, filesystems: Path = PROC_FILESYSTEMS
) -> tuple[str, str]:
    """The ``-t`` type and ``-o`` options the helper uses for ``fstype``."""
    options = list(BASE_OPTIONS)
    if fstype in {"ntfs", "ntfs3"}:
        fstype = _ntfs_driver(filesystems)
    if fstype in FOREIGN_FSTYPES:
        options += ["uid=0", f"gid={gid}", "dmask=0007", "fmask=0117"]
    if fstype == "vfat":
        # Write each file through promptly, so pulling the stick loses little.
        options += ["flush", "utf8"]
    return fstype, ",".join(options)


def service_gid(settings: Settings) -> int:
    try:
        return grp.getgrnam(settings.helper_socket_group).gr_gid
    except KeyError:
        logger.warning(
            "group %r not found; removable drives are root-only", settings.helper_socket_group
        )
        return 0


def ensure_base(settings: Settings) -> Path:
    base = settings.removable_mount_dir
    if not base.exists():
        base.mkdir(parents=True, mode=0o750)
        os.chown(base, 0, service_gid(settings))
        os.chmod(base, 0o750)  # noqa: S103 - group traversal for the service user
    return base


# ---------------------------------------------------------------------------
# Events
# ---------------------------------------------------------------------------


def _record(sink: list[dict[str, Any]], action: str, **details: Any) -> None:
    event = {"action": action, "at": datetime.now(UTC).isoformat(), **details}
    with _lock:
        _events.append(event)
    sink.append(event)


def drain_events() -> list[dict[str, Any]]:
    with _lock:
        events = list(_events)
        _events.clear()
    return events


def reset_state() -> None:
    """Forget events, failed devices and statuses (tests)."""
    with _lock:
        _events.clear()
        _failed.clear()
        _status.clear()


def device_statuses() -> list[dict[str, Any]]:
    with _lock:
        return [asdict(status) for status in sorted(_status.values(), key=lambda s: s.name)]


# ---------------------------------------------------------------------------
# Reconciliation
# ---------------------------------------------------------------------------


def _mount_one(base: Path, status: DeviceStatus, gid: int, sink: list[dict[str, Any]]) -> None:
    candidate = status.candidate()
    key = candidate.uuid or candidate.device
    with _lock:
        failed = _failed.get(key)
    if failed is not None and time.monotonic() - failed[0] < _RETRY_AFTER_SECONDS:
        status.state, status.reason = "failed", failed[1]
        return
    target = mount_target(base, candidate)
    fstype, options = mount_arguments(candidate.fstype, gid)
    created = not target.exists()
    target.mkdir(mode=0o750, exist_ok=True)
    try:
        _run_checked(["mount", "-t", fstype, "-o", options, candidate.device, str(target)])
    except OperationFailedError as exc:
        if created:
            with contextlib.suppress(OSError):
                target.rmdir()
        reason = explain_mount_error(fstype, str((exc.details or {}).get("output", "")))
        with _lock:
            _failed[key] = (time.monotonic(), reason)
        status.state, status.reason = "failed", reason
        _record(sink, "failed", **asdict(candidate), mountpoint=str(target), error=reason)
        logger.warning("could not mount %s: %s", candidate.device, reason)
        return
    with _lock:
        _failed.pop(key, None)
    status.state, status.reason, status.mountpoint = "mounted", None, str(target)
    _record(sink, "mounted", **asdict(candidate), mountpoint=str(target), options=options)
    logger.info("mounted removable drive %s at %s", candidate.device, target)


def device_exists(device: str) -> bool:
    return os.path.exists(device)


def _unmount_stale(base: Path, entries: list[MountEntry], sink: list[dict[str, Any]]) -> None:
    for entry in mounts_under(base, entries):
        if not entry.source.startswith("/dev/") or device_exists(entry.source):
            continue
        try:
            # Lazy: the device is gone, so nothing can be flushed any more.
            _run_checked(["umount", "-l", entry.target])
        except OperationFailedError as exc:
            _record(sink, "failed", device=entry.source, mountpoint=entry.target, error=exc.message)
            continue
        with contextlib.suppress(OSError):
            Path(entry.target).rmdir()
        _record(
            sink,
            "unmounted",
            device=entry.source,
            mountpoint=entry.target,
            fstype=entry.fstype,
            reason="removed",
        )
        logger.info("removable drive %s was removed; unmounted %s", entry.source, entry.target)


def _remove_empty_folders(base: Path, entries: list[MountEntry]) -> None:
    mounted = {entry.target for entry in mounts_under(base, entries)}
    for child in base.iterdir():
        if child.is_dir() and not child.is_symlink() and str(child) not in mounted:
            with contextlib.suppress(OSError):
                child.rmdir()  # only succeeds when empty


def reconcile(
    settings: Settings,
    *,
    mounts_path: Path | None = None,
    fstab: Path | None = None,
    retry: bool = False,
) -> list[dict[str, Any]]:
    """Mount new removable drives and clean up removed ones; returns new events.

    ``retry`` forgets earlier mount failures, so they are tried again now
    (the Disks page's "Try again") instead of after the back-off.
    """
    mounts_path = mounts_path or PROC_MOUNTS
    fstab = fstab or FSTAB
    if retry:
        with _lock:
            _failed.clear()
    with _work_lock:
        return _reconcile(settings, mounts_path, fstab)


def _reconcile(settings: Settings, mounts_path: Path, fstab: Path) -> list[dict[str, Any]]:
    sink: list[dict[str, Any]] = []
    base = ensure_base(settings)
    _unmount_stale(base, read_mounts(mounts_path), sink)
    gid = service_gid(settings)
    stdout = _run_checked(["lsblk", "-J", "-b", "-o", LSBLK_COLUMNS])
    statuses = inspect(stdout, fstab=fstab_entries(fstab), mounts=read_mounts(mounts_path))
    for status in statuses:
        if status.state == "pending":
            _mount_one(base, status, gid, sink)
    with _lock:
        _status.clear()
        _status.update({status.device: status for status in statuses})
    _remove_empty_folders(base, read_mounts(mounts_path))
    return sink


def flush(
    settings: Settings, mountpoint: str, *, mounts_path: Path | None = None
) -> dict[str, Any]:
    """Write cached data of one auto-mounted drive to the device."""
    base = settings.removable_mount_dir
    entries = read_mounts(mounts_path or PROC_MOUNTS)
    known = {entry.target for entry in mounts_under(base, entries)}
    target = str(Path(mountpoint))
    if target not in known:
        raise ValidationError(
            "not an auto-mounted removable drive", details={"mountpoint": mountpoint}
        )
    _run_checked(["sync", "-f", target], timeout=300)
    return {"mountpoint": target, "flushed": True}


def run_loop(settings: Settings, stop: threading.Event) -> None:
    """Poll for plugged-in and removed drives until ``stop`` is set."""
    logger.info(
        "auto-mounting removable drives under %s every %ss",
        settings.removable_mount_dir,
        settings.removable_poll_seconds,
    )
    while not stop.is_set():
        try:
            reconcile(settings)
        except Exception:  # keep polling; the next pass may succeed
            logger.exception("removable drive scan failed")
        stop.wait(settings.removable_poll_seconds)


# ---------------------------------------------------------------------------
# Formatting a whole USB disk (Disks page "Format", ``disks:format``)
# ---------------------------------------------------------------------------

# MBR addresses at most 2 TiB; bigger disks get a GPT partition table.
_MBR_LIMIT_BYTES = 2 * 1024**4
_SFDISK_SCRIPTS = {
    # One partition over the whole disk, 1 MiB aligned (sfdisk's default).
    "dos": "label: dos\n,,7\n",  # 7 = exFAT / NTFS
    "gpt": "label: gpt\n,,EBD0A0A2-B9E5-4433-87C0-68B6B72699C7\n",  # Microsoft basic data
}
_PARTITION_WAIT_SECONDS = 10.0
_MD_NAME = re.compile(r"md\d+")
# udev may re-assemble an array right after it is stopped; try this often.
_STOP_ATTEMPTS = 3
_MKFS_TIMEOUT_SECONDS = 600


def holders_of(disk: str, part: str | None = None) -> list[str]:
    """Kernel devices built on top of a disk or partition (md, dm, LVM)."""
    path = SYS_BLOCK / disk / part / "holders" if part else SYS_BLOCK / disk / "holders"
    try:
        return sorted(entry.name for entry in path.iterdir())
    except OSError:
        return []


def slaves_of(md: str) -> list[str]:
    """The disks or partitions an md array is built from (kernel names)."""
    try:
        return sorted(entry.name for entry in (SYS_BLOCK / md / "slaves").iterdir())
    except OSError:
        return []


def md_holders_of(md: str) -> list[str]:
    """Kernel devices built on top of an md array (LVM, dm-crypt)."""
    try:
        return sorted(entry.name for entry in (SYS_BLOCK / md / "holders").iterdir())
    except OSError:
        return []


def has_mdadm() -> bool:
    return shutil.which("mdadm", path=SAFE_ENV["PATH"]) is not None


def active_swaps(path: Path | None = None) -> set[str]:
    try:
        lines = (path or PROC_SWAPS).read_text(encoding="utf-8").splitlines()[1:]
    except OSError:
        return set()
    return {line.split()[0] for line in lines if line.split()}


def partition_device(name: str) -> str:
    """The first partition of a disk: sdb → /dev/sdb1, mmcblk0 → /dev/mmcblk0p1."""
    return f"/dev/{name}p1" if name[-1:].isdigit() else f"/dev/{name}1"


def partition_table_for(size_bytes: int) -> str:
    return "gpt" if size_bytes >= _MBR_LIMIT_BYTES else "dos"


def format_tools() -> dict[str, bool]:
    """Which file systems this system can create."""
    return {"exfat": shutil.which("mkfs.exfat", path=SAFE_ENV["PATH"]) is not None}


def _node_mountpoints(node: dict[str, Any]) -> list[str]:
    points = [node.get("mountpoint"), *(node.get("mountpoints") or [])]
    return [str(point) for point in points if point]


def disk_facts(
    lsblk_json: str,
    name: str,
    *,
    base: Path,
    fstab: FstabArg,
    mounts: list[MountEntry],
    probe: Callable[[str], dict[str, str]] | None = None,
    holders: Callable[[str, str | None], list[str]] = holders_of,
    swaps: set[str] | None = None,
    slaves: Callable[[str], list[str]] | None = None,
    md_holders: Callable[[str], list[str]] | None = None,
    mdadm: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    """Everything the Format dialog shows about one disk, and why it can't be
    formatted (``blockers``). Only removable disks nothing else uses qualify.

    md arrays assembled from this disk alone (a disk from another NAS that the
    system's udev rules started on plug-in) are not blockers: they are listed
    in ``arrays`` and stopped by :func:`format_disk`. Anything else on top of
    the disk (LVM, dm-crypt, an array spanning other disks, a mounted array)
    still blocks."""
    probe = probe or probe_filesystem
    swaps = active_swaps() if swaps is None else swaps
    slaves = slaves or slaves_of
    md_holders = md_holders or md_holders_of
    mdadm = mdadm or has_mdadm
    device = validate_device_name(name)
    data = json.loads(lsblk_json)
    disk = next((node for node in data.get("blockdevices") or [] if node.get("name") == name), None)
    if disk is None:
        raise ValidationError(f"no such disk: {device}", details={"device": device})
    blockers: list[str] = []
    if disk.get("type") != "disk":
        blockers.append(f"{device} is not a whole disk")
    if not is_removable_disk(disk):
        blockers.append(
            f"{device} is not a USB or removable disk (internal disks can't be formatted here)"
        )
    parts = [child for child in disk.get("children") or [] if child.get("type") == "part"]
    base_prefix = str(base).rstrip("/") + "/"
    managed: list[str] = []
    partitions: list[dict[str, Any]] = []
    labels: dict[str, str | None] = {}
    # md arrays found on top of this disk: md name -> member names, lsblk node.
    md_members: dict[str, set[str]] = {}
    md_nodes: dict[str, dict[str, Any]] = {}
    # The disk itself is checked too: it may be used whole (a RAID member, a
    # mount) or, without a partition table, carry the file system itself.
    for node in [disk, *parts]:
        node_name = str(node.get("name") or "")
        try:
            node_device = validate_device_name(node_name)
        except ValueError:
            blockers.append(f"unexpected device name under {device}: {node_name!r}")
            continue
        fstype = (node.get("fstype") or "").lower()
        label = node.get("label") or None
        uuid = node.get("uuid") or None
        if not fstype and (node is not disk or not parts):
            details = probe(node_device)
            fstype = details.get("TYPE", "").lower()
            label = label or details.get("LABEL") or None
            uuid = uuid or details.get("UUID") or None
        points = set(_node_mountpoints(node))
        points.update(entry.target for entry in mounts if entry.source == node_device)
        for point in sorted(points):
            if point.startswith(base_prefix):
                managed.append(point)
            else:
                blockers.append(
                    f"{node_device} is mounted at {point} by the system; unmount it first"
                )
        labels[node_name] = label
        children = {str(child.get("name")): child for child in node.get("children") or []}
        for part_node in parts:
            children.pop(str(part_node.get("name")), None)
        users = set(holders(name, None if node is disk else node_name)) | set(children)
        arrays_here = sorted(user for user in users if _MD_NAME.fullmatch(user))
        for md in arrays_here:
            md_members.setdefault(md, set()).add(node_name)
            if md in children:
                md_nodes.setdefault(md, children[md])
        others = sorted(users - set(arrays_here))
        if others:
            blockers.append(
                f"{node_device} is in use by {', '.join(others)} (an active LVM or"
                " encrypted volume); stop it first"
            )
        if node_device in swaps:
            blockers.append(f"{node_device} is in use as swap")
        entry = fstab_match({**node, "label": label, "uuid": uuid}, fstab, mounts)
        if entry is not None:
            where = f"line {entry.line_no}: " if entry.line_no else ""
            blockers.append(
                f"{node_device} is listed in /etc/fstab ({where}{entry.spec} {entry.target});"
                " remove or comment out that line first"
            )
        if node is disk and parts:
            continue
        partitions.append(
            {
                "name": node_name,
                "device": node_device,
                "fstype": fstype or None,
                "label": label,
                "uuid": uuid,
                "size_bytes": int(node.get("size") or 0),
                "mountpoints": sorted(points),
            }
        )
    own = {name, *(str(part_node.get("name")) for part_node in parts)}
    arrays: list[dict[str, Any]] = []
    for md in sorted(md_members):
        md_device = f"/dev/{md}"
        members = sorted(set(slaves(md)) or md_members[md])
        node = md_nodes.get(md) or {"name": md}
        found: list[str] = []
        foreign = [f"/dev/{member}" for member in members if member not in own]
        if foreign:
            found.append(
                f"the RAID array {md_device} also uses {', '.join(foreign)} on another disk;"
                " it can't be stopped from here"
            )
        points = set(_node_mountpoints(node))
        points.update(entry.target for entry in mounts if entry.source == md_device)
        for point in sorted(points):
            found.append(
                f"the RAID array {md_device} on {device} is mounted at {point}; unmount it first"
            )
        if md_device in swaps:
            found.append(f"the RAID array {md_device} on {device} is in use as swap")
        entry = fstab_match(node, fstab, mounts)
        if entry is not None:
            where = f"line {entry.line_no}: " if entry.line_no else ""
            found.append(
                f"the RAID array {md_device} is listed in /etc/fstab ({where}{entry.spec}"
                f" {entry.target}); remove or comment out that line first"
            )
        above = sorted(
            set(md_holders(md)) | {str(child.get("name")) for child in node.get("children") or []}
        )
        if above:
            found.append(
                f"the RAID array {md_device} is in use by {', '.join(above)} (LVM or"
                " encryption); stop it first"
            )
        if found:
            blockers.extend(found)
            continue
        arrays.append(
            {
                "name": md,
                "device": md_device,
                "members": [f"/dev/{member}" for member in members],
                "array_name": next(
                    (labels[member] for member in members if labels.get(member)), None
                ),
            }
        )
    if arrays and not mdadm():
        blockers.append(f"mdadm is not installed, so the RAID arrays on {device} can't be stopped")
    size = int(disk.get("size") or 0)
    return {
        "name": name,
        "device": device,
        "model": (disk.get("model") or "").strip() or None,
        "serial": str(disk.get("serial") or "").strip(),
        "size_bytes": size,
        "tran": disk.get("tran"),
        "partition_table": partition_table_for(size),
        "partitions": partitions,
        "managed_mounts": sorted(set(managed)),
        "arrays": arrays,
        "blockers": list(dict.fromkeys(blockers)),
    }


def current_disk(
    settings: Settings,
    name: str,
    *,
    mounts_path: Path | None = None,
    fstab: Path | None = None,
) -> dict[str, Any]:
    stdout = _run_checked(["lsblk", "-J", "-b", "-o", LSBLK_COLUMNS])
    return disk_facts(
        stdout,
        name,
        base=settings.removable_mount_dir,
        fstab=fstab_entries(fstab or FSTAB),
        mounts=read_mounts(mounts_path or PROC_MOUNTS),
    )


def _wait_for(device: str, seconds: float = _PARTITION_WAIT_SECONDS) -> None:
    deadline = time.monotonic() + seconds
    while not device_exists(device):
        if time.monotonic() >= deadline:
            raise OperationFailedError(
                f"the new partition {device} did not appear; unplug the drive and try again",
                details={"device": device},
            )
        time.sleep(0.2)


def _stop_arrays(device: str, arrays: list[dict[str, Any]], sink: list[dict[str, Any]]) -> None:
    """Stop md arrays built from this disk alone and erase their superblocks.

    Stopping an array can make udev assemble it again from the same members
    (Ubuntu's ``64-md-raid-assembly.rules``); a member that is held again
    can't have its superblock erased, so the whole step is retried a few
    times. Once the superblocks are gone nothing re-assembles them.
    """
    if not arrays:
        return
    members = [member for array in arrays for member in array["members"]]
    stopped: set[str] = set()
    for _attempt in range(_STOP_ATTEMPTS):
        for array in arrays:
            if not (SYS_BLOCK / array["name"]).exists():
                continue
            result = _run(["mdadm", "--stop", array["device"]], timeout=60)
            if result.returncode != 0:
                output = (result.stderr or result.stdout or "").strip()
                raise OperationFailedError(
                    f"the RAID array {array['device']} on {device} could not be stopped"
                    " (something is using it)",
                    details={"device": array["device"], "output": output[-300:]},
                )
            if array["device"] not in stopped:
                stopped.add(array["device"])
                _record(
                    sink,
                    "stopped_array",
                    device=device,
                    array=array["device"],
                    name=array.get("array_name"),
                    members=array["members"],
                )
                logger.info("stopped %s on %s before formatting", array["device"], device)
        _run(["udevadm", "settle", "--timeout=10"], timeout=30)
        # --force: also succeeds on a member already erased by an earlier try.
        results = [
            _run(["mdadm", "--zero-superblock", "--force", member], timeout=60)
            for member in members
        ]
        if all(result.returncode == 0 for result in results):
            return
    raise OperationFailedError(
        f"the system keeps restarting the RAID arrays on {device}; unplug the drive,"
        " plug it in again and retry",
        details={"device": device, "arrays": [array["device"] for array in arrays]},
    )


def format_disk(
    settings: Settings,
    name: str,
    *,
    label: str,
    serial: str,
    size_bytes: int,
    mounts_path: Path | None = None,
    fstab: Path | None = None,
) -> dict[str, Any]:
    """Erase a USB disk and create one exFAT partition over all of it.

    The disk must still be the one that was previewed (same serial and size),
    removable and unused by the system. NAS-managed mounts of it are
    unmounted first; afterwards the new partition is auto-mounted.
    """
    label = validate_format_label(label)
    sink: list[dict[str, Any]] = []
    with _work_lock:
        facts = current_disk(settings, name, mounts_path=mounts_path, fstab=fstab)
        device = facts["device"]
        if facts["serial"] != serial or facts["size_bytes"] != size_bytes:
            raise OperationFailedError(
                f"the drive at {device} is not the one that was previewed; preview it again",
                details={"device": device},
            )
        if facts["blockers"]:
            raise OperationFailedError(
                f"{device} can't be formatted: " + "; ".join(facts["blockers"]),
                details={"device": device, "blockers": facts["blockers"]},
            )
        if not format_tools()["exfat"]:
            raise OperationFailedError(
                "mkfs.exfat is not installed on the NAS: run sudo apt install exfatprogs",
                details={"command": "mkfs.exfat"},
            )
        for target in facts["managed_mounts"]:
            result = _run(["umount", target])
            if result.returncode != 0:
                raise OperationFailedError(
                    "the drive is in use (files are open or a copy is running);"
                    " try again when it is idle",
                    details={"mountpoint": target, "output": (result.stderr or "").strip()[-300:]},
                )
            with contextlib.suppress(OSError):
                Path(target).rmdir()
            _record(sink, "unmounted", device=device, mountpoint=target, reason="format")
        _stop_arrays(device, facts["arrays"], sink)
        for part in facts["partitions"]:
            if part["device"] != device:
                _run_checked(["wipefs", "-a", part["device"]])
        _run_checked(["wipefs", "-a", device])
        _run_checked(
            ["sfdisk", "--wipe", "always", "--wipe-partitions", "always", device],
            input=_SFDISK_SCRIPTS[facts["partition_table"]],
            timeout=120,
        )
        partition = partition_device(name)
        _wait_for(partition)
        _run_checked(["mkfs.exfat", "-L", label, partition], timeout=_MKFS_TIMEOUT_SECONDS)
        _run_checked(["sync"], timeout=300)
        uuid = probe_filesystem(partition).get("UUID")
        with _lock:
            _failed.pop(partition, None)
        _record(
            sink,
            "formatted",
            device=device,
            partition=partition,
            fstype="exfat",
            label=label,
            uuid=uuid,
            model=facts["model"],
            serial=facts["serial"],
        )
        logger.info("formatted %s as exfat (%s)", device, label)
    mountpoint = None
    if settings.removable_automount:
        try:
            reconcile(settings, mounts_path=mounts_path, fstab=fstab)
        except Exception:  # the format worked; the next pass mounts it
            logger.exception("could not mount %s after formatting", partition)
        with _lock:
            status = _status.get(partition)
            mountpoint = status.mountpoint if status is not None else None
    return {
        "device": device,
        "partition": partition,
        "fstype": "exfat",
        "label": label,
        "uuid": uuid,
        "partition_table": facts["partition_table"],
        "mountpoint": mountpoint,
        "stopped_arrays": [array["device"] for array in facts["arrays"]],
    }
