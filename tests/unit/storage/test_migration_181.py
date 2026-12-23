"""Migration 181: job_logs empty event_type backfill and redundant index cleanup (#894).

The number is ``VERSION`` alone.
"""

from __future__ import annotations

import pytest

from embry0.storage.database import DatabasePool
from embry0.storage.migrations.runner import MIGRATIONS, run_migrations
from embry0.storage.repositories.jobs import JobsRepository
from embry0.storage.repositories.traces import TracesRepository

#: This migration's number.
VERSION = 181


def test_the_job_logs_cleanup_migration_is_the_last_entry() -> None:
    """The newest migration owns this assertion; it passes to the next one
    (it came from tests/unit/storage/test_migration_180.py)."""
    assert MIGRATIONS[-1][0] == VERSION, f"migration {VERSION} must clean up job_logs event_type and redundant indexes"
    assert [v for v, _, _ in MIGRATIONS].count(VERSION) == 1, f"migration {VERSION} must be listed once"


@pytest.mark.requires_postgres
async def test_migration_181_backfills_empty_event_type_and_drops_redundant_indexes(
    db_with_migrations: DatabasePool,
) -> None:
    """Migration 181 normalizes legacy '' event_type rows to NULL and drops strictly redundant prefix indexes
    while preserving their covering supersets."""
    db = db_with_migrations
    jobs = JobsRepository(db)
    job_id = await jobs.create(repo="acme/widgets", task="cleanup check")

    empty_id = await db.fetchval(
        "INSERT INTO job_logs (job_id, stream, text, event_type) VALUES ($1, 'pipeline', '{}', '') RETURNING id",
        job_id,
    )
    filled_id = await db.fetchval(
        "INSERT INTO job_logs (job_id, stream, text, event_type) VALUES ($1, 'pipeline', '{}', 'tool_call') RETURNING id",
        job_id,
    )
    null_id = await db.fetchval(
        "INSERT INTO job_logs (job_id, stream, text, event_type) VALUES ($1, 'pipeline', '{}', NULL) RETURNING id",
        job_id,
    )
    # Recreate the legacy redundant indexes to exercise the drop path end-to-end.
    await db.execute("CREATE INDEX IF NOT EXISTS idx_job_logs_job_id ON job_logs (job_id)")
    await db.execute("CREATE INDEX IF NOT EXISTS ix_qa_app_results_job ON qa_app_results (job_id)")

    await db.execute("DELETE FROM embry0_migrations WHERE version = $1", VERSION)
    await run_migrations(db)

    rows = {
        int(r["id"]): r["event_type"]
        for r in await db.fetch(
            "SELECT id, event_type FROM job_logs WHERE id = ANY($1::bigint[])", [empty_id, filled_id, null_id]
        )
    }
    assert rows[int(empty_id)] is None, f"legacy '' event_type must be backfilled to NULL, got {rows[int(empty_id)]!r}"
    assert rows[int(filled_id)] == "tool_call", "non-empty event_type must be preserved"
    assert rows[int(null_id)] is None, "NULL event_type must remain NULL"

    indexes = {
        str(r["indexname"])
        for r in await db.fetch(
            "SELECT indexname FROM pg_indexes WHERE schemaname = current_schema() AND tablename IN ('job_logs', 'qa_app_results')"
        )
    }
    assert "idx_job_logs_job_id" not in indexes, "redundant prefix index idx_job_logs_job_id must be dropped"
    assert "ix_qa_app_results_job" not in indexes, "redundant prefix index ix_qa_app_results_job must be dropped"
    assert "idx_job_logs_job_id_id" in indexes, "covering index idx_job_logs_job_id_id must remain"
    assert "uq_qa_app_results_job_app" in indexes, "covering unique index uq_qa_app_results_job_app must remain"

    # Re-running is a clean idempotent no-op.
    await run_migrations(db)


@pytest.mark.requires_postgres
async def test_traces_close_running_normalizes_empty_event_type_to_null(
    db_with_migrations: DatabasePool,
) -> None:
    """#894: TracesRepository.close_running must not write '' into job_logs correlation columns."""
    db = db_with_migrations
    jobs = JobsRepository(db)
    traces = TracesRepository(db)
    job_id = await jobs.create(repo="acme/widgets", task="trace close check")
    await traces.create(
        job_id=job_id, agent_type="developer", model="test-model", result="running", trace_id="run-empty"
    )

    closed = await traces.close_running(
        "run-empty",
        result="error",
        cost_usd=0.25,
        duration_ms=10,
        result_summary="closed",
        input_tokens=1,
        output_tokens=1,
        cache_read_tokens=0,
        cache_creation_tokens=0,
        error_code="ERR_RUN_INTERRUPTED",
        stderr_tail=None,
        metering=None,
        sandbox_cost_usd=0.25,
        cost_update={"type": "", "run_id": "", "node": "", "cost_usd": 0.25},
    )
    assert closed is True
    row = await db.fetchrow(
        "SELECT run_id, node, event_type FROM job_logs WHERE job_id = $1 ORDER BY id DESC LIMIT 1",
        job_id,
    )
    assert row is not None
    assert row["event_type"] is None, f"empty string event_type must normalize to NULL, got {row['event_type']!r}"
    assert row["run_id"] is None
    assert row["node"] is None
