"""Tests for #892 remainder: awaiting_input TTL (with pending input skip),
wedged running watchdog (gated on updated_at + job_logs), bounded
SandboxReenrollError retries, and reducer-aware _process_stream merge."""

from __future__ import annotations

import operator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any, TypedDict
from unittest.mock import AsyncMock, MagicMock

import pytest

from embry0.execution.image_manager import ContainerReaper
from embry0.execution.sandbox_manager import SandboxReenrollError
from embry0.safety.error_codes import ErrorCode
from embry0.services._executor_run import _merge_node_output
from embry0.services.account_waits import MAX_REENROLL_RETRIES, AccountWait
from embry0.services.issue_executor import IssueExecutor


@pytest.mark.asyncio
async def test_reaper_expires_stale_awaiting_input_jobs_and_skips_pending_inputs():
    """ContainerReaper expires awaiting_input jobs past awaiting_input_ttl_hours,
    marks their pending issue_inputs skipped so reopened issues never deadlock,
    destroys their sandbox, and reopens their issue (#892)."""
    db = MagicMock()
    db.fetch = AsyncMock(return_value=[{"job_id": "job-await-1"}])
    db.fetchrow = AsyncMock(return_value={"issue_id": "iss-await-1"})
    db.execute = AsyncMock()

    jobs_repo = MagicMock()
    jobs_repo.claim_expired_awaiting_input = AsyncMock(return_value=True)

    issues_repo = MagicMock()
    issues_repo.cas_transition_on_conn = AsyncMock(return_value=True)

    sandbox = MagicMock()
    sandbox.destroy = AsyncMock()

    announced: list[str] = []

    async def _announce(job_id: str) -> None:
        announced.append(job_id)

    reaper = ContainerReaper(
        MagicMock(),
        db=db,
        awaiting_input_ttl_hours=168,
        jobs_repo=jobs_repo,
        issues_repo=issues_repo,
        on_job_finished=_announce,
        sandbox_manager=sandbox,
    )

    await reaper._expire_awaiting_input_jobs()

    jobs_repo.claim_expired_awaiting_input.assert_awaited_once_with("job-await-1")
    # Pending inputs on the expired job were marked skipped
    db.execute.assert_awaited_once()
    skip_sql, skip_job_id = db.execute.await_args.args
    assert "UPDATE issue_inputs" in skip_sql and "status = 'skipped'" in skip_sql
    assert skip_job_id == "job-await-1"
    sandbox.destroy.assert_awaited_once_with("sandbox-job-await-1", timeout=5)
    issues_repo.cas_transition_on_conn.assert_awaited_once_with(db, "iss-await-1", "open", {"awaiting_input"})
    assert announced == ["job-await-1"]


@pytest.mark.asyncio
async def test_reaper_watchdog_fails_wedged_running_jobs_and_checks_job_logs():
    """ContainerReaper fails wedged running jobs with no updated_at or job_logs
    movement past running_max_wall_hours, cancels any live task, destroys their
    sandbox, and reopens their issue (#892)."""
    db = MagicMock()
    db.fetch = AsyncMock(return_value=[{"job_id": "job-wedged-1"}])
    db.fetchrow = AsyncMock(return_value={"issue_id": "iss-wedged-1"})

    jobs_repo = MagicMock()
    jobs_repo.claim_wedged_running = AsyncMock(return_value=True)

    issues_repo = MagicMock()
    issues_repo.cas_transition_on_conn = AsyncMock(return_value=True)

    sandbox = MagicMock()
    sandbox.destroy = AsyncMock()

    cancelled: list[str] = []
    announced: list[str] = []

    async def _cancel(job_id: str) -> None:
        cancelled.append(job_id)

    async def _announce(job_id: str) -> None:
        announced.append(job_id)

    reaper = ContainerReaper(
        MagicMock(),
        db=db,
        running_max_wall_hours=12,
        jobs_repo=jobs_repo,
        issues_repo=issues_repo,
        on_job_finished=_announce,
        on_cancel_wedged=_cancel,
        sandbox_manager=sandbox,
    )

    await reaper._reap_wedged_running_jobs()

    fetch_sql = db.fetch.await_args.args[0]
    assert "NOT EXISTS" in fetch_sql and "job_logs" in fetch_sql
    jobs_repo.claim_wedged_running.assert_awaited_once()
    assert jobs_repo.claim_wedged_running.await_args.kwargs["max_wall_hours"] == 12
    assert cancelled == ["job-wedged-1"]
    sandbox.destroy.assert_awaited_once_with("sandbox-job-wedged-1", timeout=5)
    issues_repo.cas_transition_on_conn.assert_awaited_once_with(db, "iss-wedged-1", "open", {"triaging", "in_progress"})
    assert announced == ["job-wedged-1"]


@pytest.mark.asyncio
async def test_reaper_skips_when_ttls_disabled():
    db = MagicMock()
    db.fetch = AsyncMock()
    reaper = ContainerReaper(
        MagicMock(),
        db=db,
        awaiting_input_ttl_hours=0,
        running_max_wall_hours=0,
        sandbox_manager=MagicMock(),
    )
    await reaper._expire_awaiting_input_jobs()
    await reaper._reap_wedged_running_jobs()
    db.fetch.assert_not_awaited()


@pytest.mark.asyncio
async def test_account_wait_reenroll_retries_are_bounded_and_counted():
    """SandboxReenrollError on account_wait wake increments reenroll_attempts,
    counts the retry wait via count_account_wait=True, and fails cleanly once
    the retry cap is exceeded (#892)."""
    ex = IssueExecutor.__new__(IssueExecutor)
    ex._jobs = MagicMock()
    ex._jobs.update = AsyncMock()
    ex._jobs.get = AsyncMock(return_value={"status": "running"})
    ex._issues = MagicMock()
    ex._issues.update = AsyncMock()
    ex._acquire_run_slot = AsyncMock(return_value=MagicMock(release=MagicMock()))
    ex._execute_workflow_stream = AsyncMock(
        side_effect=SandboxReenrollError("proxy unreachable", error_code=ErrorCode.SANDBOX_INIT.value)
    )
    ex._post_tracker_outcome = AsyncMock()
    ex._fail_resume = AsyncMock()

    first_wait = AccountWait(
        provider="anthropic",
        reason="rate_limited",
        until=datetime.now(UTC) - timedelta(minutes=1),
    )

    await ex.resume("iss-1", "job-1", None, account_wait=first_wait)
    ex._fail_resume.assert_not_awaited()
    ex._jobs.update.assert_awaited_once()
    kwargs = ex._jobs.update.await_args.kwargs
    assert kwargs["status"] == "paused"
    assert kwargs["count_account_wait"] is True
    assert kwargs["account_wait"]["reenroll_attempts"] == 1

    ex._jobs.update.reset_mock()
    exhausted_wait = replace(first_wait, reenroll_attempts=MAX_REENROLL_RETRIES)
    await ex.resume("iss-1", "job-1", None, account_wait=exhausted_wait)
    ex._jobs.update.assert_not_awaited()
    ex._fail_resume.assert_awaited_once()


def test_account_wait_from_record_clamps_malformed_reenroll_attempts():
    base = {"provider": "anthropic", "reason": "rate_limited", "until": datetime.now(UTC).isoformat()}
    for bad in (-3, True, "abc", None):
        parsed = AccountWait.from_record({**base, "reenroll_attempts": bad})
        assert parsed is not None and parsed.reenroll_attempts == 0
    parsed = AccountWait.from_record({**base, "reenroll_attempts": 4})
    assert parsed is not None and parsed.reenroll_attempts == 4


@pytest.mark.asyncio
async def test_process_stream_folds_deltas_with_graph_reducers():
    """_process_stream folds node deltas via the compiled graph's channel
    reducers so operator.add lists are never clobbered across nodes (#892)."""
    from langgraph.checkpoint.memory import MemorySaver
    from langgraph.graph import END, START, StateGraph

    from embry0.services._executor_run import _process_stream

    class _MiniState(TypedDict):
        agent_outputs: Annotated[list[dict[str, Any]], operator.add]
        errors: Annotated[list[str], operator.add]
        current_stage: str

    def node_a(_state: _MiniState) -> dict[str, Any]:
        return {
            "agent_outputs": [{"agent_type": "triage", "output": "ok"}],
            "errors": ["warn-1"],
            "current_stage": "triage_done",
        }

    def node_b(_state: _MiniState) -> dict[str, Any]:
        return {
            "agent_outputs": [{"agent_type": "developer", "output": "pr"}],
            "errors": ["warn-2"],
            "current_stage": "dev_done",
        }

    builder = StateGraph(_MiniState)
    builder.add_node("a", node_a)
    builder.add_node("b", node_b)
    builder.add_edge(START, "a")
    builder.add_edge("a", "b")
    builder.add_edge("b", END)
    graph = builder.compile(checkpointer=MemorySaver())

    ex = IssueExecutor.__new__(IssueExecutor)
    ex._jobs = MagicMock()
    ex._jobs.update = AsyncMock()
    ex._broadcast_event = AsyncMock()
    ex._record_auto_answers = AsyncMock()

    sink: dict[str, Any] = {}
    final_state, interrupted, _iv = await _process_stream(
        ex,
        graph,
        {"agent_outputs": [], "errors": [], "current_stage": "init"},
        {"configurable": {"thread_id": "t-merge-1"}},
        "iss-1",
        "job-merge-1",
        state_sink=sink,
    )

    assert interrupted is False
    assert final_state is not None
    assert len(final_state["agent_outputs"]) == 2
    assert final_state["errors"] == ["warn-1", "warn-2"]
    assert sink["errors"] == ["warn-1", "warn-2"]


def test_merge_node_output_preserves_list_when_none_raises_in_reducer():
    target: dict[str, Any] = {"errors": ["e1"]}
    _merge_node_output(target, {"errors": None}, {"errors": operator.add})
    assert target["errors"] == ["e1"]


@pytest.mark.requires_postgres
@pytest.mark.asyncio
async def test_postgres_claim_expired_awaiting_input_and_wedged_running(db_with_migrations):
    """Postgres CAS tests for claim_expired_awaiting_input, pending input skip,
    and claim_wedged_running respecting updated_at + job_logs (#892)."""
    from embry0.storage.repositories.jobs import JobsRepository

    db = db_with_migrations
    jobs = JobsRepository(db)

    # 1. awaiting_input expiry CAS + skip pending inputs
    await db.execute(
        "INSERT INTO jobs (job_id, status, repo, task, updated_at) "
        "VALUES ('j-await', 'awaiting_input', 'acme/web', 'Ask', NOW() - INTERVAL '200 hours')"
    )
    await db.execute(
        "INSERT INTO issue_inputs (id, job_id, asking_node, question, importance, status) "
        "VALUES ('inp-exp-1', 'j-await', 'developer', 'Which env?', 'blocking', 'pending')"
    )
    sandbox = MagicMock()
    sandbox.destroy = AsyncMock()
    reaper = ContainerReaper(
        MagicMock(),
        db=db,
        awaiting_input_ttl_hours=168,
        running_max_wall_hours=12,
        jobs_repo=jobs,
        sandbox_manager=sandbox,
    )
    await reaper._expire_awaiting_input_jobs()

    job_row = await db.fetchrow("SELECT status, finished_at FROM jobs WHERE job_id = 'j-await'")
    assert job_row["status"] == "expired" and job_row["finished_at"] is not None
    inp_row = await db.fetchrow("SELECT status, skipped_by FROM issue_inputs WHERE id = 'inp-exp-1'")
    assert inp_row["status"] == "skipped" and inp_row["skipped_by"] == "system:expired"
    # Second CAS returns False
    assert await jobs.claim_expired_awaiting_input("j-await") is False

    # 2. wedged running job vs active running job (recent job_logs)
    await db.execute(
        "INSERT INTO jobs (job_id, status, repo, task, started_at, updated_at) "
        "VALUES ('j-wedged', 'running', 'acme/web', 'Stuck', NOW() - INTERVAL '20 hours', NOW() - INTERVAL '15 hours')"
    )
    await db.execute(
        "INSERT INTO jobs (job_id, status, repo, task, started_at, updated_at) "
        "VALUES ('j-active', 'running', 'acme/web', 'Active', NOW() - INTERVAL '20 hours', NOW() - INTERVAL '15 hours')"
    )
    await jobs.append_log_event("j-active", {"type": "text", "text": "still working"})
    await reaper._reap_wedged_running_jobs()

    wedged = await db.fetchrow("SELECT status, error_code, finished_at FROM jobs WHERE job_id = 'j-wedged'")
    active = await db.fetchrow("SELECT status FROM jobs WHERE job_id = 'j-active'")
    assert wedged["status"] == "failed" and wedged["error_code"] == ErrorCode.AGENT_TIMEOUT.value
    assert wedged["finished_at"] is not None
    assert active["status"] == "running", "active job with recent job_logs must NOT be killed by watchdog"
