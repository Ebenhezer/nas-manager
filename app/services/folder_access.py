"""Private and shared folders on the Files page (Phase 22).

A folder is visible to everyone who can open its location unless a
restricted ``folder_rules`` row covers it. A restricted folder (and all of
its contents) opens only for its owner, the users and groups it is shared
with (``can_edit`` decides view or edit), and admins (``files:admin``).
Restrictions nest: inside a private folder, every rule on the way down must
let the user in.

A folder the user can't open is reported as *not found*, never forbidden,
so its name does not leak. A :class:`Scope` is built per request for one
location (a NAS root or a USB drive) and answers every question the file
service asks; the public share has no rules (it has its own protection).

These rules are enforced by the web app only: Samba, SSH, backups and
remote sync jobs see every folder.
"""

from __future__ import annotations

import os
import unicodedata
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any, Literal

from sqlalchemy import false, or_, select
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.core.errors import BadRequestError, ForbiddenError, NotFoundError
from app.db.base import utcnow_naive
from app.models import Group, User, user_groups
from app.models.folder_rule import (
    LOCATION_NAS,
    LOCATION_REMOVABLE,
    FolderRule,
    FolderRuleGrant,
)

Visibility = Literal["everyone", "private", "shared"]
VISIBILITIES: tuple[str, ...] = ("everyone", "private", "shared")
ADMIN_PERMISSION = "files:admin"
MAX_GRANTS = 200


@dataclass(frozen=True)
class Viewer:
    """Who is asking: their id, their groups, and whether they see everything."""

    user_id: int | None
    group_ids: frozenset[int]
    is_admin: bool


def viewer_for(session: Session, user: User | None, permissions: frozenset[str]) -> Viewer:
    if user is None:
        return Viewer(user_id=None, group_ids=frozenset(), is_admin=False)
    groups = session.execute(
        select(user_groups.c.group_id).where(user_groups.c.user_id == user.id)
    ).scalars()
    return Viewer(
        user_id=user.id,
        group_ids=frozenset(int(g) for g in groups),
        is_admin=ADMIN_PERMISSION in permissions,
    )


@dataclass(frozen=True)
class LocationRef:
    """Where rules live: a NAS root (by path) or a USB drive (by its id)."""

    kind: str
    key: str | None
    root: Path


def location_of(settings: Settings, root: Path) -> LocationRef | None:
    """The rule location for an opened root; ``None`` for the public share."""
    resolved = root.expanduser().resolve(strict=False)
    for configured in settings.resolved_file_roots:
        if resolved == configured.resolve(strict=False):
            return LocationRef(LOCATION_NAS, str(resolved), resolved)
    if resolved.parent == settings.removable_mount_dir:
        from app.services import removable

        return LocationRef(LOCATION_REMOVABLE, removable.drive_id(resolved), resolved)
    return None


def normalize(rel: str) -> str:
    """A relative path as stored: POSIX, NFC, no ``.``/empty parts; ``""`` is the root."""
    parts = [
        unicodedata.normalize("NFC", part)
        for part in PurePosixPath(rel.replace("\\", "/")).parts
        if part not in {"", ".", "/"}
    ]
    return "/".join(parts)


def _key(rel: str) -> str:
    # Case-insensitive on purpose: USB file systems (FAT, exFAT, NTFS) open
    # "PRIVATE" for "Private", so a rule must cover both (fail closed).
    return normalize(rel).casefold()


def _inside(rel_key: str, parent_key: str) -> bool:
    return parent_key == "" or rel_key == parent_key or rel_key.startswith(parent_key + "/")


class Scope:
    """Access answers for one opened location and one viewer."""

    def __init__(
        self,
        session: Session,
        settings: Settings,
        viewer: Viewer,
        location: LocationRef | None,
    ) -> None:
        self.session = session
        self.settings = settings
        self.viewer = viewer
        self.location = location
        self._rules: list[FolderRule] | None = None
        self._by_key: dict[str, FolderRule] = {}

    # -- loading -----------------------------------------------------------

    @property
    def root(self) -> Path | None:
        return self.location.root if self.location is not None else None

    def rules(self) -> list[FolderRule]:
        if self._rules is None:
            loc = self.location
            if loc is None or loc.key is None:
                self._rules = []
            else:
                self._rules = list(
                    self.session.execute(
                        select(FolderRule).where(
                            FolderRule.location_kind == loc.kind,
                            FolderRule.location_key == loc.key,
                        )
                    ).scalars()
                )
            self._by_key = {_key(rule.path): rule for rule in self._rules}
        return self._rules

    def reload(self) -> None:
        self._rules = None

    def rule_at(self, rel: str) -> FolderRule | None:
        self.rules()
        return self._by_key.get(_key(rel))

    def rel_of(self, path: Path) -> str:
        """``path`` (already jailed by the file service) relative to the root."""
        root = self.root
        if root is None:
            return ""
        resolved = path.resolve(strict=False)
        try:
            return normalize(str(resolved.relative_to(root)))
        except ValueError:
            return normalize(str(path.relative_to(root)))

    # -- decisions ---------------------------------------------------------

    def _chain(self, rel: str) -> list[FolderRule]:
        rules = self.rules()
        if not rules:
            return []
        parts = _key(rel).split("/") if rel else []
        chain = []
        for depth in range(1, len(parts) + 1):
            rule = self._by_key.get("/".join(parts[:depth]))
            if rule is not None and rule.restricted:
                chain.append(rule)
        return chain

    def _allows(self, rule: FolderRule, *, edit: bool) -> bool:
        viewer = self.viewer
        if viewer.is_admin:
            return True
        if viewer.user_id is None:
            return False
        if rule.owner_user_id is not None and rule.owner_user_id == viewer.user_id:
            return True
        for grant in rule.grants:
            named = grant.user_id == viewer.user_id or (
                grant.group_id is not None and grant.group_id in viewer.group_ids
            )
            if named and (grant.can_edit or not edit):
                return True
        return False

    def can_read(self, rel: str) -> bool:
        return all(self._allows(rule, edit=False) for rule in self._chain(rel))

    def can_edit(self, rel: str) -> bool:
        return all(self._allows(rule, edit=True) for rule in self._chain(rel))

    def require_read(self, path: Path) -> str:
        rel = self.rel_of(path)
        if not self.can_read(rel):
            raise NotFoundError("Not found", details={"path": rel})
        return rel

    def require_edit(self, path: Path) -> str:
        rel = self.require_read(path)
        if not self.can_edit(rel):
            raise ForbiddenError(
                "You can view this folder but not change it", details={"path": rel}
            )
        return rel

    def restricted_below(self, rel: str) -> list[FolderRule]:
        """Restricted rules strictly inside ``rel``."""
        key = _key(rel)
        return [
            rule
            for rule in self.rules()
            if rule.restricted and _key(rule.path) != key and _inside(_key(rule.path), key)
        ]

    def require_subtree(self, path: Path, *, edit: bool) -> None:
        """Refuse when ``path`` holds private folders the viewer can't open
        (or, with ``edit``, can't change): copying, moving or deleting it
        would expose or destroy them."""
        rel = self.rel_of(path)
        for rule in self.restricted_below(rel):
            if not self.can_read(rule.path):
                raise ForbiddenError(
                    "This folder contains private folders you can't open",
                    details={"path": rel},
                )
            if edit and not self.can_edit(rule.path):
                raise ForbiddenError(
                    "This folder contains shared folders you can only view",
                    details={"path": rel},
                )

    def has_restricted(self, path: Path) -> bool:
        """Whether ``path`` or anything inside it is restricted."""
        rel = self.rel_of(path)
        key = _key(rel)
        return any(rule.restricted and _inside(_key(rule.path), key) for rule in self.rules())

    def prune(self, dirpath: Path, dirnames: list[str]) -> None:
        """Drop unreadable folders from an ``os.walk`` listing, in place."""
        if not self.rules():
            return
        base = self.rel_of(dirpath)
        dirnames[:] = [
            name for name in dirnames if self.can_read(f"{base}/{name}" if base else name)
        ]

    def describe(self, rel: str) -> dict[str, Any]:
        """Badge data for a folder: its own rule, if any."""
        rule = self.rule_at(rel)
        info: dict[str, Any] = {
            "access": None,
            "owner": None,
            "can_manage": self.can_manage(rel),
            "can_edit": self.can_edit(rel),
        }
        if rule is not None and rule.restricted:
            info["access"] = "shared" if rule.grants else "private"
            if rule.owner is not None:
                info["owner"] = rule.owner.display_name or rule.owner.username
        return info

    def can_manage(self, rel: str) -> bool:
        """Who may change a folder's sharing: its owner, or an admin."""
        if not rel or self.location is None or not self.can_read(rel):
            return False
        if self.viewer.is_admin:
            return True
        rule = self.rule_at(rel)
        return (
            rule is not None
            and rule.owner_user_id is not None
            and rule.owner_user_id == self.viewer.user_id
        )

    # -- outside renames ---------------------------------------------------

    def repair(self, directory: Path, children: list[Path]) -> None:
        """Re-attach rules to folders renamed outside the app (Samba, SSH).

        Only on NAS roots, where inode numbers are stable: a rule whose
        folder is gone but whose inode now sits under another name in the
        listed folder follows that folder."""
        loc = self.location
        if loc is None or loc.kind != LOCATION_NAS or not self.rules():
            return
        base = self.rel_of(directory)
        base_key = _key(base)
        candidates = [
            rule
            for rule in self.rules()
            if rule.inode is not None and _key(str(PurePosixPath(rule.path).parent)) == base_key
        ]
        if not candidates:
            return
        inodes: dict[int, Path] = {}
        for child in children:
            try:
                st = child.lstat()
            except OSError:
                continue
            if child.is_dir() and not child.is_symlink():
                inodes[st.st_ino] = child
        changed = False
        for rule in candidates:
            moved = inodes.get(int(rule.inode or 0))
            if moved is None or (loc.root / rule.path).exists():
                continue
            new_rel = normalize(f"{base}/{moved.name}" if base else moved.name)
            if self.rule_at(new_rel) is not None:
                continue
            _rewrite(self.session, loc, loc, rule.path, new_rel)
            changed = True
        if changed:
            self.session.commit()
            self.reload()


# ---------------------------------------------------------------------------
# Building scopes
# ---------------------------------------------------------------------------


def scope_for(
    session: Session,
    settings: Settings,
    *,
    user: User | None,
    permissions: frozenset[str],
    root: Path,
) -> Scope:
    return Scope(
        session, settings, viewer_for(session, user, permissions), location_of(settings, root)
    )


def system_scope(session: Session, settings: Settings, root: Path) -> Scope:
    """A scope that may do anything (worker bookkeeping)."""
    viewer = Viewer(user_id=None, group_ids=frozenset(), is_admin=True)
    return Scope(session, settings, viewer, location_of(settings, root))


# ---------------------------------------------------------------------------
# Folders shared with a user (Phase 23)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SharedFolder:
    """A folder someone shared with the user, as the Files page opens it.

    ``folder`` is the jail for every file operation; ``base`` (the NAS root
    or USB drive it is on) is where its rules live, so scopes are built on
    ``base`` and private folders inside it stay private."""

    base: Path
    folder: Path
    rel: str
    can_edit: bool
    location_kind: str
    location_label: str


def shared_with(
    session: Session, settings: Settings, user: User | None, permissions: frozenset[str]
) -> list[SharedFolder]:
    """The restricted folders ``user`` owns or is named on (directly or via
    a group), that every rule above them lets the user open. USB folders
    count only while their drive is plugged in. A folder inside another one
    in the list is left out: it is reached through the outer one."""
    viewer = viewer_for(session, user, permissions)
    if viewer.user_id is None:
        return []
    named = select(FolderRuleGrant.rule_id).where(
        or_(
            FolderRuleGrant.user_id == viewer.user_id,
            FolderRuleGrant.group_id.in_(viewer.group_ids) if viewer.group_ids else false(),
        )
    )
    rules = list(
        session.execute(
            select(FolderRule)
            .where(
                FolderRule.restricted.is_(True),
                or_(FolderRule.owner_user_id == viewer.user_id, FolderRule.id.in_(named)),
            )
            .order_by(FolderRule.id)
        ).scalars()
    )
    if not rules:
        return []
    # (kind, key) -> (base folder, label, writable)
    bases: dict[tuple[str, str], tuple[Path, str, bool]] = {}
    for root in settings.resolved_file_roots:
        resolved = root.resolve(strict=False)
        bases[(LOCATION_NAS, str(resolved))] = (resolved, f"NAS: {resolved.name or resolved}", True)
    if any(rule.location_kind == LOCATION_REMOVABLE for rule in rules):
        from app.services import removable

        for drive in removable.list_drives(settings):
            ident = removable.drive_id(drive.root)
            if ident:
                bases[(LOCATION_REMOVABLE, ident)] = (
                    Path(drive.root).resolve(strict=False),
                    f"USB: {drive.label}",
                    drive.writable,
                )
    scopes: dict[tuple[str, str], Scope] = {}
    found: list[SharedFolder] = []
    for rule in rules:
        where = (rule.location_kind, rule.location_key)
        if where not in bases:
            continue
        base, label, writable = bases[where]
        if where not in scopes:
            scopes[where] = Scope(session, settings, viewer, LocationRef(*where, base))
        scope = scopes[where]
        rel = normalize(rule.path)
        if not rel or not scope.can_read(rel):
            continue
        folder = base / rel
        # Never a symlink, nor reached through one: the folder is a jail root.
        if folder.is_symlink() or not folder.is_dir() or folder.resolve(strict=False) != folder:
            continue
        found.append(
            SharedFolder(
                base=base,
                folder=folder,
                rel=rel,
                can_edit=writable and scope.can_edit(rel),
                location_kind=rule.location_kind,
                location_label=label,
            )
        )
    found.sort(key=lambda item: (str(item.base), len(item.rel)))
    outermost: list[SharedFolder] = []
    for item in found:
        # Rules intersect, so an inner folder never allows more than its parent.
        if not any(
            other.base == item.base and _inside(_key(item.rel), _key(other.rel))
            for other in outermost
        ):
            outermost.append(item)
    outermost.sort(key=lambda item: (item.folder.name.casefold(), item.location_label))
    return outermost


def find_shared(
    session: Session,
    settings: Settings,
    user: User | None,
    permissions: frozenset[str],
    root_str: str,
) -> SharedFolder | None:
    """The folder shared with ``user`` that ``root_str`` names, if any. Only
    the user's own shared folders can match, so other paths can't be probed."""
    if not root_str:
        return None
    candidate = Path(root_str).expanduser().resolve(strict=False)
    for item in shared_with(session, settings, user, permissions):
        if item.folder == candidate:
            return item
    return None


# ---------------------------------------------------------------------------
# Changing who can see a folder
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class GrantSpec:
    user_id: int | None = None
    group_id: int | None = None
    can_edit: bool = False


def _public_folders(session: Session, settings: Settings) -> list[Path]:
    from app.services import public_locations

    found: list[Path] = []
    for feature in ("share", "upload"):
        try:
            where = public_locations.get_location(session, feature)  # type: ignore[arg-type]
            folder = public_locations._locate(settings, where, feature)  # type: ignore[arg-type]
        except Exception:  # noqa: S112 - an unconfigured feature has no folder
            continue
        if folder is not None:
            found.append(folder.resolve(strict=False))
    return found


def _refuse_public_overlap(session: Session, settings: Settings, target: Path) -> None:
    resolved = target.resolve(strict=False)
    for folder in _public_folders(session, settings):
        if resolved == folder or folder.is_relative_to(resolved) or resolved.is_relative_to(folder):
            raise BadRequestError(
                "This folder is (or holds, or is inside) the public share or upload folder,"
                " which anyone can open; it can't be made private"
            )


def _ensure_key(scope: Scope) -> LocationRef:
    loc = scope.location
    if loc is None:
        raise BadRequestError("Folders here can't be made private")
    if loc.key is not None:
        return loc
    from app.services import removable

    drive = removable.find_drive(scope.settings, str(loc.root))
    if drive is None:
        raise NotFoundError("That USB drive is no longer connected")
    try:
        key = removable.ensure_drive_id(drive)
    except BadRequestError:
        raise BadRequestError(
            "This USB drive is read-only, so its folders can't be made private"
        ) from None
    scope.location = LocationRef(loc.kind, key, loc.root)
    scope.reload()
    return scope.location


def _clean_grants(
    session: Session, grants: list[GrantSpec], owner_id: int | None
) -> list[GrantSpec]:
    if len(grants) > MAX_GRANTS:
        raise BadRequestError(f"A folder can be shared with at most {MAX_GRANTS} people or groups")
    users: dict[int, bool] = {}
    groups: dict[int, bool] = {}
    for grant in grants:
        if (grant.user_id is None) == (grant.group_id is None):
            raise BadRequestError("Each share names exactly one person or one group")
        if grant.user_id is not None:
            if grant.user_id == owner_id:
                continue
            users[grant.user_id] = users.get(grant.user_id, False) or grant.can_edit
        else:
            assert grant.group_id is not None  # noqa: S101 - checked above
            groups[grant.group_id] = groups.get(grant.group_id, False) or grant.can_edit
    if users:
        known = set(session.execute(select(User.id).where(User.id.in_(users))).scalars())
        if missing := sorted(set(users) - known):
            raise BadRequestError("Unknown user", details={"user_ids": missing})
    if groups:
        known = set(session.execute(select(Group.id).where(Group.id.in_(groups))).scalars())
        if missing := sorted(set(groups) - known):
            raise BadRequestError("Unknown group", details={"group_ids": missing})
    return [GrantSpec(user_id=uid, can_edit=edit) for uid, edit in sorted(users.items())] + [
        GrantSpec(group_id=gid, can_edit=edit) for gid, edit in sorted(groups.items())
    ]


def visibility_of(rule: FolderRule | None) -> str:
    if rule is None or not rule.restricted:
        return "everyone"
    return "shared" if rule.grants else "private"


def snapshot(rule: FolderRule | None) -> dict[str, Any]:
    """Audit-friendly view of a rule."""
    return {
        "visibility": visibility_of(rule),
        "owner_user_id": rule.owner_user_id if rule is not None else None,
        "grants": [
            {"user_id": g.user_id, "group_id": g.group_id, "can_edit": g.can_edit}
            for g in (rule.grants if rule is not None and rule.restricted else [])
        ],
    }


def set_access(
    scope: Scope,
    folder: Path,
    *,
    visibility: str,
    grants: list[GrantSpec],
    owner: User | None,
    creating: bool = False,
) -> tuple[dict[str, Any], FolderRule | None]:
    """Make ``folder`` visible to everyone, private, or shared.

    ``creating`` is the New-folder dialog: the caller becomes the owner.
    Otherwise only the folder's owner or an admin may change it. Returns the
    previous state (for the audit log) and the rule. The caller commits."""
    if visibility not in VISIBILITIES:
        raise BadRequestError("Unknown visibility", details={"visibility": visibility})
    if not folder.is_dir() or folder.is_symlink():
        raise BadRequestError("Only folders can be made private")
    rel = scope.require_read(folder)
    if not rel:
        raise BadRequestError("A whole drive or root can't be made private")
    if not creating and not scope.can_manage(rel):
        raise ForbiddenError("Only the folder's owner or an admin can change who sees it")
    if visibility != "everyone":
        _refuse_public_overlap(scope.session, scope.settings, folder)
    loc = _ensure_key(scope) if (visibility != "everyone" or creating) else scope.location
    rule = scope.rule_at(rel)
    before = snapshot(rule)
    if loc is None or loc.key is None:
        return before, rule  # everyone, and nothing was ever recorded here
    owner_id = owner.id if owner is not None else None
    if rule is None:
        if visibility == "everyone" and not creating:
            return before, None
        rule = FolderRule(
            location_kind=loc.kind,
            location_key=loc.key,
            path=rel,
            owner_user_id=owner_id,
            restricted=False,
        )
        scope.session.add(rule)
    if creating and rule.owner_user_id is None:
        rule.owner_user_id = owner_id
    cleaned = (
        _clean_grants(scope.session, grants, rule.owner_user_id) if visibility == "shared" else []
    )
    if visibility == "shared" and not cleaned:
        raise BadRequestError("Pick at least one person or group to share the folder with")
    rule.restricted = visibility != "everyone"
    rule.grants = [
        FolderRuleGrant(user_id=g.user_id, group_id=g.group_id, can_edit=g.can_edit)
        for g in cleaned
    ]
    rule.updated_at = utcnow_naive()
    if loc.kind == LOCATION_NAS:
        try:
            rule.inode = os.lstat(folder).st_ino
        except OSError:
            rule.inode = None
    scope.session.flush()
    scope.reload()
    if rule.restricted and loc.kind == LOCATION_NAS:
        _rescan_shared_galleries(scope.session, scope.settings, folder)
    return before, rule


def _rescan_shared_galleries(session: Session, settings: Settings, folder: Path) -> None:
    """Queue a rescan of shared photo libraries that overlap a folder that
    just became private, so its photos leave those galleries."""
    from app.models import MediaLibrary
    from app.models.media import LIBRARY_SHARED, SCAN_IDLE, SCAN_QUEUED
    from app.services.media import libraries

    resolved = folder.resolve(strict=False)
    for library in session.execute(
        select(MediaLibrary).where(MediaLibrary.kind == LIBRARY_SHARED)
    ).scalars():
        try:
            base = libraries.library_path(settings, library).resolve(strict=False)
        except Exception:  # noqa: S112 - a library whose folder is gone
            continue
        overlaps = resolved.is_relative_to(base) or base.is_relative_to(resolved)
        if overlaps and library.scan_state == SCAN_IDLE:
            library.scan_state = SCAN_QUEUED


def access_info(scope: Scope, folder: Path) -> dict[str, Any]:
    rel = scope.require_read(folder)
    rule = scope.rule_at(rel)
    grants: list[dict[str, Any]] = []
    if rule is not None and rule.restricted:
        user_ids = [g.user_id for g in rule.grants if g.user_id is not None]
        group_ids = [g.group_id for g in rule.grants if g.group_id is not None]
        users = {
            u.id: u
            for u in scope.session.execute(select(User).where(User.id.in_(user_ids))).scalars()
        }
        groups = {
            g.id: g
            for g in scope.session.execute(select(Group).where(Group.id.in_(group_ids))).scalars()
        }
        for grant in rule.grants:
            if grant.user_id is not None and grant.user_id in users:
                user = users[grant.user_id]
                grants.append(
                    {
                        "kind": "user",
                        "id": user.id,
                        "name": user.display_name or user.username,
                        "can_edit": grant.can_edit,
                    }
                )
            elif grant.group_id is not None and grant.group_id in groups:
                grants.append(
                    {
                        "kind": "group",
                        "id": grant.group_id,
                        "name": groups[grant.group_id].name,
                        "can_edit": grant.can_edit,
                    }
                )
    owner = rule.owner if rule is not None else None
    return {
        "path": rel,
        "visibility": visibility_of(rule),
        "owner": (owner.display_name or owner.username) if owner is not None else None,
        "owner_user_id": owner.id if owner is not None else None,
        "grants": grants,
        "can_manage": scope.can_manage(rel),
    }


# ---------------------------------------------------------------------------
# Keeping rules attached when folders move
# ---------------------------------------------------------------------------


def _rules_under(session: Session, loc: LocationRef, rel: str) -> list[FolderRule]:
    if loc.key is None:
        return []
    key = _key(rel)
    rows = session.execute(
        select(FolderRule).where(
            FolderRule.location_kind == loc.kind, FolderRule.location_key == loc.key
        )
    ).scalars()
    return [rule for rule in rows if _inside(_key(rule.path), key)]


def _mapped(rule_path: str, old: str, new: str) -> str:
    tail = normalize(rule_path)[len(normalize(old)) :].lstrip("/")
    return normalize(f"{new}/{tail}" if tail else new)


def _rewrite(session: Session, src: LocationRef, dst: LocationRef, old: str, new: str) -> None:
    for rule in _rules_under(session, src, old):
        rule.location_kind = dst.kind
        rule.location_key = dst.key or ""
        rule.path = _mapped(rule.path, old, new)
        rule.updated_at = utcnow_naive()
    session.flush()


def renamed(scope: Scope, old: str, new: str) -> None:
    """A folder was renamed inside the scope's location."""
    loc = scope.location
    if loc is None or loc.key is None:
        return
    _rewrite(scope.session, loc, loc, old, new)
    scope.reload()


def deleted(scope: Scope, rel: str) -> None:
    loc = scope.location
    if loc is None or loc.key is None:
        return
    for rule in _rules_under(scope.session, loc, rel):
        scope.session.delete(rule)
    scope.session.flush()
    scope.reload()


def clone(
    session: Session,
    settings: Settings,
    *,
    src_root: Path,
    src_rel: str,
    dst_root: Path,
    dst_rel: str,
    keep_sharing: bool,
    owner_user_id: int | None,
) -> list[str]:
    """Copy the restricted rules under a source folder to where it is being
    copied or moved, before any data arrives (so nothing is ever briefly
    public). A move keeps owner and sharing; a copy is private to whoever
    copied it. Returns the new rule paths (to clean up if nothing arrives)."""
    src = location_of(settings, src_root)
    if src is None or src.key is None:
        return []
    rules = [rule for rule in _rules_under(session, src, src_rel) if rule.restricted]
    if not rules:
        return []
    dst = location_of(settings, dst_root)
    if dst is None:
        raise BadRequestError("Private folders can't be copied into the public share")
    if dst.key is None:
        scope = system_scope(session, settings, dst_root)
        dst = _ensure_key(scope)
    created: list[str] = []
    existing = {
        _key(rule.path)
        for rule in session.execute(
            select(FolderRule).where(
                FolderRule.location_kind == dst.kind, FolderRule.location_key == dst.key
            )
        ).scalars()
    }
    for rule in rules:
        path = _mapped(rule.path, src_rel, dst_rel)
        if _key(path) in existing:
            continue
        copy = FolderRule(
            location_kind=dst.kind,
            location_key=dst.key or "",
            path=path,
            owner_user_id=rule.owner_user_id if keep_sharing else owner_user_id,
            restricted=True,
        )
        if keep_sharing:
            copy.grants = [
                FolderRuleGrant(user_id=g.user_id, group_id=g.group_id, can_edit=g.can_edit)
                for g in rule.grants
            ]
        session.add(copy)
        created.append(path)
    session.flush()
    return created


def forget(session: Session, settings: Settings, root: Path, rel: str) -> None:
    """Drop the rules under a folder that is gone (moved away or deleted)."""
    loc = location_of(settings, root)
    if loc is None or loc.key is None:
        return
    for rule in _rules_under(session, loc, rel):
        session.delete(rule)
    session.flush()


def forget_missing(session: Session, settings: Settings, root: Path, paths: list[str]) -> None:
    """Drop rules made for folders that never arrived (a failed copy)."""
    loc = location_of(settings, root)
    if loc is None or loc.key is None or not paths:
        return
    wanted = {_key(p) for p in paths}
    for rule in _rules_under(session, loc, ""):
        if _key(rule.path) in wanted and not (root / rule.path).is_dir():
            session.delete(rule)
    session.flush()
