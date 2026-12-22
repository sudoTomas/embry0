"""Migration 175: ``verification_verify_repositories``, the GitHub id each verify repository's slug was first checked
with (spec 2026-12-10, section 17).

The github_workflow backend reads and dispatches to that id once it is kept, so a repository that later takes the
name is never the one checked or dispatched to. One id per slug, whichever verify credential read it. The number is
``VERSION`` alone.
"""

from __future__ import annotations

import asyncio

import asyncpg
import pytest

from embry0.storage.database import DatabasePool
from embry0.storage.migrations.runner import MIGRATIONS
from embry0.storage.repositories.verification_runs import VerificationRunsRepository

#: This migration's number.
VERSION = 175


def test_the_verify_repositories_migration_is_the_last_entry() -> None:
    """The newest migration owns this assertion; it passes to the next one
    (it came from tests/unit/storage/test_migration_174.py)."""
    assert MIGRATIONS[-1][0] == VERSION, f"migration {VERSION} must add verification_verify_repositories"
    assert [v for v, _, _ in MIGRATIONS].count(VERSION) == 1, f"migration {VERSION} must be listed once"


@pytest.mark.requires_postgres
async def test_a_slug_keeps_the_first_id_it_is_given_whatever_its_letter_case(db_with_migrations: DatabasePool) -> None:
    repo = VerificationRunsRepository(db_with_migrations)
    assert await repo.kept_verify_repository("acme/verify") is None
    assert await repo.keep_verify_repository("Acme/Verify", 101) == 101
    assert await repo.keep_verify_repository("acme/verify", 202) == 101, "a later id replaced the kept one"
    assert await repo.kept_verify_repository("ACME/verify") == 101
    assert await repo.keep_verify_repository("acme/checks", 303) == 303


@pytest.mark.requires_postgres
async def test_concurrent_first_keeps_agree(db_with_migrations: DatabasePool) -> None:
    """Six writers keep six ids for one slug at once: every one reads back the same, the first committed."""
    repo = VerificationRunsRepository(db_with_migrations)
    kept = await asyncio.gather(*(repo.keep_verify_repository("acme/verify", 500 + i) for i in range(6)))
    assert len(set(kept)) == 1 and kept[0] in range(500, 506), kept


@pytest.mark.requires_postgres
@pytest.mark.parametrize(
    ("slug", "github_id"), [("Acme/Verify", 1), ("acme", 1), ("acme/verify/extra", 1), ("acme/verify", 0)]
)
async def test_the_table_takes_a_lowercase_slug_and_a_positive_id_only(
    db_with_migrations: DatabasePool, slug: str, github_id: int
) -> None:
    with pytest.raises(asyncpg.CheckViolationError):
        await db_with_migrations.execute(
            "INSERT INTO verification_verify_repositories (repo, github_id) VALUES ($1, $2)", slug, github_id
        )


@pytest.mark.requires_postgres
async def test_a_kept_id_is_known_as_a_verify_repository_s_whatever_its_name(db_with_migrations: DatabasePool) -> None:
    """The receiver asks by the GitHub id a delivery carries, for the names the settings give now: a renamed verify
    repository is still one; an id kept for a name no setting gives is not."""
    repo = VerificationRunsRepository(db_with_migrations)
    await repo.keep_verify_repository("acme/verify", 101)
    await repo.keep_verify_repository("acme/infra", 105)
    names = frozenset({"acme/verify"})
    assert await repo.is_verify_repository_id(101, names) is True
    assert await repo.is_verify_repository_id(101, frozenset({"Acme/Verify"})) is True
    assert await repo.is_verify_repository_id(105, names) is False, "an id kept for a name no setting gives now"
    assert await repo.is_verify_repository_id(101, frozenset()) is False
    for other in (102, 0, -1, None, "101", True):
        assert await repo.is_verify_repository_id(other, names) is False, other
