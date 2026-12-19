"""Merge approvals wait for the verification run of the ask's head (spec 2026-12-10, section 9.5).

The run is one more entry of the CI picture, named the section's
``status_context``, read from its row: an active run is pending, a passed one
passes, anything else fails, and a commit status under the same context is
not counted twice. A head with no run gets one from the sweep, attributed to
the ask's job. The ask's CI wait extends to an active run's deadline, an
approve is refused while the run has not passed, and the recommendation
names the run.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from embry0.services.merge_approvals import MergeApprovalService, classify_checks
from embry0.storage.database import DatabasePool
from embry0.storage.repositories.healing_cases import HealingCasesRepository
from embry0.storage.repositories.merge_approvals import MergeApprovalsRepository
from embry0.storage.repositories.verification_runs import NewRun, VerificationRunsRepository
from embry0.workflows.verification_runs.backend import Exited, Running, new_run_id
from embry0.workflows.verification_runs.engine import VerificationRunEngine
from embry0.workflows.verification_runs.fake import FakeBackend, fake_backends
from embry0.workflows.verification_runs.merges import MergeRuns, RunCheck, RunRefused
from tests.unit.services.test_merge_approvals import (
    CHAT,
    GREEN_RUNS,
    HEAD,
    NO_STATUSES,
    PR_URL,
    REPO,
    FakeGitHub,
    FakeNotifier,
    FakeVerifications,
    _config,
    _no_sleep,
)

pg = pytest.mark.requires_postgres
SECTION = {"command": "bash scripts/gate.sh", "workflow_repository": "acme/verify", "status_context": "ci/gate"}


class _Snapshot:
    def __init__(self, section: dict[str, Any]) -> None:
        self.section = section

    def get(self, section: Any, *, repo: str | None = None) -> Any:
        return section.validate(self.section)


class _Store:
    def __init__(self, section: dict[str, Any]) -> None:
        self._snapshot = _Snapshot(section)

    async def snapshot(self) -> _Snapshot:
        return self._snapshot


def _status(context: str, state: str) -> dict[str, Any]:
    return {"state": state, "total_count": 1, "statuses": [{"context": context, "state": state}]}


# --- the entry ------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("run_state", "status_state", "expected"),
    [
        ("pending", None, "pending"),
        ("failed", None, "red"),
        ("passed", None, "green"),
        # The verification run's own status, posted by embry0, is not counted again: the row is the source.
        ("failed", "success", "red"),
        ("passed", "failure", "green"),
    ],
)
def test_the_run_is_one_more_entry_and_its_own_status_is_not_counted_twice(
    run_state: str, status_state: str | None, expected: str
) -> None:
    run = RunCheck("ci/gate", run_state, "run vr_x")  # type: ignore[arg-type]
    statuses = _status("ci/gate", status_state) if status_state else NO_STATUSES
    verdict = classify_checks(GREEN_RUNS, statuses, run)
    assert verdict.state == expected, (verdict, run_state, status_state)


def test_without_a_run_the_picture_is_as_before() -> None:
    assert classify_checks(GREEN_RUNS, _status("ci/gate", "failure")).state == "red", "an ordinary status still counts"


# --- the sweep and the decision, on the real tables ------------------------------------------------------------------


async def _job(db: DatabasePool) -> None:
    await db.execute(
        "INSERT INTO jobs (job_id, repo, task, status) VALUES ('job-1', $1, 'fix', 'completed') ON CONFLICT DO NOTHING",
        REPO,
    )


def _engine(db: DatabasePool, backend: FakeBackend) -> VerificationRunEngine:
    from tests.unit.workflows.verification_runs.test_engine import Clock

    clock = Clock(at=datetime.now(UTC))
    return VerificationRunEngine(
        VerificationRunsRepository(db), fake_backends(backend), now=clock.now, sleep=clock.sleep
    )


def _service(db: DatabasePool, github: FakeGitHub, runs: MergeRuns | None) -> MergeApprovalService:
    return MergeApprovalService(
        repo=MergeApprovalsRepository(db),
        github=github,
        notifier=FakeNotifier(),
        config=_config(),
        verifications=FakeVerifications(None),
        cases=HealingCasesRepository(db),
        sleep=_no_sleep,
        verification_runs=runs,
    )


async def _row(db: DatabasePool, status: str, *, deadline: datetime, **extra: Any) -> str:
    repo = VerificationRunsRepository(db)
    run_id = new_run_id()
    now = datetime.now(UTC)
    await repo.insert(
        NewRun(
            id=run_id,
            job_id="job-1",
            repo=REPO,
            branch="embry0/fix-rounding",
            head_sha=HEAD,
            base_branch="main",
            pr_number=42,
            backend="github_workflow",
            command_digest="a" * 64,
            round=0,
            attempt=int(extra.pop("attempt", 1)),
            queued_at=now,
            deadline_at=deadline,
        )
    )
    if status != "queued":
        await repo.finish(run_id, status=status, finished_at=now, **extra)
    return run_id


@pg
async def test_a_head_with_no_run_gets_one_and_the_ask_waits_for_it(db_with_migrations: DatabasePool) -> None:
    db = db_with_migrations
    await _job(db)
    backend = FakeBackend()
    backend.script(Running(), Exited(0))
    runs = MergeRuns(_engine(db, backend), _Store(SECTION))
    github = FakeGitHub()
    svc = _service(db, github, runs)
    await svc.ask(job_id="job-1", pr_url=PR_URL)
    done = await svc.sweep_once()
    assert done["posted"] == 0 and done["waiting"] == 1, f"the ask waits for the run it started: {done}"
    await asyncio.gather(*runs._tasks)
    assert len(backend.started) == 1 and backend.started[0].job_id == "job-1", "a run of the head, for the ask's job"
    assert backend.started[0].head_sha == HEAD and backend.started[0].branch == "embry0/fix-rounding"
    done = await svc.sweep_once()
    assert done["posted"] == 1, done
    (posted,) = await MergeApprovalsRepository(db).list_recent()
    recommendation = posted["ask"]["recommendation"]
    assert any("the verification run (ci/gate)" in reason for reason in recommendation["positives"]), recommendation
    assert posted["ask"]["verification_run"]["state"] == "passed"


@pg
async def test_the_ci_wait_extends_to_an_active_run_s_deadline(db_with_migrations: DatabasePool) -> None:
    db = db_with_migrations
    await _job(db)
    runs = MergeRuns(_engine(db, FakeBackend()), _Store(SECTION))
    svc = _service(db, FakeGitHub(), runs)
    row = await svc.ask(job_id="job-1", pr_url=PR_URL)
    assert row is not None
    await db.execute(
        "UPDATE merge_approvals SET created_at = created_at - interval '50 minutes' WHERE id = $1", row["id"]
    )
    await _row(db, "queued", deadline=datetime.now(UTC) + timedelta(hours=2))
    done = await svc.sweep_once()
    assert done == {**done, "posted": 0, "waiting": 1}, f"past the 45-minute CI wait, the run's deadline is not: {done}"


@pg
async def test_a_run_being_stopped_is_pending_to_its_deadline(db_with_migrations: DatabasePool) -> None:
    """A run asked to stop has no verdict yet, and a refused newer start may give it back: its entry is pending, to
    the run's deadline, never failed while its stop goes on."""
    db = db_with_migrations
    await _job(db)
    runs = MergeRuns(_engine(db, FakeBackend()), _Store(SECTION))
    deadline = datetime.now(UTC) + timedelta(hours=2)
    run_id = await _row(db, "queued", deadline=deadline)
    assert await VerificationRunsRepository(db).stopping(run_id, {"status": "superseded", "reason": None})
    check = await runs.check(repo=REPO, head_sha=HEAD, job_id="job-1")
    assert check is not None and (check.state, check.deadline) == ("pending", deadline), check
    assert check.detail == f"run {run_id} is stopping", check.detail


@pg
@pytest.mark.parametrize(
    ("run_status", "outcome"), [("queued", "refused"), ("failed", "refused"), ("passed", "would_merge")]
)
async def test_an_approve_waits_for_the_run_to_pass(
    db_with_migrations: DatabasePool, run_status: str, outcome: str
) -> None:
    db = db_with_migrations
    await _job(db)
    runs = MergeRuns(_engine(db, FakeBackend()), _Store(SECTION))
    svc = _service(db, FakeGitHub(), runs)
    row = await svc.ask(job_id="job-1", pr_url=PR_URL)
    assert row is not None
    extra = {"exit_code": 1} if run_status == "failed" else {"exit_code": 0} if run_status == "passed" else {}
    await _row(db, run_status, deadline=datetime.now(UTC) + timedelta(hours=1), **extra)
    result = await svc.decide(row["id"], decision="approve", decided_by="Alex", chat_id=CHAT)
    assert result["outcome"] == outcome, result
    if outcome == "refused":
        assert "ci/gate" in str(result["detail"]) and result["status"] == "pending", (
            "a refused approve names the run and leaves the ask pending"
        )


@pg
async def test_a_repository_whose_runs_are_off_has_no_entry(db_with_migrations: DatabasePool) -> None:
    db = db_with_migrations
    await _job(db)
    backend = FakeBackend()
    for section in ({"command": ""}, {"command": "make gate"}):
        runs = MergeRuns(_engine(db, backend), _Store(section))
        assert await runs.check(repo=REPO, head_sha=HEAD, job_id="job-1") is None, section
        assert (
            await runs.start_for_head(
                repo=REPO, head_sha=HEAD, job_id="job-1", branch="b", base_branch="main", pr_number=42
            )
            is None
        )
    assert backend.started == []


@pg
async def test_a_run_with_no_verdict_is_run_again_within_its_retries(db_with_migrations: DatabasePool) -> None:
    db = db_with_migrations
    await _job(db)
    backend = FakeBackend()
    runs = MergeRuns(_engine(db, backend), _Store({**SECTION, "error_retries": 1}))
    await _row(db, "error", deadline=datetime.now(UTC), reason="queue_timeout")
    started = await runs.start_for_head(
        repo=REPO, head_sha=HEAD, job_id="job-1", branch="b", base_branch="main", pr_number=42
    )
    assert started is not None
    await asyncio.gather(*runs._tasks)
    attempts = await db.fetch("SELECT attempt, status FROM verification_runs ORDER BY attempt")
    assert [(r["attempt"], r["status"]) for r in attempts] == [(1, "error"), (2, "passed")], attempts
    assert (
        await runs.start_for_head(
            repo=REPO, head_sha=HEAD, job_id="job-1", branch="b", base_branch="main", pr_number=42
        )
        is None
    ), "a passed head needs no run"


@pg
async def test_the_job_s_own_copy_of_the_section_is_read_first(db_with_migrations: DatabasePool) -> None:
    """D13: the run a job started kept its section; the repository's may have changed since."""
    db = db_with_migrations
    await _job(db)
    run_id = await _row(db, "passed", deadline=datetime.now(UTC), exit_code=0)
    from embry0.settings.sections.verification_runs import VERIFICATION_RUNS

    kept = VERIFICATION_RUNS.validate({**SECTION, "status_context": "ci/kept"}).model_dump(mode="json")
    await VerificationRunsRepository(db).note(run_id, {"request": {"repo": REPO, "forge": "github", "settings": kept}})
    runs = MergeRuns(_engine(db, FakeBackend()), _Store(SECTION))
    check = await runs.check(repo=REPO, head_sha=HEAD, job_id="job-1")
    assert check is not None and check.name == "ci/kept" and check.state == "passed", check


@pg
async def test_a_run_with_no_verdict_past_its_retries_is_not_run_again(db_with_migrations: DatabasePool) -> None:
    db = db_with_migrations
    await _job(db)
    backend = FakeBackend()
    runs = MergeRuns(_engine(db, backend), _Store({**SECTION, "error_retries": 0}))
    await _row(db, "error", deadline=datetime.now(UTC), reason="queue_timeout")
    started = await runs.start_for_head(
        repo=REPO, head_sha=HEAD, job_id="job-1", branch="b", base_branch="main", pr_number=42
    )
    assert started is None and backend.started == [], "error_retries 0: the head keeps its one run"


@pg
async def test_a_run_that_failed_is_not_run_again(db_with_migrations: DatabasePool) -> None:
    """A red run is a verdict, not a run to retry: only a run with no verdict is run again within ``error_retries``."""
    db = db_with_migrations
    await _job(db)
    backend = FakeBackend()
    runs = MergeRuns(_engine(db, backend), _Store({**SECTION, "error_retries": 2}))
    await _row(db, "failed", deadline=datetime.now(UTC), exit_code=1)
    started = await runs.start_for_head(
        repo=REPO, head_sha=HEAD, job_id="job-1", branch="b", base_branch="main", pr_number=42
    )
    assert started is None and backend.started == [], "a failed run of the head is its verdict"


async def _yield(_seconds: float) -> None:
    await asyncio.sleep(0.002)


def _live_engine(db: DatabasePool, backend: FakeBackend) -> VerificationRunEngine:
    """An engine on the wall clock whose waits yield, as the app's does: its runs take a while."""
    return VerificationRunEngine(
        VerificationRunsRepository(db), fake_backends(backend), now=lambda: datetime.now(UTC), sleep=_yield
    )


async def _run_status(db: DatabasePool) -> str:
    rows = await db.fetch("SELECT status FROM verification_runs")
    return str(rows[0]["status"]) if rows else ""


async def _until_dispatched(db: DatabasePool) -> None:
    for _ in range(2000):
        if await _run_status(db) in ("dispatched", "running"):
            return
        await asyncio.sleep(0.005)
    raise AssertionError("the sweep's run was never dispatched")


@pg
async def test_the_reconcile_leaves_the_sweep_s_run_to_its_open_ask(db_with_migrations: DatabasePool) -> None:
    """An ask is for a completed job, and the sweep's run of its head is that job's: the engine's reconcile, which
    stops the active runs of ended jobs, leaves it to the open ask, so it runs to its verdict and the approve goes
    through once it passed."""
    db = db_with_migrations
    await _job(db)
    backend = FakeBackend()
    backend.script(*([Running()] * 30), Exited(0))
    engine = _live_engine(db, backend)
    runs = MergeRuns(engine, _Store(SECTION))
    svc = _service(db, FakeGitHub(), runs)
    ask = await svc.ask(job_id="job-1", pr_url=PR_URL)
    assert ask is not None
    await svc.sweep_once()
    await _until_dispatched(db)
    taken = await engine.reconcile()  # what the app does at startup and every 10 minutes
    await asyncio.wait_for(asyncio.gather(*runs._tasks), 20)
    result = await svc.decide(ask["id"], decision="approve", decided_by="Alex", chat_id=CHAT)
    assert (taken, await _run_status(db)) == (0, "passed"), "the reconcile stopped the open ask's run"
    assert result["outcome"] == "would_merge", result


@pg
async def test_the_reconcile_stops_the_run_of_an_ask_that_is_gone(db_with_migrations: DatabasePool) -> None:
    """Once the ask is gone (merged, stale, expired), nobody waits on its run: the reconcile stops it."""
    db = db_with_migrations
    await _job(db)
    engine = _engine(db, FakeBackend())
    svc = _service(db, FakeGitHub(), MergeRuns(engine, _Store(SECTION)))
    ask = await svc.ask(job_id="job-1", pr_url=PR_URL)
    assert ask is not None
    await _row(db, "queued", deadline=datetime.now(UTC) + timedelta(hours=2))
    left = await engine.reconcile()
    await MergeApprovalsRepository(db).retire(ask["id"], status="expired", detail="no answer in time")
    taken = await engine.reconcile()
    assert (left, taken, await _run_status(db)) == (0, 1, "cancelled")


@pg
async def test_after_a_restart_the_sweep_waits_on_the_ask_s_run_again(db_with_migrations: DatabasePool) -> None:
    """A restart leaves the sweep's run active with nobody waiting on it, and the reconcile leaves it to the open
    ask: the next sweep waits on it again, so it records its verdict. A decide reads it, and never waits on it."""
    db = db_with_migrations
    await _job(db)
    backend = FakeBackend()
    backend.script(*([Running()] * 30), Exited(0))
    before = MergeRuns(_live_engine(db, backend), _Store(SECTION))
    github = FakeGitHub()
    ask = await _service(db, github, before).ask(job_id="job-1", pr_url=PR_URL)
    assert ask is not None
    await _service(db, github, before).sweep_once()
    await _until_dispatched(db)
    await before.aclose()  # the shutdown: its waiter is gone, the run is not
    engine = _live_engine(db, backend)
    after = MergeRuns(engine, _Store(SECTION))
    svc = _service(db, github, after)
    taken = await engine.reconcile()
    decided = await svc.decide(ask["id"], decision="approve", decided_by="Alex", chat_id=CHAT)
    waiting_after_decide = len(after._tasks)
    await svc.sweep_once()
    attached = len(after._tasks)
    await asyncio.wait_for(asyncio.gather(*after._tasks), 20)
    assert (taken, decided["outcome"], waiting_after_decide) == (0, "refused", 0), (
        taken,
        decided,
        waiting_after_decide,
    )
    assert (attached, await _run_status(db)) == (1, "passed"), "nobody waited on the run after the restart"


async def _aged(db: DatabasePool, approval_id: str, minutes: int = 50) -> None:
    await db.execute(
        "UPDATE merge_approvals SET created_at = created_at - make_interval(mins => $2) WHERE id = $1",
        approval_id,
        minutes,
    )


class _ReadButStartRaises:
    """The runs as merge approvals see them, with the head's entry ``entry``; asking to start a run raises, as a
    database that blinks between the two reads would."""

    def __init__(self, entry: RunCheck) -> None:
        self.entry = entry
        self.starts = 0

    async def check(self, **_kw: Any) -> RunCheck:
        return self.entry

    async def start_for_head(self, **_kw: Any) -> Any:
        self.starts += 1
        raise RuntimeError("the database blinked")


async def _active_run(
    engine: VerificationRunEngine, backend: FakeBackend, job_id: str, *, deadline: datetime | None = None
) -> str:
    """A run of the ask's head for ``job_id``, dispatched, with nobody in this process waiting on it (a restart)."""
    from embry0.settings.sections.verification_runs import VERIFICATION_RUNS
    from embry0.workflows.verification_runs.engine import _kept_request, new_request

    request = new_request(
        job_id=job_id,
        repo=REPO,
        forge="github",
        branch="embry0/fix-rounding",
        base_branch="main",
        head_sha=HEAD,
        pr_number=42,
        settings=VERIFICATION_RUNS.validate(SECTION),
    )
    now = datetime.now(UTC)
    await engine._insert(request, round=0, attempt=1, queued_at=now, deadline=deadline or now + timedelta(hours=2))
    await engine.repo.note(request.run_id, {"request": _kept_request(request)})
    handle = await backend.start(request)
    await engine.repo.dispatched(request.run_id, external_id=handle.external_id, external_url=handle.external_url)
    return request.run_id


@pg
@pytest.mark.parametrize("posted", [False, True])
async def test_the_sweep_waits_on_the_ask_s_run_once(db_with_migrations: DatabasePool, posted: bool) -> None:
    """A run of the ask's head for the ask's job with nobody waiting on it: the sweep waits on it, a posted ask's
    sweep too, and only once however many passes see it."""
    db = db_with_migrations
    await _job(db)
    backend = FakeBackend()
    backend.script(*([Running()] * 30), Exited(0))
    engine = _live_engine(db, backend)
    runs = MergeRuns(engine, _Store(SECTION))
    svc = _service(db, FakeGitHub(), runs)
    ask = await svc.ask(job_id="job-1", pr_url=PR_URL)
    assert ask is not None
    if posted:
        # Posted, and last looked at more than the sweep's ten minutes ago.
        await db.execute(
            "UPDATE merge_approvals SET posted_at = NOW(), updated_at = NOW() - interval '11 minutes' WHERE id = $1",
            ask["id"],
        )
    await _active_run(engine, backend, "job-1")
    await svc.sweep_once()
    await svc.sweep_once()
    waiting = len(runs._tasks)
    await asyncio.wait_for(asyncio.gather(*runs._tasks), 20)
    assert (waiting, await _run_status(db)) == (1, "passed"), f"{waiting} waiters; the run is {await _run_status(db)}"


@pg
async def test_the_sweep_never_waits_on_another_job_s_run(db_with_migrations: DatabasePool) -> None:
    """A run of the ask's head that another job started is that job's to wait on: the sweep leaves it alone."""
    db = db_with_migrations
    await _job(db)
    await db.execute(
        "INSERT INTO jobs (job_id, repo, task, status) VALUES ('job-2', $1, 'fix', 'running') ON CONFLICT DO NOTHING",
        REPO,
    )
    backend = FakeBackend()
    engine = _live_engine(db, backend)
    runs = MergeRuns(engine, _Store(SECTION))
    svc = _service(db, FakeGitHub(), runs)
    assert await svc.ask(job_id="job-1", pr_url=PR_URL) is not None
    await _active_run(engine, backend, "job-2")
    await svc.sweep_once()
    assert runs._tasks == set(), "the sweep waits on another job's run"


@pg
async def test_an_active_run_is_waited_for_and_never_asked_to_start_again(db_with_migrations: DatabasePool) -> None:
    """An active run of the head is waited for to its deadline; the sweep never asks to start one over it, so a
    start that would fail cannot turn its entry into one with no deadline, posted early."""
    db = db_with_migrations
    await _job(db)
    runs = _ReadButStartRaises(
        RunCheck("ci/gate", "pending", "run vr_x is running", "vr_x", datetime.now(UTC) + timedelta(hours=2))
    )
    svc = _service(db, FakeGitHub(), runs)  # type: ignore[arg-type]
    row = await svc.ask(job_id="job-1", pr_url=PR_URL)
    assert row is not None
    await _aged(db, row["id"])
    done = await svc.sweep_once()
    assert (runs.starts, done["waiting"], done["posted"]) == (0, 1, 0), (runs.starts, done)


@pg
async def test_a_retry_that_cannot_start_leaves_the_entry_as_read(db_with_migrations: DatabasePool) -> None:
    """The head's run failed and starting its retry raised: the entry stays the failed run's, so the ask is posted
    red at once, not held as a run that could not be read."""
    db = db_with_migrations
    await _job(db)
    runs = _ReadButStartRaises(RunCheck("ci/gate", "failed", "run vr_x gave no verdict (queue_timeout)", "vr_x"))
    svc = _service(db, FakeGitHub(), runs)  # type: ignore[arg-type]
    row = await svc.ask(job_id="job-1", pr_url=PR_URL)
    assert row is not None
    done = await svc.sweep_once()
    (posted,) = await MergeApprovalsRepository(db).list_recent()
    assert (runs.starts, done["posted"]) == (1, 1), (runs.starts, done)
    assert posted["ask"]["verification_run"]["state"] == "failed", posted["ask"]["verification_run"]


@pg
async def test_the_ask_waits_for_the_retry_it_started(db_with_migrations: DatabasePool) -> None:
    """Spec 9.5: the ask waits for an active run's verdict, to its deadline; a retry the sweep starts is one, from
    the pass that starts it, so the ask is not posted while it runs."""
    db = db_with_migrations
    await _job(db)
    backend = FakeBackend()
    backend.script(*([Running()] * 100000), Exited(0))
    runs = MergeRuns(_live_engine(db, backend), _Store({**SECTION, "error_retries": 1}))
    svc = _service(db, FakeGitHub(), runs)
    ask = await svc.ask(job_id="job-1", pr_url=PR_URL)
    assert ask is not None
    await _aged(db, ask["id"])
    await _row(db, "error", deadline=datetime.now(UTC), reason="queue_timeout")
    try:
        done = await svc.sweep_once()
        assert (done["posted"], done["waiting"]) == (0, 1), f"posted while the retry it started runs: {done}"
    finally:
        await runs.aclose()


async def _run_again(svc: MergeApprovalService, approval_id: str, **kw: Any) -> Any:
    """``svc.run_verification_again``, failing on its own message where the merge approvals have no way out."""
    run_again = getattr(svc, "run_verification_again", None)
    assert run_again is not None, "the merge approvals give a person no way to run an ask's head again"
    return await run_again(approval_id, **kw)


@pg
async def test_a_person_runs_the_head_again_once_its_retries_are_spent(db_with_migrations: DatabasePool) -> None:
    """Spec 9.5's way out: the head's run gave no verdict and its retries are spent, so its entry is red and every
    approve is refused. A person runs it again; the run goes back through the gate, and once it passed the approve
    goes through."""
    db = db_with_migrations
    await _job(db)
    backend = FakeBackend()
    backend.script(Running(), Exited(0))
    runs = MergeRuns(_engine(db, backend), _Store({**SECTION, "error_retries": 0}))
    svc = _service(db, FakeGitHub(), runs)
    ask = await svc.ask(job_id="job-1", pr_url=PR_URL)
    assert ask is not None
    await _row(db, "error", deadline=datetime.now(UTC), reason="queue_timeout")
    refused = await svc.decide(ask["id"], decision="approve", decided_by="Alex", chat_id=CHAT)
    again = await _run_again(svc, ask["id"])
    await asyncio.gather(*runs._tasks)
    approved = await svc.decide(ask["id"], decision="approve", decided_by="Alex", chat_id=CHAT)
    attempts = [(r["attempt"], r["status"]) for r in await db.fetch("SELECT attempt, status FROM verification_runs")]
    assert refused["outcome"] == "refused" and again["run_id"].startswith("vr_"), (refused, again)
    assert sorted(attempts) == [(1, "error"), (2, "passed")], attempts
    assert approved["outcome"] == "would_merge", approved


@pg
async def test_a_person_s_run_again_reads_the_repository_s_section_as_it_reads_now(
    db_with_migrations: DatabasePool,
) -> None:
    """The job kept a copy of the section that is refused (D13: a verify repository that is the repository itself),
    so its run gave no verdict and every later read keeps that copy. Once the operator fixes the repository's
    section, a person's run again reads it as it reads now, and the head can pass."""
    from embry0.settings.sections.verification_runs import VERIFICATION_RUNS

    db = db_with_migrations
    await _job(db)
    run_id = await _row(db, "error", deadline=datetime.now(UTC), reason="verify_repository_refused")
    refused = VERIFICATION_RUNS.validate({**SECTION, "workflow_repository": REPO}).model_dump(mode="json")
    await VerificationRunsRepository(db).note(
        run_id, {"request": {"repo": REPO, "forge": "github", "settings": refused}}
    )
    backend = FakeBackend()
    backend.script(Running(), Exited(0))
    runs = MergeRuns(_engine(db, backend), _Store(SECTION))
    svc = _service(db, FakeGitHub(), runs)
    ask = await svc.ask(job_id="job-1", pr_url=PR_URL)
    assert ask is not None
    await _run_again(svc, ask["id"])
    await asyncio.gather(*runs._tasks)
    assert backend.started[0].settings.workflow_repository == SECTION["workflow_repository"], backend.started[0]
    approved = await svc.decide(ask["id"], decision="approve", decided_by="Alex", chat_id=CHAT)
    assert approved["outcome"] == "would_merge", approved


class _UnreadableGitHub(FakeGitHub):
    """GitHub answers the pull request with an error: ``get_pull`` reads None on any answer but a 200."""

    async def get_pull(self, repo: str, number: int) -> dict[str, Any] | None:
        self.get_pull_calls += 1
        return None


class _CredentialUnreadableGitHub(FakeGitHub):
    """The forge credential cannot be read (the resolver raises, not the HTTP client): no answer at all."""

    async def get_pull(self, repo: str, number: int) -> dict[str, Any] | None:
        self.get_pull_calls += 1
        raise RuntimeError("the repository's forge credential cannot be decrypted")


class _UnreachableGitHub(FakeGitHub):
    """GitHub cannot be reached: the forge client raises its last transport error after its retries."""

    async def get_pull(self, repo: str, number: int) -> dict[str, Any] | None:
        import httpx

        self.get_pull_calls += 1
        raise httpx.ConnectError("connection refused")


#: A section for each way a repository's runs are off, or cannot run.
_SECTIONS = {
    "off": {"command": ""},
    "no_command": {**SECTION, "command": ""},
    "not_configured": {**SECTION, "workflow_repository": ""},
}


@pg
@pytest.mark.parametrize(
    "why",
    [
        "active",
        "stopping",
        "decided",
        "unknown",
        "hidden",
        "no_job",
        "unreadable",
        "unreachable",
        "credential",
        "closed",
        "merged",
        "head_moved",
        "off",
        "no_command",
        "not_configured",
    ],
)
async def test_a_run_again_is_refused_when_it_cannot_help(db_with_migrations: DatabasePool, why: str) -> None:
    """A run again is refused while the head's run is active or being stopped (wait for it), for an ask that is
    decided, unknown or of a repository the caller may not see (404), for one with no job, while GitHub cannot say
    the pull request's head, its answer an error or none at all, its credential unreadable included (503), for a pull
    request that is not open or whose head moved, and with the runs off: no command, or no verify repository."""
    from embry0.services.merge_approvals import DecisionRefused

    db = db_with_migrations
    await _job(db)
    backend = FakeBackend()
    github = FakeGitHub()
    runs = MergeRuns(_engine(db, backend), _Store(_SECTIONS.get(why, SECTION)))
    svc = _service(db, github, runs)
    ask = await svc.ask(job_id="job-1", pr_url=PR_URL)
    assert ask is not None
    approval_id, hidden = ask["id"], None
    if why == "active":
        await _row(db, "queued", deadline=datetime.now(UTC) + timedelta(hours=2))
    elif why == "stopping":
        run_id = await _row(db, "queued", deadline=datetime.now(UTC) + timedelta(hours=2))
        assert await VerificationRunsRepository(db).stopping(run_id, {"status": "superseded", "reason": None})
    elif why == "no_job":
        await db.execute("UPDATE merge_approvals SET job_id = NULL WHERE id = $1", ask["id"])
    elif why == "unreadable":
        svc._github = _UnreadableGitHub()
    elif why == "unreachable":
        svc._github = _UnreachableGitHub()
    elif why == "credential":
        svc._github = _CredentialUnreadableGitHub()
    elif why == "closed":
        github.pr = {**github.pr, "state": "closed"}
    elif why == "merged":
        github.pr = {**github.pr, "state": "closed", "merged": True}
    elif why == "decided":
        await MergeApprovalsRepository(db).retire(ask["id"], status="expired", detail="no answer in time")
    elif why == "unknown":
        approval_id = "mrg-nope"
    elif why == "head_moved":
        github.pr = {**github.pr, "head": {**github.pr["head"], "sha": "f" * 40}}
    elif why == "hidden":

        async def hidden(_row: Any) -> bool:
            return True

    try:
        await _run_again(svc, approval_id, hidden=hidden)
    except DecisionRefused as refused:
        code, detail = refused.status_code, refused.detail
    except Exception as raised:  # noqa: BLE001 - what the route would answer with a bare 500
        pytest.fail(f"a run again ({why}) raised {type(raised).__name__}, not a refusal: {raised}")
    else:
        pytest.fail(f"a run again started ({why}): nothing refused it")
    want = {"unknown": 404, "hidden": 404, "unreadable": 503, "unreachable": 503, "credential": 503}.get(why, 409)
    assert code == want, (why, code, detail)
    assert backend.started == [] and runs._tasks == set(), why


# --- the gate fails closed (review of 2b): every way an approve could go through without a passed run ------------------


@pg
@pytest.mark.parametrize(
    ("run_status", "extra"),
    [("cancelled", {}), ("superseded", {}), ("timed_out", {}), ("error", {"reason": "queue_timeout"})],
)
async def test_an_approve_is_refused_for_every_run_that_did_not_pass(
    db_with_migrations: DatabasePool, run_status: str, extra: dict[str, Any]
) -> None:
    """Only a passed run lets an approve through: a cancelled, superseded or timed-out run, or one with no verdict,
    reads as failed."""
    db = db_with_migrations
    await _job(db)
    runs = MergeRuns(_engine(db, FakeBackend()), _Store({**SECTION, "error_retries": 0}))
    svc = _service(db, FakeGitHub(), runs)
    row = await svc.ask(job_id="job-1", pr_url=PR_URL)
    assert row is not None
    await _row(db, run_status, deadline=datetime.now(UTC) + timedelta(hours=1), **extra)
    result = await svc.decide(row["id"], decision="approve", decided_by="Alex", chat_id=CHAT)
    assert result["outcome"] == "refused", f"a {run_status} run let the approve through: {result}"


class _Unreadable:
    """The runs, when their table cannot be read."""

    async def check(self, **_kw: Any) -> Any:
        raise RuntimeError("the runs' table cannot be read")

    async def start_for_head(self, **_kw: Any) -> Any:
        raise RuntimeError("the runs' table cannot be read")


@pg
async def test_a_run_that_cannot_be_read_never_lets_an_approve_through(db_with_migrations: DatabasePool) -> None:
    """A run that cannot be read is a pending entry in the picture, never one dropped from it: the approve is refused
    rather than decided on the other checks alone."""
    db = db_with_migrations
    await _job(db)
    svc = _service(db, FakeGitHub(), _Unreadable())  # type: ignore[arg-type]
    row = await svc.ask(job_id="job-1", pr_url=PR_URL)
    assert row is not None
    result = await svc.decide(row["id"], decision="approve", decided_by="Alex", chat_id=CHAT)
    assert result["outcome"] == "refused", f"an unreadable run let the approve through: {result}"


@pg
async def test_a_refused_configuration_keeps_the_gate(db_with_migrations: DatabasePool) -> None:
    """Only not_configured is "off" (section 17): a refused verify repository is a run that gives no verdict, so
    the entry stays and the approve is refused."""
    db = db_with_migrations
    await _job(db)
    runs = MergeRuns(_engine(db, FakeBackend()), _Store({**SECTION, "workflow_repository": REPO}))
    svc = _service(db, FakeGitHub(), runs)
    row = await svc.ask(job_id="job-1", pr_url=PR_URL)
    assert row is not None
    result = await svc.decide(row["id"], decision="approve", decided_by="Alex", chat_id=CHAT)
    assert result["outcome"] == "refused", f"a refused verify repository turned the gate off: {result}"


@pg
async def test_the_sweep_runs_a_head_s_error_again(db_with_migrations: DatabasePool) -> None:
    """The sweep, not only start_for_head called by itself, runs a head's run with no verdict again within its
    retries."""
    db = db_with_migrations
    await _job(db)
    backend = FakeBackend()
    runs = MergeRuns(_engine(db, backend), _Store({**SECTION, "error_retries": 1}))
    svc = _service(db, FakeGitHub(), runs)
    assert await svc.ask(job_id="job-1", pr_url=PR_URL) is not None
    await _row(db, "error", deadline=datetime.now(UTC), reason="queue_timeout")
    await svc.sweep_once()
    await asyncio.gather(*runs._tasks)
    assert len(backend.started) == 1, "the sweep did not run the head's no-verdict run again"


@pg
async def test_a_decide_never_starts_a_run(db_with_migrations: DatabasePool) -> None:
    """An approve reads the head's run and never starts one (9.5: the sweep does): a head with no run stays pending
    and the approve is refused, with nothing started."""
    db = db_with_migrations
    await _job(db)
    backend = FakeBackend()
    runs = MergeRuns(_engine(db, backend), _Store(SECTION))
    svc = _service(db, FakeGitHub(), runs)
    row = await svc.ask(job_id="job-1", pr_url=PR_URL)
    assert row is not None
    result = await svc.decide(row["id"], decision="approve", decided_by="Alex", chat_id=CHAT)
    assert result["outcome"] == "refused" and backend.started == [] and runs._tasks == set(), result


@pg
async def test_a_head_with_no_branch_gets_no_run(db_with_migrations: DatabasePool) -> None:
    """A run is started for a branch: an ask that names none (an old row) starts nothing."""
    db = db_with_migrations
    await _job(db)
    backend = FakeBackend()
    runs = MergeRuns(_engine(db, backend), _Store(SECTION))
    started = await runs.start_for_head(
        repo=REPO, head_sha=HEAD, job_id="job-1", branch="", base_branch="main", pr_number=42
    )
    assert started is None and backend.started == [] and runs._tasks == set(), started


# --- review round 2: run again at once, GitHub unreadable, the gate's record ------------------------------------------


async def _runs(db: DatabasePool) -> list[dict[str, Any]]:
    return [dict(r) for r in await db.fetch("SELECT id, head_sha, attempt, status FROM verification_runs ORDER BY id")]


@pg
async def test_two_run_agains_at_once_start_one_run(db_with_migrations: DatabasePool) -> None:
    """Two people press it at once (or one presses twice) and both read the head before either one's run is
    written: one run starts, the other is refused while it goes, and the head passes on it. Two would supersede each
    other, and the newer-id one, superseded, would hold the gate red over the one that passed."""
    from embry0.services.merge_approvals import DecisionRefused

    db = db_with_migrations
    await _job(db)
    backend = FakeBackend()
    backend.script(*([Running()] * 3), Exited(0))
    engine = _engine(db, backend)
    runs = MergeRuns(engine, _Store(SECTION))
    svc = _service(db, FakeGitHub(), runs)
    ask = await svc.ask(job_id="job-1", pr_url=PR_URL)
    assert ask is not None
    await _row(db, "failed", deadline=datetime.now(UTC), exit_code=1)
    read = engine.repo.latest_for_head
    both_read = asyncio.Barrier(2)

    async def latest_for_head(*a: Any, **kw: Any) -> Any:
        row = await read(*a, **kw)
        if not backend.started:  # hold each read until the other has read too, or half a second has passed
            try:
                await asyncio.wait_for(both_read.wait(), 0.5)
            except TimeoutError:
                pass
        return row

    engine.repo.latest_for_head = latest_for_head  # type: ignore[method-assign]
    answers = await asyncio.gather(_run_again(svc, ask["id"]), _run_again(svc, ask["id"]), return_exceptions=True)
    engine.repo.latest_for_head = read  # type: ignore[method-assign]
    await asyncio.wait_for(asyncio.gather(*runs._tasks), 20)
    await engine.settle()
    refused = [a.status_code for a in answers if isinstance(a, DecisionRefused)]
    decided = await svc.decide(ask["id"], decision="approve", decided_by="Alex", chat_id=CHAT)
    assert (len(backend.started), refused) == (1, [409]), (answers, await _runs(db))
    assert decided["outcome"] == "would_merge", (decided, await _runs(db))


@pg
async def test_the_sweep_waits_for_a_run_again_whose_row_is_not_written(db_with_migrations: DatabasePool) -> None:
    """A person's run again and the sweep's retry of an error at once: the run again's run is not written yet when
    the sweep reads the head, whose newest row is still the error. The sweep waits for the run again's run, to its
    deadline, and starts no second one."""
    db = db_with_migrations
    await _job(db)
    backend = FakeBackend()
    backend.script(Running(), Exited(0))
    engine = _engine(db, backend)
    runs = MergeRuns(engine, _Store({**SECTION, "error_retries": 1}))
    await _row(db, "error", deadline=datetime.now(UTC), reason="queue_timeout")
    insert, written = engine._insert, asyncio.Event()

    async def held(*a: Any, **kw: Any) -> Any:
        await written.wait()
        return await insert(*a, **kw)

    engine._insert = held  # type: ignore[method-assign]
    head = {"repo": REPO, "head_sha": HEAD, "job_id": "job-1", "branch": "embry0/fix-rounding", "base_branch": "main"}
    again = await runs.run_head_again(**head, pr_number=42)
    retry = await runs.start_for_head(**head, pr_number=42)
    written.set()
    await asyncio.wait_for(asyncio.gather(*runs._tasks), 20)
    entry = getattr(again, "entry", again)
    assert len(backend.started) == 1, f"the sweep started a second run of the head: {await _runs(db)}"
    assert retry is not None and (retry.run_id, retry.deadline) == (entry.run_id, entry.deadline), (
        f"the sweep answered {retry}, not the run again's run {entry.run_id}"
    )


@pg
async def test_a_stale_head_s_run_again_never_stops_the_live_head_s_run(db_with_migrations: DatabasePool) -> None:
    """The pull request moved to a new head whose run is active on the branch, and GitHub cannot be read: a run again
    of the old ask is refused, so it never starts on the old head, whose start would supersede the live head's run
    (the engine supersedes per branch)."""
    from embry0.services.merge_approvals import DecisionRefused

    db = db_with_migrations
    await _job(db)
    backend = FakeBackend()
    engine = _engine(db, backend)
    runs = MergeRuns(engine, _Store(SECTION))
    svc = _service(db, FakeGitHub(), runs)
    ask = await svc.ask(job_id="job-1", pr_url=PR_URL)
    assert ask is not None
    await _row(db, "failed", deadline=datetime.now(UTC), exit_code=1)
    live = await _active_run(engine, backend, "job-1")
    await db.execute("UPDATE verification_runs SET head_sha = $2 WHERE id = $1", live, "f" * 40)
    svc._github = _UnreadableGitHub()
    try:
        await _run_again(svc, ask["id"])
    except DecisionRefused:
        pass
    else:
        await asyncio.gather(*runs._tasks)
        await engine.settle()
        pytest.fail(f"a run again started on a head GitHub could not vouch for: {await _runs(db)}")
    await asyncio.gather(*runs._tasks)
    await engine.settle()
    status = (await engine.repo.get(live) or {}).get("status")
    assert status == "dispatched", f"the old head's run again stopped the live head's run: {status}"


@pg
@pytest.mark.parametrize("posted", [False, True])
async def test_an_open_ask_s_run_ends_while_github_cannot_be_read(
    db_with_migrations: DatabasePool, posted: bool
) -> None:
    """After a restart nothing in the process waits on an open ask's run, and the reconcile leaves it to the ask.
    While GitHub cannot be read for the pull request (a credential narrowed, a repository moved), the sweep still
    waits on the run, so it ends by its deadline instead of staying active for as long as the ask is open."""
    db = db_with_migrations
    await _job(db)
    backend = FakeBackend()
    backend.script(*([Running()] * 5), Exited(0))
    engine = _engine(db, backend)
    runs = MergeRuns(engine, _Store(SECTION))
    svc = _service(db, FakeGitHub(), runs)
    ask = await svc.ask(job_id="job-1", pr_url=PR_URL)
    assert ask is not None
    if posted:
        await db.execute(
            "UPDATE merge_approvals SET posted_at = NOW(), updated_at = NOW() - interval '11 minutes' WHERE id = $1",
            ask["id"],
        )
    run_id = await _active_run(engine, backend, "job-1", deadline=datetime.now(UTC) - timedelta(hours=1))
    svc._github = _UnreadableGitHub()
    await svc.sweep_once()
    await engine.reconcile()
    waiting = len(runs._tasks)
    await asyncio.wait_for(asyncio.gather(*runs._tasks), 20)
    await engine.settle()
    status = (await engine.repo.get(run_id) or {}).get("status")
    assert (waiting, status) == (1, "timed_out"), f"{waiting} waiters; the run is {status} an hour past its deadline"


@pg
@pytest.mark.parametrize("changed", [False, True])
async def test_a_run_again_says_what_its_audit_row_keeps(db_with_migrations: DatabasePool, changed: bool) -> None:
    """The gate's record of a run again (spec 9.5): whether the run reads a section other than the job's own copy,
    the one the head was judged under (a hand-off holder may adopt an admin's change), and how the head's run before
    it ended."""
    from embry0.settings.sections.verification_runs import VERIFICATION_RUNS

    db = db_with_migrations
    await _job(db)
    failed = await _row(db, "failed", deadline=datetime.now(UTC), exit_code=1)
    job_copy = VERIFICATION_RUNS.validate(SECTION).model_dump(mode="json")
    await VerificationRunsRepository(db).note(
        failed, {"request": {"repo": REPO, "forge": "github", "settings": job_copy}}
    )
    backend = FakeBackend()
    backend.script(Running(), Exited(0))
    runs = MergeRuns(_engine(db, backend), _Store({**SECTION, "command": "true"} if changed else SECTION))
    svc = _service(db, FakeGitHub(), runs)
    ask = await svc.ask(job_id="job-1", pr_url=PR_URL)
    assert ask is not None
    again = await _run_again(svc, ask["id"])
    await asyncio.gather(*runs._tasks)
    kept = tuple(again.get(k) for k in ("section_changed", "previous_run_id", "previous_status"))
    assert kept == (changed, failed, "failed"), again


@pg
async def test_a_waiter_that_dies_is_started_again_by_the_next_sweep(db_with_migrations: DatabasePool) -> None:
    """A waiter that ends with its run still active (its engine call raised: a database blink) leaves nobody in the
    process waiting on the run, and the reconcile leaves it to the open ask: the next sweep waits on it again."""
    db = db_with_migrations
    await _job(db)
    backend = FakeBackend()
    backend.script(*([Running()] * 30), Exited(0))
    engine = _live_engine(db, backend)
    runs = MergeRuns(engine, _Store(SECTION))
    svc = _service(db, FakeGitHub(), runs)
    assert await svc.ask(job_id="job-1", pr_url=PR_URL) is not None
    await _active_run(engine, backend, "job-1")
    run, calls = engine.run, [0]

    async def blinks(*a: Any, **kw: Any) -> Any:
        calls[0] += 1
        if calls[0] == 1:
            raise RuntimeError("the database blinked")
        return await run(*a, **kw)

    engine.run = blinks  # type: ignore[method-assign]
    await svc.sweep_once()
    await asyncio.wait_for(asyncio.gather(*runs._tasks), 5)  # the first waiter died
    await svc.sweep_once()
    await asyncio.wait_for(asyncio.gather(*runs._tasks), 20)
    assert (calls[0], await _run_status(db)) == (2, "passed"), f"{calls[0]} waiters; the run is {await _run_status(db)}"


@pg
async def test_the_sweep_waits_on_no_ended_run(db_with_migrations: DatabasePool) -> None:
    """The sweep waits on the ask's run only while it is active: a run that ended has nothing left to record."""
    from embry0.settings.sections.verification_runs import VERIFICATION_RUNS

    db = db_with_migrations
    await _job(db)
    backend = FakeBackend()
    engine = _engine(db, backend)
    runs = MergeRuns(engine, _Store(SECTION))
    svc = _service(db, FakeGitHub(), runs)
    assert await svc.ask(job_id="job-1", pr_url=PR_URL) is not None
    run_id = await _row(db, "passed", deadline=datetime.now(UTC), exit_code=0)
    kept = VERIFICATION_RUNS.validate(SECTION).model_dump(mode="json")
    await engine.repo.note(run_id, {"request": {"repo": REPO, "forge": "github", "settings": kept}})
    run, waited = engine.run, []

    async def waits(request: Any, **kw: Any) -> Any:
        waited.append(request.run_id)
        return await run(request, **kw)

    engine.run = waits  # type: ignore[method-assign]
    await svc.sweep_once()
    await asyncio.gather(*runs._tasks)
    assert waited == [], f"the sweep waited on run {waited}, which had ended"


async def _queued(db: DatabasePool, *, job_id: str, head: str, branch: str) -> str:
    run_id = new_run_id()
    now = datetime.now(UTC)
    await VerificationRunsRepository(db).insert(
        NewRun(
            id=run_id,
            job_id=job_id,
            repo=REPO,
            branch=branch,
            head_sha=head,
            base_branch="main",
            pr_number=42,
            backend="github_workflow",
            command_digest="a" * 64,
            round=0,
            attempt=1,
            queued_at=now,
            deadline_at=now + timedelta(hours=2),
        )
    )
    return run_id


@pg
async def test_an_open_ask_leaves_only_its_job_s_run_of_its_head_to_it(db_with_migrations: DatabasePool) -> None:
    """The reconcile leaves to an open ask the run of the ask's head by the ask's job, and nothing else: the job's
    run of another head, and another ended job's run of the ask's head, are stopped as before."""
    db = db_with_migrations
    await _job(db)
    await db.execute("INSERT INTO jobs (job_id, repo, task, status) VALUES ('job-2', $1, 'fix', 'completed')", REPO)
    engine = _engine(db, FakeBackend())
    svc = _service(db, FakeGitHub(), MergeRuns(engine, _Store(SECTION)))
    assert await svc.ask(job_id="job-1", pr_url=PR_URL) is not None
    own = await _queued(db, job_id="job-1", head=HEAD, branch="embry0/fix-rounding")
    other_head = await _queued(db, job_id="job-1", head="e" * 40, branch="embry0/fix-rounding-2")
    other_job = await _queued(db, job_id="job-2", head=HEAD, branch="embry0/other")
    taken = await engine.reconcile()
    status = {run_id: (await engine.repo.get(run_id) or {}).get("status") for run_id in (own, other_head, other_job)}
    assert (taken, status[own]) == (2, "queued"), status
    assert (status[other_head], status[other_job]) == ("cancelled", "cancelled"), status


@pg
async def test_the_started_run_s_entry_waits_for_its_queue_and_its_run(db_with_migrations: DatabasePool) -> None:
    """The entry of a run the sweep starts carries the deadline the engine gives it: the queue's wait, the run's
    time and the slack, so an ask is not posted while its run still waits for a runner."""
    from embry0.workflows.verification_runs.engine import DEADLINE_SLACK

    db = db_with_migrations
    await _job(db)
    backend = FakeBackend()
    backend.script(Running(), Exited(0))
    runs = MergeRuns(_engine(db, backend), _Store({**SECTION, "queue_timeout_minutes": 30, "timeout_minutes": 60}))
    at = runs.engine.now()
    started = await runs.start_for_head(
        repo=REPO, head_sha=HEAD, job_id="job-1", branch="embry0/fix-rounding", base_branch="main", pr_number=42
    )
    await asyncio.gather(*runs._tasks)
    assert started is not None and started.deadline == at + timedelta(minutes=90) + DEADLINE_SLACK, started


@pg
async def test_the_job_s_newest_run_s_copy_of_the_section_is_the_one_read(db_with_migrations: DatabasePool) -> None:
    """D13: the job's copy of the section is the one its newest run kept, so a run again that read a fixed section
    is the gate's section from then on; an older run's copy never comes back."""
    from embry0.settings.sections.verification_runs import VERIFICATION_RUNS

    db = db_with_migrations
    await _job(db)
    repo = VerificationRunsRepository(db)
    older = await _row(db, "error", deadline=datetime.now(UTC), reason="queue_timeout")
    await asyncio.sleep(0.01)
    newer = await _row(db, "passed", deadline=datetime.now(UTC), exit_code=0, attempt=2)
    for run_id, context in ((older, "ci/old"), (newer, "ci/new")):
        kept = VERIFICATION_RUNS.validate({**SECTION, "status_context": context}).model_dump(mode="json")
        await repo.note(run_id, {"request": {"repo": REPO, "forge": "github", "settings": kept}})
    runs = MergeRuns(VerificationRunEngine(repo, fake_backends(FakeBackend())), _Store(SECTION))
    check = await runs.check(repo=REPO, head_sha=HEAD, job_id="job-1")
    assert check is not None and check.name == "ci/new", f"not the newest run's copy: {check}"


# --- review round 3: a run nobody can wait on, the start lock under errors --------------------------------------------


@pg
@pytest.mark.parametrize("kind", ["no_request", "request_unreadable", "before_its_deadline"])
async def test_an_open_ask_s_run_that_cannot_be_read_ends_past_its_deadline(
    db_with_migrations: DatabasePool, kind: str
) -> None:
    """An open ask's run whose kept request cannot be read cannot be waited on, and the reconcile leaves it to the ask:
    ``no_request`` is a restart between its insert and its request's write, ``request_unreadable`` a row an earlier
    release wrote whose section this one refuses. Once its deadline has passed the sweep ends it ``error``
    (``engine_error``), and its retry takes over in the same pass. ``before_its_deadline``: a run five minutes before
    its deadline, whose start may still be writing its request, is left alone: the end waits for the deadline
    itself."""
    db = db_with_migrations
    await _job(db)
    backend = FakeBackend()
    backend.script(Running(), Exited(0))
    engine = _engine(db, backend)
    runs = MergeRuns(engine, _Store(SECTION))
    svc = _service(db, FakeGitHub(), runs)
    assert await svc.ask(job_id="job-1", pr_url=PR_URL) is not None
    past = timedelta(minutes=5) if kind == "before_its_deadline" else timedelta(hours=-1)
    run_id = await _row(db, "queued", deadline=engine.now() + past)
    if kind == "request_unreadable":
        refused = {**SECTION, "timeout_minutes": 9999}  # past what this release's section allows
        await VerificationRunsRepository(db).note(
            run_id, {"request": {"repo": REPO, "forge": "github", "settings": refused}}
        )
    await svc.sweep_once()
    await engine.reconcile()
    await asyncio.wait_for(asyncio.gather(*runs._tasks), 10)
    await engine.settle()
    row = await engine.repo.get(run_id) or {}
    if kind == "before_its_deadline":
        assert (row.get("status"), backend.started) == ("queued", []), (row.get("status"), backend.started)
        return
    assert (row.get("status"), row.get("reason")) == ("error", "engine_error"), (
        f"an open ask's run nobody can wait on is {row.get('status')} an hour past its deadline"
    )
    assert len(backend.started) == 1 and backend.started[0].job_id == "job-1", "the sweep's retry did not take over"


@pg
async def test_a_start_that_raises_lets_the_start_waiting_on_it_go_on(db_with_migrations: DatabasePool) -> None:
    """Two run agains of one head at once, and the first one's read raises inside the head's start lock while the
    second waits for the lock: the error releases it, and the second starts."""
    db = db_with_migrations
    await _job(db)
    backend = FakeBackend()
    backend.script(Running(), Exited(0))
    engine = _engine(db, backend)
    runs = MergeRuns(engine, _Store(SECTION))
    await _row(db, "failed", deadline=datetime.now(UTC), exit_code=1)
    head = {"repo": REPO, "head_sha": HEAD, "job_id": "job-1", "branch": "embry0/fix-rounding", "base_branch": "main"}
    read, calls, second_waits = engine.repo.latest_for_head, [0], asyncio.Event()

    async def first_blinks(*a: Any, **kw: Any) -> Any:
        calls[0] += 1
        if calls[0] == 1:
            await second_waits.wait()
            raise RuntimeError("the database blinked")
        return await read(*a, **kw)

    engine.repo.latest_for_head = first_blinks  # type: ignore[method-assign]
    first = asyncio.create_task(runs.run_head_again(**head, pr_number=42))
    await asyncio.sleep(0.01)
    second = asyncio.create_task(runs.run_head_again(**head, pr_number=42))
    await asyncio.sleep(0.01)
    second_waits.set()
    with pytest.raises(RuntimeError):
        await first
    try:
        again = await asyncio.wait_for(second, 5)
    except TimeoutError:
        pytest.fail("the second start waits for good on a lock the first one's error never released")
    await asyncio.wait_for(asyncio.gather(*runs._tasks), 10)
    assert again.entry.run_id and len(backend.started) == 1, (again, backend.started)


@pg
async def test_two_heads_of_one_repository_start_their_own_runs(db_with_migrations: DatabasePool) -> None:
    """The start lock and the run in flight are a head's, not a repository's: while one head's run again is in flight,
    another head of the same repository gets its own run from the sweep, and a run again of it is not refused."""
    db = db_with_migrations
    await _job(db)
    backend = FakeBackend()
    engine = _engine(db, backend)
    runs = MergeRuns(engine, _Store(SECTION))
    insert, written = engine._insert, asyncio.Event()

    async def held(*a: Any, **kw: Any) -> Any:
        await written.wait()
        return await insert(*a, **kw)

    engine._insert = held  # type: ignore[method-assign]
    other = "e" * 40
    first = await runs.run_head_again(
        repo=REPO, head_sha=HEAD, job_id="job-1", branch="embry0/fix-rounding", base_branch="main", pr_number=42
    )
    swept = await runs.start_for_head(
        repo=REPO, head_sha=other, job_id="job-1", branch="embry0/other", base_branch="main", pr_number=43
    )
    third = "d" * 40
    try:
        await runs.run_head_again(
            repo=REPO, head_sha=third, job_id="job-1", branch="embry0/third", base_branch="main", pr_number=44
        )
    except RunRefused as refused:
        pytest.fail(f"a run again of another head was refused while the first one's run is in flight: {refused}")
    finally:
        written.set()
    await asyncio.wait_for(asyncio.gather(*runs._tasks), 20)
    assert swept is not None and swept.run_id != first.entry.run_id, f"the other head's sweep answered {swept}"
    assert sorted(r.head_sha for r in backend.started) == sorted([HEAD, other, third]), backend.started


@pg
async def test_an_open_ask_s_stopping_run_that_cannot_be_read_lets_the_ask_go_on(
    db_with_migrations: DatabasePool,
) -> None:
    """An open ask's run was being stopped when a release came up whose section refuses the run's kept one (#876): the
    stop cannot go on, since it needs the request. A day past its deadline the reconcile has ended it as its stop
    would have, so the ask's entry no longer reads pending, and a person's run again starts."""
    db = db_with_migrations
    await _job(db)
    backend = FakeBackend()
    backend.script(Running(), Exited(0))
    engine = _engine(db, backend)
    runs = MergeRuns(engine, _Store(SECTION))
    svc = _service(db, FakeGitHub(), runs)
    ask = await svc.ask(job_id="job-1", pr_url=PR_URL)
    assert ask is not None
    run_id = await _active_run(engine, backend, "job-1", deadline=datetime.now(UTC) - timedelta(days=1))
    assert await engine.repo.stopping(run_id, {"status": "superseded", "reason": None})
    refused = {**SECTION, "timeout_minutes": 9999}  # past what this release's section allows
    await VerificationRunsRepository(db).note(
        run_id, {"request": {"repo": REPO, "forge": "github", "settings": refused}}
    )
    await svc.sweep_once()
    await engine.reconcile()
    await asyncio.wait_for(asyncio.gather(*runs._tasks), 10)
    await engine.settle()
    status = (await engine.repo.get(run_id) or {}).get("status")
    entry = await runs.check(repo=REPO, head_sha=HEAD, job_id="job-1")
    assert status == "superseded" and entry is not None and entry.state != "pending", (
        f"an open ask's unreadable stopping run is {status} a day past its deadline; its entry {entry}"
    )
    again = await _run_again(svc, ask["id"])
    await asyncio.wait_for(asyncio.gather(*runs._tasks), 10)
    assert again["run_id"] != run_id and len(backend.started) == 2, (again, backend.started)
