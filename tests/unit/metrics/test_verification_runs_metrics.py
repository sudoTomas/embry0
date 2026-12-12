"""The verification runs' metrics and alert rules (spec 2026-12-10, section 12).

Every series an alert reads exists from the first scrape (seeded at 0), every
label is from a closed set, and the one join's two sides carry the backend
label alone (#371). The rules' behaviour is promtool's to test
(infra/prometheus/verification-runs.rules.test.yml); this pins what promtool
cannot see: what the process writes.
"""

from __future__ import annotations

import re
from pathlib import Path

import yaml

from embry0.metrics.loop import LoopMetrics, sample
from embry0.workflows.verification_runs.backend import BACKENDS, ENDED_STATUSES

RULES = Path(__file__).resolve().parents[3] / "infra" / "prometheus" / "verification-runs.rules.yml"


def test_every_series_an_alert_reads_exists_from_the_start() -> None:
    metrics = LoopMetrics()
    r = metrics.registry
    for backend in BACKENDS:
        for outcome in ENDED_STATUSES:
            assert sample(r, "embry0_verification_runs_total", {"backend": backend, "outcome": outcome}) == 0, (
                f"runs_total{{{backend},{outcome}}} must be seeded: an increase() over a series created at the first "
                "error misses that error"
            )
        for name in (
            "embry0_verification_runs_overdue",
            "embry0_verification_backend_in_use",
            "embry0_verification_backend_up",
        ):
            assert sample(r, name, {"backend": backend}) == 0, f"{name}{{{backend}}} must be seeded"
        assert sample(r, "embry0_verification_backend_errors_total", {"backend": backend, "reason": "head_moved"}) == 0


def test_the_engine_s_events_are_counted_under_closed_labels() -> None:
    metrics = LoopMetrics()
    r = metrics.registry
    metrics.verification_run_ended(backend="github_workflow", outcome="failed", seconds=120.0)
    metrics.verification_run_ended(backend="someone_elses", outcome="weird", seconds=None)
    metrics.verification_backend_error(backend="local_runner", reason="queue_timeout")
    assert sample(r, "embry0_verification_runs_total", {"backend": "github_workflow", "outcome": "failed"}) == 1
    assert sample(r, "embry0_verification_runs_total", {"backend": "github_workflow", "outcome": "error"}) == 1, (
        "a label outside the closed sets is folded into one that is, never a new series"
    )
    assert (
        sample(r, "embry0_verification_backend_errors_total", {"backend": "local_runner", "reason": "queue_timeout"})
        == 1
    )


def test_the_state_gauges_write_every_backend() -> None:
    metrics = LoopMetrics()
    r = metrics.registry
    metrics.verification_state(
        active={("github_workflow", "running"): 2}, overdue={"local_runner": 1}, in_use=["github_workflow"], up=[]
    )
    assert sample(r, "embry0_verification_runs_active", {"backend": "github_workflow", "state": "running"}) == 2
    assert sample(r, "embry0_verification_runs_active", {"backend": "local_runner", "state": "queued"}) == 0
    assert sample(r, "embry0_verification_runs_overdue", {"backend": "local_runner"}) == 1
    assert sample(r, "embry0_verification_backend_in_use", {"backend": "github_workflow"}) == 1
    assert sample(r, "embry0_verification_backend_up", {"backend": "github_workflow"}) == 0


def test_the_backend_down_join_reads_the_backend_label_on_both_sides() -> None:
    """#371: an `and on(...)` against a side that lacks the label can never match, so the rule can never fire."""
    rules = {r["alert"]: r for g in yaml.safe_load(RULES.read_text())["groups"] for r in g["rules"]}
    expr = " ".join(rules["Embry0VerificationBackendDown"]["expr"].split())
    assert re.search(r"max by \(backend\) \(embry0_verification_backend_up\)", expr), expr
    assert re.search(r"and on\(backend\) \(max by \(backend\) \(embry0_verification_backend_in_use\)", expr), expr
    assert set(rules) >= {
        "Embry0VerificationRunOverdue",
        "Embry0VerificationBackendDown",
        "Embry0VerificationRunsErroring",
        "Embry0VerificationRunsTimingOut",
    }


def test_ci_runs_the_rules_tests() -> None:
    ci = (Path(__file__).resolve().parents[3] / ".github" / "workflows" / "ci.yml").read_text()
    assert "verification-runs.rules.test.yml" in ci, "the promtool step must run the verification runs' rule tests"
