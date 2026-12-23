"""Migration 182: ``repo_decision_memories`` table and repository (#897).

The number is ``VERSION`` alone.
"""

from __future__ import annotations

import asyncpg
import pytest

from embry0.storage.database import DatabasePool
from embry0.storage.migrations.runner import MIGRATIONS, run_migrations
from embry0.storage.repositories.decision_memories import DecisionMemoriesRepository

#: This migration's number.
VERSION = 182


def test_the_decision_memories_migration_is_the_last_entry() -> None:
    """The newest migration owns this assertion; it passes to the next one
    (it came from tests/unit/storage/test_migration_181.py)."""
    assert MIGRATIONS[-1][0] == VERSION, f"migration {VERSION} must create repo_decision_memories"
    assert [v for v, _, _ in MIGRATIONS].count(VERSION) == 1, f"migration {VERSION} must be listed once"


@pytest.mark.requires_postgres
async def test_migration_182_creates_repo_decision_memories_and_constraints(
    db_with_migrations: DatabasePool,
) -> None:
    """Migration 182 creates repo_decision_memories, its active-lookup index, and enforces CHECK constraints."""
    db = db_with_migrations
    indexes = {
        str(r["indexname"])
        for r in await db.fetch(
            "SELECT indexname FROM pg_indexes WHERE schemaname = current_schema() AND tablename = 'repo_decision_memories'"
        )
    }
    assert "idx_repo_decision_memories_repo_active" in indexes

    # Invalid scope must be rejected by CHECK constraint.
    with pytest.raises(asyncpg.CheckViolationError):
        await db.execute(
            """
            INSERT INTO repo_decision_memories (id, repo, scope, rule, source_kind)
            VALUES ('mem-bad-scope', 'acme/widgets', 'invalid_scope', 'Keep tests fast.', 'operator')
            """
        )

    # Empty rule must be rejected by CHECK constraint.
    with pytest.raises(asyncpg.CheckViolationError):
        await db.execute(
            """
            INSERT INTO repo_decision_memories (id, repo, scope, rule, source_kind)
            VALUES ('mem-empty-rule', 'acme/widgets', 'all', '', 'operator')
            """
        )

    # Idempotent re-run succeeds cleanly.
    await db.execute("DELETE FROM embry0_migrations WHERE version = $1", VERSION)
    await run_migrations(db)


@pytest.mark.requires_postgres
async def test_decision_memories_repository_crud_and_case_insensitive_scoping(
    db_with_migrations: DatabasePool,
) -> None:
    """DecisionMemoriesRepository scopes reads/writes case-insensitively by repo and prevents cross-repo mutation."""
    repo = DecisionMemoriesRepository(db_with_migrations)

    created = await repo.create(
        repo="Acme/Widgets",
        rule="Always run pytest before pushing.",
        scope="developer",
        area="backend",
        source_kind="operator",
        source_id="op-1",
        created_by="alice",
    )
    assert created["id"].startswith("mem-")
    assert created["repo"] == "Acme/Widgets"
    assert created["confirmed_count"] == 1
    assert created["status"] == "active"
    assert created["last_applied_at"] is None

    other = await repo.create(
        repo="globex/gizmos",
        rule="Never alter public schema.",
        scope="all",
        source_kind="decline_reason",
        source_id="lead:1",
    )

    # Case-insensitive listing returns only Acme/Widgets rules.
    listed = await repo.list_for_repo("acme/widgets")
    assert [row["id"] for row in listed] == [created["id"]]

    # Prompt rules include scope-matching + 'all', excluding other repos.
    dev_rules = await repo.list_rules_for_prompt("acme/widgets", scope="developer")
    assert [r.id for r in dev_rules] == [created["id"]]
    review_rules = await repo.list_rules_for_prompt("acme/widgets", scope="review")
    assert review_rules == []

    # Reinforce increments confirmed_count; cross-repo reinforce returns None.
    assert await repo.reinforce(created["id"], repo="globex/gizmos") is None
    reinforced = await repo.reinforce(created["id"], repo="acme/widgets")
    assert reinforced is not None and reinforced["confirmed_count"] == 2

    # Update edits provided fields and supports clearing area to None.
    updated = await repo.update(
        created["id"],
        repo="acme/widgets",
        rule="Always run unit and Postgres tests before pushing.",
        area=None,
        scope="all",
    )
    assert updated is not None
    assert updated["area"] is None
    assert updated["scope"] == "all"
    assert updated["rule"] == "Always run unit and Postgres tests before pushing."

    # touch_applied records last_applied_at.
    await repo.touch_applied([created["id"]])
    fetched = await repo.get(created["id"], repo="acme/widgets")
    assert fetched is not None and fetched["last_applied_at"] is not None

    # Dismiss hides from active listing but stays when status=None.
    dismissed = await repo.dismiss(created["id"], repo="acme/widgets")
    assert dismissed is not None and dismissed["status"] == "dismissed"
    assert await repo.list_for_repo("acme/widgets", status="active") == []
    assert len(await repo.list_for_repo("acme/widgets", status=None)) == 1

    # Delete enforces repo scoping.
    assert await repo.delete(other["id"], repo="acme/widgets") is False
    assert await repo.delete(created["id"], repo="acme/widgets") is True
    assert await repo.get(created["id"]) is None
