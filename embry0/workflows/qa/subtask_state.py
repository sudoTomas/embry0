"""Sub-task state definition and state-construction helpers.

Extracted from subtask_nodes.py to isolate the pure data-shape / helper
responsibilities from the LangGraph node functions.

Exports:
  - SubTaskState       — LangGraph TypedDict for one per-app sub-task run.
  - initial_state_for_app(...)  — build the initial state dict.
  - _synth_v1_qa_yaml(resolved) — map v2 ResolvedAppConfig onto v1 qa.yaml dict.
  - _build_job_json_payload(...)  — assemble the job.json content dict.
"""

from __future__ import annotations

import time
from typing import Annotated, Any, TypedDict

from embry0.orchestration.channels import FoldingLastValue
from embry0.workflows.qa.qa_yaml_resolve import ResolvedAppConfig
from embry0.workflows.qa.subtask_result_schema import (
    SubTaskResult,
    SubTaskStatus,
)


class SubTaskState(TypedDict, total=False):
    """LangGraph state for one sub-task subgraph instance.

    `total=False` because the subgraph mutates the dict step by step. Every key
    uses ``FoldingLastValue`` so a concurrent superstep update folds with a
    warning instead of raising ``INVALID_CONCURRENT_GRAPH_UPDATE`` (#304, #892).
    """

    # Inputs (set in initial_state_for_app)
    app_name: Annotated[str, FoldingLastValue]
    parent_run_id: Annotated[str, FoldingLastValue]
    resolved: Annotated[ResolvedAppConfig, FoldingLastValue]
    repo: Annotated[str, FoldingLastValue]
    branch_name: Annotated[str | None, FoldingLastValue]
    user_env_vars: Annotated[list[dict[str, str]] | dict[str, str] | None, FoldingLastValue]
    # Per-agent model override from job creation (JobCreateRequest.agent_models).
    # Sub-task states are built fresh per app, so the parent's override must be
    # threaded explicitly for run_agent_node to see it.
    agent_models_override: Annotated[dict[str, str] | None, FoldingLastValue]
    # #785: the settings the job read when it started (embry0.services.job_settings), threaded in for the same
    # reason, so a sub-task node reads them with job_section as the job's own nodes do: its npm settings.
    job_settings: Annotated[dict[str, Any] | None, FoldingLastValue]
    prebaked_image_tag: Annotated[str | None, FoldingLastValue]
    # Phase-2 C3: shared-volume cache layer.  Set by qa_orchestrator_node when
    # cfg.cache.shared_volume.enabled and the volume has been warmed.  When set,
    # acquire_sandbox_node mounts the volume at /workspace and skips git clone.
    shared_volume_name: Annotated[str | None, FoldingLastValue]
    # #371: the commit this round tests (qa["head_sha"]). acquire_sandbox_node
    # pins a workspace it checks out itself to this commit, and fails the
    # sub-task when the workspace (a shared volume included) holds another.
    expected_head_sha: Annotated[str | None, FoldingLastValue]
    # Phase-2 E1: turbo_remote enabled flag from cache: turbo_remote: enabled.
    # When True, acquire_sandbox_node injects TURBO_* env vars (sourced from
    # os.environ TURBO_API/TURBO_TEAM/TURBO_TOKEN).  When False, no Turbo vars
    # are injected — opinionated Phase-2 decision: boolean gate only; secret
    # plumbing via embry0 secret store is deferred to Phase 3.
    turbo_remote_enabled: Annotated[bool, FoldingLastValue]

    # Set by acquire_sandbox_node
    sandbox_id: Annotated[str | None, FoldingLastValue]
    sandbox_token: Annotated[str | None, FoldingLastValue]
    artifact_prefix: Annotated[str | None, FoldingLastValue]
    head_sha: Annotated[str | None, FoldingLastValue]
    # Mixed-value: bool for prebaked_image/shared_volume, list[str] for
    # turbo_remote_hits/turbo_remote_misses (populated by run_qa_node).
    cache_hits_partial: Annotated[dict[str, Any] | None, FoldingLastValue]

    # Set by boot_app_node on success
    boot_outcome: Annotated[str | None, FoldingLastValue]  # "passed" | "timeout" | "startup_failed"
    boot_duration_ms: Annotated[int | None, FoldingLastValue]
    # Phase 5A: stash the full BootResult for collect_artifacts_node so the
    # dashboard's boot drill-down can render attempts / failed_checks /
    # stdout tail. Set on every boot_app_node return path.
    boot_result: Annotated[Any, FoldingLastValue]  # embry0.workflows.qa.boot.BootResult — Any here to
    # avoid an import cycle in this lightweight state module.
    boot_phase: Annotated[dict[str, Any] | None, FoldingLastValue]  # populated by collect_artifacts_node
    # #238: MinIO key of the best-effort boot-failure screenshot
    # ("<prefix>screenshots/boot-failure.png"), set by boot_app_node on the
    # timeout/startup_failed paths; None when capture failed or was skipped.
    boot_diagnostic_screenshot_path: Annotated[str | None, FoldingLastValue]
    # on the boot-failure paths and threaded into emit_result_node.

    # Set by exploratory_qa_node (forwarded from legacy qa_node return)
    agent_outputs: Annotated[list[dict[str, Any]], FoldingLastValue]
    # #643: extra QA agent runs granted after an environmental failure (0 or 1).
    agent_transient_retries: Annotated[int, FoldingLastValue]

    # Set by any failing node
    status: Annotated[SubTaskStatus | None, FoldingLastValue]
    failure_summary: Annotated[str | None, FoldingLastValue]
    completed_at: Annotated[float | None, FoldingLastValue]

    # Set by collect_artifacts_node on success path
    raw_result: Annotated[dict[str, Any], FoldingLastValue]

    # Set by emit_result_node
    started_at: Annotated[float, FoldingLastValue]
    subtask_result: Annotated[SubTaskResult, FoldingLastValue]


def initial_state_for_app(
    *,
    resolved: ResolvedAppConfig,
    parent_run_id: str,
    repo: str,
    branch_name: str | None = None,
    user_env_vars: Any = None,
    agent_models_override: dict[str, str] | None = None,
    prebaked_image_tag: str | None = None,
    shared_volume_name: str | None = None,
    turbo_remote_enabled: bool = False,
    expected_head_sha: str | None = None,
    job_settings: dict[str, Any] | None = None,
) -> SubTaskState:
    return {
        "app_name": resolved.app_name,
        "parent_run_id": parent_run_id,
        "resolved": resolved,
        "repo": repo,
        "branch_name": branch_name,
        "user_env_vars": user_env_vars,
        "agent_models_override": agent_models_override,
        "job_settings": job_settings,
        "prebaked_image_tag": prebaked_image_tag,
        "shared_volume_name": shared_volume_name,
        "turbo_remote_enabled": turbo_remote_enabled,
        "expected_head_sha": expected_head_sha,
        "status": None,
        "started_at": time.monotonic(),
        "completed_at": None,
        "failure_summary": None,
        "raw_result": {},
        "sandbox_id": None,
        "sandbox_token": None,
        "artifact_prefix": None,
        "head_sha": None,
        "cache_hits_partial": None,
        "boot_outcome": None,
        "boot_duration_ms": None,
        "agent_outputs": [],
    }


def _synth_v1_qa_yaml(resolved: ResolvedAppConfig) -> dict[str, Any]:
    """Construct the v1-shaped qa.yaml dict that run_boot_phase + the
    agent pipeline consume. Maps v2 ResolvedAppConfig fields onto v1 keys.
    """
    qa_yaml: dict[str, Any] = {
        "version": 1,
        "mode": resolved.mode,
        "target": resolved.target,
        "sandbox_profile": resolved.sandbox_profile,
        "frontend_url": resolved.frontend_url,
        "startup": {
            # Deployed targets have no boot_command (EMB-27); the empty
            # string makes run_boot_phase skip straight to ready_checks.
            "command": resolved.boot_command or "",
            "ready_checks": [rc.model_dump() for rc in resolved.ready_checks],
            "boot_timeout_seconds": resolved.boot_timeout_seconds,
        },
        "acceptance_criteria_template": list(resolved.acceptance_criteria),
        "qa_required": "always",
        # #233: qa_node reads this off qa["qa_yaml_parsed"] to wire the
        # agent definition to the selected backend. Legacy v1 documents
        # never carry the key — qa_node falls back to the default backend.
        "browser_backend": resolved.browser_backend,
    }
    if resolved.seed_command:
        qa_yaml["seed"] = {
            "command": resolved.seed_command,
            "timeout_seconds": 120,
        }
    if resolved.e2e is not None:
        qa_yaml["e2e"] = {
            "command": resolved.e2e.command,
            "timeout_seconds": resolved.e2e.timeout_seconds,
        }
    return qa_yaml


def _build_job_json_payload(
    *,
    sub_job_id: str,
    attempt_n: int,
    qa_yaml: dict[str, Any],
    resolved: ResolvedAppConfig,
    sandbox_token: str,
    presign_refresh_url: str | None = None,
    changed_files: list[str] | None = None,
) -> dict[str, Any]:
    """Construct the job.json content the in-sandbox agent reads.

    Parameterized so each sub-task builds its own job.json content.
    """
    return {
        "schema_version": 1,
        "job_id": sub_job_id,
        "attempt_n": attempt_n,
        "mode": qa_yaml["mode"],
        "target": qa_yaml.get("target", "managed"),
        "frontend_url": qa_yaml["frontend_url"],
        "qa_yaml": qa_yaml,
        "acceptance_criteria": list(resolved.acceptance_criteria),
        "guardrails": list(resolved.guardrails),
        "changed_files": list(changed_files or []),
        "sandbox_token": sandbox_token,
        "presign_refresh_url": presign_refresh_url,
        # EMB-40: True when an auth: block is configured — the browser context
        # is seeded with a storageState and the agent must NOT drive login.
        "pre_authenticated": resolved.auth is not None,
        # #229: the resolved browser backend (job override > app_local > app >
        # defaults > deployment default) — the in-sandbox agent's mode signal.
        "browser_backend": resolved.browser_backend,
    }
