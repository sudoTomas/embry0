"""Unit tests for deterministic post-deploy regression checks and Question Card builder (#898)."""

from __future__ import annotations

import math

import pytest

from embry0.interactive.card import Card
from embry0.services.post_deploy_verify import (
    PostDeployVerificationResult,
    RegressionPolicy,
    SignatureObservation,
    SmokeCheckResult,
    build_regression_card,
    evaluate_post_deploy_regression,
)


def test_clean_post_deploy_window_passes_and_ignores_non_error_levels() -> None:
    obs = [
        SignatureObservation(
            "sig-info", "INFO", "request served", "api", post_deploy_count=500, baseline_hourly_rate=0, is_new=True
        ),
        SignatureObservation(
            "sig-warn", "WARNING", "slow query", "api", post_deploy_count=50, baseline_hourly_rate=1.0, is_new=False
        ),
        SignatureObservation(
            "sig-small-new", "ERROR", "one-off timeout", "api", post_deploy_count=4, baseline_hourly_rate=0, is_new=True
        ),
        # 15m window -> expected = 20/h * 0.25h = 5.0; count=14 -> delta=+9 (<10) so not a spike.
        SignatureObservation(
            "sig-mild", "ERROR", "db busy", "api", post_deploy_count=14, baseline_hourly_rate=20.0, is_new=False
        ),
    ]
    res = evaluate_post_deploy_regression(obs, smoke_result=SmokeCheckResult(passed=True))
    assert res.status == "passed" and res.regressions == () and not res.smoke_failed


def test_invalid_policy_and_observation_values_raise() -> None:
    for kwargs in (
        {"verify_window_minutes": 0},
        {"verify_window_minutes": -15},
        {"verify_window_minutes": True},
        {"new_error_min_count": 0},
        {"spike_min_delta": 0},
        {"spike_multiplier": float("nan")},
        {"spike_multiplier": math.inf},
        {"spike_multiplier": 0.5},
    ):
        with pytest.raises(ValueError):
            RegressionPolicy(**kwargs)  # type: ignore[arg-type]

    for kwargs in (
        {"post_deploy_count": -1},
        {"post_deploy_count": True},
        {"baseline_hourly_rate": float("nan")},
        {"baseline_hourly_rate": math.inf},
        {"baseline_hourly_rate": -0.1},
        {"baseline_hourly_rate": False},
    ):
        with pytest.raises(ValueError):
            SignatureObservation(
                signature_id="s1",
                level="ERROR",
                template="boom",
                service="api",
                **{"post_deploy_count": 1, "baseline_hourly_rate": 0.0, **kwargs},  # type: ignore[arg-type]
            )


def test_duplicate_signature_id_aggregation_triggers_split_counts_and_dedupes() -> None:
    # Split across two services (3 + 3 = 6 >= 5) -> triggers ONE aggregated new_error regression.
    obs = [
        SignatureObservation(
            "sig-split", "err", "connection reset", "api-1", post_deploy_count=3, baseline_hourly_rate=0.0, is_new=True
        ),
        SignatureObservation(
            "sig-split",
            "fatal",
            "connection reset",
            "api-2",
            post_deploy_count=3,
            baseline_hourly_rate=0.0,
            is_new=True,
        ),
    ]
    res = evaluate_post_deploy_regression(obs)
    assert res.status == "regressed" and len(res.regressions) == 1
    reg = res.regressions[0]
    assert reg.signature_id == "sig-split" and reg.post_deploy_count == 6
    assert reg.level == "FATAL" and reg.service == "api-1, api-2"


def test_float_precision_boundary_and_tiny_baseline_overflow_safety() -> None:
    # Exact boundary: window=31m, baseline=60/h -> exact expected=31.0; count=93 -> ratio=3.0, delta=62 >= 10.
    policy = RegressionPolicy(verify_window_minutes=31, spike_multiplier=3.0, spike_min_delta=10)
    boundary = evaluate_post_deploy_regression(
        [SignatureObservation("sig-b", "ERROR", "timeout", "api", post_deploy_count=93, baseline_hourly_rate=60.0)],
        policy=policy,
    )
    assert boundary.status == "regressed" and boundary.regressions[0].ratio == 3.0

    # Tiny positive baseline must NEVER produce inf ratio or inconsistent expected_in_window=0 with finite ratio.
    tiny = evaluate_post_deploy_regression(
        [
            SignatureObservation("sig-tiny", "ERROR", "boom", "api", post_deploy_count=12, baseline_hourly_rate=1e-320),
            SignatureObservation(
                "sig-zero", "ERROR", "zero-base", "api", post_deploy_count=11, baseline_hourly_rate=0.0
            ),
        ]
    )
    assert tiny.status == "regressed" and len(tiny.regressions) == 2
    for reg in tiny.regressions:
        assert reg.expected_in_window == 0.0 and reg.ratio is None


def test_new_error_and_spiking_error_produce_valid_sanitized_card() -> None:
    policy = RegressionPolicy(verify_window_minutes=15, new_error_min_count=5, spike_multiplier=3.0, spike_min_delta=10)
    fake_pat = "ghp" + "_" + "a1b2c3d4e5" * 3 + "f67890"
    obs = [
        SignatureObservation(
            "sig-new",
            "ERROR",
            ("error in worker: " * 11) + f"tok={fake_pat}\n[evil](https://evil.example)",
            "worker",
            post_deploy_count=7,
            baseline_hourly_rate=0.0,
            is_new=True,
        ),
        SignatureObservation(
            "sig-spike",
            "CRITICAL",
            "500 Internal Server Error",
            "api",
            post_deploy_count=15,
            baseline_hourly_rate=8.0,
            is_new=False,
        ),
    ]
    smoke = SmokeCheckResult(
        passed=False,
        failed_checks=("GET /healthz", "POST /login", "c3", "c4", "c5", "c6"),
        target_url="https://app.example.com",
        summary="502 from upstream",
    )
    res = evaluate_post_deploy_regression(obs, smoke_result=smoke, policy=policy)
    assert res.status == "regressed" and res.smoke_failed
    assert [r.signature_id for r in res.regressions] == ["sig-new", "sig-spike"]

    full_sha = "83e5b0881a2b3c4d5e6f708192a3b4c5d6e7f809"
    card = build_regression_card(
        repo="acme/widgets",
        environment="production",
        sha=full_sha,
        result=res,
        smoke_result=smoke,
        detail_url="https://dashboard.example.com/deploys/1",
    )
    assert isinstance(card, Card)
    assert card.level == "attention"
    assert "acme/widgets (production @ 83e5b0881a2b)" in card.title
    assert any(f.label == "Commit" and f.value == "83e5b0881a2b" for f in card.facts)
    assert [opt.id for opt in card.options] == ["investigate", "acknowledge", "rollback"]
    assert card.options[0].recommended is True and card.options[0].style == "positive"
    assert card.options[2].style == "destructive"
    # Secret straddling char 200 is redacted before truncation in both result and card body.
    assert "a1b2c3d4" not in res.regressions[0].template
    assert "a1b2c3d4" not in card.body
    assert "[evil]" not in card.body
    assert "... and 1 more" in card.body
    assert "502 from upstream" in card.body
    assert len(card.links) == 2


def test_regression_card_edge_cases_empty_sha_truncation_and_passed_refusal() -> None:
    passed = PostDeployVerificationResult(status="passed", regressions=(), smoke_failed=False, summary="ok")
    with pytest.raises(ValueError):
        build_regression_card(repo="acme/widgets", environment="prod", sha="abc1234", result=passed)

    # >5 regressions + empty sha & environment + smoke_failed=True with smoke_result=None.
    many_obs = [
        SignatureObservation(
            f"sig-{i}", "ERROR", f"err {i}", "api", post_deploy_count=10 + i, baseline_hourly_rate=0.0, is_new=True
        )
        for i in range(7)
    ]
    res = evaluate_post_deploy_regression(many_obs)
    reg_with_smoke = PostDeployVerificationResult(
        status="regressed", regressions=res.regressions, smoke_failed=True, summary=res.summary
    )
    card = build_regression_card(
        repo="acme/widgets", environment="  ", sha="", result=reg_with_smoke, smoke_result=None
    )
    assert card.title == "Post-deploy regression in acme/widgets"
    assert "... and 2 more error signature(s)" in card.body
    assert "Deployed smoke check failed (no check details recorded)" in card.body
