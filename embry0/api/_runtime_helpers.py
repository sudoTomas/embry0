"""Runtime lifecycle helpers (xAI token refresh, sandbox sweep, MinIO, healing backfill) (#901)."""

from __future__ import annotations

import asyncio
import sys
from typing import TYPE_CHECKING, Any

import structlog
from fastapi import FastAPI

from embry0.config import Embry0Config
from embry0.storage.database import DatabasePool

# EMB-45: how often the orchestrator refreshes + re-pushes the SuperGrok access
# token to the xai-proxy. Must be shorter than the refresher's expiry margin
# (REFRESH_MARGIN_SECONDS = 30m) so the proxy always holds a comfortably-valid
# token across rotations; ensure_fresh() is cheap when the cached token is current.
_XAI_TOKEN_PUSH_INTERVAL_SECONDS = 600
# How often the loop reads the xai-proxy's per-account upstream counts. A stale-token
# 403 is repaired by a forced refresh, so it should not wait a whole push interval.
_XAI_HEALTH_POLL_SECONDS = 60

if TYPE_CHECKING:
    from embry0.execution.qa.minio_client import QAMinioClient
    from embry0.execution.runtime import AgentRuntime

logger = structlog.get_logger(__name__)


async def _push_initial_xai_token(
    registry: object,
    proxy_mgr: object,
    *,
    attempts: int = 5,
    delay_seconds: float = 2.0,
) -> None:
    """Push each registered account's access token, with retries.

    The proxy container's listener can lag the docker-run return by a moment, so a
    single immediate push races it (observed: connection-refused ~200ms after
    start on 2 of 3 boots). A failed initial push isn't fatal — the 10-minute
    refresh loop self-heals — but it leaves grok 503ing until that first tick,
    so retry briefly instead. The file-backed refresher is not called here: it
    would rotate a lineage the registry also holds.
    """
    for attempt in range(1, attempts + 1):
        try:
            refreshed = await registry.refresh_all()  # type: ignore[attr-defined]
            for credential_id, (token, expires_at, seq) in refreshed.items():
                # The number it was fetched with: a push of an older value sent later never replaces it.
                await proxy_mgr.push_xai_token(credential_id, token, expires_at, seq=seq)  # type: ignore[attr-defined]
            return
        except Exception as exc:
            if attempt == attempts:
                logger.error(
                    "xai_proxy_initial_token_push_failed",
                    error_type=type(exc).__name__,
                    attempts=attempts,
                )
                return
            logger.warning(
                "xai_proxy_initial_token_push_retry",
                attempt=attempt,
                error_type=type(exc).__name__,
            )
            await asyncio.sleep(delay_seconds)


async def _clean_orphaned_sandboxes(runtime: AgentRuntime, sandbox_mgr: object, jobs_repo: object) -> None:
    """Destroy the sandbox containers no live job owns (#484).

    A container that outlived the previous process belongs to a job that
    restart killed (orphan recovery has already failed those), unless its job
    is paused or awaiting input: that checkpoint names the container and the
    resume reuses it. Those are spared, using the same active-job set as the
    ContainerReaper. Fails closed like the reaper: without that set nothing is
    destroyed, and the reaper removes true orphans later. Never raises.
    """
    if jobs_repo is None:
        logger.warning("orphaned_container_scan_skipped", reason="no jobs repository")
        return
    try:
        active: set[str] = set(await jobs_repo.fetch_active_sandbox_containers())  # type: ignore[attr-defined]
    except Exception:
        logger.warning("orphaned_container_scan_skipped", reason="active jobs unavailable", exc_info=True)
        return
    try:
        from embry0.execution.sandbox_listing import list_sandbox_containers

        containers = await list_sandbox_containers(runtime, timeout=15)
        total = 0
        failed = 0
        for container_name in (c.name for c in containers):
            if container_name in active:
                logger.info("orphaned_container_kept_for_live_job", container=container_name)
                continue
            total += 1
            logger.info("cleaning_orphaned_container", container=container_name)
            try:
                await sandbox_mgr.destroy(container_name)  # type: ignore[attr-defined]
            except Exception:
                failed += 1
                logger.warning("orphaned_container_cleanup_failed", container=container_name)
        if total:
            logger.info("orphaned_container_cleanup_summary", total=total, failed=failed)
        if failed:
            logger.warning(
                "orphaned_container_cleanup_partial",
                total=total,
                failed=failed,
                msg="Some orphaned containers could not be cleaned up; manual docker rm may be needed.",
            )
    except Exception:
        logger.warning("orphaned_container_scan_failed", exc_info=True)


async def _refresh_provider_catalogue(store: Any) -> None:
    """Install the stored provider catalogue whenever another process wrote it (embry0.services.provider_catalogue_store)."""
    from embry0.services.provider_catalogue_store import REFRESH_SECONDS

    while True:
        await asyncio.sleep(REFRESH_SECONDS)
        try:
            await store.refresh()
        except Exception:
            logger.warning("provider_catalogue_refresh_failed", exc_info=True)


async def _xai_token_refresh_loop(registry: object, proxy_mgr: object, health: object) -> None:
    """Refresh every registered xAI account and push it; act on the proxy's upstream counts.

    The counts are read every ``_XAI_HEALTH_POLL_SECONDS``, the scheduled refresh runs every
    ``_XAI_TOKEN_PUSH_INTERVAL_SECONDS``. Runs until cancelled at shutdown. A per-row failure
    stays inside ``refresh_all``. Anything else is logged and retried on the next tick. The
    file-backed refresher is not called: one lineage must have one owner.
    """
    app_mod = sys.modules.get("embry0.api.app")
    push_interval = getattr(app_mod, "_XAI_TOKEN_PUSH_INTERVAL_SECONDS", _XAI_TOKEN_PUSH_INTERVAL_SECONDS)
    poll_interval = getattr(app_mod, "_XAI_HEALTH_POLL_SECONDS", _XAI_HEALTH_POLL_SECONDS)
    ticks_per_refresh = max(1, push_interval // poll_interval)
    tick = 0
    while True:
        await asyncio.sleep(poll_interval)
        tick += 1
        try:
            if tick % ticks_per_refresh == 0:
                refreshed = await registry.refresh_all()  # type: ignore[attr-defined]
                for credential_id, (token, expires_at, seq) in refreshed.items():
                    await proxy_mgr.push_xai_token(credential_id, token, expires_at, seq=seq)  # type: ignore[attr-defined]
            report = await proxy_mgr.xai_proxy_health()  # type: ignore[attr-defined]
            await _apply_xai_proxy_health(report, registry, proxy_mgr, health)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.error("xai_token_refresh_loop_error", error_type=type(exc).__name__)


async def _apply_xai_proxy_health(report: object, registry: object, proxy_mgr: object, health: object) -> None:
    """Act on one read of the xai-proxy's per-account upstream counts.

    ``stale``: xAI could not validate the access token (embry0/safety/xai_denials.py). A
    refresh fixes that, so the account is force-refreshed and pushed, never quarantined;
    one account's failed refresh does not stop the others. ``429`` quarantines as rate
    limited and ``401`` as auth rejected, 401 last so a window that saw both keeps auth_rejected.
    """
    from embry0.safety.error_codes import ErrorCode

    credentials = report.get("credentials") if isinstance(report, dict) else None
    if not isinstance(credentials, dict):
        return
    for credential_id, bucket in credentials.items():
        if not isinstance(bucket, dict):
            continue
        if int(bucket.get("stale") or 0) > 0:
            try:
                token, expires_at, seq = await registry.refresh_credential(credential_id, force=True)  # type: ignore[attr-defined]
                await proxy_mgr.push_xai_token(credential_id, token, expires_at, seq=seq)  # type: ignore[attr-defined]
                logger.info(
                    "xai_credential_force_refreshed", credential_id=credential_id, stale_hits=bucket.get("stale")
                )
            except Exception as exc:
                logger.warning(
                    "xai_credential_force_refresh_failed", credential_id=credential_id, error_type=type(exc).__name__
                )
        if int(bucket.get("429") or 0) > 0:
            await health.report(credential_id, ErrorCode.PROVIDER_RATE_LIMITED)  # type: ignore[attr-defined]
        if int(bucket.get("401") or 0) > 0:
            await health.report(credential_id, ErrorCode.AUTH_REJECTED)  # type: ignore[attr-defined]


# #278: the backfill reads ~30 proposals and is a no-op after its first run;
# a minute is generous. It must never be what keeps the API from coming up.
HEALING_BACKFILL_TIMEOUT_SECONDS = 60.0


async def _backfill_healing_cases(db: DatabasePool, config: Embry0Config) -> None:
    """Run the #278 watcher-proposal backfill; log and carry on if it fails
    or overruns. Called after run_migrations has released its advisory lock."""
    from embry0.services.healing import backfill
    from embry0.storage.repositories.healing_cases import HealingCasesRepository

    app_mod = sys.modules.get("embry0.api.app")
    timeout = getattr(app_mod, "HEALING_BACKFILL_TIMEOUT_SECONDS", HEALING_BACKFILL_TIMEOUT_SECONDS)
    try:
        await asyncio.wait_for(
            backfill.backfill_watcher_proposals(HealingCasesRepository(db), default_repo=config.watcher_repo),
            timeout=timeout,
        )
    except TimeoutError:
        logger.warning("healing_backfill_timed_out", timeout_seconds=timeout)
    except Exception:
        logger.warning("healing_backfill_failed", exc_info=True)


async def _bring_up_qa_minio(
    app: FastAPI,
    internal: QAMinioClient,
    sandbox: QAMinioClient,
    *,
    expire_days: int,
    retry_delays: tuple[float, ...] = (1, 2, 5, 10, 30),
) -> None:
    """Prepare the QA bucket, retrying until MinIO answers, then publish both clients.

    Runs as a background task so the orchestrator boots without MinIO, and
    compose need not start MinIO first (#573). Until it returns, ``qa_minio``
    stays None: the QA routes answer 503 and a QA run fails fast, as
    before. The executor may already exist by then, so it is updated too.
    """
    await internal.prepare_bucket("qa-artifacts", expire_days=expire_days, retry_delays=retry_delays)
    app.state.qa_minio = internal
    app.state.qa_minio_sandbox = sandbox
    executor = getattr(app.state, "issue_executor", None)
    if executor is not None:
        executor._qa_minio = internal
        executor._qa_minio_sandbox = sandbox
    logger.info("qa_minio_ready", retention_days=expire_days)
