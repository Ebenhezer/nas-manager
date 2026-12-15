"""Streamed ZIP archives (public share folders, Files page selections).

Entries are stored, not deflated (photos and videos are already
compressed), with ZIP64 so archives over 4 GiB work. The archive is
produced chunk by chunk as the response is sent: no temporary file, and
memory stays at about one chunk.
"""

from __future__ import annotations

import os
import stat
import zipfile
from collections.abc import Iterable, Iterator
from pathlib import Path
from urllib.parse import quote

CHUNK_SIZE = 1024 * 1024
# Entries above this size are written with ZIP64 headers up front: a
# streamed entry cannot be patched afterwards.
ZIP64_THRESHOLD = 1 << 31

Member = tuple[str, Path, os.stat_result]


class _ChunkBuffer:
    """Write-only, unseekable sink for ``ZipFile``: data is handed out by
    ``drain`` as it is produced, so memory stays at about one chunk."""

    def __init__(self) -> None:
        self._parts: list[bytes] = []

    def write(self, data: bytes, /) -> int:
        self._parts.append(bytes(data))
        return len(data)

    def flush(self) -> None:
        return None

    def close(self) -> None:
        return None

    def drain(self) -> Iterator[bytes]:
        if self._parts:
            data = b"".join(self._parts)
            self._parts.clear()
            yield data


def stream_zip(members: Iterable[Member]) -> Iterator[bytes]:
    """Yield a ZIP of ``members`` (``arcname``, path, its ``lstat``): folders
    become directory entries, files are copied in chunks. A file that has
    vanished, become unreadable or been swapped for a symlink since it was
    listed is skipped (``O_NOFOLLOW``)."""
    buffer = _ChunkBuffer()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_STORED, allowZip64=True) as zf:
        for arcname, path, st in members:
            if stat.S_ISDIR(st.st_mode):
                zf.writestr(zipfile.ZipInfo.from_file(path, arcname), b"")  # adds the "/"
                yield from buffer.drain()
                continue
            try:
                info = zipfile.ZipInfo.from_file(path, arcname)
                source = os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), "rb")
            except OSError:
                continue
            with source, zf.open(info, "w", force_zip64=st.st_size >= ZIP64_THRESHOLD) as dest:
                while chunk := source.read(CHUNK_SIZE):
                    dest.write(chunk)
                    yield from buffer.drain()
            yield from buffer.drain()
    yield from buffer.drain()


def attachment(filename: str) -> str:
    """``Content-Disposition`` the way Starlette's ``FileResponse`` builds it."""
    quoted = quote(filename)
    if quoted != filename:
        return f"attachment; filename*=utf-8''{quoted}"
    return f'attachment; filename="{filename}"'
