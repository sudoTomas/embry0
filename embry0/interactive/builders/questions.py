"""An agent's blocking question as a card (spec 2026-12-10, section 5.1).

The question's options are buttons, as many as fit beside the buttons every
question card has: "Send my answer", which sends what is typed in the note,
and "Skip". A card has at most :data:`~embry0.interactive.card.MAX_OPTIONS`
buttons, so three options fit, or two when a suggested answer needs a button
of its own. A suggested answer is the recommended button: the option it
names, or "Use the suggestion" when it names none shown. Options that do not
fit are folded into the body, to be typed in.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime

from embry0.interactive.builders import BuiltCard, Meaning, dashboard_link, label, path_part
from embry0.interactive.card import MAX_OPTIONS, Card, CardFact, CardNote, CardOption


@dataclass(frozen=True)
class AgentQuestion:
    """One blocking question an agent asked a person: an ``issue_inputs`` row, with the options it offered."""

    input_id: str
    job_id: str
    repo: str
    question: str
    #: The node that asked: triage, the developer, the reviewer.
    asking_node: str = ""
    issue_id: str | None = None
    options: tuple[str, ...] = ()
    suggested_answer: str | None = None
    #: The round of asking this question belongs to, and the job's cap on rounds.
    round: int | None = None
    round_cap: int | None = None
    #: When the job pauses if nobody answers; None while it waits for good.
    pauses_at: datetime | None = None


def _options(question: AgentQuestion) -> tuple[list[str], list[str], str | None, int | None]:
    """The options shown and those folded, the suggestion, and which shown option it names (None: its own button)."""
    seen: set[str] = set()
    options: list[str] = []
    for option in question.options:
        text = " ".join(str(option).split())
        if text and text.casefold() not in seen:
            seen.add(text.casefold())
            options.append(text)
    suggestion = " ".join((question.suggested_answer or "").split()) or None
    named = next((i for i, o in enumerate(options) if suggestion and o.casefold() == suggestion.casefold()), None)
    # Send my answer and Skip, and the suggestion's own button when it names no option shown.
    room = MAX_OPTIONS - 2
    if named is not None and named < room:
        return options[:room], options[room:], suggestion, named
    room = MAX_OPTIONS - (3 if suggestion else 2)
    return options[:room], options[room:], suggestion, None


def build_question_card(question: AgentQuestion, *, dashboard_url: str = "") -> BuiltCard:
    shown, folded, suggestion, named = _options(question)
    buttons: list[CardOption] = []
    meanings: dict[str, Meaning] = {}
    for i, option in enumerate(shown, start=1):
        oid = f"option-{i}"
        buttons.append(CardOption(id=oid, label=label(option), recommended=named == i - 1, note="optional"))
        meanings[oid] = Meaning("answer", option)
    if suggestion and named is None:
        buttons.append(CardOption(id="suggested", label="Use the suggestion", recommended=True, note="optional"))
        meanings["suggested"] = Meaning("answer", suggestion)
    buttons.append(CardOption(id="answer", label="Send my answer", note="required"))
    meanings["answer"] = Meaning("answer")
    buttons.append(CardOption(id="skip", label="Skip"))
    meanings["skip"] = Meaning("skip")

    body = [question.question.strip()]
    if suggestion and named is None:
        body.append(f"Suggested: {suggestion}")
    if folded:
        body.append("Other options: " + "; ".join(folded) + ", or type it below.")
    facts = [CardFact(label="Repository", value=question.repo)]
    facts.append(
        CardFact(label="Issue", value=question.issue_id)
        if question.issue_id
        else CardFact(label="Job", value=question.job_id)
    )
    if question.asking_node:
        facts.append(CardFact(label="Asked by", value=question.asking_node))
    if question.round is not None and question.round_cap is not None:
        facts.append(CardFact(label="Round", value=f"{question.round} of {question.round_cap}"))
    if question.pauses_at is not None:
        facts.append(
            CardFact(
                label="Pauses if unanswered", value=question.pauses_at.astimezone(UTC).strftime("%Y-%m-%d %H:%M UTC")
            )
        )
    page = (
        f"/issues/{path_part(question.issue_id)}" if question.issue_id else f"/jobs/{path_part(question.job_id)}"
    ) + f"#question-{path_part(question.input_id)}"
    card = Card(
        title=f"A question about {question.repo}",
        body="\n\n".join(body),
        facts=tuple(facts),
        options=tuple(buttons),
        note=CardNote(
            label="Your answer" if not shown else "Your answer, or context for the option you pick",
            placeholder="Type here",
        ),
        links=dashboard_link(dashboard_url, page),
    )
    return BuiltCard(
        subject_kind="input",
        subject_id=question.input_id,
        card=card,
        meanings=meanings,
        job_id=question.job_id,
        repo=question.repo,
    )
