"""Installing the app for a person (spec 2026-12-10, sections 7.4 and 9), through the stored install event.

The installer asks Graph at most once a day for each person and never again for one who removed the app; the
install event (:func:`record_event`, with identity mapping) then fills in the row it left, so the person has one
conversation. These tests go through ``record_event`` on a real database, never around it: Graph is the only fake.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from embry0.interactive.channel import Address, ChannelEvent, PlatformIdentity, RetryLater
from embry0.interactive.conversations import record_event
from embry0.storage.database import DatabasePool
from embry0.storage.repositories.chat_conversations import ChatConversationsRepository
from embry0.storage.repositories.people import PeopleRepository
from tests.fixtures.chat_declines import decline
from tests.unit.interactive.teams import teams

pytestmark = [pytest.mark.requires_postgres]

START = datetime(2026, 12, 15, 9, 0, tzinfo=UTC)
OID = "00000000-aaaa-bbbb-cccc-000000000001"
PAT = PlatformIdentity(kind="teams", value=OID, user_id="29:1Pat")


class _Graph:
    """Graph's installation calls: what each was asked for, and what it answers."""

    def __init__(self, answer: Any = "requested") -> None:
        self.answer = answer
        self.asked: list[str] = []

    async def install(self, user: str) -> str:
        self.asked.append(user)
        if isinstance(self.answer, Exception):
            raise self.answer
        return str(self.answer)


class _World:
    def __init__(self, db: DatabasePool, graph: _Graph) -> None:
        self.db = db
        self.clock = [START]
        self.graph = graph
        self.people = PeopleRepository(db)
        self.conversations = ChatConversationsRepository(db)
        installer_module = teams("installer")
        assert hasattr(installer_module, "PersonInstaller"), "PersonInstaller installs the app for a person (step 3a)"
        self.installer = installer_module.PersonInstaller(
            graph, self.conversations, self.people, now=lambda: self.clock[0]
        )
        from embry0.interactive.identity import IdentityMapper

        self.looked_up: list[str] = []

        async def lookup(address: Address, actor: PlatformIdentity) -> dict[str, Any]:
            self.looked_up.append(actor.value)
            return {
                "id": actor.user_id,
                "aadObjectId": actor.value,
                "tenantId": address.tenant_id,
                "email": "Pat@Example.com",
                "name": "Pat",
                "userRole": "user",
            }

        self.mapper = IdentityMapper(people=self.people, lookup=lookup)

    async def install_event(self, conversation_id: str = "a:1PatPersonal", actor: PlatformIdentity = PAT) -> Any:
        address = Address(
            conversation_ref="",
            channel="teams",
            kind="personal",
            conversation_id=conversation_id,
            service_url="https://smba.trafficmanager.net/emea/",
            tenant_id="11111111-2222-3333-4444-555555555555",
        )
        event = ChannelEvent(kind="installed", address=address, actor=actor, background=True)
        return await record_event(
            self.conversations, event, channel="teams", now=self.clock[0], identify=self.mapper.identify
        )

    async def rows(self) -> list[dict[str, Any]]:
        found = await self.db.fetch(
            "SELECT id, person_id, state, conversation_id FROM chat_conversations WHERE kind = 'personal'"
        )
        return [dict(r) for r in found]


async def _pat(world: _World, **fields: Any) -> str:
    person = await world.people.create({"name": "Pat", "email": "pat@example.com", **fields}, actor="admin")
    return str(person.id)


async def test_an_install_asked_for_is_filled_in_by_its_event_and_the_person_is_linked(
    db_with_migrations: DatabasePool,
) -> None:
    world = _World(db_with_migrations, _Graph())
    pat = await _pat(world)
    outcome = await world.installer.ensure(pat)
    assert (outcome.status, world.graph.asked) == ("requested", ["pat@example.com"]), "asked by email, once"
    waiting = await world.rows()
    assert [(r["person_id"], r["state"]) for r in waiting] == [(pat, "installing")]

    world.clock[0] += timedelta(minutes=2)
    row = await world.install_event()
    assert row is not None and row["id"] == waiting[0]["id"], "the event fills in the row the install left"
    assert [(r["person_id"], r["state"]) for r in await world.rows()] == [(pat, "active")], "one conversation"
    person = await world.people.get(pat)
    assert person is not None and [(i.kind, i.value) for i in person.identities] == [("teams", OID)]
    audit = await db_with_migrations.fetchrow(
        "SELECT actor, details FROM audit_log WHERE action = 'person.identity.added' ORDER BY id DESC LIMIT 1"
    )
    details = audit["details"] if isinstance(audit["details"], dict) else json.loads(audit["details"])
    assert (audit["actor"], details.get("via")) == ("system", "teams-install"), "linked by the install, audited so"

    assert (await world.installer.ensure(pat)).status == "active"
    assert world.graph.asked == ["pat@example.com"], "an active conversation is not installed again"


async def test_the_install_goes_by_the_teams_identity_when_the_person_has_one(db_with_migrations: DatabasePool) -> None:
    world = _World(db_with_migrations, _Graph())
    person = await world.people.create(
        {"name": "Pat", "email": "pat@example.com"}, identities=[("teams", OID)], actor="admin"
    )
    await world.installer.ensure(str(person.id))
    assert world.graph.asked == [OID]


async def test_it_asks_at_most_once_a_day(db_with_migrations: DatabasePool) -> None:
    world = _World(db_with_migrations, _Graph())
    pat = await _pat(world)
    await world.installer.ensure(pat)
    world.clock[0] += timedelta(hours=23, minutes=59)
    assert (await world.installer.ensure(pat)).status == "waiting"
    world.clock[0] += timedelta(minutes=1)
    assert (await world.installer.ensure(pat)).status == "requested"
    assert len(world.graph.asked) == 2


async def test_it_never_asks_again_for_someone_who_removed_the_app(db_with_migrations: DatabasePool) -> None:
    world = _World(db_with_migrations, _Graph())
    pat = await _pat(world)
    await world.installer.ensure(pat)
    await world.install_event()
    address = Address(
        conversation_ref="",
        channel="teams",
        kind="personal",
        conversation_id="a:1PatPersonal",
        service_url="https://smba.trafficmanager.net/emea/",
        tenant_id="11111111-2222-3333-4444-555555555555",
    )
    await record_event(
        world.conversations,
        ChannelEvent(kind="uninstalled", address=address, actor=PAT),
        channel="teams",
        now=world.clock[0],
    )
    world.clock[0] += timedelta(days=30)
    assert (await world.installer.ensure(pat)).status == "gone"
    assert world.graph.asked == ["pat@example.com"], "the app is never installed again for one who removed it"


async def test_an_account_installed_before_the_person_existed_is_linked_without_asking(
    db_with_migrations: DatabasePool,
) -> None:
    world = _World(db_with_migrations, _Graph())
    await world.install_event()  # nobody has the account's email yet
    assert [r["person_id"] for r in await world.rows()] == [None]
    pat = await _pat(world)
    assert (await world.installer.ensure(pat)).status == "active"
    assert world.graph.asked == [], "an account already installed for them is linked, not installed again"
    assert [(r["person_id"], r["state"]) for r in await world.rows()] == [(pat, "active")]


@pytest.mark.parametrize(
    ("answer", "status", "problem"),
    [
        (lambda: teams("installer").InstallRefused("forbidden", "Graph answered HTTP 403"), "refused", "forbidden"),
        (lambda: "installed", "refused", "installed_without_event"),
        (lambda: RetryLater("Graph answered HTTP 503"), "waiting", "unavailable"),
    ],
    ids=["refused", "installed-but-no-event", "graph-unavailable"],
)
async def test_why_an_install_did_not_happen_is_kept(
    db_with_migrations: DatabasePool, answer: Any, status: str, problem: str
) -> None:
    world = _World(db_with_migrations, _Graph(answer()))
    pat = await _pat(world)
    outcome = await world.installer.ensure(pat)
    assert (outcome.status, outcome.reason) == (status, problem)
    row = await db_with_migrations.fetchrow("SELECT install_problem FROM chat_conversations WHERE person_id = $1", pat)
    assert row["install_problem"] == problem


async def test_nothing_is_installed_for_a_disabled_person(db_with_migrations: DatabasePool) -> None:
    world = _World(db_with_migrations, _Graph())
    pat = await _pat(world, disabled=True)
    outcome = await world.installer.ensure(pat)
    assert (outcome.status, world.graph.asked) == ("refused", []), "a disabled person is not installed for"


async def test_a_person_with_no_address_is_kept_as_such(db_with_migrations: DatabasePool) -> None:
    world = _World(db_with_migrations, _Graph())
    person = await world.people.create({"name": "Pat"}, actor="admin")
    outcome = await world.installer.ensure(str(person.id))
    assert (outcome.status, outcome.reason, world.graph.asked) == ("refused", "no_address", [])


@pytest.mark.parametrize(
    ("catalog", "link"),
    [
        (
            "AAAAAAAA-bbbb-cccc-dddd-eeeeeeeeeeee",
            "https://teams.microsoft.com/l/app/aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
        ),
        ("", None),
        ("aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee/../elsewhere", None),
        ("aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee?x=1", None),
    ],
    ids=["guid", "unset", "path", "query"],
)
def test_the_install_link_is_made_only_from_a_catalog_id(catalog: str, link: str | None) -> None:
    installer = teams("installer")
    assert hasattr(installer, "install_link"), "install_link is the app's own install link (question cards step 3a)"
    assert installer.install_link(catalog) == link


async def test_a_person_with_a_teams_identity_is_not_linked_to_another_account_by_email(
    db_with_migrations: DatabasePool,
) -> None:
    """While a person holds a teams identity, an account is theirs by that identity only: another account with their
    email is listed for an admin, not linked."""
    world = _World(db_with_migrations, _Graph())
    await world.install_event()  # the account OID, with the email pat@example.com, linked to no one yet
    other = "00000000-aaaa-bbbb-cccc-0000000000ff"
    person = await world.people.create(
        {"name": "Pat", "email": "pat@example.com"}, identities=[("teams", other)], actor="admin"
    )
    outcome = await world.installer.ensure(str(person.id))
    assert outcome.status == "requested" and world.graph.asked == [other], (
        "the install goes by their own identity; the other account with their email is not linked"
    )
    assert [r["person_id"] for r in await world.rows() if r["conversation_id"]] == [None]


async def test_an_account_given_to_another_person_meanwhile_is_not_linked(db_with_migrations: DatabasePool) -> None:
    """The installer found the account by Pat's email and saw no one holding it; an admin gave it to Quinn before
    the link was written. Neither the conversation nor the identity is Pat's, not even for a moment."""
    world = _World(db_with_migrations, _Graph())
    await world.install_event()
    pat = await world.people.get(await _pat(world))
    quinn = await world.people.create({"name": "Quinn"}, actor="admin")

    class Stale:
        """The holder as the installer read it, before the admin's write."""

        async def by_identity(self, kind: str, value: str) -> Any:
            return None

    found = await world.conversations.unlinked_matching(channel="teams", entra_object_ids=[], email="pat@example.com")
    assert found is not None
    await world.people.add_identity(quinn.id, "teams", OID, actor="admin")
    linked = await teams("installer").link_account(
        world.conversations, Stale(), pat, found, now=START, actor="system", via="teams-install"
    )
    assert linked is False
    assert await world.conversations.personal(pat.id, channel="teams") is None, "the conversation is not Pat's"
    assert (await world.people.get(pat.id)).identities == (), "nor the identity"
    links = await world.db.fetchval(
        "SELECT count(*) FROM audit_log WHERE action = 'chat_conversation.linked' AND details->>'person_id' = $1",
        pat.id,
    )
    assert links == 0, "no link to Pat was ever written"


async def test_nothing_is_installed_by_email_for_someone_an_account_was_taken_from(
    db_with_migrations: DatabasePool,
) -> None:
    """Their email led to an account an admin said is not theirs: installing by that email could reach it again."""
    world = _World(db_with_migrations, _Graph())
    pat = await _pat(world)
    await decline(world.db, pat, OID, now=START)
    outcome = await world.installer.ensure(pat)
    assert (outcome.status, outcome.reason, world.graph.asked) == ("refused", "account_declined", [])
    assert await world.conversations.personal(pat, channel="teams") is None, "and nothing is left waiting"
    await world.people.add_identity(pat, "teams", "00000000-aaaa-bbbb-cccc-0000000000ee", actor="admin")
    assert (await world.installer.ensure(pat)).status == "requested", "their own identity installs"
    assert world.graph.asked == ["00000000-aaaa-bbbb-cccc-0000000000ee"]


async def test_an_identity_taken_while_its_account_is_linked_is_neither_linked_nor_installed_for(
    db_with_migrations: DatabasePool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The installer found the unlinked account of Pat's teams identity; an admin took that identity from Pat before
    it was linked. The link is not made, the identity is not given back, and nothing is installed by it."""
    world = _World(db_with_migrations, _Graph())
    pat = await _pat(world)
    await world.people.add_identity(pat, "teams", OID, actor="admin")
    await world.conversations.record_personal(
        "a:1X",
        channel="teams",
        service_url="https://smba.trafficmanager.net/emea/",
        tenant_id="11111111-2222-3333-4444-555555555555",
        platform_user_id="29:1X",
        entra_object_id=OID,
        now=START,
        account_email="x@example.com",
        account_role="user",
    )
    real = ChatConversationsRepository.unlinked_matching
    taken: list[Any] = []

    async def unlinked_matching(self: Any, **kwargs: Any) -> Any:
        found = await real(self, **kwargs)
        if not taken:
            taken.append(await world.people.remove_identity(pat, "teams", OID, actor="admin"))
        return found

    monkeypatch.setattr(ChatConversationsRepository, "unlinked_matching", unlinked_matching)
    outcome = await world.installer.ensure(pat)
    assert taken and taken[0] is not None, "the identity was taken meanwhile"
    held = [(i.kind, i.value) for i in (await world.people.get(pat)).identities]
    assert held == [], f"the installer gave back an identity an admin took: {held}"
    assert await world.conversations.personal(pat, channel="teams") is None, "nothing is theirs, nothing waits"
    assert (outcome.status, outcome.reason, world.graph.asked) == ("refused", "account_declined", []), (
        "nothing is installed by the identity they no longer hold, nor by their email"
    )


async def test_an_account_whose_identity_was_given_back_is_linked_by_it(db_with_migrations: DatabasePool) -> None:
    """An admin took the account's identity from Pat, then gave it back: the account is found by that identity and
    linked, though their email would not link it."""
    world = _World(db_with_migrations, _Graph())
    pat = await _pat(world)
    await world.people.add_identity(pat, "teams", OID, actor="admin")
    await world.people.remove_identity(pat, "teams", OID, actor="admin")
    await world.people.add_identity(pat, "teams", OID, actor="admin")
    row = await world.conversations.record_personal(
        "a:1X",
        channel="teams",
        service_url="https://smba.trafficmanager.net/emea/",
        tenant_id="11111111-2222-3333-4444-555555555555",
        platform_user_id="29:1X",
        entra_object_id=OID,
        now=START,
        account_email="x@example.com",
        account_role="user",
    )
    assert row is not None and row["person_id"] is None, "recorded unlinked, as before the identity was given back"
    outcome = await world.installer.ensure(pat)
    assert (outcome.status, world.graph.asked) == ("active", []), "the account given back by identity is linked"
    assert (await world.conversations.personal(pat, channel="teams"))["id"] == row["id"]


async def test_the_not_reachable_list_says_account_declined_exactly_when_the_installer_refuses_for_it(
    db_with_migrations: DatabasePool,
) -> None:
    """One rule, read twice: whom ensure() refuses with account_declined is whom the People page lists with it."""
    from datetime import timedelta

    world = _World(db_with_migrations, _Graph())
    people = world.people
    no_row = await people.create({"name": "A", "email": "a@example.com"}, actor="admin")
    waiting = await people.create({"name": "B", "email": "b@example.com"}, identities=[("teams", OID)], actor="admin")
    assert (await world.installer.ensure(waiting.id)).status == "requested", "asked by their identity, then..."
    await people.remove_identity(waiting.id, "teams", OID, actor="admin")
    own = "00000000-aaaa-bbbb-cccc-0000000000c1"
    with_identity = await people.create(
        {"name": "C", "email": "c@example.com"}, identities=[("teams", own)], actor="admin"
    )
    theirs = "00000000-aaaa-bbbb-cccc-0000000000c2"
    gone = await people.create({"name": "D", "email": "d@example.com"}, identities=[("teams", theirs)], actor="admin")
    await world.install_event("a:1Gone", PlatformIdentity(kind="teams", value=theirs, user_id="29:1Gone"))
    row = await world.conversations.personal(gone.id, channel="teams")
    assert row is not None and row["state"] == "active"
    await world.conversations.mark_gone(row["id"], state="uninstalled_by_user", now=START)  # D removed the app
    await people.remove_identity(gone.id, "teams", theirs, actor="admin")  # and an admin took the account later
    for person in (no_row, with_identity):
        await decline(world.db, person.id, "00000000-aaaa-bbbb-cccc-0000000000d0", now=START)
    world.clock[0] = START + timedelta(days=3)
    listed = await world.conversations.unreachable(channel="teams", now=world.clock[0], after=timedelta(hours=1))
    for person in (no_row, waiting, with_identity, gone):
        outcome = await world.installer.ensure(person.id)
        reasons = [r["install_problem"] for r in listed if r["person_id"] == person.id]
        refused = (outcome.status, outcome.reason) == ("refused", "account_declined")
        assert refused == (reasons == ["account_declined"]), (
            f"{person.name}: the installer says {outcome}, the list says {reasons}"
        )
        assert len(reasons) <= 1, f"{person.name} is listed more than once: {reasons}"


async def test_a_chat_whose_account_its_person_no_longer_holds_is_unlinked_by_the_installer(
    db_with_migrations: DatabasePool,
) -> None:
    """The installer repairs a person's chat when it runs for them. Pat's chat is linked to an account Pat no longer
    holds, with the admin's decision kept: data written by hand here, as no write leaves it so (taking the identity
    unlinks its chat in the same transaction). The installer does not answer active for it: it unlinks it, audited,
    and goes on as for anyone with no chat. This is not a check on where a card goes: the sender asks the installer
    only for someone with no chat or a waiting one (3c adds a send-time check)."""
    world = _World(db_with_migrations, _Graph())
    pat = await world.people.create(
        {"name": "Pat", "email": "pat@example.com"}, identities=[("teams", OID)], actor="admin"
    )
    row = await world.install_event()
    assert row["person_id"] == pat.id
    await world.db.execute("DELETE FROM person_identities WHERE person_id = $1", pat.id)
    await decline(world.db, pat.id, OID, now=START)
    outcome = await world.installer.ensure(pat.id)
    assert outcome.status != "active", "the installer answers active for a chat of an account Pat does not hold"
    assert (await world.conversations.get(row["id"]))["person_id"] is None, "the chat is unlinked"
    reason = await world.db.fetchval(
        "SELECT details->>'reason' FROM audit_log WHERE action = 'chat_conversation.unlinked' ORDER BY id DESC LIMIT 1"
    )
    assert reason == "not_held"
    assert (outcome.status, outcome.reason, world.graph.asked) == ("refused", "account_declined", []), (
        "then treated as anyone with no chat: here, an account was taken from them"
    )


async def test_an_account_given_to_the_person_meanwhile_is_linked_by_email(db_with_migrations: DatabasePool) -> None:
    """The installer read no holder; an admin gave Pat the account's identity before the link was written. It is
    Pat's either way, so the link is made."""
    world = _World(db_with_migrations, _Graph())
    await world.install_event()
    pat = await world.people.get(await _pat(world))

    class Stale:
        async def by_identity(self, kind: str, value: str) -> Any:
            return None

    found = await world.conversations.unlinked_matching(channel="teams", entra_object_ids=[], email="pat@example.com")
    assert found is not None
    await world.people.add_identity(pat.id, "teams", OID, actor="admin")
    linked = await teams("installer").link_account(
        world.conversations, Stale(), pat, found, now=START, actor="system", via="teams-install"
    )
    assert linked is True, "an identity given to them meanwhile is theirs"
    assert (await world.conversations.personal(pat.id, channel="teams"))["id"] == found["id"]


async def test_a_chat_of_an_account_its_person_holds_in_another_case_stays_theirs(
    db_with_migrations: DatabasePool,
) -> None:
    """The backstop reads an object id in any case: the account is the person's, so their chat reaches them."""
    world = _World(db_with_migrations, _Graph())
    pat = await world.people.create(
        {"name": "Pat", "email": "pat@example.com"}, identities=[("teams", OID.upper())], actor="admin"
    )
    row = await world.install_event()
    assert row["person_id"] == pat.id
    assert (await world.installer.ensure(pat.id)).status == "active"
    unlinked = await world.db.fetchval("SELECT count(*) FROM audit_log WHERE action = 'chat_conversation.unlinked'")
    assert unlinked == 0, "a link of the person's own account is kept"
