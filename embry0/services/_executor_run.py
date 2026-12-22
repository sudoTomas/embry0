"""Workflow-run internals of IssueExecutor (RAV-1235 split).

Mixin methods annotate ``self: IssueExecutor`` — they run only as part of
that class and use its repositories/config. Behavior unchanged from the
pre-split module.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING, Any, NoReturn

import structlog

if TYPE_CHECKING:
    from embry0.services.issue_executor import IssueExecutor

from embry0.orchestration.checkpoint import checkpointer_context
from embry0.orchestration.restart import NOT_RESUMABLE_PIPELINES, ShutdownInterrupt
from embry0.safety.error_codes import ErrorCode, classify_failure, classify_qa_outcome
from embry0.safety.redaction import register_known_secrets
from embry0.services._cost import resolve_job_total_cost
from embry0.services.account_waits import WaitPolicy
from embry0.services.healing.lifecycle import Origin
from embry0.services.healing.recorder import record_case_event
from embry0.settings.sections.account_wait import ACCOUNT_WAIT
from embry0.storage.database import StoredValueTooDeep
from embry0.storage.repositories.jobs import FAILABLE_JOB_STATUSES, RELEASED_JOB_STATUSES, StatusTransitionConflict
from embry0.storage.repositories.repo_setup_proposals import RepoSetupProposalsRepository
from embry0.trackers import forge_number_of, github_number_of, linear_identifier_of

logger = structlog.get_logger(__name__)


def _graph_reducers(graph: Any) -> dict[str, Callable[[Any, Any], Any]]:
    """Extract binary reducer callables from a compiled LangGraph's channels (#892)."""
    channels = getattr(graph, "channels", None)
    if not isinstance(channels, dict):
        return {}
    reducers: dict[str, Callable[[Any, Any], Any]] = {}
    for key, channel in channels.items():
        op = getattr(channel, "operator", None)
        if callable(op):
            reducers[key] = op
    return reducers


def _merge_node_output(
    target: dict[str, Any],
    node_output: dict[str, Any],
    reducers: dict[str, Callable[[Any, Any], Any]],
) -> None:
    """Fold ``node_output`` into ``target`` using the graph's channel reducers (#892).

    Prevents shallow dict merges from clobbering ``operator.add`` lists
    (``agent_outputs``, ``errors``), ``max_value`` counters, or ``merge_qa_block``
    dicts within a run, while keeping resume state scoped to post-resume updates
    so pre-pause outcomes never leak across a pause (#482).
    """
    for key, value in node_output.items():
        if key in target and key in reducers:
            try:
                target[key] = reducers[key](target[key], value)
                continue
            except Exception:
                logger.debug("stream_reducer_merge_failed", key=key, exc_info=True)
                if value is None:
                    continue
        target[key] = value


async def _process_stream(
    self: IssueExecutor,
    graph: Any,
    input_value: Any,
    graph_config: dict[str, Any],
    issue_id: str | None,
    job_id: str,
    state_sink: dict[str, Any] | None = None,
    *,
    stop_on_drain: bool = False,
) -> tuple[dict[str, Any] | None, bool, Any]:
    """Stream graph execution events, detect interrupts.

    Returns (final_state, interrupted, interrupt_value).

    ``state_sink`` receives the same merged state as it accumulates. The
    return value is lost when the graph raises mid-run — which is exactly
    what ``overrun_mode=hard`` does — and the caller still needs the last
    known state to destroy the sandbox and record the cost (#246).

    With ``stop_on_drain``, a drain (#307) stops the run at a node boundary:
    once a node's update has streamed, LangGraph has its writes, so the
    stream is closed there (cancelling whatever node started next) and
    ``ShutdownInterrupt`` raised. The next process resumes from that point.
    """
    final_state: dict[str, Any] | None = None
    last_persisted_stage: str | None = None
    reducers = _graph_reducers(graph)

    def _draining() -> bool:
        return stop_on_drain and bool(getattr(self, "draining", False))

    if _draining():
        raise ShutdownInterrupt(job_id)
    stream = graph.astream(
        input_value,
        config=graph_config,
        stream_mode=["updates", "custom"],
    )
    try:
        async for event in stream:
            mode = event[0] if isinstance(event, tuple) else "updates"
            data = event[1] if isinstance(event, tuple) else event

            if mode == "custom":
                await self._broadcast_event(job_id, data)
            elif mode == "updates":
                if isinstance(data, dict):
                    for _node_name, node_output in data.items():
                        if isinstance(node_output, dict):
                            if final_state is None:
                                final_state = dict(node_output)
                            else:
                                _merge_node_output(final_state, node_output, reducers)
                            if state_sink is not None:
                                _merge_node_output(state_sink, node_output, reducers)
                            # Persist the workflow stage on the jobs row at each
                            # node transition so pollers (the Console board)
                            # see it without a WS or log fetch. This is the
                            # single write point: every workflow — issue-to-pr
                            # and QA, fresh run and resume — streams through
                            # here. Best-effort: a stage write must never fail
                            # the workflow (same stance as checkpoint purge).
                            # #410: the questions the node's agent answered itself become the job's
                            # inputs here, once per node run, as its update streams.
                            auto_answered = node_output.get("auto_answered_agent_questions")
                            if auto_answered:
                                await self._record_auto_answers(issue_id, job_id, list(auto_answered))
                            stage = node_output.get("current_stage")
                            if stage and stage != last_persisted_stage:
                                last_persisted_stage = stage
                                try:
                                    await self._jobs.update(job_id, current_stage=stage)
                                except Exception:
                                    logger.warning(
                                        "current_stage_persist_failed",
                                        job_id=job_id,
                                        stage=stage,
                                        exc_info=True,
                                    )
                # A node finished (custom events stream from inside one).
                if _draining():
                    raise ShutdownInterrupt(job_id)
    finally:
        # An async generator left mid-iteration is only closed when it is
        # garbage-collected; close it now so the graph's running nodes stop
        # and its pending checkpoint writes are flushed before we go on.
        aclose = getattr(stream, "aclose", None)
        if aclose is not None:
            await aclose()

    # Check if graph was interrupted
    state_snapshot = await graph.aget_state(graph_config)
    if state_snapshot and state_snapshot.next:
        interrupt_value = None
        if hasattr(state_snapshot, "tasks") and state_snapshot.tasks:
            for task in state_snapshot.tasks:
                if hasattr(task, "interrupts") and task.interrupts:
                    interrupt_value = task.interrupts[0].value
                    break
        return final_state, True, interrupt_value

    return final_state, False, None


def _overrun_of(exc: BaseException, state: dict[str, Any] | None) -> float:
    """How far past its per-job cap a failing run got, in USD (#246).

    `hard` mode raises from inside the agent node, so the ``updates`` dict
    that carried ``budget_overrun_usd`` never reaches state — the exception
    is the only place the figures survive. Any other crash falls back to
    whatever a previous (soft) crossing recorded on state.
    """
    from embry0.orchestration.budget import BudgetOverrunError

    if isinstance(exc, BudgetOverrunError):
        return max(0.0, exc.current_cost - exc.max_budget)
    return float((state or {}).get("budget_overrun_usd") or 0.0)


async def _refuse_if_over_budget(
    self: IssueExecutor,
    job_id: str,
    *,
    issue_id: str | None = None,
    actor: str | None = None,
) -> bool:
    """Fleet-wide dispatch gate (#246). True when the job was refused.

    Every background runner starts here, so the daily/monthly caps and the
    per-author rate limit are enforced once per dispatched job regardless of
    which entry point created it. It runs while the job is still ``pending``
    (#348), so a refusal goes straight to ``failed``, a write that says the
    job never started (``before_start=True``, #588), and the row never gets
    a ``started_at``. A refusal is a terminal failure rather than
    a silently-dropped job: the row carries ``ERR_BUDGET_REFUSED`` (its own
    code since #331 — the job never ran, unlike an in-run ``ERR_BUDGET_OVERRUN``
    hard stop, and only a refusal is exempt from rate-limit counts), an audit
    event names the limit, and the caller's ``finally`` still posts the
    outcome to the originating tracker.

    ``actor`` is ``jobs.dispatched_by`` — the human the trigger named. None
    means nobody identifiable asked, and the rate limit is skipped for those
    jobs rather than pooling every orchestrator-initiated run in one bucket.
    """
    from datetime import UTC, datetime

    gate = self._get_budget_gate()
    if gate is None:
        return False
    # The job's own pending row is not one of the actor's other jobs (#116).
    decision = await gate.check(actor=actor, excluding=job_id)
    if decision.allowed:
        return False

    logger.warning(
        "dispatch_refused_over_budget",
        job_id=job_id,
        issue_id=issue_id,
        limit=decision.limit,
        details=decision.details,
    )
    try:
        await self._jobs.update(
            job_id,
            status="failed",
            # Figure-free on purpose: this column is echoed onto the
            # originating issue, which may be public. The spend, the cap and
            # the actor stay in the audit row and the log line above.
            error_message=decision.public_message,
            error_code=ErrorCode.BUDGET_REFUSED.value,
            finished_at=datetime.now(UTC),
            before_start=True,
        )
        # Neither of these raises: the ledger and the announcement are best-effort.
        await self._finish_credential_uses(job_id, error_code=ErrorCode.BUDGET_REFUSED.value)
        await self._announce_finished(job_id)
    except (StatusTransitionConflict, ValueError):
        # ValueError: the job left `pending` meanwhile (cancelled) — the
        # repository refuses the transition; the job is not ours to fail.
        logger.warning("budget_refusal_status_conflict", job_id=job_id, exc_info=True)
    # #594: from here nothing may raise into the runner's error handler, which would write its own failure over the
    # refusal's code and message and announce the end again. The audit write is best-effort, and so is the issue's.
    await self._emit_audit(
        self._db,
        "job.budget_refused",
        actor="system",
        details={**decision.details, "job_id": job_id, "limit": decision.limit, "message": decision.message},
        audit_log_path=self._audit_log_path,
        issue_id=issue_id,
    )
    if issue_id:
        # Never strand the issue in `triaging` — only `open` dispatches, so a
        # stuck row would swallow every future label trigger. Asked twice: a
        # lost connection's second try gets a fresh one (#594).
        for attempt in (1, 2):
            try:
                await self._issue_back_to_open(issue_id)
                break
            except Exception:
                logger.warning("budget_refusal_issue_revert_failed", issue_id=issue_id, attempt=attempt, exc_info=True)
    return True


async def _ended_meanwhile(self: IssueExecutor, job_id: str) -> str | None:
    """The job's status when it already ended, None otherwise (#594, #595).

    A run's error handler asks before it writes its failure: a job a person
    cancelled while its run went on, or one the budget gate already failed, is
    not the run's to fail again. ``cancelled -> failed`` is refused, and
    ``failed -> failed`` would write over the first failure's code and message.
    None when the status cannot be read: the failure write decides then.
    """
    try:
        status = await self._jobs.status(job_id)
    except Exception:
        logger.warning("job_status_read_failed", job_id=job_id, exc_info=True)
        return None
    return status if status in RELEASED_JOB_STATUSES else None


async def _fail_the_run(self: IssueExecutor, job_id: str, **fields: Any) -> bool:
    """Fail the job whose run raised (``status="failed"`` and ``fields``), stamp its credential uses and announce
    its end, unless the job already ended; True once failed.

    The write replaces only a status a run may fail from (``FAILABLE_JOB_STATUSES``, and ``pending`` before start),
    checked by its own compare-and-swap (#600): a job cancelled or failed by another writer between the check and
    the write is left as it ended, and its end is not announced again (#594, #595).
    """
    expected = FAILABLE_JOB_STATUSES | ({"pending"} if fields.get("before_start") else set())
    ended = await _ended_meanwhile(self, job_id)
    if ended is None:
        try:
            await self._jobs.update(job_id, status="failed", expected_status=expected, **fields)
            await self._finish_credential_uses(job_id, error_code=fields.get("error_code"))
            await self._announce_finished(job_id)
            return True
        except (ValueError, StatusTransitionConflict):
            ended = await _ended_meanwhile(self, job_id)
            if ended is None:
                raise
    logger.info("run_failed_after_its_job_ended", job_id=job_id, status=ended)
    return False


async def _runner_settings(self: IssueExecutor, repo: str) -> dict[str, dict[str, Any]]:
    """The settings a qa, onboard or pr-review job keeps from its start: ``account_wait`` and ``npm``, for its
    repository.

    These pipelines start again from their beginning when they go on, so each
    start reads them again. getattr: unit tests build the executor via
    ``__new__`` and set only what their path touches.
    """
    from embry0.services.job_settings import RUNNER_SECTIONS, read_for_job

    return await read_for_job(getattr(self, "_settings", None), repo, RUNNER_SECTIONS)


async def _run_onboard_workflow(
    self: IssueExecutor,
    job_id: str,
    *,
    repo: str,
    branch: str,
    skip_smoke: bool,
    agent_models: dict[str, str] | None = None,
    proposal_id: str | None = None,
    by_allowlisted_key: bool = False,
) -> None:
    """Background runner for onboard jobs — mirrors ``_run_qa_workflow``'s
    lifecycle (trace binding, status transitions) minus QA verdict logic:
    the onboard graph's own nodes decide success (config written to the
    store) vs failure (rounds exhausted / infra error).

    With ``proposal_id`` (propose mode, ADR 0019) success is a draft for a
    person instead: it is stored on that setup proposal (``pending``) before
    the job is marked completed, and a job that cannot store it fails. Every
    other end marks the proposal ``failed`` with the job's reason."""
    from datetime import UTC, datetime

    import structlog.contextvars as cv

    trace_id_bound = False
    try:
        job_row = await self._jobs.get(job_id)
        trace_id = (job_row or {}).get("trace_id")
        if trace_id:
            cv.bind_contextvars(trace_id=trace_id)
            trace_id_bound = True
    except Exception:
        logger.warning("trace_id_bind_failed", job_id=job_id, exc_info=True)

    final_state: dict[str, Any] | None = None
    marked_running = False
    try:
        # #348: ask the gate before the job is marked running — a refused
        # job never ran and must not carry a started_at.
        if await self._refuse_if_over_budget(job_id):
            if proposal_id is not None:
                await _fail_setup_proposal(self, proposal_id, job_id, None)
            return

        await self._jobs.update(job_id, status="running", started_at=datetime.now(UTC))
        marked_running = True

        initial_state: dict[str, Any] = {
            "job_id": job_id,
            "repo": repo,
            "branch_name": branch,
            "task": f"Onboard {repo}@{branch}",
            "current_stage": "init",
            "agent_outputs": [],
            "errors": [],
            "retry_count": 0,
            "total_cost_usd": 0.0,
            "budget_overrun_usd": 0.0,
            # qa_active gates scope='qa' env vars into sandboxes — the
            # smoke phase boots apps exactly like a QA sub-task would.
            "qa_active": True,
            "skip_smoke": skip_smoke,
            "onboard_propose": proposal_id is not None,
            # Who started it rides in the pipeline's own state: write_config reads it (embry0.services.shared_build_cache).
            "onboard": {"by_allowlisted_key": by_allowlisted_key},
        }
        from embry0.services.job_settings import STATE_KEY

        initial_state[STATE_KEY] = await _runner_settings(self, repo)
        if agent_models:
            initial_state["agent_models_override"] = dict(agent_models)

        env_vars = await self._load_merged_env_vars(repo, job_id)
        if env_vars:
            initial_state["user_env_vars"] = env_vars

        final_state, interrupted, _ = await self._execute_workflow_stream(
            initial_state,
            issue_id="",
            job_id=job_id,
            pipeline="onboard",
        )

        if interrupted:
            logger.warning("onboard_workflow_unexpected_interrupt", job_id=job_id)
            if proposal_id is not None:
                await _fail_setup_proposal(self, proposal_id, job_id, "onboard workflow interrupted unexpectedly")
            await self._jobs.update(
                job_id,
                status="failed",
                error_message="onboard workflow interrupted unexpectedly",
                error_code=ErrorCode.UNEXPECTED_INTERRUPT.value,
                finished_at=datetime.now(UTC),
            )
            await self._finish_credential_uses(job_id, error_code=ErrorCode.UNEXPECTED_INTERRUPT.value)
            await self._announce_finished(job_id)
            return

        ob = (final_state or {}).get("onboard") or {}
        failure: str | None = None
        if ob.get("final_status") != "completed":
            failure = ob.get("failure_summary") or ob.get("last_error") or "onboard did not complete"
            if proposal_id is not None:
                await _fail_setup_proposal(self, proposal_id, job_id, failure, notes_md=ob.get("notes_md") or "")
        elif proposal_id is not None:
            try:
                stored = await _setup_proposals(self).finish(
                    proposal_id,
                    status="pending",
                    proposed_yaml=ob["qa_yaml_text"],
                    notes_md=ob.get("notes_md") or "",
                    smoke=ob.get("smoke"),
                )
                if not stored:
                    raise LookupError(f"proposal {proposal_id} is no longer waiting for this run")
            except Exception as exc:  # noqa: BLE001
                failure = f"could not store the proposal: {exc}"
        if failure is None:
            await self._jobs.update(
                job_id,
                status="completed",
                finished_at=datetime.now(UTC),
            )
            await self._finish_credential_uses(job_id, error_code=None)
            await self._announce_finished(job_id)
        else:
            try:
                await self._jobs.update(
                    job_id,
                    status="failed",
                    error_message=failure[:4000],
                    error_code=ErrorCode.ONBOARD_FAILED.value,
                    finished_at=datetime.now(UTC),
                    expected_status=FAILABLE_JOB_STATUSES,
                )
                await self._finish_credential_uses(job_id, error_code=ErrorCode.ONBOARD_FAILED.value)
                await self._announce_finished(job_id)
            except StatusTransitionConflict:
                logger.info("onboard_failure_skipped_already_ended", job_id=job_id)
    except Exception as exc:  # noqa: BLE001
        logger.error("onboard_workflow_crashed", job_id=job_id, error=str(exc), exc_info=True)
        crash_code = classify_failure(exc=exc, stage="onboard").value
        if proposal_id is not None:
            await _fail_setup_proposal(self, proposal_id, job_id, f"onboard workflow crashed: {exc}")
        try:
            await _fail_the_run(
                self,
                job_id,
                error_message=f"onboard workflow crashed: {exc}"[:4000],
                error_code=crash_code,
                finished_at=datetime.now(UTC),
                before_start=not marked_running,
            )
        except StatusTransitionConflict:
            pass
    finally:
        if trace_id_bound:
            cv.unbind_contextvars("trace_id")


def _setup_proposals(self: IssueExecutor) -> RepoSetupProposalsRepository:
    if self._db is None:
        raise RuntimeError("no database to store the setup proposal in")
    return RepoSetupProposalsRepository(self._db)


async def _fail_setup_proposal(
    self: IssueExecutor, proposal_id: str, job_id: str, failure: str | None, *, notes_md: str = ""
) -> None:
    """Mark a propose-mode run's setup proposal failed (ADR 0019). ``failure``
    None takes the reason the job already carries (a refused start). Best
    effort: the job's failure stays the record, and its status still tells a
    proposal left ``running`` apart from a live run."""
    try:
        if failure is None:
            failure = str(((await self._jobs.get(job_id)) or {}).get("error_message") or "")
        await _setup_proposals(self).finish(proposal_id, status="failed", failure=failure, notes_md=notes_md)
    except Exception:  # noqa: BLE001
        logger.warning("setup_proposal_not_marked_failed", job_id=job_id, proposal_id=proposal_id, exc_info=True)


async def _heavy_tier_model(self: IssueExecutor) -> str:
    """The deployment's heavy tier (MODEL_HEAVY): the provider_config row, then the env, then the default."""
    from embry0.orchestration.nodes.agent import load_triage_model_settings

    _default, tiers = await load_triage_model_settings(
        {"configurable": {"db": getattr(self, "_db", None), "embry0_config": getattr(self, "_config", None)}}
    )
    return tiers["model_heavy"]


async def _pr_review_model(self: IssueExecutor, review: dict[str, Any], job_id: str) -> str:
    """The repo's ``pr_review.model`` if it can still run, else the heavy tier.

    The override was checked when it was saved; a model that has since lost
    its price entry or been disabled would otherwise fail the review at the
    agent (unpriced) or move it to the medium tier (the resolver's disabled
    fallback). Either way the review runs on the heavy tier, and the log
    says why.
    """
    from embry0.agents.providers import unpriced_models

    heavy = await _heavy_tier_model(self)
    wanted = str(review.get("model") or "").strip()
    if not wanted:
        return heavy
    reason = ""
    if unpriced_models([wanted]):
        reason = "unpriced"
    elif wanted in set((await _model_policy_for_precheck(self) or {}).get("disabled_models") or []):
        reason = "disabled"
    if reason:
        logger.warning("pr_review_model_unusable", job_id=job_id, model=wanted, reason=reason, fallback=heavy)
        return heavy
    return wanted


async def _run_pr_review_workflow(self: IssueExecutor, job_id: str) -> None:
    """Background runner for pr-review jobs (#30).

    Mirrors ``_run_onboard_workflow``: the graph's own nodes decide success
    (the review was posted) or failure (``pr_review.error_code``). Everything
    the run needs is the job row's ``pipeline_config``, so a relaunch after a
    restart needs no arguments. The sandbox is destroyed here too, from the
    last state the graph streamed, in case the graph raised before cleanup.

    ``pipeline_config`` carries the pull request's own text, so none of it
    reaches the agent's settings: the model is the repo's override or the
    heavy tier, and ``state.pipeline_config`` (where the agent node reads
    ``agent_tools``) is never set.
    """
    from datetime import UTC, datetime

    import structlog.contextvars as cv

    from embry0.workflows.pr_review.agent_seed import AGENT_TYPE

    trace_id_bound = False
    job_row: dict[str, Any] | None = None
    unread: Exception | None = None
    try:
        job_row = await self._jobs.get(job_id)
    except Exception as exc:
        # The review's frozen config is its row's (#551): a review that cannot read it does not start, and fails
        # with the read's error, below, classified as what the read raised (#588).
        unread = exc
    try:
        trace_id = (job_row or {}).get("trace_id")
        if trace_id:
            cv.bind_contextvars(trace_id=trace_id)
            trace_id_bound = True
    except Exception:
        logger.warning("trace_id_bind_failed", job_id=job_id, exc_info=True)

    review = dict((job_row or {}).get("pipeline_config") or {})
    sink: dict[str, Any] = {}
    marked_running = False
    try:
        if unread is not None:
            raise JobRowUnreadable(unread) from unread
        if await self._refuse_if_over_budget(job_id, actor=(job_row or {}).get("dispatched_by")):
            return
        await self._jobs.update(job_id, status="running", started_at=datetime.now(UTC))
        marked_running = True

        repo = str(review.get("repo") or (job_row or {}).get("repo") or "")
        initial_state: dict[str, Any] = {
            "job_id": job_id,
            "repo": repo,
            "task": str((job_row or {}).get("task") or f"Review {repo}"),
            "current_stage": "init",
            "agent_outputs": [],
            "errors": [],
            "retry_count": 0,
            "total_cost_usd": 0.0,
            "budget_overrun_usd": 0.0,
            "pr_review": review,
            # The model is explicit, so a deployment-wide default_model does
            # not move reviews off the heavy tier, and the LLM precheck sees
            # the provider the review will use.
            "agent_models_override": {AGENT_TYPE: await _pr_review_model(self, review, job_id)},
        }
        from embry0.services.job_settings import STATE_KEY

        initial_state[STATE_KEY] = await _runner_settings(self, repo)
        if not review.get("from_fork") and review.get("depth") != "read_only":
            env_vars = await self._load_merged_env_vars(repo, job_id)
            if env_vars:
                initial_state["user_env_vars"] = env_vars

        final_state, interrupted, _ = await self._execute_workflow_stream(
            initial_state, issue_id="", job_id=job_id, pipeline="pr-review", state_sink=sink
        )
        if interrupted:
            logger.warning("pr_review_workflow_unexpected_interrupt", job_id=job_id)
            await self._jobs.update(
                job_id,
                status="failed",
                error_message="pr-review workflow interrupted unexpectedly",
                error_code=ErrorCode.UNEXPECTED_INTERRUPT.value,
                finished_at=datetime.now(UTC),
            )
            await self._finish_credential_uses(job_id, error_code=ErrorCode.UNEXPECTED_INTERRUPT.value)
            await self._announce_finished(job_id)
            return

        rv = (final_state or {}).get("pr_review") or {}
        if rv.get("final_status") == "completed":
            summary = str((rv.get("verdict") or {}).get("summary") or "")
            await self._jobs.update(
                job_id, status="completed", finished_at=datetime.now(UTC), result_summary=summary[:4000] or None
            )
            await self._finish_credential_uses(job_id, error_code=None)
            await self._announce_finished(job_id)
        else:
            code = str(rv.get("error_code") or ErrorCode.PR_REVIEW_NO_VERDICT.value)
            try:
                await self._jobs.update(
                    job_id,
                    status="failed",
                    error_message=str(rv.get("failure_summary") or "the pull request review did not complete")[:4000],
                    error_code=code,
                    finished_at=datetime.now(UTC),
                    expected_status=FAILABLE_JOB_STATUSES,
                )
                await self._finish_credential_uses(job_id, error_code=code)
                await self._announce_finished(job_id)
            except StatusTransitionConflict:
                logger.info("pr_review_failure_skipped_already_ended", job_id=job_id)
    except Exception as exc:  # noqa: BLE001
        logger.error("pr_review_workflow_crashed", job_id=job_id, error=str(exc), exc_info=True)
        crash_code = classify_failure(exc=exc, stage="pr-review").value
        try:
            await _fail_the_run(
                self,
                job_id,
                error_message=f"pr-review workflow crashed: {exc}"[:4000],
                error_code=crash_code,
                finished_at=datetime.now(UTC),
                before_start=not marked_running,
            )
        except StatusTransitionConflict:
            pass
    finally:
        await self._cleanup_sandbox(sink or None, job_id)
        if trace_id_bound:
            cv.unbind_contextvars("trace_id")


async def _cleanup_sandbox(self: IssueExecutor, final_state: dict[str, Any] | None, job_id: str) -> None:
    """Destroy the sandbox container if present, then the job's volumes.

    Every terminal path of every workflow ends here, which is what makes it
    the one place a finished job's volumes are released (#274).
    """
    container_id = final_state.get("sandbox_container_id") if final_state else None
    if container_id and self._sandbox:
        try:
            await self._sandbox.destroy(container_id)
            logger.info("sandbox_destroyed", job_id=job_id)
        except Exception:
            logger.warning("sandbox_destroy_failed", job_id=job_id, exc_info=True)
    await self._cleanup_job_volumes(job_id)


async def _cleanup_job_volumes(self: IssueExecutor, job_id: str) -> None:
    """Remove the DinD volumes owned by a job that has gone terminal (#274).

    Keyed on ``job_id`` alone, never on workflow state: a graph that raised or
    was cancelled has no final state, and that is exactly when volumes leaked.
    Best-effort — the VolumeReaper sweep retries anything left behind.
    """
    # getattr: unit tests build the executor via __new__ and set only what
    # their path touches.
    volume_mgr = getattr(self, "_qa_shared_volume_manager", None)
    if volume_mgr is None:
        return
    try:
        await volume_mgr.destroy_for_job(job_id)
    except Exception:
        logger.warning("job_volume_cleanup_failed", job_id=job_id, exc_info=True)


async def _load_merged_env_vars(self: IssueExecutor, repo_name: str, job_id: str) -> list[dict[str, Any]] | None:
    """Return decrypted, merged (global + repo) env vars for sandbox
    injection, or None when there's nothing to inject / no env repo.

    Repo vars override globals of the same key. Rows that fail to
    decrypt (e.g. encrypted under a rotated ENVIRONMENT_SECRET_KEY)
    are dropped and logged. The shape is the list-of-dicts
    (key/value/scope) that init_node's _filter_user_env_for_sandbox
    expects.

    Called by BOTH the issue→PR path (_run_workflow) and the
    standalone QA path (_run_qa_workflow) — keep it that way so the
    two paths can't drift (the QA path silently lacked env injection
    until 2026-05-17, which is why this is a shared helper).
    """
    if not repo_name or self._env_repo is None:
        return None
    try:
        from embry0.storage.encryption import decrypt_vars

        provider = getattr(self, "_secrets_provider", None)
        if provider is None:
            # Fallback for test-style construction without a secrets_provider
            # (production wiring always passes the resolved provider). Build
            # one from the configured key; with no key there is nothing we
            # could decrypt, so skip env injection rather than fall back to
            # a well-known default.
            key = self._config.environment_secret_key if self._config else ""
            if not key:
                logger.warning("env_injection_skipped_no_secrets_provider", job_id=job_id)
                return None
            from embry0.storage.encryption import FernetSecretsProvider

            # getattr: test-style configs are SimpleNamespace stubs without the property
            old_keys = getattr(self._config, "environment_secret_keys_old_list", []) if self._config else []
            provider = FernetSecretsProvider(secret_key=key, old_secret_keys=old_keys)
        global_rows = await self._env_repo.get_global()
        repo_rows = await self._env_repo.get_repo(repo_name)
        merged: dict[str, dict[str, Any]] = {}
        for row in global_rows:
            merged[row["key"]] = row
        for row in repo_rows:
            merged[row["key"]] = row
        decrypted = await decrypt_vars(list(merged.values()), provider)
        failed_keys = [v["key"] for v in decrypted if v["value"] == "[DECRYPTION_FAILED]"]
        if failed_keys:
            logger.warning(
                "env_vars_decrypt_failed_skipped",
                repo=repo_name,
                job_id=job_id,
                keys=failed_keys,
                msg="Encrypted values couldn't be decrypted with the current secret key. Those vars will NOT be injected into the sandbox.",
            )
        # var_type rides along so a reader can tell the secret rows apart
        # (the session route scrubs transcripts with them); the sandbox
        # injection reads key, value and scope only.
        env_vars = [
            {
                "key": v["key"],
                "value": v["value"],
                "scope": v.get("scope", "app"),
                "var_type": v.get("var_type", "config"),
            }
            for v in decrypted
            if v["value"] != "[DECRYPTION_FAILED]"
        ]
        return env_vars or None
    except StoredValueTooDeep:
        raise  # the job would run without its variables (#527)
    except Exception:
        logger.warning("env_merge_failed", repo=repo_name, exc_info=True)
        return None


async def _agent_definitions_for_precheck(self: IssueExecutor) -> list[dict[str, Any]]:
    """DB rows when the pool is up, otherwise the builtin seeds: only those a job runs (``runs_in_jobs``), so a
    brief writer's voice (#166), whose model is never a job's, never adds a provider a job must have.

    A read that fails raises (#551): the seeds are not the definitions the job runs, and the providers whose
    credentials the sandbox gets are decided from these.
    """
    db = getattr(self, "_db", None)
    if db is not None:
        from embry0.storage.repositories.agent_definitions import AgentDefinitionsRepository

        rows = await AgentDefinitionsRepository(db).list_all()
        if rows:
            return [dict(row) for row in rows if row.get("runs_in_jobs", True)]
    from embry0.storage.repositories.agent_definitions import BUILTIN_SEED

    return [dict(row) for row in BUILTIN_SEED.values() if row.get("runs_in_jobs", True)]


async def _model_policy_for_precheck(self: IssueExecutor) -> dict[str, Any] | None:
    """Models the policy can put an agent on: the default model and the tiers.

    ``load_model_policy`` returns None while the row sets no default and
    disables nothing, which would hide a Grok tier fallback from the sandbox.
    Disabled ids are carried and ignored by ``providers_for_job``. A read that
    fails raises (#551): with no policy the precheck would leave out a
    provider the run then puts an agent on (a default model on Grok), and the
    sandbox would get no key for it.
    """
    db = getattr(self, "_db", None)
    if db is None:
        return None
    from embry0.storage.repositories.provider_config import ProviderConfigRepository

    cfg = await ProviderConfigRepository(db).get()
    if not cfg:
        return None
    from embry0.agents.model_policy import build_model_policy

    return build_model_policy(cfg)


async def _job_account_failures(self: IssueExecutor, job_id: str) -> dict[str, Any]:
    """The job's own runs that ended on a spent or rate-limited account, by provider (provider fallback)."""
    traces = getattr(self, "_traces", None)
    if traces is None or not job_id:
        return {}
    try:
        rows, _total = await traces.list_all(job_id=job_id, limit=50)
    except Exception:
        logger.warning("provider_fallback_traces_unread", job_id=job_id, exc_info=True)
        return {}
    from datetime import UTC, datetime

    from embry0.services.credentials.fallback import job_account_failures

    return job_account_failures(rows, getattr(self, "_config", None), datetime.now(UTC))


async def _plan_model_fallbacks(
    self: IssueExecutor,
    resolver: Any,
    repo: str,
    providers: tuple[str, ...],
    job_id: str,
    model_policy: dict[str, Any] | None,
) -> dict[str, Any]:
    """Provider fallback's plan for this run: ``{paused provider: ModelFallback}``; empty when the order is."""
    from embry0.agents.fallback import fallback_order
    from embry0.services.credentials.fallback import plan_model_fallbacks

    if not fallback_order(model_policy):
        return {}
    return await plan_model_fallbacks(
        resolver,
        repo,
        providers,
        job_id=job_id,
        model_policy=model_policy,
        job_failures=await _job_account_failures(self, job_id),
    )


async def _resolve_local_first(
    resolver: Any, repo: str, local_first_model: Any, resolved: dict[str, Any], job_id: str
) -> str | None:
    """The local-first model's provider, added to ``resolved``, when the job may use it.

    Local models (docs/providers.md): a job that prefers a model on the
    operator's own server (the watcher's analyses) needs that provider's
    route in its sandbox as well as its own models' keys, so a run that
    finds every local slot taken can still run on its own model. Not when
    the model no longer routes, the provider is paused, or it does not
    resolve: the job then runs as if it had no preference.
    """
    from embry0.agents.providers import model_provider, provider_for_model
    from embry0.services.credentials.resolver import CredentialMissingError, CredentialUnavailableError

    if not isinstance(local_first_model, str) or not local_first_model or provider_for_model(local_first_model) is None:
        return None
    provider = model_provider(local_first_model)
    if provider in resolved:
        return provider
    try:
        pause_of = getattr(resolver, "llm_pause", None)
        if pause_of is not None and await pause_of(repo, provider) is not None:
            logger.info("local_first_paused", job_id=job_id, provider=provider)
            return None
        resolved.update(await resolver.resolve_llm_for_job(repo, (provider,), job_id=job_id))
    except (CredentialMissingError, CredentialUnavailableError) as exc:
        logger.info("local_first_unavailable", job_id=job_id, provider=provider, error=str(exc)[:200])
        return None
    return provider if provider in resolved else None


async def _wait_before_start(
    self: IssueExecutor,
    resolver: Any,
    repo: str,
    job_id: str,
    *,
    definitions: list[dict[str, Any]],
    override: Any,
    model_policy: dict[str, Any] | None,
    providers: tuple[str, ...],
    plan: dict[str, Any],
    local_first_model: Any,
    policy: WaitPolicy,
) -> Any:
    """The wait that keeps this job from starting, or None (spent account waits, spec 2026-10-25).

    Asked of the job's main provider (the default model's, else the one most
    agent definitions name) and of every provider a person chose for the job
    (its agent models, a Run with key). A main provider the fallback plan
    moves is not waited for; a chosen one never moves. A job that prefers its
    local model while a slot is free does not wait for its main provider
    while that model resolves.
    """
    from datetime import UTC, datetime

    from embry0.agents.providers import model_provider, provider_for_model
    from embry0.agents.resolver import _chosen_for_job
    from embry0.services.account_waits import main_provider, provider_pause, wait_for

    if getattr(resolver, "pinned_pause", None) is None:
        return None
    checks: list[tuple[str, bool, str | None]] = []
    local_ok = False
    if isinstance(local_first_model, str) and local_first_model and provider_for_model(local_first_model) is not None:
        try:
            local_ok = await resolver.llm_pause(repo, model_provider(local_first_model)) is None
        except Exception:  # noqa: BLE001 - the job then waits like any other
            local_ok = False
    # Run with's "*" names every agent's model, so the main provider is not the job's.
    every_agent_chosen = isinstance(override, dict) and bool(override.get("*"))
    if not local_ok and not every_agent_chosen:
        default_model = (model_policy or {}).get("default_model")
        main = main_provider(definitions, model_policy)
        checks.append((main, False, default_model if isinstance(default_model, str) and default_model else None))
    for agent, model in (override or {}).items() if isinstance(override, dict) else ():
        if isinstance(model, str) and model.strip():
            # The pr-reviewer's per-job model is the executor's, not a person's: it moves.
            checks.append((model_provider(model.strip()), _chosen_for_job(str(agent), override), model.strip()))
    for provider in providers if job_id else ():
        pinned, _ = await resolver.pinned_pause(job_id, provider)
        if pinned:
            checks.append((provider, True, None))
    failures = await _job_account_failures(self, job_id)
    now = datetime.now(UTC)
    seen: set[tuple[str, bool]] = set()
    for provider, chosen, model in checks:
        if (provider, chosen) in seen or (not chosen and provider in plan):
            continue
        seen.add((provider, chosen))
        pause, watch, pinned = await provider_pause(resolver, repo, provider, job_id=job_id, job_failures=failures)
        wait = wait_for(
            pause,
            getattr(self, "_config", None),
            now,
            policy=policy,
            model=model,
            chosen=chosen or pinned,
            watch=watch,
        )
        if wait is not None:
            logger.info(
                "account_wait_before_start",
                job_id=job_id,
                provider=provider,
                reason=wait.reason,
                until=wait.until.isoformat(),
                chosen=wait.chosen,
            )
            return wait
    return None


async def _account_wait_before_start(self: IssueExecutor, repo: str, pipeline_config: dict[str, Any] | None) -> Any:
    """The wait a job with this repo and pipeline config would be parked in at its start, or None.

    The account pre-check's question asked before a job exists (the
    watcher's analyses): the main provider and the chosen models, with the
    fallback plan, the local-first model and no job of its own. Asked with
    the default ``account_wait`` values and nothing waited, whatever the
    repository's are: a job that would wait and one that would fail at once
    are both a job the watcher does not start.
    """
    resolver = getattr(self, "_credential_resolver", None)
    if resolver is None:
        return None
    from embry0.services.credentials.providers import providers_for_job

    override = (pipeline_config or {}).get("agent_models_override")
    model_policy = await _model_policy_for_precheck(self)
    definitions = await _agent_definitions_for_precheck(self)
    providers = providers_for_job(definitions, override if isinstance(override, dict) else None, model_policy)
    plan = await _plan_model_fallbacks(self, resolver, repo, providers, "", model_policy)
    return await _wait_before_start(
        self,
        resolver,
        repo,
        "",
        definitions=definitions,
        override=override,
        model_policy=model_policy,
        providers=providers,
        plan=plan,
        local_first_model=(pipeline_config or {}).get("local_first_model"),
        policy=WaitPolicy(ACCOUNT_WAIT.defaults()),
    )


async def _precheck_llm_accounts(
    self: IssueExecutor,
    job_id: str,
    input_value: Any,
    *,
    wait_policy: WaitPolicy,
) -> tuple[Any, tuple[str, ...], dict[str, str], dict[str, str], dict[str, dict[str, Any]]]:
    """Resolve the job's LLM accounts before a container can exist.

    Returns ``(input_value, providers, kinds, ids, fallbacks)``; ``ids`` is the
    credential id per provider, which a resume re-enrolls its sandbox with. A
    dict input gains ``llm_credential_ids`` (ids only). A resume ``Command`` is
    left as-is; the provider set still comes back so a later sandbox in the
    same job passes ``llm_providers``. No resolver means nothing to resolve —
    callers that have not been wired to the registry keep today's empty set.

    ``fallbacks`` is provider fallback's plan (spec 2026-10-25), ``{paused
    provider: {model, provider, reason, until}}``, empty unless the deployment
    sets a fallback order and one of the job's providers has no usable
    account. A planned stand-in's provider joins the set, so its key is in
    the sandbox; the paused provider stays only while it still resolves.

    A provider spent with nothing to move to raises
    :class:`~embry0.services.account_waits.AccountWaitRequired`, the job's
    park, or when the job may not wait (``wait_policy``: its ``account_wait``
    values and what it has waited) :class:`~embry0.services.account_waits.AccountSpent`,
    which fails it at once with the account's code.
    """
    resolver = getattr(self, "_credential_resolver", None)
    if resolver is None:
        return input_value, (), {}, {}, {}

    state = input_value if isinstance(input_value, dict) else None
    if state is None:
        job: dict[str, Any] | None = None
        jobs = getattr(self, "_jobs", None)
        if jobs is not None:
            # A read that fails raises (#551): the job's overrides decide which providers' credentials it gets.
            job = await jobs.get(job_id)
        overrides = (job or {}).get("pipeline_config") or {}
        if not isinstance(overrides, dict):
            overrides = {}
        state = {
            "repo": str((job or {}).get("repo") or ""),
            "agent_models_override": overrides.get("agent_models_override") or {},
            "local_first_model": overrides.get("local_first_model"),
        }

    from embry0.services.credentials.providers import providers_for_job
    from embry0.services.credentials.resolver import CredentialMissingError, CredentialUnavailableError

    override = state.get("agent_models_override")
    model_policy = await _model_policy_for_precheck(self)
    definitions = await _agent_definitions_for_precheck(self)
    providers = providers_for_job(definitions, override if isinstance(override, dict) else None, model_policy)
    repo = str(state.get("repo") or "")
    plan = await _plan_model_fallbacks(self, resolver, repo, providers, job_id, model_policy)
    # Spent account waits (spec 2026-10-25): before any account is resolved,
    # so a quarantined key a person chose waits instead of failing the resolve.
    try:
        wait = await _wait_before_start(
            self,
            resolver,
            repo,
            job_id,
            definitions=definitions,
            override=override,
            model_policy=model_policy,
            providers=providers,
            plan=plan,
            local_first_model=state.get("local_first_model"),
            policy=wait_policy,
        )
    except Exception:  # noqa: BLE001 - a check that cannot be made never parks a job
        logger.warning("account_wait_check_failed", job_id=job_id, exc_info=True)
        wait = None
    if wait is not None:
        from embry0.services.account_waits import AccountSpent, AccountWaitRequired

        if not wait_policy.may_wait:
            logger.info(
                "account_spent_before_start",
                job_id=job_id,
                provider=wait.provider,
                reason=wait.reason,
                until=wait.until.isoformat(),
                enabled=wait_policy.settings.enabled,
                waited_seconds=wait_policy.waited_seconds,
            )
            raise AccountSpent(wait, wait_policy)
        raise AccountWaitRequired(wait)
    if plan:
        required = tuple(sorted((set(providers) - set(plan)) | {fallback.provider for fallback in plan.values()}))
    else:
        required = providers
    resolved = await resolver.resolve_llm_for_job(repo, required, job_id=job_id)
    for paused in sorted(plan):
        # Kept while it resolves, so an agent the fallback may not move (a
        # model the job names itself) finds the account it always had.
        try:
            resolved.update(await resolver.resolve_llm_for_job(repo, (paused,), job_id=job_id))
        except (CredentialMissingError, CredentialUnavailableError):
            logger.info("provider_fallback_paused_provider_dropped", job_id=job_id, provider=paused)
    if plan:
        providers = tuple(sorted(resolved))
    local_provider = await _resolve_local_first(resolver, repo, state.get("local_first_model"), resolved, job_id)
    if local_provider is not None:
        providers = tuple(sorted({*providers, local_provider}))
    # spec 3.6: registry secrets are registered at startup; an env-fallback
    # credential is not, so register whatever this job resolved to.
    register_known_secrets(cred.secret for cred in resolved.values() if isinstance(cred.secret, str))
    ids = {provider: cred.id for provider, cred in resolved.items()}
    kinds = {provider: cred.kind for provider, cred in resolved.items()}
    if isinstance(input_value, dict):
        input_value = {**input_value, "llm_credential_ids": ids}
    return input_value, providers, kinds, ids, {paused: fallback.to_config() for paused, fallback in plan.items()}


async def _job_wait_policy(self: IssueExecutor, workflow: Any, input_value: Any, job_id: str) -> WaitPolicy:
    """Whether the job may wait for an account, and how long: :class:`~embry0.services.account_waits.WaitPolicy`.

    Its ``account_wait`` values as it read them when it started
    (:mod:`embry0.services.job_settings`): a fresh run's are on the state it
    starts with, a resume's on its last checkpoint, read before the account
    pre-check, which needs them before the graph runs. And what it has waited
    so far, ``jobs.account_waited_seconds``, off its row. Both fail open: a
    checkpoint that cannot be read gives the defaults (``enabled`` true), and
    a row that cannot be read nothing waited, so a job is never failed for
    want of them. A row with a value too deep to read is the one exception:
    ``StoredValueTooDeep`` fails the run, as at every read on its path (#527).
    """
    from embry0.services.job_settings import job_section

    if isinstance(input_value, Mapping):
        settings = job_section(input_value, ACCOUNT_WAIT)
    else:
        try:
            async with checkpointer_context(self._database_url) as saver:
                graph = workflow.compile(config={"checkpointer": saver})
                snapshot = await graph.aget_state({"configurable": {"thread_id": job_id}})
            values = getattr(snapshot, "values", None)
            settings = job_section(values if isinstance(values, Mapping) else {}, ACCOUNT_WAIT)
        except Exception:  # noqa: BLE001 - the defaults are what a job without the section reads
            logger.warning("account_wait_settings_unread", job_id=job_id, exc_info=True)
            settings = ACCOUNT_WAIT.defaults()
    waited = 0
    jobs = getattr(self, "_jobs", None)
    if jobs is not None:
        try:
            waited = int(((await jobs.get(job_id)) or {}).get("account_waited_seconds") or 0)
        except StoredValueTooDeep:
            raise  # #527: a row too deep to read fails the run, as every read on its path does
        except Exception:  # noqa: BLE001 - nothing waited is what every job had before the cap
            logger.warning("account_waited_unread", job_id=job_id, exc_info=True)
    return WaitPolicy(settings, waited)


async def _execute_workflow_stream(
    self: IssueExecutor,
    input_value: Any,
    issue_id: str | None,
    job_id: str,
    pipeline: str = "issue-to-pr",
    state_sink: dict[str, Any] | None = None,
) -> tuple[dict[str, Any] | None, bool, dict[str, Any] | None]:
    """Run a workflow against ``input_value``.

    ``pipeline`` selects which workflow to compile via ``_select_workflow``
    (defaults to ``issue-to-pr`` for the legacy issue path). Shared body of
    ``_run_workflow`` (fresh initial state) and ``resume``
    (Command(resume=...), or None to go on from the last checkpoint after a
    restart, #307). Returns the tuple from ``_process_stream``; a resume's
    state also gets back the facts in ``_RESUME_CARRIED_KEYS`` wherever this
    run left them empty.
    """
    from langgraph.types import Command

    workflow = self._select_workflow(pipeline)

    from embry0.services.account_waits import AccountWaitInterrupt, AccountWaitRequired

    resuming = input_value is None or isinstance(input_value, Command)
    # Whether the job may wait for a spent account, and how long: its own
    # values and what it has waited, for the pre-check and, through the graph
    # config, every run.
    wait_policy = await _job_wait_policy(self, workflow, input_value, job_id)
    # Resolve every declared LLM provider before graph config, and therefore
    # before any node can create a container. There is no ``_run_graph``;
    # this function is the only caller of ``_build_graph_config``.
    try:
        input_value, llm_providers, llm_kinds, llm_ids, model_fallbacks = await _precheck_llm_accounts(
            self, job_id, input_value, wait_policy=wait_policy
        )
    except AccountWaitRequired as exc:
        # Spent account waits: nothing has run, so nothing is lost. A resume
        # goes on from its checkpoint later, with the answer it was given; a
        # fresh job starts again.
        wait = exc.wait.with_mode("resume" if resuming else "relaunch")
        if isinstance(input_value, Command):
            wait = wait.with_resume(input_value.resume)
        await _park_for_account(self, job_id, wait)
    graph_config = self._build_graph_config(
        job_id,
        llm_providers=llm_providers,
        llm_credential_kinds=llm_kinds,
        model_fallbacks=model_fallbacks,
        account_waits=pipeline not in NOT_RESUMABLE_PIPELINES,
        account_wait=wait_policy,
    )

    # What the graph streamed, for the sandbox a relaunch park destroys when
    # the caller keeps no sink of its own.
    sink = state_sink if state_sink is not None else {}
    try:
        return await _stream_workflow(
            self, workflow, input_value, issue_id, job_id, pipeline, sink, graph_config, llm_ids, llm_kinds
        )
    except AccountWaitInterrupt as exc:
        if pipeline not in NOT_RESUMABLE_PIPELINES:
            # A run inside the graph found its account spent with nothing to
            # move to. LangGraph kept the last checkpoint; the node runs again.
            await _park_for_account(self, job_id, exc.wait.with_mode("resume"))
        # qa, onboard and pr-review park at a point of their own, after their
        # cleanup and before anything is posted (spec addendum). They start
        # again from the beginning: no sandbox, volume or checkpoint is kept.
        await _cleanup_sandbox(self, sink or None, job_id)
        from embry0.orchestration.checkpoint import purge_thread

        try:
            await purge_thread(self._database_url, job_id)
        except Exception:
            logger.warning("account_wait_checkpoint_purge_failed", job_id=job_id, exc_info=True)
        await _park_for_account(self, job_id, exc.wait.with_mode("relaunch"))


async def _park_for_account(self: IssueExecutor, job_id: str, wait: Any) -> NoReturn:
    """Park the job to wait for an account (spent account waits, spec 2026-10-25), then stop its runner.

    ``status = paused`` and ``jobs.account_wait``; the account-wait loop goes
    on with it. Raises :class:`JobParked`, which the runners' failure paths do
    not see: a paused job keeps its sandbox, and its tracker hears nothing.
    """
    from embry0.execution import events
    from embry0.services.account_waits import JobParked

    # Its since is set by the database in the same write (count_account_wait), from the clock the account-wait loop
    # subtracts it from when it adds this wait to the job's account_waited_seconds.
    await self._jobs.update(job_id, status="paused", account_wait=wait.record(), count_account_wait=True)
    logger.info(
        "job_parked_for_account",
        job_id=job_id,
        provider=wait.provider,
        reason=wait.reason,
        until=wait.until.isoformat(),
        mode=wait.mode,
        chosen=wait.chosen,
    )
    try:
        await self._broadcast_event(
            job_id,
            events.interrupt(node=wait.agent or "account", reason="account_wait", summary=wait.record()),
        )
        await self._broadcast_event(job_id, events.system(message=wait.describe()))
    except Exception:
        logger.warning("account_wait_event_failed", job_id=job_id, exc_info=True)
    raise JobParked(job_id, wait)


async def _stream_workflow(
    self: IssueExecutor,
    workflow: Any,
    input_value: Any,
    issue_id: str | None,
    job_id: str,
    pipeline: str,
    state_sink: dict[str, Any] | None,
    graph_config: dict[str, Any],
    llm_ids: dict[str, str],
    llm_kinds: dict[str, str],
) -> tuple[dict[str, Any] | None, bool, dict[str, Any] | None]:
    """The checkpointed half of ``_execute_workflow_stream``: compile, re-enroll a resumed sandbox, stream."""
    from langgraph.types import Command

    carried: dict[str, Any] = {}
    async with checkpointer_context(self._database_url) as saver:
        graph = workflow.compile(config={"checkpointer": saver})
        if input_value is None or isinstance(input_value, Command):
            snapshot = await graph.aget_state(graph_config)
            paused = getattr(snapshot, "values", None) or {}
            carried = {key: paused[key] for key in _RESUME_CARRIED_KEYS if paused.get(key)}
            # Seeded before the stream: a resume that raises cleans up from
            # the sink, and it needs the sandbox id as much as a finished one.
            if state_sink is not None:
                state_sink.update(carried)
            if input_value is None:
                await _reclaim_sandbox_after_restart(
                    self,
                    paused,
                    job_id,
                    configurable=graph_config.get("configurable") or {},
                    llm_ids=llm_ids,
                    llm_kinds=llm_kinds,
                    git_push=pipeline not in _READ_ONLY_PIPELINES,
                )
            elif _resume_runs_agents(input_value):
                await _reenroll_paused_sandbox(
                    self,
                    paused,
                    job_id,
                    configurable=graph_config.get("configurable") or {},
                    llm_ids=llm_ids,
                    llm_kinds=llm_kinds,
                    git_push=pipeline not in _READ_ONLY_PIPELINES,
                )
        final_state, interrupted, interrupt_value = await self._process_stream(
            graph,
            input_value,
            graph_config,
            issue_id,
            job_id,
            state_sink,
            stop_on_drain=pipeline not in NOT_RESUMABLE_PIPELINES,
        )
    # A run that produced no update still returns None: nothing is invented.
    if final_state is not None:
        for key, value in carried.items():
            if not final_state.get(key):
                final_state[key] = value
    return final_state, interrupted, interrupt_value


# Pipelines whose sandbox only reads its repository (#521): their nodes create
# it without git_push. Every other pipeline runs IssueToprWorkflow, whose init
# node creates it with git_push for the developer's branch. Mirrors
# IssueExecutor._select_workflow.
_READ_ONLY_PIPELINES = frozenset({"qa", "onboard", "pr-review"})


# Facts a job sets before it can pause, which its terminal steps read (#482).
# A resume replays from the checkpoint, so _process_stream returns only the
# updates of the nodes that ran after it — for merge_as_is that is
# {"current_stage": "completed"} alone. branch_name (developer) gates the PR
# fallback, base_branch (init) is that PR's target, developer_summary
# (developer, #488) is that PR's body, and sandbox_container_id (init) is what
# _cleanup_sandbox destroys. Outcome fields (agent_outputs, errors,
# error_code) are deliberately not carried: a run is judged by what it did,
# and an output from before the pause must not fail a merge_as_is.
_RESUME_CARRIED_KEYS = ("branch_name", "base_branch", "developer_summary", "sandbox_container_id")


# Resume choices that end the job without running another agent (max_retries_node).
_NO_AGENT_RESUME_CHOICES = frozenset({"abandon", "merge_as_is"})


def _resume_runs_agents(input_value: Any) -> bool:
    """True for a resume that may run an agent: answers, or a continue_retrying choice."""
    from langgraph.types import Command

    if not isinstance(input_value, Command):
        return False
    value = input_value.resume
    return not (isinstance(value, dict) and value.get("choice") in _NO_AGENT_RESUME_CHOICES)


async def _reenroll_paused_sandbox(
    self: IssueExecutor,
    values: dict[str, Any],
    job_id: str,
    *,
    configurable: Mapping[str, Any],
    llm_ids: dict[str, str],
    llm_kinds: dict[str, str],
    git_push: bool = False,
) -> None:
    """Give the paused job's sandbox its proxy access back before the graph resumes (#476).

    ``values`` is the paused checkpoint's state. The proxies forget a sandbox
    after 24 h and on every orchestrator start. The xAI account is the one the
    precheck just resolved for this resume; the proxy injects an account's
    token only for an oauth account, as at create. ``git_push`` restores the
    push right the sandbox was created with (#521), for the one branch the
    checkpoint names (#559), once the job opened it (#395). ``configurable`` is the graph's, the one init_node
    read: the log scope is worked out again from it as init_node works it out.
    Raises what ``SandboxManager.reenroll`` raises: ``SANDBOX_GONE`` fails the resume,
    ``SandboxReenrollError`` leaves the job paused (``IssueExecutor.resume``).
    """
    sandbox = getattr(self, "_sandbox", None)
    if sandbox is None or not hasattr(sandbox, "reenroll"):
        return
    container = values.get("sandbox_container_id")
    if not container:
        return
    repo = str(values.get("repo") or "")
    forge = await self._forge_for(repo) if repo else "github"
    xai_credential_id = llm_ids.get("xai") if llm_kinds.get("xai") == "llm_oauth" else None
    context_scope: bool | list[str] | None = None
    if values.get("watcher_log_tool") or values.get("case_log_containers"):
        # A job that had the log tool gets it back worked out again, as init_node works it out: what it was given is a
        # ceiling, cut to what the stored stack and the deployment admit now (embry0.services.job_log_access). A
        # checkpoint written before scoping, or before its stack's list changed, grants no more than that; a job made
        # without containers, or left with none, is given none back.
        from embry0.services.job_log_access import analysis_job_scope, developer_job_scope
        from embry0.workflows.issue_to_pr.nodes._common import job_repository

        config = configurable.get("embry0_config")
        job_repo = job_repository(values)  # the repository init_node scoped the job to
        if values.get("watcher_log_tool"):
            context = values.get("context")
            chosen = context.get("watcher_log_containers") if isinstance(context, dict) else None
            context_scope = await analysis_job_scope(job_repo, chosen or [], configurable, config) or None
        else:
            granted = values["case_log_containers"]
            context_scope = await developer_job_scope(job_repo, granted, configurable, config) or None
    git_push_branches: list[str] = []
    # #395: the branch once a step that holds coder or docs opened it (push_open, step_start); none before. A
    # checkpoint written before the flag was enrolled with its branch, and keeps it.
    if git_push and values.get("push_open", True) is not False:
        # #559: the branch the paused job may push, from its checkpoint: the
        # developer's chosen branch once it has one (init_node's rule).
        from embry0.orchestration.branch_names import job_push_branch

        git_push_branches = [
            job_push_branch(
                issue_id=values.get("issue_id"),
                task=values.get("task"),
                job_id=values.get("job_id") or job_id,
                context=values.get("context"),
                chosen=values.get("branch_name"),
            )
        ]
    await sandbox.reenroll(
        container,
        job_id=job_id,
        repo=repo or None,
        forge=forge,
        xai_credential_id=xai_credential_id,
        context_scope=context_scope,
        git_push=git_push,
        git_push_branches=git_push_branches,
        # embry0's own git config is rewritten with the identity resolved as at init.
        prefs_repo=getattr(self, "_repo_prefs", None),
        # A job on the custom provider reaches its credential's server through the llm-proxy again (ADR 0032).
        **({"custom_credential_id": llm_ids["custom"]} if "custom" in llm_ids else {}),
        # And on any other chat-completions provider, its credential's (ADR 0033).
        **({"provider_credential_ids": proxied} if (proxied := _proxied_credential_ids(llm_ids)) else {}),
    )


def _proxied_credential_ids(llm_ids: Mapping[str, str]) -> dict[str, str]:
    """The credential id of each chat-completions provider other than custom in ``llm_ids``: the providers a sandbox
    reaches through the llm-proxy's path for each (ADR 0033)."""
    from embry0.agents.providers import proxied_chat_provider

    return {provider: cred_id for provider, cred_id in llm_ids.items() if proxied_chat_provider(provider) is not None}


async def _reclaim_sandbox_after_restart(
    self: IssueExecutor,
    values: dict[str, Any],
    job_id: str,
    *,
    configurable: Mapping[str, Any],
    llm_ids: dict[str, str],
    llm_kinds: dict[str, str],
    git_push: bool,
) -> None:
    """Make a job's sandbox usable again before its graph goes on after a restart (#307).

    ``values`` is the checkpoint's state. With a sandbox recorded there, the
    agent the previous process left running inside is killed (it would
    otherwise share the workspace with the re-run node), then the sandbox is
    re-enrolled with the proxies as a paused resume does; a sandbox that is
    gone fails the job (``SANDBOX_GONE``). With none recorded, the job stopped
    inside its first node, which may have created the container already, so
    any ``sandbox-<job_id>`` is removed and the node creates it afresh.
    """
    sandbox = getattr(self, "_sandbox", None)
    if sandbox is None:
        return
    container = values.get("sandbox_container_id")
    if not container:
        await sandbox.destroy(f"sandbox-{job_id}")
        return
    try:
        await sandbox.stop_agent(container)
    except Exception:  # noqa: BLE001 — reenroll below says whether the sandbox is usable
        logger.warning("sandbox_agent_stop_failed", job_id=job_id, exc_info=True)
    await _reenroll_paused_sandbox(
        self, values, job_id, configurable=configurable, llm_ids=llm_ids, llm_kinds=llm_kinds, git_push=git_push
    )


async def _handle_interrupt(
    self: IssueExecutor,
    issue_id: str | None,
    job_id: str,
    interrupt_value: dict[str, Any] | None,
) -> None:
    """Transition job/issue state based on the interrupt value from
    ``_process_stream``."""
    if interrupt_value:
        reason = interrupt_value.get("reason", "")
        if reason == "max_retries":
            # Job pauses; issue goes back to `open` so the user can either
            # cancel from the dashboard or re-trigger triage. The Issue
            # state machine doesn't have a `paused` value (allowed:
            # awaiting_input | cancelled | closed | in_progress | open) —
            # this used to crash with InvalidIssueStatusTransition because
            # `paused` is a job-only status.
            await self._jobs.update(job_id, status="paused")
            await self._issue_back_to_open(issue_id)
            logger.info("job_paused", job_id=job_id, reason=reason)
            await _announce_paused(self, issue_id, job_id, reason)
            return
        await self._handle_needs_info(issue_id, job_id, interrupt_value)
        return
    await self._jobs.update(job_id, status="awaiting_input")
    await self._issues.update(issue_id, status="awaiting_input")


async def _announce_paused(self: IssueExecutor, issue_id: str | None, job_id: str, reason: str) -> None:
    """The ``job.paused`` event, so a receiver can tell whoever started the job. A notice: it changes nothing."""
    notifier = getattr(self, "_webhook_notifier", None)
    if notifier is None:
        return
    from embry0.services.job_starters import whom_to_tell

    job = await self._jobs.get(job_id)
    issue = await self._issues.get(issue_id) if issue_id else None
    base = (getattr(self._config, "dashboard_public_url", "") or "http://localhost:8200").rstrip("/")
    notifier.emit_soon(
        "job.paused",
        {
            "job_id": job_id,
            "issue_id": issue_id,
            "repo": (job or {}).get("repo"),
            "title": (issue or {}).get("title") or str((job or {}).get("task") or "")[:120],
            "reason": reason,
            "started_by": await whom_to_tell(getattr(self, "_db", None), job),
            "url": f"{base}/jobs/{job_id}",
        },
    )


class JobRowUnreadable(Exception):  # noqa: N818 - says what happened, as the job's error reads
    """A run or review could not read its own job row (#551), so it never started.

    Its code is what the read raised (#588): a Postgres error or a value too
    deep to read is a storage failure (``ERR_STORAGE``), and anything else is
    classified as itself. The job goes from pending straight to failed either way.
    """

    def __init__(self, cause: BaseException) -> None:
        super().__init__(f"the job's row could not be read: {cause}")
        self.error_code: ErrorCode = classify_failure(exc=cause)


async def _run_workflow(
    self: IssueExecutor,
    issue_id: str | None,
    job_id: str,
    issue: dict[str, Any],
    additional_context: str = "",
) -> None:
    """Execute the issue-to-pr workflow via astream() with interrupt handling."""
    from datetime import UTC, datetime

    import structlog.contextvars as cv

    # Bind trace_id to structlog contextvars so every log + audit emitted
    # during this workflow is tagged. Lookup on the job row — the trace_id
    # was assigned in execute() at job creation time.
    trace_id_bound = False
    job_row: dict[str, Any] | None = None
    unread: Exception | None = None
    try:
        job_row = await self._jobs.get(job_id)
    except Exception as exc:
        # A run that cannot read its own row does not start (#551): its config (a budget cap, models, tools) would
        # be the defaults. It fails with the read's error, below, classified as what the read raised (#588): a
        # Postgres error or a value too deep to read (#527) is a storage failure (ERR_STORAGE).
        unread = exc
    try:
        trace_id = (job_row or {}).get("trace_id")
        if trace_id:
            cv.bind_contextvars(trace_id=trace_id)
            trace_id_bound = True
    except Exception:
        logger.warning("trace_id_bind_failed", job_id=job_id, exc_info=True)

    final_state: dict[str, Any] | None = None
    # Mirrors the graph's merged state as it streams. `final_state` is the
    # return value, and a mid-run raise (overrun_mode=hard) never produces
    # one — the failure path reads the sandbox handle and the cost from here
    # instead of destroying nothing and recording $0.00 (#246).
    streamed_state: dict[str, Any] = {}
    marked_running = False
    try:
        if unread is not None:
            raise JobRowUnreadable(unread) from unread
        # The actor is the job row's dispatcher, NOT issues.created_by: that
        # column holds a provenance constant ("webhook-label", "triage"), so
        # bucketing on it made the hourly limit one fleet-wide throttle (#246).
        # #348: asked before the job is marked running — a refused job never
        # ran and must not carry a started_at.
        if await self._refuse_if_over_budget(job_id, issue_id=issue_id, actor=(job_row or {}).get("dispatched_by")):
            return

        await self._jobs.update(job_id, status="running", started_at=datetime.now(UTC))
        marked_running = True

        initial_state = {
            "job_id": job_id,
            "issue_id": issue_id,
            "repo": issue.get("repo") or "",
            "task": issue["title"] + ("\n\n" + issue["body"] if issue.get("body") else ""),
            "issue_number": github_number_of(issue),
            "forge_issue_number": forge_number_of(issue),
            # EMB-39: issue labels feed conditional-criteria `labels:`
            # predicates in the QA orchestrator.
            "issue_labels": list(issue.get("labels") or []),
            "current_stage": "init",
            "agent_outputs": [],
            "errors": [],
            "retry_count": 0,
            "total_cost_usd": 0.0,
            "budget_overrun_usd": 0.0,
        }

        initial_state["context"] = (job_row or {}).get("context") or {
            "type": "git",
            "repo": issue.get("repo") or "",
        }

        # Pass through per-job overrides supplied at job creation time
        # (JobCreateRequest fields, stored on the job row's pipeline_config
        # by the POST /jobs handler) and surfaced on state:
        # - agent_models_override: agent nodes prefer it over triage.
        # - max_budget_usd: folded over triage's pipeline_config.budget_usd
        #   (see triage_node); the user cap always wins.
        # - budget_overrun_mode: "hard" pins this job to a hard stop under a
        #   soft fleet mode (#275); run_agent_node ignores any other value.
        # - execution/auth mode overrides: read by run_agent_node.
        overrides = (job_row or {}).get("pipeline_config") or {}
        if isinstance(overrides, dict):
            agent_models_override = overrides.get("agent_models_override")
            if agent_models_override:
                initial_state["agent_models_override"] = agent_models_override
            # Local models: the watcher's analyses prefer the local model.
            if isinstance(overrides.get("local_first_model"), str) and overrides["local_first_model"]:
                initial_state["local_first_model"] = overrides["local_first_model"]
            if overrides.get("max_budget_usd") is not None:
                initial_state["max_budget_usd"] = overrides["max_budget_usd"]
            if overrides.get("budget_overrun_mode"):
                initial_state["budget_overrun_mode_override"] = overrides["budget_overrun_mode"]
            if overrides.get("execution_mode_override"):
                initial_state["execution_mode_override"] = overrides["execution_mode_override"]
            if overrides.get("auth_mode_override"):
                initial_state["auth_mode_override"] = overrides["auth_mode_override"]
            # ADR 0022: a context audit opens a pull request from its checked
            # patch only when its organization turned that on.
            if overrides.get("open_pr") is True:
                initial_state["open_pr"] = True
            # Spec 2026-11-10: a map of a repository's areas delivers to this proposal.
            if isinstance(overrides.get("areas_proposal_id"), str) and overrides["areas_proposal_id"]:
                initial_state["areas_proposal_id"] = overrides["areas_proposal_id"]

        # RAV-1058: honour a job-create sandbox_profile and pipeline_template.
        # Both were persisted to the job row but never consumed on this path
        # (the profile never reached SandboxManager.create; plan_route only
        # honoured triage's template pick, then overwrote the column).
        # getattr for _repo_prefs: unit tests build the executor via __new__
        # and set only the attributes their path touches. A failed read of the
        # preferences fails the run (#551): run on without them and the
        # repository's sandbox profile, modes and author would be the defaults.
        repo_prefs = getattr(self, "_repo_prefs", None)
        pref: dict[str, Any] | None = None
        if repo_prefs is not None and issue.get("repo"):
            pref = await repo_prefs.get(issue["repo"])
        if (job_row or {}).get("sandbox_profile"):
            initial_state["sandbox_profile"] = job_row["sandbox_profile"]  # type: ignore[index]
        elif pref and pref.get("sandbox_profile"):
            # RAV-1246: without an explicit job-create override, honour the
            # per-repo sandbox_profile preference. Must happen HERE — the graph
            # is init→triage, so the sandbox already exists by the time any
            # triage-side override could run. init_node resolves the name via
            # profiles_repo and fails the job loudly on an unknown profile
            # (same semantics as the job-create path above).
            initial_state["sandbox_profile"] = pref["sandbox_profile"]
            logger.info(
                "sandbox_profile_from_repo_preferences",
                job_id=job_id,
                repo=issue["repo"],
                profile=pref["sandbox_profile"],
            )
        # RAV-1254: per-repo pre-PR self-checks (ex .e0/dev.yaml) ride state
        # into the developer prompt for EVERY dispatch path.
        if pref and pref.get("dev_checks"):
            initial_state["dev_checks"] = pref["dev_checks"]
        # #182: the done_when and salvage sections, and the context audit's
        # instruction files (#170), read once for the job's repository and
        # kept on its checkpointed state, so every node and a resume read
        # what the job started with. getattr: unit tests build
        # the executor via __new__ and set only what their path touches.
        from embry0.services.job_settings import STATE_KEY, read_for_job

        initial_state[STATE_KEY] = await read_for_job(getattr(self, "_settings", None), issue.get("repo") or "")
        if (job_row or {}).get("pipeline_template"):
            initial_state["pipeline_template_request"] = job_row["pipeline_template"]  # type: ignore[index]
        # #306: a watcher-found fix runs unattended, so it always gets review
        # and verification — plan_route refuses triage's lighter pick for it.
        if issue_id and await _works_watcher_case(self, issue_id):
            initial_state["pin_full_pipeline"] = True

        # Fold auto-answer Q&A block into the triage prompt when retriage is
        # triggered after all questions were auto-answerable (B3 fix).
        if additional_context:
            initial_state["additional_context"] = additional_context

        # Fetch merged env (global + repo) decrypted — to be injected into
        # the sandbox. Repo vars override globals of the same key.
        repo_name = issue.get("repo") or ""
        env_vars = await self._load_merged_env_vars(repo_name, job_id)
        if env_vars:
            initial_state["user_env_vars"] = env_vars

        # RAV-1079: open-PR awareness + duplicate dedup, BEFORE the graph
        # (and therefore before any sandbox spins up). Jobs that already
        # target an existing PR (pr-followup: pr_url set at dispatch,
        # context.ref carries the branch) are exempt — they update that PR
        # deliberately. The developer/reviewer see a job's known PR via
        # state["pr_url"]; fresh jobs get the open-PR list on state for
        # prompt injection, and an exact ticket match ends the job here
        # linking the existing PR (skip+link policy). The listing fails
        # CLOSED (#305): OpenPRListError propagates to the failure path below
        # (ERR_PR_LISTING_FAILED) — "could not list" is not "none open", and
        # running on would risk a second PR for the same ticket.
        job_pr_url = (job_row or {}).get("pr_url")
        job_ref = ((job_row or {}).get("context") or {}).get("ref")
        if job_pr_url:
            initial_state["pr_url"] = job_pr_url
        # getattr for _github_token: unit tests build the executor via
        # __new__ and set only what their path touches (same contract as
        # _post_tracker_outcome). No resolvable token → skip the fetch
        # entirely — an anonymous listing would fail on private repos and
        # burn unauthenticated rate limit for nothing.
        from embry0.services.credentials.resolver import forge_token
        from embry0.services.github_prs import OpenPRService, find_duplicate_pr

        resolver = getattr(self, "_credential_resolver", None)
        wants_dedup = bool(
            repo_name
            and "/" in repo_name
            and not job_pr_url
            and not job_ref
            and getattr(self._config, "pr_dedup_enabled", True)
        )
        # The listing reads GitHub's pull requests: only a repository on GitHub has any there. Another forge's
        # repository of the same path on github.com is someone else's, whose pull requests would end this job as a
        # duplicate of theirs and reach its prompt (open_prs).
        on_github = wants_dedup and await _on_github(self, repo_name)
        dedup_token = ""
        try:
            if on_github:
                dedup_token = await forge_token(
                    resolver, repo_name, "github", getattr(self, "_github_token", None) or ""
                )
        except Exception:
            # Dedup is fail-open: a pinned credential that is unavailable
            # skips the fetch (the job's own enroll step reports it).
            logger.warning("pr_dedup_token_lookup_failed", repo=repo_name, exc_info=True)
            dedup_token = ""
        if on_github and dedup_token:
            open_prs = await OpenPRService(github_token=dedup_token, credential_resolver=resolver).list_open_prs(
                repo_name,
                limit=getattr(self._config, "pr_dedup_max_prs", 30),
            )
            if open_prs:
                initial_state["open_prs"] = open_prs
                duplicate = find_duplicate_pr(
                    open_prs,
                    linear_identifier=linear_identifier_of(issue),
                    github_number=github_number_of(issue),
                    issue_id=issue_id,
                )
                earlier = await _failed_job_owning(self, duplicate, issue_id) if duplicate is not None else None
                refused = continue_refusal(duplicate) if earlier is not None and duplicate is not None else None
                if refused is not None and duplicate is not None:
                    # The job would be granted a push to that pull request's branch: never a fork's branch (it is
                    # another repository's, so this one's branch of the same name would be pushed) nor the
                    # repository's default branch. The job works on a fresh branch of its own instead.
                    logger.warning(
                        "job_continue_refused",
                        job_id=job_id,
                        issue_id=issue_id,
                        pr_url=duplicate["url"],
                        reason=refused,
                    )
                elif earlier is not None and duplicate is not None:
                    # #349: the open PR holds work an earlier job of this
                    # issue pushed before it failed. Continue on it, as a
                    # follow-up does: same branch, same PR. Skipping would
                    # mark this job completed against unfinished work.
                    _continue_failed_pr(initial_state, duplicate, earlier)
                    await self._jobs.update(job_id, pr_url=duplicate["url"])
                    logger.info(
                        "job_continues_failed_pr",
                        job_id=job_id,
                        issue_id=issue_id,
                        pr_url=duplicate["url"],
                        earlier_job_id=earlier.get("job_id"),
                    )
                elif duplicate is not None:
                    await self._skip_as_duplicate(
                        issue_id,
                        job_id,
                        repo_name,
                        duplicate,
                        task=(job_row or {}).get("task"),
                    )
                    return

        final_state, interrupted, interrupt_value = await self._execute_workflow_stream(
            initial_state,
            issue_id,
            job_id,
            state_sink=streamed_state,
        )

        if interrupted:
            await self._handle_interrupt(issue_id, job_id, interrupt_value)
            return

        if final_state:
            await self._handle_workflow_result(issue_id, job_id, final_state)
        else:
            await self._jobs.update(job_id, status="completed")
            await self._finish_credential_uses(job_id, error_code=None)
            await self._announce_finished(job_id)

        # Don't destroy sandbox for paused jobs
        job_record = await self._jobs.get(job_id)
        if job_record and job_record.get("status") == "paused":
            logger.info("sandbox_preserved_for_paused_job", job_id=job_id)
        else:
            await self._cleanup_sandbox(final_state, job_id)

    except Exception as exc:
        logger.error(
            "workflow_execution_failed",
            issue_id=issue_id,
            job_id=job_id,
            error=str(exc),
        )
        code = classify_failure(exc=exc, stage=(final_state or streamed_state or {}).get("current_stage"))
        # A job killed mid-run still spent money — a hard budget stop most of
        # all. Traces are written per agent turn, so they carry the real bill
        # even though no terminal node ever ran.
        last_state = final_state or streamed_state or None
        # #595: a job that ended while its run went on (a person cancelled it) is not the run's to fail, nor to open
        # a pull request for; its run still cleans up after itself, below.
        ended = await _ended_meanwhile(self, job_id)
        # #349: a run that raised after pushing its branch (a hard budget stop,
        # a sandbox that is gone) still gets its PR, so the work is not stranded.
        pr_url = None
        if ended is None:
            pr_url, _ = await self._open_fallback_pr(issue_id, job_id, last_state or {}, error_code=code.value)
        from embry0.services._executor_outcomes import finish_areas_map

        # Spec 2026-11-10: a map that raised leaves no document for a person; its proposal says why, before the
        # job is marked over.
        proposal_id = (last_state or {}).get("areas_proposal_id") or (
            ((job_row or {}).get("pipeline_config") or {}).get("areas_proposal_id")
        )
        await finish_areas_map(self, job_id, proposal_id, None, str(exc))
        pr_field: dict[str, Any] = {"pr_url": pr_url} if pr_url else {}
        failed = ended is None and await _fail_the_run(
            self,
            job_id,
            error_message=str(exc),
            error_code=code.value,
            total_cost_usd=await resolve_job_total_cost(
                getattr(self, "_traces", None),
                job_id,
                float((last_state or {}).get("total_cost_usd") or 0.0),
            ),
            budget_overrun_usd=_overrun_of(exc, last_state),
            before_start=not marked_running,
            **pr_field,
        )
        if pr_url and not failed:
            # #600: the job ended while its pull request was opened (a person cancelled it): the pull request is on
            # the forge all the same, so the job keeps it, and its case ledger says it opened. Best-effort: the run
            # still cleans up after itself, below, and raises nothing for a job that already ended.
            try:
                await self._jobs.update(job_id, pr_url=pr_url)
            except Exception:
                logger.warning("late_pr_url_write_failed", job_id=job_id, pr_url=pr_url, exc_info=True)
        if pr_url:
            await self._record_pr_opened(issue_id, job_id, pr_url)
        # No issue, no status change to record (see _handle_workflow_result). A job that ended meanwhile had its
        # issue put back by whatever ended it.
        if failed and issue_id is not None:
            await self._issue_back_to_open(issue_id)
            await self._emit_audit(
                self._db,
                "issue.status_changed",
                actor="system",
                details={
                    "old_status": "triaging",
                    "new_status": "open",
                    "reason": f"Workflow failed: {exc}",
                },
                audit_log_path=self._audit_log_path,
                issue_id=issue_id,
            )

        # Purge checkpoint state for failed jobs.
        from embry0.orchestration.checkpoint import purge_thread as _purge_thread_on_error

        try:
            await _purge_thread_on_error(self._database_url, job_id)
        except Exception:
            logger.warning(
                "checkpoint_purge_on_error_failed",
                job_id=job_id,
                exc_info=True,
            )

        # Cleanup sandbox on error. `final_state` is None whenever the graph
        # raised rather than returned, so the streamed copy is what holds the
        # container id — without it a hard budget stop leaked a container.
        await self._cleanup_sandbox(last_state, job_id)
    finally:
        await self._post_tracker_outcome(issue_id, job_id)
        if trace_id_bound:
            try:
                cv.unbind_contextvars("trace_id")
            except Exception:
                logger.warning("trace_id_unbind_failed", job_id=job_id, exc_info=True)


async def _works_watcher_case(self: IssueExecutor, issue_id: str) -> bool:
    """True when the issue belongs to a healing case the watcher opened.

    Fail-open to False like every ledger read in the job lifecycle: without
    a recorder (tests, a deployment without the ledger) or on a ledger error
    the job runs as triage routes it.
    """
    recorder = getattr(self, "_case_recorder", None)
    if recorder is None:
        return False
    try:
        origin = await recorder.case_origin(issue_id)
    except Exception:
        logger.warning("case_origin_lookup_failed", issue_id=issue_id, exc_info=True)
        return False
    return bool(origin == Origin.WATCHER)


async def _on_github(self: IssueExecutor, repo: str) -> bool:
    """Whether the registry says ``repo``'s work is on GitHub, so its open pull requests can be listed there.

    The registry's own answer only (``forge_for``: its registration, or the configured default for a repository
    nobody registered), never ``resolve_forge``'s fallback when the registry cannot be read: with the shipped
    default ``github`` that fallback would make a GitLab repository look like GitHub's again. A repository whose
    forge cannot be read is not listed: the dedup is skipped for it, and says so. No registry at all (a unit
    graph, a context-less job) is GitHub, as ``resolve_forge`` has it."""
    from embry0.storage.repositories.repos import DEFAULT_FORGE

    if not repo:
        return False
    repos = getattr(self, "_repos", None)
    try:
        forge = str(await repos.forge_for(repo)) if repos is not None else DEFAULT_FORGE
    except Exception:
        logger.warning("pr_dedup_forge_unread", repo=repo, exc_info=True)
        return False
    if forge != "github":
        logger.info("pr_dedup_skipped_on_forge", repo=repo, forge=forge)
        return False
    return True


async def _failed_job_owning(self: IssueExecutor, pr: dict[str, Any], issue_id: str | None) -> dict[str, Any] | None:
    """The failed job of this issue whose open PR ``pr`` is, or None (#349).

    The newest job carrying that URL decides: a failed, cancelled or expired
    job of the same issue left unfinished work there for a retry to continue.
    Anything else (a completed job's PR awaiting review, a person's PR, another
    issue's) is a real duplicate. Fail-closed to None: a lookup error keeps
    today's skip.
    """
    from embry0.trackers.redispatch import REDISPATCHABLE_JOB_STATUSES

    if not issue_id or not pr.get("url") or not pr.get("head_ref"):
        return None
    try:
        owners = await self._jobs.find_by_pr_url(str(pr["url"]))
    except Exception:
        logger.warning("failed_pr_owner_lookup_failed", pr_url=pr.get("url"), exc_info=True)
        return None
    newest = owners[0] if owners else None
    if newest and newest.get("issue_id") == issue_id and newest.get("status") in REDISPATCHABLE_JOB_STATUSES:
        return newest
    return None


def continue_refusal(pr: dict[str, Any]) -> str | None:
    """Why a job may not continue on the open pull request ``pr`` (an entry of ``OpenPRService.list_open_prs``),
    or None when it may: its branch becomes the job's, with a push grant to it. Refused, as a follow-up is
    (``CommentDispatchService.start_followup``): a fork's pull request, one whose head is the repository's default
    branch, and one whose default branch the listing did not give."""
    if pr.get("from_fork") is not False:
        return "pr_from_fork"
    default_branch = pr.get("default_branch")
    if not default_branch:
        return "default_branch_unread"
    if pr.get("head_ref") == default_branch:
        return "pr_head_is_default_branch"
    return None


def _continue_failed_pr(state: dict[str, Any], pr: dict[str, Any], earlier: dict[str, Any]) -> None:
    """Point a fresh job's initial state at the failed job's PR (#349).

    The PR's branch becomes ``context.ref`` (workspace init checks it out; the
    developer is told it exists and not to open another PR), the PR becomes
    ``pr_url``, and why the earlier job stopped goes to the prompt.
    """
    state["pr_url"] = pr["url"]
    state["context"] = {**(state.get("context") or {}), "ref": pr["head_ref"]}
    stopped = str(earlier.get("error_message") or "it did not finish")[:500]
    note = (
        f"An earlier embry0 run on this task (job {earlier.get('job_id')}) pushed its work to "
        f"{pr['head_ref']} and opened {pr['url']}, then stopped: {stopped}\n"
        "Continue from that work on this branch: check what it already does, fix what made it "
        "stop, and finish the task. Do not start over and do not open another pull request."
    )
    existing = state.get("additional_context")
    state["additional_context"] = f"{existing}\n\n{note}" if existing else note


async def _skip_as_duplicate(
    self: IssueExecutor,
    issue_id: str | None,
    job_id: str,
    repo: str,
    duplicate: dict[str, Any],
    task: str | None = None,
    *,
    summary: str | None = None,
    total_cost_usd: float = 0.0,
    kind: str | None = None,
) -> None:
    """End a job as ``skipped`` because an open PR already covers its ticket.

    Two callers: the executor's pre-graph ticket match (RAV-1079 — no
    sandbox, no agent has run) and triage's semantic ``duplicate_of_pr``
    flag (``current_stage == "skipped_duplicate"``, after triage ran and
    spent money — ``summary`` and ``total_cost_usd`` come from that run).

    #474: the job opened nothing, so it ends ``skipped``, never ``completed``,
    and the other PR is NOT written to its ``pr_url``: that column is how
    merge sync and the case ledger tell which job owns a PR, and a person's
    PR recorded there was credited to embry0 when it merged. The PR is
    linked to the issue's healing case with no owning job instead, so its
    merge resolves the case ``out_of_band``. The issue goes back to ``open``:
    nothing is merged yet, and redispatch refuses a ticket whose latest job
    was skipped, so the open issue does not dispatch a second job. The
    caller's ``finally`` posts the tracker outcome comment, which carries
    ``result_summary`` because ``pr_url`` is empty.
    """
    from datetime import UTC, datetime

    from embry0.workflows.issue_to_pr.plan_route import job_title_from_task

    matched_by = duplicate.get("matched_by")
    if summary is None:
        summary = (
            f"Skipped: a pull request for this issue already exists: #{duplicate['number']} "
            f"({duplicate['url']}"
            + (f", matched by {matched_by}" if matched_by else "")
            + "). No new pull request was opened; review or merge the existing one instead."
        )
    logger.info(
        "job_skipped_duplicate_pr",
        job_id=job_id,
        issue_id=issue_id,
        repo=repo,
        pr_number=duplicate["number"],
        matched_by=matched_by,
    )
    await self._jobs.update(
        job_id,
        status="skipped",
        result_summary=summary,
        total_cost_usd=total_cost_usd,
        current_stage="skipped_duplicate",
        finished_at=datetime.now(UTC),
    )
    await self._finish_credential_uses(job_id, error_code=None)
    await self._announce_finished(job_id)
    await record_case_event(
        self,
        "existing_pr_found",
        log_ids={"job_id": job_id, "issue_id": issue_id},
        issue_id=issue_id,
        job_id=job_id,
        pr_url=str(duplicate["url"]),
    )
    if issue_id:
        await self._issue_back_to_open(issue_id)
        await self._issues.update_parent_status(issue_id)
    await self._emit_audit(
        self._db,
        "job.skipped_duplicate_pr",
        actor="system",
        details={
            "job_id": job_id,
            "repo": repo,
            "pr_number": duplicate["number"],
            "pr_url": duplicate["url"],
            "matched_by": matched_by,
        },
        audit_log_path=self._audit_log_path,
        issue_id=issue_id,
    )
    # getattr: same __new__-construction contract as _post_tracker_outcome.
    notifier = getattr(self, "_webhook_notifier", None)
    if notifier is not None:
        notifier.emit_soon(
            "job.skipped",
            {
                "job_id": job_id,
                "issue_id": issue_id,
                "title": job_title_from_task(task),
                "kind": kind,
                "repo": repo,
                # The job's own PR — none. The existing one is in the summary
                # and under existing_pr_url, never posing as this job's.
                "pr_url": None,
                "existing_pr_url": duplicate["url"],
                "summary": summary,
                "result_summary": summary,
                "deliverable_count": 0,
                "total_cost_usd": total_cost_usd,
                "error_code": None,
                "error_message": None,
            },
        )


async def _run_qa_workflow(
    self: IssueExecutor,
    job_id: str,
    *,
    repo: str,
    branch: str,
    qa_overrides: dict[str, Any],
    agent_models: dict[str, str] | None = None,
) -> None:
    """Background runner for issue-less QA jobs (started via ``start_job``).

    Mirrors the lifecycle bits ``_run_workflow`` provides — trace_id binding,
    status transitions, sandbox cleanup, checkpoint purge — but skips all
    of the issue-coupled handling (triage/needs_info/split). The workflow's
    own report/retry nodes own QA-specific success/failure semantics.
    """
    from datetime import UTC, datetime

    import structlog.contextvars as cv

    trace_id_bound = False
    try:
        job_row = await self._jobs.get(job_id)
        trace_id = (job_row or {}).get("trace_id")
        if trace_id:
            cv.bind_contextvars(trace_id=trace_id)
            trace_id_bound = True
    except Exception:
        logger.warning("trace_id_bind_failed", job_id=job_id, exc_info=True)

    final_state: dict[str, Any] | None = None
    marked_running = False
    try:
        # #348: ask the gate before the job is marked running — a refused
        # job never ran and must not carry a started_at.
        if await self._refuse_if_over_budget(job_id):
            return

        await self._jobs.update(job_id, status="running", started_at=datetime.now(UTC))
        marked_running = True

        qa_block: dict[str, Any] = {
            "needs_qa": True,
            "acceptance_criteria": list(qa_overrides.get("acceptance_criteria") or []),
            "attempts": [],
            "failure_rounds": 0,
            "final_status": "pending",
        }
        if qa_overrides.get("qa_timeout_seconds"):
            qa_block["budget_seconds"] = qa_overrides["qa_timeout_seconds"]
        # Phase-C: force_all_apps from QAJobOverrides — when True,
        # qa_orchestrator_node skips affected-set computation entirely
        # and runs every declared app.
        if qa_overrides.get("force_all_apps"):
            qa_block["force_all_apps"] = True
        # EMB-39: force named conditional-criteria groups ON for this run.
        # Standalone runs have an empty diff, so this knob (or a label on
        # the issue path) is the only way conditional groups fire here.
        if qa_overrides.get("force_conditional_groups"):
            qa_block["force_conditional_groups"] = list(qa_overrides["force_conditional_groups"])
        # #229: per-job browser-backend override — outranks every qa.yaml
        # layer; qa_orchestrator_node applies it after app-config resolution.
        if qa_overrides.get("browser_backend"):
            qa_block["browser_backend"] = qa_overrides["browser_backend"]
        # #537: per-job sandbox profile — outranks every qa.yaml layer, applied
        # by qa_orchestrator_node like the browser backend.
        if qa_overrides.get("sandbox_profile"):
            qa_block["sandbox_profile"] = qa_overrides["sandbox_profile"]

        initial_state: dict[str, Any] = {
            "job_id": job_id,
            "repo": repo,
            "branch_name": branch,
            # Phase-C: base_branch from QAJobOverrides. None means the
            # orchestrator's init_orchestrator_node falls back to "main".
            "base_branch": qa_overrides.get("base_branch"),
            "task": f"QA run on {repo}@{branch}",
            "current_stage": "init",
            "agent_outputs": [],
            "errors": [],
            "retry_count": 0,
            "total_cost_usd": 0.0,
            "budget_overrun_usd": 0.0,
            "qa_active": True,
            "qa": qa_block,
        }
        from embry0.services.job_settings import STATE_KEY

        initial_state[STATE_KEY] = await _runner_settings(self, repo)

        # Per-agent model override — run_agent_node folds it into the
        # resolver's pipeline_config.agent_models, and the QA orchestrator
        # threads it into each sub-task's state (fresh dicts per app).
        if agent_models:
            initial_state["agent_models_override"] = dict(agent_models)

        # Inject per-repo env vars into the QA sandboxes. The standalone
        # QA path historically skipped this (only the issue→PR path did
        # the merge), so credentials seeded for a repo never reached the
        # sub-task sandboxes — one app reported its cloud credentials
        # missing, another kept hitting its identity provider although its
        # QA bypass variable was in the store. Shared helper keeps both
        # paths in lockstep.
        env_vars = await self._load_merged_env_vars(repo, job_id)
        if env_vars:
            initial_state["user_env_vars"] = env_vars

        final_state, interrupted, _ = await self._execute_workflow_stream(
            initial_state,
            issue_id="",  # QA jobs have no associated issue
            job_id=job_id,
            pipeline="qa",
        )

        # The QA workflow does not interrupt today (no node in
        # embry0/workflows/qa/graph.py raises an Interrupt). If a future
        # version adds one, surface it as a failed job rather than silently
        # leaving the row in 'running'.
        if interrupted:
            logger.warning("qa_workflow_unexpected_interrupt", job_id=job_id)
            await self._jobs.update(
                job_id,
                status="failed",
                error_message="QA workflow interrupted unexpectedly",
                error_code=ErrorCode.UNEXPECTED_INTERRUPT.value,
                finished_at=datetime.now(UTC),
            )
            await self._finish_credential_uses(job_id, error_code=ErrorCode.UNEXPECTED_INTERRUPT.value)
            await self._announce_finished(job_id)
            # Terminal like any other failure: release the sandbox and the
            # job's volumes (#274).
            await self._cleanup_sandbox(final_state, job_id)
            return

        qa_state = (final_state or {}).get("qa") or {}
        qa_final = qa_state.get("final_status", "pending")
        per_app = qa_state.get("per_app_results") or []

        # Bucket per-app outcomes. SKIPPED counts as a pass (nothing to
        # run); INCONCLUSIVE and the hard failures count as "did not
        # pass"; INFRA_FAILURE is embry0's own fault and forces FAILED.
        _hard_fail = {
            "qa_failure",
            "e2e_failure",
            "boot_failure",
            "ready_check_failed",
        }
        passed_apps = [a["app_name"] for a in per_app if a.get("status") in ("passed", "skipped")]
        failed_apps = [a["app_name"] for a in per_app if a.get("status") in _hard_fail]
        inconclusive_apps = [a["app_name"] for a in per_app if a.get("status") == "inconclusive"]
        infra_apps = [a["app_name"] for a in per_app if a.get("status") == "infra_failure"]

        # passed → completed. ≥1 pass and no infra → partial (a
        # mostly-passing multi-app run isn't a flat failure). Zero
        # passes or any infra_failure → failed.
        if qa_final == "passed":
            job_status = "completed"
        elif infra_apps or not passed_apps:
            job_status = "failed"
        else:
            job_status = "partial"

        error_code = None
        if job_status == "failed":
            # #281: these rows used to carry no code at all.
            error_code = classify_qa_outcome(
                qa_error_code=qa_state.get("error_code"),
                validation_errors=qa_state.get("validation_errors") or (),
                infra_apps=infra_apps,
                failed_apps=failed_apps,
                inconclusive_apps=inconclusive_apps,
            ).value
        error_message = None
        if job_status in ("failed", "partial"):
            if per_app:
                summary = f"QA: {len(passed_apps)}/{len(per_app)} apps passed"
                detail = []
                if failed_apps:
                    detail.append("failed: " + ",".join(sorted(failed_apps)))
                if inconclusive_apps:
                    detail.append("inconclusive: " + ",".join(sorted(inconclusive_apps)))
                if infra_apps:
                    detail.append("infra: " + ",".join(sorted(infra_apps)))
                error_message = summary + (" — " + "; ".join(detail) if detail else "")
            else:
                # No per-app breakdown (e.g. early QA failure) — fall
                # back to the structured reason or a generic note.
                error_message = qa_state.get("error_message") or f"QA final_status={qa_final}"

        total_cost_usd = await resolve_job_total_cost(
            self._traces,
            job_id,
            float((final_state or {}).get("total_cost_usd", 0.0) or 0.0),
        )

        # #537: the profile the run actually used, not a placeholder. Absent
        # (config never resolved, or apps on different profiles) leaves the
        # row as start_job wrote it: the caller's override, or nothing.
        profile_used = {}
        if qa_state.get("sandbox_profile_used"):
            profile_used["sandbox_profile"] = qa_state["sandbox_profile_used"]
        qa_update_kwargs: dict[str, Any] = {}
        if job_status == "failed":
            qa_update_kwargs["expected_status"] = FAILABLE_JOB_STATUSES
        try:
            await self._jobs.update(
                job_id,
                status=job_status,
                error_message=error_message,
                error_code=error_code,
                total_cost_usd=total_cost_usd,
                budget_overrun_usd=float((final_state or {}).get("budget_overrun_usd") or 0.0),
                finished_at=datetime.now(UTC),
                **profile_used,
                **qa_update_kwargs,
            )
            await self._finish_credential_uses(job_id, error_code=error_code)
            await self._announce_finished(job_id)
        except StatusTransitionConflict:
            logger.info("qa_result_skipped_already_ended", job_id=job_id, requested_status=job_status)

        # Cleanup: sandbox + checkpoint state.
        await self._cleanup_sandbox(final_state, job_id)
        from embry0.orchestration.checkpoint import purge_thread

        try:
            await purge_thread(self._database_url, job_id)
        except Exception:
            logger.warning(
                "checkpoint_purge_on_qa_complete_failed",
                job_id=job_id,
                status=job_status,
                exc_info=True,
            )
    except Exception as exc:
        logger.error(
            "qa_workflow_execution_failed",
            job_id=job_id,
            error=str(exc),
        )
        crash_code = classify_failure(exc=exc, stage="qa").value
        # #264: a hard budget stop lands here; the row still says what was
        # spent and by how much the cap was crossed.
        spent: dict[str, float] = {"budget_overrun_usd": _overrun_of(exc, final_state)}
        try:
            spent["total_cost_usd"] = await resolve_job_total_cost(getattr(self, "_traces", None), job_id, 0.0)
        except Exception:
            logger.warning("qa_crash_cost_resolve_failed", job_id=job_id, exc_info=True)
        await _fail_the_run(
            self,
            job_id,
            error_message=str(exc),
            error_code=crash_code,
            finished_at=datetime.now(UTC),
            before_start=not marked_running,
            **spent,
        )
        await self._cleanup_sandbox(final_state, job_id)
        from embry0.orchestration.checkpoint import purge_thread as _purge

        try:
            await _purge(self._database_url, job_id)
        except Exception:
            logger.warning("checkpoint_purge_on_qa_error_failed", job_id=job_id, exc_info=True)
    finally:
        if trace_id_bound:
            try:
                cv.unbind_contextvars("trace_id")
            except Exception:
                logger.warning("trace_id_unbind_failed", job_id=job_id, exc_info=True)
