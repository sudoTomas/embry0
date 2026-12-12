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
    late = await _run(db_with_migrations, branch="late", deadline=NOW - timedelta(minutes=30))
    await _run(db_with_migrations, branch="soon", deadline=NOW + timedelta(minutes=30))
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
