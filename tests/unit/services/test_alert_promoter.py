"""Unit tests for Alertmanager alert promotion policy (#898)."""

from __future__ import annotations

import math
from datetime import UTC, datetime, timedelta, timezone

import pytest
from prometheus_client import CollectorRegistry

from embry0.metrics.loop import LoopMetrics, sample
from embry0.services.healing.alert_promoter import (
    AlertEventRecord,
    AlertPromotionPolicy,
    evaluate_alert_promotion,
)
from embry0.services.healing.signals import normalize_alert_severity, signal_from_alert

NOW = datetime(2026, 12, 22, 12, 0, tzinfo=UTC)


def _alert(**overrides) -> AlertEventRecord:
    base = dict(
        fingerprint="fp-1",
        alertname="HighErrorRate",
        status="firing",
        severity="critical",
        repo="acme/widgets",
        starts_at=NOW - timedelta(minutes=6),
    )
    base.update(overrides)
    return AlertEventRecord(**base)  # type: ignore[arg-type]


def test_critical_alert_promotes_only_after_min_duration() -> None:
    policy = AlertPromotionPolicy(critical_min_minutes=5.0, warning_min_repeats_24h=3)

    transient = evaluate_alert_promotion(
        _alert(starts_at=NOW - timedelta(minutes=4, seconds=59)), now=NOW, policy=policy
    )
    assert not transient.promote and transient.reason == "critical_below_min_duration"

    sustained = evaluate_alert_promotion(_alert(starts_at=NOW - timedelta(minutes=5)), now=NOW, policy=policy)
    assert sustained.promote and sustained.reason == "critical_sustained" and sustained.repo == "acme/widgets"

    # Case-insensitive status handling matches signals.py.
    upper_status = evaluate_alert_promotion(_alert(status="  FIRING "), now=NOW, policy=policy)
    assert upper_status.promote


def test_datetime_edge_cases_zero_time_future_clock_skew_and_naive_vs_offset() -> None:
    # Alertmanager zero time (0001-01-01) is treated as missing, never promoted as 2026-year elapsed.
    zero_ts = datetime(1, 1, 1, tzinfo=UTC)
    assert evaluate_alert_promotion(_alert(starts_at=zero_ts), now=NOW).reason == "missing_starts_at"

    # Future starts_at (clock skew) returns distinct future_starts_at even when critical_min_minutes == 0.
    future = NOW + timedelta(seconds=30)
    skew = evaluate_alert_promotion(
        _alert(starts_at=future),
        now=NOW,
        policy=AlertPromotionPolicy(critical_min_minutes=0.0),
    )
    assert not skew.promote and skew.reason == "future_starts_at"

    # Naive datetime is treated as UTC; non-UTC aware offset is converted accurately.
    naive_6m_ago = datetime(2026, 12, 22, 11, 54)
    offset_6m_ago = datetime(2026, 12, 22, 13, 54, tzinfo=timezone(timedelta(hours=2)))
    assert evaluate_alert_promotion(_alert(starts_at=naive_6m_ago), now=NOW).promote
    assert evaluate_alert_promotion(_alert(starts_at=offset_6m_ago), now=NOW).promote


def test_warning_alert_promotes_only_when_repeated_in_24h() -> None:
    policy = AlertPromotionPolicy(critical_min_minutes=5.0, warning_min_repeats_24h=3)

    twice = evaluate_alert_promotion(_alert(severity="warn"), recent_firing_count_24h=2, now=NOW, policy=policy)
    assert not twice.promote and twice.reason == "warning_below_repeat_threshold"

    thrice = evaluate_alert_promotion(_alert(severity="warning"), recent_firing_count_24h=3, now=NOW, policy=policy)
    assert thrice.promote and thrice.reason == "warning_repeated_24h"

    with pytest.raises(ValueError):
        evaluate_alert_promotion(_alert(severity="warning"), recent_firing_count_24h=-1, now=NOW)
    with pytest.raises(ValueError):
        evaluate_alert_promotion(_alert(severity="warning"), recent_firing_count_24h=True, now=NOW)


def test_unmapped_alert_uses_bounded_loop_metrics_and_respects_record_metric_flag() -> None:
    registry = CollectorRegistry()
    metrics = LoopMetrics(registry)

    # Whitespace-only repo is treated as unmapped.
    v1 = evaluate_alert_promotion(_alert(alertname="Orphan Alert!", repo="   "), now=NOW, metrics=metrics)
    assert not v1.promote and v1.reason == "unmapped_repo" and v1.repo is None
    assert sample(registry, "embry0_alert_unmapped_total", {"alertname": "orphan_alert"}) == 1.0

    # record_metric=False skips metric increment.
    v2 = evaluate_alert_promotion(
        _alert(alertname="Orphan Alert!", repo=None), now=NOW, metrics=metrics, record_metric=False
    )
    assert not v2.promote and v2.reason == "unmapped_repo"
    assert sample(registry, "embry0_alert_unmapped_total", {"alertname": "orphan_alert"}) == 1.0

    # Cardinality cap: 70 distinct alertnames overflow into 'other'.
    for i in range(70):
        evaluate_alert_promotion(_alert(alertname=f"DynamicAlert{i}", repo=None), now=NOW, metrics=metrics)
    assert (sample(registry, "embry0_alert_unmapped_total", {"alertname": "other"}) or 0.0) >= 1.0


def test_policy_rejects_invalid_values() -> None:
    for bad_mins in (float("nan"), math.inf, -1.0, True):
        with pytest.raises(ValueError):
            AlertPromotionPolicy(critical_min_minutes=bad_mins)  # type: ignore[arg-type]
    for bad_repeats in (0, -3, False):
        with pytest.raises(ValueError):
            AlertPromotionPolicy(warning_min_repeats_24h=bad_repeats)  # type: ignore[arg-type]


def test_severity_normalization_matches_signals_and_other_guards() -> None:
    assert evaluate_alert_promotion(_alert(status="resolved"), now=NOW).reason == "not_firing"
    assert evaluate_alert_promotion(_alert(), has_open_case=True, now=NOW).reason == "open_case_exists"
    assert evaluate_alert_promotion(_alert(severity="info"), now=NOW).reason == "non_promotable_severity"
    assert evaluate_alert_promotion(_alert(starts_at=None), now=NOW).reason == "missing_starts_at"

    for raw, expected in (
        ("PAGE", "critical"),
        ("crit", "critical"),
        ("FATAL", "critical"),
        ("warn", "warning"),
        ("", None),
    ):
        assert normalize_alert_severity(raw) == expected
    sig = signal_from_alert(
        {"status": "firing", "labels": {"alertname": "Crash", "severity": "crit", "repo": "acme/widgets"}},
        repo_map={},
        default_repo=None,
    )
    assert sig is not None and sig.severity == "critical"
