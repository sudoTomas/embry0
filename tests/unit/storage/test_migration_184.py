"""Migration 184: ``healing_cases.action_needed``, the step a person takes on a finding code cannot fix (#957).

The number is ``VERSION`` alone.
"""

from __future__ import annotations

import pytest

from embry0.storage.database import DatabasePool
from embry0.storage.migrations.runner import MIGRATIONS, run_migrations

#: This migration's number.
VERSION = 184


def test_the_action_needed_migration_is_the_last_entry() -> None:
    """The newest migration owns this assertion; it passes to the next one
    (it came from tests/unit/storage/test_migration_183.py)."""
    assert MIGRATIONS[-1][0] == VERSION, f"migration {VERSION} must add healing_cases.action_needed"
    assert [v for v, _, _ in MIGRATIONS].count(VERSION) == 1, f"migration {VERSION} must be listed once"


@pytest.mark.requires_postgres
async def test_a_case_from_before_the_migration_keeps_no_label(db_with_migrations: DatabasePool) -> None:
    db = db_with_migrations
    await db.execute("ALTER TABLE healing_cases DROP COLUMN action_needed")
    await db.execute("INSERT INTO healing_cases (id, repo, origin) VALUES ('hc-old', 'acme/widgets', 'watcher')")
    await db.execute("DELETE FROM embry0_migrations WHERE version = $1", VERSION)
    await run_migrations(db)
    row = await db.fetchrow("SELECT fixability, action_needed FROM healing_cases WHERE id = 'hc-old'")
    assert dict(row) == {"fixability": None, "action_needed": None}, "nothing is backfilled"
