"""Teams as an interactive channel: sending, editing and reading what a person did (spec 2026-12-10, sections 4, 7)."""

from __future__ import annotations

from typing import Any

import pytest

from embry0.interactive.card import Card, CardNote, CardOption
from embry0.interactive.channel import (
    Action,
    Address,
    ChannelEvent,
    Delivery,
    Ignored,
    InteractiveChannel,
    TooLarge,
    VerifiedRequest,
    ViewRequest,
)
from tests.unit.interactive.teams import teams

CARD_ID = "qc-0123456789ab"
TENANT = "11111111-2222-3333-4444-555555555555"
SERVICE_URL = "https://smba.trafficmanager.net/emea/"
BOT = "28:0f0e0d0c-0000-1111-2222-333344445555"
PAT = {"id": "29:1PatUser", "aadObjectId": "00000000-aaaa-bbbb-cccc-000000000001", "name": "Pat"}


class _Connector:
    def __init__(self) -> None:
        self.sent: list[tuple[str, str, dict[str, Any]]] = []
        self.updated: list[tuple[str, str, str, dict[str, Any]]] = []

    async def send(self, service_url: str, conversation_id: str, activity: dict[str, Any]) -> str:
        self.sent.append((service_url, conversation_id, activity))
        return "1:sent"

    async def update(self, service_url: str, conversation_id: str, activity_id: str, activity: dict[str, Any]) -> None:
        self.updated.append((service_url, conversation_id, activity_id, activity))


def _channel() -> tuple[Any, _Connector]:
    connector = _Connector()
    return teams("channel").TeamsChannel(connector), connector


def _card(**over: Any) -> Card:
    fields: dict[str, Any] = {
        "title": "Approve the release?",
        "options": (CardOption(id="yes", label="Yes"), CardOption(id="no", label="No", note="optional")),
        "note": CardNote(label="Why?"),
    }
    fields.update(over)
    return Card(**fields)


def _address(**over: Any) -> Address:
    fields: dict[str, Any] = {
        "conversation_ref": "chat-1",
        "channel": "teams",
        "kind": "personal",
        "conversation_id": "a:1PersonalChat",
        "service_url": SERVICE_URL,
        "tenant_id": TENANT,
    }
    fields.update(over)
    return Address(**fields)


def _parse(activity: dict[str, Any]) -> Any:
    base = {
        "channelId": "msteams",
        "serviceUrl": SERVICE_URL,
        "from": PAT,
        "recipient": {"id": BOT},
        "conversation": {"id": "a:1PersonalChat", "conversationType": "personal", "tenantId": TENANT},
        "channelData": {"tenant": {"id": TENANT}},
    }
    channel, _ = _channel()
    return channel.parse_action(VerifiedRequest(body=base | activity))


def test_it_is_an_interactive_channel_named_teams() -> None:
    channel, _ = _channel()
    assert isinstance(channel, InteractiveChannel)
    assert channel.name == "teams"
    caps = channel.capabilities
    assert (caps.max_options, caps.note, caps.group_views, caps.edit, caps.max_view_users) == (5, True, True, True, 60)


async def test_a_send_posts_the_rendered_card_to_the_conversation() -> None:
    channel, connector = _channel()
    delivery = await channel.send(_card(), _address(), card_id=CARD_ID, attempt_id="att-1")
    assert delivery == Delivery(card_id=CARD_ID, address=_address(), message_id="1:sent")
    ((service_url, conversation, activity),) = connector.sent
    assert (service_url, conversation) == (SERVICE_URL, "a:1PersonalChat")
    (attachment,) = activity["attachments"]
    assert activity["type"] == "message" and attachment["contentType"] == "application/vnd.microsoft.card.adaptive"
    assert attachment["content"] == teams("renderer").render_open(_card(), card_id=CARD_ID)


async def test_a_group_card_with_approvers_is_sent_as_the_base_view() -> None:
    channel, connector = _channel()
    address = _address(kind="group", conversation_id="19:abc@thread.v2", view_users=("29:1PatUser",))
    await channel.send(_card(), address, card_id=CARD_ID, attempt_id="att-1")
    content = connector.sent[0][2]["attachments"][0]["content"]
    assert content["refresh"]["userIds"] == ["29:1PatUser"]


async def test_a_card_too_large_is_refused_before_it_is_sent() -> None:
    channel, connector = _channel()
    with pytest.raises(TooLarge):
        await channel.send(_card(body="x" * 90_000), _address(), card_id=CARD_ID, attempt_id="att-1")
    assert connector.sent == []


async def test_an_update_edits_the_message_to_its_view() -> None:
    channel, connector = _channel()
    delivery = Delivery(card_id=CARD_ID, address=_address(), message_id="1:sent")
    await channel.update(delivery, _card(), "answered")
    ((service_url, conversation, activity_id, activity),) = connector.updated
    assert (service_url, conversation, activity_id) == (SERVICE_URL, "a:1PersonalChat", "1:sent")
    content = activity["attachments"][0]["content"]
    assert content == teams("renderer").render_view(_card(), "answered", card_id=CARD_ID)


def _invoke(verb: str, data: dict[str, Any]) -> dict[str, Any]:
    return {
        "type": "invoke",
        "name": "adaptiveCard/action",
        "replyToId": "1:sent",
        "value": {"action": {"type": "Action.Execute", "verb": verb, "data": data}, "trigger": "manual"},
    }


def test_a_press_is_an_action_naming_the_presser_both_ways() -> None:
    action = _parse(_invoke("embry0.answer", {"card": CARD_ID, "choice": "no", "note": "  not today  "}))
    assert isinstance(action, Action)
    assert (action.card_id, action.choice_id, action.note, action.item_id) == (CARD_ID, "no", "not today", None)
    assert action.synchronous is True
    assert (action.actor.kind, action.actor.value, action.actor.user_id) == (
        "teams",
        "00000000-aaaa-bbbb-cccc-000000000001",
        "29:1PatUser",
    )
    assert action.delivery.message_id == "1:sent" and action.delivery.card_id == CARD_ID
    address = action.delivery.address
    assert (address.kind, address.conversation_id, address.service_url, address.tenant_id) == (
        "personal",
        "a:1PersonalChat",
        SERVICE_URL,
        TENANT,
    )


def test_a_press_on_a_digest_row_names_the_row() -> None:
    action = _parse(_invoke("embry0.answer", {"card": CARD_ID, "choice": "yes", "item": "r1"}))
    assert isinstance(action, Action) and action.item_id == "r1"


def test_an_approver_s_refresh_is_a_view_request() -> None:
    request = _parse(
        _invoke("embry0.view", {"card": CARD_ID})
        | {"conversation": {"id": "19:abc@thread.v2", "conversationType": "groupChat", "isGroup": True}}
    )
    assert isinstance(request, ViewRequest)
    assert request.card_id == CARD_ID and request.actor.user_id == "29:1PatUser"
    assert request.delivery.address.kind == "group"


def test_the_submit_fallback_is_a_press_that_takes_no_answer() -> None:
    action = _parse({"type": "message", "value": {"card": CARD_ID, "choice": "yes", "verb": "embry0.answer"}})
    assert isinstance(action, Action) and action.choice_id == "yes" and action.synchronous is False


def test_the_address_s_tenant_is_the_one_the_verifier_checked_and_no_other() -> None:
    action = _parse(
        _invoke("embry0.answer", {"card": CARD_ID, "choice": "yes"})
        | {
            "channelData": {},
            "conversation": {"id": "a:1PersonalChat", "conversationType": "personal", "tenantId": TENANT},
        }
    )
    assert isinstance(action, Action) and action.delivery.address.tenant_id == ""


@pytest.mark.parametrize(
    "activity",
    [
        {"type": "message", "value": {"card": CARD_ID, "choice": "yes"}},
        {"type": "message", "value": {"card": CARD_ID, "choice": "yes", "verb": "embry0.view"}},
        {"type": "message", "text": "hello"},
        {"type": "invoke", "name": "composeExtension/query", "value": {}},
        _invoke("embry0.answer", {"choice": "yes"}),
        _invoke("embry0.answer", {"card": CARD_ID}),
        _invoke("something.else", {"card": CARD_ID, "choice": "yes"}),
        {"type": "typing"},
        {"type": "conversationUpdate", "membersAdded": [{"id": "29:1Someone"}]},
        {"type": "installationUpdate", "action": "something"},
    ],
    ids=[
        "submit-without-its-verb",
        "submit-with-another-verb",
        "typed-message",
        "another-invoke",
        "no-card",
        "no-choice",
        "another-verb",
        "typing",
        "another-member-joined",
        "unknown-install-action",
    ],
)
def test_anything_else_is_ignored_with_a_reason(activity: dict[str, Any]) -> None:
    ignored = _parse(activity)
    assert isinstance(ignored, Ignored) and ignored.why


@pytest.mark.parametrize(
    ("action", "kind"), [("add", "installed"), ("add-upgrade", "installed"), ("remove", "uninstalled")]
)
def test_an_installation_update_is_an_event_with_its_conversation(action: str, kind: str) -> None:
    event = _parse(
        {
            "type": "installationUpdate",
            "action": action,
            "channelData": {"tenant": {"id": TENANT}, "settings": {"backgroundInstall": True}},
        }
    )
    assert isinstance(event, ChannelEvent)
    assert event.kind == kind and event.background is True
    assert event.address.conversation_id == "a:1PersonalChat" and event.address.kind == "personal"
    assert event.actor is not None and event.actor.value == "00000000-aaaa-bbbb-cccc-000000000001"


def test_an_installation_by_hand_is_not_background() -> None:
    event = _parse({"type": "installationUpdate", "action": "add"})
    assert isinstance(event, ChannelEvent) and event.background is False


@pytest.mark.parametrize(
    ("members", "conversation", "kind"),
    [
        ("membersAdded", {"id": "19:abc@thread.v2", "conversationType": "groupChat", "isGroup": True}, "added_to_chat"),
        (
            "membersRemoved",
            {"id": "19:abc@thread.v2", "conversationType": "groupChat", "isGroup": True},
            "removed_from_chat",
        ),
        ("membersAdded", {"id": "a:1PersonalChat", "conversationType": "personal"}, "installed"),
    ],
    ids=["added-to-a-group", "removed-from-a-group", "added-to-a-personal-chat"],
)
def test_the_bot_joining_or_leaving_a_chat_is_an_event(members: str, conversation: dict[str, Any], kind: str) -> None:
    event = _parse({"type": "conversationUpdate", members: [{"id": BOT}], "conversation": conversation})
    assert isinstance(event, ChannelEvent) and event.kind == kind
    assert event.address.conversation_id == conversation["id"]
