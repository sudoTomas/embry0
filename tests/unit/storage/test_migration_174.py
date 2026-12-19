"""Migration 174: a merge approval a person said they saw (question cards step 3b, plan decision 4).

Hold on a merge card means "acknowledged": who saw the pending ask, and when. It decides nothing, and a later
acknowledgement overwrites both. The number is ``VERSION`` alone.
"""

from __future__ import annotations

import pytest

from embry0.storage.database import DatabasePool
from embry0.storage.migrations.runner import MIGRATIONS

#: This migration's number.
VERSION = 174


def test_the_acknowledged_migration_is_the_last_entry() -> None:
    """The newest migration owns this assertion; it passes to the next one
    (it came from tests/unit/storage/test_migration_173.py)."""
    assert MIGRATIONS[-1][0] == VERSION, f"migration {VERSION} must record who acknowledged a merge approval"
    assert [v for v, _, _ in MIGRATIONS].count(VERSION) == 1, f"migration {VERSION} must be listed once"


@pytest.mark.requires_postgres
@pytest.mark.asyncio
async def test_a_merge_approval_keeps_who_acknowledged_it_and_when(db_with_migrations: DatabasePool) -> None:
    columns = {
        row["column_name"]: (row["data_type"], row["is_nullable"])
        for row in await db_with_migrations.fetch(
            "SELECT column_name, data_type, is_nullable FROM information_schema.columns "
            "WHERE table_name = 'merge_approvals'"
        )
    }
    assert columns.get("acknowledged_by") == ("text", "YES"), "merge_approvals.acknowledged_by, nullable text"
    assert columns.get("acknowledged_at") == ("timestamp with time zone", "YES"), (
        "merge_approvals.acknowledged_at, a nullable time"
    )


@pytest.mark.requires_postgres
@pytest.mark.asyncio
async def test_the_migration_runs_twice(db_with_migrations: DatabasePool) -> None:
    listed = [s for v, _, s in MIGRATIONS if v == VERSION]
    assert len(listed) == 1, f"migration {VERSION} is listed {len(listed)} times"
    (sql,) = listed
    await db_with_migrations.execute(sql)
    await db_with_migrations.execute(sql)
