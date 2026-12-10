"""Card builders: one per kind of subject, each turning its subject into a card (spec 2026-12-10, section 5).

A builder is a pure function of its subject, a frozen dataclass its module
defines from what the subject's own rows already hold. It returns a
:class:`BuiltCard`: the :class:`~embry0.interactive.card.Card` a person sees,
and what each button does to the subject (:class:`Meaning`), which the
card's row keeps and the chat never sees. :func:`build` picks the builder by
the subject's type.

A digest card (``subject_kind`` ``digest``) is built by the feature that
sends digests: this package defines the card's rows, not which subjects a
digest holds.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any
from urllib.parse import quote

from embry0.interactive.card import LABEL_MAX, Card, CardLink, SubjectKind


@dataclass(frozen=True)
class Meaning:
    """What pressing a button does to its subject: the subject's service's verb, and the value it takes.

    ``value`` None is a verb that takes none, or takes the card's note (an answer typed in).
    """

    action: str
    value: str | None = None

    def as_row(self) -> dict[str, Any]:
        return {"action": self.action, "value": self.value}


@dataclass(frozen=True)
class BuiltCard:
    """A card and what each of its buttons does, with the facts its row is found by."""

    subject_kind: SubjectKind
    subject_id: str
    card: Card
    #: By option id: every button of the card, and nothing else.
    meanings: Mapping[str, Meaning]
    #: By a digest row's id, then option id: every button of every row.
    item_meanings: Mapping[str, Mapping[str, Meaning]] = field(default_factory=dict)
    job_id: str | None = None
    decision_id: str | None = None
    repo: str | None = None
    #: When the card stops being answerable, with its subject (a pause's expiry); None: it follows its subject only.
    expires_at: datetime | None = None

    def __post_init__(self) -> None:
        if not self.subject_id:
            raise ValueError("a card's subject has an id")
        buttons = {o.id for o in self.card.options}
        if set(self.meanings) != buttons:
            raise ValueError(
                f"each button means one thing: buttons {sorted(buttons)}, meanings {sorted(self.meanings)}"
            )
        rows = {item.id: {o.id for o in item.options} for item in self.card.items}
        if set(self.item_meanings) != {i for i, ids in rows.items() if ids}:
            raise ValueError("each row with buttons has its meanings, and only those rows")
        for item_id, meanings in self.item_meanings.items():
            if set(meanings) != rows[item_id]:
                raise ValueError(f"row {item_id!r}: each button means one thing")

    def options_rows(self) -> list[dict[str, Any]]:
        """``question_cards.options``: each button, its label and what it does."""
        return [{"id": o.id, "label": o.label, **self.meanings[o.id].as_row()} for o in self.card.options]

    def items_rows(self) -> list[dict[str, Any]]:
        """``question_cards.items``: each row's subject, its state (open until answered) and its buttons."""
        return [
            {
                "id": item.id,
                "subject_kind": item.subject_kind,
                "subject_id": item.subject_id,
                "state": "open",
                "options": [
                    {"id": o.id, "label": o.label, **self.item_meanings[item.id][o.id].as_row()} for o in item.options
                ],
            }
            for item in self.card.items
        ]


def label(text: str) -> str:
    """``text`` on one line, cut to fit a button."""
    flat = " ".join(str(text).split())
    return flat if len(flat) <= LABEL_MAX else flat[: LABEL_MAX - 1].rstrip() + "…"


def dashboard_link(dashboard_url: str, path: str, *, text: str = "Open in embry0") -> tuple[CardLink, ...]:
    """The link to ``path`` on the dashboard at ``dashboard_url``; none when the deployment has no public dashboard."""
    base = dashboard_url.strip().rstrip("/")
    if not base.startswith(("http://", "https://")):
        return ()
    return (CardLink(label=text, url=base + path),)


def mapping(value: Any) -> Mapping[str, Any]:
    """``value`` when it is a mapping, else an empty one: a stored row's JSON object read without trusting it."""
    return value if isinstance(value, Mapping) else {}


def path_part(value: str) -> str:
    """``value`` as one segment of a dashboard path."""
    return quote(value, safe="")


def build(subject: object, *, dashboard_url: str = "") -> BuiltCard:
    """The card for ``subject``, by its type's builder; :class:`TypeError` for a type no builder takes."""
    builder = _builders().get(type(subject))
    if builder is None:
        raise TypeError(f"no card builder takes a {type(subject).__name__}")
    return builder(subject, dashboard_url=dashboard_url)


def _builders() -> dict[type, Callable[..., BuiltCard]]:
    from embry0.interactive.builders.asks import DecisionAsk, build_ask_card
    from embry0.interactive.builders.info import (
        AccountWaitNotice,
        AnswerNotAppliedNotice,
        build_account_wait_card,
        build_answer_not_applied_card,
    )
    from embry0.interactive.builders.merges import MergeAsk, build_merge_card
    from embry0.interactive.builders.pauses import JobPause, build_pause_card
    from embry0.interactive.builders.questions import AgentQuestion, build_question_card

    return {
        AgentQuestion: build_question_card,
        JobPause: build_pause_card,
        MergeAsk: build_merge_card,
        DecisionAsk: build_ask_card,
        AccountWaitNotice: build_account_wait_card,
        AnswerNotAppliedNotice: build_answer_not_applied_card,
    }
