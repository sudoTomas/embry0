"""Application state initialization: repositories, trackers, channels, and executor (#901)."""

from __future__ import annotations

import pathlib

import structlog
from fastapi import FastAPI

from embry0.api._watcher_helpers import _build_credential_registry
from embry0.config import Embry0Config
from embry0.storage.database import DatabasePool
from embry0.storage.repositories.agent_definitions import AgentDefinitionsRepository
from embry0.storage.repositories.api_keys import ApiKeysRepository
from embry0.storage.repositories.audit import AuditRepository
from embry0.storage.repositories.context_config import ContextConfigRepository
from embry0.storage.repositories.deliverables import DeliverablesRepository
from embry0.storage.repositories.environment import EnvironmentRepository
from embry0.storage.repositories.integration_config import IntegrationConfigRepository
from embry0.storage.repositories.jobs import JobsRepository
from embry0.storage.repositories.pipeline_templates import PipelineTemplatesRepository
from embry0.storage.repositories.provider_config import ProviderConfigRepository
from embry0.storage.repositories.qa_app_results import QAAppResultsRepository
from embry0.storage.repositories.qa_image_tags import QAImageTagsRepository
from embry0.storage.repositories.qa_run_metadata import QARunMetadataRepository
from embry0.storage.repositories.qa_volume_state import QAVolumeStateRepository
from embry0.storage.repositories.repo_config_revisions import RepoConfigRevisionsRepository
from embry0.storage.repositories.repo_preferences import RepoPreferencesRepository
from embry0.storage.repositories.repo_qa_configs import RepoQAConfigsRepository
from embry0.storage.repositories.repos import ReposRepository
from embry0.storage.repositories.sandbox_profiles import SandboxProfilesRepository
from embry0.storage.repositories.skills import InlineSkillsRepository, SkillSourcesRepository
from embry0.storage.repositories.traces import TracesRepository
from embry0.storage.repositories.users import UsersRepository
from embry0.workflows.issue_to_pr.graph import IssueToprWorkflow
from embry0.workflows.registry import WorkflowRegistry

logger = structlog.get_logger(__name__)


async def _init_app_state(
    app: FastAPI,
    db: DatabasePool,
    *,
    database_url: str,
    github_token: str | None = None,
    github_comment_channel: object = None,
    linear_sync: object = None,
    webhook_notifier: object = None,
    fold_workers: int = 0,
    **executor_kwargs: object,
) -> None:
    """Initialize app.state.* with repositories and services.

    Shared by both the production lifespan and the integration-test lifespan.
    Does NOT set up Docker/proxy/sandbox infrastructure (production-only) or
    ``app.state.background_tasks`` (caller's responsibility).
    Any extra keyword arguments are forwarded to IssueExecutor (e.g.
    ``audit_log_path``, ``config``, ``sandbox_manager``, ``agent_runner``,
    ``proxy_manager``).

    ``github_comment_channel`` is forwarded to IssueExecutor's constructor
    when provided. It must be built by the caller (lifespan) before this
    function is called so the executor has it available from construction
    onward.

    ``fold_workers`` processes at most compute the progression off the event
    loop (``embry0/services/progression_workers.py``), fewer on fewer CPUs
    (``fold_processes``); the production lifespan passes ``FOLD_WORKERS``. 0,
    the default, computes it on the loop, as the test apps do.
    """
    from embry0.api.events.bus import EventBus
    from embry0.notifications.tracker_comment import TrackerCommentChannel
    from embry0.services.github_sync import GitHubSyncService
    from embry0.services.issue_executor import IssueExecutor
    from embry0.storage.repo_renames import configure_repo_renames
    from embry0.storage.repositories.agent_sessions import AgentSessionsRepository
    from embry0.storage.repositories.dispatch_ledger import DispatchLedgerRepository
    from embry0.storage.repositories.issue_inputs import IssueInputsRepository
    from embry0.storage.repositories.issues import IssuesRepository
    from embry0.storage.repositories.job_verifications import JobVerificationsRepository
    from embry0.trackers import IssueTracker, TrackerRegistry

    app.state.db = db

    # #285: created by create_app; absent only when a test drives this
    # function against a bare app object.
    loop_metrics = getattr(app.state, "loop_metrics", None)
    app.state.jobs_repo = JobsRepository(db, metrics=loop_metrics)
    app.state.dispatch_ledger = DispatchLedgerRepository(db)
    app.state.traces_repo = TracesRepository(db, metrics=loop_metrics)
    users_audit_log = executor_kwargs.get("audit_log_path")
    app.state.users_repo = UsersRepository(
        db, audit_log_path=users_audit_log if isinstance(users_audit_log, str | pathlib.Path) else None
    )
    from embry0.storage.repositories.people import PeopleRepository

    app.state.people_repo = PeopleRepository(
        db, audit_log_path=users_audit_log if isinstance(users_audit_log, str | pathlib.Path) else None
    )
    from embry0.storage.repositories.chat_conversations import ChatConversationsRepository

    # Question cards' chat conversations: the card sender and the Teams route
    # use them, and the People page lists the Teams accounts linked to no one.
    app.state.chat_conversations_repo = ChatConversationsRepository(
        db, audit_log_path=users_audit_log if isinstance(users_audit_log, str | pathlib.Path) else None
    )
    app.state.api_keys_repo = ApiKeysRepository(db)
    app.state.audit_repo = AuditRepository(db)
    app.state.deliverables_repo = DeliverablesRepository(db)
    app.state.profiles_repo = SandboxProfilesRepository(db)
    app.state.context_repo = ContextConfigRepository(db)
    app.state.agent_defs_repo = AgentDefinitionsRepository(db)
    app.state.skill_sources_repo = SkillSourcesRepository(db)
    app.state.inline_skills_repo = InlineSkillsRepository(db)
    app.state.templates_repo = PipelineTemplatesRepository(db)
    app.state.integration_repo = IntegrationConfigRepository(db)
    app.state.provider_repo = ProviderConfigRepository(db)
    app.state.env_repo = EnvironmentRepository(db)
    app.state.repo_preferences_repo = RepoPreferencesRepository(db)
    # The lifespan builds the settings store right after migrations, so the
    # environment import runs before anything reads it; a caller that skips
    # the lifespan gets one here.
    if not hasattr(app.state, "settings"):
        from embry0.settings.store import SettingsStore

        app.state.settings = SettingsStore(db)
    # Spec 2026-12-10: the verification-run backends this process runs, by name: github_workflow (section 7);
    # local_runner (section 8), which says so when no verify daemon is configured. A repository whose section names
    # one this process does not run reads as not ready (embry0.workflows.verification_runs.readiness).
    if not hasattr(app.state, "verification_backends"):
        from embry0.storage.repositories.verification_runs import VerificationRunsRepository
        from embry0.workflows.verification_runs.github_workflow import GitHubWorkflowBackend
        from embry0.workflows.verification_runs.local_runner import local_runner

        async def _head_token(repo: str, forge: str) -> str:
            # The repository's own forge credential, read at each fetch: the lifespan builds the resolver later.
            return str((await app.state.credential_resolver.resolve_forge(repo, forge)).secret or "")

        app.state.verification_backends = {
            "github_workflow": GitHubWorkflowBackend(
                credentials=getattr(app.state, "credential_resolver", None),
                github_token=github_token or "",
            ),
            "local_runner": local_runner(
                app.state.config,
                token_for=_head_token,
                settings=app.state.settings,
                runs=VerificationRunsRepository(db),
            ),
        }
    # Spec 2026-12-10, 14.2: the engine the graph's verification_run node and a job's cancel reach a run through,
    # over the same backends (a later backend added to the mapping is the engine's too).
    if not hasattr(app.state, "verification_runs"):
        from embry0.storage.repositories.verification_runs import VerificationRunsRepository
        from embry0.workflows.verification_runs.engine import VerificationRunEngine

        app.state.verification_runs = VerificationRunEngine(
            VerificationRunsRepository(db),
            app.state.verification_backends,
            metrics=getattr(app.state, "loop_metrics", None),
        )
        # The local runner knows at once when a run of its starts or ends; the engine reads it then (8.2).
        runner = app.state.verification_backends.get("local_runner")
        if hasattr(runner, "wake"):
            runner.wake = app.state.verification_runs.wake
    if not hasattr(app.state, "provider_catalogue"):
        from embry0.services.provider_catalogue_store import CatalogueStore

        app.state.provider_catalogue = CatalogueStore(db)
    # The budget every reader enforces (#171): the settings document's
    # section, and an organization's moved settings until its layer has them,
    # which it copies again while it runs.
    if not hasattr(app.state, "budget_policy"):
        from embry0.services.budget_policy import BudgetPolicy
        from embry0.services.organizations import MOVED_SETTINGS

        app.state.budget_policy = BudgetPolicy(
            app.state.settings,
            getattr(app.state, "config", None),
            moved=MOVED_SETTINGS,
        )
    # The lifespan builds these before SandboxManager (which needs the
    # resolver); bare-bones callers that skip the lifespan get them here.
    if not hasattr(app.state, "credentials_repo"):
        _build_credential_registry(app, db)
    # The lifespan builds this next to the xAI refresher, before _init_app_state.
    # A caller that skips the lifespan still gets one, so a provider failure
    # can quarantine. Reuse the lifespan instance when it is already there.
    if not hasattr(app.state, "credential_health"):
        from embry0.services.credentials.health import CredentialHealth

        app.state.credential_health = CredentialHealth(app.state.credentials_repo, app.state.config)
    # Spec 2026-12-10, D4 and section 11: the engine posts each run's commit status with the repository's own forge
    # credential, linking a run with no page of its own to its job's page on the dashboard.
    engine = app.state.verification_runs
    if getattr(engine, "statuses", None) is None:
        from urllib.parse import quote

        from embry0.services.unfinished_note import ForgeAccess
        from embry0.workflows.verification_runs.statuses import ForgeStatusPoster

        engine.statuses = ForgeStatusPoster(
            ForgeAccess(
                github_token=github_token or "",
                config=app.state.config,
                credential_resolver=app.state.credential_resolver,
            )
        )
        from embry0.services.linear_sync import public_dashboard_url

        # A commit status, and the pull request's block, are read on the forge, perhaps in public: the dashboard's
        # address only when a reader could open it, never a loopback one (which is the default), else no link.
        dashboard = public_dashboard_url(str(getattr(app.state.config, "dashboard_public_url", "") or ""))
        engine.job_page = (
            (lambda job_id: f"{dashboard}/jobs/{quote(job_id, safe='')}") if dashboard else (lambda _job_id: "")
        )

    # RAV-1251: repo registry + DB-backed QA config. Spec 1A §3.8: the
    # registry's fallback forge is config-driven — DEFAULT_FORGE="" makes
    # forge_for raise instead of assuming github for unknown repos. Read
    # straight off app.state.config (create_app always sets it) so a missing
    # config fails loudly here rather than silently restoring the github
    # fallback the empty setting exists to remove.
    app_config: Embry0Config = app.state.config
    # #527: the operator's repo renames, installed process-wide before merge
    # sync, the PR webhook or the healing ledger normalise a URL through them.
    configure_repo_renames(app_config.repo_renames)
    from embry0.workflows.verification_runs.config import registration_guard

    # Spec 2026-12-10, section 17: a verify repository is never registered, nor given a QA config (which registers
    # it), whatever the path. The settings store is read at each write: the lifespan replaces it.
    refuse_registration = registration_guard(lambda: getattr(app.state, "settings", None))
    app.state.repos_repo = ReposRepository(db, default_forge=app_config.default_forge, refuse=refuse_registration)
    # The github_workflow backend quarantines a verify credential GitHub refuses, refuses a verify repository embry0
    # runs jobs on, and keeps the GitHub id each verify repository's slug was first checked with (spec 2026-12-10,
    # sections 6 and 17): what it needs exists only from here.
    github_workflow = app.state.verification_backends.get("github_workflow")
    if github_workflow is not None and hasattr(github_workflow, "repos"):
        github_workflow.credentials = getattr(app.state, "credential_resolver", None) or github_workflow.credentials
        github_workflow.health = getattr(app.state, "credential_health", None)
        github_workflow.repos = app.state.repos_repo
        github_workflow.pins = getattr(getattr(app.state, "verification_runs", None), "repo", None)
    # Progression (spec 2026-10-24): levels recomputed from the recorded work
    # under the active content pack (#176), read by GET /progression. The
    # pack is the stored one an operator activated, else the shipped default;
    # a stored pack this release refuses is never served (the default is).
    # The closed days are folded once into the rollup tables (migration 131),
    # so a read folds only the last few days' raw events.
    from embry0.services.progression import ProgressionService
    from embry0.services.progression_pack_store import PackStore
    from embry0.storage.repositories.progression import ProgressionRepository
    from embry0.storage.repositories.progression_packs import ProgressionPacksRepository
    from embry0.storage.repositories.progression_rollup import ProgressionRollupRepository

    app.state.progression_packs = PackStore(ProgressionPacksRepository(db))
    from embry0.services.progression_workers import FoldWorkers, fold_processes

    app.state.progression = ProgressionService(
        ProgressionRepository(db),
        packs=app.state.progression_packs,
        rollups=ProgressionRollupRepository(db),
        workers=(
            FoldWorkers(database_url, processes=fold_processes(fold_workers), json_logs=not app_config.auth_dev_mode)
            if fold_workers
            else None
        ),
    )
    from embry0.storage.repositories.organizations import OrganizationsRepository

    app.state.organizations_repo = OrganizationsRepository(db)
    from embry0.storage.repositories.org_repos import OrgReposRepository

    app.state.org_repos_repo = OrgReposRepository(db)
    from embry0.storage.repositories.org_needs import OrgNeedsRepository

    app.state.org_needs_repo = OrgNeedsRepository(db)
    from embry0.storage.repositories.hosts import HostsRepository

    app.state.hosts_repo = HostsRepository(db)
    from embry0.storage.repositories.standards import RepoStandardStateRepository, StandardsRepository

    # ADR 0014: an owner's versioned standards and each repository's mode under them.
    app.state.standards_repo = StandardsRepository(db)
    app.state.repo_standard_state_repo = RepoStandardStateRepository(db)
    app.state.qa_configs_repo = RepoQAConfigsRepository(
        db, default_forge=app_config.default_forge, refuse=refuse_registration
    )
    # ADR 0019: every change to a repo's test setup and preferences, for history and undo.
    app.state.repo_config_revisions_repo = RepoConfigRevisionsRepository(db)
    from embry0.storage.repositories.repo_setup_proposals import RepoSetupProposalsRepository

    # ADR 0019: agent-proposed test setups waiting for a person.
    app.state.repo_setup_proposals_repo = RepoSetupProposalsRepository(db)
    # #897: durable repo-scoped decision memory rules distilled from human feedback.
    from embry0.storage.repositories.decision_memories import DecisionMemoriesRepository

    app.state.decision_memories_repo = DecisionMemoriesRepository(db)
    # #898: decoupled Alertmanager event ledger and first-class deploy events.
    from embry0.storage.repositories.alert_events import AlertEventsRepository
    from embry0.storage.repositories.deploy_events import DeployEventsRepository

    app.state.alert_events_repo = AlertEventsRepository(db)
    app.state.deploy_events_repo = DeployEventsRepository(db)
    # Spec 2026-11-10: each repository's areas, kept in embry0; the area mapper's maps waiting for a person;
    # the ledger of the one-time import of each repository's old areas file.
    from embry0.services.areas_store import AreasStore
    from embry0.storage.repositories.repo_areas_imports import RepoAreasImportsRepository
    from embry0.storage.repositories.repo_areas_proposals import RepoAreasProposalsRepository

    app.state.areas = AreasStore(db)
    app.state.repo_areas_proposals_repo = RepoAreasProposalsRepository(db)
    app.state.repo_areas_imports_repo = RepoAreasImportsRepository(db)
    app.state.qa_app_results_repo = QAAppResultsRepository(db)
    app.state.qa_image_tags_repo = QAImageTagsRepository(db)
    app.state.qa_volume_state_repo = QAVolumeStateRepository(db)
    app.state.qa_run_metadata_repo = QARunMetadataRepository(db)
    # SharedVolumeManager requires app.state.docker, which is set in the lifespan
    # after docker is initialized. Set to None here; lifespan will construct
    # and set the real manager after docker is ready.
    app.state.qa_shared_volume_manager = None

    app.state.issues_repo = IssuesRepository(db)
    # #278: the healing-case lifecycle ledger. The repo serves the read API;
    # the service is the one write path every later writer goes through.
    from embry0.execution.github_client import GitHubClient
    from embry0.services.healing.forge import GitHubPrTimes
    from embry0.services.healing.recorder import CaseRecorder
    from embry0.services.healing.service import HealingCaseService
    from embry0.storage.repositories.healing_cases import HealingCasesRepository

    app.state.healing_cases_repo = HealingCasesRepository(db)
    # Owner proposals (spec 2026-10-24): the feed an assistant reads to ask owners.
    from embry0.storage.repositories.proposals import ProposalsRepository

    app.state.proposals_repo = ProposalsRepository(db)
    # Leads (spec 2026-10-25): work embry0 finds by itself, offered in the same feed.
    from embry0.storage.repositories.leads import LeadsRepository

    app.state.leads_repo = LeadsRepository(db)
    from embry0.storage.repositories.handoffs import HandoffsRepository

    app.state.handoffs_repo = HandoffsRepository(db)
    from embry0.storage.repositories.asks import AsksRepository

    app.state.asks_repo = AsksRepository(db)
    # Proposal briefs (spec 2026-10-25): each proposal in plain words, for its owner.
    from embry0.storage.repositories.proposal_briefs import ProposalBriefsRepository

    app.state.proposal_briefs_repo = ProposalBriefsRepository(db)
    # Job briefs (spec 2026-10-26): each job in plain words, on the same machinery.
    from embry0.storage.repositories.job_briefs import JobBriefsRepository

    app.state.job_briefs_repo = JobBriefsRepository(db)
    # The Slop-O-Meter (spec 2026-10-26): each repository's history as read, and its scores.
    from embry0.storage.repositories.slop_meter import SlopMeterRepository

    app.state.slop_meter_repo = SlopMeterRepository(db)
    # Knowledge maps (spec 2026-10-27): a scanner's maps, people's marks on their parts, what was sent.
    from embry0.storage.repositories.knowledge_maps import KnowledgeMapsRepository

    app.state.knowledge_maps_repo = KnowledgeMapsRepository(db)

    # The world (spec 2026-10-25): read-only over jobs, their log, traces and answers, plus the player's ratings.
    from embry0.services.world import WorldCache
    from embry0.storage.repositories.world import WorldRepository

    app.state.world_repo = WorldRepository(db)
    app.state.world_cache = WorldCache()
    app.state.healing_cases = HealingCaseService(app.state.healing_cases_repo, metrics=loop_metrics)
    # #278 part 2: the fail-open face of the ledger that the watcher, the
    # dispatch path and the job lifecycle report to.
    app.state.case_recorder = CaseRecorder(
        app.state.healing_cases,
        # A PR's opened_at must be the forge's, not the moment the job that
        # opened it happened to finish.
        pr_times=GitHubPrTimes(
            GitHubClient(default_token=github_token or "", credential_resolver=app.state.credential_resolver)
        ),
    )
    # #279/#280: the one recorder of what became of a job's PR — shared by the
    # pull_request webhook, the merge-sync sweep and the backfill CLI.
    from embry0.services.merge_sync.recorder import DeliveryRecorder
    from embry0.storage.repositories.job_delivery import JobDeliveryRepository

    app.state.job_delivery_repo = JobDeliveryRepository(db)
    app.state.delivery_recorder = DeliveryRecorder(
        app.state.job_delivery_repo,
        app.state.issues_repo,
        app.state.healing_cases,
        handoffs_repo=getattr(app.state, "handoffs_repo", None),
        webhook_notifier=webhook_notifier,
    )
    app.state.inputs_repo = IssueInputsRepository(db)
    app.state.agent_sessions_repo = AgentSessionsRepository(db)
    app.state.job_verifications_repo = JobVerificationsRepository(db)
    app.state.github_sync = GitHubSyncService(
        github_token=github_token, credential_resolver=app.state.credential_resolver
    )
    # EMB-47: Linear trigger + write-back — None when the integration is off;
    # the /webhook/linear route answers "not configured" in that case.
    app.state.linear_sync = linear_sync

    # #160: one registry over every configured tracker. The per-service
    # app.state slots above stay — outbound write-back still reads them
    # directly until the #163 channel work; the registry is the uniform
    # surface. The Linear route re-registers its per-delivery resolved
    # instance so the registry never holds stale credentials.
    trackers = TrackerRegistry()
    trackers.register(app.state.github_sync)
    if isinstance(linear_sync, IssueTracker):
        trackers.register(linear_sync)
    gitlab_sync = getattr(app.state, "gitlab_sync", None)
    if isinstance(gitlab_sync, IssueTracker):
        trackers.register(gitlab_sync)
    app.state.trackers = trackers

    # #163: comment channels for the tracker trail (questions / answers /
    # outcomes on the issue's originating tracker). Linear and GitLab only —
    # GitHub's surface is the opt-in `github` notification channel plus the
    # PR itself; an unconditional outcome comment there would be noise.
    # Channels resolve their tracker through the registry at call time, so
    # the Linear route's per-delivery credential refresh reaches them too.
    app.state.tracker_channels = {
        name: TrackerCommentChannel(trackers, name) for name in ("linear", "gitlab") if trackers.get(name) is not None
    }

    registry = WorkflowRegistry()
    registry.register(IssueToprWorkflow())
    app.state.workflow_registry = registry

    app.state.event_bus = EventBus()

    app.state.issue_executor = IssueExecutor(
        issues_repo=app.state.issues_repo,
        jobs_repo=app.state.jobs_repo,
        traces_repo=app.state.traces_repo,
        workflow_registry=registry,
        database_url=database_url,
        db=db,
        inputs_repo=app.state.inputs_repo,
        event_bus=app.state.event_bus,
        env_repo=app.state.env_repo,
        repo_preferences_repo=app.state.repo_preferences_repo,
        repos_repo=app.state.repos_repo,
        secrets_provider=getattr(app.state, "secrets_provider", None),
        # QA deps may be absent in tests / when MinIO is unconfigured; the
        # executor tolerates None and only a QA run will fail at runtime.
        qa_minio=getattr(app.state, "qa_minio", None),
        qa_minio_sandbox=getattr(app.state, "qa_minio_sandbox", None),
        qa_token_registry=getattr(app.state, "qa_token_registry", None),
        profiles_repo=app.state.profiles_repo,
        agent_sessions_repo=app.state.agent_sessions_repo,
        metrics=loop_metrics,
        # Phase-A wiring: cache layers + dashboard reporting
        qa_app_results_repo=app.state.qa_app_results_repo,
        qa_image_tags_repo=app.state.qa_image_tags_repo,
        qa_volume_state_repo=app.state.qa_volume_state_repo,
        qa_shared_volume_manager=app.state.qa_shared_volume_manager,
        # Phase 5C: forward the SSE pub/sub to the executor when the lifespan
        # already constructed it on app.state. In _init_app_state's bare-bones
        # callers (older integration tests) the attribute may not be set; use
        # getattr to avoid breaking those.
        qa_event_bus=getattr(app.state, "qa_event_bus", None),
        # Phase 5D: forward the qa_run_metadata repo so qa_orchestrator_node
        # can persist the affected-set decision per run.
        qa_run_metadata_repo=app.state.qa_run_metadata_repo,
        github_token=github_token,
        credential_resolver=app.state.credential_resolver,
        credentials_repo=app.state.credentials_repo,
        credential_health=app.state.credential_health,
        github_comment_channel=github_comment_channel,
        tracker_channels=app.state.tracker_channels,
        webhook_notifier=webhook_notifier,
        case_recorder=app.state.case_recorder,
        # #182: a coding job reads its done_when and salvage sections when it starts.
        settings=app.state.settings,
        # Spec 2026-12-10: the verification runs a job's verification_run node and its cancel reach.
        verification_runs=app.state.verification_runs,
        budget_policy=app.state.budget_policy,
        # Spec 2026-11-10: the areas the pull requests it opens are labelled with, and where a map's
        # result waits for a person.
        areas=app.state.areas,
        areas_proposals=app.state.repo_areas_proposals_repo,
        **executor_kwargs,
    )
