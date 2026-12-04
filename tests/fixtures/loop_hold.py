"""How long some work holds an asyncio event loop, told from a stall of the runner.

A test that bounds a hold by the longest wall-clock gap between two ticks of the loop times the runner too: a runner
that stops the test's processes, or gives them no CPU for a while, makes such a gap with nothing holding the loop
(#769). :func:`measure` ticks the loop every :data:`TICK` and reads two measures from it.

``busiest`` is the most CPU time the process spent between two ticks of the loop. A fold computed on the loop
spends it, and so does a big answer unpickled by an executor's thread; a call that waits on a worker process spends
next to none, and a runner short of CPU adds none.

``held`` is the longest gap between two ticks of the loop, less the time in it a sentinel stalled as well. The
sentinel is a child process that writes the monotonic clock, which every process shares, to a file every
:data:`TICK`. Nothing the test's process does stops it ticking, not even a block that keeps the interpreter's lock
without the CPU, so whatever holds the loop counts. A runner that stops the test's processes or gives them no CPU
stalls the sentinel with them, and that time is taken out; a stop of the test's process alone is not, and counts.

The ticks start before the work does: work that blocks the loop before its first await that suspends would
otherwise run before the first tick, and measure as no hold at all.
"""

from __future__ import annotations

import asyncio
import contextlib
import itertools
import os
import struct
import subprocess
import sys
import tempfile
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import IO, Final, NamedTuple

#: How often the loop's ticker and the sentinel tick.
TICK: Final = 0.005
#: A sentinel that went this long without a tick did not get to run: the runner stopped it, or gave it no CPU.
STALLED: Final = 4 * TICK
#: The sentinel's program: the monotonic clock, eight bytes at a time, every ``TICK``, for as long as the process
#: whose pid is its first argument is its parent. A test process killed outright takes it along within a tick.
SENTINEL: Final = f"""
import os, struct, sys, time
parent = int(sys.argv[1])
while os.getppid() == parent:
    if os.write(1, struct.pack("d", time.monotonic())) != 8:
        sys.exit("the sentinel's write was cut short")
    time.sleep({TICK})
"""
#: How long the sentinel may take to start, and to tick once more once the window is over.
STARTS_WITHIN: Final = 30.0
CLOSES_WITHIN: Final = 1.0


class Hold(NamedTuple):
    """How the event loop fared while some work ran."""

    took: float  #: how long the work took
    busiest: float  #: the most CPU time the process spent between two ticks of the loop
    held: float  #: the longest the loop went without a tick while the sentinel ticked on
    at: float  #: when that began, counted from the work's start
    longest: float  #: the longest the loop went without a tick, by the wall clock


def alone(loop: list[float], sentinel: list[float]) -> tuple[float, float]:
    """The longest gap between two of the loop's ticks once the time the sentinel stalled in it is taken out, and
    when the gap began.

    A stall is a gap of :data:`STALLED` or more between two of the sentinel's ticks: before its first tick and after
    its last, nothing is taken out.
    """
    stalls = [(a, b) for a, b in itertools.pairwise(sentinel) if b - a >= STALLED]
    held, at = 0.0, loop[0]
    for a, b in itertools.pairwise(loop):
        if b - a > held:
            left = b - a - sum(max(0.0, min(b, d) - max(a, c)) for c, d in stalls)
            if left > held:
                held, at = left, a
    return held, at


def _written(out: IO[bytes]) -> int:
    return os.fstat(out.fileno()).st_size


@contextlib.asynccontextmanager
async def sentinel() -> AsyncIterator[list[float]]:
    """A sentinel ticking through the block: the times it ticked, filled in once the block is over.

    It has ticked before the block starts and, when the block ends without an error, once more after it, so a stop
    of the runner that was still going as the block ended is closed by a tick, not counted as the loop's. A sentinel
    that stops during the block fails it. It writes to a file, not a pipe: a pipe nobody reads during the block would
    fill, and stop it ticking; an unlinked one, which nothing outlives.
    """
    ticks: list[float] = []
    with tempfile.TemporaryFile() as out:
        process = subprocess.Popen([sys.executable, "-I", "-S", "-c", SENTINEL, str(os.getpid())], stdout=out)
        try:
            deadline = time.monotonic() + STARTS_WITHIN
            while not _written(out):
                assert process.poll() is None and time.monotonic() < deadline, "the sentinel never ticked"
                await asyncio.sleep(TICK)
            yield ticks
            size, deadline = _written(out), time.monotonic() + CLOSES_WITHIN
            while _written(out) == size and process.poll() is None and time.monotonic() < deadline:
                await asyncio.sleep(TICK / 5)
            assert process.poll() is None, (
                f"the sentinel stopped during the window ({process.returncode}): nothing after its last tick was "
                "told from a stall of the runner"
            )
        finally:
            process.kill()
            process.wait()
        out.seek(0)
        stamps = out.read()
    ticks += (t for (t,) in struct.iter_unpack("d", stamps[: len(stamps) - len(stamps) % 8]))


async def measure(work: Callable[[], Awaitable[object]]) -> Hold:
    """How the event loop fared while ``work`` ran: :class:`Hold`, as the module says."""
    ticks: list[float] = []
    busiest = 0.0
    done = False
    ticking = asyncio.Event()

    async def tick() -> None:
        nonlocal busiest
        ticks.append(time.monotonic())
        last_cpu = time.process_time()
        ticking.set()
        while not done:
            await asyncio.sleep(TICK)
            ticks.append(time.monotonic())
            cpu = time.process_time()
            busiest, last_cpu = max(busiest, cpu - last_cpu), cpu

    async with sentinel() as stamps:
        ticker = asyncio.create_task(tick())
        try:
            await ticking.wait()
            started = time.monotonic()
            await work()
            took = time.monotonic() - started
        finally:
            done = True
            await ticker
    held, at = alone(ticks, stamps)
    return Hold(took, busiest, held, max(at - started, 0.0), max(b - a for a, b in itertools.pairwise(ticks)))
