"""Question cards (spec 2026-12-10, section 10): the outbox, and each card's delivery and answer.

A card is written ``queued`` by whoever asks the question, in the same
transaction as its subject's change when there is one (``conn``), and the
sender (:mod:`embry0.interactive.sender`) takes it from there: it claims a
due card (``sending``), and records what became of it. One card per subject,
person and chat is live (queued, sending, sent or answered) at a time.
"""

from __future__ import annotations

import secrets
from collections.abc import Sequence
from datetime import datetime
from typing import Any, Final

import asyncpg

from embry0.interactive.builders import BuiltCard
from embry0.storage.database import DatabasePool

#: The states a card is live in: waiting to be sent, being sent, sent and waiting for a press, or pressed and being
#: applied. ``uq_question_cards_live`` allows one such card per subject, person and chat.
LIVE_STATES: Final = ("queued", "sending", "sent", "answered")
#: Every state a card can be in (``question_cards.state``).
STATES: Final = (
    *LIVE_STATES,
    "applied",
    "apply_failed",
    "timed_out",
    "expired",
    "superseded",
    "withdrawn",
    "refused",
    "undeliverable",
    "failed",
    "dry_run",
)
#: The states the sender ends a card it could not send in.
UNSENT_ENDS: Final = ("expired", "undeliverable", "failed")


def new_card_id() -> str:
    return "qcard-" + secrets.token_hex(6)


class QuestionCardsRepository:
    def __init__(self, db: DatabasePool) -> None:
        self._db = db

    async def queue(
        self,
        built: BuiltCard,
        *,
        channel: str,
        recipient_person_id: str | None = None,
        conversation_ref: str | None = None,
        approvers: Sequence[str] = (),
        reminder_of: str | None = None,
        conn: asyncpg.Connection | None = None,
    ) -> str | None:
        """Write ``built`` as a queued card, due now; its id, or None when a live card of the same subject goes to
        the same person and chat already.

        ``conn`` writes it in the caller's transaction, so it commits, or not, with the subject's change.
        """
        if recipient_person_id is None and conversation_ref is None:
            raise ValueError("a card goes to a person or a chat")
        card_id = new_card_id()
        sql = """
            INSERT INTO question_cards (
                id, subject_kind, subject_id, job_id, decision_id, repo, recipient_person_id, conversation_ref,
                approvers, card, options, items, channel, expires_at, reminder_of
            )
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9::text[], $10::jsonb, $11::jsonb, $12::jsonb, $13, $14, $15)
            ON CONFLICT (subject_kind, subject_id, recipient_person_id, conversation_ref)
                WHERE state IN ('queued', 'sending', 'sent', 'answered')
                DO NOTHING
            RETURNING id
        """
        args = (
            card_id,
            built.subject_kind,
            built.subject_id,
            built.job_id,
            built.decision_id,
            built.repo,
            recipient_person_id,
            conversation_ref,
            list(approvers),
            built.card.model_dump(mode="json"),
            built.options_rows(),
            built.items_rows(),
            channel,
            built.expires_at,
            reminder_of,
        )
        if conn is not None:
            return await conn.fetchval(sql, *args)  # type: ignore[no-any-return]
        return await self._db.fetchval(sql, *args)  # type: ignore[no-any-return]

    async def get(self, card_id: str) -> dict[str, Any] | None:
        row = await self._db.fetchrow("SELECT * FROM question_cards WHERE id = $1", card_id)
        return dict(row) if row else None

    async def claim(self, *, now: datetime, limit: int) -> list[dict[str, Any]]:
        """Up to ``limit`` queued cards due at ``now``, oldest due first, moved to ``sending``: no other sender
        takes them meanwhile."""
        rows = await self._db.fetch(
            """
            UPDATE question_cards SET state = 'sending', updated_at = $1
             WHERE id IN (
                SELECT id FROM question_cards
                 WHERE state = 'queued' AND next_attempt_at <= $1
                 ORDER BY next_attempt_at, created_at, id
                 LIMIT $2
                 FOR UPDATE SKIP LOCKED
             )
            RETURNING *
            """,
            now,
            limit,
        )
        return sorted((dict(r) for r in rows), key=lambda r: (r["next_attempt_at"], r["created_at"], r["id"]))

    async def requeue_stale(self, *, before: datetime, now: datetime) -> int:
        """Put back in the queue each card a sender claimed before ``before`` and never finished (it stopped)."""
        status = await self._db.execute(
            "UPDATE question_cards SET state = 'queued', updated_at = $2 WHERE state = 'sending' AND updated_at < $1",
            before,
            now,
        )
        return int(status.rsplit(" ", 1)[-1])

    async def sent(self, card_id: str, *, conversation_ref: str, activity_id: str, now: datetime) -> None:
        await self._db.execute(
            """
            UPDATE question_cards
               SET state = 'sent', conversation_ref = $2, activity_id = $3, sent_at = $4, attempts = attempts + 1,
                   failing_since = NULL, last_error = NULL, updated_at = $4
             WHERE id = $1 AND state = 'sending'
            """,
            card_id,
            conversation_ref,
            activity_id,
            now,
        )

    async def dry_run(self, card_id: str, *, conversation_ref: str | None, now: datetime) -> None:
        """Stored as built and never sent: ``conversation_ref`` is where it would have gone, when that was known."""
        await self._db.execute(
            """
            UPDATE question_cards SET state = 'dry_run', conversation_ref = COALESCE($2, conversation_ref),
                   updated_at = $3
             WHERE id = $1 AND state = 'sending'
            """,
            card_id,
            conversation_ref,
            now,
        )

    async def failed_attempt(self, card_id: str, *, error: str, retry_at: datetime, now: datetime) -> None:
        """A send that failed and is tried again at ``retry_at``; the first of a run of failures starts its clock."""
        await self._db.execute(
            """
            UPDATE question_cards
               SET state = 'queued', attempts = attempts + 1, last_error = $2, next_attempt_at = $3,
                   failing_since = COALESCE(failing_since, $4), updated_at = $4
             WHERE id = $1 AND state = 'sending'
            """,
            card_id,
            error,
            retry_at,
            now,
        )

    async def wait(self, card_id: str, *, why: str, until: datetime, now: datetime) -> None:
        """Back in the queue until ``until``, without a failed attempt: its recipient cannot be reached yet."""
        await self._db.execute(
            """
            UPDATE question_cards SET state = 'queued', last_error = $2, next_attempt_at = $3, updated_at = $4
             WHERE id = $1 AND state = 'sending'
            """,
            card_id,
            why,
            until,
            now,
        )

    async def end_unsent(self, card_id: str, *, state: str, error: str | None, now: datetime, attempted: bool) -> None:
        """Ended without being sent: ``expired``, ``undeliverable`` or ``failed`` (:data:`UNSENT_ENDS`)."""
        if state not in UNSENT_ENDS:
            raise ValueError(f"a card that was not sent ends {', '.join(UNSENT_ENDS)}, not {state!r}")
        await self._db.execute(
            """
            UPDATE question_cards SET state = $2, last_error = COALESCE($3, last_error),
                   attempts = attempts + $5::int, updated_at = $4
             WHERE id = $1 AND state = 'sending'
            """,
            card_id,
            state,
            error,
            now,
            1 if attempted else 0,
        )
