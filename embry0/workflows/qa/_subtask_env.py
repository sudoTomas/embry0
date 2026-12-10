"""Shared sandbox-env builder for QA pipelines.

QA sandbox allocation (init_orchestrator_node, acquire_sandbox_node) and the
onboarding smoke boot use the same env shape:

  - User-supplied env vars (filtered for safety via _filter_user_env_for_sandbox)
  - The npm variables of the repository's npm settings (#785)
  - EMBRY0_GIT_PROXY_URL (if proxy is configured)
  - QA_JOB_ID, QA_ATTEMPT_N, QA_NETWORK_NAME (infrastructure vars consumed by
    in-sandbox code and post-run log capture)
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from embry0.workflows.qa.browser_backends import DEFAULT_BROWSER_BACKEND, backend_for

# Where the storageState JSON lives inside the sandbox (EMB-40). Under
# /workspace/.qa so shared-volume fan-outs keep it per-subtask (tmpfs overlay)
# and the QA agent's Edit whitelist covers it. Exported to the sandbox as
# QA_STORAGE_STATE_PATH (login-command contract) and PLAYWRIGHT_MCP_STORAGE_STATE
# (read natively by the playwright-mcp stdio server at browser-context creation).
QA_STORAGE_STATE_PATH = "/workspace/.qa/storage-state.json"


def build_qa_sandbox_env(
    *,
    user_env_vars: Any,
    git_proxy_url: str | None,
    qa_job_id: str,
    attempt_n: int,
    qa_network_name: str,
    turbo_remote_config: Any = None,
    storage_state: bool = False,
    browser_backend: str = DEFAULT_BROWSER_BACKEND,
    npm_env: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Build the env dict passed to SandboxManager.create() for QA sandboxes.

    `user_env_vars` may be a list (API shape) or dict (legacy shape) or None;
    delegates filtering to _filter_user_env_for_sandbox which handles both.

    `git_proxy_url` empty/None → no `EMBRY0_GIT_PROXY_URL` key (clones fall
    back to plain HTTPS for public repos; private clones will fail).

    `qa_network_name` is "" for process-mode sandboxes (the env var is set
    anyway since callers may rely on its presence; downstream code branches
    on `mode`, not on this var being non-empty).

    `turbo_remote_config` (TurboRemoteConfig | None) — if provided, adds
    TURBO_API/TURBO_TEAM/TURBO_TOKEN env vars for Turbo remote cache.

    `storage_state` — True when the resolved app config declares an `auth:`
    block (EMB-40); adds QA_STORAGE_STATE_PATH + PLAYWRIGHT_MCP_STORAGE_STATE
    so the login step knows where to write and playwright-mcp seeds the
    browser context from that file.

    `npm_env` — the variables of the repository's npm settings
    (``NpmSettings.environment``, #785): whether npm in the sandbox may
    install git and URL dependencies. Empty or None sets none.
    """
    from embry0.cache.turbo_remote import turbo_env_vars
    from embry0.workflows.issue_to_pr.nodes import _filter_user_env_for_sandbox

    env = _filter_user_env_for_sandbox(
        user_env_vars or [],
        qa_active=True,
    )
    env.update(npm_env or {})
    if git_proxy_url:
        env["EMBRY0_GIT_PROXY_URL"] = git_proxy_url
    env.update(
        {
            "QA_JOB_ID": qa_job_id,
            "QA_ATTEMPT_N": str(attempt_n),
            "QA_NETWORK_NAME": qa_network_name,
        }
    )
    env.update(turbo_env_vars(turbo_remote_config))
    # #233: backend-specific runtime env (e.g. vibium's
    # VIBIUM_CHROME_ARGS=--no-sandbox; empty for playwright).
    backend = backend_for(browser_backend)
    env.update(backend.env)
    if storage_state:
        env["QA_STORAGE_STATE_PATH"] = QA_STORAGE_STATE_PATH
        # Backend-specific announcement of the state file (for playwright:
        # PLAYWRIGHT_MCP_STORAGE_STATE + PLAYWRIGHT_MCP_ISOLATED=1 — the
        # isolated-context requirement and its verification history live
        # with the registry entry in browser_backends.py; empty for vibium,
        # whose restore is a tool call reading QA_STORAGE_STATE_PATH).
        env.update(backend.storage_state_environ(QA_STORAGE_STATE_PATH))
    return env
