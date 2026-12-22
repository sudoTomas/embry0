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
async def test_a_signature_s_lines_templates_under_the_shape_rule_are_kept_beside_it(
    db_with_migrations: DatabasePool,
) -> None:
    """Beside each signature row, one row per template the shape rule made of its lines (``signature_shapes``), keyed
    by row and template, found by template through a btree index, and going with its row, and one per frame of those
    lines (``signature_frames``), found by frame; a quiet sighting keeps its own templates in an array, never null.
    ``log_signatures`` itself carries none (no array, no GIN index)."""
    db = db_with_migrations
    key = await db.fetchval(
        "SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conrelid = 'signature_shapes'::regclass "
        "AND contype = 'p'"
    )
    assert key == "PRIMARY KEY (repo, signature_id, shape_id)", f"migration {VERSION} keys signature_shapes: {key}"
    foreign = await db.fetchval(
        "SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conrelid = 'signature_shapes'::regclass "
        "AND contype = 'f'"
    )
    assert foreign and "REFERENCES log_signatures(signature_id, repo) ON DELETE CASCADE" in foreign, (
        f"migration {VERSION}: a row's templates go with it: {foreign}"
    )
    index = await db.fetchval("SELECT indexdef FROM pg_indexes WHERE indexname = 'idx_signature_shapes_repo_shape'")
    assert index and "USING btree (repo, shape_id)" in index, f"migration {VERSION} indexes them by template: {index}"
    frames_key = await db.fetchval(
        "SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conrelid = 'signature_frames'::regclass "
        "AND contype = 'p'"
    )
    assert frames_key == "PRIMARY KEY (repo, signature_id, frame_id)", f"migration {VERSION} keys frames: {frames_key}"
    frames_foreign = await db.fetchval(
        "SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conrelid = 'signature_frames'::regclass "
        "AND contype = 'f'"
    )
    assert frames_foreign and "REFERENCES log_signatures(signature_id, repo) ON DELETE CASCADE" in frames_foreign, (
        f"migration {VERSION}: a row's frames go with it: {frames_foreign}"
    )
    by_frame = await db.fetchval("SELECT indexdef FROM pg_indexes WHERE indexname = 'idx_signature_frames_repo_frame'")
    assert by_frame and "USING btree (repo, frame_id)" in by_frame, (
        f"migration {VERSION} finds rows by frame: {by_frame}"
    )
    room = await db.fetch(
        "SELECT relname, reloptions FROM pg_class WHERE relname IN ('signature_shapes', 'signature_frames') ORDER BY 1"
    )
    assert [(r["relname"], r["reloptions"]) for r in room] == [
        ("signature_frames", ["fillfactor=80"]),
        ("signature_shapes", ["fillfactor=80"]),
    ], f"migration {VERSION} leaves room on their pages for the update each tick makes: {room}"
    row = await db.fetchrow(
        "SELECT data_type, is_nullable FROM information_schema.columns WHERE table_name = $1 AND column_name = $2",
        "watcher_quiet_sightings",
        "shape_ids",
    )
    assert row is not None and (row["data_type"], row["is_nullable"]) == ("ARRAY", "NO"), (
        f"migration {VERSION} adds watcher_quiet_sightings.shape_ids, an array never null: {row and dict(row)}"
    )
    left = await db.fetchval(
        "SELECT count(*) FROM information_schema.columns WHERE table_name = 'log_signatures' AND column_name = 'shape_ids'"
    )
    assert left == 0, f"migration {VERSION} keeps no array of templates on log_signatures"
