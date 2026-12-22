"""Unit tests for Decision Memory formatting, distillation parsing, discovery throttling, and L3 guardrails (#897)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from embry0.services.decision_memory import (
    DISCOVERY_THROTTLED,
    MAX_INJECTED_CHARS,
    MAX_INJECTED_RULES,
    MAX_RULE_CHARS,
    DecisionMemoryRule,
    build_distillation_prompt,
    evaluate_discovery_throttle,
    evaluate_l3_auto_merge,
    format_decision_memory_block,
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
        created_at=T0 - timedelta(days=age_days),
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


def test_format_decision_memory_enforces_rule_count_and_char_caps() -> None:
    many = [_rule(f"r-{i:02d}", f"Rule number {i:02d} " + ("x" * 160), confirmed=20 - i) for i in range(20)]

    block = format_decision_memory_block(many, scope="developer")

    assert len(block) <= MAX_INJECTED_CHARS
    assert len(block.splitlines()) - 1 <= MAX_INJECTED_RULES
    assert len(block.splitlines()) - 1 > 0


def test_format_decision_memory_returns_empty_when_no_active_rules_match() -> None:
    rules = [_rule("r1", "Only for scout", scope="scout")]
    assert format_decision_memory_block(rules, scope="developer") == ""


def test_normalize_rule_text_collapses_whitespace_and_clips() -> None:
    assert normalize_rule_text("  Keep\n  functions\tshort  ") == "Keep functions short"
    clipped = normalize_rule_text("a" * (MAX_RULE_CHARS + 50))
    assert len(clipped) == MAX_RULE_CHARS and clipped.endswith("…")


def test_distillation_prompt_and_parser_handle_add_reinforce_and_malformed_output() -> None:
    existing = [_rule("rule-1", "Never add new dependencies without approval", scope="developer")]
    prompt = build_distillation_prompt(
        repo="acme/widgets",
        source_kind="send_back",
        feedback_text="Please don't add heavy third-party packages here.",
        context_summary="PR #42",
        existing_rules=existing,
    )
    assert "rule-1" in prompt and "acme/widgets" in prompt

    reinforced = parse_distillation_response(
        '```json\n{"action": "reinforce", "reinforce_rule_id": "rule-1", "scope": "developer"}\n```',
        existing_rule_ids=frozenset({"rule-1"}),
    )
    assert reinforced.action == "reinforce" and reinforced.reinforce_rule_id == "rule-1"

    # Unknown rule ID degrades safely to skip.
    bad_reinforce = parse_distillation_response(
        '{"action": "reinforce", "reinforce_rule_id": "unknown-id"}',
        existing_rule_ids=frozenset({"rule-1"}),
    )
    assert bad_reinforce.action == "skip"

    added = parse_distillation_response(
        '{"action": "add", "rule": "Prefer stdlib over external packages.", "scope": "developer", "area": "api"}'
    )
    assert added.action == "add" and added.rule == "Prefer stdlib over external packages." and added.area == "api"

    # Empty rule on add or non-JSON degrades to skip.
    assert parse_distillation_response('{"action": "add", "rule": "   "}').action == "skip"
    assert parse_distillation_response("not valid json").action == "skip"


def test_evaluate_discovery_throttle_gates_on_samples_floor_and_updates_gauge() -> None:
    # Below minimum sample count -> never throttled even at 0% acceptance.
    small = evaluate_discovery_throttle(
        repo="acme/widgets",
        kind="weed",
        accepted=0,
        declined=9,
        min_acceptance_rate=0.15,
        min_samples=10,
        throttle_action="digest_only",
    )
    assert not small.throttled and small.action is None
    assert DISCOVERY_THROTTLED.labels(repo="acme/widgets", kind="weed")._value.get() == 0.0

    # At 10% (1/10) with floor 0.15 -> throttled with configured action.
    low = evaluate_discovery_throttle(
        repo="acme/widgets",
        kind="weed",
        accepted=1,
        declined=9,
        min_acceptance_rate=0.15,
        min_samples=10,
        throttle_action="pause",
    )
    assert low.throttled and low.action == "pause" and low.acceptance_rate == 0.1
    assert DISCOVERY_THROTTLED.labels(repo="acme/widgets", kind="weed")._value.get() == 1.0

    # Floor == 0 disables throttling completely.
    disabled = evaluate_discovery_throttle(
        repo="acme/widgets",
        kind="weed",
        accepted=0,
        declined=50,
        min_acceptance_rate=0.0,
        min_samples=10,
        throttle_action="pause",
    )
    assert not disabled.throttled
    assert DISCOVERY_THROTTLED.labels(repo="acme/widgets", kind="weed")._value.get() == 0.0


def test_evaluate_l3_auto_merge_enforces_every_guardrail() -> None:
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

    # Empty allowlist blocks L3 even at level L3.
    empty_allow = evaluate_l3_auto_merge(**{**base, "auto_merge_paths": []})
    assert not empty_allow.eligible and any("allowlist is empty" in r for r in empty_allow.reasons)

    # Level L2 never auto-merges.
    l2 = evaluate_l3_auto_merge(**{**base, "level": "L2"})
    assert not l2.eligible and any("not 'L3'" in r for r in l2.reasons)

    # Low merge rate or insufficient samples blocks L3.
    low_rate = evaluate_l3_auto_merge(**{**base, "merged_count": 8, "total_pr_outcomes": 10})
    assert not low_rate.eligible and any("below floor" in r for r in low_rate.reasons)
    few = evaluate_l3_auto_merge(**{**base, "merged_count": 5, "total_pr_outcomes": 5})
    assert not few.eligible and any("insufficient PR history" in r for r in few.reasons)

    # Single-star matches one segment only, not nested directories; traversal is rejected.
    single_star = evaluate_l3_auto_merge(**{**base, "changed_files": ["docs/sub/a.md"], "auto_merge_paths": ["docs/*"]})
    assert not single_star.eligible
    traversal = evaluate_l3_auto_merge(
        **{**base, "changed_files": ["docs/../secrets.py"], "auto_merge_paths": ["docs/**"]}
    )
    assert not traversal.eligible

    # QA required vs optional.
    no_qa = evaluate_l3_auto_merge(**{**base, "qa_passed": False, "require_qa": True})
    assert not no_qa.eligible and any("QA verification" in r for r in no_qa.reasons)
    qa_opt = evaluate_l3_auto_merge(**{**base, "qa_passed": False, "require_qa": False})
    assert qa_opt.eligible
