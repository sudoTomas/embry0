"""A line's longest silence in the signature memory (#838): counted over time the stack's ticks read, and aged out.

Real Postgres: the behaviour under test is the upsert's SQL. The upsert keeps
the longest silence per period of the line's sightings
(``SILENCE_PERIOD``), the current one and the one before, and the reader
takes the longer; a silence counts only from where the ticks' read time
begins (``read_since``). The sweep's half is ``test_confirm_episodes_db.py``.
"""

from __future__ import annotations

import inspect
from datetime import UTC, datetime, timedelta

import pytest

from embry0.services.log_signatures import LogCluster, normalize_line, signature_id
from embry0.storage.database import DatabasePool
from embry0.storage.repositories import log_signatures
from embry0.storage.repositories.log_signatures import LogSignaturesRepository

pytestmark = pytest.mark.requires_postgres

REPO = "owner/repo"
LINE = "ERROR c.e.orders.OrderSync : order export failed: upstream answered 503"
TEMPLATE = normalize_line(LINE)
SID = signature_id(TEMPLATE)
T0 = datetime(2026, 11, 2, tzinfo=UTC)
HOUR = timedelta(hours=1)
DAY = timedelta(days=1)


def _period() -> timedelta:
    """The period a silence is kept by: the module's, or the fifteen days it was set to where it has none."""
    period = getattr(log_signatures, "SILENCE_PERIOD", timedelta(days=15))
    assert isinstance(period, timedelta)
    return period


async def _rec(db: DatabasePool, first: datetime, last: datetime | None = None, **read: datetime | None) -> None:
    """One tick's record of the line, from ``first`` to ``last``; ``read_since`` when given and the store takes it."""
    if "read_since" not in inspect.signature(LogSignaturesRepository.record_window).parameters:
        read = {}
    await LogSignaturesRepository(db).record_window(
        [LogCluster(signature_id=SID, template=TEMPLATE, count=1, first_seen=first, last_seen=last or first)],
        repo=REPO,
        observed_at=first,
        **read,
    )


async def _kept(db: DatabasePool) -> timedelta | None:
    row = await LogSignaturesRepository(db).get(SID, repo=REPO)
    assert row is not None
    return getattr(row, "longest_silence", None)


# ---- only time the ticks read ------------------------------------------------------------------------------------


async def test_a_silence_counts_only_from_where_the_ticks_read_time_begins(db_with_migrations: DatabasePool) -> None:
    """Seen at T0, then no tick read the stack until six hours before the next sighting, sixty hours on: the line
    showed six hours of silence; the other 54 are the watcher's."""
    db = db_with_migrations
    await _rec(db, T0)
    await _rec(db, T0 + 60 * HOUR, read_since=T0 + 54 * HOUR)
    assert await _kept(db) == 6 * HOUR, f"a silence across 54 hours no tick read was kept: {await _kept(db)}"


async def test_read_time_that_begins_before_the_last_sighting_counts_from_the_sighting(
    db_with_migrations: DatabasePool,
) -> None:
    db = db_with_migrations
    await _rec(db, T0)
    await _rec(db, T0 + 9 * HOUR, read_since=T0 - 2 * HOUR)
    assert await _kept(db) == 9 * HOUR, f"nine hours of read silence kept as {await _kept(db)}"


async def test_without_a_read_time_a_silence_counts_from_the_last_sighting(db_with_migrations: DatabasePool) -> None:
    db = db_with_migrations
    await _rec(db, T0)
    await _rec(db, T0 + 60 * HOUR)
    assert await _kept(db) == 60 * HOUR, f"a write that names no read time kept {await _kept(db)}, not 60 hours"


async def test_a_silence_never_counts_below_nothing(db_with_migrations: DatabasePool) -> None:
    """Read time that begins after the window's first sighting (a cut window): no silence, not a negative one."""
    db = db_with_migrations
    await _rec(db, T0)
    await _rec(db, T0 + HOUR, read_since=T0 + 3 * HOUR)
    assert await _kept(db) == timedelta(0), f"a sighting before the read time began kept {await _kept(db)}"


# ---- ageing out --------------------------------------------------------------------------------------------------


async def test_a_long_silence_counts_for_one_period_after_it_ended_and_is_gone_after_two(
    db_with_migrations: DatabasePool,
) -> None:
    """Hourly, then four days unseen (an earlier fix that held), then hourly again: the four days count for a period
    after the sighting that ended them, whatever the periods' alignment, and are gone two periods on."""
    db = db_with_migrations
    period = _period()
    for hour in range(48):
        await _rec(db, T0 + hour * HOUR)
    ended = T0 + 47 * HOUR + 4 * DAY
    at = ended
    while at < ended + period:
        await _rec(db, at)
        kept = await _kept(db)
        assert kept is not None and kept >= 4 * DAY, f"four days unseen were forgotten {at - ended} after: {kept}"
        at += HOUR
    while at <= ended + 2 * period:
        await _rec(db, at)
        at += HOUR
    assert await _kept(db) == HOUR, f"four days unseen still counted two periods after: {await _kept(db)}"


async def test_a_line_s_daily_silence_is_never_forgotten_when_a_longer_one_ages_out(
    db_with_migrations: DatabasePool,
) -> None:
    """Hourly from 08:00 to 17:00 every day, with four days unseen early on. When the four days age out, the fifteen
    hours the line goes unseen every night must still count: a single value dropped when old would forget them."""
    db = db_with_migrations
    period = _period()
    start = T0 + 8 * HOUR
    days = int(3 * period / DAY) + 2
    for day in range(days):
        if 3 <= day < 7:
            continue
        for hour in range(10):
            at = start + day * DAY + hour * HOUR
            await _rec(db, at)
            kept = await _kept(db)
            if day >= 1:
                assert kept is not None and kept >= 15 * HOUR, (
                    f"the line's nightly fifteen hours were forgotten on day {day} at {hour + 8}:00: {kept}"
                )
    assert await _kept(db) == 15 * HOUR, f"{days} days on, the line's longest silence reads {await _kept(db)}"


async def test_a_line_unseen_for_a_whole_period_keeps_the_silence_that_ended_it(
    db_with_migrations: DatabasePool,
) -> None:
    db = db_with_migrations
    await _rec(db, T0)
    await _rec(db, T0 + 10 * HOUR)
    gone = 2 * _period() + 3 * DAY
    await _rec(db, T0 + 10 * HOUR + gone)
    assert await _kept(db) == gone, f"a line unseen for {gone} kept {await _kept(db)}"


async def test_a_late_line_from_an_earlier_period_changes_nothing(db_with_migrations: DatabasePool) -> None:
    db = db_with_migrations
    period = _period()
    await _rec(db, T0)
    await _rec(db, T0 + 20 * HOUR)
    await _rec(db, T0 + period + DAY)
    before = await _kept(db)
    await _rec(db, T0 + 10 * HOUR)
    assert await _kept(db) == before, f"a late line from an earlier period moved the kept silence: {await _kept(db)}"


async def test_a_row_older_than_the_columns_starts_keeping_its_silence(db_with_migrations: DatabasePool) -> None:
    db = db_with_migrations
    await _rec(db, T0)
    columns = await db.fetch(
        "SELECT column_name FROM information_schema.columns WHERE table_name = 'log_signatures' "
        "AND column_name LIKE 'longest_silence%'"
    )
    await db.execute(
        "UPDATE log_signatures SET " + ", ".join(f"{row['column_name']} = NULL" for row in columns)  # noqa: S608
    )
    assert await _kept(db) is None, "a row older than the columns reads as keeping a silence"
    await _rec(db, T0 + 25 * HOUR)
    assert await _kept(db) == 25 * HOUR, f"a row older than the columns kept {await _kept(db)} at its next sighting"


async def test_a_silence_across_unread_time_counts_from_the_read_time_in_a_new_period(
    db_with_migrations: DatabasePool,
) -> None:
    """Seen once, then the watcher down past a whole period: the sighting that ends the silence opens a new period,
    and still counts only the six hours a tick read."""
    db = db_with_migrations
    back = T0 + _period() + 2 * DAY
    await _rec(db, T0)
    await _rec(db, back, read_since=back - 6 * HOUR)
    assert await _kept(db) == 6 * HOUR, f"a silence across a period no tick read was kept: {await _kept(db)}"


async def test_two_periods_without_a_sighting_drop_what_the_period_before_kept(
    db_with_migrations: DatabasePool,
) -> None:
    """Periods aligned on purpose. A 45-day silence ends in one period and moves to the one before at the next
    period's sighting; the line is then unseen for two periods. Its silence is those 30 days: the 45 ended three
    periods before."""
    db = db_with_migrations
    period = _period()
    epoch = getattr(log_signatures, "_SILENCE_EPOCH", datetime(2000, 1, 3, tzinfo=UTC))
    start = epoch + ((T0 - epoch) // period) * period
    await _rec(db, start + HOUR)
    await _rec(db, start + 3 * period + HOUR)
    await _rec(db, start + 4 * period + HOUR)
    assert await _kept(db) == 3 * period, f"the period after a silence ended forgot it: {await _kept(db)}"
    await _rec(db, start + 6 * period + HOUR)
    assert await _kept(db) == 2 * period, (
        f"a silence that ended three periods before the line's last sighting still counts: {await _kept(db)}"
    )


async def test_a_silence_never_counts_below_nothing_in_a_new_period(db_with_migrations: DatabasePool) -> None:
    """The same, for a sighting two periods on: it keeps no silence, not a negative one."""
    db = db_with_migrations
    back = T0 + 2 * _period() + DAY
    await _rec(db, T0)
    await _rec(db, back, read_since=back + HOUR)
    assert await _kept(db) == timedelta(0), f"a sighting before the read time began kept {await _kept(db)}"
