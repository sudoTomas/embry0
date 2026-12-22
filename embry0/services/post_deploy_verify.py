"""Deterministic post-deploy regression check & Question Card builder (#898).

Compares post-deploy ``log_signatures`` error observations against their prior
24-hour baseline rate (zero LLM cost) and optional ``target: deployed`` smoke
results to classify a deploy as ``passed`` or ``regressed``, and builds a
platform-neutral :class:`~embry0.interactive.card.Card` when regressed.
"""

from __future__ import annotations

import math
import re
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Final, Literal

from embry0.interactive.card import Card, CardFact, CardLink, CardOption
from embry0.safety.redaction import redact_bounded

_LEVEL_ALIASES: Final[dict[str, str]] = {
    "ERR": "ERROR",
    "ERROR": "ERROR",
    "CRIT": "CRITICAL",
    "CRITICAL": "CRITICAL",
    "FTL": "FATAL",
    "FATAL": "FATAL",
}
_LEVEL_RANK: Final[dict[str, int]] = {"ERROR": 1, "CRITICAL": 2, "FATAL": 3}
ERROR_LEVELS: Final[frozenset[str]] = frozenset(_LEVEL_RANK)

_STRIP_CATEGORIES: Final[frozenset[str]] = frozenset({"Cc", "Cf", "Cs", "Zl", "Zp"})
_HTTP_URL_RE: Final = re.compile(r"^https?://\S+$")
_EPSILON: Final[float] = 1e-9
_ZERO_EXPECTED_THRESHOLD: Final[float] = 1e-6

RegressionKind = Literal["new_error", "error_spike"]
VerificationStatus = Literal["passed", "regressed"]


@dataclass(frozen=True, slots=True)
class SignatureObservation:
    """One log signature's post-deploy window count vs its trailing 24h hourly baseline.

    When multiple observations share the same ``signature_id`` (for example,
    per-service or per-pod slices), :func:`evaluate_post_deploy_regression`
    aggregates them by summing ``post_deploy_count`` and ``baseline_hourly_rate``.
    """

    signature_id: str
    level: str
    template: str
    service: str | None
    post_deploy_count: int
    baseline_hourly_rate: float
    is_new: bool = False

    def __post_init__(self) -> None:
        if (
            isinstance(self.post_deploy_count, bool)
            or not isinstance(self.post_deploy_count, int)
            or self.post_deploy_count < 0
        ):
            raise ValueError(f"post_deploy_count must be an integer >= 0, got {self.post_deploy_count!r}")
        if (
            isinstance(self.baseline_hourly_rate, bool)
            or not isinstance(self.baseline_hourly_rate, int | float)
            or not math.isfinite(self.baseline_hourly_rate)
            or self.baseline_hourly_rate < 0.0
        ):
            raise ValueError(f"baseline_hourly_rate must be a finite number >= 0.0, got {self.baseline_hourly_rate!r}")


@dataclass(frozen=True, slots=True)
class SmokeCheckResult:
    """Outcome of an optional ``target: deployed`` read-only QA smoke run."""

    passed: bool
    failed_checks: tuple[str, ...] = ()
    target_url: str | None = None
    summary: str | None = None


@dataclass(frozen=True, slots=True)
class RegressionPolicy:
    """Thresholds for deterministic post-deploy signature regression detection."""

    verify_window_minutes: int = 15
    new_error_min_count: int = 5
    spike_multiplier: float = 3.0
    spike_min_delta: int = 10

    def __post_init__(self) -> None:
        for name in ("verify_window_minutes", "new_error_min_count", "spike_min_delta"):
            val = getattr(self, name)
            if isinstance(val, bool) or not isinstance(val, int) or val < 1:
                raise ValueError(f"{name} must be an integer >= 1, got {val!r}")
        if (
            isinstance(self.spike_multiplier, bool)
            or not isinstance(self.spike_multiplier, int | float)
            or not math.isfinite(self.spike_multiplier)
            or self.spike_multiplier < 1.0
        ):
            raise ValueError(f"spike_multiplier must be a finite number >= 1.0, got {self.spike_multiplier!r}")


DEFAULT_REGRESSION_POLICY: Final = RegressionPolicy()


@dataclass(frozen=True, slots=True)
class PostDeployRegression:
    """One offending signature flagged as a post-deploy regression."""

    signature_id: str
    kind: RegressionKind
    level: str
    service: str | None
    template: str
    post_deploy_count: int
    expected_in_window: float
    ratio: float | None


@dataclass(frozen=True, slots=True)
class PostDeployVerificationResult:
    """Deterministic post-deploy verification verdict."""

    status: VerificationStatus
    regressions: tuple[PostDeployRegression, ...]
    smoke_failed: bool
    summary: str


def _normalize_error_level(raw: str | None) -> str | None:
    return _LEVEL_ALIASES.get((raw or "").strip().upper())


@dataclass(slots=True)
class _SigAccumulator:
    level: str
    template: str
    services: set[str]
    count: int
    baseline: float
    is_new: bool


def _aggregate_observations(observations: Sequence[SignatureObservation]) -> list[SignatureObservation]:
    """Aggregate multiple slices of the same ``signature_id`` before applying thresholds."""
    grouped: dict[str, _SigAccumulator] = {}
    for obs in observations:
        level = _normalize_error_level(obs.level)
        if level is None:
            continue
        sig_id = obs.signature_id
        entry = grouped.get(sig_id)
        if entry is None:
            services: set[str] = set()
            if obs.service and obs.service.strip():
                services.add(obs.service.strip())
            grouped[sig_id] = _SigAccumulator(
                level=level,
                template=obs.template,
                services=services,
                count=obs.post_deploy_count,
                baseline=float(obs.baseline_hourly_rate),
                is_new=bool(obs.is_new),
            )
        else:
            if _LEVEL_RANK[level] > _LEVEL_RANK[entry.level]:
                entry.level = level
            if not entry.template and obs.template:
                entry.template = obs.template
            if obs.service and obs.service.strip():
                entry.services.add(obs.service.strip())
            entry.count += obs.post_deploy_count
            entry.baseline += float(obs.baseline_hourly_rate)
            entry.is_new = entry.is_new and bool(obs.is_new)

    result: list[SignatureObservation] = []
    for sig_id, entry in grouped.items():
        combined_service = ", ".join(sorted(entry.services)) if entry.services else None
        result.append(
            SignatureObservation(
                signature_id=sig_id,
                level=entry.level,
                template=entry.template,
                service=combined_service,
                post_deploy_count=entry.count,
                baseline_hourly_rate=entry.baseline,
                is_new=entry.is_new,
            )
        )
    return result


def evaluate_post_deploy_regression(
    observations: Sequence[SignatureObservation],
    *,
    smoke_result: SmokeCheckResult | None = None,
    policy: RegressionPolicy | None = None,
) -> PostDeployVerificationResult:
    """Compare post-deploy signature counts against prior baseline + optional smoke result.

    Duplicate ``signature_id`` observations are aggregated first (summing
    ``post_deploy_count`` and ``baseline_hourly_rate``, taking the highest
    severity level, and setting ``is_new`` iff all slices are new).

    Flags regression when:
    - Any brand-new ERROR/CRITICAL/FATAL signature appears ``>= new_error_min_count`` times; OR
    - Any existing ERROR/CRITICAL/FATAL signature spikes ``>= spike_multiplier`` above its
      expected count in ``verify_window_minutes`` with at least ``+spike_min_delta`` extra hits; OR
    - ``smoke_result`` was executed and failed.
    """
    active_policy = policy if policy is not None else DEFAULT_REGRESSION_POLICY
    regressions: list[PostDeployRegression] = []

    for obs in _aggregate_observations(observations):
        count = obs.post_deploy_count
        if obs.is_new:
            if count >= active_policy.new_error_min_count:
                regressions.append(
                    PostDeployRegression(
                        signature_id=obs.signature_id,
                        kind="new_error",
                        level=obs.level,
                        service=obs.service,
                        template=_safe_inline(obs.template, 200),
                        post_deploy_count=count,
                        expected_in_window=0.0,
                        ratio=None,
                    )
                )
            continue

        expected = (obs.baseline_hourly_rate * active_policy.verify_window_minutes) / 60.0
        delta = count - expected
        if delta + _EPSILON < active_policy.spike_min_delta:
            continue
        if expected < _ZERO_EXPECTED_THRESHOLD:
            regressions.append(
                PostDeployRegression(
                    signature_id=obs.signature_id,
                    kind="error_spike",
                    level=obs.level,
                    service=obs.service,
                    template=_safe_inline(obs.template, 200),
                    post_deploy_count=count,
                    expected_in_window=0.0,
                    ratio=None,
                )
            )
            continue

        raw_ratio = count / expected
        if not math.isfinite(raw_ratio):
            regressions.append(
                PostDeployRegression(
                    signature_id=obs.signature_id,
                    kind="error_spike",
                    level=obs.level,
                    service=obs.service,
                    template=_safe_inline(obs.template, 200),
                    post_deploy_count=count,
                    expected_in_window=round(expected, 4),
                    ratio=None,
                )
            )
        elif count + _EPSILON >= expected * active_policy.spike_multiplier:
            rounded_expected = round(expected, 2) if expected >= 0.01 else round(expected, 6)
            regressions.append(
                PostDeployRegression(
                    signature_id=obs.signature_id,
                    kind="error_spike",
                    level=obs.level,
                    service=obs.service,
                    template=_safe_inline(obs.template, 200),
                    post_deploy_count=count,
                    expected_in_window=rounded_expected,
                    ratio=round(raw_ratio, 2),
                )
            )

    regressions.sort(key=lambda r: (0 if r.kind == "new_error" else 1, -r.post_deploy_count, r.signature_id))
    smoke_failed = smoke_result is not None and not smoke_result.passed

    if not regressions and not smoke_failed:
        return PostDeployVerificationResult(
            status="passed",
            regressions=(),
            smoke_failed=False,
            summary="No post-deploy error regressions or smoke failures detected.",
        )

    parts: list[str] = []
    if regressions:
        new_cnt = sum(1 for r in regressions if r.kind == "new_error")
        spike_cnt = len(regressions) - new_cnt
        if new_cnt:
            parts.append(f"{new_cnt} new error signature(s)")
        if spike_cnt:
            parts.append(f"{spike_cnt} spiking error signature(s)")
    if smoke_failed:
        failed_n = len(smoke_result.failed_checks) if smoke_result else 0
        parts.append(
            f"deployed smoke check failed ({failed_n} check(s))" if failed_n else "deployed smoke check failed"
        )

    return PostDeployVerificationResult(
        status="regressed",
        regressions=tuple(regressions),
        smoke_failed=smoke_failed,
        summary="Post-deploy regression detected: " + "; ".join(parts) + ".",
    )


def _safe_inline(text: str, limit: int) -> str:
    """Redact secrets, flatten newlines/control chars, neutralize markdown links/code, and bound length."""
    redacted = redact_bounded(text, limit)
    cleaned = "".join(
        " " if ch.isspace() else ch
        for ch in redacted
        if unicodedata.category(ch) not in _STRIP_CATEGORIES or ch.isspace()
    )
    single = " ".join(cleaned.split())
    # Neutralize inline markdown syntax so untrusted log lines cannot inject links or code blocks.
    safe = single.replace("`", "'").replace("[", "(").replace("]", ")")
    return safe[:limit].rstrip()


def build_regression_card(
    *,
    repo: str,
    environment: str,
    sha: str,
    result: PostDeployVerificationResult,
    smoke_result: SmokeCheckResult | None = None,
    detail_url: str | None = None,
) -> Card:
    """Build a platform-neutral Question :class:`Card` for escalating a post-deploy regression.

    Raises ``ValueError`` when called on a non-regressed verification result.
    """
    if result.status != "regressed":
        raise ValueError(f"cannot build a regression card for status={result.status!r}")

    clean_repo = _safe_inline(repo, 120) or "unknown-repo"
    clean_env = _safe_inline(environment, 60)
    # Keep git commit SHAs intact without passing them through hex-secret redaction.
    short_sha = "".join(ch for ch in (sha or "").strip() if ch.isascii() and (ch.isalnum() or ch in "._-"))[:12]

    if clean_env and short_sha:
        qualifier = f" ({clean_env} @ {short_sha})"
    elif clean_env:
        qualifier = f" ({clean_env})"
    elif short_sha:
        qualifier = f" (@ {short_sha})"
    else:
        qualifier = ""

    bullets: list[str] = []
    shown_regs = result.regressions[:5]
    for reg in shown_regs:
        svc = f"({_safe_inline(reg.service, 60)}) " if reg.service else ""
        tmpl = _safe_inline(reg.template, 200)
        if reg.kind == "new_error":
            bullets.append(f"- NEW {reg.level} {svc}{reg.post_deploy_count}x: {tmpl}")
        else:
            ratio_txt = f"{reg.ratio}x baseline" if reg.ratio is not None else "from 0 baseline"
            bullets.append(f"- SPIKE {reg.level} {svc}{reg.post_deploy_count}x, {ratio_txt}: {tmpl}")
    extra_regs = len(result.regressions) - len(shown_regs)
    if extra_regs > 0:
        bullets.append(f"- ... and {extra_regs} more error signature(s)")

    if result.smoke_failed:
        if smoke_result is None:
            bullets.append("- Deployed smoke check failed (no check details recorded)")
        else:
            if smoke_result.failed_checks:
                shown_checks = [_safe_inline(c, 120) for c in smoke_result.failed_checks[:5]]
                extra_checks = len(smoke_result.failed_checks) - len(shown_checks)
                suffix = f" ... and {extra_checks} more" if extra_checks > 0 else ""
                bullets.append("- Smoke failures: " + ", ".join(shown_checks) + suffix)
            if smoke_result.summary:
                bullets.append(f"- Smoke summary: {_safe_inline(smoke_result.summary, 200)}")
            if not smoke_result.failed_checks and not smoke_result.summary:
                bullets.append("- Deployed smoke check failed")

    facts: list[CardFact] = [CardFact(label="Repository", value=clean_repo)]
    if clean_env:
        facts.append(CardFact(label="Environment", value=clean_env))
    if short_sha:
        facts.append(CardFact(label="Commit", value=short_sha))
    if smoke_result is not None and smoke_result.target_url and _HTTP_URL_RE.fullmatch(smoke_result.target_url.strip()):
        facts.append(CardFact(label="Target", value=smoke_result.target_url.strip()[:200]))

    links: list[CardLink] = []
    if detail_url and _HTTP_URL_RE.fullmatch(detail_url.strip()):
        links.append(CardLink(label="View deployment", url=detail_url.strip()))
    if smoke_result is not None and smoke_result.target_url and _HTTP_URL_RE.fullmatch(smoke_result.target_url.strip()):
        links.append(CardLink(label="Open target", url=smoke_result.target_url.strip()))

    body_sections = [result.summary]
    if bullets:
        body_sections.append("\n".join(bullets))
    body_sections.append(
        "Actions: Investigate starts a code-aware Stage 2 sandbox anchored on these signatures; "
        "Acknowledge closes the alert without starting a job; Open Rollback PR drafts a revert PR for review."
    )

    return Card(
        title=f"Post-deploy regression in {clean_repo}{qualifier}",
        body="\n\n".join(body_sections),
        level="attention",
        facts=tuple(facts),
        options=(
            CardOption(id="investigate", label="Investigate (Stage 2)", style="positive", recommended=True),
            CardOption(id="acknowledge", label="Acknowledge", style="default"),
            CardOption(id="rollback", label="Open Rollback PR", style="destructive"),
        ),
        links=tuple(links),
    )
