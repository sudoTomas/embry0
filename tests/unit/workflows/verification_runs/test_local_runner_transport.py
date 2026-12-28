"""Which socket the local runner talks to (spec 2026-12-10, 8.1), on real unix sockets of the test's own.

The test's user stands for root: it owns the directory and the sockets, and listens on them.
"""

from __future__ import annotations

import asyncio
import json
import os
import socket
from collections.abc import AsyncIterator
from pathlib import Path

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
