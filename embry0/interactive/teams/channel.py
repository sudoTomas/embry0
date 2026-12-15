"""Microsoft Teams as an interactive channel (spec 2026-12-10, sections 4 and 7).

``send`` renders a card (:mod:`~embry0.interactive.teams.renderer`) and posts it with the Connector client;
``update`` edits it in place; ``parse_action`` reads what a verified activity is:

- an ``invoke`` named ``adaptiveCard/action``: verb ``embry0.answer`` is a
  press (:class:`~embry0.interactive.channel.Action`, answered at once), verb
  ``embry0.view`` an approver's request for their own view
  (:class:`~embry0.interactive.channel.ViewRequest`);
- a ``message`` carrying a card's data: the ``Action.Submit`` fallback's
  press, which takes no answer (``synchronous`` false);
- ``installationUpdate`` and a ``conversationUpdate`` that adds or removes
  the bot: a :class:`~embry0.interactive.channel.ChannelEvent`;
- anything else (a typed message, another member joining, another invoke):
  :class:`~embry0.interactive.channel.Ignored`.

A press names its presser by both of Teams' names: the Entra object id
(``from.aadObjectId``), which maps them to a person, and the ``29:`` id
(``from.id``), which group views name.

Teams takes no client key for a message, so a send's ``attempt_id`` is only
logged: the outbox records an attempt before it sends, so a send is never
made twice.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any, Final

import structlog

from embry0.interactive.card import Card, View
from embry0.interactive.channel import (
    Action,
    Address,
    Capabilities,
    ChannelEvent,
    Delivery,
    EventKind,
    Ignored,
    PlatformIdentity,
    TooLarge,
    VerifiedRequest,
    ViewRequest,
)
from embry0.interactive.teams import renderer
from embry0.interactive.teams.connector import ConnectorClient

logger = structlog.get_logger(__name__)

#: The largest message sent: Microsoft documents about 100 KB, and guidance is to stay under 80 KB.
MAX_MESSAGE_BYTES: Final = 80_000
#: What Teams cards can do.
CAPABILITIES: Final = Capabilities(
    max_options=5, note=True, images=True, group_views=True, edit=True, max_view_users=renderer.MAX_VIEW_USERS
)


def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _address(activity: Mapping[str, Any]) -> Address:
    conversation = _mapping(activity.get("conversation"))
    tenant = _mapping(_mapping(activity.get("channelData")).get("tenant"))
    conversation_type = conversation.get("conversationType")
    if conversation_type in ("personal", "groupChat", "channel"):
        personal = conversation_type == "personal"
    else:
        personal = not conversation.get("isGroup")
    return Address(
        conversation_ref="",
        channel="teams",
        kind="personal" if personal else "group",
        conversation_id=str(conversation.get("id") or ""),
        service_url=str(activity.get("serviceUrl") or ""),
        # The tenant the verifier checked, and no other field: an address is never another tenant's.
        tenant_id=str(tenant.get("id") or ""),
    )


def _identity(account: Any) -> PlatformIdentity:
    account = _mapping(account)
    return PlatformIdentity(
        kind="teams", value=str(account.get("aadObjectId") or ""), user_id=str(account.get("id") or "")
    )


def _note(data: Mapping[str, Any]) -> str:
    note = data.get("note")
    return note.strip() if isinstance(note, str) else ""


class TeamsChannel:
    """The ``teams`` interactive channel, over the Bot Connector's REST calls."""

    name = "teams"
    capabilities = CAPABILITIES

    def __init__(self, connector: ConnectorClient) -> None:
        self._connector = connector

    async def send(self, card: Card, to: Address, *, card_id: str, attempt_id: str) -> Delivery:
        rendered = renderer.render_open(card, card_id=card_id, view_users=to.view_users)
        activity = {"type": "message", "attachments": [renderer.attachment(rendered)]}
        if len(json.dumps(activity).encode()) > MAX_MESSAGE_BYTES:
            raise TooLarge("MessageSizeTooBig")
        logger.info("teams_card_sending", card_id=card_id, attempt_id=attempt_id)
        message_id = await self._connector.send(to.service_url, to.conversation_id, activity)
        return Delivery(card_id=card_id, address=to, message_id=message_id)

    async def update(self, delivery: Delivery, card: Card, view: View) -> None:
        rendered = renderer.render_view(card, view, card_id=delivery.card_id)
        activity = {"type": "message", "attachments": [renderer.attachment(rendered)]}
        address = delivery.address
        await self._connector.update(address.service_url, address.conversation_id, delivery.message_id, activity)

    def parse_action(self, request: VerifiedRequest) -> Action | ViewRequest | ChannelEvent | Ignored:
        activity = request.body
        kind = str(activity.get("type") or "")
        if kind == "invoke":
            if activity.get("name") != "adaptiveCard/action":
                return Ignored(why=f"an invoke named {str(activity.get('name') or '')[:60]!r}")
            action = _mapping(_mapping(activity.get("value")).get("action"))
            return self._press(activity, str(action.get("verb") or ""), _mapping(action.get("data")), synchronous=True)
        if kind == "message":
            data = _mapping(activity.get("value"))
            if data.get("card") and data.get("verb") == renderer.ANSWER_VERB:
                return self._press(activity, renderer.ANSWER_VERB, data, synchronous=False)
            return Ignored(why="a typed message")
        if kind == "installationUpdate":
            change = str(activity.get("action") or "")
            installed = change in ("add", "add-upgrade")
            if not installed and change not in ("remove", "remove-upgrade"):
                return Ignored(why=f"an installation update {change[:30]!r}")
            settings = _mapping(_mapping(activity.get("channelData")).get("settings"))
            return ChannelEvent(
                kind="installed" if installed else "uninstalled",
                address=_address(activity),
                actor=_identity(activity.get("from")),
                background=bool(settings.get("backgroundInstall")),
            )
        if kind == "conversationUpdate":
            bot = str(_mapping(activity.get("recipient")).get("id") or "")
            added = {str(_mapping(m).get("id") or "") for m in activity.get("membersAdded") or ()}
            removed = {str(_mapping(m).get("id") or "") for m in activity.get("membersRemoved") or ()}
            address = _address(activity)
            group = address.kind == "group"
            event: EventKind
            if bot and bot in added:
                event = "added_to_chat" if group else "installed"
                return ChannelEvent(kind=event, address=address, actor=_identity(activity.get("from")))
            if bot and bot in removed:
                event = "removed_from_chat" if group else "uninstalled"
                return ChannelEvent(kind=event, address=address, actor=_identity(activity.get("from")))
            return Ignored(why="a member other than the bot joined or left")
        return Ignored(why=f"an activity of type {kind[:30]!r}")

    def _press(
        self, activity: Mapping[str, Any], verb: str, data: Mapping[str, Any], *, synchronous: bool
    ) -> Action | ViewRequest | Ignored:
        card_id = data.get("card")
        if not isinstance(card_id, str) or not card_id:
            return Ignored(why="a card action with no card")
        address = _address(activity)
        delivery = Delivery(card_id=card_id, address=address, message_id=str(activity.get("replyToId") or ""))
        actor = _identity(activity.get("from"))
        if verb == renderer.VIEW_VERB:
            return ViewRequest(card_id=card_id, actor=actor, delivery=delivery)
        if verb != renderer.ANSWER_VERB or not isinstance(data.get("choice"), str):
            return Ignored(why=f"a card action of verb {verb[:30]!r}")
        item = data.get("item")
        return Action(
            card_id=card_id,
            choice_id=str(data["choice"]),
            actor=actor,
            delivery=delivery,
            item_id=item if isinstance(item, str) else None,
            note=_note(data),
            synchronous=synchronous,
        )
