"""Phase 22: private and shared folders on the Files page."""

from __future__ import annotations

import time
from collections.abc import Iterator
from contextlib import ExitStack
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.models import AuditEvent, FolderRule, User
from app.services import removable
from app.services.removable import RemovableDrive

from .media_helpers import create_group, create_user, user_client

API = "/api/v1/files"
MEMBER_PERMISSIONS = ["files:read", "files:write", "removable:read", "removable:write"]


@pytest.fixture
def people(app: FastAPI, admin_user: User) -> dict[str, Any]:
    """alice owns folders; bob and carol get shares; dave gets nothing."""
    from app.services.roles_service import create_role

    with app.state.db.session_factory() as session:
        create_role(
            session,
            name="member",
            description=None,
            permissions=MEMBER_PERMISSIONS,
            actor=session.merge(admin_user),
        )
        session.commit()
    users = {
        name: create_user(app, admin_user, name, roles=["member"])
        for name in ("alice", "bob", "carol", "dave")
    }
    viewer_only = create_user(app, admin_user, "victor")  # default viewer role
    editors = create_group(app, admin_user, "editors", [users["carol"].id])
    root = app.state.settings.resolved_file_roots[0]
    root.mkdir(parents=True, exist_ok=True)
    return {
        "ids": {name: user.id for name, user in users.items()} | {"victor": viewer_only.id},
        "editors": editors,
        "root": root,
    }


@pytest.fixture
def clients(app: FastAPI, people: dict[str, Any]) -> Iterator[dict[str, TestClient]]:
    with ExitStack() as stack:
        yield {
            name: stack.enter_context(user_client(app, name))
            for name in ("admin", "alice", "bob", "carol", "dave")
        }


def _root(people: dict[str, Any]) -> str:
    return str(people["root"])


def _mkdir(client: TestClient, root: str, name: str, *, path: str = "", **extra: Any) -> Any:
    return client.post(f"{API}/mkdir", json={"root": root, "path": path, "name": name, **extra})


def _names(client: TestClient, root: str, path: str = "") -> list[str]:
    response = client.get(f"{API}/list", params={"root": root, "path": path})
    assert response.status_code == 200, response.text
    return [entry["name"] for entry in response.json()["entries"]]


def _upload(client: TestClient, root: str, path: str, name: str = "a.txt") -> Any:
    return client.post(
        f"{API}/upload",
        files={"file": (name, b"hello", "text/plain")},
        data={"root": root, "path": path},
    )


def _shared_folder(clients: dict[str, TestClient], people: dict[str, Any]) -> str:
    """alice/Project: bob may view, the editors group (carol) may edit."""
    root = _root(people)
    response = _mkdir(
        clients["alice"],
        root,
        "Project",
        visibility="shared",
        grants=[
            {"user_id": people["ids"]["bob"], "can_edit": False},
            {"group_id": people["editors"], "can_edit": True},
        ],
    )
    assert response.status_code == 200, response.text
    assert response.json()["access"] == "shared"
    assert _upload(clients["alice"], root, "Project").status_code == 200
    return root


def test_private_folder_is_invisible_to_others_but_not_admins(
    clients: dict[str, TestClient], people: dict[str, Any]
) -> None:
    root = _root(people)
    created = _mkdir(clients["alice"], root, "Diary", visibility="private")
    assert created.status_code == 200, created.text
    body = created.json()
    assert body["access"] == "private" and body["can_manage"] is True
    assert _upload(clients["alice"], root, "Diary", "secret.txt").status_code == 200
    _mkdir(clients["alice"], root, "Everyone", visibility="everyone")

    assert _names(clients["alice"], root) == ["Diary", "Everyone"]
    assert _names(clients["dave"], root) == ["Everyone"]
    dave = clients["dave"]
    assert dave.get(f"{API}/list", params={"root": root, "path": "Diary"}).status_code == 404
    content = dave.get(f"{API}/content", params={"root": root, "path": "Diary/secret.txt"})
    assert content.status_code == 404
    found = dave.get(f"{API}/search", params={"root": root, "q": "secret"}).json()["matches"]
    assert found == []
    assert _upload(dave, root, "Diary").status_code == 404
    assert _mkdir(dave, root, "x", path="Diary").status_code == 404
    gone = dave.request("DELETE", API, json={"root": root, "path": "Diary", "recursive": True})
    assert gone.status_code == 404
    assert (people["root"] / "Diary" / "secret.txt").exists()

    # Admins (files:admin) see everything, with the owner named.
    entries = clients["admin"].get(f"{API}/list", params={"root": root}).json()["entries"]
    diary = next(e for e in entries if e["name"] == "Diary")
    assert diary["access"] == "private" and diary["owner"] == "alice"
    assert diary["can_manage"] is True
    search = clients["admin"].get(f"{API}/search", params={"root": root, "q": "secret"})
    assert [m["path"] for m in search.json()["matches"]] == ["Diary/secret.txt"]


def test_view_and_edit_shares_for_people_and_groups(
    app: FastAPI, admin_user: User, clients: dict[str, TestClient], people: dict[str, Any]
) -> None:
    root = _shared_folder(clients, people)
    bob, carol, dave = clients["bob"], clients["carol"], clients["dave"]
    assert "Project" in _names(bob, root)
    listing = bob.get(f"{API}/list", params={"root": root, "path": "Project"}).json()
    assert listing["can_edit"] is False and listing["access"] == "shared"
    assert bob.get(f"{API}/content", params={"root": root, "path": "Project/a.txt"}).content == (
        b"hello"
    )
    assert _upload(bob, root, "Project", "b.txt").status_code == 403
    rename = bob.patch(
        f"{API}/rename", json={"root": root, "path": "Project/a.txt", "new_name": "z.txt"}
    )
    assert rename.status_code == 403
    assert _upload(carol, root, "Project", "c.txt").status_code == 200
    assert "Project" not in _names(dave, root)

    # Group access follows membership.
    from app.services.groups_service import replace_members

    with app.state.db.session_factory() as session:
        from app.models import Group

        group = session.get(Group, people["editors"])
        assert group is not None
        replace_members(
            session, group, user_ids=[people["ids"]["dave"]], actor=session.merge(admin_user)
        )
    assert "Project" in _names(dave, root)
    assert "Project" not in _names(carol, root)

    # Only the owner (or an admin) may change who sees it.
    update = {"root": root, "path": "Project", "visibility": "private"}
    assert bob.put(f"{API}/access", json=update).status_code == 403
    info = clients["alice"].get(f"{API}/access", params={"root": root, "path": "Project"}).json()
    assert info["visibility"] == "shared" and info["can_manage"] is True
    assert {(g["kind"], g["name"], g["can_edit"]) for g in info["grants"]} == {
        ("user", "bob", False),
        ("group", "editors", True),
    }
    changed = clients["alice"].put(f"{API}/access", json=update)
    assert changed.status_code == 200 and changed.json()["visibility"] == "private"
    assert "Project" not in _names(bob, root)
    opened = clients["alice"].put(f"{API}/access", json={**update, "visibility": "everyone"}).json()
    assert opened["visibility"] == "everyone"
    assert "Project" in _names(bob, root)
    assert _upload(bob, root, "Project", "d.txt").status_code == 200

    with app.state.db.session_factory() as session:
        events = (
            session.execute(select(AuditEvent).where(AuditEvent.event == "file.access_changed"))
            .scalars()
            .all()
        )
    assert [e.details["after"]["visibility"] for e in events] == ["private", "everyone"]
    assert events[0].details["before"]["visibility"] == "shared"


def test_restricting_a_folder_nobody_owns_needs_an_admin(
    clients: dict[str, TestClient], people: dict[str, Any]
) -> None:
    root = _root(people)
    (people["root"] / "Old").mkdir()
    update = {"root": root, "path": "Old", "visibility": "private"}
    assert clients["alice"].put(f"{API}/access", json=update).status_code == 403
    # Made without a visibility (e.g. a folder upload): no owner either.
    _mkdir(clients["alice"], root, "Upload")
    assert (
        clients["alice"].put(f"{API}/access", json={**update, "path": "Upload"}).status_code == 403
    )
    # Made through the dialog: the creator owns it, even when it is public.
    _mkdir(clients["alice"], root, "Mine", visibility="everyone")
    assert clients["alice"].put(f"{API}/access", json={**update, "path": "Mine"}).status_code == 200
    assert clients["admin"].put(f"{API}/access", json=update).status_code == 200
    assert "Old" not in _names(clients["alice"], root)
    assert "Old" in _names(clients["admin"], root)


def test_nested_rules_intersect(clients: dict[str, TestClient], people: dict[str, Any]) -> None:
    root = _shared_folder(clients, people)
    # carol (editor) makes a private folder inside alice's shared folder.
    inner = _mkdir(clients["carol"], root, "Inner", path="Project", visibility="private")
    assert inner.status_code == 200, inner.text
    assert _names(clients["carol"], root, "Project") == ["Inner", "a.txt"]
    assert _names(clients["bob"], root, "Project") == ["a.txt"]
    assert _names(clients["alice"], root, "Project") == ["a.txt"]
    # alice can't delete her folder while it holds carol's private folder.
    gone = clients["alice"].request(
        "DELETE", API, json={"root": root, "path": "Project", "recursive": True}
    )
    assert gone.status_code == 403
    assert (people["root"] / "Project" / "Inner").is_dir()


def test_rename_and_delete_keep_rules_in_step(
    app: FastAPI, clients: dict[str, TestClient], people: dict[str, Any]
) -> None:
    root = _root(people)
    _mkdir(clients["alice"], root, "Diary", visibility="private")
    renamed = clients["alice"].patch(
        f"{API}/rename", json={"root": root, "path": "Diary", "new_name": "Journal"}
    )
    assert renamed.status_code == 200
    assert _names(clients["dave"], root) == []
    assert _names(clients["alice"], root) == ["Journal"]

    # Renamed outside the app (Samba, SSH): the inode brings the rule along.
    (people["root"] / "Journal").rename(people["root"] / "Notes")
    assert _names(clients["alice"], root) == ["Notes"]
    assert _names(clients["dave"], root) == []

    deleted = clients["alice"].request(
        "DELETE", API, json={"root": root, "path": "Notes", "recursive": True}
    )
    assert deleted.status_code == 204
    with app.state.db.session_factory() as session:
        assert session.execute(select(FolderRule)).scalars().all() == []
    # A new folder with the old name is not private.
    (people["root"] / "Notes").mkdir()
    assert _names(clients["dave"], root) == ["Notes"]


def test_case_variants_are_covered_too(
    clients: dict[str, TestClient], people: dict[str, Any]
) -> None:
    """On FAT/exFAT "DIARY" opens "Diary"; the rule must cover it (fail closed)."""
    root = _root(people)
    _mkdir(clients["alice"], root, "Diary", visibility="private")
    (people["root"] / "DIARY").mkdir()
    assert _names(clients["dave"], root) == []
    listing = clients["dave"].get(f"{API}/list", params={"root": root, "path": "diary/../DIARY"})
    assert listing.status_code == 404


def _wait(client: TestClient, transfer_id: int) -> dict[str, Any]:
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        body = client.get(f"{API}/transfers/{transfer_id}").json()
        if body["state"] not in ("queued", "running"):
            return body
        time.sleep(0.05)
    raise AssertionError(body)


def test_copy_and_move_carry_the_rules(
    clients: dict[str, TestClient], people: dict[str, Any]
) -> None:
    root = _shared_folder(clients, people)
    (people["root"] / "Dest").mkdir()
    alice, bob, dave = clients["alice"], clients["bob"], clients["dave"]

    # dave can't copy what he can't see; bob may copy but not move.
    source = [{"root": root, "path": "Project"}]
    payload = {"sources": source, "dest_root": root, "dest_path": "Dest", "mode": "copy"}
    assert dave.post(f"{API}/transfers", json=payload).status_code == 404
    assert bob.post(f"{API}/transfers", json={**payload, "mode": "move"}).status_code == 403

    # A copy is private to whoever made it.
    copy = bob.post(f"{API}/transfers", json=payload)
    assert copy.status_code == 202, copy.text
    assert _wait(bob, copy.json()["id"])["state"] == "done"
    assert _names(bob, root, "Dest") == ["Project"]
    assert _names(alice, root, "Dest") == []
    assert _names(dave, root, "Dest") == []
    info = bob.get(f"{API}/access", params={"root": root, "path": "Dest/Project"}).json()
    assert info["visibility"] == "private" and info["owner"] == "bob"

    # A second copy would be merged into bob's private copy: refused.
    again = alice.post(f"{API}/transfers", json=payload)
    assert again.status_code == 409
    assert sorted(_names(bob, root, "Dest/Project")) == ["a.txt"]

    # A move keeps owner and sharing.
    (people["root"] / "Elsewhere").mkdir()
    moved = alice.post(
        f"{API}/transfers",
        json={"sources": source, "dest_root": root, "dest_path": "Elsewhere", "mode": "move"},
    )
    assert moved.status_code == 202, moved.text
    assert _wait(alice, moved.json()["id"])["state"] == "done"
    assert not (people["root"] / "Project").exists()
    assert _names(bob, root, "Elsewhere") == ["Project"]
    assert _names(dave, root, "Elsewhere") == []
    info = alice.get(f"{API}/access", params={"root": root, "path": "Elsewhere/Project"}).json()
    assert info["visibility"] == "shared" and info["owner"] == "alice"


@pytest.fixture
def usb(app: FastAPI, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    base = tmp_path / "usb-mounts"
    stick = base / "STICK"
    stick.mkdir(parents=True)
    object.__setattr__(app.state.settings, "removable_mount_dir", base)
    state: dict[str, Any] = {"root": stick, "writable": True}

    def fake_list(settings: object, **_: object) -> list[RemovableDrive]:
        return [
            RemovableDrive(
                root=str(state["root"]),
                label=state["root"].name,
                device="/dev/sdz1",
                fstype="exfat",
                total_bytes=8 * 1024**3,
                free_bytes=4 * 1024**3,
                writable=state["writable"],
            )
        ]

    monkeypatch.setattr(removable, "list_drives", fake_list)
    return state


def test_usb_drive_rules_follow_the_drive(
    clients: dict[str, TestClient], people: dict[str, Any], usb: dict[str, Any]
) -> None:
    stick = str(usb["root"])
    created = _mkdir(clients["alice"], stick, "Private", visibility="private")
    assert created.status_code == 200, created.text
    assert removable.drive_id(usb["root"]) is not None
    assert _names(clients["dave"], stick) == []
    # Mounted under another name next time: the rule still applies.
    moved = usb["root"].parent / "STICK1"
    usb["root"].rename(moved)
    usb["root"] = moved
    assert _names(clients["dave"], str(moved)) == []
    assert _names(clients["alice"], str(moved)) == ["Private"]


def test_read_only_usb_drive_cant_hold_private_folders(
    clients: dict[str, TestClient], people: dict[str, Any], usb: dict[str, Any]
) -> None:
    (usb["root"] / "Folder").mkdir()
    usb["writable"] = False
    response = clients["admin"].put(
        f"{API}/access",
        json={"root": str(usb["root"]), "path": "Folder", "visibility": "private"},
    )
    assert response.status_code == 400
    assert "read-only" in response.json()["error"]["message"]


def test_public_share_folders_cant_be_private(
    app: FastAPI, admin_user: User, clients: dict[str, TestClient], people: dict[str, Any]
) -> None:
    from app.services import public_locations

    (people["root"] / "Club" / "Public").mkdir(parents=True)
    with app.state.db.session_factory() as session:
        public_locations.set_location(
            session,
            app.state.settings,
            "share",
            kind=public_locations.KIND_NAS,
            actor=session.merge(admin_user),
            root=_root(people),
            path="Club/Public",
        )
    for path in ("Club", "Club/Public"):
        response = clients["admin"].put(
            f"{API}/access", json={"root": _root(people), "path": path, "visibility": "private"}
        )
        assert response.status_code == 400, path
        assert "public share" in response.json()["error"]["message"]
    (people["root"] / "Club" / "Public" / "Inner").mkdir()
    inner = _mkdir(
        clients["alice"], _root(people), "Mine", path="Club/Public", visibility="private"
    )
    assert inner.status_code == 400
    assert not (people["root"] / "Club" / "Public" / "Mine").exists()


def test_failed_visibility_leaves_no_public_folder(
    clients: dict[str, TestClient], people: dict[str, Any]
) -> None:
    root = _root(people)
    response = _mkdir(
        clients["alice"], root, "Team", visibility="shared", grants=[{"user_id": 99999}]
    )
    assert response.status_code == 400
    assert not (people["root"] / "Team").exists()
    empty = _mkdir(clients["alice"], root, "Team", visibility="shared", grants=[])
    assert empty.status_code == 400
    assert not (people["root"] / "Team").exists()


def test_sync_changes_leave_out_private_folders(
    clients: dict[str, TestClient], people: dict[str, Any]
) -> None:
    root = _root(people)
    dave = clients["dave"]
    cursor = dave.get("/api/v1/sync/cursor").json()["cursor"]
    _mkdir(clients["alice"], root, "Diary", visibility="private")
    _upload(clients["alice"], root, "Diary", "secret.txt")
    _mkdir(clients["alice"], root, "Open", visibility="everyone")
    seen = dave.get("/api/v1/sync/changes", params={"root": root, "cursor": cursor}).json()
    assert [c["path"] for c in seen["changes"]] == ["Open"]
    alice = (
        clients["alice"].get("/api/v1/sync/changes", params={"root": root, "cursor": cursor}).json()
    )
    assert [c["path"] for c in alice["changes"]] == ["Diary", "Diary/secret.txt", "Open"]


def test_resumable_uploads_respect_private_folders(
    clients: dict[str, TestClient], people: dict[str, Any]
) -> None:
    root = _root(people)
    _mkdir(clients["alice"], root, "Diary", visibility="private")
    response = clients["dave"].post(
        "/api/v1/uploads",
        json={"target": "files", "filename": "x.txt", "size": 3, "root": root, "path": "Diary"},
    )
    assert response.status_code == 404
    ok = clients["alice"].post(
        "/api/v1/uploads",
        json={"target": "files", "filename": "x.txt", "size": 3, "root": root, "path": "Diary"},
    )
    assert ok.status_code == 201, ok.text


def test_share_targets_list_names_only(
    clients: dict[str, TestClient], people: dict[str, Any]
) -> None:
    body = clients["alice"].get(f"{API}/share-targets").json()
    names = {u["username"]: u for u in body["users"]}
    assert "alice" not in names and {"bob", "carol", "dave", "victor"} <= set(names)
    assert names["victor"]["can_use_files"] is True  # files:shared (Phase 23)
    assert names["bob"]["can_use_files"] is True
    assert all("email" not in u for u in body["users"])
    assert [g["name"] for g in body["groups"]] == ["editors"]


def test_deleted_owner_leaves_the_folder_to_admins(
    app: FastAPI, admin_user: User, clients: dict[str, TestClient], people: dict[str, Any]
) -> None:
    root = _root(people)
    _mkdir(clients["alice"], root, "Diary", visibility="private")
    from app.services.users_service import delete_user

    with app.state.db.session_factory() as session:
        alice = session.get(User, people["ids"]["alice"])
        assert alice is not None
        delete_user(session, alice, actor=session.merge(admin_user))
    assert _names(clients["bob"], root) == []
    entries = clients["admin"].get(f"{API}/list", params={"root": root}).json()["entries"]
    assert entries[0]["access"] == "private" and entries[0]["owner"] is None


def test_private_folders_stay_out_of_shared_galleries(
    app: FastAPI, admin_user: User, clients: dict[str, TestClient], people: dict[str, Any]
) -> None:
    from app.models import MediaItem
    from app.models.media import SCAN_QUEUED
    from app.services.media import folders, indexer, libraries

    from .media_helpers import write_jpeg

    root = _root(people)
    write_jpeg(people["root"] / "Photos" / "Trip" / "beach.jpg")
    write_jpeg(people["root"] / "Photos" / "Trip" / "dune.jpg", color=(10, 200, 10))
    settings = app.state.settings
    with app.state.db.session_factory() as session:
        library = libraries.create_shared_library(
            session,
            settings,
            name="Family",
            root=root,
            path="Photos",
            include_videos=False,
            enabled=True,
            group_ids=[],
            actor=session.merge(admin_user),
        )
        indexer.scan_library(session, settings, library)
        assert session.execute(select(MediaItem.rel_path)).scalars().all() != []
        library_id = library.id

    made = clients["admin"].put(
        f"{API}/access", json={"root": root, "path": "Photos/Trip", "visibility": "private"}
    )
    assert made.status_code == 200, made.text
    with app.state.db.session_factory() as session:
        library = session.get(libraries.MediaLibrary, library_id)
        assert library is not None
        assert library.scan_state == SCAN_QUEUED
        library.scan_state = "idle"
        indexer.scan_library(session, settings, library)
        assert session.execute(select(MediaItem.rel_path)).scalars().all() == []
        assert folders.list_folders(session, settings, library, "") == []
