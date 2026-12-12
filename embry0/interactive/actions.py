"""What answering a press gives back (spec 2026-12-10, sections 7.5 and 8).

``CardActions`` (step 3) applies a press (:class:`~embry0.interactive.channel.Action`)
and answers it with a :class:`PressReply`: the card as the presser now sees
it (:class:`ViewReply`), or a refusal in words (:class:`Refusal`), which
leaves the card's buttons as they were. A platform that waits for the answer
(``Action.synchronous``, Teams' ``adaptiveCard/action`` invoke) shows it at
once; a press that came as a plain message (the ``Action.Submit`` fallback)
gets no reply, so its card is edited instead (``InteractiveChannel.update``).
A group chat's request for one person's view
(:class:`~embry0.interactive.channel.ViewRequest`) is answered with a
:class:`ViewReply`, applying nothing.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

from embry0.interactive.card import Card, View
from embry0.interactive.channel import Action, ViewRequest


@dataclass(frozen=True)
class ViewReply:
    """The card as its reader now sees it: the card, and which view of it."""

    card: Card
    view: View


@dataclass(frozen=True)
class Refusal:
    """A press that applied nothing, and why, in words the presser reads ("you aren't one of the approvers")."""

    text: str


#: What answering a press gives back.
PressReply = ViewReply | Refusal


class CardActions(Protocol):
    """Applies presses and answers view requests, as the dashboard's own paths do (spec section 8)."""

    async def handle(self, action: Action) -> PressReply: ...

    async def view_for(self, request: ViewRequest) -> ViewReply: ...
