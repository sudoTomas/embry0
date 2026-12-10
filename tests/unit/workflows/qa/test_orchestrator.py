from pathlib import Path

import pytest

from embry0.workflows.qa.orchestrator_helpers import (
    resolve_apps_to_qa,
    validate_against_qa_config,
)
from embry0.workflows.qa.qa_yaml_v2 import parse_qa_yaml_v2
from embry0.workspace_providers import (
    AffectedSet,
    WorkspaceApp,
    WorkspacePackage,
)
from embry0.workspace_providers.fakes import FakeWorkspaceProvider

_QA_YAML = """
version: 2
workspace_provider:
  type: fake
defaults:
  mode: process
  sandbox_profile: slim
  ready_checks:
    - http: "http://localhost:3000"
apps:
  hub:
    boot_command: "x"
    frontend_url: "http://localhost:3000"
  companion:
    boot_command: "y"
    frontend_url: "http://localhost:3001"
packages:
  "@x/types":
    no_cascade: true
"""


def test_resolve_apps_to_qa_uses_provider_and_intersects_with_qa_yaml():
    cfg = parse_qa_yaml_v2(_QA_YAML)
    provider = FakeWorkspaceProvider(
        apps=[
            WorkspaceApp("hub", Path("apps/hub"), "@x/hub"),
            WorkspaceApp("companion", Path("apps/companion"), "@x/companion"),
        ],
        packages=[
            WorkspacePackage("@x/hub", Path("apps/hub"), is_app=True),
            WorkspacePackage("@x/companion", Path("apps/companion"), is_app=True),
        ],
        affected_result=AffectedSet(
            directly_changed=frozenset({"@x/hub"}),
            cascade_closure=frozenset({"@x/hub"}),
            apps_to_qa=frozenset({"@x/hub"}),
        ),
    )
    apps = resolve_apps_to_qa(provider, cfg, changed_files=[Path("apps/hub/app/page.tsx")])
    assert apps == ["hub"]


def test_resolve_apps_to_qa_passes_no_cascade_packages_to_provider():
    cfg = parse_qa_yaml_v2(_QA_YAML)
    provider = FakeWorkspaceProvider(
        apps=[WorkspaceApp("hub", Path("apps/hub"), "@x/hub")],
        packages=[],
        affected_result=AffectedSet(frozenset(), frozenset(), frozenset({"@x/hub"})),
    )
    resolve_apps_to_qa(provider, cfg, changed_files=[])
    assert provider.affected_calls[0].no_cascade_packages == frozenset({"@x/types"})


def test_resolve_apps_to_qa_filters_out_apps_not_in_qa_yaml():
    """Provider may know about an app the user hasn't declared in qa.yaml.
    Such apps are silently skipped (they appear as warnings via validate)."""
    cfg = parse_qa_yaml_v2(_QA_YAML)
    provider = FakeWorkspaceProvider(
        apps=[
            WorkspaceApp("hub", Path("apps/hub"), "@x/hub"),
            WorkspaceApp("ghost", Path("apps/ghost"), "@x/ghost"),
        ],
        packages=[],
        affected_result=AffectedSet(frozenset(), frozenset(), frozenset({"@x/hub", "@x/ghost"})),
    )
    apps = resolve_apps_to_qa(provider, cfg, changed_files=[])
    assert apps == ["hub"]  # ghost dropped


def test_affected_app_names_keeps_an_app_resolve_apps_to_qa_drops():
    from embry0.workflows.qa.orchestrator_helpers import affected_app_names

    cfg = parse_qa_yaml_v2(_QA_YAML)
    provider = FakeWorkspaceProvider(
        apps=[
            WorkspaceApp("hub", Path("apps/hub"), "@x/hub"),
            WorkspaceApp("ghost", Path("apps/ghost"), "@x/ghost"),
        ],
        packages=[],
        affected_result=AffectedSet(frozenset(), frozenset(), frozenset({"@x/hub", "@x/ghost"})),
    )
    assert affected_app_names(provider, cfg, changed_files=[]) == ["ghost", "hub"], (
        "affected_app_names must not intersect with the declared apps"
    )
    assert resolve_apps_to_qa(provider, cfg, changed_files=[]) == ["hub"]


def test_validate_against_qa_config_fails_fast_on_unknown_app():
    cfg = parse_qa_yaml_v2(_QA_YAML)
    provider = FakeWorkspaceProvider(
        apps=[WorkspaceApp("hub", Path("apps/hub"), "@x/hub")],
        packages=[],
        affected_result=AffectedSet(frozenset(), frozenset(), frozenset()),
        validate_warnings=["error: app 'companion' declared in qa.yaml apps: but not found in workspace"],
    )
    errors, warnings = validate_against_qa_config(provider, cfg)
    assert any("companion" in e for e in errors)
    assert warnings == []


def test_validate_against_qa_config_separates_warnings_from_errors():
    cfg = parse_qa_yaml_v2(_QA_YAML)
    provider = FakeWorkspaceProvider(
        apps=[],
        packages=[],
        affected_result=AffectedSet(frozenset(), frozenset(), frozenset()),
        validate_warnings=[
            "warning: app 'lane' present in workspace but missing from qa.yaml apps:",
            "error: app 'hub' declared in qa.yaml apps: but not found in workspace",
        ],
    )
    errors, warnings = validate_against_qa_config(provider, cfg)
    assert len(errors) == 1
    assert len(warnings) == 1


def test_validate_against_qa_config_treats_unprefixed_message_as_error():
    """A provider that forgets the prefix must fail the run, not be ignored."""
    cfg = parse_qa_yaml_v2(_QA_YAML)
    provider = FakeWorkspaceProvider(
        apps=[],
        packages=[],
        affected_result=AffectedSet(frozenset(), frozenset(), frozenset()),
        validate_warnings=["qa.yaml app 'hub' is not declared in the provider config"],
    )
    errors, warnings = validate_against_qa_config(provider, cfg)
    assert errors == ["qa.yaml app 'hub' is not declared in the provider config"], "unprefixed message was dropped"
    assert warnings == []


import asyncio  # noqa: E402

from embry0.workflows.qa.orchestrator_helpers import fan_out_subtasks  # noqa: E402
from embry0.workflows.qa.qa_yaml_resolve import ResolvedAppConfig  # noqa: E402
from embry0.workflows.qa.qa_yaml_v2 import QAReadyCheck  # noqa: E402
from embry0.workflows.qa.subtask_result_schema import (  # noqa: E402
    CacheHits,
    SubTaskResult,
    SubTaskStatus,
)


def _resolved(name: str) -> ResolvedAppConfig:
    return ResolvedAppConfig(
        app_name=name,
        boot_command="x",
        frontend_url="http://localhost:3000",
        mode="process",
        sandbox_profile="slim",
        ready_checks=[QAReadyCheck(http="http://x")],
        boot_timeout_seconds=10,
        seed_command=None,
        e2e=None,
        acceptance_criteria=["loads"],
    )


@pytest.mark.asyncio
async def test_fan_out_respects_max_concurrent_apps(monkeypatch):
    """At any moment no more than max_concurrent_apps sub-tasks should be
    in-flight. Track in-flight count as sub-tasks acquire/release."""
    in_flight = 0
    peak = 0

    async def fake_run_subtask(resolved, **kw):
        nonlocal in_flight, peak
        in_flight += 1
        peak = max(peak, in_flight)
        await asyncio.sleep(0.05)
        in_flight -= 1
        return SubTaskResult(
            app_name=resolved.app_name,
            status=SubTaskStatus.PASSED,
            duration_ms=50,
            cache_hits=CacheHits(),
        )

    monkeypatch.setattr("embry0.workflows.qa.orchestrator_helpers.run_subtask", fake_run_subtask)

    resolved_configs = [_resolved(f"app{i}") for i in range(8)]
    results = await fan_out_subtasks(
        resolved_configs,
        parent_run_id="run-1",
        repo="org/repo",
        branch_name="main",
        max_concurrent=3,
        config={},
    )
    assert len(results) == 8
    assert peak <= 3


@pytest.mark.asyncio
async def test_fan_out_collects_all_results_in_input_order(monkeypatch):
    async def fake_run_subtask(resolved, **kw):
        return SubTaskResult(
            app_name=resolved.app_name,
            status=SubTaskStatus.PASSED,
            duration_ms=10,
            cache_hits=CacheHits(),
        )

    monkeypatch.setattr("embry0.workflows.qa.orchestrator_helpers.run_subtask", fake_run_subtask)

    resolved_configs = [_resolved("hub"), _resolved("companion"), _resolved("lane")]
    results = await fan_out_subtasks(
        resolved_configs,
        parent_run_id="run-1",
        repo="org/repo",
        branch_name="main",
        max_concurrent=4,
        config={},
    )
    assert [r.app_name for r in results] == ["hub", "companion", "lane"]


@pytest.mark.asyncio
async def test_fan_out_isolates_individual_subtask_crashes(monkeypatch):
    """A single sub-task raising should not poison sibling sub-tasks."""

    async def fake_run_subtask(resolved, **kw):
        if resolved.app_name == "companion":
            raise RuntimeError("simulated crash")
        return SubTaskResult(
            app_name=resolved.app_name,
            status=SubTaskStatus.PASSED,
            duration_ms=5,
            cache_hits=CacheHits(),
        )

    monkeypatch.setattr("embry0.workflows.qa.orchestrator_helpers.run_subtask", fake_run_subtask)

    results = await fan_out_subtasks(
        [_resolved("hub"), _resolved("companion"), _resolved("lane")],
        parent_run_id="run-1",
        repo="org/repo",
        branch_name="main",
        max_concurrent=2,
        config={},
    )
    by_app = {r.app_name: r for r in results}
    assert by_app["hub"].status == SubTaskStatus.PASSED
    assert by_app["lane"].status == SubTaskStatus.PASSED
    assert by_app["companion"].status == SubTaskStatus.INFRA_FAILURE
    assert "simulated crash" in (by_app["companion"].failure_summary or "")


# ── Task 22: init_orchestrator_node + qa_orchestrator_node ──────────────────

from unittest.mock import AsyncMock, MagicMock, patch  # noqa: E402

from embry0.workflows.qa.orchestrator import (  # noqa: E402
    init_orchestrator_node,
    qa_orchestrator_node,
)

_QA_YAML_V2 = """
version: 2
workspace_provider:
  type: fake
defaults:
  mode: process
  sandbox_profile: slim
  ready_checks:
    - http: "http://localhost:3000"
apps:
  hub:
    boot_command: "x"
    frontend_url: "http://localhost:3000"
  companion:
    boot_command: "y"
    frontend_url: "http://localhost:3001"
packages:
  "@x/types":
    no_cascade: true
"""


@pytest.mark.asyncio
async def test_orchestrator_node_happy_path_two_apps(monkeypatch, tmp_path):
    from pathlib import Path

    from embry0.workflows.qa.subtask_result_schema import (
        CacheHits,
        SubTaskResult,
        SubTaskStatus,
    )
    from embry0.workspace_providers import (
        AffectedSet,
        WorkspaceApp,
    )
    from embry0.workspace_providers.fakes import FakeWorkspaceProvider

    fake_provider = FakeWorkspaceProvider(
        apps=[
            WorkspaceApp("hub", Path("apps/hub"), "@x/hub"),
            WorkspaceApp("companion", Path("apps/companion"), "@x/companion"),
        ],
        packages=[],
        affected_result=AffectedSet(
            directly_changed=frozenset({"@x/hub", "@x/companion"}),
            cascade_closure=frozenset({"@x/hub", "@x/companion"}),
            apps_to_qa=frozenset({"@x/hub", "@x/companion"}),
        ),
    )
    monkeypatch.setattr(
        "embry0.workflows.qa.orchestrator.load_provider",
        lambda name, root, config: fake_provider,
    )

    async def fake_run_subtask(resolved, **kw):
        return SubTaskResult(
            app_name=resolved.app_name,
            status=SubTaskStatus.PASSED,
            duration_ms=10,
            cache_hits=CacheHits(),
        )

    monkeypatch.setattr("embry0.workflows.qa.orchestrator_helpers.run_subtask", fake_run_subtask)

    repo_mock = AsyncMock()
    repo_mock.upsert_with_boot_phase = AsyncMock()

    state = {
        "job_id": "11111111-1111-1111-1111-111111111111",
        "repo": "org/repo",
        "branch_name": "main",
        "qa": {
            "qa_yaml_v2_raw": _QA_YAML_V2,
            "changed_files": ["apps/hub/app/page.tsx"],
        },
    }
    config = {"configurable": {"qa_app_results_repo": repo_mock}}

    out = await qa_orchestrator_node(state, config)
    qa = out["qa"]
    assert qa["outcome"]["overall_status"] == "passed"
    assert sorted(qa["apps_to_qa"]) == ["companion", "hub"]
    # Phase 5A: orchestrator routes through upsert_with_boot_phase so the
    # boot_phase JSONB column is populated. Each call carries boot_phase=None
    # for the passed-boot path here (sub-tasks above are mocked PASSED).
    assert repo_mock.upsert_with_boot_phase.await_count == 2
    for call in repo_mock.upsert_with_boot_phase.await_args_list:
        assert call.kwargs["boot_phase"] is None
    assert qa["final_status"] == "passed"


@pytest.mark.asyncio
async def test_orchestrator_node_aggregates_failure_summary_on_outcome(monkeypatch):
    """RAV-1249 regression (job-54b89ff5c429): the run-level outcome must
    carry the failing apps' summaries — triage's qa_failure_block reads
    outcome.failure_summary at re-entry, and without the aggregation it
    rendered "no failure summary recorded" and triage decided blind."""
    from pathlib import Path

    from embry0.workflows.qa.subtask_result_schema import (
        CacheHits,
        SubTaskResult,
        SubTaskStatus,
    )
    from embry0.workspace_providers import AffectedSet, WorkspaceApp
    from embry0.workspace_providers.fakes import FakeWorkspaceProvider

    fake_provider = FakeWorkspaceProvider(
        apps=[
            WorkspaceApp("hub", Path("apps/hub"), "@x/hub"),
            WorkspaceApp("companion", Path("apps/companion"), "@x/companion"),
        ],
        packages=[],
        affected_result=AffectedSet(
            directly_changed=frozenset({"@x/hub", "@x/companion"}),
            cascade_closure=frozenset({"@x/hub", "@x/companion"}),
            apps_to_qa=frozenset({"@x/hub", "@x/companion"}),
        ),
    )
    monkeypatch.setattr(
        "embry0.workflows.qa.orchestrator.load_provider",
        lambda name, root, config: fake_provider,
    )

    async def fake_run_subtask(resolved, **kw):
        if resolved.app_name == "hub":
            return SubTaskResult(
                app_name="hub",
                status=SubTaskStatus.QA_FAILURE,
                duration_ms=10,
                cache_hits=CacheHits(),
                failure_summary="criterion 'Deals placeholder copy' failed: page shows lorem ipsum",
            )
        return SubTaskResult(
            app_name=resolved.app_name,
            status=SubTaskStatus.PASSED,
            duration_ms=10,
            cache_hits=CacheHits(),
        )

    monkeypatch.setattr("embry0.workflows.qa.orchestrator_helpers.run_subtask", fake_run_subtask)

    state = {
        "job_id": "11111111-1111-1111-1111-111111111111",
        "repo": "org/repo",
        "branch_name": "main",
        "qa": {
            "qa_yaml_v2_raw": _QA_YAML_V2,
            "changed_files": ["apps/hub/app/page.tsx"],
        },
    }

    out = await qa_orchestrator_node(state, {"configurable": {}})
    qa = out["qa"]
    assert qa["outcome"]["overall_status"] == "failed"
    assert qa["final_status"] == "failed"
    summary = qa["outcome"]["failure_summary"]
    assert summary is not None
    assert "[hub] qa_failure:" in summary
    assert "criterion 'Deals placeholder copy' failed: page shows lorem ipsum" in summary
    # The passing app must not pollute the summary.
    assert "companion" not in summary


@pytest.mark.asyncio
async def test_orchestrator_node_failed_subtask_without_summary_still_notes_app(monkeypatch):
    """A failed app whose sub-task recorded no failure_summary still appears
    in the aggregate (with an explicit placeholder), so triage sees WHICH app
    failed even when the harness lost the details."""
    from pathlib import Path

    from embry0.workflows.qa.subtask_result_schema import (
        CacheHits,
        SubTaskResult,
        SubTaskStatus,
    )
    from embry0.workspace_providers import AffectedSet, WorkspaceApp
    from embry0.workspace_providers.fakes import FakeWorkspaceProvider

    fake_provider = FakeWorkspaceProvider(
        apps=[WorkspaceApp("hub", Path("apps/hub"), "@x/hub")],
        packages=[],
        affected_result=AffectedSet(
            directly_changed=frozenset({"@x/hub"}),
            cascade_closure=frozenset({"@x/hub"}),
            apps_to_qa=frozenset({"@x/hub"}),
        ),
    )
    monkeypatch.setattr(
        "embry0.workflows.qa.orchestrator.load_provider",
        lambda name, root, config: fake_provider,
    )

    async def fake_run_subtask(resolved, **kw):
        return SubTaskResult(
            app_name=resolved.app_name,
            status=SubTaskStatus.BOOT_FAILURE,
            duration_ms=10,
            cache_hits=CacheHits(),
            failure_summary=None,
        )

    monkeypatch.setattr("embry0.workflows.qa.orchestrator_helpers.run_subtask", fake_run_subtask)

    state = {
        "job_id": "11111111-1111-1111-1111-111111111111",
        "repo": "org/repo",
        "branch_name": "main",
        "qa": {
            "qa_yaml_v2_raw": _QA_YAML_V2,
            "changed_files": ["apps/hub/app/page.tsx"],
        },
    }

    out = await qa_orchestrator_node(state, {"configurable": {}})
    summary = out["qa"]["outcome"]["failure_summary"]
    assert summary is not None
    assert "[hub] boot_failure:" in summary
    assert "no per-app failure summary recorded" in summary


def _empty_selection_setup(monkeypatch, *, undeclared_affected_app: bool = False):
    from pathlib import Path

    from embry0.workflows.qa import orchestrator as orch
    from embry0.workspace_providers import AffectedSet, WorkspaceApp
    from embry0.workspace_providers.fakes import FakeWorkspaceProvider

    apps = [WorkspaceApp("hub", Path("apps/hub"), "@x/hub")]
    affected: frozenset[str] = frozenset()
    if undeclared_affected_app:
        # Workspace app the provider reports as affected, but qa.yaml does not declare.
        apps.append(WorkspaceApp("ghost", Path("apps/ghost"), "@x/ghost"))
        affected = frozenset({"@x/ghost"})
    fake_provider = FakeWorkspaceProvider(
        apps=apps,
        packages=[],
        affected_result=AffectedSet(affected, affected, affected),
    )
    monkeypatch.setattr(
        "embry0.workflows.qa.orchestrator.load_provider",
        lambda name, root, config: fake_provider,
    )
    events_out: list[dict] = []
    monkeypatch.setattr(orch, "get_stream_writer", lambda: events_out.append)

    repo_mock = AsyncMock()
    repo_mock.upsert_with_boot_phase = AsyncMock()
    state = {
        "job_id": "run-2",
        "repo": "org/repo",
        "branch_name": "main",
        "qa": {
            "qa_yaml_v2_raw": _QA_YAML_V2,
            "changed_files": [],
        },
    }
    config = {"configurable": {"qa_app_results_repo": repo_mock}}
    return state, config, repo_mock, events_out


@pytest.mark.asyncio
async def test_orchestrator_node_fails_when_no_apps_and_no_change_context(monkeypatch):
    """Empty diff + empty selection is the vacuous pass from #65: it must fail."""
    state, config, repo_mock, events_out = _empty_selection_setup(monkeypatch)
    out = await qa_orchestrator_node(state, config)
    qa = out["qa"]
    assert qa["final_status"] == "failed", "a run that selected no app and had no change context passed"
    assert qa["outcome"]["overall_status"] == "failed"
    assert qa["error_code"] == "ERR_QA_NO_APPS"
    assert "force_all_apps" in qa["error_message"]
    assert qa["apps_to_qa"] == []
    assert any(e["type"] == "qa_apps_resolved" and e["apps"] == [] for e in events_out), (
        "qa_apps_resolved was not emitted for the empty selection"
    )
    assert any(e["type"] == "progress" and "no app" in e["message"] for e in events_out)
    assert repo_mock.upsert_with_boot_phase.await_count == 0


@pytest.mark.asyncio
async def test_orchestrator_node_fails_with_its_own_reason_when_the_diff_was_unavailable(monkeypatch):
    """A failed diff is not an empty one: the message must not claim the diff is empty."""
    state, config, _repo_mock, events_out = _empty_selection_setup(monkeypatch)
    state["qa"]["changed_files_unavailable"] = True
    out = await qa_orchestrator_node(state, config)
    qa = out["qa"]
    assert qa["final_status"] == "failed"
    assert qa["outcome"]["overall_status"] == "failed"
    assert qa["error_code"] == "ERR_QA_NO_APPS"
    assert "could not be computed" in qa["error_message"], (
        f"a failed diff is reported as something else: {qa['error_message']}"
    )
    assert "is empty" not in qa["error_message"]
    assert any(e["type"] == "progress" and "could not be computed" in e["message"] for e in events_out)


@pytest.mark.asyncio
async def test_orchestrator_node_passes_with_reason_when_diff_touched_no_declared_app(monkeypatch):
    state, config, _repo_mock, events_out = _empty_selection_setup(monkeypatch, undeclared_affected_app=True)
    state["qa"]["changed_files"] = ["apps/ghost/page.tsx"]
    out = await qa_orchestrator_node(state, config)
    qa = out["qa"]
    assert qa["final_status"] == "passed"
    assert qa["outcome"]["overall_status"] == "passed"
    reasons = [w for w in qa["outcome"]["validation_warnings"] if "touched no declared app" in w]
    assert reasons, "the pass carries no reason"
    assert "ghost" in reasons[0], f"the reason does not name the undeclared affected app: {reasons[0]}"
    assert any(e["type"] == "qa_apps_resolved" and e["apps"] == [] for e in events_out)
    # The report node renders qa["validation_warnings"], not the outcome's copy.
    assert reasons[0] in qa["validation_warnings"], (
        f"the reason never reaches the sticky comment: {qa['validation_warnings']}"
    )


@pytest.mark.asyncio
async def test_orchestrator_node_validation_errors_block_fan_out(monkeypatch):
    from embry0.workspace_providers import AffectedSet
    from embry0.workspace_providers.fakes import FakeWorkspaceProvider

    fake_provider = FakeWorkspaceProvider(
        apps=[],
        packages=[],
        affected_result=AffectedSet(frozenset(), frozenset(), frozenset()),
        validate_warnings=[
            "error: app 'hub' declared in qa.yaml apps: but not found in workspace",
            "error: app 'companion' declared in qa.yaml apps: but not found in workspace",
        ],
    )
    monkeypatch.setattr(
        "embry0.workflows.qa.orchestrator.load_provider",
        lambda name, root, config: fake_provider,
    )

    async def crash_subtask(*a, **kw):
        raise AssertionError("fan-out should not have happened")

    monkeypatch.setattr("embry0.workflows.qa.orchestrator_helpers.run_subtask", crash_subtask)

    state = {
        "job_id": "run-3",
        "repo": "org/repo",
        "branch_name": "main",
        "qa": {
            "qa_yaml_v2_raw": _QA_YAML_V2,
            "changed_files": [],
        },
    }
    config = {"configurable": {"qa_app_results_repo": AsyncMock()}}
    out = await qa_orchestrator_node(state, config)
    qa = out["qa"]
    assert qa["outcome"]["overall_status"] == "infra_error"
    assert len(qa["outcome"]["validation_errors"]) == 2
    assert qa["final_status"] == "failed"
    # Triage reads the summary, so it has to say what was wrong, not only that something was.
    assert "'hub' declared in qa.yaml" in qa["outcome"]["failure_summary"]
    assert qa["error_message"] == qa["outcome"]["failure_summary"]


@pytest.mark.asyncio
async def test_qa_orchestrator_short_circuits_on_init_failure(monkeypatch):
    """If init_orchestrator_node already wrote outcome=infra_error, the
    orchestrator passes it through unchanged."""
    state = {
        "job_id": "run-5",
        "repo": "org/repo",
        "branch_name": "main",
        "qa": {
            "outcome": {
                "overall_status": "infra_error",
                "apps_to_qa": [],
                "failure_summary": "bootstrap failed",
                "validation_errors": [],
                "validation_warnings": [],
            },
        },
    }
    out = await qa_orchestrator_node(state, {})
    assert out["qa"]["outcome"]["overall_status"] == "infra_error"


_QA_YAML_NEVER = """
version: 2
qa_required: never
workspace_provider:
  type: fake
defaults:
  mode: process
  sandbox_profile: slim
  ready_checks:
    - http: "http://localhost:3000"
apps:
  hub:
    boot_command: "x"
    frontend_url: "http://localhost:3000"
"""


@pytest.mark.asyncio
async def test_orchestrator_node_qa_required_never_short_circuits(monkeypatch):
    """qa_required: never short-circuits before workspace_provider load,
    returning overall_status=passed with no apps fanned out."""

    async def crash_subtask(*a, **kw):
        raise AssertionError("fan-out should not have happened when qa_required=never")

    monkeypatch.setattr("embry0.workflows.qa.orchestrator_helpers.run_subtask", crash_subtask)

    # load_provider should also never be called
    def crash_load_provider(*a, **kw):
        raise AssertionError("load_provider should not be called when qa_required=never")

    monkeypatch.setattr("embry0.workflows.qa.orchestrator.load_provider", crash_load_provider)

    from embry0.workflows.qa import orchestrator as orch

    events_out: list[dict] = []
    monkeypatch.setattr(orch, "get_stream_writer", lambda: events_out.append)

    state = {
        "job_id": "run-never",
        "repo": "org/repo",
        "branch_name": "main",
        "qa": {
            "qa_yaml_v2_raw": _QA_YAML_NEVER,
            "changed_files": ["apps/hub/app/page.tsx"],
        },
    }
    config = {"configurable": {"qa_app_results_repo": AsyncMock()}}
    out = await qa_orchestrator_node(state, config)

    qa = out["qa"]
    assert qa["outcome"]["overall_status"] == "passed"
    assert qa["apps_to_qa"] == []
    assert qa["per_app_results"] == []
    assert qa["final_status"] == "passed"
    assert any(e["type"] == "qa_apps_resolved" and e["apps"] == [] for e in events_out), (
        "qa_required: never left the stream silent"
    )


# ── B5: prebaked image tag flows through orchestrator → fan_out → run_subtask ─


_QA_YAML_WITH_CACHE = """
version: 2
workspace_provider:
  type: fake
defaults:
  mode: process
  sandbox_profile: slim
  ready_checks:
    - http: "http://localhost:3000"
cache:
  prebaked_image:
    enabled: true
apps:
  hub:
    boot_command: "x"
    frontend_url: "http://localhost:3000"
packages: {}
"""


@pytest.mark.asyncio
async def test_orchestrator_passes_image_tag_to_run_subtask_when_repo_configured(monkeypatch):
    """When qa_image_tags_repo is in configurable and cache.prebaked_image.enabled=True,
    the looked-up image_tag is forwarded to run_subtask via fan_out_subtasks."""
    from pathlib import Path

    from embry0.workflows.qa.subtask_result_schema import (
        CacheHits,
        SubTaskResult,
        SubTaskStatus,
    )
    from embry0.workspace_providers import (
        AffectedSet,
        WorkspaceApp,
    )
    from embry0.workspace_providers.fakes import FakeWorkspaceProvider

    fake_provider = FakeWorkspaceProvider(
        apps=[WorkspaceApp("hub", Path("apps/hub"), "@x/hub")],
        packages=[],
        affected_result=AffectedSet(
            directly_changed=frozenset({"@x/hub"}),
            cascade_closure=frozenset({"@x/hub"}),
            apps_to_qa=frozenset({"@x/hub"}),
        ),
    )
    monkeypatch.setattr(
        "embry0.workflows.qa.orchestrator.load_provider",
        lambda name, root, config: fake_provider,
    )

    # Fake image tags repo that returns a known tag.
    fake_image_repo = AsyncMock()

    class _FakeRow:
        # Shape of QAImageTagRow as selection reads it. No recorded base
        # digest (#334) = "unknown", which is still used.
        repo = "acme/hub"
        image_tag = "acme/hub:sha-deadbeef"
        base_image = None
        base_image_digest = None
        metadata = {"branch": "main"}

    fake_image_repo.get_active = AsyncMock(return_value=_FakeRow())

    # Capture kwargs passed to run_subtask.
    captured_kwargs: dict = {}

    async def spy_run_subtask(resolved, **kw):
        captured_kwargs.update(kw)
        return SubTaskResult(
            app_name=resolved.app_name,
            status=SubTaskStatus.PASSED,
            duration_ms=10,
            cache_hits=CacheHits(),
        )

    monkeypatch.setattr("embry0.workflows.qa.orchestrator_helpers.run_subtask", spy_run_subtask)

    state = {
        "job_id": "run-b5",
        "repo": "org/monorepo",
        "branch_name": "main",
        "qa": {
            "qa_yaml_v2_raw": _QA_YAML_WITH_CACHE,
            "changed_files": ["apps/hub/app/page.tsx"],
            "forge_default_branch": "main",
        },
    }
    config = {
        "configurable": {
            "qa_app_results_repo": AsyncMock(),
            "qa_image_tags_repo": fake_image_repo,
        }
    }

    out = await qa_orchestrator_node(state, config)

    assert out["qa"]["outcome"]["overall_status"] == "passed"
    assert captured_kwargs.get("prebaked_image_tag") == "acme/hub:sha-deadbeef"
    fake_image_repo.get_active.assert_awaited_once_with("org/monorepo")


def _fanout_harness(monkeypatch):
    """qa_orchestrator_node with one app and a run_subtask spy; returns the kwargs it was given."""
    from pathlib import Path

    from embry0.workflows.qa.subtask_result_schema import CacheHits, SubTaskResult, SubTaskStatus
    from embry0.workspace_providers import AffectedSet, WorkspaceApp
    from embry0.workspace_providers.fakes import FakeWorkspaceProvider

    provider = FakeWorkspaceProvider(
        apps=[WorkspaceApp("hub", Path("apps/hub"), "@x/hub")],
        packages=[],
        affected_result=AffectedSet(
            directly_changed=frozenset({"@x/hub"}),
            cascade_closure=frozenset({"@x/hub"}),
            apps_to_qa=frozenset({"@x/hub"}),
        ),
    )
    monkeypatch.setattr("embry0.workflows.qa.orchestrator.load_provider", lambda name, root, config: provider)
    captured: dict = {}

    async def spy(resolved, **kw):
        captured.update(kw)
        return SubTaskResult(
            app_name=resolved.app_name, status=SubTaskStatus.PASSED, duration_ms=1, cache_hits=CacheHits()
        )

    monkeypatch.setattr("embry0.workflows.qa.orchestrator_helpers.run_subtask", spy)
    return captured


@pytest.mark.asyncio
async def test_image_selection_uses_the_forge_default_branch_not_the_diff_base(monkeypatch):
    """The state's base_branch is a job override or preference; only the forge's default selects an image."""
    captured = _fanout_harness(monkeypatch)

    class _Row:
        repo = "org/monorepo"
        image_tag = "acme/hub:feature"
        base_image = None
        base_image_digest = None
        metadata = {"branch": "feature-x"}

    image_repo = AsyncMock()
    image_repo.get_active = AsyncMock(return_value=_Row())
    state = {
        "job_id": "run-img",
        "repo": "org/monorepo",
        "branch_name": "feature-x",
        "base_branch": "feature-x",
        "qa": {"qa_yaml_v2_raw": _QA_YAML_WITH_CACHE, "changed_files": [], "forge_default_branch": "main"},
    }
    config = {"configurable": {"qa_app_results_repo": AsyncMock(), "qa_image_tags_repo": image_repo}}

    await qa_orchestrator_node(state, config)

    assert captured.get("prebaked_image_tag") is None, (
        "an image baked from the job's base_branch override, not the forge's default branch, must not be selected"
    )


_QA_YAML_WITH_VOLUME = _QA_YAML_WITH_CACHE.replace(
    "cache:\n  prebaked_image:\n    enabled: true\n", "cache:\n  prebaked_image:\n    enabled: false\n"
)


def _volume_mgr(volumes: dict, seen: list | None = None):
    import json as _json

    from embry0.cache.volume_manager import SharedVolumeManager
    from embry0.execution.runtime import DockerRuntime

    async def run_cmd(cmd, timeout=None, **_kw):
        if seen is not None:
            seen.append(" ".join(cmd))
        if cmd[1:3] == ["volume", "ls"]:
            names = [a.split("=", 1)[1] for a in cmd if a.startswith("name=")]
            return "".join(f"{n}\n" for n in volumes if not names or any(f in n for f in names))
        if cmd[1:3] == ["volume", "inspect"]:
            return _json.dumps([{"Name": n, "Labels": volumes[n], "CreatedAt": None} for n in cmd[3:] if n in volumes])
        raise AssertionError(f"the fan-out may only read volumes: {cmd}")

    docker = MagicMock()
    docker._build_base_cmd = lambda: ["docker"]
    docker.run_cmd = AsyncMock(side_effect=run_cmd)
    return SharedVolumeManager(runtime=DockerRuntime(docker), state_repo=AsyncMock(), instance_id="inst-1")


@pytest.mark.parametrize(
    ("in_state", "present", "mounted"),
    [
        pytest.param("per-repo", True, True, id="this-release-per-repo"),
        pytest.param("per-repo", False, False, id="gone"),
        pytest.param("older-name", True, False, id="checkpoint-from-an-older-release"),
    ],
)
@pytest.mark.asyncio
async def test_the_fan_out_mounts_only_a_volume_that_passes_its_check(monkeypatch, in_state, present, mounted):
    import hashlib

    from embry0.cache.volume_ownership import volume_labels

    captured = _fanout_harness(monkeypatch)
    current = "embry0-qa-vol-per-repo-" + hashlib.sha256(b"inst-1\x00org/monorepo").hexdigest()
    name = current if in_state == "per-repo" else "embry0-qa-vol-org-monorepo"
    volumes = {name: volume_labels("per-repo", "org/monorepo", instance_id="inst-1")} if present else {}
    state = {
        "job_id": "run-vol",
        "repo": "org/monorepo",
        "branch_name": "main",
        "qa": {"qa_yaml_v2_raw": _QA_YAML_WITH_VOLUME, "changed_files": [], "shared_volume_name": name},
    }
    seen: list[str] = []
    config = {
        "configurable": {"qa_app_results_repo": AsyncMock(), "qa_shared_volume_manager": _volume_mgr(volumes, seen)}
    }

    await qa_orchestrator_node(state, config)

    if mounted:
        assert any(c.startswith(f"docker volume inspect {name}") for c in seen), (
            "the fan-out must read the volume's labels before handing it to the sub-tasks"
        )
    want = name if mounted else None
    assert captured.get("shared_volume_name") == want, (
        f"{in_state} present={present}: the fan-out handed the sub-tasks {captured.get('shared_volume_name')!r}, "
        f"expected {want!r}"
    )


# ── E1: cache flag gating ────────────────────────────────────────────────────

_QA_YAML_CACHE_DISABLED = """
version: 2
workspace_provider:
  type: fake
defaults:
  mode: process
  sandbox_profile: slim
  ready_checks:
    - http: "http://localhost:3000"
cache:
  prebaked_image:
    enabled: false
  shared_volume:
    enabled: false
  turbo_remote:
    enabled: false
apps:
  hub:
    boot_command: "x"
    frontend_url: "http://localhost:3000"
packages: {}
"""

_QA_YAML_CACHE_ENABLED = """
version: 2
workspace_provider:
  type: fake
defaults:
  mode: process
  sandbox_profile: slim
  ready_checks:
    - http: "http://localhost:3000"
cache:
  prebaked_image:
    enabled: true
  shared_volume:
    enabled: true
    scope: per-job
  turbo_remote:
    enabled: true
apps:
  hub:
    boot_command: "x"
    frontend_url: "http://localhost:3000"
packages: {}
"""


@pytest.mark.asyncio
async def test_orchestrator_skips_image_lookup_when_disabled(monkeypatch):
    """image_repo.get_active must NOT be called when cache.prebaked_image.enabled=False."""
    from pathlib import Path

    from embry0.workflows.qa.subtask_result_schema import (
        CacheHits,
        SubTaskResult,
        SubTaskStatus,
    )
    from embry0.workspace_providers import AffectedSet, WorkspaceApp
    from embry0.workspace_providers.fakes import FakeWorkspaceProvider

    fake_provider = FakeWorkspaceProvider(
        apps=[WorkspaceApp("hub", Path("apps/hub"), "@x/hub")],
        packages=[],
        affected_result=AffectedSet(
            directly_changed=frozenset({"@x/hub"}),
            cascade_closure=frozenset({"@x/hub"}),
            apps_to_qa=frozenset({"@x/hub"}),
        ),
    )
    monkeypatch.setattr(
        "embry0.workflows.qa.orchestrator.load_provider",
        lambda name, root, config: fake_provider,
    )

    fake_image_repo = AsyncMock()
    fake_image_repo.get_active = AsyncMock(return_value=None)

    async def fake_run_subtask(resolved, **kw):
        return SubTaskResult(
            app_name=resolved.app_name,
            status=SubTaskStatus.PASSED,
            duration_ms=10,
            cache_hits=CacheHits(),
        )

    monkeypatch.setattr("embry0.workflows.qa.orchestrator_helpers.run_subtask", fake_run_subtask)

    state = {
        "job_id": "run-e1-image",
        "repo": "org/repo",
        "branch_name": "main",
        "qa": {
            "qa_yaml_v2_raw": _QA_YAML_CACHE_DISABLED,
            "changed_files": ["apps/hub/app/page.tsx"],
        },
    }
    config = {
        "configurable": {
            "qa_app_results_repo": AsyncMock(),
            "qa_image_tags_repo": fake_image_repo,
        }
    }

    out = await qa_orchestrator_node(state, config)
    assert out["qa"]["outcome"]["overall_status"] == "passed"
    # get_active must never be called when prebaked_image.enabled=False
    fake_image_repo.get_active.assert_not_awaited()


#: The QA config above with the shared volume turned on and nothing else changed.
_QA_YAML_SHARED_VOLUME_ON = _QA_YAML_CACHE_DISABLED.replace(
    "  shared_volume:\n    enabled: false\n", "  shared_volume:\n    enabled: true\n    scope: per-job\n"
)


async def _init_with_shared_volume(monkeypatch, tmp_path, qa_yaml: str) -> tuple[dict, list[dict], AsyncMock]:
    """``init_orchestrator_node`` on ``qa_yaml``, stored as the repository's QA config, with a lockfile in the workspace
    and a volume manager to hand out a volume: all a run needs to warm a shared volume but the setting. Answers the
    node's output, the keyword arguments of each call to the warmer, and the volume manager."""
    from types import SimpleNamespace

    warmed: list[dict] = []

    async def fake_warm(**kwargs):
        warmed.append(kwargs)
        return "warmed"

    monkeypatch.setattr("embry0.cache.volume_warmer.warm_shared_volume", fake_warm)
    monkeypatch.setattr(
        "embry0.workflows.qa.orchestrator._staging_dir_for", lambda job_id: tmp_path / f"embry0-workspace-{job_id}"
    )

    class _Sb:
        async def create(self, job_id, profile, env, repo=None, forge="github", **_kw):
            return f"sb-{job_id}", "tok-" + "A" * 40

        async def destroy(self, cid):
            return None

    class _Profiles:
        async def get(self, name):
            return {"name": "slim"}

    class _Docker:
        def _build_base_cmd(self):
            return ["docker"]

        def build_exec_cmd(self, cid, cmd, **_kw):
            return ["docker", "exec", cid, *cmd]

        async def run_cmd(self, cmd, timeout=None, **_kw):
            joined = " ".join(cmd)
            if "rev-parse HEAD" in joined:
                return "abc123\n"
            if "package-lock.json" in joined:
                return '{"lockfileVersion": 3}'
            return ""

    volume_mgr = AsyncMock()
    volume_mgr.ensure.return_value = SimpleNamespace(
        name="qa-vol-run-e1-volume", scope=SimpleNamespace(value="per-job"), scope_key="run-e1-volume"
    )
    config = {
        "configurable": {
            "docker": _Docker(),
            "sandbox_manager": _Sb(),
            "profiles_repo": _Profiles(),
            "qa_configs_repo": _FakeQAConfigs({"org/repo": qa_yaml}),
            "qa_shared_volume_manager": volume_mgr,
            "qa_volume_state_repo": AsyncMock(),
        }
    }
    state = {"job_id": "run-e1-volume", "repo": "org/repo", "branch_name": "main", "qa": {}}
    return await init_orchestrator_node(state, config), warmed, volume_mgr


@pytest.mark.asyncio
async def test_orchestrator_skips_warmer_when_volume_disabled(monkeypatch, tmp_path):
    """warm_shared_volume must NOT be called when cache.shared_volume.enabled=False, on a run that reads that setting:
    its stored QA config loaded and its lockfile read (#381)."""
    out, warmed, volume_mgr = await _init_with_shared_volume(monkeypatch, tmp_path, _QA_YAML_CACHE_DISABLED)
    parsed = out["qa"].get("qa_yaml_v2_parsed") or {}
    assert parsed.get("cache", {}).get("shared_volume", {}).get("enabled") is False, (
        f"init stopped before it read the shared volume's setting: {out['qa'].get('outcome')}"
    )
    assert warmed == [], "warm_shared_volume should not have been called"
    assert (volume_mgr.ensure.await_count, volume_mgr.recreate.await_count) == (0, 0), (
        "a shared volume was created or recreated with the setting off"
    )
    # shared_volume_name must NOT be set when enabled=False
    assert out["qa"].get("shared_volume_name") is None, "the run took a shared volume with the setting off"


@pytest.mark.asyncio
async def test_orchestrator_warms_the_volume_when_enabled(monkeypatch, tmp_path):
    """The same run with only the setting on warms the volume: the run above reaches the warmer but for the setting."""
    out, warmed, volume_mgr = await _init_with_shared_volume(monkeypatch, tmp_path, _QA_YAML_SHARED_VOLUME_ON)
    assert [call["volume_name"] for call in warmed] == ["qa-vol-run-e1-volume"], (
        f"the run warmed no shared volume with it on: {out['qa'].get('outcome')}"
    )
    assert out["qa"]["shared_volume_name"] == "qa-vol-run-e1-volume"
    assert volume_mgr.ensure.await_count == 1, "the run did not ask the volume manager for its volume"


@pytest.mark.asyncio
async def test_orchestrator_skips_turbo_when_disabled(monkeypatch):
    """turbo_remote_enabled=False must reach run_subtask when cache.turbo_remote.enabled=False."""
    from pathlib import Path

    from embry0.workflows.qa.subtask_result_schema import (
        CacheHits,
        SubTaskResult,
        SubTaskStatus,
    )
    from embry0.workspace_providers import AffectedSet, WorkspaceApp
    from embry0.workspace_providers.fakes import FakeWorkspaceProvider

    fake_provider = FakeWorkspaceProvider(
        apps=[WorkspaceApp("hub", Path("apps/hub"), "@x/hub")],
        packages=[],
        affected_result=AffectedSet(
            directly_changed=frozenset({"@x/hub"}),
            cascade_closure=frozenset({"@x/hub"}),
            apps_to_qa=frozenset({"@x/hub"}),
        ),
    )
    monkeypatch.setattr(
        "embry0.workflows.qa.orchestrator.load_provider",
        lambda name, root, config: fake_provider,
    )

    captured_kwargs: dict = {}

    async def spy_run_subtask(resolved, **kw):
        captured_kwargs.update(kw)
        return SubTaskResult(
            app_name=resolved.app_name,
            status=SubTaskStatus.PASSED,
            duration_ms=10,
            cache_hits=CacheHits(),
        )

    monkeypatch.setattr("embry0.workflows.qa.orchestrator_helpers.run_subtask", spy_run_subtask)

    state = {
        "job_id": "run-e1-turbo",
        "repo": "org/repo",
        "branch_name": "main",
        "qa": {
            "qa_yaml_v2_raw": _QA_YAML_CACHE_DISABLED,
            "changed_files": ["apps/hub/app/page.tsx"],
        },
    }
    config = {"configurable": {"qa_app_results_repo": AsyncMock()}}

    out = await qa_orchestrator_node(state, config)
    assert out["qa"]["outcome"]["overall_status"] == "passed"
    # turbo_remote_enabled=False must be forwarded to run_subtask
    assert captured_kwargs.get("turbo_remote_enabled") is False


# ── C2: init_orchestrator_node populates changed_files + repo_root ──────────


_MIN_QA_YAML_V2 = """
version: 2
workspace_provider:
  type: npm-workspaces-turbo
  config:
    affected_filter: "[origin/${base_branch}]"
defaults:
  mode: process
  sandbox_profile: slim
  ready_checks:
    - http: "http://localhost:3000"
parallelism:
  max_concurrent_apps: 2
apps:
  hub:
    boot_command: "echo started"
    frontend_url: "http://localhost:3000"
"""


@pytest.mark.asyncio
async def test_init_orchestrator_populates_changed_files_and_repo_root(tmp_path, monkeypatch):
    """The bootstrap sandbox runs git diff + finds + cats package.jsons; the
    orchestrator stashes the staging dir on state['repo_root'] and the diff
    on state['qa']['changed_files']."""
    from embry0.workflows.qa.orchestrator import init_orchestrator_node

    # Stub docker.run_cmd to dispatch by command shape.
    async def fake_run(cmd, timeout=60, **_kw):
        s = " ".join(cmd)
        if "git fetch" in s:
            return ""
        if "diff --no-ext-diff --no-textconv --name-only" in s:
            return "apps/hub/app/page.tsx\npackages/auth/src/index.ts\n"
        if "find /workspace" in s:
            return "/workspace/package.json\n/workspace/apps/hub/package.json\n"
        if "cat /workspace/package.json" in s and "lock" not in s:
            return '{"name": "root", "workspaces": ["apps/*"]}'
        if "cat /workspace/apps/hub/package.json" in s:
            return '{"name": "@toy/hub"}'
        if "cat /workspace/.embry0/qa.yaml" in s:
            return _MIN_QA_YAML_V2
        if "cat /workspace/package-lock.json" in s:
            return '{"lockfileVersion": 3}'
        if "git rev-parse HEAD" in s:
            return "abc123\n"
        return ""

    docker = AsyncMock()
    docker.run_cmd = fake_run
    docker.build_exec_cmd = lambda c, cmd, **_kw: ["docker", "exec", c, *cmd]
    docker._build_base_cmd = lambda: ["docker"]

    # Stub sandbox manager.
    sandbox_mgr = AsyncMock()
    sandbox_mgr.create = AsyncMock(return_value=("bootstrap-c", "tok"))
    sandbox_mgr.destroy = AsyncMock(return_value=None)
    sandbox_mgr.last_forge_credential = MagicMock(return_value=None)

    # Stub profiles repo.
    profiles_repo = AsyncMock()
    profiles_repo.get = AsyncMock(return_value={"name": "slim"})

    # Force staging into tmp_path so the test doesn't write to /tmp.
    monkeypatch.setattr(
        "embry0.workflows.qa.orchestrator._staging_dir_for",
        lambda job_id: tmp_path / f"embry0-workspace-{job_id}",
    )

    state = {
        "job_id": "job-1",
        "repo": "org/repo",
        "branch_name": "feature/x",
        "base_branch": "main",
    }
    config = {
        "configurable": {
            "docker": docker,
            "sandbox_manager": sandbox_mgr,
            "profiles_repo": profiles_repo,
            "qa_configs_repo": _FakeQAConfigs({"org/repo": _MIN_QA_YAML_V2}),
        }
    }

    out = await init_orchestrator_node(state, config)
    qa = out["qa"]

    # changed_files populated.
    assert qa["changed_files"] == ["apps/hub/app/page.tsx", "packages/auth/src/index.ts"]
    # repo_root set to the local staging dir (so provider.affected can read).
    assert out["repo_root"] == str(tmp_path / "embry0-workspace-job-1")
    # Staged files exist.
    assert (tmp_path / "embry0-workspace-job-1" / "package.json").is_file()
    assert (tmp_path / "embry0-workspace-job-1" / "apps" / "hub" / "package.json").is_file()
    assert out["qa"].get("forge") == "github", "init_orchestrator did not publish the forge for the report node"


# ---------------------------------------------------------------------------
# Phase 5C: qa_orchestrator_node publishes "done" to QAEventBus when wired.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_qa_orchestrator_publishes_done_event_on_success(monkeypatch):
    """After a happy-path run, the orchestrator publishes a single ``done``
    event with type/run_id/overall_status to the QA event bus so the SSE
    route can close the stream."""
    from unittest.mock import MagicMock

    from embry0.qa.event_bus import QAEventBus
    from embry0.workflows.qa.orchestrator import qa_orchestrator_node
    from embry0.workflows.qa.subtask_result_schema import (
        CacheHits,
        SubTaskResult,
        SubTaskStatus,
    )

    fake_provider = FakeWorkspaceProvider(
        apps=[WorkspaceApp("hub", Path("apps/hub"), "@x/hub")],
        packages=[],
        affected_result=AffectedSet(
            directly_changed=frozenset({"@x/hub"}),
            cascade_closure=frozenset({"@x/hub"}),
            apps_to_qa=frozenset({"@x/hub"}),
        ),
    )
    monkeypatch.setattr(
        "embry0.workflows.qa.orchestrator.load_provider",
        lambda name, root, config: fake_provider,
    )

    async def fake_run_subtask(resolved, **kw):
        return SubTaskResult(
            app_name=resolved.app_name,
            status=SubTaskStatus.PASSED,
            duration_ms=10,
            cache_hits=CacheHits(),
        )

    monkeypatch.setattr("embry0.workflows.qa.orchestrator_helpers.run_subtask", fake_run_subtask)

    bus = MagicMock(spec=QAEventBus)
    bus.publish = AsyncMock()

    state = {
        "job_id": "RUN-DONE-1",
        "repo": "org/repo",
        "branch_name": "main",
        "qa": {
            "qa_yaml_v2_raw": _QA_YAML,
            "changed_files": ["apps/hub/app/page.tsx"],
        },
    }
    config = {"configurable": {"qa_event_bus": bus}}

    await qa_orchestrator_node(state, config)

    # The bus now also carries per-app "running" subtask_status events (QA
    # live streaming) — assert on the run-level "done" specifically.
    published = [call.args for call in bus.publish.await_args_list]
    assert all(args[0] == "RUN-DONE-1" for args in published)
    running = [e for _rid, e in published if e["type"] == "subtask_status" and e["status"] == "running"]
    assert [e["app"] for e in running] == ["hub"]
    done_events = [e for _rid, e in published if e["type"] == "done"]
    assert len(done_events) == 1
    assert done_events[0]["run_id"] == "RUN-DONE-1"
    assert done_events[0]["overall_status"] == "passed"


@pytest.mark.asyncio
async def test_qa_orchestrator_publishes_done_on_init_failure_pass_through():
    """Even on the early-return ``existing_outcome=infra_error`` path, the
    orchestrator still publishes ``done`` so the SSE route closes the stream."""
    from unittest.mock import MagicMock

    from embry0.qa.event_bus import QAEventBus
    from embry0.workflows.qa.orchestrator import qa_orchestrator_node

    bus = MagicMock(spec=QAEventBus)
    bus.publish = AsyncMock()

    state = {
        "job_id": "RUN-INFRA-1",
        "repo": "org/repo",
        "branch_name": "main",
        "qa": {
            "outcome": {
                "overall_status": "infra_error",
                "apps_to_qa": [],
                "failure_summary": "bootstrap failed",
                "validation_errors": [],
                "validation_warnings": [],
            },
        },
    }
    config = {"configurable": {"qa_event_bus": bus}}

    await qa_orchestrator_node(state, config)

    bus.publish.assert_awaited_once()
    args, _kwargs = bus.publish.await_args
    event = args[1]
    assert event["type"] == "done"
    assert event["run_id"] == "RUN-INFRA-1"
    assert event["overall_status"] == "infra_error"


@pytest.mark.asyncio
async def test_qa_orchestrator_skips_publish_when_no_event_bus():
    """No bus wired → no publish; existing tests continue to pass."""
    from embry0.workflows.qa.orchestrator import qa_orchestrator_node

    state = {
        "job_id": "RUN-NO-BUS",
        "repo": "org/repo",
        "branch_name": "main",
        "qa": {
            "outcome": {
                "overall_status": "infra_error",
                "apps_to_qa": [],
                "failure_summary": "bootstrap failed",
                "validation_errors": [],
                "validation_warnings": [],
            },
        },
    }
    out = await qa_orchestrator_node(state, {})
    # The function still returns the same shape — just no SSE publish.
    assert out["qa"]["outcome"]["overall_status"] == "infra_error"


# ─── Phase 5D: qa_run_metadata persistence ───────────────────────────────────


@pytest.mark.asyncio
async def test_orchestrator_persists_run_metadata_after_resolution(monkeypatch):
    """qa_orchestrator_node upserts qa_run_metadata once `apps` is resolved.

    The row captures the affected-set decision: which apps ran, which were
    skipped, the changed_files that drove selection, the diff base, and
    whether force_all_apps was active.
    """
    from pathlib import Path

    from embry0.workflows.qa.subtask_result_schema import (
        CacheHits,
        SubTaskResult,
        SubTaskStatus,
    )
    from embry0.workspace_providers import AffectedSet, WorkspaceApp
    from embry0.workspace_providers.fakes import FakeWorkspaceProvider

    fake_provider = FakeWorkspaceProvider(
        apps=[
            WorkspaceApp("hub", Path("apps/hub"), "@x/hub"),
            WorkspaceApp("companion", Path("apps/companion"), "@x/companion"),
        ],
        packages=[],
        # Only @x/hub is affected — companion should land in apps_skipped.
        affected_result=AffectedSet(
            directly_changed=frozenset({"@x/hub"}),
            cascade_closure=frozenset({"@x/hub"}),
            apps_to_qa=frozenset({"@x/hub"}),
        ),
    )
    monkeypatch.setattr(
        "embry0.workflows.qa.orchestrator.load_provider",
        lambda name, root, config: fake_provider,
    )

    async def fake_run_subtask(resolved, **kw):
        return SubTaskResult(
            app_name=resolved.app_name,
            status=SubTaskStatus.PASSED,
            duration_ms=10,
            cache_hits=CacheHits(),
        )

    monkeypatch.setattr("embry0.workflows.qa.orchestrator_helpers.run_subtask", fake_run_subtask)

    qa_app_results_repo = AsyncMock()
    qa_app_results_repo.upsert_with_boot_phase = AsyncMock()
    md_repo = AsyncMock()
    md_repo.upsert = AsyncMock()

    state = {
        "job_id": "run-md-1",
        "repo": "org/repo",
        "branch_name": "feature/x",
        "base_branch": "main",
        "qa": {
            "qa_yaml_v2_raw": _QA_YAML_V2,
            "changed_files": ["apps/hub/app/page.tsx"],
            # Phase 5F: init_orchestrator_node stashes head_sha here when it
            # clones the workspace; pre-seed it for tests that inject raw yaml
            # without going through init.
            "head_sha": "deadbeef00112233",
        },
    }
    config = {
        "configurable": {
            "qa_app_results_repo": qa_app_results_repo,
            "qa_run_metadata_repo": md_repo,
        }
    }

    out = await qa_orchestrator_node(state, config)
    assert out["qa"]["apps_to_qa"] == ["hub"]

    # Exactly one upsert, with the expected affected-set shape.
    md_repo.upsert.assert_awaited_once()
    kwargs = md_repo.upsert.await_args.kwargs
    assert kwargs["job_id"] == "run-md-1"
    assert kwargs["apps_to_qa"] == ["hub"]
    assert kwargs["apps_skipped"] == ["companion"]
    assert kwargs["force_all_apps"] is False
    assert kwargs["changed_files"] == ["apps/hub/app/page.tsx"]
    assert kwargs["base_branch"] == "main"
    assert kwargs["dep_graph"] == []
    # Phase 5F: head_sha is forwarded to the upsert so flake-heatmap can
    # group consecutive runs on the same workspace head.
    assert kwargs["head_sha"] == "deadbeef00112233"


@pytest.mark.asyncio
async def test_orchestrator_persists_run_metadata_with_force_all_apps(monkeypatch):
    """When force_all_apps is set, every declared app runs and apps_skipped
    is empty. The diff path is bypassed, so changed_files may be empty.
    """
    from pathlib import Path

    from embry0.workflows.qa.subtask_result_schema import (
        CacheHits,
        SubTaskResult,
        SubTaskStatus,
    )
    from embry0.workspace_providers import AffectedSet, WorkspaceApp
    from embry0.workspace_providers.fakes import FakeWorkspaceProvider

    fake_provider = FakeWorkspaceProvider(
        apps=[
            WorkspaceApp("hub", Path("apps/hub"), "@x/hub"),
            WorkspaceApp("companion", Path("apps/companion"), "@x/companion"),
        ],
        packages=[],
        affected_result=AffectedSet(frozenset(), frozenset(), frozenset()),
    )
    monkeypatch.setattr(
        "embry0.workflows.qa.orchestrator.load_provider",
        lambda name, root, config: fake_provider,
    )

    async def fake_run_subtask(resolved, **kw):
        return SubTaskResult(
            app_name=resolved.app_name,
            status=SubTaskStatus.PASSED,
            duration_ms=1,
            cache_hits=CacheHits(),
        )

    monkeypatch.setattr("embry0.workflows.qa.orchestrator_helpers.run_subtask", fake_run_subtask)

    qa_app_results_repo = AsyncMock()
    qa_app_results_repo.upsert_with_boot_phase = AsyncMock()
    md_repo = AsyncMock()
    md_repo.upsert = AsyncMock()

    state = {
        "job_id": "run-md-force",
        "repo": "org/repo",
        "branch_name": "main",
        "base_branch": "main",
        "qa": {
            "qa_yaml_v2_raw": _QA_YAML_V2,
            "changed_files": [],
            "force_all_apps": True,
        },
    }
    config = {
        "configurable": {
            "qa_app_results_repo": qa_app_results_repo,
            "qa_run_metadata_repo": md_repo,
        }
    }

    out = await qa_orchestrator_node(state, config)
    assert sorted(out["qa"]["apps_to_qa"]) == ["companion", "hub"]

    md_repo.upsert.assert_awaited_once()
    kwargs = md_repo.upsert.await_args.kwargs
    assert kwargs["force_all_apps"] is True
    assert sorted(kwargs["apps_to_qa"]) == ["companion", "hub"]
    assert kwargs["apps_skipped"] == []
    assert kwargs["changed_files"] == []
    assert kwargs["base_branch"] == "main"


@pytest.mark.asyncio
async def test_orchestrator_metadata_persist_failure_does_not_break_run(monkeypatch):
    """Persistence is best-effort. If qa_run_metadata.upsert raises, the run
    still finishes through fan-out and produces an outcome.
    """
    from pathlib import Path

    from embry0.workflows.qa.subtask_result_schema import (
        CacheHits,
        SubTaskResult,
        SubTaskStatus,
    )
    from embry0.workspace_providers import AffectedSet, WorkspaceApp
    from embry0.workspace_providers.fakes import FakeWorkspaceProvider

    fake_provider = FakeWorkspaceProvider(
        apps=[WorkspaceApp("hub", Path("apps/hub"), "@x/hub")],
        packages=[],
        affected_result=AffectedSet(
            frozenset({"@x/hub"}),
            frozenset({"@x/hub"}),
            frozenset({"@x/hub"}),
        ),
    )
    monkeypatch.setattr(
        "embry0.workflows.qa.orchestrator.load_provider",
        lambda name, root, config: fake_provider,
    )

    async def fake_run_subtask(resolved, **kw):
        return SubTaskResult(
            app_name=resolved.app_name,
            status=SubTaskStatus.PASSED,
            duration_ms=1,
            cache_hits=CacheHits(),
        )

    monkeypatch.setattr("embry0.workflows.qa.orchestrator_helpers.run_subtask", fake_run_subtask)

    qa_app_results_repo = AsyncMock()
    qa_app_results_repo.upsert_with_boot_phase = AsyncMock()
    md_repo = AsyncMock()
    md_repo.upsert = AsyncMock(side_effect=RuntimeError("db down"))

    state = {
        "job_id": "run-md-fail",
        "repo": "org/repo",
        "branch_name": "feature/x",
        "base_branch": "main",
        "qa": {
            "qa_yaml_v2_raw": _QA_YAML_V2,
            "changed_files": ["apps/hub/app/page.tsx"],
        },
    }
    config = {
        "configurable": {
            "qa_app_results_repo": qa_app_results_repo,
            "qa_run_metadata_repo": md_repo,
        }
    }

    out = await qa_orchestrator_node(state, config)
    # Run completed despite the persist failure.
    assert out["qa"]["outcome"]["overall_status"] == "passed"
    md_repo.upsert.assert_awaited_once()


@pytest.mark.asyncio
async def test_orchestrator_no_metadata_repo_does_nothing(monkeypatch):
    """Absent qa_run_metadata_repo (older callers / unit tests) is a no-op.
    The run still proceeds normally.
    """
    from pathlib import Path

    from embry0.workflows.qa.subtask_result_schema import (
        CacheHits,
        SubTaskResult,
        SubTaskStatus,
    )
    from embry0.workspace_providers import AffectedSet, WorkspaceApp
    from embry0.workspace_providers.fakes import FakeWorkspaceProvider

    fake_provider = FakeWorkspaceProvider(
        apps=[WorkspaceApp("hub", Path("apps/hub"), "@x/hub")],
        packages=[],
        affected_result=AffectedSet(
            frozenset({"@x/hub"}),
            frozenset({"@x/hub"}),
            frozenset({"@x/hub"}),
        ),
    )
    monkeypatch.setattr(
        "embry0.workflows.qa.orchestrator.load_provider",
        lambda name, root, config: fake_provider,
    )

    async def fake_run_subtask(resolved, **kw):
        return SubTaskResult(
            app_name=resolved.app_name,
            status=SubTaskStatus.PASSED,
            duration_ms=1,
            cache_hits=CacheHits(),
        )

    monkeypatch.setattr("embry0.workflows.qa.orchestrator_helpers.run_subtask", fake_run_subtask)

    qa_app_results_repo = AsyncMock()
    qa_app_results_repo.upsert_with_boot_phase = AsyncMock()

    state = {
        "job_id": "run-md-none",
        "repo": "org/repo",
        "branch_name": "feature/x",
        "base_branch": "main",
        "qa": {
            "qa_yaml_v2_raw": _QA_YAML_V2,
            "changed_files": ["apps/hub/app/page.tsx"],
        },
    }
    # No qa_run_metadata_repo in configurable — must not raise.
    config = {"configurable": {"qa_app_results_repo": qa_app_results_repo}}

    out = await qa_orchestrator_node(state, config)
    assert out["qa"]["outcome"]["overall_status"] == "passed"


# -------- target: deployed (EMB-27) --------

_QA_YAML_ALL_DEPLOYED = """
version: 2
qa_required: always
defaults:
  sandbox_profile: qa-external
apps:
  web:
    target: deployed
    frontend_url: "http://app.internal.example:8080/"
    ready_checks:
      - http: "http://app.internal.example:8080/health"
        expect_status: [200, 302]
"""


@pytest.mark.asyncio
async def test_orchestrator_all_deployed_runs_without_provider(monkeypatch):
    """No workspace_provider at all: the orchestrator must not try to load
    one and must fan out every declared deployed app."""
    from embry0.workflows.qa.subtask_result_schema import (
        CacheHits,
        SubTaskResult,
        SubTaskStatus,
    )

    def _boom(name, root, config):
        raise AssertionError("load_provider must not be called for all-deployed configs")

    monkeypatch.setattr("embry0.workflows.qa.orchestrator.load_provider", _boom)

    async def fake_run_subtask(resolved, **kw):
        assert resolved.target == "deployed"
        assert resolved.boot_command is None
        return SubTaskResult(
            app_name=resolved.app_name,
            status=SubTaskStatus.PASSED,
            duration_ms=10,
            cache_hits=CacheHits(),
        )

    monkeypatch.setattr("embry0.workflows.qa.orchestrator_helpers.run_subtask", fake_run_subtask)

    state = {
        "job_id": "22222222-2222-2222-2222-222222222222",
        "repo": "org/deployed-repo",
        "branch_name": "main",
        "qa": {"qa_yaml_v2_raw": _QA_YAML_ALL_DEPLOYED, "changed_files": []},
    }
    out = await qa_orchestrator_node(state, {"configurable": {}})
    qa = out["qa"]
    assert qa["apps_to_qa"] == ["web"]
    assert qa["outcome"]["overall_status"] == "passed"
    assert qa["final_status"] == "passed"


@pytest.mark.asyncio
async def test_orchestrator_mixed_deployed_always_included_in_affected_run(monkeypatch):
    """qa_required: auto — managed apps follow the affected-set; deployed
    apps are unioned in unconditionally."""
    from pathlib import Path

    from embry0.workflows.qa.subtask_result_schema import (
        CacheHits,
        SubTaskResult,
        SubTaskStatus,
    )
    from embry0.workspace_providers import AffectedSet, WorkspaceApp
    from embry0.workspace_providers.fakes import FakeWorkspaceProvider

    # Insert the deployed app under apps: (NOT appended at the end, which
    # would nest it under the trailing packages: block).
    mixed_yaml = _QA_YAML_V2.replace(
        "packages:",
        """  live:
    target: deployed
    frontend_url: "http://app.internal.example:8080/"
    ready_checks:
      - http: "http://app.internal.example:8080/health"
packages:""",
    )

    # Only hub is affected; companion (managed) should be skipped; live
    # (deployed) must run regardless.
    fake_provider = FakeWorkspaceProvider(
        apps=[
            WorkspaceApp("hub", Path("apps/hub"), "@x/hub"),
            WorkspaceApp("companion", Path("apps/companion"), "@x/companion"),
        ],
        packages=[],
        affected_result=AffectedSet(
            directly_changed=frozenset({"@x/hub"}),
            cascade_closure=frozenset({"@x/hub"}),
            apps_to_qa=frozenset({"@x/hub"}),
        ),
    )
    validated_names: list[list[str]] = []
    original_validate = fake_provider.validate

    def _spy_validate(app_names):
        validated_names.append(list(app_names))
        return original_validate(app_names)

    fake_provider.validate = _spy_validate
    monkeypatch.setattr(
        "embry0.workflows.qa.orchestrator.load_provider",
        lambda name, root, config: fake_provider,
    )

    async def fake_run_subtask(resolved, **kw):
        return SubTaskResult(
            app_name=resolved.app_name,
            status=SubTaskStatus.PASSED,
            duration_ms=10,
            cache_hits=CacheHits(),
        )

    monkeypatch.setattr("embry0.workflows.qa.orchestrator_helpers.run_subtask", fake_run_subtask)

    state = {
        "job_id": "33333333-3333-3333-3333-333333333333",
        "repo": "org/mixed-repo",
        "branch_name": "main",
        "qa": {"qa_yaml_v2_raw": mixed_yaml, "changed_files": ["apps/hub/app/page.tsx"]},
    }
    out = await qa_orchestrator_node(state, {"configurable": {}})
    qa = out["qa"]
    assert sorted(qa["apps_to_qa"]) == ["hub", "live"]
    # The provider was only asked to validate MANAGED apps — the deployed
    # app is not a workspace package and must not be rejected by it.
    assert validated_names and all("live" not in names for names in validated_names)
    assert qa["final_status"] == "passed"


@pytest.mark.asyncio
async def test_orchestrator_node_job_level_criteria_override_replaces_resolved(monkeypatch):
    """A non-empty QAJobOverrides.acceptance_criteria (stashed by
    issue_executor at qa["acceptance_criteria"]) must replace every app's
    resolved criteria for the run; empty/absent leaves qa.yaml's resolution
    untouched."""
    from pathlib import Path

    from embry0.workflows.qa.subtask_result_schema import (
        CacheHits,
        SubTaskResult,
        SubTaskStatus,
    )
    from embry0.workspace_providers import AffectedSet, WorkspaceApp
    from embry0.workspace_providers.fakes import FakeWorkspaceProvider

    fake_provider = FakeWorkspaceProvider(
        apps=[WorkspaceApp("hub", Path("apps/hub"), "@x/hub")],
        packages=[],
        affected_result=AffectedSet(
            directly_changed=frozenset({"@x/hub"}),
            cascade_closure=frozenset({"@x/hub"}),
            apps_to_qa=frozenset({"@x/hub"}),
        ),
    )
    monkeypatch.setattr(
        "embry0.workflows.qa.orchestrator.load_provider",
        lambda name, root, config: fake_provider,
    )

    seen_criteria: list[list[str]] = []

    async def fake_run_subtask(resolved, **kw):
        seen_criteria.append(list(resolved.acceptance_criteria))
        return SubTaskResult(
            app_name=resolved.app_name,
            status=SubTaskStatus.PASSED,
            duration_ms=10,
            cache_hits=CacheHits(),
        )

    monkeypatch.setattr("embry0.workflows.qa.orchestrator_helpers.run_subtask", fake_run_subtask)

    override = ["only criterion: page loads"]
    state = {
        "job_id": "22222222-2222-2222-2222-222222222222",
        "repo": "org/repo",
        "branch_name": "main",
        "qa": {
            "qa_yaml_v2_raw": _QA_YAML_V2,
            "changed_files": ["apps/hub/app/page.tsx"],
            "acceptance_criteria": override,
        },
    }
    out = await qa_orchestrator_node(state, {"configurable": {}})
    assert out["qa"]["final_status"] == "passed"
    assert seen_criteria == [override]

    # Control: without the override the resolved criteria come from qa.yaml
    # (empty template in this fixture).
    seen_criteria.clear()
    state["qa"] = {
        "qa_yaml_v2_raw": _QA_YAML_V2,
        "changed_files": ["apps/hub/app/page.tsx"],
    }
    out = await qa_orchestrator_node(state, {"configurable": {}})
    assert out["qa"]["final_status"] == "passed"
    assert seen_criteria == [[]]


# -------- Conditional acceptance criteria (EMB-39) --------

_QA_YAML_V2_CONDITIONAL = (
    _QA_YAML_V2
    + """
conditional_acceptance_criteria:
  - name: pricing
    when:
      changed_paths: ["apps/hub/**/pricing/**"]
    criteria:
      - "Exercise Place Order"
  - name: hub-only
    when:
      affected_apps: ["hub"]
    apps: ["hub"]
    criteria:
      - "Hub deep check"
  - name: deep
    when:
      labels: ["qa:deep"]
    criteria:
      - "Label-gated check"
"""
)


def _fake_hub_companion_provider():
    from pathlib import Path

    from embry0.workspace_providers import AffectedSet, WorkspaceApp
    from embry0.workspace_providers.fakes import FakeWorkspaceProvider

    return FakeWorkspaceProvider(
        apps=[
            WorkspaceApp("hub", Path("apps/hub"), "@x/hub"),
            WorkspaceApp("companion", Path("apps/companion"), "@x/companion"),
        ],
        packages=[],
        affected_result=AffectedSet(
            directly_changed=frozenset({"@x/hub"}),
            cascade_closure=frozenset({"@x/hub"}),
            apps_to_qa=frozenset({"@x/hub"}),
        ),
    )


def _capture_subtasks(monkeypatch):
    from embry0.workflows.qa.subtask_result_schema import (
        CacheHits,
        SubTaskResult,
        SubTaskStatus,
    )

    seen: dict[str, list[str]] = {}

    async def fake_run_subtask(resolved, **kw):
        seen[resolved.app_name] = list(resolved.acceptance_criteria)
        return SubTaskResult(
            app_name=resolved.app_name,
            status=SubTaskStatus.PASSED,
            duration_ms=10,
            cache_hits=CacheHits(),
        )

    monkeypatch.setattr("embry0.workflows.qa.orchestrator_helpers.run_subtask", fake_run_subtask)
    return seen


@pytest.mark.asyncio
async def test_orchestrator_conditional_group_appends_on_changed_paths(monkeypatch):
    """A changed_paths-matched group's criteria are appended to the resolved set."""
    fake_provider = _fake_hub_companion_provider()
    monkeypatch.setattr(
        "embry0.workflows.qa.orchestrator.load_provider",
        lambda name, root, config: fake_provider,
    )
    seen = _capture_subtasks(monkeypatch)

    state = {
        "job_id": "aaaa1111-1111-1111-1111-111111111111",
        "repo": "org/repo",
        "branch_name": "main",
        "qa": {
            "qa_yaml_v2_raw": _QA_YAML_V2_CONDITIONAL,
            "changed_files": ["apps/hub/src/pricing/calc.ts"],
        },
    }
    out = await qa_orchestrator_node(state, {"configurable": {}})
    assert out["qa"]["final_status"] == "passed"
    # pricing (changed_paths) fires for all apps in run; hub-only (affected
    # AND scoped to hub) fires for hub only; deep (labels) does not fire.
    assert seen["hub"] == ["Exercise Place Order", "Hub deep check"]
    assert "Label-gated check" not in seen["hub"]


@pytest.mark.asyncio
async def test_orchestrator_conditional_append_survives_job_override_replace(monkeypatch):
    """4c composition: the job-level whole-list replace happens FIRST, then
    fired conditional criteria are appended on top. On issue→PR runs triage
    supplies criteria via the same replace path — appending before it would
    dead-letter the feature."""
    fake_provider = _fake_hub_companion_provider()
    monkeypatch.setattr(
        "embry0.workflows.qa.orchestrator.load_provider",
        lambda name, root, config: fake_provider,
    )
    seen = _capture_subtasks(monkeypatch)

    state = {
        "job_id": "aaaa2222-2222-2222-2222-222222222222",
        "repo": "org/repo",
        "branch_name": "main",
        "qa": {
            "qa_yaml_v2_raw": _QA_YAML_V2_CONDITIONAL,
            "changed_files": ["apps/hub/src/pricing/calc.ts"],
            "acceptance_criteria": ["triage criterion"],
        },
    }
    out = await qa_orchestrator_node(state, {"configurable": {}})
    assert out["qa"]["final_status"] == "passed"
    assert seen["hub"] == ["triage criterion", "Exercise Place Order", "Hub deep check"]


@pytest.mark.asyncio
async def test_orchestrator_conditional_off_on_empty_diff(monkeypatch):
    """Default-OFF rule: empty diff (deployed/standalone) + no labels + no
    force -> predicate groups never fire. Empty diff also means the affected
    set is empty, so every app runs (fall-back-to-all-apps)."""
    from embry0.workspace_providers import AffectedSet

    fake_provider = _fake_hub_companion_provider()
    fake_provider.affected_result = AffectedSet(
        directly_changed=frozenset(),
        cascade_closure=frozenset(),
        apps_to_qa=frozenset({"@x/hub", "@x/companion"}),
    )
    monkeypatch.setattr(
        "embry0.workflows.qa.orchestrator.load_provider",
        lambda name, root, config: fake_provider,
    )
    seen = _capture_subtasks(monkeypatch)

    state = {
        "job_id": "aaaa3333-3333-3333-3333-333333333333",
        "repo": "org/repo",
        "branch_name": "main",
        "qa": {
            "qa_yaml_v2_raw": _QA_YAML_V2_CONDITIONAL,
            "changed_files": [],
        },
    }
    out = await qa_orchestrator_node(state, {"configurable": {}})
    assert out["qa"]["final_status"] == "passed"
    for app, criteria in seen.items():
        assert "Exercise Place Order" not in criteria, app
        assert "Hub deep check" not in criteria, app
        assert "Label-gated check" not in criteria, app


@pytest.mark.asyncio
async def test_orchestrator_conditional_forced_fires_on_empty_diff(monkeypatch):
    """qa.force_conditional_groups fires a group with no diff at all."""
    from embry0.workspace_providers import AffectedSet

    fake_provider = _fake_hub_companion_provider()
    fake_provider.affected_result = AffectedSet(
        directly_changed=frozenset(),
        cascade_closure=frozenset(),
        apps_to_qa=frozenset({"@x/hub", "@x/companion"}),
    )
    monkeypatch.setattr(
        "embry0.workflows.qa.orchestrator.load_provider",
        lambda name, root, config: fake_provider,
    )
    seen = _capture_subtasks(monkeypatch)

    state = {
        "job_id": "aaaa4444-4444-4444-4444-444444444444",
        "repo": "org/repo",
        "branch_name": "main",
        "qa": {
            "qa_yaml_v2_raw": _QA_YAML_V2_CONDITIONAL,
            "changed_files": [],
            "force_conditional_groups": ["pricing"],
        },
    }
    out = await qa_orchestrator_node(state, {"configurable": {}})
    assert out["qa"]["final_status"] == "passed"
    assert "Exercise Place Order" in seen["hub"]
    assert "Exercise Place Order" in seen["companion"]


@pytest.mark.asyncio
async def test_orchestrator_conditional_labels_fire_from_state(monkeypatch):
    """A labels-only group fires from JobState.issue_labels even with an
    empty diff — the issue-path escape hatch."""
    from embry0.workspace_providers import AffectedSet

    fake_provider = _fake_hub_companion_provider()
    fake_provider.affected_result = AffectedSet(
        directly_changed=frozenset(),
        cascade_closure=frozenset(),
        apps_to_qa=frozenset({"@x/hub", "@x/companion"}),
    )
    monkeypatch.setattr(
        "embry0.workflows.qa.orchestrator.load_provider",
        lambda name, root, config: fake_provider,
    )
    seen = _capture_subtasks(monkeypatch)

    state = {
        "job_id": "aaaa5555-5555-5555-5555-555555555555",
        "repo": "org/repo",
        "branch_name": "main",
        "issue_labels": ["QA:DEEP"],
        "qa": {
            "qa_yaml_v2_raw": _QA_YAML_V2_CONDITIONAL,
            "changed_files": [],
        },
    }
    out = await qa_orchestrator_node(state, {"configurable": {}})
    assert out["qa"]["final_status"] == "passed"
    assert "Label-gated check" in seen["hub"]
    assert "Exercise Place Order" not in seen["hub"]


@pytest.mark.asyncio
async def test_orchestrator_unknown_forced_group_is_infra_error(monkeypatch):
    """A typo'd force_conditional_groups name fails the run before fan-out —
    the operator explicitly requested a costly check."""
    fake_provider = _fake_hub_companion_provider()
    monkeypatch.setattr(
        "embry0.workflows.qa.orchestrator.load_provider",
        lambda name, root, config: fake_provider,
    )
    seen = _capture_subtasks(monkeypatch)

    state = {
        "job_id": "aaaa6666-6666-6666-6666-666666666666",
        "repo": "org/repo",
        "branch_name": "main",
        "qa": {
            "qa_yaml_v2_raw": _QA_YAML_V2_CONDITIONAL,
            "changed_files": ["apps/hub/app/page.tsx"],
            "force_conditional_groups": ["pricign"],
        },
    }
    out = await qa_orchestrator_node(state, {"configurable": {}})
    qa = out["qa"]
    assert qa["final_status"] == "failed"
    assert qa["outcome"]["overall_status"] == "infra_error"
    assert "pricign" in qa["validation_errors"][0]
    assert seen == {}  # no fan-out


@pytest.mark.asyncio
async def test_orchestrator_conditional_groups_persisted_to_metadata(monkeypatch):
    """The metadata upsert carries which groups fired and why."""
    from unittest.mock import AsyncMock, MagicMock

    fake_provider = _fake_hub_companion_provider()
    monkeypatch.setattr(
        "embry0.workflows.qa.orchestrator.load_provider",
        lambda name, root, config: fake_provider,
    )
    _capture_subtasks(monkeypatch)

    metadata_repo = MagicMock()
    metadata_repo.upsert = AsyncMock()

    state = {
        "job_id": "aaaa7777-7777-7777-7777-777777777777",
        "repo": "org/repo",
        "branch_name": "main",
        "qa": {
            "qa_yaml_v2_raw": _QA_YAML_V2_CONDITIONAL,
            "changed_files": ["apps/hub/src/pricing/calc.ts"],
        },
    }
    out = await qa_orchestrator_node(state, {"configurable": {"qa_run_metadata_repo": metadata_repo}})
    assert out["qa"]["final_status"] == "passed"
    kwargs = metadata_repo.upsert.await_args.kwargs
    groups = kwargs["conditional_groups"]
    assert {g["name"] for g in groups} == {"pricing", "hub-only"}
    by_name = {g["name"]: g for g in groups}
    assert by_name["pricing"]["source"] == "matched"
    assert by_name["hub-only"]["apps"] == ["hub"]


@pytest.mark.asyncio
async def test_orchestrator_early_failures_set_error_message(monkeypatch):
    """Early infra_error aborts must set qa["error_message"] so the jobs row
    surfaces the structured reason instead of the generic
    "QA final_status=failed" (issue_executor falls back to it only when the
    key is absent)."""
    fake_provider = _fake_hub_companion_provider()
    monkeypatch.setattr(
        "embry0.workflows.qa.orchestrator.load_provider",
        lambda name, root, config: fake_provider,
    )
    seen = _capture_subtasks(monkeypatch)

    state = {
        "job_id": "aaaa8888-8888-8888-8888-888888888888",
        "repo": "org/repo",
        "branch_name": "main",
        "qa": {
            "qa_yaml_v2_raw": _QA_YAML_V2_CONDITIONAL,
            "changed_files": [],
            "force_conditional_groups": ["not-a-real-group"],
        },
    }
    out = await qa_orchestrator_node(state, {"configurable": {}})
    qa = out["qa"]
    assert qa["final_status"] == "failed"
    assert "not-a-real-group" in qa["error_message"]
    assert seen == {}


@pytest.mark.asyncio
async def test_orchestrator_browserless_profile_fails_capability_check(monkeypatch):
    """EMB-34 fix #3: a resolved sandbox profile whose base_image has no
    browser fails pre-fan-out with infra_error instead of burning boot spend
    on a run the Playwright-requiring QA agent cannot complete."""
    from unittest.mock import AsyncMock, MagicMock

    from embry0.workspace_providers import AffectedSet

    fake_provider = _fake_hub_companion_provider()
    fake_provider.affected_result = AffectedSet(
        directly_changed=frozenset({"@x/hub"}),
        cascade_closure=frozenset({"@x/hub"}),
        apps_to_qa=frozenset({"@x/hub"}),
    )
    monkeypatch.setattr(
        "embry0.workflows.qa.orchestrator.load_provider",
        lambda name, root, config: fake_provider,
    )
    _capture_subtasks(monkeypatch)

    profiles_repo = MagicMock()
    profiles_repo.get = AsyncMock(return_value={"name": "slim", "base_image": "embry0-sandbox:latest"})

    state = {
        "job_id": "bbbb5555-5555-5555-5555-555555555555",
        "repo": "org/repo",
        "branch_name": "main",
        "qa": {
            "qa_yaml_v2_raw": _QA_YAML_V2,
            "changed_files": ["apps/hub/app/page.tsx"],
        },
    }
    out = await qa_orchestrator_node(state, {"configurable": {"profiles_repo": profiles_repo}})
    assert out["qa"]["final_status"] == "failed"
    assert out["qa"]["outcome"]["overall_status"] == "infra_error"
    assert any("has no browser" in e for e in out["qa"]["validation_errors"])


@pytest.mark.asyncio
async def test_orchestrator_qa_image_profile_passes_capability_check(monkeypatch):
    """A profile built on the qa image family passes the check."""
    from unittest.mock import AsyncMock, MagicMock

    from embry0.workspace_providers import AffectedSet

    fake_provider = _fake_hub_companion_provider()
    fake_provider.affected_result = AffectedSet(
        directly_changed=frozenset({"@x/hub"}),
        cascade_closure=frozenset({"@x/hub"}),
        apps_to_qa=frozenset({"@x/hub"}),
    )
    monkeypatch.setattr(
        "embry0.workflows.qa.orchestrator.load_provider",
        lambda name, root, config: fake_provider,
    )
    seen = _capture_subtasks(monkeypatch)

    profiles_repo = MagicMock()
    profiles_repo.get = AsyncMock(
        return_value={"name": "qa-external", "base_image": "registry:5000/embry0-sandbox-qa:latest"}
    )

    state = {
        "job_id": "cccc6666-6666-6666-6666-666666666666",
        "repo": "org/repo",
        "branch_name": "main",
        "qa": {
            "qa_yaml_v2_raw": _QA_YAML_V2,
            "changed_files": ["apps/hub/app/page.tsx"],
        },
    }
    out = await qa_orchestrator_node(state, {"configurable": {"profiles_repo": profiles_repo}})
    assert out["qa"]["final_status"] == "passed"
    assert "hub" in seen


@pytest.mark.asyncio
async def test_orchestrator_provider_root_subdirectory(monkeypatch):
    """EMB-32: `workspace_provider.config.root` constructs the provider on
    repo_root/<root> with the key stripped, wrapped in RootScopedProvider."""
    from embry0.workspace_providers import AffectedSet

    captured = {}

    def _fake_load(name, root, config):
        captured["name"] = name
        captured["root"] = root
        captured["config"] = config
        provider = _fake_hub_companion_provider()
        provider.affected_result = AffectedSet(
            directly_changed=frozenset({"@x/hub"}),
            cascade_closure=frozenset({"@x/hub"}),
            apps_to_qa=frozenset({"@x/hub"}),
        )
        captured["provider"] = provider
        return provider

    monkeypatch.setattr("embry0.workflows.qa.orchestrator.load_provider", _fake_load)
    _capture_subtasks(monkeypatch)

    yaml_with_root = _QA_YAML_V2.replace(
        "workspace_provider:\n  type: fake\n",
        'workspace_provider:\n  type: fake\n  config:\n    root: "frontend"\n',
    )
    assert 'root: "frontend"' in yaml_with_root, "fixture substitution failed"

    state = {
        "job_id": "dddd7777-7777-7777-7777-777777777777",
        "repo": "org/repo",
        "branch_name": "main",
        "qa": {
            "qa_yaml_v2_raw": yaml_with_root,
            "changed_files": ["frontend/apps/hub/app/page.tsx"],
        },
    }
    out = await qa_orchestrator_node(state, {"configurable": {}})
    assert out["qa"]["final_status"] == "passed"
    assert str(captured["root"]).endswith("/frontend")
    assert "root" not in captured["config"]
    # The wrapper rebased the changed file before the inner provider saw it.
    rebased = [str(c.changed_files[0]) for c in captured["provider"].affected_calls]
    assert rebased and rebased[0] == "apps/hub/app/page.tsx"


# ── RAV-1251: DB-backed QA config resolution ─────────────────────────────────


class _FakeQAConfigs:
    def __init__(self, rows=None):
        self.rows = dict(rows or {})
        self.upserts = []

    async def get(self, repo):
        row = self.rows.get(repo)
        return {"repo": repo, "yaml_text": row, "updated_by": "", "updated_at": "now"} if row else None

    async def upsert(self, repo, yaml_text, updated_by=""):
        self.rows[repo] = yaml_text
        self.upserts.append((repo, updated_by))
        return {"repo": repo, "yaml_text": yaml_text, "updated_by": updated_by, "updated_at": "now"}


def _rav1251_harness(cat_result=""):
    class _Sb:
        async def create(self, job_id, profile, env, repo=None, forge="github", **_kw):
            return f"sb-{job_id}", "tok-" + "A" * 40

        async def destroy(self, container_id):
            return None

    class _Profiles:
        async def get(self, name):
            return {"name": "slim", "extra_networks": []}

    class _Docker:
        def __init__(self):
            self.calls = []

        def _build_base_cmd(self):
            return ["docker"]

        def build_exec_cmd(self, cid, cmd, **_kw):
            return ["docker", "exec", cid, *cmd]

        async def run_cmd(self, cmd, timeout=None, **_kw):
            self.calls.append(cmd)
            joined = " ".join(cmd)
            if "rev-parse HEAD" in joined:
                return "abc123\n"
            if "/workspace/.embry0/qa.yaml" in joined:
                return cat_result
            return ""

    return _Sb(), _Profiles(), _Docker()


@pytest.mark.asyncio
async def test_init_orchestrator_db_config_wins(monkeypatch, tmp_path):
    """The DB row is the source of truth; no in-repo cat ever runs (RAV-1253)."""
    db_yaml = _QA_YAML_V2.replace("version: 2", "version: 2  # from-db")

    sb, profiles, docker = _rav1251_harness()
    configs = _FakeQAConfigs({"acme/dbwins": db_yaml})
    state = {"job_id": "run-db", "repo": "acme/dbwins", "branch_name": "main", "qa": {}}
    out = await init_orchestrator_node(
        state,
        {
            "configurable": {
                "docker": docker,
                "sandbox_manager": sb,
                "profiles_repo": profiles,
                "proxy_manager": None,
                "qa_configs_repo": configs,
            }
        },
    )
    assert out["qa"]["qa_yaml_v2_raw"] == db_yaml
    assert configs.upserts == []
    assert not any("/workspace/.embry0/qa.yaml" in " ".join(c) for c in docker.calls)


@pytest.mark.asyncio
async def test_orchestrator_document_app_local_outranks_tree_files(monkeypatch):
    """RAV-1251: the stored document's app_local section wins over
    tree-collected apps/<name>/.embry0/app.yaml content."""
    from pathlib import Path

    from embry0.workflows.qa.subtask_result_schema import CacheHits, SubTaskResult, SubTaskStatus
    from embry0.workspace_providers import AffectedSet, WorkspaceApp
    from embry0.workspace_providers.fakes import FakeWorkspaceProvider

    fake_provider = FakeWorkspaceProvider(
        apps=[WorkspaceApp("hub", Path("apps/hub"), "@x/hub")],
        packages=[],
        affected_result=AffectedSet(
            directly_changed=frozenset({"@x/hub"}),
            cascade_closure=frozenset({"@x/hub"}),
            apps_to_qa=frozenset({"@x/hub"}),
        ),
    )
    monkeypatch.setattr(
        "embry0.workflows.qa.orchestrator.load_provider",
        lambda name, root, config: fake_provider,
    )

    captured = {}

    async def fake_run_subtask(resolved, **kw):
        captured[resolved.app_name] = resolved
        return SubTaskResult(
            app_name=resolved.app_name,
            status=SubTaskStatus.PASSED,
            duration_ms=10,
            cache_hits=CacheHits(),
        )

    monkeypatch.setattr("embry0.workflows.qa.orchestrator_helpers.run_subtask", fake_run_subtask)

    doc_yaml = _QA_YAML_V2 + ("app_local:\n  hub:\n    acceptance_criteria:\n      - document criterion wins\n")
    state = {
        "job_id": "11111111-1111-1111-1111-111111111111",
        "repo": "org/repo",
        "branch_name": "main",
        "qa": {
            "qa_yaml_v2_raw": doc_yaml,
            "changed_files": ["apps/hub/app/page.tsx"],
            # Tree-collected app-local file for the same app (deprecated channel).
            "app_local_raw": {"apps/hub": "acceptance_criteria:\n  - tree criterion loses\n"},
        },
    }

    out = await qa_orchestrator_node(state, {"configurable": {}})
    assert out["qa"]["final_status"] == "passed"
    assert captured["hub"].acceptance_criteria == ["document criterion wins"]


@pytest.mark.asyncio
async def test_init_orchestrator_missing_config_is_clear_error(monkeypatch):
    """RAV-1253: no DB row (and no legacy channels) → infra_error whose
    failure_summary tells the operator exactly how to store a config."""
    sb, profiles, docker = _rav1251_harness(cat_result=_QA_YAML_V2)
    configs = _FakeQAConfigs()
    state = {"job_id": "run-none", "repo": "acme/unconfigured", "branch_name": "main", "qa": {}}
    out = await init_orchestrator_node(
        state,
        {
            "configurable": {
                "docker": docker,
                "sandbox_manager": sb,
                "profiles_repo": profiles,
                "proxy_manager": None,
                "qa_configs_repo": configs,
            }
        },
    )
    summary = out["qa"]["outcome"]["failure_summary"]
    assert "no QA config stored in embry0" in summary
    assert "qa-config" in summary
    # The legacy in-repo file (which the fake docker would happily serve)
    # must not be read or imported.
    assert configs.upserts == []
    assert not any("/workspace/.embry0/qa.yaml" in " ".join(c) for c in docker.calls)


# -------- browser_backend override + deployment default (#229 / #232) --------


@pytest.mark.asyncio
async def test_orchestrator_node_browser_backend_override_and_deployment_default(monkeypatch):
    """QAJobOverrides.browser_backend (stashed at qa["browser_backend"])
    replaces every resolved app's backend; absent, the deployment default
    from configurable["embry0_config"].qa_browser_backend_default applies;
    absent both, resolution lands on "playwright". Synthetic names ride a
    stubbed registry — the plumbing, not the registry, is under test."""
    from pathlib import Path
    from types import SimpleNamespace

    from embry0.workflows.qa.subtask_result_schema import (
        CacheHits,
        SubTaskResult,
        SubTaskStatus,
    )
    from embry0.workspace_providers import AffectedSet, WorkspaceApp
    from embry0.workspace_providers.fakes import FakeWorkspaceProvider

    fake_provider = FakeWorkspaceProvider(
        apps=[WorkspaceApp("hub", Path("apps/hub"), "@x/hub")],
        packages=[],
        affected_result=AffectedSet(
            directly_changed=frozenset({"@x/hub"}),
            cascade_closure=frozenset({"@x/hub"}),
            apps_to_qa=frozenset({"@x/hub"}),
        ),
    )
    monkeypatch.setattr(
        "embry0.workflows.qa.orchestrator.load_provider",
        lambda name, root, config: fake_provider,
    )
    import embry0.workflows.qa.browser_backends as backends_mod
    import embry0.workflows.qa.qa_yaml_resolve as resolve_mod

    # Two patch points: resolve_app_config bound the name at module load;
    # the orchestrator node imports it function-locally at call time.
    monkeypatch.setattr(resolve_mod, "backend_for", lambda name: name)
    monkeypatch.setattr(backends_mod, "backend_for", lambda name: name)

    seen_backends: list[str] = []

    async def fake_run_subtask(resolved, **kw):
        seen_backends.append(resolved.browser_backend)
        return SubTaskResult(
            app_name=resolved.app_name,
            status=SubTaskStatus.PASSED,
            duration_ms=10,
            cache_hits=CacheHits(),
        )

    monkeypatch.setattr("embry0.workflows.qa.orchestrator_helpers.run_subtask", fake_run_subtask)

    def make_state(**qa_extra):
        return {
            "job_id": "33333333-3333-3333-3333-333333333333",
            "repo": "org/repo",
            "branch_name": "main",
            "qa": {
                "qa_yaml_v2_raw": _QA_YAML_V2,
                "changed_files": ["apps/hub/app/page.tsx"],
                **qa_extra,
            },
        }

    # 1. Job override wins over the deployment default.
    cfg_obj = SimpleNamespace(qa_browser_backend_default="bk-deploy")
    out = await qa_orchestrator_node(
        make_state(browser_backend="bk-override"),
        {"configurable": {"embry0_config": cfg_obj}},
    )
    assert out["qa"]["final_status"] == "passed"
    assert seen_backends == ["bk-override"]

    # 2. No override: the deployment default applies (yaml is silent here).
    seen_backends.clear()
    out = await qa_orchestrator_node(make_state(), {"configurable": {"embry0_config": cfg_obj}})
    assert out["qa"]["final_status"] == "passed"
    assert seen_backends == ["bk-deploy"]

    # 3. Nothing anywhere: playwright.
    seen_backends.clear()
    out = await qa_orchestrator_node(make_state(), {"configurable": {}})
    assert out["qa"]["final_status"] == "passed"
    assert seen_backends == ["playwright"]


@pytest.mark.asyncio
async def test_orchestrator_node_unknown_override_backend_is_validation_failure(monkeypatch):
    """An unregistered override name (belt-and-suspenders behind the API
    validator) fails the run as a validation error, never a node crash."""
    from pathlib import Path

    from embry0.workspace_providers import AffectedSet, WorkspaceApp
    from embry0.workspace_providers.fakes import FakeWorkspaceProvider

    fake_provider = FakeWorkspaceProvider(
        apps=[WorkspaceApp("hub", Path("apps/hub"), "@x/hub")],
        packages=[],
        affected_result=AffectedSet(
            directly_changed=frozenset({"@x/hub"}),
            cascade_closure=frozenset({"@x/hub"}),
            apps_to_qa=frozenset({"@x/hub"}),
        ),
    )
    monkeypatch.setattr(
        "embry0.workflows.qa.orchestrator.load_provider",
        lambda name, root, config: fake_provider,
    )

    state = {
        "job_id": "44444444-4444-4444-4444-444444444444",
        "repo": "org/repo",
        "branch_name": "main",
        "qa": {
            "qa_yaml_v2_raw": _QA_YAML_V2,
            "changed_files": ["apps/hub/app/page.tsx"],
            "browser_backend": "netscape",
        },
    }
    out = await qa_orchestrator_node(state, {"configurable": {}})
    assert out["qa"]["final_status"] == "failed"
    assert any("unknown browser backend 'netscape'" in e for e in out["qa"]["validation_errors"])


# ── spec 3.6: the bootstrap sandbox follows the repo's forge ────────────────


class _ForgeRepos:
    def __init__(self, forge="gitlab", raises=None):
        self._forge = forge
        self._raises = raises

    async def forge_for(self, repo):
        if self._raises is not None:
            raise self._raises
        return self._forge


@pytest.mark.asyncio
async def test_init_orchestrator_clones_the_repo_forge(monkeypatch):
    from types import SimpleNamespace

    sb, profiles, docker = _rav1251_harness()
    created: dict = {}

    async def create(job_id, profile=None, env=None, repo=None, forge="github", **_kw):
        created["forge"] = forge
        return f"sb-{job_id}", "tok-" + "A" * 40

    sb.create = create
    cloned: dict = {}

    async def fake_clone(**kw):
        from embry0.workflows.qa._subtask_prep import ClonedSandbox

        cloned.update(kw)
        return ClonedSandbox(head_sha="abc123")

    monkeypatch.setattr("embry0.workflows.qa._subtask_prep.prep_qa_sandbox_clone", fake_clone)

    configs = _FakeQAConfigs({"acme/group/backend": _QA_YAML_V2})
    state = {
        "job_id": "run-gitlab",
        "repo": "acme/group/backend",
        "branch_name": "dev",
        "qa": {},
    }
    out = await init_orchestrator_node(
        state,
        {
            "configurable": {
                "docker": docker,
                "sandbox_manager": sb,
                "profiles_repo": profiles,
                "proxy_manager": None,
                "qa_configs_repo": configs,
                "repos_repo": _ForgeRepos("gitlab"),
                "embry0_config": SimpleNamespace(gitlab_url="https://gitlab.example.com"),
            }
        },
    )
    assert (out["qa"].get("outcome") or {}).get("overall_status") != "infra_error"
    assert created["forge"] == "gitlab"
    assert cloned["forge"] == "gitlab"
    assert cloned["gitlab_url"] == "https://gitlab.example.com"


@pytest.mark.asyncio
async def test_a_rerun_checks_again_instead_of_repeating_the_last_round(monkeypatch):
    """The first round's infra_error stayed in the QA block, so the orchestrator passed it through
    on every rerun and a corrected setup could never be tried."""
    from types import SimpleNamespace

    from embry0.orchestration.state import merge_qa_block
    from embry0.workflows.qa._subtask_prep import ClonedSandbox
    from embry0.workspace_providers import AffectedSet
    from embry0.workspace_providers.fakes import FakeWorkspaceProvider

    sb, profiles, docker = _rav1251_harness()

    async def fake_clone(**_kw):
        return ClonedSandbox(head_sha="abc123")

    monkeypatch.setattr("embry0.workflows.qa._subtask_prep.prep_qa_sandbox_clone", fake_clone)
    last_round = {
        "outcome": {
            "overall_status": "infra_error",
            "apps_to_qa": [],
            "failure_summary": "qa.yaml validation errors blocked QA fan-out",
            "validation_errors": ["error: old"],
            "validation_warnings": [],
        },
        "validation_errors": ["error: old"],
        "validation_warnings": ["warning: old"],
        "error_message": "qa.yaml validation errors blocked QA fan-out",
        "changed_files": [],
    }
    state = {"job_id": "run-again", "repo": "org/repo", "branch_name": "dev", "qa": last_round}
    out = await init_orchestrator_node(
        state,
        {
            "configurable": {
                "docker": docker,
                "sandbox_manager": sb,
                "profiles_repo": profiles,
                "proxy_manager": None,
                "qa_configs_repo": _FakeQAConfigs({"org/repo": _QA_YAML_V2}),
                "repos_repo": _ForgeRepos("github"),
                "embry0_config": SimpleNamespace(gitlab_url=""),
            }
        },
    )
    block = merge_qa_block(last_round, out["qa"])
    assert block["outcome"] is None
    assert block["validation_errors"] is None and block["validation_warnings"] is None
    assert block["error_message"] is None

    # And the next node really does check again, rather than passing the old verdict through.
    monkeypatch.setattr(
        "embry0.workflows.qa.orchestrator.load_provider",
        lambda name, root, config: FakeWorkspaceProvider(
            apps=[],
            packages=[],
            affected_result=AffectedSet(frozenset(), frozenset(), frozenset()),
            validate_warnings=["error: this round's own problem"],
        ),
    )
    checked = await qa_orchestrator_node({**state, "qa": block}, {"configurable": {"qa_app_results_repo": AsyncMock()}})
    assert checked["qa"]["validation_errors"] == ["error: this round's own problem"]


@pytest.mark.asyncio
async def test_init_orchestrator_fails_loudly_on_an_unregistered_repo():
    from embry0.safety.error_codes import ErrorCode
    from embry0.storage.repositories.repos import UnregisteredRepoError

    sb, profiles, docker = _rav1251_harness()

    async def never(*a, **kw):
        raise AssertionError("no sandbox may be created for an unregistered repo")

    sb.create = never
    state = {"job_id": "run-ghost", "repo": "org/ghost", "branch_name": "main", "qa": {}}
    out = await init_orchestrator_node(
        state,
        {
            "configurable": {
                "docker": docker,
                "sandbox_manager": sb,
                "profiles_repo": profiles,
                "proxy_manager": None,
                "repos_repo": _ForgeRepos(raises=UnregisteredRepoError("org/ghost is not registered")),
            }
        },
    )
    outcome = out["qa"]["outcome"]
    assert outcome["overall_status"] == "infra_error"
    assert outcome["failure_summary"].startswith(ErrorCode.REPO_UNREGISTERED)


# -------- sandbox_profile job override + the profile recorded (#537) --------


@pytest.mark.asyncio
async def test_orchestrator_node_sandbox_profile_override_reaches_subtasks_and_is_recorded(monkeypatch):
    """QAJobOverrides.sandbox_profile (stashed at qa["sandbox_profile"])
    replaces every resolved app's profile, and the profile the sub-tasks
    ran on is recorded at qa["sandbox_profile_used"] for the jobs row."""
    from pathlib import Path

    from embry0.workflows.qa.subtask_result_schema import CacheHits, SubTaskResult, SubTaskStatus
    from embry0.workspace_providers import AffectedSet, WorkspaceApp
    from embry0.workspace_providers.fakes import FakeWorkspaceProvider

    fake_provider = FakeWorkspaceProvider(
        apps=[WorkspaceApp("hub", Path("apps/hub"), "@x/hub"), WorkspaceApp("companion", Path("apps/c"), "@x/c")],
        packages=[],
        affected_result=AffectedSet(
            directly_changed=frozenset({"@x/hub", "@x/c"}),
            cascade_closure=frozenset({"@x/hub", "@x/c"}),
            apps_to_qa=frozenset({"@x/hub", "@x/c"}),
        ),
    )
    monkeypatch.setattr("embry0.workflows.qa.orchestrator.load_provider", lambda name, root, config: fake_provider)

    seen: list[str] = []

    async def fake_run_subtask(resolved, **kw):
        seen.append(resolved.sandbox_profile)
        return SubTaskResult(
            app_name=resolved.app_name, status=SubTaskStatus.PASSED, duration_ms=10, cache_hits=CacheHits()
        )

    monkeypatch.setattr("embry0.workflows.qa.orchestrator_helpers.run_subtask", fake_run_subtask)

    def make_state(**qa_extra):
        return {
            "job_id": "55555555-5555-5555-5555-555555555555",
            "repo": "org/repo",
            "branch_name": "main",
            "qa": {"qa_yaml_v2_raw": _QA_YAML_V2, "changed_files": ["apps/hub/x.tsx"], **qa_extra},
        }

    out = await qa_orchestrator_node(make_state(sandbox_profile="qa-custom"), {"configurable": {}})
    assert out["qa"]["final_status"] == "passed"
    assert seen == ["qa-custom", "qa-custom"], (
        f"the job's sandbox_profile override was ignored: sub-tasks ran on {seen}"
    )
    assert out["qa"]["sandbox_profile_used"] == "qa-custom"

    # No override: the qa.yaml profile stands and is what gets recorded.
    seen.clear()
    out = await qa_orchestrator_node(make_state(), {"configurable": {}})
    assert seen == ["slim", "slim"]
    assert out["qa"]["sandbox_profile_used"] == "slim"


# -------- the per-job cap covers the QA fan-out (#264) --------


def _budget_harness(monkeypatch, *, trace_total: float):
    from pathlib import Path
    from types import SimpleNamespace

    from embry0.workflows.qa.subtask_result_schema import CacheHits, SubTaskResult, SubTaskStatus
    from embry0.workspace_providers import AffectedSet, WorkspaceApp
    from embry0.workspace_providers.fakes import FakeWorkspaceProvider

    fake_provider = FakeWorkspaceProvider(
        apps=[WorkspaceApp("hub", Path("apps/hub"), "@x/hub")],
        packages=[],
        affected_result=AffectedSet(
            directly_changed=frozenset({"@x/hub"}),
            cascade_closure=frozenset({"@x/hub"}),
            apps_to_qa=frozenset({"@x/hub"}),
        ),
    )
    monkeypatch.setattr("embry0.workflows.qa.orchestrator.load_provider", lambda name, root, config: fake_provider)
    seen_configs: list[dict] = []

    async def fake_run_subtask(resolved, **kw):
        seen_configs.append(kw["config"]["configurable"])
        return SubTaskResult(
            app_name=resolved.app_name, status=SubTaskStatus.PASSED, duration_ms=10, cache_hits=CacheHits()
        )

    monkeypatch.setattr("embry0.workflows.qa.orchestrator_helpers.run_subtask", fake_run_subtask)
    traces = MagicMock()
    # $1 before the fan-out (the pre-start check), then the QA agents' bill.
    calls = iter([1.0])
    traces.total_cost_for_job = AsyncMock(side_effect=lambda job_id: next(calls, trace_total))

    def config(mode: str) -> dict:
        from tests.fixtures.budget_settings import BudgetStore

        settings = SimpleNamespace(qa_browser_backend_default=None)
        # The overrun mode and the ceiling are the settings document's budget section (#171).
        budget = BudgetStore({"overrun_mode": mode, "max_budget_per_job_usd": 0.0})
        return {
            "configurable": {
                "job_id": "job-qa",
                "traces_repo": traces,
                "embry0_config": settings,
                "settings_store": budget,
            }
        }

    state = {
        "job_id": "job-qa",
        "repo": "org/repo",
        "branch_name": "main",
        "total_cost_usd": 1.0,  # state never sees the QA agents' cost
        "pipeline_config": {"budget_usd": 5.0},
        "qa": {"qa_yaml_v2_raw": _QA_YAML_V2, "changed_files": ["apps/hub/x.tsx"]},
    }
    return state, config, seen_configs


@pytest.mark.asyncio
async def test_a_qa_heavy_job_hits_a_hard_cap(monkeypatch):
    """#264: $1 in state, $7 in traces after QA, $5 cap — hard mode stops the job."""
    from embry0.orchestration.budget import BudgetOverrunError

    state, config, seen = _budget_harness(monkeypatch, trace_total=7.0)
    with pytest.raises(BudgetOverrunError) as excinfo:
        await qa_orchestrator_node(state, config("hard"))
    assert excinfo.value.current_cost == pytest.approx(7.0)
    assert excinfo.value.max_budget == pytest.approx(5.0)
    assert seen[0]["qa_job_budget"] == {"max_budget_usd": 5.0, "budget_overrun_mode_override": None}


@pytest.mark.asyncio
async def test_a_qa_heavy_job_records_a_soft_overrun(monkeypatch):
    state, config, _ = _budget_harness(monkeypatch, trace_total=7.0)
    out = await qa_orchestrator_node(state, config("soft"))
    assert out.get("budget_overrun_usd") == pytest.approx(2.0), (
        f"the QA fan-out's spend must reach the job's overrun; got {out.get('budget_overrun_usd')}"
    )
    assert out["qa"]["final_status"] == "passed"


@pytest.mark.asyncio
async def test_a_qa_run_records_the_cap_it_enforced_and_the_spend_it_counted(monkeypatch):
    """#283: soft-mode routing decides on the cap the node enforced, so the QA fan-out records it as an
    agent turn does: the $5 cap, and the $7 its traces counted that the state never sees."""
    from embry0.orchestration.routing.conditions import check_budget

    state, config, _ = _budget_harness(monkeypatch, trace_total=7.0)
    out = await qa_orchestrator_node(state, config("soft"))
    assert (out.get("budget_cap_usd"), out.get("budget_spent_usd")) == (pytest.approx(5.0), pytest.approx(7.0)), (
        f"the QA fan-out records the cap it enforced and the spend it counted: {out.get('budget_cap_usd')}, "
        f"{out.get('budget_spent_usd')}"
    )
    assert check_budget({**state, **out}) == "over_budget"


@pytest.mark.asyncio
async def test_a_qa_run_under_the_cap_records_nothing(monkeypatch):
    state, config, _ = _budget_harness(monkeypatch, trace_total=3.0)
    out = await qa_orchestrator_node(state, config("hard"))
    assert "budget_overrun_usd" not in out


@pytest.mark.asyncio
async def test_no_sub_task_starts_once_a_hard_cap_is_crossed():
    from embry0.workflows.qa.orchestrator_helpers import fan_out_subtasks
    from embry0.workflows.qa.qa_yaml_resolve import ResolvedAppConfig
    from embry0.workflows.qa.subtask_result_schema import SubTaskStatus

    started: list[str] = []

    async def fake_run_subtask(resolved, **kw):  # pragma: no cover - must not run
        started.append(resolved.app_name)

    resolved = [MagicMock(spec=ResolvedAppConfig, app_name=n, target="managed") for n in ("a", "b")]
    with patch("embry0.workflows.qa.orchestrator_helpers.run_subtask", fake_run_subtask):
        results = await fan_out_subtasks(
            resolved,
            parent_run_id="job-qa",
            repo="o/r",
            branch_name="main",
            max_concurrent=1,
            config={"configurable": {}},
            budget_spent=AsyncMock(return_value=True),
        )
    assert started == []
    assert [r.status for r in results] == [SubTaskStatus.INFRA_FAILURE] * 2
    assert "budget" in (results[0].failure_summary or "")


@pytest.mark.asyncio
async def test_qa_orchestrator_node_brackets_itself_on_the_job_stream(monkeypatch):
    """spec 3.7: the run-level done is node_completed(node="orchestrate_qa", action=<overall_status>)."""
    from embry0.workflows.qa import orchestrator as orch

    events_out: list[dict] = []
    monkeypatch.setattr(orch, "get_stream_writer", lambda: events_out.append)
    monkeypatch.setattr(
        orch,
        "_qa_orchestrator_node_impl",
        AsyncMock(return_value={"qa": {"outcome": {"overall_status": "passed"}}}),
    )
    await orch.qa_orchestrator_node({"job_id": "JOB-1"}, {"configurable": {}})
    started = next((e for e in events_out if e["type"] == "node_started"), None)
    completed = next((e for e in events_out if e["type"] == "node_completed"), None)
    assert started is not None and completed is not None, f"the wrapper brackets itself, got {events_out}"
    assert started["node"] == "orchestrate_qa" and completed["node"] == "orchestrate_qa"
    assert completed["action"] == "passed"
    assert events_out.index(started) < events_out.index(completed)


@pytest.mark.asyncio
async def test_init_orchestrator_node_brackets_itself_on_an_early_return(monkeypatch):
    """spec 3.7: init_orchestrator emits node_started/node_completed even when it bails out early."""
    from embry0.workflows.qa import orchestrator as orch

    events_out: list[dict] = []
    monkeypatch.setattr(orch, "get_stream_writer", lambda: events_out.append)
    out = await orch.init_orchestrator_node({}, {"configurable": {}})
    assert out["qa"]["outcome"]["overall_status"] == "infra_error"
    nodes = [(e["type"], e.get("node")) for e in events_out]
    assert nodes == [
        ("node_started", "init_orchestrator"),
        ("pipeline_graph", "init_orchestrator"),
        ("node_completed", "init_orchestrator"),
    ], f"init_orchestrator brackets its missing-deps return, got {nodes}"


@pytest.mark.asyncio
async def test_qa_report_node_brackets_itself_on_the_job_stream(monkeypatch):
    """spec 3.7: qa_report emits node_started/node_completed (here on its no-token return)."""
    from embry0.workflows.qa import orchestrator_report

    events_out: list[dict] = []
    monkeypatch.setattr(orchestrator_report, "get_stream_writer", lambda: events_out.append)
    out = await orchestrator_report.qa_report_node({"qa": {}}, {"configurable": {}})
    assert out == {}
    nodes = [(e["type"], e.get("node")) for e in events_out]
    assert nodes == [("node_started", "qa_report"), ("node_completed", "qa_report")], (
        f"qa_report brackets its skipped-write return, got {nodes}"
    )


@pytest.mark.asyncio
async def test_init_orchestrator_emits_the_pipeline_graph(monkeypatch):
    from types import SimpleNamespace

    from embry0.workflows.qa import orchestrator as orch

    events_out: list[dict] = []
    monkeypatch.setattr(orch, "get_stream_writer", lambda: events_out.append)
    sb, profiles, docker = _rav1251_harness()

    async def fake_clone(**kw):
        from embry0.workflows.qa._subtask_prep import ClonedSandbox

        return ClonedSandbox(head_sha="abc123")

    monkeypatch.setattr("embry0.workflows.qa._subtask_prep.prep_qa_sandbox_clone", fake_clone)
    await init_orchestrator_node(
        {"job_id": "run-graph", "repo": "acme/group/backend", "branch_name": "dev", "qa": {}},
        {
            "configurable": {
                "docker": docker,
                "sandbox_manager": sb,
                "profiles_repo": profiles,
                "proxy_manager": None,
                "qa_configs_repo": _FakeQAConfigs({"acme/group/backend": _QA_YAML_V2}),
                "repos_repo": _ForgeRepos("gitlab"),
                "embry0_config": SimpleNamespace(gitlab_url="https://gitlab.example.com"),
            }
        },
    )
    types = [e["type"] for e in events_out]
    assert types.index("node_started") < types.index("pipeline_graph"), (
        "node_started (Task 9) comes first, then the graph"
    )
    graph = next(e for e in events_out if e["type"] == "pipeline_graph")
    assert graph["node"] == "init_orchestrator" and graph["graph"]["graph_id"] == "qa-run-graph"
    assert [n["node_id"] for n in graph["graph"]["nodes"]] == ["init_orchestrator", "orchestrate_qa", "qa_report"]


@pytest.mark.asyncio
async def test_orchestrator_adds_the_job_s_done_when_list_after_each_app_s_own_criteria(monkeypatch):
    """Done when (spec 2026-10-26): with no criteria of triage's own, QA also
    checks the job's finish line, after each app's criteria from qa.yaml."""
    fake_provider = _fake_hub_companion_provider()
    monkeypatch.setattr(
        "embry0.workflows.qa.orchestrator.load_provider",
        lambda name, root, config: fake_provider,
    )
    seen = _capture_subtasks(monkeypatch)

    state = {
        "job_id": "aaaa4444-4444-4444-4444-444444444444",
        "repo": "org/repo",
        "branch_name": "main",
        "done_when": {
            "items": [{"id": "d1", "done": "The export has a header row", "shown_by": "the downloaded CSV"}],
            "out_of_scope": [],
            "source": "triage",
        },
        "qa": {"qa_yaml_v2_raw": _QA_YAML_V2_CONDITIONAL, "changed_files": ["apps/hub/src/pricing/calc.ts"]},
    }
    out = await qa_orchestrator_node(state, {"configurable": {}})
    assert out["qa"]["final_status"] == "passed"
    # The list joins the app's criteria; the conditional groups the diff fires
    # are still appended on top (4c), as on a triage-criteria run.
    assert seen["hub"] == [
        "The export has a header row (shown by: the downloaded CSV)",
        "Exercise Place Order",
        "Hub deep check",
    ]


def _refused_result(app_name: str, limit: str):
    """An app whose QA agent run had a call refused at a metering proxy for ``limit`` (#759)."""
    from embry0.workflows.qa.subtask_result_schema import CacheHits, SubTaskResult, SubTaskStatus

    try:
        return SubTaskResult(
            app_name=app_name,
            status=SubTaskStatus.QA_FAILURE,
            duration_ms=10,
            cache_hits=CacheHits(),
            error_code="ERR_BUDGET_CALL_REFUSED",
            budget_refused=limit,  # type: ignore[call-arg]
        )
    except TypeError as exc:
        pytest.fail(f"a sub-task's result cannot say which limit refused its run's call: {exc}")


def _refusing(monkeypatch, limit: str) -> None:
    async def fake_run_subtask(resolved, **kw):
        return _refused_result(resolved.app_name, limit)

    monkeypatch.setattr("embry0.workflows.qa.orchestrator_helpers.run_subtask", fake_run_subtask)


@pytest.mark.asyncio
async def test_a_qa_app_s_refusal_for_the_job_s_cap_pauses_the_job_in_soft_mode(monkeypatch):
    """$3 of a $5 cap spent: short of it, so only the refusal can send the job to its budget pause."""
    from embry0.orchestration.routing.conditions import check_budget

    state, config, _ = _budget_harness(monkeypatch, trace_total=3.0)
    _refusing(monkeypatch, "job")
    out = await qa_orchestrator_node(state, config("soft"))
    assert out.get("budget_refused_cap_usd") == pytest.approx(5.0), (
        f"the QA app's refusal was not recorded for the job's routing: {out.get('budget_refused_cap_usd')}"
    )
    assert check_budget({**state, **out}) == "over_budget", "the job would run on past a refusal for its cap"


@pytest.mark.asyncio
async def test_a_qa_app_s_refusal_for_the_job_s_cap_fails_the_job_in_hard_mode(monkeypatch):
    from embry0.safety.error_codes import classify_failure

    state, config, _ = _budget_harness(monkeypatch, trace_total=3.0)
    _refusing(monkeypatch, "job")
    try:
        await qa_orchestrator_node(state, config("hard"))
    except Exception as exc:  # noqa: BLE001 — what the job fails with is the point
        raised = exc
    else:
        pytest.fail("a QA app's refusal for the job's cap in hard mode left the job running")
    assert classify_failure(exc=raised).value == "ERR_BUDGET_CALL_REFUSED", f"the job failed with {raised!r}"


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["soft", "hard"])
async def test_a_qa_app_s_refusal_for_the_day_s_cap_fails_that_app_and_nothing_more(monkeypatch, mode):
    from embry0.orchestration.routing.conditions import check_budget

    state, config, _ = _budget_harness(monkeypatch, trace_total=3.0)
    _refusing(monkeypatch, "daily")
    out = await qa_orchestrator_node(state, config(mode))
    assert out.get("budget_refused_cap_usd") is None, "a refusal for the day's cap was routed as the job's"
    assert check_budget({**state, **out}) == "within_budget"
    assert out["qa"]["final_status"] == "failed"


@pytest.mark.asyncio
async def test_a_sub_task_ended_by_a_hard_refusal_keeps_its_code_and_limit():
    try:
        from embry0.orchestration.budget import BudgetCallRefusedError
    except ImportError as exc:
        pytest.fail(f"no error says a call was refused for the job's cap in hard mode: {exc}")
    from embry0.workflows.qa.orchestrator_helpers import fan_out_subtasks
    from embry0.workflows.qa.qa_yaml_resolve import ResolvedAppConfig

    async def fake_run_subtask(resolved, **kw):
        raise BudgetCallRefusedError(9.9, 10.0)

    resolved = [MagicMock(spec=ResolvedAppConfig, app_name="a", target="managed")]
    with patch("embry0.workflows.qa.orchestrator_helpers.run_subtask", fake_run_subtask):
        (result,) = await fan_out_subtasks(
            resolved, parent_run_id="job-qa", repo="o/r", branch_name="main", max_concurrent=1, config={}
        )
    assert result.error_code == "ERR_BUDGET_CALL_REFUSED", result
    assert getattr(result, "budget_refused", None) == "job", result


# ── #785: the settings the job started with reach each app's sub-task ─────────


@pytest.mark.asyncio
async def test_the_orchestrator_hands_each_app_the_settings_the_job_started_with(monkeypatch):
    """An app's sub-graph starts from a state of its own, and its sandbox's npm variables come from the job's npm
    settings, so the orchestrator hands each app the settings the job read when it started."""
    from embry0.workspace_providers import AffectedSet, WorkspaceApp

    fake_provider = FakeWorkspaceProvider(
        apps=[WorkspaceApp("hub", Path("apps/hub"), "@x/hub"), WorkspaceApp("companion", Path("apps/c"), "@x/c")],
        packages=[],
        affected_result=AffectedSet(
            directly_changed=frozenset({"@x/hub", "@x/c"}),
            cascade_closure=frozenset({"@x/hub", "@x/c"}),
            apps_to_qa=frozenset({"@x/hub", "@x/c"}),
        ),
    )
    monkeypatch.setattr("embry0.workflows.qa.orchestrator.load_provider", lambda name, root, config: fake_provider)
    handed: dict[str, object] = {}

    async def spy_run_subtask(resolved, **kw):
        handed[resolved.app_name] = kw.get("job_settings")
        return SubTaskResult(
            app_name=resolved.app_name, status=SubTaskStatus.PASSED, duration_ms=1, cache_hits=CacheHits()
        )

    monkeypatch.setattr("embry0.workflows.qa.orchestrator_helpers.run_subtask", spy_run_subtask)
    settings = {"npm": {"allow_git": "all", "allow_remote": False}, "account_wait": {"enabled": True}}
    state = {
        "job_id": "22222222-2222-2222-2222-222222222222",
        "repo": "org/repo",
        "branch_name": "main",
        "job_settings": settings,
        "qa": {"qa_yaml_v2_raw": _QA_YAML_V2, "changed_files": ["apps/hub/app/page.tsx"]},
    }
    repo_mock = AsyncMock()
    repo_mock.upsert_with_boot_phase = AsyncMock()

    out = await qa_orchestrator_node(state, {"configurable": {"qa_app_results_repo": repo_mock}})

    assert out["qa"]["outcome"]["overall_status"] == "passed", out["qa"]["outcome"]
    assert handed == {"hub": settings, "companion": settings}, f"each app must get the job's settings: {handed}"


@pytest.mark.asyncio
async def test_a_sub_task_s_own_state_carries_the_settings_it_was_handed(monkeypatch):
    """fan_out_subtasks -> run_subtask -> the sub-graph's first state: the settings reach the state its nodes read
    them from with job_section."""
    import inspect

    from embry0.workflows.qa import subtask_graph

    missing = [
        f.__name__
        for f in (fan_out_subtasks, subtask_graph.run_subtask)
        if "job_settings" not in inspect.signature(f).parameters
    ]
    assert not missing, f"{missing} take no job_settings: the job's settings cannot reach an app's sub-task"
    started: list[dict] = []

    class _Graph:
        async def ainvoke(self, initial, config):
            started.append(dict(initial))
            result = SubTaskResult(
                app_name=initial["app_name"], status=SubTaskStatus.PASSED, duration_ms=1, cache_hits=CacheHits()
            )
            return {**initial, "subtask_result": result}

    monkeypatch.setattr(subtask_graph, "_get_subgraph", lambda: _Graph())
    settings = {"npm": {"allow_git": "root", "allow_remote": "root"}}

    await fan_out_subtasks(
        [_resolved("hub")],
        parent_run_id="run-785",
        repo="org/repo",
        branch_name="main",
        job_settings=settings,
        max_concurrent=1,
        config={},
    )

    assert [s.get("job_settings") for s in started] == [settings], (
        f"the sub-task's first state must carry the job's settings: {[s.get('job_settings') for s in started]}"
    )
