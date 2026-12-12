"""Job log retention blanks the verification runs' output with the events (spec 2026-12-10, section 10)."""

from __future__ import annotations

from datetime import timedelta

import pytest

from embry0.storage.database import DatabasePool
from embry0.storage.repositories.verification_runs import VerificationRunsRepository
from tests.unit.storage.test_verification_runs_repository import NOW, _run

pytestmark = [pytest.mark.requires_postgres]


async def test_the_log_retention_sweep_blanks_the_runs_with_the_events(db_with_migrations: DatabasePool) -> None:
    from embry0.services.job_log_retention import JobLogRetentionSweep
    from embry0.storage.repositories.job_log_retention import JobLogRetentionRepository

    db = db_with_migrations
    repo = VerificationRunsRepository(db)
    run_id = await _run(db)
    await repo.finish(run_id, status="failed", exit_code=1, finished_at=NOW - timedelta(days=40), output_tail="code")
    await db.execute("UPDATE jobs SET status = 'failed' WHERE job_id = 'job-1'")
    sweep = JobLogRetentionSweep(JobLogRetentionRepository(db), retention_days=30, verification_runs=repo)
    result = await sweep.run_once(now=NOW)
    assert result.verification_runs == 1 and result.as_dict()["verification_runs"] == 1, result
    assert (await repo.get(run_id) or {})["output_tail"] == ""
