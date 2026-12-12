"""Migration 169: a verification run may be ``stopping`` (spec 2026-12-10, section 17).

A run asked to stop (a queue timeout, a newer run of its branch, its job's
cancel) is stopping until its backend shows it ended or its deadline passes.
It is no longer the branch's one active run, so a newer run starts at once;
it has not ended, so it has no finish time, and the active index (the
reconcile's and the overdue gauge's) holds it. The number is ``VERSION``
alone.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import asyncpg
import pytest

from embry0.storage.database import DatabasePool
from embry0.storage.migrations.runner import MIGRATIONS
from embry0.workflows.verification_runs.backend import new_run_id

#: This migration's number.
VERSION = 169

pytestmark = [pytest.mark.requires_postgres]

HEAD = "0123456789abcdef0123456789abcdef01234567"


def test_the_stopping_migration_is_the_last_entry() -> None:
    """The newest migration owns this assertion; it passes to the next one
    (it came from tests/unit/storage/test_migration_168.py)."""
    assert MIGRATIONS[-1][0] == VERSION, f"migration {VERSION} must let a run be stopping"
    assert [v for v, _, _ in MIGRATIONS].count(VERSION) == 1, f"migration {VERSION} must be listed once"


async def _run(db: DatabasePool, status: str, *, finished: bool = False) -> str:
    await db.execute(
        "INSERT INTO jobs (job_id, repo, task) VALUES ('job-1', 'acme/backend', 'fix') ON CONFLICT DO NOTHING"
    )
    run_id = new_run_id()
    now = datetime.now(UTC)
    await db.execute(
        "INSERT INTO verification_runs (id, job_id, repo, branch, head_sha, base_branch, backend, command_digest, "
        "status, deadline_at, finished_at) VALUES ($1, 'job-1', 'acme/backend', 'feature', $2, 'main', "
        "'github_workflow', $3, $4, $5, $6)",
        run_id,
        HEAD,
        "a" * 64,
        status,
        now + timedelta(hours=1),
        now if finished else None,
    )
    return run_id


async def test_a_stopping_run_has_not_ended(db_with_migrations: DatabasePool) -> None:
    await _run(db_with_migrations, "stopping")
    with pytest.raises(asyncpg.CheckViolationError):
        await _run(db_with_migrations, "stopping", finished=True)
    with pytest.raises(asyncpg.CheckViolationError):
        await _run(db_with_migrations, "stopped")


async def test_a_stopping_run_leaves_its_branch_to_a_newer_run(db_with_migrations: DatabasePool) -> None:
    await _run(db_with_migrations, "stopping")
    await _run(db_with_migrations, "queued")
    with pytest.raises(asyncpg.UniqueViolationError):
        await _run(db_with_migrations, "dispatched")


async def test_the_active_index_holds_a_stopping_run(db_with_migrations: DatabasePool) -> None:
    definition = await db_with_migrations.fetchval(
        "SELECT indexdef FROM pg_indexes WHERE indexname = 'verification_runs_active'"
    )
    assert "stopping" in str(definition), definition
