"""Migration 170: ``watcher_runs.recorded_from`` and ``recorded_to``, the time a tick recorded (#841).

Confirm-healed counted a case's silence from the deploy to its own clock,
while the signature memory is only as fresh as the last window a tick
recorded. A tick that writes its window's lines now says which time that
covers. The number is ``VERSION`` alone.
"""

from __future__ import annotations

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
