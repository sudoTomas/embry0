"""The verification-run engine (spec 2026-12-10, sections 4, 7.6, 9.1, 10 and 17), on its real table and the fake.

Every outcome of section 9.1 from the backend's answers; the row moving
through its statuses once; a run found again instead of started twice; one
active run per branch, a rename included; a stop that goes on whatever
``cancel`` answers; the output scrubbed before it is trimmed; a job's cancel;
and the runs nobody waits on any more.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from embry0.settings.sections.verification_runs import VERIFICATION_RUNS, VerificationRunsSettings
from embry0.storage.database import DatabasePool, StoredValueTooDeep
from embry0.storage.repositories.verification_runs import VerificationRunsRepository
from embry0.workflows.verification_runs.backend import (
    ACTIVE_STATUSES,
    Cancelled,
    Exited,
    NoVerdict,
    OutFile,
    Queued,
    Running,
    TimedOut,
)
from embry0.workflows.verification_runs.engine import Ending, VerificationRunEngine, new_request
from embry0.workflows.verification_runs.fake import FakeBackend, fake_backends

pytestmark = [pytest.mark.requires_postgres]

HEAD = "0123456789abcdef0123456789abcdef01234567"
OTHER_HEAD = "89abcdef0123456789abcdef0123456789abcdef"
START = datetime(2026, 12, 12, 9, 0, tzinfo=UTC)


@dataclass
class Clock:
    """The engine's time: each sleep moves it on, so a wait of hours takes no time."""

    at: datetime = START
    slept: list[float] = field(default_factory=list)

    def now(self) -> datetime:
        return self.at

    async def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.at += timedelta(seconds=seconds)


@dataclass
class Counted:
    started: list[tuple[str, float]] = field(default_factory=list)
    ended: list[tuple[str, str]] = field(default_factory=list)
    errors: list[tuple[str, str]] = field(default_factory=list)

    def verification_run_started(self, *, backend: str, queue_seconds: float) -> None:
        self.started.append((backend, queue_seconds))

    def verification_run_ended(self, *, backend: str, outcome: str, seconds: float | None) -> None:
        self.ended.append((backend, outcome))

    def verification_backend_error(self, *, backend: str, reason: str) -> None:
        self.errors.append((backend, reason))


def _settings(**over: Any) -> VerificationRunsSettings:
    values: dict[str, Any] = {
        "command": "bash scripts/gate.sh",
        "workflow_repository": "acme/verify",
        "poll_seconds_min": 15,
        "poll_seconds_max": 60,
        **over,
    }
    return VERIFICATION_RUNS.validate(values)


async def _job(db: DatabasePool, job_id: str = "job-1", status: str = "running") -> None:
    await db.execute(
        "INSERT INTO jobs (job_id, repo, task, status) VALUES ($1, 'acme/backend', 'fix', $2) "
        "ON CONFLICT (job_id) DO UPDATE SET status = EXCLUDED.status",
        job_id,
        status,
    )


def _request(job_id: str = "job-1", head: str = HEAD, repo: str = "acme/backend", **over: Any) -> Any:
    return new_request(
        job_id=job_id,
        repo=repo,
        forge="github",
        branch="feature",
        base_branch="main",
        head_sha=head,
        pr_number=None,
        settings=_settings(**over),
    )


def _engine(db: DatabasePool, backend: FakeBackend, **over: Any) -> tuple[VerificationRunEngine, Clock, Counted]:
    clock, counted = Clock(), Counted()
    engine = VerificationRunEngine(
        VerificationRunsRepository(db),
        fake_backends(backend),
        metrics=counted,
        now=clock.now,
        sleep=clock.sleep,
        **over,
    )
    return engine, clock, counted


async def _rows(db: DatabasePool) -> list[dict[str, Any]]:
    return [dict(r) for r in await db.fetch("SELECT * FROM verification_runs ORDER BY queued_at, id")]


async def _left_stopping(
    engine: VerificationRunEngine,
    backend: FakeBackend,
    request: Any,
    ending: Any,
    *,
    deadline: timedelta = timedelta(minutes=100),
    queued: timedelta = timedelta(0),
    findable: bool = False,
) -> None:
    """``request``'s run as a restart left it: started at its backend, its row stopping with ``ending``. Unless
    ``findable``, its backend cannot list it yet (a GitHub run a while after its dispatch)."""
    await engine._insert(request, round=0, attempt=1, queued_at=START + queued, deadline=START + deadline)
    await engine.repo.note(
        request.run_id,
        {"request": {"repo": request.repo, "forge": "github", "settings": request.settings.model_dump(mode="json")}},
    )
    await backend.start(request)
    if not findable:
        backend.undiscoverable.add(request.run_id)
    await engine.repo.dispatched(request.run_id, external_id=None, external_url="")
    assert await engine.repo.stopping(request.run_id, ending.as_dict())


async def _tick(_seconds: float) -> None:
    """A real, short sleep that leaves the engine's clock alone: no deadline passes by itself."""
    await asyncio.sleep(0.002)


# --- section 9.1: each outcome from the backend's answers -------------------------------------------------------


@pytest.mark.parametrize(
    ("script", "status", "reason", "exit_code"),
    [
        ((Queued(), Running(), Exited(0)), "passed", None, 0),
        ((Running(), Exited(1)), "failed", None, 1),
        ((Running(), Exited(2)), "error", "error_exit_code", 2),
        ((Running(), TimedOut()), "timed_out", None, None),
        ((Running(), NoVerdict("result_mismatch", "another run's result")), "error", "result_mismatch", None),
    ],
)
async def test_each_outcome_is_recorded_once_with_what_it_means(
    db_with_migrations: DatabasePool, script: tuple[Any, ...], status: str, reason: str | None, exit_code: int | None
) -> None:
    await _job(db_with_migrations)
    backend = FakeBackend()
    backend.script(*script)
    engine, _clock, counted = _engine(db_with_migrations, backend)
    verdict = await engine.run(_request(error_exit_codes=[2]), round=0, attempt=1)
    assert (verdict.status, verdict.reason, verdict.exit_code) == (status, reason, exit_code), verdict
    (row,) = await _rows(db_with_migrations)
    assert (row["status"], row["reason"], row["exit_code"]) == (status, reason, exit_code), row
    assert row["finished_at"] is not None and row["external_id"] == "fake-1", row
    assert counted.ended == [("github_workflow", status)], "every ended run is counted once, by its outcome"
    assert row["report"]["request"]["settings"]["command"] == "bash scripts/gate.sh", (
        "the row keeps the request, so a run can be stopped from its row alone"
    )


async def test_a_run_started_is_marked_running_and_its_queue_time_counted(db_with_migrations: DatabasePool) -> None:
    await _job(db_with_migrations)
    backend = FakeBackend()
    backend.script(Queued(), Queued(), Running(), Exited(0))
    engine, _clock, counted = _engine(db_with_migrations, backend)
    await engine.run(_request(), round=0, attempt=1)
    (row,) = await _rows(db_with_migrations)
    assert row["started_at"] is not None and row["started_at"] > row["queued_at"], row
    assert counted.started and counted.started[0][1] > 0, "the queue time is counted once the command starts"


@pytest.mark.parametrize("ended", [Exited(0), Exited(1), TimedOut(), NoVerdict("result_disagrees", "killed")])
async def test_a_run_that_ended_before_it_was_seen_running_has_its_start(
    db_with_migrations: DatabasePool, ended: Any
) -> None:
    await _job(db_with_migrations)
    backend = FakeBackend()
    at = START + timedelta(seconds=9)
    backend.script(Queued(), replace(ended, started_at=at))
    engine, _clock, counted = _engine(db_with_migrations, backend)
    verdict = await engine.run(_request(), round=0, attempt=1)
    (row,) = await _rows(db_with_migrations)
    assert row["started_at"] == at and verdict.seconds == (row["finished_at"] - at).total_seconds() > 0, row
    assert counted.started == [("github_workflow", 9.0)]


@pytest.mark.parametrize("far", [timedelta(days=-30), timedelta(days=30)])
async def test_a_start_the_backend_misdates_is_held_between_the_queue_and_now(
    db_with_migrations: DatabasePool, far: timedelta
) -> None:
    await _job(db_with_migrations)
    backend = FakeBackend()
    backend.script(Queued(), Exited(0, started_at=START + far))
    engine, _clock, _counted = _engine(db_with_migrations, backend)
    await engine.run(_request(), round=0, attempt=1)
    (row,) = await _rows(db_with_migrations)
    assert row["queued_at"] <= row["started_at"] <= row["finished_at"], row


async def test_a_run_its_backend_cancelled_before_it_was_seen_started_has_no_start(
    db_with_migrations: DatabasePool,
) -> None:
    await _job(db_with_migrations)
    backend = FakeBackend()
    backend.script(Queued(), Cancelled())
    engine, _clock, counted = _engine(db_with_migrations, backend)
    verdict = await engine.run(_request(), round=0, attempt=1)
    (row,) = await _rows(db_with_migrations)
    assert verdict.status == row["status"] == "cancelled", row
    assert row["started_at"] is None and counted.started == []


async def test_a_run_that_never_started_has_no_start(db_with_migrations: DatabasePool) -> None:
    await _job(db_with_migrations)
    backend = FakeBackend()
    backend.script(Queued(), NoVerdict("backend_down", "no daemon"))
    engine, _clock, counted = _engine(db_with_migrations, backend)
    await engine.run(_request(), round=0, attempt=1)
    (row,) = await _rows(db_with_migrations)
    assert row["started_at"] is None and counted.started == []


async def test_no_backend_of_the_section_s_name_is_an_error_without_a_start(db_with_migrations: DatabasePool) -> None:
    await _job(db_with_migrations)
    backend = FakeBackend(name="local_runner")
    engine, _clock, _counted = _engine(db_with_migrations, backend)
    verdict = await engine.run(_request(), round=0, attempt=1)
    assert (verdict.status, verdict.reason) == ("error", "backend_down"), verdict
    assert backend.started == [], "a backend of another name is never asked"


async def test_a_start_the_backend_refuses_is_an_error_with_its_reason(db_with_migrations: DatabasePool) -> None:
    await _job(db_with_migrations)
    backend = FakeBackend(refuse=NoVerdict("no_verify_credential", "nothing resolves for role verify"))
    engine, _clock, counted = _engine(db_with_migrations, backend)
    verdict = await engine.run(_request(), round=0, attempt=1)
    assert (verdict.status, verdict.reason) == ("error", "no_verify_credential"), verdict
    assert counted.errors == [("github_workflow", "no_verify_credential")], "an error is counted by its reason"


# --- section 4: a node that runs again finds its run --------------------------------------------------------------


async def test_a_finished_run_is_reused_and_never_run_again(db_with_migrations: DatabasePool) -> None:
    await _job(db_with_migrations)
    backend = FakeBackend()
    engine, _clock, _counted = _engine(db_with_migrations, backend)
    first = await engine.run(_request(), round=0, attempt=1)
    again = await engine.run(_request(), round=0, attempt=1)
    assert again.run_id == first.run_id and again.status == "passed", again
    assert len(backend.started) == 1, "a verdict the job has is never run again"
    other = await engine.run(_request(), round=0, attempt=2)
    assert other.run_id != first.run_id and len(backend.started) == 2, "another attempt is another run"


async def test_an_active_run_is_reattached_and_never_started_twice(db_with_migrations: DatabasePool) -> None:
    """A restart between the dispatch and the verdict: the row is dispatched, and the run goes on at its backend."""
    await _job(db_with_migrations)
    backend = FakeBackend()
    request = _request()
    engine, _clock, _counted = _engine(db_with_migrations, backend)
    backend.script(Running(), Running(), Exited(0), run_id=request.run_id)
    await engine._insert(request, round=0, attempt=1, queued_at=START, deadline=START + timedelta(hours=2))
    await engine.repo.note(request.run_id, {"request": {"repo": request.repo, "forge": "github"}})
    handle = await backend.start(request)
    await engine.repo.dispatched(request.run_id, external_id=handle.external_id, external_url=handle.external_url)
    verdict = await engine.run(_request(), round=0, attempt=1)
    assert verdict.run_id == request.run_id and verdict.status == "passed", verdict
    assert len(backend.started) == 1, "the engine re-attached to the run it had, and started none"


async def test_a_run_whose_id_was_never_answered_is_found_by_its_run_id(db_with_migrations: DatabasePool) -> None:
    """A dispatch answered 204: the handle names no external id until find names it, and the row keeps it."""
    await _job(db_with_migrations)
    backend = FakeBackend(hide_ids=True)
    engine, _clock, _counted = _engine(db_with_migrations, backend)
    verdict = await engine.run(_request(), round=0, attempt=1)
    assert verdict.status == "passed", verdict
    (row,) = await _rows(db_with_migrations)
    assert row["external_id"] == "fake-1", "the run found by its id is the row's"


async def test_two_runs_carrying_the_id_are_an_error_and_neither_is_adopted(db_with_migrations: DatabasePool) -> None:
    await _job(db_with_migrations)
    backend = FakeBackend(hide_ids=True)
    request = _request()
    backend.plant(request)
    engine, _clock, _counted = _engine(db_with_migrations, backend)
    verdict = await engine.run(request, round=0, attempt=1)
    assert (verdict.status, verdict.reason) == ("error", "run_ambiguous"), verdict
    (row,) = await _rows(db_with_migrations)
    assert row["external_id"] is None, "neither run carrying the id is adopted"


# --- 7.6: waiting has bounds ------------------------------------------------------------------------------------


async def test_a_run_that_never_starts_is_stopped_at_its_queue_timeout(db_with_migrations: DatabasePool) -> None:
    await _job(db_with_migrations)
    backend = FakeBackend()
    backend.script(*([Queued()] * 500), Exited(0))
    engine, clock, _counted = _engine(db_with_migrations, backend)
    verdict = await engine.run(_request(queue_timeout_minutes=5), round=0, attempt=1)
    assert (verdict.status, verdict.reason) == ("error", "queue_timeout"), verdict
    assert backend.cancelled, "a run that never started is cancelled at its backend"
    assert clock.at - START < timedelta(minutes=7), "it waits its queue time, not its deadline"
    assert set(clock.slept) == {15.0}, "a queued run is polled every poll_seconds_min"


async def test_a_run_past_its_deadline_is_stopped_and_timed_out(db_with_migrations: DatabasePool) -> None:
    await _job(db_with_migrations)
    backend = FakeBackend()
    backend.script(*([Running()] * 2000), Exited(0))
    engine, clock, _counted = _engine(db_with_migrations, backend)
    verdict = await engine.run(_request(timeout_minutes=5, queue_timeout_minutes=1), round=0, attempt=1)
    assert verdict.status == "timed_out", verdict
    assert backend.cancelled, "a run past its deadline is cancelled at its backend"
    assert timedelta(minutes=16) <= clock.at - START < timedelta(minutes=20), "the deadline: queue + timeout + 10 min"
    assert max(clock.slept) == 60.0 and 30.0 in clock.slept, "a running run's polls back off to poll_seconds_max"


async def test_a_webhook_wakes_the_waiter_which_then_reads_the_run_itself(db_with_migrations: DatabasePool) -> None:
    """7.3 and 13: a delivery wakes the waiter at once instead of after its backoff; the waiter then polls as ever, so
    what the delivery said decides nothing. A run nobody waits on, or one ended, wakes nothing."""
    await _job(db_with_migrations)
    backend = FakeBackend()
    backend.script(Running(), Running(), Exited(0))
    never = asyncio.Event()

    async def backoff(_seconds: float) -> None:
        await never.wait()  # only a wake ends a nap

    engine, _clock, _counted = _engine(db_with_migrations, backend)
    engine.sleep = backoff
    request = _request()
    assert engine.wake(request.run_id) is False, "a run nobody waits on was woken"
    waiting = asyncio.ensure_future(engine.run(request, round=0, attempt=1))
    for polls in (1, 2):
        for _ in range(500):
            if backend.polls[request.run_id] == polls:
                break
            await asyncio.sleep(0.002)
        assert backend.polls[request.run_id] == polls, f"the waiter did not poll a {polls}. time"
        await asyncio.sleep(0.01)
        assert not waiting.done() and backend.polls[request.run_id] == polls, "a poll came without a wake"
        assert engine.wake(request.run_id) is True, "the waiting run was not woken"
    verdict = await asyncio.wait_for(waiting, 5)
    assert (verdict.status, backend.polls[request.run_id]) == ("passed", 3), (verdict, backend.polls)
    assert engine.wake(request.run_id) is False, "an ended run still has a waiter to wake"


# --- D11 and section 17: one active run per branch, stopping, renames ----------------------------------------------


async def test_a_newer_run_supersedes_the_active_one_of_its_branch(db_with_migrations: DatabasePool) -> None:
    db = db_with_migrations
    await _job(db, "job-1")
    await _job(db, "job-2")
    backend = FakeBackend()
    older = _request("job-1")
    backend.script(*([Running()] * 50), Exited(0), run_id=older.run_id)
    engine, _clock, _counted = _engine(db, backend)
    await engine._insert(older, round=0, attempt=1, queued_at=START, deadline=START + timedelta(hours=2))
    await engine.repo.note(
        older.run_id,
        {"request": {"repo": older.repo, "forge": "github", "settings": _settings().model_dump(mode="json")}},
    )
    handle = await backend.start(older)
    await engine.repo.dispatched(older.run_id, external_id=handle.external_id, external_url=handle.external_url)

    newer = await engine.run(_request("job-2", head=OTHER_HEAD), round=0, attempt=1)
    assert newer.status == "passed", newer
    await engine.settle()
    rows = {r["id"]: r for r in await _rows(db)}
    assert rows[older.run_id]["status"] == "superseded", rows[older.run_id]
    assert rows[older.run_id]["report"]["superseded_by"] == newer.run_id
    assert older.run_id in backend.cancelled, "the older run is cancelled at its backend"


async def test_a_run_under_a_repository_s_old_name_is_superseded_too(db_with_migrations: DatabasePool) -> None:
    db = db_with_migrations
    await _job(db, "job-1")
    await _job(db, "job-2")
    backend = FakeBackend()
    older = _request("job-1", repo="acme/old-backend")
    engine, _clock, _counted = _engine(db, backend, renames={"acme/old-backend": "acme/backend"})
    await engine.repo.insert(
        __import__("embry0.storage.repositories.verification_runs", fromlist=["NewRun"]).NewRun(
            id=older.run_id,
            job_id="job-1",
            repo="acme/old-backend",
            branch="feature",
            head_sha=HEAD,
            base_branch="main",
            pr_number=None,
            backend="github_workflow",
            command_digest=older.command_digest,
            round=0,
            attempt=1,
            queued_at=START,
            deadline_at=START + timedelta(minutes=1),
        )
    )
    newer = await engine.run(_request("job-2", head=OTHER_HEAD, repo="acme/backend"), round=0, attempt=1)
    rows = {r["id"]: r for r in await _rows(db)}
    assert rows[older.run_id]["status"] == "superseded", "an active run under the old slug is the branch's too"
    assert rows[newer.run_id]["repo"] == "acme/backend", "the engine writes the current slug"


async def test_a_stop_goes_on_whatever_cancel_answers_until_the_run_is_seen_ended(
    db_with_migrations: DatabasePool,
) -> None:
    """Section 17. A copy planted under the run's id makes cancel answer True and find ambiguous: True stopped only
    copies the engine cannot tell from its run, so the stop goes on to the deadline."""
    await _job(db_with_migrations)
    backend = FakeBackend(hide_ids=True)
    request = _request()
    backend.plant(request)
    backend.plant(request)
    engine, clock, _counted = _engine(db_with_migrations, backend)
    seen = await engine.stop(
        request,
        __import__("embry0.workflows.verification_runs.backend", fromlist=["RunHandle"]).RunHandle(request.run_id),
        until=START + timedelta(minutes=5),
    )
    assert seen is False, "a stop that never saw the run end says so"
    assert len(backend.cancelled) > 2, "cancel answered True, and the stop went on asking"
    assert clock.at >= START + timedelta(minutes=5), "it went on to the deadline"


async def test_a_stop_ends_once_find_sees_the_run_ended(db_with_migrations: DatabasePool) -> None:
    """A run not found yet: cancel answers False, the stop goes on, and ends once find names the run and it ended."""
    await _job(db_with_migrations)
    backend = FakeBackend(hide_ids=True)
    request = _request()
    engine, clock, _counted = _engine(db_with_migrations, backend)
    from embry0.workflows.verification_runs.backend import RunHandle

    async def later() -> None:
        await backend.start(request)

    stop_task_handle = RunHandle(request.run_id)
    original_sleep = clock.sleep
    calls = {"n": 0}

    async def sleep_then_start(seconds: float) -> None:
        calls["n"] += 1
        if calls["n"] == 2:
            await later()
        await original_sleep(seconds)

    engine.sleep = sleep_then_start
    seen = await engine.stop(request, stop_task_handle, until=START + timedelta(hours=1))
    assert seen is True, "the run found and stopped is seen ended"
    assert clock.at < START + timedelta(minutes=5), "the stop ends as soon as it sees the run end"


# --- section 17: scrub, then trim -------------------------------------------------------------------------------


async def test_the_output_is_scrubbed_before_it_is_trimmed(db_with_migrations: DatabasePool) -> None:
    """A redaction lengthens a short secret: trimmed first, the scrubbed tail would pass the cap."""
    await _job(db_with_migrations)
    secret = "s3" + "kr1t"
    tail = ("x" * 50 + f" {secret}\n") * 200
    backend = FakeBackend()
    backend.script(Running(), Exited(1, output_tail=tail))
    engine, _clock, _counted = _engine(db_with_migrations, backend)
    verdict = await engine.run(_request(output_tail_kib=4), round=0, attempt=1, scrub_values=[secret])
    stored = (await _rows(db_with_migrations))[0]["output_tail"]
    assert secret not in stored, "the stored tail is scrubbed"
    assert len(stored.encode("utf-8")) <= 4 * 1024, f"the stored tail is {len(stored.encode())} bytes, over the cap"
    assert verdict.output_tail == stored


async def test_failing_tests_and_out_files_are_read_with_the_gate_s_parsers(db_with_migrations: DatabasePool) -> None:
    await _job(db_with_migrations)
    junit = "FAILED tests/test_api.py::test_login - AssertionError\n"
    backend = FakeBackend()
    backend.script(
        Running(),
        Exited(1, output_tail="--- FAIL: TestCheckout (0.01s)\n", out_files=(OutFile("pytest.log", junit),)),
    )
    engine, _clock, _counted = _engine(db_with_migrations, backend)
    verdict = await engine.run(_request(), round=0, attempt=1)
    assert set(verdict.failing_tests) == {"TestCheckout", "tests/test_api.py::test_login"}, verdict.failing_tests
    assert verdict.out_files and verdict.out_files[0]["path"] == "pytest.log", verdict.out_files


# --- a job's cancel, and runs nobody waits on --------------------------------------------------------------------


async def test_a_job_s_cancel_stops_its_active_run_and_records_it_cancelled(db_with_migrations: DatabasePool) -> None:
    db = db_with_migrations
    await _job(db)
    backend = FakeBackend()
    request = _request()
    backend.script(*([Running()] * 10), Exited(0), run_id=request.run_id)
    engine, _clock, counted = _engine(db, backend)
    await engine._insert(request, round=0, attempt=1, queued_at=START, deadline=START + timedelta(hours=2))
    await engine.repo.note(
        request.run_id,
        {"request": {"repo": request.repo, "forge": "github", "settings": _settings().model_dump(mode="json")}},
    )
    handle = await backend.start(request)
    await engine.repo.dispatched(request.run_id, external_id=handle.external_id, external_url=handle.external_url)
    await engine.cancel_job("job-1")
    await engine.settle()
    (row,) = await _rows(db)
    assert row["status"] == "cancelled" and request.run_id in backend.cancelled, row
    assert ("github_workflow", "cancelled") in counted.ended


async def test_a_run_whose_job_ended_is_stopped_by_the_reconcile(db_with_migrations: DatabasePool) -> None:
    db = db_with_migrations
    await _job(db, "job-1", status="failed")
    await _job(db, "job-2", status="running")
    backend = FakeBackend()
    engine, _clock, _counted = _engine(db, backend)
    for job_id, branch_head in (("job-1", HEAD), ("job-2", OTHER_HEAD)):
        request = _request(job_id, head=branch_head)
        request = __import__("dataclasses").replace(request, branch=f"feature-{job_id}")
        await engine._insert(request, round=0, attempt=1, queued_at=START, deadline=START + timedelta(minutes=1))
    assert await engine.reconcile() == 1
    await engine.settle()
    statuses = {r["job_id"]: r["status"] for r in await _rows(db)}
    assert statuses == {"job-1": "cancelled", "job-2": "queued"}, "only the ended job's run is stopped"


async def test_a_run_ended_before_its_backend_was_asked_is_an_error_row(db_with_migrations: DatabasePool) -> None:
    await _job(db_with_migrations)
    backend = FakeBackend()
    engine, _clock, _counted = _engine(db_with_migrations, backend)
    verdict = await engine.no_verdict(_request(), round=0, attempt=1, reason="head_moved", detail="the branch moved")
    (row,) = await _rows(db_with_migrations)
    assert (row["status"], row["reason"]) == ("error", "head_moved"), row
    assert verdict.detail == "the branch moved" and backend.started == []


# --- review of #827: stops, supersedes, failures ---------------------------------------------------------------------


async def test_a_queue_timeout_stops_the_run_until_it_is_seen_ended(db_with_migrations: DatabasePool) -> None:
    """Section 17: a run its backend cannot name yet (GitHub's 204, then a while before it lists the run) cannot be
    cancelled. The waiter's stop goes on until find names it, cancels it and sees it end; the row is stopping
    meanwhile, so no second run of the branch is started over a live one."""
    await _job(db_with_migrations)
    backend = FakeBackend(hide_ids=True)
    backend.script(*([Queued()] * 5000), Exited(0))
    request = _request(queue_timeout_minutes=5)
    backend.undiscoverable.add(request.run_id)
    engine, clock, _counted = _engine(db_with_migrations, backend)
    seen: list[str] = []
    real_sleep = clock.sleep

    async def sleep(seconds: float) -> None:
        await real_sleep(seconds)
        if clock.at - START >= timedelta(minutes=40):
            backend.undiscoverable.discard(request.run_id)  # GitHub lists the run at last
        row = await engine.repo.get(request.run_id)
        if row is not None and row["status"] not in seen:
            seen.append(row["status"])

    engine.sleep = sleep
    verdict = await engine.run(request, round=0, attempt=1)
    assert (verdict.status, verdict.reason) == ("error", "queue_timeout"), verdict
    assert all(run.ended is not None for run in backend._runs.values()), "the run is stopped at its backend"  # noqa: SLF001
    assert clock.at - START >= timedelta(minutes=40), "the stop went on until the run could be found"
    assert "stopping" in seen, f"the row was stopping while its run was stopped: {seen}"
    (row,) = await _rows(db_with_migrations)
    assert (row["status"], row["reason"]) == ("error", "queue_timeout"), row


async def test_a_newer_run_starts_before_the_old_one_s_stop_ends(db_with_migrations: DatabasePool) -> None:
    """A backend that cannot confirm the old run stopped must not hold the new run (and its job's sandbox) until the
    old run's deadline: the old run is stopping, and its stop goes on in the background."""
    db = db_with_migrations
    await _job(db, "job-1")
    await _job(db, "job-2")
    backend = FakeBackend()
    older = _request("job-1")
    engine, clock, _counted = _engine(db, backend)
    backend.script(*([Running()] * 5000), Exited(0), run_id=older.run_id)
    await engine._insert(older, round=0, attempt=1, queued_at=START, deadline=START + timedelta(minutes=5))
    await engine.repo.note(
        older.run_id,
        {"request": {"repo": older.repo, "forge": "github", "settings": _settings().model_dump(mode="json")}},
    )
    handle = await backend.start(older)
    await engine.repo.dispatched(older.run_id, external_id=handle.external_id, external_url=handle.external_url)
    real_cancel = backend.cancel

    async def cancel_unconfirmed(request: Any, handle: Any) -> bool:  # a cancel the backend never acts on
        return False if request.run_id == older.run_id else await real_cancel(request, handle)

    backend.cancel = cancel_unconfirmed  # type: ignore[method-assign]
    started_at: list[datetime] = []
    real_start = backend.start

    async def start(request: Any) -> Any:
        started_at.append(clock.at)
        return await real_start(request)

    backend.start = start  # type: ignore[method-assign]
    newer = await engine.run(_request("job-2", head=OTHER_HEAD), round=0, attempt=1)
    assert started_at and started_at[0] - START < timedelta(minutes=1), f"the new run waited: {started_at}"
    assert newer.status == "passed", newer
    await engine.settle()
    old = await engine.repo.get(older.run_id)
    assert old is not None and old["status"] == "superseded", "the old run ends superseded once its stop ends"


async def test_a_run_that_asked_no_backend_supersedes_nothing(db_with_migrations: DatabasePool) -> None:
    """A head_moved row ran nothing: another job's live run of the branch goes on."""
    db = db_with_migrations
    await _job(db, "job-A")
    await _job(db, "job-B")
    backend = FakeBackend()
    engine, _clock, _counted = _engine(db, backend)
    live = _request("job-A")
    await engine._insert(live, round=0, attempt=1, queued_at=START, deadline=START + timedelta(hours=1))
    await engine.repo.dispatched(live.run_id, external_id="ext-a", external_url="")
    await engine.no_verdict(_request("job-B", head=OTHER_HEAD), round=0, attempt=1, reason="head_moved", detail="x")
    await engine.settle()
    row = await engine.repo.get(live.run_id)
    assert row is not None and row["status"] == "dispatched", f"job-A's live run is {row and row['status']}"
    assert backend.cancelled == []


async def test_a_backend_that_never_answers_a_poll_is_down_not_queued(db_with_migrations: DatabasePool) -> None:
    await _job(db_with_migrations)
    backend = FakeBackend()

    async def poll_raises(request: Any, handle: Any) -> Any:
        raise ConnectionError("the backend is unreachable")

    backend.poll = poll_raises  # type: ignore[method-assign]
    engine, _clock, _counted = _engine(db_with_migrations, backend)
    verdict = await engine.run(_request(queue_timeout_minutes=5), round=0, attempt=1)
    assert (verdict.status, verdict.reason) == ("error", "backend_down"), verdict


#: A kept request this release refuses, as one an earlier release wrote before a section field changed.
_UNREADABLE = {"repo": "acme/backend", "forge": "github", "settings": {"command": "x", "timeout_minutes": 9999}}


@pytest.mark.parametrize(
    "ending",
    [
        Ending("superseded", None, "superseded by run vr_newer"),
        Ending("cancelled", None, "its job was cancelled"),
        Ending("timed_out"),
        Ending("error", "queue_timeout", "not started after 30 minutes"),
    ],
    ids=lambda e: e.status,
)
async def test_a_stopping_run_whose_request_cannot_be_read_ends_past_its_deadline(
    db_with_migrations: DatabasePool, ending: Ending
) -> None:
    """A run asked to stop, then a restart into a release whose section refuses the run's kept one: its stop needs the
    request to go on, so it never can. Past the run's deadline the reconcile ends it as its stop would have recorded
    it, so it no longer reads as stopping for good, and counts it under that end (an error's reason included)."""
    await _job(db_with_migrations)
    backend = FakeBackend()
    engine, clock, counted = _engine(db_with_migrations, backend)
    request = _request()
    await _left_stopping(engine, backend, request, ending, deadline=timedelta(hours=1))
    await engine.repo.note(request.run_id, {"request": _UNREADABLE})
    clock.at = START + timedelta(hours=1, seconds=1)
    taken = await engine.reconcile()
    await engine.settle()
    row = await engine.repo.get(request.run_id) or {}
    assert (taken, row.get("status"), row.get("reason")) == (1, ending.status, ending.reason), (
        f"the reconcile took {taken}; the run is {row.get('status')} ({row.get('reason')}) past its deadline"
    )
    errors = [("github_workflow", ending.reason)] if ending.status == "error" else []
    assert (counted.ended, counted.errors) == ([("github_workflow", ending.status)], errors), (
        f"the {ending.status} end counted as {counted.ended}, its errors as {counted.errors}"
    )


async def test_an_end_another_writer_recorded_first_stands(db_with_migrations: DatabasePool) -> None:
    """Another writer (a second process, or a release that can read the request) ends the row between the reconcile's
    read and its write: that end stands, and the reconcile neither takes nor counts the row."""
    await _job(db_with_migrations)
    backend = FakeBackend()
    engine, clock, counted = _engine(db_with_migrations, backend)
    request = _request()
    await _left_stopping(engine, backend, request, Ending("superseded"), deadline=timedelta(hours=1))
    await engine.repo.note(request.run_id, {"request": _UNREADABLE})
    clock.at = START + timedelta(hours=1, seconds=1)
    finish = engine.repo.finish

    async def another_writer_first(run_id: str, **kw: Any) -> bool:
        await finish(run_id, status="cancelled", finished_at=clock.at, from_statuses=("stopping",))
        return await finish(run_id, **kw)

    engine.repo.finish = another_writer_first  # type: ignore[method-assign]
    taken = await engine.reconcile()
    await engine.settle()
    row = await engine.repo.get(request.run_id) or {}
    assert (row.get("status"), taken, counted.ended) == ("cancelled", 0, []), (
        f"an end written first was overwritten or counted: {row.get('status')}, taken {taken}, counted {counted.ended}"
    )


async def test_a_stopping_run_whose_request_cannot_be_read_is_left_alone_before_its_deadline(
    db_with_migrations: DatabasePool,
) -> None:
    """Five minutes before its deadline the run is left stopping: a release that can read its request may still go on
    with its stop, and its time at its backend is not up."""
    await _job(db_with_migrations)
    backend = FakeBackend()
    engine, clock, _counted = _engine(db_with_migrations, backend)
    request = _request()
    await _left_stopping(engine, backend, request, Ending("superseded"), deadline=timedelta(hours=1))
    await engine.repo.note(request.run_id, {"request": _UNREADABLE})
    clock.at = START + timedelta(minutes=55)
    taken = await engine.reconcile()
    await engine.settle()
    row = await engine.repo.get(request.run_id) or {}
    assert (taken, row.get("status")) == (0, "stopping"), f"a run five minutes before its deadline: {row.get('status')}"


async def test_the_reconcile_never_stops_a_run_twice_and_bounds_its_stops(db_with_migrations: DatabasePool) -> None:
    db = db_with_migrations
    backend = FakeBackend()
    engine, _clock, _counted = _engine(db, backend, reconcile_concurrency=2)
    rows = []
    for n in range(5):
        await _job(db, f"job-{n}", status="failed")
        request = _request(f"job-{n}")
        request = __import__("dataclasses").replace(request, branch=f"b-{n}")
        await engine._insert(request, round=0, attempt=1, queued_at=START, deadline=START + timedelta(hours=1))
        await engine.repo.note(
            request.run_id,
            {"request": {"repo": request.repo, "forge": "github", "settings": _settings().model_dump(mode="json")}},
        )
        rows.append(request.run_id)
    inflight = {"now": 0, "most": 0, "calls": 0}
    release = asyncio.Event()

    async def stop(request: Any, handle: Any, *, until: datetime) -> bool:
        inflight["now"] += 1
        inflight["calls"] += 1
        inflight["most"] = max(inflight["most"], inflight["now"])
        await release.wait()  # each stop lasts until its run's deadline, as a run nobody can confirm does
        inflight["now"] -= 1
        return True

    engine.stop = stop  # type: ignore[method-assign]
    assert await engine.reconcile() == 5
    assert await engine.reconcile() == 0, "a run this process is stopping already is left to that stop"
    for _ in range(50):
        await asyncio.sleep(0.01)  # every stop that may start, starts
    assert inflight["now"] == 2, f"the reconcile runs at most reconcile_concurrency stops at once: {inflight}"
    release.set()
    for _ in range(500):  # each stop that ends hands its slot to the next
        if inflight["calls"] == 5 and inflight["now"] == 0:
            break
        await asyncio.sleep(0.002)
    assert inflight["calls"] == 5 and inflight["most"] == 2, f"a stop that ended kept its slot: {inflight}"
    await engine.settle()
    assert {r["status"] for r in await _rows(db)} == {"cancelled"}


# --- the delta review of #827 ----------------------------------------------------------------------------------------


async def test_a_backend_that_answers_nothing_holds_the_job_no_longer_than_its_queue_time(
    db_with_migrations: DatabasePool,
) -> None:
    """A backend that answers no poll answers no stop either: waiting for its stop held the job until the run's
    deadline (1:40 with the defaults). The waiter returns at the queue timeout; the stop goes on in the background.
    The stop shares the test's clock, and each of its sleeps moves it on, so it waits until the waiter's time is
    read: otherwise a stop that gets going first (row reads a little slower) reads as the waiter held to the
    deadline."""
    await _job(db_with_migrations)
    backend = FakeBackend()
    read = asyncio.Event()

    async def raises(*_args: Any, **_kwargs: Any) -> Any:
        raise ConnectionError("the backend is unreachable")

    async def cancel(*_args: Any, **_kwargs: Any) -> Any:
        await read.wait()  # the background stop goes on once the waiter's time is read
        raise ConnectionError("the backend is unreachable")

    backend.poll = raises  # type: ignore[method-assign]
    backend.find = raises  # type: ignore[method-assign]
    backend.cancel = cancel  # type: ignore[method-assign]
    engine, clock, _counted = _engine(db_with_migrations, backend)
    try:
        verdict = await asyncio.wait_for(
            engine.run(_request(queue_timeout_minutes=30, timeout_minutes=60), round=0, attempt=1), 10
        )
    except TimeoutError:
        pytest.fail("the waiter waited on the stop of a backend that answers nothing")
    held = clock.at - START
    read.set()
    assert (verdict.status, verdict.reason) == ("error", "backend_down"), verdict
    assert held <= timedelta(minutes=31), f"the waiter was held {held}"
    await engine.settle()
    (row,) = await _rows(db_with_migrations)
    assert (row["status"], row["reason"]) == ("error", "backend_down"), "the background stop records the end"


async def test_after_a_restart_an_attempt_waits_for_its_own_run_s_stop(db_with_migrations: DatabasePool) -> None:
    """Section 17: the job's next attempt never starts a second run over a live one. A restart left attempt 1
    stopping (its queue timeout); the node runs attempt 1 again, which waits for that stop (here until GitHub lists
    the run, 40 minutes in), and only then does attempt 2 start."""
    from embry0.workflows.verification_runs.engine import Ending

    await _job(db_with_migrations)
    backend = FakeBackend(hide_ids=True)
    backend.script(*([Queued()] * 5000), Exited(0))
    engine, clock, _counted = _engine(db_with_migrations, backend)
    first = _request(queue_timeout_minutes=5)
    await engine._insert(first, round=0, attempt=1, queued_at=START, deadline=START + timedelta(minutes=100))
    await engine.repo.note(
        first.run_id,
        {"request": {"repo": first.repo, "forge": "github", "settings": first.settings.model_dump(mode="json")}},
    )
    await backend.start(first)
    backend.undiscoverable.add(first.run_id)
    await engine.repo.dispatched(first.run_id, external_id=None, external_url="")
    assert await engine.repo.stopping(first.run_id, Ending("error", "queue_timeout", "x").as_dict())
    clock.at = START + timedelta(minutes=5)
    real_sleep = clock.sleep

    async def sleep(seconds: float) -> None:
        await real_sleep(seconds)
        if clock.at - START >= timedelta(minutes=40):
            backend.undiscoverable.discard(first.run_id)

    engine.sleep = sleep
    again = await engine.run(first, round=0, attempt=1)
    returned_at = clock.at - START  # read before anything else awaits: a background stop moves the same clock
    assert returned_at >= timedelta(minutes=40), f"attempt 1's replay returned at {returned_at}, before its stop ended"
    assert (again.status, again.reason) == ("error", "queue_timeout"), again
    seen: list[tuple[timedelta, bool]] = []
    real_start = backend.start

    async def start(request: Any) -> Any:
        live = any(r.handle.run_id == first.run_id and r.ended is None for r in backend._runs.values())  # noqa: SLF001
        seen.append((clock.at - START, live))
        return await real_start(request)

    backend.start = start  # type: ignore[method-assign]
    await engine.run(_request(queue_timeout_minutes=5), round=0, attempt=2)
    assert seen and seen[0][0] >= timedelta(minutes=40) and not seen[0][1], (
        f"attempt 2 started at {seen[0][0]} with attempt 1's run live: {seen[0][1]}"
    )


@pytest.mark.parametrize("refusal", ["refused", "raised"])
async def test_a_start_that_gives_no_verdict_supersedes_nothing(db_with_migrations: DatabasePool, refusal: str) -> None:
    """A start the backend refuses, or that raises, ran nothing: the run it asked to stop is active again, its stop
    never started, and that job's waiter goes on."""
    db = db_with_migrations
    await _job(db, "job-A")
    await _job(db, "job-B")
    backend = FakeBackend()
    backend.script(*([Running()] * 5000), Exited(0))
    engine, _clock, _counted = _engine(db, backend)
    live = _request("job-A")
    await engine._insert(live, round=0, attempt=1, queued_at=START, deadline=START + timedelta(hours=2))
    await engine.repo.note(
        live.run_id,
        {"request": {"repo": live.repo, "forge": "github", "settings": live.settings.model_dump(mode="json")}},
    )
    handle = await backend.start(live)
    await engine.repo.dispatched(live.run_id, external_id=handle.external_id, external_url=handle.external_url)
    if refusal == "refused":
        backend.refuse = NoVerdict("backend_down", "the backend refused the start")
    else:

        async def start_raises(request: Any) -> Any:
            raise ConnectionError("the backend is unreachable")

        backend.start = start_raises  # type: ignore[method-assign]
    real_give_back = engine.repo.end_unstarted

    async def slow_give_back(*args: Any, **kwargs: Any) -> Any:
        await asyncio.sleep(0.05)  # a stop started before the run is given back would cancel it meanwhile
        return await real_give_back(*args, **kwargs)

    engine.repo.end_unstarted = slow_give_back  # type: ignore[method-assign]
    verdict = await engine.run(_request("job-B", head=OTHER_HEAD), round=0, attempt=1)
    assert (verdict.status, verdict.reason) == ("error", "backend_down"), verdict
    await engine.settle()
    row = await engine.repo.get(live.run_id)
    assert row is not None and row["status"] == "dispatched", f"job-A's live run is {row and row['status']}"
    assert "superseded_by" not in row["report"] and "stopping" not in row["report"], row["report"]
    assert backend.cancelled == [], "nothing was asked to stop at the backend"


async def test_a_newer_start_is_in_flight_only_while_this_process_asks_for_it(
    db_with_migrations: DatabasePool,
) -> None:
    """A run stopping for a newer run waits for that start only while this process asks for it: a refusal gives it
    back. A start a restart interrupted (its row still queued) is in flight no more, so the reconcile stops the
    runs it superseded instead of leaving them stopping behind a start nobody asks for."""
    from embry0.workflows.verification_runs.engine import Ending

    db = db_with_migrations
    await _job(db, "job-A")
    await _job(db, "job-B")
    engine, _clock, _counted = _engine(db, FakeBackend())
    older, newer = _request("job-A"), _request("job-B", head=OTHER_HEAD)
    await engine._insert(older, round=0, attempt=1, queued_at=START, deadline=START + timedelta(hours=2))
    await engine.repo.dispatched(older.run_id, external_id="ext", external_url="")
    await engine.repo.note(older.run_id, {"superseded_by": newer.run_id})
    assert await engine.repo.stopping(older.run_id, {**Ending("superseded").as_dict(), "by": newer.run_id})
    await engine._insert(newer, round=0, attempt=1, queued_at=START, deadline=START + timedelta(hours=2))
    row = await engine.repo.get(older.run_id)
    assert row is not None
    assert engine._newer_start_in_flight(row) is False, "a queued newer run nobody here is starting is not in flight"
    engine._starting.add(newer.run_id)
    assert engine._newer_start_in_flight(row) is True, "this process is asking for the newer run's start"
    engine._starting.discard(newer.run_id)
    assert engine._newer_start_in_flight(row) is False, "the start answered"
    # A run another writer asked to stop first (its job's cancel), though the newer run's supersede noted it: it is
    # not stopping for that start, whatever the note says, so it never waits on it.
    cancelled = _request("job-A", repo="acme/other")  # a branch of its own: inserting it supersedes nothing
    await engine._insert(cancelled, round=1, attempt=1, queued_at=START, deadline=START + timedelta(hours=2))
    assert (await engine.repo.get(newer.run_id) or {}).get("status") == "queued", "the newer run was superseded"
    await engine.repo.note(cancelled.run_id, {"superseded_by": newer.run_id})
    assert await engine.repo.stopping(cancelled.run_id, Ending("cancelled", None, "its job was cancelled").as_dict())
    engine._starting.add(newer.run_id)
    lost = await engine.repo.get(cancelled.run_id)
    assert lost is not None and engine._newer_start_in_flight(lost) is False, (
        "a run its job's cancel asked to stop waits on a start whose stopping write lost"
    )


async def test_a_waiter_whose_run_a_refused_start_gave_back_goes_on_to_its_verdict(
    db_with_migrations: DatabasePool,
) -> None:
    """Job A's run is asked to stop while job B's start is in flight; the backend refuses B's start, so A's run is
    active again, and A's waiter, which saw it stopping meanwhile, goes on to A's own verdict, never superseded."""
    db = db_with_migrations
    await _job(db, "job-A")
    await _job(db, "job-B")
    backend = FakeBackend()
    engine, _clock, _counted = _engine(db, backend)
    engine.sleep = _tick  # the clock stands still: A's deadline never passes while B's start is in flight
    a, b = _request("job-A"), _request("job-B", head=OTHER_HEAD)
    released, b_asked = asyncio.Event(), asyncio.Event()
    real_start = backend.start

    async def poll(request: Any, handle: Any) -> Any:
        return Exited(0) if released.is_set() else Running()

    async def start(request: Any) -> Any:
        if request.run_id == b.run_id:
            b_asked.set()
            for _ in range(200):  # B's start takes a while; A's waiter polls meanwhile
                if released.is_set():
                    break
                await asyncio.sleep(0.005)
            return NoVerdict("backend_down", "the backend refused the start")
        return await real_start(request)

    backend.poll = poll  # type: ignore[method-assign]
    backend.start = start  # type: ignore[method-assign]
    a_task = asyncio.create_task(engine.run(a, round=0, attempt=1))
    while (await engine.repo.get(a.run_id) or {}).get("status") not in ("dispatched", "running"):
        await asyncio.sleep(0.001)
    b_task = asyncio.create_task(engine.run(b, round=0, attempt=1))
    await b_asked.wait()
    await asyncio.sleep(0.05)  # A's waiter sees its run stopping while B's start is in flight
    released.set()
    b_verdict, a_verdict = await b_task, await a_task
    assert (b_verdict.status, b_verdict.reason) == ("error", "backend_down"), b_verdict
    assert a_verdict.status == "passed", f"job A's waiter read {a_verdict.status} while B's start was in flight"


async def _refused_while(
    engine: VerificationRunEngine, backend: FakeBackend, newer: Any, hold: Any
) -> tuple[asyncio.Event, asyncio.Event]:
    """``newer``'s start takes until ``hold`` is set, then is refused: the start is in flight meanwhile. The events
    returned are set when that start is asked for, and when it answers."""
    asked, answered = asyncio.Event(), asyncio.Event()
    real_start = backend.start

    async def start(request: Any) -> Any:
        if request.run_id != newer.run_id:
            return await real_start(request)
        asked.set()
        await hold.wait()
        answered.set()
        return NoVerdict("backend_down", "the backend refused the start")

    backend.start = start  # type: ignore[method-assign]
    return asked, answered


async def test_a_waiter_reads_its_run_superseded_once_the_newer_run_is_dispatched(
    db_with_migrations: DatabasePool,
) -> None:
    """Job B's start answered and its run is dispatched: nothing is in flight any more, so job A's waiter reads A
    superseded at once, while A's stop goes on, never only at A's deadline."""
    db = db_with_migrations
    await _job(db, "job-A")
    await _job(db, "job-B")
    backend = FakeBackend()
    engine, _clock, _counted = _engine(db, backend)
    engine.sleep = _tick  # the clock stands still: a waiter that waits on never reaches its deadline
    a, b = _request("job-A"), _request("job-B", head=OTHER_HEAD)
    backend.script(*([Running()] * 50000), Exited(0))
    real_cancel = backend.cancel

    async def cancel_unconfirmed(request: Any, handle: Any) -> bool:  # A's stop never sees A end: A stays stopping
        return False if request.run_id == a.run_id else await real_cancel(request, handle)

    backend.cancel = cancel_unconfirmed  # type: ignore[method-assign]
    a_task = asyncio.create_task(engine.run(a, round=0, attempt=1))
    while (await engine.repo.get(a.run_id) or {}).get("status") not in ("dispatched", "running"):
        await asyncio.sleep(0.001)
    b_task = asyncio.create_task(engine.run(b, round=0, attempt=1))
    try:
        a_verdict = await asyncio.wait_for(a_task, 5)
    except TimeoutError:
        a_verdict = None
    finally:
        b_task.cancel()
        await asyncio.gather(b_task, return_exceptions=True)
        for task in list(engine._tasks):
            task.cancel()
    assert a_verdict is not None, "job A's waiter still waited 5 s after job B's run was dispatched"
    assert a_verdict.status == "superseded", a_verdict


async def test_a_run_that_ends_while_a_refused_start_is_in_flight_keeps_its_own_verdict(
    db_with_migrations: DatabasePool,
) -> None:
    """Job A's poll is out when job B's run supersedes A, and answers that A passed while B's start is in flight. A's
    own end loses to B's supersede; B's start is then refused, which gives A back. A's waiter waits for that start
    and records A's own end, which the next poll answers again: never "superseded", never left with nobody waiting."""
    db = db_with_migrations
    await _job(db, "job-A")
    await _job(db, "job-B")
    backend = FakeBackend()
    backend.script(*([Running()] * 5000), Exited(0))
    engine, _clock, _counted = _engine(db, backend)
    engine.sleep = _tick
    a, b = _request("job-A"), _request("job-B", head=OTHER_HEAD)
    hold = asyncio.Event()
    b_asked, _b_answered = await _refused_while(engine, backend, b, hold)
    a_polling = asyncio.Event()
    real_poll = backend.poll

    async def poll(request: Any, handle: Any) -> Any:
        if request.run_id == a.run_id and not b_asked.is_set():
            a_polling.set()
            await b_asked.wait()  # this poll is out while B supersedes A, and answers that A passed
            backend._runs[handle.external_id].ended = Exited(0)  # noqa: SLF001
        return await real_poll(request, handle)

    backend.poll = poll  # type: ignore[method-assign]
    a_task = asyncio.create_task(engine.run(a, round=0, attempt=1))
    await a_polling.wait()
    b_task = asyncio.create_task(engine.run(b, round=0, attempt=1))
    await b_asked.wait()
    await asyncio.sleep(0.1)  # A's waiter tries to record its end while B's start is in flight
    hold.set()
    b_verdict, a_verdict = await b_task, await asyncio.wait_for(a_task, 10)
    row = await engine.repo.get(a.run_id)
    assert (b_verdict.status, b_verdict.reason) == ("error", "backend_down"), b_verdict
    assert a_verdict.status == "passed" and row is not None and row["status"] == "passed", (
        f"job A's run passed at its backend; A's waiter read {a_verdict.status} and its row is "
        f"{row and row['status']}, with nobody waiting on it"
    )
    assert backend.cancelled == [], "nothing was asked to stop"


async def test_a_queue_timeout_during_a_refused_start_stops_the_run_after_all(db_with_migrations: DatabasePool) -> None:
    """Job A's poll is out when job B's run supersedes A, and answers past A's queue time while B's start is in
    flight. A's own stop loses to B's supersede; B's start is then refused, which gives A back. A's waiter waits for
    that start and stops A after all, waiting for that stop: never a live run past its queue time with nothing
    stopping it."""
    db = db_with_migrations
    await _job(db, "job-A")
    await _job(db, "job-B")
    backend = FakeBackend()
    engine, clock, _counted = _engine(db, backend)
    engine.sleep = _tick
    a, b = _request("job-A", queue_timeout_minutes=30), _request("job-B", head=OTHER_HEAD)
    backend.script(*([Queued()] * 5000), Exited(0), run_id=a.run_id)
    hold = asyncio.Event()
    b_asked, _b_answered = await _refused_while(engine, backend, b, hold)
    a_polling = asyncio.Event()
    real_poll = backend.poll

    async def poll(request: Any, handle: Any) -> Any:
        if request.run_id == a.run_id and not b_asked.is_set():
            a_polling.set()
            await b_asked.wait()
            clock.at = START + timedelta(minutes=31)  # this poll answers past A's queue time
        return await real_poll(request, handle)

    backend.poll = poll  # type: ignore[method-assign]
    a_task = asyncio.create_task(engine.run(a, round=0, attempt=1))
    await a_polling.wait()
    b_task = asyncio.create_task(engine.run(b, round=0, attempt=1))
    await b_asked.wait()
    await asyncio.sleep(0.1)  # A's waiter tries to stop A while B's start is in flight
    hold.set()
    await b_task
    a_verdict = await asyncio.wait_for(a_task, 10)
    row = await engine.repo.get(a.run_id)
    assert row is not None and (row["status"], row["reason"]) == ("error", "queue_timeout"), (
        f"A's waiter returned {a_verdict.status!r}; A's row is {row and row['status']}, live at its backend past its "
        "queue time, with nothing stopping it"
    )
    assert (a_verdict.status, a_verdict.reason) == ("error", "queue_timeout"), a_verdict
    assert backend.cancelled == [a.run_id], f"A is stopped once, by its own waiter: {backend.cancelled}"


async def test_a_run_past_its_deadline_is_stopped_never_given_back_by_a_refused_start(
    db_with_migrations: DatabasePool,
) -> None:
    """Job A's poll is out when job B's run supersedes A, and answers just past A's deadline while B's start is in
    flight. A's waiter returns at A's deadline; B's start is then refused. A is stopped, not given back: a run given
    back past its deadline would be live with nobody waiting on it."""
    db = db_with_migrations
    await _job(db, "job-A")
    await _job(db, "job-B")
    backend = FakeBackend()
    engine, clock, _counted = _engine(db, backend)
    engine.sleep = _tick
    a, b = _request("job-A"), _request("job-B", head=OTHER_HEAD)
    backend.script(*([Running()] * 5000), Exited(0), run_id=a.run_id)
    hold = asyncio.Event()
    b_asked, _b_answered = await _refused_while(engine, backend, b, hold)
    a_polling = asyncio.Event()
    real_poll = backend.poll

    async def poll(request: Any, handle: Any) -> Any:
        if request.run_id == a.run_id and not b_asked.is_set():
            a_polling.set()
            await b_asked.wait()
            row = await engine.repo.get(a.run_id)
            clock.at = row["deadline_at"] + timedelta(seconds=1)  # this poll answers just past A's deadline
        return await real_poll(request, handle)

    backend.poll = poll  # type: ignore[method-assign]
    a_task = asyncio.create_task(engine.run(a, round=0, attempt=1))
    await a_polling.wait()
    b_task = asyncio.create_task(engine.run(b, round=0, attempt=1))
    await b_asked.wait()
    a_verdict = await asyncio.wait_for(a_task, 10)  # A's waiter returns at its deadline, B's start still in flight
    hold.set()
    await b_task
    await engine.settle()
    row = await engine.repo.get(a.run_id)
    assert row is not None and row["status"] not in (*ACTIVE_STATUSES, "stopping"), (
        f"A's waiter returned {a_verdict.status!r}; B's refused start then gave A back: A's row is "
        f"{row and row['status']}, past its deadline, with nobody waiting on it or stopping it"
    )
    assert a.run_id in backend.cancelled, "A is stopped at its backend"


async def _start_failing_after_the_supersede(
    db: DatabasePool, *, give_back_fails: bool, lookup_fails: bool = False, lookup_raises: Exception | None = None
) -> tuple[VerificationRunEngine, FakeBackend, Any, Any, asyncio.Task[Any], asyncio.Event]:
    """Job A's run is live, its waiter polling; job B's start then fails inside embry0 after B superseded A and wrote
    its row, before B's backend is asked (recording B's request fails). With ``give_back_fails`` the database
    refuses the give-back too."""
    await _job(db, "job-A")
    await _job(db, "job-B")
    backend = FakeBackend()
    engine, _clock, _counted = _engine(db, backend)
    engine.sleep = _tick
    a, b = _request("job-A"), _request("job-B", head=OTHER_HEAD)
    released = asyncio.Event()
    real_poll = backend.poll

    async def poll(request: Any, handle: Any) -> Any:
        if request.run_id == a.run_id and released.is_set():
            run = backend._runs[handle.external_id]  # noqa: SLF001
            run.ended = run.ended or Exited(0)
        return await real_poll(request, handle)

    backend.poll = poll  # type: ignore[method-assign]
    backend.script(*([Running()] * 50000), Exited(0), run_id=a.run_id)
    a_task = asyncio.create_task(engine.run(a, round=0, attempt=1))
    while (await engine.repo.get(a.run_id) or {}).get("status") not in ("dispatched", "running"):
        await asyncio.sleep(0.001)
    real_note, real_give_back = engine.repo.note, engine.repo.end_unstarted

    async def note(run_id: str, values: Any) -> Any:
        if run_id == b.run_id:
            raise ConnectionError("the database went away")
        return await real_note(run_id, values)

    async def give_back(*args: Any, **kwargs: Any) -> Any:
        raise ConnectionError("the database went away")

    engine.repo.note = note  # type: ignore[method-assign]
    if give_back_fails:
        engine.repo.end_unstarted = give_back  # type: ignore[method-assign]
    real_lookup = engine.repo.stopping_for
    if lookup_fails:
        engine.repo.stopping_for = give_back  # type: ignore[method-assign]
    if lookup_raises is not None:

        async def lookup(run_id: str) -> Any:
            raise lookup_raises

        engine.repo.stopping_for = lookup  # type: ignore[method-assign]
    with pytest.raises((ConnectionError, type(lookup_raises) if lookup_raises else ConnectionError)):
        await engine.run(b, round=0, attempt=1)
    engine.repo.note, engine.repo.end_unstarted = real_note, real_give_back  # type: ignore[method-assign]
    engine.repo.stopping_for = real_lookup  # type: ignore[method-assign]
    return engine, backend, a, b, a_task, released


async def test_a_start_that_fails_before_its_backend_gives_back_the_runs_it_asked_to_stop(
    db_with_migrations: DatabasePool,
) -> None:
    """A start embry0 failed to record before asking its backend ran nothing: the run it asked to stop is the
    branch's live run again, as after a refusal, and its waiter goes on to its own verdict. The failed start's row
    ends ``error`` (``engine_error``)."""
    engine, backend, a, b, a_task, released = await _start_failing_after_the_supersede(
        db_with_migrations, give_back_fails=False
    )
    row = await engine.repo.get(a.run_id)
    assert row is not None and row["status"] in ACTIVE_STATUSES, (
        f"B never reached its backend, yet A's row is {row and row['status']}: left stopping until the reconcile"
    )
    released.set()
    a_verdict = await asyncio.wait_for(a_task, 10)
    assert a_verdict.status == "passed" and backend.cancelled == [], (a_verdict, backend.cancelled)
    b_row = await engine.repo.get(b.run_id)
    assert b_row is not None and (b_row["status"], b_row["reason"]) == ("error", "engine_error"), b_row


async def test_a_start_that_fails_before_its_backend_stops_what_it_cannot_give_back(
    db_with_migrations: DatabasePool,
) -> None:
    """The same, the database refusing the give-back too: the run the start asked to stop is stopped at once,
    never left stopping with no stop until the reconcile, up to ten minutes later."""
    engine, backend, a, _b, a_task, _released = await _start_failing_after_the_supersede(
        db_with_migrations, give_back_fails=True
    )
    await asyncio.wait_for(a_task, 10)
    await asyncio.wait_for(engine.settle(), 10)
    row = await engine.repo.get(a.run_id)
    assert a.run_id in backend.cancelled and row is not None and row["status"] == "superseded", (
        f"A's row is {row and row['status']} and A was cancelled: {a.run_id in backend.cancelled}"
    )


async def test_a_start_its_backend_took_stops_what_it_superseded_whatever_fails_after(
    db_with_migrations: DatabasePool,
) -> None:
    """Once the backend took the new run's start, the new run is live: if embry0 then fails to record it, the run it
    superseded stays stopping, its stop running, never given back, or two runs of the branch would be live at once.
    Its backend never confirms the stop here, so a give-back could not hide behind a stop that ended first."""
    db = db_with_migrations
    await _job(db, "job-A")
    await _job(db, "job-B")
    backend = FakeBackend()
    engine, _clock, _counted = _engine(db, backend)
    engine.sleep = _tick
    a, b = _request("job-A"), _request("job-B", head=OTHER_HEAD)
    backend.script(*([Running()] * 50000), Exited(0))
    real_cancel = backend.cancel

    async def cancel_unconfirmed(request: Any, handle: Any) -> bool:  # A's stop never sees A end
        return False if request.run_id == a.run_id else await real_cancel(request, handle)

    backend.cancel = cancel_unconfirmed  # type: ignore[method-assign]
    a_task = asyncio.create_task(engine.run(a, round=0, attempt=1))
    while (await engine.repo.get(a.run_id) or {}).get("status") not in ("dispatched", "running"):
        await asyncio.sleep(0.001)
    real_dispatched = engine.repo.dispatched

    async def dispatched(run_id: str, **kwargs: Any) -> Any:
        if run_id == b.run_id:
            raise ConnectionError("the database went away")
        return await real_dispatched(run_id, **kwargs)

    engine.repo.dispatched = dispatched  # type: ignore[method-assign]
    try:
        with pytest.raises(ConnectionError):
            await engine.run(b, round=0, attempt=1)
        await asyncio.sleep(0.05)
        row = await engine.repo.get(a.run_id)
        stopping = a.run_id in engine._stops
    finally:
        engine.repo.dispatched = real_dispatched  # type: ignore[method-assign]
        for task in [a_task, *engine._tasks]:
            task.cancel()
        await asyncio.gather(a_task, *engine._tasks, return_exceptions=True)
    assert row is not None and row["status"] == "stopping" and stopping, (
        f"B's backend took its start, yet A's row is {row and row['status']} (its stop running: {stopping}): "
        "two runs of the branch live at once"
    )


@pytest.mark.timeout(15)
async def test_settle_returns_when_a_stop_has_just_ended(db_with_migrations: DatabasePool) -> None:
    """``settle`` waits on the stops not done yet. A stop that has just ended, its discard callback still queued,
    never keeps it spinning: gathering only done tasks never yields to the loop, so the callback never ran and no
    timer could end the wait (only this test's timeout would)."""
    engine, _clock, _counted = _engine(db_with_migrations, FakeBackend())

    async def ended() -> None:
        return None

    task = asyncio.create_task(ended())
    engine._tasks.add(task)  # as a stop is tracked
    task.add_done_callback(engine._tasks.discard)
    await asyncio.sleep(0)  # the stop runs and ends; its discard callback waits for the loop's next turn
    assert task.done() and task in engine._tasks
    await asyncio.wait_for(engine.settle(), 5)


async def test_a_waiter_that_gives_up_at_its_deadline_is_never_given_back_by_a_late_refusal(
    db_with_migrations: DatabasePool,
) -> None:
    """Job B's start is refused, and its give-back is still being written when job A's waiter passes A's deadline
    and gives up on that start. The two are exclusive on A's row: A's waiter says so on the row first, and the
    give-back, though it read the clock before A's deadline, stops A instead of giving it back with nobody waiting."""
    db = db_with_migrations
    await _job(db, "job-A")
    await _job(db, "job-B")
    backend = FakeBackend()
    engine, clock, _counted = _engine(db, backend)
    engine.sleep = _tick
    a, b = _request("job-A"), _request("job-B", head=OTHER_HEAD)
    backend.script(*([Running()] * 50000), Exited(0))
    giving_back, waiter_returned = asyncio.Event(), asyncio.Event()
    real_give_back = engine.repo.end_unstarted

    async def give_back(*args: Any, **kwargs: Any) -> Any:
        giving_back.set()  # its clock is read: before A's deadline
        await waiter_returned.wait()
        return await real_give_back(*args, **kwargs)

    engine.repo.end_unstarted = give_back  # type: ignore[method-assign]
    hold = asyncio.Event()
    hold.set()  # B's start is refused at once
    await _refused_while(engine, backend, b, hold)
    a_task = asyncio.create_task(engine.run(a, round=0, attempt=1))
    while (await engine.repo.get(a.run_id) or {}).get("status") not in ("dispatched", "running"):
        await asyncio.sleep(0.001)
    b_task = asyncio.create_task(engine.run(b, round=0, attempt=1))
    await giving_back.wait()
    row = await engine.repo.get(a.run_id)
    assert row is not None
    clock.at = row["deadline_at"] + timedelta(
        seconds=1
    )  # A's waiter passes A's deadline while B's give-back is written
    a_verdict = await asyncio.wait_for(a_task, 10)
    waiter_returned.set()
    await asyncio.wait_for(b_task, 10)
    await asyncio.wait_for(engine.settle(), 10)
    row = await engine.repo.get(a.run_id)
    assert row is not None and row["status"] not in (*ACTIVE_STATUSES, "stopping"), (
        f"A's waiter gave up ({a_verdict.status}), then the refusal gave A back: A's row is "
        f"{row and row['status']}, live with nobody waiting on it"
    )
    assert a.run_id in backend.cancelled, "A is stopped at its backend"


async def test_a_waiter_whose_run_is_given_back_as_it_gives_up_stops_the_run_itself(
    db_with_migrations: DatabasePool,
) -> None:
    """The other order: job B's give-back, its clock read before A's deadline, lands just as job A's waiter, past
    that deadline, gives up on B's start. The waiter's mark then finds A active again: the waiter stops A itself,
    past its deadline, never leaving it live with nobody waiting on it."""
    db = db_with_migrations
    await _job(db, "job-A")
    await _job(db, "job-B")
    backend = FakeBackend()
    engine, clock, _counted = _engine(db, backend)
    engine.sleep = _tick
    a, b = _request("job-A"), _request("job-B", head=OTHER_HEAD)
    backend.script(*([Running()] * 50000), Exited(0))
    at_mark, given_back = asyncio.Event(), asyncio.Event()
    marks: list[bool] = []
    real_give_back, real_abandon = engine.repo.end_unstarted, engine.repo.abandon

    async def give_back(*args: Any, **kwargs: Any) -> Any:
        row = await engine.repo.get(a.run_id)
        assert row is not None
        clock.at = row["deadline_at"] + timedelta(seconds=1)  # A's deadline passes after this give-back read its clock
        await at_mark.wait()  # A's waiter is giving up on B's start
        restored = await real_give_back(*args, **kwargs)
        given_back.set()
        return restored

    async def abandon(run_id: str) -> bool:
        at_mark.set()
        await given_back.wait()
        marks.append(await real_abandon(run_id))
        return marks[-1]

    engine.repo.end_unstarted = give_back  # type: ignore[method-assign]
    engine.repo.abandon = abandon  # type: ignore[method-assign]
    hold = asyncio.Event()
    hold.set()
    await _refused_while(engine, backend, b, hold)
    a_task = asyncio.create_task(engine.run(a, round=0, attempt=1))
    while (await engine.repo.get(a.run_id) or {}).get("status") not in ("dispatched", "running"):
        await asyncio.sleep(0.001)
    await asyncio.wait_for(engine.run(b, round=0, attempt=1), 10)
    a_verdict = await asyncio.wait_for(a_task, 10)
    await asyncio.wait_for(engine.settle(), 10)
    row = await engine.repo.get(a.run_id)
    assert marks == [False], f"the give-back did not land before the waiter's mark: {marks}"
    assert row is not None and row["status"] == "timed_out" and a.run_id in backend.cancelled, (
        f"A was given back as its waiter gave up; A's waiter read {a_verdict.status} and A's row is "
        f"{row and row['status']}: live with nobody waiting on it unless its waiter stops it"
    )
    assert a_verdict.status == "timed_out", a_verdict


async def test_a_failure_inside_the_supersede_gives_back_what_it_asked_to_stop(
    db_with_migrations: DatabasePool,
) -> None:
    """The connection drops just after job A's run was asked to stop, inside the supersede, before any list of it
    reached the start: the run stopping for the failed start is found all the same, and given back."""
    db = db_with_migrations
    await _job(db, "job-A")
    await _job(db, "job-B")
    backend = FakeBackend()
    engine, _clock, _counted = _engine(db, backend)
    engine.sleep = _tick
    a, b = _request("job-A"), _request("job-B", head=OTHER_HEAD)
    backend.script(*([Running()] * 50000), Exited(0))
    a_task = asyncio.create_task(engine.run(a, round=0, attempt=1))
    while (await engine.repo.get(a.run_id) or {}).get("status") not in ("dispatched", "running"):
        await asyncio.sleep(0.001)
    real_stopping = engine.repo.stopping

    async def stopping(run_id: str, end: Any) -> Any:
        written = await real_stopping(run_id, end)
        if run_id == a.run_id:
            raise ConnectionError("the connection dropped after the write")
        return written

    engine.repo.stopping = stopping  # type: ignore[method-assign]
    try:
        with pytest.raises(ConnectionError):
            await engine.run(b, round=0, attempt=1)
    finally:
        engine.repo.stopping = real_stopping  # type: ignore[method-assign]
    row = await engine.repo.get(a.run_id)
    a_task.cancel()
    await asyncio.gather(a_task, return_exceptions=True)
    assert row is not None and row["status"] in ACTIVE_STATUSES, (
        f"B never reached its backend, yet A's row is {row and row['status']}, stopping with no stop until the reconcile"
    )


async def test_a_failed_start_still_gives_back_what_it_knows_when_the_lookup_fails(
    db_with_migrations: DatabasePool,
) -> None:
    """A start fails after its supersede (recording its request fails), and looking up what it asked to stop fails
    too: the runs it knows it asked to stop are given back all the same."""
    engine, backend, a, _b, a_task, released = await _start_failing_after_the_supersede(
        db_with_migrations, give_back_fails=False, lookup_fails=True
    )
    row = await engine.repo.get(a.run_id)
    released.set()
    await asyncio.wait_for(a_task, 10)
    assert row is not None and row["status"] in ACTIVE_STATUSES and backend.cancelled == [], (
        f"the lookup failed, and A, which the start knew it asked to stop, is {row and row['status']}"
    )


async def test_a_start_cancelled_in_flight_stops_what_it_superseded(db_with_migrations: DatabasePool) -> None:
    """Job B's task is cancelled (its job's cancel, a shutdown) while B's start is in flight, which its backend may
    have taken: the run B asked to stop is stopped at once, never left stopping with no stop, and the cancel goes
    on."""
    db = db_with_migrations
    await _job(db, "job-A")
    await _job(db, "job-B")
    backend = FakeBackend()
    engine, _clock, _counted = _engine(db, backend)
    engine.sleep = _tick
    a, b = _request("job-A"), _request("job-B", head=OTHER_HEAD)
    backend.script(*([Running()] * 50000), Exited(0))
    a_task = asyncio.create_task(engine.run(a, round=0, attempt=1))
    while (await engine.repo.get(a.run_id) or {}).get("status") not in ("dispatched", "running"):
        await asyncio.sleep(0.001)
    b_in_start = asyncio.Event()
    real_start = backend.start

    async def start(request: Any) -> Any:
        if request.run_id == b.run_id:
            b_in_start.set()
            await asyncio.Event().wait()
        return await real_start(request)

    backend.start = start  # type: ignore[method-assign]
    b_task = asyncio.create_task(engine.run(b, round=0, attempt=1))
    await b_in_start.wait()
    b_task.cancel()
    (outcome,) = await asyncio.gather(b_task, return_exceptions=True)
    await asyncio.wait_for(a_task, 10)
    await asyncio.wait_for(engine.settle(), 10)
    row = await engine.repo.get(a.run_id)
    assert isinstance(outcome, asyncio.CancelledError), f"the cancel was swallowed: {outcome!r}"
    assert a.run_id in backend.cancelled and row is not None and row["status"] == "superseded", (
        f"B's start was cancelled in flight; A's row is {row and row['status']}, stopped: {a.run_id in backend.cancelled}"
    )


async def test_a_start_cancelled_inside_its_supersede_gives_back_the_run_it_asked_to_stop(
    db_with_migrations: DatabasePool,
) -> None:
    """Job B's task is cancelled while the supersede's write that asked job A's run to stop is in flight, after it
    landed: no list of A reached the start. B's backend was never asked, so B ran nothing: A, stopping for B, is
    found by what superseded it and given back, as after a failure, and A's waiter goes on with it."""
    db = db_with_migrations
    await _job(db, "job-A")
    await _job(db, "job-B")
    backend = FakeBackend()
    engine, _clock, _counted = _engine(db, backend)
    engine.sleep = _tick
    a, b = _request("job-A"), _request("job-B", head=OTHER_HEAD)
    backend.script(*([Running()] * 50000), Exited(0))
    a_task = asyncio.create_task(engine.run(a, round=0, attempt=1))
    while (await engine.repo.get(a.run_id) or {}).get("status") not in ("dispatched", "running"):
        await asyncio.sleep(0.001)
    written = asyncio.Event()
    real_stopping = engine.repo.stopping

    async def stopping(run_id: str, end: Any) -> Any:
        done = await real_stopping(run_id, end)
        if run_id == a.run_id:
            written.set()
            await asyncio.Event().wait()  # the answer is still on its way when the cancel comes
        return done

    engine.repo.stopping = stopping  # type: ignore[method-assign]
    b_task = asyncio.create_task(engine.run(b, round=0, attempt=1))
    await written.wait()
    b_task.cancel()
    (outcome,) = await asyncio.gather(b_task, return_exceptions=True)
    engine.repo.stopping = real_stopping  # type: ignore[method-assign]
    await asyncio.wait_for(engine.settle(), 10)
    row = await engine.repo.get(a.run_id)
    still_waiting = not a_task.done()
    a_task.cancel()
    await asyncio.gather(a_task, return_exceptions=True)
    assert isinstance(outcome, asyncio.CancelledError), f"the cancel was swallowed: {outcome!r}"
    assert row is not None and row["status"] in ACTIVE_STATUSES and still_waiting and backend.cancelled == [], (
        f"B ran nothing, yet A's row is {row and row['status']} (its waiter still waiting: {still_waiting}, "
        f"cancelled at its backend: {backend.cancelled})"
    )


THIRD_HEAD = "fedcba9876543210fedcba9876543210fedcba98"


def _held_refusals(backend: FakeBackend, *requests: Any) -> tuple[dict[str, asyncio.Event], dict[str, asyncio.Event]]:
    """Each of ``requests``' starts is held until its own event is set, then refused. The events to set, and the
    events set when each start is asked for."""
    hold = {r.run_id: asyncio.Event() for r in requests}
    asked = {r.run_id: asyncio.Event() for r in requests}
    real_start = backend.start

    async def start(request: Any) -> Any:
        if request.run_id not in hold:
            return await real_start(request)
        asked[request.run_id].set()
        await hold[request.run_id].wait()
        return NoVerdict("backend_down", "the backend refused the start")

    backend.start = start  # type: ignore[method-assign]
    return hold, asked


@pytest.mark.parametrize("order", ["older_first", "newer_first", "together"])
async def test_two_refusals_at_once_leave_no_refused_run_live(db_with_migrations: DatabasePool, order: str) -> None:
    """Job B's start supersedes job A's live run; while it is in flight, job C's start supersedes B (queued, so the
    branch's active run). Both are refused, one backend outage refusing both, in either order or together. B ran
    nothing, so its row ends whatever is stopping it: a refusal of C never gives B back, queued with nobody waiting.
    The two give-backs, each ending its own run and giving back the other's, never wait on each other."""
    db = db_with_migrations
    for job in ("job-A", "job-B", "job-C"):
        await _job(db, job)
    backend = FakeBackend()
    engine, _clock, _counted = _engine(db, backend)
    engine.sleep = _tick
    a, b, c = _request("job-A"), _request("job-B", head=OTHER_HEAD), _request("job-C", head=THIRD_HEAD)
    backend.script(*([Running()] * 50000), Exited(0))
    hold, asked = _held_refusals(backend, b, c)
    a_task = asyncio.create_task(engine.run(a, round=0, attempt=1))
    while (await engine.repo.get(a.run_id) or {}).get("status") not in ("dispatched", "running"):
        await asyncio.sleep(0.001)
    b_task = asyncio.create_task(engine.run(b, round=0, attempt=1))
    await asked[b.run_id].wait()
    c_task = asyncio.create_task(engine.run(c, round=0, attempt=1))
    await asked[c.run_id].wait()
    first, second = (b, c) if order == "older_first" else (c, b)
    if order == "together":
        hold[b.run_id].set()
        hold[c.run_id].set()
    else:
        hold[first.run_id].set()
        await asyncio.wait_for(b_task if first is b else c_task, 10)
        hold[second.run_id].set()
    verdicts = await asyncio.wait_for(asyncio.gather(b_task, c_task), 10)
    await asyncio.wait_for(engine.settle(), 10)
    rows = {k: await engine.repo.get(r.run_id) for k, r in (("A", a), ("B", b), ("C", c))}
    a_waiting = not a_task.done()
    a_task.cancel()
    await asyncio.gather(a_task, return_exceptions=True)
    statuses = {k: row and row["status"] for k, row in rows.items()}
    assert [v.status for v in verdicts] == ["error", "error"], verdicts
    assert (statuses["B"], statuses["C"]) == ("error", "error"), f"a refused run is left live: {statuses}"
    assert statuses["A"] not in ACTIVE_STATUSES or a_waiting, f"A is live with nobody waiting on it: {statuses}"


async def test_a_cancelled_job_s_run_is_never_given_back_by_a_late_refusal(db_with_migrations: DatabasePool) -> None:
    """Job A is cancelled while job B's start, which superseded A's run, is in flight: its waiter is cancelled, then
    its runs are. A, stopping for B, has no waiter now, so B's refusal stops it instead of giving it back, live with
    its job cancelled until the reconcile."""
    db = db_with_migrations
    await _job(db, "job-A")
    await _job(db, "job-B")
    backend = FakeBackend()
    engine, _clock, _counted = _engine(db, backend)
    engine.sleep = _tick
    a, b = _request("job-A"), _request("job-B", head=OTHER_HEAD)
    backend.script(*([Running()] * 50000), Exited(0))
    hold, asked = _held_refusals(backend, b)
    a_task = asyncio.create_task(engine.run(a, round=0, attempt=1))
    while (await engine.repo.get(a.run_id) or {}).get("status") not in ("dispatched", "running"):
        await asyncio.sleep(0.001)
    b_task = asyncio.create_task(engine.run(b, round=0, attempt=1))
    await asked[b.run_id].wait()
    a_task.cancel()  # the job's cancel: its waiter first, then its runs
    await asyncio.gather(a_task, return_exceptions=True)
    await asyncio.wait_for(engine.cancel_job("job-A"), 10)
    hold[b.run_id].set()
    await asyncio.wait_for(b_task, 10)
    await asyncio.wait_for(engine.settle(), 10)
    row = await engine.repo.get(a.run_id)
    assert row is not None and row["status"] not in (*ACTIVE_STATUSES, "stopping") and a.run_id in backend.cancelled, (
        f"job A was cancelled; B's refusal left A {row and row['status']} (cancelled at its backend: "
        f"{a.run_id in backend.cancelled}), with nobody waiting on it"
    )


async def test_a_start_cancelled_before_its_backend_was_asked_gives_back_what_it_superseded(
    db_with_migrations: DatabasePool,
) -> None:
    """Job B is cancelled while its request is being recorded, before its backend is asked: B ran nothing, so job
    A's run is given back, as after a failure in the same place, and A's waiter goes on with it; B's row ends
    cancelled."""
    db = db_with_migrations
    await _job(db, "job-A")
    await _job(db, "job-B")
    backend = FakeBackend()
    engine, _clock, _counted = _engine(db, backend)
    engine.sleep = _tick
    a, b = _request("job-A"), _request("job-B", head=OTHER_HEAD)
    backend.script(*([Running()] * 50000), Exited(0))
    a_task = asyncio.create_task(engine.run(a, round=0, attempt=1))
    while (await engine.repo.get(a.run_id) or {}).get("status") not in ("dispatched", "running"):
        await asyncio.sleep(0.001)
    recording = asyncio.Event()
    real_note = engine.repo.note

    async def note(run_id: str, values: Any) -> Any:
        if run_id == b.run_id and "request" in dict(values):
            recording.set()
            await asyncio.Event().wait()  # B's request is being recorded when job B is cancelled
        return await real_note(run_id, values)

    engine.repo.note = note  # type: ignore[method-assign]
    b_task = asyncio.create_task(engine.run(b, round=0, attempt=1))
    await recording.wait()
    b_task.cancel()
    (outcome,) = await asyncio.gather(b_task, return_exceptions=True)
    engine.repo.note = real_note  # type: ignore[method-assign]
    await asyncio.wait_for(engine.settle(), 10)
    rows = {k: await engine.repo.get(r.run_id) for k, r in (("A", a), ("B", b))}
    a_waiting = not a_task.done()
    a_task.cancel()
    await asyncio.gather(a_task, return_exceptions=True)
    assert isinstance(outcome, asyncio.CancelledError), f"the cancel was swallowed: {outcome!r}"
    assert not [r for r in backend.started if r.run_id == b.run_id], "B's backend was asked"
    assert rows["A"] is not None and rows["A"]["status"] in ACTIVE_STATUSES and a_waiting and backend.cancelled == [], (
        f"B ran nothing, yet A's row is {rows['A'] and rows['A']['status']} (its waiter waiting: {a_waiting})"
    )
    assert rows["B"] is not None and rows["B"]["status"] == "cancelled", rows["B"] and rows["B"]["status"]


async def test_settle_waits_for_what_a_cancelled_start_does_after_it(db_with_migrations: DatabasePool) -> None:
    """What a start cancelled in flight does after the cancel runs in the background, kept by the engine: settle
    waits for it, and it is never left without a reference."""
    db = db_with_migrations
    await _job(db, "job-A")
    await _job(db, "job-B")
    backend = FakeBackend()
    engine, _clock, _counted = _engine(db, backend)
    engine.sleep = _tick
    a, b = _request("job-A"), _request("job-B", head=OTHER_HEAD)
    backend.script(*([Running()] * 50000), Exited(0))
    _hold, asked = _held_refusals(backend, b)
    a_task = asyncio.create_task(engine.run(a, round=0, attempt=1))
    while (await engine.repo.get(a.run_id) or {}).get("status") not in ("dispatched", "running"):
        await asyncio.sleep(0.001)
    looked_up = asyncio.Event()
    real_lookup = engine.repo.stopping_for

    async def slow_lookup(run_id: str) -> Any:
        await looked_up.wait()
        return await real_lookup(run_id)

    engine.repo.stopping_for = slow_lookup  # type: ignore[method-assign]
    b_task = asyncio.create_task(engine.run(b, round=0, attempt=1))
    await asked[b.run_id].wait()
    b_task.cancel()
    await asyncio.gather(b_task, return_exceptions=True)
    try:
        await asyncio.wait_for(engine.settle(), 0.2)
        settled_early = True
    except TimeoutError:
        settled_early = False
    looked_up.set()
    await asyncio.wait_for(engine.settle(), 10)
    await asyncio.wait_for(a_task, 10)
    row = await engine.repo.get(a.run_id)
    assert not settled_early, "settle returned while the cancelled start's background work was still running"
    assert row is not None and row["status"] == "superseded" and a.run_id in backend.cancelled, row and row["status"]


async def test_a_failed_start_s_lookup_too_deep_to_read_acts_on_no_guess(db_with_migrations: DatabasePool) -> None:
    """A start fails after its supersede, and the look-up of what it asked to stop finds a value too deep to read
    (#527): that goes up as it is, and the run the start knew it asked to stop is neither given back nor stopped on
    a guess."""
    engine, backend, a, _b, a_task, _released = await _start_failing_after_the_supersede(
        db_with_migrations, give_back_fails=False, lookup_raises=StoredValueTooDeep("report")
    )
    row = await engine.repo.get(a.run_id)
    a_task.cancel()
    await asyncio.gather(a_task, return_exceptions=True)
    assert row is not None and row["status"] == "stopping" and a.run_id not in engine._stops, (
        f"a look-up that could not be read was acted on: A's row is {row and row['status']}"
    )
    assert backend.cancelled == []


async def test_a_cancelled_start_s_lookup_too_deep_to_read_acts_on_no_guess(db_with_migrations: DatabasePool) -> None:
    """A start is cancelled in flight, and the look-up of what it asked to stop finds a value too deep to read
    (#527): its background work ends with that error, giving back and stopping nothing."""
    db = db_with_migrations
    await _job(db, "job-A")
    await _job(db, "job-B")
    backend = FakeBackend()
    engine, _clock, _counted = _engine(db, backend)
    engine.sleep = _tick
    a, b = _request("job-A"), _request("job-B", head=OTHER_HEAD)
    backend.script(*([Running()] * 50000), Exited(0))
    _hold, asked = _held_refusals(backend, b)
    a_task = asyncio.create_task(engine.run(a, round=0, attempt=1))
    while (await engine.repo.get(a.run_id) or {}).get("status") not in ("dispatched", "running"):
        await asyncio.sleep(0.001)

    async def too_deep(run_id: str) -> Any:
        raise StoredValueTooDeep("report")

    engine.repo.stopping_for = too_deep  # type: ignore[method-assign]
    background: list[asyncio.Task[None]] = []
    real_track = engine._track

    def track(coroutine: Any) -> asyncio.Task[None]:
        background.append(real_track(coroutine))
        return background[-1]

    engine._track = track  # type: ignore[method-assign]
    b_task = asyncio.create_task(engine.run(b, round=0, attempt=1))
    await asked[b.run_id].wait()
    b_task.cancel()
    await asyncio.gather(b_task, return_exceptions=True)
    await asyncio.wait_for(engine.settle(), 10)
    errors = [t.exception() for t in background if t.done() and not t.cancelled()]
    row = await engine.repo.get(a.run_id)
    a_task.cancel()
    await asyncio.gather(a_task, return_exceptions=True)
    assert any(isinstance(e, StoredValueTooDeep) for e in errors), f"the error was swallowed: {errors}"
    assert row is not None and row["status"] == "stopping" and backend.cancelled == [], row and row["status"]


async def _live(engine: VerificationRunEngine, request: Any) -> None:
    while (await engine.repo.get(request.run_id) or {}).get("status") not in ("dispatched", "running"):
        await asyncio.sleep(0.001)


def _recorded_never(engine: VerificationRunEngine, b: Any, *, fails: bool) -> asyncio.Event:
    """B's request is never recorded: the write fails, or hangs until B is cancelled. Set once it is reached."""
    recording = asyncio.Event()
    real_note = engine.repo.note

    async def note(run_id: str, values: Any) -> Any:
        if run_id == b.run_id and "request" in dict(values):
            recording.set()
            if fails:
                raise ConnectionError("the database went away while B's request was recorded")
            await asyncio.Event().wait()
        return await real_note(run_id, values)

    engine.repo.note = note  # type: ignore[method-assign]
    return recording


def _slow_to_stop(backend: FakeBackend, run_id: str) -> asyncio.Event:
    """``run_id``'s cancel is taken but takes effect only once the event is set, as a workflow run takes seconds."""
    stoppable = asyncio.Event()
    real_cancel = backend.cancel

    async def cancel(request: Any, handle: Any) -> bool:
        if handle.run_id == run_id and not stoppable.is_set():
            backend.cancelled.append(handle.run_id)
            return True
        return await real_cancel(request, handle)

    backend.cancel = cancel  # type: ignore[method-assign]
    return stoppable


@pytest.mark.parametrize("ends", ["cancelled", "failed"])
async def test_a_start_that_ran_nothing_never_gives_back_a_run_another_writer_stopped(
    db_with_migrations: DatabasePool, ends: str
) -> None:
    """Job B's supersede notes job A's run (``superseded_by``), then job A's cancel asks A to stop before B's stopping
    write lands, so that write loses: B never stopped A. B is then cancelled, or fails, while its request is recorded,
    before its backend is asked. B gives back only the runs it stopped itself: A stays stopping for its job's cancel
    and its stop goes on, never live again with its job cancelled and nobody waiting on it."""
    db = db_with_migrations
    await _job(db, "job-A")
    await _job(db, "job-B")
    backend = FakeBackend()
    engine, _clock, _counted = _engine(db, backend)
    engine.sleep = _tick
    a, b = _request("job-A"), _request("job-B", head=OTHER_HEAD)
    backend.script(*([Running()] * 50000), Exited(0))
    a_task = asyncio.create_task(engine.run(a, round=0, attempt=1))
    await _live(engine, a)
    stoppable = _slow_to_stop(backend, a.run_id)
    real_stopping = engine.repo.stopping
    lost: list[bool] = []

    async def stopping(run_id: str, end: Any) -> bool:
        if run_id == a.run_id and dict(end).get("status") == "superseded":
            a_task.cancel()  # job A's cancel, as the executor does it: its waiter, then its runs
            await asyncio.gather(a_task, return_exceptions=True)
            await asyncio.wait_for(engine.cancel_job("job-A"), 10)
            lost.append(not await real_stopping(run_id, end))
            return not lost[-1]
        return await real_stopping(run_id, end)

    engine.repo.stopping = stopping  # type: ignore[method-assign]
    recording = _recorded_never(engine, b, fails=ends == "failed")
    b_task = asyncio.create_task(engine.run(b, round=0, attempt=1))
    await recording.wait()
    if ends == "cancelled":
        b_task.cancel()
    await asyncio.gather(b_task, return_exceptions=True)
    await asyncio.sleep(0.2)
    row = await engine.repo.get(a.run_id)
    stoppable.set()
    await asyncio.wait_for(engine.settle(), 20)
    assert lost == [True], f"B's stopping write did not lose to job A's cancel: {lost}"
    assert row is not None and row["status"] not in ACTIVE_STATUSES, (
        f"B never stopped A (job A's cancel did), yet B, {ends}, gave A back: A is {row and row['status']}, its job "
        "cancelled, nobody waiting on it"
    )


async def test_a_replay_of_a_refused_run_reads_its_end_though_a_newer_start_is_in_flight(
    db_with_migrations: DatabasePool,
) -> None:
    """Job B's start superseded job A's run, and job C's start superseded B while B's was in flight. B's refusal ends
    B's row, which still records that C asked it to stop. A replay of B's attempt reads B's own end at once: a run
    that has ended waits on no start, C's still in flight included."""
    db = db_with_migrations
    for job in ("job-A", "job-B", "job-C"):
        await _job(db, job)
    backend = FakeBackend()
    engine, _clock, _counted = _engine(db, backend)
    engine.sleep = _tick
    a, b, c = _request("job-A"), _request("job-B", head=OTHER_HEAD), _request("job-C", head=THIRD_HEAD)
    backend.script(*([Running()] * 50000), Exited(0))
    hold, asked = _held_refusals(backend, b, c)
    a_task = asyncio.create_task(engine.run(a, round=0, attempt=1))
    await _live(engine, a)
    b_task = asyncio.create_task(engine.run(b, round=0, attempt=1))
    await asked[b.run_id].wait()
    c_task = asyncio.create_task(engine.run(c, round=0, attempt=1))
    await asked[c.run_id].wait()
    hold[b.run_id].set()
    await asyncio.wait_for(b_task, 10)
    try:
        replay = await asyncio.wait_for(engine.run(b, round=0, attempt=1), 5)
    except TimeoutError:
        replay = None
    hold[c.run_id].set()
    await asyncio.wait_for(c_task, 10)
    a_task.cancel()
    await asyncio.gather(a_task, return_exceptions=True)
    await asyncio.wait_for(engine.settle(), 10)
    assert replay is not None and replay.status == "error", (
        f"B's run ended (refused), yet a replay of its attempt read {replay and replay.status}: it waited on C's "
        "start, still in flight"
    )


@pytest.mark.parametrize("ends", ["cancelled", "failed"])
async def test_a_waiter_s_own_stop_is_never_undone_by_a_start_that_ran_nothing(
    db_with_migrations: DatabasePool, ends: str
) -> None:
    """Job A's run is still queued at its backend past its queue timeout: its waiter asks it to stop just as job B's
    supersede has noted it, so B's stopping write loses. B then ends before its backend is asked. A's waiter, which
    waited on its own stop, reads A's own end (``queue_timeout``), never a verdict read from a run given back."""
    db = db_with_migrations
    await _job(db, "job-A")
    await _job(db, "job-B")
    backend = FakeBackend()
    engine, clock, _counted = _engine(db, backend)
    engine.sleep = _tick
    a, b = _request("job-A"), _request("job-B", head=OTHER_HEAD)
    backend.script(*([Queued()] * 50000), Exited(0))
    a_task = asyncio.create_task(engine.run(a, round=0, attempt=1))
    await _live(engine, a)
    stoppable = _slow_to_stop(backend, a.run_id)
    real_stopping = engine.repo.stopping
    lost: list[bool] = []

    async def stopping(run_id: str, end: Any) -> bool:
        if run_id == a.run_id and dict(end).get("status") == "superseded":
            row = await real_get(a.run_id)
            clock.at = row["queued_at"] + timedelta(minutes=a.settings.queue_timeout_minutes, seconds=1)
            while (await real_get(a.run_id))["status"] != "stopping":  # A's waiter asks A to stop first
                await asyncio.sleep(0.001)
            lost.append(not await real_stopping(run_id, end))
            return not lost[-1]
        return await real_stopping(run_id, end)

    real_get = engine.repo.get
    engine.repo.stopping = stopping  # type: ignore[method-assign]
    recording = _recorded_never(engine, b, fails=ends == "failed")
    b_task = asyncio.create_task(engine.run(b, round=0, attempt=1))
    await recording.wait()
    if ends == "cancelled":
        b_task.cancel()
    await asyncio.gather(b_task, return_exceptions=True)
    await asyncio.sleep(0.2)
    stoppable.set()
    verdict = await asyncio.wait_for(a_task, 10)
    await asyncio.wait_for(engine.settle(), 10)
    row = await engine.repo.get(a.run_id)
    assert lost == [True], f"B's stopping write did not lose to A's own stop: {lost}"
    assert (verdict.status, verdict.reason, row and row["status"]) == ("error", "queue_timeout", "error"), (
        f"A's waiter stopped A for its queue timeout before B could; B, {ends}, gave A back: the waiter read "
        f"{verdict.status} ({verdict.reason}), A's row is {row and row['status']}"
    )


async def test_a_supersede_between_a_job_s_cancel_and_its_stops_never_gives_its_run_back(
    db_with_migrations: DatabasePool,
) -> None:
    """Job A is cancelled. Job B's supersede of A's run lands after the cancel marked the job's stopping runs and
    before it read its active ones, so A is neither: B's refusal must still not give A back, live with its job
    cancelled and nobody waiting on it. The cancel marks the job's stopping runs again once it has asked for the
    stops."""
    db = db_with_migrations
    await _job(db, "job-A")
    await _job(db, "job-B")
    backend = FakeBackend()
    engine, _clock, _counted = _engine(db, backend)
    engine.sleep = _tick
    a, b = _request("job-A"), _request("job-B", head=OTHER_HEAD)
    backend.script(*([Running()] * 50000), Exited(0))
    hold, asked = _held_refusals(backend, b)
    a_task = asyncio.create_task(engine.run(a, round=0, attempt=1))
    await _live(engine, a)
    real_active_of_job = engine.repo.active_of_job
    b_tasks: list[asyncio.Task[Any]] = []

    async def active_of_job(job_id: str) -> Any:
        if job_id == "job-A" and not b_tasks:
            b_tasks.append(asyncio.create_task(engine.run(b, round=0, attempt=1)))
            await asked[b.run_id].wait()  # B superseded A after the cancel's first mark
        return await real_active_of_job(job_id)

    engine.repo.active_of_job = active_of_job  # type: ignore[method-assign]
    a_task.cancel()
    await asyncio.gather(a_task, return_exceptions=True)
    await asyncio.wait_for(engine.cancel_job("job-A"), 10)
    hold[b.run_id].set()
    await asyncio.wait_for(b_tasks[0], 10)
    await asyncio.wait_for(engine.settle(), 10)
    row = await engine.repo.get(a.run_id)
    assert row is not None and row["status"] not in (*ACTIVE_STATUSES, "stopping") and a.run_id in backend.cancelled, (
        f"job A was cancelled; B's supersede landed between the cancel's mark and its stops, and B's refusal left A "
        f"{row and row['status']} (cancelled at its backend: {a.run_id in backend.cancelled})"
    )


async def test_a_refusal_during_a_job_s_cancel_never_gives_its_run_back(db_with_migrations: DatabasePool) -> None:
    """Job A's run is stopping for job B's start in flight when job A is cancelled, and B's refusal lands while the
    cancel is asking for its job's stops, after it read the active ones. The cancel marked the stopping run before
    reading them, so the refusal stops it instead of giving it back unseen by the cancel."""
    db = db_with_migrations
    await _job(db, "job-A")
    await _job(db, "job-B")
    backend = FakeBackend()
    engine, _clock, _counted = _engine(db, backend)
    engine.sleep = _tick
    a, b = _request("job-A"), _request("job-B", head=OTHER_HEAD)
    backend.script(*([Running()] * 50000), Exited(0))
    hold, asked = _held_refusals(backend, b)
    a_task = asyncio.create_task(engine.run(a, round=0, attempt=1))
    await _live(engine, a)
    b_task = asyncio.create_task(engine.run(b, round=0, attempt=1))
    await asked[b.run_id].wait()
    real_active_of_job = engine.repo.active_of_job

    async def active_of_job(job_id: str) -> Any:
        rows = await real_active_of_job(job_id)
        if job_id == "job-A":
            hold[b.run_id].set()  # B is refused now, after the cancel read the job's active runs
            await asyncio.wait_for(asyncio.shield(b_task), 10)
        return rows

    engine.repo.active_of_job = active_of_job  # type: ignore[method-assign]
    a_task.cancel()
    await asyncio.gather(a_task, return_exceptions=True)
    await asyncio.wait_for(engine.cancel_job("job-A"), 10)
    await asyncio.wait_for(engine.settle(), 10)
    row = await engine.repo.get(a.run_id)
    assert row is not None and row["status"] not in (*ACTIVE_STATUSES, "stopping") and a.run_id in backend.cancelled, (
        f"job A was cancelled; B's refusal during the cancel left A {row and row['status']} (cancelled at its "
        f"backend: {a.run_id in backend.cancelled})"
    )


@pytest.mark.parametrize("ends", ["refused", "failed"])
@pytest.mark.parametrize("lands", ["inside_the_first_mark", "after_the_first_mark", "after_the_read"])
async def test_a_newer_start_ending_inside_a_job_s_cancel_never_gives_its_run_back(
    db_with_migrations: DatabasePool, lands: str, ends: str
) -> None:
    """Job A is cancelled: the cancel marks the job's stopping runs, reads its active ones, asks them to stop, and
    marks again. Job B's supersede of A's run lands inside it, after the first mark or after the read (so the
    cancel's own stopping write loses), and B ends before the second mark: refused, or failed before its backend
    was asked. Or it lands inside the first mark, after the mark's snapshot, and B ends before the mark returns:
    its give-back takes its list then and writes it after the read, so only a note taken before the first mark
    keeps A out. Neither mark nor the read saw A as B left it, yet B never gives it back: its job is cancelled, so
    A is stopped, never live with nobody waiting on it until the reconcile."""
    db = db_with_migrations
    await _job(db, "job-A")
    await _job(db, "job-B")
    backend = FakeBackend()
    engine, _clock, _counted = _engine(db, backend)
    engine.sleep = _tick
    a, b = _request("job-A"), _request("job-B", head=OTHER_HEAD)
    backend.script(*([Running()] * 50000), Exited(0))
    release, reached = asyncio.Event(), asyncio.Event()
    if ends == "refused":
        hold, asked = _held_refusals(backend, b)
        release, reached = hold[b.run_id], asked[b.run_id]
    else:
        real_note = engine.repo.note

        async def note(run_id: str, values: Any) -> Any:
            if run_id == b.run_id and "request" in dict(values):
                reached.set()
                await release.wait()
                raise ConnectionError("the database went away while B's request was recorded")
            return await real_note(run_id, values)

        engine.repo.note = note  # type: ignore[method-assign]
    a_task = asyncio.create_task(engine.run(a, round=0, attempt=1))
    await _live(engine, a)
    real_active_of_job, real_stopping, real_abandon_job = (
        engine.repo.active_of_job,
        engine.repo.stopping,
        engine.repo.abandon_job,
    )
    b_tasks: list[asyncio.Task[Any]] = []
    marks = 0
    real_end_unstarted = engine.repo.end_unstarted
    listed, write = asyncio.Event(), asyncio.Event()

    async def end_unstarted(run_id: str, **kwargs: Any) -> Any:
        if run_id == b.run_id and lands == "inside_the_first_mark":
            listed.set()  # B's give-back has taken its list
            await write.wait()  # and writes it after the cancel's read
        return await real_end_unstarted(run_id, **kwargs)

    async def supersede_now() -> None:
        b_tasks.append(asyncio.create_task(engine.run(b, round=0, attempt=1)))
        await reached.wait()  # B's stopping write on A has landed

    async def active_of_job(job_id: str) -> Any:
        if job_id == "job-A" and lands == "after_the_first_mark" and not b_tasks:
            await supersede_now()
        return await real_active_of_job(job_id)

    async def stopping(run_id: str, end: Any) -> bool:
        if run_id == a.run_id and dict(end).get("status") == "cancelled" and lands == "after_the_read" and not b_tasks:
            await supersede_now()
        return await real_stopping(run_id, end)

    async def abandon_job(job_id: str) -> None:
        nonlocal marks
        marks += 1
        if job_id == "job-A" and marks == 1 and lands == "inside_the_first_mark":
            await real_abandon_job(job_id)  # the mark's snapshot: A is active, nothing to mark
            await supersede_now()
            release.set()
            await listed.wait()  # B ended, and its give-back took its list, before the mark returns
            return
        if job_id == "job-A" and marks == 2:  # B ends just before the second mark
            release.set()
            write.set()
            await asyncio.gather(asyncio.shield(b_tasks[0]), return_exceptions=True)
        await real_abandon_job(job_id)

    engine.repo.active_of_job, engine.repo.stopping, engine.repo.abandon_job = (  # type: ignore[method-assign]
        active_of_job,
        stopping,
        abandon_job,
    )
    engine.repo.end_unstarted = end_unstarted  # type: ignore[method-assign]
    a_task.cancel()  # as the executor cancels a job: its waiter, then its runs
    await asyncio.gather(a_task, return_exceptions=True)
    await asyncio.wait_for(engine.cancel_job("job-A"), 10)
    await asyncio.wait_for(engine.settle(), 10)
    row = await engine.repo.get(a.run_id)
    assert len(b_tasks) == 1 and marks == 2, f"the interleaving did not happen: {len(b_tasks)} starts, {marks} marks"
    assert row is not None and row["status"] not in (*ACTIVE_STATUSES, "stopping") and a.run_id in backend.cancelled, (
        f"job A was cancelled; B superseded A inside the cancel ({lands}) and was {ends} before its second mark: A "
        f"is {row and row['status']} (cancelled at its backend: {a.run_id in backend.cancelled})"
    )


@pytest.mark.parametrize("ends", ["cancelled", "failed"])
async def test_a_start_that_ran_nothing_ends_its_own_row_when_it_superseded_nothing(
    db_with_migrations: DatabasePool, ends: str
) -> None:
    """The branch's first run is cancelled, or fails, while its request is recorded, before its backend is asked:
    its row ends (``cancelled``; ``error``, ``engine_error``), never left queued for a job's cancel to stop at its
    backend until its deadline, or for a replay to wait out its queue timeout."""
    db = db_with_migrations
    await _job(db, "job-B")
    backend = FakeBackend()
    engine, _clock, _counted = _engine(db, backend)
    engine.sleep = _tick
    b = _request("job-B")
    recording = _recorded_never(engine, b, fails=ends == "failed")
    b_task = asyncio.create_task(engine.run(b, round=0, attempt=1))
    await recording.wait()
    if ends == "cancelled":
        b_task.cancel()
    await asyncio.gather(b_task, return_exceptions=True)
    await asyncio.wait_for(engine.settle(), 10)
    row = await engine.repo.get(b.run_id)
    want = ("cancelled", None) if ends == "cancelled" else ("error", "engine_error")
    detail = (
        "its start was cancelled before its backend was asked"
        if ends == "cancelled"
        else "embry0 could not record the run before asking its backend"
    )
    assert not backend.started, "B's backend was asked"
    assert row is not None and (row["status"], row["reason"]) == want, (
        f"B ran nothing and was {ends}; its row is {row and row['status']} ({row and row['reason']})"
    )
    assert row["report"].get("detail") == detail, f"B's row tells why it ended as {row['report'].get('detail')!r}"


async def test_a_cancelled_start_is_in_flight_no_more_once_its_work_is_done(db_with_migrations: DatabasePool) -> None:
    """A start cancelled inside its supersede, whose look-up of what it asked to stop then fails, gives back and
    stops nothing. Once that background work is done it is in flight no more, so the reconcile takes up the run it
    left stopping: with the start counted in flight for good, the reconcile would skip that run for good."""
    db = db_with_migrations
    await _job(db, "job-A")
    await _job(db, "job-B")
    backend = FakeBackend()
    engine, _clock, _counted = _engine(db, backend)
    engine.sleep = _tick
    a, b = _request("job-A"), _request("job-B", head=OTHER_HEAD)
    backend.script(*([Running()] * 50000), Exited(0))
    a_task = asyncio.create_task(engine.run(a, round=0, attempt=1))
    await _live(engine, a)
    written = asyncio.Event()
    real_stopping, real_lookup = engine.repo.stopping, engine.repo.stopping_for

    async def stopping(run_id: str, end: Any) -> Any:
        done = await real_stopping(run_id, end)
        if run_id == a.run_id:
            written.set()
            await asyncio.Event().wait()  # B is cancelled here: no list of A reaches its start
        return done

    async def lookup(run_id: str) -> Any:
        raise ConnectionError("the database went away")

    engine.repo.stopping, engine.repo.stopping_for = stopping, lookup  # type: ignore[method-assign]
    b_task = asyncio.create_task(engine.run(b, round=0, attempt=1))
    await written.wait()
    b_task.cancel()
    await asyncio.gather(b_task, return_exceptions=True)
    await asyncio.wait_for(engine.settle(), 10)
    engine.repo.stopping, engine.repo.stopping_for = real_stopping, real_lookup  # type: ignore[method-assign]
    a_task.cancel()  # job A's waiter is gone too: A, stopping for B with no stop, is the reconcile's to find
    await asyncio.gather(a_task, return_exceptions=True)
    in_flight = b.run_id in engine._starting
    taken = await engine.reconcile()
    await asyncio.wait_for(engine.settle(), 10)
    row = await engine.repo.get(a.run_id)
    assert not in_flight and taken == 1 and row is not None and row["status"] == "superseded", (
        f"B's start is over, yet it counts as in flight ({in_flight}): the reconcile took {taken}, A is "
        f"{row and row['status']}"
    )


async def test_a_cancelled_start_gives_back_what_it_knew_when_its_lookup_fails(
    db_with_migrations: DatabasePool,
) -> None:
    """Job B is cancelled while its request is recorded, before its backend is asked, and the look-up of what it
    asked to stop fails: it still gives back the run its supersede returned, and A's waiter goes on with it."""
    db = db_with_migrations
    await _job(db, "job-A")
    await _job(db, "job-B")
    backend = FakeBackend()
    engine, _clock, _counted = _engine(db, backend)
    engine.sleep = _tick
    a, b = _request("job-A"), _request("job-B", head=OTHER_HEAD)
    backend.script(*([Running()] * 50000), Exited(0))
    a_task = asyncio.create_task(engine.run(a, round=0, attempt=1))
    await _live(engine, a)
    recording = _recorded_never(engine, b, fails=False)
    real_lookup = engine.repo.stopping_for

    async def lookup(run_id: str) -> Any:
        raise ConnectionError("the database went away")

    engine.repo.stopping_for = lookup  # type: ignore[method-assign]
    b_task = asyncio.create_task(engine.run(b, round=0, attempt=1))
    await recording.wait()
    b_task.cancel()
    await asyncio.gather(b_task, return_exceptions=True)
    await asyncio.wait_for(engine.settle(), 10)
    engine.repo.stopping_for = real_lookup  # type: ignore[method-assign]
    row = await engine.repo.get(a.run_id)
    a_waiting = not a_task.done()
    a_task.cancel()
    await asyncio.gather(a_task, return_exceptions=True)
    assert row is not None and row["status"] in ACTIVE_STATUSES and a_waiting and backend.cancelled == [], (
        f"B ran nothing and knew it had asked A to stop, yet A is {row and row['status']} (its waiter waiting: "
        f"{a_waiting}, cancelled at its backend: {backend.cancelled})"
    )


async def test_a_new_run_s_row_too_deep_to_read_gives_nothing_back_on_a_guess(
    db_with_migrations: DatabasePool,
) -> None:
    """The new run's own row cannot be read (#527, a value too deep): embry0 acts on no guess. The failure goes up
    as it is; the run it asked to stop is neither given back nor stopped from here (the reconcile reads it later),
    and the new run's row is not ended."""
    db = db_with_migrations
    await _job(db, "job-A")
    await _job(db, "job-B")
    backend = FakeBackend()
    engine, _clock, _counted = _engine(db, backend)
    engine.sleep = _tick
    a, b = _request("job-A"), _request("job-B", head=OTHER_HEAD)
    backend.script(*([Running()] * 50000), Exited(0))
    a_task = asyncio.create_task(engine.run(a, round=0, attempt=1))
    while (await engine.repo.get(a.run_id) or {}).get("status") not in ("dispatched", "running"):
        await asyncio.sleep(0.001)
    real_get = engine.repo.get

    async def get(run_id: str) -> Any:
        if run_id == b.run_id:
            raise StoredValueTooDeep("report")
        return await real_get(run_id)

    engine.repo.get = get  # type: ignore[method-assign]
    try:
        with pytest.raises(StoredValueTooDeep):
            await engine.run(b, round=0, attempt=1)
    finally:
        engine.repo.get = real_get  # type: ignore[method-assign]
    a_row, b_row = await engine.repo.get(a.run_id), await engine.repo.get(b.run_id)
    a_task.cancel()
    await asyncio.gather(a_task, return_exceptions=True)
    assert a_row is not None and a_row["status"] == "stopping" and a.run_id not in engine._stops, (
        f"A was acted on after a read that could not be trusted: {a_row and a_row['status']}"
    )
    assert b_row is not None and b_row["status"] == "queued", (
        f"B's unreadable row was ended: {b_row and b_row['status']}"
    )


async def test_the_reconcile_leaves_a_run_alone_while_the_start_that_superseded_it_is_in_flight(
    db_with_migrations: DatabasePool,
) -> None:
    """The reconcile, running while job B's start is in flight, leaves job A's run alone: B's start may be refused,
    which gives A back, live. A goes on to its own verdict."""
    db = db_with_migrations
    await _job(db, "job-A")
    await _job(db, "job-B")
    backend = FakeBackend()
    engine, _clock, _counted = _engine(db, backend)
    engine.sleep = _tick
    a, b = _request("job-A"), _request("job-B", head=OTHER_HEAD)
    released = asyncio.Event()
    backend.script(*([Running()] * 5000), Exited(0), run_id=a.run_id)
    real_poll = backend.poll

    async def poll(request: Any, handle: Any) -> Any:
        if request.run_id == a.run_id and released.is_set():
            backend._runs[handle.external_id].ended = backend._runs[handle.external_id].ended or Exited(0)  # noqa: SLF001
        return await real_poll(request, handle)

    backend.poll = poll  # type: ignore[method-assign]
    hold = asyncio.Event()
    b_asked, _b_answered = await _refused_while(engine, backend, b, hold)
    a_task = asyncio.create_task(engine.run(a, round=0, attempt=1))
    while (await engine.repo.get(a.run_id) or {}).get("status") not in ("dispatched", "running"):
        await asyncio.sleep(0.001)
    b_task = asyncio.create_task(engine.run(b, round=0, attempt=1))
    await b_asked.wait()
    taken = await engine.reconcile()
    await asyncio.sleep(0.05)  # a stop the reconcile started would cancel A meanwhile
    assert taken == 0 and backend.cancelled == [], (
        f"the reconcile stopped job A's live run ({backend.cancelled}) while B's start was in flight"
    )
    hold.set()
    await b_task
    released.set()
    a_verdict = await asyncio.wait_for(a_task, 10)
    assert a_verdict.status == "passed", a_verdict


async def test_after_a_restart_an_attempt_s_own_stop_does_not_queue_behind_other_runs_stops(
    db_with_migrations: DatabasePool,
) -> None:
    """The reconcile runs first after a restart and resumes every stopping run's stop, a few at once. An attempt
    replayed then waits for its own run's stop alone, bounded by its own run's deadline: never behind other
    repositories' stops, which may last to their own deadlines, hours away."""
    from embry0.workflows.verification_runs.engine import Ending

    db = db_with_migrations
    await _job(db, "job-O")
    await _job(db, "job-X")
    backend = FakeBackend(hide_ids=True)
    engine, clock, _counted = _engine(db, backend, reconcile_concurrency=1)
    other = _request("job-O", repo="acme/other", queue_timeout_minutes=5)
    await _left_stopping(engine, backend, other, Ending("error", "queue_timeout", "x"), deadline=timedelta(hours=6))
    clock.at = START + timedelta(minutes=5)  # the restart
    engine.sleep = _tick  # the other's stop holds the one slot: its run is never listed, its deadline never comes
    assert await engine.reconcile() == 1
    for _ in range(500):
        if engine._reconcile_slots is not None and engine._reconcile_slots.locked():
            break
        await asyncio.sleep(0.002)
    mine = _request("job-X", queue_timeout_minutes=5)
    await _left_stopping(
        engine, backend, mine, Ending("error", "queue_timeout", "x"), queued=timedelta(seconds=1), findable=True
    )
    assert await engine.reconcile() == 1  # the reconcile's next pass takes job X's stop up too
    await asyncio.sleep(0.05)
    row = await engine.repo.get(mine.run_id)
    assert row is not None and row["status"] == "stopping", "job X's stop, which alone ends at once, took no slot"
    try:
        verdict = await asyncio.wait_for(engine.run(mine, round=0, attempt=1), 5)
    except TimeoutError:
        verdict = None
    finally:
        held = other.run_id in engine._stops
        for task in list(engine._tasks):
            task.cancel()
    assert verdict is not None, "the replay of job X's attempt still waited after 5 s, behind the other run's stop"
    assert (verdict.status, verdict.reason) == ("error", "queue_timeout"), verdict
    assert held, "the other run's stop still held the reconcile's slot"
    row = await engine.repo.get(mine.run_id)
    assert row is not None and row["status"] == "error", row and row["status"]


async def test_a_stop_an_attempt_waits_on_takes_no_reconcile_slot(db_with_migrations: DatabasePool) -> None:
    """While an attempt waits on its own run's stop, a stop of that run the reconcile starts runs at once, outside
    its slots: the attempt never waits behind other runs' stops, whichever started its run's stop."""
    from embry0.workflows.verification_runs.engine import Ending

    db = db_with_migrations
    await _job(db, "job-O")
    await _job(db, "job-X")
    backend = FakeBackend(hide_ids=True)
    engine, clock, _counted = _engine(db, backend, reconcile_concurrency=1)
    other = _request("job-O", repo="acme/other", queue_timeout_minutes=5)
    await _left_stopping(engine, backend, other, Ending("error", "queue_timeout", "x"), deadline=timedelta(hours=6))
    mine = _request("job-X", queue_timeout_minutes=5)
    await _left_stopping(
        engine, backend, mine, Ending("error", "queue_timeout", "x"), queued=timedelta(seconds=1), findable=True
    )
    clock.at = START + timedelta(minutes=5)
    engine.sleep = _tick
    engine._waited_on.add(mine.run_id)  # job X's attempt waits on its run's stop
    try:
        assert await engine.reconcile() == 2
        for _ in range(500):
            if (await engine.repo.get(mine.run_id) or {}).get("status") != "stopping":
                break
            await asyncio.sleep(0.002)
        row = await engine.repo.get(mine.run_id)
        queued = mine.run_id in engine._queued
    finally:
        for task in list(engine._tasks):
            task.cancel()
    assert row is not None and row["status"] == "error" and not queued, (
        f"the stop of a run its attempt waits on queued for a reconcile slot: {row and row['status']}, queued={queued}"
    )


async def test_a_replay_of_a_run_stopping_for_a_start_in_flight_waits_on_it_as_its_waiter_would(
    db_with_migrations: DatabasePool,
) -> None:
    """An attempt replayed while its run is stopping for a newer run whose start this process is still asking for
    waits on the run as its waiter would: no stop of it starts, the start's refusal gives it back, and it goes on
    to the run's own verdict. A run that was running before is not counted as started again."""
    from embry0.workflows.verification_runs.engine import Ending

    db = db_with_migrations
    await _job(db, "job-A")
    await _job(db, "job-B")
    backend = FakeBackend()
    engine, _clock, counted = _engine(db, backend)
    engine.sleep = _tick
    a, b = _request("job-A"), _request("job-B", head=OTHER_HEAD)
    backend.script(*([Running()] * 5000), Exited(0), run_id=a.run_id)
    await engine._insert(a, round=0, attempt=1, queued_at=START, deadline=START + timedelta(hours=2))
    await engine.repo.note(
        a.run_id, {"request": {"repo": a.repo, "forge": "github", "settings": a.settings.model_dump(mode="json")}}
    )
    handle = await backend.start(a)
    await engine.repo.dispatched(a.run_id, external_id=handle.external_id, external_url=handle.external_url)
    await engine.repo.started(a.run_id, started_at=START)
    engine._starting.add(b.run_id)  # job B's start, in flight in this process
    await engine.repo.note(a.run_id, {"superseded_by": b.run_id})
    assert await engine.repo.stopping(a.run_id, {**Ending("superseded").as_dict(), "by": b.run_id})
    await engine._insert(b, round=0, attempt=1, queued_at=START, deadline=START + timedelta(hours=2))
    replay = asyncio.create_task(engine.run(a, round=0, attempt=1))
    await asyncio.sleep(0.1)
    assert not replay.done() and backend.cancelled == [] and a.run_id not in engine._stops, (
        f"the replay did not wait for the start in flight: done={replay.done()}, cancelled={backend.cancelled}"
    )
    await engine.repo.end_unstarted(b.run_id, reason="backend_down", finished_at=START, report={}, restore=[a.run_id])
    engine._starting.discard(b.run_id)  # the start was refused, and gave the run back
    backend._runs[handle.external_id].script = [Running(), Exited(0)]  # noqa: SLF001 - still running, then passes
    verdict = await asyncio.wait_for(replay, 10)
    assert verdict.status == "passed", verdict
    assert counted.started == [], f"a run that was running is counted as started again: {counted.started}"


async def test_after_a_restart_an_attempt_does_not_wait_on_a_backend_that_is_down(
    db_with_migrations: DatabasePool,
) -> None:
    """A run asked to stop because its backend answered nothing answers no stop either: the replayed attempt returns
    its end at once, and the stop goes on in the background to the run's deadline. The stop shares the test's clock
    and moves it on with each sleep, so it waits until the replay's time is read."""
    from embry0.workflows.verification_runs.engine import Ending

    await _job(db_with_migrations)
    backend = FakeBackend(hide_ids=True)
    engine, clock, _counted = _engine(db_with_migrations, backend)
    first = _request(queue_timeout_minutes=5)
    ending = Ending("error", "backend_down", "the backend did not answer a single poll")
    await _left_stopping(engine, backend, first, ending)
    read = asyncio.Event()

    async def raises(*_args: Any, **_kwargs: Any) -> Any:
        raise ConnectionError("the backend is unreachable")

    async def cancel(*_args: Any, **_kwargs: Any) -> Any:
        await read.wait()  # the background stop goes on once the replay's time is read
        raise ConnectionError("the backend is unreachable")

    backend.poll = raises  # type: ignore[method-assign]
    backend.find = raises  # type: ignore[method-assign]
    backend.cancel = cancel  # type: ignore[method-assign]
    clock.at = START + timedelta(minutes=5)  # the restart
    try:
        again = await asyncio.wait_for(engine.run(first, round=0, attempt=1), 10)
    except TimeoutError:
        pytest.fail("the replay waited on the stop of a backend that is down")
    returned_at = clock.at - START
    read.set()
    assert (again.status, again.reason) == ("error", "backend_down"), again
    assert returned_at == timedelta(minutes=5), f"the replay waited until {returned_at} on a backend that is down"
    await engine.settle()
    row = await engine.repo.get(first.run_id)
    assert row is not None and (row["status"], row["reason"]) == ("error", "backend_down"), "the stop records the end"


async def test_a_replay_that_records_no_verdict_also_waits_for_its_own_run_s_stop(
    db_with_migrations: DatabasePool,
) -> None:
    """After a restart the node may replay attempt 1 through no_verdict (the forge's tip could not be read this
    time): that replay waits for attempt 1's own stop too, so attempt 2 never starts beside a live run."""
    from embry0.workflows.verification_runs.engine import Ending

    await _job(db_with_migrations)
    backend = FakeBackend(hide_ids=True)
    backend.script(*([Queued()] * 5000), Exited(0))
    engine, clock, _counted = _engine(db_with_migrations, backend)
    first = _request(queue_timeout_minutes=5)
    await _left_stopping(engine, backend, first, Ending("error", "queue_timeout", "x"))
    clock.at = START + timedelta(minutes=5)
    real_sleep = clock.sleep

    async def sleep(seconds: float) -> None:
        await real_sleep(seconds)
        if clock.at - START >= timedelta(minutes=40):
            backend.undiscoverable.discard(first.run_id)  # GitHub lists the run 40 minutes in

    engine.sleep = sleep
    again = await engine.no_verdict(first, round=0, attempt=1, reason="head_unreadable", detail="the tip read failed")
    returned_at = clock.at - START
    assert returned_at >= timedelta(minutes=40), f"the no_verdict replay returned at {returned_at}, its run live"
    assert (again.status, again.reason) == ("error", "queue_timeout"), again
