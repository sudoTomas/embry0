"""Who a Teams account is: identity mapping (spec 2026-12-10, sections 9 and 15).

An install event's account is taken only as the platform's own record of the sender confirms it: a captured token
lets anyone send an event of their own making.
"""

from __future__ import annotations

import importlib
from types import SimpleNamespace
from typing import Any

import pytest

from embry0.interactive.channel import Address, ChannelError, PlatformIdentity

OBJECT_ID = "00000000-aaaa-bbbb-cccc-000000000001"
OTHER_ID = "00000000-aaaa-bbbb-cccc-000000000002"
TENANT = "11111111-2222-3333-4444-555555555555"
ACTOR = PlatformIdentity(kind="teams", value=OBJECT_ID, user_id="29:1Pat")
ADDRESS = Address(
    conversation_ref="",
    channel="teams",
    kind="personal",
    conversation_id="a:1PersonalChat",
    service_url="https://smba.trafficmanager.net/emea/",
    tenant_id=TENANT,
)


def _identity() -> Any:
    import dataclasses

    try:
        module = importlib.import_module("embry0.interactive.identity")
    except ModuleNotFoundError:
        pytest.fail("embry0.interactive.identity maps a chat account to a person (question cards step 3a)")
    if "checked" not in {f.name for f in dataclasses.fields(module.Identified)}:
        pytest.fail("identity mapping says whether the platform's record confirmed the account (step 3a, checked)")
    return module


def _record(**over: Any) -> dict[str, Any]:
    """The platform's record of the sender: Pat, a member of the directory, in the configured tenant."""
    return {
        "id": "29:1Pat",
        "aadObjectId": OBJECT_ID,
        "tenantId": TENANT,
        "email": "Pat@Example.com",
        "userPrincipalName": "pat@corp.example",
        "name": "Pat",
        "userRole": "user",
    } | over


def _person(
    person_id: str = "per-0123456789ab", *, disabled: bool = False, identities: Any = (), email: str = "pat@example.com"
) -> Any:
    return SimpleNamespace(id=person_id, disabled=disabled, identities=tuple(identities), email=email)


class _People:
    def __init__(self, *, held: Any = None, by_email: dict[str, Any] | None = None, refuse: Any = None) -> None:
        self.held = held
        self.emails = by_email or {}
        self.refuse = refuse
        self.added: list[tuple[str, str, str, str, str | None]] = []

    async def by_identity(self, kind: str, value: str) -> Any:
        return self.held if (kind, value.lower()) == ("teams", OBJECT_ID) else None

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


async def _identify(people: Any, account: Any, actor: Any = ACTOR, **mapper: Any) -> Any:
    lookup, _ = _lookup(account)
    return await _identity().IdentityMapper(people=people, lookup=lookup, **mapper).identify(actor, ADDRESS)


async def test_an_account_a_person_holds_is_theirs_once_the_platform_confirms_it() -> None:
    lookup, asked = _lookup(_record())
    people = _People(held=_person())
    who = await _identity().IdentityMapper(people=people, lookup=lookup).identify(ACTOR, ADDRESS)
    assert (who.person_id, who.checked) == ("per-0123456789ab", True)
    assert asked == [(ADDRESS, ACTOR)], "even a held account is checked against the platform's record of the sender"
    assert people.added == [], "an account already held is not linked again"


async def test_an_unknown_member_whose_email_is_one_person_s_is_linked_to_them_audited_via_the_install() -> None:
    people = _People(by_email={"pat@example.com": _person()})
    who = await _identify(people, _record())
    assert (who.person_id, who.email, who.name, who.role) == ("per-0123456789ab", "Pat@Example.com", "Pat", "user")
    assert (who.object_id, who.user_id, who.checked) == (OBJECT_ID, "29:1Pat", True)
    assert people.added == [("per-0123456789ab", "teams", OBJECT_ID, "system", "teams-install")]


@pytest.mark.parametrize(
    ("record", "why"),
    [
        (_record(aadObjectId=OTHER_ID), "the record is another account's than the event names"),
        (_record(aadObjectId=OBJECT_ID.upper(), tenantId="99999999-2222-3333-4444-555555555555"), "another tenant"),
        (_record(tenantId=None), "no tenant"),
        (_record(aadObjectId=None), "no object id"),
        (ChannelError("HTTP 404"), "the sender is no member of the conversation"),
        (RuntimeError("anything else"), "the lookup failed otherwise"),
    ],
    ids=["other-account", "other-tenant", "no-tenant", "no-object-id", "not-a-member", "lookup-failed"],
)
async def test_an_install_the_platform_does_not_confirm_is_not_checked_and_links_nobody(record: Any, why: str) -> None:
    """A captured token lets anyone send an install of their own making: only the platform's record says whose."""
    people = _People(held=_person(), by_email={"pat@example.com": _person()})
    who = await _identify(people, record)
    assert (who.person_id, who.checked, who.object_id) == (None, False, ""), f"not checked when {why}"
    assert people.added == []


async def test_the_object_id_is_compared_without_regard_to_case() -> None:
    who = await _identify(_People(held=_person()), _record(aadObjectId=OBJECT_ID.upper()))
    assert who.person_id == "per-0123456789ab"


async def test_the_tenant_is_the_configured_one_when_the_mapper_is_given_it() -> None:
    async def configured() -> str:
        return "99999999-2222-3333-4444-555555555555"

    who = await _identify(_People(held=_person()), _record(), tenant=configured)
    assert who.checked is False, "a record of another tenant than the configured one is not the sender's"


@pytest.mark.parametrize(
    ("record", "role"),
    [
        (_record(userRole="guest"), "guest"),
        (_record(userRole=None, userPrincipalName="pat_example.com#EXT#@corp.example"), "guest"),
        (_record(userRole="anonymous"), "guest"),
        (_record(userRole=None), "guest"),
        (_record(userRole="User"), "guest"),
        (_record(userRole="user"), "user"),
    ],
    ids=["guest", "guest-by-sign-in-name", "anonymous", "role-not-given", "another-spelling", "member"],
)
async def test_only_a_member_s_email_links_an_account_by_itself(record: Any, role: str) -> None:
    """A guest's email is the address it was invited with, not proof of the mailbox: it is listed for an admin. Only
    a role Teams names ``user`` is a member's; a role not given counts as a guest's."""
    people = _People(by_email={"pat@example.com": _person()})
    who = await _identify(people, record)
    assert (who.role, who.checked) == (role, True)
    linked = role == "user"
    assert (who.person_id is not None, bool(people.added)) == (linked, linked)


async def test_a_person_with_a_teams_identity_is_not_given_a_second_one_by_email() -> None:
    """Another account with their email is listed for an admin: it takes nothing of theirs by itself."""
    holder = _person(identities=[SimpleNamespace(kind="teams", value=OTHER_ID)])
    people = _People(by_email={"pat@example.com": holder})
    who = await _identify(people, _record())
    assert (who.person_id, who.checked, people.added) == (None, True, [])


async def test_the_sign_in_name_stands_in_for_a_missing_email() -> None:
    people = _People(by_email={"pat@corp.example": _person()})
    who = await _identify(people, _record(email=None))
    assert who.person_id == "per-0123456789ab"


async def test_only_an_ascii_email_is_compared() -> None:
    """The database's case folding makes some other characters ASCII (the Kelvin sign lowers to k): such an email
    is not compared at all."""
    kelvin = "Kate@example.com"
    people = _People(by_email={"kate@example.com": _person()})
    who = await _identify(people, _record(email=kelvin, userPrincipalName=kelvin))
    assert (who.person_id, who.email, people.added) == (None, "", [])
    assert _identity().email_of({"email": kelvin}) == ""
    assert _identity().email_of({"email": " pat@example.com "}) == "pat@example.com"


@pytest.mark.parametrize(
    ("emails", "record"),
    [
        ({}, _record(email="dee@example.com", userPrincipalName=None, name="Dee")),
        ({"dee@example.com": _person(disabled=True)}, _record(email="dee@example.com", name="Dee")),
        ({"dee@example.com": _person()}, _record(email=None, userPrincipalName=None, name="Dee")),
    ],
    ids=["no-person-has-the-email", "the-person-is-disabled", "no-email-given"],
)
async def test_an_account_no_person_can_be_found_for_maps_to_nobody(emails: dict[str, Any], record: Any) -> None:
    people = _People(by_email=emails)
    who = await _identify(people, record)
    assert (who.person_id, who.name, who.checked) == (None, "Dee", True)
    assert people.added == [], "embry0 links nobody, and makes no person"


async def test_an_account_a_disabled_person_holds_maps_to_nobody() -> None:
    who = await _identify(_People(held=_person(disabled=True)), _record())
    assert (who.person_id, who.checked) == (None, True)


def _conflict() -> Exception:
    from embry0.storage.repositories.people import PersonConflict

    return PersonConflict("identity")


def _invalid() -> Exception:
    from embry0.services.people import PersonInvalid

    return PersonInvalid("value", "a teams identity is one word of plain text")


@pytest.mark.parametrize("refuse", [_conflict, _invalid], ids=["taken-meanwhile", "not-an-identity"])
async def test_an_identity_that_cannot_be_added_links_nobody(refuse: Any) -> None:
    people = _People(by_email={"pat@example.com": _person()}, refuse=refuse)
    who = await _identify(people, _record())
    assert (who.person_id, who.email) == (None, "Pat@Example.com")


async def test_an_identity_the_same_person_was_given_meanwhile_is_theirs() -> None:
    """Teams sends two events for one install: the second to link the account finds the first did."""
    pat = _person()

    class Raced(_People):
        async def add_identity(self, *args: Any, **kwargs: Any) -> Any:
            self.held = pat
            raise _conflict()

    who = await _identify(Raced(by_email={"pat@example.com": pat}), _record())
    assert who.person_id == "per-0123456789ab"


@pytest.mark.parametrize(
    "actor",
    [None, PlatformIdentity(kind="teams", value="", user_id="29:1Pat"), PlatformIdentity("teams", OBJECT_ID, "")],
    ids=["no-actor", "no-object-id", "no-user-id"],
)
async def test_an_account_with_no_ids_is_nobody(actor: Any) -> None:
    lookup, asked = _lookup(_record())
    who = await _identity().IdentityMapper(people=_People(), lookup=lookup).identify(actor, ADDRESS)
    assert (who.person_id, who.checked, asked) == (None, False, [])


@pytest.mark.parametrize(
    "conversation_id",
    ["19:b8577894a63548969c5c92bb9c80c5e1@thread.v2", "19:meeting_abc@thread.v2", "19:channelId@thread.tacv2"],
    ids=["group-chat", "meeting-chat", "channel"],
)
async def test_an_install_in_a_thread_labelled_personal_maps_to_no_one(conversation_id: str) -> None:
    """The conversation id says what the chat is, whatever the event labels it: a thread is nobody's own chat."""
    address = Address(
        conversation_ref="",
        channel="teams",
        kind="personal",
        conversation_id=conversation_id,
        service_url=ADDRESS.service_url,
        tenant_id=TENANT,
    )
    lookup, _ = _lookup(_record())
    people = _People(held=_person(), by_email={"pat@example.com": _person()})
    who = await _identity().IdentityMapper(people=people, lookup=lookup).identify(ACTOR, address)
    assert (who.person_id, who.checked, who.personal, who.object_id) == (None, True, False, ""), (
        "a thread's member is checked but maps to no one, and keeps no object id"
    )
    assert people.added == [], "and nothing is linked by it"


def test_only_a_thread_id_is_taken_for_a_group_s() -> None:
    from embry0.storage.repositories import chat_conversations

    is_thread_id = getattr(chat_conversations, "is_thread_id", None)
    if is_thread_id is None:
        pytest.fail("is_thread_id tells a group chat's, a meeting's or a channel's id from a personal chat's")

    assert is_thread_id("19:B8577894A63548969c5c92bb9c80c5e1@Thread.V2")
    assert not is_thread_id("a:1qhNLqpUtmuI6U35gzjsJn7uRnCkW8NiZALHfN8AMxdbprS1uta2aT")
    assert not is_thread_id(
        "19:0de69e5e-2da8-4cf2-821f-5e6585b2c65b_f32b83bb-4fc8-4db7-b7f5-76cdbbb8aa1c@unq.gbl.spaces"
    ), "Graph's form of a user's one-on-one chat with an app starts with 19: too, and is no thread"


APP_ID = "0f0e0d0c-0000-1111-2222-333344445555"


@pytest.mark.parametrize(
    ("conversation_id", "app_id", "personal"),
    [
        ("a:1PersonalChat", "", True),
        (f"19:{OBJECT_ID}_{APP_ID}@unq.gbl.spaces", APP_ID, True),
        (f"19:{APP_ID.upper()}_{OBJECT_ID}@UNQ.GBL.SPACES", APP_ID, True),
        (f"19:{OBJECT_ID}_{OTHER_ID}@unq.gbl.spaces", APP_ID, False),
        (f"19:{OBJECT_ID}_{APP_ID}@unq.gbl.spaces", "", False),
        (f"19:{OBJECT_ID}_@unq.gbl.spaces", "", False),
        (f"19:{OBJECT_ID}_{APP_ID}_{OTHER_ID}@unq.gbl.spaces", APP_ID, False),
        ("19:b8577894a63548969c5c92bb9c80c5e1@thread", APP_ID, False),
        ("b:1Personal", APP_ID, False),
        ("a:", APP_ID, False),
    ],
    ids=[
        "a-form",
        "app-chat",
        "app-chat-any-case",
        "two-users-chat",
        "app-id-unknown",
        "an-empty-id-and-no-app-id",
        "three-ids",
        "thread-without-a-dot",
        "other-prefix",
        "a-alone",
    ],
)
async def test_only_a_personal_chat_by_a_shape_microsoft_documents_maps(
    conversation_id: str, app_id: str, personal: bool
) -> None:
    """A personal chat is ``a:...``, or Graph's one-on-one chat between this account and the bot; anything else,
    two users' chat included, maps to no one."""

    async def configured() -> str:
        return app_id

    address = Address(
        conversation_ref="",
        channel="teams",
        kind="personal",
        conversation_id=conversation_id,
        service_url=ADDRESS.service_url,
        tenant_id=TENANT,
    )
    lookup, _ = _lookup(_record())
    people = _People(held=_person())
    who = await _identity().IdentityMapper(people=people, lookup=lookup, app_id=configured).identify(ACTOR, address)
    assert (who.personal, who.person_id is not None) == (personal, personal), (
        f"{conversation_id}: personal={who.personal}, mapped to {who.person_id}"
    )


async def test_a_person_whose_email_is_not_ascii_is_never_linked_by_email() -> None:
    """The database folds the Kelvin sign to k: a person stored with it is not the ASCII account's."""
    kelvin = _person(email="\u212aate@example.com")
    people = _People(by_email={"pat@example.com": kelvin})
    who = await _identify(people, _record())
    assert (who.person_id, people.added) == (None, [])


async def test_an_account_an_admin_took_from_a_person_is_not_linked_to_them_by_email() -> None:
    asked: list[tuple[str, str]] = []

    async def declined(person_id: str, object_id: str) -> bool:
        asked.append((person_id, object_id))
        return True

    people = _People(by_email={"pat@example.com": _person()})
    who = await _identify(people, _record(), declined=declined)
    assert (who.person_id, people.added) == (None, [])
    assert asked == [("per-0123456789ab", OBJECT_ID)]
