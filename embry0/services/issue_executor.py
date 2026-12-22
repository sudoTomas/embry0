"""Issue executor — creates jobs from issues and runs the workflow pipeline."""

from __future__ import annotations

import asyncio
import contextlib
from dataclasses import replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import structlog

from embry0.execution import events

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Coroutine, Mapping

    from embry0.api.events.bus import EventBus
    from embry0.metrics import LoopMetrics
    from embry0.orchestration.budget_gate import DispatchDecision
    from embry0.services.areas_store import AreasStore
    from embry0.settings.store import SettingsStore
    from embry0.storage.repositories.environment import EnvironmentRepository
    from embry0.storage.repositories.repo_areas_proposals import RepoAreasProposalsRepository
    from embry0.storage.repositories.repo_preferences import RepoPreferencesRepository

import embry0.services._executor_outcomes as _executor_outcomes
import embry0.services._executor_run as _executor_run
from embry0.audit.actions import AuditAction
from embry0.audit.helpers import emit_audit
from embry0.orchestration import dispatch_actors
from embry0.orchestration.restart import ExecutorDraining, ShutdownInterrupt
from embry0.orchestration.run_slots import RunSlot, RunSlots
from embry0.safety.error_codes import ErrorCode
from embry0.services._cost import resolve_job_total_cost
from embry0.services._executor_outcomes import _fold_auto_answers_into_context
from embry0.services.account_waits import CONFIG_KEY as ACCOUNT_WAIT_CONFIG_KEY
from embry0.services.account_waits import (
    LOCAL_BUSY,
    MAX_REENROLL_RETRIES,
    REENROLL_RETRY,
    AccountWait,
    JobParked,
    WaitPolicy,
)
from embry0.services.healing.recorder import record_case_event
from embry0.services.run_with import RunWith, apply_run_with, models_with
from embry0.settings.sections.account_wait import ACCOUNT_WAIT
from embry0.storage.database import DatabasePool
from embry0.storage.repositories.issues import IssuesRepository
from embry0.storage.repositories.jobs import JobsRepository, StatusTransitionConflict
from embry0.storage.repositories.repos import UnregisteredRepoError
from embry0.storage.repositories.sandbox_profiles import SandboxProfilesRepository
from embry0.storage.repositories.traces import TracesRepository
from embry0.trackers import github_number_of
from embry0.workflows.issue_to_pr.graph import IssueToprWorkflow
from embry0.workflows.onboard.graph import OnboardWorkflow
from embry0.workflows.pr_review.graph import PrReviewWorkflow
from embry0.workflows.qa.graph import QAWorkflow
from embry0.workflows.registry import WorkflowRegistry

logger = structlog.get_logger(__name__)

#: Issue statuses no job goes on from: a person closed or cancelled the issue (#518).
ENDED_ISSUE_STATUSES = frozenset({"closed", "cancelled"})

__all__ = ["IssueExecutor", "_fold_auto_answers_into_context"]


class IssueExecutor:
    """Orchestrates triage and pipeline execution for issues."""

    def __init__(
        self,
        issues_repo: IssuesRepository,
        jobs_repo: JobsRepository,
        traces_repo: TracesRepository,
        workflow_registry: WorkflowRegistry,
        database_url: str,
        audit_log_path: Any = None,
        db: DatabasePool | None = None,
        inputs_repo: Any = None,
        config: Any = None,
        sandbox_manager: Any = None,
        agent_runner: Any = None,
        proxy_manager: Any = None,
        event_bus: EventBus | None = None,
        env_repo: EnvironmentRepository | None = None,
        repo_preferences_repo: RepoPreferencesRepository | None = None,
        # #167: forge lookup (repos.forge) so clone/enroll/MR routing
        # can tell GitHub from GitLab. None in tests → github.
        repos_repo: Any = None,
        secrets_provider: Any = None,  # FernetSecretsProvider; injected at startup
        qa_minio: Any = None,  # QAMinioClient (internal endpoint) — boot screenshots, deliverables
        qa_minio_sandbox: Any = None,  # QAMinioClient (sandbox-facing) — used by acquire_sandbox_node
        qa_token_registry: Any = None,  # SandboxTokenRegistry — used by acquire_sandbox + release_sandbox
        profiles_repo: SandboxProfilesRepository | None = None,  # SandboxProfilesRepository — QA + onboarding sandboxes
        agent_sessions_repo: Any = None,  # AgentSessionsRepository — Plan C resume
        # Phase-A wiring: cache layers + dashboard reporting
        qa_app_results_repo: Any = None,
        qa_image_tags_repo: Any = None,
        qa_base_digest_resolver: Any = None,
        qa_volume_state_repo: Any = None,
        qa_shared_volume_manager: Any = None,
        # Phase 5C: in-process QA event bus for SSE liveness. None in tests
        # / legacy callers; emit_result_node + qa_orchestrator_node no-op
        # when absent.
        qa_event_bus: Any = None,
        # Phase 5D: affected-set / dep-graph snapshot persistence. None in
        # tests / legacy callers; qa_orchestrator_node no-ops when absent.
        qa_run_metadata_repo: Any = None,
        github_token: str | None = None,
        github_comment_channel: Any = None,
        # Native Telegram question channel (reply-to-answer). None when the
        # bot token/chat are unconfigured, in tests, and in legacy callers.
        telegram_channel: Any = None,
        # Slack incoming-webhook question channel (outbound only). The URL is
        # read per send; None in tests and legacy callers.
        slack_channel: Any = None,
        # #163 (née EMB-47): TrackerCommentChannel per tracker name, for
        # write-back (questions trail / terminal outcome) on the issue's
        # originating tracker. None/empty in tests / legacy callers.
        tracker_channels: dict[str, Any] | None = None,
        # RAV-1052: outbound WebhookNotifier for job.completed/job.failed and
        # agent.question events. None in tests / legacy callers.
        webhook_notifier: Any = None,
        # #246: pre-dispatch daily/monthly cap + per-author rate limit.
        # Lazily built from the settings store when absent; injected in tests.
        budget_gate: Any = None,
        # BudgetPolicy: the `budget` section the gate and every run read
        # their caps through, one snapshot per check, the old readers for a
        # key not imported yet. Built over the store when absent.
        budget_policy: Any = None,
        # #278: CaseRecorder — reports job links and PRs to the healing-case
        # ledger, fail-open. None in tests / legacy callers.
        case_recorder: Any = None,
        # Credential registry (CredentialResolver). None in tests / legacy
        # callers: every forge token read then falls back to the env lookup.
        credential_resolver: Any = None,
        # CredentialsRepository: stamps the job's credential_uses rows when it
        # ends. None in tests / legacy callers: the ledger is left open.
        credentials_repo: Any = None,
        # CredentialHealth: quarantines the LLM account behind a provider
        # failure. None in tests / legacy callers: the job still finishes.
        credential_health: Any = None,
        # LoopMetrics: counts job events that could not be persisted. None in
        # tests / legacy callers: the failure is still logged.
        metrics: LoopMetrics | None = None,
        # SettingsStore: the settings document a coding job reads its
        # done_when and salvage sections from when it starts (#182). None in
        # tests / legacy callers: every job runs on the sections' defaults.
        settings: SettingsStore | None = None,
        # AreasStore (spec 2026-11-10): each repository's areas, which the
        # pull requests it opens are labelled with. None in tests / legacy
        # callers: they open their PRs without an area. Production passes it
        # (tests/unit/api/test_areas_wiring.py).
        areas: AreasStore | None = None,
        # RepoAreasProposalsRepository: where a map of a repository's areas
        # waits for a person. None in tests / legacy callers: a map's result
        # is logged and dropped.
        areas_proposals: RepoAreasProposalsRepository | None = None,
        # VerificationRunEngine (spec 2026-12-10): the graph's verification_run node runs a job's runs through it,
        # and a job's cancel stops them. None in tests / legacy callers: a job whose section has a command then
        # ends each run without a verdict, never as a pass. Production passes it
        # (tests/unit/api/test_verification_runs_wiring.py).
        verification_runs: Any = None,
    ) -> None:
        self._metrics = metrics
        self._verification_runs = verification_runs
        self._settings = settings
        self._case_recorder = case_recorder
        self._credential_resolver = credential_resolver
        # Where the PRs it opens read a monorepo's areas (spec 2026-10-25, kept in embry0 since 2026-11-10).
        self._areas = areas
        self._areas_proposals = areas_proposals
        self._credentials_repo = credentials_repo
        self._credential_health = credential_health
        self._tracker_channels = tracker_channels or {}
        self._issues = issues_repo
        self._jobs = jobs_repo
        self._traces = traces_repo
        self._registry = workflow_registry
        self._database_url = database_url
        self._audit_log_path = audit_log_path
        self._db = db
        self._inputs = inputs_repo
        self._config = config
        self._sandbox = sandbox_manager
        self._agent_runner = agent_runner
        self._proxy = proxy_manager
        self._event_bus = event_bus
        self._env_repo = env_repo
        self._repo_prefs = repo_preferences_repo
        self._repos = repos_repo
        self._secrets_provider = secrets_provider
        self._qa_minio = qa_minio
        self._qa_minio_sandbox = qa_minio_sandbox
        self._qa_token_registry = qa_token_registry
        self._profiles_repo = profiles_repo
        self._agent_sessions_repo = agent_sessions_repo
        # Phase-A wiring: cache layers + dashboard reporting
        self._qa_app_results_repo = qa_app_results_repo
        self._qa_image_tags_repo = qa_image_tags_repo
        # Set post-construction in api/app.py once docker exists, like
        # _qa_shared_volume_manager. None -> selection skips the check.
        self._qa_base_digest_resolver = qa_base_digest_resolver
        self._qa_volume_state_repo = qa_volume_state_repo
        self._qa_shared_volume_manager = qa_shared_volume_manager
        # Phase 5C: SSE liveness pub/sub. May be None in tests or when the
        # FastAPI lifespan didn't run (e.g. unit tests that build IssueExecutor
        # directly). The QA workflow nodes treat absence as no-op.
        self._qa_event_bus = qa_event_bus
        # Phase 5D: affected-set persistence repo. May be None in tests; the
        # QA orchestrator node treats absence as no-op.
        self._qa_run_metadata_repo = qa_run_metadata_repo
        self._github_token = github_token
        self._github_comment_channel = github_comment_channel
        self._telegram_channel = telegram_channel
        self._slack_channel = slack_channel
        self._webhook_notifier = webhook_notifier
        self._budget_gate = budget_gate
        self._budget = budget_policy
        self._background_tasks: set[asyncio.Task[Any]] = set()
        self._tasks_by_job: dict[str, asyncio.Task[Any]] = {}
        # #583: MAX_RUNNING_JOBS. A test double for config has no int here,
        # and reads as no cap.
        limit = getattr(config, "max_running_jobs", 0)
        self._run_slots = RunSlots(limit if isinstance(limit, int) and not isinstance(limit, bool) else 0)
        # #307: set by drain() at shutdown. No job starts once it is set, and
        # a running job stops at its next node boundary.
        self._draining = False
        # Jobs whose runner is past its run slot and doing work; the others
        # tracked in _tasks_by_job are waiting to start.
        self._started_jobs: set[str] = set()

    @property
    def draining(self) -> bool:
        return getattr(self, "_draining", False)

    def _settings_store(self) -> Any:
        """The settings store this executor reads: the one it was given, else one over its database, built once.
        None without a DB (unit tests, legacy callers)."""
        store = getattr(self, "_settings", None)
        db = getattr(self, "_db", None)
        if store is None and db is not None:
            store = getattr(self, "_own_settings", None)
            if store is None:
                from embry0.settings.store import SettingsStore

                store = self._own_settings = SettingsStore(db)
        return store

    def _budget_policy(self) -> Any:
        """The budget policy: the app's, else one over the settings document the executor was given, or one
        over the shared pool, built once. None without a DB (unit tests, legacy callers), as the gate needs
        one to count the spend: the dispatch guard then treats every job as within budget."""
        policy = getattr(self, "_budget", None)
        if policy is not None:
            return policy
        db = getattr(self, "_db", None)
        if db is None:
            return None
        store = getattr(self, "_settings", None)
        if store is None:
            from embry0.settings.store import SettingsStore

            store = SettingsStore(db)
        from embry0.services.budget_policy import BudgetPolicy

        self._budget = BudgetPolicy(store, getattr(self, "_config", None), retry_seconds=None)
        return self._budget

    def _get_budget_gate(self) -> Any:
        """The dispatch-time BudgetGate, reading the `budget` section through the budget policy on every
        check, built on first use by :func:`~embry0.orchestration.budget_gate.build_budget_gate`. None when
        there is no DB (unit tests, legacy callers) — the dispatch guard then treats every job as within
        budget."""
        gate = getattr(self, "_budget_gate", None)
        if gate is not None:
            return gate
        policy = self._budget_policy()
        if policy is None:
            return None
        from embry0.orchestration.budget_gate import build_budget_gate

        self._budget_gate = build_budget_gate(policy)
        return self._budget_gate

    async def dispatch_refusal(self, *, actor: str | None = None) -> DispatchDecision | None:
        """The gate's refusal for a job dispatched right now, or None.

        The authoritative check still runs in the background runner
        (``_refuse_if_over_budget``), where a refusal becomes a failed job.
        Label triggers ask first (#284): a ticket that cannot run today should
        be told so once, not collect a failed job on every attempt.
        """
        gate = self._get_budget_gate()
        if gate is None:
            return None
        decision: DispatchDecision = await gate.check(actor=actor)
        return None if decision.allowed else decision

    async def _emit_audit(self, db: Any, action: AuditAction, **kwargs: Any) -> None:
        """Late-bound ``emit_audit`` — mixin methods call through here so test
        patches on ``embry0.services.issue_executor.emit_audit`` reach them."""
        await emit_audit(db, action, **kwargs)

    def _select_workflow(self, pipeline: str) -> Any:
        """Pick the workflow class based on the pipeline name.

        Unknown pipeline names fall back to the default issue-to-pr workflow
        for backwards compatibility with callers that pass arbitrary template
        ids in the ``pipeline_template`` column.
        """
        if pipeline == "qa":
            return QAWorkflow()
        if pipeline == "onboard":
            return OnboardWorkflow()
        if pipeline == "pr-review":
            return PrReviewWorkflow()
        return IssueToprWorkflow()

    def _build_graph_config(
        self,
        job_id: str,
        *,
        llm_providers: tuple[str, ...] = (),
        llm_credential_kinds: dict[str, str] | None = None,
        model_fallbacks: dict[str, dict[str, Any]] | None = None,
        account_waits: bool = False,
        account_wait: WaitPolicy | None = None,
    ) -> dict[str, Any]:
        """Build the graph config dict for LangGraph execution.

        ``account_waits``: an agent run may park the job to wait for a spent
        account (spec 2026-10-25), because the pipeline's graph resumes from
        its checkpoint. False for the pipelines that cannot (qa, onboard,
        pr-review): their runs leave the wait for a point of the pipeline's own.
        ``account_wait``: whether the job may wait at all and how long, its own
        ``account_wait`` values and what it has waited (the defaults and
        nothing waited when not given).
        """
        # Read OAuth token so the resolver can validate credentials before
        # dispatching to the sandbox. The sandbox also injects it independently
        # via SandboxManager.create(), but the resolver checks it up-front.
        oauth_token = ""
        api_key = ""
        if self._config:
            api_key = getattr(self._config, "anthropic_api_key", "") or ""
        if self._sandbox and hasattr(self._sandbox, "_read_oauth_token"):
            oauth_token = self._sandbox._read_oauth_token() or ""
        credentials = {"api_key": api_key, "oauth_token": oauth_token}

        # Lazy-construct profiles_repo from the shared DB pool when one wasn't
        # injected (covers older test fixtures that don't pass it explicitly).
        profiles_repo: Any = self._profiles_repo
        if profiles_repo is None and self._db is not None:
            profiles_repo = SandboxProfilesRepository(self._db)

        # RAV-601: plan_route needs templates (route resolution) and the jobs
        # repo (job_kind mirror); lazy-constructed like profiles_repo.
        templates_repo: Any = None
        if self._db is not None:
            from embry0.storage.repositories.pipeline_templates import PipelineTemplatesRepository

            templates_repo = PipelineTemplatesRepository(self._db)

        # RAV-1251: DB-backed QA config — read by init_orchestrator_node
        # (resolution + legacy-source import) and write_config_node (onboard).
        qa_configs_repo: Any = None
        if self._db is not None:
            from embry0.storage.repositories.repo_qa_configs import RepoQAConfigsRepository
            from embry0.workflows.verification_runs.config import registration_guard

            # The onboard pipeline stores the QA config it drafts: never one of a verify repository (spec 2026-12-10,
            # section 17; tests/unit/api/test_verification_runs_wiring.py).
            qa_configs_repo = RepoQAConfigsRepository(self._db, refuse=registration_guard(self._settings_store))

        # #298/#299: the verify node stores its result here.
        job_verifications_repo: Any = None
        if self._db is not None:
            from embry0.storage.repositories.job_verifications import JobVerificationsRepository

            job_verifications_repo = JobVerificationsRepository(self._db)

        # #30: the pr-review nodes record outcomes and find the previous review here.
        pr_reviews_repo: Any = None
        if self._db is not None:
            from embry0.storage.repositories.pr_reviews import PrReviewsRepository

            pr_reviews_repo = PrReviewsRepository(self._db)

        return {
            # The stop for a graph that loops without reaching END
            # (ERR_GRAPH_RECURSION). LangGraph's default was 25 up to 1.0.5,
            # then 10000, and is 10007 since 1.1.4: without this key a
            # looping graph would run on until its budget ran out. Every run
            # and every resume takes its config from here, and a subgraph
            # invoked inside a node inherits the limit. 25 is the value
            # every job ran under before LangGraph 1.x (#498).
            "recursion_limit": 25,
            "configurable": {
                "thread_id": job_id,
                "job_id": job_id,
                "agent_runner": self._agent_runner,
                "sandbox_manager": self._sandbox,
                "proxy_manager": self._proxy,
                # #268: the container runtime the sandboxes run on, and its
                # CLI client for the in-sandbox commands not behind it yet.
                "runtime": self._sandbox.runtime if self._sandbox else None,
                "docker": self._sandbox.runtime.client if self._sandbox else None,
                "issues_repo": self._issues,
                "inputs_repo": self._inputs,
                # getattr: several unit tests build the executor via __new__
                # and set only the attributes their path touches.
                "jobs_repo": getattr(self, "_jobs", None),
                "pipeline_templates_repo": templates_repo,
                "qa_configs_repo": qa_configs_repo,
                "job_verifications_repo": job_verifications_repo,
                # Spec 2026-12-10: the verification-run engine (getattr: tests build the executor via __new__).
                "verification_runs": getattr(self, "_verification_runs", None),
                "pr_reviews_repo": pr_reviews_repo,
                "db": self._db,
                # load_budget_settings reads the job's cap through it at every
                # check (the `budget` section, the old readers for a key not
                # imported yet).
                "budget_policy": self._budget_policy(),
                # The settings document the application reads (local_models when a run takes a slot); None, a
                # store over "db" is read instead.
                "settings_store": getattr(self, "_settings", None),
                "repo_preferences_repo": self._repo_prefs,
                # getattr: unit tests build the executor via __new__ and set
                # only what their path touches (same reason as _github_token).
                "repos_repo": getattr(self, "_repos", None),
                # #459: a "merge as is" opens its change request inside the graph (deliver_as_is_node), so a
                # refusal goes back to the pause instead of ending the job without one.
                "deliver_as_is": self._deliver_as_is,
                "credential_resolver": getattr(self, "_credential_resolver", None),
                "traces_repo": self._traces,
                # #694: a run cancelled mid-exec counts its trace's close here.
                "loop_metrics": getattr(self, "_metrics", None),
                "credentials": credentials,
                # Provider names and kinds only. Secrets stay in the resolver.
                "llm_providers": tuple(llm_providers),
                "llm_credential_kinds": dict(llm_credential_kinds or {}),
                # Provider fallback (spec 2026-10-25): the model each paused
                # provider's agents run on instead, planned by the pre-check
                # of this run. Empty: every agent runs its own model.
                "model_fallbacks": dict(model_fallbacks or {}),
                # Spent account waits (spec 2026-10-25): whether a run may park
                # the job, and the account health that quarantines a spent
                # account the moment a run finds it.
                "account_waits": account_waits,
                ACCOUNT_WAIT_CONFIG_KEY: account_wait
                if account_wait is not None
                else WaitPolicy(ACCOUNT_WAIT.defaults()),
                "credential_health": getattr(self, "_credential_health", None),
                # Workspace-init strategies read allowlist/bounds off the app
                # config (RAV-600).
                "embry0_config": self._config,
                # QA-specific deps. Read by the QA orchestrator and sub-task
                # nodes (embry0.workflows.qa.orchestrator, .subtask_nodes);
                # harmless for non-QA workflows because they never look these
                # keys up.
                "qa_minio": self._qa_minio,
                "qa_minio_sandbox": self._qa_minio_sandbox,
                "qa_token_registry": self._qa_token_registry,
                "profiles_repo": profiles_repo,
                "agent_sessions_repo": self._agent_sessions_repo,
                # Phase-A wiring: cache layers + dashboard reporting.
                # Read by:
                #   init_orchestrator_node (qa_shared_volume_manager,
                #     qa_volume_state_repo)
                #   qa_orchestrator_node (qa_image_tags_repo,
                #     qa_app_results_repo)
                #   qa_report_node (github_token)
                "qa_app_results_repo": self._qa_app_results_repo,
                "qa_image_tags_repo": self._qa_image_tags_repo,
                # #334: shared so both prebaked-image lookups in a job reuse
                # one cache instead of re-pulling the base image.
                "qa_base_digest_resolver": getattr(self, "_qa_base_digest_resolver", None),
                "qa_volume_state_repo": self._qa_volume_state_repo,
                "qa_shared_volume_manager": self._qa_shared_volume_manager,
                # Phase 5C: SSE liveness — read by emit_result_node and
                # qa_orchestrator_node. Absent in unit tests and legacy paths.
                "qa_event_bus": self._qa_event_bus,
                # Phase 5D: affected-set persistence — read by qa_orchestrator_node
                # to upsert qa_run_metadata after the apps decision is final.
                "qa_run_metadata_repo": self._qa_run_metadata_repo,
                "github_token": self._github_token,
            },
        }

    async def unregistered_repo_refusal(self, repo: str) -> str | None:
        """Why ``repo`` must not be dispatched to, or None when it may be (#360).

        A repo with no ``repos`` row — under any spelling ``REPO_RENAMES``
        gives it — has no QA config, no env vars and no secrets in embry0, so
        a job against it looks healthy for minutes and then fails at QA, or
        runs without the environment it needs. That holds whatever
        ``DEFAULT_FORGE`` says: the default forge only answers *where to
        clone*, never *whether embry0 knows the repo*.

        None as well when there is nothing to judge — no registry wired (unit
        graphs), no repo on the issue — or the registry cannot answer (logged;
        a database that is down fails the job's own writes anyway).
        """
        repos = getattr(self, "_repos", None)  # executors built bare in unit tests carry none
        if repos is None or not repo:
            return None
        try:
            if await repos.registered_as(repo) is not None:
                return None
        except Exception:
            logger.warning("repo_registration_lookup_failed", repo=repo, exc_info=True)
            return None
        return (
            f"{ErrorCode.REPO_UNREGISTERED}: repo {repo!r} is not registered in embry0, so it has no QA config, "
            "env vars or secrets here. Register it (POST /api/v1/repos or the MCP repo_register tool), or fix "
            "the tracker's repo mapping if it names the wrong or an old repo."
        )

    async def execute(
        self,
        issue_id: str,
        additional_context: str = "",
        agent_models: dict[str, str] | None = None,
        dispatched_by: str | None = None,
        run_with: RunWith | None = None,
    ) -> str:
        """Create a job for the issue and execute the workflow in the background.

        Returns the job_id. The workflow runs asynchronously.
        ``additional_context`` is threaded into ``initial_state`` so the triage
        agent can see prior Q&A answers (e.g. from an auto-answerable retriage).
        ``agent_models`` is a per-agent model override (EMB-47 label-driven
        dispatch), persisted as ``pipeline_config.agent_models_override`` — the
        same key POST /jobs stores and ``_run_workflow`` surfaces on state.
        ``dispatched_by`` is the actor that asked (webhook sender / API
        principal); it lands on the job row and is what the dispatch rate
        limit buckets on. None for orchestrator-initiated runs such as
        triage's sub-issues, which are then exempt from that limit (#246).
        ``run_with`` is the model and key a person chose for the job
        (embry0/services/run_with.py).
        """
        import uuid

        issue = await self._issues.get(issue_id)
        if not issue:
            raise ValueError(f"Issue {issue_id} not found")

        # Concurrency guard: reject if a job is already active for this issue
        active_jobs, _ = await self._jobs.list_all(issue_id=issue_id, limit=10, offset=0)
        active_statuses = {"pending", "running", "awaiting_input", "paused"}
        for existing_job in active_jobs:
            if existing_job["status"] in active_statuses:
                raise ValueError(
                    f"Issue {issue_id} already has an active job: "
                    f"{existing_job['job_id']} (status={existing_job['status']})"
                )

        # #360: every dispatch ends here, so this is the one refusal for all of
        # them. The callers return the issue to `open`; the Linear path asks
        # unregistered_repo_refusal() itself first, to tell the ticket why.
        refusal = await self.unregistered_repo_refusal(str(issue.get("repo") or ""))
        if refusal is not None:
            logger.warning("issue_dispatch_refused_unregistered_repo", issue_id=issue_id, repo=issue.get("repo"))
            raise UnregisteredRepoError(refusal)

        task_text = issue["title"]
        if issue.get("body"):
            task_text += "\n\n" + issue["body"]

        trace_id = f"trc-{uuid.uuid4().hex[:12]}"

        job_id = await self._jobs.create(
            repo=issue.get("repo") or "unknown/unknown",
            task=task_text,
            issue_number=github_number_of(issue),
            issue_id=issue_id,
            trace_id=trace_id,
            pipeline_config=apply_run_with(
                {"agent_models_override": dict(agent_models)} if agent_models else None, run_with
            ),
            dispatched_by=dispatched_by,
        )

        await emit_audit(
            self._db,
            "issue.job_created",
            actor="system",
            details={"job_id": job_id, "issue_id": issue_id},
            audit_log_path=self._audit_log_path,
            issue_id=issue_id,
        )

        logger.info("issue_job_created", issue_id=issue_id, job_id=job_id)

        # #278: every dispatch ends here — tracker webhooks, the Linear
        # reconciler, a dashboard retry, an auto-answered re-triage — so this
        # is where a job is linked to its healing case (which accepts it).
        # CaseRecorder handles its own failures; the try is for the boundary
        # itself, which is an injected, untyped collaborator. A dispatch is
        # never lost to its own bookkeeping.
        await record_case_event(self, "job_dispatched", issue, job_id, log_ids={"issue_id": issue_id, "job_id": job_id})

        self._track_task(
            self._run_workflow(issue_id, job_id, issue, additional_context=additional_context),
            kind="workflow_execute",
            job_id=job_id,
            issue_id=issue_id,
            launch={"runner": "workflow", "issue_id": issue_id, "additional_context": additional_context},
        )

        return job_id

    def submit_job(
        self,
        job_id: str,
        *,
        repo: str | None,
        title: str,
        body: str = "",
        github_number: int | None = None,
        additional_context: str = "",
        kind: str = "workflow_execute",
    ) -> asyncio.Task[Any]:
        """Dispatch the issue-to-pr workflow for an existing issue-less job row.

        Public entry point for callers that create their own job row (direct
        POST /jobs, the log watcher, PR-comment dispatch) — builds the
        synthetic issue the workflow expects and runs it as a tracked
        background task. ``kind`` tags the task for failure logging.
        """
        synthetic_issue = {
            "repo": repo,
            "title": title,
            "body": body,
            # Tracker-shaped so github_number_of() reads it like a real row.
            "tracker": "github" if github_number is not None else None,
            "tracker_key": str(github_number) if github_number is not None else None,
        }
        return self._track_task(
            self._run_workflow(None, job_id, synthetic_issue, additional_context=additional_context),
            kind=kind,
            job_id=job_id,
            launch={
                "runner": "workflow",
                "issue_id": None,
                "issue": synthetic_issue,
                "additional_context": additional_context,
                "kind": kind,
            },
        )

    async def paused_state(self, job_id: str, pipeline: str = "") -> dict[str, Any] | None:
        """A paused job's state as its graph reads it back, the node it paused in included when it resumes: what
        the job saved at its pause, over its channels' defaults. None when the job saved none. ``pipeline`` is the
        job's ``pipeline_template``, which picks its workflow as a run does."""
        from psycopg.errors import UndefinedTable

        from embry0.orchestration.checkpoint import checkpointer_context

        # Read only: an API request never sets up the saver's tables. Before any job has run there are none, and
        # so no saved state.
        try:
            async with checkpointer_context(self._database_url, setup=False) as saver:
                graph = self._select_workflow(pipeline).compile(config={"checkpointer": saver})
                snapshot = await graph.aget_state({"configurable": {"thread_id": job_id}})
        except UndefinedTable:
            return None
        values = getattr(snapshot, "values", None)
        return dict(values) if values else None

    def schedule_resume(
        self,
        issue_id: str | None,
        job_id: str,
        answers: Any,
        *,
        kind: str,
        claimed: str | None = None,
        claimed_issue: str | None = None,
    ) -> asyncio.Task[Any]:
        """Dispatch ``resume(...)`` as a tracked background task.

        ``claimed``: the caller already took the job for this resume, so it
        reads ``running``; the status it took it from (``paused``,
        ``JobsRepository.claim_pause``, #470; ``awaiting_input``,
        :meth:`resume_answered`, #499). ``claimed_issue``: the status the
        caller took the job's issue from (``awaiting_input``,
        ``IssuesRepository.claim_answered``), so a resume that cannot run puts
        it back there.

        Public wrapper so API routes never touch ``_track_task`` directly.
        ``issue_id`` is None for issue-less jobs (resume tolerates it).

        Raises ExecutorDraining while the orchestrator shuts down (#307): the
        answers would be lost with the process, so the caller must say so.
        """
        if self.draining:
            raise ExecutorDraining(f"embry0 is shutting down; resume job {job_id} once it is back")
        return self._track_task(
            self.resume(issue_id, job_id, answers, claimed=claimed, claimed_issue=claimed_issue),
            kind=kind,
            job_id=job_id,
            issue_id=issue_id,
            # resume() takes its slot itself, once the job reads `running`.
            run_slot=False,
        )

    async def resume_answered(
        self, issue_id: str | None, job_id: str, answers: Any, *, kind: str, issue_taken: bool = False
    ) -> bool:
        """Resume a job whose questions are all answered, once: False when another answer already took it (#499).

        The issue is taken first when it waits for answers
        (``IssuesRepository.claim_answered``; ``issue_taken`` when the caller
        already took it), then the job, ``awaiting_input`` to ``running`` in one
        statement (``JobsRepository.claim_answer_wait``). So of two answers, or
        an answer and an inbound reply, that each find no blocking question
        left, only one schedules the resume, and no path that finds the job
        taken goes on to start a fresh run. Raises ExecutorDraining while the
        orchestrator shuts down, with the job and the issue given back to their
        wait.
        """
        if self.draining:
            raise ExecutorDraining(f"embry0 is shutting down; resume job {job_id} once it is back")
        took_issue = False
        if issue_id and not issue_taken:
            issue = await self._issues.get(issue_id)
            if (issue or {}).get("status") in ENDED_ISSUE_STATUSES:
                # #518: nothing may go on with a job whose issue was closed while it waited; its wait ends.
                await self._end_wait({"job_id": job_id, "status": "awaiting_input"}, str((issue or {}).get("status")))
                return False
            if (issue or {}).get("status") == "awaiting_input":
                if not await self._issues.claim_answered(issue_id):
                    logger.info("resume_answered_taken", job_id=job_id, issue_id=issue_id, kind=kind)
                    return False
                took_issue = True
        if not await self._jobs.claim_answer_wait(job_id):
            logger.info("resume_answered_taken", job_id=job_id, kind=kind)
            if took_issue:
                await self._issues.update(issue_id, status="awaiting_input")
            return False
        issue_was = "awaiting_input" if issue_taken or took_issue else None
        try:
            self.schedule_resume(
                issue_id, job_id, answers, kind=kind, claimed="awaiting_input", claimed_issue=issue_was
            )
        except ExecutorDraining:
            await self._jobs.update(job_id, status="awaiting_input")
            if took_issue:
                await self._issues.update(issue_id, status="awaiting_input")
            raise
        return True

    async def _end_wait(self, job: Mapping[str, Any], issue_status: str) -> bool:
        """Cancel a waiting job whose issue is closed or cancelled (#518, #521); False when it no longer waits.

        A job waiting for answers, or paused (at its retries, for a person's
        choice, or parked for its LLM account): nothing may go on with it once
        its issue ended. The job is taken first (``claim_answer_wait``,
        ``claim_pause`` or ``claim_account_wait``, one winner), so a job an
        answer or a person is already resuming is left alone, and two callers
        cancel it once.
        """
        job_id, status = str(job["job_id"]), str(job.get("status") or "")
        if status == "awaiting_input":
            taken, gave_back = await self._jobs.claim_answer_wait(job_id), "awaiting_input"
            why = "while it waited for answers, so embry0 did not resume it"
        elif status == "paused":
            if job.get("account_wait"):
                taken = await self._jobs.claim_account_wait(job_id)
            else:
                taken = await self._jobs.claim_pause(job_id)
            gave_back, why = "paused", "while it was paused, so it cannot go on"
        else:
            return False
        if not taken:
            return False
        logger.info("wait_ended_for_its_issue", job_id=job_id, job_status=status, issue_status=issue_status)
        try:
            await self.cancel_job(job_id, reason=f"Its issue was {issue_status} {why}.")
        except Exception:
            # Never leave it taken with nothing running: it waits again, for the next close, answer or boot.
            with contextlib.suppress(Exception):
                if gave_back == "paused":
                    await self._jobs.update(job_id, status="paused")
                else:
                    await self._jobs.update(job_id, status="awaiting_input")
            raise
        return True

    async def end_waits(self, issue_id: str, *, may_end: Callable[[Mapping[str, Any]], Awaitable[bool]]) -> list[str]:
        """Cancel the waiting jobs of a closed or cancelled issue (#518, #521): nothing will go on with them.

        The jobs that wait for answers and the paused ones, each only when
        ``may_end`` says whoever closed the issue may stop it (the job rule,
        ``embry0.services.answer_rule``); one it may not is left to its own
        people. Called when a tracker, or a person through embry0, closes the
        issue. Returns the jobs cancelled.
        """
        issue = await self._issues.get(issue_id)
        status = str((issue or {}).get("status") or "")
        if status not in ENDED_ISSUE_STATUSES:
            return []
        jobs_list, _ = await self._jobs.list_all(issue_id=issue_id, limit=10, offset=0)
        ended = []
        for job in jobs_list:
            if str(job.get("status") or "") not in ("awaiting_input", "paused"):
                continue
            if await may_end(job) and await self._end_wait(job, status):
                ended.append(str(job["job_id"]))
        return ended

    async def _issue_back_to_open(self, issue_id: str | None) -> None:
        """Put a job's issue back to ``open`` once the job ended, unless the issue is closed or cancelled (#518)."""
        if not issue_id:
            return
        issue = await self._issues.get(issue_id)
        if (issue or {}).get("status") in ENDED_ISSUE_STATUSES:
            logger.info("issue_left_as_ended", issue_id=issue_id, status=(issue or {}).get("status"))
            return
        await self._issues.update(issue_id, status="open")

    async def resume_answered_waits(self) -> list[str]:
        """At boot: resume each job still awaiting input whose blocking questions are all answered (#499).

        An answer recorded just before a drain refused its resume leaves the
        job waiting with no question left, which no answer can resume any
        more. Each such job goes on as its last answer would have resumed it:
        through its issue when that waits too (the issue's questions, and the
        issue taken first), else on its own (its own questions). Returns the
        jobs resumed; one that fails is logged and left for the next boot.
        """
        from embry0.services.answer_recorder import answers_context

        if self._inputs is None:
            return []
        waiting: list[dict[str, Any]] = []
        offset = 0
        while True:
            page, total = await self._jobs.list_all(status="awaiting_input", limit=200, offset=offset)
            waiting += page
            offset += len(page)
            if not page or offset >= total:
                break
        resumed: list[str] = []
        for job in waiting:
            job_id, issue_id = str(job["job_id"]), job.get("issue_id")
            try:
                if await self._inputs.count_pending_blocking_for_job(job_id) > 0:
                    continue
                issue = await self._issues.get(issue_id) if issue_id else None
                if issue_id and (issue or {}).get("status") == "awaiting_input":
                    issue_id = str(issue_id)
                    if await self._inputs.count_pending_blocking(issue_id) > 0:
                        continue
                    if not await self._issues.claim_answered(issue_id):
                        continue
                    went_on = False
                    try:
                        context = answers_context(await self._inputs.list_all_answered(issue_id))
                        went_on = await self.resume_answered(
                            issue_id, job_id, context, kind="resume_answered_at_boot", issue_taken=True
                        )
                    finally:
                        if not went_on:
                            await self._issues.update(issue_id, status="awaiting_input")
                else:
                    context = answers_context(await self._inputs.list_all_answered_for_job(job_id))
                    went_on = await self.resume_answered(issue_id, job_id, context, kind="resume_answered_at_boot")
                if went_on:
                    resumed.append(job_id)
            except Exception:
                logger.warning("resume_answered_at_boot_failed", job_id=job_id, exc_info=True)
        if resumed:
            logger.info("answered_waits_resumed_at_boot", jobs=resumed)
        return resumed

    async def waiting_job(self, issue_id: str) -> dict[str, Any] | None:
        """The job :meth:`resume_or_execute` resumes for ``issue_id``: its newest job awaiting input, None when none
        is (then it starts a new one)."""
        jobs_list, _ = await self._jobs.list_all(issue_id=issue_id, limit=10, offset=0)
        # list_all orders by created_at DESC: the first is the newest.
        return next((dict(j) for j in jobs_list if j["status"] == "awaiting_input"), None)

    async def resume_or_execute(
        self, issue_id: str, additional_context: str = "", dispatched_by: str | None = None
    ) -> None:
        """Resume the issue's awaiting_input job with ``additional_context``,
        or start a fresh pipeline run when no job is awaiting.

        Used by the answer flow once all blocking inputs are in. The fresh
        path flips the issue to ``triaging`` first and rolls back to ``open``
        if dispatch fails; ``additional_context`` (the accumulated Q&A) is
        threaded into the fresh run so triage sees prior answers.
        """
        # #499: the issue is taken first, awaiting_input to triaging in one statement, the one gate for both
        # the resume and a fresh run: an answer that finds it taken goes on with nothing, even when it then
        # finds the job its rival took no longer waiting.
        if not await self._issues.claim_answered(issue_id):
            logger.info("pipeline_resume_taken", issue_id=issue_id)
            return
        waiting = await self.waiting_job(issue_id)
        if waiting is not None:
            job_id = waiting["job_id"]
            try:
                resumed = await self.resume_answered(
                    issue_id, job_id, additional_context, kind="resume_via_answer", issue_taken=True
                )
            except ExecutorDraining:
                await self._issues.update(issue_id, status="awaiting_input")
                raise
            if resumed:
                logger.info("pipeline_resumed", issue_id=issue_id, job_id=job_id)
            return
        jobs_list, _ = await self._jobs.list_all(issue_id=issue_id, limit=10, offset=0)
        going_on = next((j for j in jobs_list if j["status"] in ("pending", "running", "paused")), None)
        if going_on is not None:
            # #499: an answer on the job's own route took the job while this one took the issue: the job is
            # going on, so there is nothing to start (execute would refuse it and put the issue back to open).
            logger.info("pipeline_resume_job_going_on", issue_id=issue_id, job_id=going_on["job_id"])
            return

        try:
            # #281: the person who gave the last answer asked for this run;
            # a channel that names nobody falls back to the service actor.
            job_id = await self.execute(
                issue_id,
                additional_context=additional_context,
                dispatched_by=dispatched_by or dispatch_actors.ANSWER_RESUME,
            )
            logger.info("pipeline_resumed_fresh", issue_id=issue_id, job_id=job_id)
        except Exception:
            logger.warning("pipeline_resume_failed", issue_id=issue_id, exc_info=True)
            await self._issue_back_to_open(issue_id)

    async def start_job(
        self,
        repo: str,
        branch: str,
        pipeline: str,
        qa_overrides: dict[str, Any] | None = None,
        agent_models: dict[str, str] | None = None,
        dispatched_by: str | None = None,
        run_with: RunWith | None = None,
    ) -> str:
        """Issue-less job entry point — used by ``POST /api/v1/jobs`` for
        standalone pipelines (currently ``pipeline='qa'``).

        Creates a job row, seeds the workflow's initial state, and dispatches
        the configured workflow in the background. Returns the new job id.
        """
        import uuid

        if pipeline != "qa":
            # Today only QA uses this path. Other pipelines still go through
            # JobsRepository.create directly from the API handler.
            raise ValueError(f"start_job does not support pipeline={pipeline!r}")

        qa_overrides = qa_overrides or {}
        agent_models = models_with(agent_models, run_with)
        trace_id = f"trc-{uuid.uuid4().hex[:12]}"

        # Persist a thin job row. The full QA config lives in pipeline_config
        # so the dashboard / list endpoints surface it.
        pipeline_config: dict[str, Any] = {
            "pipeline": "qa",
            "branch": branch,
            "qa": {k: v for k, v in qa_overrides.items() if v is not None},
        }
        # Per-agent model override (JobCreateRequest.agent_models). Same key the
        # issue path stores, so the job row surfaces it identically.
        if agent_models:
            pipeline_config["agent_models_override"] = dict(agent_models)
        # #537: the caller's override, or nothing until the run resolves the
        # profile it uses — never a placeholder that reads like a fact.
        sandbox_profile = qa_overrides.get("sandbox_profile") or None
        # `task` is required on the jobs row; synthesize a human-readable
        # placeholder so the dashboard has something to display.
        task_text = f"QA run on {repo}@{branch}"

        job_id = await self._jobs.create(
            repo=repo,
            task=task_text,
            pipeline_template="qa",
            pipeline_config=apply_run_with(pipeline_config, run_with),
            sandbox_profile=sandbox_profile,
            trace_id=trace_id,
            dispatched_by=dispatched_by,
        )

        # The one row for this job: every path that starts a QA job ends here.
        await emit_audit(
            self._db,
            "qa.job_created",
            actor=dispatched_by or "system",
            details={"job_id": job_id, "repo": repo, "branch": branch},
            audit_log_path=self._audit_log_path,
        )

        logger.info("qa_job_created", job_id=job_id, repo=repo, branch=branch)

        self._track_task(
            self._run_qa_workflow(
                job_id,
                repo=repo,
                branch=branch,
                qa_overrides=qa_overrides,
                agent_models=agent_models,
            ),
            kind="qa_workflow_execute",
            job_id=job_id,
            launch={
                "runner": "qa",
                "repo": repo,
                "branch": branch,
                "qa_overrides": qa_overrides,
                "agent_models": agent_models,
            },
        )

        return job_id

    async def start_onboard_job(
        self,
        repo: str,
        branch: str | None = None,
        skip_smoke: bool = False,
        agent_models: dict[str, str] | None = None,
        dispatched_by: str | None = None,
        proposal_id: str | None = None,
        run_with: RunWith | None = None,
        by_allowlisted_key: bool = False,
    ) -> str:
        """EMB-50: issue-less onboard job — analyze ``repo`` and generate its
        qa.yaml v2 into the external config store. Returns the new job id.

        Without a ``branch`` the job analyzes the repo's base branch (its
        preference, else the forge's default branch, else "main"; #29).
        With ``proposal_id`` (propose mode, ADR 0019) the job stores its
        draft on that setup proposal instead, for a person to apply.
        ``by_allowlisted_key``: a key with a repository allowlist starts it,
        so it stores no draft that turns the shared build cache on, nor
        replaces a setup that has it on; kept in the launch record, so a
        relaunch keeps it."""
        import uuid

        if not branch:
            branch = await _executor_outcomes._repo_base_branch(self, repo, caller="onboard")
        agent_models = models_with(agent_models, run_with)

        trace_id = f"trc-{uuid.uuid4().hex[:12]}"
        pipeline_config: dict[str, Any] = {
            "pipeline": "onboard",
            "branch": branch,
            "skip_smoke": skip_smoke,
        }
        if agent_models:
            pipeline_config["agent_models_override"] = dict(agent_models)
        if proposal_id:
            pipeline_config["proposal_id"] = proposal_id

        job_id = await self._jobs.create(
            repo=repo,
            task=(
                f"Onboard {repo}@{branch}: propose a test setup for review"
                if proposal_id
                else f"Onboard {repo}@{branch} — generate qa.yaml into the config store"
            ),
            pipeline_template="onboard",
            pipeline_config=apply_run_with(pipeline_config, run_with),
            sandbox_profile="slim",
            trace_id=trace_id,
            dispatched_by=dispatched_by,
        )

        await emit_audit(
            self._db,
            "onboard.job_created",
            actor=dispatched_by or "system",
            details={"job_id": job_id, "repo": repo, "branch": branch},
            audit_log_path=self._audit_log_path,
        )
        logger.info("onboard_job_created", job_id=job_id, repo=repo, branch=branch)

        self._track_task(
            self._run_onboard_workflow(
                job_id,
                repo=repo,
                branch=branch,
                skip_smoke=skip_smoke,
                agent_models=agent_models,
                proposal_id=proposal_id,
                by_allowlisted_key=by_allowlisted_key,
            ),
            kind="onboard_workflow_execute",
            job_id=job_id,
            launch={
                "runner": "onboard",
                "repo": repo,
                "branch": branch,
                "skip_smoke": skip_smoke,
                "agent_models": agent_models,
                "proposal_id": proposal_id,
                "by_allowlisted_key": by_allowlisted_key,
            },
        )
        return job_id

    async def start_pr_review_job(self, *, repo: str, review: dict[str, Any], dispatched_by: str) -> str:
        """#30: an issue-less pr-review job; ``review`` is its frozen ``pipeline_config``.

        Called by ``PrReviewDispatcher`` once every gate passed. The job never
        stores ``pr_url``: the pull request is not its own, and merge sync and
        the own-PR gate both read that column.
        """
        import uuid

        number = review.get("number")
        job_id = await self._jobs.create(
            repo=repo,
            task=f"Review {repo}#{number}: {review.get('title') or ''}".rstrip(": "),
            pipeline_template="pr-review",
            pipeline_config=dict(review),
            sandbox_profile=None,
            trace_id=f"trc-{uuid.uuid4().hex[:12]}",
            dispatched_by=dispatched_by,
        )
        await emit_audit(
            self._db,
            "pr_review.job_created",
            actor=dispatched_by or "system",
            details={"job_id": job_id, "repo": repo, "number": number, "trigger": review.get("trigger")},
            audit_log_path=self._audit_log_path,
        )
        logger.info("pr_review_job_created", job_id=job_id, repo=repo, number=number, trigger=review.get("trigger"))
        self._track_task(
            self._run_pr_review_workflow(job_id),
            kind="pr_review_workflow_execute",
            job_id=job_id,
            launch={"runner": "pr-review"},
        )
        return job_id

    def _track_task(
        self,
        coro: Coroutine[Any, Any, Any],
        *,
        kind: str,
        job_id: str,
        issue_id: str | None = None,
        run_slot: bool = True,
        launch: dict[str, Any] | None = None,
    ) -> asyncio.Task[Any]:
        """Create an asyncio.Task from ``coro``, register it, and attach a
        done-callback that logs failures and publishes a ``job_failed`` event.

        With ``run_slot`` the coroutine starts only once it holds a run slot
        (MAX_RUNNING_JOBS, #583) and gives it back when it returns, and never
        while the executor drains (#307). ``launch`` is recorded on the job
        row first, so a restart can start the job again (``relaunch``).

        Centralizes the former 3x duplication of create_task + set.add +
        add_done_callback(set.discard). The callback:

        - Removes the task from ``_background_tasks`` (idempotent).
        - On CancelledError: silent (normal shutdown path).
        - On any other exception: logs ``background_task_failed`` with the
          kind/job_id/issue_id context, and broadcasts a ``job_failed`` event
          (persisted, then published) so WS clients see the failure even if
          the coro died outside its own try/except.
        """
        workflow = coro
        if run_slot:
            coro = self._run_in_slot(workflow, job_id, launch)
        task: asyncio.Task[Any] = asyncio.create_task(coro)
        if run_slot:
            # A task cancelled while queued, or before it ever ran, never
            # starts the workflow; close it so it is not left un-awaited.
            task.add_done_callback(lambda _t: workflow.close())
        self._background_tasks.add(task)
        self._tasks_by_job[job_id] = task

        def _on_done(t: asyncio.Task[Any]) -> None:
            self._background_tasks.discard(t)
            # Only remove from _tasks_by_job if this task is still the one
            # registered for that job_id (it may have been overwritten by a
            # later task tracked under the same job_id).
            if self._tasks_by_job.get(job_id) is t:
                self._tasks_by_job.pop(job_id, None)
            if t.cancelled():
                return
            exc = t.exception()
            if exc is None:
                return
            if isinstance(exc, ShutdownInterrupt):
                # #307: stopped at a node boundary by a drain, not failed.
                logger.info("job_stopped_for_shutdown", kind=kind, job_id=job_id)
                return
            if isinstance(exc, JobParked):
                # Spent account waits: parked until its account is ready, not failed.
                logger.info("job_stopped_for_account_wait", kind=kind, job_id=job_id, provider=exc.wait.provider)
                return
            logger.error(
                "background_task_failed",
                kind=kind,
                job_id=job_id,
                issue_id=issue_id,
                error=str(exc),
                error_type=type(exc).__name__,
            )
            # spec 3.7: job_failed is persisted like every other event (it used
            # to bypass job_logs and reach only live clients). The callback is
            # synchronous, so the broadcast runs as a tracked task that a
            # clean shutdown awaits.
            pub_task = asyncio.create_task(
                self._broadcast_event(job_id, events.job_failed(kind=kind, message=str(exc)))
            )
            self._background_tasks.add(pub_task)
            pub_task.add_done_callback(self._background_tasks.discard)

        task.add_done_callback(_on_done)
        return task

    async def _acquire_run_slot(self, job_id: str, *, priority: bool = False) -> RunSlot | None:
        """Wait for a run slot (#583); None when the executor has no gate.

        A job that has to wait says so on its timeline. Cancelling the wait
        gives the claim back before the CancelledError propagates.
        """
        slots: RunSlots | None = getattr(self, "_run_slots", None)
        if slots is None:
            return None
        slot = slots.claim(job_id, priority=priority)
        if slot.granted:
            return slot
        try:
            position = slots.position(slot)
            logger.info(
                "job_queued_for_run_slot", job_id=job_id, position=position, running=slots.running, limit=slots.limit
            )
            try:
                await self._broadcast_event(
                    job_id,
                    events.system(
                        message=(
                            f"Queued: all {slots.limit} run slots (MAX_RUNNING_JOBS) are in use; "
                            f"position {position}. The job starts when a slot frees."
                        ),
                    ),
                )
            except Exception:
                logger.warning("job_queued_event_failed", job_id=job_id, exc_info=True)
            await slot.wait()
        except BaseException:
            slot.release()
            raise
        logger.info("job_run_slot_granted", job_id=job_id)
        return slot

    async def _run_in_slot(
        self, coro: Coroutine[Any, Any, Any], job_id: str, launch: dict[str, Any] | None = None
    ) -> Any:
        """Run ``coro`` holding a run slot, and give the slot back however it ends.

        ``launch`` is recorded before anything else, so a job that never gets
        to run still carries what starting it takes. While the executor
        drains (#307) the job is not started: it stays ``pending`` and the
        next boot launches it.
        """
        if launch is not None:
            try:
                await self._jobs.record_launch(job_id, launch)
            except Exception:
                logger.warning("job_launch_record_failed", job_id=job_id, exc_info=True)
        if self.draining:
            await self._defer_for_shutdown(job_id)
            return None
        slot = await self._acquire_run_slot(job_id)
        try:
            started = getattr(self, "_started_jobs", None)
            if started is not None:
                started.add(job_id)
            return await coro
        finally:
            started = getattr(self, "_started_jobs", None)
            if started is not None:
                started.discard(job_id)
            if slot is not None:
                slot.release()

    async def _defer_for_shutdown(self, job_id: str) -> None:
        """Leave a job that has not started ``pending`` for the next boot (#307)."""
        logger.info("job_start_deferred_for_shutdown", job_id=job_id)
        try:
            await self._jobs.mark_interrupted([job_id])
        except Exception:
            logger.warning("job_interrupt_mark_failed", job_id=job_id, exc_info=True)

    async def drain(self, timeout: float) -> list[str]:
        """Stop taking work and let the running jobs reach a checkpoint (#307).

        Called once, at shutdown, before the background tasks are cancelled.
        From here on no job starts: a job dispatched now, or waiting for a run
        slot, stays ``pending`` with its launch record. A running job stops at
        its next node boundary (``ShutdownInterrupt``), where LangGraph has
        saved its progress. One still inside a node after ``timeout`` seconds
        is cancelled; it resumes from its last saved node.

        Every job stopped or deferred gets ``interrupted_at``, and the agent
        a stopped job left running in its sandbox is killed. Returns the ids
        stamped.
        """
        self._draining = True
        tasks = dict(getattr(self, "_tasks_by_job", {}))
        started: set[str] = getattr(self, "_started_jobs", set())
        for job_id, task in tasks.items():
            if job_id not in started and not task.done():
                task.cancel()
        alive = [t for t in tasks.values() if not t.done()]
        logger.info("executor_draining", jobs=len(alive), timeout_seconds=timeout)
        if alive:
            _, still = await asyncio.wait(alive, timeout=timeout)
            if still:
                logger.warning(
                    "executor_drain_timeout",
                    job_ids=[job_id for job_id, t in tasks.items() if t in still],
                    msg="Jobs still inside a node at the drain deadline are cancelled and resume from their last checkpoint.",
                )
                for task in still:
                    task.cancel()
                await asyncio.wait(still, timeout=10)
        if not tasks:
            return []
        try:
            stamped = await self._jobs.mark_interrupted(list(tasks))
        except Exception:
            logger.warning("job_interrupt_mark_failed", job_ids=list(tasks), exc_info=True)
            return []

        async def settle(job_id: str) -> None:
            try:
                await self._broadcast_event(
                    job_id,
                    events.system(
                        message="Interrupted: embry0 is shutting down. The job resumes from its last checkpoint when it is back.",
                    ),
                )
            except Exception:
                logger.warning("job_interrupt_event_failed", job_id=job_id, exc_info=True)
            if self._sandbox is not None:
                try:
                    await self._sandbox.stop_agent(f"sandbox-{job_id}")
                except Exception:
                    logger.warning("sandbox_agent_stop_failed", job_id=job_id, exc_info=True)

        # Together: each stop_agent may take its 10 s timeout, and the grace
        # period is shared.
        await asyncio.gather(*(settle(job_id) for job_id in stamped))
        logger.info("executor_drained", interrupted=stamped)
        return stamped

    async def _cancel_wedged_task(self, job_id: str) -> None:
        """Best-effort cancellation of a live task and verification run for a
        job already failed by the wall-clock watchdog (#892)."""
        task = self._tasks_by_job.get(job_id)
        if task is not None and not task.done():
            task.cancel()
            try:
                await asyncio.wait_for(asyncio.shield(task), timeout=5)
            except (TimeoutError, asyncio.CancelledError):
                pass
            except Exception:
                logger.debug("wedged_task_cancel_raised", job_id=job_id, exc_info=True)
        verification_runs = getattr(self, "_verification_runs", None)
        if verification_runs is not None:
            try:
                verification_runs.cancel_job(job_id)
            except Exception:
                logger.warning("wedged_verification_runs_cancel_failed", job_id=job_id, exc_info=True)

    async def cancel_job(self, job_id: str, *, actor: str = "system", reason: str | None = None) -> None:
        """Centralised cancellation: cancels the active task, purges the
        sandbox, purges the LangGraph checkpoint, transitions DB status,
        resets the associated issue. Idempotent.

        ``reason``, when given, is the job's ``error_message``: why embry0
        cancelled it rather than a person. The issue is reset to ``open``
        unless it is closed or cancelled (#518): a cancelled job never reopens
        its issue.
        """
        from embry0.orchestration.checkpoint import purge_thread

        # 1. Cancel the live task (best effort — may already be done).
        # shield: if the HTTP request handler is cancelled while we wait,
        # don't double-cancel the already-cancelling background task.
        task = self._tasks_by_job.get(job_id)
        task_still_alive_after_timeout = False
        if task is not None and not task.done():
            task.cancel()
            try:
                await asyncio.wait_for(asyncio.shield(task), timeout=5)
            except TimeoutError:
                task_still_alive_after_timeout = True
                logger.warning(
                    "cancel_timeout_task_still_alive",
                    job_id=job_id,
                    msg="Background task did not honour cancel within 5s; proceeding with status update anyway.",
                )
            except asyncio.CancelledError:
                # Task finished cancelling — expected path.
                pass

        # Spec 2026-12-10, 7.6: a job cancelled while its verification run is active cancels the run, in the
        # background (a stop may take until the run's deadline). The graph's task is cancelled above, so its node
        # no longer waits on the run.
        verification_runs = getattr(self, "_verification_runs", None)
        if verification_runs is not None:
            try:
                verification_runs.cancel_job(job_id)
            except Exception:
                logger.warning("verification_runs_cancel_failed", job_id=job_id, exc_info=True)

        # 2. Destroy sandbox (idempotent)
        container_name = f"sandbox-{job_id}"
        if self._sandbox is not None:
            try:
                await self._sandbox.destroy(container_name)
            except Exception:
                logger.warning("sandbox_destroy_on_cancel_failed", job_id=job_id, exc_info=True)
            # Nor does it reach QA's own teardown: sub-task sandboxes, QA
            # networks and agent-started containers are released here (#328).
            runtime = getattr(self._sandbox, "runtime", None)
            if runtime is not None:
                from embry0.workflows.qa.cleanup import cleanup_cancelled_qa_job

                await cleanup_cancelled_qa_job(runtime, self._sandbox.destroy, job_id=job_id)
        # A cancelled graph never reaches its own cleanup, so the job's
        # volumes are released here (#274) — after the sandboxes, which mount them.
        await self._cleanup_job_volumes(job_id)

        # 3. Update DB: job → cancelled, issue → open.
        # Re-check status if the task didn't cancel in time — avoid clobbering
        # a 'completed'/'failed' status the task just wrote.
        if task_still_alive_after_timeout:
            try:
                current = await self._jobs.get(job_id)
                if current and current.get("status") in ("completed", "failed"):
                    logger.info(
                        "cancel_superseded_by_terminal_status",
                        job_id=job_id,
                        actual_status=current.get("status"),
                    )
                    return
            except Exception:
                logger.warning("cancel_status_recheck_failed", job_id=job_id, exc_info=True)

        try:
            reason_field: dict[str, Any] = {"error_message": reason} if reason else {}
            await self._jobs.update(job_id, status="cancelled", **reason_field)
            await self._finish_credential_uses(job_id, error_code="cancelled")
            await self._announce_finished(job_id)
        except StatusTransitionConflict:
            logger.warning(
                "job_status_race_on_cancel",
                job_id=job_id,
                msg="Status changed by concurrent writer before cancel could apply; treating as already resolved.",
            )
        except Exception:
            logger.warning("job_status_cancel_update_failed", job_id=job_id, exc_info=True)
        job = None
        try:
            job = await self._jobs.get(job_id)
        except Exception:
            logger.warning("job_fetch_during_cancel_failed", job_id=job_id, exc_info=True)
        if job and job.get("issue_id"):
            try:
                await self._issue_back_to_open(job["issue_id"])
            except Exception:
                logger.warning("issue_reset_on_cancel_failed", issue_id=job["issue_id"], exc_info=True)

        # 4. Purge LangGraph checkpoints for this thread
        try:
            await purge_thread(self._database_url, job_id)
        except Exception:
            logger.warning("checkpoint_purge_failed", job_id=job_id, exc_info=True)

        # 5. Emit audit event (best effort)
        try:
            await emit_audit(
                self._db,
                "job.cancelled",
                actor=actor,
                details={"job_id": job_id},
                audit_log_path=self._audit_log_path,
                issue_id=job.get("issue_id") if job else None,
            )
        except Exception:
            logger.warning("cancel_audit_emit_failed", job_id=job_id, exc_info=True)

        logger.info("job_cancelled", job_id=job_id, actor=actor)

    async def resume(
        self,
        issue_id: str | None,
        job_id: str,
        answers: Any,
        *,
        after_restart: bool = False,
        account_wait: AccountWait | None = None,
        claimed: str | None = None,
        claimed_issue: str | None = None,
    ) -> None:
        """Resume a paused pipeline with user answers using Command(resume=).

        ``issue_id`` is None for issue-less API-submitted jobs; issue-status
        updates no-op in that case (IssuesRepository.update skips missing rows).

        ``after_restart`` (#307) continues a job a previous orchestrator left
        ``running`` from its last checkpoint instead: there is no answer, the
        job and its issue already read as running, and a sandbox the proxies
        will not take back fails the job rather than pausing it.

        ``account_wait`` (spent account waits, spec 2026-10-25) goes on with a
        job the account-wait loop took back (it reads ``running``): from its
        last checkpoint, or with the answer the parked resume was given. A
        sandbox the proxies will not take back parks it again for a few
        minutes.

        ``claimed`` (#470, #499): the caller already took the job (to
        ``running``, one winner) from the status it names, ``paused`` or
        ``awaiting_input``, so that is what it was before and it reads
        ``running`` now; ``claimed_issue`` likewise for the job's issue, taken
        to ``triaging``.

        RAV-1406: like ``_run_workflow``, the terminal Linear outcome comment
        posts in the ``finally`` — resumed jobs used to finish silently
        because only the fresh path had the hook (its gate no-ops when the
        job merely paused again).
        """
        from langgraph.types import Command

        final_state: dict[str, Any] | None = None
        # See _run_workflow: a mid-run raise (overrun_mode=hard) never yields
        # a final_state, and the failure path needs the sandbox handle and the
        # cost from somewhere (#246).
        streamed_state: dict[str, Any] = {}
        from embry0.execution.sandbox_manager import SandboxReenrollError

        prior_job_status: str | None = None
        prior_issue_status: str | None = None
        slot: RunSlot | None = None
        from_checkpoint = after_restart or (account_wait is not None and answers is None)
        try:
            if not after_restart and account_wait is None:
                # Read before anything changes: a resume whose sandbox the proxies will
                # not take back puts the job and issue back exactly as they were (#476).
                # Best-effort: only that rare path uses it, so it must not change any other.
                try:
                    prior_job_status = claimed or ((await self._jobs.get(job_id)) or {}).get("status")
                    if issue_id:
                        prior_issue_status = claimed_issue or ((await self._issues.get(issue_id)) or {}).get("status")
                except Exception:
                    logger.warning("resume_prior_status_read_failed", job_id=job_id, exc_info=True)
                if not claimed:
                    await self._jobs.update(job_id, status="running")
                await self._issues.update(issue_id, status="triaging")
            # #583: a paused job held no slot. Its resume waits for one after
            # the job reads `running`, so a restart in between fails it as
            # orphaned rather than leaving an answered job awaiting input.
            try:
                slot = await self._acquire_run_slot(job_id, priority=True)
            except asyncio.CancelledError:
                if self.draining and not after_restart:
                    # #307: a drain cancelled the wait. Nothing ran, so the job
                    # goes back to waiting for its answer rather than resuming,
                    # without that answer, after the restart.
                    await self._jobs.update(job_id, status=prior_job_status or "awaiting_input")
                    await self._issues.update(issue_id, status=prior_issue_status or "awaiting_input")
                    logger.warning("resume_dropped_for_shutdown", job_id=job_id, msg="Send the answer again.")
                raise
            started = getattr(self, "_started_jobs", None)
            if started is not None:
                started.add(job_id)

            final_state, interrupted, interrupt_value = await self._execute_workflow_stream(
                None if from_checkpoint else Command(resume=answers),
                issue_id,
                job_id,
                state_sink=streamed_state,
            )

            if interrupted:
                await self._handle_interrupt(issue_id, job_id, interrupt_value)
                return

            if final_state:
                await self._handle_workflow_result(issue_id, job_id, final_state)

            # Don't destroy sandbox for paused jobs
            job_record = await self._jobs.get(job_id)
            if job_record and job_record.get("status") == "paused":
                logger.info("sandbox_preserved_for_paused_job", job_id=job_id)
            else:
                await self._cleanup_sandbox(final_state, job_id)

        except SandboxReenrollError as exc:
            if account_wait is not None:
                attempts = account_wait.reenroll_attempts + 1
                if attempts > MAX_REENROLL_RETRIES:
                    logger.error(
                        "account_wait_reenroll_exhausted",
                        job_id=job_id,
                        attempts=attempts,
                        error=str(exc),
                    )
                    await self._fail_resume(issue_id, job_id, exc, final_state, streamed_state)
                    return
                # Nothing ran; the checkpoint still holds the stopped node.
                # Count the retry wait via count_account_wait=True (which stamps
                # since=NOW() in SQL so the prior wait is not double-counted while
                # this retry wait advances account_waited_seconds) and bound the
                # loop with reenroll_attempts (#892).
                logger.warning(
                    "account_wait_reenroll_failed_parked_again",
                    job_id=job_id,
                    attempt=attempts,
                    max_attempts=MAX_REENROLL_RETRIES,
                    error=str(exc),
                )
                retry = replace(
                    account_wait,
                    until=datetime.now(UTC) + REENROLL_RETRY,
                    watch=False,
                    since=None,
                    reenroll_attempts=attempts,
                )
                await self._jobs.update(
                    job_id,
                    status="paused",
                    account_wait=retry.record(),
                    count_account_wait=True,
                )
                return
            if after_restart:
                # #307: there is no pause to go back to; fail like any other error.
                await self._fail_resume(issue_id, job_id, exc, final_state, streamed_state)
                return
            # The sandbox exists but could not be re-enrolled (a proxy restarting).
            # Nothing ran and the checkpoint still holds the pause, so the job keeps
            # its sandbox and can be resumed again.
            logger.warning("resume_reenroll_failed_job_left_paused", issue_id=issue_id, job_id=job_id, error=str(exc))
            await self._jobs.update(job_id, status=prior_job_status or "paused")
            await self._issues.update(issue_id, status=prior_issue_status or "open")
        except Exception as exc:
            await self._fail_resume(issue_id, job_id, exc, final_state, streamed_state)
        finally:
            started = getattr(self, "_started_jobs", None)
            if started is not None:
                started.discard(job_id)
            if slot is not None:
                slot.release()
            await self._post_tracker_outcome(issue_id, job_id)

    async def _fail_resume(
        self,
        issue_id: str | None,
        job_id: str,
        exc: Exception,
        final_state: dict[str, Any] | None,
        streamed_state: dict[str, Any],
    ) -> None:
        """A resume raised: fail the job, open its fallback PR, free its sandbox."""
        logger.error("pipeline_resume_failed", issue_id=issue_id, job_id=job_id, error=str(exc))
        from embry0.safety.error_codes import classify_failure

        code = classify_failure(exc=exc, stage=(final_state or streamed_state or {}).get("current_stage"))
        last_state = final_state or streamed_state or None
        # #595: a job that ended while its resumed run went on (a person cancelled it) is not the run's to fail, nor
        # to open a pull request for; its sandbox is still freed, below.
        ended = await _executor_run._ended_meanwhile(self, job_id)
        # #349: a resumed run that raised after pushing its branch still
        # gets its PR; the carried facts (#482) name the branch.
        pr_url = None
        if ended is None:
            pr_url, _ = await self._open_fallback_pr(issue_id, job_id, last_state or {}, error_code=code.value)
        pr_field: dict[str, Any] = {"pr_url": pr_url} if pr_url else {}
        # Spec 2026-11-10: a resumed map that raised leaves no document; its proposal says why first.
        await _executor_outcomes.finish_areas_map(
            self, job_id, (last_state or {}).get("areas_proposal_id"), None, str(exc)
        )
        failed = ended is None and await _executor_run._fail_the_run(
            self,
            job_id,
            error_message=str(exc),
            error_code=code.value,
            total_cost_usd=await resolve_job_total_cost(
                getattr(self, "_traces", None),
                job_id,
                float((last_state or {}).get("total_cost_usd") or 0.0),
            ),
            budget_overrun_usd=_executor_run._overrun_of(exc, last_state),
            **pr_field,
        )
        if pr_url and not failed:
            # #600: the job ended while its pull request was opened: the job keeps the pull request all the same.
            # Best-effort: the sandbox is still freed, below.
            try:
                await self._jobs.update(job_id, pr_url=pr_url)
            except Exception:
                logger.warning("late_pr_url_write_failed", job_id=job_id, pr_url=pr_url, exc_info=True)
        if pr_url:
            await self._record_pr_opened(issue_id, job_id, pr_url)
        if failed:
            await self._issue_back_to_open(issue_id)
        # A resumed job owns a sandbox too, and this path never destroyed
        # it — invisible until `hard` mode started raising mid-run.
        await self._cleanup_sandbox(last_state, job_id)

    def resume_after_restart(self, job: Mapping[str, Any]) -> asyncio.Task[Any]:
        """Continue a job the previous orchestrator left ``running`` from its
        last checkpoint (#307). ``job`` is a row from boot recovery."""
        job_id = str(job["job_id"])
        issue_id = job.get("issue_id")

        async def run() -> None:
            await self._announce_recovery(
                job_id, "Resumed: embry0 restarted during this job, which goes on from its last checkpoint."
            )
            await self.resume(issue_id, job_id, None, after_restart=True)

        return self._track_task(run(), kind="restart_resume", job_id=job_id, issue_id=issue_id, run_slot=False)

    def go_on_after_account_wait(self, job: Mapping[str, Any]) -> asyncio.Task[Any]:
        """Go on with a job its account wait held (spent account waits, spec 2026-10-25).

        ``job`` is a row the account-wait loop claimed (it reads ``running``),
        with the wait it held. A ``resume`` wait continues from the last
        checkpoint, where the node that stopped runs again; a ``relaunch`` wait
        (the job was parked before it started) starts it from its launch
        record. The account pre-check runs first either way, so a job whose
        account is still spent is parked again.
        """
        job_id = str(job["job_id"])
        issue_id = job.get("issue_id")
        wait = AccountWait.from_record(job.get("account_wait"))
        if wait is not None and wait.reason == LOCAL_BUSY:
            message = "Going on: trying the local model again."
        elif wait is not None:
            message = f"Going on: the {wait.provider} account is ready again."
        else:
            message = "Going on: the account it waited for is ready again."
        if wait is None or wait.mode == "relaunch":
            return self._track_task(
                self._relaunch(job_id, dict(job.get("launch") or {}), message=message),
                kind="account_wait_relaunch",
                job_id=job_id,
                issue_id=issue_id,
            )

        async def run() -> None:
            await self._announce_recovery(job_id, message)
            await self.resume(issue_id, job_id, wait.resume_with, account_wait=wait)

        return self._track_task(run(), kind="account_wait_resume", job_id=job_id, issue_id=issue_id, run_slot=False)

    def relaunch(self, job: Mapping[str, Any]) -> asyncio.Task[Any]:
        """Start again, from the beginning, a job the previous orchestrator left
        ``pending`` or ``running`` before its graph began (#307), from the
        launch record on its row. ``job`` is a row from boot recovery."""
        job_id = str(job["job_id"])
        return self._track_task(
            self._relaunch(job_id, dict(job.get("launch") or {})),
            kind="restart_relaunch",
            job_id=job_id,
            issue_id=job.get("issue_id"),
        )

    def run_again(
        self, job_id: str, launch: Mapping[str, Any], *, issue_id: str | None, message: str
    ) -> asyncio.Task[Any]:
        """Start ``job_id``, a new job, from another job's launch record (the world's Run again).

        The new row already carries the old one's repo, task and pipeline; the
        launch record says which runner starts it and with what, exactly as a
        relaunch after a restart does. It takes a run slot like any job.
        """
        launch = dict(launch)
        return self._track_task(
            self._relaunch(job_id, launch, message=message),
            kind="run_again",
            job_id=job_id,
            issue_id=issue_id,
            launch=launch,
        )

    async def _relaunch(self, job_id: str, launch: dict[str, Any], *, message: str | None = None) -> None:
        await self._announce_recovery(
            job_id, message or "Restarted: embry0 restarted before this job got going; it starts now."
        )
        runner = launch.get("runner")
        if runner == "qa":
            await self._run_qa_workflow(
                job_id,
                repo=str(launch.get("repo") or ""),
                branch=str(launch.get("branch") or ""),
                qa_overrides=dict(launch.get("qa_overrides") or {}),
                agent_models=launch.get("agent_models"),
            )
            return
        if runner == "onboard":
            await self._run_onboard_workflow(
                job_id,
                repo=str(launch.get("repo") or ""),
                branch=str(launch.get("branch") or ""),
                skip_smoke=bool(launch.get("skip_smoke")),
                agent_models=launch.get("agent_models"),
                proposal_id=launch.get("proposal_id"),
                by_allowlisted_key=bool(launch.get("by_allowlisted_key")),
            )
            return
        if runner == "pr-review":
            await self._run_pr_review_workflow(job_id)
            return
        issue_id = launch.get("issue_id")
        issue = (await self._issues.get(issue_id)) if issue_id else launch.get("issue")
        if not issue:
            from embry0.safety.error_codes import ErrorCode

            failed_ids = await self._jobs.fail_jobs(
                [job_id],
                ErrorCode.ORPHANED.value,
                "Orchestrator restarted and the job's issue no longer exists; nothing to start.",
            )
            for failed_id in failed_ids:
                await self._announce_finished(failed_id)
            return
        await self._run_workflow(
            issue_id, job_id, issue, additional_context=str(launch.get("additional_context") or "")
        )

    async def _announce_recovery(self, job_id: str, message: str) -> None:
        logger.info("job_recovered_after_restart", job_id=job_id)
        try:
            await self._broadcast_event(job_id, events.system(message=message))
        except Exception:
            logger.warning("job_recovery_event_failed", job_id=job_id, exc_info=True)

    async def resume_for_issue(self, issue_id: str) -> None:
        """Resume the latest awaiting_input job for ``issue_id``.

        Used by inbound channels (GitHub issue_comment, Telegram reply)
        once the dispatcher has persisted answers into ``issue_inputs``.
        Looks up the most recent awaiting_input job and dispatches
        ``resume(...)`` in the background — answers are read from
        ``state["user_answers"]`` by downstream nodes (which load them
        from the DB), so we pass ``answers=None`` here.

        No-op when:
        - the issue has no awaiting_input job (e.g. comment arrived after a
          concurrent answer already triggered a resume),
        - the issue itself is no longer ``awaiting_input``.

        This mirrors ``embry0.api.v1.issues._resume_pipeline``'s idempotency
        guard so cross-channel races are safe.
        """
        issue = await self._issues.get(issue_id)
        if not issue or issue.get("status") != "awaiting_input":
            logger.info(
                "resume_for_issue_skipped_status",
                issue_id=issue_id,
                status=(issue or {}).get("status"),
            )
            return

        jobs_list, _ = await self._jobs.list_all(issue_id=issue_id, limit=10, offset=0)
        awaiting_jobs = [j for j in jobs_list if j["status"] == "awaiting_input"]
        if not awaiting_jobs:
            logger.info("resume_for_issue_no_awaiting_job", issue_id=issue_id)
            return

        # `list_all` orders by created_at DESC, so awaiting_jobs[0] is the latest.
        job_id = awaiting_jobs[0]["job_id"]
        # #499: the issue is the one gate, as for an answer on the API (resume_or_execute).
        if not await self._issues.claim_answered(issue_id):
            logger.info("resume_for_issue_taken", issue_id=issue_id, job_id=job_id)
            return
        try:
            resumed = await self.resume_answered(issue_id, job_id, None, kind="resume_via_inbound", issue_taken=True)
        except ExecutorDraining:
            await self._issues.update(issue_id, status="awaiting_input")
            raise
        if resumed:
            logger.info("resume_for_issue_dispatched", issue_id=issue_id, job_id=job_id)

    # ------------------------------------------------------------------
    # RAV-1235: the workflow-run and outcome internals live in sibling
    # modules (functions taking ``self: IssueExecutor``); binding them in
    # the class body makes them ordinary methods — call sites, subclassing,
    # and ``patch.object(IssueExecutor, ...)`` all behave exactly as before.
    # ------------------------------------------------------------------
    _process_stream = _executor_run._process_stream
    _refuse_if_over_budget = _executor_run._refuse_if_over_budget
    _run_onboard_workflow = _executor_run._run_onboard_workflow
    _run_pr_review_workflow = _executor_run._run_pr_review_workflow
    _cleanup_sandbox = _executor_run._cleanup_sandbox
    _cleanup_job_volumes = _executor_run._cleanup_job_volumes
    _load_merged_env_vars = _executor_run._load_merged_env_vars
    _execute_workflow_stream = _executor_run._execute_workflow_stream
    account_wait_before_start = _executor_run._account_wait_before_start
    _forge_for = _executor_outcomes._forge_for
    _handle_interrupt = _executor_run._handle_interrupt
    _run_workflow = _executor_run._run_workflow
    _skip_as_duplicate = _executor_run._skip_as_duplicate
    _run_qa_workflow = _executor_run._run_qa_workflow
    _post_tracker_outcome = _executor_outcomes._post_tracker_outcome
    _post_tracker_questions = _executor_outcomes._post_tracker_questions
    _persist_deliverables = _executor_outcomes._persist_deliverables
    _handle_workflow_result = _executor_outcomes._handle_workflow_result
    _open_fallback_pr = _executor_outcomes._open_fallback_pr
    _deliver_as_is = _executor_outcomes._deliver_as_is
    _record_pr_opened = _executor_outcomes._record_pr_opened
    _handle_split = _executor_outcomes._handle_split
    _broadcast_event = _executor_outcomes._broadcast_event
    _announce_finished = _executor_outcomes._announce_finished
    _handle_needs_info = _executor_outcomes._handle_needs_info
    _record_auto_answers = _executor_outcomes._record_auto_answers
    _finish_credential_uses = _executor_outcomes._finish_credential_uses
