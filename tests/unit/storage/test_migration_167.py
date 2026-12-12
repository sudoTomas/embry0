"""Migration 167: ``chat_conversations``, every chat a question card may go to (spec 2026-12-10, section 7.4).

A person has one personal conversation per channel, installing until the
install event names it; a group is named by an admin, uniquely without
regard to case, and only then active. A deleted person's conversation stays,
an account no person holds. The number is ``VERSION`` alone.
"""

from __future__ import annotations

from typing import Any

import asyncpg
import pytest

from embry0.storage.database import DatabasePool
from embry0.storage.migrations.runner import MIGRATIONS

#: This migration's number.
VERSION = 167

pytestmark = [pytest.mark.requires_postgres]


def test_the_conversations_migration_is_listed_once() -> None:
    """The last-entry assertion is tests/unit/storage/test_migration_168.py's."""
    assert [v for v, _, _ in MIGRATIONS].count(VERSION) == 1, f"migration {VERSION} must be listed once"


async def _person(db: DatabasePool, pid: str) -> None:
    await db.execute("INSERT INTO people (id, name) VALUES ($1, $1)", pid)


async def _migrated(db: DatabasePool) -> None:
    assert await db.fetchval("SELECT to_regclass('chat_conversations')") is not None, (
        f"migration {VERSION} adds chat_conversations"
    )


async def _conversation(db: DatabasePool, cid: str, **kw: Any) -> None:
    row = {"channel": "teams", "kind": "personal", "state": "active", "conversation_id": f"a:{cid}", **kw}
    await db.execute(
        f"INSERT INTO chat_conversations (id, {', '.join(row)}) VALUES ($1, {', '.join(f'${i + 2}' for i in range(len(row)))})",
        cid,
        *row.values(),
    )


async def test_a_person_has_one_personal_conversation_installing_until_it_is_named(
    db_with_migrations: DatabasePool,
) -> None:
    db = db_with_migrations
    await _migrated(db)
    await _person(db, "per-ada")
    await _conversation(db, "chat-000000000001", person_id="per-ada", state="installing", conversation_id=None)
    with pytest.raises(asyncpg.UniqueViolationError):
        await _conversation(db, "chat-000000000002", person_id="per-ada")
    with pytest.raises(asyncpg.CheckViolationError):
        await _conversation(db, "chat-000000000003", state="active", conversation_id=None)
    await _conversation(db, "chat-000000000004", person_id=None, conversation_id="a:unlinked")
    with pytest.raises(asyncpg.UniqueViolationError):
        await _conversation(db, "chat-000000000005", conversation_id="a:unlinked")


async def test_a_group_is_named_once_without_regard_to_case_and_is_active_only_named(
    db_with_migrations: DatabasePool,
) -> None:
    db = db_with_migrations
    await _migrated(db)
    await _conversation(db, "chat-00000000000a", kind="group", state="pending_name", conversation_id="19:a@thread")
    await _conversation(db, "chat-00000000000b", kind="group", name="Approvers", conversation_id="19:b@thread")
    with pytest.raises(asyncpg.UniqueViolationError):
        await _conversation(db, "chat-00000000000c", kind="group", name="approvers", conversation_id="19:c@thread")
    for bad in (
        {"kind": "group", "conversation_id": "19:d@thread"},
        {"kind": "group", "name": "a room", "conversation_id": "19:e@thread"},
        {"kind": "personal", "name": "mine"},
        {"kind": "personal", "state": "pending_name"},
        {"kind": "group", "state": "uninstalled_by_user", "conversation_id": "19:f@thread"},
        {"kind": "group", "state": "installing", "conversation_id": "19:g@thread"},
        {"channel": "slack"},
    ):
        with pytest.raises(asyncpg.CheckViolationError):
            await _conversation(db, "chat-0000000000ff", **bad)


async def test_a_deleted_person_s_conversation_stays_an_account_no_person_holds(
    db_with_migrations: DatabasePool,
) -> None:
    db = db_with_migrations
    await _migrated(db)
    await _person(db, "per-bob")
    await _conversation(db, "chat-000000000006", person_id="per-bob")
    await db.execute("DELETE FROM people WHERE id = 'per-bob'")
    assert await db.fetchval("SELECT person_id FROM chat_conversations WHERE id = 'chat-000000000006'") is None
