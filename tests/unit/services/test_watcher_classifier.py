"""Unit tests for Stage 1 sandbox-free watcher classifier (#898)."""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest

from embry0.services.background_models import BackgroundCallRefused, Endpoint
from embry0.services.log_signatures import LogCluster
from embry0.services.signature_delta import Change, SignatureChange, WindowDelta
from embry0.services.watcher_classifier import (
    ClusterVerdict,
    Stage1Result,
    build_user_prompt,
    classify_window_stage1,
    decide_escalation,
    parse_stage1_result,
)


def _delta(*items: tuple[str, str, Change, int]) -> WindowDelta:
    return WindowDelta(
        changes=tuple(
            SignatureChange(
                signature_id=sig,
                template=tmpl,
                change=chg,
                count=cnt,
                previous_count=0 if chg == Change.NEW else 2,
                silent_seconds=None,
            )
            for sig, tmpl, chg, cnt in items
        )
    )


def _endpoint() -> Endpoint:
    return Endpoint(
        model="custom/qwen3-32b",
        upstream_model="qwen3-32b",
        root="http://127.0.0.1:8000/v1",
        key="k",
        local=True,
        free=True,
        structured_output=True,
    )


def test_build_user_prompt_redacts_secrets_and_respects_char_cap():
    delta = _delta(("sig-1", "ERROR failed auth Bearer sk-secret-token-1234567890abcdef", Change.NEW, 12))
    clusters = [
        LogCluster(
            signature_id="sig-1",
            template="ERROR failed auth Bearer sk-secret-token-1234567890abcdef",
            count=12,
            samples=["2026-12-22 ERROR auth Bearer sk-secret-token-1234567890abcdef " + ("x" * 2000)],
            services=["api"],
        )
    ]
    prompt = build_user_prompt(
        stack_name="prod-web",
        repo="acme/web",
        window_delta=delta,
        clusters=clusters,
        recent_deploys=["deployed abc123: api"],
        open_issues=["Fix login retry"],
        max_chars=1200,
    )
    assert len(prompt) <= 1200
    assert "sk-secret-token-1234567890abcdef" not in prompt
    assert "sig-1" in prompt
    assert "acme/web" in prompt


def test_parse_stage1_result_accepts_fenced_json_and_filters_unknown_signatures():
    raw = """Here is the classification:
```json
{
  "verdicts": [
    {
      "signature_id": "sig-1",
      "classification": "noise",
      "confidence": 0.92,
      "severity": "low",
      "summary": "Expected client 404",
      "suspect_service": "web"
    },
    {
      "signature_id": "hallucinated-sig",
      "classification": "actionable_code_bug",
      "confidence": 0.99,
      "severity": "critical",
      "summary": "Made up"
    }
  ],
  "rationale": "Only client 404s observed."
}
```
"""
    parsed = parse_stage1_result(raw, allowed_signature_ids={"sig-1"})
    assert len(parsed.verdicts) == 1
    assert parsed.verdicts[0].signature_id == "sig-1"
    assert parsed.verdicts[0].classification == "noise"


def test_parse_stage1_result_rejects_malformed_or_out_of_range_confidence():
    with pytest.raises(ValueError):
        parse_stage1_result("not json at all")
    with pytest.raises(ValueError):
        parse_stage1_result(
            json.dumps(
                {
                    "verdicts": [
                        {
                            "signature_id": "sig-1",
                            "classification": "noise",
                            "confidence": 1.5,
                            "severity": "low",
                            "summary": "bad confidence",
                        }
                    ]
                }
            )
        )


def test_decide_escalation_suppresses_when_all_notable_clusters_are_benign():
    delta = _delta(
        ("sig-1", "client disconnect", Change.NEW, 8),
        ("sig-2", "upstream 503", Change.SPIKING, 20),
    )
    result = Stage1Result(
        verdicts=[
            ClusterVerdict(
                signature_id="sig-1",
                classification="noise",
                confidence=0.9,
                severity="low",
                summary="Client closed connection",
            ),
            ClusterVerdict(
                signature_id="sig-2",
                classification="external_transient",
                confidence=0.85,
                severity="medium",
                summary="Transient upstream blip",
            ),
        ]
    )
    decision = decide_escalation(result, delta, min_confidence=0.65)
    assert decision.escalate is False
    assert decision.reason == "no_actionable_clusters"
    assert decision.actionable_verdicts == ()


def test_decide_escalation_escalates_highest_severity_actionable_cluster():
    delta = _delta(
        ("sig-1", "minor warning", Change.NEW, 5),
        ("sig-2", "NullPointerException in checkout", Change.REGRESSED, 15),
    )
    result = Stage1Result(
        verdicts=[
            ClusterVerdict(
                signature_id="sig-1",
                classification="needs_deep_investigation",
                confidence=0.70,
                severity="medium",
                summary="Possible race",
            ),
            ClusterVerdict(
                signature_id="sig-2",
                classification="actionable_code_bug",
                confidence=0.91,
                severity="critical",
                summary="Null dereference in checkout handler",
                suspect_service="checkout",
            ),
        ]
    )
    decision = decide_escalation(result, delta, min_confidence=0.65)
    assert decision.escalate is True
    assert decision.reason == "actionable_cluster"
    assert decision.primary_signature_id == "sig-2"
    assert [v.signature_id for v in decision.actionable_verdicts] == ["sig-2", "sig-1"]


def test_decide_escalation_fails_safe_when_notable_cluster_omitted():
    delta = _delta(
        ("sig-1", "benign 404", Change.NEW, 5),
        ("sig-2", "unhandled panic", Change.NEW, 9),
    )
    result = Stage1Result(
        verdicts=[
            ClusterVerdict(
                signature_id="sig-1",
                classification="noise",
                confidence=0.95,
                severity="low",
                summary="Benign 404",
            )
        ]
    )
    decision = decide_escalation(result, delta)
    assert decision.escalate is True
    assert decision.reason == "unclassified_notable_fallback"
    assert decision.primary_signature_id == "sig-2"


@pytest.mark.asyncio
async def test_classify_window_stage1_short_circuits_when_no_notable_changes():
    delta = _delta(("sig-1", "steady error", Change.STEADY, 5))
    calls = AsyncMock()
    decision = await classify_window_stage1(
        stack_name="prod",
        repo="acme/web",
        window_delta=delta,
        clusters=[],
        endpoint=_endpoint(),
        client=AsyncMock(spec=httpx.AsyncClient),
        calls=calls,
    )
    assert decision.escalate is False
    assert decision.reason == "no_notable_changes"
    calls.ask.assert_not_awaited()


@pytest.mark.asyncio
async def test_classify_window_stage1_fails_safe_on_http_or_budget_error():
    delta = _delta(("sig-1", "db pool exhausted", Change.NEW, 10))
    clusters = [LogCluster(signature_id="sig-1", template="db pool exhausted", count=10, samples=["err"])]

    for exc in (
        httpx.ReadTimeout("timeout"),
        BackgroundCallRefused("watcher_classifier", "custom/qwen3-32b", Any),
        ValueError("malformed"),
    ):
        calls = AsyncMock()
        calls.ask = AsyncMock(side_effect=exc)
        decision = await classify_window_stage1(
            stack_name="prod",
            repo="acme/web",
            window_delta=delta,
            clusters=clusters,
            endpoint=_endpoint(),
            client=AsyncMock(spec=httpx.AsyncClient),
            calls=calls,
        )
        assert decision.escalate is True
        assert decision.reason == "classifier_error_fallback"
        assert decision.primary_signature_id == "sig-1"
        assert decision.error is not None
