"""MCP server exposing the embry0 orchestrator API as MCP tools.

Run via the ``embry0-mcp`` console script (stdio transport). Configure with
``EMBRY0_API_URL`` (default ``http://localhost:8200``) and ``EMBRY0_API_KEY``.

Destructive or mutating-sensitive tools (``job_cancel``, ``job_resume``,
``job_answer``, ``job_evaluate``, ``job_send_back``, ``job_run_again``,
``job_dismiss``, ``job_reject``, ``agent_create``, ``agent_update``, ``agent_delete``,
``agent_reset``, ``env_set``, ``env_delete``, ``merge_decide``, ``case_accept``,
``case_close``, ``repo_register``, ``org_register``, ``org_update``,
``org_webhook_install``, ``org_act``, ``context_audit_run``, ``qa_config_set``,
``credential_bind``, ``credential_bindings_set``, ``repo_skip_testing``, ``host_import_tailnet``,
``skill_source_add``, ``skill_source_update``, ``skill_source_sync``,
``skill_source_remove``, ``inline_skill_put``, ``inline_skill_remove``,
``agent_skill_add``, ``agent_skill_remove``, ``standard_set``,
``standard_audit``, ``progression_pack_set``, ``progression_pack_reset``,
``settings_set``, ``settings_set_keys``, ``settings_undo``,
``provider_catalogue_set``, ``provider_catalogue_undo``, ``proposal_accept``,
``proposal_decline``, ``proposal_snooze``, ``areas_set``, ``areas_map``,
``areas_proposal_decide``, ``areas_undo``, ``people_set``) require
``confirm=true``; without it they return an instructive refusal instead of
acting. ``progression_pack_set``, ``settings_set``, ``settings_set_keys``,
``provider_catalogue_set`` and ``areas_set`` with ``dry_run=true`` store
nothing and run without it.
"""

from __future__ import annotations

import functools
import importlib.metadata
import re
from collections.abc import Awaitable, Callable
from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from embry0.mcp_server.client import Embry0APIError, Embry0Client
from embry0.mcp_server.setup_prompt import SETUP_PROMPT

mcp = MCPServer(
    "embry0",
    # mcp 1.x reported its own package version as the server's; mcp 2 reports ""
    # unless told. Keep the 1.x value rather than send an empty version.
    version=importlib.metadata.version("mcp"),
    instructions=(
        "Tools for driving the embry0 issue-to-PR / QA / research automation platform: "
        "issues, jobs (create/wait/logs/deliverables, and reviewing a finished job's work: read its "
        "evaluation, rate it, send it back, run it again, dismiss or reject it), agent definitions, pipeline "
        "templates, the log watcher, healing cases, merge approvals, per-repo environment "
        "variables, forge credentials (list, resolve, bind), the hosts that run the "
        "code (list, get, probe, import from a tailnet), "
        "organizations (list, get, needs, register, update settings, webhook, actions), "
        "the context audit that finds stale or wrong lines in the files that steer a coding agent "
        "(CLAUDE.md, AGENTS.md, skills, rules) in an organization's repositories: its schedule and "
        "caps are organization settings set with org_update, context_audit_status reads it, and "
        "context_audit_run starts the due audits now, "
        "skills (catalog, sources, inline skills, per-agent add/remove), the tool catalog, "
        "an owner's standards (get, set, audit a repository against one), "
        "and the progression content pack: every skill, rate, tier, achievement, quest and chat-box message the "
        "game layer shows, one YAML document per deployment (get it, set it with a dry run first, reset it to "
        "the shipped default), "
        "and the settings document: the deployment's operator policy, one YAML document with a section per "
        "feature (read it, the values in effect and its schema; set it, or change a few keys of one section, "
        "with a dry run first; list its changes and undo the newest). "
        "To set up a deployment (model access, a forge credential, an organization and its repositories, "
        "webhooks, testing), the prompt setup gives the procedure step by step; provider_status, org_probe, "
        "org_discover, org_runs, credential_bindings_get, credential_bindings_set and repo_skip_testing are "
        "steps of it. No setup tool takes a secret: a person adds credentials on the dashboard or the API, and "
        "sets a secret environment value on the dashboard, never through env_set with a value typed in the chat. "
        "Destructive tools require confirm=true after explicit user approval. "
        'Two lists answer "what is open?", and they are different things: '
        'issue_list(status="open") is the work on the Issues page of the dashboard; '
        "case_list(awaiting_decision=true) is what waits for a person: the watcher's draft "
        "tickets to accept or reject, and organization needs to answer or dismiss. "
        "case_list(open_only=true) is neither: it is every finding not yet closed, "
        "including ones already merged, deployed and verified."
    ),
)

_client: Embry0Client | None = None


def _get_client() -> Embry0Client:
    global _client
    if _client is None:
        _client = Embry0Client()
    return _client


def _confirmation_refusal(tool: str, action: str) -> dict[str, Any]:
    return {
        "error": "confirmation_required",
        "message": (
            f"Refused to {action}: {tool} is a destructive or mutating operation and was "
            f"called without confirm=true. Ask the user to explicitly approve this exact "
            f"action, then call {tool} again with confirm=true. Do not set confirm=true "
            f"on the user's behalf without their approval."
        ),
    }


def _tool[ToolFn: Callable[..., Awaitable[Any]]](fn: ToolFn) -> ToolFn:
    """Register ``fn`` as an MCP tool whose embry0 API errors reach the caller.

    mcp 2 answers any exception other than ``ToolError`` with a bare "Error
    executing tool <name>" and keeps its text in the server log. An
    ``Embry0APIError`` is the API's own answer (401 for a bad key, 403 for a
    missing scope, 404, 409, a validation detail), which the caller needs in
    order to act, so it is re-raised as ``ToolError`` and reaches the client as
    "Error executing tool <name>: embry0 API error <status>: <detail>", exactly
    as under mcp 1. Any other exception stays a crash: logged, not sent.

    The registered wrapper keeps ``fn``'s name, docstring and signature, so the
    tool's schema and description are unchanged; ``fn`` itself is returned, so a
    direct call still raises ``Embry0APIError``.
    """

    @functools.wraps(fn)
    async def call(*args: Any, **kwargs: Any) -> Any:
        try:
            return await fn(*args, **kwargs)
        except Embry0APIError as exc:
            raise ToolError(str(exc)) from exc

    mcp.add_tool(call)
    return fn


# ------------------------------------------------------------- health / stats


# ------------------------------------------------------- readable job output
#
# The API echoes a job's full `task` prompt back on every read. For a
# multi-paragraph brief that is thousands of tokens of noise per call, and it
# buries the five fields a caller actually reads: status, stage, spend, PR,
# error. These helpers keep the structured payload intact (callers still get
# every field) while adding a one-line `summary`, and trade the echoed prompt
# for a bounded `task_preview`.

_TASK_PREVIEW_CHARS = 220


def _short_pr(url: str | None) -> str:
    """`.../pull/211` -> `#211`; anything else passes through."""
    if not url:
        return "-"
    match = re.search(r"/pull/(\d+)/?$", url)
    return f"#{match.group(1)}" if match else url


def _job_summary(job: dict[str, Any]) -> str:
    """One glanceable line: id, status, stage, spend vs budget, repo, PR, error."""
    config = job.get("pipeline_config")
    budget = config.get("max_budget_usd") if isinstance(config, dict) else None
    spend = job.get("total_cost_usd") or 0.0
    # Only a number: a stored budget past a float's range reads as its digits (#537), and a config too deep to
    # show is served as text.
    shown = isinstance(budget, int | float) and not isinstance(budget, bool) and budget
    cost = f"${spend:.2f}" + (f"/${budget:g}" if shown else "")
    stage = job.get("current_stage") or "-"
    parts = [str(job.get("job_id", "?")), str(job.get("status", "?")), f"stage={stage}", cost]
    if job.get("repo"):
        parts.append(str(job["repo"]))
    pr = _short_pr(job.get("pr_url"))
    if pr != "-":
        parts.append(f"PR {pr}")
    error = job.get("error_message")
    if error:
        parts.append(f"ERROR: {str(error)[:120]}")
    return " \u00b7 ".join(parts)


def _compact_job(job: dict[str, Any]) -> dict[str, Any]:
    """Add `summary`; swap the echoed `task` for a bounded preview. A non-dict is returned unchanged."""
    if not isinstance(job, dict):
        return job
    out = dict(job)
    task = out.get("task")
    if isinstance(task, str) and len(task) > _TASK_PREVIEW_CHARS:
        out["task_preview"] = task[:_TASK_PREVIEW_CHARS].rstrip() + "\u2026"
        out["task_chars"] = len(task)
        del out["task"]
    out["summary"] = _job_summary(out)
    return out


def _compact_jobs(envelope: dict[str, Any]) -> dict[str, Any]:
    """Compact each job in a list envelope and add an aligned `board` table. Anything else is returned unchanged."""
    if not isinstance(envelope, dict) or not isinstance(envelope.get("jobs"), list):
        return envelope
    out = dict(envelope)
    out["jobs"] = [_compact_job(j) for j in envelope["jobs"]]
    rows = [
        (
            str(j.get("job_id", "?")),
            str(j.get("status", "?")),
            str(j.get("current_stage") or "-"),
            f"{j.get('total_cost_usd') or 0:.2f}",
            _short_pr(j.get("pr_url")),
        )
        for j in out["jobs"]
        if isinstance(j, dict)
    ]
    if rows:
        head = ("JOB", "STATUS", "STAGE", "COST", "PR")
        widths = [max(len(r[i]) for r in (*rows, head)) for i in range(len(head))]
        fmt = "  ".join(f"{{:<{w}}}" for w in widths)
        out["board"] = "\n".join([fmt.format(*head), *(fmt.format(*r) for r in rows)])
    return out


@_tool
async def health() -> dict[str, Any]:
    """Check embry0 orchestrator health (API reachability + database status)."""
    return await _get_client().health()


@_tool
async def provider_status() -> dict[str, Any]:
    """Model access: the heavy, medium and light tier models, and per provider whether
    an account exists for it (available), where it comes from (credential_source:
    oauth, api_key or oauth+api_key from the environment, oauth_proxy, registry for a
    credential row, or null), its last probe and its models with prices. A registry row
    counts as available whether or not it is bound: a job gets it only through a binding,
    so check credential_bindings_get or credential_resolve too. Never returns a secret."""
    return await _get_client().provider_status()


@_tool
async def stats() -> dict[str, Any]:
    """Platform statistics: issue/job counts, success rate, costs, queue depth, token usage."""
    return await _get_client().stats()


# ------------------------------------------------------------------- issues


@_tool
async def issue_list(
    status: str | None = None,
    priority: str | None = None,
    repo: str | None = None,
    labels: str | None = None,
    search: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> dict[str, Any]:
    """List embry0 issues — the dashboard's Issues page (paginated envelope: issues,
    total, offset, limit). With no status every issue is returned, closed ones too.

    For "what is open?" pass status="open": issues that are neither running nor done —
    new ones, and ones whose last job failed (a failed job returns its issue to open so
    it can be retried). Watcher drafts nobody has accepted yet are not issues; they are
    case_list(awaiting_decision=true).

    Filters: status (open|triaging|in_progress|awaiting_input|closed|cancelled),
    priority (critical|high|medium|low), repo ("group/name", or a GitLab subgroup path
    like "group/subgroup/project"), labels, free-text search.
    """
    return await _get_client().issue_list(
        status=status, priority=priority, repo=repo, labels=labels, search=search, limit=limit, offset=offset
    )


@_tool
async def issue_get(issue_id: str) -> dict[str, Any]:
    """Get one issue with its children and associated jobs."""
    return await _get_client().issue_get(issue_id)


@_tool
async def issue_create(
    title: str,
    body: str = "",
    labels: list[str] | None = None,
    priority: str = "medium",
    repo: str | None = None,
    auto_triage: bool = True,
) -> dict[str, Any]:
    """Create an embry0 issue. Labels drive auto-dispatch; with auto_triage=true (default)
    the issue is immediately triaged and a pipeline job may be dispatched from it.
    The result carries job_id (the started job), dispatch_error_code and
    dispatch_error: a non-null dispatch_error_code (ERR_DISPATCH_FAILED) means the
    issue was created but NO job started — report it rather than assuming a run.

    priority: critical|high|medium|low. repo: the path of an onboarded repository —
    "group/name", or a GitLab subgroup path like "group/subgroup/project".
    """
    return await _get_client().issue_create(
        title, body=body, labels=labels, priority=priority, repo=repo, auto_triage=auto_triage
    )


# --------------------------------------------------------------------- jobs


@_tool
async def job_list(
    status: str | None = None,
    repo: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> dict[str, Any]:
    """List jobs (paginated envelope: jobs, total, offset, limit). Filter by status
    (pending|running|awaiting_input|paused|completed|failed|cancelled|partial|expired|skipped|pr_merged|pr_closed)
    and/or repo ("group/name", or a GitLab subgroup path like "group/subgroup/project")."""
    return _compact_jobs(await _get_client().job_list(status=status, repo=repo, limit=limit, offset=offset))


@_tool
async def job_get(job_id: str) -> dict[str, Any]:
    """Get one job: status, current stage, costs (with per-agent breakdown), PR URL,
    error details, result summary."""
    return _compact_job(await _get_client().job_get(job_id))


@_tool
async def job_create(
    task: str | None = None,
    repo: str | None = None,
    pipeline: str | None = None,
    issue_number: int | None = None,
    branch: str | None = None,
    context: dict[str, Any] | None = None,
    pipeline_template: str | None = None,
    pipeline_config: dict[str, Any] | None = None,
    sandbox_profile: str | None = None,
    max_budget_usd: float | None = None,
    additional_context: str | None = None,
    agent_models: dict[str, str] | None = None,
    qa: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Create a pipeline job. Returns the created job (poll with job_wait).

    - Code job: task + repo — "group/name", or a GitLab subgroup path like
      "group/subgroup/project" (any depth).
      Pass the project's full path exactly as the forge spells it; never shorten it
      to two segments. The repo must already be registered (repo_register).
    - Research job over a URL: task + context={"type": "http", "url": "https://..."}.
    - Repo-less job: task alone (context defaults to {"type": "none"}).
    - QA pipeline: pipeline="qa" + repo + branch (optional qa overrides object).
    - Onboard: pipeline="onboard" + repo.
    task is required for every pipeline except qa/onboard.
    pipeline_config cannot set the keys embry0 writes itself (run_with, open_pr, actor,
    pipeline, branch, ...): use the matching argument instead.
    """
    return await _get_client().job_create(
        task=task,
        repo=repo,
        pipeline=pipeline,
        issue_number=issue_number,
        branch=branch,
        context=context,
        pipeline_template=pipeline_template,
        pipeline_config=pipeline_config,
        sandbox_profile=sandbox_profile,
        max_budget_usd=max_budget_usd,
        additional_context=additional_context,
        agent_models=agent_models,
        qa=qa,
    )


@_tool
async def job_wait(job_id: str, timeout: float = 600.0, poll_interval: float = 5.0) -> dict[str, Any]:
    """Wait server-side until a job reaches a terminal status (completed|failed|cancelled|
    partial|expired|skipped) or timeout (seconds) elapses. On timeout the current job state is
    returned with wait_timed_out=true. Use this instead of polling job_get in a loop."""
    return await _get_client().job_wait(job_id, timeout=timeout, poll_interval=poll_interval)


@_tool
async def job_resume(job_id: str, choice: str, guidance: str = "", confirm: bool = False) -> dict[str, Any]:
    """Resume a paused job. choice: one of the options the pause offers, which job_get's
    status_words.actions lists (from continue_retrying | merge_as_is | abandon); a choice
    the pause does not offer is refused (409, with the offered ids in detail.offered) and the
    job stays paused. Optional guidance
    text for the agents. Requires confirm=true (mutates job state)."""
    if not confirm:
        return _confirmation_refusal("job_resume", f"resume job {job_id} with choice={choice!r}")
    return await _get_client().job_resume(job_id, choice, guidance=guidance)


@_tool
async def job_inputs(job_id: str) -> list[dict[str, Any]]:
    """List agent questions (inputs) for a job: question text, asking agent, importance,
    status (pending|answered|auto_answered|skipped), and any recorded answer. Use on an
    awaiting_input job to find the pending question ids before calling job_answer."""
    return await _get_client().job_inputs(job_id)


@_tool
async def job_answer(job_id: str, input_id: str, answer: str, confirm: bool = False) -> dict[str, Any]:
    """Answer a pending agent question on a job. When no blocking questions remain the
    workflow resumes from its checkpoint with the accumulated Q&A as context. The Q&A pair
    is also recorded as a comment on the linked Linear issue. Requires confirm=true
    (mutates job state) — echo the exact answer to the user for approval first."""
    if not confirm:
        return _confirmation_refusal("job_answer", f"answer input {input_id} on job {job_id}")
    return await _get_client().job_input_answer(job_id, input_id, answer)


@_tool
async def job_cancel(job_id: str, confirm: bool = False) -> dict[str, Any]:
    """Cancel a pending/running/awaiting_input/paused job. Requires confirm=true
    (destructive: the job's work is abandoned)."""
    if not confirm:
        return _confirmation_refusal("job_cancel", f"cancel job {job_id}")
    return await _get_client().job_cancel(job_id)


# ------------------------------------------------- reviewing a finished job
#
# A person's verdict on a finished job's work and what they do with it, through
# the job's review routes (/jobs/{job_id}/evaluation, send-back, run-again,
# dismiss, reject), with the caller's own key. Each write is recorded as the
# job's evaluation and audited as job.review.*.


@_tool
async def job_evaluation(job_id: str) -> dict[str, Any]:
    """A job's evaluation as it stands: rating (good|needs_work|bad), verdict (merged|sent_back|rejected),
    note, followup_job_id (the job a send-back or run-again started), by (who reviewed it) and at. All null,
    with an empty note, while nobody has reviewed the job. Read-only."""
    return await _get_client().job_evaluation(job_id)


@_tool
async def job_evaluate(
    job_id: str, rating: str = "", verdict: str = "", note: str = "", confirm: bool = False
) -> dict[str, Any]:
    """Record a person's review of a finished job: rating good|needs_work|bad, and/or verdict "merged" (they
    merged its pull request), with an optional note; give at least one. Refused (409) while the job has not
    finished. Answers the evaluation as it now stands. Requires confirm=true (it records the review and
    settles the job's hand-off)."""
    if not confirm:
        return _confirmation_refusal("job_evaluate", f"record a review of job {job_id}")
    return await _get_client().job_evaluate(job_id, rating=rating, verdict=verdict, note=note)


@_tool
async def job_send_back(
    job_id: str, notes: str, model: str = "", credential_id: str = "", confirm: bool = False
) -> dict[str, Any]:
    """Send a job's work back with notes: starts a follow-up job on the job's own GitHub pull request branch,
    which carries out the notes. model and credential_id optionally choose what the follow-up runs on (Run
    with). Refused (409) when the job opened no pull request. Answers the evaluation with followup_job_id.
    Requires confirm=true (it starts a job)."""
    if not confirm:
        return _confirmation_refusal("job_send_back", f"send job {job_id} back with these notes")
    return await _get_client().job_send_back(job_id, notes, model=model, credential_id=credential_id)


@_tool
async def job_run_again(job_id: str, model: str = "", credential_id: str = "", confirm: bool = False) -> dict[str, Any]:
    """Start a finished job again as a new job from what started it: the same repository, task, pipeline and
    settings; model and credential_id optionally replace what it runs on (Run with). Refused (409) while the
    job has not finished, or for a job with no launch record. Answers the evaluation with followup_job_id, the
    new job. Requires confirm=true (it starts a job)."""
    if not confirm:
        return _confirmation_refusal("job_run_again", f"start job {job_id} again as a new job")
    return await _get_client().job_run_again(job_id, model=model, credential_id=credential_id)


@_tool
async def job_dismiss(job_id: str, confirm: bool = False) -> dict[str, Any]:
    """Seen, nothing to do: the finished job leaves the review inbox. It adds no rating or verdict: one given
    before stays. Refused (409) while the job has not finished. Requires confirm=true (it records the review)."""
    if not confirm:
        return _confirmation_refusal("job_dismiss", f"dismiss job {job_id} from the review inbox")
    return await _get_client().job_dismiss(job_id)


@_tool
async def job_reject(job_id: str, note: str = "", close_pr: bool = False, confirm: bool = False) -> dict[str, Any]:
    """The job's work is not wanted: records the rejection with an optional note. close_pr=true also closes
    its open pull request with the note as the last comment, which takes an admin key. Answers the evaluation
    and closed_pr. Requires confirm=true (it records the review; close_pr acts on the forge)."""
    if not confirm:
        action = f"reject job {job_id}" + (" and close its pull request" if close_pr else "")
        return _confirmation_refusal("job_reject", action)
    return await _get_client().job_reject(job_id, note=note, close_pr=close_pr)


@_tool
async def job_logs(job_id: str, tail: int = 50) -> dict[str, Any]:
    """Pipeline event log for a job ({"events": [...]}). tail limits to the most recent
    N events (0 = all — can be large)."""
    data = await _get_client().job_logs(job_id)
    events = data.get("events")
    if tail > 0 and isinstance(events, list) and len(events) > tail:
        return {"events": events[-tail:], "truncated": True, "total_events": len(events)}
    return data


@_tool
async def job_deliverables(job_id: str) -> list[dict[str, Any]]:
    """List a job's deliverables. Report/text deliverables carry their content inline;
    artifact deliverables get a download_url (binary passthrough endpoint)."""
    return await _get_client().job_deliverables(job_id)


# ------------------------------------------------------------------- agents


@_tool
async def agent_list() -> list[dict[str, Any]]:
    """List all agent definitions (type, description, model, tools, skills, execution mode).

    ``model`` is the stored one. ``effective_model`` and ``effective_provider``
    are what a job that names no model runs it on: a deployment default model
    replaces the stored one (``effective_model_source`` says which applied).
    """
    return await _get_client().agent_list()


@_tool
async def agent_get(agent_type: str) -> dict[str, Any]:
    """Get one agent definition, including its system prompt and MCP server config. Unless the caller's key is an
    admin key without a repository allowlist, the servers' env and header values, and any value named like a
    credential, read as "****"."""
    return await _get_client().agent_get(agent_type)


@_tool
async def agent_update(
    agent_type: str,
    description: str | None = None,
    model: str | None = None,
    tools: list[str] | None = None,
    skills: list[str] | None = None,
    system_prompt: str | None = None,
    execution_mode: str | None = None,
    auth_mode: str | None = None,
    mcp_servers: dict[str, Any] | None = None,
    display_name: str | None = None,
    avatar: str | None = None,
    color: str | None = None,
    tagline: str | None = None,
    triage_may_add_skills: list[str] | None = None,
    station: str | None = None,
    quest_template: str | None = None,
    clear_quest_template: bool = False,
    clear_execution_mode: bool = False,
    clear_auth_mode: bool = False,
    confirm: bool = False,
) -> dict[str, Any]:
    """Update an agent definition (only provided fields change). execution_mode: sdk|cli;
    auth_mode: api_key|oauth; clear_execution_mode=true and clear_auth_mode=true clear the agent's own
    mode, so it inherits one again (the job's, the repository's or the deployment's).
    avatar and color are roster and palette ids. skills: only names the agent
    does not have yet are checked, and a bare name (no colon) is the target repository's own skill.
    triage_may_add_skills: the source:skill names triage may add to the agent for a job, each only from a
    source the agent's skills already load; [] lets it add none.
    station: where the guild hall draws it (desk, anvil, lectern, alchemy_table, map_table).
    quest_template: the template a task the guild gives it runs; '' gives it a task that names no template
    (triage picks the route). clear_quest_template=true takes its task out of the guild.
    Requires confirm=true (changes live pipeline behavior)."""
    if not confirm:
        return _confirmation_refusal("agent_update", f"update agent definition {agent_type!r}")
    for field, value, clear in (
        ("quest_template", quest_template, clear_quest_template),
        ("execution_mode", execution_mode, clear_execution_mode),
        ("auth_mode", auth_mode, clear_auth_mode),
    ):
        if clear and value is not None:
            return {"error": f"{field} and clear_{field} are each other's opposite: send one"}
    return await _get_client().agent_update(
        agent_type,
        description=description,
        model=model,
        tools=tools,
        skills=skills,
        system_prompt=system_prompt,
        execution_mode=execution_mode,
        auth_mode=auth_mode,
        mcp_servers=mcp_servers,
        display_name=display_name,
        avatar=avatar,
        color=color,
        tagline=tagline,
        triage_may_add_skills=triage_may_add_skills,
        station=station,
        quest_template=quest_template,
        clear_quest_template=clear_quest_template,
        clear_execution_mode=clear_execution_mode,
        clear_auth_mode=clear_auth_mode,
    )


@_tool
async def agent_create(
    agent_type: str,
    description: str,
    model: str,
    tools: list[str] | None = None,
    skills: list[str] | None = None,
    system_prompt: str = "",
    execution_mode: str | None = None,
    auth_mode: str | None = None,
    mcp_servers: dict[str, Any] | None = None,
    display_name: str = "",
    avatar: str = "golem",
    color: str = "slate",
    tagline: str = "",
    triage_may_add_skills: list[str] | None = None,
    station: str = "desk",
    quest_template: str | None = None,
    confirm: bool = False,
) -> dict[str, Any]:
    """Create a custom agent definition. avatar is one of the roster ids and color one of the palette ids
    (see GET /agents for the builtins' values). triage_may_add_skills: the source:skill names triage may add
    for a job, each only from a source the agent's skills load. station: where the guild hall draws it.
    quest_template: the template a task the guild gives it runs ('' names none: triage picks); left out, the
    guild gives it no task. Requires confirm=true (adds a runnable agent)."""
    if not confirm:
        return _confirmation_refusal("agent_create", f"create agent definition {agent_type!r}")
    return await _get_client().agent_create(
        agent_type,
        description=description,
        model=model,
        tools=tools,
        skills=skills,
        system_prompt=system_prompt,
        execution_mode=execution_mode,
        auth_mode=auth_mode,
        mcp_servers=mcp_servers,
        display_name=display_name,
        avatar=avatar,
        color=color,
        tagline=tagline,
        triage_may_add_skills=triage_may_add_skills,
        station=station,
        quest_template=quest_template,
    )


@_tool
async def agent_delete(agent_type: str, confirm: bool = False) -> dict[str, Any]:
    """Delete a custom agent definition (builtins answer 403). Requires confirm=true (destructive)."""
    if not confirm:
        return _confirmation_refusal("agent_delete", f"delete agent definition {agent_type!r}")
    return await _get_client().agent_delete(agent_type)


@_tool
async def agent_reset(agent_type: str, confirm: bool = False) -> dict[str, Any]:
    """Reset an agent definition to its built-in defaults, discarding customizations.
    Requires confirm=true (destructive)."""
    if not confirm:
        return _confirmation_refusal("agent_reset", f"reset agent definition {agent_type!r} to defaults")
    return await _get_client().agent_reset(agent_type)


@_tool
async def agent_skill_add(agent_type: str, skill_name: str, confirm: bool = False) -> dict[str, Any]:
    """Add one skill (a `plugin:skill` name from skill_list, or a bare name for the target repository's own
    skill, which is not checked) to an agent definition; adding one it already has is a no-op. An unknown
    name answers 422 with the closest known names; one from a source not ready yet is added and listed in
    `warnings`. Returns the agent. Requires confirm=true (changes live pipeline behavior)."""
    if not confirm:
        return _confirmation_refusal("agent_skill_add", f"add skill {skill_name!r} to agent {agent_type!r}")
    return await _get_client().agent_skill_add(agent_type, skill_name)


@_tool
async def agent_skill_remove(agent_type: str, skill_name: str, confirm: bool = False) -> dict[str, Any]:
    """Remove one skill from an agent definition; removing one it does not have is a no-op.
    Returns the agent. Requires confirm=true (changes live pipeline behavior)."""
    if not confirm:
        return _confirmation_refusal("agent_skill_remove", f"remove skill {skill_name!r} from agent {agent_type!r}")
    return await _get_client().agent_skill_remove(agent_type, skill_name)


# ------------------------------------------------------------------- skills


@_tool
async def skill_list() -> list[dict[str, Any]]:
    """List the skill catalog: every `plugin:skill` name the skill sources provide, with its source,
    description, and whether it is available (its source is ready and enabled)."""
    return await _get_client().skill_list()


@_tool
async def skill_source_list() -> list[dict[str, Any]]:
    """List the skill sources (git, path, inline) with status, resolved sha, plugin name, synced_at and
    the last sync error."""
    return await _get_client().skill_source_list()


@_tool
async def skill_source_add(
    source_id: str,
    kind: str,
    url: str = "",
    ref: str = "",
    enabled: bool = True,
    confirm: bool = False,
) -> dict[str, Any]:
    """Add a skill source and start its first sync; it answers in status `pending`. kind: git|path.
    git: url is a public https repository and ref a tag, branch or commit sha (the pin is the trust
    decision); path: url is a directory inside the orchestrator container. Inline skills go through
    inline_skill_put. Requires confirm=true (code the agents will load)."""
    if not confirm:
        return _confirmation_refusal("skill_source_add", f"add {kind} skill source {source_id!r}")
    return await _get_client().skill_source_add(source_id, kind=kind, url=url, ref=ref, enabled=enabled)


@_tool
async def skill_source_get(source_id: str) -> dict[str, Any]:
    """One skill source: kind, url, ref, resolved sha, status and error, and the skills it lists."""
    return await _get_client().skill_source_get(source_id)


@_tool
async def skill_source_update(
    source_id: str, ref: str | None = None, enabled: bool | None = None, confirm: bool = False
) -> dict[str, Any]:
    """Change a skill source's ref (git sources; starts a sync) or enable or disable it. Only the given
    fields change; built-in sources accept enabled only. Requires confirm=true (changes what agents load)."""
    if not confirm:
        return _confirmation_refusal("skill_source_update", f"update skill source {source_id!r}")
    return await _get_client().skill_source_update(source_id, ref=ref, enabled=enabled)


@_tool
async def skill_source_sync(source_id: str, confirm: bool = False) -> dict[str, Any]:
    """Re-sync a skill source in the background (409 while a sync of it runs); watch skill_source_list
    for the result. Requires confirm=true (replaces the tree new sandboxes mount)."""
    if not confirm:
        return _confirmation_refusal("skill_source_sync", f"re-sync skill source {source_id!r}")
    return await _get_client().skill_source_sync(source_id)


@_tool
async def skill_source_remove(source_id: str, confirm: bool = False) -> dict[str, Any]:
    """Delete a skill source and its stored tree. Builtins answer 403; a source whose skills an agent or
    template still names answers 409 listing them. Requires confirm=true (destructive)."""
    if not confirm:
        return _confirmation_refusal("skill_source_remove", f"delete skill source {source_id!r}")
    return await _get_client().skill_source_remove(source_id)


@_tool
async def inline_skill_list() -> list[dict[str, Any]]:
    """The inline skills (name, description, body, timestamps); agents name each one `local:<name>`."""
    return await _get_client().inline_skill_list()


@_tool
async def inline_skill_put(name: str, description: str, body: str, confirm: bool = False) -> dict[str, Any]:
    """Create or replace an inline skill, published as `local:<name>`. body is the SKILL.md content
    below the frontmatter. Re-syncs the `local` source. Requires confirm=true (changes what agents load)."""
    if not confirm:
        return _confirmation_refusal("inline_skill_put", f"write inline skill {name!r}")
    return await _get_client().inline_skill_put(name, description=description, body=body)


@_tool
async def inline_skill_remove(name: str, confirm: bool = False) -> dict[str, Any]:
    """Delete an inline skill; 409 while an agent or template names `local:<name>`.
    Requires confirm=true (destructive)."""
    if not confirm:
        return _confirmation_refusal("inline_skill_remove", f"delete inline skill {name!r}")
    return await _get_client().inline_skill_remove(name)


# -------------------------------------------------------------------- tools


@_tool
async def tool_list() -> list[dict[str, Any]]:
    """List the tool names an agent definition can name: Claude Code builtins, each browser backend's
    MCP tools (source `mcp:<backend>`) and the log tool (source `mcp:context`)."""
    return await _get_client().tool_list()


# ---------------------------------------------------------------- templates


@_tool
async def template_list() -> list[dict[str, Any]]:
    """List pipeline templates (custom agent graphs)."""
    return await _get_client().template_list()


@_tool
async def template_get(template_id: str) -> dict[str, Any]:
    """Get one pipeline template, including its graph definition (each step names its model in config.model)."""
    return await _get_client().template_get(template_id)


@_tool
async def template_validate(graph: dict[str, Any]) -> dict[str, Any]:
    """Validate a pipeline graph definition without saving it.
    Returns {"valid": bool, "errors": [...]}."""
    return await _get_client().template_validate(graph)


# ------------------------------------------------------------------ watcher


@_tool
async def logs_query(
    container: str | None = None,
    search: str | None = None,
    since_minutes: int = 60,
    limit: int = 200,
    logql: str | None = None,
) -> dict[str, Any]:
    """Read production container logs (Loki), newest first — for on-demand bug
    investigation. container: Docker container name substring (e.g. "api");
    search: regex line filter (e.g. "(?i)error|exception"); since_minutes: lookback
    window (max 1440); limit: max lines (default 200, max 1000); logql: raw LogQL
    override for advanced queries. Keep limit modest — lines land in your context.
    Needs an operate-scope key or above, without a repository allowlist: the logs
    are the deployment's, so a key limited to some repositories is refused (403
    repo_not_allowed). Lines come back redacted (secrets, e-mail
    addresses and the operator's personal-data fields replaced) and cut at 2000
    characters."""
    return await _get_client().logs_query(
        container=container, search=search, since_minutes=since_minutes, limit=limit, logql=logql
    )


@_tool
async def watcher_runs(limit: int = 50, stack: str | None = None) -> list[dict[str, Any]]:
    """List recent log-watcher runs (anomaly scans that file draft tickets), newest
    first. stack (the watched repo, "group/name" or a GitLab subgroup path) narrows
    to one watched stack; omitted, every stack's runs are interleaved and each
    row's repo names its stack."""
    return await _get_client().watcher_runs(limit=limit, stack=stack)


@_tool
async def watcher_trigger(timeout: float = 900.0, stack: str | None = None) -> dict[str, Any]:
    """Trigger a log-watcher tick now and return its summary. Safe: proposal caps,
    dedup, and the human gate still apply. stack (a watched repo, as watcher_runs
    names it) ticks that stack; omitted while several are watched, every stack
    ticks (for a key with a repository allowlist, every stack it covers) and
    the summary lists each one's result under "stacks" (each may run one paid
    analysis). A tick runs an LLM analysis job synchronously and takes
    minutes — timeout (seconds) bounds the wait; the tick keeps running
    server-side even if it elapses."""
    return await _get_client().watcher_trigger(timeout=timeout, stack=stack)


# -------------------------------------------------------------------- cases


@_tool
async def case_list(
    repo: str | None = None,
    stage: str | None = None,
    origin: str | None = None,
    resolution_path: str | None = None,
    healed_verdict: str | None = None,
    fix_deployed: bool | None = None,
    open_only: bool = False,
    awaiting_decision: bool = False,
    limit: int = 50,
    cursor: str | None = None,
) -> dict[str, Any]:
    """List healing cases — one lifecycle record per finding, newest first (envelope:
    cases, total, limit, next_cursor — pass next_cursor back as cursor for the next page). A case links the watcher run, tracker
    ticket, embry0 issue, PRs, merge, deploy marker and healed verdict for one finding.
    fix_deployed says whether a merged fix is running; do NOT infer that from stage — a
    case can be verified or closed with no fix at all (self_resolved, non_code).

    Filters: repo ("group/name"), stage (detected|tracked|accepted|pr_open|merged|
    deployed|verified|closed), origin (watcher|human|webhook|alert|ci|org), resolution_path
    (embry0|out_of_band|cancelled|non_code|self_resolved|abandoned), healed_verdict
    (pending|healed|not_healed|inconclusive|regressed), fix_deployed (true/false — use
    THIS, not stage=verified, to find findings a shipped fix healed), awaiting_decision
    (use THIS for "what needs a decision?": watcher drafts with a ticket that nobody has
    accepted or rejected, findings whose shipped fix did not heal them, sent back for a
    retry nobody has accepted yet, and organization needs waiting for a person, origin
    org: org_needs reads them, closing the case dismisses one, none is ever accepted),
    open_only (every case whose stage is not closed — that
    includes merged, deployed and verified cases, alerts and findings with no ticket, so
    it answers neither "what is open on the dashboard?", which is
    issue_list(status="open"), nor "what needs a decision?"). limit max 200.

    fixability says what would fix a watcher finding: code, configuration, access or
    external (an outside service); null when its analysis did not clearly say. For
    anything but code, action_needed is the step a person must take, when the analysis
    named one: tell them that
    before offering case_accept. auto_accept_blocked says why embry0 never accepts a
    waiting draft by itself."""
    return await _get_client().case_list(
        repo=repo,
        stage=stage,
        origin=origin,
        resolution_path=resolution_path,
        healed_verdict=healed_verdict,
        fix_deployed=fix_deployed,
        open_only=open_only,
        awaiting_decision=awaiting_decision,
        limit=limit,
        cursor=cursor,
    )


@_tool
async def case_get(case_id: str) -> dict[str, Any]:
    """Get one healing case ("hc-...") with its linked jobs, every PR it had, and full stage history."""
    return await _get_client().case_get(case_id)


# ---------------------------------------------------------- owner proposals


@_tool
async def lead_kinds() -> dict[str, Any]:
    """Every kind of work embry0 offers a repository's owners, from its one lead-kind catalogue, in its order:
    {kinds: [{id, label, plural, about, found_by, lead}]}. id is what a proposal's kind and the prefix of its
    id say; label and plural are how to name it to a person; about is what it is; found_by is what brings it
    in; lead is true for a kind embry0 found by itself and stores as a lead.
    Read it to name a proposal's kind in a message, or to learn a kind the descriptions here do not list."""
    return await _get_client().lead_kinds()


@_tool
async def proposal_list(owner: str | None = None, kind: str | None = None, since: str | None = None) -> dict[str, Any]:
    """The proposals still asked: work a repository's owners could start, newest first.

    Each is {id, kind, repo, area, owners, title, summary, details, action, url, created_at,
    brief, held}. brief is the proposal in plain words, {title, problem, fix, size}, or null
    until it is written; held is one shown on the page but not asked in chat (left out here):
    a backlog ticket below the readiness floor, or a lead of a severity the settings
    document's leads.ask_severities does not ask (by default a weed, or a crack below high).
    kind is "case" (a problem the watcher keeps seeing in production), "issue" (an issue
    open and not started), "finding" (one claim the context auditor thinks is wrong in
    a file that steers coding agents: ask the owner whether it is what they want), or a
    lead embry0 found by itself, with severity and effort: "ticket" (a backlog ticket
    nobody sent to embry0 that reads as ready), "ci" (a check failing on the default
    branch), "alert" (a dependency or code-scanning alert), "flaky" (a check that failed
    and then passed on the same commit), "review" (review threads nobody answered),
    "crack" (a crack the scout found in the code) or "weed" (dead or duplicated code the
    scout or a knowledge map found). The tool lead_kinds names every kind and how to say it.
    owner: an owner, github:<login>, gitlab:<username> or a bare GitHub login: only its proposals. since: an ISO time, only
    proposals asked after it. Message an owner with the brief (its title, problem and fix)
    when there is one, else the summary; keep the id for the answer, which is
    proposal_accept, proposal_decline or proposal_snooze, naming the id."""
    return await _get_client().proposal_list(owner=owner, kind=kind, since=since)


@_tool
async def proposal_get(proposal_id: str) -> dict[str, Any]:
    """One proposal still asked, by id ("case:...", "issue:...", "finding:...", or a lead's
    "ticket:...", "ci:...", "alert:...", "flaky:...", "review:...", "crack:...", "weed:..."):
    read it again before acting on a reply, since a chat may not hold the message that asked."""
    return await _get_client().proposal_get(proposal_id)


@_tool
async def proposal_accept(proposal_id: str, by: str, confirm: bool = False) -> dict[str, Any]:
    """Start a proposal an owner said yes to, by its kind: a "case" runs its fix pipeline, an
    "issue" goes to triage, a "finding" gets a fix job that opens a pull request for that one
    claim, a "ticket" runs through its tracker's own path, a "ci", "alert", "flaky", "crack"
    or "weed" lead becomes a fix job, and a "review" lead a follow-up job on the pull
    request's branch. by: the owner who said yes, taken only from the relay's own key (a
    propose-scope key with no user, or the master key); any other key is recorded as itself.
    Returns the job_id it started. Requires confirm=true, given only for the owner's own yes."""
    if not confirm:
        return _confirmation_refusal("proposal_accept", f"start proposal {proposal_id}")
    return await _get_client().proposal_answer(proposal_id, "accept", by=by)


@_tool
async def proposal_decline(proposal_id: str, by: str, reason: str = "", confirm: bool = False) -> dict[str, Any]:
    """Record an owner's no, with their reason (for a finding: that the file says what they
    want). It is not asked again. Requires confirm=true."""
    if not confirm:
        return _confirmation_refusal("proposal_decline", f"decline proposal {proposal_id}")
    return await _get_client().proposal_answer(proposal_id, "decline", by=by, reason=reason)


@_tool
async def proposal_snooze(
    proposal_id: str, by: str, until: str, reason: str = "", confirm: bool = False
) -> dict[str, Any]:
    """Record an owner's "not now": the proposal is asked again after until (an ISO time).
    Requires confirm=true."""
    if not confirm:
        return _confirmation_refusal("proposal_snooze", f"snooze proposal {proposal_id}")
    return await _get_client().proposal_answer(proposal_id, "snooze", by=by, reason=reason, until=until)


# ---------------------------------------------------------- merge approvals


@_tool
async def case_accept(case_id: str, accepted_by: str, confirm: bool = False) -> dict[str, Any]:
    """Accept a watcher finding ("hc-...") and dispatch the fix pipeline on its draft
    ticket — what adding the trigger label in the tracker does. accepted_by: the name of
    the person who said yes, taken only from the relay's own key (a merge- or admin-scope key
    with no user, or the master key); any other key is recorded as itself.

    A finding whose fixability is configuration, access or external is accepted the same
    way, but a coding job is not expected to fix it: say so, with its action_needed, first.

    Works for a GitHub draft and for a Linear draft. For a Linear draft embry0 puts the
    trigger label on the ticket itself and then dispatches it, so the ticket shows the
    acceptance; nobody needs to label it by hand. A GitLab draft is still accepted by
    adding the label in GitLab (409 here). A finding whose fix did not heal it and that
    was sent back for a retry is accepted the same way, whatever its tracker: the retry
    runs on the issue of the failed attempt, and the ticket is not touched.

    embry0 refuses (409/403) anything that is not a watcher finding at stage "tracked"
    on a stack this orchestrator watches, and a Linear ticket that cannot take a job
    (finished, already dispatched, or belonging to another repo than the finding's). An
    error says what was done to the ticket; read it out — in the rare case where the
    label went on and could not be taken off again it asks for the label to be removed
    in Linear. Returns the job_id it started; there is no success without one. Requires
    confirm=true."""
    if not confirm:
        return _confirmation_refusal("case_accept", f"accept finding {case_id} and dispatch its fix")
    return await _get_client().case_accept(case_id, accepted_by=accepted_by)


@_tool
async def case_close(
    case_id: str,
    closed_by: str,
    resolution_path: str | None = None,
    note: str | None = None,
    confirm: bool = False,
) -> dict[str, Any]:
    """Close a healing case ("hc-...") a human has decided is settled — the mirror of
    case_accept, for a finding nobody will ship a fix for. closed_by: the name of the
    person who decided, taken only from an admin-scope key with no user or the master key;
    any other key is recorded as itself. note: why, for the ledger.

    resolution_path says what really happened and is required unless the case already
    carries one: "out_of_band" (fixed outside embry0), "abandoned" (accepted, looked at,
    given up), "non_code" (nothing to change in code), "cancelled" (the finding was
    withdrawn), "self_resolved" (it stopped by itself), "embry0" (embry0's own merge).
    embry0 refuses (409) a case that is already closed. Closing is terminal but keeps
    history: a later recurrence opens a new case pointing at this one. A case with
    origin "org" is an organization need: closing it dismisses the need and needs an
    admin-scope key. Requires confirm=true."""
    if not confirm:
        return _confirmation_refusal("case_close", f"close case {case_id} as {resolution_path or 'its existing path'}")
    return await _get_client().case_close(case_id, resolution_path=resolution_path, note=note, closed_by=closed_by)


@_tool
async def merge_approval_list(status: str | None = None, limit: int = 20) -> dict[str, Any]:
    """List "merge this PR?" asks, newest first. status: pending|approved|rejected|merged|
    failed|stale|closed|expired (closed = the PR was merged or closed on GitHub; expired =
    nobody answered in time). `mode` in the envelope says whether a decision would really merge (on)
    or only record "would merge" (dry_run)."""
    return await _get_client().merge_approval_list(status=status, limit=limit)


@_tool
async def merge_approval_get(approval_id: str) -> dict[str, Any]:
    """Get one merge ask ("mrg-..."): the PR, the head commit it was asked about, the
    denylisted paths and verification verdict shown with it, and its status."""
    return await _get_client().merge_approval_get(approval_id)


@_tool
async def merge_decide(
    approval_id: str, decision: str, decided_by: str, chat_id: str, confirm: bool = False
) -> dict[str, Any]:
    """Relay a human's answer to a "merge this PR?" ask. decision: "approve" or "reject".
    decided_by: the name of the person who answered. chat_id: the id of the chat the
    answer came from, exactly as you received it — embry0 refuses answers from any chat
    but the approval chat.

    embry0 then re-checks everything itself: the PR head must still be the commit that
    was asked about (otherwise the ask goes stale and a fresh one is posted), every CI
    check must have passed, the verification gate must not have found new failures, and
    GitHub must say the PR merges cleanly. A refused approval comes back with
    outcome="refused" and the reason; the same ask can be approved again later. outcome
    "would_merge" means dry-run mode: nothing was merged. Requires confirm=true."""
    if not confirm:
        return _confirmation_refusal("merge_decide", f"{decision} merge approval {approval_id}")
    return await _get_client().merge_decide(approval_id, decision=decision, decided_by=decided_by, chat_id=chat_id)


# -------------------------------------------------------------- environment


@_tool
async def env_list(repo: str | None = None) -> dict[str, Any]:
    """List environment variables — global set by default, or a repo's set when repo
    ("group/name", or a GitLab subgroup path like "group/subgroup/project") is given.
    Secret values are always masked as "****"; there is no tool to read secret values.
    A secret's masked_preview shows at most its last 2 characters, and only for a
    secret of 12 characters or more. Through a key with a repository allowlist the
    global set lists names only: every value "****", no preview, no description."""
    return await _get_client().env_list(repo=repo)


@_tool
async def env_set(
    key: str,
    value: str,
    var_type: str = "config",
    description: str = "",
    required: bool = False,
    scope: str = "app",
    repo: str | None = None,
    confirm: bool = False,
) -> dict[str, Any]:
    """Create or update one environment variable (write-only: values are never readable
    back through MCP). var_type: config|secret; scope: app|qa (qa keys must start with
    QA_); repo=None targets the global set. Requires confirm=true."""
    if not confirm:
        scope_desc = f"repo {repo!r}" if repo else "the global scope"
        return _confirmation_refusal("env_set", f"set environment variable {key!r} in {scope_desc}")
    return await _get_client().env_set(
        key, value, var_type=var_type, description=description, required=required, scope=scope, repo=repo
    )


@_tool
async def env_delete(key: str, repo: str | None = None, confirm: bool = False) -> dict[str, Any]:
    """Delete one environment variable from the global set (repo=None) or a repo's set.
    Requires confirm=true (destructive: secret values are not recoverable)."""
    if not confirm:
        scope_desc = f"repo {repo!r}" if repo else "the global scope"
        return _confirmation_refusal("env_delete", f"delete environment variable {key!r} from {scope_desc}")
    return await _get_client().env_delete(key, repo=repo)


@_tool
async def org_list(include_removed: bool = False) -> dict[str, Any]:
    """List the organizations embry0 maintains: forge owners with the credential
    embry0 acts with and what the probe found it can do there (ADR 0010)."""
    return await _get_client().org_list(include_removed=include_removed)


@_tool
async def org_get(owner: str) -> dict[str, Any]:
    """One organization by owner: forge, credential, probe result, repo count, status."""
    return await _get_client().org_get(owner)


@_tool
async def org_needs(owner: str) -> dict[str, Any]:
    """What embry0 still needs to maintain one organization, from its newest
    discovery run: each need's kind (not_registered, no_webhook,
    onboarding_candidate, not_watched, no_qa_config, access_limited,
    env_values_needed, no_log_source, no_deploy_marker, count_gap,
    hook_origin_unknown, org_hook_inert, repo_vanished, verify_repository_registered), the repositories it
    covers, the action that answers it, its status (open, done, dismissed)
    and its healing case. Read-only."""
    return await _get_client().org_needs(owner)


@_tool
async def org_register(
    owner: str,
    forge: str = "github",
    credential_id: str = "",
    display_name: str = "",
    probe: bool = True,
    confirm: bool = False,
) -> dict[str, Any]:
    """Register a forge owner (a GitHub organization or user, or a GitLab group)
    so embry0 can discover and maintain every repository under it. With
    ``probe`` on (default) the forge is asked what the credential can do there
    first; an owner the credential cannot list is refused. ``credential_id``
    names a forge_token in the registry; empty uses the environment token for
    that owner. Idempotent. Requires confirm=true (creates platform state)."""
    if not confirm:
        return _confirmation_refusal("org_register", f"register organization {owner!r} on {forge}")
    return await _get_client().org_register(
        owner, forge=forge, credential_id=credential_id, display_name=display_name, probe=probe
    )


@_tool
async def org_update(
    owner: str,
    display_name: str | None = None,
    settings: dict[str, Any] | None = None,
    confirm: bool = False,
) -> dict[str, Any]:
    """Change an organization's display name or settings. Settings merge: the keys given are set and
    the rest stay; a key set to null turns it off or hands it back to the deployment's default. The
    keys an organization accepts, and no others:
    auto_register (boolean): a webhook delivery for an unregistered repository under the owner
    registers it first.
    rediscover_hours (integer 1 to 168, or null for off): rediscover the owner on a schedule.
    context_audit_days and context_audit_open_prs: deprecated. They are the organization's layer of
    the settings document's context_audit section now (days and open_prs): set them with
    settings_set_keys(section="context_audit", owner=...), where days is 1 to 365 or false for off.
    context_audit_budget_usd and context_audit_max_jobs_per_tick: deprecated. They are the
    organization's layer of the settings document's budget section now (context_audit_job_usd and
    context_audit_max_jobs_per_tick): set them with settings_set_keys(section="budget", owner=...).
    Until 0.2.0 this tool still takes all four, checked as before (context_audit_days an integer 1 to
    365 or null, context_audit_open_prs a boolean, the caps a number more than 0 and at most 50 and an
    integer 0 to 50, or null for the deployment's), and writes them into that layer; the answer's
    deprecated says so.
    slop_meter_bots (list of up to 100 strings): deprecated. It is the organization's layer of the
    settings document's slop_meter section now (bots): set it with
    settings_set_keys(section="slop_meter", owner=...). Until 0.2.0 this tool still takes it and
    writes it into that layer; the answer's deprecated says so.
    An unknown key, a wrong type or a value out of range is refused. Returns the organization. Needs
    an admin-scope key. Requires confirm=true (changes what embry0 does, and may spend, for every
    repository under the owner)."""
    if not confirm:
        changed = sorted(settings or {}) + (["display_name"] if display_name is not None else [])
        return _confirmation_refusal("org_update", f"update organization {owner!r}: {', '.join(changed) or 'nothing'}")
    return await _get_client().org_update(owner, display_name=display_name, settings=settings)


@_tool
async def context_audit_status(owner: str, refresh: bool = False) -> dict[str, Any]:
    """What the context audit reads for one GitHub organization: its context_audit_days, its
    layer's context_audit.days over the deployment's (null is off), and, for each active registered
    repository with files that steer a coding agent (CLAUDE.md,
    AGENTS.md, skills, rules), how many there are, their fingerprint, the head read, the newest
    context-audit job (job_id, status, created_at, finished_at, total_cost_usd, error_code, and for
    one that finished its work, completed or its pull request merged or closed since, stale and
    files_read, the counts its report starts with), whether the schedule
    would start one now (due) and why (reason: first, changed, aged, live, current, off; held: its
    files changed but its newest audit failed and its wait is not over: context_audit.failure_retry_hours
    doubled for each failure in a row, or the full interval when the run hit its own limits; held_until
    says until when; settling: its files changed less than context_audit.settle_minutes ago and the
    change has been pending less than days; settles_at says until when), and its own
    days, its repository's layer included. unread lists the repositories the forge did not answer
    for, with why; deferred, those not read while the organization's credential is down to
    context_audit.rate_reserve_percent of its rate limit. Each repository's last reading
    is served, read_at says when the oldest was taken; refresh=true reads every default branch again,
    one repository after another, so it is slow. Starts nothing, whatever the setting says.
    Read-only."""
    return await _get_client().context_audit_status(owner, refresh=refresh)


@_tool
async def context_audit_run(
    owner: str,
    repo: str | None = None,
    force: bool = False,
    limit: int | None = None,
    confirm: bool = False,
) -> dict[str, Any]:
    """Start an organization's due context audits now, whether or not its schedule is on, through the
    schedule's own start, so the schedule counts them and does not repeat them. Without repo: every
    due repository, at most limit (1 to 50; default budget.context_audit_max_jobs_per_tick as the
    organization reads it). With repo ("group/name", one of the owner's active registered
    repositories): that one when it is due, or whatever the due rule says with force=true; force
    needs repo. With the schedule off no interval applies: due is no audit yet, or changed files.
    Never while a context-audit job of the repository is live, force or not. Each job's hard cap is
    the settings document's budget.context_audit_job_usd as the organization reads it. Returns started (repo, job_id, reason) and
    skipped (repo, reason: live, current, held, settling, limit, refused, gated, unread or
    no_instruction_files, and detail; gated means the budget gate refused, no job was written and the
    repository stays due; held, that its files changed after a failed audit whose wait is not over, or,
    with the schedule off, after one whose run hit its own limits, held until forced; settling, that its
    files changed too recently; force with repo starts either at once, as after raising a cap or fixing a
    configuration);
    follow a job with job_wait and job_deliverables. Use this rather than
    job_create(pipeline_template="context-audit"): that job records no fingerprint, so the schedule
    cannot compare a later change with it. Needs an operate-scope key, and a key limited to some
    repositories must name one with repo. Requires confirm=true (starts paid jobs)."""
    if not confirm:
        action = f"start the context audit of {repo!r}" if repo else f"start the due context audits under {owner!r}"
        return _confirmation_refusal("context_audit_run", action)
    return await _get_client().context_audit_run(owner, repo=repo, force=force, limit=limit)


@_tool
async def host_list(source: str | None = None, include_removed: bool = False) -> dict[str, Any]:
    """List the hosts: the machines that run the code embry0 maintains (ADR 0013). Each has a
    name, an address, a transport (tailnet, ssh or http), roles, a log source, tags, a status
    (active, unreachable or removed), when it was last seen, and the repositories it serves
    with the role it plays for each. source: "manual" or "tailnet" keeps only hosts added
    that way. include_removed=true also shows removed hosts."""
    return await _get_client().host_list(source=source, include_removed=include_removed)


@_tool
async def host_get(host_id: str) -> dict[str, Any]:
    """One host ("host-..."): address, transport, roles, log source, status, last seen, and
    the repositories it serves."""
    return await _get_client().host_get(host_id)


@_tool
async def host_probe(host_id: str, credential_id: str = "") -> dict[str, Any]:
    """Check whether a host ("host-...") is reachable over its transport, and record the answer
    as its status and last-seen time. A tailnet host is looked up in the tailnet's device list
    by address or name, and is reachable when the tailnet reports it connected; an ssh or http
    host gets a TCP connect to its port, with nothing sent. A tailnet is read with the
    tailnet_api_key ``credential_id``, or the one bound at global scope with role tailnet when
    empty. Returns the probe (reachable, detail) and the updated host. Changes nothing a person
    configured. Never returns the key."""
    return await _get_client().host_probe(host_id, credential_id=credential_id)


@_tool
async def host_import_tailnet(credential_id: str = "", confirm: bool = False) -> dict[str, Any]:
    """Create or update one host per device of the tailnet, read with a tailnet_api_key
    credential: ``credential_id``, or the one bound at global scope with role tailnet when
    empty. A new device becomes a tailnet host; a host an earlier import made gets its address,
    status and last-seen time refreshed; a manual host with the same name, or a host a person
    removed, is skipped. Idempotent: a second import reports every host unchanged. Never
    returns the key. Requires confirm=true (creates platform state)."""
    if not confirm:
        return _confirmation_refusal("host_import_tailnet", "import hosts from the tailnet's devices")
    return await _get_client().host_import_tailnet(credential_id=credential_id)


@_tool
async def standard_get(owner: str, kind: str) -> dict[str, Any]:
    """The active version of a forge owner's standard of one ``kind`` ("design") (ADR 0014): its
    schema (the token roles, type scale and component rules every standard of the kind shares), its
    values (this owner's fill of the roles), prose, references and version number. 404s when the
    owner holds none of that kind. Read-only."""
    return await _get_client().standard_get(owner, kind)


@_tool
async def standard_set(
    owner: str,
    kind: str,
    schema: dict[str, Any],
    values: dict[str, Any],
    prose: str = "",
    references: list[str] | None = None,
    confirm: bool = False,
) -> dict[str, Any]:
    """Write a new version of a forge owner's standard of one ``kind`` ("design") and supersede the
    active one (ADR 0014). The call is the whole version, so read it with standard_get first and
    send back what you keep. ``schema`` holds ``roles`` (role name to an object describing the
    role), ``type_scale`` (step name to an object) and ``rules`` (objects with an ``id`` and a
    ``text``); every key of ``values`` must be a role the schema declares. ``references`` are
    repositories or URLs where the standard is held best. Needs an admin-scope key. Requires
    confirm=true (changes what every repository under the owner is audited against)."""
    if not confirm:
        return _confirmation_refusal("standard_set", f"write a new version of the {kind} standard of {owner!r}")
    return await _get_client().standard_set(
        owner, kind, schema=schema, values=values, prose=prose, references=list(references or [])
    )


@_tool
async def progression_pack_get() -> dict[str, Any]:
    """The progression content pack in effect (#176): every skill, rate, tier, rare, achievement, quest,
    diary task and chat-box message the game layer shows, as one YAML document per deployment. ``text``
    is the YAML (comments included), ``document`` its values, ``version`` the stored version (0 while the
    deployment follows the shipped default, ``follows_default``), and ``fallback`` the problems of a
    stored pack this release refuses (the shipped default is then in effect). ``default_moved`` says the
    shipped default changed since the stored pack was taken from it. Read-only."""
    return await _get_client().progression_pack_get()


@_tool
async def progression_pack_set(
    text: str, expected_version: int | None = None, dry_run: bool = False, confirm: bool = False
) -> dict[str, Any]:
    """Replace the progression content pack with ``text`` and activate it at once (#176). The text is the
    WHOLE pack as YAML: read it with progression_pack_get, edit its ``text``, and send all of it back with
    ``expected_version`` set to the ``version`` that read returned, so a pack someone else activated in
    between is refused (409) instead of overwritten; read it again then. A pack that does not validate is
    refused with a 422 listing every problem by key (``loc``, ``msg``); nothing is stored then. With
    ``dry_run=true`` nothing is stored and no confirm is needed: the answer says whether it would change,
    the sections it changes, the text diff and the warnings. Activating re-prices the whole history (every
    level, achievement and quest), and a text equal to the one in effect records nothing. Undo is restoring
    an earlier version on the dashboard or the API. Needs an admin-scope key. Requires confirm=true for a
    real write."""
    if dry_run:
        return await _get_client().progression_pack_set(text, dry_run=True, expected_version=expected_version)
    if not confirm:
        return _confirmation_refusal("progression_pack_set", "replace and activate the progression content pack")
    return await _get_client().progression_pack_set(text, expected_version=expected_version)


@_tool
async def progression_pack_reset(confirm: bool = False) -> dict[str, Any]:
    """Make the deployment follow the shipped default progression content pack again (#176), recorded as a
    new version (source ``reset``) that can be undone by restoring the earlier one. Re-prices the whole
    history; nothing is recorded when the deployment already follows the default. Needs an admin-scope
    key. Requires confirm=true."""
    if not confirm:
        return _confirmation_refusal(
            "progression_pack_reset", "reset the progression content pack to the shipped default"
        )
    return await _get_client().progression_pack_reset()


def _layer(owner: str, repo: str) -> dict[str, str]:
    """The settings tools' layer arguments that were given; none names the deployment's document."""
    return {name: value for name, value in (("owner", owner), ("repo", repo)) if value}


@_tool
async def settings_get(owner: str = "", repo: str = "") -> dict[str, Any]:
    """The deployment's settings document: its operator policy, one YAML document with one section per
    feature (such as ``asks``). ``yaml_text`` is the text as written, comments included; ``data`` its values,
    sparse (a key not written takes its default); ``generation`` the version to pass to settings_set as
    ``expected_generation`` (0 for a layer nobody wrote yet); ``settable`` the keys this document may set, per
    section. ``managed_by`` is "file" when the operator keeps the document in a file in their own repository
    and stores it with `embry0 settings apply`; the dashboard then shows it read-only. ``unknown_sections`` and
    ``unknown_keys`` are what a newer release wrote and this one does not read.
    With ``owner`` (an organization, by its forge owner) or ``repo`` (a repository's path, "group/name" or
    a GitLab subgroup path like "group/subgroup/project"), never both, it reads that
    organization's or repository's layer instead: a document of the same shape holding only what it sets. A key
    takes the value of the most specific layer that sets it: the deployment's document, then the organization's
    layer, then the repository's. Read-only; any key."""
    return await _get_client().settings_get(**_layer(owner, repo))


@_tool
async def settings_effective(owner: str = "", repo: str = "") -> dict[str, Any]:
    """Every key of every section of the settings document with the value loops read now: ``value``,
    ``default``, ``source`` (default; document; bootstrap, imported once from an environment variable), who set
    it and when, the variable it was imported from (``env``) and whether that is still set, the layers that may
    override it, ``refused`` for a stored value this release reads as its default, and its description. With
    ``owner`` or ``repo``, the values that organization or repository reads: ``source`` is then also
    ``organization`` or ``repository``, and each key adds ``inherited`` (the value without that layer) and
    ``layers`` (what each document sets). Read-only; any key."""
    return await _get_client().settings_effective(**_layer(owner, repo))


@_tool
async def settings_schema() -> dict[str, Any]:
    """The JSON Schema of the settings document: each section's keys with their types, bounds and defaults;
    and, under ``x-embry0-sections``, each section's summary, the keys an organization or a repository may
    override, and the environment variable each key was imported from. Read-only; any key."""
    return await _get_client().settings_schema()


@_tool
async def settings_set(
    text: str,
    expected_generation: int | None = None,
    dry_run: bool = False,
    reason: str = "",
    owner: str = "",
    repo: str = "",
    confirm: bool = False,
) -> dict[str, Any]:
    """Replace the WHOLE settings document with ``text``, YAML (comments are kept). Read it with settings_get,
    edit its ``yaml_text`` and send all of it back with ``expected_generation`` set to the ``generation`` that
    read returned, so a change someone made in between is refused (409) instead of overwritten; read it again
    then. A key left out takes its default, and an empty text puts every key back to its default. A document
    with problems is refused with a 422 naming every bad key (``asks.hours: ...``), never its value; nothing is
    stored then. With ``dry_run=true`` nothing is stored and no confirm is needed: the answer says whether it
    would change, each key it changes (stored before and after, and the value loops would read) and the text
    diff. A real write applies on each loop's next tick, is recorded as a revision with ``reason``, and can be
    undone with settings_undo; a text equal to the stored one records nothing. When settings_get says
    ``managed_by`` is "file", the operator keeps the document in a file: say so, and write here only if the
    user still wants to (the next `embry0 settings apply` of that file puts it back). With ``owner`` or ``repo``
    (never both) it replaces that organization's or repository's layer instead; a key left out of a layer takes
    what the layer inherits, and a key the layer may not set is a 422 ``not_overridable``.
    ``layers_refused`` lists the values of the layers under the document that the change makes read as
    inherited. Needs an admin key, without a repository allowlist except for a repository's layer, which takes
    a key whose allowlist covers that repository. Requires confirm=true for a real write."""
    common: dict[str, Any] = {"expected_generation": expected_generation, "reason": reason, **_layer(owner, repo)}
    if dry_run:
        return await _get_client().settings_set(text, dry_run=True, **common)
    if not confirm:
        what = f"the settings layer of {owner or repo}" if owner or repo else "the deployment's settings document"
        return _confirmation_refusal("settings_set", f"replace {what}")
    return await _get_client().settings_set(text, **common)


@_tool
async def settings_set_keys(
    section: str,
    values: dict[str, Any],
    expected_generation: int | None = None,
    dry_run: bool = False,
    reason: str = "",
    owner: str = "",
    repo: str = "",
    confirm: bool = False,
) -> dict[str, Any]:
    """Change one setting, or a few of one section, without sending the whole settings document: ``values``
    maps each key of ``section`` to its new value, ``{"remind_hours": 12}``, and null takes a key out, so it
    reads its default, or for a layer what the layer inherits. The rest of the document stays as stored, its
    comments included. Use this instead of settings_set when the user asks to change a key or two; read the
    keys a section has with settings_schema or settings_effective. Checked as the whole document would be: a
    422 names every bad key (``asks.hours: ...``), never its value, and stores nothing. Pass the ``generation``
    settings_get returned as ``expected_generation`` to refuse a change made in between (409); without it the
    keys go into whatever is stored now. With ``dry_run=true`` nothing is stored and no confirm is needed: the
    answer says whether it would change, each key it changes (stored before and after, and the value loops
    would read) and the text diff. A real write applies on each loop's next tick, is recorded as a revision
    with ``reason``, and can be undone with settings_undo; a value equal to the stored one records nothing.
    When a dry run's ``managed_by`` is "file", the operator keeps the document in a file: say so, and write
    only if the user still wants to (the next `embry0 settings apply` of that file puts it back). With
    ``owner`` or ``repo`` (never both) it changes that organization's or repository's layer; a key the layer
    may not set is a 422 ``not_overridable``. Needs an admin key, without a repository allowlist except for
    a repository's layer, which takes a key whose allowlist covers that repository. Requires confirm=true for
    a real write."""
    common: dict[str, Any] = {"expected_generation": expected_generation, "reason": reason, **_layer(owner, repo)}
    if dry_run:
        return await _get_client().settings_set_keys(section, values, dry_run=True, **common)
    if not confirm:
        where = f"the settings layer of {owner or repo}" if owner or repo else "the deployment's settings document"
        keys = ", ".join(f"{section}.{key}" for key in values) or "nothing"
        return _confirmation_refusal("settings_set_keys", f"change {keys} in {where}")
    return await _get_client().settings_set_keys(section, values, **common)


@_tool
async def settings_revisions(
    revision_id: int | None = None, limit: int = 20, owner: str = "", repo: str = ""
) -> dict[str, Any]:
    """The settings document's changes, newest first, up to ``limit`` (1 to 100): each with its ``id``,
    ``scope`` (which document it changed), ``what`` (the keys it changed), ``actor``, ``source`` (person, file,
    bootstrap, restore, upgrade), ``reason``, ``created_at``, and ``undoable`` (only the newest change, while it
    is still what is stored; ``why_not`` otherwise). With ``owner`` or ``repo``, that organization's or
    repository's layer's changes. With ``revision_id``, that one change, of whichever document, with its text
    before and after and each key it changed. Read-only; any key."""
    if revision_id is not None:
        return await _get_client().settings_revision(revision_id)
    return await _get_client().settings_revisions(limit=limit, **_layer(owner, repo))


@_tool
async def settings_undo(revision_id: int, confirm: bool = False) -> dict[str, Any]:
    """Put back what settings change ``revision_id`` replaced. Only the newest change can be undone, while the
    stored document is still what it wrote (else 409, with why), and only while that earlier text is still
    valid (else 422 naming its problems). The undo applies on each loop's next tick and is itself a revision
    (source ``restore``), so it can be undone the same way. A change of an organization's or a repository's
    layer is undone in that layer. Needs an admin key without a repository allowlist, or, for a repository's
    layer, one whose allowlist covers that repository. Requires confirm=true."""
    if not confirm:
        return _confirmation_refusal("settings_undo", f"undo settings change {revision_id}")
    return await _get_client().settings_undo(revision_id)


@_tool
async def provider_catalogue_get() -> dict[str, Any]:
    """The provider catalogue: the model providers agents can run on, their models and prices. ``yaml_text`` is
    the deployment's overlay as written (empty: the catalogue embry0 ships, unchanged); ``data`` its values;
    ``generation`` the version to pass to provider_catalogue_set as ``expected_generation``; ``catalogue`` the
    catalogue in force, the shipped one with the overlay merged in, field by field; ``refused`` why a stored
    overlay is not in force, when this release refuses it. Read-only; any key."""
    return await _get_client().provider_catalogue_get()


@_tool
async def provider_catalogue_set(
    text: str, expected_generation: int | None = None, dry_run: bool = False, reason: str = "", confirm: bool = False
) -> dict[str, Any]:
    """Replace the WHOLE provider catalogue overlay with ``text``, YAML (comments are kept). The overlay names
    only what differs from the catalogue embry0 ships, per provider: ``enabled`` (the OpenAI-compatible ones are
    off until on), ``factors`` (turns, timeout), ``default_price``, ``refresh_hours`` (OpenRouter's live list) and
    ``models``: add one with its ``prices`` ([{in, out}] in US dollars per million tokens, each with an optional
    ``from`` day) or ``free: true``, change a field of one, take one out with null. A provider's runtime,
    addresses and prefixes are embry0's. Read it with provider_catalogue_get, edit its ``yaml_text`` and send all
    of it back with ``expected_generation`` set to the ``generation`` that read returned (409 when it moved). A
    catalogue with problems is refused with a 422 naming every one, never a value, among them a change that would
    take out, leave unpriced or turn off a model a tier, the fallback order, an agent or background_models
    names; nothing is stored then. With ``dry_run=true`` nothing is stored and no confirm is needed. A real write
    is in force at once, is a revision with ``reason``, and can be undone with provider_catalogue_undo. Needs an
    admin key without a repository allowlist. Requires confirm=true for a real write."""
    common: dict[str, Any] = {"expected_generation": expected_generation, "reason": reason}
    if dry_run:
        return await _get_client().provider_catalogue_set(text, dry_run=True, **common)
    if not confirm:
        return _confirmation_refusal("provider_catalogue_set", "replace the provider catalogue overlay")
    return await _get_client().provider_catalogue_set(text, **common)


@_tool
async def provider_catalogue_revisions(revision_id: int | None = None, limit: int = 20) -> dict[str, Any]:
    """The provider catalogue's changes, newest first, up to ``limit`` (1 to 100): each with its ``id``,
    ``actor``, ``source`` (person, file, bootstrap, restore), ``reason``, ``created_at`` and ``undoable`` (only
    the newest change, while it is still what is stored). With ``revision_id``, that one change with its text
    before and after. Read-only; any key."""
    if revision_id is not None:
        return await _get_client().provider_catalogue_revision(revision_id)
    return await _get_client().provider_catalogue_revisions(limit=limit)


@_tool
async def provider_catalogue_undo(revision_id: int, confirm: bool = False) -> dict[str, Any]:
    """Put back what provider catalogue change ``revision_id`` replaced. Only the newest change can be undone,
    while the stored overlay is still what it wrote (else 409), and only while that earlier text still makes a
    catalogue (else 422). The undo is in force at once and is itself a revision (source ``restore``). Needs an
    admin key without a repository allowlist. Requires confirm=true."""
    if not confirm:
        return _confirmation_refusal("provider_catalogue_undo", f"undo provider catalogue change {revision_id}")
    return await _get_client().provider_catalogue_undo(revision_id)


@_tool
async def standard_audit(owner: str, kind: str, repo: str, confirm: bool = False) -> dict[str, Any]:
    """Start a read-only audit job of one repository under ``owner`` ("group/name", or a GitLab
    subgroup path like "group/subgroup/project") against the owner's active standard of ``kind``
    ("design"). Refused unless an admin put the repository in mode advise or enforce, the owner holds
    an active standard of the kind, its pipeline template (design-audit) exists, and no audit of the
    repository is pending or running: a retry while one runs is refused with that job's id, which
    is the one to follow. When the job
    completes, its report's score (0 to 100) and finding count are stored on the repository's
    standards state, which repo_get shows. Returns the job id: follow it with job_wait and
    job_deliverables. Requires confirm=true (starts a paid job)."""
    if not confirm:
        return _confirmation_refusal("standard_audit", f"start a {kind} audit of {repo!r} against {owner!r}")
    return await _get_client().standard_audit(owner, kind, repo)


@_tool
async def org_webhook_install(owner: str, confirm: bool = False) -> dict[str, Any]:
    """Install one GitHub webhook on the organization itself, firing for every
    repository under ``owner`` (present and future) and pointing at this
    deployment's public webhook route, signed with its webhook secret. Refused
    unless the stored credential was probed able to manage hooks. Idempotent:
    a hook already pointing here answers outcome=already. Requires confirm=true
    (writes to the forge)."""
    if not confirm:
        return _confirmation_refusal("org_webhook_install", f"install an organization webhook on {owner!r}")
    return await _get_client().org_webhook_install(owner)


@_tool
async def org_act(
    owner: str, action: str, repos: list[str], dry_run: bool = False, force: bool = False, confirm: bool = False
) -> dict[str, Any]:
    """Run one organization action over repositories discovery saw under
    ``owner``: register (the repo registry), hook (a forge webhook pointing at
    WEBHOOK_PUBLIC_URL), onboard (the onboard job, for registered repositories
    with a boot hint), watch (a disabled watcher stack) or deactivate (the
    registry row goes inactive: the answer to a repository that left the
    listing). One outcome per repository: done, already (the state exists),
    skipped (detail says why) or failed. Idempotent: the same call twice
    reports already for every repository the first one changed, and
    changes nothing. dry_run=true reports what would happen without touching
    anything. force=true lets onboard start another job where the last one
    completed without storing a QA config. A call that changed anything
    starts a rediscovery (``rediscovery`` in the result). Requires
    confirm=true for every call, dry runs included, like every other gated
    tool: a real call creates registrations, webhooks, jobs or watcher
    stacks, or deactivates registrations."""
    if not confirm:
        verb = "preview" if dry_run else "run"
        return _confirmation_refusal("org_act", f"{verb} {action} on {len(repos)} repositories under {owner!r}")
    return await _get_client().org_act(owner, action, repos, dry_run=dry_run, force=force)


@_tool
async def org_probe(owner: str, forge: str = "github", credential_id: str = "") -> dict[str, Any]:
    """Ask the forge what a credential can do under ``owner`` before registering it:
    the token's identity, whether it can list the repositories and manage webhooks,
    and how many repositories it sees. ``credential_id`` names a forge_token in the
    registry; empty uses the environment token for that owner. Stores nothing.
    Needs an admin key. Never returns a secret."""
    return await _get_client().org_probe(owner, forge=forge, credential_id=credential_id)


@_tool
async def org_discover(owner: str) -> dict[str, Any]:
    """Start a discovery run over every repository of a registered owner: one fact row
    per repository (registered, webhook, QA config, boot hint, UI, environment keys),
    from which org_needs derives what is missing. Returns the run at once; follow it
    with org_runs. One run per owner at a time. Changes no repository and writes
    nothing to the forge. Needs an admin key."""
    return await _get_client().org_discover(owner)


@_tool
async def org_runs(owner: str, limit: int = 5) -> dict[str, Any]:
    """An owner's discovery runs, newest first: status (running, then done or error),
    repos_seen of repos_total while one runs, its summary counts and, for error, why."""
    return await _get_client().org_runs(owner, limit=limit)


@_tool
async def repo_list(include_inactive: bool = False) -> list[dict[str, Any]]:
    """List registered target repos (the embry0 repo registry) with a
    has_qa_config flag per repo. include_inactive=true also shows deactivated repos."""
    return await _get_client().repo_list(include_inactive=include_inactive)


@_tool
async def repo_get(repo: str) -> dict[str, Any]:
    """Unified view of one registered repo — "group/name", or a GitLab
    subgroup path like "group/subgroup/project": registry row, has_qa_config
    + last config update, preferences (sandbox profile etc.), env
    var/secret counts, and the hosts its code runs on. 404s when the repo is
    not registered."""
    return await _get_client().repo_get(repo)


@_tool
async def repo_register(repo: str, notes: str = "", forge: str = "", confirm: bool = False) -> dict[str, Any]:
    """Register a repo in the embry0 registry — "group/name", or a GitLab
    subgroup path like "group/subgroup/project". ``forge`` is "github" or
    "gitlab"; it decides the clone origin for every sandbox and whether
    embry0 opens a PR or an MR. Leave it empty to inherit the server's
    DEFAULT_FORGE — a server configured with no default refuses the
    registration rather than guessing, so pass it explicitly there.
    Idempotent. Requires confirm=true (creates platform state)."""
    if not confirm:
        return _confirmation_refusal(
            "repo_register", f"register repo {repo!r} on {forge or 'the server default forge'}"
        )
    return await _get_client().repo_register(repo, notes=notes, forge=forge)


@_tool
async def qa_config_get(repo: str) -> dict[str, Any]:
    """The stored qa.yaml v2 document for a repo ("group/name", or a GitLab subgroup
    path like "group/subgroup/project") — the DB is the source of truth;
    target repos carry no config file."""
    text = await _get_client().qa_config_get(repo)
    return {"repo": repo, "yaml_text": text}


@_tool
async def qa_config_set(repo: str, yaml_text: str, confirm: bool = False) -> dict[str, Any]:
    """Create or replace a repo's stored qa.yaml v2 document (schema-validated
    server-side; auto-registers the repo). Requires confirm=true — this changes
    how every future QA run judges the repo."""
    if not confirm:
        return _confirmation_refusal("qa_config_set", f"replace the stored QA config for {repo!r}")
    return await _get_client().qa_config_set(repo, yaml_text)


@_tool
async def people_get(person_id: str = "", include_disabled: bool = False) -> dict[str, Any]:
    """The deployment's people: every person by name (``people``), or with ``person_id`` that one. A person is
    ``{id, name, email, user_id, timezone, hours, weekdays, disabled, identities, updated_at}``; ``identities`` are
    ``{kind, value}``, a login on a forge (github, gitlab) or a handle in a chat (telegram, slack, teams, discord),
    and ``updated_at`` is what people_set takes as ``expected_updated_at``. Needs an operate or admin key; a key with a
    repository allowlist reads nobody (an unknown person is a 404)."""
    if person_id:
        return await _get_client().person_get(person_id)
    return await _get_client().people_list(include_disabled=include_disabled)


@_tool
async def people_set(
    person_id: str = "",
    fields: dict[str, Any] | None = None,
    identities: list[dict[str, Any]] | None = None,
    expected_updated_at: str = "",
    confirm: bool = False,
) -> dict[str, Any]:
    """Add a person (no ``person_id``) or change one. ``fields`` are any of ``name`` (required to add), ``email``,
    ``user_id`` (the users id they sign in as), ``timezone``, ``hours`` ("09-17"), ``weekdays`` ("mon-fri") and
    ``disabled``; null clears an optional one, and a field left out is left as it is. ``identities``, a list of
    ``{kind, value}``, makes them exactly the person's; left out, they are not touched. A change needs
    ``expected_updated_at``, the ``updated_at`` people_get returned, so a change someone made in between (an identity
    added, a user linked) is refused (409) rather than overwritten; read the person again first. A write with
    problems is refused with a 422 naming every one by where it is, never its value; a value another person or user
    holds is a 409. Nothing here deletes a person. Needs an admin key without a repository allowlist. Requires
    confirm=true."""
    body: dict[str, Any] = dict(fields or {})
    if identities is not None:
        body["identities"] = identities
    if person_id and not expected_updated_at.strip():
        return {
            "error": "expected_updated_at_required",
            "message": (
                f"Refused to change the person {person_id!r} blind: pass expected_updated_at, the updated_at "
                "people_get returned for them, so a change made since is refused instead of overwritten."
            ),
        }
    if not confirm:
        what = f"change the person {person_id!r}" if person_id else "add a person"
        return _confirmation_refusal("people_set", what)
    if person_id:
        return await _get_client().person_change(person_id, body, expected_updated_at=expected_updated_at)
    return await _get_client().person_add(body)


@_tool
async def areas_get(repo: str) -> dict[str, Any]:
    """A repository's areas as embry0 keeps them: ``yaml_text`` (the document as written, comments kept),
    ``areas`` (each ``{name, slug, paths, logs, owners}``), ``generation`` (pass it to areas_set as
    ``expected_generation``), and ``proposal``, the newest map of its areas when there is one. The repository
    carries no file for its areas; repo is "group/name", or a GitLab subgroup path like "group/subgroup/project".
    A repository the key does not cover reads as one nobody registered (404)."""
    return await _get_client().areas_get(repo)


@_tool
async def areas_set(
    repo: str,
    text: str,
    expected_generation: int | None = None,
    dry_run: bool = False,
    reason: str = "",
    confirm: bool = False,
) -> dict[str, Any]:
    """Replace a repository's WHOLE areas document with ``text``, YAML (comments are kept): an optional
    ``version: 1`` and ``areas``, a list of ``{name, paths, logs, owners}``. paths are globs from the
    repository's root (``**`` a whole segment, a trailing ``/`` everything below, ``[[]`` a literal ``[``, and
    none starting with ``!``); owners are logins, who are
    asked first about the area's work and may then answer its decisions. Read it with areas_get and send all of
    it back with ``expected_generation`` set to the ``generation`` that read returned, so a change someone made
    in between is refused (409). A document with problems is refused with a 422 naming every bad key
    (``areas.0.paths.1: ...``), never its value. With ``dry_run=true`` nothing is stored and no confirm is
    needed: the answer lists the areas it would add, remove or change, owners first, and the text diff. A real
    write is recorded in the repository's history and can be undone with areas_undo. Needs an operate key whose
    allowlist covers the repository. Requires confirm=true for a real write."""
    if dry_run:
        return await _get_client().areas_set(
            repo, text, dry_run=True, expected_generation=expected_generation, reason=reason
        )
    if not confirm:
        return _confirmation_refusal("areas_set", f"replace the areas of {repo!r}")
    return await _get_client().areas_set(repo, text, expected_generation=expected_generation, reason=reason)


@_tool
async def areas_map(repo: str, model: str = "", credential_id: str = "", confirm: bool = False) -> dict[str, Any]:
    """Start the area-mapper, a paid read-only agent job that reads the repository and writes its areas
    document, on ``model`` and the stored LLM key ``credential_id`` when given (run with). Its document does not apply by itself: it waits for a person to apply or
    reject it (areas_proposal_decide), and a map already waiting is retired by the new one. 409 while a map
    runs. Requires confirm=true."""
    if not confirm:
        return _confirmation_refusal("areas_map", f"start a paid job that maps the areas of {repo!r}")
    return await _get_client().areas_map(repo, model=model, credential_id=credential_id)


@_tool
async def areas_proposal_get(repo: str) -> dict[str, Any]:
    """The newest map of a repository's areas: its ``status`` (``pending`` waits for a person), what applying
    it would change area by area with the owners it adds or removes first, the text diff, and the agent's
    notes. 404 when the repository was never mapped."""
    return await _get_client().areas_proposal_get(repo)


@_tool
async def areas_proposal_decide(repo: str, proposal_id: str, decision: str, confirm: bool = False) -> dict[str, Any]:
    """Apply (``decision="apply"``) a waiting map as the repository's areas, or reject it
    (``decision="reject"``). An apply is refused (409) when the areas changed since the map started, and is
    recorded in the repository's history, so areas_undo puts the earlier areas back. Applying makes the map's
    owners the people asked about, and able to answer, the area's decisions: say who they are first. Needs an
    operate key whose allowlist covers the repository. Requires confirm=true."""
    if not confirm:
        return _confirmation_refusal("areas_proposal_decide", f"{decision} the map {proposal_id!r} of {repo!r}")
    return await _get_client().areas_proposal_decide(repo, proposal_id, decision)


@_tool
async def areas_undo(repo: str, revision_id: int, confirm: bool = False) -> dict[str, Any]:
    """Put back what change ``revision_id`` of a repository's history replaced: its areas before an applied
    map or a write, or none when that change created them. Only the newest change of the areas can be undone,
    while it is still what is stored (else 409); the undo is itself recorded. Requires confirm=true."""
    if not confirm:
        return _confirmation_refusal("areas_undo", f"undo change {revision_id} of {repo!r}")
    return await _get_client().areas_undo(repo, revision_id)


@_tool
async def repo_skip_testing(repo: str, confirm: bool = False) -> dict[str, Any]:
    """Store a test setup with testing off (qa_required: never) for a registered repo
    ("group/name", or a GitLab subgroup path like "group/subgroup/project"), so its
    jobs skip the test step instead of failing at it. Costs nothing: no agent and no
    forge call. Refused (409) when the repo already has a test setup. Requires
    confirm=true (writes the stored setup)."""
    if not confirm:
        return _confirmation_refusal("repo_skip_testing", f"store a setup with testing off for {repo!r}")
    return await _get_client().repo_skip_testing(repo)


@_tool
async def credential_list() -> list[dict[str, Any]]:
    """Registered forge accounts (id, label, provider, host, masked preview, status, binding count).
    Never returns a secret."""
    return await _get_client().credential_list()


@_tool
async def credential_resolve(repo: str, role: str = "forge", provider: str = "") -> dict[str, Any]:
    """Dry run: which account a job on this repo would use for `role` ("forge", "llm" or
    "verify"), with the precedence trace (repo > owner > host > global > env; "verify" reads
    only repo > owner). Role "llm" needs the model `provider`, such as "anthropic".
    Never returns a secret.

    repo is "group/name", or a GitLab subgroup path like "group/subgroup/project".
    """
    return await _get_client().credential_resolve(repo, role, provider)


@_tool
async def credential_bind(
    repo: str, credential_id: str, role: str = "forge", pinned: bool = False, confirm: bool = False
) -> dict[str, Any]:
    """Bind a registered credential to a repo for `role` (replacing that role's binding, keeping
    others). Role "forge" (the default) is the account every future job on the repo pushes and
    opens PRs as; "verify" is the forge token embry0 dispatches and reads the repo's
    verification runs with, on its verify repository. Requires confirm=true and an admin-scope
    key. Never returns a secret.

    repo is "group/name", or a GitLab subgroup path like "group/subgroup/project".
    """
    if not confirm:
        return _confirmation_refusal("credential_bind", f"bind {credential_id!r} to {repo!r} for role {role!r}")
    return await _get_client().credential_bind(repo, credential_id, role, pinned)


@_tool
async def credential_bindings_get(scope_kind: str, scope_value: str = "") -> dict[str, Any]:
    """The bindings of one owner, host or global scope (scope_kind "owner", "host" or
    "global"): which credential each role uses there. scope_value is "<forge>:<owner>"
    for an owner (such as "github:acme"), the forge host for a host, and empty for
    global. A repo's own bindings are on repo_get and credential_resolve.
    Never returns a secret."""
    return await _get_client().credential_bindings_get(scope_kind, scope_value)


@_tool
async def credential_bindings_set(
    scope_kind: str, scope_value: str, bindings: list[dict[str, Any]], confirm: bool = False
) -> dict[str, Any]:
    """Replace every binding of one owner, host or global scope. Each binding is
    {"credential_id", "role", "pinned" (default false), "priority" (default 0)}; role is
    "forge" or "llm", or "deploy" on a host, "tailnet" on the global scope and "verify" (a
    forge token for verification runs) on an owner. The list
    replaces the scope's bindings whole: read them first with credential_bindings_get
    and send back every binding you read, whatever its role, with the new one added.
    An owner's forge binding makes every repo under it push and open PRs as that
    account; a global llm binding adds the account to the pool every job draws from.
    The API checks each field. Requires confirm=true and an admin key.
    Never returns a secret."""
    if not confirm:
        return _confirmation_refusal(
            "credential_bindings_set",
            f"replace the {scope_kind} bindings of {scope_value or 'the global scope'!r} with {len(bindings)} binding(s)",
        )
    return await _get_client().credential_bindings_set(scope_kind, scope_value, bindings)


@mcp.prompt(
    name="setup",
    title="Set up this deployment",
    description=(
        "Step by step: model access, a forge credential, an organization and its repositories, "
        "webhooks, testing and spend limits, then a check of each."
    ),
)
def setup() -> str:
    return SETUP_PROMPT


def main() -> None:
    """Console entry point: run the MCP server over stdio."""
    mcp.run()


if __name__ == "__main__":
    main()
