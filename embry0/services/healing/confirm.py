"""Did the fix actually work? (#312, SH-P5.4)

The loop ended at "merged". Nothing ever checked that the error stopped, so
RAV-419 closed `LazyInitializationException` while it was still running at
22-82 lines a day, and RAV-1985's fix genuinely worked (545/day -> 0) but only
a human auditing by hand ever found that out. Of 26-33 merged fixes, **zero**
had a recorded healed / not-healed outcome.

Two halves, as everywhere else here. This module is the pure one: given what a
signature did before a fix shipped and what it has done since, decide the
verdict. No clock, no Loki, no database — so the window arithmetic below, which
is the part that is easy to get quietly wrong, is testable.

**Why the observation window is scaled, not fixed.** A signature running at
500/hour proves itself in fifteen minutes; one running at 3/day proves nothing
in a week. A fixed window would call the second one healed on the strength of
never having had time to fire — the most dangerous wrong answer available,
because it closes the ticket. So the window is sized from the signature's own
prior rate: long enough that, if the fault were still live, we would expect to
have seen it several times over. When even that is impractical the verdict is
``inconclusive``, which is an honest answer and the one the plan asks for.

**Why counting uses `log_signatures` and not the case's `signature` field.**
The ledger's `signature` column holds a human-readable signature — a cluster
template for a watcher finding, a PromQL expression for an alert (#296). It is
NOT LogQL and must not be executed. The durable per-signature counts that #289
and #369 put in `log_signatures` are the real record of what a signature has
done, keyed on `(signature_id, repo)`, and they are what this reads.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum

from embry0.services.healing.lifecycle import SignatureSource, Verdict

#: Occurrences we would expect to see in the observation window if the fault
#: were still live. Three is the smallest number that is not comfortably
#: explained by chance for a Poisson-ish arrival process, and the verdict only
#: has to be good enough to route a human's attention.
EXPECTED_OCCURRENCES = 3.0

#: Never wait less than this before judging, however loud the signature. A
#: deploy takes time to roll through, and the seconds right after a restart are
#: the least representative minutes the service will have.
MIN_WINDOW = timedelta(minutes=15)

#: Never wait longer than this. Past it, say `inconclusive` and stop holding
#: the case open: a signature this rare is not going to be settled by waiting,
#: and an honest "cannot tell" is more useful than an indefinite pending.
MAX_WINDOW = timedelta(days=7)

#: Below this lifetime rate a signature is too rare to judge at all.
#: One per day over MAX_WINDOW is 7 occurrences — already marginal.
MIN_JUDGEABLE_RATE_PER_HOUR = EXPECTED_OCCURRENCES / MAX_WINDOW.total_seconds() * 3600.0

#: How much of a line's history one episode of the fault may take (#838): the
#: watcher's default tick. A burst, a retry loop or a stack trace's lines say
#: once that the fault happened, not how often, so a rate counts at most one
#: episode per hour of a line's whole history (and per tick that recorded it).
#: The cap is over the history, not each burst: ticks shorter than an hour can
#: count one burst as several episodes. The rate's cap at once per the line's
#: longest silence keeps those from shortening its window.
EPISODE = timedelta(hours=1)

#: How many of its own windows a fix's line must stay away after the deploy for the fix to count as having held
#: (#838): once to read healed, and again after. A silence of the line that spans such a deploy ends there: the quiet
#: after it is the fix holding, not the line's own rhythm. A fix that read healed only because its window was shorter
#: than the line's own silence (a history shorter than the line's cycle, #870) sees the line back within its second
#: window only when that silence is under twice the window; a longer one is why the line must have been seen for that
#: long before the deploy (``log_signatures.HELD_SEEN_FOR``), and a line steady for longer than such a quiet still
#: counts (spec 2026-12-15, section 2, What remains). Wall time: a line back inside a hole of those windows is unread
#: however they are counted, and the store holds the fix to the hole before the line's next sighting.
HELD_WINDOWS = 2

#: How long after its deploy a case waits for the watcher to have recorded its
#: window (#841). The window is counted in recorded time only, which runs
#: behind the clock by up to a tick and stops while the watcher is down; a case
#: not observed for its window this long after the deploy is ``inconclusive``,
#: so a stack whose watcher stopped cannot hold its cases pending for good. A
#: day past the longest window, so the longest one still fits behind a late tick.
UNOBSERVED_AFTER = MAX_WINDOW + timedelta(days=1)

#: How long the watcher keeps what a tick saw outside the signature memory (#841): the live time of windows with no
#: matching line, and the sightings of quiet windows. A case is decided within :data:`UNOBSERVED_AFTER` of its
#: deploy; the longest window again is room for a sweep that ran late. Past it, a case's observed time is not
#: counted (its quiet sightings may be gone), so it can be ``inconclusive``, never ``healed``.
KEPT_FOR = UNOBSERVED_AFTER + MAX_WINDOW


class Readiness(StrEnum):
    """Whether a case can be judged yet."""

    READY = "ready"  # the window has elapsed; judge it
    TOO_EARLY = "too_early"  # come back later
    UNJUDGEABLE = "unjudgeable"  # too rare to settle, and the longest window has passed watching for a sighting
    UNOBSERVED = "unobserved"  # the watcher did not record the window in time (#841)


@dataclass(frozen=True)
class VerificationPlan:
    """When this case can be judged, and on what evidence."""

    readiness: Readiness
    window: timedelta
    elapsed: timedelta
    prior_rate_per_hour: float | None
    reason: str
    #: The part of ``elapsed`` whose lines the watcher recorded (#841); ``elapsed`` when not known.
    observed: timedelta | None = None

    @property
    def ready(self) -> bool:
        return self.readiness is Readiness.READY


def observation_window(prior_rate_per_hour: float | None) -> timedelta:
    """How long to watch a signature running at this rate before judging.

    The time in which we would expect :data:`EXPECTED_OCCURRENCES`, clamped to
    [:data:`MIN_WINDOW`, :data:`MAX_WINDOW`]. An unknown rate gets the maximum:
    when we do not know how often it fired, the only safe assumption is rarely.
    """
    if not prior_rate_per_hour or prior_rate_per_hour <= 0:
        return MAX_WINDOW
    hours = EXPECTED_OCCURRENCES / prior_rate_per_hour
    return max(MIN_WINDOW, min(MAX_WINDOW, timedelta(hours=hours)))


def plan_verification(
    *,
    deployed_at: datetime,
    now: datetime,
    prior_rate_per_hour: float | None,
    observed: timedelta | None = None,
) -> VerificationPlan:
    """Can this case be judged yet?

    ``observed`` is the part of the time since the deploy whose lines the
    watcher has recorded (#841); None counts all of it. Silence is evidence
    only where somebody looked: a window is complete when that much recorded
    time has passed, not that much clock time. A case whose window is not
    recorded :data:`UNOBSERVED_AFTER` after the deploy is
    :attr:`Readiness.UNOBSERVED`.
    """
    elapsed = max(now - deployed_at, timedelta(0))
    seen_for = elapsed if observed is None else min(max(observed, timedelta(0)), elapsed)
    window = observation_window(prior_rate_per_hour)

    if prior_rate_per_hour is not None and 0 < prior_rate_per_hour < MIN_JUDGEABLE_RATE_PER_HOUR:
        if elapsed < MAX_WINDOW:
            # #838: too rare for silence to say anything, but a sighting still does. The case waits the longest
            # window, watching for one (not_healed), and is inconclusive only once it has passed silent: decided at
            # the first sweep, a recurrence a day later could never reopen it.
            return VerificationPlan(
                Readiness.TOO_EARLY,
                window,
                elapsed,
                prior_rate_per_hour,
                (
                    f"signature ran at {prior_rate_per_hour:.4f}/h before the fix, too rare for its silence to "
                    f"say anything; watching for a sighting for {MAX_WINDOW.days} days, {_hms(elapsed)} so far"
                ),
                seen_for,
            )
        return VerificationPlan(
            Readiness.UNJUDGEABLE,
            window,
            elapsed,
            prior_rate_per_hour,
            (
                f"signature ran at {prior_rate_per_hour:.4f}/h before the fix; "
                f"even {MAX_WINDOW.days} days would not expect {EXPECTED_OCCURRENCES:.0f} occurrences"
            ),
            seen_for,
        )
    recorded = "" if observed is None else f", {_hms(seen_for)} of it recorded by the watcher"
    if seen_for < window:
        if elapsed >= UNOBSERVED_AFTER:
            return VerificationPlan(
                Readiness.UNOBSERVED,
                window,
                elapsed,
                prior_rate_per_hour,
                f"{_hms(elapsed)} since the deploy{recorded}, short of the {_hms(window)} its silence needs",
                seen_for,
            )
        return VerificationPlan(
            Readiness.TOO_EARLY,
            window,
            elapsed,
            prior_rate_per_hour,
            f"{_hms(elapsed)} since the deploy{recorded}, need {_hms(window)}",
            seen_for,
        )
    return VerificationPlan(
        Readiness.READY,
        window,
        elapsed,
        prior_rate_per_hour,
        f"{_hms(elapsed)} since the deploy{recorded}, window {_hms(window)}",
        seen_for,
    )


@dataclass(frozen=True)
class Judgement:
    """The verdict, and the numbers that produced it."""

    verdict: Verdict
    evidence: dict[str, object]
    summary: str


def judge(
    *,
    signature_id: str | None,
    repo: str,
    seen_since_deploy: bool,
    occurrences_after_at_least: int,
    prior_rate_per_hour: float | None,
    plan: VerificationPlan,
    last_seen_at: datetime | None = None,
    deployed_at: datetime | None = None,
    signature_source: str | None = None,
    settled: bool = True,
    similar_since_deploy: bool = False,
) -> Judgement:
    """Healed, not healed, or inconclusive — with the counts behind it.

    The verdict turns on ``seen_since_deploy``, which is **exact**: the watcher
    clusters contiguous windows, so ``log_signatures.last_seen_at`` moves
    forward the moment a signature reappears, and comparing it to the deploy
    marker answers "has this fired since the fix shipped?" without inventing
    anything. Zero over a window sized to expect several is healed; a fault
    signature has no tolerance band, so *any* reappearance is not-healed.

    ``occurrences_after_at_least`` is a **lower bound** — the last window's
    count for the signature. `log_signatures` accumulates a lifetime total and
    keeps no per-range history, so the exact number since the deploy is not
    recoverable; the evidence names the field accordingly rather than
    presenting a bound as a measurement.

    Any sighting since the deploy is ``not_healed``, however rare the
    signature was before it: a rate decides how long silence must last, never
    whether a sighting counts.

    Silence is read over the time the watcher recorded (#841): a plan that is
    :attr:`Readiness.UNOBSERVED`, its window not recorded within
    :data:`UNOBSERVED_AFTER` of the deploy, is ``inconclusive`` without a
    sighting. The evidence names the recorded time (``observed_s``).

    ``settled`` is False when what the case's id counts may not be its whole
    line any more: today's rules would change its stored template (a rule or
    mask added since it was opened, and the watcher has not moved it), or its
    raw line reads otherwise today (a mask removed, renamed or narrowed,
    #835), or the watcher moved it to the line its own samples give, which
    may be one record's (#835), or none of its ids was ever recorded. Its
    silence then says nothing, and the verdict without a sighting is
    ``inconclusive``.

    ``similar_since_deploy`` is True when a line that differs from the case's
    only in id-like tokens was seen since the deploy (#833): a pod, or an id
    the rules let through, renamed. It is not the case's line, so it is not
    a sighting, but the case's silence is then not sure: the verdict without
    a sighting is ``inconclusive``, never ``healed``.

    ``signature_source`` is how the watcher chose the signature (#657). A
    ``fallback`` signature is the window's loudest line, not one the case's
    evidence quotes: whether it stopped says nothing about this fix, so the
    verdict is ``inconclusive`` and the counts stay in the evidence for a
    person to read. ``None`` (any other origin, or a case opened before the
    source was recorded) is judged as before.

    The evidence dict is counts and rates only, never log lines: it is served
    by the API and the ledger refuses anything over 16 KiB.
    """
    expected = (prior_rate_per_hour or 0.0) * plan.window.total_seconds() / 3600.0
    evidence: dict[str, object] = {
        "signature_id": signature_id,
        "repo": repo,
        "window_s": int(plan.window.total_seconds()),
        "elapsed_s": int(plan.elapsed.total_seconds()),
        # The part of elapsed_s the watcher recorded (#841): the time a silence was actually read over.
        "observed_s": int((plan.observed if plan.observed is not None else plan.elapsed).total_seconds()),
        "before_rate_per_hour": round(prior_rate_per_hour, 4) if prior_rate_per_hour else None,
        "expected_if_unfixed": round(expected, 2),
        "seen_since_deploy": seen_since_deploy,
        # A lower bound, not a measurement — see the docstring.
        "after_at_least": occurrences_after_at_least if seen_since_deploy else 0,
        "last_seen_at": last_seen_at.isoformat() if last_seen_at else None,
        "deployed_at": deployed_at.isoformat() if deployed_at else None,
        "signature_source": signature_source,
        # Named so a reader knows the counts came from the signature ledger and
        # not from re-running a query against Loki.
        "source": "log_signatures",
    }

    if signature_id is None:
        evidence["reason"] = "the case carries no signature id, so nothing can be counted"
        return Judgement(Verdict.INCONCLUSIVE, evidence, "no signature to verify against")

    if signature_source == SignatureSource.FALLBACK:
        evidence["reason"] = (
            "the signature is the loudest line of the window the finding was detected in, not a line its "
            "evidence quotes, so the counts describe that line and not this case's error"
        )
        return Judgement(Verdict.INCONCLUSIVE, evidence, "the signature is not one the finding's evidence quotes")

    if seen_since_deploy:
        return Judgement(
            Verdict.NOT_HEALED,
            evidence,
            (
                f"still firing: seen at least {occurrences_after_at_least} time(s) in the "
                f"{_hms(plan.elapsed)} since the deploy (was {prior_rate_per_hour or 0:.2f}/h)"
            ),
        )
    if not settled:
        evidence["reason"] = (
            "what the case's signature id counts may not be its whole line any more (unsettled_by says why: today's "
            "rules read its line otherwise, the watcher moved it to the line its own samples give, which may be one "
            "record's, or none of its ids was ever recorded), and no line it holds was seen since the deploy"
        )
        return Judgement(
            Verdict.INCONCLUSIVE, evidence, "what the case's signature id counts may not be its whole line any more"
        )
    if similar_since_deploy:
        evidence["reason"] = (
            "a line that differs from the case's only in id-like tokens was seen since the deploy, so its silence "
            "may be its line under another name"
        )
        return Judgement(Verdict.INCONCLUSIVE, evidence, "a line like the case's fired since the deploy")
    if plan.readiness is Readiness.UNJUDGEABLE:
        evidence["reason"] = plan.reason
        return Judgement(Verdict.INCONCLUSIVE, evidence, f"too rare to verify: {plan.reason}")
    if plan.readiness is Readiness.UNOBSERVED:
        evidence["reason"] = plan.reason
        return Judgement(
            Verdict.INCONCLUSIVE, evidence, f"the watcher did not record enough time since the deploy: {plan.reason}"
        )
    return Judgement(
        Verdict.HEALED,
        evidence,
        (
            f"not seen since the deploy. Before: {prior_rate_per_hour:.2f}/h"
            if prior_rate_per_hour
            else "not seen since the deploy"
        )
        + f" ({expected:.0f} expected over {_hms(plan.window)} if unfixed)",
    )


def _hms(delta: timedelta) -> str:
    """A duration a human reads at a glance, for ticket comments."""
    total = int(max(delta.total_seconds(), 0))
    if total >= 86400:
        return f"{total / 86400:.1f}d"
    if total >= 3600:
        return f"{total / 3600:.1f}h"
    return f"{total / 60:.0f}m"
