"""Migration 179: ``signature_parts``, what each stack learned of its correlation-id tokens (#832).

The number is ``VERSION`` alone.
"""

from __future__ import annotations

import pytest

from embry0.storage.database import DatabasePool
from embry0.storage.migrations.runner import MIGRATIONS

#: This migration's number.
VERSION = 179


def test_the_learned_ids_migration_is_the_last_entry() -> None:
    """The newest migration owns this assertion; it passes to the next one
    (it came from tests/unit/storage/test_migration_178.py)."""
    assert MIGRATIONS[-1][0] == VERSION, f"migration {VERSION} must add what stacks learn of their ids"
    assert [v for v, _, _ in MIGRATIONS].count(VERSION) == 1, f"migration {VERSION} must be listed once"


@pytest.mark.requires_postgres
async def test_a_part_s_decision_is_an_id_or_a_name_or_none(db_with_migrations: DatabasePool) -> None:
    db = db_with_migrations
    columns = {
        r["column_name"]
        for r in await db.fetch(
            "SELECT column_name FROM information_schema.columns WHERE table_name = 'signature_parts'"
        )
    }
    assert {"repo", "frame_id", "part", "lines", "ticks", "value_ids", "decision", "decided_at"} <= columns, (
        f"migration {VERSION} adds signature_parts: {sorted(columns)}"
    )
    with pytest.raises(Exception, match="check"):
        await db.execute(
            "INSERT INTO signature_parts (frame_id, part, decision, first_seen_at, last_seen_at) "
            "VALUES ('f', 0, 'maybe', now(), now())"
        )
