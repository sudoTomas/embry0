"""The interface an interactive chat platform implements (spec 2026-12-10, section 4).

A channel sends a :class:`~embry0.interactive.card.Card` to an
:class:`Address`, edits a card it sent, and reads what a person did: a press
is an :class:`Action`; a group chat asking for one person's own view of a
card (the approvers' buttons, Teams' ``embry0.view`` refresh) is a
:class:`ViewRequest`; and anything else the platform tells the bot (an
install, a removal, the bot added to or removed from a chat) is a
:class:`ChannelEvent`. Anything else (a typed message, another member
joining, an invoke of another name) is :class:`Ignored`. The platform's
adapter turns its own requests into these, after its own authentication
(:class:`VerifiedRequest`). What answering a press gives back is
:mod:`embry0.interactive.actions`.

Every send names the card's id, which the platform's card data carries back
on a press (``{card: <id>, choice: <id>}``) and which a card's image tokens
are minted for, and the attempt's id. Each attempt has an id of its own, and
a retry is a new attempt: a platform that takes a client key for a message
can be given it, so a request the adapter repeats within one attempt is one
message.

A send that fails raises one of the :class:`ChannelError` kinds, so the
outbox (:mod:`embry0.interactive.sender`) decides what happens next without
knowing the platform: try again later, give up on that person, or send a
smaller card once.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol, runtime_checkable

from embry0.interactive.card import Card, View

#: What a :class:`ChannelEvent` reports.
EventKind = Literal["installed", "uninstalled", "added_to_chat", "removed_from_chat"]


@dataclass(frozen=True)
class Capabilities:
    """What a channel's cards can do, for the sender and the builders' callers to respect."""

    #: The most answer buttons one card shows.
    max_options: int
    #: Whether a card can carry a text box.
    note: bool
    #: Whether a card can show images.
    images: bool
    #: Whether a card in a group can show some people a view of their own (the approvers' buttons).
    group_views: bool
    #: Whether the bot can edit a card it sent.
    edit: bool
    #: The most people one card can show a view of their own to.
    max_view_users: int


@dataclass(frozen=True)
class Address:
    """Where a card goes: one row of ``chat_conversations``, as the channel reaches it.

    ``view_users`` empty means the card names no approvers, so everyone in a group sees its buttons. A card that
    names approvers is never sent with none of them reachable (the sender holds it instead).
    """

    #: The ``chat_conversations`` row's id.
    conversation_ref: str
    channel: str
    #: personal or group.
    kind: str
    #: The platform's own id of the conversation.
    conversation_id: str
    #: Where the platform takes this conversation's messages, for a platform that says so (Teams' ``serviceUrl``).
    service_url: str = ""
    tenant_id: str = ""
    #: The platform user ids shown a view of their own on a group card (the approvers), in order.
    view_users: tuple[str, ...] = ()


@dataclass(frozen=True)
class Delivery:
    """A card the channel sent: which card, where it went, and the platform's id of the message, to edit it by."""

    card_id: str
    address: Address
    message_id: str


@dataclass(frozen=True)
class PlatformIdentity:
    """Who did something, as the platform names them.

    ``kind`` and ``value`` are the identity a person holds (``person_identities``): for Teams, ``teams`` and the
    Entra object id (``from.aadObjectId``), which maps the presser to a person (spec section 9). ``user_id`` is the
    platform's own id of the user in this conversation (Teams' ``29:`` id, ``from.id``), which a group card's
    per-person views name and ``chat_conversations.platform_user_id`` keeps.
    """

    kind: str
    value: str
    user_id: str = ""


@dataclass(frozen=True)
class Action:
    """A press: which card, which row of a digest (or none), which button, the note, who, and from which message."""

    card_id: str
    choice_id: str
    actor: PlatformIdentity
    delivery: Delivery
    item_id: str | None = None
    note: str = ""
    #: Whether the platform waits for the answer to this press, to show it in the card at once (Teams'
    #: ``adaptiveCard/action`` invoke). A press that came as a plain message (the ``Action.Submit`` fallback) gets no
    #: reply: what it changed is shown by editing the card (``update``).
    synchronous: bool = True


@dataclass(frozen=True)
class ViewRequest:
    """A group chat asking for one person's own view of a card it shows: an approver's buttons on a merge approval.

    The answer is that person's view; nothing is applied.
    """

    card_id: str
    actor: PlatformIdentity
    delivery: Delivery


@dataclass(frozen=True)
class ChannelEvent:
    """Something the platform told the bot that is not a press."""

    kind: EventKind
    address: Address
    #: Who the event names: the person who installed or removed the app, or who added or removed the bot.
    actor: PlatformIdentity | None = None
    #: An install the platform made without the person opening the app (no welcome is sent for it).
    background: bool = False


@dataclass(frozen=True)
class Ignored:
    """A request that is no press, no view request and no event the core acts on: a typed message, another member
    joining a chat, an invoke of another name. ``why`` says which, for the log."""

    why: str


@dataclass(frozen=True)
class VerifiedRequest:
    """An inbound request the platform's adapter has authenticated: its parsed body and the token's claims.

    Only the adapter's verifier makes one; nothing downstream checks the request again.
    """

    body: Mapping[str, Any]
    claims: Mapping[str, Any] = field(default_factory=dict)


class ChannelError(Exception):
    """A send or an edit the platform refused. ``reason`` says why in words, with no secret in it."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class RetryLater(ChannelError):
    """The platform is busy or failing for now (a rate limit, a 5xx): try again, after ``retry_after`` seconds when
    the platform named them."""

    def __init__(self, reason: str, *, retry_after: float | None = None) -> None:
        super().__init__(reason)
        self.retry_after = retry_after


class Undeliverable(ChannelError):
    """The recipient cannot be reached: they blocked or removed the app, or the bot was removed from the chat."""


class TooLarge(ChannelError):
    """The card is larger than the platform takes."""


@runtime_checkable
class InteractiveChannel(Protocol):
    """One interactive chat platform, as the core uses it."""

    #: The channel's name, as the settings and ``question_cards.channel`` name it (``teams``).
    name: str
    capabilities: Capabilities

    async def send(self, card: Card, to: Address, *, card_id: str, attempt_id: str) -> Delivery:
        """Send ``card``, the card ``card_id``, to ``to``; the delivery names the message, to edit it by.

        ``attempt_id`` names this attempt: a platform that takes a client key for a message is given it. Raises a
        :class:`ChannelError`.
        """
        ...

    async def update(self, delivery: Delivery, card: Card, view: View) -> None:
        """Edit the card ``delivery`` names (its ``card_id``, its message) in place, to show ``card`` as ``view``."""
        ...

    def parse_action(self, request: VerifiedRequest) -> Action | ViewRequest | ChannelEvent | Ignored:
        """What a person did, from a request the adapter verified; :class:`Ignored` for anything the core does not
        act on."""
        ...
