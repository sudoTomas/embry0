"""The episode rate through the sweep, on Postgres (#838).

Each history is written the way the watcher writes it, one ``record_window``
per tick, and the case is swept at fixed times after its deploy. Every row of
the spec's table is here (``docs/superpowers/specs/2026-12-15-confirm-healed-
and-learned-ids-design.md``, section 2), with what ``main`` (a36a4fef1) gave
for it in each docstring. The pure half is ``test_confirm_episodes.py``.
"""

from __future__ import annotations

import inspect
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from types import MethodType, SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from structlog.testing import capture_logs

from embry0.services.healing.confirm_sweep import ConfirmHealedSweep
from embry0.services.healing.lifecycle import ResolutionPath
from embry0.services.healing.service import HealingCaseService, TrackerRef
from embry0.services.log_signatures import LogCluster, normalize_line, signature_id
from embry0.services.watcher import WatcherService
from embry0.storage.database import DatabasePool
from embry0.storage.repositories.healing_cases import HealingCasesRepository
from embry0.storage.repositories.log_signatures import LogSignaturesRepository
from embry0.storage.repositories.watcher_runs import WatcherRunsRepository
from tests.unit.services.healing.watcher_harness import _as_entries, build_watcher

pytestmark = pytest.mark.requires_postgres

REPO = "owner/repo"
LINE = "ERROR c.e.orders.OrderSync : order export failed: upstream answered 503"
TEMPLATE = normalize_line(LINE)
DEPLOY = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
HOUR = timedelta(hours=1)
DAY = timedelta(days=1)
MINUTE = timedelta(minutes=1)


def _service(db: DatabasePool) -> HealingCaseService:
    return HealingCaseService(HealingCasesRepository(db))


async def _tick(db: DatabasePool, *, lines: int, first: datetime, last: datetime | None = None) -> None:
    """One tick's record of the line: ``lines`` sightings from ``first`` to ``last``."""
    await LogSignaturesRepository(db).record_window(
        [
            LogCluster(
                signature_id=signature_id(TEMPLATE),
                template=TEMPLATE,
                count=lines,
                first_seen=first,
                last_seen=last or first,
            )
        ],
        repo=REPO,
        observed_at=first,
    )


async def _case(db: DatabasePool, *, opened: datetime) -> str:
    service = _service(db)
    case = await service.open_case(
        repo=REPO,
        origin="watcher",
        title="Order export fails",
        signature=TEMPLATE,
        signature_id=signature_id(TEMPLATE),
        signature_source="evidence",
        tracker=TrackerRef("linear", "ENG-1", "https://linear.test/ENG-1"),
        at=opened,
    )
    case_id = str(case["id"])
    await service.record_merge(case_id, merge_sha="m-1", resolution_path=ResolutionPath.EMBRY0, at=DEPLOY - HOUR)
    await service.record_deploy(case_id, sha="d-1", marker_at=DEPLOY)
    return case_id


async def _verdict_at(db: DatabasePool, case_id: str, after: timedelta) -> str:
    """Sweep once, ``after`` the deploy; the case's verdict then (``pending`` while too early)."""
    await ConfirmHealedSweep(
        cases_repo=HealingCasesRepository(db),
        cases_service=_service(db),
        signatures_repo=LogSignaturesRepository(db),
        config=SimpleNamespace(watcher_repo=REPO),
        commenter=AsyncMock(),
        clock=lambda: DEPLOY + after,
    ).run_once()
    case = await _service(db).get(case_id)
    assert case is not None
    return str(case["healed_verdict"])


async def test_a_burst_in_one_tick_waits_the_longest_window(db_with_migrations: DatabasePool) -> None:
    """Fifty lines a second apart, two hours before the fix. On main: healed after 15 minutes."""
    db = db_with_migrations
    case_id = await _case(db, opened=DEPLOY - 3 * HOUR)
    await _tick(db, lines=50, first=DEPLOY - 2 * HOUR - timedelta(seconds=49), last=DEPLOY - 2 * HOUR)
    for after in (timedelta(minutes=20), 3 * HOUR + timedelta(minutes=5), 6 * DAY):
        verdict = await _verdict_at(db, case_id, after)
        assert verdict == "pending", f"one burst two hours before the fix read {verdict!r} {after} after it"


async def test_two_lines_in_one_tick_wait_the_longest_window(db_with_migrations: DatabasePool) -> None:
    """Two lines in one tick, two hours before. On main: healed after 3 hours."""
    db = db_with_migrations
    case_id = await _case(db, opened=DEPLOY - 3 * HOUR)
    await _tick(db, lines=2, first=DEPLOY - 2 * HOUR - timedelta(seconds=1), last=DEPLOY - 2 * HOUR)
    verdict = await _verdict_at(db, case_id, 3 * HOUR + timedelta(minutes=5))
    assert verdict == "pending", f"two lines in one tick read {verdict!r} three hours after the fix"


@pytest.mark.parametrize("lines", [1, 500])
async def test_one_episode_a_month_before_the_fix_is_too_rare_to_judge(
    db_with_migrations: DatabasePool, lines: int
) -> None:
    """One line, or a 500-line burst, thirty days before. On main: healed after 7 days, or after 4 h 19 min. Too rare
    for silence to say anything, it watches for a sighting for the longest window, then is inconclusive."""
    db = db_with_migrations
    case_id = await _case(db, opened=DEPLOY - 31 * DAY)
    burst = timedelta(seconds=30) if lines > 1 else timedelta(0)  # one line is one instant
    await _tick(db, lines=lines, first=DEPLOY - 30 * DAY - burst, last=DEPLOY - 30 * DAY)
    assert await _verdict_at(db, case_id, 5 * HOUR) == "pending", f"{lines} line(s) a month before: decided at once"
    verdict = await _verdict_at(db, case_id, 7 * DAY + HOUR)
    assert verdict == "inconclusive", f"{lines} line(s) a month before the fix read {verdict!r}"


async def test_two_bursts_days_before_the_fix_are_too_rare_to_judge(db_with_migrations: DatabasePool) -> None:
    """Two 500-line bursts, ten and nine days before. On main: healed after 43 minutes."""
    db = db_with_migrations
    case_id = await _case(db, opened=DEPLOY - 11 * DAY)
    for days in (10, 9):
        await _tick(db, lines=500, first=DEPLOY - days * DAY - timedelta(minutes=1), last=DEPLOY - days * DAY)
    assert await _verdict_at(db, case_id, HOUR) == "pending", "two bursts days before the fix: decided at once"
    verdict = await _verdict_at(db, case_id, 7 * DAY + HOUR)
    assert verdict == "inconclusive", f"two bursts nine and ten days before the fix read {verdict!r}"


async def test_three_daily_bursts_wait_three_times_the_day_between_them(db_with_migrations: DatabasePool) -> None:
    """Three daily bursts of fifty, the last an hour before. On main: healed after 59 minutes. The line went a day
    unseen between bursts without any fix, so it waits three days."""
    db = db_with_migrations
    case_id = await _case(db, opened=DEPLOY - 3 * DAY)
    for hours in (49, 25, 1):
        await _tick(db, lines=50, first=DEPLOY - hours * HOUR - timedelta(seconds=49), last=DEPLOY - hours * HOUR)
    assert await _verdict_at(db, case_id, 2 * DAY + 2 * HOUR) == "pending", (
        "three daily bursts were judged before three times the day between them had passed"
    )
    verdict = await _verdict_at(db, case_id, 3 * DAY + HOUR)
    assert verdict == "healed", f"three daily bursts and three days of silence read {verdict!r}"


async def test_a_line_that_stopped_hours_before_the_fix_waits_three_times_as_long(
    db_with_migrations: DatabasePool,
) -> None:
    """Ten lines in each of 48 hourly ticks, the last eight hours before. On main: healed after 21 minutes."""
    db = db_with_migrations
    case_id = await _case(db, opened=DEPLOY - 3 * DAY)
    for hour in range(48):
        at = DEPLOY - 56 * HOUR + hour * HOUR
        await _tick(db, lines=10, first=at, last=at + timedelta(minutes=10))
    assert await _verdict_at(db, case_id, 23 * HOUR) == "pending", "judged before three times its silence"
    verdict = await _verdict_at(db, case_id, DAY + 3 * HOUR)
    assert verdict == "healed", f"a day of silence after eight hours of it read {verdict!r}"


async def test_a_line_that_stopped_days_before_the_fix_is_too_rare_to_judge(db_with_migrations: DatabasePool) -> None:
    """Seen in 48 hourly ticks, then quiet for eight days before the fix. On main: healed after 15 hours."""
    db = db_with_migrations
    case_id = await _case(db, opened=DEPLOY - 11 * DAY)
    for hour in range(48):
        await _tick(db, lines=1, first=DEPLOY - 10 * DAY + hour * HOUR)
    assert await _verdict_at(db, case_id, 16 * HOUR) == "pending", "a line quiet eight days before: decided at once"
    verdict = await _verdict_at(db, case_id, 7 * DAY + HOUR)
    assert verdict == "inconclusive", f"a line quiet eight days before the fix read {verdict!r}"


async def test_a_loud_steady_line_is_judged_after_three_episodes(db_with_migrations: DatabasePool) -> None:
    """500 an hour in each hourly tick of two days, the last a minute before. On main: healed after 15 minutes. One
    episode an hour gives a window of three hours: the cost of counting episodes."""
    db = db_with_migrations
    case_id = await _case(db, opened=DEPLOY - 3 * DAY)
    for hour in range(48):
        at = DEPLOY - 48 * HOUR + hour * HOUR
        await _tick(db, lines=500, first=at, last=at + timedelta(minutes=59))
    assert await _verdict_at(db, case_id, 2 * HOUR) == "pending", "a loud line was judged before its window"
    verdict = await _verdict_at(db, case_id, 3 * HOUR + timedelta(minutes=5))
    assert verdict == "healed", f"a loud line silent for three hours after the fix read {verdict!r}"


async def test_a_burst_recorded_by_a_real_tick_is_one_episode(db_with_migrations: DatabasePool) -> None:
    """Fifty lines a second apart, read by a watcher tick, which stamps them as Loki does; the fix two hours later."""
    db = db_with_migrations
    now = datetime.now(UTC)
    svc, _, _ = build_watcher(db, repo=REPO, deliverables=["NO_ISSUE\nRATIONALE: known"])
    svc._fetch_log_entries = AsyncMock(  # type: ignore[method-assign]
        return_value=_as_entries([LINE] * 50, base=now - 3 * HOUR)
    )
    await svc.run_once()
    service = _service(db)
    case = await service.open_case(
        repo=REPO,
        origin="watcher",
        title="Order export fails",
        signature=TEMPLATE,
        signature_id=signature_id(TEMPLATE),
        signature_source="evidence",
        tracker=TrackerRef("linear", "ENG-1", "https://linear.test/ENG-1"),
        at=now - 3 * HOUR,
    )
    deploy = now - 2 * HOUR - timedelta(minutes=10)
    await service.record_merge(str(case["id"]), merge_sha="m-1", resolution_path=ResolutionPath.EMBRY0, at=deploy)
    await service.record_deploy(str(case["id"]), sha="d-1", marker_at=deploy)
    tally = await ConfirmHealedSweep(
        cases_repo=HealingCasesRepository(db),
        cases_service=service,
        signatures_repo=LogSignaturesRepository(db),
        config=SimpleNamespace(watcher_repo=REPO),
        commenter=AsyncMock(),
        clock=lambda: now,
    ).run_once()
    assert tally["healed"] == 0 and tally["too_early"] == 1, (
        f"a burst read by one tick was judged two hours after the fix: {tally}"
    )


async def test_the_verdict_says_how_its_rate_was_reached(db_with_migrations: DatabasePool) -> None:
    db = db_with_migrations
    case_id = await _case(db, opened=DEPLOY - 3 * DAY)
    for hour in range(48):
        at = DEPLOY - 48 * HOUR + hour * HOUR
        await _tick(db, lines=500, first=at, last=at + timedelta(minutes=59))
    await _verdict_at(db, case_id, 4 * HOUR)
    case = await _service(db).get(case_id)
    assert case is not None
    [event] = [e for e in case["events"] if e["event"] == "verdict_recorded"]
    evidence = event["detail"]["updates"]["verdict_evidence"]
    assert (evidence.get("episodes"), evidence.get("rate_basis")) == (48, "episodes"), evidence
    assert evidence.get("line_rate_per_hour", 0) > 400, f"the rate from lines is not in the evidence: {evidence}"
    assert evidence.get("longest_silence_s") == 60, f"the line's longest silence is not in the evidence: {evidence}"


# ---- the line's longest silence ----------------------------------------------------------------------------------


async def _ticks(db: DatabasePool, lines: list[datetime], every: timedelta) -> None:
    """Each tick's lines (those before the deploy) as one record, as the watcher writes them."""
    by_tick: dict[int, list[datetime]] = {}
    for at in sorted(line for line in lines if line <= DEPLOY):
        by_tick.setdefault(int((at - (DEPLOY - 30 * DAY)) / every), []).append(at)
    for seen in by_tick.values():
        await _tick(db, lines=len(seen), first=seen[0], last=seen[-1])


async def _first_healed(db: DatabasePool, case_id: str, until: timedelta) -> timedelta | None:
    at = timedelta(minutes=30)
    while at < until:
        verdict = await _verdict_at(db, case_id, at)
        if verdict != "pending":
            return at if verdict == "healed" else None
        at += timedelta(minutes=30)
    return None


def _bursts(start: datetime, period: timedelta, length: timedelta, every: timedelta, count: int) -> list[datetime]:
    out = []
    for n in range(count):
        at = start + n * period
        while at <= start + n * period + length:
            out.append(at)
            at += every
    return out


async def test_the_store_keeps_a_line_s_longest_silence_between_ticks(db_with_migrations: DatabasePool) -> None:
    db = db_with_migrations
    for first, last in ((10 * HOUR, 9 * HOUR), (8 * HOUR, 7 * HOUR), (2 * HOUR, HOUR), (HOUR, timedelta(0))):
        await _tick(db, lines=3, first=DEPLOY - first, last=DEPLOY - last)
    row = await LogSignaturesRepository(db).get(signature_id(TEMPLATE), repo=REPO)
    assert row is not None and getattr(row, "longest_silence", None) == 5 * HOUR, (
        f"the line went five hours unseen and its row keeps {getattr(row, 'longest_silence', None)}"
    )
    await db.execute("UPDATE log_signatures SET longest_silence = NULL")
    await _tick(db, lines=1, first=DEPLOY + 2 * HOUR)
    row = await LogSignaturesRepository(db).get(signature_id(TEMPLATE), repo=REPO)
    assert row is not None and row.longest_silence == 2 * HOUR, (
        f"a row older than the column did not start keeping its silence: {row.longest_silence}"
    )


@pytest.mark.parametrize(
    ("name", "lines", "every", "next_line"),
    [
        # The review's R1: every ten minutes, 08:00 to 17:00, three days; the fix at 17:05.
        pytest.param(
            "business-hours",
            [
                at
                for day in range(3)
                for at in _bursts(DEPLOY - (2 - day) * DAY - 9 * HOUR - 5 * MINUTE, DAY, 9 * HOUR, 10 * MINUTE, 1)
            ],
            HOUR,
            15 * HOUR - 5 * MINUTE,
            id="business-hours",
        ),
        # R2: a nightly four-hour loop, a line every two minutes, six nights; the fix an hour after the last.
        pytest.param(
            "nightly-loop",
            _bursts(DEPLOY - 5 * DAY - 5 * HOUR, DAY, 4 * HOUR, 2 * MINUTE, 6),
            HOUR,
            19 * HOUR,
            id="nightly-loop",
        ),
        # R3: a twenty-minute burst every eight hours, read by five-minute ticks; the fix twenty minutes after one.
        pytest.param(
            "short-ticks",
            _bursts(DEPLOY - 48 * HOUR - 40 * MINUTE, 8 * HOUR, 20 * MINUTE, MINUTE, 7),
            5 * MINUTE,
            7 * HOUR + 20 * MINUTE,
            id="short-ticks",
        ),
    ],
)
async def test_a_line_that_fires_in_bursts_waits_out_the_silence_between_them(
    db_with_migrations: DatabasePool, name: str, lines: list[datetime], every: timedelta, next_line: timedelta
) -> None:
    """The reviews' R1 to R3: the fault is not fixed, and fires again ``next_line`` after the deploy, as it did before
    it. Each read as healed before its next line; the line's longest silence holds each past it."""
    db = db_with_migrations
    case_id = await _case(db, opened=DEPLOY - 30 * DAY)
    await _ticks(db, lines, every)
    healed = await _first_healed(db, case_id, next_line)
    assert healed is None, f"{name}: healed {healed} after the fix; the line fires again {next_line} after it"


async def test_a_steady_line_is_still_judged_after_about_three_hours(db_with_migrations: DatabasePool) -> None:
    db = db_with_migrations
    case_id = await _case(db, opened=DEPLOY - 3 * DAY)
    await _ticks(db, [DEPLOY - k * HOUR - 5 * MINUTE for k in range(48)], HOUR)
    healed = await _first_healed(db, case_id, 6 * HOUR)
    assert healed is not None and 2 * HOUR < healed <= 3 * HOUR + 30 * MINUTE, (
        f"a steady hourly line, whose longest silence is an hour, was healed {healed} after the fix, not about three"
    )


async def test_a_line_too_rare_to_judge_that_fires_a_day_after_the_fix_is_not_healed(
    db_with_migrations: DatabasePool,
) -> None:
    """The review's L1: twice, five minutes apart, three days before the fix, and again a day after it. On main:
    not_healed a day after. Decided inconclusive at the first sweep, the case was never read again."""
    db = db_with_migrations
    case_id = await _case(db, opened=DEPLOY - 4 * DAY)
    await _tick(db, lines=2, first=DEPLOY - 3 * DAY, last=DEPLOY - 3 * DAY + 5 * MINUTE)
    assert await _verdict_at(db, case_id, 20 * MINUTE) == "pending", "a case too rare to judge was decided at once"
    await _tick(db, lines=1, first=DEPLOY + DAY)
    await _verdict_at(db, case_id, DAY + HOUR)
    case = await _service(db).get(case_id)
    assert case is not None
    verdicts = [e["detail"]["updates"]["healed_verdict"] for e in case["events"] if e["event"] == "verdict_recorded"]
    assert verdicts == ["not_healed"], f"the line fired a day after the fix, and the case read {verdicts}"


async def test_a_moved_business_hours_line_is_not_healed_on_its_new_id_s_short_silences(
    db_with_migrations: DatabasePool,
) -> None:
    """The second review's gap, through the sweep: every ten minutes from 08:00 to 17:00 for three days; this morning
    at 10:00 a rule gave the line another id, and the case followed it. The earlier id went fifteen hours unseen each
    night, the new one never more than ten minutes, and the two ids' sightings meet. The fix at 17:05; the line fires
    again at 08:00."""
    db = db_with_migrations
    moved_line = f"{LINE} for tenant acme"
    moved = normalize_line(moved_line)
    lines = [
        at
        for day in range(3)
        for at in _bursts(DEPLOY - (2 - day) * DAY - 9 * HOUR - 5 * MINUTE, DAY, 9 * HOUR, 10 * MINUTE, 1)
    ]
    move = DEPLOY - 7 * HOUR - 5 * MINUTE
    by_tick: dict[tuple[str, int], list[datetime]] = {}
    for at in lines:
        template = TEMPLATE if at < move else moved
        by_tick.setdefault((template, int((at - (DEPLOY - 30 * DAY)) / HOUR)), []).append(at)
    for (template, _), seen in sorted(by_tick.items(), key=lambda item: item[1][0]):
        await LogSignaturesRepository(db).record_window(
            [
                LogCluster(
                    signature_id=signature_id(template),
                    template=template,
                    count=len(seen),
                    first_seen=seen[0],
                    last_seen=seen[-1],
                )
            ],
            repo=REPO,
            observed_at=seen[0],
        )
    service = _service(db)
    case = await service.open_case(
        repo=REPO,
        origin="watcher",
        title="Order export fails",
        signature=TEMPLATE,
        signature_id=signature_id(TEMPLATE),
        signature_source="evidence",
        tracker=TrackerRef("linear", "ENG-1", "https://linear.test/ENG-1"),
        at=DEPLOY - 3 * DAY,
    )
    case_id = str(case["id"])
    await service.rekey_signature(case_id, signature_id=signature_id(moved), signature=moved, at=move)
    await service.record_merge(case_id, merge_sha="m-1", resolution_path=ResolutionPath.EMBRY0, at=DEPLOY - HOUR)
    await service.record_deploy(case_id, sha="d-1", marker_at=DEPLOY)
    healed = await _first_healed(db, case_id, 15 * HOUR - 5 * MINUTE)
    assert healed is None, (
        f"healed {healed} after the fix on the moved id's short silences; the line fires again 14 h 55 after it"
    )


# ---- only the silences the ticks read, and only recent ones ------------------------------------------------------

LOOKBACK = 6 * HOUR


def watcher_reads(db: DatabasePool) -> Any:
    """A stand-in for the watcher holding only what its reads before a write use (``_read_time``, ``_held_fixes``):
    its runs, its cases, and its memory, for a closed case's own samples (``_closed_kept_by_its_samples``, #833)."""
    watcher = SimpleNamespace(
        _runs=WatcherRunsRepository(db),
        _cases=HealingCasesRepository(db),
        _repo=REPO,
        _signatures=LogSignaturesRepository(db),
    )
    kept_by_samples = getattr(WatcherService, "_closed_kept_by_its_samples", None)
    if kept_by_samples is not None:
        watcher._closed_kept_by_its_samples = MethodType(kept_by_samples, watcher)
    return watcher


async def held_fixes_of(watcher: Any, clusters: list[LogCluster], now: datetime) -> Any:
    """``WatcherService._held_fixes`` on the stand-in, which must read them: a read that fails passes no fix, and
    every silence would stay whole, which reads exactly like a tree with no cut."""
    with capture_logs() as logs:
        clock = (now,) if "now" in inspect.signature(WatcherService._held_fixes).parameters else ()
        held = await WatcherService._held_fixes(watcher, clusters, (), *clock)
    failed = [each for each in logs if each.get("event") == "watcher_held_fixes_unreadable"]
    assert not failed, f"the stand-in could not read the held fixes: {failed}"
    return held


async def _watcher_read(
    db: DatabasePool, start: datetime, end: datetime, recorded_from: datetime, clusters: list[LogCluster]
) -> dict[str, Any]:
    """What the watcher's own reads pass to the store for a window: its read time (``WatcherService._read_time``)
    and its lines' held fixes (``_held_fixes``), as the tree has them. On the tree before #838's fourth round, where
    the read time began (``_read_since``); before its second, nothing."""
    watcher = watcher_reads(db)
    params = inspect.signature(LogSignaturesRepository.record_window).parameters
    held: dict[str, Any] = {}
    if "held_fixes" in params:
        held["held_fixes"] = await held_fixes_of(watcher, clusters, end)
    if "read_time" in params:
        return {"read_time": await WatcherService._read_time(watcher, start, end, recorded_from), **held}  # type: ignore[arg-type]
    if "read_since" in params:
        return {"read_since": await WatcherService._read_since(watcher, start, recorded_from)}  # type: ignore[attr-defined]
    return {}


async def _watched(
    db: DatabasePool,
    lines: list[datetime],
    ticks: list[datetime],
    *,
    cut: Callable[[datetime, datetime], datetime | None] | None = None,
    busy: bool = False,
    analysed_end: datetime | None = None,
) -> datetime | None:
    """The line as a watcher ticking at ``ticks`` records it. A tick reads from where the last analysed window ended,
    at most the look-back back. ``cut``: where Loki cut a window at the line cap, if it did; the line's sightings
    before it are not fetched. A tick that holds lines writes the line's, with the read time the watcher passes, and
    claims its window from the cut; one that holds none is quiet and reads its window without moving the next one's
    start, unless the stack is ``busy`` (other lines in every window). ``analysed_end`` carries a watcher on from
    an earlier call; returns where its last analysed window ended."""
    runs = WatcherRunsRepository(db)
    for tick in ticks:
        start = tick - LOOKBACK if analysed_end is None or analysed_end < tick - LOOKBACK else analysed_end
        cut_at = cut(start, tick) if cut is not None else None
        recorded_from = start if cut_at is None else max(cut_at, start)
        seen = [at for at in lines if recorded_from <= at < tick]
        if not seen and not busy and cut_at is None:
            await runs.create(window_start=start, window_end=tick, action="skipped_quiet", log_lines=0, repo=REPO)
            continue
        if seen:
            clusters = [
                LogCluster(
                    signature_id=signature_id(TEMPLATE),
                    template=TEMPLATE,
                    count=len(seen),
                    first_seen=seen[0],
                    last_seen=seen[-1],
                )
            ]
            await LogSignaturesRepository(db).record_window(
                clusters, repo=REPO, observed_at=start, **await _watcher_read(db, start, tick, recorded_from, clusters)
            )
        await runs.create(
            window_start=start,
            window_end=tick,
            action="no_change",
            log_lines=200 if cut_at is not None else max(len(seen), 8),
            repo=REPO,
            recorded_from=recorded_from,
            recorded_to=tick - 2 * MINUTE,
        )
        analysed_end = tick
    return analysed_end


def _hourly(hours: int, *, ending: datetime) -> list[datetime]:
    return [ending - k * HOUR for k in range(hours - 1, -1, -1)]


@pytest.mark.parametrize("outage", [12 * HOUR, 60 * HOUR], ids=["12h", "60h"])
async def test_a_loud_line_after_the_watcher_was_down_is_judged_like_a_loud_line(
    db_with_migrations: DatabasePool, outage: timedelta
) -> None:
    """The second review's O1, its first two rows: hourly for three days, the watcher down for ``outage`` while the
    line went on, hourly for ten more days, then a fix that works. Round 1 kept the outage as the line's silence and
    read the case inconclusive; main healed it after about four hours."""
    db = db_with_migrations
    case_id = await _case(db, opened=DEPLOY - 20 * DAY)
    lines = _hourly(72 + int(outage / HOUR) + 240, ending=DEPLOY - 5 * MINUTE)
    down_until = DEPLOY - 240 * HOUR
    ticks = [
        at for at in _hourly(72 + int(outage / HOUR) + 241, ending=DEPLOY) if not down_until - outage < at <= down_until
    ]
    await _watched(db, lines, ticks)
    healed = await _first_healed(db, case_id, 4 * HOUR + MINUTE)
    assert healed is not None, f"a line loud for ten days after a {outage} outage was not healed within four hours"


@pytest.mark.parametrize("outage", [12 * HOUR, 60 * HOUR], ids=["12h", "60h"])
async def test_a_silence_across_an_outage_counts_only_the_look_back_a_tick_read(
    db_with_migrations: DatabasePool, outage: timedelta
) -> None:
    """O1 as the probe writes it: the line too was silent through the outage. The first tick back read the last six
    hours, in which the line was silent: that much is its own, and no more."""
    db = db_with_migrations
    case_id = await _case(db, opened=DEPLOY - 20 * DAY)
    after = _hourly(240, ending=DEPLOY - 5 * MINUTE)
    lines = _hourly(72, ending=after[0] - outage) + after
    ticks = [
        at for at in _hourly(72 + int(outage / HOUR) + 241, ending=DEPLOY) if not after[0] - outage < at <= after[0]
    ]
    await _watched(db, lines, ticks)
    healed = await _first_healed(db, case_id, 3 * LOOKBACK + 31 * MINUTE)
    assert healed is not None, (
        f"a line silent through a {outage} outage was not healed within three times the look-back"
    )


@pytest.mark.parametrize(
    ("since", "healed_within"),
    [
        pytest.param(10 * DAY, None, id="regressed-10d-before"),
        pytest.param(31 * DAY, 4 * HOUR, id="regressed-31d-before"),
    ],
)
async def test_a_silence_while_an_earlier_fix_held_counts_until_it_ages_out(
    db_with_migrations: DatabasePool, since: timedelta, healed_within: timedelta | None
) -> None:
    """O1's third row: hourly for three days, unseen four days while an earlier fix held (the watcher reading all
    along), back hourly for ``since``, then a fix that works. The four days are the line's silence as far as anyone
    can tell, so for a period after them a later fix is too rare to judge; two periods on, the line is judged by the
    silences it shows since."""
    db = db_with_migrations
    case_id = await _case(db, opened=DEPLOY - since - 8 * DAY)
    after = _hourly(int(since / HOUR), ending=DEPLOY - 5 * MINUTE)
    lines = _hourly(72, ending=after[0] - 4 * DAY) + after
    ticks = _hourly(int(since / HOUR) + 96 + 72 + 1, ending=DEPLOY)
    await _watched(db, lines, ticks)
    if healed_within is not None:
        healed = await _first_healed(db, case_id, healed_within + MINUTE)
        assert healed is not None, (
            f"a line loud for {since} since an earlier fix held was not healed within {healed_within}"
        )
        return
    for after_fix in (4 * HOUR, DAY, 3 * DAY, 6 * DAY + 23 * HOUR):
        verdict = await _verdict_at(db, case_id, after_fix)
        assert verdict == "pending", f"{after_fix} after the fix, four days unseen {since} before it read {verdict!r}"
    verdict = await _verdict_at(db, case_id, 7 * DAY + HOUR)
    assert verdict == "inconclusive", f"four days unseen {since} before the fix read {verdict!r} after the week"


@pytest.mark.parametrize("watched", [False, True], ids=["watcher-down", "quiet-ticks-read-it"])
async def test_a_tick_keeps_a_silence_only_over_time_the_stack_s_ticks_read(
    db_with_migrations: DatabasePool, watched: bool
) -> None:
    """A real tick. The line was last written sixty hours ago. Down: no tick read the stack since, and this one is
    clamped to the look-back, so the line showed five and a half hours of silence in it. Watched: quiet ticks read
    every hour of the sixty, so all of them count."""
    db = db_with_migrations
    now = datetime.now(UTC)
    last = now - 60 * HOUR
    runs = WatcherRunsRepository(db)
    await runs.create(
        window_start=last - HOUR,
        window_end=last + 5 * MINUTE,
        action="no_change",
        log_lines=8,
        repo=REPO,
        recorded_from=last - HOUR,
        recorded_to=last + 3 * MINUTE,
    )
    await _tick(db, lines=3, first=last - 10 * MINUTE, last=last)
    if watched:
        for hour in range(1, 60):
            tick = last + 5 * MINUTE + hour * HOUR
            await runs.create(
                window_start=max(last + 5 * MINUTE, tick - LOOKBACK),
                window_end=tick,
                action="skipped_quiet",
                log_lines=0,
                repo=REPO,
            )
    svc, _, _ = build_watcher(db, repo=REPO, deliverables=["NO_ISSUE\nRATIONALE: known"])
    svc._fetch_log_entries = AsyncMock(  # type: ignore[method-assign]
        return_value=_as_entries([LINE] * 4, base=now - 30 * MINUTE)
    )
    await svc.run_once()
    row = await LogSignaturesRepository(db).get(signature_id(TEMPLATE), repo=REPO)
    assert row is not None and row.ticks_seen == 2, f"the tick did not write the line: {row}"
    kept = row.longest_silence
    if watched:
        assert kept is not None and kept >= 59 * HOUR, f"sixty hours quiet ticks read were kept as {kept}"
    else:
        # The six minutes the last run claimed after the sighting, and the five and a half hours of this window
        # before the line: the read time; the 54 hours between are not.
        assert kept is not None and 5 * HOUR + 35 * MINUTE <= kept <= 5 * HOUR + 36 * MINUTE, (
            f"sixty hours no tick read were kept as the line's, or this window's own read time was not: {kept}"
        )


async def test_a_tick_loki_cut_keeps_the_read_time_but_not_the_cut(db_with_migrations: DatabasePool) -> None:
    """A real tick whose window holds more lines than the cap: Loki returned the newest, from twenty minutes ago, and
    the line may have fired unseen before them. The line was last written three hours ago, and quiet ticks read the
    two hours after it: those count, with the margin each claim leaves (2 h 08); the 32 minutes before the cut that
    no tick read do not (2 h 40 between the sightings)."""
    db = db_with_migrations
    now = datetime.now(UTC)
    last = now - 3 * HOUR
    runs = WatcherRunsRepository(db)
    await runs.create(
        window_start=last - HOUR,
        window_end=last + 5 * MINUTE,
        action="no_change",
        log_lines=8,
        repo=REPO,
        recorded_from=last - HOUR,
        recorded_to=last + 3 * MINUTE,
    )
    await _tick(db, lines=3, first=last - 10 * MINUTE, last=last)
    for hour in (1, 2):
        await runs.create(
            window_start=last + 5 * MINUTE,
            window_end=last + 5 * MINUTE + hour * HOUR,
            action="skipped_quiet",
            log_lines=0,
            repo=REPO,
        )
    svc, _, _ = build_watcher(db, repo=REPO, deliverables=["NO_ISSUE\nRATIONALE: known"], watcher_max_log_lines=4)
    svc._fetch_log_entries = AsyncMock(  # type: ignore[method-assign]
        return_value=_as_entries([LINE] * 4, base=now - 20 * MINUTE)
    )
    await svc.run_once()
    row = await LogSignaturesRepository(db).get(signature_id(TEMPLATE), repo=REPO)
    assert row is not None and row.ticks_seen == 2, f"the tick did not write the line: {row}"
    assert row.longest_silence == 2 * HOUR + 8 * MINUTE, (
        f"the line's silence around the part of the window Loki never returned was kept as {row.longest_silence}"
    )


def _hour_of_day(at: datetime) -> int:
    """The hour of the business-hours tests' clock, on which DEPLOY - 9 h 5 min is 08:00."""
    return int(((at - (DEPLOY - 9 * HOUR - 5 * MINUTE)) % DAY) / HOUR + 8) % 24


def _cut_by_day(start: datetime, end: datetime) -> datetime | None:
    """A stack that logs more matching lines than the cap each hour from 08:00 to 17:00: Loki returns the newest
    twenty minutes of those windows."""
    return end - 20 * MINUTE if 8 <= _hour_of_day(end - timedelta(microseconds=1)) < 17 else None


def _cut_at_eight(start: datetime, end: datetime) -> datetime | None:
    """Only the 08:00 to 09:00 window is cut (a morning batch)."""
    return end - 20 * MINUTE if _hour_of_day(end - timedelta(microseconds=1)) == 8 else None


@pytest.mark.parametrize("cut", [_cut_by_day, _cut_at_eight], ids=["busy-by-day", "morning-batch"])
async def test_a_business_hours_line_whose_morning_window_is_cut_waits_out_its_night(
    db_with_migrations: DatabasePool, cut: Callable[[datetime, datetime], datetime | None]
) -> None:
    """The third review's C1: every ten minutes from 08:00 to 17:00 for three days, on a stack busy enough by day that
    Loki cuts the morning window at the line cap; every night read whole. The fix at 17:05 does nothing, and the line
    is back at 08:00. Round 3 counted only the read stretch after the morning's cut, ten minutes, and read the case
    healed at +6 h 30; the read time is summed between the sightings, so the night still counts."""
    db = db_with_migrations
    case_id = await _case(db, opened=DEPLOY - 3 * DAY)
    first = DEPLOY - 2 * DAY - 9 * HOUR - 5 * MINUTE
    lines = _bursts(first, DAY, 9 * HOUR, 10 * MINUTE, 3)
    ticks = [first - 8 * HOUR + k * HOUR for k in range(1, 3 * 24 + 1)]
    await _watched(
        db, [at for at in lines if at <= DEPLOY], [tick for tick in ticks if tick <= DEPLOY], cut=cut, busy=True
    )
    healed = await _first_healed(db, case_id, 15 * HOUR - 5 * MINUTE)
    assert healed is None, (
        f"healed {healed} after the fix on the read stretch after a cut; the line is back at +14 h 55"
    )


async def test_a_moved_case_whose_ids_were_each_written_once_counts_the_gap_between_them(
    db_with_migrations: DatabasePool,
) -> None:
    """The third review's E1: the earlier id seen in one tick, the live id in one tick 14 h 50 later, the fix five
    minutes after. Neither row was ever updated; the gap between the ids is the only silence known, and a new row
    must keep one (none) for it to count: the case waits three times it."""
    db = db_with_migrations
    moved = normalize_line(f"{LINE} for tenant acme")
    start = DEPLOY - 15 * HOUR - 15 * MINUTE
    for template, at in ((TEMPLATE, start), (moved, start + 15 * HOUR)):
        await LogSignaturesRepository(db).record_window(
            [
                LogCluster(
                    signature_id=signature_id(template),
                    template=template,
                    count=5,
                    first_seen=at,
                    last_seen=at + 10 * MINUTE,
                )
            ],
            repo=REPO,
            observed_at=at,
        )
    service = _service(db)
    case = await service.open_case(
        repo=REPO,
        origin="watcher",
        title="Order export fails",
        signature=TEMPLATE,
        signature_id=signature_id(TEMPLATE),
        signature_source="evidence",
        tracker=TrackerRef("linear", "ENG-1", "https://linear.test/ENG-1"),
        at=start,
    )
    case_id = str(case["id"])
    await service.rekey_signature(case_id, signature_id=signature_id(moved), signature=moved, at=start + 14 * HOUR)
    await service.record_merge(case_id, merge_sha="m-1", resolution_path=ResolutionPath.EMBRY0, at=DEPLOY - HOUR)
    await service.record_deploy(case_id, sha="d-1", marker_at=DEPLOY)
    verdict = await _verdict_at(db, case_id, DAY)
    assert verdict == "pending", f"a day after the fix, a moved case whose ids were 14 h 50 apart read {verdict!r}"


async def test_a_row_older_than_the_columns_reports_no_silence(db_with_migrations: DatabasePool) -> None:
    """The third review's E2: a row that keeps no silence (written before the columns) says so in the verdict's
    evidence, not that the line never went unseen."""
    db = db_with_migrations
    for hour in range(24):
        await _tick(db, lines=3, first=DEPLOY - 30 * HOUR + hour * HOUR, last=DEPLOY - 30 * HOUR + hour * HOUR + MINUTE)
    await db.execute("UPDATE log_signatures SET longest_silence = NULL, longest_silence_before = NULL")
    case_id = await _case(db, opened=DEPLOY - 31 * HOUR)
    await _verdict_at(db, case_id, 7 * DAY + HOUR)
    case = await _service(db).get(case_id)
    assert case is not None
    [event] = [e for e in case["events"] if e["event"] == "verdict_recorded"]
    evidence = event["detail"]["updates"]["verdict_evidence"]
    assert "longest_silence_s" in evidence and evidence["longest_silence_s"] is None, (
        f"a row that keeps no silence reported one: {evidence.get('longest_silence_s', 'no field')!r}"
    )


@pytest.mark.parametrize("kind", ["watcher-stopped", "lines-lost"])
async def test_a_case_too_rare_to_judge_with_no_recorded_time_is_inconclusive_after_the_week(
    db_with_migrations: DatabasePool, kind: str
) -> None:
    """The third review's E3: too rare to judge, and the watcher recorded no time after the deploy (it stopped, or a
    run a day in lost its lines). The week is counted on the clock, not on recorded time: inconclusive at 7 d + 1 h."""
    from embry0.storage.repositories.watcher_runs import RecordedTime

    db = db_with_migrations
    case_id = await _case(db, opened=DEPLOY - 4 * DAY)
    await _tick(db, lines=2, first=DEPLOY - 3 * DAY, last=DEPLOY - 3 * DAY + 5 * MINUTE)

    async def spans(*, repo: str, since: datetime, until: datetime) -> RecordedTime:
        if kind == "watcher-stopped":
            return RecordedTime()
        return RecordedTime([(since, until)], unrecorded_until=DEPLOY + DAY)

    await ConfirmHealedSweep(
        cases_repo=HealingCasesRepository(db),
        cases_service=_service(db),
        signatures_repo=LogSignaturesRepository(db),
        config=SimpleNamespace(watcher_repo=REPO),
        commenter=AsyncMock(),
        clock=lambda: DEPLOY + 7 * DAY + HOUR,
        recorded_spans=spans,
    ).run_once()
    case = await _service(db).get(case_id)
    assert case is not None and case["healed_verdict"] == "inconclusive", (
        f"a case too rare to judge, with no recorded time after its deploy, read {case and case['healed_verdict']!r} "
        "a week and an hour after it"
    )


# ---- an earlier fix that held -------------------------------------------------------------------------------------


async def _open(
    db: DatabasePool,
    *,
    opened: datetime,
    deployed: datetime,
    key: str,
    parent: str | None = None,
    sid: str | None = None,
) -> str:
    service = _service(db)
    case = await service.open_case(
        repo=REPO,
        origin="watcher",
        title="Order export fails",
        signature=TEMPLATE,
        signature_id=sid or signature_id(TEMPLATE),
        signature_source="evidence",
        tracker=TrackerRef("linear", key, f"https://linear.test/{key}"),
        parent_case_id=parent,
        at=opened,
    )
    case_id = str(case["id"])
    await service.record_merge(case_id, merge_sha=f"m-{key}", resolution_path=ResolutionPath.EMBRY0, at=deployed - HOUR)
    await service.record_deploy(case_id, sha=f"d-{key}", marker_at=deployed)
    return case_id


async def _verdict_of(db: DatabasePool, case_id: str, *, at: datetime) -> str:
    """Sweep once at ``at``; the case's last recorded verdict then (a ``not_healed`` case is reopened at once)."""
    await ConfirmHealedSweep(
        cases_repo=HealingCasesRepository(db),
        cases_service=_service(db),
        signatures_repo=LogSignaturesRepository(db),
        config=SimpleNamespace(watcher_repo=REPO),
        commenter=AsyncMock(),
        clock=lambda: at,
    ).run_once()
    case = await _service(db).get(case_id)
    assert case is not None
    verdicts = [e["detail"]["updates"]["healed_verdict"] for e in case["events"] if e["event"] == "verdict_recorded"]
    # The ledger stamps a verdict with the wall clock, weeks after this sweep's own: stamp it with the sweep's, as a
    # sweep running at that time would have.
    await db.execute(
        "UPDATE healing_cases SET verdict_checked_at = $2 WHERE id = $1 AND verdict_checked_at IS NOT NULL", case_id, at
    )
    return str(verdicts[-1]) if verdicts else str(case["healed_verdict"])


def _main_window(lines: list[datetime]) -> timedelta:
    """The window main sizes for these lines, one per tick: three of them at their rate up to the deploy."""
    rate = len(lines) / ((DEPLOY - min(lines)) / HOUR)
    return max(timedelta(hours=3 / rate), 15 * MINUTE)


async def _first_verdict(
    db: DatabasePool, case_id: str, *, deployed: datetime, until: timedelta
) -> tuple[str, timedelta]:
    """Sweep every half hour after ``deployed`` until the case is decided, or ``until``."""
    after = timedelta(minutes=30)
    while True:
        verdict = await _verdict_of(db, case_id, at=deployed + after)
        if verdict != "pending" or after >= until:
            return verdict, after
        after += timedelta(minutes=30)


@pytest.mark.parametrize(
    ("regressed", "busy"),
    [(10 * DAY, False), (2 * DAY, False), (2 * DAY, True)],
    ids=["regressed-10d-before", "regressed-2d-before", "regressed-2d-before-busy-stack"],
)
async def test_a_re_fix_after_an_earlier_fix_held_is_judged_like_a_loud_line(
    db_with_migrations: DatabasePool, regressed: timedelta, busy: bool
) -> None:
    """O1's held-fix row, and the third review's re-fix within days of the regression: hourly for three days, a fix
    that holds (it reads healed, the line away four days), the line back hourly for ``regressed``, then a fix that
    works. The four days are the earlier fix holding, not the line's rhythm: like main, the re-fix heals within
    about four hours. Round 4 kept them, and read the re-fix too rare to judge. On a busy stack (the fourth review's
    S3) every tick claims its window, the held days included."""
    db = db_with_migrations
    held_deploy = DEPLOY - regressed - 4 * DAY
    before = _hourly(72, ending=held_deploy - 5 * MINUTE)
    back = _hourly(int(regressed / HOUR), ending=DEPLOY - 5 * MINUTE)
    ticks = _hourly(int((DEPLOY - before[0]) / HOUR) + 2, ending=DEPLOY)
    earlier = await _open(db, opened=before[0], deployed=held_deploy, key="ENG-1")
    end = await _watched(db, before, [tick for tick in ticks if tick <= held_deploy + 4 * HOUR], busy=busy)
    assert await _verdict_of(db, earlier, at=held_deploy + 4 * HOUR) == "healed", "the fixture: the earlier fix held"
    await _service(db).close(earlier, at=held_deploy + 5 * HOUR)
    later = await _open(db, opened=back[0], deployed=DEPLOY, key="ENG-2", parent=earlier)
    await _watched(db, back, [tick for tick in ticks if tick > held_deploy + 4 * HOUR], analysed_end=end, busy=busy)
    like_main = _main_window(before + back)
    verdict, after = await _first_verdict(db, later, deployed=DEPLOY, until=like_main + 30 * MINUTE)
    assert verdict == "healed" and after <= like_main + 30 * MINUTE, (
        f"a fix of a line loud for {regressed} since an earlier fix held read {verdict!r} {after} after it; main "
        f"heals it after {like_main}"
    )


@pytest.mark.parametrize("weeks", [2, 1], ids=["a-weekend-before", "first-week-only"])
async def test_an_ineffective_friday_fix_leaves_a_weekday_line_its_weekend(
    db_with_migrations: DatabasePool, weeks: int
) -> None:
    """The third review's (a): a weekday line (every ten minutes, 08:00 to 17:00, Monday to Friday), a fix on Friday
    at 17:05 that does nothing; the line is back on Monday at 08:00. With a weekend in its history the fix is too
    rare to judge and never reads healed. With the first week only (#870), it reads healed at +45 h, but the line is
    back at +62 h 55, inside its second window: it did not hold. Either way the weekend stays the line's own, and a
    fix on the next Friday must not read healed before the line is back."""
    db = db_with_migrations
    monday = DEPLOY - 7 * DAY - 4 * DAY - 9 * HOUR - 5 * MINUTE  # 08:00 on the Monday ten days before the re-fix
    first = monday - 7 * (weeks - 1) * DAY
    days = [first + 7 * week * DAY + day * DAY for week in range(weeks + 1) for day in range(5)]
    lines = [at for day in days for at in _bursts(day, DAY, 9 * HOUR, 10 * MINUTE, 1)]
    useless = monday + 4 * DAY + 9 * HOUR + 5 * MINUTE  # Friday 17:05
    ticks = [first - 8 * HOUR + k * HOUR for k in range(1, int((DEPLOY - first) / HOUR) + 9)]
    earlier = await _open(db, opened=first, deployed=useless, key="ENG-1")
    end = await _watched(db, lines, [tick for tick in ticks if tick <= useless + 46 * HOUR])
    first_verdict = await _verdict_of(db, earlier, at=useless + 46 * HOUR)
    assert first_verdict == ("pending" if weeks > 1 else "healed"), (
        f"the fixture: with {weeks} week(s) of history the useless fix read {first_verdict!r} at +46 h"
    )
    later = await _open(db, opened=monday + 7 * DAY, deployed=DEPLOY, key="ENG-2", parent=earlier)
    await _watched(db, lines, [tick for tick in ticks if useless + 46 * HOUR < tick <= DEPLOY], analysed_end=end)
    row = await LogSignaturesRepository(db).get(signature_id(TEMPLATE), repo=REPO)
    assert row is not None and row.longest_silence is not None and row.longest_silence >= 60 * HOUR, (
        f"the weekend an ineffective fix was deployed in was cut from the line's silence: {row and row.longest_silence}"
    )
    healed = await _first_healed(db, later, 63 * HOUR - 5 * MINUTE)
    assert healed is None, f"the next Friday's fix read healed {healed} after it; the line is back on Monday"


async def test_a_fix_that_reads_healed_after_its_line_came_back_never_cuts_the_silence_later(
    db_with_migrations: DatabasePool,
) -> None:
    """The third review's (d): the line is back, and written, before the earlier fix's verdict is recorded (a late
    sweep, a link made a tick later). The silence it ended was written whole and stays whole: nothing cuts it after
    the fact, though the fix reads healed since."""
    db = db_with_migrations
    held_deploy = DEPLOY - 6 * DAY
    before = _hourly(72, ending=held_deploy - 5 * MINUTE)
    back = _hourly(24, ending=DEPLOY - DAY)
    ticks = _hourly(int((DEPLOY - DAY - before[0]) / HOUR) + 2, ending=DEPLOY - DAY + HOUR)
    earlier = await _open(db, opened=before[0], deployed=held_deploy, key="ENG-1")
    end = await _watched(db, before + back, [tick for tick in ticks if tick <= back[0] + 2 * HOUR])
    kept = (await LogSignaturesRepository(db).get(signature_id(TEMPLATE), repo=REPO)).longest_silence  # type: ignore[union-attr]
    assert kept is not None and kept >= DAY, f"the fixture: the silence was not written whole: {kept}"
    await _service(db).record_verdict(
        earlier, "healed", evidence={"window_s": 3 * 3600, "rate_basis": "episodes"}, checked_at=back[0] + 3 * HOUR
    )
    await _watched(db, before + back, [tick for tick in ticks if tick > back[0] + 2 * HOUR], analysed_end=end)
    row = await LogSignaturesRepository(db).get(signature_id(TEMPLATE), repo=REPO)
    assert row is not None and row.longest_silence == kept, (
        f"a verdict recorded after the line came back cut its silence after the fact: {kept} became "
        f"{row and row.longest_silence}"
    )


@pytest.mark.parametrize(
    ("held", "link"),
    [(True, "old-id"), (False, "old-id"), (True, "regression")],
    ids=["read-healed-before-the-line-came-back", "read-healed-after", "linked-by-its-regression"],
)
async def test_a_moved_case_s_gap_between_ids_ends_at_an_earlier_fix_that_held(
    db_with_migrations: DatabasePool, held: bool, link: str
) -> None:
    """The third review's (c) and (d): the line moved to a new id, and an earlier fix of it was deployed in the gap
    between them (the line away four days), keyed on the old id, or on another id its regression links back to (the
    case's parent). If the fix read healed before the line came back, the gap is the fix holding, and the moved
    case's fix of a line loud for two days since is judged like a loud line. If it read healed only after (linked
    late), the gap stays the line's: too rare to judge yet."""
    db = db_with_migrations
    moved = normalize_line(f"{LINE} for tenant acme")
    held_deploy = DEPLOY - 6 * DAY
    for hour in range(72):
        at = held_deploy - 5 * MINUTE - (71 - hour) * HOUR
        await _tick(db, lines=3, first=at)
    service = _service(db)
    earlier = await _open(
        db,
        opened=held_deploy - 3 * DAY,
        deployed=held_deploy,
        key="ENG-1",
        sid=signature_id(TEMPLATE) if link == "old-id" else signature_id("a line its regression links back to"),
    )
    checked = held_deploy + 4 * HOUR if held else DEPLOY - 2 * DAY + HOUR
    await service.record_verdict(
        earlier, "healed", evidence={"window_s": 3 * 3600, "rate_basis": "episodes"}, checked_at=checked
    )
    await service.close(earlier, at=checked + HOUR)
    await WatcherRunsRepository(db).create(
        window_start=held_deploy - 4 * DAY,
        window_end=held_deploy - 4 * DAY + HOUR,
        action="no_change",
        log_lines=8,
        repo=REPO,
        recorded_from=held_deploy - 4 * DAY,
        recorded_to=held_deploy - 4 * DAY + 58 * MINUTE,
    )
    for hour in range(48):
        at = DEPLOY - 5 * MINUTE - (47 - hour) * HOUR
        await LogSignaturesRepository(db).record_window(
            [LogCluster(signature_id=signature_id(moved), template=moved, count=3, first_seen=at, last_seen=at)],
            repo=REPO,
            observed_at=at,
        )
    later = await service.open_case(
        repo=REPO,
        origin="watcher",
        title="Order export fails",
        signature=TEMPLATE,
        signature_id=signature_id(TEMPLATE),
        signature_source="evidence",
        tracker=TrackerRef("linear", "ENG-2", "https://linear.test/ENG-2"),
        parent_case_id=earlier,
        at=DEPLOY - 2 * DAY,
    )
    later_id = str(later["id"])
    await service.rekey_signature(later_id, signature_id=signature_id(moved), signature=moved, at=DEPLOY - 2 * DAY)
    await service.record_merge(later_id, merge_sha="m-2", resolution_path=ResolutionPath.EMBRY0, at=DEPLOY - HOUR)
    await service.record_deploy(later_id, sha="d-2", marker_at=DEPLOY)
    like_main = _main_window(
        [held_deploy - 5 * MINUTE - k * HOUR for k in range(72)] + [DEPLOY - 5 * MINUTE - k * HOUR for k in range(48)]
    )
    verdict, after = await _first_verdict(db, later_id, deployed=DEPLOY, until=like_main + 30 * MINUTE)
    if held:
        assert verdict == "healed" and after <= like_main + 30 * MINUTE, (
            f"a moved case whose gap between ids was an earlier fix holding read {verdict!r} {after} after its fix; "
            f"main heals it after {like_main}"
        )
    else:
        assert verdict == "pending", (
            f"a fix that read healed only after the line came back cut the gap between the ids: {verdict!r} {after}"
        )


@pytest.mark.parametrize("held", [True, False], ids=["held-fix", "no-fix"])
async def test_a_tick_ends_a_silence_at_the_deploy_of_an_earlier_fix_that_held(
    db_with_migrations: DatabasePool, held: bool
) -> None:
    """A real tick. The line was written hourly for a day, last thirty hours ago, and quiet ticks read every hour since;
    a fix of it deployed half an hour after that read healed and held. The tick writes the line back: its silence is
    the half hour before the fix (its longest, the 50 minutes between ticks), not the thirty hours."""
    db = db_with_migrations
    now = datetime.now(UTC)
    last = now - 30 * HOUR
    runs = WatcherRunsRepository(db)
    await runs.create(
        window_start=last - 26 * HOUR,
        window_end=last + 5 * MINUTE,
        action="no_change",
        log_lines=8,
        repo=REPO,
        recorded_from=last - 26 * HOUR,
        recorded_to=last + 3 * MINUTE,
    )
    for hour in range(25, -1, -1):
        await _tick(db, lines=3, first=last - hour * HOUR - 10 * MINUTE, last=last - hour * HOUR)
    for hour in range(1, 30):
        tick = last + 5 * MINUTE + hour * HOUR
        await runs.create(
            window_start=max(last + 5 * MINUTE, tick - LOOKBACK),
            window_end=tick,
            action="skipped_quiet",
            log_lines=0,
            repo=REPO,
        )
    if held:
        earlier = await _open(db, opened=last - DAY, deployed=last + 30 * MINUTE, key="ENG-1")
        await _service(db).record_verdict(
            earlier, "healed", evidence={"window_s": 3 * 3600, "rate_basis": "episodes"}, checked_at=last + 4 * HOUR
        )
    svc, _, _ = build_watcher(db, repo=REPO, deliverables=["NO_ISSUE\nRATIONALE: known"])
    svc._fetch_log_entries = AsyncMock(  # type: ignore[method-assign]
        return_value=_as_entries([LINE] * 4, base=now - 30 * MINUTE)
    )
    await svc.run_once()
    row = await LogSignaturesRepository(db).get(signature_id(TEMPLATE), repo=REPO)
    assert row is not None and row.ticks_seen == 27, f"the tick did not write the line: {row}"
    if held:
        assert row.longest_silence == 50 * MINUTE, f"the hours an earlier fix held were kept: {row.longest_silence}"
    else:
        assert row.longest_silence is not None and row.longest_silence >= 29 * HOUR, (
            f"with no fix, the line's thirty hours were not kept: {row.longest_silence}"
        )


@pytest.mark.parametrize("back_after", [7 * HOUR, 5 * HOUR], ids=["twice-its-window", "inside-its-second-window"])
async def test_a_fix_holds_once_its_line_stayed_away_twice_its_window(
    db_with_migrations: DatabasePool, back_after: timedelta
) -> None:
    """``HELD_WINDOWS``, pinned at two: a steady hourly line, a fix that reads healed on its three-hour window, and the
    line back seven hours after the deploy (past twice the window: the fix held, the silence ends at its deploy) or
    five (inside the second window: it did not, the silence stays the line's)."""
    db = db_with_migrations
    held_deploy = DEPLOY - 2 * DAY
    before = _hourly(72, ending=held_deploy - 5 * MINUTE)
    back = [held_deploy + back_after + k * HOUR for k in range(3)]
    ticks = _hourly(int((back[-1] + HOUR - before[0]) / HOUR) + 1, ending=back[-1] + HOUR + 5 * MINUTE)
    earlier = await _open(db, opened=before[0], deployed=held_deploy, key="ENG-1")
    end = await _watched(db, before, [tick for tick in ticks if tick <= held_deploy + 4 * HOUR])
    assert await _verdict_of(db, earlier, at=held_deploy + 3 * HOUR + 30 * MINUTE) == "healed", "the fixture"
    await _watched(db, before + back, [tick for tick in ticks if tick > held_deploy + 4 * HOUR], analysed_end=end)
    row = await LogSignaturesRepository(db).get(signature_id(TEMPLATE), repo=REPO)
    assert row is not None and row.longest_silence is not None, "the line has no row"
    if back_after > 6 * HOUR:
        assert row.longest_silence <= 2 * HOUR, (
            f"a fix whose line stayed away twice its window did not end the silence: {row.longest_silence}"
        )
    else:
        assert row.longest_silence >= back_after - 10 * MINUTE, (
            f"a fix whose line came back inside its second window ended the silence: {row.longest_silence}"
        )


async def test_a_moved_gap_stays_whole_when_the_line_came_back_inside_the_fix_s_second_window(
    db_with_migrations: DatabasePool,
) -> None:
    """The fourth review's M1: hourly under its old id for three days; a fix keyed on it read healed on a three-hour
    window; the line back five hours after the deploy, under a new id, inside that fix's second window. The fix did
    not hold: the moved case waits three times the gap between its ids. Pins the sweep's own ``HELD_WINDOWS``."""
    db = db_with_migrations
    moved = normalize_line(f"{LINE} for tenant acme")
    held_deploy = DEPLOY - 7 * DAY
    for hour in range(71, -1, -1):
        await _tick(db, lines=3, first=held_deploy - 5 * MINUTE - hour * HOUR)
    for hour in range(int((DEPLOY - held_deploy - 5 * HOUR) / HOUR)):
        at = held_deploy + 5 * HOUR + hour * HOUR
        await LogSignaturesRepository(db).record_window(
            [LogCluster(signature_id=signature_id(moved), template=moved, count=3, first_seen=at, last_seen=at)],
            repo=REPO,
            observed_at=at,
        )
    await WatcherRunsRepository(db).create(
        window_start=held_deploy - 73 * HOUR,
        window_end=held_deploy - 72 * HOUR,
        action="no_change",
        log_lines=8,
        repo=REPO,
        recorded_from=held_deploy - 73 * HOUR,
        recorded_to=held_deploy - 72 * HOUR - 2 * MINUTE,
    )
    service = _service(db)
    earlier = await _open(db, opened=held_deploy - 3 * DAY, deployed=held_deploy, key="ENG-1")
    await service.record_verdict(
        earlier,
        "healed",
        evidence={"window_s": 3 * 3600, "rate_basis": "episodes"},
        checked_at=held_deploy + 3 * HOUR + 30 * MINUTE,
    )
    await service.close(earlier, at=held_deploy + 4 * HOUR)
    later = await _open(db, opened=held_deploy + 6 * HOUR, deployed=DEPLOY, key="ENG-2", parent=earlier)
    await service.rekey_signature(later, signature_id=signature_id(moved), signature=moved, at=held_deploy + 6 * HOUR)
    for after in (3 * HOUR + 30 * MINUTE, 4 * HOUR, 5 * HOUR):
        verdict = await _verdict_of(db, later, at=DEPLOY + after)
        assert verdict == "pending", (
            f"a moved case whose five-hour gap spans a fix that did not hold read {verdict!r} {after} after its fix"
        )
