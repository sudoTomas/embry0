"""Attach the loop metrics to the FastAPI app — the only place that knows both.

``/metrics`` was already served by ``prometheus-fastapi-instrumentator``; this
keeps that endpoint and that library and adds to them:

* one ``CollectorRegistry`` per app (not the process-global one, which cannot
  be created twice — every test builds an app) holding the HTTP metrics, the
  process/platform/GC collectors the global registry used to provide,
  :class:`LoopMetrics` and the off-host backup's freshness (#581);
* a route dependency that refreshes the DB-backed gauges before the
  instrumentator renders the registry (see ``snapshot.py`` for why that can
  neither fail nor stall the scrape);
* an exclusion for the trailing-slash redirects of parametrised routes, which
  the instrumentator would otherwise label by raw path (#507).
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

import structlog
from fastapi import Depends, FastAPI, Request
from prometheus_client import CollectorRegistry, GCCollector, PlatformCollector, ProcessCollector

from embry0.api.route_table import served_routes
from embry0.metrics.labels import resolve_error_categoriser
from embry0.metrics.loop import LoopMetrics
from embry0.metrics.offhost_backup import OffhostBackupCollector
from embry0.metrics.snapshot import (
    LoopSnapshot,
    SnapshotSource,
    cases_source,
    gauge_source,
    queue_source,
    stack_gauge_source,
)

if TYPE_CHECKING:
    from embry0.config import Embry0Config

logger = structlog.get_logger(__name__)


async def _refresh_snapshot(request: Request) -> None:
    snapshot: LoopSnapshot | None = getattr(request.app.state, "loop_snapshot", None)
    if snapshot is not None:
        await snapshot.refresh()


def install_metrics(app: FastAPI, config: Embry0Config) -> LoopMetrics | None:
    """Create the app's registry and ``LoopMetrics``, and expose ``/metrics``.

    LAN-only by network topology: nginx proxies no ``/metrics`` location on
    either vhost and the webhooks tunnel admits two webhook paths only, so the
    endpoint is reachable on the compose networks (where Prometheus scrapes
    ``embry0-orchestrator:8000``) and nowhere else. A test pins the nginx half.

    Never raises. Metrics are an optional subsystem, so they must not be able
    to stop the orchestrator from starting (the rule a duplicate metric name
    introduced by a rebase would otherwise break, since ``create_app`` runs
    before uvicorn binds). On failure the API comes up without ``/metrics``,
    ``app.state.loop_metrics`` is None, and every producer falls back to the
    null facade.
    """
    try:
        return _install_metrics(app, config)
    except Exception:
        app.state.loop_metrics = None
        logger.critical(
            "loop_metrics_install_failed",
            exc_info=True,
            hint="the API is up but serves no /metrics; every loop alert will read as a scrape failure",
        )
        return None


def _install_metrics(app: FastAPI, config: Embry0Config) -> LoopMetrics:
    from prometheus_fastapi_instrumentator import Instrumentator

    registry = CollectorRegistry()
    ProcessCollector(registry=registry)
    PlatformCollector(registry=registry)
    GCCollector(registry=registry)
    metrics = LoopMetrics(registry, categorise_error=resolve_error_categoriser())
    registry.register(
        OffhostBackupCollector(enabled=config.offhost_backup_enabled, status_dir=Path(config.offhost_backup_status_dir))
    )
    app.state.loop_metrics = metrics
    Instrumentator(registry=registry, excluded_handlers=_slash_redirect_patterns(app)).instrument(app).expose(
        app, endpoint="/metrics", dependencies=[Depends(_refresh_snapshot)]
    )
    return metrics


def _slash_redirect_patterns(app: FastAPI) -> list[str]:
    """Handler patterns for the trailing-slash redirects of parametrised routes (#507).

    Starlette answers ``/api/v1/jobs/<id>/`` with a redirect to the route
    without the slash. The instrumentator (8.x) labels that request by its raw
    path, ID included, so every ID would mint its own ``handler`` series. Each
    pattern is a route's own regex with the slash appended, so it matches the
    paths Starlette redirects to that route and nothing else: never a template
    (a test pins that none matches), and never an unmatched path, which still
    counts as ``none``. A route whose path ends in ``/`` also serves its path
    without the slash, so nothing redirects the other way (a test pins that too). Static routes are left out: their
    slash path is one fixed value, the same label 7.x gave it.

    Reads the routes registered so far, so it must run after them. Walks the
    served routes, not ``app.routes``: since FastAPI 0.137 that holds one
    opaque entry per included router, and its regexes would lack the prefix.
    """
    return [
        route.path_regex.pattern.removesuffix("$") + "/$" for route in served_routes(app.routes) if "{" in route.path
    ]


def build_snapshot(
    metrics: LoopMetrics,
    *,
    healing_cases: Any,
    healing_cases_repo: Any,
    jobs_repo: Any,
    stacks: Mapping[str, Any],
    reconciler_actor: str,
    verification_runs: Callable[[], Awaitable[Mapping[str, Any]]] | None = None,
) -> LoopSnapshot:
    """The production sources. Order is scrape priority: if the shared
    deadline runs out, the later ones are the ones left stale.

    ``stacks`` maps each watched stack to its own config view. The cap count
    is asked per stack with that stack's window, which is the question the
    watcher's tick asks before it files (#448) — not one count for all.
    """

    async def open_proposals() -> dict[str, int]:
        # #746: the stacks change while the process runs. Their views are taken before the first count, and a
        # stack stopped meanwhile is left out, so its series, removed when it stopped, is not written again.
        counts = {
            stack: int(
                await healing_cases_repo.count_open_unaccepted_watcher_cases(
                    days=view.watcher_proposal_window_days, repo=stack
                )
            )
            for stack, view in list(stacks.items())
        }
        return {stack: count for stack, count in counts.items() if stack in stacks}

    async def reconciler_daily() -> int:
        since = datetime.now(UTC) - timedelta(days=1)
        return int(await jobs_repo.count_dispatched_by(reconciler_actor, since=since))

    return LoopSnapshot(
        metrics,
        {
            "queue": queue_source(metrics, jobs_repo.queue_summary),
            "cases": cases_source(metrics, healing_cases.metrics_snapshot),
            "watcher_open_proposals": stack_gauge_source(metrics.watcher_open_proposals, open_proposals),
            "reconciler_daily_dispatches": gauge_source(metrics.reconciler_daily_dispatches, reconciler_daily),
            **(
                {
                    "verification_runs": SnapshotSource(
                        verification_runs, lambda data: metrics.verification_state(**data)
                    )
                }
                if verification_runs is not None
                else {}
            ),
        },
    )


def verification_runs_state(
    repo: Any, backends: Mapping[str, Any], settings_store: Any, repos_repo: Any
) -> Callable[[], Awaitable[dict[str, Any]]]:
    """The verification runs' state gauges' source (spec 2026-12-10, section 12): active runs by backend and state,
    runs past their deadline plus 15 minutes, the backends a registered repository's effective section uses (a section
    whose command says where it runs: one that does not is verification off), and the backends this process runs whose
    probe, if they have one, passes."""

    async def fetch() -> dict[str, Any]:
        from embry0.settings.sections.verification_runs import VERIFICATION_RUNS
        from embry0.workflows.verification_runs.config import configuration_refusal

        in_use: set[str] = set()
        if settings_store is not None and repos_repo is not None:
            snapshot = await settings_store.snapshot()
            for row in await repos_repo.list_all():
                repo_name = str(row["repo"])
                section = snapshot.get(VERIFICATION_RUNS, repo=repo_name)
                if not section.command:
                    continue
                # A command with no place to run is verification off for the repository (section 17): no backend
                # is in use for it, so a backend this process does not run is not down for it either.
                refusal = configuration_refusal(repo_name, str(row.get("forge") or "github"), section)
                if refusal is None or refusal.reason != "not_configured":
                    in_use.add(section.backend)
        # A backend is up when this process runs it and, if it has a probe and a repository uses it, its last answer
        # was up (github_workflow: GitHub's API answered). Only the kept answer is read, never the network: the probe
        # runs in the background, and this source shares the snapshot's short deadline with the others. No answer yet
        # is up; a probe whose answer cannot be read is down. A backend nobody uses is not probed: its gauge alerts
        # nobody, and a deployment that runs no verification runs asks GitHub nothing.
        up: list[str] = []
        for name, backend in backends.items():
            answer = getattr(backend, "probe_answer", None)
            try:
                if answer is None or name not in in_use or answer() is not False:
                    up.append(name)
            except Exception:  # noqa: BLE001 - a probe that cannot answer is a backend down
                logger.warning("verification_backend_probe_raised", backend=name, exc_info=True)
        return {
            "active": await repo.active_counts(),
            "overdue": await repo.overdue_counts(grace_seconds=900),
            "in_use": sorted(in_use),
            "up": sorted(up),
            "paused": sorted(name for name, backend in backends.items() if getattr(backend, "paused", False)),
            "egress": egress() if (egress := getattr(backends.get("local_runner"), "egress_answer", None)) else None,
        }

    return fetch


async def seed_watcher_ticks(metrics: LoopMetrics, watcher_runs_repo: Any, repo: str | None = None) -> None:
    """Startup: restore the tick timestamps from ``watcher_runs``. Never raises
    — an unseeded gauge is a false alarm at worst, not a reason to stay down."""
    try:
        times = await watcher_runs_repo.last_tick_times(repo=repo)
    except Exception:
        logger.warning("loop_metrics_watcher_seed_failed", exc_info=True)
        return
    # #378: the series is per stack. Seeding without it would restore the
    # timestamps onto the unlabelled series while the dead-man alerts read the
    # stack's own — every restart looking like "never ticked".
    metrics.seed_watcher_ticks(
        last_tick_at=times.get("last_tick_at"),
        last_analysed_at=times.get("last_analysed_at"),
        last_verdict_at=times.get("last_verdict_at"),
        stack=repo or "",
    )
