"""Where a stack's read time begins (#838): the time its ticks read without a hole, back from a window.

A line's longest silence counts only over it (``WatcherRunsRepository.read_since``). Real Postgres: the merge is
the query's ``range_agg``. Each tick here is a row as the watcher writes it: a window that wrote its lines claims
``recorded_from`` to ``recorded_to`` (two minutes short of its end); a quiet tick claims no span and reads its whole
window, which starts where the last analysed one ended, at most the look-back behind it.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from embry0.storage.database import DatabasePool
from embry0.storage.repositories.watcher_runs import WatcherRunsRepository

pytestmark = pytest.mark.requires_postgres

REPO = "owner/repo"
T0 = datetime(2026, 11, 2, tzinfo=UTC)
HOUR = timedelta(hours=1)
DAY = timedelta(days=1)
MARGIN = timedelta(minutes=2)
SLACK = timedelta(minutes=3)
LOOKBACK = 6 * HOUR


async def _analysed(db: DatabasePool, start: datetime, end: datetime, *, repo: str = REPO, **span: datetime) -> None:
    """A tick that wrote its window's lines: it claims the window, up to its margin (from ``recorded_from`` if cut)."""
    await WatcherRunsRepository(db).create(
        window_start=start,
        window_end=end,
        action="no_change",
        log_lines=8,
        repo=repo,
        recorded_from=span.get("recorded_from", start),
        recorded_to=end - MARGIN,
    )


async def _quiet(db: DatabasePool, start: datetime, end: datetime, *, unrecorded: bool = False) -> None:
    await WatcherRunsRepository(db).create(
        window_start=start, window_end=end, action="skipped_quiet", log_lines=1, repo=REPO, lines_unrecorded=unrecorded
    )


async def _hourly(db: DatabasePool, start: datetime, hours: int, *, repo: str = REPO) -> datetime:
    """Analysed ticks an hour apart from ``start``; returns where the last one ended."""
    for hour in range(hours):
        await _analysed(db, start + hour * HOUR, start + (hour + 1) * HOUR, repo=repo)
    return start + hours * HOUR


async def _since(db: DatabasePool, at: datetime, *, horizon: datetime | None = None) -> datetime | None:
    runs = WatcherRunsRepository(db)
    assert hasattr(runs, "read_since"), "the runs say nothing of where a stack's read time begins"
    return await runs.read_since(repo=REPO, at=at, horizon=horizon or at - 30 * DAY, slack=SLACK)


async def test_ticks_that_wrote_their_windows_read_from_the_first_one(db_with_migrations: DatabasePool) -> None:
    db = db_with_migrations
    end = await _hourly(db, T0, 24)
    assert await _since(db, end) == T0, "a day of hourly ticks, each two minutes short of its end, read with a hole"


async def test_quiet_ticks_read_the_time_a_clamped_window_leaves_out(db_with_migrations: DatabasePool) -> None:
    """A night with too few lines: quiet ticks read a window that grows, then slides at the look-back; the morning's
    analysed tick is clamped to the look-back (its run says so in unanalysed_seconds), but no time went unread."""
    db = db_with_migrations
    last_end = await _hourly(db, T0, 2)
    for hour in range(1, 12):
        tick = last_end + hour * HOUR
        await _quiet(db, max(last_end, tick - LOOKBACK), tick)
    morning = last_end + 12 * HOUR
    assert await _since(db, morning - LOOKBACK) == T0, "a quiet night read as time no tick read"


async def test_no_tick_for_longer_than_the_look_back_is_a_hole(db_with_migrations: DatabasePool) -> None:
    """The watcher was down for sixty hours: its first tick back reads only the look-back."""
    db = db_with_migrations
    down = await _hourly(db, T0, 10)
    back = down + 60 * HOUR
    assert await _since(db, back - LOOKBACK) == back - LOOKBACK, "time no tick read before the window counted as read"
    await _analysed(db, back - LOOKBACK, back)
    assert await _since(db, back) == back - LOOKBACK, "the read time after an outage reached back across it"


async def test_ticks_that_errored_read_nothing(db_with_migrations: DatabasePool) -> None:
    """Loki down for a day: every tick errors and none moves the window; the first tick back is clamped."""
    db = db_with_migrations
    down = await _hourly(db, T0, 10)
    for hour in range(1, 24):
        await WatcherRunsRepository(db).create(
            window_start=max(down, down + hour * HOUR - LOOKBACK),
            window_end=down + hour * HOUR,
            action="error",
            repo=REPO,
        )
    back = down + 24 * HOUR
    assert await _since(db, back - LOOKBACK) == back - LOOKBACK, "errored ticks counted as time read"


async def test_a_window_whose_lines_could_not_be_kept_is_a_hole(db_with_migrations: DatabasePool) -> None:
    """A tick's write failed and its window moved on; and a quiet window that could not keep its sightings was the
    only one to read its oldest hour before the look-back slid past it. (Time a later tick read again and kept is
    read: a quiet window does not move the next one's start.)"""
    db = db_with_migrations
    end = await _hourly(db, T0, 3)
    await WatcherRunsRepository(db).create(
        window_start=end, window_end=end + HOUR, action="no_change", log_lines=8, repo=REPO, lines_unrecorded=True
    )
    await _analysed(db, end + HOUR, end + 2 * HOUR)
    assert await _since(db, end + 2 * HOUR) == end + HOUR, "a window whose lines were never written counted as read"
    back = end + 2 * HOUR + 30 * HOUR
    await _quiet(db, back - LOOKBACK, back, unrecorded=True)
    since = await _since(db, back + HOUR - LOOKBACK)
    assert since == back + HOUR - LOOKBACK, (
        f"read time reached back across the oldest hour of a quiet window that lost its lines: {since}"
    )


async def test_a_window_loki_cut_is_read_only_from_the_cut(db_with_migrations: DatabasePool) -> None:
    db = db_with_migrations
    end = await _hourly(db, T0, 3)
    cut = end + 40 * timedelta(minutes=1)
    await _analysed(db, end, end + HOUR, recorded_from=cut)
    assert await _since(db, end + HOUR) == cut, "the part of a window Loki never returned counted as read"


async def test_the_margin_a_tick_leaves_is_no_hole_but_a_longer_gap_is(db_with_migrations: DatabasePool) -> None:
    db = db_with_migrations
    end = await _hourly(db, T0, 3)
    later = end + 5 * timedelta(minutes=1)
    await _analysed(db, later, later + HOUR)
    assert await _since(db, later + HOUR) == later, "a five-minute gap between two ticks' read time was no hole"


async def test_another_stack_s_ticks_are_not_this_one_s_read_time(db_with_migrations: DatabasePool) -> None:
    db = db_with_migrations
    await _hourly(db, T0, 10, repo="owner/other")
    end = await _hourly(db, T0 + 8 * HOUR, 2)
    assert await _since(db, end) == T0 + 8 * HOUR, "another stack's ticks filled this one's hole"


async def test_read_time_from_before_the_horizon_is_none(db_with_migrations: DatabasePool) -> None:
    db = db_with_migrations
    end = await _hourly(db, T0, 24)
    assert await _since(db, end, horizon=T0 + 2 * HOUR) is None, (
        "read time with no hole as far back as the horizon did not say so"
    )


async def test_no_tick_at_all_reads_from_the_window(db_with_migrations: DatabasePool) -> None:
    assert await _since(db_with_migrations, T0) == T0, "a stack no tick ever read had read time"
