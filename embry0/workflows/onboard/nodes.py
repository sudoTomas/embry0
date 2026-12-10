"""Onboard workflow nodes (EMB-50).

Graph: init_onboard → analyze → validate → smoke → write_config → END,
with validate/smoke failures routing back to analyze (error feedback in
state) up to MAX_ROUNDS attempts.

The sandbox is created once in init and reused across rounds — the repo
clone never changes; only /workspace/.onboard/qa.yaml is rewritten by the
agent. Smoke runs boot + ready checks only (embry0.workflows.qa.boot.
run_boot_phase — the exact machinery a real QA run uses) for each managed
app, in a fresh throwaway sandbox per app so an aborted boot can't poison
the analysis sandbox. The generated config only reaches the external store
(= becomes active) after schema validation AND smoke pass. In propose mode
(``state['onboard_propose']``, ADR 0019) it never reaches it from here: the
runner stores the draft as a setup proposal, and a person applies it.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from typing import Any

import structlog
from langchain_core.runnables import RunnableConfig
from langgraph.config import get_stream_writer

from embry0.execution import events
from embry0.services.account_waits import AccountWait, AccountWaitInterrupt
from embry0.services.job_settings import job_section
from embry0.services.shared_build_cache import (
    SharedBuildCacheRefused,
    keeps_the_shared_cache,
    leaves_the_shared_cache,
)
from embry0.settings.sections.npm import NPM
from embry0.storage.database import StoredValueTooDeep
from embry0.workflows.pipeline_graphs import onboard_pipeline_graph

logger = structlog.get_logger(__name__)

MAX_ROUNDS = 3
ANALYZE_TIMEOUT_SECONDS = 1800
ANALYZE_MAX_TURNS = 120


def _writer() -> Callable[[dict[str, Any]], Any]:
    try:
        return get_stream_writer()
    except RuntimeError:  # outside a LangGraph runnable (unit tests)
        return lambda _event: None


def _onboard_state(state: dict[str, Any]) -> dict[str, Any]:
    return dict(state.get("onboard") or {})


def _fail(state: dict[str, Any], summary: str) -> dict[str, Any]:
    ob = _onboard_state(state)
    ob["final_status"] = "failed"
    ob["failure_summary"] = summary
    logger.error("onboard_failed", job_id=state.get("job_id"), summary=summary)
    _writer()(events.error(message=summary))
    return {"onboard": ob}


async def init_onboard_node(state: dict[str, Any], config: RunnableConfig) -> dict[str, Any]:
    """Create the analysis sandbox and clone the target repo into it."""
    from embry0.safety.error_codes import ErrorCode
    from embry0.services.forge_resolver import resolve_forge
    from embry0.storage.repositories.repos import UnregisteredRepoError
    from embry0.workflows.qa._subtask_prep import prep_qa_sandbox_clone

    configurable = (config or {}).get("configurable", {}) if isinstance(config, dict) else {}
    docker = configurable.get("docker")
    sandbox_mgr = configurable.get("sandbox_manager")
    profiles_repo = configurable.get("profiles_repo")
    proxy_mgr = configurable.get("proxy_manager")

    job_id = state.get("job_id")
    repo = state.get("repo")
    branch = state.get("branch_name") or "main"

    if not all([docker, sandbox_mgr, profiles_repo, job_id, repo]):
        return _fail(state, "init_onboard missing required deps or state")
    assert docker is not None and sandbox_mgr is not None and profiles_repo is not None
    assert isinstance(job_id, str) and isinstance(repo, str)

    writer = _writer()
    writer(events.node_started(node="init_onboard"))
    writer(events.pipeline_graph(graph=onboard_pipeline_graph(job_id), node="init_onboard"))

    profile = await profiles_repo.get("slim")
    if profile is None:
        return _fail(state, "onboard bootstrap profile 'slim' not found")

    # Spec 3.6: the analysis sandbox clones the target repo, so it needs the
    # repo's forge. Failing here (before any allocation) is the whole point of
    # ERR_REPO_UNREGISTERED — onboarding an unregistered repo used to clone
    # github.com and report "onboard sandbox init failed: ..." instead.
    gitlab_url = getattr(configurable.get("embry0_config"), "gitlab_url", "") or ""
    try:
        forge = await resolve_forge(configurable.get("repos_repo"), repo, job_id=job_id)
    except UnregisteredRepoError as exc:
        return _fail(state, f"{ErrorCode.REPO_UNREGISTERED}: {exc}")

    git_proxy_url = getattr(proxy_mgr, "git_proxy_url", "") if proxy_mgr else ""
    # #785: the onboarding agent may install the repository's dependencies, under its npm settings.
    env: dict[str, str] = job_section(state, NPM).environment()
    if git_proxy_url:
        env["EMBRY0_GIT_PROXY_URL"] = git_proxy_url

    try:
        container_id, sandbox_token = await sandbox_mgr.create(
            job_id,
            profile=profile,
            env=env,
            repo=repo,
            forge=forge,
            llm_providers=tuple(configurable.get("llm_providers") or ()),
        )
        await prep_qa_sandbox_clone(
            docker=docker,
            proxy_mgr=proxy_mgr,
            container_id=container_id,
            sandbox_token=sandbox_token,
            job_id=job_id,
            repo=repo,
            branch=branch,
            is_dind=False,
            qa_net="",
            prefs_repo=configurable.get("repo_preferences_repo"),
            forge=forge,
            gitlab_url=gitlab_url,
            forge_credential=(
                sandbox_mgr.last_forge_credential(container_id)
                if hasattr(sandbox_mgr, "last_forge_credential")
                else None
            ),
        )
        await docker.run_cmd(
            docker.build_exec_cmd(container_id, ["mkdir", "-p", "/workspace/.onboard"]),
            timeout=10,
        )
    except Exception as exc:  # noqa: BLE001
        return _fail(state, f"onboard sandbox init failed: {exc}")

    ob = _onboard_state(state)
    ob.update({"sandbox_id": container_id, "round": 0, "final_status": "pending"})
    writer(events.node_completed(node="init_onboard"))
    return {"onboard": ob, "sandbox_container_id": container_id}


async def analyze_node(state: dict[str, Any], config: RunnableConfig) -> dict[str, Any]:
    """Run the onboarding agent in the analysis sandbox (one round)."""
    from embry0.orchestration.nodes.agent import agent_attempt, run_agent_node
    from embry0.storage.repositories.agent_definitions import AgentDefinitionsRepository

    ob = _onboard_state(state)
    if ob.get("final_status") == "failed":
        return {}

    configurable = (config or {}).get("configurable", {}) if isinstance(config, dict) else {}
    agent_runner = configurable.get("agent_runner")
    db = configurable.get("db")
    credentials = configurable.get("credentials") or {}
    if agent_runner is None or db is None:
        return _fail(state, "analyze requires agent_runner + db in config['configurable']")

    defs_repo = AgentDefinitionsRepository(db)
    agent_definition = await defs_repo.get("onboarding")
    if agent_definition is None:
        return _fail(state, "onboarding agent_definition missing — restart orchestrator to re-seed")

    round_n = int(ob.get("round") or 0) + 1
    repo = state.get("repo", "")
    branch = state.get("branch_name") or "main"

    prompt = (
        f"Analyze the repository {repo} (branch {branch}) cloned at /workspace "
        "and draft its qa.yaml v2 per your system prompt. Write "
        "/workspace/.onboard/qa.yaml and /workspace/.onboard/notes.md."
        "\n\nEvery app with target: deployed must carry this guardrail: "
        "'Only look. Never press Send, Save, Submit or Delete, and never submit a form.'"
    )

    # This deployment's actual profiles — the agent cannot know them, and the
    # QA agent needs a browser, so any profile not built on embry0-sandbox-qa
    # fails the pipeline's capability check (orchestrator.py, EMB-34 fix #3).
    profiles_repo = configurable.get("profiles_repo")
    if profiles_repo is not None:
        try:
            rows = await profiles_repo.list()
        except StoredValueTooDeep:
            raise  # onboarding would offer no profiles (#527)
        except Exception as exc:  # noqa: BLE001
            logger.warning("onboard_profile_catalog_unavailable", error=str(exc))
            rows = []
        if rows:
            lines = []
            for row in rows:
                base = str(row.get("base_image") or "")
                qa_ok = "QA-capable (has browser)" if "embry0-sandbox-qa" in base else "boot-only, NO browser"
                # Network fit matters as much as the browser: a mode:process
                # app clones + boots inside the sandbox itself, which needs
                # direct internet (the sandbox-internet network). dind-only
                # profiles get egress through nested Docker instead — pairing
                # one with mode:process hangs the clone (observed on
                # job-66f603a7730d: qa-jvm + process → github.com unreachable).
                nets = row.get("extra_networks") or []
                if isinstance(nets, str):
                    nets = [nets]
                if "sandbox-internet" in nets:
                    net_fit = "internet egress (fits mode: process)"
                elif row.get("dind_enabled"):
                    net_fit = "dind-only egress (fits mode: dind ONLY)"
                else:
                    net_fit = "NO internet egress"
                lines.append(f"- {row.get('name')}: {qa_ok}; {net_fit}")
            prompt += (
                "\n\nSandbox profiles available on this deployment:\n"
                + "\n".join(lines)
                + "\nEvery profile the config resolves for an app MUST be QA-capable "
                "(built on embry0-sandbox-qa) — the QA agent drives a browser, and the "
                "pipeline rejects browserless profiles before spending any boot time. "
                "Match the profile's egress to the app's mode: process-mode apps need a "
                "profile with internet egress; dind-only profiles pair with mode: dind."
            )

    feedback = ob.get("last_error")
    if feedback:
        prompt += (
            f"\n\nATTEMPT {round_n} — your previous draft was rejected. "
            "Fix the config; the errors below are ground truth:\n\n" + feedback
        )

    writer = _writer()
    attempt = agent_attempt(state, "onboarding")
    writer(events.node_started(node="analyze", agent="onboarding", attempt=attempt, round=round_n))

    try:
        out = await run_agent_node(
            state=state,
            agent_runner=agent_runner,
            agent_type="onboarding",
            node="analyze",
            prompt=prompt,
            agent_definition=agent_definition,
            max_turns=ANALYZE_MAX_TURNS,
            timeout_seconds=ANALYZE_TIMEOUT_SECONDS,
            on_event=writer,
            credentials=credentials,
            config=config,
        )
    except Exception as exc:  # noqa: BLE001
        return _fail(state, f"onboarding agent crashed: {exc}")

    ob["round"] = round_n
    writer(events.node_completed(node="analyze", agent="onboarding", attempt=attempt, round=round_n))
    outputs = out.get("agent_outputs", []) or []
    wait = (outputs[-1] if outputs else {}).get("account_wait")
    if wait:
        # Spent account waits (spec 2026-10-25, addendum): the agent's account
        # was spent with nothing ready to move to. Straight to cleanup, which
        # parks the job once the sandbox is gone; no round is spent on it.
        failed = _fail(state, "the onboarding agent's LLM account is spent; the job waits for it")
        failed["onboard"].update(round=round_n, account_wait=wait)
        return {**failed, "agent_outputs": outputs}
    return {"onboard": ob, "agent_outputs": outputs}


async def validate_node(state: dict[str, Any], config: RunnableConfig) -> dict[str, Any]:
    """Read the draft back from the sandbox and schema-validate it."""
    from embry0.workflows.qa.qa_yaml_v2 import parse_qa_yaml_v2

    ob = _onboard_state(state)
    if ob.get("final_status") == "failed":
        return {}

    configurable = (config or {}).get("configurable", {}) if isinstance(config, dict) else {}
    docker = configurable.get("docker")
    sandbox_id = ob.get("sandbox_id")
    if docker is None or not sandbox_id:
        return _fail(state, "validate missing docker or sandbox_id")

    writer = _writer()
    writer(events.node_started(node="validate"))

    try:
        yaml_text = await docker.run_cmd(
            docker.build_exec_cmd(sandbox_id, ["cat", "/workspace/.onboard/qa.yaml"]),
            timeout=10,
        )
    except Exception as exc:  # noqa: BLE001
        ob["last_error"] = f"/workspace/.onboard/qa.yaml was not written or is unreadable: {exc}"
        ob["validated"] = False
        writer(events.node_completed(node="validate", ok=False))
        return {"onboard": ob}

    try:
        cfg = parse_qa_yaml_v2(yaml_text, writing=True)  # the setup it proposes is stored as written
    except Exception as exc:  # noqa: BLE001
        ob["last_error"] = f"schema validation failed:\n{exc}"
        ob["validated"] = False
        writer(events.node_completed(node="validate", ok=False))
        return {"onboard": ob}

    # Read notes.md best-effort — it rides into the job record for humans.
    notes = ""
    try:
        notes = await docker.run_cmd(
            docker.build_exec_cmd(sandbox_id, ["cat", "/workspace/.onboard/notes.md"]),
            timeout=10,
        )
    except Exception:  # noqa: BLE001
        pass

    ob.update(
        {
            "validated": True,
            "last_error": None,
            "qa_yaml_text": yaml_text,
            "qa_yaml_parsed": cfg.model_dump(mode="json"),
            "notes_md": notes,
        }
    )
    writer(events.node_completed(node="validate", ok=True))
    return {"onboard": ob}


async def smoke_node(state: dict[str, Any], config: RunnableConfig) -> dict[str, Any]:
    """Boot + ready-checks smoke for each managed app in the draft config.

    Reuses run_boot_phase — the exact boot machinery of a real QA run —
    in a fresh throwaway sandbox per app (the app's own sandbox_profile,
    fresh clone). Deployed apps get a ready-check-only liveness poll from
    the analysis sandbox. No QA agent runs — this is "ready checks only".
    """
    from embry0.safety.error_codes import ErrorCode
    from embry0.services.forge_resolver import resolve_forge
    from embry0.storage.repositories.repos import UnregisteredRepoError
    from embry0.workflows.qa._subtask_prep import prep_qa_sandbox_clone
    from embry0.workflows.qa.boot import run_boot_phase
    from embry0.workflows.qa.qa_yaml_resolve import resolve_app_config
    from embry0.workflows.qa.qa_yaml_v2 import STORED, QAYamlConfigV2
    from embry0.workflows.qa.subtask_state import _synth_v1_qa_yaml

    ob = _onboard_state(state)
    if ob.get("final_status") == "failed" or not ob.get("validated"):
        return {}
    if state.get("skip_smoke"):
        ob["smoke"] = {"skipped": True}
        return {"onboard": ob}

    configurable = (config or {}).get("configurable", {}) if isinstance(config, dict) else {}
    docker = configurable.get("docker")
    sandbox_mgr = configurable.get("sandbox_manager")
    profiles_repo = configurable.get("profiles_repo")
    proxy_mgr = configurable.get("proxy_manager")
    job_id = state.get("job_id", "")
    repo = state.get("repo", "")
    branch = state.get("branch_name") or "main"

    if not all([docker, sandbox_mgr, profiles_repo]):
        return _fail(state, "smoke missing docker/sandbox_manager/profiles_repo")
    assert docker is not None and sandbox_mgr is not None and profiles_repo is not None

    # Resolved once for the whole smoke run: every managed app gets a fresh
    # sandbox + clone of the same repo. Kept outside the per-app try so an
    # unregistered repo fails the job rather than being recorded as N
    # per-app "smoke infra error" strings.
    gitlab_url = getattr(configurable.get("embry0_config"), "gitlab_url", "") or ""
    try:
        forge = await resolve_forge(configurable.get("repos_repo"), repo, job_id=job_id)
    except UnregisteredRepoError as exc:
        return _fail(state, f"{ErrorCode.REPO_UNREGISTERED}: {exc}")

    cfg = QAYamlConfigV2.model_validate(ob["qa_yaml_parsed"], context=STORED)
    writer = _writer()
    writer(events.node_started(node="smoke"))

    failures: list[str] = []
    results: dict[str, str] = {}

    # Same capability rule the QA orchestrator enforces (EMB-34 fix #3): the
    # QA agent drives a browser, so a config resolving to a profile not built
    # on embry0-sandbox-qa would pass boot smoke here and then fail every real
    # QA run. Reject it now, with the pipeline's own wording, so the agent's
    # retry round fixes the profile.
    for app_name in cfg.apps:
        try:
            resolved = resolve_app_config(app_name, cfg, None)
        except (ValueError, KeyError):
            continue  # the boot loop below reports resolve errors
        profile = await profiles_repo.get(resolved.sandbox_profile)
        if profile is None:
            continue  # boot loop reports missing profiles
        base_image = str(profile.get("base_image") or "")
        if "embry0-sandbox-qa" not in base_image:
            results[app_name] = "profile_browserless"
            failures.append(
                f"app {app_name!r}: profile {resolved.sandbox_profile!r} "
                f"(base_image {base_image!r}) has no browser, but the QA agent "
                "requires Playwright — use a profile built on embry0-sandbox-qa"
            )
    if failures:
        ob["smoke"] = {"results": results, "failures": failures}
        ob["last_error"] = "smoke run rejected the config before boot:\n- " + "\n- ".join(failures)
        ob["validated"] = False
        writer(events.node_completed(node="smoke", ok=False))
        return {"onboard": ob}

    for app_name in cfg.apps:
        try:
            resolved = resolve_app_config(app_name, cfg, None)
        except (ValueError, KeyError) as exc:
            # e.g. a managed app whose merged ready_checks is empty by omission
            # — resolve-time errors are config errors, feed them back.
            results[app_name] = "resolve_error"
            failures.append(f"app {app_name!r}: config resolve failed — {exc}")
            continue
        smoke_job_id = f"{job_id}__smoke_{app_name}"
        v1_yaml = _synth_v1_qa_yaml(resolved)

        if resolved.target == "deployed":
            # Liveness-only: poll ready checks from the analysis sandbox
            # (empty startup.command makes run_boot_phase skip the launch).
            v1_yaml["startup"]["boot_timeout_seconds"] = min(resolved.boot_timeout_seconds, 120)
            boot = await run_boot_phase(
                qa_yaml=v1_yaml,
                container_id=ob["sandbox_id"],
                docker=docker,
            )
            results[app_name] = boot.outcome
            if boot.outcome != "passed":
                failures.append(
                    f"app {app_name!r} (deployed): ready checks failed — "
                    f"{boot.error_message or boot.outcome}; failed_checks={boot.failed_checks}"
                )
            continue

        profile = await profiles_repo.get(resolved.sandbox_profile)
        if profile is None:
            failures.append(
                f"app {app_name!r}: sandbox_profile {resolved.sandbox_profile!r} does not exist on this deployment"
            )
            results[app_name] = "profile_missing"
            continue

        container_id = None
        try:
            from embry0.workflows.qa._subtask_env import build_qa_sandbox_env

            # Same env construction as a real QA sub-task sandbox — the smoke
            # boot must see the repo's env vars (scope-filtered) or apps that
            # need credentials to start would fail smoke spuriously.
            env = build_qa_sandbox_env(
                user_env_vars=state.get("user_env_vars"),
                git_proxy_url=getattr(proxy_mgr, "git_proxy_url", "") if proxy_mgr else "",
                qa_job_id=smoke_job_id,
                attempt_n=1,
                qa_network_name="",
                npm_env=job_section(state, NPM).environment(),
            )
            container_id, sandbox_token = await sandbox_mgr.create(
                smoke_job_id,
                profile=profile,
                env=env,
                repo=repo,
                forge=forge,
                llm_providers=tuple(configurable.get("llm_providers") or ()),
                parent_job_id=job_id,
            )
            await prep_qa_sandbox_clone(
                docker=docker,
                proxy_mgr=proxy_mgr,
                container_id=container_id,
                sandbox_token=sandbox_token,
                job_id=smoke_job_id,
                repo=repo,
                branch=branch,
                is_dind=False,
                qa_net="",
                prefs_repo=configurable.get("repo_preferences_repo"),
                forge=forge,
                gitlab_url=gitlab_url,
                forge_credential=(
                    sandbox_mgr.last_forge_credential(container_id)
                    if hasattr(sandbox_mgr, "last_forge_credential")
                    else None
                ),
            )
            boot = await run_boot_phase(
                qa_yaml=v1_yaml,
                container_id=container_id,
                docker=docker,
            )
            results[app_name] = boot.outcome
            if boot.outcome != "passed":
                failures.append(
                    f"app {app_name!r}: boot/ready smoke failed ({boot.outcome}) — "
                    f"{boot.error_message or 'no detail'}; failed_checks={boot.failed_checks}; "
                    f"boot_command={resolved.boot_command!r}, "
                    f"ready_checks={[rc.http for rc in resolved.ready_checks]}"
                )
        except Exception as exc:  # noqa: BLE001
            results[app_name] = "infra_error"
            failures.append(f"app {app_name!r}: smoke infra error — {exc}")
        finally:
            if container_id:
                try:
                    await sandbox_mgr.destroy(container_id)
                except Exception:  # noqa: BLE001
                    logger.warning("onboard_smoke_sandbox_cleanup_failed", container_id=container_id)

    ob["smoke"] = {"results": results, "failures": failures}
    if failures:
        ob["last_error"] = "smoke run (boot + ready checks) failed:\n- " + "\n- ".join(failures)
        ob["validated"] = False
    writer(events.node_completed(node="smoke", ok=not failures))
    return {"onboard": ob}


async def write_config_node(state: dict[str, Any], config: RunnableConfig) -> dict[str, Any]:
    """Persist the validated + smoked config into the embry0 DB (RAV-1251).

    In propose mode it writes nothing and only marks the draft ready: the
    runner stores it on the job's setup proposal (ADR 0019).
    """
    from embry0.api.schemas.repo_path import validate_repo_path

    ob = _onboard_state(state)
    if ob.get("final_status") == "failed":
        return {}

    writer = _writer()
    writer(events.node_started(node="write_config"))

    def _failed(summary: str) -> dict[str, Any]:
        writer(events.node_completed(node="write_config", ok=False))
        return _fail(state, summary)

    if not ob.get("validated"):
        return _failed(ob.get("last_error") or "config never passed validation")

    repo = state.get("repo", "")
    # Defense-in-depth (kept from the retired file store's path guard): the
    # upsert auto-registers the repo, so a malformed name must not reach it.
    # Spec 3.5's shared rule, not a local copy — the two-segment regex this
    # replaced rejected GitLab subgroup paths like "group/subgroup/name", so
    # onboarding a nested repo died here after the sandbox work had passed.
    # It still rejects traversal, empty segments and single-segment names.
    try:
        validate_repo_path(repo)
    except ValueError as exc:
        return _failed(f"unsafe repo name {repo!r} — {exc}")
    if state.get("onboard_propose"):
        ob.update({"final_status": "completed", "store_path": "proposal"})
        writer(events.progress(message="Test setup ready for review", node="write_config"))
        logger.info("onboard_config_proposed", job_id=state.get("job_id"), repo=repo)
        writer(events.node_completed(node="write_config", ok=True))
        return {"onboard": ob}
    configurable = (config or {}).get("configurable", {}) if isinstance(config, dict) else {}
    qa_configs_repo = configurable.get("qa_configs_repo")
    if qa_configs_repo is None:
        return _failed("qa_configs_repo unavailable — cannot persist the config")
    text = ob["qa_yaml_text"]
    # The draft comes from the repository, so onboarding never turns the shared build cache on, whoever started the
    # job; a job a key with a repository allowlist started also replaces no setup that has it on (checked on the
    # stored setup, its row held; embry0.services.shared_build_cache).
    by_allowlisted_key = bool(ob.get("by_allowlisted_key"))
    check = leaves_the_shared_cache(text) if by_allowlisted_key else keeps_the_shared_cache(text)
    try:
        await qa_configs_repo.upsert(repo, text, updated_by="onboard-pipeline", check=check)
    except SharedBuildCacheRefused as exc:
        why = (
            "a key with a repository allowlist started this job"
            if by_allowlisted_key
            else "onboarding never turns it on from a repository's content"
        )
        return _failed(
            f"the draft was not stored: {exc} (cache.turbo_remote), which the deployment turns on, and {why}; "
            "an admin stores the setup with PUT /repos/{repo}/-/qa-config"
        )
    except Exception as exc:  # noqa: BLE001
        return _failed(f"config store write failed: {exc}")

    store_path = f"db:repo_qa_configs/{repo}"
    ob.update({"final_status": "completed", "store_path": store_path})
    writer(events.progress(message=f"qa.yaml stored in the embry0 DB for {repo}", node="write_config"))
    logger.info("onboard_config_written", job_id=state.get("job_id"), repo=repo, path=store_path)
    writer(events.node_completed(node="write_config", ok=True))
    return {"onboard": ob}


async def cleanup_node(state: dict[str, Any], config: RunnableConfig) -> dict[str, Any]:
    """Destroy the analysis sandbox. Always runs (terminal node)."""
    writer = _writer()
    writer(events.node_started(node="cleanup"))
    configurable = (config or {}).get("configurable", {}) if isinstance(config, dict) else {}
    sandbox_mgr = configurable.get("sandbox_manager")
    ob = _onboard_state(state)
    sandbox_id = ob.get("sandbox_id")
    if sandbox_mgr and sandbox_id:
        try:
            await sandbox_mgr.destroy(sandbox_id)
        except Exception:  # noqa: BLE001
            logger.warning("onboard_sandbox_cleanup_failed", sandbox_id=sandbox_id)
    if ob.get("final_status") == "pending":
        # Rounds exhausted without a valid config.
        ob["final_status"] = "failed"
        ob["failure_summary"] = (
            f"no valid config after {MAX_ROUNDS} analysis rounds; last error:\n{ob.get('last_error')}"
        )
    ob["finished_at"] = time.time()
    writer(events.node_completed(node="cleanup"))
    wait = AccountWait.from_record(ob.get("account_wait"))
    if wait is not None:
        # Spent account waits: nothing was written to the config store or the
        # setup proposal, and the sandbox is gone. The job parks and starts
        # again from its beginning.
        raise AccountWaitInterrupt(wait)
    return {"onboard": ob}


def route_after_validate(state: dict[str, Any]) -> str:
    """validate → smoke (ok) | analyze (retry) | cleanup (failed/exhausted)."""
    ob = _onboard_state(state)
    if ob.get("final_status") == "failed":
        return "cleanup"
    if ob.get("validated"):
        return "smoke"
    if int(ob.get("round") or 0) >= MAX_ROUNDS:
        return "cleanup"
    return "analyze"


def route_after_smoke(state: dict[str, Any]) -> str:
    """smoke → write_config (ok) | analyze (retry) | cleanup (failed/exhausted)."""
    ob = _onboard_state(state)
    if ob.get("final_status") == "failed":
        return "cleanup"
    if ob.get("validated"):
        return "write_config"
    if int(ob.get("round") or 0) >= MAX_ROUNDS:
        return "cleanup"
    return "analyze"
