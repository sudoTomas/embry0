"""Migration 168: ``question_cards``, the outbox and record of every question card (spec 2026-12-10, section 10).

One card is live per subject and recipient: queued, sending, sent, answered,
or stored by a dry run in place of a send. The recipient is
``recipient_key``, written once at enqueue, so a send that records its
conversation, or a delete that empties a card's person or chat, never makes
a second live card or two cards with one key. Once a card ends, another may
go. A group card names at most 60 approvers. A deleted person's cards stay.
The number is ``VERSION`` alone.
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
    person = kw.get("recipient_person_id", "per-ada")
    chat = kw.get("conversation_ref")
    row = {
        "subject_kind": "pause",
        "subject_id": "job-1",
        "recipient_key": f"chat:{chat}" if chat and person is None else f"person:{person}",
        "recipient_person_id": person,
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
        "VALUES ('chat-00000000000a', 'teams', 'group', 'approvers', '19:a@thread', 'active'), "
        "('chat-000000000001', 'teams', 'personal', NULL, 'a:ada', 'active')"
    )


async def test_one_live_card_per_subject_and_recipient(db_with_migrations: DatabasePool) -> None:
    db = db_with_migrations
    await _setup(db)
    await _card(db, "qcard-000000000001")
    with pytest.raises(asyncpg.UniqueViolationError):
        await _card(db, "qcard-000000000002")
    await db.execute(
        "UPDATE question_cards SET state = 'sent', conversation_ref = 'chat-000000000001' "
        "WHERE id = 'qcard-000000000001'"
    )
    with pytest.raises(asyncpg.UniqueViolationError):
        await _card(db, "qcard-000000000002")  # the sent card recorded its conversation; its recipient is unchanged
    await _card(db, "qcard-000000000003", recipient_person_id="per-bob")
    await _card(db, "qcard-000000000004", recipient_person_id=None, conversation_ref="chat-00000000000a")
    with pytest.raises(asyncpg.UniqueViolationError):
        await _card(db, "qcard-000000000005", recipient_person_id=None, conversation_ref="chat-00000000000a")
    for live in ("queued", "sending", "answered"):
        await db.execute("UPDATE question_cards SET state = $1 WHERE id = 'qcard-000000000001'", live)
        with pytest.raises(asyncpg.UniqueViolationError):
            await _card(db, "qcard-000000000006")
    await db.execute("UPDATE question_cards SET state = 'superseded' WHERE id = 'qcard-000000000001'")
    await _card(db, "qcard-000000000006", reminder_of="qcard-000000000001")


async def test_a_dry_run_or_a_sent_notice_stays_live(db_with_migrations: DatabasePool) -> None:
    """A dry run's card stands for a sent one, and an information card's subject is its episode: both stay live."""
    db = db_with_migrations
    await _setup(db)
    await _card(db, "qcard-000000000011", subject_kind="info", subject_id="job-1:2026-12-10T09:00:00+00:00")
    await db.execute("UPDATE question_cards SET state = 'sent' WHERE id = 'qcard-000000000011'")
    with pytest.raises(asyncpg.UniqueViolationError):
        await _card(db, "qcard-000000000012", subject_kind="info", subject_id="job-1:2026-12-10T09:00:00+00:00")
    await _card(db, "qcard-000000000013", subject_id="job-dry")
    await db.execute("UPDATE question_cards SET state = 'dry_run' WHERE id = 'qcard-000000000013'")
    with pytest.raises(asyncpg.UniqueViolationError):
        await _card(db, "qcard-000000000014", subject_id="job-dry")


async def test_every_reference_to_another_row_is_indexed(db_with_migrations: DatabasePool) -> None:
    """Deleting a person, a chat or a card looks up the cards that reference it: each referencing column leads an
    index over every card that holds it (its predicate is that the column is set, nothing narrower), so the delete
    reads only those cards, never the whole history."""
    db = db_with_migrations
    await _setup(db)
    rows = await db.fetch(
        """
        SELECT a.attname AS column_name,
               (SELECT array_agg(COALESCE(pg_get_expr(i.indpred, i.indrelid), '') ORDER BY i.indexrelid)
                  FROM pg_index i
                 WHERE i.indrelid = c.conrelid AND i.indkey[0] = c.conkey[1]) AS predicates
          FROM pg_constraint c
          JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = c.conkey[1]
         WHERE c.conrelid = 'question_cards'::regclass AND c.contype = 'f'
         ORDER BY 1
        """
    )
    found = {r["column_name"]: list(r["predicates"] or []) for r in rows}
    assert found == {
        "answered_by_person_id": ["(answered_by_person_id IS NOT NULL)"],
        "conversation_ref": ["(conversation_ref IS NOT NULL)"],
        "recipient_person_id": ["(recipient_person_id IS NOT NULL)"],
        "reminder_of": ["(reminder_of IS NOT NULL)"],
    }, f"each column referencing another row leads one index over every card that holds it: {found}"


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
            {"recipient_key": "per-ada"},
            {"recipient_key": "person:"},
            {"recipient_key": "team:ops"},
        )
    ):
        with pytest.raises((asyncpg.CheckViolationError, asyncpg.ForeignKeyViolationError)):
            await _card(db, f"qcard-00000000010{i:x}", subject_id=bad.pop("subject_id", f"job-{i}"), **bad)
    with pytest.raises(asyncpg.CheckViolationError):
        await _card(db, "qcard-bad")
    await _card(db, "qcard-000000000200", approvers=[f"per-{n}" for n in range(60)], subject_id="job-60")


async def test_a_deleted_person_s_cards_stay(db_with_migrations: DatabasePool) -> None:
    """Two people each with a queued card about one subject: deleting both leaves both cards, keyed as they were."""
    db = db_with_migrations
    await _setup(db)
    await _card(db, "qcard-000000000001", recipient_person_id="per-ada", answered_by_person_id="per-ada")
    await _card(db, "qcard-000000000002", recipient_person_id="per-bob")
    await db.execute("DELETE FROM people WHERE id IN ('per-ada', 'per-bob')")
    rows = [
        dict(r)
        for r in await db.fetch(
            "SELECT state, recipient_key, recipient_person_id, answered_by_person_id FROM question_cards ORDER BY id"
        )
    ]
    assert rows == [
        {
            "state": "queued",
            "recipient_key": "person:per-ada",
            "recipient_person_id": None,
            "answered_by_person_id": None,
        },
        {
            "state": "queued",
            "recipient_key": "person:per-bob",
            "recipient_person_id": None,
            "answered_by_person_id": None,
        },
    ], "deleting people never fails on their cards, and the cards stay keyed to whom they went"
