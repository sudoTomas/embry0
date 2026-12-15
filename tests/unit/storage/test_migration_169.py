"""Migration 169: an index on ``leads (state, lower(repo), kind)`` (#797).

The scout reads the leads a new finding could repeat by ``lower(repo)``, as a
lead's id holds the repository lower-cased, and the plain (state, repo, kind)
index cannot serve that. The number is ``VERSION`` alone.
"""

from __future__ import annotations

import pytest

from embry0.storage.database import DatabasePool
from embry0.storage.migrations.runner import MIGRATIONS

#: This migration's number.
VERSION = 169


def test_the_lower_repo_index_migration_is_the_last_entry() -> None:
    """The newest migration owns this assertion; it passes to the next one
    (it came from tests/unit/storage/test_migration_168.py)."""
    assert MIGRATIONS[-1][0] == VERSION, f"migration {VERSION} must add the lower(repo) index"
    assert [v for v, _, _ in MIGRATIONS].count(VERSION) == 1, f"migration {VERSION} must be listed once"


@pytest.mark.requires_postgres
@pytest.mark.asyncio
async def test_the_index_is_on_state_the_lower_cased_repository_and_kind(db_with_migrations: DatabasePool) -> None:
    definition = await db_with_migrations.fetchval(
        "SELECT indexdef FROM pg_indexes WHERE tablename = 'leads' AND indexname = 'idx_leads_state_lower_repo_kind'"
    )
    assert definition and "(state, lower(repo), kind)" in definition, (
        f"migration {VERSION} adds the index: {definition}"
    )
