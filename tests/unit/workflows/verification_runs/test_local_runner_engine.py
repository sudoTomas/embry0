"""The local_runner backend under the real engine and its table, the daemon faked (spec 2026-12-10, 8.2 and 13): what
neither side's own tests show, the row a run ends with."""

from __future__ import annotations

import asyncio
from datetime import timedelta
from typing import Any

import httpx
import pytest

from embry0.storage.database import DatabasePool
from embry0.storage.repositories.verification_runs import VerificationRunsRepository
from embry0.workflows.verification_runs.backend import RunRequest
from embry0.workflows.verification_runs.engine import VerificationRunEngine
from embry0.workflows.verification_runs.local_runner import LocalRunnerBackend, payloads
from tests.unit.workflows.verification_runs.docker_daemon import IMAGE, Daemon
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
    return VerificationRunEngine(repo, {"local_runner": backend}, now=clock.now, sleep=clock.sleep)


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
