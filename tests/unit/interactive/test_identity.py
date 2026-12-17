"""Who a Teams account is: identity mapping (spec 2026-12-10, section 9)."""

from __future__ import annotations

import importlib
from types import SimpleNamespace
from typing import Any

import pytest

from embry0.interactive.channel import Address, ChannelError, PlatformIdentity

OBJECT_ID = "00000000-aaaa-bbbb-cccc-000000000001"
ACTOR = PlatformIdentity(kind="teams", value=OBJECT_ID, user_id="29:1Pat")
ADDRESS = Address(
    conversation_ref="",
    channel="teams",
    kind="personal",
    conversation_id="a:1PersonalChat",
    service_url="https://smba.trafficmanager.net/emea/",
    tenant_id="11111111-2222-3333-4444-555555555555",
)


def _identity() -> Any:
    try:
        return importlib.import_module("embry0.interactive.identity")
    except ModuleNotFoundError:
        pytest.fail("embry0.interactive.identity maps a chat account to a person (question cards step 3a)")


def _person(person_id: str = "per-0123456789ab", *, disabled: bool = False) -> Any:
    return SimpleNamespace(id=person_id, disabled=disabled, identities=())


class _People:
    def __init__(self, *, held: Any = None, by_email: dict[str, Any] | None = None, refuse: Any = None) -> None:
        self.held = held
        self.emails = by_email or {}
        self.refuse = refuse
        self.added: list[tuple[str, str, str, str, str | None]] = []

    async def by_identity(self, kind: str, value: str) -> Any:
        return self.held if (kind, value) == ("teams", OBJECT_ID) else None

    async def by_email(self, email: str) -> Any:
        return self.emails.get(email.lower())

    async def add_identity(self, person_id: str, kind: str, value: str, *, actor: str, via: str | None = None) -> Any:
        if self.refuse is not None:
            raise self.refuse()
        self.added.append((person_id, kind, value, actor, via))
        return _person(person_id)


def _lookup(account: dict[str, Any] | Exception) -> tuple[Any, list[Any]]:
    asked: list[Any] = []

    async def lookup(address: Address, actor: PlatformIdentity) -> dict[str, Any]:
        asked.append((address, actor))
        if isinstance(account, Exception):
            raise account
        return account

    return lookup, asked


async def test_an_account_a_person_already_holds_is_theirs_without_a_lookup() -> None:
    lookup, asked = _lookup({"email": "pat@example.com"})
    people = _People(held=_person())
    who = await _identity().IdentityMapper(people=people, lookup=lookup).identify(ACTOR, ADDRESS)
    assert who.person_id == "per-0123456789ab"
    assert asked == [] and people.added == [], "an account already held is not looked up or linked again"


async def test_an_unknown_account_whose_email_is_one_person_s_is_linked_to_them_audited_via_the_install() -> None:
    lookup, asked = _lookup({"email": "Pat@Example.com", "userPrincipalName": "pat@corp.example", "name": "Pat"})
    people = _People(by_email={"pat@example.com": _person()})
    who = await _identity().IdentityMapper(people=people, lookup=lookup).identify(ACTOR, ADDRESS)
    assert (who.person_id, who.email, who.name) == ("per-0123456789ab", "Pat@Example.com", "Pat")
    assert people.added == [("per-0123456789ab", "teams", OBJECT_ID, "system", "teams-install")]
    assert asked == [(ADDRESS, ACTOR)], "the member lookup is asked about the account, in its conversation"


async def test_the_sign_in_name_stands_in_for_a_missing_email() -> None:
    lookup, _ = _lookup({"userPrincipalName": "pat@example.com", "name": "Pat"})
    people = _People(by_email={"pat@example.com": _person()})
    who = await _identity().IdentityMapper(people=people, lookup=lookup).identify(ACTOR, ADDRESS)
    assert who.person_id == "per-0123456789ab"


@pytest.mark.parametrize(
    ("emails", "account"),
    [
        ({}, {"email": "dee@example.com", "name": "Dee"}),
        ({"dee@example.com": _person(disabled=True)}, {"email": "dee@example.com", "name": "Dee"}),
        ({"dee@example.com": _person()}, {"name": "Dee"}),
    ],
    ids=["no-person-has-the-email", "the-person-is-disabled", "no-email-given"],
)
async def test_an_account_no_person_can_be_found_for_maps_to_nobody(
    emails: dict[str, Any], account: dict[str, Any]
) -> None:
    lookup, _ = _lookup(account)
    people = _People(by_email=emails)
    who = await _identity().IdentityMapper(people=people, lookup=lookup).identify(ACTOR, ADDRESS)
    assert who.person_id is None and who.name == "Dee"
    assert people.added == [], "embry0 links nobody, and makes no person"


@pytest.mark.parametrize(
    "failure", [ChannelError("HTTP 403"), RuntimeError("anything else")], ids=["channel-error", "other-error"]
)
async def test_a_lookup_that_fails_links_nobody(failure: Exception) -> None:
    """Whatever the lookup raises links nobody, and is not raised: the install it came with is still stored."""
    lookup, _ = _lookup(failure)
    people = _People(by_email={"pat@example.com": _person()})
    who = await _identity().IdentityMapper(people=people, lookup=lookup).identify(ACTOR, ADDRESS)
    assert who.person_id is None and people.added == []


def _conflict() -> Exception:
    from embry0.storage.repositories.people import PersonConflict

    return PersonConflict("identity")


def _invalid() -> Exception:
    from embry0.services.people import PersonInvalid

    return PersonInvalid("value", "a teams identity is one word of plain text")


@pytest.mark.parametrize("refuse", [_conflict, _invalid], ids=["taken-meanwhile", "not-an-identity"])
async def test_an_identity_that_cannot_be_added_links_nobody(refuse: Any) -> None:
    lookup, _ = _lookup({"email": "pat@example.com", "name": "Pat"})
    people = _People(by_email={"pat@example.com": _person()}, refuse=refuse)
    who = await _identity().IdentityMapper(people=people, lookup=lookup).identify(ACTOR, ADDRESS)
    assert (who.person_id, who.email) == (None, "pat@example.com")


@pytest.mark.parametrize("actor", [None, PlatformIdentity(kind="teams", value="", user_id="29:1Pat")])
async def test_an_account_with_no_object_id_is_nobody(actor: Any) -> None:
    lookup, asked = _lookup({"email": "pat@example.com"})
    who = await _identity().IdentityMapper(people=_People(), lookup=lookup).identify(actor, ADDRESS)
    assert who.person_id is None and asked == []
