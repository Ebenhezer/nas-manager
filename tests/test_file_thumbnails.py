"""Files page previews: thumbnails, inline images/videos and the entry kind."""

from __future__ import annotations

import os
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.models import AuditEvent, User
from app.services import file_thumbnails
from app.services.media import ffmpeg, images

from .media_helpers import create_user, jpeg_bytes, user_client, write_jpeg

API = "/api/v1/files"


@pytest.fixture
def root(app: FastAPI) -> Path:
    path: Path = app.state.settings.resolved_file_roots[0]
    path.mkdir(parents=True, exist_ok=True)
    return path


@pytest.fixture
def renders(monkeypatch: pytest.MonkeyPatch) -> list[Path]:
    """Counts the image decodes behind each thumbnail request."""
    calls: list[Path] = []
    real = images.make_thumbnails

    def counting(source: Path, targets: dict[str, Path], *, max_pixels: int) -> None:
        calls.append(source)
        real(source, targets, max_pixels=max_pixels)

    monkeypatch.setattr(images, "make_thumbnails", counting)
    return calls


def _thumb(client: TestClient, root: Path, path: str, size: str = "small") -> Any:
    return client.get(f"{API}/thumbnail", params={"root": str(root), "path": path, "size": size})


def test_listing_marks_images_and_videos(authed_client: TestClient, root: Path) -> None:
    write_jpeg(root / "photo.JPG")
    (root / "clip.mp4").write_bytes(b"\0" * 10)
    (root / "notes.txt").write_text("hi")
    (root / "phone.heic").write_bytes(b"\0" * 10)
    (root / "album.jpg").mkdir()  # a folder named like a photo is still a folder
    entries = authed_client.get(f"{API}/list", params={"root": str(root)}).json()["entries"]
    kinds = {entry["name"]: entry["kind"] for entry in entries}
    assert kinds == {
        "album.jpg": None,
        "clip.mp4": "video",
        "notes.txt": None,
        "phone.heic": None,  # browsers can't show it and Pillow can't decode it here
        "photo.JPG": "image",
    }


def test_image_thumbnail_is_cached_and_follows_edits(
    authed_client: TestClient, root: Path, renders: list[Path]
) -> None:
    write_jpeg(root / "a.jpg", size=(800, 600))
    first = _thumb(authed_client, root, "a.jpg")
    assert first.status_code == 200, first.text
    assert first.headers["content-type"] == "image/webp"
    assert first.headers["cache-control"] == "private, max-age=86400"
    assert first.content[:4] == b"RIFF"
    large = _thumb(authed_client, root, "a.jpg", "large")
    assert large.status_code == 200
    assert len(renders) == 1  # both sizes came from one decode

    again = _thumb(authed_client, root, "a.jpg")
    assert again.content == first.content
    assert len(renders) == 1

    # A replaced file never shows the old picture.
    (root / "a.jpg").write_bytes(jpeg_bytes(size=(300, 300), color=(0, 200, 0)))
    future = time.time() + 5
    os.utime(root / "a.jpg", (future, future))
    changed = _thumb(authed_client, root, "a.jpg")
    assert changed.status_code == 200
    assert changed.content != first.content
    assert len(renders) == 2


def test_files_without_a_preview_are_404(
    authed_client: TestClient,
    root: Path,
    renders: list[Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    (root / "notes.txt").write_text("hi")
    (root / "phone.heic").write_bytes(b"\0" * 10)
    (root / "broken.jpg").write_bytes(b"not a jpeg")
    (root / "clip.mp4").write_bytes(b"\0" * 10)
    (root / "folder").mkdir()
    monkeypatch.setattr(ffmpeg, "available", lambda settings: False)
    for name in ("notes.txt", "phone.heic", "broken.jpg", "clip.mp4", "folder", "missing.jpg"):
        assert _thumb(authed_client, root, name).status_code == 404, name
    assert _thumb(authed_client, root, "broken.jpg", "huge").status_code == 422

    # A file that can't be decoded is only tried once (until it changes).
    tried = len(renders)
    assert _thumb(authed_client, root, "broken.jpg").status_code == 404
    assert len(renders) == tried


def test_large_images_are_not_decoded(
    authed_client: TestClient, root: Path, monkeypatch: pytest.MonkeyPatch, renders: list[Path]
) -> None:
    write_jpeg(root / "big.jpg")
    monkeypatch.setattr(file_thumbnails, "MAX_IMAGE_BYTES", 10)
    assert _thumb(authed_client, root, "big.jpg").status_code == 404
    assert renders == []


def test_video_thumbnail_from_a_poster_frame(
    authed_client: TestClient, root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (root / "short.mov").write_bytes(b"\0" * 10)
    offsets: list[float] = []

    def poster(settings: Any, path: Path, *, at_seconds: float, output: Path) -> None:
        offsets.append(at_seconds)
        if at_seconds > 0:  # a clip shorter than a second: no frame there
            raise ffmpeg.FFmpegError("no frame")
        output.write_bytes(jpeg_bytes(size=(640, 360)))

    monkeypatch.setattr(ffmpeg, "available", lambda settings: True)
    monkeypatch.setattr(ffmpeg, "extract_poster", poster)
    response = _thumb(authed_client, root, "short.mov", "large")
    assert response.status_code == 200, response.text
    assert response.headers["content-type"] == "image/webp"
    assert offsets == [1.0, 0.0]
    leftovers = list(file_thumbnails.cache_dir(authed_client.app.state.settings).rglob(".tmp-*"))  # type: ignore[attr-defined]
    assert leftovers == []


@pytest.fixture
def private_photo(app: FastAPI, admin_user: User, root: Path) -> Iterator[TestClient]:
    """admin keeps Private/photo.jpg to themselves; yields bob's client."""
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
    write_jpeg(root / "Open" / "photo.jpg")
    with user_client(app, "admin") as admin, user_client(app, "bob") as bob:
        made = admin.post(
            f"{API}/mkdir",
            json={"root": str(root), "path": "", "name": "Private", "visibility": "private"},
        )
        assert made.status_code == 200, made.text
        write_jpeg(root / "Private" / "photo.jpg")
        assert _thumb(admin, root, "Private/photo.jpg").status_code == 200
        yield bob


def test_thumbnails_respect_access(
    private_photo: TestClient, client: TestClient, root: Path
) -> None:
    bob = private_photo
    assert _thumb(bob, root, "Open/photo.jpg").status_code == 200
    assert _thumb(bob, root, "Private/photo.jpg").status_code == 404  # even when cached
    inline = bob.get(
        f"{API}/content", params={"root": str(root), "path": "Private/photo.jpg", "inline": "true"}
    )
    assert inline.status_code == 404
    assert _thumb(bob, root, "../etc/passwd.jpg").status_code == 400
    assert _thumb(client, root, "Open/photo.jpg").status_code == 401


def test_inline_content_only_for_pictures_and_videos(
    app: FastAPI, authed_client: TestClient, root: Path
) -> None:
    write_jpeg(root / "a.jpg")
    (root / "page.html").write_text("<script>alert(1)</script>")
    (root / "clip.mp4").write_bytes(b"0123456789")

    def get(path: str, **headers: str) -> Any:
        params = {"root": str(root), "path": path, "inline": "true"}
        return authed_client.get(f"{API}/content", params=params, headers=headers)

    photo = get("a.jpg")
    assert photo.status_code == 200
    assert photo.headers["content-type"] == "image/jpeg"
    assert photo.headers["content-disposition"].startswith("inline")

    page = get("page.html")
    assert page.headers["content-type"] == "application/octet-stream"
    assert page.headers["content-disposition"].startswith("attachment")

    # A player's later Range requests aren't audited one by one.
    start = get("clip.mp4", range="bytes=0-")
    assert start.status_code == 206
    assert start.headers["content-type"] == "video/mp4"
    assert get("clip.mp4", range="bytes=5-").content == b"56789"

    with app.state.db.session_factory() as session:
        events = session.scalars(
            select(AuditEvent).where(AuditEvent.event == "file.downloaded")
        ).all()
    details = [(event.details["path"], event.details.get("inline")) for event in events]
    assert details == [("a.jpg", True), ("page.html", None), ("clip.mp4", True)]


def test_prune_keeps_the_most_recently_used(app: FastAPI, root: Path) -> None:
    settings = app.state.settings
    folder = file_thumbnails.cache_dir(settings) / "ab"
    folder.mkdir(parents=True)
    now = time.time()
    for age, name in enumerate(["new", "mid", "old"]):
        path = folder / f"{name}-small.webp"
        path.write_bytes(b"x" * 100)
        os.utime(path, (now - age * 60, now - age * 60))
    stale_fail = folder / "gone.fail"
    stale_fail.touch()
    os.utime(stale_fail, (now - 8 * 86400, now - 8 * 86400))
    fresh_fail = folder / "recent.fail"
    fresh_fail.touch()

    removed = file_thumbnails.prune(settings, max_bytes=250, now=now)
    assert removed == 2
    assert sorted(p.name for p in folder.iterdir()) == [
        "mid-small.webp",
        "new-small.webp",
        "recent.fail",
    ]
