"""Migration 172: ``log_signatures.longest_silence`` and ``longest_silence_before``, the longest a line went unseen
between two ticks that recorded it, in the current period of its sightings and the one before (#838).

Confirm-healed caps a case's rate at once per that silence, so a line that
fires in bursts with long silences between them waits at least three times
the longest. The number is ``VERSION`` alone.
"""

from __future__ import annotations

import pytest

from embry0.storage.database import DatabasePool
from embry0.storage.migrations.runner import MIGRATIONS

#: This migration's number.
VERSION = 172


def test_the_longest_silence_migration_is_the_last_entry() -> None:
    """The newest migration owns this assertion; it passes to the next one
    (it came from tests/unit/storage/test_migration_171.py)."""
    assert MIGRATIONS[-1][0] == VERSION, f"migration {VERSION} must add a signature's longest silence"
    assert [v for v, _, _ in MIGRATIONS].count(VERSION) == 1, f"migration {VERSION} must be listed once"


@pytest.mark.requires_postgres
@pytest.mark.parametrize("name", ["longest_silence", "longest_silence_before"])
async def test_a_signature_keeps_its_longest_silences_and_an_older_row_none(
    db_with_migrations: DatabasePool, name: str
) -> None:
    db = db_with_migrations
    column = await db.fetchrow(
        "SELECT data_type, is_nullable, column_default FROM information_schema.columns "
        "WHERE table_name = 'log_signatures' AND column_name = $1",
        name,
    )
    assert column is not None, f"migration {VERSION} adds log_signatures.{name}"
    assert (column["data_type"], column["is_nullable"], column["column_default"]) == ("interval", "YES", None), (
        f"a row older than migration {VERSION} must read as not knowing its longest silence: {dict(column)}"
    )
