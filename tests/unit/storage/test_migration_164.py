"""Migration 164 — a scout lead nobody answered in time is ``expired`` (#798).

``leads.state`` was ``open`` or ``gone``. An upgraded database must take ``expired`` and keep refusing a state it
does not name, and its existing leads keep theirs. The number is ``VERSION`` alone: renumbering the migration changes
that line and this file's name.
"""

from __future__ import annotations

import asyncpg
import pytest

from embry0.storage.database import DatabasePool
from embry0.storage.migrations.runner import MIGRATIONS, run_migrations

#: This migration's number.
VERSION = 164

pytestmark = [pytest.mark.requires_postgres]


def test_the_scout_lead_expiry_migration_is_the_last_entry() -> None:
    """The newest migration owns this assertion; it passes to the next one
    (it came from tests/unit/storage/test_migration_163.py)."""
    assert MIGRATIONS[-1][0] == VERSION, f"migration {VERSION} must let a lead be expired"
    assert [v for v, _, _ in MIGRATIONS].count(VERSION) == 1, f"migration {VERSION} must be listed once"


async def _lead(db: DatabasePool, lead_id: str, state: str) -> None:
    await db.execute(
        "INSERT INTO leads (id, kind, repo, source_key, title, state) VALUES ($1, 'crack', 'acme/app', $1, 't', $2)",
        lead_id,
        state,
    )


async def _undo(db: DatabasePool) -> None:
    """The table as it stood before the migration, and the ledger without it."""
    await db.execute("ALTER TABLE leads DROP COLUMN IF EXISTS offered_at")
    await db.execute("ALTER TABLE leads DROP CONSTRAINT leads_state_check")
    await db.execute("ALTER TABLE leads ADD CONSTRAINT leads_state_check CHECK (state IN ('open', 'gone'))")
    await db.execute("DELETE FROM embry0_migrations WHERE version = $1", VERSION)


async def test_an_upgrade_lets_a_lead_be_expired_and_keeps_every_lead_s_state(db_with_migrations: DatabasePool) -> None:
    await _undo(db_with_migrations)
    await _lead(db_with_migrations, "crack:open", "open")
    await _lead(db_with_migrations, "crack:gone", "gone")
    with pytest.raises(asyncpg.CheckViolationError):
        await _lead(db_with_migrations, "crack:before", "expired")

    await run_migrations(db_with_migrations)
    check = await db_with_migrations.fetchval(
        "SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conname = 'leads_state_check'"
    )
    assert "'expired'" in str(check), f"after the upgrade a lead may be expired: {check}"
    assert await db_with_migrations.fetchval(
        "SELECT count(*) FROM information_schema.columns WHERE table_name = 'leads' AND column_name = 'offered_at'"
    ), "after the upgrade a lead can say when it was offered again"
    await _lead(db_with_migrations, "crack:after", "expired")
    states = dict(await db_with_migrations.fetch("SELECT id, state FROM leads ORDER BY id"))
    assert states == {"crack:after": "expired", "crack:gone": "gone", "crack:open": "open"}, (
        f"after the upgrade a lead may be expired, and the leads stored before keep their states: {states}"
    )
    with pytest.raises(asyncpg.CheckViolationError):
        await _lead(db_with_migrations, "crack:other", "closed")
