"""The verify daemon's Engine API, over its unix socket: only the calls the local runner makes.

A plain HTTP client rather than the ``docker`` CLI (:mod:`embry0.execution.docker_client`): the runner's create
payload is then one JSON document a test can pin whole, a container's exit code is read from its state's own field, and
nothing of this process's environment (its ``DOCKER_HOST``, a CLI config's proxies or registry logins) can reach the
daemon. The client reads no proxy settings from the environment either.

Nothing that comes back is trusted, the daemon's own answers included: a run held its socket. So every call has a
deadline for the whole of it, not for each read, and every answer a limit on its bytes: a log is read as it streams and
only its end is kept, an archive no further than its limit. The bytes are counted and read as they came: an answer in
any encoding, which could unfold to far more than was counted, is refused.
"""

from __future__ import annotations

import asyncio
import json
import os
import time
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from contextlib import asynccontextmanager
from typing import Any, Final

import httpx

from embry0.workflows.verification_runs.local_runner.transport import SocketRefused, VerifySocket

#: The Engine API version every call names (Docker 25 and later speak it).
API_VERSION: Final = "v1.44"
_CONNECT_SECONDS: Final = 5.0
#: How long a call may take, from its connection to the last byte of its answer.
_CALL_SECONDS: Final = 60.0
#: The same for one that waits for the daemon to delete or prune what a run left, or to take a checkout.
_SLOW_SECONDS: Final = 300.0
#: The most of an answer that is read: far more than any the daemon gives.
_ANSWER_BYTES: Final = 8 * 1024 * 1024
#: How long a listing found over that is not asked for again, unless the daemon was reset since.
_OVER_SECONDS: Final = 3600.0
#: The same for a log, of which the daemon keeps 32 MiB (payloads' LogConfig).
_LOG_BYTES: Final = 128 * 1024 * 1024
#: The most of the daemon's word on a loaded image that is read.
_LOADED_BYTES: Final = 1024 * 1024
#: The file beside the socket that says the daemon is being reset, which only root can put there.
RESETTING: Final = "resetting"
#: The one that is written anew at the end of each reset.
RESET: Final = "reset"


class DockerError(RuntimeError):
    """The daemon refused a call (``status`` is its HTTP status), or could not be reached (``status`` is None)."""

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


class AnswerTooLarge(DockerError):
    """An answer over its limit: what a run left makes the listing so, and a reset of the daemon clears it."""


class DockerApi:
    """The daemon at ``unix://<socket>``, which must be ``owner``'s (root's) at each connection (:mod:`.transport`).
    ``http`` is the client every call goes through (a test's, over a mock transport); None opens one per call."""

    def __init__(self, socket: str, *, http: httpx.AsyncClient | None = None, owner: int = 0) -> None:
        self.socket = socket
        self._http = http
        self._owner = owner
        #: The paths whose answer was over the limit: when, and the last reset then.
        self._over: dict[str, tuple[float, int]] = {}

    def _client(self, *, once: bool = False) -> httpx.AsyncClient:
        transport = VerifySocket(self.socket, owner=self._owner, once=once)
        return httpx.AsyncClient(transport=transport, base_url="http://verify-daemon", trust_env=False)

    @asynccontextmanager
    async def one_connection(self) -> AsyncIterator[DockerApi]:
        """The same daemon over a single connection: once that ends, every call fails."""
        if self._http is not None:
            yield self
            return
        async with self._client(once=True) as http:
            api = DockerApi(self.socket, http=http, owner=self._owner)
            api._over = self._over
            yield api

    def resetting(self) -> bool:
        """Whether root is resetting the daemon, or waits to: no new run may start, and none is judged for it."""
        return self._root_file(RESETTING) != 0

    def last_reset(self) -> int:
        """What changes with each reset of the daemon; 0 when there was none since the host started."""
        return self._root_file(RESET)

    def _root_file(self, name: str) -> int:
        try:
            found = os.lstat(os.path.join(os.path.dirname(self.socket), name))
        except OSError:
            return 0
        return found.st_mtime_ns if found.st_uid == self._owner else 0

    async def _exchange(
        self,
        method: str,
        path: str,
        take: Callable[[bytes], bool],
        *,
        params: Mapping[str, Any] | None = None,
        body: Any = None,
        content: AsyncIterator[bytes] | None = None,
        absent: Sequence[int] = (),
        seconds: float = _CALL_SECONDS,
        limit: int = _ANSWER_BYTES,
    ) -> bool:
        """One call, its answer's body given to ``take`` as it comes until that answers False. False when the daemon
        answers a status in ``absent``; :class:`DockerError` for any other refusal, for no answer, and for one that is
        not at its end after ``seconds`` or ``limit`` bytes."""
        http = self._http or self._client()
        try:
            async with (
                asyncio.timeout(seconds),
                http.stream(
                    method,
                    f"/{API_VERSION}{path}",
                    params=params,
                    json=body,
                    content=content,
                    headers={"Accept-Encoding": "identity"}
                    | ({"Content-Type": "application/x-tar"} if content is not None else {}),
                    timeout=httpx.Timeout(seconds, connect=_CONNECT_SECONDS),
                ) as response,
            ):
                encoding = response.headers.get("Content-Encoding", "identity")
                if encoding != "identity":
                    raise DockerError(f"the verify daemon's answer to {method} {path} is encoded ({encoding[:40]!r})")
                gone = response.status_code in absent
                refused = not gone and response.status_code >= 300 and response.status_code != 304
                said, read = bytearray(), 0
                async for chunk in response.aiter_raw():
                    read += len(chunk)
                    if read > limit:
                        raise AnswerTooLarge(
                            f"the verify daemon's answer to {method} {path} is over {limit >> 20} MiB: reset the daemon"
                        )
                    if refused:
                        said += chunk
                    elif not gone and not take(chunk):
                        break
                if refused:
                    raise DockerError(_refusal(method, path, response.status_code, bytes(said)), response.status_code)
                return not gone
        except TimeoutError as exc:
            raise DockerError(f"the verify daemon did not end its answer in {int(seconds)} seconds") from exc
        except httpx.HTTPError as exc:
            why = str(exc) if isinstance(exc.__cause__, SocketRefused) else type(exc).__name__
            raise DockerError(f"the verify daemon did not answer ({why})") from exc
        finally:
            if self._http is None:
                await http.aclose()

    async def _call(self, method: str, path: str, **kwargs: Any) -> bytes | None:
        """The body of one call's answer; None when the daemon answers a status in ``absent``."""
        body = bytearray()

        def take(chunk: bytes) -> bool:
            body.extend(chunk)
            return True

        return bytes(body) if await self._exchange(method, path, take, **kwargs) else None

    async def _json(self, method: str, path: str, **kwargs: Any) -> Any:
        over = self._over.get(path)
        if over is not None and time.monotonic() - over[0] < _OVER_SECONDS and over[1] == self.last_reset():
            raise AnswerTooLarge(f"the verify daemon's answer to {method} {path} was over its limit: reset the daemon")
        try:
            body = await self._call(method, path, **kwargs)
        except AnswerTooLarge:
            self._over[path] = (time.monotonic(), self.last_reset())
            raise
        self._over.pop(path, None)
        if body is None:
            return None
        try:
            return json.loads(body)
        except (ValueError, RecursionError) as exc:
            raise DockerError(f"the verify daemon's answer to {method} {path} is not JSON embry0 can read") from exc

    # ---- the daemon --------------------------------------------------------------------------------------------

    async def info(self) -> dict[str, Any]:
        found = await self._json("GET", "/info")
        if not isinstance(found, dict):
            raise DockerError("the verify daemon's info is not an object")
        return found

    # ---- containers --------------------------------------------------------------------------------------------

    async def containers(self, *, labels: Sequence[str] = ()) -> list[dict[str, Any]]:
        """Every container, stopped ones included, carrying all of ``labels`` (``name=value``)."""
        params: dict[str, Any] = {"all": "true"}
        if labels:
            params["filters"] = json.dumps({"label": list(labels)})
        return _rows(await self._json("GET", "/containers/json", params=params))

    async def inspect(self, container: str) -> dict[str, Any] | None:
        found = await self._json("GET", f"/containers/{container}/json", absent=(404,))
        if found is not None and not isinstance(found, dict):
            raise DockerError("a container's state is not an object")
        return found

    async def create(self, payload: Mapping[str, Any], *, name: str = "") -> str:
        made = await self._json("POST", "/containers/create", params={"name": name} if name else None, body=payload)
        container = made.get("Id") if isinstance(made, dict) else None
        if not isinstance(container, str) or not container:
            raise DockerError("the verify daemon named no container for a create")
        return container

    async def start(self, container: str) -> None:
        await self._call("POST", f"/containers/{container}/start")

    async def kill(self, container: str) -> bool:
        """Kill a running container; False when it is not running or gone."""
        return await self._call("POST", f"/containers/{container}/kill", absent=(404, 409)) is not None

    async def remove(self, container: str) -> None:
        await self._call(
            "DELETE",
            f"/containers/{container}",
            params={"force": "true", "v": "true"},
            absent=(404, 409),  # 409: its removal is in progress already
            seconds=_SLOW_SECONDS,
        )

    async def put_archive(self, container: str, path: str, tar: AsyncIterator[bytes]) -> None:
        """Extract ``tar`` at ``path`` of a container, its mounts included, owned as its headers say."""
        await self._call(
            "PUT", f"/containers/{container}/archive", params={"path": path}, content=tar, seconds=_SLOW_SECONDS
        )

    async def archive(self, container: str, path: str, *, limit: int) -> bytes | None:
        """The tar of ``path`` in a container, cut at ``limit`` bytes; None when there is no such path."""
        kept = bytearray()

        def take(chunk: bytes) -> bool:
            kept.extend(chunk[: limit - len(kept)])
            return len(kept) < limit

        there = await self._exchange(
            "GET", f"/containers/{container}/archive", take, params={"path": path}, absent=(404,)
        )
        return bytes(kept) if there else None

    async def log_tail(self, container: str, *, limit: int) -> bytes:
        """The last ``limit`` bytes a container wrote, its two streams together as the daemon ordered them."""
        tail = LogTail(limit)

        def take(chunk: bytes) -> bool:
            tail.feed(chunk)
            return True

        params = {"stdout": "true", "stderr": "true"}
        await self._exchange("GET", f"/containers/{container}/logs", take, params=params, limit=_LOG_BYTES)
        return tail.end()

    # ---- images, networks, volumes, plugins, build cache, swarm --------------------------------------------------

    async def images(self) -> list[dict[str, Any]]:
        return _rows(await self._json("GET", "/images/json"))

    async def image(self, image: str) -> dict[str, Any] | None:
        found = await self._json("GET", f"/images/{image}/json", absent=(404,))
        return found if isinstance(found, dict) else None

    async def tag_image(self, image: str, repository: str, tag: str) -> None:
        await self._call("POST", f"/images/{image}/tag", params={"repo": repository, "tag": tag})

    async def save_image(self, image: str, write: Callable[[bytes], Any], *, limit: int) -> None:
        """Write ``image``'s archive, as ``docker save`` makes it, with ``write``."""

        def take(chunk: bytes) -> bool:
            write(chunk)
            return True

        await self._exchange("GET", f"/images/{image}/get", take, seconds=_SLOW_SECONDS, limit=limit)

    async def load_image(self, tar: AsyncIterator[bytes]) -> None:
        """Load an image's archive. The daemon says in its answer's body, with status 200, when it did not take it: the
        caller looks whether the image is there."""
        await self._call(
            "POST",
            "/images/load",
            params={"quiet": "true"},
            content=tar,
            seconds=_SLOW_SECONDS,
            limit=_LOADED_BYTES,
        )

    async def remove_image(self, image: str, *, force: bool = False) -> None:
        await self._call(
            "DELETE",
            f"/images/{image}",
            params={"force": "true"} if force else None,
            absent=(404, 409),  # what is still there is read again after a sweep
            seconds=_SLOW_SECONDS,
        )

    async def networks(self) -> list[dict[str, Any]]:
        return _rows(await self._json("GET", "/networks"))

    async def instance(self) -> str:
        """What tells this start of the daemon from any other: the id of its default network, which a daemon makes
        anew each time it starts (``live-restore`` off)."""
        for network in await self.networks():
            if network.get("Name") == "bridge" and network.get("Id"):
                return str(network["Id"])
        raise DockerError("the verify daemon has no default network to be told by")

    async def remove_network(self, network: str) -> None:
        await self._call("DELETE", f"/networks/{network}", absent=(403, 404, 409))

    async def volumes(self) -> list[dict[str, Any]]:
        found = await self._json("GET", "/volumes")
        if not isinstance(found, dict) or "Volumes" not in found:
            raise DockerError("the verify daemon's listing names no volumes")
        return _rows(found["Volumes"])

    async def volume(self, name: str) -> dict[str, Any] | None:
        found = await self._json("GET", f"/volumes/{name}", absent=(404,))
        return found if isinstance(found, dict) else None

    async def create_volume(self, name: str, labels: Mapping[str, str]) -> None:
        await self._call("POST", "/volumes/create", body={"Name": name, "Driver": "local", "Labels": dict(labels)})

    async def remove_volume(self, name: str) -> bool:
        """Remove a volume; False when a container uses it (true when there is none)."""
        try:
            await self._call("DELETE", f"/volumes/{name}", absent=(404,), seconds=_SLOW_SECONDS)
        except DockerError as exc:
            if exc.status == 409:
                return False
            raise
        return True

    async def plugins(self) -> list[dict[str, Any]]:
        return _rows(await self._json("GET", "/plugins"))

    async def remove_plugin(self, plugin: str) -> None:
        await self._call("DELETE", f"/plugins/{plugin}", params={"force": "true"}, absent=(404,))

    async def prune_build_cache(self) -> None:
        await self._call("POST", "/build/prune", params={"all": "true"}, seconds=_SLOW_SECONDS)

    async def build_cache(self) -> list[dict[str, Any]]:
        found = await self._json("GET", "/system/df", params={"type": "build-cache"}, seconds=_SLOW_SECONDS)
        if not isinstance(found, dict) or "message" in found:
            raise DockerError("the verify daemon's disk usage is not one")
        return _rows(found.get("BuildCache"))  # a release may leave an empty one out

    async def leave_swarm(self) -> None:
        await self._call("POST", "/swarm/leave", params={"force": "true"}, absent=(406, 503))


def _rows(found: Any) -> list[dict[str, Any]]:
    """A listing's rows; none for the null the daemon answers for an empty one. Anything else is no listing, and never
    read as an empty one: a sweep would take it for a clean daemon."""
    if found is None:
        return []
    if not isinstance(found, list) or not all(isinstance(row, dict) for row in found):
        raise DockerError("the verify daemon's listing is not a list of objects")
    return found


def _refusal(method: str, path: str, status: int, body: bytes) -> str:
    try:
        said = json.loads(body).get("message")
    except (ValueError, AttributeError, RecursionError):
        said = ""
    return f"the verify daemon refused {method} {path} (HTTP {status}): {str(said or '')[:300]}"


class LogTail:
    """The end of a container's log, read from the daemon's multiplexed stream as it comes: frames of an 8-byte header
    (the stream, three zeros, the payload's length, big endian) and the payload. No more than ``limit`` bytes and what
    one chunk brings are ever held, whatever length a frame claims."""

    def __init__(self, limit: int) -> None:
        self._limit = max(0, limit)
        self._kept = bytearray()
        self._header = bytearray()
        self._left = 0

    def feed(self, chunk: bytes) -> None:
        at = 0
        while at < len(chunk):
            if self._left == 0:
                need = 8 - len(self._header)
                self._header += chunk[at : at + need]
                at += need
                if len(self._header) == 8:
                    if self._header[0] > 2:  # the daemon's own word that it could not read on
                        raise DockerError("the verify daemon could not read the container's log to its end")
                    self._left = int.from_bytes(self._header[4:], "big")
                    self._header.clear()
                continue
            piece = chunk[at : at + self._left]
            at += len(piece)
            self._left -= len(piece)
            self._kept += piece
            if len(self._kept) > self._limit:
                del self._kept[: len(self._kept) - self._limit]

    def end(self) -> bytes:
        return bytes(self._kept)
