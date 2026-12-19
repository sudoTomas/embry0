"""An install labelled personal in a group chat, through the real route and verifier (spec 2026-12-10, sections 9
and 15), on a real database.

A captured token lets anyone send an event of their own making. One naming a person's own ids, in a group chat
that person and the bot are both in, passes the member lookup (they are a member of it); it must still link no one
and leave the person's own chat as it was, because a group chat's id is a thread's, whatever the event labels it.
"""

from __future__ import annotations

import time
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from embry0.interactive.channel import Address, ChannelError, PlatformIdentity
from embry0.storage.database import DatabasePool
from embry0.storage.repositories.chat_conversations import ChatConversationsRepository
from embry0.storage.repositories.people import PeopleRepository
from tests.unit.interactive.teams import botframework, teams

pytestmark = [pytest.mark.requires_postgres]

PAT_OID = "00000000-0000-0000-0000-00000000000a"
GROUP = "19:approvals@thread.v2"


class _Directory:
    """The Connector's member lookup: the platform's record of a user in a conversation; 404 when not a member."""

    def __init__(self) -> None:
        self.members: dict[tuple[str, str], dict[str, Any]] = {}

    def add(self, conversation: str, user_id: str, oid: str, email: str) -> None:
        self.members[(conversation, user_id)] = {
            "id": user_id,
            "aadObjectId": oid,
            "tenantId": botframework.TENANT,
            "email": email,
            "name": email.split("@")[0],
            "userRole": "user",
        }

    async def lookup(self, address: Address, actor: PlatformIdentity) -> dict[str, Any]:
        found = self.members.get((address.conversation_id, actor.user_id))
        if found is None:
            raise ChannelError("HTTP 404")
        return found


def _app(db: DatabasePool, directory: _Directory) -> tuple[FastAPI, Any, Any]:
    from embry0.api.v1 import teams as route
    from embry0.interactive.identity import IdentityMapper

    people = PeopleRepository(db)
    conversations = ChatConversationsRepository(db)

    async def app_id() -> str:
        return botframework.APP_ID

    async def tenant_id() -> str:
        return botframework.TENANT

    app = FastAPI()
    app.include_router(route.router, prefix="/api/v1")
    app.state.teams = SimpleNamespace(
        verifier=teams("verifier").BotFrameworkVerifier(
            fetch=botframework.Endpoint({"teams-key": ["msteams"]}), app_id=app_id, tenant_id=tenant_id
        ),
        channel=teams("channel").TeamsChannel(connector=None),
        identity=IdentityMapper(people=people, lookup=directory.lookup, tenant=tenant_id),
    )
    app.state.chat_conversations_repo = conversations
    return app, people, conversations


async def _install(app: FastAPI, conversation_id: str, user_id: str, oid: str) -> int:
    activity = botframework.activity(
        type="installationUpdate",
        action="add",
        **{"from": {"id": user_id, "aadObjectId": oid}},
        recipient={"id": "28:" + botframework.APP_ID},
        conversation={"id": conversation_id, "conversationType": "personal"},
    )
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(
            "/api/v1/teams/messages",
            json=activity,
            headers={"Authorization": f"Bearer {botframework.token(now=time.time())}"},
        )
    return response.status_code


async def test_an_install_labelled_personal_in_a_group_chat_links_no_one_and_repoints_nothing(
    db_with_migrations: DatabasePool,
) -> None:
    directory = _Directory()
    directory.add("a:1Pat", "29:1Pat", PAT_OID, "pat@example.com")
    directory.add(GROUP, "29:1Pat", PAT_OID, "pat@example.com")  # Pat is a member of the group chat too
    app, people, conversations = _app(db_with_migrations, directory)
    pat = await people.create({"name": "Pat", "email": "pat@example.com"}, actor="admin")
    assert await _install(app, "a:1Pat", "29:1Pat", PAT_OID) == 200
    own = await conversations.personal(pat.id, channel="teams")
    assert own is not None and own["conversation_id"] == "a:1Pat", "Pat's own install links their own chat"

    assert await _install(app, GROUP, "29:1Pat", PAT_OID) == 200  # Pat's own ids, the group chat, labelled personal
    after = await conversations.personal(pat.id, channel="teams")
    assert after is not None and (after["id"], after["conversation_id"], after["state"]) == (
        own["id"],
        "a:1Pat",
        "active",
    ), "Pat's cards still go to their own chat"
    assert await conversations.by_conversation(GROUP, channel="teams") is None, (
        "the group chat is not stored as anyone's personal chat"
    )
    held = await people.get(pat.id)
    assert held is not None and [(i.kind, i.value) for i in held.identities] == [("teams", PAT_OID)]

    # Pat removes the app: nothing then hands them the group chat instead.
    await conversations.mark_gone(own["id"], state="uninstalled_by_user", now=datetime.now(UTC))
    found = await conversations.unlinked_matching(channel="teams", entra_object_ids=[PAT_OID], email="pat@example.com")
    assert found is None, "no automatic path finds the group chat for Pat"

    class _Graph:
        async def install(self, user: str) -> str:
            return "requested"

    installer = teams("installer").PersonInstaller(
        _Graph(), conversations, people, now=lambda: datetime.now(UTC) + timedelta(days=2)
    )
    assert (await installer.ensure(pat.id)).status == "gone"
    assert (await conversations.personal(pat.id, channel="teams"))["conversation_id"] == "a:1Pat"


CHANNEL = "19:4a95f7d8db4c4e7fae857bcebe0623e6@thread.tacv2"


async def test_an_edit_of_the_person_later_links_no_channel_labelled_personal(
    db_with_migrations: DatabasePool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The same install for a channel: nothing is stored for it, so neither adding the person with their own identity
    nor a later edit of them (a rename, which names no identities) links it."""
    from tests.fixtures.repository_writes import MASTER, repository_writes_app

    async with repository_writes_app(db_with_migrations, monkeypatch) as (people_app, _keys, _values):
        directory = _Directory()
        directory.add(CHANNEL, "29:1Pat", PAT_OID, "pat@example.com")
        app, people, conversations = _app(db_with_migrations, directory)
        sent = {"Authorization": f"Bearer {MASTER}", "X-Requested-With": "XMLHttpRequest"}
        transport = ASGITransport(app=people_app, raise_app_exceptions=False)
        async with AsyncClient(transport=transport, base_url="http://t", headers=sent) as client:
            made = await client.post(
                "/api/v1/people",
                json={"name": "Pat", "identities": [{"kind": "teams", "value": PAT_OID}]},
            )
            assert made.status_code == 201, made.text
            assert await _install(app, CHANNEL, "29:1Pat", PAT_OID) == 200
            assert await conversations.by_conversation(CHANNEL, channel="teams") is None
            renamed = await client.patch(
                f"/api/v1/people/{made.json()['id']}",
                json={"name": "Pat P."},
                headers={"If-Match": made.headers["ETag"]},
            )
            assert renamed.status_code == 200, renamed.text
        assert await conversations.personal(made.json()["id"], channel="teams") is None, (
            "no edit of the person links a channel as their personal chat"
        )
