"""Migration 173: ``log_signatures.outline``, a template with every id-like token written ``<*>`` (#833).

Confirm-healed reads the lines that differ from a case's only in id-like
tokens. One SQL function computes a template's outline, for the stored column
and for a case's templates at read time. The number is ``VERSION`` alone.
"""

from __future__ import annotations

import pytest

from embry0.storage.database import DatabasePool
from embry0.storage.migrations.runner import MIGRATIONS

#: This migration's number.
VERSION = 173


def test_the_outline_migration_is_the_last_entry() -> None:
    """The newest migration owns this assertion; it passes to the next one
    (it came from tests/unit/storage/test_migration_172.py)."""
    assert MIGRATIONS[-1][0] == VERSION, f"migration {VERSION} must add the outline of a signature"
    assert [v for v, _, _ in MIGRATIONS].count(VERSION) == 1, f"migration {VERSION} must be listed once"


@pytest.mark.requires_postgres
async def test_a_signature_s_outline_is_computed_by_the_database_and_indexed(db_with_migrations: DatabasePool) -> None:
    db = db_with_migrations
    generated = await db.fetchval(
        "SELECT is_generated FROM information_schema.columns WHERE table_name = 'log_signatures' AND column_name = 'outline'"
    )
    assert generated == "ALWAYS", f"migration {VERSION} adds the outline as a generated column: {generated}"
    definition = await db.fetchval(
        "SELECT indexdef FROM pg_indexes WHERE tablename = 'log_signatures' AND indexname = 'idx_log_signatures_repo_outline'"
    )
    assert definition and "(repo, outline, last_seen_at)" in definition, f"migration {VERSION} indexes it: {definition}"
