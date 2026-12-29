"""The local_runner backend under the real engine and its table, the daemon faked (spec 2026-12-10, 8.2 and 13): what
neither side's own tests show, the row a run ends with."""

from __future__ import annotations

import asyncio
from datetime import timedelta
from typing import Any

import httpx
import pytest

from embry0.settings.sections.verification_runs import VERIFICATION_RUNS
from embry0.storage.database import DatabasePool
from embry0.storage.repositories.verification_runs import VerificationRunsRepository
from embry0.workflows.verification_runs.backend import RunRequest
from embry0.workflows.verification_runs.engine import VerificationRunEngine, _kept_request
from embry0.workflows.verification_runs.local_runner import LocalRunnerBackend, payloads
from tests.unit.workflows.verification_runs.docker_daemon import IMAGE, PROBE, Daemon
from tests.unit.workflows.verification_runs.local_runner_clock import Clock
from tests.unit.workflows.verification_runs.test_engine import _job, _request
from tests.unit.workflows.verification_runs.test_local_runner import PATHS, Fetched, Store

pytestmark = [pytest.mark.requires_postgres]


def _local(**over: Any) -> RunRequest:
    return _request(backend="local_runner", runner_image=IMAGE, workflow_repository="", **over)  # type: ignore[no-any-return]


def _engine(db: DatabasePool, daemon: Daemon, clock: Clock) -> VerificationRunEngine:
    repo = VerificationRunsRepository(db)
    backend = LocalRunnerBackend(
        PATHS, daemon.api(), Fetched(), settings=Store(), runs=repo, now=clock.now, sleep=clock.sleep
    )
    engine = VerificationRunEngine(repo, {"local_runner": backend}, now=clock.now, sleep=clock.sleep)
    backend.wake = engine.wake
    return engine


async def _verdict(db: DatabasePool, daemon: Daemon, clock: Clock, **over: Any) -> tuple[str, str | None, int | None]:
    await _job(db)
    engine, request = _engine(db, daemon, clock), _local(**over)
    verdict = await engine.run(request, round=0, attempt=1)
    row = await engine.repo.get(request.run_id) or {}
    assert row["status"] == verdict.status, (row, verdict)
    return row["status"], row["reason"], row["exit_code"]


@pytest.mark.parametrize(("code", "status"), [(0, "passed"), (1, "failed")])
async def test_a_run_s_row_says_what_its_container_s_state_said(
    db_with_migrations: DatabasePool, code: int, status: str
) -> None:
    clock = Clock()
    daemon = Daemon(clock.now, runner_ends=(code, b"ok\n", 40))
    assert await _verdict(db_with_migrations, daemon, clock) == (status, None, code)
    assert daemon.containers == {}


async def test_a_short_run_s_verdict_waits_for_no_poll_and_has_its_start(db_with_migrations: DatabasePool) -> None:
    """Its engine would next look a quarter of an hour later; the backend's own clock is another, which does not wait
    for it."""
    await _job(db_with_migrations)
    clock, slow = Clock(), Clock()
    daemon = Daemon(clock.now, runner_ends=(0, b"ok\n", 3))
    engine, request = _engine(db_with_migrations, daemon, clock), _local(poll_seconds_min=600, poll_seconds_max=600)
    asleep = asyncio.Event()

    async def never(_seconds: float) -> None:
        await asleep.wait()

    engine.sleep = never
    engine.now = slow.now
    verdict = await asyncio.wait_for(engine.run(request, round=0, attempt=1), 20)
    row = await engine.repo.get(request.run_id) or {}
    assert verdict.status == "passed" and row["started_at"] is not None, row


async def test_a_run_whose_output_no_database_holds_still_ends(db_with_migrations: DatabasePool) -> None:
    """NUL and lone surrogates, in the output, in a file's name and in a failing test's."""
    clock = Clock()
    junit = b'<testsuite><testcase classname="a" name="b&#xFFFD;"><failure>x</failure></testcase></testsuite>'
    log = b"nul \x00 here\nFAILED tests/test_a.py::test_\x00b - boom\n"
    daemon = Daemon(clock.now, runner_ends=(1, log, 5), out={"r-\udcff.xml": junit, "p.txt": log})
    assert await _verdict(db_with_migrations, daemon, clock) == ("failed", None, 1)


async def test_a_run_past_its_timeout_is_recorded_timed_out(db_with_migrations: DatabasePool) -> None:
    clock = Clock()
    daemon = Daemon(clock.now, runner_ends=None)
    assert await _verdict(db_with_migrations, daemon, clock, timeout_minutes=5) == ("timed_out", None, None)
    assert daemon.containers == {}


async def test_a_run_whose_daemon_kept_something_is_an_error(db_with_migrations: DatabasePool) -> None:
    clock = Clock()
    daemon = Daemon(clock.now)

    def leave(d: Daemon) -> None:
        d.volumes["left"] = {"Name": "left", "Driver": "local", "Options": None, "Labels": None}
        d.stuck.add("left")

    daemon.leaves = leave
    assert await _verdict(db_with_migrations, daemon, clock) == ("error", "sweep_failed", None)


async def test_a_daemon_lost_for_good_is_an_error_within_the_run_s_deadline(db_with_migrations: DatabasePool) -> None:
    clock = Clock()
    daemon = Daemon(clock.now, runner_ends=None)
    daemon.leaves = lambda d: setattr(d, "broken", lambda _r: httpx.Response(500, json={"message": "no"}))
    begun = clock.at
    assert await _verdict(db_with_migrations, daemon, clock, timeout_minutes=5) == ("error", "backend_down", None)
    assert clock.at - begun < timedelta(minutes=5 + 30 + 10)


async def test_a_new_engine_follows_the_run_a_restart_left(db_with_migrations: DatabasePool) -> None:
    await _job(db_with_migrations)
    clock = Clock()
    daemon = Daemon(clock.now, runner_ends=None)
    first, request = _engine(db_with_migrations, daemon, clock), _local()
    waiter = asyncio.create_task(first.run(request, round=0, attempt=1))
    while (await first.repo.get(request.run_id) or {}).get("status") != "running":
        await asyncio.sleep(0.01)
    follower = first.backends["local_runner"]._known[request.run_id].task  # type: ignore[attr-defined]  # noqa: SLF001
    for task in (waiter, follower):
        task.cancel()
    await asyncio.gather(waiter, follower, return_exceptions=True)
    assert len(daemon.of_role(payloads.RUNNER_ROLE)) == 1 and daemon.runner["State"]["Running"]

    second = _engine(db_with_migrations, daemon, clock)
    await second.backends["local_runner"].check()  # type: ignore[attr-defined]
    daemon.finish(0)
    # The node that runs again asks for the same attempt, and gets the run it had (section 4).
    verdict = await second.run(_local(), round=0, attempt=1)
    assert (verdict.run_id, verdict.status) == (request.run_id, "passed")
    assert len(daemon.of_role(payloads.RUNNER_ROLE)) == 1, "the command ran once"


async def test_a_run_a_restart_found_waiting_runs_in_the_next_process(db_with_migrations: DatabasePool) -> None:
    await _job(db_with_migrations)
    clock = Clock()
    daemon = Daemon(clock.now)
    first, request = _engine(db_with_migrations, daemon, clock), _local()
    busy: Any = first.backends["local_runner"]

    async def full(_most: int) -> bool:
        return False

    busy._room = full  # noqa: SLF001 - another run holds the daemon
    waiter = asyncio.create_task(first.run(request, round=0, attempt=1))
    while (await first.repo.get(request.run_id) or {}).get("status") != "dispatched":
        await asyncio.sleep(0.01)
    tasks = (waiter, busy._known[request.run_id].task)  # noqa: SLF001
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
    assert daemon.of_role(payloads.RUNNER_ROLE) == []

    verdict = await _engine(db_with_migrations, daemon, clock).run(_local(), round=0, attempt=1)
    assert (verdict.run_id, verdict.status) == (request.run_id, "passed"), verdict


@pytest.mark.parametrize("when", ["before the run", "during it"])
async def test_a_refusal_in_words_no_database_holds_is_still_recorded(
    db_with_migrations: DatabasePool, when: str
) -> None:
    """A daemon's message is a run's to choose, NUL and half a surrogate pair included."""

    def broken(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, content=b'{"message": "no \\u0000 \\ud800 way"}')

    clock = Clock()
    daemon = Daemon(clock.now)
    if when == "during it":
        daemon.leaves = lambda d: setattr(d, "broken", broken)
        assert await _verdict(db_with_migrations, daemon, clock, timeout_minutes=5) == ("error", "backend_down", None)
        return
    await _job(db_with_migrations)
    daemon.broken = broken
    engine, request = _engine(db_with_migrations, daemon, clock), _local()
    await engine.backends["local_runner"].check()  # type: ignore[attr-defined]
    verdict = await engine.run(request, round=0, attempt=1)
    row = await engine.repo.get(request.run_id) or {}
    assert (row["status"], row["reason"]) == ("error", "backend_down"), verdict
    assert "no \ufffd \ufffd way" in verdict.detail


@pytest.mark.parametrize(
    ("over", "kept"),
    [
        ({}, False),
        ({"local_probe_image": PROBE}, False),
        ({"backend": "local_runner", "runner_image": IMAGE, "workflow_repository": ""}, False),
        (
            {
                "backend": "local_runner",
                "runner_image": IMAGE,
                "workflow_repository": "",
                "local_probe_image": PROBE,
            },
            True,
        ),
    ],
)
def test_a_row_names_the_probe_image_only_where_its_backend_reads_it(over: dict[str, Any], kept: bool) -> None:
    """A release from before the key refuses a row's settings with it: after a rollback the run could not be read."""
    stored = _kept_request(_request(**over))["settings"]
    assert ("local_probe_image" in stored) is kept
    assert VERIFICATION_RUNS.validate(dict(stored)).local_probe_image == (PROBE if kept else "")
