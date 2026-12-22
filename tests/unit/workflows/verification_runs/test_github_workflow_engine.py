"""The github_workflow backend under the real engine, GitHub mocked (spec 2026-12-10, sections 7.6, 13 and 17).

What neither side's own tests show: the deadline's stop reaching the backend's force-cancel, within a bound that does
not grow with the poll setting; a registry that cannot be read for one poll not ending a run that is still running;
and an end whose first record did not land recorded with its output.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
from typing import Any

import httpx
import pytest

from embry0.services.credentials.resolver import CredentialUnavailableError, ResolvedCredential
from embry0.storage.database import DatabasePool
from embry0.storage.repositories.verification_runs import VerificationRunsRepository
from embry0.workflows.verification_runs.engine import Ending, VerificationRunEngine
from tests.unit.workflows.verification_runs.test_engine import START, Clock, _job, _left_stopping, _request
from tests.unit.workflows.verification_runs.test_github_workflow import (
    GitHub,
    Repos,
    Resolver,
    _backend,
    _ours,
    _result,
    _zip,
)

pytestmark = [pytest.mark.requires_postgres]


def _engine(db: DatabasePool, github: GitHub, **over: Any) -> tuple[VerificationRunEngine, Clock]:
    clock = Clock()
    backend, _ = _backend(github, repos=Repos(), **over)
    backend.now = clock.now
    engine = VerificationRunEngine(
        VerificationRunsRepository(db), {"github_workflow": backend}, now=clock.now, sleep=clock.sleep
    )
    return engine, clock


def _cancels(github: GitHub) -> list[str]:
    return [r.url.path.rsplit("/", 1)[-1] for r in github.requests if r.method == "POST" and "cancel" in r.url.path]


@dataclass
class Stuck(GitHub):
    """A run that a cancel does not stop, and a force-cancel does (7.6), which GitHub shows only on the third read of
    the run after it: the stop's grace covers the force-cancel and two more tries to see it ended."""

    forced: bool = False
    reads_after: int = 0

    def handler(self, request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path.endswith("/force-cancel"):
            self.forced = True
        elif self.forced and request.method == "GET" and request.url.path.endswith("/actions/runs/900"):
            self.reads_after += 1
            if self.reads_after == 3:
                self.run = {**self.run, "status": "completed", "conclusion": "cancelled"}
                self.etag = '"run-etag-forced"'
        return super().handler(request)


def _stuck() -> Stuck:
    return Stuck(
        dispatch=httpx.Response(200, json={"workflow_run_id": 900, "html_url": "https://github.invalid/r/900"}),
        run={"id": 900, "status": "in_progress"},
    )


@pytest.mark.parametrize(("poll_min", "poll_max"), [(15, 60), (60, 600), (300, 600), (600, 600)])
async def test_a_run_past_its_deadline_is_cancelled_then_force_cancelled_within_three_minutes(
    db_with_migrations: DatabasePool, poll_min: int, poll_max: int
) -> None:
    """Section 13: past the deadline, the run is cancelled, then force-cancelled, and recorded timed_out. The stop
    made at the deadline goes on long enough for the force-cancel two minutes after the first cancel (7.6), and to see
    the run ended by it, and never more than three minutes, whatever the poll setting: a run stuck past its deadline
    never reaches the overdue dead-man (deadline plus 15 minutes)."""
    await _job(db_with_migrations)
    github = _stuck()
    engine, _clock = _engine(db_with_migrations, github)
    request = _request(timeout_minutes=5, queue_timeout_minutes=1, poll_seconds_min=poll_min, poll_seconds_max=poll_max)
    verdict = await engine.run(request, round=0, attempt=1)
    row = await engine.repo.get(request.run_id) or {}
    cancels, past = _cancels(github), row["finished_at"] - row["deadline_at"]
    assert verdict.status == "timed_out", verdict
    assert cancels[0] == "cancel" and cancels[-1] == "force-cancel", f"past its deadline the run was asked {cancels}"
    assert row["report"]["stopped"]["seen_ended"] is True, f"the force-cancelled run was never seen ended: {row}"
    assert past <= timedelta(minutes=3), f"poll {poll_min}/{poll_max}: the stop ended {past} past the deadline"


async def test_the_reconcile_s_stop_past_a_deadline_reaches_the_force_cancel(db_with_migrations: DatabasePool) -> None:
    """A stop a restart left behind, resumed by the reconcile past its run's deadline, has the same grace."""
    await _job(db_with_migrations)
    github = _stuck()
    engine, clock = _engine(db_with_migrations, github)
    request = _request()
    github.runs = [_ours(request, 900)]
    backend = engine.backends["github_workflow"]
    await _left_stopping(engine, backend, request, Ending("timed_out"), deadline=timedelta(minutes=30), findable=True)
    clock.at = START + timedelta(minutes=31)
    assert await engine.reconcile() == 1
    await engine.settle()
    row = await engine.repo.get(request.run_id) or {}
    assert row["status"] == "timed_out" and _cancels(github)[-1] == "force-cancel", (row["status"], _cancels(github))
    assert row["report"]["stopped"]["seen_ended"] is True, row["report"]


async def test_a_stop_that_never_sees_its_run_end_gives_up_at_its_bound_not_a_try_later(
    db_with_migrations: DatabasePool,
) -> None:
    """A stop sleeps no further than its end: one resumed 200 seconds before its run's deadline (past the grace),
    trying every 15 seconds, gives up at the deadline itself, not at the try after it."""
    await _job(db_with_migrations)
    github = GitHub(
        dispatch=httpx.Response(200, json={"workflow_run_id": 900, "html_url": "https://github.invalid/r/900"}),
        run={"id": 900, "status": "in_progress"},  # never ends, cancelled or not
    )
    engine, clock = _engine(db_with_migrations, github)
    request = _request()
    github.runs = [_ours(request, 900)]
    backend = engine.backends["github_workflow"]
    await _left_stopping(engine, backend, request, Ending("superseded"), deadline=timedelta(seconds=200), findable=True)
    assert await engine.reconcile() == 1
    await engine.settle()
    row = await engine.repo.get(request.run_id) or {}
    assert row["report"]["stopped"]["seen_ended"] is False, row["report"]
    assert row["finished_at"] == row["deadline_at"], f"the stop gave up {row['finished_at'] - row['deadline_at']} late"


@dataclass
class NeverStarts(GitHub):
    """A run GitHub keeps queued until it is cancelled."""

    def handler(self, request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path.endswith("/cancel"):
            self.run = {**self.run, "status": "completed", "conclusion": "cancelled"}
            self.etag = '"run-etag-cancelled"'
        return super().handler(request)


@pytest.mark.parametrize(("poll_min", "poll_max"), [(15, 60), (600, 600)])
async def test_a_run_never_started_is_stopped_at_its_queue_deadline_whatever_the_poll(
    db_with_migrations: DatabasePool, poll_min: int, poll_max: int
) -> None:
    """The waiter's nap never runs past the queue's deadline while the run has not started: a run GitHub keeps
    queued ends queue_timeout at its queue deadline (here a minute after it was queued), not a poll later."""
    await _job(db_with_migrations)
    github = NeverStarts(
        dispatch=httpx.Response(200, json={"workflow_run_id": 900, "html_url": "https://github.invalid/r/900"}),
        run={"id": 900, "status": "queued"},
    )
    engine, _clock = _engine(db_with_migrations, github)
    request = _request(timeout_minutes=5, queue_timeout_minutes=1, poll_seconds_min=poll_min, poll_seconds_max=poll_max)
    verdict = await engine.run(request, round=0, attempt=1)
    row = await engine.repo.get(request.run_id) or {}
    took = row["finished_at"] - row["queued_at"]
    assert (verdict.status, verdict.reason) == ("error", "queue_timeout"), verdict
    assert took <= timedelta(minutes=1), (
        f"poll {poll_min}/{poll_max}: the queue deadline was noticed {took} after the queue"
    )


@dataclass
class OneBlip(Resolver):
    """A registry that cannot be read once, on the call ``blip_on``."""

    blip_on: int = 3
    calls: int = 0

    async def resolve_verify(self, repo: str, forge: str, *, job_id: str = "") -> ResolvedCredential:
        self.calls += 1
        if self.calls == self.blip_on:
            raise CredentialUnavailableError("the credential registry could not be read")
        return await super().resolve_verify(repo, forge, job_id=job_id)


async def test_a_registry_that_cannot_be_read_for_one_poll_never_ends_a_live_run(
    db_with_migrations: DatabasePool,
) -> None:
    """R1: the poll that cannot resolve the credential is read again at the next one; the run goes on to its own end
    rather than ending without a verdict while it still runs."""
    await _job(db_with_migrations)
    github = GitHub(
        dispatch=httpx.Response(200, json={"workflow_run_id": 900, "html_url": "https://github.invalid/r/900"}),
        run={"id": 900, "status": "in_progress"},
    )
    resolver = OneBlip()
    engine, clock = _engine(db_with_migrations, github, credentials=resolver)
    seen = 0

    original = clock.sleep

    async def sleep(seconds: float) -> None:
        nonlocal seen
        seen += 1
        if seen == 3:  # the run completes a few polls after the blip
            github.run = {"id": 900, "status": "completed", "conclusion": "success"}
            github.etag = '"run-etag-2"'
        await original(seconds)

    engine.sleep = sleep
    request = _request()
    github.archive = _zip({"result.json": _result(request)})
    verdict = await engine.run(request, round=0, attempt=1)
    assert resolver.calls > resolver.blip_on, "the registry was never read again after the blip"
    assert verdict.status == "passed", f"one unreadable registry read ended the run: {verdict}"


class RefusesOnce(VerificationRunsRepository):
    """The database refuses the first write of a failed run's end."""

    refused = False

    async def finish(self, run_id: str, **kw: Any) -> Any:
        if not self.refused and kw.get("status") == "failed":
            self.refused = True
            raise ConnectionError("the database went away for a moment")
        return await super().finish(run_id, **kw)


async def test_an_end_whose_first_record_did_not_land_keeps_its_output(db_with_migrations: DatabasePool) -> None:
    """The engine reads the end again (here: the same attempt asked for again after the write failed) and records the
    output from that read: a failed run's tail and files, which its fix round works from."""
    await _job(db_with_migrations)
    request = _request()
    github = GitHub(
        dispatch=httpx.Response(200, json={"workflow_run_id": 501, "html_url": "https://github.invalid/r/501"}),
        run={"id": 501, "status": "completed", "conclusion": "failure"},
        archive=_zip(
            {
                "result.json": _result(request, exit_code=1, tail="FAILED test_rounding: 2 != 3\n"),
                "out/junit.xml": b"<testsuite failures='1'/>",
            }
        ),
        jobs=[{"name": "run", "conclusion": "failure"}],
    )
    clock = Clock()
    backend, _ = _backend(github, repos=Repos())
    backend.now = clock.now
    engine = VerificationRunEngine(
        RefusesOnce(db_with_migrations), {"github_workflow": backend}, now=clock.now, sleep=clock.sleep
    )
    with pytest.raises(ConnectionError):
        await engine.run(request, round=0, attempt=1)
    await engine.run(request, round=0, attempt=1)
    row = await engine.repo.get(request.run_id) or {}
    assert row["status"] == "failed", row
    assert "test_rounding" in row["output_tail"], f"the failed run was recorded with no output: {row['output_tail']!r}"
