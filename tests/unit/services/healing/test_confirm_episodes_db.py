"""The episode rate through the sweep, on Postgres (#838).

Each history is written the way the watcher writes it, one ``record_window``
per tick, and the case is swept at fixed times after its deploy. Every row of
the spec's table is here (``docs/superpowers/specs/2026-12-15-confirm-healed-
and-learned-ids-design.md``, section 2), with what ``main`` (a36a4fef1) gave
for it in each docstring. The pure half is ``test_confirm_episodes.py``.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from embry0.services.healing.confirm_sweep import ConfirmHealedSweep
from embry0.services.healing.lifecycle import ResolutionPath
from embry0.services.healing.service import HealingCaseService, TrackerRef
from embry0.services.log_signatures import LogCluster, normalize_line, signature_id
from embry0.storage.database import DatabasePool
from embry0.storage.repositories.healing_cases import HealingCasesRepository
from embry0.storage.repositories.log_signatures import LogSignaturesRepository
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
