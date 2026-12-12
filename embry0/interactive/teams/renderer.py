"""A card as Teams shows it: an Adaptive Card 1.5 with Universal Actions (spec 2026-12-10, section 7.5).

- Each button is an ``Action.Execute`` with verb ``embry0.answer`` and data
  ``{card, choice}`` (and ``item`` on a digest's row), with an
  ``Action.Submit`` fallback carrying the same data, as Microsoft's
  compatibility guidance asks. A button that takes no note sends no input
  (``associatedInputs: none``).
- The note is an ``Input.Text`` (``id: note``, multiline), required when
  every button that takes it needs it.
- The card's links are ``Action.OpenUrl``.
- Text a person or an agent wrote (the title, the body, facts, a row) is put
  in ``TextRun``\\ s of a ``RichTextBlock``, which Teams never reads as
  markdown, so no such text becomes a link. Facts are therefore label and
  value columns rather than a ``FactSet``, whose values Teams reads as
  markdown.
- A group card with approvers is sent as its base view, which everyone sees:
  no buttons, and who it waits for. Its ``refresh`` (``Action.Execute``, verb
  ``embry0.view``, ``userIds`` the approvers' at most 60) makes Teams ask the
  bot for each approver's own view, which has the buttons
  (:func:`render_user_view`).
- A press is answered with the view it leads to (:func:`invoke_card`) or a
  refusal's text (:func:`invoke_message`).
- A card that is no longer open (answered, timed out, expired, superseded,
  withdrawn, refused, or working on an answer) keeps its text and links, says
  what happened, and has no button.

Images are shown only when an address is given for them (step 7 mints them).
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any, Final

from embry0.interactive.card import Card, CardItem, CardOption, View

SCHEMA: Final = "http://adaptivecards.io/schemas/adaptive-card.json"
VERSION: Final = "1.5"
CONTENT_TYPE: Final = "application/vnd.microsoft.card.adaptive"
ANSWER_VERB: Final = "embry0.answer"
VIEW_VERB: Final = "embry0.view"
#: The most people a card can show a view of their own to (Microsoft's limit).
MAX_VIEW_USERS: Final = 60
#: What a card that is no longer open says, by view.
VIEW_WORDS: Final[Mapping[str, str]] = {
    "answered": "Answered.",
    "timed_out": "No answer came in time.",
    "expired": "This has expired.",
    "superseded": "A newer card replaced this one.",
    "withdrawn": "This no longer needs an answer.",
    "refused": "This card can no longer be answered.",
    "working": "Working on it…",
}
_STYLES: Final = {"positive": "positive", "destructive": "destructive"}
_LEVEL_COLORS: Final = {"success": "Good", "warning": "Warning", "attention": "Attention"}

#: The address of a card's image, by its object key; None where images are not served.
ImageUrl = Callable[[str], str | None]


def _text(text: str, **run: Any) -> dict[str, Any]:
    """``text`` as plain text: a RichTextBlock's TextRun is never read as markdown."""
    return {"type": "RichTextBlock", "inlines": [{"type": "TextRun", "text": text, **run}]}


def _data(card_id: str, choice: str | None, item: str | None) -> dict[str, Any]:
    data: dict[str, Any] = {"card": card_id}
    if choice is not None:
        data["choice"] = choice
    if item is not None:
        data["item"] = item
    return data


def _action(card_id: str, option: CardOption, *, item: str | None = None) -> dict[str, Any]:
    title = option.label + (" (recommended)" if option.recommended else "")
    data = _data(card_id, option.id, item)
    inputs = "None" if option.note == "none" else "Auto"
    action: dict[str, Any] = {
        "type": "Action.Execute",
        "title": title,
        "verb": ANSWER_VERB,
        "data": data,
        "associatedInputs": inputs,
        "fallback": {
            "type": "Action.Submit",
            "title": title,
            "data": dict(data, verb=ANSWER_VERB),
            "associatedInputs": inputs,
        },
    }
    style = "positive" if option.recommended else _STYLES.get(option.style)
    if style:
        action["style"] = style
        action["fallback"]["style"] = style
    return action


def _facts(card_facts: Any) -> list[dict[str, Any]]:
    if not card_facts:
        return []
    return [
        {
            "type": "ColumnSet",
            "spacing": "None",
            "columns": [
                {"type": "Column", "width": "auto", "items": [_text(f.label, weight="Bolder")]},
                {"type": "Column", "width": "stretch", "items": [_text(f.value)]},
            ],
        }
        for f in card_facts
    ]


def _item(card_id: str, item: CardItem, *, buttons: bool) -> dict[str, Any]:
    items: list[dict[str, Any]] = [_text(item.title, weight="Bolder")]
    if item.body:
        items.append(_text(item.body))
    items.extend(_facts(item.facts))
    if buttons and item.options:
        items.append({"type": "ActionSet", "actions": [_action(card_id, o, item=item.id) for o in item.options]})
    return {"type": "Container", "separator": True, "items": items}


def _body(card: Card, *, image_url: ImageUrl | None, status: str | None, buttons: bool, card_id: str) -> list[Any]:
    color = _LEVEL_COLORS.get(card.level)
    body: list[dict[str, Any]] = [
        _text(card.title, weight="Bolder", size="Medium", **({"color": color} if color else {}))
    ]
    if status:
        body.append(_text(status, isSubtle=True))
    if card.body:
        body.append(_text(card.body))
    body.extend(_facts(card.facts))
    if image_url is not None:
        for image in card.images:
            url = image_url(image.object_key)
            if url:
                body.append({"type": "Image", "url": url, "altText": image.alt, "size": "Auto"})
    body.extend(_item(card_id, item, buttons=buttons) for item in card.items)
    if buttons and card.note is not None:
        body.append(
            {
                "type": "Input.Text",
                "id": "note",
                "label": card.note.label,
                "placeholder": card.note.placeholder,
                "isMultiline": True,
                "isRequired": card.note_required,
                "errorMessage": "Write something here first.",
            }
        )
    return body


def _card(card: Card, body: list[Any], actions: list[Any]) -> dict[str, Any]:
    return {"type": "AdaptiveCard", "$schema": SCHEMA, "version": VERSION, "body": body, "actions": actions}


def _links(card: Card) -> list[dict[str, Any]]:
    return [{"type": "Action.OpenUrl", "title": link.label, "url": link.url} for link in card.links]


def render_user_view(card: Card, *, card_id: str, image_url: ImageUrl | None = None) -> dict[str, Any]:
    """The card with its buttons: what a person who may answer it sees."""
    body = _body(card, image_url=image_url, status=None, buttons=True, card_id=card_id)
    return _card(card, body, [_action(card_id, o) for o in card.options] + _links(card))


def render_open(
    card: Card, *, card_id: str, view_users: tuple[str, ...] = (), image_url: ImageUrl | None = None
) -> dict[str, Any]:
    """The card as it is sent. With no ``view_users``, everyone sees its buttons. With them (a group card's
    approvers), the base view: no buttons and who it waits for, and a refresh that asks the bot for each of their own
    views."""
    if not view_users:
        return render_user_view(card, card_id=card_id, image_url=image_url)
    if len(view_users) > MAX_VIEW_USERS:
        raise ValueError(f"a card shows a view of their own to at most {MAX_VIEW_USERS} people")
    waiting = "Waiting for an approver."
    body = _body(card, image_url=image_url, status=waiting, buttons=False, card_id=card_id)
    rendered = _card(card, body, _links(card))
    rendered["refresh"] = {
        "action": {"type": "Action.Execute", "verb": VIEW_VERB, "data": {"card": card_id}},
        "userIds": list(view_users),
    }
    return rendered


def render_view(card: Card, view: View, *, card_id: str, image_url: ImageUrl | None = None) -> dict[str, Any]:
    """The card in ``view``. ``open`` is its user view; any other says what happened, and has no button."""
    if view == "open":
        return render_user_view(card, card_id=card_id, image_url=image_url)
    body = _body(card, image_url=image_url, status=VIEW_WORDS.get(view, ""), buttons=False, card_id=card_id)
    return _card(card, body, _links(card))


MESSAGE_TYPE: Final = "application/vnd.microsoft.activity.message"


def invoke_card(rendered: Mapping[str, Any]) -> dict[str, Any]:
    """The answer to an ``adaptiveCard/action`` invoke that shows the presser ``rendered`` in place."""
    return {"statusCode": 200, "type": CONTENT_TYPE, "value": dict(rendered)}


def invoke_message(text: str) -> dict[str, Any]:
    """The answer to an ``adaptiveCard/action`` invoke that shows the presser ``text``; the card keeps its buttons."""
    return {"statusCode": 200, "type": MESSAGE_TYPE, "value": text}


def attachment(rendered: Mapping[str, Any]) -> dict[str, Any]:
    """A rendered card as a message's attachment."""
    return {"contentType": CONTENT_TYPE, "content": dict(rendered)}
