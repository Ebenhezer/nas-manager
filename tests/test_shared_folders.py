"""Phase 23: folders shared with a user, opened on their own (``files:shared``).

An admin creates a folder on a NAS root or a USB drive and shares it with a
viewer, who has no access to the rest of that root or drive. The viewer sees
it under "Shared with me" and manages any kind of file inside it, as far as
the grant allows.
"""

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

from app.models import AuditEvent, FileChange, FolderRule, User
from app.services import removable
from app.services.removable import RemovableDrive

from .media_helpers import create_group, create_user, user_client

API = "/api/v1/files"


@pytest.fixture
def people(app: FastAPI, admin_user: User) -> dict[str, Any]:
    """vera and walt are plain viewers; nina has a role without files:shared."""
    from app.services.roles_service import create_role

    with app.state.db.session_factory() as session:
        create_role(
            session,
            name="basic",
            description=None,
            permissions=["dashboard:read"],
            actor=session.merge(admin_user),
        )
        session.commit()
    vera = create_user(app, admin_user, "vera")
    walt = create_user(app, admin_user, "walt")
    nina = create_user(app, admin_user, "nina", roles=["basic"])
    root = app.state.settings.resolved_file_roots[0]
    root.mkdir(parents=True, exist_ok=True)
    return {"ids": {"vera": vera.id, "walt": walt.id, "nina": nina.id}, "root": root}


@pytest.fixture
def clients(app: FastAPI, people: dict[str, Any]) -> Iterator[dict[str, TestClient]]:
    with ExitStack() as stack:
        yield {
            name: stack.enter_context(user_client(app, name))
            for name in ("admin", "vera", "walt", "nina")
        }


def _share(
    admin: TestClient, root: str, name: str, grants: list[dict[str, Any]], *, path: str = ""
) -> Path:
    response = admin.post(
        f"{API}/mkdir",
        json={"root": root, "path": path, "name": name, "visibility": "shared", "grants": grants},
    )
    assert response.status_code == 200, response.text
    return Path(root) / path / name


def _locations(client: TestClient) -> list[dict[str, Any]]:
    response = client.get(f"{API}/locations")
    assert response.status_code == 200, response.text
    return response.json()


def _names(client: TestClient, root: str, path: str = "") -> list[str]:
    response = client.get(f"{API}/list", params={"root": root, "path": path})
    assert response.status_code == 200, response.text
    return [entry["name"] for entry in response.json()["entries"]]


def _upload(client: TestClient, root: str, path: str, name: str, data: bytes = b"%PDF-1.7") -> Any:
    return client.post(
        f"{API}/upload",
        files={"file": (name, data, "application/octet-stream")},
        data={"root": root, "path": path},
    )


def _wait(client: TestClient, transfer_id: int) -> dict[str, Any]:
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        body = client.get(f"{API}/transfers/{transfer_id}").json()
        if body["state"] not in ("queued", "running"):
            return body
        time.sleep(0.05)
    raise AssertionError(body)


# ---------------------------------------------------------------------------
# Roles and the page
# ---------------------------------------------------------------------------


def test_viewer_role_carries_files_shared() -> None:
    from app.core.permissions import ROLE_DEFAULT_PERMISSIONS

    for role in ("admin", "operator", "viewer"):
        assert "files:shared" in ROLE_DEFAULT_PERMISSIONS[role]


def test_viewer_without_shares_sees_an_empty_files_page(
    clients: dict[str, TestClient], people: dict[str, Any]
) -> None:
    vera = clients["vera"]
    assert _locations(vera) == []
    page = vera.get("/files")
    assert page.status_code == 200
    assert 'data-can-open-shared="true"' in page.text
    assert 'href="/files"' in vera.get("/").text
    # The NAS root itself stays closed.
    listing = vera.get(f"{API}/list", params={"root": str(people["root"]), "path": ""})
    assert listing.status_code == 403
    assert clients["nina"].get("/files").status_code in (401, 403)


# ---------------------------------------------------------------------------
# Managing files inside a shared folder
# ---------------------------------------------------------------------------


def test_viewer_manages_any_file_in_a_folder_shared_for_editing(
    app: FastAPI, clients: dict[str, TestClient], people: dict[str, Any]
) -> None:
    root = str(people["root"])
    folder = _share(
        clients["admin"], root, "vera", [{"user_id": people["ids"]["vera"], "can_edit": True}]
    )
    (people["root"] / "other").mkdir()
    (people["root"] / "other" / "secret.txt").write_text("no")

    vera = clients["vera"]
    [loc] = _locations(vera)
    assert loc["kind"] == "shared" and loc["root"] == str(folder)
    assert loc["label"] == "vera" and loc["writable"] is True
    assert loc["where"] == f"NAS: {people['root'].name}"
    shared = loc["root"]

    assert _upload(vera, shared, "", "report.pdf").status_code == 200
    assert _upload(vera, shared, "", "notes.docx", b"PK").status_code == 200
    assert (
        vera.post(f"{API}/mkdir", json={"root": shared, "path": "", "name": "Taxes"}).status_code
        == 200
    )
    assert _upload(vera, shared, "Taxes", "2026.xlsx").status_code == 200
    renamed = vera.patch(
        f"{API}/rename", json={"root": shared, "path": "notes.docx", "new_name": "cv.docx"}
    )
    assert renamed.status_code == 200, renamed.text
    assert _names(vera, shared) == ["Taxes", "cv.docx", "report.pdf"]
    content = vera.get(f"{API}/content", params={"root": shared, "path": "report.pdf"})
    assert content.status_code == 200 and content.content == b"%PDF-1.7"
    found = vera.get(f"{API}/search", params={"root": shared, "q": "2026"}).json()["matches"]
    assert [m["path"] for m in found] == ["Taxes/2026.xlsx"]
    gone = vera.request("DELETE", API, json={"root": shared, "path": "cv.docx", "recursive": False})
    assert gone.status_code == 204
    assert sorted(p.name for p in folder.iterdir()) == ["Taxes", "report.pdf"]

    with app.state.db.session_factory() as session:
        events = set(
            session.execute(
                select(AuditEvent.event).where(AuditEvent.actor_user_id == people["ids"]["vera"])
            ).scalars()
        )
    assert {"file.uploaded", "file.renamed", "file.deleted", "file.downloaded"} <= events


def test_view_only_share_reads_but_never_writes(
    clients: dict[str, TestClient], people: dict[str, Any]
) -> None:
    root = str(people["root"])
    folder = _share(
        clients["admin"], root, "Manuals", [{"user_id": people["ids"]["vera"], "can_edit": False}]
    )
    (folder / "tv.pdf").write_bytes(b"manual")

    vera = clients["vera"]
    [loc] = _locations(vera)
    assert loc["writable"] is False
    shared = loc["root"]
    assert _names(vera, shared) == ["tv.pdf"]
    assert vera.get(f"{API}/content", params={"root": shared, "path": "tv.pdf"}).status_code == 200
    assert _upload(vera, shared, "", "x.pdf").status_code == 403
    assert (
        vera.post(f"{API}/mkdir", json={"root": shared, "path": "", "name": "x"}).status_code == 403
    )
    rename = vera.patch(f"{API}/rename", json={"root": shared, "path": "tv.pdf", "new_name": "y"})
    assert rename.status_code == 403
    delete = vera.request(
        "DELETE", API, json={"root": shared, "path": "tv.pdf", "recursive": False}
    )
    assert delete.status_code == 403
    assert (folder / "tv.pdf").exists()


def test_the_folder_is_a_jail(clients: dict[str, TestClient], people: dict[str, Any]) -> None:
    root = str(people["root"])
    vera_id, walt_id = people["ids"]["vera"], people["ids"]["walt"]
    folder = _share(clients["admin"], root, "vera", [{"user_id": vera_id, "can_edit": True}])
    walts = _share(clients["admin"], root, "walt", [{"user_id": walt_id, "can_edit": True}])
    (people["root"] / "open").mkdir()  # visible to everyone with files:read
    (people["root"] / "open" / "a.txt").write_text("a")
    (folder / "escape").symlink_to(people["root"] / "open")

    vera, shared = clients["vera"], str(folder)
    assert [loc["root"] for loc in _locations(vera)] == [shared]
    assert vera.get(f"{API}/list", params={"root": shared, "path": "../open"}).status_code == 400
    assert vera.get(f"{API}/list", params={"root": shared, "path": "escape"}).status_code == 400
    bad = vera.get(f"{API}/content", params={"root": shared, "path": "../open/a.txt"})
    assert bad.status_code == 400
    # Other folders, shared with someone else or with nobody, are not roots for her.
    for other in (str(walts), str(people["root"] / "open"), root):
        assert vera.get(f"{API}/list", params={"root": other, "path": ""}).status_code == 403
        assert _upload(vera, other, "", "x.pdf").status_code == 403
    # The shared folder itself can't be renamed, deleted or moved away.
    renamed = vera.patch(f"{API}/rename", json={"root": shared, "path": "", "new_name": "mine"})
    assert renamed.status_code == 400
    deleted = vera.request("DELETE", API, json={"root": shared, "path": "", "recursive": True})
    assert deleted.status_code == 400
    moved = vera.post(
        f"{API}/transfers",
        json={
            "sources": [{"root": shared, "path": "."}],
            "dest_root": shared,
            "dest_path": "",
            "mode": "move",
        },
    )
    assert moved.status_code == 400
    assert folder.is_dir()


def test_private_folders_inside_stay_private(
    app: FastAPI, admin_user: User, clients: dict[str, TestClient], people: dict[str, Any]
) -> None:
    root = str(people["root"])
    vera_id, walt_id = people["ids"]["vera"], people["ids"]["walt"]
    folder = _share(
        clients["admin"],
        root,
        "Family",
        [{"user_id": vera_id, "can_edit": True}, {"user_id": walt_id, "can_edit": True}],
    )
    walt, vera, shared = clients["walt"], clients["vera"], str(folder)
    made = walt.post(
        f"{API}/mkdir",
        json={"root": shared, "path": "", "name": "Walt only", "visibility": "private"},
    )
    assert made.status_code == 200, made.text
    assert _upload(walt, shared, "Walt only", "diary.pdf").status_code == 200

    assert _names(walt, shared) == ["Walt only"]
    assert _names(vera, shared) == []
    hidden = vera.get(f"{API}/list", params={"root": shared, "path": "Walt only"})
    assert hidden.status_code == 404
    assert vera.get(f"{API}/search", params={"root": shared, "q": "diary"}).json()["matches"] == []
    # Deleting the parent would destroy walt's private folder: refused (it's
    # her own shared folder root, so try a folder that holds it instead).
    assert (
        vera.post(f"{API}/mkdir", json={"root": shared, "path": "", "name": "Box"}).status_code
        == 200
    )
    moved = walt.post(
        f"{API}/transfers",
        json={
            "sources": [{"root": shared, "path": "Walt only"}],
            "dest_root": shared,
            "dest_path": "Box",
            "mode": "move",
        },
    )
    assert _wait(walt, moved.json()["id"])["state"] == "done"
    assert _names(vera, shared, "Box") == []
    refused = vera.request("DELETE", API, json={"root": shared, "path": "Box", "recursive": True})
    assert refused.status_code == 403
    assert (folder / "Box" / "Walt only" / "diary.pdf").exists()
    # The move kept walt's rule (it lives on the NAS root, at the new path).
    with app.state.db.session_factory() as session:
        paths = set(session.execute(select(FolderRule.path)).scalars())
    assert "Family/Box/Walt only" in paths and "Family/Walt only" not in paths


def test_group_grants_and_revocation(
    app: FastAPI, admin_user: User, clients: dict[str, TestClient], people: dict[str, Any]
) -> None:
    root = str(people["root"])
    group = create_group(app, admin_user, "family", [people["ids"]["walt"]])
    folder = _share(clients["admin"], root, "Photos", [{"group_id": group, "can_edit": True}])
    walt = clients["walt"]
    assert [loc["root"] for loc in _locations(walt)] == [str(folder)]
    assert _locations(clients["vera"]) == []

    # Without files:shared the grant alone opens nothing.
    _share(clients["admin"], root, "Nina", [{"user_id": people["ids"]["nina"], "can_edit": True}])
    nina_root = str(people["root"] / "Nina")
    assert clients["nina"].get(f"{API}/locations").status_code == 403
    assert clients["nina"].get(f"{API}/list", params={"root": nina_root}).status_code == 403

    # Making the folder private again takes it away.
    changed = clients["admin"].put(
        f"{API}/access",
        json={"root": root, "path": "Photos", "visibility": "private", "grants": []},
    )
    assert changed.status_code == 200, changed.text
    assert _locations(walt) == []
    assert walt.get(f"{API}/list", params={"root": str(folder)}).status_code == 403


def test_nested_shares_are_listed_once(
    clients: dict[str, TestClient], people: dict[str, Any]
) -> None:
    root = str(people["root"])
    vera_id = people["ids"]["vera"]
    outer = _share(clients["admin"], root, "Outer", [{"user_id": vera_id, "can_edit": True}])
    _share(clients["admin"], root, "Inner", [{"user_id": vera_id, "can_edit": True}], path="Outer")
    assert [loc["root"] for loc in _locations(clients["vera"])] == [str(outer)]

    # Rules intersect: an "edit" share inside a view-only one is still view-only.
    ro = _share(clients["admin"], root, "Read", [{"user_id": vera_id, "can_edit": False}])
    _share(clients["admin"], root, "Write", [{"user_id": vera_id, "can_edit": True}], path="Read")
    listed = {loc["root"]: loc["writable"] for loc in _locations(clients["vera"])}
    assert listed == {str(outer): True, str(ro): False}
    assert _upload(clients["vera"], str(ro), "Write", "no.pdf").status_code == 403


def test_users_who_open_the_root_get_no_duplicate(
    clients: dict[str, TestClient], people: dict[str, Any]
) -> None:
    """The admin is named on a share but opens the NAS root anyway."""
    root = str(people["root"])
    walt = _share(
        clients["admin"], root, "walt", [{"user_id": people["ids"]["walt"], "can_edit": True}]
    )
    shared_back = clients["walt"].post(
        f"{API}/mkdir",
        json={
            "root": str(walt),
            "path": "",
            "name": "For vera",
            "visibility": "shared",
            "grants": [{"user_id": people["ids"]["vera"], "can_edit": False}],
        },
    )
    assert shared_back.status_code == 200, shared_back.text
    kinds = [loc["kind"] for loc in _locations(clients["admin"])]
    assert "nas" in kinds and "shared" not in kinds  # the admin owns "walt"
    # Rules nest: walt's folder is closed to vera, so a share inside it
    # doesn't reach her (every rule on the way down must let her in).
    assert _locations(clients["vera"]) == []


# ---------------------------------------------------------------------------
# Copy/move, sync journal, share targets
# ---------------------------------------------------------------------------


def test_copy_between_two_shared_folders(
    clients: dict[str, TestClient], people: dict[str, Any]
) -> None:
    root = str(people["root"])
    vera_id = people["ids"]["vera"]
    inbox = _share(clients["admin"], root, "Inbox", [{"user_id": vera_id, "can_edit": False}])
    mine = _share(clients["admin"], root, "Mine", [{"user_id": vera_id, "can_edit": True}])
    (inbox / "letter.pdf").write_bytes(b"letter")

    vera = clients["vera"]
    payload = {
        "sources": [{"root": str(inbox), "path": "letter.pdf"}],
        "dest_root": str(mine),
        "dest_path": "",
        "mode": "copy",
    }
    copy = vera.post(f"{API}/transfers", json=payload)
    assert copy.status_code == 202, copy.text
    assert _wait(vera, copy.json()["id"])["state"] == "done"
    assert (mine / "letter.pdf").read_bytes() == b"letter"
    # A move out of a view-only folder is refused.
    move = vera.post(f"{API}/transfers", json={**payload, "mode": "move"})
    assert move.status_code == 403
    # Into a folder she can only view: refused.
    back = vera.post(
        f"{API}/transfers",
        json={
            "sources": [{"root": str(mine), "path": "letter.pdf"}],
            "dest_root": str(inbox),
            "dest_path": "",
            "mode": "copy",
        },
    )
    assert back.status_code == 403


def test_changes_reach_the_sync_journal_under_the_nas_root(
    app: FastAPI, clients: dict[str, TestClient], people: dict[str, Any]
) -> None:
    root = str(people["root"])
    folder = _share(
        clients["admin"], root, "vera", [{"user_id": people["ids"]["vera"], "can_edit": True}]
    )
    vera, shared = clients["vera"], str(folder)
    assert _upload(vera, shared, "", "a.pdf").status_code == 200
    assert (
        vera.post(f"{API}/mkdir", json={"root": shared, "path": "", "name": "Sub"}).status_code
        == 200
    )
    vera.patch(f"{API}/rename", json={"root": shared, "path": "a.pdf", "new_name": "b.pdf"})
    vera.request("DELETE", API, json={"root": shared, "path": "b.pdf", "recursive": False})
    with app.state.db.session_factory() as session:
        rows = session.execute(
            select(FileChange.root, FileChange.path, FileChange.old_path, FileChange.kind).where(
                FileChange.actor_user_id == people["ids"]["vera"]
            )
        ).all()
    assert [tuple(r) for r in rows] == [
        (str(people["root"]), "vera/a.pdf", None, "created"),
        (str(people["root"]), "vera/Sub", None, "created"),
        (str(people["root"]), "vera/b.pdf", "vera/a.pdf", "renamed"),
        (str(people["root"]), "vera/b.pdf", None, "deleted"),
    ]


def test_share_targets_count_viewers_as_files_users(
    clients: dict[str, TestClient], people: dict[str, Any]
) -> None:
    body = clients["admin"].get(f"{API}/share-targets").json()
    names = {u["username"]: u for u in body["users"]}
    assert names["vera"]["can_use_files"] is True
    assert names["nina"]["can_use_files"] is False


# ---------------------------------------------------------------------------
# USB drives
# ---------------------------------------------------------------------------


@pytest.fixture
def usb(app: FastAPI, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    base = tmp_path / "usb-mounts"
    stick = base / "STICK"
    stick.mkdir(parents=True)
    object.__setattr__(app.state.settings, "removable_mount_dir", base)
    state: dict[str, Any] = {"root": stick, "plugged": True}

    def fake_list(settings: object, **_: object) -> list[RemovableDrive]:
        if not state["plugged"]:
            return []
        return [
            RemovableDrive(
                root=str(state["root"]),
                label=state["root"].name,
                device="/dev/sdz1",
                fstype="exfat",
                total_bytes=8 * 1024**3,
                free_bytes=4 * 1024**3,
                writable=True,
            )
        ]

    monkeypatch.setattr(removable, "list_drives", fake_list)
    return state


def test_folder_on_a_usb_drive(
    clients: dict[str, TestClient], people: dict[str, Any], usb: dict[str, Any]
) -> None:
    stick = str(usb["root"])
    folder = _share(
        clients["admin"], stick, "Vera", [{"user_id": people["ids"]["vera"], "can_edit": True}]
    )
    vera = clients["vera"]
    [loc] = _locations(vera)
    assert loc["root"] == str(folder) and loc["where"] == "USB: STICK"
    assert _upload(vera, str(folder), "", "song.mp3").status_code == 200
    assert (folder / "song.mp3").exists()
    # Nothing outside her folder: the drive itself stays closed.
    assert vera.get(f"{API}/list", params={"root": stick}).status_code == 403

    usb["plugged"] = False
    assert _locations(vera) == []
    assert vera.get(f"{API}/list", params={"root": str(folder)}).status_code in (403, 404)
