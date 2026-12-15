"""Thumbnails for images and videos on the Files page.

The gallery keeps thumbnails per indexed media item. The Files page shows
any folder, so its thumbnails are made on demand and cached by content
identity: the key covers the resolved path, size, mtime and kind, so an
edited or replaced file gets a new thumbnail, never a stale one.

Both sizes are rendered from one decode. A file that can't be rendered
gets a ``.fail`` marker so it isn't decoded again on every listing (the
marker's key changes when the file does). Renders are capped by a
semaphore so a folder of hundreds of photos can't overload a small NAS.
"""

from __future__ import annotations

import contextlib
import hashlib
import logging
import os
import threading
import time
import uuid
from pathlib import Path

from app.core.config import Settings
from app.core.errors import NotFoundError
from app.services.media import ffmpeg, images
from app.services.media.indexer import KIND_IMAGE, KIND_VIDEO, classify

logger = logging.getLogger(__name__)

SIZES = tuple(images.THUMB_SIZES)
CACHE_DIRNAME = "files-thumbs"
MAX_IMAGE_BYTES = 256 * 1024 * 1024
DEFAULT_CACHE_BYTES = 512 * 1024 * 1024
FAIL_MARKER_TTL_SECONDS = 7 * 24 * 3600
_POSTER_AT_SECONDS = 1.0
_UNDECODABLE = {"image/heic", "image/heif"}
_RENDERS = threading.BoundedSemaphore(2)


class NoPreview(NotFoundError):
    def __init__(self, reason: str) -> None:
        super().__init__("No preview for this file", details={"reason": reason})


def cache_dir(settings: Settings) -> Path:
    return settings.resolved_media_cache_dir / CACHE_DIRNAME


def preview_kind(name: str) -> str | None:
    """``image``/``video`` for a file the Files page can preview, else None."""
    found = classify(name)
    if found is None or found[1] in _UNDECODABLE:
        return None
    return found[0]


def _key(target: Path, st: os.stat_result, kind: str) -> str:
    identity = f"{target}\0{st.st_size}\0{st.st_mtime_ns}\0{kind}"
    return hashlib.blake2s(identity.encode("utf-8", "surrogateescape")).hexdigest()


def _paths(settings: Settings, key: str) -> tuple[dict[str, Path], Path]:
    folder = cache_dir(settings) / key[:2]
    return {size: folder / f"{key}-{size}.webp" for size in SIZES}, folder / f"{key}.fail"


def _render(settings: Settings, source: Path, kind: str, targets: dict[str, Path]) -> None:
    max_pixels = settings.media_max_image_pixels
    if kind == KIND_IMAGE:
        images.make_thumbnails(source, targets, max_pixels=max_pixels)
        return
    folder = next(iter(targets.values())).parent
    folder.mkdir(parents=True, exist_ok=True, mode=0o750)
    poster = folder / f".tmp-{uuid.uuid4().hex}.jpg"
    try:
        try:
            ffmpeg.extract_poster(settings, source, at_seconds=_POSTER_AT_SECONDS, output=poster)
        except ffmpeg.FFmpegError:
            # Clips shorter than a second have no frame there.
            ffmpeg.extract_poster(settings, source, at_seconds=0.0, output=poster)
        images.make_thumbnails(poster, targets, max_pixels=max_pixels)
    finally:
        poster.unlink(missing_ok=True)


def thumbnail(settings: Settings, target: Path, size: str) -> Path:
    """The cached WebP thumbnail of ``target`` at ``size`` (made if missing).

    ``target`` must already be resolved and access-checked by the caller.
    Raises ``NoPreview`` (404) when no thumbnail can be made.
    """
    if size not in SIZES:
        raise NoPreview("unknown size")
    kind = preview_kind(target.name)
    if kind is None:
        raise NoPreview("not an image or video")
    st = target.stat()
    if kind == KIND_IMAGE and st.st_size > MAX_IMAGE_BYTES:
        raise NoPreview("too large")
    key = _key(target, st, kind)
    targets, failed = _paths(settings, key)
    wanted = targets[size]
    if wanted.is_file():
        with contextlib.suppress(OSError):
            os.utime(wanted)  # recently used: pruned last
        return wanted
    if failed.exists():
        raise NoPreview("could not be read")
    if kind == KIND_VIDEO and not ffmpeg.available(settings):
        raise NoPreview("ffmpeg is not installed")
    with _RENDERS:
        if not wanted.is_file():  # another request may have made it meanwhile
            try:
                _render(settings, target, kind, targets)
            except (images.ImageError, ffmpeg.FFmpegError, OSError) as exc:
                logger.info("no preview for %s: %s", target.name, exc)
                failed.parent.mkdir(parents=True, exist_ok=True, mode=0o750)
                failed.touch()
                raise NoPreview("could not be read") from exc
    return wanted


def prune(
    settings: Settings, *, max_bytes: int = DEFAULT_CACHE_BYTES, now: float | None = None
) -> int:
    """Delete the least recently used thumbnails beyond ``max_bytes`` and
    fail markers older than a week. Returns the number of files removed."""
    root = cache_dir(settings)
    if not root.is_dir():
        return 0
    now = time.time() if now is None else now
    removed = 0
    thumbs: list[tuple[float, int, Path]] = []
    for path in root.glob("*/*"):
        try:
            st = path.stat()
        except OSError:
            continue
        stale_tmp = path.name.startswith(".tmp-") and now - st.st_mtime > 3600
        old_fail = path.suffix == ".fail" and now - st.st_mtime > FAIL_MARKER_TTL_SECONDS
        if stale_tmp or old_fail:
            path.unlink(missing_ok=True)
            removed += 1
        elif path.suffix == ".webp" and not path.name.startswith(".tmp-"):
            thumbs.append((st.st_mtime, st.st_size, path))
    total = sum(size for _, size, _ in thumbs)
    for _, size, path in sorted(thumbs, key=lambda item: item[0]):
        if total <= max_bytes:
            break
        path.unlink(missing_ok=True)
        total -= size
        removed += 1
    return removed
