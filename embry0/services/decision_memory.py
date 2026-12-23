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
   and ``acceptance_min_samples``, reporting state through an injected
   ``LoopMetrics`` facade (``embry0_discovery_throttled``).
4. **Graduated autonomy (L3) guardrail evaluator:** deterministically checks
   whether a pull request satisfies every L3 auto-merge precondition (level,
   allowlisted changed-file globs, CI green, review approved, QA passed when
   required, and empirical merge-rate calibration).
"""

from __future__ import annotations

import json
import math
import re
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from fnmatch import fnmatchcase
from typing import TYPE_CHECKING, Any, Final, Literal

from pydantic import BaseModel, Field, ValidationError

if TYPE_CHECKING:
    from embry0.metrics.loop import LoopMetrics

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
MAX_AREA_CHARS: Final[int] = 120

_HEADER = "## Repository Decision Memory"
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_FENCE_RE = re.compile(r"```(?:json)?\s*(.*?)\s*```", re.DOTALL | re.IGNORECASE)
_STRIP_CATEGORIES: Final[frozenset[str]] = frozenset({"Cc", "Cf", "Cs", "Zl", "Zp"})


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


def _single_line_clean(text: str) -> str:
    """Strip control/format characters and collapse any whitespace (including newlines) to single spaces."""
    filtered = "".join(
        " " if ch.isspace() else ch for ch in text if unicodedata.category(ch) not in _STRIP_CATEGORIES or ch.isspace()
    )
    return " ".join(filtered.split())


def normalize_rule_text(text: str) -> str:
    """Sanitize control characters, collapse whitespace, and clip a rule to ``MAX_RULE_CHARS``."""
    cleaned = _single_line_clean(text)
    if len(cleaned) <= MAX_RULE_CHARS:
        return cleaned
    return cleaned[: MAX_RULE_CHARS - 1].rstrip() + "…"


def normalize_area(area: str | None) -> str | None:
    """Sanitize a rule area into one clean single-line token, or ``None`` for repo-wide rules."""
    if not isinstance(area, str):
        return None
    cleaned = _single_line_clean(area).replace("[", "").replace("]", "").strip()
    if not cleaned or cleaned == "*":
        return None
    return cleaned[:MAX_AREA_CHARS].strip() or None


def _as_utc(dt: datetime | None) -> datetime:
    if dt is None:
        return _EPOCH
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


def render_decision_memory_block(
    rules: Sequence[DecisionMemoryRule],
    *,
    scope: MemoryScope,
    area: str | None = None,
    max_rules: int = MAX_INJECTED_RULES,
    max_chars: int = MAX_INJECTED_CHARS,
) -> tuple[str, list[str]]:
    """Render matching active rules as a bounded ``## Repository Decision Memory`` prompt section
    and return ``(rendered_block, applied_rule_ids)``.

    Rules are filtered to ``status == 'active'`` and ``rule.scope in (scope, 'all')``,
    then ranked by:
      1. Exact area match (when ``area`` is given; rules with ``area=None`` are repo-wide and always eligible,
         while rules scoped to a *different* non-null area are excluded);
      2. ``confirmed_count`` descending;
      3. ``created_at`` descending (normalized to UTC);
      4. ``id`` ascending (tie-breaker for deterministic prompt caching).
    """
    if max_rules <= 0 or max_chars <= len(_HEADER):
        return "", []
    norm_area = normalize_area(area)
    norm_area_key = norm_area.lower() if norm_area is not None else None

    candidates: list[tuple[int, int, datetime, str, str | None, str, int]] = []
    for item in rules:
        if item.status != "active":
            continue
        if item.scope not in (scope, "all"):
            continue
        item_area = normalize_area(item.area)
        if item_area is not None:
            if norm_area_key is None or item_area.lower() != norm_area_key:
                continue
            area_rank = 1
        else:
            area_rank = 0
        text = normalize_rule_text(item.rule)
        if not text:
            continue
        created = _as_utc(item.created_at)
        candidates.append((area_rank, item.confirmed_count, created, item.id, item_area, text, item.confirmed_count))

    if not candidates:
        return "", []

    # Sort descending on area_rank, confirmed_count, created_at; ascending on id for determinism.
    candidates.sort(key=lambda row: (-row[0], -row[1], -row[2].timestamp(), row[3]))

    lines: list[str] = [_HEADER]
    applied_ids: list[str] = []
    total_len = len(_HEADER)
    included = 0
    for _, _, _, rule_id, item_area, text, confirmed_count in candidates:
        if included >= max_rules:
            break
        prefix = f"- [{item_area}] " if item_area is not None else "- "
        suffix = f" (confirmed {confirmed_count}x)" if confirmed_count > 1 else ""
        line = f"{prefix}{text}{suffix}"
        projected = total_len + 1 + len(line)
        if projected > max_chars:
            continue
        lines.append(line)
        applied_ids.append(rule_id)
        total_len = projected
        included += 1

    if included == 0:
        return "", []
    return "\n".join(lines), applied_ids


def format_decision_memory_block(
    rules: Sequence[DecisionMemoryRule],
    *,
    scope: MemoryScope,
    area: str | None = None,
    max_rules: int = MAX_INJECTED_RULES,
    max_chars: int = MAX_INJECTED_CHARS,
) -> str:
    """Render matching active rules as a bounded ``## Repository Decision Memory`` prompt section."""
    block, _ = render_decision_memory_block(
        rules,
        scope=scope,
        area=area,
        max_rules=max_rules,
        max_chars=max_chars,
    )
    return block


class DistillationVerdict(BaseModel):
    """Structured output returned by the single-call decision distillation prompt."""

    action: Literal["skip", "add", "reinforce"]
    reinforce_rule_id: str | None = Field(default=None, max_length=128)
    rule: str | None = Field(default=None, max_length=MAX_RULE_CHARS)
    scope: MemoryScope = "all"
    area: str | None = Field(default=None, max_length=MAX_AREA_CHARS)


def build_distillation_prompt(
    *,
    repo: str,
    source_kind: MemorySourceKind,
    feedback_text: str,
    context_summary: str,
    existing_rules: Sequence[DecisionMemoryRule],
) -> str:
    """Build a bounded prompt asking an LLM to reinforce, add, or skip a decision memory rule."""
    active_rules = [r for r in existing_rules if r.status == "active"][:30]
    active_lines = [
        f"- id={_single_line_clean(r.id)} scope={r.scope} area={normalize_area(r.area) or 'all'} "
        f"rule={normalize_rule_text(r.rule)}"
        for r in active_rules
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
        f'- Return action="add" with a concise <= {MAX_RULE_CHARS} char imperative rule otherwise '
        "(use area=null for repository-wide rules).\n\n"
        f"Repository: {_single_line_clean(repo)}\n"
        f"Feedback source: {source_kind}\n"
        f"Context: {clipped_context}\n"
        f"Human feedback: {clipped_feedback}\n\n"
        f"Existing active rules:\n{existing_block}\n"
    )


def _extract_json_dict(text: str) -> dict[str, Any] | None:
    """Extract the first valid JSON object from fenced blocks, raw JSON, or prose-wrapped text."""
    for match in _FENCE_RE.finditer(text):
        block = match.group(1).strip()
        if not block:
            continue
        try:
            parsed = json.loads(block)
        except ValueError:
            continue
        if isinstance(parsed, dict):
            return parsed

    try:
        parsed = json.loads(text)
    except ValueError:
        parsed = None
    if isinstance(parsed, dict):
        return parsed

    decoder = json.JSONDecoder()
    idx = 0
    while True:
        brace = text.find("{", idx)
        if brace == -1:
            return None
        try:
            obj, _ = decoder.raw_decode(text, brace)
        except ValueError:
            idx = brace + 1
            continue
        if isinstance(obj, dict):
            return obj
        idx = brace + 1


def parse_distillation_response(
    raw_text: str,
    *,
    existing_rule_ids: frozenset[str] = frozenset(),
) -> DistillationVerdict:
    """Parse a raw model response into a validated :class:`DistillationVerdict`.

    Fail-safe: malformed output, unknown ``reinforce_rule_id`` (including when
    ``existing_rule_ids`` is empty), or an ``add`` action with an empty rule
    safely degrades to ``action="skip"``.
    """
    text = (raw_text or "").strip()
    if not text:
        return DistillationVerdict(action="skip")
    payload = _extract_json_dict(text)
    if payload is None:
        return DistillationVerdict(action="skip")

    cleaned_payload = dict(payload)
    if isinstance(cleaned_payload.get("rule"), str):
        cleaned_payload["rule"] = normalize_rule_text(cleaned_payload["rule"])
    if "area" in cleaned_payload:
        cleaned_payload["area"] = normalize_area(cleaned_payload.get("area"))
    if isinstance(cleaned_payload.get("reinforce_rule_id"), str):
        cleaned_payload["reinforce_rule_id"] = _single_line_clean(cleaned_payload["reinforce_rule_id"]) or None

    try:
        verdict = DistillationVerdict.model_validate(cleaned_payload)
    except ValidationError:
        return DistillationVerdict(action="skip")

    if verdict.action == "reinforce":
        if not verdict.reinforce_rule_id or verdict.reinforce_rule_id not in existing_rule_ids:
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
    metrics: LoopMetrics | None = None,
) -> ThrottleDecision:
    """Decide whether a ``(repo, kind)`` discovery loop should be throttled.

    Throttling is disabled when ``min_acceptance_rate <= 0`` (or non-finite) or
    when fewer than ``min_samples`` decided items exist in the trailing window.
    """
    acc = max(0, int(accepted))
    dec = max(0, int(declined))
    total = acc + dec
    rate = (acc / total) if total > 0 else None
    valid_floor = math.isfinite(min_acceptance_rate) and min_acceptance_rate > 0.0
    throttled = valid_floor and total >= max(1, int(min_samples)) and rate is not None and rate < min_acceptance_rate
    if metrics is not None:
        metrics.discovery_throttled(repo=repo, kind=kind, throttled=throttled)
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


def _split_clean_posix(value: str, *, allow_glob: bool) -> tuple[str, ...] | None:
    """Split a repo-relative POSIX path/glob, rejecting whitespace padding, control chars, ``\\``, ``.``, ``..``, and empty segments."""
    if not isinstance(value, str) or not value or value != value.strip():
        return None
    if "\\" in value:
        return None
    if any(unicodedata.category(ch) in _STRIP_CATEGORIES for ch in value):
        return None
    parts = tuple(value.split("/"))
    if any(seg == "" or seg in (".", "..") for seg in parts):
        return None
    if allow_glob:
        if parts == ("**",):
            return None
        if any("**" in seg and seg != "**" for seg in parts):
            return None
        if any(a == "**" and b == "**" for a, b in zip(parts, parts[1:], strict=False)):
            return None
    return parts


def _glob_match_parts(path_parts: tuple[str, ...], pat_parts: tuple[str, ...]) -> bool:
    """Single-pass O(M * N) DP POSIX glob matcher supporting ``**`` across directories.

    A trailing ``**`` (for example ``docs/**`` or ``**/docs/**``) requires at
    least one segment under its prefix so it matches ``docs/a.md`` and
    ``docs/sub/b.md`` but never a top-level file literally named ``docs``.
    """
    m, n = len(path_parts), len(pat_parts)
    dp = [[False] * (n + 1) for _ in range(m + 1)]
    dp[m][n] = True
    for j in range(n - 1, -1, -1):
        # Trailing `**` (j == n - 1) must consume >= 1 segment, so dp[m][n - 1] stays False.
        if pat_parts[j] == "**" and j < n - 1:
            dp[m][j] = dp[m][j + 1]
    for i in range(m - 1, -1, -1):
        for j in range(n - 1, -1, -1):
            if pat_parts[j] == "**":
                dp[i][j] = True if j == n - 1 else (dp[i][j + 1] or dp[i + 1][j])
            else:
                dp[i][j] = fnmatchcase(path_parts[i], pat_parts[j]) and dp[i + 1][j + 1]
    return dp[0][0]


def _matches_any_glob(path: str, patterns: Sequence[str]) -> bool:
    """Match a clean POSIX repo-relative file path against validated allowlist globs."""
    path_parts = _split_clean_posix(path, allow_glob=False)
    if path_parts is None:
        return False
    for raw in patterns:
        pat_parts = _split_clean_posix(raw, allow_glob=True)
        if pat_parts is not None and _glob_match_parts(path_parts, pat_parts):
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

    Fails closed on any missing precondition or out-of-range telemetry:
    - Repository autonomy level must be ``"L3"``;
    - ``auto_merge_paths`` and ``changed_files`` must be non-empty, valid POSIX
      paths/globs, and every changed file must match at least one allowlisted glob;
    - CI is green, review is approved, and QA passed (when ``require_qa=True``);
    - ``min_samples >= 1``, ``0 < min_merge_rate <= 1`` (finite),
      ``0 <= merged_count <= total_pr_outcomes``, ``total_pr_outcomes >= min_samples``,
      and ``merged_count / total_pr_outcomes >= min_merge_rate``.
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

    if min_samples < 1:
        reasons.append(f"invalid min_samples ({min_samples} < 1)")
    elif not math.isfinite(min_merge_rate) or not (0.0 < min_merge_rate <= 1.0):
        reasons.append(f"invalid min_merge_rate ({min_merge_rate!r})")
    elif total_pr_outcomes < 0 or merged_count < 0 or merged_count > total_pr_outcomes:
        reasons.append(f"corrupted PR outcome telemetry (merged={merged_count}, total={total_pr_outcomes})")
    elif total_pr_outcomes < min_samples:
        reasons.append(f"insufficient PR history ({total_pr_outcomes} < {min_samples} samples)")
    else:
        rate = merged_count / total_pr_outcomes
        if rate < min_merge_rate:
            reasons.append(f"empirical merge rate {rate:.1%} is below floor {min_merge_rate:.1%}")
    return L3Eligibility(eligible=not reasons, reasons=tuple(reasons))
