"""Migration 178: ``users.email_verified``, whether the identity provider verified a user's address (question cards
step 3b). Only a verified address names the person with it. A row from before the migration is taken as verified,
keeping the matching it had until its next sign-in rewrites the flag; a new row is not, until a sign-in says so. The
number is ``VERSION`` alone.
"""

from __future__ import annotations

import pytest

from embry0.storage.database import DatabasePool
from embry0.storage.migrations.runner import MIGRATIONS
from embry0.storage.repositories.users import UsersRepository

#: This migration's number.
VERSION = 178


def test_the_verified_address_migration_is_the_last_entry() -> None:
    """The newest migration owns this assertion; it passes to the next one
    (it came from tests/unit/storage/test_migration_177.py)."""
    assert MIGRATIONS[-1][0] == VERSION, f"migration {VERSION} must record whether a user's address is verified"
    assert [v for v, _, _ in MIGRATIONS].count(VERSION) == 1, f"migration {VERSION} must be listed once"


def _sql() -> str:
    listed = [s for v, _, s in MIGRATIONS if v == VERSION]
    assert len(listed) == 1, f"migration {VERSION} is listed {len(listed)} times"
    return listed[0]


@pytest.mark.requires_postgres
@pytest.mark.asyncio
async def test_a_row_from_before_is_taken_as_verified_and_a_new_one_is_not(db_with_migrations: DatabasePool) -> None:
    """A row the migration finds keeps the matching it had (verified) until its next sign-in; a row written after it
    is not verified unless a sign-in says so."""
    db = db_with_migrations
    sql = _sql()
    await db.execute("ALTER TABLE users DROP COLUMN IF EXISTS email_verified")
    await db.execute(
        "INSERT INTO users (id, auth0_sub, email, tier) VALUES ('usr-before', 'sub|before', 'before@example.com', 'none')"
    )
    await db.execute(sql)
    await db.execute(sql)  # it runs twice
    before = await db.fetchval("SELECT email_verified FROM users WHERE id = 'usr-before'")
    await db.execute(
        "INSERT INTO users (id, auth0_sub, email, tier) VALUES ('usr-after', 'sub|after', 'after@example.com', 'none')"
    )
    after = await db.fetchval("SELECT email_verified FROM users WHERE id = 'usr-after'")
    assert (before, after) == (True, False), f"a row from before reads {before}, one written after {after}"
    row = await UsersRepository(db).get("usr-before")
    assert row is not None and row.email_verified is True, f"the row as read: {row}"
