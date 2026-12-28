"""Prometheus metrics for the self-healing loop (#285, SH-P2.1).

One facade, :class:`LoopMetrics`, owns every metric name. The rest of the
codebase never imports ``prometheus_client``: a module that produces an event
is handed a ``LoopMetrics`` and calls the one method named after that event.
A module built without one gets a private instance on a registry nobody
scrapes, so it stays independently constructible and testable; tests that
assert on values pass a ``LoopMetrics(CollectorRegistry())`` of their own.

Two kinds of metric live here:

* **event metrics** (counters, a histogram, the watcher's tick timestamps) —
  moved by the event methods below, at the place the event happens. Counters
  restart from zero with the process; ``rate()`` / ``increase()`` absorb that.
* **state metrics** (open cases, queue depth, cap occupancy) — gauges whose
  truth is in Postgres. They are only *declared* here; ``snapshot.py`` fills
  them on scrape.

An event method never raises: a metric must not be able to fail a tick, a
job transition or a sweep.

Cardinality: every label is an enum value or passes through
``labels.BoundedLabel``. Nothing is ever labelled by job, ticket, case, PR,
image or message.
"""

from __future__ import annotations

import functools
import time
from collections.abc import Callable, Iterable, Mapping
from datetime import datetime
from enum import StrEnum
from typing import Any, cast

import structlog
from prometheus_client import CollectorRegistry, Counter, Gauge, Histogram

from embry0.execution.sandbox_git import GitStep
from embry0.metrics.labels import BoundedLabel, ErrorLabels, enum_label, model_family, provider_label

logger = structlog.get_logger(__name__)

WATCHER_HEALTH_STATES = ("ok", "unverified", "invalid_logql", "missing_logql", "loki_misconfigured")
QUEUE_STATUSES = ("pending", "running", "awaiting_input", "paused")


class METER_CALLS(StrEnum):  # noqa: N801 — a label set, named as the others are
    """The metering calls to a proxy (``embry0.execution.run_meter``)."""

    DECLARE = "declare"
    END = "end"
    READ = "read"


class METER_CHARGE_SOURCES(StrEnum):  # noqa: N801
    """What a run's charge came from (``embry0.agents.run_charge``)."""

    PROXY = "proxy"
    PROXY_GAP = "proxy_gap"
    SANDBOX_GAP = "sandbox_gap"
    PROXY_UNORDERED = "proxy_unordered"
    SANDBOX_UNORDERED = "sandbox_unordered"
    SANDBOX = "sandbox"
    SANDBOX_UNPRICED = "sandbox_unpriced"


class RUN_CLOSE_CAUSES(StrEnum):  # noqa: N801
    """Why a run that never ended had its trace closed (``embry0.agents.run_close``)."""

    RESTART = "restart"
    CANCELLED = "cancelled"


class RUN_CLOSE_CHARGED_FROM(StrEnum):  # noqa: N801
    """What a run closed that way was charged from (``embry0.agents.run_close``)."""

    PROXY = "proxy"
    SANDBOX = "sandbox"
    NOTHING = "nothing"


class METER_DISAGREEMENTS(StrEnum):  # noqa: N801
    """Which of a metered run's two figures was higher when they disagreed."""

    SANDBOX_HIGHER = "sandbox_higher"
    PROXY_HIGHER = "proxy_higher"


UNASSIGNED_PIPELINE = "unassigned"

# A watcher analysis is minutes; a developer+review+QA pipeline is hours.
_JOB_DURATION_BUCKETS = (30, 60, 120, 300, 600, 1200, 1800, 3600, 7200, 14400, 28800)


def _never_raises[**P](method: Callable[P, None]) -> Callable[P, None]:
    @functools.wraps(method)
    def guarded(*args: P.args, **kwargs: P.kwargs) -> None:
        try:
            method(*args, **kwargs)
        except Exception:
            logger.warning("loop_metric_failed", metric_event=method.__name__, exc_info=True)

    return guarded


def _epoch(moment: datetime | float | None) -> float:
    if moment is None:
        return time.time()
    return moment.timestamp() if isinstance(moment, datetime) else float(moment)


class LoopMetrics:
    """Every self-healing-loop metric, behind one method per event."""

    def __init__(
        self,
        registry: CollectorRegistry | None = None,
        *,
        categorise_error: Callable[[str | None], object] | None = None,
    ) -> None:
        self.registry = registry if registry is not None else CollectorRegistry()
        r = self.registry
        self._error_labels = ErrorLabels(categorise_error)
        self._pipeline = BoundedLabel(
            (UNASSIGNED_PIPELINE,), name="pipeline_template", limit=32, empty=UNASSIGNED_PIPELINE
        )
        self._reason = BoundedLabel(name="reason", limit=40)
        self._state_key = BoundedLabel(name="key", limit=80)
        self._section = BoundedLabel(name="section", limit=12)
        self._discovery_repo = BoundedLabel(name="repo", limit=64)
        self._discovery_kind = BoundedLabel(name="kind", limit=24)
        self._alertname = BoundedLabel(name="alertname", limit=64, empty="unknown")

        # ---- watcher ------------------------------------------------------
        # #378: `stack` is the watched repo. Without it two watchers write one
        # series and a stuck stack hides behind a busy one — the dead-man
        # alerts would read "something ticked" as "everything ticks".
        self._watcher_ticks = Counter(
            "embry0_watcher_ticks_total",
            "Watcher ticks recorded to watcher_runs, by action and watched stack.",
            ["action", "stack"],
            registry=r,
        )
        self._watcher_ticks_blocked = Counter(
            "embry0_watcher_ticks_blocked_total",
            "Scheduled ticks withheld because WATCHER_LOGQL is faulty (no watcher_runs row is written).",
            registry=r,
        )
        self._watcher_last_tick = Gauge(
            "embry0_watcher_last_tick_timestamp_seconds",
            "Unix time of the last recorded watcher tick for a stack, whatever its action. "
            "Seeded from watcher_runs at startup.",
            ["stack"],
            registry=r,
        )
        self._watcher_last_analysed = Gauge(
            "embry0_watcher_last_analysed_tick_timestamp_seconds",
            "Unix time of the last tick that analysed a stack's window "
            "(no_issue / proposed / deferred / skipped_duplicate / no_change). Seeded from watcher_runs at startup.",
            ["stack"],
            registry=r,
        )
        self._watcher_last_verdict = Gauge(
            "embry0_watcher_last_verdict_tick_timestamp_seconds",
            "Unix time of the last tick that reached a verdict on a stack: it analysed its window, or found "
            "it too quiet to need one (skipped_quiet). The dead-man alert's gauge. Seeded from watcher_runs "
            "at startup.",
            ["stack"],
            registry=r,
        )
        self._watcher_health = Gauge(
            "embry0_watcher_health",
            "1 for a stack's watcher's current /health/ready state, 0 for the others.",
            ["state", "stack"],
            registry=r,
        )
        self._watcher_enabled = Gauge(
            "embry0_watcher_enabled", "1 when the scheduled watcher loop is running (WATCHER_ENABLED).", registry=r
        )
        self._watcher_cost = Counter(
            "embry0_watcher_analysis_cost_usd_total",
            "USD spent on watcher analysis jobs, retries included.",
            registry=r,
        )
        self._watcher_unanalysed = Gauge(
            "embry0_watcher_unanalysed_seconds",
            "Seconds of log time the last tick's bounded window left out (0 = contiguous).",
            registry=r,
        )
        self._watcher_lost = Counter(
            "embry0_watcher_log_seconds_lost_total",
            "Seconds of log time skipped for good: an analysed tick moved the window past them.",
            registry=r,
        )
        self._watcher_truncated = Counter(
            "embry0_watcher_ticks_log_truncated_total",
            "Ticks whose Loki excerpt hit WATCHER_MAX_LOG_LINES, so the oldest matches were dropped. "
            "Counts ticks, not lines.",
            registry=r,
        )
        self._watcher_briefing_failures = Counter(
            "embry0_watcher_briefing_failures_total",
            "Briefing sections that could not be assembled for a tick, by section.",
            ["section"],
            registry=r,
        )
        # Per stack (#448). The cap is enforced per stack and a stack may
        # override it, so one number for all of them answers no question: a
        # sum compared against one stack's default fired with no stack capped
        # and stayed quiet with a small-cap stack blind.
        self.watcher_open_proposals = Gauge(
            "embry0_watcher_open_proposals",
            "Watcher drafts awaiting a human on a stack — the cases that stack's proposal cap counts.",
            ["stack"],
            registry=r,
        )
        self._watcher_open_proposals_cap = Gauge(
            "embry0_watcher_open_proposals_cap",
            "A stack's proposal cap: its max_open_proposals, else WATCHER_MAX_OPEN_PROPOSALS.",
            ["stack"],
            registry=r,
        )

        # ---- healing cases ------------------------------------------------
        self._case_events = Counter(
            "embry0_healing_case_events_total",
            "Healing-case events written to the ledger, by event and how it landed.",
            ["event", "effect"],
            registry=r,
        )
        self._cases_opened = Counter(
            "embry0_healing_cases_opened_total", "Healing cases opened, by origin.", ["origin"], registry=r
        )
        self._cases_resolved = Counter(
            "embry0_healing_cases_resolved_total",
            "Healing cases closed, by resolution path (embry0 vs the rest is the bypass rate).",
            ["resolution_path"],
            registry=r,
        )
        self.cases_open = Gauge(
            "embry0_healing_cases_open", "Open healing cases by stage and origin.", ["stage", "origin"], registry=r
        )
        self.cases_oldest_age = Gauge(
            "embry0_healing_oldest_open_case_age_seconds",
            "Age of the oldest open case in each stage, measured from when it entered the stage (0 = none).",
            ["stage"],
            registry=r,
        )
        self.cases_awaiting_verdict = Gauge(
            "embry0_healing_cases_awaiting_verdict",
            "Open cases whose fix is deployed (fix_deployed) and whose healed verdict is still pending.",
            registry=r,
        )
        self.cases_closed = Gauge(
            "embry0_healing_cases_closed",
            "All closed healing cases in the ledger, by resolution path.",
            ["resolution_path"],
            registry=r,
        )

        # ---- jobs ---------------------------------------------------------
        self._jobs_finished = Counter(
            "embry0_jobs_finished_total",
            "Jobs that reached a terminal status. error_code is 'none' when the job carries no code "
            "(every completed job); error_category is the failure taxonomy's own value, where 'unknown' "
            "means a missing or unrecognised code and 'uncategorised' means this build has no taxonomy "
            "to ask. Count failures with status='failed', not by category.",
            ["pipeline_template", "status", "error_code", "error_category"],
            registry=r,
        )
        self._job_duration = Histogram(
            "embry0_job_duration_seconds",
            "Wall time from a job's start (or creation) to its terminal status.",
            ["pipeline_template", "status"],
            buckets=_JOB_DURATION_BUCKETS,
            registry=r,
        )
        self._agent_spend = Counter(
            "embry0_agent_spend_usd_total",
            "USD spent by agent runs (one increment per trace row).",
            ["pipeline_template", "provider", "model_family"],
            registry=r,
        )
        self._job_event_persist_failures = Counter(
            "embry0_job_events_persist_failed_total",
            "Job events that could not be written to job_logs. Each was still published to live "
            "WebSocket clients but no reconnecting client can replay it (spec 3.5).",
            registry=r,
        )
        self._job_events_dropped = Counter(
            "embry0_job_events_dropped_total",
            "Job events dropped because the redaction scrub raised; the log line "
            "event_redaction_failed names the type.",
            registry=r,
        )
        self.jobs_in_flight = Gauge(
            "embry0_jobs_in_flight", "Non-terminal jobs by status (the queue).", ["status"], registry=r
        )

        # ---- linear dispatch reconciler -----------------------------------
        self._reconciler_sweeps = Counter(
            "embry0_linear_reconciler_sweeps_total",
            "Reconciler sweeps by mode and result (ok / disabled / error).",
            ["mode", "result"],
            registry=r,
        )
        self._reconciler_decisions = Counter(
            "embry0_linear_reconciler_decisions_total",
            "Per-ticket decisions, counted on every sweep that takes them "
            "(a ticket that stays listed is counted again each sweep).",
            ["decision", "reason"],
            registry=r,
        )
        self._reconciler_last_sweep_tickets = Gauge(
            "embry0_linear_reconciler_last_sweep_tickets",
            "Tickets in the last completed sweep, by decision.",
            ["decision"],
            registry=r,
        )
        self._reconciler_last_sweep = Gauge(
            "embry0_linear_reconciler_last_sweep_timestamp_seconds",
            "Unix time the last sweep completed.",
            registry=r,
        )
        self.reconciler_daily_dispatches = Gauge(
            "embry0_linear_reconciler_daily_dispatches",
            "Jobs the reconciler started in the last 24 h — what its daily cap counts.",
            registry=r,
        )
        self._reconciler_daily_cap = Gauge(
            "embry0_linear_reconciler_daily_dispatch_cap", "LINEAR_RECONCILE_MAX_DISPATCHES_PER_DAY.", registry=r
        )
        self._reconciler_enabled = Gauge(
            "embry0_linear_reconciler_enabled",
            "1 when the reconciler's sweep loop is running (LINEAR_RECONCILE_MODE is not off). "
            "Guard every reconciler alert with it: mode=off returns before a sweep, so the sweep "
            "gauges below stay at 0 and would otherwise read as a stuck sweep.",
            registry=r,
        )

        # ---- runner / infrastructure --------------------------------------
        # Seeded 0 for every outcome, so the series exists on the first scrape and a check of it since the last
        # deploy reads 0, not nothing (#673).
        self._stale_image = Counter(
            "embry0_sandbox_runner_stale_image_total",
            "Agent runs refused because their sandbox image was built before what this release runs agents with, "
            "by what it lacks.",
            ["outcome"],
            registry=r,
        )
        from embry0.execution.agent_runner import STALE_IMAGE_LACKS

        for outcome in STALE_IMAGE_LACKS:
            self._stale_image.labels(outcome=outcome)
        self._state_folds = Counter(
            "embry0_state_channel_folded_concurrent_writes_total",
            "Concurrent same-superstep writes folded by a JobState channel (always a routing bug).",
            ["key", "channel"],
            registry=r,
        )
        self._reaper_volumes = Counter(
            "embry0_volume_reaper_volumes_total",
            "Volumes the reaper judged, by outcome (removed / would_remove / failed / kept) and reason.",
            ["outcome", "reason"],
            registry=r,
        )
        self._reaper_sweeps = Counter(
            "embry0_volume_reaper_sweeps_total",
            "Volume reaper sweeps by result (ok / list_failed / status_fetch_failed).",
            ["result"],
            registry=r,
        )
        # Seeded 0 for every step, so a rate() alert sees the series before the first refusal.
        self._sandbox_git_refusals = Counter(
            "embry0_sandbox_git_refusals_total",
            "embry0 git steps refused in a sandbox (docs/sandbox-git.md), by step: the repository's own git "
            "config carried a key that can run a program, .git was not a plain directory, or embry0's "
            "root-owned git config was missing.",
            ["step"],
            registry=r,
        )
        for git_step in GitStep:
            self._sandbox_git_refusals.labels(step=git_step.value)

        # #173: seeded 0 at construction, so the series exists on the first scrape and
        # Embry0ProviderCatalogueRefused can be told from a rule that never fires.
        self._provider_catalogue_refused_parts = Gauge(
            "embry0_provider_catalogue_refused_parts",
            "Parts of the stored provider catalogue (a provider's entry, a model's entry, a provider's field) this "
            "process does not run on because this release refuses them; 0 when all of it is in force.",
            registry=r,
        )

        # ---- metering at the proxies --------------------------------------
        # Seeded at construction (directions, sources) and for each metering
        # proxy when the meter starts (meter_proxies), so every alert below
        # reads a series from the first scrape (the first-increment trap).
        self._meter_last_read = Gauge(
            "embry0_meter_last_read_timestamp_seconds",
            "Unix time a metering proxy's tallies were last read; 0 until the first read since the process started.",
            ["proxy"],
            registry=r,
        )
        self._meter_unattributed = Gauge(
            "embry0_meter_unattributed_requests",
            "Model calls a metering proxy counted under no declared run (a sandbox calling outside an agent run), "
            "as of the last read; must stay 0 before the proxies refuse such calls.",
            ["proxy"],
            registry=r,
        )
        self._meter_replay_abandoned = Gauge(
            "embry0_meter_replay_abandoned",
            "1 while a metering proxy's last replay was given up and what it did not send waits for the proxy to answer "
            "(the sandboxes it did not reach are refused meanwhile); 0 otherwise.",
            ["proxy"],
            registry=r,
        )
        self._proxy_stale_requests = Gauge(
            "embry0_proxy_stale_admin_requests",
            "Admin requests a metering proxy refused as older than the last it took for the same sandbox or credential "
            "(a late or replayed request), since that proxy process started, as of the last read.",
            ["proxy"],
            registry=r,
        )
        self._meter_admin_failures = Counter(
            "embry0_meter_admin_failures_total",
            "Metering calls to a proxy that failed, by call (declare / end / read).",
            ["proxy", "call"],
            registry=r,
        )
        self._run_meter_charges = Counter(
            "embry0_run_meter_charges_total",
            "Agent runs charged, by what their charge came from (proxy, proxy_gap, sandbox_gap, proxy_unordered, "
            "sandbox_unordered, sandbox, sandbox_unpriced; embry0.agents.run_charge).",
            ["source"],
            registry=r,
        )
        self._run_meter_disagreements = Counter(
            "embry0_run_meter_disagreements_total",
            "Metered runs whose proxy count and sandbox figure differ by more than 10% and $0.05, by which is higher.",
            ["direction"],
            registry=r,
        )
        self._run_meter_last_disagreement = Gauge(
            "embry0_run_meter_last_disagreement_timestamp_seconds",
            "Unix time a metered run's figures last disagreed, by which was higher; 0 when none has since the start.",
            ["direction"],
            registry=r,
        )
        for source in METER_CHARGE_SOURCES:
            self._run_meter_charges.labels(source=source.value)
        self._runs_closed = Counter(
            "embry0_interrupted_runs_closed_total",
            "Agent runs that never ended (the orchestrator stopped, or the run was cancelled) whose trace was closed, "
            "by cause and by what they were charged from; charged_from=nothing is a run closed at $0 because nothing "
            "of its spend was known (embry0.agents.run_close).",
            ["cause", "charged_from"],
            registry=r,
        )
        for cause in RUN_CLOSE_CAUSES:
            for charged_from in RUN_CLOSE_CHARGED_FROM:
                self._runs_closed.labels(cause=cause.value, charged_from=charged_from.value)
        for direction in METER_DISAGREEMENTS:
            self._run_meter_disagreements.labels(direction=direction.value)
            self._run_meter_last_disagreement.labels(direction=direction.value).set(0)

        # ---- verification runs (spec 2026-12-10, section 12) ---------------
        # Every label an enum. The counters are seeded for every pair, so an alert on their increase reads a series
        # from the first scrape (the first-increment trap); the state gauges come from Postgres through the snapshot.
        self._verification_runs = Counter(
            "embry0_verification_runs_total",
            "Verification runs that ended, by backend and outcome (passed, failed, error, timed_out, superseded, "
            "cancelled).",
            ["backend", "outcome"],
            registry=r,
        )
        self._verification_run_seconds = Histogram(
            "embry0_verification_run_seconds",
            "How long an ended verification run's command ran, from its start, by backend and outcome.",
            ["backend", "outcome"],
            buckets=(60, 300, 600, 900, 1800, 2700, 3600, 5400, 7200, 10800, 14400, 21600),
            registry=r,
        )
        self._verification_queue_seconds = Histogram(
            "embry0_verification_queue_seconds",
            "How long a verification run waited to start, from its row to its command's start, by backend.",
            ["backend"],
            buckets=(5, 15, 30, 60, 120, 300, 600, 1200, 1800, 3600, 7200, 14400),
            registry=r,
        )
        self._verification_backend_errors = Counter(
            "embry0_verification_backend_errors_total",
            "Verification runs that ended without a verdict, by backend and reason.",
            ["backend", "reason"],
            registry=r,
        )
        self.verification_runs_active = Gauge(
            "embry0_verification_runs_active",
            "Verification runs not ended, by backend and state (queued: not started yet; running).",
            ["backend", "state"],
            registry=r,
        )
        self.verification_runs_overdue = Gauge(
            "embry0_verification_runs_overdue",
            "Active verification runs past their deadline plus 15 minutes, by backend: runs nobody ended in time.",
            ["backend"],
            registry=r,
        )
        self.verification_backend_in_use = Gauge(
            "embry0_verification_backend_in_use",
            "1 when a registered repository's effective verification_runs section has a command on this backend.",
            ["backend"],
            registry=r,
        )
        self.verification_backend_up = Gauge(
            "embry0_verification_backend_up",
            "1 when this process runs the backend and its last health probe passed; 0 when it runs none of that name.",
            ["backend"],
            registry=r,
        )
        self.verification_egress_selftest_ok = Gauge(
            "embry0_verification_egress_selftest_ok",
            "The verify daemon's last egress self-test: 1 passed, 0 a container reached a blocked target, "
            "-1 neither (not made, nothing to test, no way out, or it did not end).",
            registry=r,
        )
        self.verification_backend_paused = Gauge(
            "embry0_verification_backend_paused",
            "1 while the backend starts no run because its last sweep left something behind.",
            ["backend"],
            registry=r,
        )
        self._verification_status_posts = Counter(
            "embry0_verification_status_posts_total",
            "Commit statuses embry0 posted for verification runs, by forge and result (posted; refused: the forge "
            "said 401, 403 or 404, so the repository's forge credential cannot post them; failed: any other answer, "
            "or none).",
            ["forge", "result"],
            registry=r,
        )
        for forge in ("github", "gitlab"):
            for result in ("posted", "refused", "failed"):
                self._verification_status_posts.labels(forge=forge, result=result)
        from embry0.workflows.verification_runs.backend import BACKENDS, ENDED_STATUSES, ErrorReason

        self.verification_egress_selftest_ok.set(-1)
        for backend in BACKENDS:
            self.verification_backend_paused.labels(backend=backend).set(0)
            for outcome in ENDED_STATUSES:
                self._verification_runs.labels(backend=backend, outcome=outcome)
            for reason in ErrorReason.__args__:  # type: ignore[attr-defined]
                self._verification_backend_errors.labels(backend=backend, reason=reason)
            self.verification_runs_overdue.labels(backend=backend).set(0)
            self.verification_backend_in_use.labels(backend=backend).set(0)
            self.verification_backend_up.labels(backend=backend).set(0)
            for state in ("queued", "running"):
                self.verification_runs_active.labels(backend=backend, state=state).set(0)

        # ---- discovery throttling (#897) ----------------------------------
        self._discovery_throttled = Gauge(
            "embry0_discovery_throttled",
            "1 when a (repo, finder kind) discovery loop is throttled due to low trailing acceptance rate, else 0.",
            ["repo", "kind"],
            registry=r,
        )

        # ---- alert promotion (#898) ---------------------------------------
        self._alert_unmapped = Counter(
            "embry0_alert_unmapped_total",
            "Alertmanager alerts received without an explicit repository mapping.",
            ["alertname"],
            registry=r,
        )

        # ---- the DB snapshot itself ---------------------------------------
        self.snapshot_last_success = Gauge(
            "embry0_loop_snapshot_last_success_timestamp_seconds",
            "Unix time every DB-backed gauge was last refreshed without error.",
            registry=r,
        )
        self.snapshot_errors = Counter(
            "embry0_loop_snapshot_errors_total",
            "DB-backed gauge refreshes that failed or timed out, by source. The gauges keep their last value.",
            ["source"],
            registry=r,
        )

        # No stack is known at construction; each watcher seeds its own series
        # when it first reports (watcher_health).

    # ---- verification runs -----------------------------------------------------

    @_never_raises
    def verification_run_started(self, *, backend: str, queue_seconds: float) -> None:
        self._verification_queue_seconds.labels(backend=_verification_backend(backend)).observe(max(0.0, queue_seconds))

    @_never_raises
    def verification_run_ended(self, *, backend: str, outcome: str, seconds: float | None) -> None:
        from embry0.workflows.verification_runs.backend import ENDED_STATUSES

        name = _verification_backend(backend)
        label = _one_of(outcome, ENDED_STATUSES, other="error")
        self._verification_runs.labels(backend=name, outcome=label).inc()
        if seconds is not None:
            self._verification_run_seconds.labels(backend=name, outcome=label).observe(max(0.0, seconds))

    @_never_raises
    def verification_backend_error(self, *, backend: str, reason: str) -> None:
        from embry0.workflows.verification_runs.backend import ErrorReason

        known: tuple[str, ...] = ErrorReason.__args__  # type: ignore[attr-defined]
        self._verification_backend_errors.labels(
            backend=_verification_backend(backend), reason=_one_of(reason, known, other="backend_down")
        ).inc()

    @_never_raises
    def verification_status_posted(self, *, forge: str, result: str) -> None:
        self._verification_status_posts.labels(
            forge=_one_of(forge, ("github", "gitlab"), other="github"),
            result=_one_of(result, ("posted", "refused", "failed"), other="failed"),
        ).inc()

    @_never_raises
    def verification_state(
        self,
        *,
        active: Mapping[tuple[str, str], int],
        overdue: Mapping[str, int],
        in_use: Iterable[str],
        up: Iterable[str],
        paused: Iterable[str] = (),
        egress: bool | None = None,
    ) -> None:
        """The state gauges from one snapshot read: every backend's series written, 0 where nothing counts.
        ``egress`` is the last egress self-test's answer, None when it said neither."""
        from embry0.workflows.verification_runs.backend import BACKENDS

        used, running, stopped = set(in_use), set(up), set(paused)
        self.verification_egress_selftest_ok.set(-1 if egress is None else int(egress))
        for backend in BACKENDS:
            for state in ("queued", "running"):
                self.verification_runs_active.labels(backend=backend, state=state).set(active.get((backend, state), 0))
            self.verification_runs_overdue.labels(backend=backend).set(overdue.get(backend, 0))
            self.verification_backend_in_use.labels(backend=backend).set(1 if backend in used else 0)
            self.verification_backend_up.labels(backend=backend).set(1 if backend in running else 0)
            self.verification_backend_paused.labels(backend=backend).set(1 if backend in stopped else 0)

    # ---- watcher ------------------------------------------------------------

    @_never_raises
    def watcher_tick(
        self,
        action: str,
        *,
        analysed: bool,
        analysis_cost_usd: float | None = None,
        unanalysed_seconds: int = 0,
        log_lines_truncated: bool = False,
        briefing_failures: list[str] | None = None,
        at: datetime | float | None = None,
        stack: str = "",
    ) -> None:
        """A tick was recorded to ``watcher_runs`` for ``stack``.

        ``analysed`` says the window was consumed: the analysed gauge and the
        lost-log accounting follow it. The verdict gauge is keyed on the
        action itself, not on a flag: a skipped_quiet tick is a verdict
        without being an analysis, and a flag the caller could forget to pass
        is exactly the silent failure #369 was.
        """
        from embry0.storage.repositories.watcher_runs import VERDICT_ACTIONS, WATCHER_ACTIONS

        self._watcher_ticks.labels(action=action if action in WATCHER_ACTIONS else "other", stack=stack).inc()
        moment = _epoch(at)
        self._watcher_last_tick.labels(stack=stack).set(moment)
        if analysed:
            self._watcher_last_analysed.labels(stack=stack).set(moment)
        if action in VERDICT_ACTIONS:
            self._watcher_last_verdict.labels(stack=stack).set(moment)
        if analysis_cost_usd and analysis_cost_usd > 0:
            self._watcher_cost.inc(analysis_cost_usd)
        self._watcher_unanalysed.set(max(unanalysed_seconds, 0))
        if analysed and unanalysed_seconds > 0:
            self._watcher_lost.inc(unanalysed_seconds)
        if log_lines_truncated:
            self._watcher_truncated.inc()
        for section in briefing_failures or ():
            self._watcher_briefing_failures.labels(section=self._section(section)).inc()

    @_never_raises
    def watcher_tick_blocked(self) -> None:
        self._watcher_ticks_blocked.inc()

    @_never_raises
    def watcher_health(self, state: str, stack: str = "") -> None:
        current = state if state in WATCHER_HEALTH_STATES else "unverified"
        for known in WATCHER_HEALTH_STATES:
            self._watcher_health.labels(state=known, stack=stack).set(1 if known == current else 0)

    @_never_raises
    def watcher_configured(self, *, enabled: bool, max_open_proposals: Mapping[str, int]) -> None:
        """``max_open_proposals`` is each watched stack's own cap, by stack."""
        self._watcher_enabled.set(1 if enabled else 0)
        for stack, cap in max_open_proposals.items():
            self._watcher_open_proposals_cap.labels(stack=stack).set(cap)

    @_never_raises
    def watcher_stack_cap(self, *, stack: str, cap: int) -> None:
        """A stack's proposal cap as its row sets it now: a stack started, or a row changed, after startup (#746)."""
        self._watcher_open_proposals_cap.labels(stack=stack).set(cap)

    @_never_raises
    def watcher_stack_removed(self, stack: str) -> None:
        """A stack no longer watched (disabled or deleted, #746): every series of it goes, so a dead-man alert does
        not read a stack nobody watches as one that stopped ticking. Started again, it is seeded again."""
        from embry0.storage.repositories.watcher_runs import WATCHER_ACTIONS

        series: list[tuple[Any, tuple[str, ...]]] = [
            *((self._watcher_ticks, (action, stack)) for action in (*WATCHER_ACTIONS, "other")),
            *((self._watcher_health, (state, stack)) for state in WATCHER_HEALTH_STATES),
            *(
                (gauge, (stack,))
                for gauge in (
                    self._watcher_last_tick,
                    self._watcher_last_analysed,
                    self._watcher_last_verdict,
                    self.watcher_open_proposals,
                    self._watcher_open_proposals_cap,
                )
            ),
        ]
        for collector, labels in series:
            try:
                collector.remove(*labels)
            except KeyError:
                pass  # never written for this stack

    @_never_raises
    def seed_watcher_ticks(
        self,
        *,
        last_tick_at: datetime | None,
        last_analysed_at: datetime | None,
        last_verdict_at: datetime | None,
        stack: str = "",
    ) -> None:
        """Startup: restore one stack's tick timestamps from ``watcher_runs``
        so a restart does not read as "never ticked" to a dead-man alert.
        Never moves a timestamp backwards. ``last_verdict_at`` is required,
        not defaulted: the dead-man reads that gauge, and a seed that quietly
        skipped it would re-arm the alert on every deploy after a quiet night."""
        for gauge, moment in (
            (self._watcher_last_tick, last_tick_at),
            (self._watcher_last_analysed, last_analysed_at),
            (self._watcher_last_verdict, last_verdict_at),
        ):
            series = gauge.labels(stack=stack)
            if moment is not None and moment.timestamp() > _value(series):
                series.set(moment.timestamp())

    # ---- healing cases ------------------------------------------------------

    @_never_raises
    def case_opened(self, origin: str) -> None:
        from embry0.services.healing.lifecycle import Origin

        self._cases_opened.labels(origin=enum_label(Origin, origin)).inc()

    @_never_raises
    def case_event(self, event: str, effect: str) -> None:
        from embry0.services.healing.lifecycle import CaseEvent, Effect

        self._case_events.labels(event=enum_label(CaseEvent, event), effect=enum_label(Effect, effect)).inc()

    @_never_raises
    def case_resolved(self, resolution_path: str | None) -> None:
        from embry0.services.healing.lifecycle import ResolutionPath

        self._cases_resolved.labels(resolution_path=enum_label(ResolutionPath, resolution_path)).inc()

    # ---- jobs ---------------------------------------------------------------

    @_never_raises
    def job_finished(
        self,
        *,
        pipeline_template: str | None,
        status: str,
        error_code: str | None = None,
        duration_seconds: float | None = None,
    ) -> None:
        from embry0.storage.schemas import JobStatus

        pipeline = self._pipeline(pipeline_template)
        status_label = enum_label(JobStatus, status)
        code, category = self._error_labels(error_code)
        self._jobs_finished.labels(
            pipeline_template=pipeline, status=status_label, error_code=code, error_category=category
        ).inc()
        if duration_seconds is not None and duration_seconds >= 0:
            self._job_duration.labels(pipeline_template=pipeline, status=status_label).observe(duration_seconds)

    @_never_raises
    def agent_spend(self, *, pipeline_template: str | None, model: str | None, cost_usd: float | None) -> None:
        if not cost_usd or cost_usd <= 0:
            return
        self._agent_spend.labels(
            pipeline_template=self._pipeline(pipeline_template),
            provider=provider_label(model),
            model_family=model_family(model),
        ).inc(cost_usd)

    @_never_raises
    def job_event_persist_failed(self) -> None:
        self._job_event_persist_failures.inc()

    @_never_raises
    def job_event_dropped(self) -> None:
        """Job events dropped because the redaction scrub raised; the log line
        event_redaction_failed names the type."""
        self._job_events_dropped.inc()

    # ---- linear dispatch reconciler ------------------------------------------

    @_never_raises
    def reconciler_configured(self, *, enabled: bool, max_dispatches_per_day: int) -> None:
        self._reconciler_enabled.set(1 if enabled else 0)
        self._reconciler_daily_cap.set(max_dispatches_per_day)

    @_never_raises
    def reconciler_decision(self, decision: str, reason: str | None) -> None:
        self._reconciler_decisions.labels(decision=decision, reason=self._reason(reason)).inc()

    @_never_raises
    def reconciler_sweep(self, *, mode: str, result: str, tickets: dict[str, int] | None = None) -> None:
        self._reconciler_sweeps.labels(mode=mode, result=result).inc()
        if tickets is None:
            return
        for decision, count in tickets.items():
            self._reconciler_last_sweep_tickets.labels(decision=decision).set(count)
        self._reconciler_last_sweep.set(time.time())

    @_never_raises
    def provider_catalogue_refused(self, parts: int) -> None:
        """How many parts of the stored provider catalogue this release refuses (#173); set at each install."""
        self._provider_catalogue_refused_parts.set(parts)

    # ---- metering at the proxies -------------------------------------------

    @_never_raises
    def meter_proxies(self, proxies: Iterable[str]) -> None:
        """Seed every metering proxy's series when the meter starts."""
        for proxy in proxies:
            self._meter_last_read.labels(proxy=proxy).set(0)
            self._meter_unattributed.labels(proxy=proxy).set(0)
            self._meter_replay_abandoned.labels(proxy=proxy).set(0)
            self._proxy_stale_requests.labels(proxy=proxy).set(0)
            for call in METER_CALLS:
                self._meter_admin_failures.labels(proxy=proxy, call=call.value)

    @_never_raises
    def meter_read(self, proxy: str, unattributed_requests: int, stale_refused: int = 0) -> None:
        """A metering proxy's tallies were read."""
        self._meter_last_read.labels(proxy=proxy).set(time.time())
        self._meter_unattributed.labels(proxy=proxy).set(unattributed_requests)
        self._proxy_stale_requests.labels(proxy=proxy).set(stale_refused)

    @_never_raises
    def meter_replay_abandoned(self, proxy: str, abandoned: bool) -> None:
        """Whether ``proxy``'s last replay was given up and a request of it may still reach it."""
        self._meter_replay_abandoned.labels(proxy=proxy).set(1 if abandoned else 0)

    @_never_raises
    def meter_admin_failed(self, proxy: str, call: str) -> None:
        """A metering call to ``proxy`` (declare, end or read) failed."""
        self._meter_admin_failures.labels(proxy=proxy, call=enum_label(METER_CALLS, call)).inc()

    @_never_raises
    def run_charged(self, source: str, disagreement: str | None) -> None:
        """A run was charged from ``source``; ``disagreement`` names the higher figure when the two disagreed."""
        self._run_meter_charges.labels(source=enum_label(METER_CHARGE_SOURCES, source)).inc()
        if disagreement is not None and disagreement in METER_DISAGREEMENTS._value2member_map_:
            self._run_meter_disagreements.labels(direction=disagreement).inc()
            self._run_meter_last_disagreement.labels(direction=disagreement).set(time.time())

    @_never_raises
    def run_closed(self, cause: str, charged_from: str) -> None:
        """A run that never ended had its trace closed, charged from ``charged_from``."""
        self._runs_closed.labels(
            cause=enum_label(RUN_CLOSE_CAUSES, cause), charged_from=enum_label(RUN_CLOSE_CHARGED_FROM, charged_from)
        ).inc()

    # ---- runner / infrastructure -------------------------------------------

    @_never_raises
    def sandbox_runner_stale_image(self, outcome: str) -> None:
        """An image built before what this release runs agents with, refused before any agent ran, by what it
        lacks: ``interpreter_missing`` (the runner's execute-only interpreter), ``result_unmarked``
        (``--result-nonce``), ``llm_proxy_missing`` (``--llm-proxy``, ADR 0033) or ``config_stdin_missing``
        (``--config-stdin``). ``argv_fallback`` and
        ``config_too_large`` were counted by releases that ran such a runner with its config on argv."""
        self._stale_image.labels(outcome=outcome).inc()

    @_never_raises
    def state_channel_fold(self, key: str, channel: str) -> None:
        self._state_folds.labels(key=self._state_key(key), channel=channel).inc()

    @_never_raises
    def volume_reaper_volume(self, outcome: str, reason: str) -> None:
        from embry0.cache.volume_ownership import VolumeReason

        self._reaper_volumes.labels(outcome=outcome, reason=enum_label(VolumeReason, reason)).inc()

    @_never_raises
    def volume_reaper_sweep(self, result: str) -> None:
        self._reaper_sweeps.labels(result=result).inc()

    @_never_raises
    def sandbox_git_refused(self, step: str) -> None:
        """embry0 refused one of its own git steps in a sandbox (``embry0.execution.sandbox_git``)."""
        self._sandbox_git_refusals.labels(step=enum_label(GitStep, step)).inc()

    @_never_raises
    def discovery_throttled(self, *, repo: str, kind: str, throttled: bool) -> None:
        """Record whether a ``(repo, finder_kind)`` discovery loop is currently throttled (#897)."""
        self._discovery_throttled.labels(
            repo=self._discovery_repo(repo),
            kind=self._discovery_kind(kind),
        ).set(1.0 if throttled else 0.0)

    @_never_raises
    def alert_unmapped(self, alertname: str | None) -> None:
        """Count an Alertmanager alert received without an explicit repository mapping (#898)."""
        self._alert_unmapped.labels(alertname=self._alertname(alertname)).inc()


def _one_of(value: str, allowed: Iterable[str], *, other: str) -> str:
    """``value`` when it is one of ``allowed``, else ``other``: a label stays in its closed set."""
    return value if value in set(allowed) else other


def _verification_backend(name: str) -> str:
    from embry0.workflows.verification_runs.backend import BACKENDS

    return _one_of(name, BACKENDS, other=BACKENDS[0])


def _value(gauge: Gauge) -> float:
    return float(gauge._value.get())  # noqa: SLF001 — prometheus_client has no public read


def sample(registry: CollectorRegistry, name: str, labels: dict[str, str] | None = None) -> float | None:
    """Read one sample — for tests and the startup log, not for business logic."""
    return registry.get_sample_value(name, labels or {})


def _noop(*_args: Any, **_kwargs: Any) -> None:
    return None


class _SilentMetrics:
    """Stands in for ``LoopMetrics`` in a module built without one.

    Every attribute is the same no-op callable, so an event costs one lookup
    and allocates nothing. A real ``LoopMetrics`` builds ~34 collectors, and
    ``healing/backfill.py`` constructs one service per proposal — this is also
    why the default is a shared singleton rather than a fresh instance.

    It deliberately does not subclass ``LoopMetrics``: inheriting would run
    the real method bodies against missing collectors and log a warning per
    event. Only the event methods are honoured; the gauge attributes
    ``snapshot.py`` fills are not, and nothing hands it a null facade.
    """

    def __getattr__(self, _name: str) -> Callable[..., None]:
        return _noop


NULL_METRICS = cast("LoopMetrics", _SilentMetrics())
"""The default for every ``metrics=None`` producer. Records nothing, never raises."""


__all__ = ["NULL_METRICS", "QUEUE_STATUSES", "UNASSIGNED_PIPELINE", "WATCHER_HEALTH_STATES", "LoopMetrics", "sample"]
