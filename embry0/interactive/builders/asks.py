"""An ask about a decision as a card: work on offer, or finished work to review (spec 2026-12-10, section 5.4).

A decision (``embry0.services.decisions``) already says what a chat shows of
it: its verdict, its facts, why, and what a yes starts. Work on offer is
started, turned down, put off for a week or sent to someone; finished work is
merged, while a merge approval for it is pending, or sent to someone. A
button is offered only where the decision offers its action. "Send to
someone" takes the person's email or login in the note.

A held decision (one a chat is spared, such as a low-readiness ticket) is
never carded.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Final

from embry0.interactive.builders import BuiltCard, Meaning, dashboard_link, label, mapping, path_part
from embry0.interactive.card import Card, CardFact, CardLink, CardNote, CardOption, Level

#: How long "Later" puts work on offer off, in days: ``embry0.api.v1.asks.LATER_DAYS``, which answers it.
LATER_DAYS: Final = 7
#: A decision's tone, as how much a card asks for attention.
_LEVELS: dict[str, Level] = {"bad": "attention", "warn": "warning", "good": "success", "info": "info"}
#: Each stage's buttons, in order: the action, its label.
_BUTTONS: dict[str, tuple[tuple[str, str], ...]] = {
    "offered": (
        ("start", "Start"),
        ("decline", "Not this"),
        ("later", f"Later ({LATER_DAYS} days)"),
        ("send_to", "Send to someone"),
    ),
    "done": (("merge", "Merge"), ("send_to", "Send to someone")),
}


@dataclass(frozen=True)
class DecisionAsk:
    """An ask due to one person: its id, and its decision as the decisions API shows it."""

    ask_id: str
    decision: Mapping[str, Any]


def build_ask_card(ask: DecisionAsk, *, dashboard_url: str = "") -> BuiltCard:
    decision = ask.decision
    decision_id = str(decision.get("id") or "")
    if not decision_id:
        raise ValueError("an ask's decision has an id")
    if decision.get("held"):
        raise ValueError(f"decision {decision_id} is held: it is never carded")
    stage = str(decision.get("stage") or "")
    if stage not in _BUTTONS:
        raise ValueError(f"decision {decision_id} is at stage {stage!r}, which no card asks about")
    links = mapping(decision.get("links"))
    offered = {str(a) for a in decision.get("actions") or ()}
    yes_starts = str(decision.get("yes_starts") or "").strip()
    buttons: list[CardOption] = []
    meanings: dict[str, Meaning] = {}
    for action, text in _BUTTONS[stage]:
        if action not in offered or (action == "merge" and not links.get("merge_approval")):
            continue
        buttons.append(
            CardOption(
                id=action,
                label=text,
                style="positive" if action in ("start", "merge") else "default",
                recommended=action == "start" and bool(yes_starts),
                note="required" if action == "send_to" else "none",
            )
        )
        meanings[action] = Meaning(action)
    if not buttons:
        raise ValueError(f"decision {decision_id} offers nothing a card can answer")

    verdict = mapping(decision.get("verdict"))
    facts = [CardFact(label="Repository", value=str(decision.get("repo") or ""))] if decision.get("repo") else []
    if verdict.get("label"):
        facts.append(CardFact(label="Verdict", value=str(verdict["label"])))
    for fact in decision.get("facts") or ():
        if isinstance(fact, Mapping) and fact.get("label") and fact.get("value"):
            facts.append(CardFact(label=label(str(fact["label"])), value=str(fact["value"])))
    body = [part for part in (str(decision.get("why") or "").strip(),) if part]
    if yes_starts:
        body.append(f"A yes starts: {yes_starts}")
    extra: list[CardLink] = []
    for key, text in (("pr", "Pull request"), ("url", "Where it came from")):
        url = str(links.get(key) or "")
        if url.startswith(("http://", "https://")):
            extra.append(CardLink(label=text, url=url))
    card = Card(
        title=str(decision.get("title") or decision.get("kind_label") or "A decision waits on you"),
        body="\n\n".join(body),
        level=_LEVELS.get(str(verdict.get("tone") or ""), "info"),
        facts=tuple(facts),
        options=tuple(buttons),
        note=(
            CardNote(label="To send it to someone: their email or login", placeholder="name@example.com")
            if "send_to" in meanings
            else None
        ),
        links=(*extra, *dashboard_link(dashboard_url, f"/decisions/{path_part(decision_id)}")),
    )
    return BuiltCard(
        subject_kind="ask",
        subject_id=ask.ask_id,
        card=card,
        meanings=meanings,
        job_id=str(links["job"]) if links.get("job") else None,
        decision_id=decision_id,
        repo=str(decision.get("repo") or "") or None,
    )
