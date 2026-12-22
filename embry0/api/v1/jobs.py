"""Jobs API — create, list, get, cancel jobs."""

import uuid
from typing import Any

import structlog
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from embry0.api.answers import audit_answer, refuse_unless_theirs, request_answerer, request_via
from embry0.api.deps import get_jobs_repo, request_actor, require_operator
from embry0.api.issue_allowlist import hide_input_unless_covered, without_hidden_issues
from embry0.api.job_allowlist import hide_job_unless_covered, job_hidden, stream_scope
from embry0.api.repo_allowlist import covered_slugs, enforce_repo_allowlist, refusal_detail, restricted_key_name
from embry0.api.schemas import JobCreateRequest, JobListResponse, JobResponse, QAJobOverrides
from embry0.api.schemas.jobs import DoneWhenEditRequest, JobResumeRequest
from embry0.api.served import ServedRoute
from embry0.api.trigger_context import trigger_labels_to_name
from embry0.api.v1.run_with import checked_run_with
from embry0.audit.helpers import emit_audit
from embry0.json_text import STORED_DEPTH, nested_deeper_than
from embry0.safety.redaction import job_secret_values, redact_event
from embry0.services.answer_recorder import (
    answers_context,
    ended_issue_takes_no_answer,
    ended_job_takes_no_answer,
    record_answer,
    start_again_says,
)
from embry0.services.answer_rule import Answerer
from embry0.services.run_with import RunWith, apply_run_with
from embry0.storage.database import StoredValueTooDeep, read_jsonb_text
from embry0.storage.repositories.jobs import JobsRepository
from embry0.storage.repositories.repos import UnregisteredRepoError

logger = structlog.get_logger(__name__)

router = APIRouter(route_class=ServedRoute)


class AnswerJobInputRequest(BaseModel):
    answer: str


CREATE_A_JOB = "create a job"


async def check_agent_models(request: Request, agent_models: dict[str, str] | None) -> None:
    # RAV-1297: explicit per-agent model overrides must name enabled models —
    # a clear 422 at submit beats the runtime tier-fallback substituting one.
    # Fail-open when the repo isn't wired (minimal test apps).
    if agent_models:
        from embry0.services.model_enablement import UnpricedModelError, ensure_models_priced

        try:
            ensure_models_priced(agent_models.values())
        except UnpricedModelError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
    provider_repo = getattr(request.app.state, "provider_repo", None)
    if agent_models and provider_repo is not None:
        from embry0.services.model_enablement import DisabledModelError, ensure_models_enabled

        try:
            await ensure_models_enabled(agent_models.values(), provider_repo)
        except DisabledModelError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc


def onboard_refusal(request: Request, repo: str) -> str | None:
    """What :func:`start_onboard_job` would refuse the caller with on ``repo`` (no agent
    model overrides), or None; no log and no audit row. A dry run answers with this."""
    detail = refusal_detail(request, repo, action=CREATE_A_JOB)
    if detail is not None:
        return detail
    if getattr(request.app.state, "issue_executor", None) is None:
        return "executor not initialized"
    return None


async def start_onboard_job(
    request: Request,
    *,
    repo: str,
    branch: str | None,
    skip_smoke: bool = False,
    agent_models: dict[str, str] | None = None,
    proposal_id: str | None = None,
    run_with: RunWith | None = None,
) -> str:
    """EMB-50: start an onboard job after every check ``POST /jobs`` runs first.

    The calling key's repository allowlist, the agent model overrides and
    the executor, then the dispatch under the caller's actor, which the
    executor's ``onboard.job_created`` audit row names. ``POST /jobs {"pipeline": "onboard"}`` and the
    organization onboard action both start their jobs here, so the action
    cannot start a job the caller's key could not start through the route.
    ``proposal_id`` runs it in propose mode (ADR 0019): the draft is stored on
    that setup proposal, not as the test setup. Without a ``branch`` the
    executor resolves the repo's base branch (#29).
    Raises HTTPException as the route answers.
    """
    await enforce_repo_allowlist(request, repo, action=CREATE_A_JOB)
    from embry0.storage.repositories.repos import RegistrationRefused
    from embry0.workflows.verification_runs.config import verify_repository_refusal

    # An onboard job stores a QA config, which registers the repository (spec 2026-12-10, section 17).
    refused = await verify_repository_refusal(
        getattr(request.app.state, "settings", None), repo, action="start an onboard job"
    )
    if refused is not None:
        raise RegistrationRefused(refused)  # the app answers it: 422, ERR_REGISTRATION_REFUSED
    await check_agent_models(request, agent_models)
    executor = getattr(request.app.state, "issue_executor", None)
    if executor is None:
        raise HTTPException(status_code=503, detail="executor not initialized")
    try:
        job_id: str = await executor.start_onboard_job(
            repo=repo,
            branch=branch,
            skip_smoke=skip_smoke,
            agent_models=agent_models,
            dispatched_by=request_actor(request),
            proposal_id=proposal_id,
            run_with=run_with,
            by_allowlisted_key=restricted_key_name(request) is not None,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return job_id


@router.post("/jobs", status_code=201)
async def create_job(
    req: JobCreateRequest, request: Request, jobs: JobsRepository = Depends(get_jobs_repo)
) -> dict[str, Any]:
    # EMB-50: onboard pipeline — analyze the repo + generate its qa.yaml into
    # the external config store. Issue-less, like qa. Without a branch the
    # executor resolves the repo's base branch (#29). Its checks live in
    # start_onboard_job, which the organization onboard action shares.
    run_repo = req.repo or (req.context.repo if req.context else None)
    run_with = await checked_run_with(request, req.run_with, run_repo)
    if req.pipeline == "onboard":
        assert req.repo is not None  # noqa: S101 — schema-enforced for onboard
        job_id = await start_onboard_job(
            request,
            repo=req.repo,
            branch=req.branch or None,
            skip_smoke=req.skip_smoke,
            agent_models=req.agent_models,
            run_with=run_with,
        )
        job = await jobs.get(job_id)
        return job or {"job_id": job_id}

    # The schema has folded `repo` into `context` for git jobs; a non-git job
    # names no repository, which a repository-restricted key may not start.
    await enforce_repo_allowlist(request, run_repo, action=CREATE_A_JOB)
    await check_agent_models(request, req.agent_models)

    # QA pipeline takes a different code path: no triage, no issue, dispatched
    # via IssueExecutor.start_job which seeds the QA initial state.
    if req.pipeline == "qa":
        if not req.branch:
            raise HTTPException(status_code=400, detail="qa pipeline requires 'branch'")
        executor = getattr(request.app.state, "issue_executor", None)
        if executor is None:
            raise HTTPException(status_code=503, detail="executor not initialized")
        qa_overrides = (req.qa or QAJobOverrides()).model_dump()
        try:
            job_id = await executor.start_job(
                repo=req.repo,
                branch=req.branch,
                pipeline="qa",
                qa_overrides=qa_overrides,
                agent_models=req.agent_models,
                dispatched_by=request_actor(request),
                run_with=run_with,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        job = await jobs.get(job_id)
        return job or {"job_id": job_id}

    # #30: review one pull request now. Skips the repo's pr_review.enabled
    # setting, never its other gates; the dispatcher says why when it refuses.
    if req.pipeline == "pr-review":
        dispatcher = getattr(request.app.state, "pr_review_dispatcher", None)
        if dispatcher is None:
            raise HTTPException(status_code=503, detail="pull request review is not initialized")
        assert req.repo is not None and req.number is not None  # noqa: S101 — schema-enforced
        try:
            chosen = {"run_with": run_with} if run_with is not None else {}
            result = await dispatcher.dispatch_manual(
                repo=req.repo, number=req.number, actor=request_actor(request), **chosen
            )
        except UnregisteredRepoError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if result.reason == "repo_not_registered":
            raise HTTPException(status_code=400, detail=f"review not started: {result.reason}")
        if not result.dispatched or not result.job_id:
            raise HTTPException(status_code=409, detail=f"review not started: {result.reason}")
        job = await jobs.get(result.job_id)
        return job or {"job_id": result.job_id}

    # Legacy issue-to-pr path. ``task`` non-empty is enforced at the schema
    # layer (JobCreateRequest._enforce_task_for_non_qa) — assertion below is a
    # safety net for type checkers.
    assert req.task is not None  # noqa: S101 — schema-enforced

    # Merge per-job overrides into pipeline_config so triage/dispatch can
    # honour them downstream (see IssueExecutor._run_workflow + agent node).
    # RAV-1058: max_budget_usd and the execution/auth mode overrides used to be
    # accepted by the schema and silently dropped here — linear_dispatch and
    # the dashboard both send them expecting effect.
    effective_config = dict(req.pipeline_config) if req.pipeline_config else None
    if req.agent_models:
        effective_config = {**(effective_config or {}), "agent_models_override": req.agent_models}
    if req.max_budget_usd is not None:
        effective_config = {**(effective_config or {}), "max_budget_usd": req.max_budget_usd}
    if req.execution_mode_override:
        effective_config = {**(effective_config or {}), "execution_mode_override": req.execution_mode_override}
    if req.auth_mode_override:
        effective_config = {**(effective_config or {}), "auth_mode_override": req.auth_mode_override}
    effective_config = apply_run_with(effective_config, run_with)

    trace_id = f"trc-{uuid.uuid4().hex[:12]}"
    job_id = await jobs.create(
        # The repository the job works on, also when it is named by a git context alone, so the row says so:
        # GET /jobs?repo=, the world view and the stats find the job under it.
        repo=run_repo,
        task=req.task,
        issue_number=req.issue_number,
        pipeline_template=req.pipeline_template,
        pipeline_config=effective_config,
        sandbox_profile=req.sandbox_profile,
        trace_id=trace_id,
        context=req.context.model_dump() if req.context else None,
        # #246: the API principal is this job's actor — the identity the
        # dispatch rate limit buckets on.
        dispatched_by=request_actor(request),
    )
    config = request.app.state.config
    db = getattr(request.app.state, "db", None)
    await emit_audit(
        db,
        "job_created",
        actor=request_actor(request),
        details={"job_id": job_id, "repo": run_repo},
        audit_log_path=config.audit_log_path,
    )

    # Dispatch the issue-to-pr workflow in the background. Without this the row
    # would sit in `pending` forever: the direct POST /jobs path created the job
    # but never ran it (only the issues path dispatched the workflow). The
    # workflow tolerates a null issue_id for an issue-less, API-submitted job.
    executor = getattr(request.app.state, "issue_executor", None)
    if executor is None:
        raise HTTPException(status_code=503, detail="executor not initialized")
    executor.submit_job(
        job_id,
        repo=req.repo,
        title=req.task,
        github_number=req.issue_number,
        additional_context=req.additional_context or "",
    )

    job = await jobs.get(job_id)
    return job or {"job_id": job_id}


BRIEF_TASK_CHARS = 200


def _brief_task(task: str) -> tuple[str, bool]:
    """The first line of a task, cut to ``BRIEF_TASK_CHARS``.

    A job's task is its whole prompt. A watcher analysis job's prompt is the
    log briefing it analysed, tens of thousands of characters, and a list page
    of twenty such jobs carried close to a megabyte of text the table clipped
    to one cell. Lists ask for the brief form; the full text stays on
    ``GET /jobs/{job_id}``.
    """
    first_line = task.split("\n", 1)[0]
    cut = first_line[:BRIEF_TASK_CHARS]
    if cut == task:
        return task, False
    return cut.rstrip() + "…", True


@router.get("/jobs")
async def list_jobs(
    request: Request,
    status: str | None = None,
    repo: str | None = None,
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    exclude_dispatched_by: str | None = Query(
        default=None,
        description="Comma-separated actors whose jobs are left out (a deploy leaves out the scout's: embry0:scout)",
    ),
    brief: bool = Query(
        default=False,
        description=(
            "Cut each task to its first line, at most 200 characters, and set "
            "task_truncated. The full text is on GET /jobs/{job_id}."
        ),
    ),
    jobs: JobsRepository = Depends(get_jobs_repo),
) -> JobListResponse:
    excluded = [a.strip() for a in (exclude_dispatched_by or "").split(",") if a.strip()] or None
    # A key with a repository allowlist lists only its repositories' jobs, narrowed before the page and the total.
    rows, total = await jobs.list_all(
        status=status,
        repo=repo,
        limit=limit,
        offset=offset,
        exclude_dispatched_by=excluded,
        repos=covered_slugs(request),
        for_display=True,
    )
    # Nor does it name an issue the key does not read.
    await without_hidden_issues(request, rows)
    items = [JobResponse(**r) for r in rows]
    if brief:
        for item in items:
            item.task, item.task_truncated = _brief_task(item.task)
    titles = await _brief_titles(request, [item.job_id for item in items])
    for item in items:
        item.brief_title = titles.get(item.job_id)
    return JobListResponse(jobs=items, total=total, offset=offset, limit=limit)


async def _current_briefs(request: Request, job_ids: list[str]) -> dict[str, dict[str, Any]]:
    """The job briefs written from the jobs as they are now (spec 2026-10-26); none when they cannot be read."""
    briefs = getattr(request.app.state, "job_briefs_repo", None)
    if briefs is None or not job_ids:
        return {}
    try:
        return dict(await briefs.current(job_ids))
    except Exception:
        import structlog

        structlog.get_logger(__name__).warning("job_briefs_unread", exc_info=True)
        return {}


async def _brief_titles(request: Request, job_ids: list[str]) -> dict[str, str]:
    return {job_id: str(row["title"]) for job_id, row in (await _current_briefs(request, job_ids)).items()}


async def _brief_and_words(
    request: Request, jobs: Any, job: dict[str, Any]
) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    """A job's brief (or None until it is written) and its status in plain words (spec 2026-10-26)."""
    from embry0.services.job_briefs import brief_view
    from embry0.services.job_status_words import status_words
    from embry0.services.world import failure_words

    row = (await _current_briefs(request, [str(job["job_id"])])).get(str(job["job_id"]))
    interrupt = None
    if job.get("status") in ("paused", "awaiting_input"):
        try:
            found = await jobs.latest_interrupt(str(job["job_id"]))
            interrupt = found if isinstance(found, dict) else None
        except Exception:
            import structlog

            structlog.get_logger(__name__).warning("job_interrupt_unread", job_id=job["job_id"], exc_info=True)
    failure = failure_words(job.get("error_code"), job.get("error_message")) if job.get("status") == "failed" else None
    return (brief_view(row) if row else None), status_words(job, interrupt, failure=failure)


async def _issue_ended(request: Request, job: dict[str, Any]) -> str | None:
    """The status of the job's issue when it is closed or cancelled (#521); None otherwise, or with no issue."""
    from embry0.services.issue_executor import ENDED_ISSUE_STATUSES

    issues = getattr(request.app.state, "issues_repo", None)
    if issues is None or not job.get("issue_id"):
        return None
    status = str(((await issues.get(job["issue_id"])) or {}).get("status") or "")
    return status if status in ENDED_ISSUE_STATUSES else None


def _job_not_found() -> HTTPException:
    """What the routes that read or act on a job's row answer for a job that does not exist, and for one the
    caller's key does not cover (``embry0.api.job_allowlist``)."""
    return HTTPException(status_code=404, detail="Job not found")


@router.get("/jobs/{job_id}")
async def get_job(job_id: str, request: Request, jobs: JobsRepository = Depends(get_jobs_repo)) -> dict[str, Any]:
    try:
        job = await jobs.get(job_id)
    except StoredValueTooDeep:
        # The row holds a value too deep to read (#527): shown with it as a stand-in, served as too deep to show.
        job = await jobs.get_for_display(job_id)
    if not job:
        raise _job_not_found()
    await hide_job_unless_covered(request, job, _job_not_found())
    await without_hidden_issues(request, [job])
    if job.get("account_wait") and job.get("status") != "paused":
        # Spent account waits: only a paused job waits; a cancelled one keeps the stale record.
        job["account_wait"] = None
    # Per-agent cost breakdown (E7 lean variant — aggregates existing traces rows).
    traces_repo = getattr(request.app.state, "traces_repo", None)
    if traces_repo is not None:
        try:
            job["cost_breakdown"] = await traces_repo.sum_by_agent_for_job(job_id)
        except Exception:
            import structlog

            structlog.get_logger(__name__).warning("cost_breakdown_query_failed", job_id=job_id, exc_info=True)
            job["cost_breakdown"] = []
        # #281: why each errored run failed — diagnosis + redacted stderr tail.
        # Served here (dashboard, MCP job_get) and nowhere public.
        try:
            job["agent_failures"] = await traces_repo.failures_for_job(job_id)
        except Exception:
            import structlog

            structlog.get_logger(__name__).warning("agent_failures_query_failed", job_id=job_id, exc_info=True)
            job["agent_failures"] = []
    job["brief"], job["status_words"] = await _brief_and_words(request, jobs, job)
    # #471: when this pause ends, by the expiry's own rule, so the dashboard counts down to what the sweeper does.
    from embry0.execution.image_manager import paused_job_expires_at

    ttl = getattr(getattr(request.app.state, "config", None), "paused_job_ttl_hours", 48)
    expires = paused_job_expires_at(job, int(ttl))
    job["pause_expires_at"] = expires.isoformat() if expires else None
    return job


@router.get("/jobs/{job_id}/inputs")
async def get_job_inputs(job_id: str, request: Request) -> list[Any]:
    """Get all inputs (questions) for a job."""
    if await job_hidden(request, job_id):
        return []
    inputs_repo = request.app.state.inputs_repo
    # A question about an issue the key does not read is left out (embry0.api.issue_allowlist).
    result: list[Any] = await inputs_repo.list_by_job(job_id, repos=covered_slugs(request))
    return result


LOG_EVENTS_PAGE_DEFAULT = 500
LOG_EVENTS_PAGE_MAX = 1000


@router.get("/jobs/{job_id}/logs/events")
async def get_job_log_events(
    job_id: str,
    request: Request,
    since_seq: int = Query(0, ge=0, description="Return only events with a seq greater than this."),
    limit: int = Query(LOG_EVENTS_PAGE_DEFAULT, ge=1, le=LOG_EVENTS_PAGE_MAX),
    jobs: JobsRepository = Depends(get_jobs_repo),
) -> dict[str, Any]:
    """Get one page of persisted pipeline events for a job, oldest first.

    Each event carries its ``event_seq`` (the same cursor the WS replay
    uses). To read the whole log, call again with
    ``since_seq=next_since_seq`` while ``has_more`` is true (#203).
    """
    # One row past the page tells "exactly limit rows" from "more to come". A job the caller's key does not cover
    # has no events, as a job that does not exist has none.
    hidden = await job_hidden(request, job_id)
    rows = [] if hidden else await jobs.get_log_events(job_id, since_seq=since_seq, limit=limit + 1)
    has_more = len(rows) > limit
    result = []
    next_since_seq = since_seq
    for e in rows[:limit]:
        row_id = e.get("id")
        if isinstance(row_id, int):
            next_since_seq = max(next_since_seq, row_id)
        payload = e.get("payload", {})
        if nested_deeper_than(payload, STORED_DEPTH):
            # An agent's event (a tool call's input, say) nested deeper than the
            # answer can serialize is shown as its text, as an unreadable one is.
            payload = {"type": "raw", "message": str(e.get("text") or "")}
        if isinstance(payload, dict):
            if isinstance(row_id, int):
                payload = {**payload, "event_seq": row_id}
            result.append(payload)
    return {"events": result, "next_since_seq": next_since_seq, "has_more": has_more}


def _as_object(value: Any) -> Any:
    """A jsonb column as the dashboard expects it: asyncpg hands it back decoded
    when the pool has a codec and as text when it does not."""
    if isinstance(value, str):
        try:
            return read_jsonb_text(value)  # as the codec reads it, not a second copy (#597)
        except ValueError:
            return value
    return value


@router.get("/jobs/{job_id}/verification")
async def get_job_verification(job_id: str, request: Request) -> dict[str, Any]:
    """The job's verification result (docs/verification.md, "The result"): the
    ``job_verifications`` row the verify node wrote, 404 when the job has none."""
    repo = getattr(request.app.state, "job_verifications_repo", None)
    row = await repo.get(job_id) if repo is not None and not await job_hidden(request, job_id) else None
    if row is None:
        raise HTTPException(status_code=404, detail="No verification for this job")
    row = dict(row)
    row["report"] = _as_object(row.get("report"))
    return row


async def _job_scrub_values(request: Request, job_id: str) -> list[str]:
    """The values a transcript of this job is scrubbed with: the registry and
    this process's secret-looking env vars, plus the job's own env vars as the
    sandbox had them. The sandbox scrubbed the event stream with
    ``secret_env_values()`` over an environment that held the job's decrypted
    env vars (embry0/sandbox/runner.py); the stored messages never passed
    through that, so the route rebuilds that environment with the
    orchestrator's own loader and adds every secret-typed value outright. A
    job or repo that cannot be resolved scrubs with what the process has."""
    executor = getattr(request.app.state, "issue_executor", None)
    jobs = getattr(request.app.state, "jobs_repo", None)
    rows: list[dict[str, Any]] | None = None
    if executor is not None and jobs is not None:
        try:
            job = await jobs.get(job_id)
            repo_name = job.get("repo") if job else None
            if repo_name:
                rows = await executor._load_merged_env_vars(repo_name, job_id)
            else:
                logger.debug("session_scrub_repo_unresolved", job_id=job_id)
        except Exception:
            logger.debug("session_scrub_env_vars_unavailable", job_id=job_id, exc_info=True)
    return job_secret_values(rows)


@router.get("/jobs/{job_id}/agents/{agent_type}/session", dependencies=[require_operator])
async def get_agent_session(job_id: str, agent_type: str, request: Request) -> Response:
    """The stored conversation of one agent for this job (``agent_sessions``
    is one row per job and agent type, its ``messages`` merged across the
    agent's runs), every message passed through :func:`redact_event`. 204 when
    the row holds only a CLI ``session_blob`` (not exposed), 404 when there is
    no row. Operator tier: a transcript shows what the agent saw in the
    sandbox, scrubbed after the fact, where the event stream was scrubbed as
    it was written; a read key gets 403."""
    repo = getattr(request.app.state, "agent_sessions_repo", None)
    row = await repo.get(job_id, agent_type) if repo is not None and not await job_hidden(request, job_id) else None
    if row is None:
        raise HTTPException(status_code=404, detail="No stored session for this agent")
    messages = _as_object(row.get("messages"))
    if not messages:
        return Response(status_code=204)
    known = await _job_scrub_values(request, job_id)
    last_turn_at = row.get("last_turn_at")
    return JSONResponse(
        {
            "job_id": row.get("job_id", job_id),
            "agent_type": row.get("agent_type", agent_type),
            "mode": row.get("mode"),
            "session_id": row.get("session_id"),
            "last_turn_at": last_turn_at.isoformat() if hasattr(last_turn_at, "isoformat") else last_turn_at,
            # Wrapped so a plain-string message is scrubbed like a dict's values.
            "messages": [redact_event({"m": m}, known)["m"] for m in messages],
        }
    )


@router.post("/jobs/{job_id}/events-token")
async def create_events_token(job_id: str, request: Request) -> dict[str, Any]:
    """Mint a short-lived, single-job WS token for browser event streams.

    Authenticated with the normal Bearer header (router-level deps); the
    returned token is the only credential the browser puts in the WS
    subprotocol — the raw API key never rides the handshake. The SSE
    events token works the same way.
    """
    # RAV-1070; the SSE events-token precedent is RAV-1060.
    from embry0.api.scoped_tokens import mint_scoped_token, signing_material

    # A job the caller's key does not cover gets a token whose stream reads nothing, as for a job that does not exist.
    scope = await stream_scope(request, f"ws:{job_id}", job_id)
    token, expires_in = mint_scoped_token(signing_material(request.app.state.config), scope)
    return {"token": token, "expires_in": expires_in}


@router.post("/jobs/{job_id}/inputs/{input_id}/answer")
async def answer_job_input(
    job_id: str,
    input_id: str,
    req: AnswerJobInputRequest,
    request: Request,
    jobs: JobsRepository = Depends(get_jobs_repo),
) -> dict[str, Any]:
    """Answer an agent question on a job — the issue-less-job path.

    Direct POST /jobs runs have no issue row, so the issue-scoped answer
    endpoint cannot serve them. Mirrors its contract: records the answer,
    and when no blocking questions remain pending for the job, resumes the
    workflow from its checkpoint with the accumulated Q&A as context.
    Issue-backed inputs should keep using the issues endpoint (its resume
    path also updates the issue row), but this one tolerates them.
    """
    return await answer_job_input_as(
        job_id, input_id, req, request, jobs, await request_answerer(request), via=request_via(request)
    )


async def answer_job_input_as(
    job_id: str,
    input_id: str,
    req: AnswerJobInputRequest,
    request: Request,
    jobs: JobsRepository,
    answerer: Answerer,
    *,
    via: str,
    card_id: str | None = None,
) -> dict[str, Any]:
    """The one path an agent's question on a job is answered by (spec D6), as ``answerer``: whoever authenticated,
    the person a chat assistant verified, or a card's presser. They must be the job's to answer
    (:func:`~embry0.services.answer_rule.job_refusal`); the answer is audited with ``via`` and ``card_id``."""
    # EMB-43.
    job = await jobs.get(job_id)
    if not job:
        raise _job_not_found()
    # An answer resumes the job once no blocking question is left.
    action = "answer a question on a job"
    await hide_job_unless_covered(request, job, _job_not_found(), action=action)
    await refuse_unless_theirs(request, answerer, job)
    actor = answerer.actor

    inputs_repo = request.app.state.inputs_repo
    inp = await inputs_repo.get(input_id)
    missing_input = HTTPException(status_code=404, detail="Input not found")
    if not inp or inp["job_id"] != job_id:
        raise missing_input
    # A question about an issue the key does not read answers as one that does not exist; the answer would reach
    # that issue (its tracker's comment, its status).
    await hide_input_unless_covered(request, inp, missing_input, action=action)
    # RAV-1059: auto_answered rows stay answerable — a human answer overrides
    # the orchestrator's auto-answer post-hoc (the state.py contract). The
    # override lands in the accumulated Q&A context the agent sees on its
    # next resume; only a real human answer is final.
    if inp["status"] == "answered":
        raise HTTPException(status_code=409, detail="Input has already been answered")
    labels = await trigger_labels_to_name(request)
    ended = ended_job_takes_no_answer(job, labels) or ended_issue_takes_no_answer(
        job, await _issue_ended(request, job), labels
    )
    if ended is not None:
        raise HTTPException(status_code=409, detail=ended)

    # RAV-1076: shared record path — persists the answer, mirrors it to the
    # Telegram question message, and posts the Q&A on the linked Linear issue.
    # answered_by carries the real principal (session email / key name), not
    # the historical hardcoded "user".
    executor = request.app.state.issue_executor
    if executor.draining:
        # #499: an answer recorded now could not resume the job, and could not be sent again once recorded.
        raise HTTPException(status_code=503, detail="embry0 is shutting down; answer again once it is back")
    recorded = await record_answer(
        inp=inp,
        answer=req.answer,
        answered_by=actor,
        channel="api",
        inputs_repo=inputs_repo,
        issues_repo=getattr(request.app.state, "issues_repo", None),
        tracker_channels=getattr(request.app.state, "tracker_channels", None),
        config=getattr(request.app.state, "config", None),
    )
    if recorded is False:
        # #499: another answer to this question was taken first, between the read above and this write.
        raise HTTPException(status_code=409, detail="Input has already been answered")
    await audit_answer(
        request, "job.question.answered", answerer, via=via, card_id=card_id, job_id=job_id, input_id=input_id
    )

    pending = await inputs_repo.count_pending_blocking_for_job(job_id)
    if pending == 0:
        fresh = await jobs.get(job_id)
        if fresh and fresh["status"] == "awaiting_input":
            answered = await inputs_repo.list_all_answered_for_job(job_id)
            # #499: the job is taken before its resume is scheduled, so two answers that each find no question
            # left resume it once; the second answer is recorded all the same.
            await executor.resume_answered(
                inp.get("issue_id") or None,
                job_id,
                answers_context(answered),
                kind="resume_via_job_answer",
            )

    updated = await inputs_repo.get(input_id)
    return dict(updated or {})


@router.post("/jobs/{job_id}/inputs/{input_id}/skip")
async def skip_job_input(
    job_id: str,
    input_id: str,
    request: Request,
    jobs: JobsRepository = Depends(get_jobs_repo),
) -> dict[str, Any]:
    """Skip an agent's question on a job, while it is still pending: the job goes on without its answer once no
    blocking question is left, as after an answer."""
    return await skip_job_input_as(
        job_id, input_id, request, jobs, await request_answerer(request), via=request_via(request)
    )


async def skip_job_input_as(
    job_id: str,
    input_id: str,
    request: Request,
    jobs: JobsRepository,
    answerer: Answerer,
    *,
    via: str,
    card_id: str | None = None,
) -> dict[str, Any]:
    """The one path an agent's question is skipped by (spec D6), as ``answerer``, under the same rule as an answer
    (:func:`~embry0.services.answer_rule.job_refusal`). Only a pending question is skipped: one answered, skipped
    or auto-answered first answers 409. Audited with ``via`` and ``card_id``."""
    job = await jobs.get(job_id)
    if not job:
        raise _job_not_found()
    action = "skip a question on a job"
    await hide_job_unless_covered(request, job, _job_not_found(), action=action)
    await refuse_unless_theirs(request, answerer, job)
    inputs_repo = request.app.state.inputs_repo
    inp = await inputs_repo.get(input_id)
    missing_input = HTTPException(status_code=404, detail="Input not found")
    if not inp or inp["job_id"] != job_id:
        raise missing_input
    await hide_input_unless_covered(request, inp, missing_input, action=action)
    labels = await trigger_labels_to_name(request)
    ended = ended_job_takes_no_answer(job, labels) or ended_issue_takes_no_answer(
        job, await _issue_ended(request, job), labels
    )
    if ended is not None:
        raise HTTPException(status_code=409, detail=ended)
    executor = request.app.state.issue_executor
    if executor.draining:
        raise HTTPException(status_code=503, detail="embry0 is shutting down; skip it again once it is back")
    if not await inputs_repo.skip_pending(input_id, skipped_by=answerer.actor):
        raise HTTPException(status_code=409, detail="Input has already been answered or skipped")
    await audit_answer(
        request, "job.question.skipped", answerer, via=via, card_id=card_id, job_id=job_id, input_id=input_id
    )
    if await inputs_repo.count_pending_blocking_for_job(job_id) == 0:
        fresh = await jobs.get(job_id)
        if fresh and fresh["status"] == "awaiting_input":
            await executor.resume_answered(
                inp.get("issue_id") or None,
                job_id,
                answers_context(await inputs_repo.list_all_answered_for_job(job_id)),
                kind="resume_via_job_answer",
            )
    return dict(await inputs_repo.get(input_id) or {})


@router.post("/jobs/{job_id}/resume")
async def resume_job(
    job_id: str,
    req: JobResumeRequest,
    request: Request,
    jobs: JobsRepository = Depends(get_jobs_repo),
) -> dict[str, Any]:
    """Resume a paused job with optional guidance."""
    return await resume_job_as(job_id, req, request, jobs, await request_answerer(request), via=request_via(request))


async def resume_job_as(
    job_id: str,
    req: JobResumeRequest,
    request: Request,
    jobs: JobsRepository,
    answerer: Answerer,
    *,
    via: str,
    card_id: str | None = None,
) -> dict[str, Any]:
    """The one path a pause is answered by (spec D6), as ``answerer``: whoever authenticated, the person a chat
    assistant verified, or a card's presser. They must be the job's to answer
    (:func:`~embry0.services.answer_rule.job_refusal`); the answer is audited with ``via`` and ``card_id``."""
    job = await jobs.get(job_id)
    if not job:
        raise _job_not_found()
    await hide_job_unless_covered(request, job, _job_not_found(), action="resume a job")
    await refuse_unless_theirs(request, answerer, job)
    actor = answerer.actor

    async def answered(outcome: dict[str, Any]) -> dict[str, Any]:
        await audit_answer(
            request, "job.pause.answered", answerer, via=via, card_id=card_id, job_id=job_id, choice=req.choice
        )
        return outcome

    if job["status"] != "paused":
        raise HTTPException(status_code=409, detail=f"Job is {job['status']}, not paused")

    executor = request.app.state.issue_executor
    issue_ended = await _issue_ended(request, job)
    if issue_ended is not None:
        # #521: a paused job of a closed or cancelled issue cannot go on (its resume could not move the issue);
        # it may only be stopped, which releases its sandbox.
        if req.choice == "abandon":
            await executor.cancel_job(job_id, actor=actor)
            return await answered({"job_id": job_id, "status": "cancelled", "choice": "abandon"})
        raise HTTPException(
            status_code=409,
            detail=f"Job {job_id}'s issue is {issue_ended}, so the job cannot go on. Stop it to release its sandbox; "
            + start_again_says(job_id, await trigger_labels_to_name(request)),
        )
    if job.get("account_wait"):
        # Spent account waits (spec 2026-10-25): a job parked for its account
        # stops waiting on "abandon" and otherwise goes on now ("Try now").
        # One whose account is still spent is parked again by the pre-check.
        if req.choice == "abandon":
            await executor.cancel_job(job_id, actor=actor)
            return await answered({"job_id": job_id, "status": "cancelled", "choice": "abandon"})
        if executor.draining:
            raise HTTPException(status_code=503, detail="embry0 is shutting down; try again once it is back")
        if not await jobs.claim_account_wait(job_id):
            raise HTTPException(status_code=409, detail="Job is no longer waiting for an account")
        executor.go_on_after_account_wait(job)
        return await answered({"job_id": job_id, "status": "resuming", "choice": "account_ready"})

    summary = await _pause_summary(jobs, job_id)
    offered = _offered_in(summary)
    if offered is not None and req.choice not in offered:
        # A choice the pause did not offer (#182 review): "merge as is" where the
        # work is only in the sandbox, a continue at a hard budget ceiling or
        # where the sandbox lacks a toolchain. The job stays paused, its sandbox
        # kept; max_retries_node still reads such a choice as a stop, should one
        # reach it by another path. The message is a person's words, which a
        # chat shows as it is; choice and offered are the ids an API caller sends.
        from embry0.services.job_status_words import option_words

        words = " or ".join(f'"{option_words(option)}"' for option in offered)
        raise HTTPException(
            status_code=409,
            detail={
                "message": f'This pause does not offer "{option_words(req.choice)}"; it offers {words}.',
                "choice": req.choice,
                "offered": offered,
            },
        )

    if req.extra_budget_usd is not None:
        await _check_extra_budget(request, req.extra_budget_usd)
    # Worked out before the resume is scheduled, while the job's saved state is still its pause's (#651 review).
    capped = await _capped_extra(
        request, executor, job_id, str(job.get("pipeline_template") or ""), req.choice, req.extra_budget_usd
    )

    # #470: the pause is taken, paused -> running, in one statement before anything is scheduled, so two resumes of
    # it sent at once cannot both run it: the second finds the job running and is refused with what it is now.
    if executor.draining:
        raise HTTPException(status_code=503, detail="embry0 is shutting down; try again once it is back")
    if not await jobs.claim_pause(job_id):
        now = await jobs.get(job_id)
        raise HTTPException(status_code=409, detail=f"Job is {(now or {}).get('status') or 'gone'}, not paused")

    # issue_id is None for issue-less, API-submitted jobs (POST /jobs with a
    # task string). The workflow tolerates that on first run (submit_job
    # dispatches with a null issue_id from create_job) and
    # IssuesRepository.update() no-ops on a missing issue, so resume must
    # tolerate it too — otherwise every paused API job is unrecoverable (its
    # interrupt options can never be exercised; only /cancel works).
    issue_id = job.get("issue_id") or None

    from embry0.orchestration.restart import ExecutorDraining

    try:
        executor.schedule_resume(
            issue_id,
            job_id,
            {
                "choice": req.choice,
                "guidance": req.guidance,
                **({"extra_budget_usd": req.extra_budget_usd} if req.extra_budget_usd else {}),
                # Who continued it, for the job.budget_raised audit row a raise writes.
                "actor": actor,
            },
            kind="resume_via_api",
            claimed="paused",
        )
    except ExecutorDraining:
        # A drain began between the check and the schedule: nothing runs, so the pause is given back.
        await jobs.update(job_id, status="paused")
        raise HTTPException(status_code=503, detail="embry0 is shutting down; try again once it is back") from None

    answer: dict[str, Any] = {"job_id": job_id, "status": "resuming", "choice": req.choice}
    if capped is not None:
        answer.update(capped)
    return await answered(answer)


async def _capped_extra(
    request: Request, executor: Any, job_id: str, pipeline: str, choice: str, extra: float | None
) -> dict[str, Any] | None:
    """What a continue naming ``extra`` adds when the deployment's ceiling holds it below that, and why (#651
    review), so the person is not left to find the job capped; None when nothing is capped.

    Worked out now, as ``max_retries_node`` will grant it: from the budget section as it reads now and the state
    the job saved at its pause, through the node's own ``continue_bound``, on any pause a continue may name an
    amount on. Nothing the pause recorded is repeated: the amount is computed and the reason is fixed words for a
    fixed code. When the state or the settings cannot be read, the answer says nothing of a cap, logged.
    """
    if choice != "continue_retrying" or extra is None:
        return None
    from embry0.api.budget import budget_settings
    from embry0.workflows.issue_to_pr.nodes._interrupts import bound_words, continue_bound

    try:
        state = await executor.paused_state(job_id, pipeline)
        policy = await budget_settings(request)
    except Exception:  # noqa: BLE001 - the resume goes on; only its answer is shorter
        logger.warning("job_resume_cap_unread", job_id=job_id, exc_info=True)
        return None
    if not isinstance(state, dict):
        return None
    bound = continue_bound(state, policy, extra)
    if bound.reason is None or bound.adds >= extra:
        return None
    because = bound_words(state, float(policy.max_budget_per_job_usd), bound.reason)
    return {
        "extra_budget_usd": bound.adds,
        "extra_budget_capped": True,
        "message": f"The continue adds ${bound.adds:.2f}, not the ${extra:.2f} named: {because}.",
    }


async def _pause_summary(jobs: Any, job_id: str) -> dict[str, Any] | None:
    """The summary of the job's pause, from its newest ``interrupt`` event (``max_retries_node``'s); None when it
    cannot be read (a store that fails: the node still refuses what it did not offer)."""
    try:
        event = await jobs.latest_interrupt(job_id)
    except Exception:  # noqa: BLE001 - the node still refuses what it did not offer
        logger.warning("job_resume_options_unread", job_id=job_id, exc_info=True)
        return None
    summary = event.get("summary") if isinstance(event, dict) else None
    return summary if isinstance(summary, dict) else None


def _offered_in(summary: dict[str, Any] | None) -> list[str] | None:
    """The choices the pause offered; None when it names none (a pause from before options were recorded): the
    resume is then let through as before, and the node's own refusal is the only check."""
    options = summary.get("options") if isinstance(summary, dict) else None
    if not isinstance(options, list) or not options:
        return None
    return [str(option) for option in options]


async def _check_extra_budget(request: Request, extra: float) -> None:
    """422 when ``extra`` is more than the settings document's ``budget.continue_extra_max_usd``, read now."""
    from embry0.api.budget import budget_settings

    most = (await budget_settings(request)).continue_extra_max_usd
    if extra > most:
        raise HTTPException(
            status_code=422,
            detail=[
                {
                    "loc": ["body", "extra_budget_usd"],
                    "type": "less_than_equal",
                    "msg": f"Input should be less than or equal to {most:g} (budget.continue_extra_max_usd)",
                }
            ],
        )


@router.put("/jobs/{job_id}/done-when")
async def edit_done_when(
    job_id: str, req: DoneWhenEditRequest, request: Request, jobs: JobsRepository = Depends(get_jobs_repo)
) -> dict[str, Any]:
    """Replace a job's finish line (done when, spec 2026-10-26). The next coding run works to it."""
    from embry0.services.done_when import edited

    job = await jobs.get(job_id)
    if not job:
        raise _job_not_found()
    await hide_job_unless_covered(request, job, _job_not_found(), action="edit a job's done-when list")
    if job["status"] not in ("pending", "running", "awaiting_input", "paused"):
        raise HTTPException(status_code=409, detail=f"Cannot edit the done-when list of a job in {job['status']} state")
    actor = request_actor(request)
    listed = edited(req.model_dump(), by=actor)
    if listed is None:
        raise HTTPException(status_code=422, detail="the list needs at least one condition")
    await jobs.update(job_id, done_when=listed)
    config = request.app.state.config
    await emit_audit(
        getattr(request.app.state, "db", None),
        "job.done_when_edited",
        actor=actor,
        details={"job_id": job_id, "items": len(listed["items"])},
        audit_log_path=config.audit_log_path,
    )
    return listed


@router.post("/jobs/{job_id}/cancel")
async def cancel_job(job_id: str, request: Request, jobs: JobsRepository = Depends(get_jobs_repo)) -> dict[str, Any]:
    return await cancel_job_as(job_id, request, jobs, await request_answerer(request))


async def cancel_job_as(job_id: str, request: Request, jobs: JobsRepository, answerer: Answerer) -> dict[str, Any]:
    """The cancel as ``answerer``: whoever authenticated, or the person the relay named. Stopping a job is the job
    rule's, as answering it is: its starter's, an owner's of its repository, or an admin's (and, for a job whose
    starter embry0 cannot name, any person's of its organization while it sends such cards to a group)."""
    job = await jobs.get(job_id)
    if not job:
        raise _job_not_found()
    await hide_job_unless_covered(request, job, _job_not_found(), action="cancel a job")
    await refuse_unless_theirs(request, answerer, job)
    if job["status"] not in ("pending", "running", "awaiting_input", "paused"):
        raise HTTPException(status_code=409, detail=f"Cannot cancel job in {job['status']} state")

    executor = request.app.state.issue_executor
    await executor.cancel_job(job_id, actor=answerer.actor)

    return {"job_id": job_id, "status": "cancelled"}
