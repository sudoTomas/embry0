"""Migration 173: a Teams account's email and name, and why an install has not arrived (question cards, spec
2026-12-10, sections 7.4 and 9).

An install event names an Entra object id; when no person has the email the
Connector's member lookup gives for it, the account is listed for an admin to
link, by the email and name kept on its conversation row. ``install_problem``
says why an install embry0 asked for has not arrived. The number is
``VERSION`` alone.
"""

from __future__ import annotations

import pytest

from embry0.storage.database import DatabasePool
from embry0.storage.migrations.runner import MIGRATIONS

#: This migration's number.
VERSION = 173


def test_the_account_columns_migration_is_the_last_entry() -> None:
    """The newest migration owns this assertion; it passes to the next one
    (it came from tests/unit/storage/test_migration_172.py)."""
    assert MIGRATIONS[-1][0] == VERSION, f"migration {VERSION} must add the account columns"
    assert [v for v, _, _ in MIGRATIONS].count(VERSION) == 1, f"migration {VERSION} must be listed once"


@pytest.mark.requires_postgres
@pytest.mark.asyncio
async def test_a_conversation_keeps_the_account_s_email_and_name(db_with_migrations: DatabasePool) -> None:
    columns = {
        row["column_name"]: row["is_nullable"]
        for row in await db_with_migrations.fetch(
            "SELECT column_name, is_nullable FROM information_schema.columns WHERE table_name = 'chat_conversations'"
        )
    }
    assert columns.get("account_email") == "YES", "chat_conversations.account_email, nullable"
    assert columns.get("account_name") == "YES", "chat_conversations.account_name, nullable"
    assert columns.get("install_problem") == "YES", "chat_conversations.install_problem, nullable"
    assert columns.get("account_role") == "YES", "chat_conversations.account_role, nullable"


@pytest.mark.requires_postgres
@pytest.mark.asyncio
async def test_an_account_role_is_a_member_s_or_a_guest_s(db_with_migrations: DatabasePool) -> None:
    import asyncpg

    constraint = await db_with_migrations.fetchval(
        "SELECT 1 FROM pg_constraint WHERE conname = 'chat_conversations_account_role_known'"
    )
    assert constraint == 1, "chat_conversations.account_role takes only a member's or a guest's role"
    insert = (
        "INSERT INTO chat_conversations (id, channel, kind, state, account_role, created_at, updated_at) "
        "VALUES ($1, 'teams', 'personal', 'installing', $2, now(), now())"
    )
    await db_with_migrations.execute(insert, "chat-000000000003", "guest")
    with pytest.raises(asyncpg.CheckViolationError, match="chat_conversations_account_role_known"):
        await db_with_migrations.execute(insert, "chat-000000000004", "owner")


@pytest.mark.requires_postgres
@pytest.mark.asyncio
async def test_an_install_problem_is_one_embry0_knows(db_with_migrations: DatabasePool) -> None:
    import asyncpg

    constraint = await db_with_migrations.fetchval(
        "SELECT 1 FROM pg_constraint WHERE conname = 'chat_conversations_install_problem_known'"
    )
    assert constraint == 1, "chat_conversations.install_problem takes only the problems embry0 knows"

    insert = (
        "INSERT INTO chat_conversations (id, channel, kind, state, install_problem, created_at, updated_at) "
        "VALUES ($1, 'teams', 'personal', 'installing', $2, now(), now())"
    )
    await db_with_migrations.execute(insert, "chat-000000000001", "forbidden")
    with pytest.raises(asyncpg.CheckViolationError, match="chat_conversations_install_problem_known"):
        await db_with_migrations.execute(insert, "chat-000000000002", "something else")


@pytest.mark.requires_postgres
@pytest.mark.asyncio
async def test_an_admin_s_decision_that_an_account_is_not_a_person_s_is_kept(db_with_migrations: DatabasePool) -> None:
    import asyncpg

    table = await db_with_migrations.fetchval("SELECT to_regclass('chat_account_declines')")
    assert table is not None, "chat_account_declines keeps the accounts an admin took from a person"
    await db_with_migrations.execute("INSERT INTO people (id, name) VALUES ('per-0123456789ab', 'Pat')")
    insert = (
        "INSERT INTO chat_account_declines (channel, entra_object_id, person_id, declined_by) "
        "VALUES ('teams', $1, 'per-0123456789ab', 'admin')"
    )
    await db_with_migrations.execute(insert, "00000000-aaaa-bbbb-cccc-000000000001")
    with pytest.raises(asyncpg.CheckViolationError):
        await db_with_migrations.execute(insert, "00000000-AAAA-bbbb-cccc-000000000002")
    await db_with_migrations.execute("DELETE FROM people WHERE id = 'per-0123456789ab'")
    assert await db_with_migrations.fetchval("SELECT count(*) FROM chat_account_declines") == 0, (
        "a person's decisions go with them"
    )
