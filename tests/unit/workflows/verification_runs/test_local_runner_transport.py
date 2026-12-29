"""Which socket the local runner talks to (spec 2026-12-10, 8.1), on real unix sockets of the test's own.

The test's user stands for root: it owns the directory and the sockets, and listens on them.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
import shutil
import socket
import subprocess
from collections.abc import AsyncIterator, Awaitable, Callable
from pathlib import Path
from typing import Any

import pytest

from embry0.workflows.verification_runs.local_runner.docker_api import DockerApi, DockerError

ME = os.getuid()


class Listener:
    """A daemon that answers every call with its name, and counts its connections."""

    def __init__(self, name: str, *, close: bool = False) -> None:
        self.name, self.close, self.connections = name, close, 0

    async def __call__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self.connections += 1
        body = json.dumps({"Name": self.name}).encode()
        try:
            while await reader.readuntil(b"\r\n\r\n"):
                closing = b"Connection: close\r\n" if self.close else b""
                writer.write(b"HTTP/1.1 200 OK\r\n%sContent-Length: %d\r\n\r\n%s" % (closing, len(body), body))
                await writer.drain()
                if self.close:
                    break
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        writer.close()


@pytest.fixture
async def there(tmp_path: Path) -> AsyncIterator[tuple[Path, Listener, Listener]]:
    """A directory with the verify daemon's socket and another daemon's beside it."""
    (tmp_path / "run").mkdir(mode=0o755)
    verify, other = Listener("verify"), Listener("other")
    servers = [
        await asyncio.start_unix_server(verify, str(tmp_path / "run" / "docker.sock")),
        await asyncio.start_unix_server(other, str(tmp_path / "other.sock")),
    ]
    yield tmp_path / "run" / "docker.sock", verify, other
    for server in servers:
        server.close()


async def test_the_socket_root_made_is_talked_to(there: tuple[Path, Listener, Listener]) -> None:
    path, verify, _ = there
    assert await DockerApi(str(path), owner=ME).info() == {"Name": "verify"} and verify.connections == 1


async def test_the_owner_is_root_unless_a_test_says_otherwise(there: tuple[Path, Listener, Listener]) -> None:
    if ME == 0:
        pytest.skip("this test's user is root")
    with pytest.raises(DockerError, match="not root's alone"):
        await DockerApi(str(there[0])).info()


@pytest.mark.parametrize("what", ["socket", "directory"])
async def test_a_link_is_not_followed(there: tuple[Path, Listener, Listener], what: str) -> None:
    path, _, other = there
    if what == "socket":
        path.unlink()
        path.symlink_to(path.parent.parent / "other.sock")
    else:
        (path.parent.parent / "link").symlink_to(path.parent)
        path = path.parent.parent / "link" / "docker.sock"
    with pytest.raises(DockerError):
        await DockerApi(str(path), owner=ME).info()
    assert other.connections == 0


@pytest.mark.parametrize("mode", [0o775, 0o757])
async def test_a_directory_others_can_change_is_refused(there: tuple[Path, Listener, Listener], mode: int) -> None:
    path, verify, _ = there
    path.parent.chmod(mode)
    with pytest.raises(DockerError, match="not root's alone"):
        await DockerApi(str(path), owner=ME).info()
    assert verify.connections == 0


async def test_no_socket_and_no_socket_there_are_refused(there: tuple[Path, Listener, Listener]) -> None:
    path, _, _ = there
    path.unlink()
    with pytest.raises(DockerError, match="no socket"):
        await DockerApi(str(path), owner=ME).info()
    path.write_text("")
    with pytest.raises(DockerError, match="no socket"):
        await DockerApi(str(path), owner=ME).info()


async def test_whoever_listens_must_be_root_s(
    there: tuple[Path, Listener, Listener], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The kernel names the process that called ``listen``, whoever owns the file."""
    from embry0.workflows.verification_runs.local_runner import transport

    asked: list[int] = []

    class Peer:
        size = transport._PEER.size  # noqa: SLF001

        def unpack(self, raw: bytes) -> tuple[int, int, int]:
            asked.append(socket.SO_PEERCRED)
            pid, uid, gid = transport.struct.unpack("3i", raw)
            assert uid == ME and pid == os.getpid()
            return pid, uid + 1, gid

    monkeypatch.setattr(transport, "_PEER", Peer())
    with pytest.raises(DockerError, match="listens"):
        await DockerApi(str(there[0]), owner=ME).info()
    assert asked


async def test_one_connection_carries_all_and_ends_with_the_daemon(there: tuple[Path, Listener, Listener]) -> None:
    """What was recognised is what is swept: a socket put in its place meanwhile is never spoken to."""
    path, verify, other = there
    async with DockerApi(str(path), owner=ME).one_connection() as api:
        assert (await api.info())["Name"] == "verify"
        path.unlink()
        (path.parent.parent / "other.sock").rename(path)
        assert (await api.info())["Name"] == "verify" and verify.connections == 1
        verify.close = True
        await api.info()
        with pytest.raises(DockerError, match="has ended"):
            await api.info()
    assert other.connections == 0


async def test_the_files_root_leaves_beside_the_socket(there: tuple[Path, Listener, Listener]) -> None:
    path, _, _ = there
    api = DockerApi(str(path), owner=ME)
    assert not api.resetting() and api.last_reset() == 0
    (path.parent / "resetting").touch()
    (path.parent / "reset").touch()
    assert api.resetting() and api.last_reset() > 0
    assert not DockerApi(str(path), owner=ME + 1).resetting(), "a file that is not root's says nothing"


async def test_an_answer_over_its_limit_on_the_one_connection_is_known_on_every_other(
    there: tuple[Path, Listener, Listener],
) -> None:
    path, verify, _ = there
    verify.name = "v" * (9 * 1024 * 1024)
    api = DockerApi(str(path), owner=ME)
    async with api.one_connection() as one:
        with pytest.raises(DockerError, match="is over"):
            await one.info()
    with pytest.raises(DockerError, match="was over"):
        await api.info()
    assert verify.connections == 1, "it was asked for the same answer again"


# ---- what carries the socket ---------------------------------------------------------------------------------------


async def _front(back: Path, front: Path) -> asyncio.Server:
    """systemd-socket-proxyd as it is: once either side closes its own half, it ends both."""

    async def pump(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        with contextlib.suppress(ConnectionError):
            while data := await reader.read(65536):
                writer.write(data)
                await writer.drain()

    async def carry(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        there, to = await asyncio.open_unix_connection(str(back))
        ways = [asyncio.create_task(pump(reader, to)), asyncio.create_task(pump(there, writer))]
        await asyncio.wait(ways, return_when=asyncio.FIRST_COMPLETED)
        for way in ways:
            way.cancel()
        writer.close()
        to.close()

    return await asyncio.start_unix_server(carry, str(front))


class Slow:
    """A daemon that reads a request to its end, and answers a moment later, in parts."""

    def __init__(self) -> None:
        self.got: dict[str, int] = {}

    async def __call__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        with contextlib.suppress(asyncio.IncompleteReadError, ConnectionError):
            while True:
                head = (await reader.readuntil(b"\r\n\r\n")).decode().lower()
                method, path = head.split()[:2]
                path = path.partition("?")[0].partition("/v1.44")[2]
                size = 0
                if "transfer-encoding: chunked" in head:
                    while length := int(await reader.readline(), 16):
                        await reader.readexactly(length + 2)
                        size += length
                    await reader.readline()
                elif found := re.search(r"content-length: (\d+)", head):
                    size = len(await reader.readexactly(int(found[1])))
                self.got[f"{method} {path}"] = size
                if method == "head":
                    writer.write(b"HTTP/1.1 200 OK\r\nApi-Version: 1.44\r\nContent-Length: 0\r\n\r\n")
                    continue
                parts = self._parts(method, path)
                writer.write(b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n")
                for part in parts:
                    await asyncio.sleep(0.05)
                    writer.write(b"%x\r\n%s\r\n" % (len(part), part))
                    await writer.drain()
                writer.write(b"0\r\n\r\n")
                await writer.drain()
        writer.close()

    def _parts(self, method: str, path: str) -> list[bytes]:
        if path.endswith("/logs"):
            return [b"\x01\0\0\0\0\0\0\x03one", b"\x02\0\0\0\0\0\0\x03two"]
        if path.endswith(("/get", "/archive")) and method == "get":
            return [b"a" * 100_000, b"b" * 100_000]
        if path in ("/images/json", "/networks", "/containers/json"):
            return [b"[]"]
        if path.endswith("/create"):
            return [b'{"Id": ', b'"c1"}']
        if path == "/containers/c1/json":
            return [b'{"Id": "c1", "Config": {"Tty": false}}']
        return [b"{}"]


async def _uploaded() -> AsyncIterator[bytes]:
    for _ in range(3):
        await asyncio.sleep(0.01)
        yield b"u" * 100_000


@pytest.fixture
async def carried(tmp_path: Path) -> AsyncIterator[tuple[Path, Slow]]:
    (tmp_path / "run").mkdir(mode=0o755)
    daemon, back = Slow(), tmp_path / "back.sock"
    servers = [await asyncio.start_unix_server(daemon, str(back)), await _front(back, tmp_path / "run/docker.sock")]
    yield tmp_path / "run/docker.sock", daemon
    for server in servers:
        server.close()
    await asyncio.sleep(0.05)  # the last connection's two ends close


async def test_every_call_is_answered_whole_over_the_socket_systemd_carries(carried: tuple[Path, Slow]) -> None:
    """None of them closes its half before it has the answer: each is one request on a connection that stays open."""
    path, daemon = carried
    api, saved = DockerApi(str(path), owner=ME), bytearray()

    async def save() -> int:
        await api.save_image("i", saved.extend, limit=1_000_000)
        return len(saved)

    calls: list[tuple[Callable[[], Awaitable[Any]], Any]] = [
        (api.info, {}),
        (api.containers, []),
        (lambda: api.create({"Image": "i"}, name="n1"), "c1"),
        (lambda: api.start("c1"), None),
        (lambda: api.kill("c1"), True),
        (lambda: api.log_tail("c1", limit=100), b"onetwo"),
        (lambda: api.archive("c1", "/out", limit=1_000_000), b"a" * 100_000 + b"b" * 100_000),
        (lambda: api.put_archive("c1", "/x", _uploaded()), None),
        (lambda: api.load_image(_uploaded()), None),
        (save, 200_000),
        (lambda: api.remove("c1"), None),
    ]
    for call, expected in calls:
        assert await asyncio.wait_for(call(), 20) == expected
    assert daemon.got["put /containers/c1/archive"] == daemon.got["post /images/load"] == 300_000
    async with api.one_connection() as one:
        assert await one.info() == {} and await one.log_tail("c1", limit=100) == b"onetwo"


async def test_control_a_client_that_closes_its_half_gets_no_answer_there(carried: tuple[Path, Slow]) -> None:
    path, _ = carried
    for closes in (False, True):
        reader, writer = await asyncio.open_unix_connection(str(path))
        writer.write(b"GET /v1.44/info HTTP/1.1\r\nHost: d\r\n\r\n")
        await writer.drain()
        if closes:
            await asyncio.sleep(0.02)
            writer.write_eof()
            assert b"{}" not in await asyncio.wait_for(reader.read(), 5), "the stand-in is no such proxy"
        else:
            assert b"{}" in await asyncio.wait_for(reader.readuntil(b"0\r\n\r\n"), 5)
        writer.close()


@pytest.mark.skipif(shutil.which("docker") is None, reason="needs the docker client")
async def test_what_the_scripts_ask_the_docker_client_for_is_answered_there(
    carried: tuple[Path, Slow], tmp_path: Path
) -> None:
    """The client itself, for the plain requests the host scripts make: a listing, an image and its archive, a log."""
    path, daemon = carried
    archive = tmp_path / "a.tar"
    archive.write_bytes(b"u" * 300_000)
    (tmp_path / "config").mkdir()
    env = {**os.environ, "DOCKER_HOST": f"unix://{path}", "DOCKER_CONFIG": str(tmp_path / "config")}
    env["DOCKER_API_VERSION"] = "1.44"

    def docker(*args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(["docker", *args], env=env, capture_output=True, text=True, timeout=30)

    for args in (("ps", "-aq"), ("image", "inspect", "i"), ("load", "-q", "-i", str(archive))):
        done = await asyncio.to_thread(docker, *args)
        assert done.returncode == 0, (args, done)
    assert daemon.got["post /images/load"] == 300_000
    said = await asyncio.to_thread(docker, "logs", "c1")
    assert (said.stdout, said.stderr) == ("one", "two"), said
