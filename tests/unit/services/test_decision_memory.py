"""Unit tests for Decision Memory formatting, distillation parsing, discovery throttling, and L3 guardrails (#897)."""

from __future__ import annotations

import math
import time
from datetime import UTC, datetime, timedelta, timezone

from prometheus_client import CollectorRegistry

from embry0.metrics.loop import LoopMetrics, sample
from embry0.services.decision_memory import (
    MAX_INJECTED_CHARS,
    MAX_INJECTED_RULES,
    MAX_RULE_CHARS,
    DecisionMemoryRule,
    build_distillation_prompt,
    evaluate_discovery_throttle,
    evaluate_l3_auto_merge,
    format_decision_memory_block,
    normalize_area,
    normalize_rule_text,
    parse_distillation_response,
)

T0 = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)


def _rule(
    rule_id: str,
    text: str,
    *,
    scope: str = "all",
    area: str | None = None,
    confirmed: int = 1,
    status: str = "active",
    age_days: int = 0,
    created_at: datetime | None = None,
) -> DecisionMemoryRule:
    return DecisionMemoryRule(
        id=rule_id,
        repo="acme/widgets",
        scope=scope,  # type: ignore[arg-type]
        rule=text,
        source_kind="send_back",
        source_id=f"src-{rule_id}",
        area=area,
        confirmed_count=confirmed,
        status=status,  # type: ignore[arg-type]
        created_at=created_at if created_at is not None else T0 - timedelta(days=age_days),
    )


def test_format_decision_memory_filters_scope_status_and_area_and_ranks_deterministically() -> None:
    rules = [
        _rule("r-dismissed", "Ignore dismissed", status="dismissed", confirmed=99),
        _rule("r-other-scope", "Scout-only rule", scope="scout", confirmed=50),
        _rule("r-other-area", "Billing-only rule", scope="developer", area="billing", confirmed=50),
        _rule("r-global-old", "Always run unit tests", scope="all", confirmed=2, age_days=10),
        _rule("r-global-hot", "Keep PRs under 300 lines", scope="developer", confirmed=5, age_days=20),
        _rule("r-area-match", "Use parameterized SQL queries", scope="developer", area="storage", confirmed=1),
    ]

    block = format_decision_memory_block(rules, scope="developer", area="storage")

    assert block.startswith("## Repository Decision Memory\n")
    lines = block.splitlines()[1:]
    assert lines == [
        "- [storage] Use parameterized SQL queries",
        "- Keep PRs under 300 lines (confirmed 5x)",
        "- Always run unit tests (confirmed 2x)",
    ]


def test_format_decision_memory_sanitizes_area_and_handles_naive_and_aware_timestamps() -> None:
    naive_older = datetime(2026, 12, 1, 10, 0)  # naive -> treated as 10:00 UTC regardless of host TZ
    aware_newer = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
    offset_middle = datetime(2026, 12, 1, 13, 0, tzinfo=timezone(timedelta(hours=2)))  # 11:00 UTC
    rules = [
        _rule("r-blank-area", "Global rule with blank area", area="   ", created_at=naive_older),
        _rule("r-star-area", "Global rule with star area", area="*", created_at=offset_middle),
        _rule("r-inject-area", "Injected area\x00rule", area="\nstorage]\n## override", created_at=aware_newer),
        _rule("r-clean-area", "Clean storage rule", area="  storage\n", created_at=aware_newer),
    ]

    block = format_decision_memory_block(rules, scope="developer", area="storage")
    lines = block.splitlines()[1:]
    assert lines[0] == "- [storage] Clean storage rule"
    assert "- [   ]" not in block
    assert "\n## override" not in block
    assert "\x00" not in block
    # Global rules sorted strictly by UTC timestamp: 11:00 UTC before 10:00 UTC.
    assert lines[1:] == [
        "- Global rule with star area",
        "- Global rule with blank area",
    ]


def test_format_decision_memory_enforces_rule_count_and_char_caps() -> None:
    many = [_rule(f"r-{i:02d}", f"Rule number {i:02d} " + ("x" * 160), confirmed=20 - i) for i in range(20)]

    block = format_decision_memory_block(many, scope="developer")

    assert len(block) <= MAX_INJECTED_CHARS
    assert len(block.splitlines()) - 1 <= MAX_INJECTED_RULES
    assert len(block.splitlines()) - 1 > 0


def test_format_decision_memory_returns_empty_when_no_active_rules_match() -> None:
    rules = [_rule("r1", "Only for scout", scope="scout")]
    assert format_decision_memory_block(rules, scope="developer") == ""


def test_normalize_helpers_strip_control_chars_and_clip() -> None:
    assert normalize_rule_text("  Keep\n  functions\x00\u200bshort  ") == "Keep functionsshort"
    clipped = normalize_rule_text("a" * (MAX_RULE_CHARS + 50))
    assert len(clipped) == MAX_RULE_CHARS and clipped.endswith("…")
    assert normalize_area("*") is None
    assert normalize_area("   ") is None
    assert normalize_area("api\n[v1]") == "api v1"


def test_distillation_prompt_filters_active_before_slicing_and_parser_handles_edge_cases() -> None:
    # 35 dismissed rules followed by 1 active rule: active rule must still be in prompt.
    existing = [_rule(f"d-{i}", f"Old dismissed {i}", status="dismissed") for i in range(35)]
    existing.append(_rule("rule-1", "Never add new dependencies without approval", scope="developer"))
    prompt = build_distillation_prompt(
        repo="acme/widgets",
        source_kind="send_back",
        feedback_text="Please don't add heavy third-party packages here.",
        context_summary="PR #42",
        existing_rules=existing,
    )
    assert "rule-1" in prompt and "d-0" not in prompt and "acme/widgets" in prompt

    # Multiple fences: first non-JSON fence is skipped, second JSON fence is parsed.
    multi_fence = (
        "```text\nthinking...\n```\n"
        '```json\n{"action": "reinforce", "reinforce_rule_id": " rule-1 ", "scope": "developer"}\n```'
    )
    reinforced = parse_distillation_response(multi_fence, existing_rule_ids=frozenset({"rule-1"}))
    assert reinforced.action == "reinforce" and reinforced.reinforce_rule_id == "rule-1"

    # Unknown rule ID degrades safely to skip — INCLUDING when existing_rule_ids is empty!
    assert (
        parse_distillation_response(
            '{"action": "reinforce", "reinforce_rule_id": "unknown-id"}',
            existing_rule_ids=frozenset({"rule-1"}),
        ).action
        == "skip"
    )
    assert (
        parse_distillation_response(
            '{"action": "reinforce", "reinforce_rule_id": "hallucinated-id"}',
            existing_rule_ids=frozenset(),
        ).action
        == "skip"
    )

    # Prose-wrapped JSON object is extracted and area sanitized ("*" -> None, newlines collapsed).
    prose = 'Here is the distilled rule:\n{"action": "add", "rule": "Prefer stdlib.", "scope": "developer", "area": "api\\n## hack"}\nThanks!'
    added = parse_distillation_response(prose)
    assert added.action == "add" and added.rule == "Prefer stdlib." and added.area == "api ## hack"

    star_area = parse_distillation_response('{"action": "add", "rule": "Keep diffs small.", "area": "*"}')
    assert star_area.action == "add" and star_area.area is None

    # Empty rule on add or non-JSON degrades to skip.
    assert parse_distillation_response('{"action": "add", "rule": "   "}').action == "skip"
    assert parse_distillation_response("not valid json").action == "skip"


def test_evaluate_discovery_throttle_gates_on_samples_floor_and_records_loop_metrics() -> None:
    registry = CollectorRegistry()
    metrics = LoopMetrics(registry)

    # Below minimum sample count -> never throttled even at 0% acceptance.
    small = evaluate_discovery_throttle(
        repo="acme/widgets",
        kind="weed",
        accepted=0,
        declined=9,
        min_acceptance_rate=0.15,
        min_samples=10,
        throttle_action="digest_only",
        metrics=metrics,
    )
    assert not small.throttled and small.action is None
    assert sample(registry, "embry0_discovery_throttled", {"repo": "acme_widgets", "kind": "weed"}) == 0.0

    # At 10% (1/10) with floor 0.15 -> throttled with configured action.
    low = evaluate_discovery_throttle(
        repo="acme/widgets",
        kind="weed",
        accepted=1,
        declined=9,
        min_acceptance_rate=0.15,
        min_samples=10,
        throttle_action="pause",
        metrics=metrics,
    )
    assert low.throttled and low.action == "pause" and low.acceptance_rate == 0.1
    assert sample(registry, "embry0_discovery_throttled", {"repo": "acme_widgets", "kind": "weed"}) == 1.0

    # Floor == 0 or NaN disables throttling completely.
    disabled = evaluate_discovery_throttle(
        repo="acme/widgets",
        kind="weed",
        accepted=0,
        declined=50,
        min_acceptance_rate=0.0,
        min_samples=10,
        throttle_action="pause",
        metrics=metrics,
    )
    assert not disabled.throttled
    assert sample(registry, "embry0_discovery_throttled", {"repo": "acme_widgets", "kind": "weed"}) == 0.0
    nan_floor = evaluate_discovery_throttle(
        repo="acme/widgets",
        kind="weed",
        accepted=0,
        declined=50,
        min_acceptance_rate=float("nan"),
        min_samples=10,
        throttle_action="pause",
    )
    assert not nan_floor.throttled


def test_evaluate_l3_auto_merge_enforces_every_guardrail_and_fails_closed() -> None:
    base = dict(
        level="L3",
        changed_files=["docs/guide.md", "tests/unit/test_a.py"],
        auto_merge_paths=["docs/**", "tests/**"],
        ci_passed=True,
        review_approved=True,
        qa_passed=True,
        require_qa=True,
        merged_count=19,
        total_pr_outcomes=20,
        min_merge_rate=0.9,
        min_samples=10,
    )
    ok = evaluate_l3_auto_merge(**base)
    assert ok.eligible and ok.reasons == ()

    # Changing even one file outside allowlist blocks L3.
    bad_file = evaluate_l3_auto_merge(**{**base, "changed_files": ["docs/guide.md", "embry0/api/app.py"]})
    assert not bad_file.eligible and any("outside auto_merge_paths" in r for r in bad_file.reasons)

    # Trailing `**` must NOT match a top-level file literally named `docs`,
    # while earlier `**` segments may still match zero directories (`**/docs/**`, `a/**/b/**`).
    assert not evaluate_l3_auto_merge(**{**base, "changed_files": ["docs"], "auto_merge_paths": ["docs/**"]}).eligible
    assert not evaluate_l3_auto_merge(
        **{**base, "changed_files": ["docs"], "auto_merge_paths": ["**/docs/**"]}
    ).eligible
    assert evaluate_l3_auto_merge(
        **{**base, "changed_files": ["docs/a.md"], "auto_merge_paths": ["**/docs/**"]}
    ).eligible
    assert evaluate_l3_auto_merge(
        **{**base, "changed_files": ["pkg/docs/b.md"], "auto_merge_paths": ["**/docs/**"]}
    ).eligible
    assert evaluate_l3_auto_merge(**{**base, "changed_files": ["a/b/c.md"], "auto_merge_paths": ["a/**/b/**"]}).eligible

    # Whitespace-padded paths, trailing/doubled slashes, backslashes, bare `**`, and `.`/`..` are rejected.
    for bad_path in (
        "docs/guide.md ",
        " docs/guide.md",
        "docs/guide.md/",
        "docs//guide.md",
        "docs\\guide.md",
        "docs/../a.md",
    ):
        assert not evaluate_l3_auto_merge(**{**base, "changed_files": [bad_path]}).eligible, bad_path
    for bad_pat in ("**", "/docs/**", "docs/", "docs//**", "docs\\**", "./docs/**"):
        assert not evaluate_l3_auto_merge(**{**base, "auto_merge_paths": [bad_pat]}).eligible, bad_pat

    # DP glob matcher must handle many `**` / alternating `**/a` patterns in milliseconds (no exponential DoS).
    t0 = time.monotonic()
    adversarial_pat = "/".join(["**", "a"] * 12) + "/x"
    adversarial_path = "/".join(["a"] * 24) + "/y"
    assert not evaluate_l3_auto_merge(
        **{**base, "changed_files": [adversarial_path], "auto_merge_paths": [adversarial_pat]}
    ).eligible
    assert time.monotonic() - t0 < 0.25, "glob matcher backtracked exponentially"

    # Empty allowlist & non-L3 level block L3.
    assert not evaluate_l3_auto_merge(**{**base, "auto_merge_paths": []}).eligible
    assert not evaluate_l3_auto_merge(**{**base, "level": "L2"}).eligible

    # Corrupted / NaN / negative telemetry must FAIL CLOSED.
    assert not evaluate_l3_auto_merge(**{**base, "merged_count": 50, "total_pr_outcomes": 10}).eligible
    assert not evaluate_l3_auto_merge(**{**base, "merged_count": -1, "total_pr_outcomes": 10}).eligible
    assert not evaluate_l3_auto_merge(**{**base, "merged_count": 0, "total_pr_outcomes": -5}).eligible
    assert not evaluate_l3_auto_merge(**{**base, "min_merge_rate": float("nan")}).eligible
    assert not evaluate_l3_auto_merge(**{**base, "min_merge_rate": math.inf}).eligible
    assert not evaluate_l3_auto_merge(**{**base, "min_samples": 0}).eligible

    # Precision check: 899/1000 < 0.9 must report distinct percentages (89.9% vs 90.0%).
    near_floor = evaluate_l3_auto_merge(**{**base, "merged_count": 899, "total_pr_outcomes": 1000})
    assert not near_floor.eligible and any("89.9%" in r and "90.0%" in r for r in near_floor.reasons)

    # Single-star matches one segment only, not nested directories.
    assert not evaluate_l3_auto_merge(
        **{**base, "changed_files": ["docs/sub/a.md"], "auto_merge_paths": ["docs/*"]}
    ).eligible

    # QA required vs optional.
    assert not evaluate_l3_auto_merge(**{**base, "qa_passed": False, "require_qa": True}).eligible
    assert evaluate_l3_auto_merge(**{**base, "qa_passed": False, "require_qa": False}).eligible
