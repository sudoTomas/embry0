"""A case's rate counts episodes, not lines, and is never faster than its silence before the fix (#838).

The window confirm-healed waits is the time in which three sightings would be
expected if the fault were still live. That holds for independent sightings;
log lines are not: a burst, a retry loop or a stack trace's lines arrive
together. Counting lines, a burst two hours before the fix read as 25 an hour
and was healed fifteen minutes after it, and two bursts nine days before the
fix were healed within the hour.

Pure: the rate on rows and the plan it gives. The database half is
``test_confirm_episodes_db.py``.
"""

from __future__ import annotations

import inspect
import random
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from embry0.services.healing import confirm, confirm_sweep
from embry0.services.healing.confirm import MIN_JUDGEABLE_RATE_PER_HOUR, Readiness, judge, plan_verification

DEPLOY = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
HOUR = timedelta(hours=1)


def _row(*, lines: int, ticks: int, first: timedelta, last: timedelta, silence: timedelta | None = None) -> Any:
    """A signature row seen ``first`` to ``last`` before the deploy; ``silence``, its longest silence between two
    recordings, where the row keeps one (a row older than the column has none)."""
    row = SimpleNamespace(
        first_seen_at=DEPLOY - first, last_seen_at=DEPLOY - last, occurrence_count=lines, ticks_seen=ticks
    )
    if silence is not None:
        row.longest_silence = silence
    return row


def _rate(row: Any, earlier: list[Any] | None = None, *, rekeyed: bool = False) -> Any:
    found = confirm_sweep._prior_rate(row, earlier or [], rekeyed=rekeyed, deployed_at=DEPLOY)
    if not hasattr(found, "per_hour"):
        # A bare number (main's): read as a rate that says nothing of episodes or bounds, so each test fails on its
        # own assertion there.
        return SimpleNamespace(per_hour=found, episodes=None, basis=None, line_rate_per_hour=None)
    return found


def _rate_on_main(row: Any, earlier: list[Any], *, rekeyed: bool, deployed_at: datetime) -> float | None:
    """The rate from lines as main reads it (a36a4fef1), the reference every bound here must stay under."""
    if rekeyed and not earlier:
        return None
    rows = [*earlier, *([row] if row is not None else [])]
    if not rows:
        return None
    first = min(each.first_seen_at for each in rows)
    last = max(each.last_seen_at for each in rows)
    if last <= first:
        return None
    span = float((max(deployed_at, last) - first).total_seconds())
    return float(sum(int(each.occurrence_count) for each in rows)) * 3600.0 / span


# ---- each bound --------------------------------------------------------------


def test_a_burst_in_one_tick_is_one_episode_and_waits_the_longest_window() -> None:
    """Fifty lines a second apart, two hours before the fix: on main 25 an hour, a 15-minute window."""
    rate = _rate(_row(lines=50, ticks=1, first=2 * HOUR + timedelta(seconds=49), last=2 * HOUR))
    assert rate.episodes == 1, f"a burst in one tick counted {rate.episodes} episodes"
    assert rate.per_hour == MIN_JUDGEABLE_RATE_PER_HOUR and rate.basis == "one_episode", (
        f"one burst two hours before the fix gave a rate of {rate.per_hour}/h ({rate.basis})"
    )


def test_a_burst_that_straddles_two_ticks_is_still_one_episode() -> None:
    rate = _rate(_row(lines=50, ticks=2, first=2 * HOUR + timedelta(minutes=2), last=2 * HOUR))
    assert rate.episodes == 1, f"a two-minute burst across a tick boundary counted {rate.episodes} episodes"


def test_one_episode_long_before_the_fix_is_too_rare_to_judge() -> None:
    """One line, or one burst, thirty days before the fix: on main one line waits seven days and reads healed."""
    for lines in (1, 500):
        burst = timedelta(seconds=30) if lines > 1 else timedelta(0)  # one line is one instant
        rate = _rate(_row(lines=lines, ticks=1, first=30 * 24 * HOUR + burst, last=30 * 24 * HOUR))
        assert rate.per_hour is not None and rate.per_hour < MIN_JUDGEABLE_RATE_PER_HOUR, (
            f"{lines} line(s) thirty days before the fix gave {rate.per_hour}/h, not too rare to judge"
        )


def test_episodes_are_counted_once_per_tick_not_per_line() -> None:
    """Steady at 500 an hour over two days of hourly ticks: 48 episodes, not 24,000 lines."""
    rate = _rate(_row(lines=24_000, ticks=48, first=48 * HOUR, last=timedelta(minutes=1)))
    assert rate.episodes == 48 and rate.basis == "episodes", (
        f"two days of hourly ticks counted {rate.episodes} episodes ({rate.basis})"
    )
    assert abs(rate.per_hour - 48 / 48.0) < 0.01, f"two days of hourly ticks read as {rate.per_hour}/h"
    assert rate.line_rate_per_hour and rate.line_rate_per_hour > 400, "the rate from lines is kept for the evidence"


def test_ticks_beyond_one_an_hour_count_as_one_an_hour() -> None:
    """A stack that ticks every five minutes, or a moved case's per-request ids each seen in one tick."""
    rate = _rate(_row(lines=600, ticks=576, first=48 * HOUR, last=timedelta(minutes=1)))
    assert rate.episodes == 48, f"576 ticks over 48 hours counted {rate.episodes} episodes"
    per_request = [_row(lines=1, ticks=1, first=10 * HOUR, last=10 * HOUR) for _ in range(5)]
    moved = _rate(_row(lines=3, ticks=1, first=9 * HOUR, last=9 * HOUR), per_request, rekeyed=True)
    assert moved.episodes == 2, f"five per-request ids seen in one tick, then the live id, counted {moved.episodes}"


def test_the_rate_is_never_faster_than_once_per_the_silence_before_the_fix() -> None:
    """Two daily bursts and a third, the last eight days before the fix: the fix gets no credit for a silence the
    line had already shown."""
    rate = _rate(_row(lines=48, ticks=48, first=10 * 24 * HOUR, last=8 * 24 * HOUR))
    assert rate.basis == "silence_before_fix" and rate.per_hour < MIN_JUDGEABLE_RATE_PER_HOUR, (
        f"a line quiet eight days before the fix gave {rate.per_hour}/h ({rate.basis})"
    )
    recent = _rate(_row(lines=48, ticks=48, first=56 * HOUR, last=8 * HOUR))
    assert recent.basis == "silence_before_fix" and abs(recent.per_hour - 1 / 8) < 1e-9, recent


def test_the_rate_is_never_faster_than_once_per_the_line_s_longest_silence() -> None:
    """The review's R1: every ten minutes in business hours for three days, the fix five minutes after the last line
    (hourly ticks, so many episodes). The line already went fifteen hours unseen each night without a fix, so its
    window is at least three times that."""
    rate = _rate(
        _row(lines=165, ticks=30, first=57 * HOUR, last=timedelta(minutes=5), silence=15 * HOUR + timedelta(minutes=1))
    )
    assert rate.basis == "longest_silence" and abs(rate.per_hour - 1 / (15 + 1 / 60)) < 1e-9, (
        f"a line fifteen hours unseen every night gave {rate.per_hour}/h ({rate.basis})"
    )
    assert confirm.observation_window(rate.per_hour) >= 45 * HOUR, confirm.observation_window(rate.per_hour)


def test_bursts_read_by_short_ticks_wait_three_times_the_silence_between_them() -> None:
    """The review's R3: a twenty-minute burst every eight hours, read by five-minute ticks: 35 episodes over two and a
    half days. The hour cap is over the whole span, not each burst; the silence between bursts bounds the rate."""
    rate = _rate(
        _row(
            lines=189,
            ticks=45,
            first=48 * HOUR + timedelta(minutes=40),
            last=timedelta(minutes=20),
            silence=7 * HOUR + timedelta(minutes=40),
        )
    )
    assert rate.episodes == 45, f"the fixture: {rate.episodes} episodes"
    assert rate.basis == "longest_silence" and confirm.observation_window(rate.per_hour) >= 23 * HOUR, (
        f"bursts eight hours apart gave a window of {confirm.observation_window(rate.per_hour)} ({rate.basis})"
    )


def test_a_steady_line_keeps_its_window_and_an_older_row_its_old_rule() -> None:
    """An hourly line's longest silence is an hour: it changes nothing. A row older than the column keeps none."""
    steady = _rate(_row(lines=48, ticks=48, first=48 * HOUR, last=timedelta(minutes=5), silence=HOUR))
    assert steady.basis == "episodes" and confirm.observation_window(steady.per_hour) < 4 * HOUR, (
        f"a steady hourly line's window is {confirm.observation_window(steady.per_hour)} ({steady.basis})"
    )
    old = _rate(_row(lines=165, ticks=30, first=57 * HOUR, last=timedelta(minutes=5)))
    assert old.basis == "episodes", f"a row that keeps no silence was bounded by one: {old}"


def test_a_moved_case_s_silence_counts_the_gap_between_its_ids() -> None:
    """Seen under the old id, then nothing for two days, then under the new one: the line went two days unseen."""
    before = _row(lines=40, ticks=20, first=80 * HOUR, last=60 * HOUR, silence=HOUR)
    after = _row(lines=40, ticks=10, first=12 * HOUR, last=timedelta(minutes=5), silence=HOUR)
    rate = _rate(after, [before], rekeyed=True)
    assert rate.basis == "longest_silence" and abs(rate.per_hour - 1 / 48) < 1e-9, (
        f"a moved case whose ids were two days apart gave {rate.per_hour}/h ({rate.basis})"
    )


def test_a_silence_one_row_keeps_counts_though_an_older_row_keeps_none() -> None:
    """A moved case's earlier row predates the column; its live row went twenty hours unseen once."""
    before = _row(lines=40, ticks=20, first=80 * HOUR, last=60 * HOUR)
    after = _row(lines=60, ticks=50, first=59 * HOUR, last=timedelta(minutes=5), silence=20 * HOUR)
    rate = _rate(after, [before], rekeyed=True)
    assert rate.basis == "longest_silence" and abs(rate.per_hour - 1 / 20) < 1e-9, (
        f"a silence the live row keeps was not counted beside an older row: {rate.per_hour}/h ({rate.basis})"
    )


def test_a_silence_an_earlier_id_keeps_counts_though_the_live_one_keeps_a_short_one() -> None:
    """The second review's gap: a business-hours line moved this morning; its earlier id went fifteen hours unseen
    each night, its live id an hour at most, and the two ids' sightings meet, so no gap between them says it."""
    before = _row(lines=200, ticks=30, first=80 * HOUR, last=7 * HOUR, silence=15 * HOUR)
    after = _row(lines=40, ticks=7, first=7 * HOUR, last=timedelta(minutes=5), silence=HOUR)
    rate = _rate(after, [before], rekeyed=True)
    assert rate.basis == "longest_silence" and abs(rate.per_hour - 1 / 15) < 1e-9, (
        f"the fifteen hours the earlier id kept were dropped for the live id's hour: {rate.per_hour}/h ({rate.basis})"
    )


def _fix(deployed: timedelta, held_from: timedelta) -> Any:
    """An earlier fix of the line that held, deployed and holding from these offsets before the deploy."""
    held_fix = getattr(confirm_sweep, "HeldFix", None)
    assert held_fix is not None, "the sweep knows no earlier fix that held"
    return held_fix(
        case_id="case-earlier",
        deployed_at=DEPLOY - deployed,
        held_from=DEPLOY - held_from,
        signature_ids=frozenset({"old"}),
    )


def _gap_rate(held: list[Any], *, seen_from: timedelta = 100 * HOUR) -> Any:
    """A moved case seen under the old id from ``seen_from`` (more than a day before the fixes here, unless the test
    says otherwise) until 60 h before the fix, and under the new one from 12 h before: a gap of two days."""
    before = _row(lines=40, ticks=20, first=seen_from, last=60 * HOUR, silence=HOUR)
    after = _row(lines=40, ticks=10, first=12 * HOUR, last=timedelta(minutes=5), silence=HOUR)
    parameters = inspect.signature(confirm_sweep._prior_rate).parameters
    extra = {"held": held} if "held" in parameters else {}
    return confirm_sweep._prior_rate(after, [before], rekeyed=True, deployed_at=DEPLOY, **extra)


@pytest.mark.parametrize(
    ("held_from", "seen_from"),
    [(50 * HOUR, 100 * HOUR), (12 * HOUR, 106 * HOUR), (50 * HOUR, 83 * HOUR)],
    ids=["held-long-before", "held-as-the-line-came-back", "seen-for-exactly-a-day"],
)
def test_a_gap_between_ids_ends_at_an_earlier_fix_that_held_in_it(held_from: timedelta, seen_from: timedelta) -> None:
    """The third review's (c): an earlier fix deployed an hour into the gap held (the line stayed away twice its
    window before it came back): the gap is the fix holding. The longest silence is the rows' hour. The bounds: the
    fix counts as held at the very moment the line came back, its line seen for exactly as long as the fix then had
    to hold (47 hours, the fifth review's T1); or its line was first seen exactly a day before it."""
    rate = _gap_rate([_fix(59 * HOUR, held_from)], seen_from=seen_from)
    assert rate.longest_silence == HOUR, f"a gap an earlier fix held was kept as the line's: {rate.longest_silence}"


def test_a_gap_s_fix_counts_only_on_a_line_seen_for_as_long_as_it_then_had_to_hold() -> None:
    """The fifth review's T1 in the gap: the fix had to keep the line away 47 hours; its line was seen 46 hours before
    it (under the old id), a day and more, but not as long as that quiet. The gap stays the line's."""
    rate = _gap_rate([_fix(59 * HOUR, 12 * HOUR)], seen_from=105 * HOUR)
    assert rate.longest_silence == 48 * HOUR, (
        f"a fix on a line seen for less than it had to hold cut: {rate.longest_silence}"
    )


async def test_the_sweep_asks_for_the_fixes_deployed_while_their_quiet_sightings_are_kept() -> None:
    """The fifth review's Q2 in the gaps: the sweep reads a moved case's held fixes as of its own clock."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from embry0.services.healing.confirm import HELD_WINDOWS, KEPT_FOR

    repo = SimpleNamespace(held_fixes=AsyncMock(return_value=[]))
    case = {"id": "case-1", "repo": "owner/repo", "parent_case_id": "case-0"}
    method = confirm_sweep.ConfirmHealedSweep._held_fixes
    now = (DEPLOY,) if "now" in inspect.signature(method).parameters else ()
    await method(SimpleNamespace(_repo=repo), case, ["new", "old"], *now)
    assert repo.held_fixes.await_args.kwargs == {
        "repo": "owner/repo",
        "signature_ids": ["new", "old"],
        "case_ids": ["case-0"],
        "held_windows": HELD_WINDOWS,
        "kept_since": DEPLOY - KEPT_FOR,
    }, f"the sweep asked for {repo.held_fixes.await_args.kwargs}"


@pytest.mark.parametrize(
    ("deployed", "held_from"),
    [(59 * HOUR, 11 * HOUR), (61 * HOUR, 50 * HOUR), (60 * HOUR, 50 * HOUR), (11 * HOUR, 5 * HOUR)],
    ids=[
        "held-only-after-the-line-came-back",
        "deployed-before-the-gap",
        "at-the-gap-s-start",
        "deployed-after-the-gap",
    ],
)
def test_a_fix_that_did_not_hold_in_the_gap_leaves_it_whole(deployed: timedelta, held_from: timedelta) -> None:
    rate = _gap_rate([_fix(deployed, held_from)])
    assert rate.longest_silence == 48 * HOUR, f"a fix that did not hold in the gap cut it: {rate.longest_silence}"


def test_a_fix_on_a_line_seen_for_less_than_a_day_leaves_a_gap_whole() -> None:
    """The fourth review's guard (a), in the sweep: the old id was first seen 20 hours before the fix, a history
    shorter than the line's day, so its fix's quiet may be the line's own."""
    rate = _gap_rate([_fix(59 * HOUR, 50 * HOUR)], seen_from=79 * HOUR)
    assert rate.longest_silence == 48 * HOUR, f"a fix on a line seen for 20 h cut the gap: {rate.longest_silence}"


def test_the_first_fix_that_held_in_a_gap_ends_it() -> None:
    rate = _gap_rate([_fix(50 * HOUR, 40 * HOUR), _fix(58 * HOUR, 50 * HOUR)])
    assert rate.longest_silence == 2 * HOUR, f"the gap did not end at the first fix that held: {rate.longest_silence}"


def test_a_moved_case_with_no_earlier_row_is_at_most_the_longest_window() -> None:
    rate = _rate(_row(lines=300, ticks=10, first=10 * HOUR, last=timedelta(minutes=5)), rekeyed=True)
    assert rate.per_hour is not None and rate.per_hour <= MIN_JUDGEABLE_RATE_PER_HOUR, (
        f"a history that starts at the move gave {rate.per_hour}/h"
    )


def test_a_deploy_at_the_only_sighting_divides_by_nothing() -> None:
    rate = _rate(_row(lines=3, ticks=1, first=timedelta(0), last=timedelta(0)))
    assert rate.per_hour == MIN_JUDGEABLE_RATE_PER_HOUR, f"a deploy at the only sighting gave {rate.per_hour}/h"


def test_a_row_with_no_tick_counts_one_episode() -> None:
    """The store writes a tick with every row, but a row without one (written by hand) must not count as no
    episode at all: a rate of nothing waits the longest window and then reads healed, where one episode a month
    before the fix is too rare to judge."""
    rate = _rate(_row(lines=2, ticks=0, first=30 * 24 * HOUR + timedelta(seconds=30), last=30 * 24 * HOUR))
    assert rate.episodes == 1 and 0 < rate.per_hour < MIN_JUDGEABLE_RATE_PER_HOUR, (
        f"a row with no tick, a month before the fix, counted {rate.episodes} episodes at {rate.per_hour}/h"
    )


def test_no_history_has_no_rate() -> None:
    assert _rate(None).per_hour is None


# ---- never sooner than main ----------------------------------------------------


def _generated(rng: random.Random) -> tuple[Any, list[Any], bool]:
    def one() -> Any:
        last = timedelta(seconds=rng.choice([0, rng.uniform(0, 3600), rng.uniform(0, 40 * 86400)]))
        span = timedelta(seconds=rng.choice([0, rng.uniform(0, 1), rng.uniform(0, 7200), rng.uniform(0, 30 * 86400)]))
        lines = rng.choice([1, 2, rng.randint(1, 60), rng.randint(1, 100_000)])
        ticks = rng.randint(1, max(1, min(lines, rng.choice([1, 3, 50, 1000]))))
        if rng.random() < 0.05:
            last = -timedelta(seconds=rng.uniform(0, 7200))  # seen after the deploy
        silence = rng.choice([None, timedelta(0), span * rng.random(), timedelta(seconds=rng.uniform(0, 30 * 86400))])
        return _row(lines=lines, ticks=ticks, first=last + span, last=last, silence=silence)

    rekeyed = rng.random() < 0.3
    earlier = [one() for _ in range(rng.choice([0, 1, 1, 3]))] if rekeyed else []
    row = one() if rng.random() < 0.95 else None
    return row, earlier, rekeyed


def _effective(rate: float | None) -> float:
    """No rate waits the longest window, which is the rate MIN_JUDGEABLE_RATE_PER_HOUR."""
    return MIN_JUDGEABLE_RATE_PER_HOUR if rate is None else rate


def test_the_rate_is_never_above_main_s_over_generated_histories() -> None:
    """Every bound only lowers the rate. Over 120,000 generated histories (one row or several, moved or not, a
    burst, an instant, a sighting after the deploy) the rate is never above main's, reading no rate as the longest
    window's, and never a rate where main would wait the longest window with none at all."""
    rng = random.Random(838)
    lowered = 0
    for _ in range(120_000):
        row, earlier, rekeyed = _generated(rng)
        new = _rate(row, earlier, rekeyed=rekeyed).per_hour
        main = _rate_on_main(row, earlier, rekeyed=rekeyed, deployed_at=DEPLOY)
        if row is None and not earlier:
            assert new is None, "a case with no history got a rate"
            continue
        assert new is not None and new <= _effective(main) * (1 + 1e-12), (
            f"rate {new} above main's {main}: {row=} {earlier=} {rekeyed=}"
        )
        lowered += new < _effective(main) * (1 - 1e-9)
    assert lowered > 10_000, f"the generator lowered the rate only {lowered} times: it measured nothing"


def test_no_generated_history_reads_healed_where_main_does_not() -> None:
    """The verdict a silent, settled case gets at a sweep after its deploy, with each rate: wherever the episode
    rate gives healed, main's gives healed too (and so never sooner)."""
    rng = random.Random(8380)
    healed = 0
    for _ in range(60_000):
        row, earlier, rekeyed = _generated(rng)
        if row is None and not earlier:
            continue
        now = DEPLOY + timedelta(seconds=rng.choice([rng.uniform(0, 7200), rng.uniform(0, 9 * 86400)]))

        def verdict(rate: float | None) -> str:
            plan = plan_verification(deployed_at=DEPLOY, now=now, prior_rate_per_hour=rate)
            if plan.readiness is Readiness.TOO_EARLY:
                return "too_early"
            return judge(
                signature_id="sig1",
                repo="owner/repo",
                seen_since_deploy=False,
                occurrences_after_at_least=0,
                prior_rate_per_hour=rate,
                plan=plan,
            ).verdict.value

        new = verdict(_rate(row, earlier, rekeyed=rekeyed).per_hour)
        if new == "healed":
            assert verdict(_rate_on_main(row, earlier, rekeyed=rekeyed, deployed_at=DEPLOY)) == "healed", (
                f"healed at {now - DEPLOY} where main is not: {row=} {earlier=} {rekeyed=}"
            )
            healed += 1
    assert healed > 1000, f"the generator reached healed only {healed} times"


def test_the_episode_is_an_hour() -> None:
    assert getattr(confirm, "EPISODE", None) == HOUR, "no episode length is defined"


def test_a_case_too_rare_to_judge_watches_for_a_sighting_for_the_longest_window() -> None:
    """The review's L1: decided inconclusive at the first sweep, a case was never read again, and a recurrence a day
    later never reopened it. Too rare for silence to say anything, it waits the longest window, then is
    inconclusive."""
    rare = MIN_JUDGEABLE_RATE_PER_HOUR / 2
    for elapsed, want in (
        (timedelta(minutes=20), Readiness.TOO_EARLY),
        (confirm.MAX_WINDOW - timedelta(seconds=1), Readiness.TOO_EARLY),
        (confirm.MAX_WINDOW, Readiness.UNJUDGEABLE),
    ):
        plan = plan_verification(deployed_at=DEPLOY, now=DEPLOY + elapsed, prior_rate_per_hour=rare)
        assert plan.readiness is want, f"a case too rare to judge, {elapsed} after the fix, read {plan.readiness}"
    assert confirm.MAX_WINDOW < confirm.UNOBSERVED_AFTER, "the wait must end inside the bound on waiting"
