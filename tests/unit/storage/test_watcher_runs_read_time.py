"""The time a stack's ticks read (#838): a line's silence counts only over it, summed between two sightings.

``WatcherRunsRepository.read_spans`` merges it. Real Postgres: the merge is the query's ``range_agg``. Each tick here
is a row as the watcher writes it: a window that wrote its lines claims ``recorded_from`` to ``recorded_to`` (two
minutes short of its end); a quiet tick claims no span and reads its whole window, which starts where the last
analysed one ended, at most the look-back behind it.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from embry0.services.watcher import WatcherService
from embry0.storage.database import DatabasePool
from embry0.storage.repositories.watcher_runs import WatcherRunsRepository

pytestmark = pytest.mark.requires_postgres

REPO = "owner/repo"
T0 = datetime(2026, 11, 2, tzinfo=UTC)
HOUR = timedelta(hours=1)
DAY = timedelta(days=1)
MINUTE = timedelta(minutes=1)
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
        recorded_to=span.get("recorded_to", end - MARGIN),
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


async def _spans(db: DatabasePool, *, since: datetime | None = None) -> list[tuple[datetime, datetime]]:
    runs = WatcherRunsRepository(db)
    assert hasattr(runs, "read_spans"), "the runs say nothing of which time a stack's ticks read"
    return await runs.read_spans(repo=REPO, since=since or T0 - 30 * DAY, slack=SLACK)


async def test_ticks_that_wrote_their_windows_read_one_stretch(db_with_migrations: DatabasePool) -> None:
    db = db_with_migrations
    end = await _hourly(db, T0, 24)
    assert await _spans(db) == [(T0, end - MARGIN + SLACK)], (
        "a day of hourly ticks, each two minutes short of its end, read with a hole"
    )


async def test_quiet_ticks_read_the_time_a_clamped_window_leaves_out(db_with_migrations: DatabasePool) -> None:
    """A night with too few lines: quiet ticks read a window that grows, then slides at the look-back; the morning's
    analysed tick is clamped to the look-back (its run says so in unanalysed_seconds), but no time went unread."""
    db = db_with_migrations
    last_end = await _hourly(db, T0, 2)
    for hour in range(1, 12):
        tick = last_end + hour * HOUR
        await _quiet(db, max(last_end, tick - LOOKBACK), tick)
    morning = last_end + 12 * HOUR
    await _analysed(db, morning - LOOKBACK, morning)
    assert await _spans(db) == [(T0, morning - MARGIN + SLACK)], "a quiet night read as time no tick read"


async def test_no_tick_for_longer_than_the_look_back_is_a_hole(db_with_migrations: DatabasePool) -> None:
    """The watcher was down for sixty hours: its first tick back reads only the look-back."""
    db = db_with_migrations
    down = await _hourly(db, T0, 10)
    back = down + 60 * HOUR
    await _analysed(db, back - LOOKBACK, back)
    assert await _spans(db) == [(T0, down - MARGIN + SLACK), (back - LOOKBACK, back - MARGIN + SLACK)], (
        "time no tick read counted as read"
    )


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
    await _analysed(db, back - LOOKBACK, back)
    assert await _spans(db) == [(T0, down - MARGIN + SLACK), (back - LOOKBACK, back - MARGIN + SLACK)], (
        "errored ticks counted as time read"
    )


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
    back = end + 2 * HOUR + 30 * HOUR
    await _quiet(db, back - LOOKBACK, back, unrecorded=True)
    await _quiet(db, back + HOUR - LOOKBACK, back + HOUR)
    assert await _spans(db) == [
        (T0, end - MARGIN + SLACK),
        (end + HOUR, end + 2 * HOUR - MARGIN + SLACK),
        (back + HOUR - LOOKBACK, back + HOUR + SLACK),
    ], "a window whose lines were never kept counted as read"


async def test_a_window_loki_cut_is_read_only_from_the_cut(db_with_migrations: DatabasePool) -> None:
    db = db_with_migrations
    end = await _hourly(db, T0, 3)
    cut = end + 40 * MINUTE
    await _analysed(db, end, end + HOUR, recorded_from=cut)
    assert await _spans(db) == [(T0, end - MARGIN + SLACK), (cut, end + HOUR - MARGIN + SLACK)], (
        "the part of a window Loki never returned counted as read"
    )


async def test_the_slack_closes_a_gap_of_its_length_and_no_more(db_with_migrations: DatabasePool) -> None:
    db = db_with_migrations
    end = T0 + HOUR - MARGIN
    await _analysed(db, T0, T0 + HOUR)
    await _analysed(db, end + SLACK, end + SLACK + HOUR, recorded_to=end + SLACK + HOUR)
    late = end + 2 * SLACK + HOUR + timedelta(microseconds=1)
    await _analysed(db, late, late + HOUR, recorded_to=late + HOUR)
    assert await _spans(db) == [(T0, end + 2 * SLACK + HOUR), (late, late + HOUR + SLACK)], (
        "a gap of the slack was a hole, or one a microsecond longer was not"
    )


async def test_another_stack_s_ticks_are_not_this_one_s_read_time(db_with_migrations: DatabasePool) -> None:
    db = db_with_migrations
    await _hourly(db, T0, 10, repo="owner/other")
    end = await _hourly(db, T0 + 8 * HOUR, 2)
    assert await _spans(db) == [(T0 + 8 * HOUR, end - MARGIN + SLACK)], "another stack's ticks filled this one's hole"


async def test_read_time_is_cut_at_since(db_with_migrations: DatabasePool) -> None:
    db = db_with_migrations
    end = await _hourly(db, T0, 24)
    assert await _spans(db, since=T0 + 2 * HOUR + 30 * MINUTE) == [
        (T0 + 2 * HOUR + 30 * MINUTE, end - MARGIN + SLACK)
    ], "read time before since was returned"


async def test_no_tick_at_all_read_nothing(db_with_migrations: DatabasePool) -> None:
    assert await _spans(db_with_migrations) == [], "a stack no tick ever read had read time"


async def test_the_watcher_s_slack_is_three_minutes(db_with_migrations: DatabasePool) -> None:
    """The watcher's own slack, through its read: two ticks' claims exactly three minutes apart are one stretch, and
    a microsecond more is a hole. Twice the margin, or one minute, fails one of the two."""
    db = db_with_migrations
    await _analysed(db, T0, T0 + HOUR, recorded_to=T0 + HOUR)
    joined = T0 + HOUR + 3 * MINUTE
    await _analysed(db, joined, joined + HOUR, recorded_to=joined + HOUR)
    apart = joined + HOUR + 3 * MINUTE + timedelta(microseconds=1)
    await _analysed(db, apart, apart + HOUR, recorded_to=apart + HOUR)
    method = getattr(WatcherService, "_read_time", None)
    assert method is not None, "the watcher does not say which time a line's silence counts over"
    read = await method(
        SimpleNamespace(_runs=WatcherRunsRepository(db), _repo=REPO), apart + HOUR, apart + 2 * HOUR, apart + HOUR
    )
    assert read is not None and [start for start, _ in read][:2] == [T0, apart], (
        f"the watcher's slack is not three minutes: {read}"
    )


async def test_a_quiet_window_written_before_since_is_not_read(db_with_migrations: DatabasePool) -> None:
    """The read is bounded on the runs' (repo, created_at) index: a quiet tick's row written before ``since`` is not
    scanned, whatever its window says. (The runs are never pruned.)"""
    db = db_with_migrations
    await _quiet(db, T0, T0 + HOUR)
    await db.execute("UPDATE watcher_runs SET created_at = $1", T0 - 40 * DAY)
    assert await _spans(db) == [], "a quiet tick's row written before since was read"
