"""First-class deploy event service: idempotent recording, immediate healing anchoring,
and deterministic post-deploy regression verification (#898).
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Awaitable, Callable, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

import structlog

from embry0.interactive.card import Card
from embry0.services.healing.deploys import DeployMarker
from embry0.services.post_deploy_verify import (
    DEFAULT_REGRESSION_POLICY,
    RegressionPolicy,
    SignatureObservation,
    build_regression_card,
    evaluate_post_deploy_regression,
)
from embry0.storage.repositories.deploy_events import DeployEventsRepository, DeploySource

logger = structlog.get_logger(__name__)

SignatureReader = Callable[[str, datetime, datetime], Awaitable[Sequence[SignatureObservation]]]
CardSender = Callable[[dict[str, Any], Card], Awaitable[None]]

_LEVEL_HINT_RE = re.compile(r"\b(FATAL|CRITICAL|CRIT|ERROR|ERR|WARN|WARNING|INFO)\b", re.IGNORECASE)


def _infer_level(template: str) -> str:
    m = _LEVEL_HINT_RE.search(template or "")
    if m is None:
        return "ERROR"
    return m.group(1).upper()


async def read_log_signature_observations(
    db: Any,
    repo: str,
    deployed_at: datetime,
    _window_end: datetime | None = None,
) -> list[SignatureObservation]:
    """Build deterministic post-deploy :class:`SignatureObservation` rows from ``log_signatures``.

    Filters strictly by ``last_seen_at >= deployed_at`` (no upper cutoff) so
    ongoing crash loops continuing past the verification window are never
    excluded, and computes the historical baseline rate over the full span
    ``deployed_at - first_seen_at`` matching ``occurrence_count``'s lifetime scope.
    """
    rows = await db.fetch(
        """
        SELECT signature_id, template, first_seen_at, last_seen_at,
               occurrence_count, last_window_count, services
          FROM log_signatures
         WHERE lower(repo) = lower($1)
           AND last_seen_at >= $2
         ORDER BY last_window_count DESC
         LIMIT 200
        """,
        repo,
        deployed_at,
    )
    observations: list[SignatureObservation] = []
    for row in rows:
        first_seen = row["first_seen_at"]
        is_new = first_seen is not None and first_seen >= deployed_at
        post_count = max(0, int(row["last_window_count"] or 0))
        total_count = max(post_count, int(row["occurrence_count"] or 0))
        prior_count = max(0, total_count - post_count)
        if is_new or first_seen is None or first_seen >= deployed_at:
            baseline_rate = 0.0
        else:
            prior_hours = max(1.0, (deployed_at - first_seen).total_seconds() / 3600.0)
            baseline_rate = prior_count / prior_hours
        services = row["services"] or []
        service = str(services[0]) if services else None
        template = str(row["template"] or "")
        observations.append(
            SignatureObservation(
                signature_id=str(row["signature_id"]),
                level=_infer_level(template),
                template=template,
                service=service,
                post_deploy_count=post_count,
                baseline_hourly_rate=baseline_rate,
                is_new=is_new,
            )
        )
    return observations


class DeployEventService:
    """Coordinates deploy recording, immediate healing-case anchoring, and post-deploy checks."""

    def __init__(
        self,
        repo: DeployEventsRepository,
        *,
        deploy_sync_for: Callable[[str], Any] | None = None,
        signature_reader: SignatureReader | None = None,
        card_sender: CardSender | None = None,
        policy_for: Callable[[str], Awaitable[tuple[bool, RegressionPolicy]]] | None = None,
    ) -> None:
        self._repo = repo
        self._deploy_sync_for = deploy_sync_for
        self._signature_reader = signature_reader
        self._card_sender = card_sender
        self._policy_for = policy_for

    async def record(
        self,
        *,
        repo: str,
        sha: str,
        environment: str = "production",
        services: Sequence[str] = (),
        source: DeploySource = "api_marker",
        external_id: str | None = None,
        deployed_at: datetime | None = None,
        deployed_by: str | None = None,
    ) -> dict[str, Any]:
        """Record a deploy idempotently and immediately anchor awaiting healing cases."""
        ts = deployed_at if deployed_at is not None else datetime.now(UTC)
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=UTC)
        norm_env = (environment or "production").strip().lower() or "production"
        initial_status = "pending" if norm_env == "production" else "skipped"
        row, created = await self._repo.record(
            repo=repo,
            sha=sha,
            environment=norm_env,
            services=services,
            source=source,
            external_id=external_id,
            deployed_at=ts,
            deployed_by=deployed_by,
            verification_status=initial_status,  # type: ignore[arg-type]
        )

        anchored: dict[str, int] = {"recorded": 0, "undetermined": 0}
        # Only production deploys anchor production healing cases (never staging/preview).
        if norm_env == "production" and self._deploy_sync_for is not None:
            try:
                sync = self._deploy_sync_for(row["repo"])
                if sync is not None:
                    marker = DeployMarker(at=row["deployed_at"], sha=row["sha"], services=tuple(row["services"]))
                    anchored = await sync.record(row["repo"], [marker])
            except Exception:  # noqa: BLE001 - anchoring must never reject deploy ingestion
                logger.warning("deploy_event_anchor_failed", repo=row["repo"], sha=row["sha"], exc_info=True)

        logger.info(
            "deploy_event_recorded",
            deploy_id=row["id"],
            repo=row["repo"],
            environment=row["environment"],
            sha=row["sha"],
            source=row["source"],
            created=created,
            anchored=anchored.get("recorded", 0),
        )
        return {**row, "created": created, "anchored_cases": anchored.get("recorded", 0)}

    async def verify_due(self, *, now: datetime | None = None, limit: int = 25) -> list[dict[str, Any]]:
        """Evaluate all pending production deploys whose verification window has elapsed."""
        if self._signature_reader is None:
            # Never rubber-stamp pending deploys as 'passed' when no signature reader is wired.
            return []
        current = now if now is not None else datetime.now(UTC)
        if current.tzinfo is None:
            current = current.replace(tzinfo=UTC)
        # Fetch candidates at the minimum 5-minute window floor; each repo's exact window is checked below.
        candidates = await self._repo.list_pending_verification(
            ready_before=current - timedelta(minutes=5),
            environment="production",
            limit=limit,
        )
        outcomes: list[dict[str, Any]] = []
        for deploy in candidates:
            enabled = True
            policy = DEFAULT_REGRESSION_POLICY
            if self._policy_for is not None:
                try:
                    enabled, policy = await self._policy_for(deploy["repo"])
                except Exception:  # noqa: BLE001 - fail open to default policy
                    logger.warning("post_deploy_policy_read_failed", repo=deploy["repo"], exc_info=True)
            if not enabled:
                updated = await self._repo.record_verification(
                    deploy["id"], status="skipped", summary={"reason": "disabled_by_policy"}
                )
                if updated is not None:
                    outcomes.append(updated)
                continue

            window_end = deploy["deployed_at"] + timedelta(minutes=policy.verify_window_minutes)
            if current < window_end:
                continue

            try:
                observations = await self._signature_reader(deploy["repo"], deploy["deployed_at"], window_end)
            except Exception:  # noqa: BLE001 - leave pending for next sweep on transient DB error
                logger.warning(
                    "post_deploy_signatures_read_failed",
                    deploy_id=deploy["id"],
                    repo=deploy["repo"],
                    exc_info=True,
                )
                continue

            result = evaluate_post_deploy_regression(observations, policy=policy)
            summary = {
                "status": result.status,
                "smoke_failed": result.smoke_failed,
                "window_minutes": policy.verify_window_minutes,
                "regressions": [
                    {
                        "signature_id": r.signature_id,
                        "kind": r.kind,
                        "level": r.level,
                        "service": r.service,
                        "post_deploy_count": r.post_deploy_count,
                        "expected_in_window": round(r.expected_in_window, 2),
                        "ratio": round(r.ratio, 2) if r.ratio is not None else None,
                    }
                    for r in result.regressions
                ],
            }
            updated = await self._repo.record_verification(deploy["id"], status=result.status, summary=summary)
            if updated is not None:
                outcomes.append(updated)
            if result.status == "regressed" and self._card_sender is not None:
                try:
                    card = build_regression_card(
                        repo=deploy["repo"],
                        environment=deploy["environment"],
                        sha=deploy["sha"],
                        result=result,
                    )
                    await self._card_sender(deploy, card)
                except Exception:  # noqa: BLE001 - card delivery failure never reverts stored verdict
                    logger.warning(
                        "post_deploy_regression_card_failed",
                        deploy_id=deploy["id"],
                        repo=deploy["repo"],
                        exc_info=True,
                    )
        return outcomes

    async def start(self, *, interval_seconds: float = 120.0) -> None:
        """Periodic background loop evaluating due production deploy verifications."""
        interval = max(10.0, float(interval_seconds))
        while True:
            try:
                await self.verify_due()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - never kill background verification loop
                logger.warning("post_deploy_verify_loop_failed", exc_info=True)
            await asyncio.sleep(interval)
