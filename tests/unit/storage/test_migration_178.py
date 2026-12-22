"""Migration 178: ``users.email_verified``, whether the identity provider verified a user's address (question cards
step 3b). Only a verified address names the person with it. A row from before the migration is taken as verified,
keeping the matching it had until its next sign-in rewrites the flag, unless its address is a person's who is not
linked to it: that row could be anyone's, so it is left unverified and its sessions end. A new row is not verified
until a sign-in says so. The number is ``VERSION`` alone.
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


@pytest.mark.requires_postgres
@pytest.mark.asyncio
async def test_a_row_from_before_holding_a_person_s_address_not_linked_to_it_is_left_unverified_and_signed_out(
    db_with_migrations: DatabasePool,
) -> None:
    """embry0 never recorded how a row from before got its address, so a row whose address is a person's who is not
    linked to it (an unlinked person's, or another user's person's) is not taken as verified, and its sessions end
    (``session_epoch`` moves on once, however often the migration runs). A row whose address is its own person's, or
    no person's, keeps its matching. Addresses compare as embry0 compares them: ASCII case folded, anything else
    exact, so an address that only folds past ASCII to a person's is not that person's."""
    db = db_with_migrations
    sql = _sql()
    await db.execute("ALTER TABLE users DROP COLUMN IF EXISTS email_verified")
    rows = {
        "usr-linked": "linked@example.com",  # their own person's address
        "usr-unlinked": "Ann@Example.com",  # an unlinked person's, in another case
        "usr-elses": "bo@example.com",  # the person linked to usr-linked2 holds it
        "usr-linked2": "bo2@example.com",
        "usr-plain": "plain@example.com",  # no person's
        "usr-folded": "kate@example.com",  # a person holds K(elvin)ate@, which folds to it only past ASCII
        "usr-none": "",
    }
    for uid, email in rows.items():
        await db.execute("INSERT INTO users (id, auth0_sub, email, tier) VALUES ($1, $1, $2, 'operator')", uid, email)
    await db.execute(
        "INSERT INTO people (id, name, email, user_id) VALUES "
        "('per-linked', 'Linked', 'linked@example.com', 'usr-linked'), "
        "('per-ann', 'Ann', 'ann@example.com', NULL), "
        "('per-bo', 'Bo', 'bo@example.com', 'usr-linked2'), "
        "('per-kate', 'Kate', $1, NULL)",
        "\u212aate@example.com",
    )
    epochs = {r["id"]: r["session_epoch"] for r in await db.fetch("SELECT id, session_epoch FROM users")}
    await db.execute(sql)
    await db.execute(sql)  # it runs twice
    after = {
        r["id"]: (r["email_verified"], r["session_epoch"] - epochs[r["id"]])
        for r in await db.fetch("SELECT id, email_verified, session_epoch FROM users")
    }
    assert after == {
        "usr-linked": (True, 0),
        "usr-unlinked": (False, 1),
        "usr-elses": (False, 1),
        "usr-linked2": (True, 0),
        "usr-plain": (True, 0),
        "usr-folded": (True, 0),
        "usr-none": (True, 0),
    }, f"(verified, sessions ended) by row: {after}"
    listed = {u.id for u in await UsersRepository(db).list_users(limit=50, offset=0, email_verified=False)}
    assert listed == {"usr-unlinked", "usr-elses"}, f"the rows an admin is told to review: {listed}"
