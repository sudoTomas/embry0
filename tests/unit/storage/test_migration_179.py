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


@pytest.mark.requires_postgres
async def test_a_signature_and_a_quiet_sighting_keep_their_lines_templates_under_the_shape_rule(
    db_with_migrations: DatabasePool,
) -> None:
    """Each signature row and quiet sighting keeps the ids of the templates the shape rule makes of its lines, never
    null (a row from before the migration has none until it fires again), and the sweep finds rows by one of them."""
    db = db_with_migrations
    for table in ("log_signatures", "watcher_quiet_sightings"):
        row = await db.fetchrow(
            "SELECT data_type, is_nullable FROM information_schema.columns WHERE table_name = $1 AND column_name = $2",
            table,
            "shape_ids",
        )
        assert row is not None and (row["data_type"], row["is_nullable"]) == ("ARRAY", "NO"), (
            f"migration {VERSION} adds {table}.shape_ids, an array never null: {row and dict(row)}"
        )
    method = await db.fetchval(
        "SELECT am.amname FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid JOIN pg_am am ON am.oid = c.relam "
        "WHERE c.relname = 'idx_log_signatures_shape_ids'"
    )
    assert method == "gin", f"migration {VERSION} indexes log_signatures.shape_ids for containment: {method}"
