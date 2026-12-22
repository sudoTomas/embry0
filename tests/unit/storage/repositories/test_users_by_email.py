"""A users row is found, and re-bound at sign-in, by an address only while there is one and it is ASCII on both
sides (question cards step 3b): an empty address names no row, and neither does one that case folding past ASCII
makes equal to another (U+212A KELVIN SIGN lowers to "k", in Python and in Postgres alike)."""

from __future__ import annotations

import pytest

from embry0.storage.database import DatabasePool
from embry0.storage.repositories.users import UsersRepository

pytestmark = [pytest.mark.requires_postgres, pytest.mark.asyncio]

KELVIN_KATE = "Kate@example.com"


def _says_whether_verified() -> None:
    import inspect

    assert "email_verified" in inspect.signature(UsersRepository.upsert_login).parameters, (
        "a sign-in says nothing of whether the identity provider verified its address"
    )


async def test_an_empty_address_names_no_user_and_takes_no_row_at_sign_in(db_with_migrations: DatabasePool) -> None:
    users = UsersRepository(db_with_migrations)
    first = await users.upsert_login(auth0_sub="sub|first", email="", name="First", tier="admin")
    assert await users.get_by_email("") is None, "an empty address named a user"
    assert await users.get_by_email("  ") is None, "a blank address named a user"
    second = await users.upsert_login(auth0_sub="sub|second", email="", name="Second", tier="operator")
    assert second.id != first.id, f"a second sign-in with no email took the first one's row {first.id}"
    kept = await users.get(first.id)
    assert kept is not None and (kept.auth0_sub, kept.tier) == ("sub|first", "admin"), (
        f"the first sign-in's row changed hands: {kept}"
    )


async def test_an_address_that_only_folds_to_another_names_no_user_and_takes_no_row(
    db_with_migrations: DatabasePool,
) -> None:
    users = UsersRepository(db_with_migrations)
    kate = await users.upsert_login(auth0_sub="sub|kate", email="kate@example.com", name="Kate", tier="admin")
    assert await users.get_by_email("KATE@example.com") == kate, "Kate's own address, in another ASCII case"
    assert await users.get_by_email(KELVIN_KATE) is None, f"{KELVIN_KATE!r} named Kate's row"
    folded = await users.upsert_login(auth0_sub="sub|folded", email=KELVIN_KATE, name="Folded", tier="none")
    assert folded.id != kate.id, f"a sign-in with {KELVIN_KATE!r} took Kate's row"
    still = await users.get(kate.id)
    assert still is not None and (still.auth0_sub, still.tier) == ("sub|kate", "admin"), (
        f"a sign-in with {KELVIN_KATE!r} changed Kate's row: {still}"
    )
    assert await users.get_by_email(KELVIN_KATE) == folded, "an address that is not ASCII names its own row exactly"
    assert await users.get_by_email("kate@example.com") == still, "and Kate's names hers"


async def test_a_stored_address_that_is_not_ascii_is_found_by_no_ascii_one(db_with_migrations: DatabasePool) -> None:
    users = UsersRepository(db_with_migrations)
    folded = await users.upsert_login(auth0_sub="sub|folded", email=KELVIN_KATE, name="Folded", tier="admin")
    assert await users.get_by_email("kate@example.com") is None, f"Kate's address named the row of {KELVIN_KATE!r}"
    kate = await users.upsert_login(auth0_sub="sub|kate", email="kate@example.com", name="Kate", tier="operator")
    assert kate.id != folded.id, f"Kate's sign-in took the row of {KELVIN_KATE!r}"
    kept = await users.get(folded.id)
    assert kept is not None and (kept.auth0_sub, kept.tier) == ("sub|folded", "admin"), (
        f"Kate's sign-in changed the row of {KELVIN_KATE!r}: {kept}"
    )


@pytest.mark.parametrize(
    ("verified", "rebinds"),
    [pytest.param(True, True, id="verified"), pytest.param(False, False, id="not-verified")],
)
async def test_a_new_subject_takes_an_existing_user_s_row_only_with_a_verified_address(
    db_with_migrations: DatabasePool, verified: bool, rebinds: bool
) -> None:
    """A sign-in whose subject embry0 has not seen re-binds the row of the user with its address only when the
    identity provider verified that address. Otherwise it is a user of its own, with no address, since Kate's row
    holds hers, and Kate's row, tier and subject are as they were."""
    _says_whether_verified()
    users = UsersRepository(db_with_migrations)
    kate = await users.upsert_login(
        auth0_sub="sub|kate", email="kate@example.com", name="Kate", tier="admin", email_verified=True
    )
    signed = await users.upsert_login(
        auth0_sub="sub|new", email="KATE@example.com", name="New", tier="operator", email_verified=verified
    )
    still = await users.get(kate.id)
    assert still is not None
    if rebinds:
        assert signed.id == kate.id and still.auth0_sub == "sub|new", "a verified identity migration re-binds"
    else:
        assert signed.id != kate.id, f"a sign-in with an address it did not verify took Kate's row {kate.id}"
        assert (still.auth0_sub, still.tier, still.email) == ("sub|kate", "admin", "kate@example.com"), (
            f"the unverified sign-in changed Kate's row: {still}"
        )
        assert signed.email == "", f"the new user was given Kate's address: {signed.email!r}"


async def test_a_sign_in_with_no_word_on_its_address_takes_no_row(db_with_migrations: DatabasePool) -> None:
    """A provider that says nothing of ``email_verified`` is not taken to have verified the address."""
    users = UsersRepository(db_with_migrations)
    kate = await users.upsert_login(auth0_sub="sub|kate", email="kate@example.com", name="Kate", tier="admin")
    signed = await users.upsert_login(auth0_sub="sub|new", email="kate@example.com", name="New", tier="operator")
    assert signed.id != kate.id, f"a sign-in whose address nobody verified took Kate's row {kate.id}"
    assert (await users.get(kate.id)).auth0_sub == "sub|kate", "Kate's row changed hands"


async def test_an_existing_subject_keeps_its_row_whatever_its_address(db_with_migrations: DatabasePool) -> None:
    """A sign-in is its subject's row, verified or not: it moves to a new address no one holds, and keeps its own
    when the one it claims is another user's."""
    _says_whether_verified()
    users = UsersRepository(db_with_migrations)
    kate = await users.upsert_login(auth0_sub="sub|kate", email="kate@example.com", name="Kate", tier="operator")
    await users.upsert_login(
        auth0_sub="sub|ann", email="ann@example.com", name="Ann", tier="operator", email_verified=True
    )
    moved = await users.upsert_login(auth0_sub="sub|kate", email="kate@new.example", name="Kate", tier="operator")
    assert (moved.id, moved.email) == (kate.id, "kate@new.example"), f"Kate's own sign-in: {moved}"
    claimed = await users.upsert_login(
        auth0_sub="sub|kate", email="ann@example.com", name="Kate", tier="operator", email_verified=True
    )
    assert (claimed.id, claimed.email) == (kate.id, "kate@new.example"), (
        f"Kate's row took the address Ann's holds: {claimed}"
    )
    ann = await users.get_by_email("ann@example.com")
    assert ann is not None and ann.auth0_sub == "sub|ann", f"Ann's row changed: {ann}"


async def test_a_sign_in_records_whether_its_address_is_verified(db_with_migrations: DatabasePool) -> None:
    """Each sign-in writes whether the identity provider verified the address it records; one whose claimed address
    is another user's keeps its own address, and that address's flag."""
    _says_whether_verified()
    users = UsersRepository(db_with_migrations)
    kate = await users.upsert_login(
        auth0_sub="sub|kate", email="kate@example.com", name="Kate", tier="operator", email_verified=True
    )
    assert getattr(kate, "email_verified", None) is True, f"the row records nothing of a verified address: {kate}"
    again = await users.upsert_login(auth0_sub="sub|kate", email="kate@example.com", name="Kate", tier="operator")
    assert again.email_verified is False, f"a sign-in that did not verify the address left it verified: {again}"
    await users.upsert_login(auth0_sub="sub|ann", email="ann@example.com", name="Ann", tier="operator")
    await users.upsert_login(
        auth0_sub="sub|kate", email="kate@example.com", name="Kate", tier="operator", email_verified=True
    )
    claimed = await users.upsert_login(
        auth0_sub="sub|kate", email="ann@example.com", name="Kate", tier="operator", email_verified=False
    )
    assert (claimed.email, claimed.email_verified) == ("kate@example.com", True), (
        f"claiming Ann's address changed what Kate's row records of its own: {claimed}"
    )
    new = await users.upsert_login(auth0_sub="sub|new", email="ann@example.com", name="New", tier="none")
    assert (new.email, new.email_verified) == ("", False), f"a new user claiming Ann's address: {new}"


async def test_a_row_holding_a_person_s_address_unverified_gives_it_up_at_its_next_unverified_sign_in(
    db_with_migrations: DatabasePool,
) -> None:
    """A row that already holds a person's address unverified (one migration 178 left unverified, or one that took the
    address before the person was added) does not keep it at its next sign-in that is not verified: an address a
    person holds is never an unverified sign-in's."""
    from embry0.storage.repositories.people import PeopleRepository

    users = UsersRepository(db_with_migrations)
    row = await users.upsert_login(
        auth0_sub="sub|early", email="pat@example.com", name="Early", tier="operator", email_verified=False
    )
    assert row.email == "pat@example.com", f"set-up: no person holds it yet: {row}"
    await PeopleRepository(db_with_migrations).create({"name": "pat", "email": "pat@example.com"}, actor="t")
    again = await users.upsert_login(
        auth0_sub="sub|early", email="pat@example.com", name="Early", tier="operator", email_verified=False
    )
    assert (again.email, again.email_verified) == ("", False), f"the row kept Pat's address unverified: {again}"
