"""Migration 185: ``healing_cases.signature_source`` takes ``named``, a line embry0 could not find (#975).

The number is ``VERSION`` alone.
"""

from __future__ import annotations

import pytest

from embry0.storage.database import DatabasePool
from embry0.storage.migrations.runner import MIGRATIONS, run_migrations

#: This migration's number.
VERSION = 185


def test_the_signature_source_migration_is_the_last_entry() -> None:
    """The newest migration owns this assertion; it passes to the next one
    (it came from tests/unit/storage/test_migration_184.py)."""
    assert MIGRATIONS[-1][0] == VERSION, f"migration {VERSION} must widen healing_cases.signature_source"
    assert [v for v, _, _ in MIGRATIONS].count(VERSION) == 1, f"migration {VERSION} must be listed once"


@pytest.mark.requires_postgres
async def test_a_case_from_before_the_migration_keeps_its_signature(db_with_migrations: DatabasePool) -> None:
    db = db_with_migrations
    await db.execute("ALTER TABLE healing_cases DROP CONSTRAINT healing_cases_signature_source_check")
    await db.execute(
        "ALTER TABLE healing_cases ADD CONSTRAINT healing_cases_signature_source_check"
        " CHECK (signature_source IN ('evidence', 'fallback'))"
    )
    insert = "INSERT INTO healing_cases (id, repo, origin, signature_id, signature_source) VALUES ($1, $2, 'watcher', 's', $3)"
    await db.execute(insert, "hc-old", "acme/widgets", "fallback")
    await db.execute("DELETE FROM embry0_migrations WHERE version = $1", VERSION)
    await run_migrations(db)
    await db.execute(insert, "hc-new", "acme/widgets", "named")
    row = await db.fetchrow("SELECT signature_id, signature_source FROM healing_cases WHERE id = 'hc-old'")
    assert dict(row) == {"signature_id": "s", "signature_source": "fallback"}, "nothing is rewritten"
