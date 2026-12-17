"""Migration 170: ``watcher_runs.recorded_from`` and ``recorded_to``, ``watcher_live_spans`` and
``watcher_quiet_sightings``: what a tick saw (#841).

Confirm-healed counted a case's silence from the deploy to its own clock,
while the signature memory is only as fresh as the last window a tick
recorded. A tick that writes its window's lines now says which time that
covers, and one whose window matched nothing says, per service, when Loki saw
that service log. The number is ``VERSION`` alone.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from embry0.storage.database import DatabasePool
from embry0.storage.migrations.runner import MIGRATIONS

#: This migration's number.
VERSION = 170


def test_the_recorded_time_migration_is_the_last_entry() -> None:
    """The newest migration owns this assertion; it passes to the next one
    (it came from tests/unit/storage/test_migration_169.py)."""
    assert MIGRATIONS[-1][0] == VERSION, f"migration {VERSION} must add the recorded time of a watcher run"
    assert [v for v, _, _ in MIGRATIONS].count(VERSION) == 1, f"migration {VERSION} must be listed once"


@pytest.mark.requires_postgres
async def test_a_run_has_a_recorded_span_and_an_index_to_read_it_by(db_with_migrations: DatabasePool) -> None:
    columns = {
        row["column_name"]: row["data_type"]
        for row in await db_with_migrations.fetch(
            "SELECT column_name, data_type FROM information_schema.columns WHERE table_name = 'watcher_runs'"
        )
    }
    assert columns.get("recorded_from") == "timestamp with time zone", f"migration {VERSION} adds recorded_from"
    assert columns.get("recorded_to") == "timestamp with time zone", f"migration {VERSION} adds recorded_to"
    definition = await db_with_migrations.fetchval(
        "SELECT indexdef FROM pg_indexes WHERE tablename = 'watcher_runs' AND indexname = 'idx_watcher_runs_repo_recorded'"
    )
    assert definition and "(repo, recorded_to)" in definition, f"migration {VERSION} adds the index: {definition}"


_ELEVEN = datetime(2026, 12, 1, 11, 0, tzinfo=UTC)
_NOON = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)


@pytest.mark.requires_postgres
@pytest.mark.parametrize(
    ("recorded_from", "recorded_to"),
    [(_ELEVEN, None), (None, _NOON), (_NOON, _ELEVEN)],
    ids=["half-from", "half-to", "inverted"],
)
async def test_a_run_cannot_store_half_a_span_or_one_that_runs_backwards(
    db_with_migrations: DatabasePool, recorded_from: datetime | None, recorded_to: datetime | None
) -> None:
    """Half a span reads as an unbounded range, all time recorded; an inverted one makes range_agg raise and leaves
    the stack's cases waiting. The table refuses both."""
    try:
        await db_with_migrations.execute(
            "INSERT INTO watcher_runs (id, window_start, window_end, action, repo, recorded_from, recorded_to) "
            "VALUES ('wr-x', now(), now(), 'no_change', 'r', $1::timestamptz, $2::timestamptz)",
            recorded_from,
            recorded_to,
        )
    except Exception as exc:  # noqa: BLE001 - the constraint's refusal, whatever the driver calls it
        assert "watcher_runs_recorded_span" in str(exc), f"refused, but not by the span's own rule: {exc}"
    else:
        pytest.fail(f"migration {VERSION} let a run store the span {recorded_from} to {recorded_to}")


@pytest.mark.requires_postgres
async def test_a_service_s_live_time_belongs_to_its_run_and_runs_forward(db_with_migrations: DatabasePool) -> None:
    """``watcher_live_spans``: a run's per-service live time. Backwards it would make range_agg raise; it goes with
    its run; one span per run and service."""
    db = db_with_migrations
    found = await db.fetchval("SELECT to_regclass('watcher_live_spans') IS NOT NULL")
    assert found, f"migration {VERSION} adds watcher_live_spans"
    columns = {
        row["column_name"]
        for row in await db.fetch(
            "SELECT column_name FROM information_schema.columns WHERE table_name = 'watcher_live_spans'"
        )
    }
    assert "repo" in columns, f"migration {VERSION}'s live time does not carry its stack, to be read and kept by it"
    await db.execute(
        "INSERT INTO watcher_runs (id, window_start, window_end, action, repo) "
        "VALUES ('wr-x', now(), now(), 'skipped_quiet', 'r')"
    )
    insert = "INSERT INTO watcher_live_spans (run_id, repo, service, live_from, live_to) VALUES ($1, 'r', $2, $3, $4)"
    await db.execute(insert, "wr-x", "orders", _ELEVEN, _NOON)
    for args, rule in (
        (("wr-x", "worker", _NOON, _ELEVEN), "watcher_live_spans_forward"),
        (("wr-x", "orders", _ELEVEN, _NOON), "watcher_live_spans_pkey"),
        (("wr-none", "orders", _ELEVEN, _NOON), "watcher_live_spans_run_id_fkey"),
    ):
        try:
            await db.execute(insert, *args)
        except Exception as exc:  # noqa: BLE001 - the constraint's refusal, whatever the driver calls it
            assert rule in str(exc), f"refused, but not by {rule}: {exc}"
        else:
            pytest.fail(f"migration {VERSION} let a run store the live span {args}")
    await db.execute("DELETE FROM watcher_runs WHERE id = 'wr-x'")
    assert await db.fetchval("SELECT count(*) FROM watcher_live_spans") == 0, "a run's live time outlived the run"


@pytest.mark.requires_postgres
async def test_a_quiet_window_s_sightings_belong_to_its_run(db_with_migrations: DatabasePool) -> None:
    """``watcher_quiet_sightings``: one row per run and signature, gone with its run, read by stack and time."""
    db = db_with_migrations
    found = await db.fetchval("SELECT to_regclass('watcher_quiet_sightings') IS NOT NULL")
    assert found, f"migration {VERSION} adds watcher_quiet_sightings"
    await db.execute(
        "INSERT INTO watcher_runs (id, window_start, window_end, action, repo) "
        "VALUES ('wr-q', now(), now(), 'skipped_quiet', 'r')"
    )
    insert = (
        "INSERT INTO watcher_quiet_sightings (run_id, repo, signature_id, template, seen_at) "
        "VALUES ($1, 'r', $2, 'a line', $3)"
    )
    await db.execute(insert, "wr-q", "sig1", _NOON)
    for args, rule in (
        (("wr-q", "sig1", _ELEVEN), "watcher_quiet_sightings_pkey"),
        (("wr-none", "sig1", _NOON), "watcher_quiet_sightings_run_id_fkey"),
    ):
        try:
            await db.execute(insert, *args)
        except Exception as exc:  # noqa: BLE001 - the constraint's refusal, whatever the driver calls it
            assert rule in str(exc), f"refused, but not by {rule}: {exc}"
        else:
            pytest.fail(f"migration {VERSION} let a run store the sighting {args}")
    definition = await db.fetchval(
        "SELECT indexdef FROM pg_indexes WHERE indexname = 'idx_watcher_quiet_sightings_repo_seen'"
    )
    assert definition and "(repo, seen_at)" in definition, f"migration {VERSION} adds the index: {definition}"
    await db.execute("DELETE FROM watcher_runs WHERE id = 'wr-q'")
    assert await db.fetchval("SELECT count(*) FROM watcher_quiet_sightings") == 0, "a run's sightings outlived it"


@pytest.mark.requires_postgres
async def test_a_run_can_say_it_lost_lines_and_is_found_by_its_stack(db_with_migrations: DatabasePool) -> None:
    """``watcher_runs.lines_unrecorded``: false unless a tick says it fetched lines it could not keep; the few that
    do are found by stack and time."""
    db = db_with_migrations
    column = await db.fetchrow(
        "SELECT data_type, is_nullable, column_default FROM information_schema.columns "
        "WHERE table_name = 'watcher_runs' AND column_name = 'lines_unrecorded'"
    )
    assert column is not None, f"migration {VERSION} adds watcher_runs.lines_unrecorded"
    assert (column["data_type"], column["is_nullable"], column["column_default"]) == ("boolean", "NO", "false"), column
    definition = await db.fetchval(
        "SELECT indexdef FROM pg_indexes WHERE indexname = 'idx_watcher_runs_repo_unrecorded'"
    )
    assert definition and "(repo, window_end)" in definition and "WHERE lines_unrecorded" in definition, definition
