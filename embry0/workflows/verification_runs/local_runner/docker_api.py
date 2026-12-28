"""The verify daemon's Engine API, over its unix socket: only the calls the local runner makes.

A plain HTTP client rather than the ``docker`` CLI (:mod:`embry0.execution.docker_client`): the runner's create
payload is then one JSON document a test can pin whole, a container's exit code is read from its state's own field, and
nothing of this process's environment (its ``DOCKER_HOST``, a CLI config's proxies or registry logins) can reach the
daemon. The client reads no proxy settings from the environment either.

What comes back from a container is the repository's code's output, so every read of it is bounded here: a log is read
as it streams and only its end is kept, an archive no further than its limit.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Mapping, Sequence
from typing import Any, Final

import httpx

#: The Engine API version every call names (Docker 25 and later speak it).
API_VERSION: Final = "v1.44"
_CONNECT_SECONDS: Final = 5.0
_READ_SECONDS: Final = 60.0
#: Reads that wait for the daemon to delete or prune what a run left.
_SLOW_SECONDS: Final = 300.0


class DockerError(RuntimeError):
    """The daemon refused a call (``status`` is its HTTP status), or could not be reached (``status`` is None)."""

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


class DockerApi:
    """The daemon at ``unix://<socket>``. ``http`` is the client every call goes through (a test's, over a mock
    transport); None opens one per call."""

    def __init__(self, socket: str, *, http: httpx.AsyncClient | None = None) -> None:
        self.socket = socket
        self._http = http

    def _client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            transport=httpx.AsyncHTTPTransport(uds=self.socket), base_url="http://verify-daemon", trust_env=False
        )

    async def _call(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, Any] | None = None,
        body: Any = None,
        content: AsyncIterator[bytes] | None = None,
        absent: Sequence[int] = (),
        read_seconds: float = _READ_SECONDS,
    ) -> httpx.Response | None:
        """The answer of one call; None when the daemon answers a status in ``absent``; :class:`DockerError` for any
        other refusal, and for no answer at all."""
        http = self._http or self._client()
        try:
            response = await http.request(
                method,
                f"/{API_VERSION}{path}",
                params=params,
                json=body,
                content=content,
                headers={"Content-Type": "application/x-tar"} if content is not None else None,
                timeout=httpx.Timeout(read_seconds, connect=_CONNECT_SECONDS),
            )
        except httpx.HTTPError as exc:
            raise DockerError(f"the verify daemon did not answer ({type(exc).__name__})") from exc
        finally:
            if self._http is None:
                await http.aclose()
        if response.status_code in absent:
            return None
        if response.status_code >= 300 and response.status_code != 304:
            raise DockerError(_refusal(method, path, response), response.status_code)
        return response

    async def _json(self, method: str, path: str, **kwargs: Any) -> Any:
        response = await self._call(method, path, **kwargs)
        if response is None:
            return None
        try:
            return response.json()
        except ValueError as exc:
            raise DockerError(f"the verify daemon's answer to {method} {path} is not JSON") from exc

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
            read_seconds=_SLOW_SECONDS,
        )

    async def put_archive(self, container: str, path: str, tar: AsyncIterator[bytes]) -> None:
        """Extract ``tar`` at ``path`` of a container, its mounts included, owned as its headers say."""
        await self._call(
            "PUT", f"/containers/{container}/archive", params={"path": path}, content=tar, read_seconds=_SLOW_SECONDS
        )

    async def archive(self, container: str, path: str, *, limit: int) -> bytes | None:
        """The tar of ``path`` in a container, cut at ``limit`` bytes; None when there is no such path."""
        kept = bytearray()
        async for chunk in self._stream(f"/containers/{container}/archive", {"path": path}, absent=(404,)):
            if chunk is None:
                return None
            kept += chunk
            if len(kept) >= limit:
                break
        return bytes(kept[:limit])

    async def log_tail(self, container: str, *, limit: int) -> bytes:
        """The last ``limit`` bytes a container wrote, its two streams together as the daemon ordered them."""
        tail = LogTail(limit)
        params = {"stdout": "true", "stderr": "true"}
        async for chunk in self._stream(f"/containers/{container}/logs", params):
            if chunk is not None:
                tail.feed(chunk)
        return tail.end()

    async def _stream(
        self, path: str, params: Mapping[str, Any], *, absent: Sequence[int] = ()
    ) -> AsyncIterator[bytes | None]:
        """The body of a GET as it comes; one None for a status in ``absent``."""
        http = self._http or self._client()
        try:
            async with http.stream(
                "GET",
                f"/{API_VERSION}{path}",
                params=params,
                timeout=httpx.Timeout(_READ_SECONDS, connect=_CONNECT_SECONDS),
            ) as response:
                if response.status_code in absent:
                    yield None
                    return
                if response.status_code != 200:
                    await response.aread()
                    raise DockerError(_refusal("GET", path, response), response.status_code)
                async for chunk in response.aiter_bytes():
                    yield chunk
        except httpx.HTTPError as exc:
            raise DockerError(f"the verify daemon did not answer ({type(exc).__name__})") from exc
        finally:
            if self._http is None:
                await http.aclose()

    # ---- images, networks, volumes, plugins, build cache, swarm --------------------------------------------------

    async def images(self) -> list[dict[str, Any]]:
        return _rows(await self._json("GET", "/images/json"))

    async def image(self, image: str) -> dict[str, Any] | None:
        found = await self._json("GET", f"/images/{image}/json", absent=(404,))
        return found if isinstance(found, dict) else None

    async def tag_image(self, image: str, repository: str, tag: str) -> None:
        await self._call("POST", f"/images/{image}/tag", params={"repo": repository, "tag": tag})

    async def remove_image(self, image: str, *, force: bool = False) -> None:
        await self._call(
            "DELETE",
            f"/images/{image}",
            params={"force": "true"} if force else None,
            absent=(404, 409),  # what is still there is read again after a sweep
            read_seconds=_SLOW_SECONDS,
        )

    async def networks(self) -> list[dict[str, Any]]:
        return _rows(await self._json("GET", "/networks"))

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
            await self._call("DELETE", f"/volumes/{name}", absent=(404,), read_seconds=_SLOW_SECONDS)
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
        await self._call("POST", "/build/prune", params={"all": "true"}, read_seconds=_SLOW_SECONDS)

    async def build_cache(self) -> list[dict[str, Any]]:
        found = await self._json("GET", "/system/df", params={"type": "build-cache"}, read_seconds=_SLOW_SECONDS)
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


def _refusal(method: str, path: str, response: httpx.Response) -> str:
    try:
        said = response.json().get("message")
    except (ValueError, AttributeError):
        said = ""
    return f"the verify daemon refused {method} {path} (HTTP {response.status_code}): {str(said or '')[:300]}"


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
