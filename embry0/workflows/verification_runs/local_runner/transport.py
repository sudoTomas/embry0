"""The one way to the verify daemon: its socket, connected to only when it is the one root made (spec 2026-12-10, 8.1).

The orchestrator can hold the sockets of several daemons, and a sweep deletes every container of the one it talks to.
So a path is not trusted to lead where it did a moment ago. Each connection opens the socket's directory and the socket
themselves, never through a link, and requires both to be root's and the directory writable by root alone; it then
connects to the very socket it opened, and requires the process that listens there to be root's.

That process is the system's service manager, which made the socket and hands each connection to the verify daemon as
the verify account. ``SO_PEERCRED`` names whoever called ``listen``, so a socket the account listens on itself answers
the account's uid and is refused. The uids are the host's as this process's user namespace sees them: in a container
whose ids are remapped, root's is not 0 and every connection is refused rather than guessed about.
"""

from __future__ import annotations

import os
import socket as sockets
import stat
import struct
from collections.abc import Iterable
from typing import Final

import httpcore
import httpx

_LOOK: Final = os.O_PATH | os.O_NOFOLLOW | os.O_CLOEXEC
_PEER: Final = struct.Struct("3i")  # pid, uid, gid


class SocketRefused(httpcore.ConnectError):
    """The path does not lead to the socket root made."""


def _open(path: str, owner: int) -> int:
    """The socket at ``path``, open by its handle; :class:`SocketRefused` when it is not ``owner``'s, or could be
    replaced by anyone else."""
    above, _, name = path.rpartition("/")
    try:
        directory = os.open(above or "/", _LOOK | os.O_DIRECTORY)
    except OSError as exc:
        raise SocketRefused(f"the verify daemon's socket directory cannot be opened ({type(exc).__name__})") from exc
    try:
        found = os.fstat(directory)
        if found.st_uid != owner or found.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
            raise SocketRefused("the verify daemon's socket directory is not root's alone to change")
        try:
            handle = os.open(name, _LOOK, dir_fd=directory)
        except OSError as exc:
            raise SocketRefused(f"the verify daemon has no socket ({type(exc).__name__})") from exc
    finally:
        os.close(directory)
    found = os.fstat(handle)
    if not stat.S_ISSOCK(found.st_mode) or found.st_uid != owner:
        os.close(handle)
        raise SocketRefused("the verify daemon's socket is a link, no socket, or not root's")
    return handle


class _Checked(httpcore.AsyncNetworkBackend):
    def __init__(self, owner: int, *, once: bool) -> None:
        self._owner, self._once, self._made = owner, once, False
        self._connect = httpcore.AnyIOBackend()

    async def connect_unix_socket(
        self, path: str, timeout: float | None = None, socket_options: Iterable[httpcore.SOCKET_OPTION] | None = None
    ) -> httpcore.AsyncNetworkStream:
        if self._once and self._made:
            raise SocketRefused("the connection the verify daemon was recognised on has ended")
        handle = _open(path, self._owner)
        try:
            stream = await self._connect.connect_unix_socket(f"/proc/self/fd/{handle}", timeout, socket_options)
        finally:
            os.close(handle)
        peer = stream.get_extra_info("socket").getsockopt(sockets.SOL_SOCKET, sockets.SO_PEERCRED, _PEER.size)
        if _PEER.unpack(peer)[1] != self._owner:
            await stream.aclose()
            raise SocketRefused("the process that listens on the verify daemon's socket is not root's")
        self._made = True
        return stream


class VerifySocket(httpx.AsyncHTTPTransport):
    """HTTP over the socket at ``path``, checked at every connection. With ``once`` there is one connection and never
    another: what was learnt of the daemon on it holds for all that is asked on it."""

    def __init__(self, path: str, *, owner: int = 0, once: bool = False) -> None:
        super().__init__(uds=path)
        self._pool = httpcore.AsyncConnectionPool(
            uds=path,
            max_connections=1 if once else 10,
            keepalive_expiry=None if once else 5.0,
            network_backend=_Checked(owner, once=once),
        )
