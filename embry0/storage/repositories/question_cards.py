"""Question cards (spec 2026-12-10, section 10): the outbox, and each card's delivery and answer.

A card is written ``queued`` by whoever asks the question, in the same
transaction as its subject's change when there is one (``conn``), and the
sender (:mod:`embry0.interactive.sender`) takes it from there: it claims a
due card (``sending``), records the attempt before it calls the channel, and
records what became of it.

One card per subject and recipient is live at a time (:func:`is_live`). The
recipient is ``recipient_key``, written once at enqueue: ``person:<id>`` or
``chat:<ref>``. The columns a send or a delete changes later
(``conversation_ref``, ``recipient_person_id``) are not part of the key. A
person is reached through their personal chat, so a card for one is queued
for the person, never for that chat: one person has one key.
"""

from __future__ import annotations

import secrets
from collections.abc import Sequence
from datetime import datetime
from typing import Any, Final

import asyncpg
import structlog

from embry0.interactive.builders import BuiltCard
from embry0.storage.database import DatabasePool

logger = structlog.get_logger(__name__)

#: The states a card is live in: waiting to be sent, being sent, sent and waiting for a press, pressed and being
#: applied, or stored by a dry run in place of a send, so a dry run counts what a live run would send.
LIVE_STATES: Final = ("queued", "sending", "sent", "answered", "dry_run")
#: ``uq_question_cards_live``'s predicate, as migration 168 writes it: an INSERT ... ON CONFLICT names it to use the
#: index, so the two must say the same.
LIVE_SQL: Final = "state IN ('queued', 'sending', 'sent', 'answered', 'dry_run')"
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
)
#: The states the sender ends a card it could not send in.
UNSENT_ENDS: Final = ("expired", "undeliverable", "failed")
#: The states a subject's live cards end in when it resolves or moves on elsewhere (:meth:`QuestionCardsRepository.end_subject`).
SUBJECT_ENDS: Final = ("superseded", "withdrawn", "expired", "timed_out")
#: Why a card whose sender stopped mid-send is failed rather than sent again.
OUTCOME_UNKNOWN: Final = (
    "a send was attempted and its outcome is unknown: it may have reached the chat, so it is not sent again"
)
#: Why a card whose sender stopped before it called the channel goes back in the queue.
SENDER_STOPPED: Final = "its sender stopped while handling it"


def is_live(state: str) -> bool:
    """Whether a card in ``state`` is its subject's live card for its recipient."""
    return state in LIVE_STATES


def recipient_key(*, person_id: str | None, conversation_ref: str | None) -> str:
    """The card's recipient as the live index keys it: ``person:<id>`` or ``chat:<ref>``, exactly one of them."""
    if (person_id is None) == (conversation_ref is None):
        raise ValueError("a card goes to a person or a chat")
    return f"person:{person_id}" if person_id is not None else f"chat:{conversation_ref}"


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
        """Write ``built`` as a queued card, due now; its id, or None when its subject's live card goes to the same
        recipient already.

        ``conn`` writes it in the caller's transaction, so it commits, or not, with the subject's change. A
        personal chat is refused: its card is queued for its person, so one person has one key.
        """
        key = recipient_key(person_id=recipient_person_id, conversation_ref=conversation_ref)
        if conversation_ref is not None:
            reader: Any = conn if conn is not None else self._db
            kind = await reader.fetchval("SELECT kind FROM chat_conversations WHERE id = $1", conversation_ref)
            if kind == "personal":
                raise ValueError("a personal chat is reached through its person: queue the card for the person")
        card_id = new_card_id()
        sql = f"""
            INSERT INTO question_cards (
                id, subject_kind, subject_id, job_id, decision_id, repo, recipient_key, recipient_person_id,
                conversation_ref, approvers, card, options, items, channel, expires_at, reminder_of
            )
            VALUES (
                $1, $2, $3, $4, $5, $6, $7, $8, $9, $10::text[], $11::jsonb, $12::jsonb, $13::jsonb, $14, $15, $16
            )
            ON CONFLICT (subject_kind, subject_id, recipient_key) WHERE {LIVE_SQL} DO NOTHING
            RETURNING id
        """
        args = (
            card_id,
            built.subject_kind,
            built.subject_id,
            built.job_id,
            built.decision_id,
            built.repo,
            key,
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
        db: Any = conn if conn is not None else self._db
        queued: str | None = await db.fetchval(sql, *args)
        if queued is None:
            live = await db.fetchrow(
                f"SELECT id, state FROM question_cards WHERE subject_kind = $1 AND subject_id = $2 "
                f"AND recipient_key = $3 AND ({LIVE_SQL})",
                built.subject_kind,
                built.subject_id,
                key,
            )
            logger.debug(
                "question_card_already_live",
                subject_kind=built.subject_kind,
                subject_id=built.subject_id,
                card_id=live["id"] if live else None,
                state=live["state"] if live else None,
            )
        return queued

    async def get(self, card_id: str) -> dict[str, Any] | None:
        row = await self._db.fetchrow("SELECT * FROM question_cards WHERE id = $1", card_id)
        return dict(row) if row else None

    async def claim(self, *, now: datetime, limit: int) -> list[dict[str, Any]]:
        """Up to ``limit`` queued cards due at ``now``, oldest due first, moved to ``sending``: no other sender
        takes them meanwhile."""
        rows = await self._db.fetch(
            """
            UPDATE question_cards SET state = 'sending', attempt_id = NULL, updated_at = $1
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

    async def begin_attempt(self, card_id: str, *, attempt_id: str, now: datetime) -> bool:
        """Record a send about to be made, before the channel is called: counted, and named, so a sender that stops
        mid-send leaves a card whose send may have landed. False when the card is not being sent any more."""
        status = await self._db.execute(
            """
            UPDATE question_cards SET attempt_id = $2, attempts = attempts + 1, updated_at = $3
             WHERE id = $1 AND state = 'sending'
            """,
            card_id,
            attempt_id,
            now,
        )
        return status.endswith(" 1")

    async def recover_stale(self, *, before: datetime, now: datetime, fail_before: datetime) -> dict[str, int]:
        """Each card a sender claimed before ``before`` and never finished (it stopped).

        One whose send was under way is ``failed``, never sent again: the send may have reached the chat
        (:data:`OUTCOME_UNKNOWN`). One whose sender stopped before it called the channel is a failed attempt: it
        goes back in the queue, counted, and fails once its run of failures began before ``fail_before``.
        """
        unknown = await self._db.execute(
            """
            UPDATE question_cards SET state = 'failed', last_error = $3, attempt_id = NULL, updated_at = $2
             WHERE state = 'sending' AND updated_at < $1 AND attempt_id IS NOT NULL
            """,
            before,
            now,
            OUTCOME_UNKNOWN,
        )
        exhausted = await self._db.execute(
            """
            UPDATE question_cards SET state = 'failed', attempts = attempts + 1, last_error = $3, updated_at = $2
             WHERE state = 'sending' AND updated_at < $1 AND attempt_id IS NULL AND failing_since <= $4
            """,
            before,
            now,
            SENDER_STOPPED,
            fail_before,
        )
        requeued = await self._db.execute(
            """
            UPDATE question_cards
               SET state = 'queued', attempts = attempts + 1, last_error = $3, next_attempt_at = $2,
                   failing_since = COALESCE(failing_since, $2), updated_at = $2
             WHERE state = 'sending' AND updated_at < $1 AND attempt_id IS NULL
            """,
            before,
            now,
            SENDER_STOPPED,
        )
        return {
            "failed": _count(unknown) + _count(exhausted),
            "requeued": _count(requeued),
        }

    async def sent(self, card_id: str, *, conversation_ref: str, activity_id: str, now: datetime) -> bool:
        """Record a send that worked; False when the card was not being sent any more (another sender ended it)."""
        status = await self._db.execute(
            """
            UPDATE question_cards
               SET state = 'sent', conversation_ref = $2, activity_id = $3, sent_at = $4, attempt_id = NULL,
                   failing_since = NULL, last_error = NULL, updated_at = $4
             WHERE id = $1 AND state = 'sending'
            """,
            card_id,
            conversation_ref,
            activity_id,
            now,
        )
        return status.endswith(" 1")

    async def dry_run(self, card_id: str, *, conversation_ref: str | None, now: datetime) -> None:
        """Stored as built and never sent: ``conversation_ref`` is where it would have gone, when that was known."""
        await self._db.execute(
            """
            UPDATE question_cards SET state = 'dry_run', conversation_ref = COALESCE($2, conversation_ref),
                   attempt_id = NULL, updated_at = $3
             WHERE id = $1 AND state = 'sending'
            """,
            card_id,
            conversation_ref,
            now,
        )

    async def failed_attempt(self, card_id: str, *, error: str, retry_at: datetime, now: datetime) -> None:
        """A failed attempt, tried again at ``retry_at``: a send that failed (counted when it began), or a card whose
        handling failed before any send (counted here). The first of a run of failures starts its clock."""
        await self._db.execute(
            """
            UPDATE question_cards
               SET state = 'queued', attempts = attempts + CASE WHEN attempt_id IS NULL THEN 1 ELSE 0 END,
                   attempt_id = NULL, last_error = $2, next_attempt_at = $3,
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
            UPDATE question_cards SET state = 'queued', attempt_id = NULL, last_error = $2, next_attempt_at = $3,
                   updated_at = $4
             WHERE id = $1 AND state = 'sending'
            """,
            card_id,
            why,
            until,
            now,
        )

    async def end_subject(
        self, subject_kind: str, subject_id: str, *, state: str, now: datetime, conn: asyncpg.Connection | None = None
    ) -> list[str]:
        """End every live card of a subject that resolved or moved on, so its next occurrence (a job's next pause)
        queues a card of its own; the ids of the cards it ended.

        ``state`` is what became of the subject (:data:`SUBJECT_ENDS`). A card a dry run stored ends as a sent one
        does: it stands for a card that would have been sent. A card being sent is left to its sender, and one
        pressed and being applied to its answer.
        """
        if state not in SUBJECT_ENDS:
            raise ValueError(f"a subject's cards end {', '.join(SUBJECT_ENDS)}, not {state!r}")
        db: Any = conn if conn is not None else self._db
        rows = await db.fetch(
            """
            UPDATE question_cards SET state = $3, attempt_id = NULL, updated_at = $4
             WHERE subject_kind = $1 AND subject_id = $2 AND state IN ('queued', 'sent', 'dry_run')
            RETURNING id
            """,
            subject_kind,
            subject_id,
            state,
            now,
        )
        return sorted(str(r["id"]) for r in rows)

    async def end_unsent(self, card_id: str, *, state: str, error: str | None, now: datetime) -> None:
        """Ended without being sent: ``expired``, ``undeliverable`` or ``failed`` (:data:`UNSENT_ENDS`)."""
        if state not in UNSENT_ENDS:
            raise ValueError(f"a card that was not sent ends {', '.join(UNSENT_ENDS)}, not {state!r}")
        await self._db.execute(
            """
            UPDATE question_cards SET state = $2, last_error = COALESCE($3, last_error), attempt_id = NULL,
                   updated_at = $4
             WHERE id = $1 AND state = 'sending'
            """,
            card_id,
            state,
            error,
            now,
        )


def _count(status: str) -> int:
    return int(status.rsplit(" ", 1)[-1])
