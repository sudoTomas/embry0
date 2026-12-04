"""The loop-hold measure (tests/fixtures/loop_hold.py) counts what holds the loop, not what stalls the runner.

- A gap of the loop counts only for the time the sentinel ticked on in it; with no stall of the sentinel, all of it.
- The sentinel ticks through a block that keeps the interpreter's lock without the CPU: it is a process of its own,
  so such a block counts as held for as long as the runner runs the sentinel.
- A stop of the test's whole process group is not counted, one that ends as the work does included, when the
  sentinel is the last to run again.
- A sentinel that stops during the window fails the measure.
- A test process killed outright leaves no sentinel behind.

The cases that stop a process group run in a child process in a session of its own, so they stop nothing else.
"""

from __future__ import annotations

import asyncio
import ctypes
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from tests.fixtures.loop_hold import SENTINEL, STALLED, TICK, alone, measure, sentinel

ROOT = Path(__file__).resolve().parents[2]
LINUX = pytest.mark.skipif(sys.platform != "linux", reason="reads the processes from /proc")

#: Two stops of the child's process group, each 0.5 s, the child printing what it measured for each: one in the
#: middle of the work, and one as the work ends, after which the child runs again 0.3 s before its sentinel does.
GROUP_STOPS = """
import asyncio, json, os, signal, subprocess, sys
sys.path.insert(0, sys.argv[1])
from tests.fixtures.loop_hold import measure

me = os.getpid()

def later(*steps):
    # From a session of its own, which the stops leave running.
    code = "import os, signal, time\\n" + "".join(f"time.sleep({d}); os.kill({pid}, {sig})\\n" for d, pid, sig in steps)
    subprocess.Popen([sys.executable, "-I", "-S", "-c", code], start_new_session=True)

async def midway():
    later((0.1, -me, int(signal.SIGSTOP)), (0.5, -me, int(signal.SIGCONT)))
    await asyncio.sleep(1.0)

async def as_it_ends():
    await asyncio.sleep(0.1)
    later((0.5, me, int(signal.SIGCONT)), (0.3, -me, int(signal.SIGCONT)))
    os.killpg(me, signal.SIGSTOP)

async def main():
    for name, work in (("midway", midway), ("as it ends", as_it_ends)):
        print(json.dumps({"name": name, **(await measure(work))._asdict()}), flush=True)

asyncio.run(main())
"""

#: A child that starts a sentinel and waits inside its window, to be killed there.
IN_A_WINDOW = """
import asyncio, sys
sys.path.insert(0, sys.argv[1])
from tests.fixtures.loop_hold import sentinel

async def main():
    async with sentinel():
        print("ticking", flush=True)
        await asyncio.sleep(60)

asyncio.run(main())
"""


def _stat(pid: int) -> tuple[str, int] | None:
    """The state and the parent of process ``pid``, or None once it is gone."""
    try:
        fields = Path(f"/proc/{pid}/stat").read_text().rpartition(")")[2].split()
    except (FileNotFoundError, ProcessLookupError, PermissionError):
        return None
    return fields[0], int(fields[1])


def _is_sentinel(pid: int) -> bool:
    try:
        return SENTINEL.encode() in Path(f"/proc/{pid}/cmdline").read_bytes()
    except (FileNotFoundError, ProcessLookupError, PermissionError):
        return False


def _sentinel_running(pid: int) -> bool:
    """Whether ``pid`` is a sentinel still running: not gone, not a zombie, and not another program by now."""
    stat = _stat(pid)
    return stat is not None and stat[0] != "Z" and _is_sentinel(pid)


def _sentinels_of(parent: int) -> list[int]:
    found = []
    for entry in Path("/proc").iterdir():
        if entry.name.isdigit():
            stat = _stat(int(entry.name))
            if stat is not None and stat[1] == parent and _sentinel_running(int(entry.name)):
                found.append(int(entry.name))
    return found


def _end(child: subprocess.Popen[str]) -> None:
    """Kill ``child`` and its process group, stopped or not, and close its pipe."""
    for sig in (signal.SIGCONT, signal.SIGKILL):
        try:
            os.killpg(child.pid, sig)
        except ProcessLookupError:
            break
    child.wait()
    if child.stdout is not None:
        child.stdout.close()


def test_a_gap_counts_only_for_the_time_the_sentinel_ticked_on_in_it() -> None:
    on_time = [i * TICK for i in range(401)]  # two seconds of ticks
    loop = [0.0, TICK, 1.5 + TICK, 1.5 + 2 * TICK]  # the loop held 1.5 s from its second tick
    assert alone(loop, on_time) == pytest.approx((1.5, TICK)), "the sentinel ticked through it: all of it counts"
    stalled = [t for t in on_time if t <= 0.1 or t >= 1.4]
    assert alone(loop, stalled)[0] == pytest.approx(0.2), "the sentinel stalled from 0.1 s to 1.4 s of it"
    assert alone(loop, [0.0, 2.0])[0] == 0.0, "the sentinel stalled through all of it"
    late = [i * STALLED * 0.9 for i in range(120)]
    assert alone(loop, late)[0] == pytest.approx(1.5), "a sentinel late by less than a stall did not stall"
    assert alone(loop, [])[0] == pytest.approx(1.5), "with no sentinel ticks nothing is taken out"
    assert alone(loop, [t for t in on_time if t <= 0.1])[0] == pytest.approx(1.5), "nor after its last tick"


@LINUX
async def test_the_sentinel_ticks_through_a_block_that_keeps_the_interpreter_s_lock() -> None:
    """A thread could not: reading the clock and keeping the time both need the lock, so a thread ticks only at the
    block's edges, where the lock changes hands, and a tick :data:`STALLED` or more inside them is the sentinel's
    alone. How many of those there are depends on the runner, which may starve the sentinel for most of the block
    (that time is then a stall, rightly not counted as held): two or more is a sentinel that ticked on."""
    async with sentinel() as ticks:
        await asyncio.sleep(0.05)
        started = time.monotonic()
        ctypes.pythonapi.usleep(500_000)  # a call through PyDLL keeps the lock; sleeping, it spends no CPU
        ended = time.monotonic()
        await asyncio.sleep(0.05)
    inside = sum(started + STALLED < t < ended - STALLED for t in ticks)
    assert inside >= 2, (
        f"the sentinel ticked {inside} times inside a block of {ended - started:.3f}s that kept the interpreter's "
        "lock, its edges left out"
    )


@LINUX
async def test_a_sentinel_that_stops_during_the_window_fails_the_measure() -> None:
    async def kill_the_sentinel() -> None:
        await asyncio.sleep(0.05)
        (pid,) = _sentinels_of(os.getpid())
        os.kill(pid, signal.SIGKILL)
        await asyncio.sleep(0.05)

    with pytest.raises(AssertionError, match="the sentinel stopped during the window"):
        await measure(kill_the_sentinel)


@LINUX
def test_a_stop_of_the_whole_process_group_is_not_counted() -> None:
    child = subprocess.Popen(
        [sys.executable, "-c", GROUP_STOPS, str(ROOT)],
        stdout=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    try:
        out, _ = child.communicate(timeout=60)
    finally:
        _end(child)
    holds = [json.loads(line) for line in out.splitlines()]
    assert [hold["name"] for hold in holds] == ["midway", "as it ends"], f"the child measured {out!r}"
    for hold in holds:
        assert hold["longest"] > 0.45, f"the stop of 0.5 s did not land in the window: {hold}"
        assert hold["held"] < 0.25, f"a stop of the whole process group counted as a hold: {hold}"


@LINUX
def test_a_test_process_killed_outright_leaves_no_sentinel() -> None:
    child = subprocess.Popen(
        [sys.executable, "-c", IN_A_WINDOW, str(ROOT)],
        stdout=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    found: list[int] = []
    try:
        assert child.stdout is not None
        assert child.stdout.readline() == "ticking\n", "the child never got into its window"
        found = _sentinels_of(child.pid)
        assert len(found) == 1, f"the child's sentinels: {found}"
        os.kill(child.pid, signal.SIGKILL)
        child.wait()
        deadline = time.monotonic() + 5
        while _sentinel_running(found[0]) and time.monotonic() < deadline:
            time.sleep(TICK)
        assert not _sentinel_running(found[0]), "the sentinel outlived the test process it ticked for"
    finally:
        _end(child)
        for pid in found:
            if _sentinel_running(pid):
                os.kill(pid, signal.SIGKILL)
