"""A paused job as a card (spec 2026-12-10, section 5.2).

The buttons are the options the pause itself offers, in words, so a pause
reason added later needs no card code: an option this module has no words
for is shown as its own name. One is recommended: merging it as it is when
the latest review approved, stopping when the budget's most a continue may
add is reached, otherwise continuing. The note is the guidance the next try
is given.

A job that waits for an LLM account has nothing to decide: its card is an
information card (:mod:`embry0.interactive.builders.info`).
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from embry0.interactive.builders import BuiltCard, Meaning, dashboard_link, label, path_part
from embry0.interactive.card import ID_PATTERN, Card, CardFact, CardNote, CardOption, Style
from embry0.services.job_status_words import option_words

_ID = re.compile(ID_PATTERN)


@dataclass(frozen=True)
class JobPause:
    """A job paused for a person's choice: its row and its latest pause's summary (the ``interrupt`` event)."""

    job_id: str
    repo: str
    #: What the job is: its issue's or brief's title.
    title: str
    #: The pause's own message.
    message: str
    reason: str
    #: The choices the pause offers, in its order (``continue_retrying``, ``merge_as_is``, ``abandon``, ...).
    options: tuple[str, ...]
    retry_count: int = 0
    #: The pause's ``budget`` summary when the job is over its budget: ``spent``, ``cap``, ``continue_adds`` and,
    #: under a hard ceiling, ``continue_max``.
    budget: Mapping[str, Any] = field(default_factory=dict)
    #: The latest review's verdict in words, and whether it approved.
    review_verdict: str = ""
    review_approved: bool = False
    #: Whether a continue may add nothing more under the budget's ceiling.
    continue_max_reached: bool = False
    #: When the pause expires (``jobs.pause_expires_at``); the card expires with it.
    expires_at: datetime | None = None


def recommended_option(pause: JobPause) -> str | None:
    """The option a person is pointed to, among those the pause offers; None when none of the three is offered."""
    if pause.review_approved and "merge_as_is" in pause.options:
        return "merge_as_is"
    if pause.continue_max_reached and "abandon" in pause.options:
        return "abandon"
    if "continue_retrying" in pause.options:
        return "continue_retrying"
    return None


def _words(option: str) -> str:
    words = option_words(option)
    if words == option:
        words = option.replace("_", " ").strip()
    return words[:1].upper() + words[1:]


def _money(value: Any) -> str:
    return f"${float(value or 0):,.2f}"


def build_pause_card(pause: JobPause, *, dashboard_url: str = "") -> BuiltCard:
    if not pause.options:
        raise ValueError("a pause with no option to choose is an information card, not a question")
    pick = recommended_option(pause)
    buttons: list[CardOption] = []
    meanings: dict[str, Meaning] = {}
    for i, option in enumerate(dict.fromkeys(pause.options), start=1):
        oid = option if _ID.fullmatch(option) else f"choice-{i}"
        style: Style = "destructive" if option == "abandon" else "default"
        buttons.append(
            CardOption(id=oid, label=label(_words(option)), style=style, recommended=option == pick, note="optional")
        )
        meanings[oid] = Meaning("resume", option)
    facts = [CardFact(label="Repository", value=pause.repo), CardFact(label="Retries", value=str(pause.retry_count))]
    if pause.budget:
        facts.append(
            CardFact(label="Budget", value=f"{_money(pause.budget.get('spent'))} of {_money(pause.budget.get('cap'))}")
        )
        if "continue_retrying" in pause.options and pause.budget.get("continue_adds") is not None:
            adds = _money(pause.budget.get("continue_adds"))
            most = pause.budget.get("continue_max")
            facts.append(
                CardFact(
                    label="Continuing adds", value=adds + (f", at most {_money(most)}" if most is not None else "")
                )
            )
    if pause.review_verdict:
        facts.append(CardFact(label="Latest review", value=pause.review_verdict))
    card = Card(
        title=f"Paused: {pause.title}" if pause.title.strip() else "A job paused",
        body=pause.message.strip(),
        level="warning",
        facts=tuple(facts),
        options=tuple(buttons),
        note=CardNote(label="Guidance for the next try (optional)", placeholder="What should it do differently?"),
        links=dashboard_link(dashboard_url, f"/jobs/{path_part(pause.job_id)}"),
    )
    return BuiltCard(
        subject_kind="pause",
        subject_id=pause.job_id,
        card=card,
        meanings=meanings,
        job_id=pause.job_id,
        repo=pause.repo,
        expires_at=pause.expires_at,
    )
