"""Generic agent node — executes non-code route-plan steps (RAV-604).

``research``/``analysis``/``ops`` template steps, the specialist agents'
(``specialist_agents.py``) and every custom agent type (spec 3.5) all map
to this one physical node. Unlike developer/review — whose prompts, output
parsing, and retry loops are node code — a generic step's behavior comes entirely
from its DB ``agent_definitions`` row (system prompt + toolset), so one
node serves every non-code agent type: it reads the CURRENT route step to
learn which agent to run, runs it single-pass, and advances the cursor.

A generic step supports ``ask_user`` interrupts (pausing without advancing
``route_cursor`` and re-entering ``generic_agent`` with ``user_answers`` folded
into the prompt; cap exhaustion routes to ``max_retries``) while keeping no
built-in retry loop or session resume. An agent error fails the job — the
executor's final-status pass reads the appended ``errors``.
"""

from __future__ import annotations

from typing import Any

import structlog
from langchain_core.runnables import RunnableConfig
from langgraph.config import get_stream_writer

from embry0.execution import events
from embry0.orchestration.nodes.agent import (
    _enforce_ask_user_cap,
    agent_attempt,
    load_agent_definition_or_none,
    run_agent_node,
    with_cap_updates,
)
from embry0.services.context_audit_command import with_command
from embry0.services.job_settings import job_section
from embry0.settings.sections.context_audit import CONTEXT_AUDIT, file_rules
from embry0.workflows.issue_to_pr.hitl_tool import grant_ask_user_tool
from embry0.workflows.issue_to_pr.log_tool import grant_log_tool
from embry0.workflows.issue_to_pr.nodes._common import (
    _extract_ask_user_events,
    _format_user_answers_block,
    _is_ask_user_event,
    _kept_event_forwarder,
)
from embry0.workflows.issue_to_pr.route_plan import (
    _step_target,
    advance,
    next_route,
    step_template_config,
)

logger = structlog.get_logger(__name__)

# Wall-clock cap on one generic agent run. A read-and-report pass fits the
# default; the specialists that run a repository's own checks (a dependency
# install from the lockfile, then a test suite or a build) get room for them,
# and the context auditor for the history behind every instruction file.
GENERIC_AGENT_TIMEOUT_SECONDS: dict[str, int] = {
    "kintsugi": 1800,
    "interrogator": 1200,
    "blast-radius": 1200,
    "design-auditor": 900,
    "context-auditor": 1800,
    "area-mapper": 900,
    "gardener": 900,
}
DEFAULT_GENERIC_AGENT_TIMEOUT_SECONDS = 600


def _with_watcher_log_tool(definition: dict[str, Any], state: dict[str, Any], agent_type: str) -> dict[str, Any]:
    """Grant the analysis agent the mediated log tool on watcher jobs (RAV-1140).

    The grant is invocation-scoped: the merged copy APPENDS the tool to the
    definition's list (DB edits survive) and registers the stdio server; the
    stored definition / BUILTIN_SEED stay untouched (mcp_servers == {}). Only
    the analysis agent on a job whose init provisioned the context-proxy
    (state.watcher_log_tool, set exclusively by init_node on full enroll +
    token delivery) ever sees it — any other leak of the tool config dead-ends
    at the proxy's 401.
    """
    if agent_type != "analysis" or not state.get("watcher_log_tool"):
        return definition
    logger.info("watcher_log_tool_granted", job_id=state.get("job_id"))
    return grant_log_tool(definition)


def _task(state: dict[str, Any], agent_type: str) -> str:
    """The job's task as the agent reads it.

    The context auditor's task ends with the command that lists the
    instruction files and fixes the report's shape (#170). The schedule, a
    run by hand and an owner's fix write it when they build the task; a task
    built anywhere else, such as one created with ``POST /jobs``, gets it
    here, so the agent never depends on its stored prompt for either. Its
    files are the ``context_audit`` section's as the job read it for its
    repository when it started (:mod:`embry0.services.job_settings`), so a
    repository whose settings name its own files is audited for them.
    """
    task = state.get("task", "")
    if agent_type == "context-auditor":
        return with_command(str(task or ""), rules=file_rules(job_section(state, CONTEXT_AUDIT)))
    return str(task)


def _build_generic_prompt(state: dict[str, Any], agent_type: str) -> str:
    """Task prompt for a generic agent step.

    Role instructions live in the agent's system prompt (its DB row); this
    is only the job-specific context: task, prior context, and triage's
    read of the issue.
    """
    parts: list[str] = []
    repo = state.get("repo", "")
    if repo:
        parts.append(f"Repository: {repo}")
    issue_number = state.get("issue_number")
    if issue_number:
        parts.append(f"GitHub Issue: #{issue_number}")
    parts.append(f"\nTask:\n{_task(state, agent_type)}")
    additional_context = state.get("additional_context", "")
    if additional_context:
        parts.append(f"\nAdditional Context:\n{additional_context}")
    reasoning = (state.get("triage_decision") or {}).get("reasoning", "")
    if reasoning:
        parts.append(f"\nTriage Analysis:\n{reasoning}")
    answers_block = _format_user_answers_block(state.get("user_answers"))
    if answers_block:
        parts.append(f"\n{answers_block}")
    parts.append(
        "\nThe job's source material (if any) is staged in /workspace. Your final message is the job's deliverable."
    )
    return "\n".join(parts)


async def generic_agent_node(state: dict[str, Any], config: RunnableConfig) -> dict[str, Any]:
    """Run the agent named by the current route step and advance the cursor.

    Success advances ``route_cursor`` past the step (so the
    ``route_after_generic_agent`` conditional edge dispatches the next
    step); failure keeps the cursor and sets the ``*_failed`` stage the
    routing function terminates on.
    """
    plan = state.get("route_plan") or []
    cursor = int(state.get("route_cursor", 0) or 0)
    step = plan[cursor] if 0 <= cursor < len(plan) else None
    if step is None or _step_target(step) != "agent":
        # A dispatch bug, not an agent failure — next_route only routes here
        # for steps outside the fixed node types. Fail loudly rather than running
        # the wrong agent.
        logger.error(
            "generic_agent_step_mismatch",
            job_id=state.get("job_id"),
            cursor=cursor,
            step=step,
        )
        return {
            "current_stage": "generic_agent_failed",
            "errors": [f"generic_agent: route cursor {cursor} does not point at a generic step"],
        }

    agent_type = str(step["agent_type"])
    # The row wins; BUILTIN_SEED is the no-database fallback for the builtin
    # non-code types only. A custom type without its row (deleted after the
    # template was saved) fails the node, never KeyErrors (spec 3.5).
    from embry0.storage.repositories.agent_definitions import BUILTIN_SEED

    definition = await load_agent_definition_or_none(config, agent_type)
    if definition is None and agent_type in BUILTIN_SEED:
        definition = dict(BUILTIN_SEED[agent_type])
    if definition is None:
        logger.error("generic_agent_definition_missing", job_id=state.get("job_id"), agent_type=agent_type)
        return {
            "current_stage": "generic_agent_failed",
            "errors": [f"generic_agent: no agent definition for {agent_type!r}"],
        }
    definition = _with_watcher_log_tool(definition, state, agent_type)
    if definition.get("tools") != []:
        definition = grant_ask_user_tool(definition, agent_type=agent_type)

    writer = get_stream_writer()
    attempt = agent_attempt(state, agent_type)
    writer(events.node_started(node="generic_agent", agent=agent_type, attempt=attempt))

    configurable = (config or {}).get("configurable", {}) if isinstance(config, dict) else {}
    agent_runner = configurable.get("agent_runner")
    credentials = configurable.get("credentials") or {}

    collected_events, _forward_event = _kept_event_forwarder(writer, _is_ask_user_event)
    had_user_answers = bool(state.get("user_answers"))

    result = await run_agent_node(
        state=state,
        agent_runner=agent_runner,
        agent_type=agent_type,
        node="generic_agent",
        prompt=_build_generic_prompt(state, agent_type),
        agent_definition=definition,
        template_config=step_template_config(state, agent_type),
        timeout_seconds=GENERIC_AGENT_TIMEOUT_SECONDS.get(agent_type, DEFAULT_GENERIC_AGENT_TIMEOUT_SECONDS),
        on_event=_forward_event,
        credentials=credentials,
        config=config,
    )

    writer(events.node_completed(node="generic_agent", agent=agent_type, attempt=attempt))

    updates: dict[str, Any] = {**result}
    if had_user_answers:
        updates["user_answers"] = None

    pending_questions = _extract_ask_user_events({"events": collected_events}, calling_node="generic_agent")
    if pending_questions:
        exhausted, cap_updates = _enforce_ask_user_cap(state, pending_questions, job_id_for_log=state.get("job_id"))
        updates = with_cap_updates(updates, cap_updates)
        if exhausted:
            updates["current_stage"] = "generic_agent_ask_user_cap"
            return updates
        if updates.get("pending_agent_questions"):
            updates["current_stage"] = "generic_agent_asked_user"
            return updates

    if updates.get("current_stage") == f"{agent_type}_complete":
        # Step done — advance so route_after_generic_agent reads the
        # post-step position. Failures keep the cursor (and the *_failed
        # stage run_agent_node already set).
        updates.update(advance(state))
    return updates


def route_after_generic_agent(state: dict[str, Any]) -> str:
    """Next route key after a generic step: ask_user/max_retries, terminal on failure, else the plan."""
    stage = str(state.get("current_stage", ""))
    if stage == "generic_agent_asked_user" and state.get("pending_agent_questions"):
        return "ask_user"
    if stage == "generic_agent_ask_user_cap":
        return "max_retries"
    if stage.endswith("_failed"):
        return "end"
    return next_route(state)
