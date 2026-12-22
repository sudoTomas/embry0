"""Migration 177: a users email is unique without case while ASCII, exactly otherwise, and only when there is one
(question cards step 3b).

``UsersRepository`` matches an address the same way, so a sign-in whose ID token carries no email keeps a row of its
own, and so does an address that only case folding past ASCII makes equal to another (U+212A KELVIN SIGN lowers to
"k"). The one unique index on ``LOWER(email)`` refused both. The number is ``VERSION`` alone.
"""

from __future__ import annotations

import pytest

from embry0.storage.database import DatabasePool
from embry0.storage.migrations.runner import MIGRATIONS
from embry0.storage.repositories.users import UsersRepository

#: This migration's number.
VERSION = 177


def test_the_users_email_migration_is_listed_once() -> None:
    """The "last entry" assertion passed to tests/unit/storage/test_migration_178.py."""
    assert [v for v, _, _ in MIGRATIONS].count(VERSION) == 1, f"migration {VERSION} must be listed once"


@pytest.mark.requires_postgres
@pytest.mark.asyncio
async def test_two_sign_ins_with_no_email_are_two_users_and_an_email_stays_one_user(
    db_with_migrations: DatabasePool,
) -> None:
    users = UsersRepository(db_with_migrations)
    first = await users.upsert_login(auth0_sub="sub|first", email="", name="First", tier="operator")
    second = await users.upsert_login(auth0_sub="sub|second", email="", name="Second", tier="admin")
    assert first.id != second.id, f"the second sign-in with no email took the first one's row {first.id}"
    assert (await users.get(first.id)).auth0_sub == "sub|first", "the first sign-in's row is still its own"
    await users.upsert_login(auth0_sub="sub|ann", email="ann@example.com", name="Ann", tier="operator")
    with pytest.raises(Exception, match="uq_users_email_ascii"):
        await db_with_migrations.execute(
            "INSERT INTO users (id, auth0_sub, email, tier) VALUES ('usr-twin', 'sub|twin', 'ANN@example.com', 'none')"
        )
        pytest.fail("a second users row took an address another row holds, in another case")
    # Kate's ASCII address and one with U+212A KELVIN SIGN for its K, which Postgres's LOWER() folds to "k": two
    # addresses, two rows, where the one index on LOWER(email) took them for the same.
    await users.upsert_login(auth0_sub="sub|kate", email="kate@example.com", name="Kate", tier="operator")
    kelvin = "\u212aate@example.com"
    await db_with_migrations.execute(
        "INSERT INTO users (id, auth0_sub, email, tier) VALUES ('usr-kelvin', 'sub|kelvin', $1, 'none')", kelvin
    )
    with pytest.raises(Exception, match="uq_users_email_other"):
        await db_with_migrations.execute(
            "INSERT INTO users (id, auth0_sub, email, tier) VALUES ('usr-kelvin2', 'sub|kelvin2', $1, 'none')", kelvin
        )
        pytest.fail("a second users row took an address that is not ASCII, exactly as another row holds it")


@pytest.mark.requires_postgres
@pytest.mark.asyncio
async def test_the_migration_runs_twice(db_with_migrations: DatabasePool) -> None:
    listed = [s for v, _, s in MIGRATIONS if v == VERSION]
    assert len(listed) == 1, f"migration {VERSION} is listed {len(listed)} times"
    (sql,) = listed
    await db_with_migrations.execute(sql)
    await db_with_migrations.execute(sql)
    names = {
        r["indexname"]
        for r in await db_with_migrations.fetch("SELECT indexname FROM pg_indexes WHERE tablename = 'users'")
    }
    assert {"uq_users_email_ascii", "uq_users_email_other"} <= names and "uq_users_email_lower" not in names, names
