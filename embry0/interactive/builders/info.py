"""Information cards: nothing to decide, something to know (spec 2026-12-10, section 5.5).

Two of them: a job that waits for an LLM account, which goes on by itself
when the account is ready, and an answer embry0 could not apply when it
cannot say so in the card that was pressed.

A notice's subject names what it is about, so each is sent once. An
account wait's is the job's wait run: from its first park until the job
leaves the wait (it resumes or ends), however often it is parked again in
between (a busy local model re-parks a job about every 20 minutes). Its
card stays live for the run, so a re-park queues nothing new, and is
superseded when the job leaves the wait. An answer not applied is about the
card whose answer it was.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime

from embry0.interactive.builders import BuiltCard, dashboard_link, path_part
from embry0.interactive.card import Card, CardFact


@dataclass(frozen=True)
class AccountWaitNotice:
    """A job parked until an LLM account is ready (``jobs.account_wait``)."""

    job_id: str
    repo: str
    title: str
    provider: str
    #: Why it waits, as ``account_wait.reason`` says it: ``rate_limited``, ``quota_exhausted``, ``local_busy``, ...
    reason: str
    until: datetime | None = None
    #: When the wait run began, its first park, which re-parks keep: ``account_wait`` holds no such time yet (each park
    #: writes its own ``since``), so step 4 adds it. None keys the run on the job alone.
    first_parked: datetime | None = None

    @property
    def run(self) -> str:
        """The notice's subject, the job's wait run: ``wait:<job>``, and its first park in UTC once that is known.
        Nothing in it changes when the job is parked again within the run."""
        if self.first_parked is None:
            return f"wait:{self.job_id}"
        return f"wait:{self.job_id}:{self.first_parked.astimezone(UTC).isoformat()}"


@dataclass(frozen=True)
class AnswerNotAppliedNotice:
    """An answer a person gave that embry0 could not apply, told apart from the card they pressed."""

    #: The card whose answer this is.
    card_id: str
    title: str
    why: str
    job_id: str | None = None
    repo: str | None = None


def build_account_wait_card(notice: AccountWaitNotice, *, dashboard_url: str = "") -> BuiltCard:
    facts = [
        CardFact(label="Repository", value=notice.repo),
        CardFact(label="Account", value=notice.provider or "LLM"),
        CardFact(label="Why", value=notice.reason.replace("_", " ") or "waiting"),
    ]
    if notice.until is not None:
        facts.append(CardFact(label="Tries again", value=notice.until.astimezone(UTC).strftime("%Y-%m-%d %H:%M UTC")))
    card = Card(
        title=f"Waiting: {notice.title}" if notice.title.strip() else "A job waits for an account",
        body="It goes on by itself when the account is ready. Nothing is needed from you.",
        level="info",
        facts=tuple(facts),
        links=dashboard_link(dashboard_url, f"/jobs/{path_part(notice.job_id)}"),
    )
    return BuiltCard(
        subject_kind="info", subject_id=notice.run, card=card, meanings={}, job_id=notice.job_id, repo=notice.repo
    )


def build_answer_not_applied_card(notice: AnswerNotAppliedNotice, *, dashboard_url: str = "") -> BuiltCard:
    card = Card(
        title=f"Your answer could not be applied: {notice.title}" if notice.title.strip() else "An answer not applied",
        body=notice.why.strip(),
        level="attention",
        links=dashboard_link(dashboard_url, f"/jobs/{path_part(notice.job_id)}") if notice.job_id else (),
    )
    return BuiltCard(
        subject_kind="info",
        subject_id=f"not-applied:{notice.card_id}",
        card=card,
        meanings={},
        job_id=notice.job_id,
        repo=notice.repo,
    )
