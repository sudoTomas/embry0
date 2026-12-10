"""Migration 168: ``question_cards``, the outbox and record of every question card (spec 2026-12-10, section 10).

One card is live (queued, sending, sent or answered) per subject, person and
chat, a card to a chat with no person and one to a person with no chat
included; once it ends, another may go. A group card names at most 60
approvers. A deleted person's cards stay. The number is ``VERSION`` alone.
"""

from __future__ import annotations

from typing import Any

import asyncpg
import pytest

from embry0.storage.database import DatabasePool
from embry0.storage.migrations.runner import MIGRATIONS

#: This migration's number.
VERSION = 168

pytestmark = [pytest.mark.requires_postgres]


def test_the_question_cards_migration_is_the_last_entry() -> None:
    """The newest migration owns this assertion; it passes to the next one
    (it came from tests/unit/storage/test_migration_163.py)."""
    assert MIGRATIONS[-1][0] == VERSION, f"migration {VERSION} must add question_cards"
    assert [v for v, _, _ in MIGRATIONS].count(VERSION) == 1, f"migration {VERSION} must be listed once"


async def _card(db: DatabasePool, cid: str, **kw: Any) -> None:
    row = {
        "subject_kind": "pause",
        "subject_id": "job-1",
        "recipient_person_id": "per-ada",
        "card": {"title": "Paused"},
        "channel": "teams",
        **kw,
    }
    await db.execute(
        f"INSERT INTO question_cards (id, {', '.join(row)}) VALUES ($1, {', '.join(f'${i + 2}' for i in range(len(row)))})",
        cid,
        *row.values(),
    )


async def _setup(db: DatabasePool) -> None:
    assert await db.fetchval("SELECT to_regclass('question_cards')") is not None, (
        f"migration {VERSION} adds question_cards"
    )
    await db.execute("INSERT INTO people (id, name) VALUES ('per-ada', 'Ada'), ('per-bob', 'Bob')")
    await db.execute(
        "INSERT INTO chat_conversations (id, channel, kind, name, conversation_id, state) "
        "VALUES ('chat-00000000000a', 'teams', 'group', 'approvers', '19:a@thread', 'active')"
    )


async def test_one_live_card_per_subject_person_and_chat(db_with_migrations: DatabasePool) -> None:
    db = db_with_migrations
    await _setup(db)
    await _card(db, "qcard-000000000001")
    with pytest.raises(asyncpg.UniqueViolationError):
        await _card(db, "qcard-000000000002")
    await _card(db, "qcard-000000000003", recipient_person_id="per-bob")
    await _card(db, "qcard-000000000004", recipient_person_id=None, conversation_ref="chat-00000000000a")
    with pytest.raises(asyncpg.UniqueViolationError):
        await _card(db, "qcard-000000000005", recipient_person_id=None, conversation_ref="chat-00000000000a")
    for live in ("sending", "sent", "answered"):
        await db.execute("UPDATE question_cards SET state = $1 WHERE id = 'qcard-000000000001'", live)
        with pytest.raises(asyncpg.UniqueViolationError):
            await _card(db, "qcard-000000000006")
    await db.execute("UPDATE question_cards SET state = 'superseded' WHERE id = 'qcard-000000000001'")
    await _card(db, "qcard-000000000006", reminder_of="qcard-000000000001")


async def test_a_card_s_values_are_checked(db_with_migrations: DatabasePool) -> None:
    db = db_with_migrations
    await _setup(db)
    for i, bad in enumerate(
        (
            {"subject_kind": "lead"},
            {"subject_id": ""},
            {"state": "delivered"},
            {"channel": "slack"},
            {"card": ["not", "an", "object"]},
            {"approvers": [f"per-{n}" for n in range(61)]},
            {"attempts": -1},
            {"recipient_person_id": "per-nobody"},
        )
    ):
        with pytest.raises((asyncpg.CheckViolationError, asyncpg.ForeignKeyViolationError)):
            await _card(db, f"qcard-00000000010{i}", subject_id=bad.pop("subject_id", f"job-{i}"), **bad)
    with pytest.raises(asyncpg.CheckViolationError):
        await _card(db, "qcard-bad")
    await _card(db, "qcard-000000000200", approvers=[f"per-{n}" for n in range(60)], subject_id="job-60")


async def test_a_deleted_person_s_cards_stay(db_with_migrations: DatabasePool) -> None:
    db = db_with_migrations
    await _setup(db)
    await _card(db, "qcard-000000000001", recipient_person_id="per-bob", answered_by_person_id="per-bob")
    await db.execute("DELETE FROM people WHERE id = 'per-bob'")
    row = await db.fetchrow(
        "SELECT state, recipient_person_id, answered_by_person_id FROM question_cards WHERE id = 'qcard-000000000001'"
    )
    assert dict(row) == {"state": "queued", "recipient_person_id": None, "answered_by_person_id": None}, (
        "deleting a person never fails on their cards, and the cards stay"
    )
