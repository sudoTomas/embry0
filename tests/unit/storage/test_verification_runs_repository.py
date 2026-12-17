"""The verification_runs repository (spec 2026-12-10, section 10): one end per run, the gauges' reads, retention."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from embry0.storage.database import DatabasePool
from embry0.storage.repositories.verification_runs import NewRun, VerificationRunsRepository
from embry0.workflows.verification_runs.backend import new_run_id

pytestmark = [pytest.mark.requires_postgres]

HEAD = "0123456789abcdef0123456789abcdef01234567"
NOW = datetime.now(UTC)


async def _run(
    db: DatabasePool, *, job_id: str = "job-1", branch: str = "feature", deadline: datetime | None = None
) -> str:
    await db.execute(
        "INSERT INTO jobs (job_id, repo, task, status) VALUES ($1, 'acme/backend', 'fix', 'running') "
        "ON CONFLICT (job_id) DO NOTHING",
        job_id,
    )
    run_id = new_run_id()
    await VerificationRunsRepository(db).insert(
        NewRun(
            id=run_id,
            job_id=job_id,
            repo="Acme/Backend",
            branch=branch,
            head_sha=HEAD,
            base_branch="main",
            pr_number=None,
            backend="github_workflow",
            command_digest="a" * 64,
            round=0,
            attempt=1,
            queued_at=NOW,
            deadline_at=deadline or NOW + timedelta(hours=1),
        )
    )
    return run_id


async def test_a_run_ends_once_and_the_second_writer_learns_it_lost(db_with_migrations: DatabasePool) -> None:
    repo = VerificationRunsRepository(db_with_migrations)
    run_id = await _run(db_with_migrations)
    assert (await repo.get(run_id) or {})["repo"] == "acme/backend", "the repository is stored lowercased"
    assert await repo.finish(run_id, status="superseded", finished_at=NOW) is True
    assert await repo.finish(run_id, status="passed", exit_code=0, finished_at=NOW) is False, "an ended run stays ended"
    assert (await repo.get(run_id) or {})["status"] == "superseded"


async def test_the_gauges_reads_count_active_and_overdue_runs(db_with_migrations: DatabasePool) -> None:
    repo = VerificationRunsRepository(db_with_migrations)
    now = datetime.now(UTC)  # the overdue read compares with the database's clock now, not with the import's NOW
    late = await _run(db_with_migrations, branch="late", deadline=now - timedelta(minutes=30))
    await _run(db_with_migrations, branch="soon", deadline=now + timedelta(minutes=30))
    await repo.dispatched(late, external_id="1", external_url="")
    await repo.started(late, started_at=NOW)
    assert await repo.active_counts() == {("github_workflow", "running"): 1, ("github_workflow", "queued"): 1}
    assert await repo.overdue_counts(grace_seconds=900) == {"github_workflow": 1}, "past its deadline plus 15 minutes"
    assert await repo.overdue_counts(grace_seconds=3600) == {}, "within the grace, not overdue"


async def test_retention_blanks_the_code_of_ended_runs_of_ended_jobs_only(db_with_migrations: DatabasePool) -> None:
    db = db_with_migrations
    repo = VerificationRunsRepository(db)
    old = await _run(db, job_id="job-1", branch="a")
    live = await _run(db, job_id="job-2", branch="b")
    for run_id in (old, live):
        await repo.finish(
            run_id,
            status="failed",
            exit_code=1,
            finished_at=NOW - timedelta(days=40),
            output_tail="def secret_code(): ...",
            failing_tests=["t"],
            report={"out_files": [{"path": "x", "excerpt": "y"}]},
        )
    await db.execute("UPDATE jobs SET status = 'completed' WHERE job_id = 'job-1'")
    cutoff = NOW - timedelta(days=30)
    assert await repo.blank_code(ended_before=cutoff, ended_jobs=["completed"], dry_run=True) == 1
    assert (await repo.get(old) or {})["output_tail"], "a dry run writes nothing"
    assert await repo.blank_code(ended_before=cutoff, ended_jobs=["completed"]) == 1
    blanked, kept = await repo.get(old) or {}, await repo.get(live) or {}
    assert (blanked["output_tail"], blanked["failing_tests"], blanked["report"]) == ("", [], {}), blanked
    assert blanked["status"] == "failed", "the run's verdict stays; only its code goes"
    assert kept["output_tail"], "a run of a job still running keeps its output"
    assert await repo.blank_code(ended_before=cutoff, ended_jobs=["completed"]) == 0, "idempotent"


async def test_a_refused_start_gives_back_each_branch_nobody_took_and_ends_itself(
    db_with_migrations: DatabasePool,
) -> None:
    """``end_unstarted``: the refused start ends ``error`` and each run it asked to stop is active again with the
    status it had, except one whose branch another run took meanwhile, which stays stopping. That one's conflict is
    rolled back alone: the transaction goes on, the others are restored and the refused run ends."""
    repo = VerificationRunsRepository(db_with_migrations)
    stop = {"status": "superseded", "reason": None, "detail": ""}
    taken = await _run(db_with_migrations, job_id="job-A", branch="feature")
    await repo.dispatched(taken, external_id="ext-a", external_url="")
    assert await repo.stopping(taken, stop)
    free = await _run(db_with_migrations, job_id="job-A2", branch="other")
    assert await repo.stopping(free, stop)
    holder = await _run(db_with_migrations, job_id="job-C", branch="feature")  # took the first branch meanwhile
    refused = await _run(db_with_migrations, job_id="job-B", branch="elsewhere")
    try:
        restored = await repo.end_unstarted(
            refused, reason="backend_down", finished_at=NOW, report={}, restore=[taken, free]
        )
    except Exception as exc:  # noqa: BLE001 - the assertion says what went wrong
        raise AssertionError(f"giving back a branch another run took raised {type(exc).__name__}: {exc}") from exc
    assert restored == [free], restored
    rows = {r: (await repo.get(r) or {}).get("status") for r in (taken, free, holder, refused)}
    assert rows == {taken: "stopping", free: "queued", holder: "queued", refused: "error"}, rows


async def test_a_refused_start_never_gives_back_a_run_past_its_deadline(db_with_migrations: DatabasePool) -> None:
    """A run past its deadline when the start that asked it to stop is refused stays stopping, for the caller to
    stop: its waiter has returned at its deadline, so a run given back would be live with nobody waiting on it."""
    repo = VerificationRunsRepository(db_with_migrations)
    stop = {"status": "superseded", "reason": None, "detail": ""}
    late = await _run(db_with_migrations, job_id="job-A", branch="late", deadline=NOW - timedelta(seconds=1))
    await repo.dispatched(late, external_id="ext-a", external_url="")
    assert await repo.stopping(late, stop)
    timely = await _run(db_with_migrations, job_id="job-A2", branch="timely", deadline=NOW + timedelta(minutes=5))
    assert await repo.stopping(timely, stop)
    refused = await _run(db_with_migrations, job_id="job-B", branch="elsewhere")
    restored = await repo.end_unstarted(
        refused, reason="backend_down", finished_at=NOW, report={}, restore=[late, timely]
    )
    assert restored == [timely], f"a run past its deadline was given back: {restored}"
    assert (await repo.get(late) or {}).get("status") == "stopping", "it stays stopping, for the caller to stop"


async def test_the_runs_a_start_asked_to_stop_are_its_own_only(db_with_migrations: DatabasePool) -> None:
    """``stopping_for``: the runs whose stopping write this run made (``report.stopping.by``). Never one another
    writer asked to stop first, though the supersede's note names this run (its stopping write lost); nor one another
    start superseded; nor one of its that has ended."""
    db = db_with_migrations
    repo = VerificationRunsRepository(db)
    stop = {"status": "superseded", "reason": None, "detail": ""}
    mine = await _run(db, job_id="job-A", branch="feature")
    await repo.note(mine, {"superseded_by": "vr_mine"})
    assert await repo.stopping(mine, {**stop, "by": "vr_mine"})
    lost = await _run(db, job_id="job-B", branch="lost")
    await repo.note(lost, {"superseded_by": "vr_mine"})
    assert await repo.stopping(lost, {"status": "cancelled", "reason": None, "detail": "its job was cancelled"})
    assert not await repo.stopping(lost, {**stop, "by": "vr_mine"})  # the supersede's stopping write lost
    other = await _run(db, job_id="job-C", branch="other")
    await repo.note(other, {"superseded_by": "vr_other"})
    assert await repo.stopping(other, {**stop, "by": "vr_other"})
    ended = await _run(db, job_id="job-D", branch="third")
    assert await repo.stopping(ended, {**stop, "by": "vr_mine"})
    assert await repo.finish(ended, status="superseded", finished_at=NOW, from_statuses=("stopping",))
    found = [r["id"] for r in await repo.stopping_for("vr_mine")]
    assert found == [mine], f"stopping_for found {found}; only {mine} is stopping because vr_mine asked it to"
