"""Migration 180: ``pipeline_templates.fixed_route = true`` on ``analysis-default`` (#885).

The number is ``VERSION`` alone.
"""

from __future__ import annotations

import pytest

from embry0.storage.database import DatabasePool
from embry0.storage.migrations.runner import MIGRATIONS, run_migrations

#: This migration's number.
VERSION = 180


def test_the_analysis_default_fixed_route_migration_is_the_last_entry() -> None:
    """The newest migration owns this assertion; it passes to the next one
    (it came from tests/unit/storage/test_migration_179.py)."""
    assert MIGRATIONS[-1][0] == VERSION, f"migration {VERSION} must backfill analysis-default fixed_route"
    assert [v for v, _, _ in MIGRATIONS].count(VERSION) == 1, f"migration {VERSION} must be listed once"


@pytest.mark.requires_postgres
async def test_migration_180_backfills_analysis_default_fixed_route_idempotently(
    db_with_migrations: DatabasePool,
) -> None:
    """Migration 180 sets fixed_route=true on pre-existing analysis-default rows without changing offered_to_triage or other templates."""
    db = db_with_migrations
    await db.execute(
        """
        INSERT INTO pipeline_templates (id, name, graph_definition, is_builtin, fixed_route, offered_to_triage)
        VALUES
            ('pt-analysis-default', 'analysis-default', '{}'::jsonb, true, false, true),
            ('pt-other-template', 'other-template', '{}'::jsonb, false, false, true)
        ON CONFLICT (name) DO UPDATE SET fixed_route = EXCLUDED.fixed_route, offered_to_triage = EXCLUDED.offered_to_triage
        """
    )
    # Remove 180 from embry0_migrations and run_migrations() end-to-end.
    await db.execute("DELETE FROM embry0_migrations WHERE version = $1", VERSION)
    await run_migrations(db)

    analysis = await db.fetchrow(
        "SELECT fixed_route, offered_to_triage FROM pipeline_templates WHERE name = 'analysis-default'"
    )
    other = await db.fetchrow(
        "SELECT fixed_route, offered_to_triage FROM pipeline_templates WHERE name = 'other-template'"
    )
    assert analysis is not None and analysis["fixed_route"] is True and analysis["offered_to_triage"] is True
    assert other is not None and other["fixed_route"] is False and other["offered_to_triage"] is True

    # Re-running is a clean idempotent no-op.
    await run_migrations(db)
    still = await db.fetchval("SELECT fixed_route FROM pipeline_templates WHERE name = 'analysis-default'")
    assert still is True
