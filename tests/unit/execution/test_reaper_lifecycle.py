"""TDD tests for #892 remainder: awaiting_input TTL, wedged running watchdog,
bounded SandboxReenrollError retries, and graph.aget_state() merged state."""

from __future__ import annotations

import operator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any, TypedDict
from unittest.mock import AsyncMock, MagicMock

import pytest

from embry0.execution.image_manager import ContainerReaper
from embry0.execution.sandbox_manager import SandboxReenrollError
from embry0.services.account_waits import AccountWait
from embry0.services.issue_executor import IssueExecutor


@pytest.mark.asyncio
async def test_reaper_expires_stale_awaiting_input_jobs():
    """ContainerReaper expires awaiting_input jobs past awaiting_input_ttl_hours,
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
    sandbox.destroy.assert_awaited_once_with("sandbox-job-await-1", timeout=5)
    issues_repo.cas_transition_on_conn.assert_awaited_once_with(db, "iss-await-1", "open", {"awaiting_input"})
    assert announced == ["job-await-1"]


@pytest.mark.asyncio
async def test_reaper_watchdog_fails_wedged_running_jobs():
    """ContainerReaper fails wedged running jobs past running_max_wall_hours,
    cancels any live task, destroys their sandbox, and reopens their issue (#892)."""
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

    assert jobs_repo.claim_wedged_running.await_count == 1
    assert cancelled == ["job-wedged-1"]
    sandbox.destroy.assert_awaited_once_with("sandbox-job-wedged-1", timeout=5)
    issues_repo.cas_transition_on_conn.assert_awaited_once_with(db, "iss-wedged-1", "open", {"triaging", "in_progress"})
    assert announced == ["job-wedged-1"]


@pytest.mark.asyncio
async def test_account_wait_reenroll_retries_are_bounded_and_counted():
    """SandboxReenrollError on account_wait wake increments reenroll_attempts,
    counts the retry wait via count_account_wait=True, and fails cleanly once
    the retry cap is exceeded (#892)."""
    from embry0.safety.error_codes import ErrorCode
    from embry0.services.account_waits import MAX_REENROLL_RETRIES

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

    # First retry parks again with reenroll_attempts=1 and count_account_wait=True
    await ex.resume("iss-1", "job-1", None, account_wait=first_wait)
    ex._fail_resume.assert_not_awaited()
    ex._jobs.update.assert_awaited_once()
    kwargs = ex._jobs.update.await_args.kwargs
    assert kwargs["status"] == "paused"
    assert kwargs["count_account_wait"] is True
    assert kwargs["account_wait"]["reenroll_attempts"] == 1

    # Once attempts reach MAX_REENROLL_RETRIES, the next SandboxReenrollError fails the job
    ex._jobs.update.reset_mock()
    exhausted_wait = replace(first_wait, reenroll_attempts=MAX_REENROLL_RETRIES)
    await ex.resume("iss-1", "job-1", None, account_wait=exhausted_wait)
    ex._jobs.update.assert_not_awaited()
    ex._fail_resume.assert_awaited_once()


@pytest.mark.asyncio
async def test_process_stream_reads_reducer_merged_state_from_aget_state():
    """_process_stream must return the reducer-merged state from graph.aget_state()
    instead of shallow-merging node deltas, so operator.add lists from earlier
    nodes are never clobbered by later nodes (#892)."""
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
    assert len(final_state["agent_outputs"]) == 2, (
        f"operator.add list was clobbered by shallow delta merge: {final_state['agent_outputs']}"
    )
    assert final_state["errors"] == ["warn-1", "warn-2"], (
        f"errors list was clobbered by shallow delta merge: {final_state['errors']}"
    )
    assert sink["errors"] == ["warn-1", "warn-2"]
