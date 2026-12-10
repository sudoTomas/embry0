"""The platform-neutral card (spec 2026-12-10, section 4): what it may hold, and what it refuses.

A card's buttons each have an id of their own and at most one is recommended;
it has at most five, so a chat's sixth action is left for its link. A digest's
rows have up to two buttons each. A note is there only when a button takes
it, and a button that takes a note needs the card to have one.
"""

from __future__ import annotations

from typing import Any

import pytest
from pydantic import ValidationError

from tests.unit.interactive import core


def _card(**kw: Any) -> Any:
    return core("card").Card(**{"title": "A question", **kw})


def _option(oid: str, **kw: Any) -> Any:
    return core("card").CardOption(id=oid, label=oid.title(), **kw)


def test_a_card_holds_the_spec_s_parts_and_round_trips_through_json() -> None:
    card_mod = core("card")
    card = _card(
        body="Which database?",
        facts=[card_mod.CardFact(label="Repository", value="acme/widgets")],
        options=[_option("yes", recommended=True, note="optional"), _option("no", style="destructive")],
        note=card_mod.CardNote(label="Why", placeholder="Say why"),
        images=[card_mod.CardImage(object_key="qa/run-1/final.png", content_type="image/png", alt="final screen")],
        links=[card_mod.CardLink(label="Open", url="https://dash.example.com/jobs/j1")],
        items=[
            card_mod.CardItem(
                id="lead-1", subject_kind="ask", subject_id="ask-1", title="A lead", options=[_option("start")]
            )
        ],
    )
    assert card_mod.Card.model_validate(card.model_dump(mode="json")) == card, "a stored card reads back the same"
    assert set(card_mod.VIEWS) == {
        "open",
        "answered",
        "timed_out",
        "expired",
        "superseded",
        "withdrawn",
        "refused",
        "working",
    }, "the views are the spec's"


@pytest.mark.parametrize(
    ("kw", "says"),
    [
        ({"options": [{"id": "a", "label": "A"}, {"id": "a", "label": "A"}]}, "an id of its own"),
        (
            {
                "options": [
                    {"id": "a", "label": "A", "recommended": True},
                    {"id": "b", "label": "B", "recommended": True},
                ]
            },
            "at most one",
        ),
        ({"options": [{"id": "o", "label": "O"} for o in "abcdef"]}, "at most 5"),
        ({"options": [{"id": "a", "label": "A", "note": "optional"}]}, "takes a note"),
        ({"note": {"label": "Why"}}, "no option takes it"),
        ({"options": [{"id": "Bad Id", "label": "Bad Id"}]}, "pattern"),
        ({"images": [{"object_key": f"k{i}", "content_type": "image/png"} for i in range(5)]}, "at most 4"),
        ({"images": [{"object_key": "k", "content_type": "image/webp"}]}, "image/png"),
        (
            {
                "items": [
                    {"id": "r", "subject_kind": "ask", "subject_id": "s", "title": "t"},
                    {"id": "r", "subject_kind": "ask", "subject_id": "s2", "title": "t"},
                ]
            },
            "each row",
        ),
        (
            {
                "items": [
                    {
                        "id": "r",
                        "subject_kind": "ask",
                        "subject_id": "s",
                        "title": "t",
                        "options": [{"id": o, "label": o} for o in "abc"],
                    }
                ]
            },
            "at most 2",
        ),
        ({"title": ""}, "at least 1"),
    ],
    ids=[
        "two-buttons-one-id",
        "two-recommended",
        "six-buttons",
        "a-note-button-without-a-note",
        "a-note-no-button-takes",
        "an-id-not-plain",
        "five-images",
        "a-webp-image",
        "two-rows-one-id",
        "a-row-with-three-buttons",
        "no-title",
    ],
)
def test_a_card_that_breaks_a_rule_is_refused(kw: dict[str, Any], says: str) -> None:
    with pytest.raises(ValidationError) as refused:
        _card(**kw)
    assert says in str(refused.value), f"refused for the wrong reason: {refused.value}"


def test_the_note_is_required_only_when_every_button_that_takes_it_needs_it() -> None:
    card_mod = core("card")
    note = card_mod.CardNote(label="Your answer")
    only = _card(options=[_option("send", note="required"), _option("skip")], note=note)
    assert only.note_required is True, "Send my answer needs the note, and Skip does not take it"
    mixed = _card(options=[_option("send_to", note="required"), _option("decline", note="optional")], note=note)
    assert mixed.note_required is False, "one button needs it and another only takes it: the chat cannot require it"


def test_a_card_too_large_is_sent_again_without_images_and_with_a_shorter_body() -> None:
    card_mod = core("card")
    card = _card(
        body="x" * 5000,
        images=[card_mod.CardImage(object_key="k", content_type="image/jpeg")],
        options=[_option("ok")],
    )
    small = card.shrunk()
    assert small.images == () and len(small.body) == card_mod.SHRUNK_BODY and small.body.endswith("…")
    assert small.options == card.options and small.title == card.title, "only the images and the body change"
    assert _card(body="short").shrunk().body == "short", "a short body is kept whole"
