"""An earlier fix that held, played in time order (#838): the fourth review's shapes.

Each history runs as production runs it: an hourly watcher tick writes the line with what the watcher passes the
store (its read time and its lines' held fixes), and the sweep runs every half hour on the runs' recorded time. Fixes
are deployed on a schedule, each a new case linked to the one before; a healed case is closed at once. A fix counts
as held only on a line seen for a day before its deploy, and judged on the episode rate: a false ``healed`` from a
history shorter than the line's cycle (#870) never ends the silence that protects the next fix.
"""

from __future__ import annotations

import inspect
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from embry0.services.healing.confirm_sweep import ConfirmHealedSweep
from embry0.services.healing.lifecycle import ResolutionPath
from embry0.services.healing.service import HealingCaseService, TrackerRef
from embry0.services.log_signatures import LogCluster, normalize_line, signature_id
from embry0.services.watcher import WatcherService
from embry0.storage.database import DatabasePool
from embry0.storage.repositories.healing_cases import HealingCasesRepository
from embry0.storage.repositories.log_signatures import LogSignaturesRepository
from embry0.storage.repositories.watcher_runs import WatcherRunsRepository
from tests.unit.services.healing.test_confirm_episodes_db import held_fixes_of, watcher_reads

pytestmark = pytest.mark.requires_postgres

REPO = "owner/repo"
LINE = "ERROR c.e.orders.OrderSync : order export failed: upstream answered 503"
TEMPLATE = normalize_line(LINE)
MOVED = normalize_line(f"{LINE} for tenant acme")
HOUR = timedelta(hours=1)
DAY = timedelta(days=1)
MINUTE = timedelta(minutes=1)
MONDAY = datetime(2026, 11, 2, 8, 0, tzinfo=UTC)
LOOKBACK = 6 * HOUR
PARAMS = inspect.signature(LogSignaturesRepository.record_window).parameters


def _weekdays(first: datetime, days: int, *, hours: int = 9) -> list[datetime]:
    """Every ten minutes for ``hours`` from ``first``'s time of day, on each weekday of ``days``."""
    out = []
    for n in range(days):
        day = first + n * DAY
        if day.weekday() >= 5:
            continue
        at = day
        while at <= day + hours * HOUR:
            out.append(at)
            at += 10 * MINUTE
    return out


def _cycle(
    first: datetime,
    cycles: int,
    weekdays: set[int],
    *,
    hours: float,
    every: timedelta = 10 * MINUTE,
    cycle_days: int = 7,
) -> list[datetime]:
    """Every ``every`` for ``hours`` from ``first``'s time of day, on the given days (0 = ``first``'s, ``first`` a
    Monday) of the first week of each ``cycle_days``-day cycle."""
    out = []
    for cycle in range(cycles):
        for day in sorted(weekdays):
            at = first + (cycle * cycle_days + day) * DAY
            stop = at + hours * HOUR
            while at <= stop:
                out.append(at)
                at += every
    return out


@dataclass
class Fix:
    deployed: datetime
    label: str
    rekey_to: str | None = None
    case_id: str = ""
    verdict: str = "pending"
    decided: datetime | None = None


class Stack:
    """One stack: the line's sightings (per template), an hourly watcher tick, a sweep every half hour."""

    def __init__(self, db: DatabasePool, lines: dict[str, list[datetime]]) -> None:
        self.db = db
        self.lines = {template: sorted(seen) for template, seen in lines.items()}
        self.analysed_end: datetime | None = None
        self.cases = HealingCasesRepository(db)
        self.service = HealingCaseService(self.cases)
        self.runs = WatcherRunsRepository(db)

    async def tick(self, at: datetime) -> None:
        """A busy stack's tick: other lines in every window, so each is analysed and claims its window."""
        start = at - LOOKBACK if self.analysed_end is None or self.analysed_end < at - LOOKBACK else self.analysed_end
        clusters = []
        for template, seen in self.lines.items():
            window = [each for each in seen if start <= each < at]
            if window:
                clusters.append(
                    LogCluster(
                        signature_id=signature_id(template),
                        template=template,
                        count=len(window),
                        first_seen=window[0],
                        last_seen=window[-1],
                    )
                )
        if clusters:
            watcher = watcher_reads(self.db)
            extra: dict[str, Any] = {}
            if "read_time" in PARAMS:
                extra["read_time"] = await WatcherService._read_time(watcher, start, at, start)
            if "held_fixes" in PARAMS:
                extra["held_fixes"] = await held_fixes_of(watcher, clusters, at)
            await LogSignaturesRepository(self.db).record_window(clusters, repo=REPO, observed_at=start, **extra)
        await self.runs.create(
            window_start=start,
            window_end=at,
            action="no_change",
            log_lines=30,
            repo=REPO,
            recorded_from=start,
            recorded_to=at - 2 * MINUTE,
        )
        self.analysed_end = at

    async def sweep(self, at: datetime) -> None:
        await ConfirmHealedSweep(
            cases_repo=self.cases,
            cases_service=self.service,
            signatures_repo=LogSignaturesRepository(self.db),
            config=SimpleNamespace(watcher_repo=REPO),
            commenter=AsyncMock(),
            clock=lambda: at,
            recorded_spans=self.runs.recorded_spans,
        ).run_once()
        # The ledger stamps a verdict with the wall clock, weeks after this sweep's own: stamp it with the sweep's.
        await self.db.execute(
            "UPDATE healing_cases SET verdict_checked_at = $1::timestamptz "
            "WHERE verdict_checked_at > $1::timestamptz + INTERVAL '1 day'",
            at,
        )

    async def deploy(self, fix: Fix, parent: str | None, n: int) -> None:
        case = await self.service.open_case(
            repo=REPO,
            origin="watcher",
            title="Order export fails",
            signature=TEMPLATE,
            signature_id=signature_id(TEMPLATE),
            signature_source="evidence",
            tracker=TrackerRef("linear", f"ENG-{n}", f"https://linear.test/ENG-{n}"),
            parent_case_id=parent,
            at=fix.deployed - 2 * HOUR,
        )
        fix.case_id = str(case["id"])
        if fix.rekey_to is not None:
            await self.service.rekey_signature(
                fix.case_id, signature_id=signature_id(fix.rekey_to), signature=fix.rekey_to, at=fix.deployed - HOUR
            )
        await self.service.record_merge(
            fix.case_id, merge_sha=f"m-{n}", resolution_path=ResolutionPath.EMBRY0, at=fix.deployed - HOUR
        )
        await self.service.record_deploy(fix.case_id, sha=f"d-{n}", marker_at=fix.deployed)

    async def run(self, fixes: list[Fix], *, start: datetime, end: datetime, parent: str | None = None) -> None:
        waiting = sorted(fixes, key=lambda each: each.deployed)
        live: list[Fix] = []
        at, n = start, 0
        while at <= end:
            while waiting and waiting[0].deployed <= at:
                fix = waiting.pop(0)
                n += 1
                await self.deploy(fix, parent, n)
                parent = fix.case_id
                live.append(fix)
            if at.minute == 0:
                await self.tick(at)
            await self.sweep(at)
            for fix in live:
                if fix.verdict != "pending":
                    continue
                case = await self.service.get(fix.case_id)
                assert case is not None
                verdicts = [
                    e["detail"]["updates"]["healed_verdict"] for e in case["events"] if e["event"] == "verdict_recorded"
                ]
                if verdicts:
                    fix.verdict, fix.decided = str(verdicts[0]), at
                    if fix.verdict == "healed":
                        await self.service.close(fix.case_id, at=at)
            at += 30 * MINUTE

    async def kept(self, template: str = TEMPLATE) -> timedelta | None:
        row = await LogSignaturesRepository(self.db).get(signature_id(template), repo=REPO)
        return row.longest_silence if row is not None else None


def _falsely_healed(fixes: list[Fix], lines: list[datetime]) -> list[str]:
    """The fixes that read healed although the line came back after them."""
    return [fix.label for fix in fixes if fix.verdict == "healed" and any(each > fix.deployed for each in lines)]


async def test_a_same_day_fix_s_false_healed_does_not_cut_the_next_fix_s_night(
    db_with_migrations: DatabasePool,
) -> None:
    """The fourth review's S1 and concern 2: a business-hours line (every ten minutes, 08:00 to 17:00) first seen on
    Monday; a useless fix at 17:05 Monday, which reads healed at about +3 h (#870: its history is the day, not the
    night); a useless re-fix at 17:05 Tuesday. The first fix's line was seen for nine hours, under a day, so it never
    counts as held: the night stays the line's, and the re-fix is not healed before the line is back on Wednesday.
    Round 5 cut the night at the first fix and read the re-fix healed at +5 h 55."""
    db = db_with_migrations
    lines = _weekdays(MONDAY, 5)
    fixes = [Fix(MONDAY + 9 * HOUR + 5 * MINUTE, "monday"), Fix(MONDAY + DAY + 9 * HOUR + 5 * MINUTE, "tuesday")]
    stack = Stack(db, {TEMPLATE: lines})
    await stack.run(fixes, start=MONDAY - HOUR, end=fixes[1].deployed + 15 * HOUR)
    assert fixes[0].verdict == "healed", f"the fixture: the useless fix read {fixes[0].verdict!r} (#870's shape)"
    kept = await stack.kept()
    assert kept is not None and kept >= 14 * HOUR, f"the night a same-day false healed spanned was cut: {kept}"
    assert fixes[1].verdict != "healed", (
        f"the re-fix read healed {fixes[1].decided and fixes[1].decided - fixes[1].deployed} after it; the line is "
        "back at +14 h 55"
    )


async def test_daily_re_fixes_read_healed_only_where_round_3_did(db_with_migrations: DatabasePool) -> None:
    """S1's chain: a useless fix at 17:05 on each of six weekdays (Monday to Friday, then Monday). Only #870's own
    shapes read healed: Monday's (its history is the day) and Friday's (its history holds no weekend). Round 5 read
    all six healed, each false fix cutting the next night."""
    db = db_with_migrations
    lines = _weekdays(MONDAY, 14)
    days = [MONDAY + k * DAY for k in range(14) if (MONDAY + k * DAY).weekday() < 5][:6]
    fixes = [Fix(day + 9 * HOUR + 5 * MINUTE, day.strftime("%a-%d")) for day in days]
    stack = Stack(db, {TEMPLATE: lines})
    await stack.run(fixes, start=MONDAY - HOUR, end=fixes[-1].deployed + 63 * HOUR)
    falsely = _falsely_healed(fixes, lines)
    assert falsely == [fixes[0].label, fixes[4].label], (
        f"daily useless fixes read healed: {falsely}; round 3 reads only Monday's and Friday's (#870)"
    )


async def test_a_weekly_line_s_same_day_re_fix_keeps_the_week(db_with_migrations: DatabasePool) -> None:
    """S2: every ten minutes from 02:00 to 03:00 each Monday. A useless fix at 03:05 on the first Monday reads healed
    within hours (#870: its history is the hour); the line is back a week later, and a useless re-fix at 03:05 that
    day must not read healed before the next Monday. Round 5 cut the week and read it healed at +5 d 11 h 55."""
    db = db_with_migrations
    two = MONDAY - 6 * HOUR
    lines = [two + week * 7 * DAY + k * 10 * MINUTE for week in range(3) for k in range(7)]
    fixes = [Fix(two + HOUR + 5 * MINUTE, "week-1"), Fix(two + 7 * DAY + HOUR + 5 * MINUTE, "week-2")]
    stack = Stack(db, {TEMPLATE: lines})
    await stack.run(fixes, start=two - HOUR, end=two + 14 * DAY - HOUR)
    assert fixes[1].verdict != "healed", (
        f"a weekly line's same-day re-fix read healed {fixes[1].decided and fixes[1].decided - fixes[1].deployed} "
        "after it; the line is back a week on"
    )


async def test_a_line_moved_overnight_keeps_the_night_between_its_ids(db_with_migrations: DatabasePool) -> None:
    """S5: S1's first two days, but a rule change moves the line to a new id overnight; the re-fix is moved to it, so
    the night is the gap between its ids, which the sweep cuts only at a fix that held."""
    db = db_with_migrations
    first = _weekdays(MONDAY, 1)
    then = _weekdays(MONDAY + DAY, 3)
    fixes = [
        Fix(MONDAY + 9 * HOUR + 5 * MINUTE, "monday"),
        Fix(MONDAY + DAY + 9 * HOUR + 5 * MINUTE, "tuesday", rekey_to=MOVED),
    ]
    stack = Stack(db, {TEMPLATE: first, MOVED: then})
    await stack.run(fixes, start=MONDAY - HOUR, end=fixes[1].deployed + 15 * HOUR)
    assert fixes[1].verdict != "healed", (
        f"the moved re-fix read healed {fixes[1].decided and fixes[1].decided - fixes[1].deployed} after it; the line "
        "is back at +14 h 55"
    )


async def test_a_verdict_judged_on_the_rate_of_lines_never_cuts(db_with_migrations: DatabasePool) -> None:
    """S8: a business-hours line seen since Monday; a fix on Wednesday at 17:05 judged before #838 (a 30-minute window
    from the rate of lines, healed at 17:55; its evidence names no rate basis), its row older than the columns. The
    line is back on Thursday at 08:00, and a useless re-fix at 17:05 that day must wait out the night."""
    db = db_with_migrations
    lines = _weekdays(MONDAY, 9)
    wednesday = MONDAY + 2 * DAY
    useless = wednesday + 9 * HOUR + 5 * MINUTE
    stack = Stack(db, {TEMPLATE: [each for each in lines if each < useless]})
    at = MONDAY - HOUR
    while at <= wednesday + 10 * HOUR:
        await stack.tick(at)
        at += HOUR
    await db.execute("UPDATE log_signatures SET longest_silence = NULL, longest_silence_before = NULL")
    case = await stack.service.open_case(
        repo=REPO,
        origin="watcher",
        title="Order export fails",
        signature=TEMPLATE,
        signature_id=signature_id(TEMPLATE),
        signature_source="evidence",
        tracker=TrackerRef("linear", "ENG-0", "https://linear.test/ENG-0"),
        at=useless - 3 * HOUR,
    )
    earlier = str(case["id"])
    await stack.service.record_merge(earlier, merge_sha="m-0", resolution_path=ResolutionPath.EMBRY0, at=useless - HOUR)
    await stack.service.record_deploy(earlier, sha="d-0", marker_at=useless)
    await stack.service.record_verdict(
        earlier,
        "healed",
        evidence={"window_s": 1800, "before_rate_per_hour": 6.0, "source": "log_signatures"},
        checked_at=useless + 50 * MINUTE,
    )
    await stack.service.close(earlier, at=useless + HOUR)
    stack.lines = {TEMPLATE: lines}
    fixes = [Fix(wednesday + DAY + 9 * HOUR + 5 * MINUTE, "thursday")]
    await stack.run(fixes, start=wednesday + 10 * HOUR + 30 * MINUTE, end=fixes[0].deployed + 15 * HOUR, parent=earlier)
    assert fixes[0].verdict != "healed", (
        f"a re-fix after a verdict judged on the rate of lines read healed "
        f"{fixes[0].decided and fixes[0].decided - fixes[0].deployed} after it; the line is back at +14 h 55"
    )


@pytest.mark.parametrize("seen_for", [timedelta(0), DAY], ids=["first-seen-that-day", "seen-since-the-day-before"])
async def test_a_case_s_own_deploy_never_cuts_its_line_s_night(
    db_with_migrations: DatabasePool, seen_for: timedelta
) -> None:
    """The third review's (b), swept every half hour (the fourth review's concern 2). First seen that morning, the
    case reads healed about three hours after its 17:05 fix (#870's shape), but its line was seen for under a day, so
    its deploy never ends the night. Seen since the day before, the case waits out that night (45 h) and reads not
    healed when the line is back. Either way the night, which spans its own deploy, stays the line's."""
    db = db_with_migrations
    first = MONDAY + DAY - seen_for
    lines = _weekdays(first, 3 if seen_for else 2)
    fix = Fix(MONDAY + DAY + 9 * HOUR + 5 * MINUTE, "the-case")
    stack = Stack(db, {TEMPLATE: lines})
    await stack.run([fix], start=first - HOUR, end=fix.deployed + 16 * HOUR)
    expected = "not_healed" if seen_for else "healed"
    assert fix.verdict == expected, f"the fixture: the case read {fix.verdict!r}, not {expected!r}"
    kept = await stack.kept()
    assert kept is not None and kept >= 14 * HOUR, f"the night spanning the case's own deploy was cut: {kept}"


# The fifth review's class (i): the quiet an earlier fix was credited with is longer than the line had been watched
# for. Each first fix is #870's false healed (round 3 reads it healed too); its line then stays away twice its window,
# for a rhythm longer than its history. A fix counts as held only on a line seen for as long as it then had to stay
# away (T1), so none of these re-fixes reads healed: round 3's verdicts.


def _refixes_falsely_healed(fixes: list[Fix], lines: list[datetime]) -> list[str]:
    return [label for label in _falsely_healed(fixes[1:], lines)]


@pytest.mark.parametrize(
    ("days", "fix_day", "fix_at"),
    [({0, 1}, 1, 9 * HOUR + 5 * MINUTE), ({0, 1}, 2, 2 * HOUR), ({0, 1, 2}, 2, 9 * HOUR + 5 * MINUTE)],
    ids=["mon-tue-fixed-tuesday-evening", "mon-tue-fixed-next-morning", "mon-to-wed-fixed-wednesday-evening"],
)
async def test_a_line_of_some_weekdays_keeps_its_week_after_a_false_healed(
    db_with_migrations: DatabasePool, days: set[int], fix_day: int, fix_at: timedelta
) -> None:
    """MT, MT the next morning, MW: a business-hours line (every ten minutes, 08:00 to 17:00) on Mondays and Tuesdays
    (or Monday to Wednesday), a useless fix after its last day of each of two weeks. The first reads healed (its
    window is under two days); the line is away until Monday, twice that window, on a history of a day or two."""
    db = db_with_migrations
    lines = _cycle(MONDAY, 3, days, hours=9)
    fixes = [Fix(MONDAY + (7 * week + fix_day) * DAY + fix_at, f"week-{week + 1}") for week in range(2)]
    stack = Stack(db, {TEMPLATE: lines})
    await stack.run(fixes, start=MONDAY - HOUR, end=MONDAY + 14 * DAY + 6 * HOUR)
    assert fixes[0].verdict == "healed", f"the fixture: the first useless fix read {fixes[0].verdict!r} (#870's shape)"
    assert not _refixes_falsely_healed(fixes, lines), (
        f"the week-2 useless re-fix read healed {fixes[1].decided and fixes[1].decided - fixes[1].deployed} after it; "
        "the line is back the next Monday"
    )


async def test_a_month_end_close_keeps_its_month_after_a_false_healed(db_with_migrations: DatabasePool) -> None:
    """MC: Monday to Wednesday of every fourth week, business hours; a useless fix at 17:05 on the third day of each
    of two cycles."""
    db = db_with_migrations
    lines = _cycle(MONDAY, 3, {0, 1, 2}, hours=9, cycle_days=28)
    fixes = [Fix(MONDAY + (28 * cycle + 2) * DAY + 9 * HOUR + 5 * MINUTE, f"close-{cycle + 1}") for cycle in range(2)]
    stack = Stack(db, {TEMPLATE: lines})
    await stack.run(fixes, start=MONDAY - HOUR, end=MONDAY + 56 * DAY + 6 * HOUR)
    assert fixes[0].verdict == "healed", f"the fixture: the first useless fix read {fixes[0].verdict!r} (#870's shape)"
    assert fixes[1].verdict != "healed", (
        f"the next close's useless fix read healed {fixes[1].decided and fixes[1].decided - fixes[1].deployed} after "
        "it; the line is back four weeks on"
    )


async def test_a_weekly_hour_keeps_its_week_after_a_false_healed_the_next_night(
    db_with_migrations: DatabasePool,
) -> None:
    """WB1: every ten minutes from 02:00 to 03:00 each Monday. A useless fix at 02:05 on Tuesday (the line seen exactly
    a day before it), and one at 03:05 the day the line is back."""
    db = db_with_migrations
    two = MONDAY - 6 * HOUR
    lines = _cycle(two, 3, {0}, hours=1)
    fixes = [Fix(two + DAY + 5 * MINUTE, "tuesday-w1"), Fix(two + 7 * DAY + HOUR + 5 * MINUTE, "monday-w2")]
    stack = Stack(db, {TEMPLATE: lines})
    await stack.run(fixes, start=two - HOUR, end=two + 14 * DAY + 6 * HOUR)
    assert fixes[0].verdict == "healed", f"the fixture: the first useless fix read {fixes[0].verdict!r} (#870's shape)"
    assert fixes[1].verdict != "healed", (
        f"the week-2 useless re-fix read healed {fixes[1].decided and fixes[1].decided - fixes[1].deployed} after it; "
        "the line is back the next Monday"
    )


async def test_a_line_of_some_weekdays_moved_over_the_weekend_keeps_its_week(db_with_migrations: DatabasePool) -> None:
    """MV: MT, the line moved to a new id over its first weekend (a rule change) and the week-2 re-fix with it, so the
    week is the gap between its ids, which the sweep cuts only at a fix that held."""
    db = db_with_migrations
    first = _cycle(MONDAY, 1, {0, 1}, hours=9)
    then = _cycle(MONDAY + 7 * DAY, 2, {0, 1}, hours=9)
    fixes = [
        Fix(MONDAY + DAY + 9 * HOUR + 5 * MINUTE, "tuesday-w1"),
        Fix(MONDAY + 8 * DAY + 9 * HOUR + 5 * MINUTE, "tuesday-w2", rekey_to=MOVED),
    ]
    stack = Stack(db, {TEMPLATE: first, MOVED: then})
    await stack.run(fixes, start=MONDAY - HOUR, end=MONDAY + 14 * DAY + 6 * HOUR)
    assert fixes[0].verdict == "healed", f"the fixture: the first useless fix read {fixes[0].verdict!r} (#870's shape)"
    assert fixes[1].verdict != "healed", (
        f"the moved week-2 re-fix read healed {fixes[1].decided and fixes[1].decided - fixes[1].deployed} after it; "
        "the line is back the next Monday"
    )


# The fifth review's class (ii): a line steady for longer than the quiet it then needed. The data cannot tell that
# quiet from a fix that held (O1's own row is steady three days, then quiet four), so the cut takes it, and the next
# cycle's useless fix reads healed where #838 alone reads it not healed. Pinned as the residual the spec names (section
# 2, What remains): a change that closes it, or widens it, shows here.


@pytest.mark.parametrize(
    ("days", "first", "hours", "every", "fix_day", "fix_at", "healed_after"),
    [
        ({0, 1, 2, 3, 4}, MONDAY - 2 * HOUR, 16, 10 * MINUTE, 4, 16 * HOUR + 5 * MINUTE, DAY + 55 * MINUTE),
        ({0, 1, 2, 3, 4}, MONDAY - 8 * HOUR, 23.5, 30 * MINUTE, 4, 23 * HOUR + 35 * MINUTE, 4 * HOUR + 25 * MINUTE),
        ({6}, MONDAY - 7 * DAY + 14 * HOUR, 26, 10 * MINUTE, 7, 2 * HOUR + 5 * MINUTE, 11 * HOUR + 55 * MINUTE),
    ],
    ids=["weekdays-16-hours-friday-night", "a-weekday-job-all-day-friday-night", "a-weekly-job-of-26-hours"],
)
async def test_a_line_steady_for_longer_than_the_quiet_it_needed_reads_its_next_useless_fix_healed(
    db_with_migrations: DatabasePool,
    days: set[int],
    first: datetime,
    hours: float,
    every: timedelta,
    fix_day: int,
    fix_at: timedelta,
    healed_after: timedelta,
) -> None:
    """Weekdays 06:00 to 22:00 every ten minutes, fixed at Friday 22:05; a job every half hour all weekday, fixed at
    Friday 23:35; a weekly job every ten minutes for 26 hours from Sunday 22:00, fixed at Tuesday 00:05. Every fix is
    useless. The first is #870's false healed; it holds the line's quiet part, which is cut, and the next cycle's fix
    reads healed before the line is back."""
    db = db_with_migrations
    lines = _cycle(first, 3, days, hours=hours, every=every)
    fixes = [Fix(first + (7 * week + fix_day) * DAY + fix_at, f"week-{week + 1}") for week in range(2)]
    stack = Stack(db, {TEMPLATE: lines})
    await stack.run(fixes, start=first - HOUR, end=fixes[1].deployed + 6 * DAY)
    assert fixes[0].verdict == "healed", f"the fixture: the first useless fix read {fixes[0].verdict!r} (#870's shape)"
    back = min(each for each in lines if each > fixes[1].deployed)
    assert fixes[1].decided is not None and back > fixes[1].decided, "the fixture: the line was back before a verdict"
    assert (fixes[1].verdict, fixes[1].decided - fixes[1].deployed) == ("healed", healed_after), (
        f"the residual changed: the next cycle's useless fix read {fixes[1].verdict!r} "
        f"{fixes[1].decided - fixes[1].deployed} after it (the line back at {back - fixes[1].deployed})"
    )
