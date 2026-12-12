"""A card as an Adaptive Card 1.5 with Universal Actions (spec 2026-12-10, section 7.5)."""

from __future__ import annotations

import json
from collections.abc import Iterator
from typing import Any

import pytest

from embry0.interactive.card import Card, CardFact, CardImage, CardItem, CardLink, CardNote, CardOption
from tests.unit.interactive.teams import teams

CARD_ID = "qc-0123456789ab"
#: Text an agent wrote that would be a link if it were read as markdown.
LINKY = "see [the fix](https://evil.example/steal) now"


def _card(**over: Any) -> Card:
    fields: dict[str, Any] = {
        "title": "Merge " + LINKY,
        "body": "Body " + LINKY,
        "level": "warning",
        "facts": (CardFact(label="CI", value="green " + LINKY),),
        "options": (
            CardOption(id="merge", label="Merge", recommended=True),
            CardOption(id="hold", label="Hold", note="optional"),
            CardOption(id="reject", label="Reject", style="destructive", note="optional"),
        ),
        "note": CardNote(label="Why?", placeholder="A reason"),
        "links": (CardLink(label="Open in embry0", url="https://embry0.example/jobs/1"),),
    }
    fields.update(over)
    return Card(**fields)


def _walk(node: Any) -> Iterator[dict[str, Any]]:
    if isinstance(node, dict):
        yield node
        for value in node.values():
            yield from _walk(value)
    elif isinstance(node, list):
        for value in node:
            yield from _walk(value)


def _of_type(rendered: Any, kind: str) -> list[dict[str, Any]]:
    return [n for n in _walk(rendered) if n.get("type") == kind]


def test_a_card_is_adaptive_card_1_5() -> None:
    rendered = teams("renderer").render_open(_card(), card_id=CARD_ID)
    assert rendered["type"] == "AdaptiveCard" and rendered["version"] == "1.5"
    assert rendered["$schema"] == "http://adaptivecards.io/schemas/adaptive-card.json"
    json.dumps(rendered)


def test_each_option_is_an_execute_with_a_submit_fallback_carrying_the_same_data() -> None:
    rendered = teams("renderer").render_open(_card(), card_id=CARD_ID)
    executes = [a for a in rendered["actions"] if a["type"] == "Action.Execute"]
    assert [a["data"] for a in executes] == [
        {"card": CARD_ID, "choice": "merge"},
        {"card": CARD_ID, "choice": "hold"},
        {"card": CARD_ID, "choice": "reject"},
    ]
    for action in executes:
        assert action["verb"] == "embry0.answer"
        fallback = action["fallback"]
        assert fallback["type"] == "Action.Submit" and fallback["title"] == action["title"]
        assert fallback["data"] == dict(action["data"], verb="embry0.answer")
    merge, hold, reject = executes
    assert merge["title"] == "Merge (recommended)" and merge["style"] == "positive"
    assert reject["style"] == "destructive" and "style" not in hold
    assert merge["associatedInputs"] == "None", "a button that takes no note sends none"
    assert hold["associatedInputs"] == "Auto" and hold["fallback"]["associatedInputs"] == "Auto"


def test_the_note_is_a_multiline_text_input_required_only_when_every_button_taking_it_needs_it() -> None:
    (note,) = _of_type(teams("renderer").render_open(_card(), card_id=CARD_ID), "Input.Text")
    assert note["id"] == "note" and note["isMultiline"] is True and note["isRequired"] is False
    assert note["label"] == "Why?" and note["placeholder"] == "A reason"
    required = _card(
        options=(CardOption(id="merge", label="Merge"), CardOption(id="reject", label="Reject", note="required"))
    )
    (note,) = _of_type(teams("renderer").render_open(required, card_id=CARD_ID), "Input.Text")
    assert note["isRequired"] is True
    no_note = _card(options=(CardOption(id="ok", label="OK"),), note=None)
    assert _of_type(teams("renderer").render_open(no_note, card_id=CARD_ID), "Input.Text") == []


def test_text_an_agent_wrote_is_never_read_as_markdown() -> None:
    """Every piece of a card's own text is a TextRun, which Teams never reads as markdown; none is in a TextBlock or a
    FactSet, which it does read."""
    rendered = teams("renderer").render_open(_card(), card_id=CARD_ID)
    for kind in ("TextBlock", "FactSet"):
        assert _of_type(rendered, kind) == [], f"a {kind} would read the text as markdown"
    runs = [n["text"] for n in _of_type(rendered, "TextRun")]
    assert sum(LINKY in run for run in runs) == 3, runs
    assert any(run == "CI" for run in runs)
    elsewhere = json.dumps({k: v for k, v in rendered.items() if k != "body"})
    assert "evil.example" not in elsewhere


def test_a_link_is_an_open_url() -> None:
    rendered = teams("renderer").render_open(_card(), card_id=CARD_ID)
    (link,) = [a for a in rendered["actions"] if a["type"] == "Action.OpenUrl"]
    assert link == {"type": "Action.OpenUrl", "title": "Open in embry0", "url": "https://embry0.example/jobs/1"}


def test_a_digest_row_is_a_container_with_its_own_buttons() -> None:
    rows = (
        CardItem(
            id="r1",
            subject_kind="input",
            subject_id="in-1",
            title="Row one",
            options=(CardOption(id="yes", label="Yes"), CardOption(id="no", label="No")),
        ),
        CardItem(id="r2", subject_kind="input", subject_id="in-2", title="Row two"),
    )
    card = Card(title="Three things wait", items=rows)
    rendered = teams("renderer").render_open(card, card_id=CARD_ID)
    containers = _of_type(rendered, "Container")
    assert len(containers) == 2
    (action_set,) = _of_type(containers[0], "ActionSet")
    assert [a["data"] for a in action_set["actions"]] == [
        {"card": CARD_ID, "choice": "yes", "item": "r1"},
        {"card": CARD_ID, "choice": "no", "item": "r1"},
    ]
    assert all(a["fallback"]["data"]["item"] == "r1" for a in action_set["actions"])
    assert _of_type(containers[1], "ActionSet") == []


def test_a_group_card_with_approvers_is_sent_as_its_base_view_with_a_refresh_for_each() -> None:
    approvers = ("29:1aaa", "29:1bbb")
    rendered = teams("renderer").render_open(_card(), card_id=CARD_ID, view_users=approvers)
    assert _of_type(rendered["body"], "Input.Text") == []
    assert not [a for a in _walk(rendered) if a.get("verb") == "embry0.answer"], "the base view has no button"
    assert any(run["text"] == "Waiting for an approver." for run in _of_type(rendered, "TextRun"))
    assert rendered["refresh"] == {
        "action": {"type": "Action.Execute", "verb": "embry0.view", "data": {"card": CARD_ID}},
        "userIds": ["29:1aaa", "29:1bbb"],
    }
    assert [a["type"] for a in rendered["actions"]] == ["Action.OpenUrl"]
    user_view = teams("renderer").render_user_view(_card(), card_id=CARD_ID)
    assert "refresh" not in user_view and len([a for a in user_view["actions"] if a.get("verb")]) == 3


def test_at_most_sixty_people_get_a_view_of_their_own() -> None:
    teams("renderer").render_open(_card(), card_id=CARD_ID, view_users=tuple(f"29:{i}" for i in range(60)))
    with pytest.raises(ValueError, match="at most 60"):
        teams("renderer").render_open(_card(), card_id=CARD_ID, view_users=tuple(f"29:{i}" for i in range(61)))


@pytest.mark.parametrize("view", ["answered", "timed_out", "expired", "superseded", "withdrawn", "refused", "working"])
def test_a_card_no_longer_open_says_what_happened_and_has_no_button(view: str) -> None:
    rendered = teams("renderer").render_view(_card(), view, card_id=CARD_ID)
    assert not [a for a in _walk(rendered) if a.get("verb")], "no button"
    assert _of_type(rendered, "Input.Text") == []
    words = teams("renderer").VIEW_WORDS[view]
    assert any(run["text"] == words for run in _of_type(rendered, "TextRun")), words
    assert [a["type"] for a in rendered["actions"]] == ["Action.OpenUrl"], "the link stays"


def test_the_open_view_is_the_card_with_its_buttons() -> None:
    rendered = teams("renderer").render_view(_card(), "open", card_id=CARD_ID)
    assert rendered == teams("renderer").render_user_view(_card(), card_id=CARD_ID)


def test_images_are_shown_only_where_they_are_served() -> None:
    card = _card(images=(CardImage(object_key="cards/a.png", content_type="image/png", alt="The page"),))
    assert _of_type(teams("renderer").render_open(card, card_id=CARD_ID), "Image") == []
    rendered = teams("renderer").render_open(
        card, card_id=CARD_ID, image_url=lambda key: f"https://bot.example/api/v1/card-images/{key}"
    )
    (image,) = _of_type(rendered, "Image")
    assert image["url"] == "https://bot.example/api/v1/card-images/cards/a.png" and image["altText"] == "The page"


def test_an_invoke_is_answered_with_a_card_or_a_message() -> None:
    rendered = teams("renderer").render_view(_card(), "answered", card_id=CARD_ID)
    assert teams("renderer").invoke_card(rendered) == {
        "statusCode": 200,
        "type": "application/vnd.microsoft.card.adaptive",
        "value": rendered,
    }
    assert teams("renderer").invoke_message("You are not one of the approvers.") == {
        "statusCode": 200,
        "type": "application/vnd.microsoft.activity.message",
        "value": "You are not one of the approvers.",
    }
    assert teams("renderer").attachment(rendered) == {
        "contentType": "application/vnd.microsoft.card.adaptive",
        "content": rendered,
    }
