"""Unit tests for embry0.workflows.qa.subtask_nodes.

Coverage map (spec §16.8):
  1.  initial_state_for_app — fields populated, status=None, started_at set
  2.  _synth_v1_qa_yaml — expected v1 dict keys + nested startup
  3.  emit_result_node — passed SubTaskResult from successful state
  4.  emit_result_node — defaults to INFRA_FAILURE when status is None
  5.  boot_app_node — BOOT_FAILURE on BootResult(outcome="timeout")
  6.  boot_app_node — READY_CHECK_FAILED on BootResult(outcome="startup_failed", failed_checks=["ready"])
  7.  boot_app_node — boot_outcome="passed", no status on BootResult(outcome="passed")
  8.  collect_artifacts_node — overall="passed" → SubTaskStatus.PASSED
  9.  collect_artifacts_node — overall="failed" → SubTaskStatus.QA_FAILURE + first failed criterion
  10. collect_artifacts_node — overall="inconclusive" → INCONCLUSIVE (not INFRA_FAILURE)
  11. collect_artifacts_node — malformed JSON → INFRA_FAILURE
  12. release_sandbox_node — calls sandbox_mgr.destroy, token unregister, cleanup_qa_resources
  13. acquire_sandbox_node — sanity: returns INFRA_FAILURE when required configurable missing
  14. seed_node — sanity: skips when seed_command is None
  15. e2e_node — sanity: skips when e2e is None
  16. exploratory_qa_node — sanity: short-circuits when status already set
  17. boot_app_node — short-circuits when status already set
  18. collect_artifacts_node — short-circuits when status already set
  19. collect_artifacts_node — boot passed, no ready_checks → sentinel injected
"""

from __future__ import annotations

import json
import time
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from embry0.execution.runtime import DockerRuntime
from embry0.workflows.qa.boot import BootResult
from embry0.workflows.qa.qa_yaml_v2 import QAE2E, QAReadyCheck
from embry0.workflows.qa.subtask_result_schema import SubTaskStatus

# ---------------------------------------------------------------------------
# Helper: build a minimal ResolvedAppConfig for testing
# ---------------------------------------------------------------------------


def _resolved_app(
    name: str = "hub",
    *,
    boot_command: str = "npm run start",
    frontend_url: str = "http://localhost:3000",
    mode: str = "process",
    sandbox_profile: str = "slim",
    ready_checks: list[QAReadyCheck] | None = None,
    boot_timeout_seconds: int = 120,
    seed_command: str | None = None,
    seed_timeout_seconds: int = 120,
    e2e: QAE2E | None = None,
    acceptance_criteria: list[str] | None = None,
):
    from embry0.workflows.qa.qa_yaml_resolve import ResolvedAppConfig

    return ResolvedAppConfig(
        app_name=name,
        boot_command=boot_command,
        frontend_url=frontend_url,
        mode=mode,
        sandbox_profile=sandbox_profile,
        ready_checks=ready_checks or [QAReadyCheck(http="http://localhost:3000/health", expect_status=200)],
        boot_timeout_seconds=boot_timeout_seconds,
        seed_command=seed_command,
        seed_timeout_seconds=seed_timeout_seconds,
        e2e=e2e,
        acceptance_criteria=acceptance_criteria or ["App loads without errors"],
    )


def _minimal_config(**extras):
    """Build a RunnableConfig-shaped dict with safe defaults."""
    docker = MagicMock()
    docker.build_exec_cmd = MagicMock(return_value=["docker", "exec", "cid"])
    docker.run_cmd = AsyncMock(return_value="")
    return {"configurable": {"docker": docker, "runtime": DockerRuntime(docker), **extras}}


# ---------------------------------------------------------------------------
# Test 1: initial_state_for_app
# ---------------------------------------------------------------------------


def test_initial_state_for_app_populates_fields():
    from embry0.workflows.qa.subtask_state import initial_state_for_app

    resolved = _resolved_app("hub")
    state = initial_state_for_app(
        resolved=resolved,
        parent_run_id="JOB-1",
        repo="acme/monorepo",
        branch_name="feat/new",
        user_env_vars={"KEY": "val"},
    )

    assert state["app_name"] == "hub"
    assert state["parent_run_id"] == "JOB-1"
    assert state["resolved"] is resolved
    assert state["repo"] == "acme/monorepo"
    assert state["branch_name"] == "feat/new"
    assert state["user_env_vars"] == {"KEY": "val"}
    assert state["status"] is None
    assert state["started_at"] > 0
    assert state["sandbox_id"] is None
    assert state["agent_outputs"] == []


# ---------------------------------------------------------------------------
# Test 2: _synth_v1_qa_yaml
# ---------------------------------------------------------------------------


def test_synth_v1_qa_yaml_required_keys():
    from embry0.workflows.qa.subtask_state import _synth_v1_qa_yaml

    resolved = _resolved_app(
        "hub",
        seed_command="npm run seed",
        e2e=QAE2E(command="npm run e2e", timeout_seconds=300),
        acceptance_criteria=["No errors in console"],
    )
    result = _synth_v1_qa_yaml(resolved)

    assert result["version"] == 1
    assert result["mode"] == "process"
    assert result["frontend_url"] == "http://localhost:3000"
    assert result["qa_required"] == "always"
    assert "startup" in result
    assert result["startup"]["command"] == "npm run start"
    assert result["startup"]["boot_timeout_seconds"] == 120
    assert len(result["startup"]["ready_checks"]) == 1
    assert result["startup"]["ready_checks"][0]["http"] == "http://localhost:3000/health"
    assert result["acceptance_criteria_template"] == ["No errors in console"]
    assert "seed" in result
    assert result["seed"]["command"] == "npm run seed"
    assert "e2e" in result
    assert result["e2e"]["command"] == "npm run e2e"
    assert result["e2e"]["timeout_seconds"] == 300


def test_synth_v1_qa_yaml_no_seed_no_e2e():
    from embry0.workflows.qa.subtask_state import _synth_v1_qa_yaml

    resolved = _resolved_app("hub")
    result = _synth_v1_qa_yaml(resolved)
    assert "seed" not in result
    assert "e2e" not in result


# ---------------------------------------------------------------------------
# Tests 3–4: emit_result_node
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_emit_result_node_passed():
    from embry0.workflows.qa.subtask_nodes import emit_result_node

    now = time.monotonic()
    state = {
        "app_name": "hub",
        "status": SubTaskStatus.PASSED,
        "failure_summary": None,
        "started_at": now - 5.0,
        "completed_at": now,
        "raw_result": {"overall": "passed"},
    }
    out = await emit_result_node(state, {})
    result = out["subtask_result"]
    assert result.app_name == "hub"
    assert result.status == SubTaskStatus.PASSED
    assert result.duration_ms >= 4900
    assert result.failure_summary is None
    assert result.raw_result == {"overall": "passed"}


@pytest.mark.asyncio
async def test_emit_result_node_no_status_defaults_to_infra_failure():
    from embry0.workflows.qa.subtask_nodes import emit_result_node

    state = {
        "app_name": "hub",
        "status": None,
        "failure_summary": None,
        "started_at": time.monotonic() - 1.0,
        "completed_at": None,
        "raw_result": {},
    }
    out = await emit_result_node(state, {})
    result = out["subtask_result"]
    assert result.status == SubTaskStatus.INFRA_FAILURE
    assert "no status emitted" in result.failure_summary


# ---------------------------------------------------------------------------
# Tests 5–7: boot_app_node
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_boot_app_node_timeout_returns_boot_failure():
    from embry0.workflows.qa.subtask_nodes import boot_app_node

    resolved = _resolved_app("hub", boot_timeout_seconds=30)
    state = {
        "status": None,
        "resolved": resolved,
        "sandbox_id": "cid-1",
    }
    config = _minimal_config()
    fake_result = BootResult(
        outcome="timeout",
        attempts=10,
        duration_ms=30100,
        failed_checks=["http://localhost:3000/health: got 503 expected 200"],
    )

    with patch("embry0.workflows.qa.subtask_nodes.run_boot_phase", AsyncMock(return_value=fake_result)):
        out = await boot_app_node(state, config)

    assert out["status"] == SubTaskStatus.BOOT_FAILURE
    assert out["boot_outcome"] == "timeout"
    assert out["boot_duration_ms"] == 30100
    assert "30s" in out["failure_summary"]
    assert "completed_at" in out


@pytest.mark.asyncio
async def test_boot_app_node_startup_failed_with_failed_checks_returns_ready_check_failed():
    from embry0.workflows.qa.subtask_nodes import boot_app_node

    resolved = _resolved_app("hub")
    state = {
        "status": None,
        "resolved": resolved,
        "sandbox_id": "cid-2",
    }
    config = _minimal_config()
    fake_result = BootResult(
        outcome="startup_failed",
        attempts=0,
        duration_ms=200,
        failed_checks=["ready"],
        error_message="",
    )

    with patch("embry0.workflows.qa.subtask_nodes.run_boot_phase", AsyncMock(return_value=fake_result)):
        out = await boot_app_node(state, config)

    assert out["status"] == SubTaskStatus.READY_CHECK_FAILED
    assert out["boot_outcome"] == "startup_failed"


@pytest.mark.asyncio
async def test_boot_app_node_passed_sets_outcome_no_status():
    from embry0.workflows.qa.subtask_nodes import boot_app_node

    resolved = _resolved_app("hub")
    state = {
        "status": None,
        "resolved": resolved,
        "sandbox_id": "cid-3",
    }
    config = _minimal_config()
    fake_result = BootResult(outcome="passed", attempts=2, duration_ms=1500)

    with patch("embry0.workflows.qa.subtask_nodes.run_boot_phase", AsyncMock(return_value=fake_result)):
        out = await boot_app_node(state, config)

    assert out.get("status") is None
    assert out["boot_outcome"] == "passed"
    assert out["boot_duration_ms"] == 1500


@pytest.mark.asyncio
async def test_boot_app_node_short_circuits_on_prior_status():
    from embry0.workflows.qa.subtask_nodes import boot_app_node

    resolved = _resolved_app("hub")
    state = {
        "status": SubTaskStatus.INFRA_FAILURE,
        "resolved": resolved,
        "sandbox_id": "cid-3",
    }
    out = await boot_app_node(state, {})
    assert out == {}


# ---------------------------------------------------------------------------
# Tests 8–11: collect_artifacts_node
# ---------------------------------------------------------------------------


def _make_result_json(*, overall: str, criterion: str = "App loads", status: str = "passed") -> str:
    """Build a minimal valid result.json string for the given overall value."""
    acceptance = [
        {
            "criterion": criterion,
            "status": status,
            "evidence": [],
            "notes": "ok" if status == "passed" else "broken",
            "console_errors": [],
            "network_failures": [],
            "log_excerpts": [],
        }
    ]
    data = {
        "schema_version": 1,
        "job_id": "JOB-1__hub",
        "attempt_n": 1,
        "phase_reached": "report",
        "overall": overall,
        "boot": None,
        "seed": None,
        "e2e": None,
        "acceptance_results": acceptance,
        "anomalies": [],
    }
    return json.dumps(data)


@pytest.mark.asyncio
async def test_collect_artifacts_node_passed():
    from embry0.workflows.qa.subtask_nodes import collect_artifacts_node

    docker = MagicMock()
    docker.build_exec_cmd = MagicMock(return_value=["docker", "exec"])
    docker.run_cmd = AsyncMock(return_value=_make_result_json(overall="passed"))

    resolved = _resolved_app("hub")
    state = {
        "status": None,
        "resolved": resolved,
        "sandbox_id": "cid",
        "boot_outcome": None,
        "boot_duration_ms": None,
    }
    config = {"configurable": {"docker": docker}}
    out = await collect_artifacts_node(state, config)

    assert out["status"] == SubTaskStatus.PASSED
    assert out["failure_summary"] is None
    assert "overall" in out["raw_result"]


@pytest.mark.asyncio
async def test_collect_artifacts_node_failed_maps_first_criterion():
    from embry0.workflows.qa.subtask_nodes import collect_artifacts_node

    result_json = _make_result_json(
        overall="failed",
        criterion="No 404 errors",
        status="failed",
    )
    docker = MagicMock()
    docker.build_exec_cmd = MagicMock(return_value=["docker", "exec"])
    docker.run_cmd = AsyncMock(return_value=result_json)

    resolved = _resolved_app("hub")
    state = {
        "status": None,
        "resolved": resolved,
        "sandbox_id": "cid",
        "boot_outcome": None,
        "boot_duration_ms": None,
    }
    config = {"configurable": {"docker": docker}}
    out = await collect_artifacts_node(state, config)

    assert out["status"] == SubTaskStatus.QA_FAILURE
    assert "No 404 errors" in out["failure_summary"]


@pytest.mark.asyncio
async def test_collect_artifacts_node_inconclusive_maps_inconclusive():
    """overall=inconclusive → INCONCLUSIVE (not INFRA_FAILURE).

    This is the agent's honest "I couldn't decide" verdict, not an
    infrastructure failure — it should reduce to 'failed' at the run level,
    not 'infra_error'.
    """
    from embry0.workflows.qa.subtask_nodes import collect_artifacts_node

    # overall=inconclusive with all acceptance_results=inconclusive (no failed)
    data = {
        "schema_version": 1,
        "job_id": "JOB-1__hub",
        "attempt_n": 1,
        "phase_reached": "exploratory",
        "overall": "inconclusive",
        "boot": None,
        "seed": None,
        "e2e": None,
        "acceptance_results": [
            {
                "criterion": "App loads",
                "status": "inconclusive",
                "evidence": [],
                "notes": "timed out",
                "console_errors": [],
                "network_failures": [],
                "log_excerpts": [],
            }
        ],
        "anomalies": [],
    }
    docker = MagicMock()
    docker.build_exec_cmd = MagicMock(return_value=["docker", "exec"])
    docker.run_cmd = AsyncMock(return_value=json.dumps(data))

    resolved = _resolved_app("hub")
    state = {
        "status": None,
        "resolved": resolved,
        "sandbox_id": "cid",
        "boot_outcome": None,
        "boot_duration_ms": None,
    }
    config = {"configurable": {"docker": docker}}
    out = await collect_artifacts_node(state, config)

    assert out["status"] == SubTaskStatus.INCONCLUSIVE
    assert "inconclusive" in out["failure_summary"]


@pytest.mark.asyncio
async def test_collect_artifacts_node_boot_passed_no_ready_checks_injects_sentinel():
    """When boot passed but no ready_checks are configured, a sentinel
    ready_check is injected so QABootResult schema validation succeeds."""
    from embry0.workflows.qa.qa_yaml_resolve import ResolvedAppConfig
    from embry0.workflows.qa.subtask_nodes import collect_artifacts_node

    docker = MagicMock()
    docker.build_exec_cmd = MagicMock(return_value=["docker", "exec"])
    docker.run_cmd = AsyncMock(return_value=_make_result_json(overall="passed"))

    # Build a resolved config with NO ready_checks (must avoid _resolved_app's
    # `or [default]` fallback by constructing directly).
    resolved = ResolvedAppConfig(
        app_name="hub",
        boot_command="npm run start",
        frontend_url="http://localhost:3000",
        mode="process",
        sandbox_profile="slim",
        ready_checks=[],
        boot_timeout_seconds=120,
        seed_command=None,
        e2e=None,
        acceptance_criteria=["App loads without errors"],
    )
    state = {
        "status": None,
        "resolved": resolved,
        "sandbox_id": "cid",
        "boot_outcome": "passed",
        "boot_duration_ms": 1200,
    }
    config = {"configurable": {"docker": docker}}
    out = await collect_artifacts_node(state, config)

    assert out["status"] == SubTaskStatus.PASSED
    # The raw_result should have a boot section with the sentinel URL
    boot = out["raw_result"].get("boot") or {}
    ready_checks = boot.get("ready_checks", [])
    assert len(ready_checks) == 1
    assert ready_checks[0]["url"] == "<no-ready-checks-configured>"


@pytest.mark.asyncio
async def test_collect_artifacts_node_malformed_json():
    from embry0.workflows.qa.subtask_nodes import collect_artifacts_node

    docker = MagicMock()
    docker.build_exec_cmd = MagicMock(return_value=["docker", "exec"])
    docker.run_cmd = AsyncMock(return_value="not-valid-json{{{{")

    resolved = _resolved_app("hub")
    state = {
        "status": None,
        "resolved": resolved,
        "sandbox_id": "cid",
        "boot_outcome": None,
        "boot_duration_ms": None,
    }
    config = {"configurable": {"docker": docker}}
    out = await collect_artifacts_node(state, config)

    assert out["status"] == SubTaskStatus.INFRA_FAILURE
    assert "not valid JSON" in out["failure_summary"]


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["deep", "huge"])
async def test_collect_artifacts_node_result_json_python_cannot_decode(kind):
    """result.json is written in the sandbox. Nested past the decoder's
    recursion limit, or holding an integer past the digit limit, it is not
    valid JSON to read, like any other: a failure summary, not an exception."""
    from embry0.workflows.qa.subtask_nodes import collect_artifacts_node
    from tests.fixtures.unreadable_json import handled, unreadable_object

    docker = MagicMock()
    docker.build_exec_cmd = MagicMock(return_value=["docker", "exec"])
    docker.run_cmd = AsyncMock(return_value=unreadable_object(kind, {"acceptance_results": []}))
    state = {
        "status": None,
        "resolved": _resolved_app("hub"),
        "sandbox_id": "cid",
        "boot_outcome": None,
        "boot_duration_ms": None,
    }
    with handled("collect_artifacts_node"):
        out = await collect_artifacts_node(state, {"configurable": {"docker": docker}})

    assert out["status"] == SubTaskStatus.INFRA_FAILURE
    assert "not valid JSON" in out["failure_summary"]


@pytest.mark.asyncio
@pytest.mark.parametrize("boot_outcome", ["passed", None])
@pytest.mark.parametrize(
    ("raw", "kind"),
    [("[]", "an array"), ("42", "a number"), ('"passed"', "a string"), ("null", "null"), ("true", "true")],
)
async def test_collect_artifacts_node_result_json_that_is_not_an_object(raw, kind, boot_outcome):
    """#425: result.json decoded to an array, a number, a string, null or true. After
    a passed boot the node wrote ``agent_dump["boot"]`` into it and raised TypeError;
    it is as unreadable as broken JSON and fails the same way, saying in JSON's words
    what it holds rather than calling valid JSON invalid."""
    from embry0.workflows.qa.subtask_nodes import collect_artifacts_node

    docker = MagicMock()
    docker.build_exec_cmd = MagicMock(return_value=["docker", "exec"])
    docker.run_cmd = AsyncMock(return_value=raw)
    state = {
        "status": None,
        "resolved": _resolved_app("hub"),
        "sandbox_id": "cid",
        "boot_outcome": boot_outcome,
        "boot_duration_ms": 1200 if boot_outcome else None,
    }
    try:
        out = await collect_artifacts_node(state, {"configurable": {"docker": docker}})
    except (AttributeError, TypeError) as exc:
        pytest.fail(f"collect_artifacts_node raised on a result.json holding {raw}: {exc}")

    assert out["status"] == SubTaskStatus.INFRA_FAILURE, out
    assert out["failure_summary"] == f"result.json is valid JSON but not an object: it is {kind}", out[
        "failure_summary"
    ]


@pytest.mark.asyncio
async def test_collect_artifacts_node_short_circuits_on_prior_status():
    from embry0.workflows.qa.subtask_nodes import collect_artifacts_node

    resolved = _resolved_app("hub")
    state = {
        "status": SubTaskStatus.BOOT_FAILURE,
        "resolved": resolved,
        "sandbox_id": "cid",
    }
    out = await collect_artifacts_node(state, {})
    assert out == {}


@pytest.mark.asyncio
async def test_collect_artifacts_node_records_boot_phase_on_timeout():
    """Phase 5A: when boot timed out, collect_artifacts populates boot_phase
    (the dashboard's drill-down) without touching status/failure_summary.

    The stdout tail is sourced via docker exec on /workspace/.qa/logs/boot.log
    because BootResult.stdout is just the ack line, not the actual log
    content (see boot.py:138-160).
    """
    from embry0.workflows.qa.subtask_nodes import collect_artifacts_node

    fake_log_tail = (
        "[next-server] info: ready - started server on http://localhost:3000\n"
        "[next-server] error: failed to compile pages/health.tsx\n"
    )
    docker = MagicMock()
    docker.build_exec_cmd = MagicMock(return_value=["docker", "exec", "cid", "tail"])
    docker.run_cmd = AsyncMock(return_value=fake_log_tail)

    resolved = _resolved_app("hub", boot_timeout_seconds=600)
    boot_result = BootResult(
        outcome="timeout",
        attempts=12,
        duration_ms=600_000,
        failed_checks=[
            "http://localhost:3000/health: got 503 expected 200",
        ],
        stdout="boot_command_backgrounded",  # the ack line, not the log
    )
    state = {
        "status": SubTaskStatus.BOOT_FAILURE,
        "boot_outcome": "timeout",
        "boot_duration_ms": 600_000,
        "boot_result": boot_result,
        "resolved": resolved,
        "sandbox_id": "cid",
    }
    config = {"configurable": {"docker": docker}}
    out = await collect_artifacts_node(state, config)

    assert "status" not in out  # legacy: status is owned by boot_app_node
    assert out["boot_phase"]["outcome"] == "timeout"
    assert out["boot_phase"]["attempts"] == 12
    assert out["boot_phase"]["duration_ms"] == 600_000
    assert out["boot_phase"]["failed_checks"]
    assert "started server" in out["boot_phase"]["boot_stdout_tail"]
    # Sanity: the tail is sourced from the docker exec, NOT from BootResult.stdout
    assert "boot_command_backgrounded" not in out["boot_phase"]["boot_stdout_tail"]


@pytest.mark.asyncio
async def test_collect_artifacts_node_no_boot_phase_when_boot_passed():
    """When boot passed and the agent runs to completion, no boot_phase key
    leaks into the return — the dashboard hides the panel for passed runs."""
    from embry0.workflows.qa.subtask_nodes import collect_artifacts_node

    docker = MagicMock()
    docker.build_exec_cmd = MagicMock(return_value=["docker", "exec"])
    docker.run_cmd = AsyncMock(return_value=_make_result_json(overall="passed"))

    resolved = _resolved_app("hub")
    state = {
        "status": None,
        "boot_outcome": "passed",
        "boot_duration_ms": 1500,
        "boot_result": BootResult(outcome="passed", attempts=2, duration_ms=1500),
        "resolved": resolved,
        "sandbox_id": "cid",
    }
    config = {"configurable": {"docker": docker}}
    out = await collect_artifacts_node(state, config)

    assert out["status"] == SubTaskStatus.PASSED
    assert "boot_phase" not in out


@pytest.mark.asyncio
async def test_emit_result_node_passes_boot_phase_to_subtask_result():
    """Phase 5A: emit_result_node threads state['boot_phase'] onto SubTaskResult
    so the orchestrator's upsert_with_boot_phase persists it to JSONB."""
    from embry0.workflows.qa.subtask_nodes import emit_result_node

    boot_phase = {
        "outcome": "timeout",
        "attempts": 12,
        "duration_ms": 600_000,
        "failed_checks": [
            "http://localhost:3000/health: got 503 expected 200",
        ],
        "boot_stdout_tail": "ready - started server on http://localhost:3000",
    }
    now = time.monotonic()
    state = {
        "app_name": "hub",
        "status": SubTaskStatus.BOOT_FAILURE,
        "failure_summary": "boot_command did not become ready within 600s",
        "started_at": now - 600.0,
        "completed_at": now,
        "raw_result": {},
        "boot_phase": boot_phase,
    }
    out = await emit_result_node(state, {})
    result = out["subtask_result"]
    assert result.status == SubTaskStatus.BOOT_FAILURE
    assert result.boot_phase == boot_phase


@pytest.mark.asyncio
async def test_emit_result_node_boot_phase_defaults_to_none():
    """When state has no boot_phase key (e.g. boot passed, infra failure),
    SubTaskResult.boot_phase is None — preserves the legacy passed-run
    contract for the dashboard."""
    from embry0.workflows.qa.subtask_nodes import emit_result_node

    state = {
        "app_name": "hub",
        "status": SubTaskStatus.PASSED,
        "failure_summary": None,
        "started_at": time.monotonic() - 1.0,
        "completed_at": time.monotonic(),
        "raw_result": {"overall": "passed"},
    }
    out = await emit_result_node(state, {})
    assert out["subtask_result"].boot_phase is None


# ---------------------------------------------------------------------------
# Phase 5C: emit_result_node publishes to QAEventBus when wired
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_emit_result_node_publishes_subtask_status_to_event_bus():
    """When config['configurable']['qa_event_bus'] is present, emit_result_node
    publishes a subtask_status event with the run_id, app, status, duration,
    failure_summary, and boot_phase fields the SSE route forwards verbatim."""
    from embry0.qa.event_bus import QAEventBus
    from embry0.workflows.qa.subtask_nodes import emit_result_node

    bus = MagicMock(spec=QAEventBus)
    bus.publish = AsyncMock()

    boot_phase = {"outcome": "timeout", "attempts": 12, "duration_ms": 600_000}
    now = time.monotonic()
    state = {
        "app_name": "hub",
        "parent_run_id": "JOB-42",
        "status": SubTaskStatus.BOOT_FAILURE,
        "failure_summary": "boot timeout",
        "started_at": now - 3.0,
        "completed_at": now,
        "raw_result": {},
        "boot_phase": boot_phase,
    }
    config = {"configurable": {"qa_event_bus": bus}}

    await emit_result_node(state, config)

    bus.publish.assert_awaited_once()
    args, _kwargs = bus.publish.await_args
    assert args[0] == "JOB-42"  # publish(run_id, event)
    event = args[1]
    assert event["type"] == "subtask_status"
    assert event["run_id"] == "JOB-42"
    assert event["app"] == "hub"
    assert event["status"] == "boot_failure"
    assert event["duration_ms"] >= 2900
    assert event["failure_summary"] == "boot timeout"
    assert event["boot_phase"] == boot_phase


@pytest.mark.asyncio
async def test_emit_result_node_emits_the_final_status_through_the_parent_writer():
    from embry0.workflows.qa.subtask_nodes import emit_result_node

    events_out: list[dict] = []
    boot_phase = {"outcome": "timeout", "attempts": 12, "duration_ms": 600_000}
    now = time.monotonic()
    state = {
        "app_name": "hub",
        "parent_run_id": "JOB-42",
        "status": SubTaskStatus.BOOT_FAILURE,
        "failure_summary": "boot timeout",
        "started_at": now - 3.0,
        "completed_at": now,
        "raw_result": {},
        "boot_phase": boot_phase,
    }
    await emit_result_node(state, {"configurable": {"qa_parent_writer": events_out.append}})
    status = next((e for e in events_out if e["type"] == "qa_subtask_status"), None)
    assert status is not None, "emit_result_node writes the final status to the parent writer"
    assert status["app"] == "hub" and status["status"] == "boot_failure"
    assert status["duration_ms"] >= 2900 and status["failure_summary"] == "boot timeout"
    assert status["boot_phase"] == boot_phase


@pytest.mark.asyncio
async def test_emit_result_node_skips_publish_when_no_event_bus():
    """No-op when config['configurable']['qa_event_bus'] is absent."""
    from embry0.workflows.qa.subtask_nodes import emit_result_node

    state = {
        "app_name": "hub",
        "parent_run_id": "JOB-99",
        "status": SubTaskStatus.PASSED,
        "failure_summary": None,
        "started_at": time.monotonic() - 1.0,
        "completed_at": time.monotonic(),
        "raw_result": {"overall": "passed"},
    }
    # Test passes if no exception is raised when config has no qa_event_bus.
    out = await emit_result_node(state, {"configurable": {}})
    assert out["subtask_result"].status == SubTaskStatus.PASSED


@pytest.mark.asyncio
async def test_emit_result_node_swallows_publish_errors():
    """A flaky bus must not break the orchestrator — exceptions are logged
    and swallowed so SubTaskResult is still emitted."""
    from embry0.qa.event_bus import QAEventBus
    from embry0.workflows.qa.subtask_nodes import emit_result_node

    bus = MagicMock(spec=QAEventBus)
    bus.publish = AsyncMock(side_effect=RuntimeError("bus exploded"))

    state = {
        "app_name": "hub",
        "parent_run_id": "JOB-5",
        "status": SubTaskStatus.PASSED,
        "failure_summary": None,
        "started_at": time.monotonic() - 1.0,
        "completed_at": time.monotonic(),
        "raw_result": {"overall": "passed"},
    }
    config = {"configurable": {"qa_event_bus": bus}}

    out = await emit_result_node(state, config)
    # SubTaskResult must still be returned even though publish raised.
    assert out["subtask_result"].status == SubTaskStatus.PASSED


# ---------------------------------------------------------------------------
# Test 12: release_sandbox_node
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_release_sandbox_node_calls_all_cleanup():
    from embry0.workflows.qa.subtask_nodes import release_sandbox_node

    sandbox_mgr = MagicMock()
    sandbox_mgr.destroy = AsyncMock()
    token_registry = MagicMock()
    token_registry.unregister = MagicMock()  # sync — must NOT be awaited
    docker = MagicMock()
    docker._build_base_cmd = MagicMock(return_value=["docker"])
    docker.run_cmd = AsyncMock(return_value="")

    resolved = _resolved_app("hub")
    state = {
        "status": SubTaskStatus.BOOT_FAILURE,  # prior failure — cleanup still runs
        "resolved": resolved,
        "app_name": "hub",
        "parent_run_id": "JOB-1",
        "sandbox_id": "cid-99",
        "sandbox_token": "tok-abc",
    }
    config = {
        "configurable": {
            "docker": docker,
            "runtime": DockerRuntime(docker),
            "sandbox_manager": sandbox_mgr,
            "qa_token_registry": token_registry,
        }
    }

    with patch(
        "embry0.workflows.qa.subtask_nodes.cleanup_qa_resources",
        AsyncMock(),
    ) as mock_cleanup:
        out = await release_sandbox_node(state, config)

    sandbox_mgr.destroy.assert_awaited_once_with("cid-99")
    token_registry.unregister.assert_called_once_with("tok-abc")  # sync, not awaited
    mock_cleanup.assert_awaited_once()
    assert out == {}


@pytest.mark.asyncio
async def test_release_sandbox_node_tolerates_missing_sandbox_id():
    """No sandbox_id — nothing to destroy, should return {} without error."""
    from embry0.workflows.qa.subtask_nodes import release_sandbox_node

    sandbox_mgr = MagicMock()
    sandbox_mgr.destroy = AsyncMock()

    resolved = _resolved_app("hub")
    state = {
        "resolved": resolved,
        "app_name": "hub",
        "parent_run_id": "JOB-1",
        "sandbox_id": None,
        "sandbox_token": None,
    }
    config = {"configurable": {"sandbox_manager": sandbox_mgr, "docker": None}}
    out = await release_sandbox_node(state, config)

    sandbox_mgr.destroy.assert_not_awaited()
    assert out == {}


# ---------------------------------------------------------------------------
# Test 13: acquire_sandbox_node sanity — missing configurable returns INFRA_FAILURE
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_acquire_sandbox_node_missing_configurable_returns_infra_failure():
    from embry0.workflows.qa.subtask_nodes import acquire_sandbox_node

    resolved = _resolved_app("hub")
    state = {
        "resolved": resolved,
        "parent_run_id": "JOB-1",
        "repo": "acme/monorepo",
        "branch_name": "main",
        "user_env_vars": None,
    }
    # Pass empty configurable — all required keys missing
    config = {"configurable": {}}
    out = await acquire_sandbox_node(state, config)

    assert out["status"] == SubTaskStatus.INFRA_FAILURE
    assert "missing config" in out["failure_summary"]


# ---------------------------------------------------------------------------
# Test 14: seed_node sanity — skips when seed_command is None
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_seed_node_skips_when_no_seed_command():
    from embry0.workflows.qa.subtask_nodes import seed_node

    resolved = _resolved_app("hub", seed_command=None)
    state = {
        "status": None,
        "resolved": resolved,
        "sandbox_id": "cid",
        "raw_result": {},
    }
    out = await seed_node(state, _minimal_config())
    assert out == {}


@pytest.mark.asyncio
async def test_seed_node_uses_resolved_seed_timeout():
    """RAV-1061: seed_node hardcoded timeout=300, ignoring the documented
    defaults.seed_timeout_seconds knob — a seed set to e.g. 1800 for a slow
    dataset would die at 300s and read as an INFRA_FAILURE from the repo."""
    from embry0.workflows.qa.subtask_nodes import seed_node

    resolved = _resolved_app("hub", seed_command="./seed.sh", seed_timeout_seconds=45)
    config = _minimal_config()
    state = {
        "status": None,
        "resolved": resolved,
        "sandbox_id": "cid",
        "raw_result": {},
    }
    await seed_node(state, config)

    docker = config["configurable"]["docker"]
    assert docker.run_cmd.call_args.kwargs["timeout"] == 45


# ---------------------------------------------------------------------------
# Test 15: e2e_node sanity — skips when e2e is None
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_e2e_node_skips_when_no_e2e():
    from embry0.workflows.qa.subtask_nodes import e2e_node

    resolved = _resolved_app("hub", e2e=None)
    state = {
        "status": None,
        "resolved": resolved,
        "sandbox_id": "cid",
        "raw_result": {},
    }
    out = await e2e_node(state, _minimal_config())
    assert out == {}


# ---------------------------------------------------------------------------
# Test 16: exploratory_qa_node short-circuits when status already set
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_exploratory_qa_node_short_circuits_on_prior_status():
    from embry0.workflows.qa.subtask_nodes import exploratory_qa_node

    resolved = _resolved_app("hub")
    state = {
        "status": SubTaskStatus.BOOT_FAILURE,
        "resolved": resolved,
        "parent_run_id": "JOB-1",
        "repo": "acme/monorepo",
        "sandbox_id": "cid",
    }
    out = await exploratory_qa_node(state, {})
    assert out == {}


# ---------------------------------------------------------------------------
# Tests 20–21: acquire_sandbox_node — prebaked image tag override
# ---------------------------------------------------------------------------


def _make_acquire_config(*, profiles_repo_get_return=None):
    """Build a full RunnableConfig for acquire_sandbox_node tests.

    Stubs out all external I/O so the node runs to completion:
      - sandbox_manager.create → ("cid-test", "tok-test")
      - profiles_repo.get → profile dict (or custom return value)
      - prep helpers patched via `patch` in the test body
    """
    docker = MagicMock()
    docker._build_base_cmd = MagicMock(return_value=["docker"])
    docker.build_exec_cmd = MagicMock(side_effect=lambda cid, cmd: ["docker", "exec", cid, *cmd])
    docker.run_cmd = AsyncMock(return_value="")

    sandbox_mgr = MagicMock()
    sandbox_mgr.create = AsyncMock(return_value=("cid-test", "tok-test"))
    sandbox_mgr.destroy = AsyncMock()

    base_profile = {"name": "slim", "image": "acme/base:latest", "extra_networks": []}
    profiles_repo = MagicMock()
    profiles_repo.get = AsyncMock(return_value=profiles_repo_get_return or base_profile)

    minio_sandbox = MagicMock()
    token_registry = MagicMock()
    token_registry.unregister = AsyncMock()

    return {
        "configurable": {
            "docker": docker,
            "runtime": DockerRuntime(docker),
            "sandbox_manager": sandbox_mgr,
            "profiles_repo": profiles_repo,
            "qa_minio_sandbox": minio_sandbox,
            "qa_token_registry": token_registry,
        }
    }


def _make_acquire_state(*, prebaked_image_tag: str | None = None):
    resolved = _resolved_app("hub")
    return {
        "resolved": resolved,
        "parent_run_id": "JOB-42",
        "repo": "acme/monorepo",
        "branch_name": "main",
        "user_env_vars": None,
        "prebaked_image_tag": prebaked_image_tag,
    }


_INSTANCE = "a1b2c3d4e5f60718"


def _volume_manager(volumes: dict[str, dict[str, str]]):
    """The real SharedVolumeManager over a fake daemon holding ``volumes`` (name -> labels)."""
    from embry0.cache.volume_manager import SharedVolumeManager

    async def run_cmd(cmd, timeout=None, **_kw):
        if cmd[1:3] == ["volume", "ls"]:
            names = [a.split("=", 1)[1] for a in cmd if a.startswith("name=")]
            return "".join(f"{n}\n" for n in volumes if not names or any(f in n for f in names))
        if cmd[1:3] == ["volume", "inspect"]:
            if any(n not in volumes for n in cmd[3:]):
                raise RuntimeError("no such volume")
            return json.dumps([{"Name": n, "Labels": volumes[n], "CreatedAt": None} for n in cmd[3:]])
        if cmd[1:3] == ["volume", "create"]:
            raise AssertionError(f"the mount check must never create a volume: {cmd}")
        return ""

    docker = MagicMock()
    docker._build_base_cmd = lambda: ["docker"]
    docker.run_cmd = AsyncMock(side_effect=run_cmd)
    return SharedVolumeManager(runtime=DockerRuntime(docker), state_repo=AsyncMock(), instance_id=_INSTANCE)


def _job_volume(job_id: str = "JOB-42") -> tuple[str, dict[str, str]]:
    """This deployment's per-job volume of ``job_id``: its name (sha256 of instance id, NUL, key) and labels."""
    import hashlib

    from embry0.cache.volume_ownership import volume_labels

    digest = hashlib.sha256((_INSTANCE + "\x00" + job_id).encode()).hexdigest()
    return f"embry0-qa-vol-per-job-{digest}", volume_labels("per-job", job_id, instance_id=_INSTANCE)


@pytest.mark.asyncio
async def test_acquire_sandbox_uses_image_tag_when_provided(monkeypatch):
    """When prebaked_image_tag is set, sandbox_mgr.create receives a profile
    with image overridden to that tag and cache_hits_partial["prebaked_image"]
    is True in the result patch."""
    from embry0.workflows.qa._subtask_prep import ClonedSandbox
    from embry0.workflows.qa.subtask_nodes import acquire_sandbox_node

    captured_profile: dict = {}

    async def fake_create(
        job_id,
        *,
        profile,
        env,
        volumes=None,
        tmpfs_mounts=None,
        repo=None,
        egress_allowlist=None,
        forge="github",
        **_kw,
    ):
        captured_profile.update(profile)
        return ("cid-prebaked", "tok-prebaked")

    config = _make_acquire_config()
    config["configurable"]["sandbox_manager"].create = fake_create

    prebaked_tag = "acme/hub:sha-abc123"
    state = _make_acquire_state(prebaked_image_tag=prebaked_tag)

    fake_cloned = ClonedSandbox(head_sha="deadbeef")

    with (
        patch(
            "embry0.workflows.qa._subtask_prep.prep_qa_sandbox_clone",
            AsyncMock(return_value=fake_cloned),
        ),
        patch(
            "embry0.workflows.qa._subtask_prep.prep_qa_sandbox_jobjson",
            AsyncMock(return_value=None),
        ),
    ):
        out = await acquire_sandbox_node(state, config)

    assert captured_profile["base_image"] == prebaked_tag
    assert out.get("status") is None, f"unexpected failure: {out.get('failure_summary')}"
    assert out["sandbox_id"] == "cid-prebaked"
    assert out["cache_hits_partial"]["prebaked_image"] is True
    assert out["cache_hits_partial"]["shared_volume"] is False  # no shared_volume_name in state


@pytest.mark.asyncio
async def test_acquire_sandbox_falls_back_to_base_when_no_tag(monkeypatch):
    """When prebaked_image_tag is None, the profile is used unchanged and
    cache_hits_partial["prebaked_image"] is False in the result patch."""
    from embry0.workflows.qa._subtask_prep import ClonedSandbox
    from embry0.workflows.qa.subtask_nodes import acquire_sandbox_node

    captured_profile: dict = {}

    async def fake_create(
        job_id,
        *,
        profile,
        env,
        volumes=None,
        tmpfs_mounts=None,
        repo=None,
        egress_allowlist=None,
        forge="github",
        **_kw,
    ):
        captured_profile.update(profile)
        return ("cid-base", "tok-base")

    config = _make_acquire_config()
    config["configurable"]["sandbox_manager"].create = fake_create

    state = _make_acquire_state(prebaked_image_tag=None)

    fake_cloned = ClonedSandbox(head_sha="cafebabe")

    with (
        patch(
            "embry0.workflows.qa._subtask_prep.prep_qa_sandbox_clone",
            AsyncMock(return_value=fake_cloned),
        ),
        patch(
            "embry0.workflows.qa._subtask_prep.prep_qa_sandbox_jobjson",
            AsyncMock(return_value=None),
        ),
    ):
        out = await acquire_sandbox_node(state, config)

    assert captured_profile["image"] == "acme/base:latest"
    assert out.get("status") is None, f"unexpected failure: {out.get('failure_summary')}"
    assert out["sandbox_id"] == "cid-base"
    assert out["cache_hits_partial"]["prebaked_image"] is False
    assert out["cache_hits_partial"]["shared_volume"] is False


# ---------------------------------------------------------------------------
# C3: shared-volume mount tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_acquire_sandbox_uses_shared_volume_when_provided(monkeypatch):
    """When state['shared_volume_name'] is set, acquire_sandbox_node should:
    - Call sandbox_mgr.create with volumes=[(volume_name, "/workspace")]
    - Call prep_qa_sandbox_clone with cached_volume=volume_name (not None)
    - Set cache_hits_partial["shared_volume"] = True in the return dict
    """
    from embry0.workflows.qa._subtask_prep import ClonedSandbox
    from embry0.workflows.qa.subtask_nodes import acquire_sandbox_node

    captured_create_kwargs: dict = {}
    captured_clone_kwargs: dict = {}
    volume_name, labels = _job_volume("JOB-42")

    async def fake_create(
        job_id,
        *,
        profile,
        env,
        volumes=None,
        tmpfs_mounts=None,
        repo=None,
        egress_allowlist=None,
        forge="github",
        **_kw,
    ):
        captured_create_kwargs["volumes"] = volumes
        captured_create_kwargs["tmpfs_mounts"] = tmpfs_mounts
        return ("cid-shared-vol", "tok-sv")

    async def fake_clone(**kw):
        captured_clone_kwargs.update(kw)
        return ClonedSandbox(head_sha="sv-head-sha")

    config = _make_acquire_config()
    config["configurable"]["sandbox_manager"].create = fake_create
    config["configurable"]["qa_shared_volume_manager"] = _volume_manager({volume_name: labels})

    # Build state with shared_volume_name set
    resolved = _resolved_app("hub")
    state = {
        "resolved": resolved,
        "parent_run_id": "JOB-42",
        "repo": "acme/monorepo",
        "branch_name": "main",
        "user_env_vars": None,
        "prebaked_image_tag": None,
        "shared_volume_name": volume_name,
    }

    with (
        patch(
            "embry0.workflows.qa._subtask_prep.prep_qa_sandbox_clone",
            AsyncMock(side_effect=fake_clone),
        ),
        patch(
            "embry0.workflows.qa._subtask_prep.prep_qa_sandbox_jobjson",
            AsyncMock(return_value=None),
        ),
    ):
        out = await acquire_sandbox_node(state, config)

    # Verify no failure
    assert out.get("status") is None, f"unexpected failure: {out.get('failure_summary')}"
    assert out["sandbox_id"] == "cid-shared-vol"
    assert out["head_sha"] == "sv-head-sha"

    # Volume should have been passed to sandbox_mgr.create
    assert captured_create_kwargs["volumes"] == [(volume_name, "/workspace")]

    # /workspace/.qa MUST be overlaid as a per-sub-task tmpfs so the 14
    # parallel fan-out sub-tasks don't all share /workspace/.qa/result.json
    # (the 2026-05-06 regression: the same shared volume mounted in 14
    # sibling containers means the last writer's result.json is what every
    # sub-task reads back — silent fan-out poisoning).
    assert captured_create_kwargs.get("tmpfs_mounts") == ["/workspace/.qa"]

    # prep_qa_sandbox_clone should have received cached_volume
    assert captured_clone_kwargs.get("cached_volume") == volume_name

    # cache_hits_partial should record shared_volume = True
    assert out["cache_hits_partial"]["shared_volume"] is True
    assert out["cache_hits_partial"]["prebaked_image"] is False


@pytest.mark.asyncio
async def test_acquire_sandbox_no_shared_volume_when_name_absent(monkeypatch):
    """When state['shared_volume_name'] is absent/None, the node should:
    - Call sandbox_mgr.create with volumes=None
    - Call prep_qa_sandbox_clone with cached_volume=None
    - Set cache_hits_partial["shared_volume"] = False
    """
    from embry0.workflows.qa._subtask_prep import ClonedSandbox
    from embry0.workflows.qa.subtask_nodes import acquire_sandbox_node

    captured_create_kwargs: dict = {}
    captured_clone_kwargs: dict = {}

    async def fake_create(
        job_id,
        *,
        profile,
        env,
        volumes=None,
        tmpfs_mounts=None,
        repo=None,
        egress_allowlist=None,
        forge="github",
        **_kw,
    ):
        captured_create_kwargs["volumes"] = volumes
        captured_create_kwargs["tmpfs_mounts"] = tmpfs_mounts
        return ("cid-no-vol", "tok-nv")

    async def fake_clone(**kw):
        captured_clone_kwargs.update(kw)
        return ClonedSandbox(head_sha="nv-head-sha")

    config = _make_acquire_config()
    config["configurable"]["sandbox_manager"].create = fake_create

    state = _make_acquire_state(prebaked_image_tag=None)
    # shared_volume_name intentionally absent from state

    with (
        patch(
            "embry0.workflows.qa._subtask_prep.prep_qa_sandbox_clone",
            AsyncMock(side_effect=fake_clone),
        ),
        patch(
            "embry0.workflows.qa._subtask_prep.prep_qa_sandbox_jobjson",
            AsyncMock(return_value=None),
        ),
    ):
        out = await acquire_sandbox_node(state, config)

    assert out.get("status") is None, f"unexpected failure: {out.get('failure_summary')}"
    assert captured_create_kwargs["volumes"] is None
    # No shared volume → no need for the per-sub-task .qa tmpfs overlay either.
    assert captured_create_kwargs.get("tmpfs_mounts") is None
    assert captured_clone_kwargs.get("cached_volume") is None
    assert out["cache_hits_partial"]["shared_volume"] is False


@pytest.mark.parametrize(
    "case",
    ["missing", "foreign-labels", "older-name", "no-volume-manager"],
)
@pytest.mark.asyncio
async def test_acquire_sandbox_mounts_no_volume_that_fails_its_mount_check(case):
    """The labels are checked at every mount: a volume that is missing (the daemon would create it
    unlabelled), labelled for another key or instance, or named by an older release is not mounted;
    the sub-task clones its own workspace instead."""
    from embry0.cache.volume_ownership import volume_labels
    from embry0.workflows.qa._subtask_prep import ClonedSandbox
    from embry0.workflows.qa.subtask_nodes import acquire_sandbox_node

    name, labels = _job_volume("JOB-42")
    volumes: dict[str, dict[str, str]] = {
        "missing": {},
        "foreign-labels": {name: volume_labels("per-job", "JOB-7", instance_id=_INSTANCE)},
        "older-name": {"embry0-qa-vol-JOB-42": labels},
        "no-volume-manager": {name: labels},
    }[case]
    mounted_name = "embry0-qa-vol-JOB-42" if case == "older-name" else name

    created: dict = {}

    async def fake_create(job_id, *, profile, env, volumes=None, tmpfs_mounts=None, **_kw):
        created["volumes"] = volumes
        return ("cid-check", "tok-check")

    clone = AsyncMock(return_value=ClonedSandbox(head_sha="h"))
    config = _make_acquire_config()
    config["configurable"]["sandbox_manager"].create = fake_create
    if case != "no-volume-manager":
        config["configurable"]["qa_shared_volume_manager"] = _volume_manager(volumes)
    state = {**_make_acquire_state(), "shared_volume_name": mounted_name}

    with (
        patch("embry0.workflows.qa._subtask_prep.prep_qa_sandbox_clone", clone),
        patch("embry0.workflows.qa._subtask_prep.prep_qa_sandbox_jobjson", AsyncMock(return_value=None)),
    ):
        out = await acquire_sandbox_node(state, config)

    assert created["volumes"] is None, f"{case}: a volume that fails its mount check was mounted: {created['volumes']}"
    assert clone.await_args.kwargs.get("cached_volume") is None, f"{case}: the sub-task must clone its own workspace"
    assert out["cache_hits_partial"]["shared_volume"] is False


# ---------------------------------------------------------------------------
# D2: boot_app_node parses turbo stdout into cache_hits_partial
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_boot_app_node_parses_turbo_stdout_into_partial():
    """When BootResult.stdout contains turbo cache lines, boot_app_node should
    extract hits/misses and merge them into cache_hits_partial."""
    from embry0.workflows.qa.subtask_nodes import boot_app_node

    turbo_stdout = (
        "  apps/hub#build: cache hit, replaying logs abc123\n"
        "  apps/companion#build: cache miss, executing 4a5b6c\n"
        "  apps/sales#build: cache hit, replaying logs def456\n"
    )
    resolved = _resolved_app("hub")
    state = {
        "status": None,
        "resolved": resolved,
        "sandbox_id": "cid-turbo",
        "cache_hits_partial": {
            "prebaked_image": True,
            "shared_volume": False,
        },
    }
    config = _minimal_config()
    fake_result = BootResult(outcome="passed", attempts=1, duration_ms=800, stdout=turbo_stdout)

    with patch("embry0.workflows.qa.subtask_nodes.run_boot_phase", AsyncMock(return_value=fake_result)):
        out = await boot_app_node(state, config)

    assert out.get("status") is None
    assert out["boot_outcome"] == "passed"
    partial = out["cache_hits_partial"]
    # Prior partial fields preserved
    assert partial["prebaked_image"] is True
    assert partial["shared_volume"] is False
    # Turbo hits/misses parsed from stdout
    assert sorted(partial["turbo_remote_hits"]) == ["apps/hub#build", "apps/sales#build"]
    assert partial["turbo_remote_misses"] == ["apps/companion#build"]


@pytest.mark.asyncio
async def test_boot_app_node_empty_stdout_yields_empty_turbo_lists():
    """When BootResult.stdout is empty, turbo_remote_hits/misses should be []."""
    from embry0.workflows.qa.subtask_nodes import boot_app_node

    resolved = _resolved_app("hub")
    state = {
        "status": None,
        "resolved": resolved,
        "sandbox_id": "cid-no-turbo",
    }
    config = _minimal_config()
    fake_result = BootResult(outcome="passed", attempts=1, duration_ms=500, stdout="")

    with patch("embry0.workflows.qa.subtask_nodes.run_boot_phase", AsyncMock(return_value=fake_result)):
        out = await boot_app_node(state, config)

    assert out["boot_outcome"] == "passed"
    partial = out["cache_hits_partial"]
    assert partial["turbo_remote_hits"] == []
    assert partial["turbo_remote_misses"] == []


# ---------------------------------------------------------------------------
# agent_models_override threading (EMB-45): job-level model override must
# reach the sub-task's qa agent — sub-task states are fresh dicts per app.
# ---------------------------------------------------------------------------


def test_initial_state_for_app_carries_agent_models_override():
    from embry0.workflows.qa.subtask_state import initial_state_for_app

    state = initial_state_for_app(
        resolved=_resolved_app("hub"),
        parent_run_id="job-1",
        repo="o/r",
        agent_models_override={"qa": "grok-4.5"},
    )
    assert state["agent_models_override"] == {"qa": "grok-4.5"}


@pytest.mark.asyncio
async def test_exploratory_qa_node_forwards_agent_models_override():
    """The pseudo_state handed to legacy qa_node must carry the override —
    run_agent_node reads it off the state it is given."""
    from embry0.workflows.qa.subtask_nodes import exploratory_qa_node

    captured: dict = {}

    async def fake_qa_node(state, config):
        captured.update(state)
        return {"agent_outputs": []}

    state = {
        "status": None,
        "resolved": _resolved_app("hub"),
        "parent_run_id": "job-77",
        "repo": "o/r",
        "branch_name": "main",
        "sandbox_id": "cid-x",
        "agent_models_override": {"qa": "grok-4.5"},
    }
    with patch("embry0.workflows.qa.nodes.qa_node", fake_qa_node):
        await exploratory_qa_node(state, {})

    assert captured["agent_models_override"] == {"qa": "grok-4.5"}


@pytest.mark.asyncio
async def test_exploratory_qa_node_holds_the_qa_agent_to_the_jobs_cap():
    """#264: the QA turn's cap check reads the parent's cap and mode off the
    state it is handed — without them it falls back to the default cap."""
    from embry0.orchestration.budget import resolve_job_cap
    from embry0.workflows.qa.subtask_nodes import exploratory_qa_node

    captured: dict = {}

    async def fake_qa_node(state, config):
        captured.update(state)
        return {"agent_outputs": []}

    state = {
        "status": None,
        "resolved": _resolved_app("hub"),
        "parent_run_id": "job-77",
        "repo": "o/r",
        "branch_name": "main",
        "sandbox_id": "cid-x",
    }
    budget = {"max_budget_usd": 2.5, "budget_overrun_mode_override": "hard"}
    with patch("embry0.workflows.qa.nodes.qa_node", fake_qa_node):
        await exploratory_qa_node(state, {"configurable": {"qa_job_budget": budget}})

    assert resolve_job_cap(captured) == 2.5, f"the QA agent ran under cap {resolve_job_cap(captured)}, not the job's"
    assert captured["budget_overrun_mode_override"] == "hard"


# ---------------------------------------------------------------------------
# #238: sub-task boot-failure diagnostic screenshot
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_boot_failure_uploads_diagnostic_screenshot_under_prefix():
    """A failed boot captures via the sub-task's browser backend and uploads
    under the artifact prefix; the MinIO key rides the state update."""
    import dataclasses

    from embry0.workflows.qa.subtask_nodes import boot_app_node

    resolved = dataclasses.replace(_resolved_app("hub", boot_timeout_seconds=30), browser_backend="vibium")
    minio = MagicMock()
    minio.put_object = AsyncMock()
    state = {
        "status": None,
        "resolved": resolved,
        "sandbox_id": "cid-1",
        "artifact_prefix": "JOB9/hub/",
    }
    config = _minimal_config()
    config["configurable"]["qa_minio"] = minio
    fake_result = BootResult(outcome="timeout", attempts=10, duration_ms=30100, failed_checks=["x"])
    fake_shot = AsyncMock(return_value=b"\x89PNG-bytes")

    with (
        patch("embry0.workflows.qa.subtask_nodes.run_boot_phase", AsyncMock(return_value=fake_result)),
        patch("embry0.workflows.qa.screenshot.take_diagnostic_screenshot", fake_shot),
    ):
        out = await boot_app_node(state, config)

    assert out["status"] == SubTaskStatus.BOOT_FAILURE
    assert out["boot_diagnostic_screenshot_path"] == "JOB9/hub/screenshots/boot-failure.png"
    # Captured with the sub-task's resolved backend.
    assert fake_shot.await_args.kwargs["browser_backend"] == "vibium"
    assert fake_shot.await_args.kwargs["frontend_url"] == resolved.frontend_url
    minio.put_object.assert_awaited_once_with(
        "qa-artifacts", "JOB9/hub/screenshots/boot-failure.png", b"\x89PNG-bytes", content_type="image/png"
    )


@pytest.mark.asyncio
async def test_boot_failure_screenshot_is_best_effort_never_crashes():
    """Capture/upload failure degrades to a boot report without the picture."""
    from embry0.workflows.qa.subtask_nodes import boot_app_node

    resolved = _resolved_app("hub", boot_timeout_seconds=30)
    minio = MagicMock()
    minio.put_object = AsyncMock(side_effect=RuntimeError("minio down"))
    state = {
        "status": None,
        "resolved": resolved,
        "sandbox_id": "cid-1",
        "artifact_prefix": "JOB9/hub/",
    }
    config = _minimal_config()
    config["configurable"]["qa_minio"] = minio

    fake_result = BootResult(outcome="startup_failed", attempts=1, duration_ms=900, failed_checks=[])
    with (
        patch("embry0.workflows.qa.subtask_nodes.run_boot_phase", AsyncMock(return_value=fake_result)),
        patch(
            "embry0.workflows.qa.screenshot.take_diagnostic_screenshot",
            AsyncMock(return_value=b"\x89PNG"),
        ),
    ):
        out = await boot_app_node(state, config)

    assert out["status"] == SubTaskStatus.BOOT_FAILURE
    assert out["boot_diagnostic_screenshot_path"] is None
    assert out["failure_summary"]  # the boot failure still reports


@pytest.mark.asyncio
async def test_boot_failure_screenshot_skipped_without_minio_or_prefix():
    """No qa_minio / no artifact_prefix -> capture never attempted."""
    from embry0.workflows.qa.subtask_nodes import boot_app_node

    resolved = _resolved_app("hub", boot_timeout_seconds=30)
    state = {"status": None, "resolved": resolved, "sandbox_id": "cid-1"}
    config = _minimal_config()  # no qa_minio
    fake_result = BootResult(outcome="timeout", attempts=3, duration_ms=100, failed_checks=[])
    fake_shot = AsyncMock()

    with (
        patch("embry0.workflows.qa.subtask_nodes.run_boot_phase", AsyncMock(return_value=fake_result)),
        patch("embry0.workflows.qa.screenshot.take_diagnostic_screenshot", fake_shot),
    ):
        out = await boot_app_node(state, config)

    assert out["boot_diagnostic_screenshot_path"] is None
    fake_shot.assert_not_awaited()


@pytest.mark.asyncio
async def test_boot_pass_takes_no_screenshot():
    from embry0.workflows.qa.subtask_nodes import boot_app_node

    resolved = _resolved_app("hub", boot_timeout_seconds=30)
    minio = MagicMock()
    minio.put_object = AsyncMock()
    state = {"status": None, "resolved": resolved, "sandbox_id": "cid-1", "artifact_prefix": "J/h/"}
    config = _minimal_config()
    config["configurable"]["qa_minio"] = minio
    fake_result = BootResult(outcome="passed", attempts=1, duration_ms=500, failed_checks=[])
    fake_shot = AsyncMock()

    with (
        patch("embry0.workflows.qa.subtask_nodes.run_boot_phase", AsyncMock(return_value=fake_result)),
        patch("embry0.workflows.qa.screenshot.take_diagnostic_screenshot", fake_shot),
    ):
        out = await boot_app_node(state, config)

    assert out["boot_outcome"] == "passed"
    fake_shot.assert_not_awaited()
    minio.put_object.assert_not_awaited()


@pytest.mark.asyncio
async def test_acquire_sandbox_clones_the_repo_forge():
    from types import SimpleNamespace

    from embry0.workflows.qa._subtask_prep import ClonedSandbox
    from embry0.workflows.qa.subtask_nodes import acquire_sandbox_node

    class _Repos:
        async def forge_for(self, repo):
            return "gitlab"

    created: dict = {}

    async def fake_create(
        job_id,
        *,
        profile,
        env,
        volumes=None,
        tmpfs_mounts=None,
        repo=None,
        egress_allowlist=None,
        forge="github",
        **_kw,
    ):
        created["forge"] = forge
        return ("cid-gl", "tok-gl")

    config = _make_acquire_config()
    config["configurable"]["sandbox_manager"].create = fake_create
    config["configurable"]["repos_repo"] = _Repos()
    config["configurable"]["embry0_config"] = SimpleNamespace(gitlab_url="https://gitlab.example.com")

    clone_kwargs: dict = {}

    async def fake_clone(**kw):
        clone_kwargs.update(kw)
        return ClonedSandbox(head_sha="deadbeef")

    with (
        patch("embry0.workflows.qa._subtask_prep.prep_qa_sandbox_clone", fake_clone),
        patch("embry0.workflows.qa._subtask_prep.prep_qa_sandbox_jobjson", AsyncMock(return_value=None)),
    ):
        out = await acquire_sandbox_node(_make_acquire_state(), config)

    assert out.get("status") is None, out.get("failure_summary")
    assert created["forge"] == "gitlab"
    assert clone_kwargs["forge"] == "gitlab"
    assert clone_kwargs["gitlab_url"] == "https://gitlab.example.com"


@pytest.mark.asyncio
async def test_acquire_sandbox_reports_an_unregistered_repo_as_infra_failure():
    from embry0.safety.error_codes import ErrorCode
    from embry0.storage.repositories.repos import UnregisteredRepoError
    from embry0.workflows.qa.subtask_nodes import acquire_sandbox_node
    from embry0.workflows.qa.subtask_result_schema import SubTaskStatus

    class _Repos:
        async def forge_for(self, repo):
            raise UnregisteredRepoError("acme/monorepo is not registered")

    async def never(*a, **kw):
        raise AssertionError("no sandbox may be created for an unregistered repo")

    config = _make_acquire_config()
    config["configurable"]["sandbox_manager"].create = never
    config["configurable"]["repos_repo"] = _Repos()

    out = await acquire_sandbox_node(_make_acquire_state(), config)
    assert out["status"] == SubTaskStatus.INFRA_FAILURE
    assert out["failure_summary"].startswith(ErrorCode.REPO_UNREGISTERED)


# ---------------------------------------------------------------------------
# #643: one bounded retry of the QA agent on an environmental failure
# ---------------------------------------------------------------------------


def _fake_qa_runs(*runs: dict):
    """A stand-in for qa_node that plays ``runs`` in order, honouring its
    contract: stamp exit_reason on the attempt, extend agent_outputs, return
    the state. A run may instead carry ``raise`` to raise an exception."""
    calls: list[dict] = []

    async def fake(state, config):
        run = runs[len(calls)]
        calls.append(state)
        if "raise" in run:
            raise run["raise"]
        state["qa"]["attempts"][-1]["exit_reason"] = run.get("exit_reason")
        state.setdefault("agent_outputs", []).append(run["output"])
        if "budget_overrun_usd" in run:
            state["budget_overrun_usd"] = run["budget_overrun_usd"]
        return state

    return fake, calls


def _explore_state() -> dict:
    return {
        "status": None,
        "resolved": _resolved_app("hub"),
        "parent_run_id": "job-643",
        "repo": "o/r",
        "branch_name": "main",
        "sandbox_id": "cid-x",
    }


_TRANSIENT = {
    "exit_reason": "agent_transient: connection reset by peer",
    "output": {"agent_type": "qa", "is_error": True, "error_message": "connection reset by peer"},
}
_CLEAN = {"exit_reason": None, "output": {"agent_type": "qa", "is_error": False}}


@pytest.mark.asyncio
async def test_exploratory_qa_retries_a_transient_agent_failure_once():
    from embry0.workflows.qa.subtask_nodes import exploratory_qa_node

    fake, calls = _fake_qa_runs(_TRANSIENT, _CLEAN)
    with patch("embry0.workflows.qa.nodes.qa_node", fake):
        out = await exploratory_qa_node(_explore_state(), {})

    assert len(calls) == 2, f"a transient agent failure must be retried once, ran {len(calls)} time(s)"
    assert out.get("status") is None, out
    assert out["agent_transient_retries"] == 1, "the retry must be recorded on the sub-task state"
    assert [o["is_error"] for o in out["agent_outputs"]] == [True, False], out["agent_outputs"]
    assert calls[1]["qa"]["attempts"][-1].get("exit_reason") is None, "the retry must start from a fresh attempt"


@pytest.mark.asyncio
async def test_exploratory_qa_a_second_transient_failure_falls_through():
    from embry0.workflows.qa.subtask_nodes import exploratory_qa_node

    fake, calls = _fake_qa_runs(_TRANSIENT, _TRANSIENT)
    with patch("embry0.workflows.qa.nodes.qa_node", fake):
        out = await exploratory_qa_node(_explore_state(), {})

    assert len(calls) == 2, f"exactly one retry, ran {len(calls)} time(s)"
    # As before the retry existed: no status here, collect_artifacts decides.
    assert out.get("status") is None, out
    assert len(out["agent_outputs"]) == 2


@pytest.mark.asyncio
async def test_exploratory_qa_does_not_retry_a_behavioural_agent_error():
    from embry0.workflows.qa.subtask_nodes import exploratory_qa_node

    run = {"exit_reason": "agent_error: tool misuse", "output": {"agent_type": "qa", "is_error": True}}
    fake, calls = _fake_qa_runs(run)
    with patch("embry0.workflows.qa.nodes.qa_node", fake):
        out = await exploratory_qa_node(_explore_state(), {})

    assert len(calls) == 1, "only an environmental failure is retried"
    assert out.get("agent_transient_retries", 0) == 0


@pytest.mark.asyncio
async def test_exploratory_qa_does_not_retry_once_the_job_is_over_its_cap():
    from embry0.workflows.qa.subtask_nodes import exploratory_qa_node

    fake, calls = _fake_qa_runs({**_TRANSIENT, "budget_overrun_usd": 0.5})
    with patch("embry0.workflows.qa.nodes.qa_node", fake):
        await exploratory_qa_node(_explore_state(), {})

    assert len(calls) == 1, "a run that crossed the job's budget cap must not be retried"


@pytest.mark.asyncio
async def test_exploratory_qa_does_not_retry_a_hard_budget_stop():
    from embry0.orchestration.budget import BudgetOverrunError
    from embry0.workflows.qa.subtask_nodes import exploratory_qa_node

    fake, calls = _fake_qa_runs({"raise": BudgetOverrunError(5.0, 4.0)})
    with patch("embry0.workflows.qa.nodes.qa_node", fake):
        out = await exploratory_qa_node(_explore_state(), {})

    assert len(calls) == 1, "a hard budget stop must end the sub-task, not retry it"
    assert out["status"] == SubTaskStatus.INFRA_FAILURE


# ---------------------------------------------------------------------------
# #371: a stale shared cache volume must fail the round, never QA the wrong code
# ---------------------------------------------------------------------------


_NEW_HEAD = "a" * 40
_OLD_HEAD = "b" * 40


def _round_state(**extra):
    return {**_make_acquire_state(), "expected_head_sha": _NEW_HEAD, **extra}


async def _acquire(state, config, *, workspace_head: str):
    """acquire_sandbox_node with the workspace at ``workspace_head``; returns (out, prep kwargs)."""
    from embry0.workflows.qa._subtask_prep import ClonedSandbox
    from embry0.workflows.qa.subtask_nodes import acquire_sandbox_node

    clone = AsyncMock(return_value=ClonedSandbox(head_sha=workspace_head))
    with (
        patch("embry0.workflows.qa._subtask_prep.prep_qa_sandbox_clone", clone),
        patch("embry0.workflows.qa._subtask_prep.prep_qa_sandbox_jobjson", AsyncMock(return_value=None)),
    ):
        out = await acquire_sandbox_node(state, config)
    return out, clone.await_args.kwargs


@pytest.mark.asyncio
async def test_a_shared_volume_must_hold_the_round_s_commit():
    """A shared volume at the round's commit is used as it is; one at another commit (the warmer did
    not run for this round, or a concurrent run moved it) fails the round instead of QA-ing other code."""
    name, labels = _job_volume("JOB-42")
    config = _make_acquire_config()
    config["configurable"]["qa_shared_volume_manager"] = _volume_manager({name: labels})

    out, prep = await _acquire(_round_state(shared_volume_name=name), config, workspace_head=_NEW_HEAD)
    assert out.get("status") is None, f"a volume at the round's commit must be used: {out.get('failure_summary')}"
    assert out["cache_hits_partial"]["shared_volume"] is True

    config = _make_acquire_config()
    config["configurable"]["qa_shared_volume_manager"] = _volume_manager({name: labels})
    out, prep = await _acquire(_round_state(shared_volume_name=name), config, workspace_head=_OLD_HEAD)

    assert prep.get("cached_volume") == name and not prep.get("head_sha"), (
        "a sub-task never moves a shared volume's tree: the warmer pins it"
    )
    assert out.get("status") == SubTaskStatus.INFRA_FAILURE, "a volume at another commit must fail the round"
    assert f"expected {_NEW_HEAD[:12]}" in out["failure_summary"] and _OLD_HEAD[:12] in out["failure_summary"], (
        f"the failure must name both commits: {out['failure_summary']}"
    )
    config["configurable"]["sandbox_manager"].destroy.assert_awaited_once_with("cid-test")


@pytest.mark.parametrize("image", [None, "embry0-qa-acme_monorepo:2026-11-01"])
@pytest.mark.asyncio
async def test_a_workspace_the_sub_task_checks_out_itself_is_pinned_to_the_round_s_commit(image):
    """No shared volume (a plain clone, or a pre-built image's baked checkout): the sub-task's own
    checkout is pinned to the round's commit."""
    config = _make_acquire_config()

    out, prep = await _acquire(_round_state(prebaked_image_tag=image), config, workspace_head=_NEW_HEAD)

    assert prep.get("cached_volume") is None
    assert prep.get("head_sha") == _NEW_HEAD, f"the checkout must be pinned to the round's commit; prep got {prep}"
    assert out.get("status") is None, f"unexpected failure: {out.get('failure_summary')}"


@pytest.mark.parametrize("image", [None, "embry0-qa-acme_monorepo:2026-11-01"])
@pytest.mark.asyncio
async def test_a_workspace_at_another_commit_fails_the_round_without_a_shared_volume(image):
    config = _make_acquire_config()

    out, _prep = await _acquire(_round_state(prebaked_image_tag=image), config, workspace_head=_OLD_HEAD)

    assert out.get("status") == SubTaskStatus.INFRA_FAILURE, (
        "the head check applies to every workspace, not only to a shared volume"
    )
    assert f"expected {_NEW_HEAD[:12]}" in out["failure_summary"]


@pytest.mark.asyncio
async def test_the_boot_log_tail_survives_a_cut_inside_a_character() -> None:
    """The dashboard's boot log is read with `tail -c 8192`, which can cut a multi-byte character (#394)."""
    import asyncio
    from types import SimpleNamespace

    from embry0.execution.docker_client import DockerClient
    from embry0.workflows.qa._subtask_boot_phase import _read_boot_log_tail

    stdout, stderr = asyncio.StreamReader(), asyncio.StreamReader()
    stdout.feed_data("▶ compiled\nready on http://localhost:3000\n".encode()[2:])
    stdout.feed_eof()
    stderr.feed_eof()

    async def wait() -> int:
        return 0

    async def communicate(input: bytes | None = None) -> tuple[bytes, bytes]:
        # What a whole-output read does: the client this replaced called it.
        return await stdout.read(), await stderr.read()

    proc = SimpleNamespace(
        stdout=stdout, stderr=stderr, stdin=None, returncode=0, pid=4242, wait=wait, communicate=communicate
    )
    with patch("asyncio.create_subprocess_exec", new_callable=AsyncMock, return_value=proc):
        tail = await _read_boot_log_tail(docker=DockerClient(), sandbox_id="sandbox-1")
    assert "ready on http://localhost:3000" in tail, f"the boot log tail was lost: {tail!r}"


@pytest.mark.asyncio
async def test_emit_result_node_says_which_limit_refused_the_agent_s_call():
    """#759: the orchestrator routes a refusal for the job's cap as a crossing of it."""
    from embry0.workflows.qa.subtask_nodes import emit_result_node

    state = {
        "app_name": "hub",
        "status": SubTaskStatus.QA_FAILURE,
        "failure_summary": "the agent's call was refused",
        "started_at": time.monotonic() - 1.0,
        "completed_at": time.monotonic(),
        "raw_result": {},
        "agent_outputs": [
            {"is_error": True, "error_code": "ERR_BUDGET_CALL_REFUSED", "budget_refused": "job"},
        ],
    }
    out = await emit_result_node(state, {})
    result = out["subtask_result"]
    assert (result.error_code, getattr(result, "budget_refused", None)) == ("ERR_BUDGET_CALL_REFUSED", "job"), result


# ---------------------------------------------------------------------------
# #785: a QA app's sandbox gets the repository's npm settings
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_acquire_sandbox_gives_the_app_the_npm_settings_the_job_started_with():
    """A QA app's boot_command installs its dependencies (npm ci and the like) in its sandbox, so the sandbox gets
    the npm variables of the settings the job read when it started, which its sub-task's own state carries."""
    from embry0.workflows.qa._subtask_prep import ClonedSandbox
    from embry0.workflows.qa.subtask_nodes import acquire_sandbox_node

    envs: list[dict] = []

    async def fake_create(job_id, *, profile, env, **_kw):
        envs.append(dict(env))
        return ("cid-npm", "tok-npm")

    config = _make_acquire_config()
    config["configurable"]["sandbox_manager"].create = fake_create
    state = {**_make_acquire_state(), "job_settings": {"npm": {"allow_git": "root", "allow_remote": "all"}}}

    with (
        patch(
            "embry0.workflows.qa._subtask_prep.prep_qa_sandbox_clone", AsyncMock(return_value=ClonedSandbox("d" * 40))
        ),
        patch("embry0.workflows.qa._subtask_prep.prep_qa_sandbox_jobjson", AsyncMock(return_value=None)),
    ):
        out = await acquire_sandbox_node(state, config)

    assert out.get("status") is None, f"unexpected failure: {out.get('failure_summary')}"
    assert len(envs) == 1, f"one sandbox per app: {envs}"
    npm = {k: v for k, v in envs[0].items() if k.lower().startswith("npm_config_allow")}
    assert npm == {"npm_config_allow_git": "root", "npm_config_allow_remote": "all"}, (
        f"the app's sandbox must get the job's npm settings: {npm}"
    )
