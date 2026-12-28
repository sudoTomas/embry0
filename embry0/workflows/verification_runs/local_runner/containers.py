"""A container's state as the daemon tells it, and running one of embry0's own to its end (spec 2026-12-10, 8.2).

An exit code is read from the container's state and nowhere else, and only when that state says the container ran and
ended: Docker answers exit code 0 for a container that was only created, and for one that is still running.
"""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Final

from embry0.workflows.verification_runs.local_runner.docker_api import DockerApi, DockerError

#: How often a container's state is read while it runs.
_EVERY_SECONDS: Final = 0.5
#: The most of a helper's output that is read.
_HELPER_LOG_BYTES: Final = 64 * 1024
#: Statuses of a container whose process has not ended (``removing``: read again until it is gone).
_ALIVE: Final = frozenset({"running", "paused", "restarting", "removing"})


class NeverRan(RuntimeError):
    """The container has no exit to read: it was created and not started, or the daemon lost it."""


@dataclass(frozen=True)
class Exit:
    code: int
    started: datetime
    finished: datetime
    #: Why the code is not the whole story: a process of the container was killed at its memory limit, or the daemon
    #: noted an error of its own.
    out_of_memory: bool = False
    error: str = ""

    @property
    def lasted(self) -> timedelta:
        return self.finished - self.started


def moment(value: Any) -> datetime | None:
    """A time as the daemon writes it (nanoseconds, UTC or an offset); None for its zero time, or anything else."""
    text = str(value or "")
    found = re.fullmatch(r"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(?:\.(\d+))?(Z|[+-]\d\d:\d\d)", text)
    if found is None:
        return None
    try:
        at = datetime.fromisoformat(
            f"{found[1]}.{(found[2] or '0')[:6].ljust(6, '0')}{found[3].replace('Z', '+00:00')}"
        ).astimezone(UTC)
    except (ValueError, OverflowError):
        return None
    return at if at.year > 1 else None


def started_at(container: Mapping[str, Any]) -> datetime | None:
    return moment((container.get("State") or {}).get("StartedAt"))


def exit_of(container: Mapping[str, Any]) -> Exit | None:
    """How ``container`` (an inspect's answer) ended; None while it runs. :class:`NeverRan` when it did not run to an
    exit, whatever its exit code field says."""
    state = container.get("State")
    if not isinstance(state, Mapping):
        raise NeverRan("the daemon gave the container no state")
    status = state.get("Status")
    if status in _ALIVE:
        return None
    code = state.get("ExitCode")
    started, finished = moment(state.get("StartedAt")), moment(state.get("FinishedAt"))
    if status != "exited" or state.get("Running") is not False or started is None or finished is None:
        raise NeverRan(f"the container is {status or 'in no state'} and never ran to an exit")
    if isinstance(code, bool) or not isinstance(code, int) or not 0 <= code <= 255:
        raise NeverRan("the container's state names no exit code")
    # Of any process in the container, not only its first: `... | tail` can lose the one that counted and answer 0.
    return Exit(code, started, finished, state.get("OOMKilled") is True, str(state.get("Error") or "")[:300])


async def run_helper(
    api: DockerApi,
    payload: Mapping[str, Any],
    *,
    seconds: float,
    now: Callable[[], datetime],
    sleep: Callable[[float], Awaitable[Any]],
    fill: Callable[[str], Awaitable[None]] | None = None,
) -> tuple[int, str]:
    """Run one of embry0's own containers to its end: its exit code, from its state, and what it wrote. ``fill``
    writes into it before it starts. It is removed whatever happens; :class:`DockerError` past ``seconds``, and
    :class:`NeverRan` when it did not run."""
    container = await api.create(payload)
    try:
        if fill is not None:
            await fill(container)
        await api.start(container)
        until = now() + timedelta(seconds=seconds)
        while True:
            found = await api.inspect(container)
            if found is None:
                raise NeverRan("the container is gone")
            ended = exit_of(found)
            if ended is not None:
                break
            if now() >= until:
                raise DockerError(f"a helper container did not end within {int(seconds)} seconds")
            await sleep(_EVERY_SECONDS)
        output = await api.log_tail(container, limit=_HELPER_LOG_BYTES)
        return ended.code, output.decode("utf-8", errors="replace")
    finally:
        await api.remove(container)
