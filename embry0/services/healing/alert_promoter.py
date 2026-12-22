"""Alertmanager alert promotion policy (#898).

Decouples transient Alertmanager webhook noise from ``healing_cases``:
raw alerts are recorded in ``alert_events`` and only promoted to a healing
case when:

1. The alert is currently ``firing`` (case-insensitive);
2. The repository was explicitly resolved (never via a legacy single-repo
   fallback); unmapped alerts are reported via an injected ``LoopMetrics``
   facade (``embry0_alert_unmapped_total``);
3. No open ``healing_cases`` row already covers the alert's ``fingerprint``;
4. Either:
   - ``severity == "critical"`` firing continuously for at least
     ``critical_min_minutes`` (default 5 minutes), OR
   - ``severity == "warning"`` firing at least ``warning_min_repeats_24h``
     times within the trailing 24 hours (default 3; inclusive of the current
     firing event).
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Final, Literal

from embry0.services.healing.signals import normalize_alert_severity

if TYPE_CHECKING:
    from embry0.metrics.loop import LoopMetrics

AlertStatus = Literal["firing", "resolved"]


@dataclass(frozen=True, slots=True)
class AlertEventRecord:
    """Normalized Alertmanager alert event evaluated for healing-case promotion."""

    fingerprint: str
    alertname: str
    status: str
    severity: str | None = None
    repo: str | None = None
    starts_at: datetime | None = None
    ends_at: datetime | None = None
    labels: Mapping[str, str] = field(default_factory=dict)
    annotations: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class AlertPromotionPolicy:
    """Thresholds controlling when a raw alert is promoted to ``healing_cases``."""

    critical_min_minutes: float = 5.0
    warning_min_repeats_24h: int = 3

    def __post_init__(self) -> None:
        if (
            isinstance(self.critical_min_minutes, bool)
            or not isinstance(self.critical_min_minutes, int | float)
            or not math.isfinite(self.critical_min_minutes)
            or self.critical_min_minutes < 0.0
        ):
            raise ValueError(f"critical_min_minutes must be a finite number >= 0, got {self.critical_min_minutes!r}")
        if (
            isinstance(self.warning_min_repeats_24h, bool)
            or not isinstance(self.warning_min_repeats_24h, int)
            or self.warning_min_repeats_24h < 1
        ):
            raise ValueError(f"warning_min_repeats_24h must be an integer >= 1, got {self.warning_min_repeats_24h!r}")


DEFAULT_PROMOTION_POLICY: Final = AlertPromotionPolicy()


@dataclass(frozen=True, slots=True)
class AlertPromotionVerdict:
    """Decision on whether to promote one alert event into a healing case."""

    promote: bool
    reason: str
    repo: str | None = None


def _as_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None or dt.utcoffset() is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def evaluate_alert_promotion(
    alert: AlertEventRecord,
    *,
    recent_firing_count_24h: int = 1,
    has_open_case: bool = False,
    now: datetime | None = None,
    policy: AlertPromotionPolicy | None = None,
    metrics: LoopMetrics | None = None,
    record_metric: bool = True,
) -> AlertPromotionVerdict:
    """Decide deterministically whether ``alert`` should promote to a healing case.

    ``recent_firing_count_24h`` is **inclusive** of the current firing event
    (default ``1`` for a first firing). Raises ``ValueError`` if
    ``recent_firing_count_24h`` is a bool or negative.
    """
    if (
        isinstance(recent_firing_count_24h, bool)
        or not isinstance(recent_firing_count_24h, int)
        or recent_firing_count_24h < 0
    ):
        raise ValueError(f"recent_firing_count_24h must be an integer >= 0, got {recent_firing_count_24h!r}")

    active_policy = policy if policy is not None else DEFAULT_PROMOTION_POLICY
    repo = (alert.repo or "").strip() or None
    if (alert.status or "").strip().lower() != "firing":
        return AlertPromotionVerdict(promote=False, reason="not_firing", repo=repo)

    if repo is None:
        if record_metric and metrics is not None:
            metrics.alert_unmapped(alert.alertname)
        return AlertPromotionVerdict(promote=False, reason="unmapped_repo", repo=None)

    if has_open_case:
        return AlertPromotionVerdict(promote=False, reason="open_case_exists", repo=repo)

    severity = normalize_alert_severity(alert.severity)
    if severity == "critical":
        if alert.starts_at is None or alert.starts_at.year <= 1:
            return AlertPromotionVerdict(promote=False, reason="missing_starts_at", repo=repo)
        current = _as_utc(now if now is not None else datetime.now(UTC))
        elapsed = current - _as_utc(alert.starts_at)
        if elapsed < timedelta(0):
            return AlertPromotionVerdict(promote=False, reason="future_starts_at", repo=repo)
        min_duration = timedelta(minutes=active_policy.critical_min_minutes)
        if elapsed >= min_duration:
            return AlertPromotionVerdict(promote=True, reason="critical_sustained", repo=repo)
        return AlertPromotionVerdict(promote=False, reason="critical_below_min_duration", repo=repo)

    if severity == "warning":
        if recent_firing_count_24h >= active_policy.warning_min_repeats_24h:
            return AlertPromotionVerdict(promote=True, reason="warning_repeated_24h", repo=repo)
        return AlertPromotionVerdict(promote=False, reason="warning_below_repeat_threshold", repo=repo)

    return AlertPromotionVerdict(promote=False, reason="non_promotable_severity", repo=repo)
