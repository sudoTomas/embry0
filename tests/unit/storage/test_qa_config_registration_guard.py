"""The QA-config store's registration guard never waits on a second connection inside a transaction.

The guard reads the settings on a pool connection of its own. A write made on the caller's transaction
(``upsert_recorded_if_unchanged``, applying a setup proposal) holds one connection already, so the guard is asked
before that transaction opens (``check_refused``), never inside it: inside, a pool every such transaction holds would
never give the guard its connection, and every request waiting on the pool would wait too.
"""

from __future__ import annotations

import asyncio
import inspect
from pathlib import Path

import pytest

from embry0.settings.store import SettingsStore
from embry0.storage.database import DatabasePool
from embry0.storage.repositories.repo_qa_configs import RepoQAConfigsRepository
from embry0.storage.repositories.repos import RegistrationRefused
from embry0.workflows.verification_runs.config import registration_guard

pytestmark = [pytest.mark.requires_postgres]

QA = "version: 2\nqa_required: never\nworkspace_provider:\n  type: npm-workspaces-turbo\n"
_ROOT = Path(__file__).resolve().parents[3]


async def _name_verify(db: DatabasePool) -> None:
    """The deployment's document names acme/verify as its workflow_repository, as stored."""
    await db.execute(
        "INSERT INTO settings_documents (scope, yaml_text, data, generation, updated_by) VALUES ('deployment', '', "
        """'{"verification_runs": {"workflow_repository": "acme/verify"}}'::jsonb, 1, 'test') """
        "ON CONFLICT (scope) DO UPDATE SET data = EXCLUDED.data, generation = settings_documents.generation + 1"
    )


async def test_a_write_on_the_caller_s_transaction_takes_no_second_connection(db_with_migrations: DatabasePool) -> None:
    """With one connection in the pool, held by the caller's transaction, the write completes: it asks nothing that
    needs another. The guard, asked first outside the transaction, still refuses the verify repository."""
    await _name_verify(db_with_migrations)
    pool = DatabasePool(db_with_migrations._url, min_size=1, max_size=1)  # noqa: SLF001
    await pool.connect()
    try:
        store = SettingsStore(pool)
        configs = RepoQAConfigsRepository(pool, refuse=registration_guard(lambda: store))
        with pytest.raises(RegistrationRefused, match="verify repository"):
            await asyncio.wait_for(configs.check_refused("acme/verify"), timeout=10)

        async def apply() -> None:
            await configs.check_refused("acme/web")
            async with pool.transaction() as conn:
                await configs.upsert_recorded_if_unchanged(
                    conn,
                    "acme/web",
                    QA,
                    base_updated_at=None,
                    updated_by="test",
                    source="proposal",
                    reason="test",
                    registered=[],
                )

        try:
            await asyncio.wait_for(apply(), timeout=10)
        except TimeoutError:
            pytest.fail("the write on the caller's transaction waited on a second connection the pool never gave")
        assert (await configs.get("acme/web")) is not None
    finally:
        await pool.close()


def test_each_write_on_a_caller_s_transaction_asks_the_guard_before_it_opens() -> None:
    """upsert_recorded_if_unchanged does not ask the guard; its only caller asks check_refused before it opens the
    transaction it writes on. A new caller fails here until it does the same."""
    from embry0.services import repo_setup

    callers = sorted(
        str(path.relative_to(_ROOT))
        for path in (_ROOT / "embry0").rglob("*.py")
        if "upsert_recorded_if_unchanged(" in path.read_text() and path.name != "repo_qa_configs.py"
    )
    assert callers == ["embry0/services/repo_setup.py"], f"a new caller of upsert_recorded_if_unchanged: {callers}"
    source = inspect.getsource(repo_setup.apply_proposal)
    assert "check_refused(" in source, "apply_proposal does not ask the guard"
    assert source.index("check_refused(") < source.index(".transaction()"), "apply_proposal asks inside its transaction"
    assert "refuse(" not in inspect.getsource(RepoQAConfigsRepository.upsert_recorded_if_unchanged), (
        "the write on the caller's transaction asks the guard itself"
    )
