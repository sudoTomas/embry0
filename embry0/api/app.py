"""FastAPI application factory with async lifespan management."""

import asyncio
import os
from collections.abc import AsyncIterator, Callable, Iterable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from typing import Any

import structlog
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from embry0.api._routers import _register_routers as _register_routers
from embry0.api._runtime_helpers import (
    _XAI_HEALTH_POLL_SECONDS as _XAI_HEALTH_POLL_SECONDS,
)
from embry0.api._runtime_helpers import (
    _XAI_TOKEN_PUSH_INTERVAL_SECONDS as _XAI_TOKEN_PUSH_INTERVAL_SECONDS,
)
from embry0.api._runtime_helpers import (
    HEALING_BACKFILL_TIMEOUT_SECONDS as HEALING_BACKFILL_TIMEOUT_SECONDS,
)
from embry0.api._runtime_helpers import (
    _apply_xai_proxy_health as _apply_xai_proxy_health,
)
from embry0.api._runtime_helpers import (
    _backfill_healing_cases as _backfill_healing_cases,
)
from embry0.api._runtime_helpers import (
    _bring_up_qa_minio as _bring_up_qa_minio,
)
from embry0.api._runtime_helpers import (
    _clean_orphaned_sandboxes as _clean_orphaned_sandboxes,
)
from embry0.api._runtime_helpers import (
    _push_initial_xai_token as _push_initial_xai_token,
)
from embry0.api._runtime_helpers import (
    _refresh_provider_catalogue as _refresh_provider_catalogue,
)
from embry0.api._runtime_helpers import (
    _xai_token_refresh_loop as _xai_token_refresh_loop,
)
from embry0.api._startup_checks import (
    _check_api_key as _check_api_key,
)
from embry0.api._startup_checks import (
    _check_dev_mode_exposure as _check_dev_mode_exposure,
)
from embry0.api._startup_checks import (
    _check_postgres_password as _check_postgres_password,
)
from embry0.api._startup_checks import (
    _check_sso_config as _check_sso_config,
)
from embry0.api._startup_checks import (
    _configure_image_registry as _configure_image_registry,
)
from embry0.api._startup_checks import (
    _load_gitlab_ca_pem as _load_gitlab_ca_pem,
)
from embry0.api._startup_checks import (
    _required_image_pins as _required_image_pins,
)
from embry0.api._startup_checks import (
    _resolve_proxy_admin_token as _resolve_proxy_admin_token,
)
from embry0.api._startup_checks import (
    _resolve_secrets_provider as _resolve_secrets_provider,
)
from embry0.api._startup_checks import (
    _warn_and_audit_dev_mode as _warn_and_audit_dev_mode,
)
from embry0.api._startup_checks import (
    _warn_unknown_env_vars as _warn_unknown_env_vars,
)
from embry0.api._state_init import _init_app_state as _init_app_state
from embry0.api._watcher_helpers import (
    _audit_refused_signature_masks as _audit_refused_signature_masks,
)
from embry0.api._watcher_helpers import (
    _build_credential_registry as _build_credential_registry,
)
from embry0.api._watcher_helpers import (
    _stack_decided_ids as _stack_decided_ids,
)
from embry0.api._watcher_helpers import (
    _stack_learned_ids as _stack_learned_ids,
)
from embry0.api._watcher_helpers import (
    _stack_signature_masks as _stack_signature_masks,
)
from embry0.api._watcher_helpers import (
    _watcher_auto_acceptor as _watcher_auto_acceptor,
)
from embry0.api._watcher_helpers import (
    _watcher_local_first_model as _watcher_local_first_model,
)
from embry0.api._watcher_helpers import (
    _watcher_settings as _watcher_settings,
)
from embry0.api._watcher_helpers import (
    _watcher_signature_masks as _watcher_signature_masks,
)
from embry0.api._watcher_helpers import (
    _watcher_slop_policy as _watcher_slop_policy,
)
from embry0.api._watcher_helpers import (
    _watcher_stack as _watcher_stack,
)
from embry0.api.middleware.body_size import BodySizeMiddleware
from embry0.api.middleware.csrf import CSRFMiddleware
from embry0.api.middleware.rate_limit import RateLimitMiddleware
from embry0.branding import API_TITLE
from embry0.cache.prebaked_staleness import BaseImageDigestResolver
from embry0.cache.volume_manager import SharedVolumeManager
from embry0.config import Embry0Config
from embry0.config_redaction import mask_url_credentials
from embry0.storage.database import DatabasePool
from embry0.storage.migrations.runner import run_migrations
from embry0.storage.repositories.agent_definitions import AgentDefinitionsRepository
from embry0.storage.repositories.api_keys import ApiKeysRepository
from embry0.storage.repositories.jobs import JobsRepository
from embry0.storage.repositories.pipeline_templates import PipelineTemplatesRepository
from embry0.storage.repositories.qa_volume_state import QAVolumeStateRepository
from embry0.storage.repositories.repos import ReposRepository
from embry0.storage.repositories.sandbox_profiles import SandboxProfilesRepository
from embry0.storage.repositories.skills import SkillSourcesRepository

logger = structlog.get_logger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    config: Embry0Config = app.state.config
    from embry0.observability import configure_structlog

    # json=True in production (auth_dev_mode=False); human-readable in dev
    configure_structlog(json=not config.auth_dev_mode)
    logger.info("embry0_starting")

    # Refuse to start in production with the well-known default Postgres password.
    _check_postgres_password(config)

    # Refuse an empty API_KEY outside AUTH_DEV_MODE, and either dev-mode flag
    # on a deployment with a public origin (#518).
    _check_api_key(config)
    _check_dev_mode_exposure(config, os.environ)

    # Refuse to start with a partially-configured SSO stack (RAV-1069).
    _check_sso_config(config)

    # Refuse to start with an unreadable GITLAB_CA_BUNDLE (spec 1A §3.2).
    gitlab_ca_pem = _load_gitlab_ca_pem(config)
    app.state.gitlab_ca_pem = gitlab_ca_pem

    # Refuse to start without the registry login or the image pins the compose
    # stack configures (#523).
    _configure_image_registry(config, os.environ)

    db = DatabasePool(config.database_url)
    await db.connect()
    await run_migrations(db)

    # The settings document (spec 2026-10-28): copy each organization's
    # settings that moved into a section into its layer, once (spec
    # 2026-10-29, section 9), and load the first snapshot. A failed copy never
    # stops this boot: the budget policy reads the organization's own
    # settings meanwhile and tries the copy again while this one runs. A
    # variable a one-time import read before is no longer read: say so while
    # one is still set (#168).
    from embry0.settings.env import warn_moved_variables
    from embry0.settings.org_import import import_org_settings_once
    from embry0.settings.store import SettingsStore

    app.state.settings = SettingsStore(db)
    try:
        from embry0.services.organizations import MOVED_SETTINGS
        from embry0.storage.repositories.organizations import OrganizationsRepository

        await import_org_settings_once(
            app.state.settings,
            [(org.owner, org.settings) for org in await OrganizationsRepository(db).list_all(include_removed=True)],
            MOVED_SETTINGS,
            audit_log_path=config.audit_log_path,
        )
    except Exception:
        logger.critical("settings_org_import_failed", exc_info=True)
    try:
        await app.state.settings.snapshot()
    except Exception:
        # A loop's own snapshot() reads the document again on its first tick.
        logger.critical("settings_first_read_failed", exc_info=True)
    try:
        warn_moved_variables()
    except Exception:
        logger.warning("settings_env_retired_scan_failed", exc_info=True)
    # #174: a setting a migration took out of a retired column (provider_config.local_max_runs, migration 161) is
    # written into the deployment's document, by the store, which alone writes its text. Never raises.
    from embry0.settings.carried import write_carried_settings

    await write_carried_settings(db, app.state.settings)
    # A deployment that skipped the releases that imported what it kept before
    # the document (a saved budget row, the meter's repositories): say so, at
    # error level and in the audit log; the meter holds its prune meanwhile.
    from embry0.settings.upgrade_check import warn_if_imports_skipped

    await warn_if_imports_skipped(db, audit_log_path=config.audit_log_path)

    # The provider catalogue (#173, ADR 0031): the deployment's overlay of the
    # shipped one, installed for every reader before anything routes a model.
    # A background task (below) picks up a write another process made.
    try:
        from embry0.metrics.loop import NULL_METRICS
        from embry0.services.provider_catalogue_store import CatalogueStore, read_references
        from embry0.storage.repositories.provider_config import ProviderConfigRepository

        tiers_repo = ProviderConfigRepository(db)

        async def catalogue_references(conn: Any) -> Any:
            return await read_references(conn, tiers=tiers_repo.get)

        app.state.provider_catalogue = CatalogueStore(
            db,
            references=catalogue_references,
            audit_log_path=config.audit_log_path,
            metrics=getattr(app.state, "loop_metrics", None) or NULL_METRICS,
        )
        # Once: the custom models this deployment used keep the custom provider's old defaults (#173), before
        # the catalogue that no longer gives them is installed.
        try:
            await app.state.provider_catalogue.import_custom_defaults()
        except Exception:
            logger.error("provider_catalogue_custom_import_failed", exc_info=True)
        await app.state.provider_catalogue.refresh()
    except Exception:
        logger.critical("provider_catalogue_unavailable", exc_info=True)

    # The progression content pack (#176): a stored pack written in an older
    # schema is upgraded here, once, before anything reads it. One that cannot
    # be is left as it is, and reads serve the shipped default and say why.
    from embry0.services.progression_pack_store import upgrade_stored_packs
    from embry0.storage.repositories.progression_packs import ProgressionPacksRepository

    try:
        await upgrade_stored_packs(ProgressionPacksRepository(db))
    except Exception:
        logger.warning("progression_pack_upgrade_failed", exc_info=True)

    # Seed canonical builtin sandbox profiles. Runs after migrations so the
    # sandbox_profiles schema (incl. QA columns from migration 18) is present.
    # The seed always overwrites builtin rows — local edits to a builtin
    # profile are intentionally discarded on every boot.
    from embry0.storage.seeds.sandbox_profiles_builtin import seed_builtin_sandbox_profiles

    await seed_builtin_sandbox_profiles(SandboxProfilesRepository(db))

    # Seed canonical builtin pipeline templates. Runs after migration 24
    # (is_builtin column on pipeline_templates). Idempotent — see
    # pipeline_templates_builtin.py.
    from embry0.storage.seeds.pipeline_templates_builtin import seed_builtin_pipeline_templates

    await seed_builtin_pipeline_templates(PipelineTemplatesRepository(db), settings_db=db)

    # Seed the qa agent definition when it is missing. Insert-if-missing, like
    # every built-in agent: an operator's edit survives a restart, and
    # POST /agents/{type}/reset puts the seed back.
    from embry0.workflows.qa.agent_seed import seed_qa_agent

    await seed_qa_agent(AgentDefinitionsRepository(db))

    # Seed the onboarding agent definition (EMB-50), same insert-if-missing pattern.
    from embry0.workflows.onboard.agent_seed import seed_onboarding_agent

    await seed_onboarding_agent(AgentDefinitionsRepository(db))

    # Seed the pull request reviewer (#30), same insert-if-missing pattern.
    from embry0.workflows.pr_review.agent_seed import seed_pr_reviewer_agent

    await seed_pr_reviewer_agent(AgentDefinitionsRepository(db))

    # Insert any BUILTIN_SEED agents missing from the DB (RAV-604: agents
    # added after a deployment's first migration run — research/analysis/ops).
    # Insert-if-missing only; POST /agents/{type}/reset is the restore path.
    from embry0.storage.seeds.agents_builtin import seed_missing_builtin_agents

    await seed_missing_builtin_agents(AgentDefinitionsRepository(db))

    # Builtin skill sources (superpowers pinned by sha, and the inline
    # `local` source). Insert-if-missing; operator edits are kept.
    from embry0.storage.seeds.skill_sources_builtin import seed_builtin_skill_sources

    await seed_builtin_skill_sources(SkillSourcesRepository(db))

    # #278: give every historical watcher proposal a healing case. Idempotent,
    # and fail-open — a ledger gap must never keep the orchestrator down.
    await _backfill_healing_cases(db, config)

    # MinIO — QA artifact storage.
    #
    # Two clients because the orchestrator and the sandbox see MinIO via
    # different hostnames:
    #
    # * ``qa_minio`` (internal endpoint, e.g. ``minio:9000``) — used for
    #   bucket admin (ensure bucket / set lifecycle) and also for any
    #   orchestrator-side reads (e.g. dashboard download URLs).
    #
    # * ``qa_minio_sandbox`` (sandbox-facing endpoint, e.g.
    #   ``minio-proxy:9100``) — used by the presign endpoint to mint URLs the
    #   sandbox can actually reach. The hostname is signed into the URL, so
    #   the sandbox's Host header on the resulting PUT must match what the
    #   orchestrator signed. Phase 1.5.
    #
    # The bucket is prepared in the background, retrying until MinIO answers,
    # so neither a slow nor a missing MinIO holds the boot back and a late one
    # needs no restart (#573). The clients are published once it is ready.
    app.state.qa_minio = None
    app.state.qa_minio_sandbox = None
    qa_minio_task: asyncio.Task[None] | None = None
    if config.minio_root_user and config.minio_root_password:
        from embry0.execution.qa.minio_client import QAMinioClient

        qa_minio_task = asyncio.create_task(
            _bring_up_qa_minio(
                app,
                QAMinioClient(
                    endpoint=config.minio_endpoint,
                    access_key=config.minio_root_user,
                    secret_key=config.minio_root_password,
                    secure=False,
                ),
                # Sandbox-facing client: same creds, different endpoint. It
                # only mints URLs; the bucket work belongs to the internal one.
                QAMinioClient(
                    endpoint=config.minio_sandbox_endpoint,
                    access_key=config.minio_root_user,
                    secret_key=config.minio_root_password,
                    secure=False,
                ),
                expire_days=config.qa_artifact_retention_days,
            )
        )
    else:
        logger.warning(
            "qa_minio_unconfigured",
            msg="MINIO_ROOT_USER / MINIO_ROOT_PASSWORD not set — QA pipelines will fail.",
        )

    from embry0.execution.qa.token_registry import SandboxTokenRegistry

    app.state.qa_token_registry = SandboxTokenRegistry()

    # Phase 5C: in-process pub/sub for QA run-state changes. The SSE route
    # at GET /api/v1/qa/runs/{run_id}/events subscribes; the orchestrator's
    # subtask_nodes.emit_result_node and qa_orchestrator_node publish.
    # Single-process by design; the dashboard's 15s polling fallback covers
    # any client that connects late or reconnects after a drop.
    from embry0.qa.event_bus import QAEventBus

    app.state.qa_event_bus = QAEventBus()

    # #694: close the traces of the runs the previous process left running, each
    # charged what is known of it (embry0.services.interrupted_runs). Taken
    # before any run of this process can write a running trace of its own, and
    # closed before recovery under a time budget, so an orphaned job's
    # job_finished carries its total with them; what the budget leaves is closed
    # in the background, each trace only while still running.
    interrupted_runs_task: asyncio.Task[Any] | None = None
    interrupted_charges: Any = None
    try:
        from embry0.services.interrupted_runs import (
            STARTUP_BUDGET_SECONDS,
            close_interrupted_runs,
            close_runs,
            kept_charges,
        )
        from embry0.storage.repositories.run_meter import RunMeterRepository
        from embry0.storage.repositories.traces import TracesRepository as _BootTracesRepository

        boot_metrics_for_runs = getattr(app.state, "loop_metrics", None)
        boot_runs = (
            _BootTracesRepository(db, metrics=boot_metrics_for_runs),
            RunMeterRepository(db),
            JobsRepository(db, metrics=boot_metrics_for_runs),
        )
        sweep = await close_interrupted_runs(*boot_runs, boot_metrics_for_runs, budget_seconds=STARTUP_BUDGET_SECONDS)
        if sweep.left:
            # What their kept tallies count them comes off a run's budget until each is closed (RunMeter).
            interrupted_charges = await kept_charges(sweep.left, boot_runs[1])
            interrupted_runs_task = asyncio.create_task(
                close_runs(sweep.left, *boot_runs, boot_metrics_for_runs, on_closed=interrupted_charges.closed)
            )
    except Exception:
        logger.exception("interrupted_runs_close_failed")

    # Recover the jobs the previous orchestrator lifecycle left in flight.
    # Lifecycle knowledge lives in the repositories (RAV-1063): fail_orphaned /
    # reopen_stuck_for_jobs are the set-based boot-reconciliation writes.
    # RAV-1221: _init_app_state runs later in this lifespan, so the app.state
    # repos don't exist yet — build repos on the pool directly (same pattern
    # as the Linear-sync wiring below), or every restart skips reconciliation.
    # #307: jobs that can go on are taken back here and started at the end of
    # startup, once the executor and the proxies exist (_recover_jobs below);
    # the rest fail as before.
    recovering: list[dict[str, Any]] = []
    try:
        from embry0.orchestration.restart import take_back_jobs
        from embry0.safety.error_codes import ErrorCode
        from embry0.storage.repositories.issues import IssuesRepository

        boot_jobs_repo = JobsRepository(db, metrics=getattr(app.state, "loop_metrics", None))
        exhausted: list[str] = []
        try:
            recovering, exhausted = await take_back_jobs(boot_jobs_repo, db, max_attempts=config.max_resume_attempts)
        except Exception:
            # Recovery is the extra; failing the orphans is the floor.
            logger.exception("job_recovery_planning_failed")
            recovering = []
        orphan_message = "Orchestrator restarted — job was orphaned"
        # #583: a job queued for a run slot never ran. Since #307 one is
        # started again at boot only when its row records how (launch).
        not_started = "Orchestrator restarted before the job started; nothing ran. Dispatch it again."
        drained = (
            "Orchestrator shut down during the job and could not resume it "
            "(QA, onboard and pr-review jobs, and jobs without a checkpoint, start over). Dispatch it again."
        )
        orphaned_ids = await boot_jobs_repo.fail_orphaned(
            ErrorCode.ORPHANED.value,
            orphan_message,
            never_started_message=not_started,
            keep=[job["job_id"] for job in recovering],
            interrupted_code=ErrorCode.INTERRUPTED_BY_SHUTDOWN.value,
            interrupted_message=drained,
        )
        orphaned_ids += exhausted
        if orphaned_ids:
            logger.warning("recovering_orphaned_jobs", count=len(orphaned_ids), job_ids=orphaned_ids)
            # The executor's credential-use stamp never runs for these jobs;
            # close their open ledger rows here. The app.state repo does not
            # exist yet (built after secrets_provider), so build one on the pool.
            from embry0.storage.repositories.credentials import CredentialsRepository as _BootCredentialsRepo

            boot_credentials_repo = _BootCredentialsRepo(db)
            for jid in orphaned_ids:
                outcome = ErrorCode.RESUME_LIMIT if jid in exhausted else ErrorCode.ORPHANED
                try:
                    await boot_credentials_repo.finish_uses(jid, outcome.value)
                except Exception as exc:  # noqa: BLE001
                    logger.warning("credential_uses_finish_failed", job_id=jid, error=type(exc).__name__)
            # spec 3.5: the orphan path is a terminal transition. Nothing can be
            # subscribed before the server listens, so persist only (bus=None);
            # the WebSocket replay and the REST log serve it.
            from embry0.services.job_events import emit_job_finished

            boot_metrics = getattr(app.state, "loop_metrics", None)
            for jid in orphaned_ids:
                await emit_job_finished(boot_jobs_repo, None, boot_metrics, jid)

            # Also reset any issues stuck in triaging/awaiting_input for these jobs
            reopened = await IssuesRepository(db).reopen_stuck_for_jobs(orphaned_ids)
            logger.info("orphaned_jobs_recovered", count=len(orphaned_ids), issues_reopened=reopened)
    except Exception:
        logger.exception("orphan_recovery_failed")

    # Orphan inputs: purge issue_inputs whose parent job is no longer in
    # awaiting_input or paused. Closes the window where a crash between
    # creating inputs and transitioning job status would leave stale rows.
    # Safe to run unguarded: no executor is live yet (app.state.issue_executor
    # is built below); no concurrent _handle_needs_info can race this DELETE.
    # If future refactors move executor construction earlier, revisit this.
    try:
        purged = await db.execute(
            """
            DELETE FROM issue_inputs
            WHERE job_id IN (
                SELECT job_id FROM jobs
                WHERE status NOT IN ('awaiting_input', 'paused')
            )
            """
        )
        # execute returns a status string like "DELETE 5"; log it for observability
        logger.info("orphan_inputs_purged", status=purged)
    except Exception:
        logger.exception("orphan_inputs_purge_failed")

    # Stale awaiting_input check — surface jobs waiting for user input longer
    # than 24h so ops can nudge the user or clean up dead sessions.
    try:
        stale = await db.fetch(
            """
            SELECT job_id, updated_at
            FROM jobs
            WHERE status = 'awaiting_input'
              AND updated_at < NOW() - INTERVAL '24 hours'
            ORDER BY updated_at ASC
            LIMIT 50
            """
        )
        if stale:
            logger.warning(
                "stale_awaiting_input_jobs",
                count=len(stale),
                oldest_job_id=stale[0]["job_id"] if stale else None,
                msg="Jobs have been awaiting user input for >24h. Consider cancelling or following up.",
            )
    except Exception:
        logger.warning("stale_awaiting_input_check_failed", exc_info=True)

    from embry0.execution.agent_runner import AgentRunner
    from embry0.execution.image_manager import ContainerReaper, SandboxImageManager
    from embry0.execution.image_registry import qualify_image
    from embry0.execution.proxy.manager import ProxyManager
    from embry0.execution.runtime import build_runtime
    from embry0.execution.sandbox_manager import SandboxManager

    # #268: the one place the container runtime is chosen. ``docker`` is its
    # CLI client, for the call sites that are not behind the seam yet.
    runtime = build_runtime(config)
    docker = runtime.client
    # Before anything is built, run or pulled on it: a rootless runtime
    # pointed at the wrong daemon refuses the start here.
    await runtime.verify_daemon()

    # Warn loudly and emit audit rows if any dev-mode bypass is active.
    if config.auth_dev_mode:
        _warn_and_audit_dev_mode("AUTH_DEV_MODE", config.audit_log_path)
    if config.webhook_dev_mode:
        _warn_and_audit_dev_mode("WEBHOOK_DEV_MODE", config.audit_log_path)

    # #248: env vars that look like a misspelled config field.
    _warn_unknown_env_vars(os.environ)

    # The test gate's cleanup assumes the kernel stops a sandbox process from
    # tracing another of the same user; warn and audit when it does not.
    from embry0.execution.runtime.ptrace_scope import warn_if_same_user_ptrace_allowed

    await warn_if_same_user_ptrace_allowed(db, audit_log_path=config.audit_log_path)

    # Resolve PROXY_ADMIN_TOKEN before constructing ProxyManager: the constructor
    # raises ValueError on an empty token, so in auth_dev_mode with PROXY_ADMIN_TOKEN
    # unset this call must run first to generate (and set) a valid token.
    _resolve_proxy_admin_token(config)

    # Validate and cache the Fernet secrets provider — single PBKDF2 derivation
    # per process (390k iterations). Raises RuntimeError in production if the key
    # is missing or still set to the insecure example default.
    app.state.secrets_provider = _resolve_secrets_provider(config)
    # Built here, not in _init_app_state: SandboxManager below needs the resolver.
    _build_credential_registry(app, db)
    from embry0.execution.xai_credential import XaiRefresherRegistry
    from embry0.services.credentials.health import CredentialHealth

    app.state.credential_health = CredentialHealth(app.state.credentials_repo, config)
    app.state.xai_refresher_registry = None
    if config.xai_proxy_enabled:
        app.state.xai_refresher_registry = XaiRefresherRegistry(
            app.state.credentials_repo,
            app.state.secrets_provider,
            health=app.state.credential_health,
        )

    proxy_mgr = ProxyManager(
        docker,
        proxy_admin_token=config.proxy_admin_token,
        image_registry=config.image_registry,
        enroll_ttl_seconds=config.proxy_enroll_ttl_seconds,
    )
    # Spec 3.2: the skills store. Built before SandboxManager, which mounts
    # its trees. Its sync service and the startup sync are wired after
    # _init_app_state, which creates the skill repositories and seeds the
    # builtin sources the startup sync must see.
    from embry0.skills.store import SkillStore

    app.state.skill_store = SkillStore(config.skills_store_path, daemon_root=config.skills_store_daemon_path)
    from embry0.settings.sections.budget import BUDGET
    from embry0.settings.sections.local_models import LOCAL_MODELS
    from embry0.settings.store import section_reader

    sandbox_mgr = SandboxManager(
        docker,
        proxy_manager=proxy_mgr,
        image_registry=config.image_registry,
        github_token=config.github_token,
        # #166 wiring gap (third of three — see #210/#211): without these the
        # GitLab enrollment payload resolved to an empty token and every
        # GitLab clone got "HTTP Basic: Access denied".
        gitlab_token=config.gitlab_token,
        gitlab_url=config.gitlab_url,
        # Spec 1A §3.2: third client — in-sandbox git.
        gitlab_ca_pem=gitlab_ca_pem,
        credential_resolver=app.state.credential_resolver,
        # #522: the repos registry holds the admin's Docker grant. Built here,
        # not taken from app.state: _init_app_state creates repos_repo later.
        # Without it no repo gets the daemon (closed, not open).
        docker_access_registry=ReposRepository(db, default_forge=config.default_forge),
        # Local models: the request cap and timeout each sandbox is enrolled with at the llm-proxy.
        local_models=section_reader(app.state.settings, LOCAL_MODELS),
        # Budget: whether the metering proxies refuse a sandbox's calls outside a run (refuse_calls_outside_runs).
        budget=section_reader(app.state.settings, BUDGET),
        runtime=runtime,
        # Spec 3.3: every sandbox gets the enabled skill sources, read-only.
        # Built here, like the registry above: _init_app_state creates
        # app.state.skill_sources_repo later.
        skill_store=app.state.skill_store,
        skill_sources_repo=SkillSourcesRepository(db),
    )
    loop_metrics = getattr(app.state, "loop_metrics", None)
    # Metering at the proxies: each run is declared to the metering proxies its
    # sandbox is enrolled with, and charged from their tallies, read every 5 s
    # into run_meter (embry0.execution.run_meter). Started once the proxies run.
    from embry0.execution.run_meter import RunMeter
    from embry0.metrics.loop import NULL_METRICS
    from embry0.storage.repositories.run_meter import RunMeterRepository

    run_meter = RunMeter(
        proxy_mgr,
        RunMeterRepository(db),
        metrics=loop_metrics if loop_metrics is not None else NULL_METRICS,
    )
    app.state.run_meter = run_meter
    # The runs the previous process left are charged in their traces only once closed: until then what their kept
    # tallies count them comes off a run's budget (RunMeter.interrupted_spend).
    run_meter.hold_interrupted(interrupted_charges)

    async def _deployment_left() -> dict[str, float]:
        # What the deployment's caps have left, settled runs and background calls charged: the deployment purses are
        # given it on every read of the proxies (RunMeter._refresh_deployment).
        from embry0.storage.repositories.budget_spend import BudgetSpendRepository

        settings = await app.state.budget_policy.settings()
        rollup = await BudgetSpendRepository(db).spend_rollup()
        pending = run_meter.interrupted_spend("")[1]
        caps = {"daily": settings.daily_cap_usd, "monthly": settings.monthly_cap_usd}
        return {key: max(0.0, cap - rollup[key] - pending) for key, cap in caps.items() if cap > 0}

    run_meter.refresh_deployment_with(_deployment_left)
    agent_runner = AgentRunner(
        sandbox_mgr,
        docker,
        on_stale_image=loop_metrics.sandbox_runner_stale_image if loop_metrics is not None else None,
        run_meter=run_meter,
    )
    if loop_metrics is not None:
        from embry0.execution.sandbox_git import set_refusal_observer
        from embry0.orchestration.channels import set_fold_observer

        set_fold_observer(loop_metrics.state_channel_fold)
        set_refusal_observer(loop_metrics.sandbox_git_refused)

    app.state.runtime = runtime
    app.state.docker = docker
    # #334: shared so GET /stats reuses one short-lived digest cache instead
    # of a docker inspect per dashboard poll.
    app.state.qa_base_digest_resolver = BaseImageDigestResolver(runtime)
    app.state.sandbox_manager = sandbox_mgr
    app.state.agent_runner = agent_runner
    app.state.proxy_manager = proxy_mgr

    image_mgr = SandboxImageManager(runtime, image_registry=config.image_registry)
    app.state.image_manager = image_mgr

    # Auto-build sandbox image on startup
    try:
        built = await image_mgr.ensure_image("embry0-sandbox:latest")
        if built:
            logger.info("sandbox_image_auto_built")
        else:
            logger.info("sandbox_image_already_current")
    except Exception as exc:
        logger.warning("sandbox_image_auto_build_failed", error=str(exc))

    # Start container reaper
    # _init_app_state runs later in this lifespan, so app.state.jobs_repo
    # isn't yet set. Construct a fresh JobsRepository here — they're cheap
    # (just hold the DB pool reference). Plan F / Task 9 follow-up.
    from embry0.storage.repositories.issues import IssuesRepository

    reaper = ContainerReaper(
        runtime,
        max_age_hours=24,
        db=db,
        paused_ttl_hours=config.paused_job_ttl_hours,
        awaiting_input_ttl_hours=config.awaiting_input_ttl_hours,
        running_max_wall_hours=config.running_job_max_wall_hours,
        jobs_repo=JobsRepository(db, metrics=loop_metrics),
        issues_repo=IssuesRepository(db),
        database_url=config.database_url,
        sandbox_manager=sandbox_mgr,
    )
    reaper.start()
    app.state.container_reaper = reaper

    # Verify the proxy image is reachable from DinD before starting proxies.
    # The compose stack's init-push-images service tags + pushes the host-built
    # embry0-proxy image to the sidecar registry; DinD pulls on first reference.
    if not await image_mgr.check_proxy_image_present():
        logger.error(
            "proxy_image_missing_in_dind",
            image=qualify_image("embry0-proxy:latest", config.image_registry),
            msg=(
                "embry0-proxy image not present in DinD. Either init-push-images "
                "did not run (check `docker compose logs init-push-images`) or the "
                "host image is missing — run "
                "`docker compose --profile images build && docker compose up -d "
                "--force-recreate init-push-images orchestrator`. With AGENT_RUNTIME=rootless "
                "there is no registry: build the images on the sandbox daemon itself "
                "(DOCKER_HOST=unix:///run/embry0-sandbox/docker.sock docker compose --profile images build)."
            ),
        )

    # Verify sandbox networks are present and restricted. We do NOT auto-create:
    # silently making `sandbox-restricted` without enable_ip_masquerade=false would
    # leave sandboxes with direct internet egress and bypass every credential proxy.
    # The init-sandbox-networks compose service runs setup-sandbox-networks.sh once
    # at stack start. If it didn't run (or its output was clobbered), refuse to boot.
    await runtime.verify_networks()

    # EMB-29: probe DOCKER-USER egress enforcement (helper image + iptables
    # in DinD's netns). Non-fatal by design — enforcement itself fails
    # CLOSED per-sandbox at create time, so an unavailable helper at boot
    # only means an early operator warning instead of a bricked deploy.
    await runtime.verify_policy_ready()

    # EMB-45: build the SuperGrok credential refresher BEFORE starting proxies so a
    # misconfigured credential disables the xai-proxy (grok falls back to the CLI
    # path) rather than launching an un-provisioned proxy that 503s every request.
    app.state.xai_refresher = None
    xai_enabled = config.xai_proxy_enabled
    if xai_enabled:
        try:
            from embry0.execution.xai_credential import DEFAULT_GROK_CLI_STORE, build_refresher

            grok_store = config.xai_grok_cli_store or DEFAULT_GROK_CLI_STORE
            app.state.xai_refresher = await build_refresher(
                store_path=config.xai_credential_path,
                secret_key=config.environment_secret_key,
                old_secret_keys=config.environment_secret_keys_old_list,
                grok_cli_store=grok_store,
            )
            logger.info("xai_refresher_ready")
        except Exception as exc:
            # The file store is a second lineage. Its absence must not stop the
            # proxy: registered accounts push their own tokens. The event name
            # stays so existing log queries still match.
            logger.error("xai_proxy_disabled_credential_error", error_type=type(exc).__name__)
            app.state.xai_refresher = None

    # RAV-1140: context-proxy needs a container allowlist to serve anything;
    # enabled-but-empty is a misconfiguration worth a loud line at startup
    # (the manager then skips the launch and watcher jobs run briefing-only).
    if config.context_proxy_enabled and not config.context_proxy_container_allowlist.strip():
        logger.warning("context_proxy_enabled_without_allowlist")

    # RAV-1056 Phase B: the context-proxy authenticates its upstream
    # logs-query calls with a boot-rotated read-scope service key instead of
    # the master API_KEY — the master no longer leaves the orchestrator.
    # Rotation-per-boot is correct: proxy_mgr.start() recreates the proxy
    # containers, so the previous token has no live consumer. Fail open to
    # the master with a loud line if the table is somehow unavailable.
    # NOTE: _init_app_state (which wires app.state.api_keys_repo) runs later
    # in this lifespan — construct the repository directly on the connected
    # pool here.
    context_proxy_key = config.api_key
    try:
        from embry0.api.deps import CONTEXT_PROXY_SERVICE_KEY

        context_proxy_key = await ApiKeysRepository(db).rotate_service_key(CONTEXT_PROXY_SERVICE_KEY, scope="read")
        logger.info("context_proxy_service_key_rotated")
    except Exception as exc:  # noqa: BLE001
        logger.warning("context_proxy_service_key_rotation_failed", error=str(exc))

    # Start proxy services. A forge counts as present when the registry or the
    # environment holds any credential for it, so a registry-only deployment
    # still gets its proxies.
    has_github = await app.state.credential_resolver.has_forge_credential("github")
    has_gitlab = await app.state.credential_resolver.has_forge_credential("gitlab")
    await proxy_mgr.start(
        anthropic_api_key=config.anthropic_api_key,
        github_token=config.github_token,
        # #166 wiring gap: without these the gitlab-proxy never launched on
        # any deployment, and (with the manager gate above) a GitLab-only
        # deployment had no git-proxy at all.
        gitlab_token=config.gitlab_token,
        gitlab_api_base=f"{config.gitlab_url.rstrip('/')}/api/v4" if has_gitlab else "",
        has_github_credential=has_github,
        has_gitlab_credential=has_gitlab,
        # Spec 1A §3.2: second client — the gitlab-proxy's httpx calls.
        gitlab_ca_pem=gitlab_ca_pem,
        enable_auth_proxy=config.auth_proxy_enabled,
        enable_xai_proxy=xai_enabled,
        enable_context_proxy=config.context_proxy_enabled,
        orchestrator_api_key=context_proxy_key,
        context_container_allowlist=config.context_proxy_container_allowlist,
        context_query_quota=config.context_proxy_query_quota,
        log_redaction_fields=config.log_redaction_fields,
        # Local models (docs/providers.md): the llm-proxy always runs, each sandbox on the custom provider
        # enrolled with its credential's server (ADR 0032).
        model_proxy_max_request_bytes=config.model_proxy_max_request_bytes,
    )

    # #554, #568: a sandbox may reach the proxies just launched and no other
    # sandbox. Written now, not at the first create: the proxies' addresses
    # change with every start, and the paused sandboxes kept from the
    # previous process need the new ones (on sandbox-internet as well as
    # sandbox-restricted). Not fatal, like the egress probe above: create()
    # writes both again and refuses every sandbox while it cannot, and a
    # resume refreshes them before it re-enrolls.
    try:
        await sandbox_mgr.refresh_proxy_policy()
    except Exception as exc:  # noqa: BLE001
        logger.error("sandbox_isolation_unavailable", error=str(exc))
    # #626: a proxy found stopped is recreated, maybe at new addresses, and
    # the rules naming its addresses must follow it.
    proxy_mgr.on_proxy_recreated(sandbox_mgr.refresh_proxy_policy)

    # The proxies run: their tallies are read from now on.
    run_meter.start()

    # Provision the xai-proxy with each registered account so the first grok
    # request doesn't race the background refresh loop.
    if app.state.xai_refresher_registry is not None:
        await _push_initial_xai_token(app.state.xai_refresher_registry, proxy_mgr)

    # Clean up sandbox containers the previous process left behind. Runs after
    # orphan recovery has failed the jobs that restart killed, so the active set
    # is exactly the paused and awaiting-input jobs, whose sandboxes a resume reuses.
    # Its own repository, like orphan recovery: app.state.jobs_repo is set later,
    # by _init_app_state.
    sweep_jobs_repo = JobsRepository(db, metrics=getattr(app.state, "loop_metrics", None))
    await _clean_orphaned_sandboxes(runtime, sandbox_mgr, sweep_jobs_repo)

    # DinD volume reaper (#274). Its first sweep runs immediately, so it is
    # started only now: orphan recovery has already failed the previous
    # lifecycle's jobs (their volumes read as terminal-owned) and the orphaned
    # sandboxes that mounted those volumes were just removed above.
    from embry0.cache.volume_reaper import VolumeReaper
    from embry0.storage.instance_id import fetch_instance_id

    # Stamped on every volume this process creates and required by the reaper
    # before it will consider one. Unresolved (None) is safe in both places:
    # new volumes get no instance label and the reaper matches nothing.
    volume_instance_id: str | None = None
    try:
        volume_instance_id = await fetch_instance_id(db)
        logger.info("volume_instance_id_resolved", instance_id=volume_instance_id)
    except Exception:
        logger.warning("volume_instance_id_unresolved", exc_info=True)
    app.state.volume_instance_id = volume_instance_id
    # The per-repository Maven cache volumes carry this instance's label too.
    sandbox_mgr.instance_id = volume_instance_id

    volume_reaper: VolumeReaper | None = None
    if config.volume_reaper_enabled:
        volume_reaper = VolumeReaper(
            runtime,
            JobsRepository(db),
            # Its own repository: _init_app_state, which sets
            # app.state.qa_volume_state_repo, runs later in this lifespan.
            state_repo=QAVolumeStateRepository(db),
            instance_id=volume_instance_id,
            interval_seconds=config.volume_reaper_interval_seconds,
            dry_run=config.volume_reaper_dry_run,
            adopt_legacy_names=config.volume_reaper_adopt_legacy_names,
            unknown_owner_grace_minutes=config.volume_reaper_unknown_owner_grace_minutes,
            metrics=loop_metrics,
        )
        volume_reaper.start()
    app.state.volume_reaper = volume_reaper

    app.state.background_tasks = set()
    if interrupted_runs_task is not None:
        app.state.background_tasks.add(interrupted_runs_task)
        interrupted_runs_task.add_done_callback(app.state.background_tasks.discard)
    if qa_minio_task is not None:
        app.state.background_tasks.add(qa_minio_task)
        qa_minio_task.add_done_callback(app.state.background_tasks.discard)

    # Keep every registered xAI access token fresh across its lifetime.
    if app.state.xai_refresher_registry is not None:
        _xai_task = asyncio.create_task(
            _xai_token_refresh_loop(
                app.state.xai_refresher_registry,
                proxy_mgr,
                app.state.credential_health,
            )
        )
        app.state.background_tasks.add(_xai_task)
        _xai_task.add_done_callback(app.state.background_tasks.discard)

    # ADR 0032: a custom credential is its server, reached at its own address with its own key. The two variables
    # that once routed every custom run to one root route nothing; each stored custom credential that would not work
    # now is named once, in the log, without holding up the start.
    from embry0.services.local_model_servers import check_custom_servers, warn_retired_upstream

    warn_retired_upstream(config)
    custom_servers_task = asyncio.create_task(
        check_custom_servers(app.state.credentials_repo, app.state.secrets_provider)
    )
    app.state.background_tasks.add(custom_servers_task)
    custom_servers_task.add_done_callback(app.state.background_tasks.discard)

    # GitHub-comment outbound channel — used by ask-user fan-out when an issue
    # is GitHub-synced and "github" is in its notification_channels. The HTTP
    # client is constructed once with base_url + Authorization pre-set so the
    # channel itself is auth-free; closed at shutdown below.
    #
    # Built BEFORE _init_app_state so the channel can be passed into
    # IssueExecutor's constructor via the proper kwarg path (rather than
    # mutating a private attribute on an already-constructed executor).
    import httpx

    from embry0.execution.github_client import GITHUB_API
    from embry0.notifications.github_comment import GitHubCommentChannel

    github_http_headers = {"Accept": "application/vnd.github+json"}
    if config.github_token:
        github_http_headers["Authorization"] = f"Bearer {config.github_token}"
    github_http_client = httpx.AsyncClient(
        base_url=GITHUB_API,
        headers=github_http_headers,
        timeout=httpx.Timeout(connect=5.0, read=15.0, write=10.0, pool=5.0),
        limits=httpx.Limits(max_connections=20, max_keepalive_connections=5),
        transport=httpx.AsyncHTTPTransport(retries=2),
    )
    app.state.github_http_client = github_http_client

    # Item 2: warn when dashboard_public_url is localhost in production. The
    # link in the GitHub comment is unreachable from outside the host
    # otherwise.
    dashboard_url = config.dashboard_public_url or "http://localhost:8200"
    if dashboard_url.startswith("http://localhost") and not (config.auth_dev_mode or config.webhook_dev_mode):
        logger.warning(
            "dashboard_public_url_localhost_in_prod",
            url=dashboard_url,
            msg="GitHub-comment deep-links will be unreachable from outside the host. "
            "Set DASHBOARD_PUBLIC_URL to your dashboard's public URL.",
        )

    from embry0.services.credentials.resolver import forge_token
    from embry0.storage.repositories.issue_inputs import IssueInputsRepository as _CommentInputsRepo

    github_comment_channel = GitHubCommentChannel(
        http_client=github_http_client,
        dashboard_base_url=dashboard_url,
        token_resolver=lambda repo: forge_token(
            app.state.credential_resolver, repo, "github", config.github_token or ""
        ),
        # #253: the channel pins each question to its position in the comment
        # it posts, so inbound "/answer N:" resolves against that render.
        # Built directly over db: app.state.inputs_repo is only assigned by
        # _init_app_state, which runs later in this lifespan.
        inputs_repo=_CommentInputsRepo(db),
    )
    app.state.github_comment_channel = github_comment_channel

    # Native Telegram question channel (reply-to-answer): sends each blocking
    # agent question via the bot and persists the message_id so replies to
    # that message answer the input through /api/v1/telegram/callback. Only
    # built when the bot token + chat id are configured.
    telegram_channel = None
    if config.telegram_bot_token and config.telegram_chat_id:
        from embry0.notifications.channels import TelegramChannel
        from embry0.storage.repositories.issue_inputs import IssueInputsRepository as _InputsRepo

        telegram_channel = TelegramChannel(
            bot_token=config.telegram_bot_token,
            chat_id=config.telegram_chat_id,
            inputs_repo=_InputsRepo(db),
        )
        logger.info("telegram_question_channel_enabled")
    app.state.telegram_channel = telegram_channel

    # RAV-1052: outbound event webhooks (signed POSTs — job.completed/
    # job.failed, watcher.proposed, agent.question). Always constructed;
    # emissions are logged skips until a URL is configured (integration_config
    # row or WEBHOOK_NOTIFY_* env). Built BEFORE _init_app_state so the
    # executor gets it via its constructor, like the github-comment channel.
    from embry0.notifications.webhook import WebhookNotifier
    from embry0.storage.repositories.integration_config import IntegrationConfigRepository as _IntegrationRepo

    webhook_notifier = WebhookNotifier(_IntegrationRepo(db))
    app.state.webhook_notifier = webhook_notifier

    # Slack question channel. Always constructed: the incoming-webhook URL is
    # read per send from integration_config, so a settings save needs no
    # restart. An empty URL is a logged skip, not an error. This is not the
    # signed event webhook above.
    from embry0.notifications.channels import SlackChannel

    slack_channel = SlackChannel(_IntegrationRepo(db))
    app.state.slack_channel = slack_channel

    # EMB-47: Linear trigger + write-back — constructed only when configured.
    # #157: credentials also live in integration_config, so the webhook route
    # re-resolves them per delivery through app.state.linear_provider. This
    # startup instance seeds the outbound write-back paths, which read
    # app.state.linear_sync directly; the route refreshes it when the resolved
    # credentials differ.
    # GitLab trigger (#165) — built only when a GitLab credential exists in
    # the registry or the environment (has_gitlab, from the proxy start
    # above); the route reports "not configured" otherwise.
    app.state.gitlab_sync = None
    if has_gitlab:
        from embry0.execution.gitlab_client import make_gitlab_client
        from embry0.execution.gitlab_client import parse_repo_map as _parse_gitlab_map
        from embry0.services.gitlab_sync import GitLabSyncService

        app.state.gitlab_sync = GitLabSyncService(
            make_gitlab_client(config, credential_resolver=app.state.credential_resolver),
            _parse_gitlab_map(config.gitlab_repo_map),
        )
        logger.info(
            "gitlab_sync_enabled", gitlab_url=mask_url_credentials(config.gitlab_url), private_ca=bool(gitlab_ca_pem)
        )

    from embry0.services.linear_provider import LinearSyncProvider

    app.state.linear_provider = LinearSyncProvider(_IntegrationRepo(db))

    linear_sync = None
    if config.linear_api_key:
        from embry0.services.linear_sync import LinearSyncService, parse_repo_map

        linear_sync = LinearSyncService(config.linear_api_key, parse_repo_map(config.linear_repo_map))
        logger.info("linear_sync_enabled", repo_map=parse_repo_map(config.linear_repo_map))

    from embry0.services.progression_workers import FOLD_WORKERS

    await _init_app_state(
        app,
        db,
        database_url=config.database_url,
        github_token=config.github_token if hasattr(config, "github_token") else None,
        github_comment_channel=github_comment_channel,
        telegram_channel=telegram_channel,
        slack_channel=slack_channel,
        linear_sync=linear_sync,
        webhook_notifier=webhook_notifier,
        audit_log_path=config.audit_log_path,
        config=config,
        sandbox_manager=sandbox_mgr,
        agent_runner=agent_runner,
        proxy_manager=proxy_mgr,
        fold_workers=FOLD_WORKERS,
    )
    # spec 3.5: the reaper was built before the executor existed; it announces
    # each expired job's job_finished through the executor's event path.
    app.state.container_reaper.on_job_finished = app.state.issue_executor._announce_finished
    app.state.container_reaper.on_cancel_wedged = app.state.issue_executor._cancel_wedged_task

    # Seed the log scrubbers with every registry secret before any job runs.
    from embry0.safety.redaction import register_known_secrets, register_redacted_fields

    register_known_secrets(await app.state.credential_resolver.known_secret_values())
    register_redacted_fields(config.log_redaction_fields)
    # The registered owners an owner's env token is checked against where no resolver is wired: a variable two of
    # them read serves neither (embry0.execution.env_token_owners). The resolver records them again each time it
    # reads them.
    from embry0.execution.env_token_owners import note_known_owners

    try:
        note_known_owners(await app.state.credentials_repo.known_owners())
    except Exception:
        logger.warning("credential_env_owners_unread", exc_info=True)

    # Now that _init_app_state has populated the repos and docker is ready,
    # construct SharedVolumeManager and update both the placeholder on app.state
    # and the reference stored in the executor (which was initialized with None
    # earlier when docker was not yet ready).
    real_manager = SharedVolumeManager(
        runtime=app.state.runtime,
        state_repo=app.state.qa_volume_state_repo,
        instance_id=volume_instance_id,
    )
    app.state.qa_shared_volume_manager = real_manager
    app.state.issue_executor._qa_shared_volume_manager = real_manager
    # Same reason (#334): built with docker, threaded into the graph config so
    # QA selection and GET /stats share one digest cache.
    app.state.issue_executor._qa_base_digest_resolver = app.state.qa_base_digest_resolver

    app.state.issue_executor._background_tasks = app.state.background_tasks

    # Spec 3.2: fill the store for every enabled source that has no tree yet
    # (a fresh volume, a new builtin). In the background: a clone must not hold
    # the API back, and sync_missing logs its failures instead of raising.
    from embry0.skills.sync import SkillSourceSync

    app.state.skill_sync = SkillSourceSync(
        app.state.skill_store,
        app.state.skill_sources_repo,
        app.state.inline_skills_repo,
        path_root=config.skills_path_root,
        # A re-sync keeps the older trees; this removes those no sandbox mounts.
        after_publish=sandbox_mgr.gc_skill_trees,
    )
    skill_sync_task = asyncio.create_task(app.state.skill_sync.sync_missing())
    app.state.background_tasks.add(skill_sync_task)
    skill_sync_task.add_done_callback(app.state.background_tasks.discard)

    # Daily orphan checkpoint sweep — purges checkpoint rows for job_ids
    # that no longer exist in the jobs table (covers cases where per-job
    # purge was missed due to an orchestrator crash).
    from embry0.orchestration.checkpoint import sweep_orphan_checkpoints as _sweep_checkpoints

    async def _daily_checkpoint_sweep() -> None:
        while True:
            await asyncio.sleep(86400)  # 24 h
            try:
                n = await _sweep_checkpoints(config.database_url)
                logger.info("orphan_checkpoints_swept", rows_deleted=n)
            except Exception:
                logger.warning("orphan_checkpoint_sweep_failed", exc_info=True)

    sweep_task = asyncio.create_task(_daily_checkpoint_sweep())
    app.state.background_tasks.add(sweep_task)
    sweep_task.add_done_callback(app.state.background_tasks.discard)

    # RAV-1056 Phase C: daily audit retention — prunes audit_log rows and
    # JSONL lines older than AUDIT_RETENTION_DAYS from both sinks.
    from embry0.audit.retention import sweep_audit_retention as _sweep_audit

    async def _daily_audit_retention_sweep() -> None:
        while True:
            await asyncio.sleep(86400)  # 24 h
            try:
                db_n, file_n = await _sweep_audit(
                    app.state.audit_repo, config.audit_log_path, config.audit_retention_days
                )
                logger.info("audit_retention_swept", db_rows_deleted=db_n, jsonl_lines_pruned=file_n)
            except Exception:
                logger.warning("audit_retention_sweep_failed", exc_info=True)

    audit_sweep_task = asyncio.create_task(_daily_audit_retention_sweep())
    app.state.background_tasks.add(audit_sweep_task)
    audit_sweep_task.add_done_callback(app.state.background_tasks.discard)

    # Spec 2026-12-10: a verification run whose job ended with nobody waiting on it (a restart between the job's
    # cancel and its run's stop) is stopped and recorded; a running job's node re-attaches to its own.
    async def _reconcile_verification_runs() -> None:  # pragma: no cover - the loop is exercised by the app
        while True:
            try:
                await app.state.verification_runs.reconcile()
            except Exception:
                logger.warning("verification_runs_reconcile_failed", exc_info=True)
            await asyncio.sleep(600)

    verification_reconcile_task = asyncio.create_task(_reconcile_verification_runs())
    app.state.background_tasks.add(verification_reconcile_task)
    verification_reconcile_task.add_done_callback(app.state.background_tasks.discard)

    # Section 8.1: the verify daemon is checked, and its egress rules tested, now and every ten minutes. With none
    # configured this does nothing.
    async def _check_verify_daemon() -> None:  # pragma: no cover - the loop is exercised by the app
        while True:
            await app.state.verification_backends["local_runner"].check()
            await asyncio.sleep(600)

    verify_daemon_task = asyncio.create_task(_check_verify_daemon())
    app.state.background_tasks.add(verify_daemon_task)
    verify_daemon_task.add_done_callback(app.state.background_tasks.discard)

    # ADR 0017: job log retention. The sweep object always exists, so the
    # admin preview can dry-run it at any number of days; its loop runs when
    # either JOB_LOG_RETENTION_DAYS or JOB_LOG_DELETE_AFTER_DAYS is set (one
    # sweep now, then daily: a deploy more often than daily must not keep
    # postponing it).
    from embry0.services.job_log_retention import JobLogRetentionSweep
    from embry0.storage.repositories.job_log_retention import JobLogRetentionRepository
    from embry0.storage.repositories.verification_runs import VerificationRunsRepository

    app.state.job_log_retention = JobLogRetentionSweep(
        JobLogRetentionRepository(db),
        retention_days=config.job_log_retention_days,
        delete_after_days=config.job_log_delete_after_days,
        # Spec 2026-12-10, section 10: the verification runs' output goes with the job's events.
        verification_runs=VerificationRunsRepository(db),
    )
    if app.state.job_log_retention.enabled:
        job_log_retention_task = asyncio.create_task(app.state.job_log_retention.start())
        app.state.background_tasks.add(job_log_retention_task)
        job_log_retention_task.add_done_callback(app.state.background_tasks.discard)
    logger.info(
        "job_log_retention_configured",
        retention_days=config.job_log_retention_days,
        delete_after_days=config.job_log_delete_after_days,
    )

    # ADR 0017: agent session retention, its own setting because deleting a
    # session ends the resume of a pull request comment follow-up. Same shape.
    from embry0.services.agent_session_retention import AgentSessionRetentionSweep

    app.state.agent_session_retention = AgentSessionRetentionSweep(
        app.state.agent_sessions_repo, retention_days=config.agent_session_retention_days
    )
    if app.state.agent_session_retention.enabled:
        agent_session_retention_task = asyncio.create_task(app.state.agent_session_retention.start())
        app.state.background_tasks.add(agent_session_retention_task)
        agent_session_retention_task.add_done_callback(app.state.background_tasks.discard)
    logger.info("agent_session_retention_configured", retention_days=config.agent_session_retention_days)

    # ADR 0017: QA image retention, the same shape: always built (the preview
    # dry-runs it), looping only with QA_IMAGE_RETENTION_DAYS set. Volumes are
    # recognised by this deployment's instance label, as the volume reaper does.
    from embry0.cache.qa_image_retention import QAImageRetentionSweep

    app.state.qa_image_retention = QAImageRetentionSweep(
        runtime=app.state.runtime,
        image_repo=app.state.qa_image_tags_repo,
        volume_state_repo=app.state.qa_volume_state_repo,
        jobs_repo=app.state.jobs_repo,
        instance_id=volume_instance_id,
        retention_days=config.qa_image_retention_days,
    )
    if app.state.qa_image_retention.enabled:
        qa_image_retention_task = asyncio.create_task(app.state.qa_image_retention.start())
        app.state.background_tasks.add(qa_image_retention_task)
        qa_image_retention_task.add_done_callback(app.state.background_tasks.discard)
    logger.info("qa_image_retention_configured", retention_days=config.qa_image_retention_days)

    # #270: which trigger label dispatch matches on, and whether the DB row,
    # .env or the code default supplied it (DB wins; a shadowed .env warns).
    await app.state.integration_repo.log_effective_trigger_labels()

    # #284: Linear dispatch reconciler — the second look for labeled tickets a
    # lost webhook left without a job. Always constructed; the loop starts
    # unless the mode is `off` or the interval is 0, and each sweep is a no-op
    # while Linear has no API key (credentials are dashboard-editable, so that
    # is asked per sweep). Default mode is `shadow`: decide and log, change
    # nothing.
    from embry0.services.linear_reconciler import ACTOR as _RECONCILER_ACTOR
    from embry0.services.linear_reconciler import LinearDispatchReconciler, ReconcilerSettings
    from embry0.trackers import TriggerContext

    async def _reconciler_sync() -> object | None:
        resolved: object | None
        resolved, _secret = await app.state.linear_provider.resolve()
        return resolved

    async def _reconciler_labels() -> set[str]:
        return set(await _IntegrationRepo(db).get_trigger_labels())

    def _reconciler_context(labels: set[str]) -> TriggerContext:
        return TriggerContext(
            issues_repo=app.state.issues_repo,
            issue_executor=app.state.issue_executor,
            jobs_repo=app.state.jobs_repo,
            dispatch_ledger=app.state.dispatch_ledger,
            trigger_labels=labels,
            # No localhost fallback: a loopback URL is a dead link on a ticket.
            dashboard_base_url=getattr(config, "dashboard_public_url", ""),
            auto_retry=app.state.linear_reconciler.acts,
            # A fixed actor: jobs.dispatched_by is populated, the per-author
            # rate limit applies, and the reconciler's own caps count from it.
            actor=_RECONCILER_ACTOR,
        )

    app.state.linear_reconciler = LinearDispatchReconciler(
        resolve_sync=_reconciler_sync,
        resolve_trigger_labels=_reconciler_labels,
        make_context=_reconciler_context,
        settings=ReconcilerSettings(
            mode=config.linear_reconcile_mode,
            interval_seconds=config.linear_reconcile_interval_seconds,
            startup_delay_seconds=config.linear_reconcile_startup_delay_seconds,
            max_dispatches_per_sweep=config.linear_reconcile_max_dispatches,
            max_dispatches_per_day=config.linear_reconcile_max_dispatches_per_day,
            max_attempts_per_ticket=config.linear_reconcile_max_attempts_per_ticket,
            failure_max_attempts=config.linear_reconcile_failure_max_attempts,
            stale_triaging_minutes=config.linear_reconcile_stale_triaging_minutes,
        ),
        metrics=loop_metrics,
    )
    if app.state.linear_reconciler.enabled:
        reconciler_task = asyncio.create_task(app.state.linear_reconciler.start())
        app.state.background_tasks.add(reconciler_task)
        reconciler_task.add_done_callback(app.state.background_tasks.discard)
    else:
        logger.info(
            "linear_reconciler_disabled",
            mode=config.linear_reconcile_mode,
            interval_seconds=config.linear_reconcile_interval_seconds,
        )

    # #279: merge sync — the read-only GitHub sweep behind the PR webhook. An
    # optional subsystem: whatever goes wrong building it is logged and the
    # orchestrator starts without it (the webhook path still records).
    try:
        from embry0.execution.github_client import GitHubClient
        from embry0.services.merge_sync.sweep import MergeSyncSweep, settings_from_config

        async def _repo_is_on_github(repo: str) -> bool:
            try:
                return str(await app.state.repos_repo.forge_for(repo)) == "github"
            except Exception:
                return False  # unregistered or unreadable: not ours to ask GitHub about

        app.state.merge_sync = MergeSyncSweep(
            # max_attempts=1: ForgeClient's retry policy is built for a
            # request whose caller is waiting. Here the SWEEP is the retry —
            # a 429 retried twice first would sleep up to a minute and burn
            # quota before the budget could see it and stand down.
            client=GitHubClient(
                default_token=config.github_token,
                max_attempts=1,
                credential_resolver=app.state.credential_resolver,
            ),
            recorder=app.state.delivery_recorder,
            delivery_repo=app.state.job_delivery_repo,
            settings=settings_from_config(config),
            is_github=_repo_is_on_github,
        )
        if app.state.merge_sync.enabled:
            merge_sync_task = asyncio.create_task(app.state.merge_sync.start())
            app.state.background_tasks.add(merge_sync_task)
            merge_sync_task.add_done_callback(app.state.background_tasks.discard)
        else:
            logger.info("merge_sync_disabled", mode=config.merge_sync_mode)
    except Exception:
        app.state.merge_sync = None
        logger.critical("merge_sync_unavailable", exc_info=True)

    # RAV-657 (W1d): log-watcher/proposer. The service is always constructed
    # (POST /watcher/run works for deliberate operator runs); the scheduled
    # loop only starts when WATCHER_ENABLED=true.
    from embry0.execution.github_client import GitHubClient
    from embry0.services.healing.deploys import DeployLedgerSync, GitHubAncestry
    from embry0.services.watcher import WatcherService
    from embry0.storage.repositories.log_signatures import LogSignaturesRepository
    from embry0.storage.repositories.watcher_patterns import WatcherPatternsRepository
    from embry0.storage.repositories.watcher_runs import WatcherRunsRepository

    app.state.watcher_runs_repo = WatcherRunsRepository(db)
    # #378: rows written before stacks existed carry repo ''. Claim them for
    # the configured stack once, at startup — no migration can know which
    # stack a deployment was watching. Idempotent and cheap on a fresh DB.
    if getattr(config, "watcher_repo", ""):
        try:
            await app.state.watcher_runs_repo.adopt_unscoped_rows(config.watcher_repo)
        except Exception:
            logger.warning("watcher_row_adoption_failed", exc_info=True)

    app.state.watcher_patterns_repo = WatcherPatternsRepository(db)
    # #378: what embry0 watches, one row per stack. A deployment upgrading
    # from the env-var watcher seeds its stack here once, so nothing changes
    # for it; from then on stacks are managed through the API.
    from embry0.services.watcher_stacks import seed_stacks
    from embry0.storage.repositories.watcher_stacks import WatcherStacksRepository

    app.state.watcher_stacks_repo = WatcherStacksRepository(db)
    try:
        await seed_stacks(app.state.watcher_stacks_repo, config)
    except Exception:
        logger.warning("watcher_stack_seed_failed", exc_info=True)
    # A stack's signature masks are translated with Unicode tables that take about a tenth of a second to build:
    # built here, in a thread, before any stack's masks are read, and not on the event loop by the first request
    # that checks a mask.
    from embry0.services.linear_regex import warm as warm_mask_tables

    await asyncio.to_thread(warm_mask_tables)
    await _audit_refused_signature_masks(app, db, config)
    # #369: the ctor param is optional and nothing ever passed it, so #289's
    # clustering logged a shadow comparison on every tick while log_signatures
    # stayed empty — "is this new?" was unanswerable and #290/#291/#312 had
    # nothing to read. Exactly the check-that-measures-nothing shape CLAUDE.md
    # warns about, which is why a test now pins this argument.
    app.state.log_signatures_repo = LogSignaturesRepository(db)
    from embry0.storage.repositories.signature_parts import SignaturePartsRepository

    app.state.signature_parts_repo = SignaturePartsRepository(db)
    # #378: one watcher per enabled stack. Each gets its stack's view of the
    # config (StackConfig: overrides from the row, everything else global) and
    # its own filer. A stack whose tracker cannot be built gets None and
    # records the error on every tick rather than filing somewhere else.
    from embry0.services.draft_filers import build_filer
    from embry0.services.watcher_stacks import StackConfig, WatcherStack

    auto_acceptor = _watcher_auto_acceptor(app)

    def filer_for(stack: WatcherStack) -> Any:
        return build_filer(
            stack,
            linear_sync=linear_sync,
            github_token=getattr(config, "github_token", "") or "",
            credential_resolver=app.state.credential_resolver,
        )

    from embry0.services.deploy_events import DeployEventService, read_log_signature_observations
    from embry0.services.post_deploy_verify import RegressionPolicy

    def _deploy_sync_for(_repo: str, *, mirror_to_deploy_events: bool = False) -> DeployLedgerSync:
        return DeployLedgerSync(
            app.state.healing_cases,
            app.state.healing_cases_repo,
            GitHubAncestry(
                GitHubClient(
                    default_token=getattr(config, "github_token", "") or "",
                    credential_resolver=app.state.credential_resolver,
                )
            ),
            deploy_events=app.state.deploy_events_repo if mirror_to_deploy_events else None,
        )

    async def _post_deploy_policy_for(_repo: str) -> tuple[bool, RegressionPolicy]:
        from embry0.settings.sections.watcher import WATCHER as _WATCHER_SECTION

        snap = await app.state.settings.snapshot()
        sec = snap.get(_WATCHER_SECTION)
        return (
            bool(sec.post_deploy_verify_enabled),
            RegressionPolicy(verify_window_minutes=int(sec.post_deploy_verify_window_minutes)),
        )

    async def _read_deploy_signatures(repo_slug: str, deployed_at: Any, window_end: Any) -> list[Any]:
        return await read_log_signature_observations(db, repo_slug, deployed_at, window_end)

    app.state.deploy_events_service = DeployEventService(
        app.state.deploy_events_repo,
        deploy_sync_for=lambda repo_slug: _deploy_sync_for(repo_slug, mirror_to_deploy_events=False),
        signature_reader=_read_deploy_signatures,
        policy_for=_post_deploy_policy_for,
    )
    deploy_verify_task = asyncio.create_task(app.state.deploy_events_service.start())
    app.state.background_tasks.add(deploy_verify_task)
    deploy_verify_task.add_done_callback(app.state.background_tasks.discard)

    def _watcher_stage1_model(repo_slug: str) -> Any:
        async def _read() -> str:
            from embry0.services.background_models import background_model as _stage1_bg_model

            lookup = await _stage1_bg_model(app.state.settings, "watcher_classifier")()
            return lookup(repo_slug)

        return _read

    def _watcher_for(stack: WatcherStack) -> WatcherService:
        return WatcherService(
            auto_acceptor=auto_acceptor,
            local_first_model=_watcher_local_first_model(app, stack.repo),
            signature_masks=_watcher_signature_masks(app, stack.repo),
            slop_policy=_watcher_slop_policy(app, stack.repo),
            watcher_settings=_watcher_settings(app),
            stack_reader=_watcher_stack(app, stack.repo),
            filer_for=filer_for,
            cases_repo=app.state.healing_cases_repo,
            case_recorder=app.state.case_recorder,
            # #278: a deploy marker is reported on a case only after the forge
            # confirms the deployed commit contains the case's merge.
            deploy_sync=_deploy_sync_for(stack.repo, mirror_to_deploy_events=True),
            background_calls=lambda: getattr(app.state, "background_calls", None),
            stage1_model_reader=_watcher_stage1_model(stack.repo),
            deploy_events_repo=app.state.deploy_events_repo,
            config=StackConfig(config, stack),
            jobs_repo=app.state.jobs_repo,
            watcher_runs_repo=app.state.watcher_runs_repo,
            integration_repo=app.state.integration_repo,
            executor=app.state.issue_executor,
            filer=filer_for(stack),
            webhook_notifier=webhook_notifier,
            patterns_repo=app.state.watcher_patterns_repo,
            signatures_repo=app.state.log_signatures_repo,
            parts_repo=app.state.signature_parts_repo,
            credential_resolver=app.state.credential_resolver,
            metrics=loop_metrics,
        )

    # #746: the running watchers follow the table without a restart. The fleet builds one per enabled stack now
    # and, every minute, starts the stacks enabled since and stops those disabled or deleted; each watcher reads
    # its own row before every tick. WATCHER_ENABLED still gates every loop: it is the deployment's "is the watcher
    # running at all" switch, while a single stack is silenced by disabling its row. Without it the watchers are
    # still built, for POST /watcher/run.
    from embry0.services.watcher_fleet import WatcherFleet, read_enabled_stacks

    def _first_watcher() -> None:
        # Back-compat for the single-stack callers (POST /watcher/run with no
        # stack, the health check's default): the first stack, or None.
        app.state.watcher_service = next(iter(fleet.services.values()), None)

    async def _read_stacks() -> tuple[list[Any], list[str]]:
        return await read_enabled_stacks(app.state.watcher_stacks_repo)

    fleet = WatcherFleet(
        build=_watcher_for,
        read_stacks=_read_stacks,
        runs_repo=app.state.watcher_runs_repo,
        run_loops=config.watcher_enabled,
        background_tasks=app.state.background_tasks,
        metrics=loop_metrics,
        on_change=_first_watcher,
    )
    # The startup's look: each enabled stack's watcher, its tick timestamps seeded from watcher_runs (#285), so a
    # restart does not read as "never ticked". One stack whose row holds a value too deep to read (#527) is left
    # out and logged critical by name; any other failure to read the table leaves none watched, logged critical.
    await fleet.sync()
    app.state.watcher_fleet = fleet
    app.state.watcher_services = fleet.services
    _first_watcher()
    logger.info("watcher_stacks_loaded", stacks=sorted(fleet.services))

    if loop_metrics is not None:
        # #285: the DB-backed gauges. #448: the cap gauges are per stack, read through the same view the stack's
        # watcher reads its cap and window from, as it reads it now (#746).
        from embry0.metrics.wiring import build_snapshot, verification_runs_state

        loop_metrics.watcher_configured(enabled=config.watcher_enabled, max_open_proposals={})
        app.state.loop_snapshot = build_snapshot(
            loop_metrics,
            healing_cases=app.state.healing_cases,
            healing_cases_repo=app.state.healing_cases_repo,
            jobs_repo=app.state.jobs_repo,
            stacks=fleet.views,
            reconciler_actor=_RECONCILER_ACTOR,
            # Spec 2026-12-10, section 12: the verification runs' state gauges, the overdue dead-man's among them.
            verification_runs=verification_runs_state(
                app.state.verification_runs.repo,
                app.state.verification_backends,
                app.state.settings,
                app.state.repos_repo,
            ),
        )
    fleet_task = asyncio.create_task(fleet.run())
    app.state.background_tasks.add(fleet_task)
    fleet_task.add_done_callback(app.state.background_tasks.discard)

    # #312 (SH-P5.4): confirm-healed. Read-only apart from ticket comments, so
    # it ships on rather than in shadow. Optional like merge sync — whatever
    # goes wrong building it is logged and the orchestrator starts without it.
    try:
        from embry0.execution.github_client import GitHubClient as _ConfirmGitHubClient
        from embry0.services.healing.confirm_sweep import ConfirmHealedSweep, stack_commenter

        team_id = getattr(config, "watcher_linear_team_id", "") or ""
        confirm_github_client = _ConfirmGitHubClient(
            default_token=getattr(config, "github_token", "") or "",
            credential_resolver=app.state.credential_resolver,
        )
        app.state.confirm_healed = ConfirmHealedSweep(
            cases_repo=app.state.healing_cases_repo,
            cases_service=app.state.healing_cases,
            signatures_repo=app.state.log_signatures_repo,
            config=config,
            case_commenter=stack_commenter(
                stacks_repo=app.state.watcher_stacks_repo,
                linear_sync=linear_sync,
                default_team_id=team_id,
                github_client=confirm_github_client,
            ),
            metrics=loop_metrics,
            signature_masks=_stack_signature_masks(app),
            learned_ids=_stack_learned_ids(app),
            decided_ids=_stack_decided_ids(app),
            recorded_spans=app.state.watcher_runs_repo.recorded_spans,
        )
        if app.state.confirm_healed.enabled:
            confirm_task = asyncio.create_task(app.state.confirm_healed.start())
            app.state.background_tasks.add(confirm_task)
            confirm_task.add_done_callback(app.state.background_tasks.discard)
        else:
            logger.info("confirm_healed_disabled")
    except Exception:
        app.state.confirm_healed = None
        logger.critical("confirm_healed_unavailable", exc_info=True)

    # Daily digest: one summary a day of what embry0 did, in place of a
    # notification per watcher analysis job. Optional like the sweeps above.
    try:
        from embry0.services.digest import DailyDigestService
        from embry0.storage.repositories.digest import DigestRepository

        app.state.daily_digest = DailyDigestService(repo=DigestRepository(db), notifier=webhook_notifier, config=config)
        if app.state.daily_digest.enabled:
            digest_task = asyncio.create_task(app.state.daily_digest.start())
            app.state.background_tasks.add(digest_task)
            digest_task.add_done_callback(app.state.background_tasks.discard)
        else:
            logger.info("daily_digest_disabled")
    except Exception:
        app.state.daily_digest = None
        logger.critical("daily_digest_unavailable", exc_info=True)

    # ADR 0016: organization rediscovery on a schedule. A discovery run lives
    # in the process that started it, so one a previous process left running
    # was cut off by the restart; it is closed first, or it would hold off
    # every later run for its owner. The loop then starts runs through the
    # function POST /orgs/{owner}/discover uses, for the owners whose
    # rediscover_hours setting is on (it is off by default).
    try:
        from embry0.api.v1.organizations import app_request, start_discovery
        from embry0.services.org_rediscovery import ACTOR as _REDISCOVERY_ACTOR
        from embry0.services.org_rediscovery import OrgRediscoveryLoop
        from embry0.services.organizations import Organization as _Organization

        interrupted = await app.state.org_repos_repo.fail_interrupted_runs()
        if interrupted:
            logger.warning("org_discovery_runs_interrupted", run_ids=interrupted)

        async def _start_scheduled_discovery(org: _Organization) -> dict[str, Any]:
            return await start_discovery(app_request(app), org, actor=_REDISCOVERY_ACTOR)

        app.state.org_rediscovery = OrgRediscoveryLoop(
            organizations=app.state.organizations_repo,
            runs=app.state.org_repos_repo,
            start_run=_start_scheduled_discovery,
        )
        rediscovery_task = asyncio.create_task(app.state.org_rediscovery.start())
        app.state.background_tasks.add(rediscovery_task)
        rediscovery_task.add_done_callback(app.state.background_tasks.discard)
    except Exception:
        app.state.org_rediscovery = None
        logger.critical("org_rediscovery_unavailable", exc_info=True)

    # ADR 0020: the context audit on a schedule. For the repositories whose
    # context_audit.days resolves to a number of days (off by default; #170
    # moved it from the organization row into the settings document), the
    # loop reads each one's default branch with its organization's credential
    # and starts a context-audit job, the way POST /jobs starts one, for each
    # that is due. GET /orgs/{owner}/context-audit reads through the same loop.
    try:
        from embry0.api.v1.organizations import app_request as _audit_request
        from embry0.api.v1.organizations import org_forge_client
        from embry0.services.background_models import background_model as _audit_background_model
        from embry0.services.context_audit import ACTOR as _CONTEXT_AUDIT_ACTOR
        from embry0.services.context_audit import ContextAuditLoop, start_context_audit_job
        from embry0.services.context_audit import RepoContext as _RepoContext
        from embry0.services.organizations import Organization as _AuditedOrganization

        _context_audit_models = _audit_background_model(app.state.settings, "context_audit")

        async def _context_audit_client(org: _AuditedOrganization) -> Any:
            return await org_forge_client(_audit_request(app), org)

        async def _context_audit_gate() -> Any:
            # Asked before each start (#284): a refusal writes no job. With no
            # executor the start itself refuses ("executor not initialized").
            executor = getattr(app.state, "issue_executor", None)
            return None if executor is None else await executor.dispatch_refusal(actor=_CONTEXT_AUDIT_ACTOR)

        async def _start_context_audit(
            context: _RepoContext, budget_usd: float, open_pr: bool, run_with: Any = None, forced: bool = False
        ) -> str:
            return await start_context_audit_job(
                context,
                jobs=app.state.jobs_repo,
                executor=getattr(app.state, "issue_executor", None),
                templates=app.state.templates_repo,
                budget_usd=budget_usd,
                open_pr=open_pr,
                db=db,
                audit_log_path=config.audit_log_path,
                run_with=run_with,
                forced=forced,
                # Scheduled audits prefer background_models.context_audit (else its default) as the
                # repository reads it, from the settings document at each start (#164).
                local_first_model=(await _context_audit_models())(context.repo) or None,
            )

        app.state.context_audit = ContextAuditLoop(
            organizations=app.state.organizations_repo,
            registry=app.state.repos_repo,
            jobs=app.state.jobs_repo,
            client_for=_context_audit_client,
            start_job=_start_context_audit,
            ask_gate=_context_audit_gate,
            # The caps are the settings document's `budget` section, each
            # organization's layer over the deployment's, read every tick
            # through the budget policy (an organization's own settings until
            # its layer imported them).
            budget=app.state.budget_policy.view,
        )
        context_audit_task = asyncio.create_task(app.state.context_audit.start())
        app.state.background_tasks.add(context_audit_task)
        context_audit_task.add_done_callback(app.state.background_tasks.discard)
    except Exception:
        app.state.context_audit = None
        logger.critical("context_audit_unavailable", exc_info=True)

    # Leads (spec 2026-10-25): every finder on every repository someone answers
    # for (owners set, or a watched stack) and enrolled in background.leads
    # (#165), read with its organization's credential; what they find is
    # offered as owner proposals. The loop always runs and reads the settings
    # document's `leads` section every look (spec 2026-10-28), each
    # repository through its organization's layer (spec 2026-10-29), so
    # turning leads on, or changing what they read, needs no restart; it does
    # nothing while `leads.enabled` is false. A pass reads its repositories'
    # enrollment from the snapshot its `leads` section came from. POST
    # /leads/run runs one pass by hand either way.
    app.state.leads_loop = None
    try:
        from embry0.api.trigger_context import resolve_trigger_labels
        from embry0.api.v1.organizations import app_request as _leads_request
        from embry0.api.v1.organizations import org_own_forge_client as _leads_forge_client
        from embry0.services.background_scope import enrollment as _leads_enrollment
        from embry0.services.background_scope import registered_reader as _leads_registered
        from embry0.services.leads.loop import LeadsLoop
        from embry0.settings.layers import SnapshotSection
        from embry0.settings.sections.leads import LEADS as _LEADS
        from embry0.settings.sections.leads import LeadsSettings
        from embry0.settings.store import scoped_reader as _leads_reader

        _leads_candidates = _leads_registered(app.state.repos_repo)

        async def _lead_targets(section: SnapshotSection[LeadsSettings]) -> list[str]:
            # The repositories enrolled in background.leads (#165), of those someone answers for (owners
            # set, or a watched stack), read from the snapshot the pass's `leads` section came from
            # (the scoped_reader's Scoped, a SnapshotSection), so one pass reads one snapshot.
            enrolled = _leads_enrollment(section.snapshot)
            owned = await app.state.proposals_repo.owners()
            stacks = [s.repo for s in await app.state.watcher_stacks_repo.list_all(enabled_only=True)]
            return enrolled.scope("leads", await _leads_candidates(), among=[*owned, *stacks])

        async def _lead_forge(repo: str) -> str | None:
            forge = await app.state.repos_repo.forge_or_none(repo)
            return str(forge) if forge else None

        async def _lead_client(repo: str) -> Any:
            org = await app.state.organizations_repo.get(repo.split("/", 1)[0])
            if org is None or org.status != "active":
                return None
            # The client of the organization's own forge: GitHub's, or the deployment's GitLab (#181). None when the
            # repository is registered on another forge, so no finder reads one forge's repository with the other's.
            if org.forge != await _lead_forge(repo):
                return None
            return await _leads_forge_client(_leads_request(app), org)

        async def _lead_trackers() -> dict[str, Any]:
            # The tracker registry's, with Linear resolved now (DB over env), as its webhook route resolves it:
            # the registry's Linear is refreshed only by a delivery.
            registry = app.state.trackers
            found: dict[str, Any] = {name: registry.get(name) for name in registry.names()}
            provider = getattr(app.state, "linear_provider", None)
            resolved = (await provider.resolve())[0] if provider is not None else None
            if resolved is not None:
                found["linear"] = resolved
            return found

        async def _lead_tracked(tracker: str, repo: str, key: str) -> bool:
            return await app.state.issues_repo.get_by_tracker_ref(tracker, repo, key) is not None

        async def _lead_triggers() -> list[str]:
            return await resolve_trigger_labels(_leads_request(app))

        app.state.leads_loop = LeadsLoop(
            settings=_leads_reader(app.state.settings, _LEADS),
            leads=app.state.leads_repo,
            targets=_lead_targets,
            client_for=_lead_client,
            forge_of=_lead_forge,
            trackers=_lead_trackers,
            tracked=_lead_tracked,
            trigger_labels=_lead_triggers,
            # Spec 2026-11-10: the areas embry0 keeps, never a file of the repository.
            areas_for=app.state.areas.areas_for,
            metrics=getattr(app.state, "loop_metrics", None),
        )
        leads_task = asyncio.create_task(app.state.leads_loop.start())
        app.state.background_tasks.add(leads_task)
        leads_task.add_done_callback(app.state.background_tasks.discard)
    except Exception:
        app.state.leads_loop = None
        logger.critical("leads_unavailable", exc_info=True)

    # The provider catalogue another process writes is installed here within
    # REFRESH_SECONDS (embry0.services.provider_catalogue_store).
    store = getattr(app.state, "provider_catalogue", None)
    if store is not None:
        refresher = asyncio.create_task(_refresh_provider_catalogue(store))
        app.state.background_tasks.add(refresher)
        refresher.add_done_callback(app.state.background_tasks.discard)
    # OpenRouter's live model list (docs/providers.md): the stored list is put
    # in force now, and read again on OpenRouter's refresh_hours while the
    # provider catalogue turns it on. Without one, OpenRouter's entry in the
    # catalogue serves.
    try:
        from embry0.api.v1.config import job_key_resolver
        from embry0.services.openrouter_catalog import OpenRouterCatalogService, enabled, refresh_hours
        from embry0.storage.repositories.provider_catalogs import ProviderCatalogsRepository

        app.state.openrouter_catalog = OpenRouterCatalogService(
            ProviderCatalogsRepository(db),
            resolve_secret=job_key_resolver(app.state),
            interval_hours=refresh_hours,
            enabled=enabled,
        )
        await app.state.openrouter_catalog.load()
        # It reads the list while the catalogue turns OpenRouter on, every refresh_hours, and looks again each minute.
        catalog_task = asyncio.create_task(app.state.openrouter_catalog.start())
        app.state.background_tasks.add(catalog_task)
        catalog_task.add_done_callback(app.state.background_tasks.discard)
    except Exception:
        app.state.openrouter_catalog = None
        logger.critical("openrouter_catalog_unavailable", exc_info=True)

    # Merge approvals (#319 phase 2): a job's PR on an enabled repo is asked
    # about in the operator's approval chat, and a relayed "merge it" is
    # checked and merged here. The executor holds it as an optional
    # attribute, so without this assignment jobs finish normally and nobody
    # is ever asked (tests/unit/api/test_merge_approvals_wiring.py pins it).
    try:
        from embry0.execution.github_client import GitHubClient as _MergeGitHubClient
        from embry0.services.merge_approvals import MergeApprovalService
        from embry0.storage.repositories.job_verifications import JobVerificationsRepository
        from embry0.storage.repositories.merge_approvals import MergeApprovalsRepository
        from embry0.workflows.verification_runs.merges import MergeRuns

        app.state.merge_approvals = MergeApprovalService(
            repo=MergeApprovalsRepository(db),
            github=_MergeGitHubClient(
                default_token=getattr(config, "github_token", "") or "",
                credential_resolver=app.state.credential_resolver,
            ),
            notifier=webhook_notifier,
            config=config,
            verifications=JobVerificationsRepository(db),
            cases=app.state.healing_cases_repo,
            jobs=app.state.jobs_repo,
            # Spec 2026-12-10, 9.5: the verification run of an ask's head, and a run for a head that has none.
            verification_runs=MergeRuns(app.state.verification_runs, app.state.settings),
        )
        app.state.issue_executor._merge_approvals = app.state.merge_approvals
        # The sweep posts recorded asks once CI settles and retires the ones
        # nobody answered. Without it no ask ever reaches the chat.
        merge_sweep_task = asyncio.create_task(app.state.merge_approvals.start())
        app.state.background_tasks.add(merge_sweep_task)
        merge_sweep_task.add_done_callback(app.state.background_tasks.discard)
        logger.info(
            "merge_approvals_ready",
            mode=app.state.merge_approvals.mode,
            repos=sorted(app.state.merge_approvals.repos),
            chat_configured=bool(app.state.merge_approvals.chat_id),
        )
        # An empty repo list is a valid configuration (nothing is asked
        # about) and also exactly what a deployment that relied on the old
        # code default looks like after that default was emptied. Say so.
        if not app.state.merge_approvals.repos:
            logger.warning(
                "merge_approvals_no_repos",
                hint="MERGE_APPROVAL_REPOS is empty: no PR will be asked about",
            )
    except Exception:
        app.state.merge_approvals = None
        logger.critical("merge_approvals_unavailable", exc_info=True)

    # RAV-1092: comment-driven dispatch. Always constructed (the service's
    # own gate handles COMMENT_DISPATCH_ENABLED); the webhook handler picks
    # it up from app.state.
    from embry0.services.comment_dispatch import CommentDispatchService

    app.state.comment_dispatch = CommentDispatchService(
        config=config,
        jobs_repo=app.state.jobs_repo,
        agent_sessions_repo=app.state.agent_sessions_repo,
        executor=app.state.issue_executor,
        credential_resolver=app.state.credential_resolver,
        case_recorder=app.state.case_recorder,
    )
    if config.comment_dispatch_enabled:
        logger.info(
            "comment_dispatch_enabled",
            tag=config.comment_dispatch_tag,
            author_roles=config.comment_dispatch_author_roles,
        )

    # #30: pull request review. Always constructed: each repo's own
    # pr_review.enabled is the gate, and the webhook handlers find it here.
    # GitLab gets a client only when a GitLab credential exists (gitlab_sync
    # is built under the same condition); a GitLab comment command is then
    # refused as gitlab_not_configured, and so is a GitLab ready event under
    # pr_review.ready_authors "team" (reason author_not_on_team, detail
    # gitlab_not_configured), since the author's access cannot be checked.
    from embry0.execution.github_client import GitHubClient as _ReviewGitHubClient
    from embry0.services.pr_review.dispatcher import PrReviewDispatcher
    from embry0.storage.repositories.pr_reviews import PrReviewsRepository

    pr_review_gitlab = None
    if getattr(app.state, "gitlab_sync", None) is not None:
        from embry0.execution.gitlab_client import make_gitlab_client as _review_gitlab_client

        pr_review_gitlab = _review_gitlab_client(config, credential_resolver=app.state.credential_resolver)
    app.state.pr_review_dispatcher = PrReviewDispatcher(
        config=config,
        repos_repo=app.state.repos_repo,
        prefs_repo=app.state.repo_preferences_repo,
        jobs_repo=app.state.jobs_repo,
        reviews_repo=PrReviewsRepository(db),
        executor=app.state.issue_executor,
        github=_ReviewGitHubClient(
            default_token=getattr(config, "github_token", "") or "",
            credential_resolver=app.state.credential_resolver,
        ),
        gitlab=pr_review_gitlab,
    )

    if config.telegram_bot_token and getattr(config, "telegram_webhook_url", ""):
        import secrets

        from embry0.notifications.telegram import register_webhook

        webhook_url = f"{config.telegram_webhook_url.rstrip('/')}/api/v1/telegram/callback"
        app.state.telegram_webhook_secret = secrets.token_hex(32)
        await register_webhook(config.telegram_bot_token, webhook_url, secret_token=app.state.telegram_webhook_secret)
        # register_webhook raises on failure (which propagates out of lifespan and
        # crashes startup). The runtime handler additionally fail-closes with 503
        # if app.state.telegram_webhook_secret is somehow empty at request time.
    else:
        app.state.telegram_webhook_secret = ""

    # #307: the jobs boot took back above, now that the executor, the proxies
    # and the volume manager exist. Each runs as an ordinary job task.
    _start_recovered_jobs(app.state.issue_executor, recovering)
    # #499: a job whose last answer was recorded just before a drain refused its resume waits with no
    # question left; it goes on now, as that answer would have resumed it.
    await _resume_answered_waits(app.state.issue_executor)

    # Spent account waits (spec 2026-10-25): goes on with the jobs parked for
    # an LLM account once it is ready again. After recovery, which never takes
    # a parked job: it reads paused.
    from embry0.services.account_waits import AccountWaitLoop

    app.state.account_waits = AccountWaitLoop(
        jobs=app.state.jobs_repo,
        executor=app.state.issue_executor,
        resolver=getattr(app.state, "credential_resolver", None),
    )
    account_wait_task = asyncio.create_task(app.state.account_waits.start())
    app.state.background_tasks.add(account_wait_task)
    account_wait_task.add_done_callback(app.state.background_tasks.discard)

    # Background models (#164): the briefs and the Slop-O-Meter's judgments
    # each read their own key of the settings document's background_models
    # section every tick, and call it outside any job through one
    # BackgroundCalls: the repository's key, the budget caps the gate holds
    # jobs to, and the spend recorded where the caps and /stats count it.
    from embry0.orchestration.budget_gate import build_budget_gate
    from embry0.services.background_models import BackgroundCalls
    from embry0.services.local_slots import CallSlots, LocalSlots, local_cap
    from embry0.settings.sections.local_models import LOCAL_MODELS
    from embry0.storage.repositories.background_spend import BackgroundSpendRepository
    from embry0.storage.repositories.local_model_leases import LocalModelLeasesRepository

    async def local_model_cap() -> int:
        return local_cap((await app.state.settings.snapshot()).get(LOCAL_MODELS))

    app.state.background_calls = BackgroundCalls(
        resolver=getattr(app.state, "credential_resolver", None),
        spend=BackgroundSpendRepository(db),
        # The gate the executor's dispatches ask, built by the one factory both use, over the
        # application's budget policy: the operator's caps, never the section's code defaults.
        gate=build_budget_gate(app.state.budget_policy),
        # A call to the operator's own server holds one of its slots, the leases agent runs take (#174).
        local_slots=CallSlots(
            slots=LocalSlots(LocalModelLeasesRepository(db)),
            cap=local_model_cap,
        ),
    )
    # #897: single-call background distiller turning human feedback into repo decision memories.
    from embry0.services.background_models import background_model as _bg_model
    from embry0.services.decision_memory_distiller import (
        DecisionMemoryDistiller,
    )
    from embry0.services.decision_memory_distiller import (
        load_decision_memory_block as _load_memory_block,
    )

    app.state.decision_memory_distiller = DecisionMemoryDistiller(
        memories=app.state.decision_memories_repo,
        calls=app.state.background_calls,
        model_reader=_bg_model(app.state.settings, "decision_memory"),
    )

    # Proposal briefs (spec 2026-10-25): writes each owner proposal in plain
    # words on its model, a few a minute (constants, #168); the feed only reads
    # them. The held tickets (below their repository's `leads.ask_min`) come
    # last. Each tick reads its model and the leads section from one settings
    # snapshot, and its prompt from the proposal-brief agent definition (#166).
    from embry0.api.v1.proposals import open_proposals
    from embry0.services.proposal_briefs import ProposalBriefWriter, brief_settings

    def _throttled_briefs() -> frozenset[tuple[str, str]]:
        loop = getattr(app.state, "leads_loop", None)
        getter = getattr(loop, "throttled_digest_only", None)
        return getter() if callable(getter) else frozenset()

    app.state.proposal_brief_writer = ProposalBriefWriter(
        proposals=lambda: open_proposals(app.state),
        settings=brief_settings(app.state.settings, app.state.agent_defs_repo),
        briefs=app.state.proposal_briefs_repo,
        calls=app.state.background_calls,
        throttled=_throttled_briefs,
    )
    brief_task = asyncio.create_task(app.state.proposal_brief_writer.start())
    app.state.background_tasks.add(brief_task)
    brief_task.add_done_callback(app.state.background_tasks.discard)

    # Job briefs (spec 2026-10-26): live jobs first, then the last week's, on
    # the same brief writer: each tick reads its model from one settings
    # snapshot and its prompt from the job-brief agent definition (#166).
    from embry0.services.job_briefs import JobBriefWriter, job_brief_settings

    app.state.job_brief_writer = JobBriefWriter(
        store=app.state.job_briefs_repo,
        settings=job_brief_settings(app.state.settings, app.state.agent_defs_repo),
        calls=app.state.background_calls,
    )
    job_brief_task = asyncio.create_task(app.state.job_brief_writer.start())
    app.state.background_tasks.add(job_brief_task)
    job_brief_task.add_done_callback(app.state.background_tasks.discard)

    # The Slop-O-Meter (spec 2026-10-26): each enrolled repository's history,
    # read a bounded batch a tick from a bare mirror fetched with its
    # organization's credential, scored every slop_meter.interval_hours with
    # the slop_meter section as the repository reads it (#169). Outliers are
    # judged on background_models.slop_judge (#164). A repository that leaves
    # its scope loses its mirror and its rows on the next tick (#165).
    from pathlib import Path as _Path

    from fastapi import HTTPException

    from embry0.api.v1.organizations import app_request as _slop_meter_request
    from embry0.api.v1.organizations import org_forge_client as _slop_meter_forge_client
    from embry0.api.v1.organizations import org_token as _slop_meter_token
    from embry0.audit.helpers import emit_audit as _slop_meter_emit_audit
    from embry0.orchestration import dispatch_actors as _slop_meter_actors
    from embry0.services.background_scope import registered_reader, registry_reader
    from embry0.services.slop_meter.loop import SlopMeterLoop, meter_reader, slop_meter_limits
    from embry0.services.slop_meter.loop import moved_bots as slop_meter_moved_bots
    from embry0.services.slop_meter.loop import repo_bots as slop_meter_repo_bots
    from embry0.services.slop_meter.mirror import GitMirror
    from embry0.services.slop_meter.prune import audit_writer as _slop_meter_audit_writer
    from embry0.storage.repositories.background_scope import ScopeExitsRepository

    async def _slop_meter_org(repo: str) -> Any:
        org = await app.state.organizations_repo.get(repo.split("/", 1)[0])
        return org if org is not None and org.status == "active" else None

    async def _slop_meter_credential(repo: str) -> tuple[str, str, str] | None:
        org = await _slop_meter_org(repo)
        if org is None:
            return None
        try:
            token = await _slop_meter_token(_slop_meter_request(app), org)
        except HTTPException:
            return None
        return org.forge, token, str(config.gitlab_url or "")

    async def _slop_meter_client(repo: str) -> Any:
        org = await _slop_meter_org(repo)
        if org is None or org.forge != "github":
            return None
        try:
            return await _slop_meter_forge_client(_slop_meter_request(app), org)
        except HTTPException:
            return None

    async def _slop_meter_bots(repo: str) -> list[str]:
        return await slop_meter_repo_bots(
            repo,
            prefs=app.state.repo_preferences_repo,
            orgs=app.state.organizations_repo,
            credentials=app.state.credentials_repo,
        )

    async def _slop_meter_moved_bots(repo: str, snapshot: Any) -> list[str]:
        # An organization whose layer has not imported its slop_meter_bots yet (a first start whose copy failed)
        # still reads them from its row, and its copy is tried again (#169); as of the tick's snapshot (#575).
        return await slop_meter_moved_bots(
            repo, snapshot, orgs=app.state.organizations_repo, moved=app.state.budget_policy.moved_values_at
        )

    app.state.slop_meter = SlopMeterLoop(
        # The registered repositories, of which each tick reads the active ones enrolled in
        # background.slop_meter (#165), keeps what it read of every enrolled one, active or not, and
        # removes what it kept of the rest background.prune_after_days after they left (recorded in
        # background_scope_exits, each removal audited); the enrollment, the judge's model
        # (background_models.slop_judge) and the slop_meter section come from one snapshot a tick.
        repos=registry_reader(app.state.repos_repo),
        read=meter_reader(app.state.settings),
        store=app.state.slop_meter_repo,
        mirror=GitMirror(_Path(config.slop_meter_data_path), timeout=config.slop_meter_git_timeout_seconds),
        exits=ScopeExitsRepository(db),
        audit=_slop_meter_audit_writer(
            _slop_meter_emit_audit, db, actor=_slop_meter_actors.SLOP_METER, audit_log_path=config.audit_log_path
        ),
        token_for=_slop_meter_credential,
        client_for=_slop_meter_client,
        bots=_slop_meter_bots,
        moved_bots=_slop_meter_moved_bots,
        calls=app.state.background_calls,
        limits=slop_meter_limits(config),
        # Spec 2026-11-10: each repository's areas as embry0 keeps them, scored as meters of their own.
        areas_of=app.state.areas.areas_of,
    )
    slop_meter_task = asyncio.create_task(app.state.slop_meter.start())
    app.state.background_tasks.add(slop_meter_task)
    slop_meter_task.add_done_callback(app.state.background_tasks.discard)

    # Scout (spec 2026-10-27): read-only jobs pinned to the scout's model,
    # rotating through the repositories enrolled in background.scout (#165)
    # and their areas; each finished job's cracks and weeds become leads. Its
    # model is the settings document's background_models.scout (#164), its
    # policy the `scout` section and its repositories background.scout, all
    # read every tick from one snapshot, so a change to any needs no restart
    # and a tick never mixes two versions; a repository with
    # no model is not scouted.
    from embry0.api.v1.organizations import app_request as _scout_request
    from embry0.api.v1.organizations import org_own_forge_client as _scout_org_client
    from embry0.audit.helpers import emit_audit as _scout_audit
    from embry0.orchestration import dispatch_actors as _scout_actors
    from embry0.services.scout import ScoutHeadReader, ScoutLoop, tick_settings
    from embry0.storage.repositories.scout import ScoutRunsRepository

    async def _scout_forge_client(org: Any) -> Any:
        return await _scout_org_client(_scout_request(app), org)

    _scout_head_sha = ScoutHeadReader(
        organizations=app.state.organizations_repo,
        client_for=_scout_forge_client,
    )

    async def _scout_gate() -> Any:
        executor = getattr(app.state, "issue_executor", None)
        if executor is None:
            return "executor not initialized"
        return await executor.dispatch_refusal(actor=_scout_actors.SCOUT)

    async def _scout_submit(job_id: str, unit: Any, text: str) -> None:
        await _scout_audit(
            db,
            "job_created",
            actor=_scout_actors.SCOUT,
            details={"job_id": job_id, "repo": unit.repo, "pipeline_template": unit.template},
            audit_log_path=config.audit_log_path,
        )
        app.state.issue_executor.submit_job(
            job_id, repo=unit.repo, title=text.splitlines()[0][:200], body=text, kind="scout"
        )

    async def _scout_memories_for(repo: str, area: str | None) -> str:
        return await _load_memory_block(app.state.decision_memories_repo, repo, scope="scout", area=area)

    app.state.scout = ScoutLoop(
        settings=tick_settings(app.state.settings),
        runs=ScoutRunsRepository(db),
        jobs=app.state.jobs_repo,
        leads=app.state.leads_repo,
        # The registered, active repositories; each tick scouts those background.scout enrolls (#165).
        repos=registered_reader(app.state.repos_repo),
        # Spec 2026-11-10: the areas embry0 keeps, never a file of the repository.
        areas_for=app.state.areas.areas_for,
        ask_gate=_scout_gate,
        submit=_scout_submit,
        head_sha_for=_scout_head_sha,
        memories_for=_scout_memories_for,
    )
    scout_task = asyncio.create_task(app.state.scout.start())
    app.state.background_tasks.add(scout_task)
    scout_task.add_done_callback(app.state.background_tasks.discard)

    # #175: no code reads a repository's old areas file any more. A deployment that upgraded past the builds
    # that imported them is told which repositories were never read, at error level and in the audit log. In the
    # background, its queries capped: a lock on the ledger delays the warning, never the start.
    from embry0.services.areas_import_check import warn_if_areas_never_imported

    areas_import_check_task = asyncio.create_task(
        warn_if_areas_never_imported(db, audit_log_path=config.audit_log_path)
    )
    app.state.areas_import_check = areas_import_check_task
    app.state.background_tasks.add(areas_import_check_task)
    areas_import_check_task.add_done_callback(app.state.background_tasks.discard)

    # Asks (spec 2026-10-27, decisions): keeps one ask per person a decision
    # waits on, for a chat assistant to send. The loop always runs and reads
    # the settings document's `asks` section every tick (spec 2026-10-28), so
    # turning asks on, or changing their hours, needs no restart; it does
    # nothing while `asks.enabled` is false. It reads the section per
    # repository (spec 2026-10-29), so each ask follows its decision's
    # organization's layer.
    from embry0.api.v1.asks import open_decisions as _ask_decisions
    from embry0.services.ask_loop import AskLoop
    from embry0.settings.sections.asks import ASKS as _ASKS
    from embry0.settings.store import scoped_reader as _scoped_reader

    async def _asked_decisions() -> list[dict[str, Any]]:
        # Every open decision, none cut off by a page's limit, the quests to review included (#273, #296): the
        # feed reads the same.
        return await _ask_decisions(app)

    from embry0.services.owner_people import Directory, directory_of

    async def _ask_people(repos: Iterable[str | None]) -> Directory:
        # The people and each repository's forge, once a tick (#179): who an owner is asked as, and their hours.
        return await directory_of(app.state, repos)

    app.state.ask_loop = AskLoop(
        settings=_scoped_reader(app.state.settings, _ASKS),
        asks=app.state.asks_repo,
        decisions=_asked_decisions,
        people=_ask_people,
    )
    ask_task = asyncio.create_task(app.state.ask_loop.start())
    app.state.background_tasks.add(ask_task)
    ask_task.add_done_callback(app.state.background_tasks.discard)

    # Question cards (spec 2026-12-10): the outbox of interactive chat cards.
    # The sender always runs and reads the settings document's question_cards
    # section every tick, so turning it on, or into a dry run, needs no
    # restart; it sends nothing while question_cards.enabled is false. No
    # interactive channel is set up in this release, so with dry_run off a
    # queued card waits.
    from embry0.interactive.sender import CardSender
    from embry0.settings.sections.question_cards import QUESTION_CARDS as _QUESTION_CARDS
    from embry0.storage.repositories.question_cards import QuestionCardsRepository

    app.state.question_cards_repo = QuestionCardsRepository(db)

    # The Teams bot (spec 2026-12-10, section 7): what POST /api/v1/teams/messages
    # verifies and reads activities with, who a Teams account is, and what
    # installs the app for a person. It refuses every request until the
    # integration configuration names the Teams app, and reads the app and its
    # credential again as they change. The sender is given its installer, which
    # it asks for a card's person with no conversation yet when it could then
    # send the card, but not its channel until card actions (step 3c), so
    # nothing sends a card or installs the app yet.
    from embry0.interactive.teams.runtime import build_teams

    app.state.teams = build_teams(
        integration=app.state.integration_repo,
        credentials=app.state.credentials_repo,
        secrets=app.state.secrets_provider,
        people=app.state.people_repo,
        conversations=app.state.chat_conversations_repo,
    )
    app.state.card_sender = CardSender(
        settings=_scoped_reader(app.state.settings, _QUESTION_CARDS),
        cards=app.state.question_cards_repo,
        conversations=app.state.chat_conversations_repo,
        installers={"teams": app.state.teams.installer},
    )
    card_sender_task = asyncio.create_task(app.state.card_sender.start())
    app.state.background_tasks.add(card_sender_task)
    card_sender_task.add_done_callback(app.state.background_tasks.discard)

    logger.info("embry0_started")
    yield

    logger.info("embry0_stopping")
    # #307: drain first, while every intake loop is still running: from here
    # on a dispatch stays pending for the next boot instead of starting, and
    # the running jobs stop at a checkpoint (or the deadline) and are stamped
    # as interrupted. Only then are the loops and leftover tasks cancelled.
    try:
        await app.state.issue_executor.drain(config.shutdown_drain_seconds)
    except Exception:
        logger.exception("executor_drain_failed")
    from embry0.orchestration.channels import set_fold_observer as _set_fold_observer

    _set_fold_observer(None)
    # Snapshot the task set BEFORE cancelling so the done-callback that
    # removes tasks from the set can't mutate what we're iterating.
    tasks = list(app.state.background_tasks)
    if tasks:
        for task in tasks:
            task.cancel()
        # Bounded wait — don't hang shutdown forever if a task refuses to cancel.
        try:
            await asyncio.wait_for(
                asyncio.gather(*tasks, return_exceptions=True),
                timeout=30,
            )
        except TimeoutError:
            logger.warning(
                "background_tasks_shutdown_timeout",
                remaining=len([t for t in tasks if not t.done()]),
            )
    await reaper.stop()
    distiller = getattr(app.state, "decision_memory_distiller", None)
    if distiller is not None:
        try:
            await distiller.close()
        except Exception:
            logger.warning("decision_memory_distiller_close_failed", exc_info=True)
    if volume_reaper is not None:
        await volume_reaper.stop()
    # EMB-45: the refresh loop was cancelled with the other background tasks above;
    # close the refresher's HTTP client now.
    xai_refresher = getattr(app.state, "xai_refresher", None)
    if xai_refresher is not None:
        try:
            await xai_refresher.aclose()
        except Exception:
            logger.warning("xai_refresher_close_failed", exc_info=True)
    xai_registry = getattr(app.state, "xai_refresher_registry", None)
    if xai_registry is not None:
        try:
            await xai_registry.aclose()
        except Exception:
            logger.warning("xai_refresher_registry_close_failed", exc_info=True)
    # The meter's last read, while the proxies still hold their tallies.
    try:
        await asyncio.wait_for(run_meter.stop(), timeout=30)
    except Exception:
        logger.warning("run_meter_stop_failed", exc_info=True)
    await proxy_mgr.stop()
    teams_runtime = getattr(app.state, "teams", None)
    if teams_runtime is not None:
        try:
            await teams_runtime.aclose()
        except Exception:
            logger.warning("teams_http_client_close_failed", exc_info=True)
    # Close the long-lived GitHub HTTP client used by the github-comment channel.
    gh_client = getattr(app.state, "github_http_client", None)
    if gh_client is not None:
        try:
            await gh_client.aclose()
        except Exception:
            logger.warning("github_http_client_close_failed", exc_info=True)
    # A rollup write still running is rolled back; the next read starts it again.
    progression_service = getattr(app.state, "progression", None)
    if progression_service is not None:
        await progression_service.aclose()
    # Asks still in flight hold no state worth waiting for; the next job asks again.
    merge_approvals = getattr(app.state, "merge_approvals", None)
    if merge_approvals is not None:
        try:
            await merge_approvals.aclose()
        except Exception:
            logger.warning("merge_approvals_close_failed", exc_info=True)
    # RAV-1052: cancel in-flight webhook deliveries + close the notifier's client.
    notifier = getattr(app.state, "webhook_notifier", None)
    if notifier is not None:
        try:
            await notifier.aclose()
        except Exception:
            logger.warning("webhook_notifier_close_failed", exc_info=True)
    # The other unguarded raise in this shutdown. Starlette forwards
    # traceback.format_exc() on lifespan shutdown failure to uvicorn's stdlib
    # logger, so one chained exception becomes two unstructured traceback
    # lines. The proxy rm failures are already caught inside stop() and are
    # not that traceback. Keep a database-close failure structured too.
    try:
        await db.close()
    except Exception:
        logger.warning("database_close_failed", exc_info=True)
    logger.info("embry0_stopped")


async def _resume_answered_waits(executor: Any) -> None:
    """Resume, at boot, the jobs waiting for answers that are all in (#499). Never stops the boot."""
    try:
        await executor.resume_answered_waits()
    except Exception:
        logger.exception("answered_waits_resume_failed")


def _start_recovered_jobs(executor: Any, jobs: list[dict[str, Any]]) -> None:
    """Start the jobs boot recovery took back (#307): resume a checkpointed
    one, launch the others again. One that cannot be started stays in flight
    and the next boot decides again."""
    for job in jobs:
        try:
            if job["action"] == "resume":
                executor.resume_after_restart(job)
            else:
                executor.relaunch(job)
        except Exception:
            logger.exception("job_recovery_start_failed", job_id=job.get("job_id"))
    if jobs:
        logger.info(
            "jobs_recovered_after_restart",
            resumed=[j["job_id"] for j in jobs if j["action"] == "resume"],
            relaunched=[j["job_id"] for j in jobs if j["action"] != "resume"],
        )


def create_app(
    config: Embry0Config | None = None,
    *,
    lifespan_override: Callable[[FastAPI], AbstractAsyncContextManager[None]] | None = None,
) -> FastAPI:
    if config is None:
        config = Embry0Config()

    app = FastAPI(title=API_TITLE, version="0.1.0", lifespan=lifespan_override or lifespan)
    app.state.config = config

    app.add_middleware(
        CORSMiddleware,
        allow_origins=config.allowed_cors_origins_list,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )
    app.add_middleware(
        RateLimitMiddleware,
        requests_per_minute=config.api_rate_limit_per_minute,
        webhook_requests_per_minute=config.webhook_rate_limit_per_minute,
    )
    app.add_middleware(CSRFMiddleware)
    app.add_middleware(BodySizeMiddleware, max_bytes=config.max_webhook_body_bytes)

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok", "service": "embry0"}

    from fastapi import Request
    from fastapi.responses import JSONResponse

    from embry0.safety.error_codes import ErrorCode
    from embry0.services.progression_workers import FoldTimeout
    from embry0.storage.repositories.jobs import OrganizationRemoved, StatusTransitionConflict

    @app.exception_handler(FoldTimeout)
    async def fold_timeout_handler(request: Request, exc: FoldTimeout) -> JSONResponse:
        # The read's worker process was killed and replaced; the next read starts again on a new one.
        return JSONResponse(
            status_code=503,
            content={"detail": "The progression took too long to compute; try again."},
            headers={"Retry-After": "30"},
        )

    @app.exception_handler(StatusTransitionConflict)
    async def status_conflict_handler(request: Request, exc: StatusTransitionConflict) -> JSONResponse:
        return JSONResponse(
            status_code=409,
            content={"detail": "Job or issue status has already changed; retry if needed."},
        )

    @app.exception_handler(OrganizationRemoved)
    async def organization_removed_handler(request: Request, exc: OrganizationRemoved) -> JSONResponse:
        # #721: whichever route asked for the job, the answer says why none started and what brings it back.
        return JSONResponse(
            status_code=409, content={"detail": str(exc), "error_code": ErrorCode.ORGANIZATION_REMOVED.value}
        )

    from embry0.storage.repositories.repos import RegistrationRefused

    @app.exception_handler(RegistrationRefused)
    async def registration_refused_handler(request: Request, exc: RegistrationRefused) -> JSONResponse:
        # Whichever route would have registered it, or stored its QA config: a repository this deployment never
        # registers (a verify repository, spec 2026-12-10, section 17).
        return JSONResponse(
            status_code=422, content={"detail": str(exc), "error_code": ErrorCode.REGISTRATION_REFUSED.value}
        )

    from embry0.storage.database import StoredValueTooDeep

    @app.exception_handler(StoredValueTooDeep)
    async def stored_value_too_deep_handler(request: Request, exc: StoredValueTooDeep) -> JSONResponse:
        # A stored JSONB value the codec does not read (#527): say so, and that it must be replaced.
        return JSONResponse(status_code=409, content={"detail": str(exc)})

    from fastapi.exceptions import RequestValidationError

    from embry0.api.v1.credentials import validation_error_handler

    # A credential body's 422 must not echo the secret back (see the handler).
    # The decorator calls add_exception_handler, whose own signature wants a handler
    # that accepts any Exception; this one takes RequestValidationError.
    app.exception_handler(RequestValidationError)(validation_error_handler)

    _register_routers(app)

    # Prometheus metrics endpoint — LAN-only by network topology (not via
    # cloudflared, not proxied by nginx). #285 adds the self-healing-loop
    # metrics to the same endpoint; see embry0/metrics/.
    from embry0.metrics.wiring import install_metrics

    # Never raises; app.state.loop_metrics is None if it could not install.
    install_metrics(app, config)

    return app
