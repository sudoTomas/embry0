"""A line's longest silence in the signature memory (#838): counted over time the stack's ticks read, and aged out.

Real Postgres: the behaviour under test is the upsert's SQL. The upsert keeps
the longest silence per period of the line's sightings
(``SILENCE_PERIOD``), the current one and the one before, and the reader
takes the longer; a silence counts only from where the ticks' read time
read between two sightings, summed (``read_time``). The sweep's half is
``test_confirm_episodes_db.py``.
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
MINUTE = timedelta(minutes=1)
DAY = timedelta(days=1)


def _period() -> timedelta:
    """The period a silence is kept by: the module's, or the fifteen days it was set to where it has none."""
    period = getattr(log_signatures, "SILENCE_PERIOD", timedelta(days=15))
    assert isinstance(period, timedelta)
    return period


async def _rec(
    db: DatabasePool,
    first: datetime,
    last: datetime | None = None,
    *,
    read: list[tuple[datetime, datetime]] | None = None,
    held: list[tuple[datetime, datetime]] | None = None,
) -> None:
    """One tick's record of the line, from ``first`` to ``last``, with the stack's read time when given, and the held
    fixes of the line (each its deploy and when a silence must last to) where the store takes them. On a tree that
    takes only where the read time begins (#838's round 3), the start of its last span."""
    params = inspect.signature(LogSignaturesRepository.record_window).parameters
    extra: dict[str, object] = {}
    if held is not None and "held_fixes" in params:
        extra["held_fixes"] = {SID: held}
    if read is not None and "read_time" in params:
        extra["read_time"] = read
    elif read is not None and "read_since" in params:
        extra["read_since"] = read[-1][0]
    await LogSignaturesRepository(db).record_window(
        [LogCluster(signature_id=SID, template=TEMPLATE, count=1, first_seen=first, last_seen=last or first)],
        repo=REPO,
        observed_at=first,
        **extra,
    )


async def _kept(db: DatabasePool) -> timedelta | None:
    row = await LogSignaturesRepository(db).get(SID, repo=REPO)
    assert row is not None
    return getattr(row, "longest_silence", None)


# ---- only time the ticks read ------------------------------------------------------------------------------------


async def test_a_silence_counts_only_the_time_the_ticks_read(db_with_migrations: DatabasePool) -> None:
    """Seen at T0, then no tick read the stack until six hours before the next sighting, sixty hours on: the line
    showed six hours of silence; the other 54 are the watcher's."""
    db = db_with_migrations
    await _rec(db, T0)
    await _rec(db, T0 + 60 * HOUR, read=[(T0 + 54 * HOUR, T0 + 61 * HOUR)])
    assert await _kept(db) == 6 * HOUR, f"a silence across 54 hours no tick read was kept: {await _kept(db)}"


async def test_a_hole_between_two_sightings_keeps_the_read_time_on_either_side(
    db_with_migrations: DatabasePool,
) -> None:
    """The third review's C1 in the store: a night read in full, then the morning window cut by Loki, then the
    sighting. Read time before the hole is still the line's silence; only the hole is not."""
    db = db_with_migrations
    await _rec(db, T0)
    await _rec(
        db,
        T0 + 15 * HOUR + 50 * MINUTE,
        read=[(T0 - HOUR, T0 + 15 * HOUR + 3 * MINUTE), (T0 + 15 * HOUR + 40 * MINUTE, T0 + 16 * HOUR)],
    )
    assert await _kept(db) == 15 * HOUR + 13 * MINUTE, (
        f"the night before a hole was dropped with it: kept {await _kept(db)}, read 15 h 13 between the sightings"
    )


async def test_read_time_that_begins_before_the_last_sighting_counts_from_the_sighting(
    db_with_migrations: DatabasePool,
) -> None:
    db = db_with_migrations
    await _rec(db, T0)
    await _rec(db, T0 + 9 * HOUR, read=[(T0 - 2 * HOUR, T0 + 10 * HOUR)])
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
    await _rec(db, T0 + HOUR, read=[(T0 + 3 * HOUR, T0 + 4 * HOUR)])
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
    await _rec(db, back, read=[(back - 6 * HOUR, back + HOUR)])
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
    await _rec(db, back, read=[(back + HOUR, back + 2 * HOUR)])
    assert await _kept(db) == timedelta(0), f"a sighting before the read time began kept {await _kept(db)}"


async def test_a_period_skipped_without_a_read_silence_drops_what_the_one_before_kept(
    db_with_migrations: DatabasePool,
) -> None:
    """Periods aligned on purpose. A 20-day silence ends in one period; the line is next seen two periods on, the
    time between read only for its last six hours. The 20 days ended more than a period before: gone."""
    db = db_with_migrations
    period = _period()
    epoch = getattr(log_signatures, "_SILENCE_EPOCH", datetime(2000, 1, 3, tzinfo=UTC))
    start = epoch + ((T0 - epoch) // period) * period
    await _rec(db, start - 20 * DAY + HOUR)
    await _rec(db, start + HOUR)
    await _rec(db, start + 2 * HOUR)
    assert await _kept(db) == 20 * DAY, f"a 20-day silence was not kept: {await _kept(db)}"
    back = start + 2 * period + HOUR
    await _rec(db, back, read=[(back - 6 * HOUR, back + HOUR)])
    assert await _kept(db) == 6 * HOUR, (
        f"a silence that ended two periods before the line's last sighting still counts: {await _kept(db)}"
    )


async def test_a_silence_counts_for_fifteen_days_and_no_more_than_thirty(db_with_migrations: DatabasePool) -> None:
    """The period, pinned on the spec's numbers: a four-day silence that ends at the start of a period, the line
    hourly since, is still kept 29 days on and gone 30 days on. Another period drops it earlier or keeps it longer."""
    db = db_with_migrations
    period = timedelta(days=15)
    epoch = getattr(log_signatures, "_SILENCE_EPOCH", datetime(2000, 1, 3, tzinfo=UTC))
    start = epoch + ((T0 - epoch) // period) * period + HOUR
    await _rec(db, start - 4 * DAY)
    at = start
    while at <= start + 29 * DAY:
        await _rec(db, at)
        kept = await _kept(db)
        assert kept is not None and kept >= 4 * DAY, f"four days unseen were forgotten {at - start} after: {kept}"
        at += HOUR
    while at <= start + 30 * DAY:
        await _rec(db, at)
        at += HOUR
    assert await _kept(db) == HOUR, f"four days unseen still counted 30 days after they ended: {await _kept(db)}"


async def test_a_late_line_with_read_time_changes_nothing(db_with_migrations: DatabasePool) -> None:
    """A tick writes a line older than the line's last sighting (a window re-read, a late line), with read time: no
    silence between them, and no failed write."""
    db = db_with_migrations
    await _rec(db, T0)
    await _rec(db, T0 + 5 * HOUR, read=[(T0 - HOUR, T0 + 6 * HOUR)])
    await _rec(db, T0 + 2 * HOUR, read=[(T0 - HOUR, T0 + 6 * HOUR)])
    row = await LogSignaturesRepository(db).get(SID, repo=REPO)
    assert row is not None and row.ticks_seen == 3, f"a late line's write failed: {row and row.ticks_seen} writes"
    assert row.longest_silence == 5 * HOUR, f"a late line moved the kept silence: {row.longest_silence}"


async def test_a_read_span_that_runs_backwards_is_no_read_time(db_with_migrations: DatabasePool) -> None:
    db = db_with_migrations
    await _rec(db, T0)
    await _rec(db, T0 + 10 * HOUR, read=[(T0 + 9 * HOUR, T0 + 2 * HOUR), (T0 + 7 * HOUR, T0 + 11 * HOUR)])
    row = await LogSignaturesRepository(db).get(SID, repo=REPO)
    assert row is not None and row.ticks_seen == 2, "a backwards span failed the write"
    assert row.longest_silence == 3 * HOUR, f"a backwards span counted as read time: {row.longest_silence}"


async def test_a_late_line_on_a_row_older_than_the_columns_keeps_no_negative_silence(
    db_with_migrations: DatabasePool,
) -> None:
    """A row written before the columns, then a late line older than its last sighting, written with no read time:
    the row keeps no silence, not a negative one."""
    db = db_with_migrations
    await _rec(db, T0 + 5 * HOUR)
    await db.execute("UPDATE log_signatures SET longest_silence = NULL, longest_silence_before = NULL")
    await _rec(db, T0 + 2 * HOUR)
    assert await _kept(db) == timedelta(0), f"a late line left a negative silence: {await _kept(db)}"


# ---- an earlier fix that held ------------------------------------------------------------------------------------

READ = [(T0 - 26 * HOUR, T0 + 97 * HOUR)]


async def _a_day_hourly(db: DatabasePool, hours: int = 25) -> None:
    """The line hourly for the ``hours`` before T0 (a day by default), last seen at T0: a line seen for that long
    before any fix after T0, whose own longest silence is the hour."""
    for hour in range(hours, -1, -1):
        await _rec(db, T0 - hour * HOUR)


async def test_a_silence_ends_at_the_deploy_of_an_earlier_fix_that_held(db_with_migrations: DatabasePool) -> None:
    """Hourly for a day to T0; a fix deployed half an hour later held (it read healed, the line stayed away twice its
    window); the line is back four days on. The four days are the fix holding: the line's own silence is the hour."""
    db = db_with_migrations
    await _a_day_hourly(db)
    await _rec(db, T0 + 96 * HOUR, read=READ, held=[(T0 + 30 * MINUTE, T0 + 10 * HOUR)])
    assert await _kept(db) == HOUR, f"the days an earlier fix held were kept as the line's: {await _kept(db)}"


async def test_a_fix_on_a_line_seen_for_less_than_a_day_cuts_nothing(db_with_migrations: DatabasePool) -> None:
    """The fourth review's guard (a): a line first seen at T0 and fixed half an hour later was judged on a history
    shorter than the line's day (#870); its silence may be the line's night or week, not the fix holding."""
    db = db_with_migrations
    await _rec(db, T0)
    await _rec(db, T0 + 96 * HOUR, read=READ, held=[(T0 + 30 * MINUTE, T0 + 10 * HOUR)])
    assert await _kept(db) == 96 * HOUR, f"a fix on a line seen for half an hour cut its silence: {await _kept(db)}"


async def test_a_fix_on_a_line_seen_for_exactly_a_day_cuts(db_with_migrations: DatabasePool) -> None:
    """The bound of guard (a): first seen a day before the fix's deploy, again at T0."""
    db = db_with_migrations
    await _rec(db, T0 + 30 * MINUTE - DAY)
    await _rec(db, T0)
    await _rec(db, T0 + 96 * HOUR, read=READ, held=[(T0 + 30 * MINUTE, T0 + 10 * HOUR)])
    kept = await _kept(db)
    assert kept == 23 * HOUR + 30 * MINUTE, f"a fix on a line seen for exactly a day did not cut: {kept}"


@pytest.mark.parametrize(
    ("seen_for", "cut"), [(40 * HOUR, True), (40 * HOUR - MINUTE, False)], ids=["as-long", "a-minute-less"]
)
async def test_a_fix_counts_only_on_a_line_seen_for_as_long_as_it_then_had_to_hold(
    db_with_migrations: DatabasePool, seen_for: timedelta, cut: bool
) -> None:
    """The fifth review's T1: a fix that had to keep the line away 40 hours (twice a 20-hour window) counts as held
    only on a line seen for those 40 hours before its deploy. A shorter history cannot tell the quiet the fix is
    credited with from a rhythm of the line it was never watched long enough to show (#870 on a cycle longer than a
    day): a Monday-and-Tuesday line fixed on its first Tuesday, quiet until the next Monday."""
    db = db_with_migrations
    deployed = T0 + 30 * MINUTE
    await _rec(db, deployed - seen_for)
    await _rec(db, T0)
    await _rec(db, T0 + 96 * HOUR, read=READ, held=[(deployed, deployed + 40 * HOUR)])
    kept = await _kept(db)
    expected = max(seen_for - 30 * MINUTE, 30 * MINUTE) if cut else 96 * HOUR
    assert kept == expected, (
        f"a fix on a line seen {'as long as' if cut else 'a minute less than'} it had to hold kept {kept}, not {expected}"
    )


async def test_a_fix_on_a_line_seen_for_less_than_a_day_cuts_nothing_however_late_it_held(
    db_with_migrations: DatabasePool,
) -> None:
    """The fifth review's A1: guard (a) counts the day before the deploy, not before the fix counts as held. Hourly
    for 20 hours to T0; a fix deployed 5 minutes later counts as held at +6 h, a day after the line's first sighting;
    the line is back at +30 h, read throughout. Seen for under a day before the deploy: no cut."""
    db = db_with_migrations
    for hour in range(20, -1, -1):
        await _rec(db, T0 - hour * HOUR)
    await _rec(db, T0 + 30 * HOUR, read=READ, held=[(T0 + 5 * MINUTE, T0 + 6 * HOUR)])
    assert await _kept(db) == 30 * HOUR, f"a fix on a line seen 20 hours cut its silence: {await _kept(db)}"


async def test_a_sighting_in_no_read_span_cuts_nothing(db_with_migrations: DatabasePool) -> None:
    """The fifth review's B2: the read time ends an hour before the line's return (the window's own span empty, a line
    the tick could not place), so nothing says where the line came back: no cut, however long ago the fix held."""
    db = db_with_migrations
    await _a_day_hourly(db)
    back = T0 + 96 * HOUR
    await _rec(db, back, read=[(T0 - 26 * HOUR, back - HOUR)], held=[(T0 + 5 * MINUTE, T0 + 6 * HOUR)])
    assert await _kept(db) == 95 * HOUR, f"a sighting in no read span cut the silence: {await _kept(db)}"


async def test_read_time_that_starts_at_the_last_sighting_reaches_back_to_it(db_with_migrations: DatabasePool) -> None:
    """The bound of the earliest return: the read stretch that holds the sighting starts at the last one."""
    db = db_with_migrations
    await _a_day_hourly(db)
    await _rec(db, T0 + 96 * HOUR, read=[(T0, T0 + 97 * HOUR)], held=[(T0 + 30 * MINUTE, T0 + 10 * HOUR)])
    assert await _kept(db) == HOUR, f"read time from the last sighting on read as a hole: {await _kept(db)}"


async def test_a_fix_the_line_came_back_before_it_counted_as_held_cuts_nothing(
    db_with_migrations: DatabasePool,
) -> None:
    db = db_with_migrations
    await _a_day_hourly(db)
    await _rec(db, T0 + 96 * HOUR, read=READ, held=[(T0 + 30 * MINUTE, T0 + 96 * HOUR + MINUTE)])
    assert await _kept(db) == 96 * HOUR, f"a fix that had not held when the line came back cut it: {await _kept(db)}"


async def test_a_fix_that_counts_as_held_at_the_line_s_return_cuts(db_with_migrations: DatabasePool) -> None:
    """The boundary: the line back at the very moment the fix counts as held. The line was seen for the four days the
    fix then had to hold (the fifth review's T1)."""
    db = db_with_migrations
    await _a_day_hourly(db, hours=96)
    await _rec(db, T0 + 96 * HOUR, read=READ, held=[(T0 + 30 * MINUTE, T0 + 96 * HOUR)])
    assert await _kept(db) == HOUR, f"a fix that held up to the line's return did not cut: {await _kept(db)}"


@pytest.mark.parametrize(
    ("held_from", "cut"),
    [(T0 + 94 * HOUR, True), (T0 + 95 * HOUR + 20 * MINUTE, False)],
    ids=["held-before-the-hole", "held-inside-the-hole"],
)
async def test_a_hole_before_the_line_s_first_sighting_may_hide_an_earlier_return(
    db_with_migrations: DatabasePool, held_from: datetime, cut: bool
) -> None:
    """The fourth review's nit: Loki cut the window the line came back in, so the 40 minutes before its first fetched
    sighting were never read, and it may have come back at their start. A fix counts as held only if it held to
    there. The line was seen for as long as the fix then had to hold (the fifth review's T1)."""
    db = db_with_migrations
    await _a_day_hourly(db, hours=96)
    read = [(T0 - 26 * HOUR, T0 + 95 * HOUR), (T0 + 95 * HOUR + 40 * MINUTE, T0 + 97 * HOUR)]
    await _rec(db, T0 + 96 * HOUR, read=read, held=[(T0 + 30 * MINUTE, held_from)])
    expected = HOUR if cut else 95 * HOUR + 20 * MINUTE
    assert await _kept(db) == expected, (
        f"a fix that held {'to' if cut else 'only into'} the unread time before the line's return kept "
        f"{await _kept(db)}, not {expected}"
    )


async def test_a_hole_before_the_fix_s_deploy_does_not_hide_the_line_s_return(db_with_migrations: DatabasePool) -> None:
    """Two holes: one before the fix's deploy, one just before the line's return. The earliest the line can have come
    back is the start of the hole just before its sighting; the one before the deploy says nothing of the fix."""
    db = db_with_migrations
    await _a_day_hourly(db)
    read = [
        (T0 - 26 * HOUR, T0 + 10 * MINUTE),
        (T0 + 20 * MINUTE, T0 + 95 * HOUR),
        (T0 + 95 * HOUR + 40 * MINUTE, T0 + 97 * HOUR),
    ]
    await _rec(db, T0 + 96 * HOUR, read=read, held=[(T0 + 30 * MINUTE, T0 + 10 * HOUR)])
    assert await _kept(db) == HOUR, f"a hole before the fix's deploy kept its days as the line's: {await _kept(db)}"


async def test_the_first_of_several_held_fixes_ends_the_silence(db_with_migrations: DatabasePool) -> None:
    db = db_with_migrations
    await _a_day_hourly(db)
    await _rec(
        db, T0 + 96 * HOUR, read=READ, held=[(T0 + 2 * HOUR, T0 + 20 * HOUR), (T0 + 30 * MINUTE, T0 + 10 * HOUR)]
    )
    assert await _kept(db) == HOUR, f"the silence did not end at the first held fix: {await _kept(db)}"


@pytest.mark.parametrize(
    "deployed",
    [T0 - HOUR, T0, T0 + 96 * HOUR, T0 + 97 * HOUR],
    ids=["before", "at-the-last-sighting", "at-return", "after"],
)
async def test_a_held_fix_outside_the_silence_cuts_nothing(
    db_with_migrations: DatabasePool, deployed: datetime
) -> None:
    db = db_with_migrations
    await _a_day_hourly(db)
    await _rec(db, T0 + 96 * HOUR, read=READ, held=[(deployed, T0)])
    assert await _kept(db) == 96 * HOUR, f"a fix deployed outside the silence cut it: {await _kept(db)}"


async def test_without_read_time_a_held_fix_cuts_nothing(db_with_migrations: DatabasePool) -> None:
    """Where the watcher could not say which time its ticks read, the whole silence counts, as before."""
    db = db_with_migrations
    await _a_day_hourly(db)
    await _rec(db, T0 + 96 * HOUR, held=[(T0 + 30 * MINUTE, T0 + 10 * HOUR)])
    assert await _kept(db) == 96 * HOUR, f"a held fix cut a silence written with no read time: {await _kept(db)}"


async def test_a_held_fix_of_another_line_cuts_nothing(db_with_migrations: DatabasePool) -> None:
    db = db_with_migrations
    await _a_day_hourly(db)
    params = inspect.signature(LogSignaturesRepository.record_window).parameters
    extra = {"held_fixes": {"another-line": [(T0 + 30 * MINUTE, T0 + 10 * HOUR)]}} if "held_fixes" in params else {}
    await LogSignaturesRepository(db).record_window(
        [LogCluster(signature_id=SID, template=TEMPLATE, count=1, first_seen=T0 + 96 * HOUR, last_seen=T0 + 96 * HOUR)],
        repo=REPO,
        observed_at=T0 + 96 * HOUR,
        read_time=READ,
        **extra,
    )
    assert await _kept(db) == 96 * HOUR, f"another line's held fix cut this one's silence: {await _kept(db)}"


async def test_a_window_that_starts_before_a_fix_counted_as_held_is_not_cut(db_with_migrations: DatabasePool) -> None:
    """The fourth review's M2: the window that writes the line back holds a sighting three minutes before the fix
    counts as held and one half an hour after. The line came back inside the fix's second window: its first
    sighting, not its last, is the one that counts."""
    db = db_with_migrations
    await _a_day_hourly(db)
    held_from = T0 + 7 * HOUR
    params = inspect.signature(LogSignaturesRepository.record_window).parameters
    extra = {"read_time": READ, "held_fixes": {SID: [(T0 + HOUR, held_from)]}} if "held_fixes" in params else {}
    await LogSignaturesRepository(db).record_window(
        [
            LogCluster(
                signature_id=SID,
                template=TEMPLATE,
                count=2,
                first_seen=held_from - 3 * MINUTE,
                last_seen=held_from + 30 * MINUTE,
            )
        ],
        repo=REPO,
        observed_at=held_from - 3 * MINUTE,
        **extra,
    )
    kept = await _kept(db)
    assert kept == 7 * HOUR - 3 * MINUTE, f"a line back three minutes before its fix held had its silence cut: {kept}"
