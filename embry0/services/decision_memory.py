"""Decision Memory formatting, distillation parsing, discovery throttling, and L3 guardrails (#897).

This module holds the pure, database-free core of the feedback-to-memory loop:

1. **Decision Memory prompt injection:** bounds and formats active repo-scoped
   rules into a compact ``## Repository Decision Memory`` block (<= 12 rules,
   <= 1,500 chars) prioritized by area match, confirmation count, and recency.
2. **Distillation prompt & parser:** builds a compact single-call prompt for
   turning a human decline reason, ``send_back`` critique, ``job_rating`` note,
   or durable ``ask_user`` answer into either a new 1-sentence rule, a
   reinforcement of an existing rule, or ``skip`` for one-off noise.
3. **Discovery acceptance-rate throttle:** evaluates trailing-window accepted vs
   declined counts per ``(repo, finder_kind)`` against ``min_acceptance_rate``
   and ``acceptance_min_samples``, exposing Prometheus gauge
   ``embry0_discovery_throttled{repo,kind}``.
4. **Graduated autonomy (L3) guardrail evaluator:** deterministically checks
   whether a pull request satisfies every L3 auto-merge precondition (level,
   allowlisted changed-file globs, CI green, review approved, QA passed when
   required, and empirical merge-rate calibration).
"""

from __future__ import annotations

import json
import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from fnmatch import fnmatchcase
from typing import Any, Final, Literal

from prometheus_client import Gauge
from pydantic import BaseModel, Field, ValidationError

MemoryScope = Literal["triage", "developer", "review", "scout", "all"]
MemorySourceKind = Literal["decline_reason", "send_back", "ask_answer", "job_rating", "operator"]
MemoryStatus = Literal["active", "superseded", "dismissed"]
ThrottleAction = Literal["digest_only", "pause"]

VALID_SCOPES: Final[frozenset[str]] = frozenset({"triage", "developer", "review", "scout", "all"})
VALID_SOURCE_KINDS: Final[frozenset[str]] = frozenset(
    {"decline_reason", "send_back", "ask_answer", "job_rating", "operator"}
)

MAX_INJECTED_RULES: Final[int] = 12
MAX_INJECTED_CHARS: Final[int] = 1500
MAX_RULE_CHARS: Final[int] = 240

DISCOVERY_THROTTLED = Gauge(
    "embry0_discovery_throttled",
    "1 when a (repo, finder_kind) discovery loop is throttled due to low trailing acceptance rate, else 0.",
    ["repo", "kind"],
)

_HEADER = "## Repository Decision Memory"
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_FENCE_RE = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.DOTALL | re.IGNORECASE)


@dataclass(frozen=True, slots=True)
class DecisionMemoryRule:
    """One repo-scoped rule distilled from human decisions or entered by an operator."""

    id: str
    repo: str
    scope: MemoryScope
    rule: str
    source_kind: MemorySourceKind
    source_id: str
    area: str | None = None
    confirmed_count: int = 1
    status: MemoryStatus = "active"
    created_at: datetime | None = None


def normalize_rule_text(text: str) -> str:
    """Collapse internal whitespace and clip a rule to ``MAX_RULE_CHARS``."""
    cleaned = " ".join(text.strip().split())
    if len(cleaned) <= MAX_RULE_CHARS:
        return cleaned
    return cleaned[: MAX_RULE_CHARS - 1].rstrip() + "…"


def format_decision_memory_block(
    rules: Sequence[DecisionMemoryRule],
    *,
    scope: MemoryScope,
    area: str | None = None,
    max_rules: int = MAX_INJECTED_RULES,
    max_chars: int = MAX_INJECTED_CHARS,
) -> str:
    """Render matching active rules as a bounded ``## Repository Decision Memory`` prompt section.

    Rules are filtered to ``status == 'active'`` and ``rule.scope in (scope, 'all')``,
    then ranked by:
      1. Exact area match (when ``area`` is given; rules with ``area=None`` are repo-wide and always eligible,
         while rules scoped to a *different* non-null area are excluded);
      2. ``confirmed_count`` descending;
      3. ``created_at`` descending;
      4. ``id`` ascending (tie-breaker for deterministic prompt caching).
    """
    if max_rules <= 0 or max_chars <= len(_HEADER):
        return ""
    norm_area = area.strip().lower() if isinstance(area, str) and area.strip() else None

    candidates: list[tuple[int, int, datetime, str, DecisionMemoryRule]] = []
    for item in rules:
        if item.status != "active":
            continue
        if item.scope not in (scope, "all"):
            continue
        item_area = item.area.strip().lower() if isinstance(item.area, str) and item.area.strip() else None
        if item_area is not None:
            if norm_area is None or item_area != norm_area:
                continue
            area_rank = 1
        else:
            area_rank = 0
        text = normalize_rule_text(item.rule)
        if not text:
            continue
        created = item.created_at or _EPOCH
        candidates.append((area_rank, item.confirmed_count, created, item.id, item))

    if not candidates:
        return ""

    # Sort descending on area_rank, confirmed_count, created_at; ascending on id for determinism.
    candidates.sort(key=lambda row: (-row[0], -row[1], -row[2].timestamp(), row[3]))

    lines: list[str] = [_HEADER]
    total_len = len(_HEADER)
    included = 0
    for _, _, _, _, item in candidates:
        if included >= max_rules:
            break
        text = normalize_rule_text(item.rule)
        prefix = f"- [{item.area}] " if item.area else "- "
        suffix = f" (confirmed {item.confirmed_count}x)" if item.confirmed_count > 1 else ""
        line = f"{prefix}{text}{suffix}"
        projected = total_len + 1 + len(line)
        if projected > max_chars:
            continue
        lines.append(line)
        total_len = projected
        included += 1

    if included == 0:
        return ""
    return "\n".join(lines)


class DistillationVerdict(BaseModel):
    """Structured output returned by the single-call decision distillation prompt."""

    action: Literal["skip", "add", "reinforce"]
    reinforce_rule_id: str | None = Field(default=None, max_length=128)
    rule: str | None = Field(default=None, max_length=MAX_RULE_CHARS)
    scope: MemoryScope = "all"
    area: str | None = Field(default=None, max_length=120)


def build_distillation_prompt(
    *,
    repo: str,
    source_kind: MemorySourceKind,
    feedback_text: str,
    context_summary: str,
    existing_rules: Sequence[DecisionMemoryRule],
) -> str:
    """Build a bounded prompt asking an LLM to reinforce, add, or skip a decision memory rule."""
    active_lines = [
        f"- id={r.id} scope={r.scope} area={r.area or '*'} rule={normalize_rule_text(r.rule)}"
        for r in existing_rules[:30]
        if r.status == "active"
    ]
    existing_block = "\n".join(active_lines) if active_lines else "(none)"
    clipped_feedback = feedback_text.strip()[:1200]
    clipped_context = context_summary.strip()[:800]
    return (
        "Distill one reusable engineering rule for future autonomous agent runs from the human feedback below.\n"
        "Respond with ONLY a JSON object matching:\n"
        '{"action": "skip"|"add"|"reinforce", "reinforce_rule_id": string|null, '
        '"rule": string|null, "scope": "triage"|"developer"|"review"|"scout"|"all", "area": string|null}\n'
        "Rules:\n"
        '- Return action="skip" if the feedback is a one-off status note, typo, or lacks a reusable rule.\n'
        '- Return action="reinforce" with reinforce_rule_id if an existing rule already captures this guidance.\n'
        f'- Return action="add" with a concise <= {MAX_RULE_CHARS} char imperative rule otherwise.\n\n'
        f"Repository: {repo}\n"
        f"Feedback source: {source_kind}\n"
        f"Context: {clipped_context}\n"
        f"Human feedback: {clipped_feedback}\n\n"
        f"Existing active rules:\n{existing_block}\n"
    )


def parse_distillation_response(
    raw_text: str,
    *,
    existing_rule_ids: frozenset[str] = frozenset(),
) -> DistillationVerdict:
    """Parse a raw model response into a validated :class:`DistillationVerdict`.

    Fail-safe: malformed output, unknown ``reinforce_rule_id``, or an ``add``
    action with an empty rule safely degrades to ``action="skip"``.
    """
    text = (raw_text or "").strip()
    if not text:
        return DistillationVerdict(action="skip")
    match = _FENCE_RE.search(text)
    candidate = match.group(1) if match else text
    try:
        payload: Any = json.loads(candidate)
    except ValueError:
        return DistillationVerdict(action="skip")
    if not isinstance(payload, dict):
        return DistillationVerdict(action="skip")
    if isinstance(payload.get("rule"), str):
        payload = {**payload, "rule": normalize_rule_text(payload["rule"])}
    try:
        verdict = DistillationVerdict.model_validate(payload)
    except ValidationError:
        return DistillationVerdict(action="skip")

    if verdict.action == "reinforce":
        if not verdict.reinforce_rule_id or (existing_rule_ids and verdict.reinforce_rule_id not in existing_rule_ids):
            return DistillationVerdict(action="skip")
    elif verdict.action == "add":
        if not verdict.rule or not verdict.rule.strip():
            return DistillationVerdict(action="skip")
    return verdict


# --- Discovery acceptance-rate throttling -------------------------------------


@dataclass(frozen=True, slots=True)
class ThrottleDecision:
    """Outcome of evaluating a ``(repo, finder_kind)`` trailing acceptance rate."""

    repo: str
    kind: str
    accepted: int
    declined: int
    total: int
    acceptance_rate: float | None
    throttled: bool
    action: ThrottleAction | None


def evaluate_discovery_throttle(
    *,
    repo: str,
    kind: str,
    accepted: int,
    declined: int,
    min_acceptance_rate: float,
    min_samples: int,
    throttle_action: ThrottleAction,
    update_metric: bool = True,
) -> ThrottleDecision:
    """Decide whether a ``(repo, kind)`` discovery loop should be throttled.

    Throttling is disabled when ``min_acceptance_rate <= 0`` or when fewer than
    ``min_samples`` decided items exist in the trailing window.
    """
    acc = max(0, int(accepted))
    dec = max(0, int(declined))
    total = acc + dec
    rate = (acc / total) if total > 0 else None
    throttled = (
        min_acceptance_rate > 0.0
        and total >= max(1, int(min_samples))
        and rate is not None
        and rate < min_acceptance_rate
    )
    if update_metric:
        DISCOVERY_THROTTLED.labels(repo=repo, kind=kind).set(1.0 if throttled else 0.0)
    return ThrottleDecision(
        repo=repo,
        kind=kind,
        accepted=acc,
        declined=dec,
        total=total,
        acceptance_rate=rate,
        throttled=throttled,
        action=throttle_action if throttled else None,
    )


# --- Graduated autonomy (L3) guardrail evaluator ------------------------------


@dataclass(frozen=True, slots=True)
class L3Eligibility:
    """Whether a PR satisfies every L3 auto-merge guardrail, plus blocking reasons."""

    eligible: bool
    reasons: tuple[str, ...]


def _glob_match_parts(path_parts: tuple[str, ...], pat_parts: tuple[str, ...]) -> bool:
    """Segment-aware POSIX glob matcher supporting ``**`` across zero or more directories."""
    if not pat_parts:
        return not path_parts
    head, *rest = pat_parts
    if head == "**":
        # Match zero segments OR consume one segment and keep `**`.
        return _glob_match_parts(path_parts, tuple(rest)) or (
            bool(path_parts) and _glob_match_parts(path_parts[1:], pat_parts)
        )
    if not path_parts:
        return False
    return fnmatchcase(path_parts[0], head) and _glob_match_parts(path_parts[1:], tuple(rest))


def _matches_any_glob(path: str, patterns: Sequence[str]) -> bool:
    """Match a POSIX repo-relative file path against allowlist globs (supporting ``**``)."""
    clean = path.strip()
    while clean.startswith("./"):
        clean = clean[2:]
    if not clean or clean.startswith("/") or "\\" in clean:
        return False
    path_parts = tuple(p for p in clean.split("/") if p)
    if not path_parts or ".." in path_parts or "." in path_parts:
        return False
    for raw in patterns:
        pat = raw.strip()
        if not pat:
            continue
        pat_parts = tuple(p for p in pat.split("/") if p)
        if pat_parts and _glob_match_parts(path_parts, pat_parts):
            return True
    return False


def evaluate_l3_auto_merge(
    *,
    level: str,
    changed_files: Sequence[str],
    auto_merge_paths: Sequence[str],
    ci_passed: bool,
    review_approved: bool,
    qa_passed: bool,
    require_qa: bool,
    merged_count: int,
    total_pr_outcomes: int,
    min_merge_rate: float,
    min_samples: int,
) -> L3Eligibility:
    """Deterministically evaluate whether a PR qualifies for L3 auto-merge.

    Returns ``eligible=True`` only when EVERY guardrail holds:
    - Repository autonomy level is ``"L3"``;
    - ``auto_merge_paths`` is non-empty AND ``changed_files`` is non-empty AND
      every changed file matches at least one allowlisted glob pattern;
    - CI is green, review is approved, and QA passed (when ``require_qa=True``);
    - Trailing 30-day empirical outcomes meet ``min_samples`` and ``min_merge_rate``.
    """
    reasons: list[str] = []
    if level != "L3":
        reasons.append(f"autonomy level is {level!r}, not 'L3'")
    if not auto_merge_paths:
        reasons.append("auto_merge_paths allowlist is empty")
    if not changed_files:
        reasons.append("changed_files list is empty")
    elif auto_merge_paths:
        disallowed = [p for p in changed_files if not _matches_any_glob(p, auto_merge_paths)]
        if disallowed:
            sample = ", ".join(disallowed[:3])
            extra = f" (+{len(disallowed) - 3} more)" if len(disallowed) > 3 else ""
            reasons.append(f"changed files outside auto_merge_paths: {sample}{extra}")
    if not ci_passed:
        reasons.append("CI checks have not passed")
    if not review_approved:
        reasons.append("review is not approved")
    if require_qa and not qa_passed:
        reasons.append("QA verification has not passed")
    samples = max(0, int(total_pr_outcomes))
    merged = max(0, min(int(merged_count), samples))
    if samples < max(1, int(min_samples)):
        reasons.append(f"insufficient PR history ({samples} < {min_samples} samples)")
    else:
        rate = merged / samples
        if rate < min_merge_rate:
            reasons.append(f"empirical merge rate {rate:.2f} is below floor {min_merge_rate:.2f}")
    return L3Eligibility(eligible=not reasons, reasons=tuple(reasons))
