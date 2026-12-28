"""embry0's own copy of the image it checks and cleans the verify daemon with (spec 2026-12-10, 8.5).

Every repository's runs wait on that image, and any one of them can remove it: a run holds the daemon's socket, and
``docker system prune -af`` takes every image no running container uses. So a copy is kept beside the mirrors, and put
back on the daemon when the image is gone.

The copy comes from the daemon, which is not trusted, and need not be: an image's id is the digest of its
configuration, which names the digest of each of its layers. A copy is kept only when all of them match, so it is the
image the operator named whatever the daemon was made to answer.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import tarfile
from collections.abc import AsyncIterator
from pathlib import Path
from typing import IO, Any, Final

import structlog

from embry0.workflows.verification_runs.local_runner.docker_api import DockerApi, DockerError
from embry0.workflows.verification_runs.local_runner.sweep import RUNNER_REPOSITORY

logger = structlog.get_logger(__name__)

#: The largest archive kept: bash and coreutils are all the image needs.
MAX_BYTES: Final = 2 * 1024**3
_ID: Final = re.compile(r"sha256:([0-9a-f]{64})")
_CHUNK: Final = 1024 * 1024
#: The most of an archive's entries and of its two JSON documents that are read.
_ENTRIES: Final = 4096
_DOCUMENT_BYTES: Final = 4 * 1024 * 1024


class KeptImage:
    """The one image kept, as an archive in ``root``. Its calls are not made two at a time: the backend's lock."""

    def __init__(self, root: Path) -> None:
        self.root = root
        #: The image no copy could be made of, so that each run does not try again.
        self._refused = ""

    def _path(self, image: str) -> Path | None:
        found = _ID.fullmatch(image)
        return self.root / f"{found[1]}.tar" if found else None

    async def keep(self, api: DockerApi, image: str) -> None:
        """Copy ``image`` from the daemon, unless there is a copy; it takes the place of another image's. Never
        raises: without one the image cannot be put back, and that is said then."""
        path = self._path(image)
        if path is None or image == self._refused:
            return
        try:
            if await asyncio.to_thread(path.is_file):
                return
            await asyncio.to_thread(self._clear)
            part = path.with_suffix(".part")
            try:
                with part.open("wb") as out:
                    await api.save_image(image, out.write, limit=MAX_BYTES)
                if not await asyncio.to_thread(is_image, part, image):
                    raise ValueError("the archive is not the image")
                await asyncio.to_thread(part.replace, path)
            finally:
                await asyncio.to_thread(part.unlink, missing_ok=True)
        except (DockerError, OSError, ValueError) as exc:
            self._refused = image
            logger.warning("verification_probe_image_not_kept", image=image[:19], error=f"{type(exc).__name__}: {exc}")

    async def restore(self, api: DockerApi, image: str) -> bool:
        """Put the copy of ``image`` back on the daemon; whether the daemon has the image then."""
        path = self._path(image)
        if path is None or not await asyncio.to_thread(path.is_file):
            return False
        try:
            await api.load_image(_read(path))
            if await api.image(image) is None:
                raise DockerError("the daemon took the archive and has no such image")
            # With no name it would go at the next prune of unnamed images.
            await api.tag_image(image, RUNNER_REPOSITORY, image.removeprefix("sha256:")[:12])
        except (DockerError, OSError) as exc:
            logger.error("verification_probe_image_not_restored", image=image[:19], error=str(exc))
            return False
        logger.warning("verification_probe_image_restored", image=image[:19])
        return True

    def _clear(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        for left in (*self.root.glob("*.tar"), *self.root.glob("*.part")):
            left.unlink(missing_ok=True)


async def _read(path: Path) -> AsyncIterator[bytes]:
    with path.open("rb") as handle:
        while chunk := await asyncio.to_thread(handle.read, _CHUNK):
            yield chunk


def is_image(archive: Path, image: str) -> bool:
    """Whether ``archive``, as ``docker save`` writes one, holds the image of that id and no other: the configuration's
    digest is the id, and each layer's the one the configuration names."""
    try:
        with archive.open("rb") as handle:
            entries = _entries(handle)
            (manifest,) = json.loads(_document(handle, entries, "manifest.json"))
            config = _document(handle, entries, manifest["Config"])
            if f"sha256:{hashlib.sha256(config).hexdigest()}" != image:
                return False
            named: Any = json.loads(config)["rootfs"]["diff_ids"]
            layers = manifest["Layers"]
            return (
                isinstance(named, list)
                and len(layers) == len(named) > 0
                and all(_digest(handle, *entries[at]) == want for at, want in zip(layers, named, strict=True))
            )
    except (KeyError, TypeError, ValueError, RecursionError, tarfile.TarError):
        return False


def _entries(handle: IO[bytes]) -> dict[str, tuple[int, int]]:
    """Where each regular file of the tar is, and its size. Its headers are read one by one: Python's tarfile reads an
    extended header whole into memory, whatever length it claims. An entry whose name needs one is not found."""
    found: dict[str, tuple[int, int]] = {}
    at = 0
    for _ in range(_ENTRIES):
        handle.seek(at)
        block = handle.read(tarfile.BLOCKSIZE)
        if len(block) < tarfile.BLOCKSIZE or not block.strip(b"\0"):
            return found
        entry = tarfile.TarInfo.frombuf(block, "utf-8", "surrogateescape")
        if entry.size < 0:
            raise ValueError("an entry of no size")
        at += tarfile.BLOCKSIZE
        if entry.type in (tarfile.REGTYPE, tarfile.AREGTYPE):
            found[entry.name] = (at, entry.size)
        at += -(-entry.size // tarfile.BLOCKSIZE) * tarfile.BLOCKSIZE
    raise ValueError("too many entries")


def _document(handle: IO[bytes], entries: dict[str, tuple[int, int]], name: str) -> bytes:
    at, size = entries[name]
    if size > _DOCUMENT_BYTES:
        raise ValueError(f"{name} is too large")
    handle.seek(at)
    return handle.read(size)


def _digest(handle: IO[bytes], at: int, size: int) -> str:
    handle.seek(at)
    digest = hashlib.sha256()
    while size > 0 and (chunk := handle.read(min(size, _CHUNK))):
        digest.update(chunk)
        size -= len(chunk)
    return f"sha256:{digest.hexdigest()}"
