"""Migration 183: ``alert_events`` and ``deploy_events`` tables and repositories (#898).

The number is ``VERSION`` alone.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import asyncpg
import pytest

from embry0.storage.database import DatabasePool
from embry0.storage.migrations.runner import MIGRATIONS, run_migrations
from embry0.storage.repositories.alert_events import AlertEventsRepository
from embry0.storage.repositories.deploy_events import DeployEventsRepository

#: This migration's number.
VERSION = 183


def test_the_alert_and_deploy_events_migration_is_the_last_entry() -> None:
    """The newest migration owns this assertion; it passes to the next one
    (it came from tests/unit/storage/test_migration_182.py)."""
    assert MIGRATIONS[-1][0] == VERSION, f"migration {VERSION} must create alert_events and deploy_events"
    assert [v for v, _, _ in MIGRATIONS].count(VERSION) == 1, f"migration {VERSION} must be listed once"


@pytest.mark.requires_postgres
async def test_migration_183_creates_tables_indexes_and_constraints(
    db_with_migrations: DatabasePool,
) -> None:
    db = db_with_migrations
    indexes = {
        str(r["indexname"])
        for r in await db.fetch(
            "SELECT indexname FROM pg_indexes WHERE schemaname = current_schema() "
            "AND tablename IN ('alert_events', 'deploy_events')"
        )
    }
    assert {
        "idx_alert_events_fingerprint_time",
        "idx_alert_events_repo_status",
        "idx_deploy_events_repo_time",
        "idx_deploy_events_pending_verify",
    } <= indexes

    with pytest.raises(asyncpg.CheckViolationError):
        await db.execute(
            "INSERT INTO alert_events (id, fingerprint, alertname, status) VALUES ('ae-bad', 'fp', 'A', 'unknown')"
        )

    with pytest.raises(asyncpg.CheckViolationError):
        await db.execute(
            "INSERT INTO deploy_events (id, repo, sha, source, deployed_at) "
            "VALUES ('dep-bad', 'acme/widgets', 'not-a-sha', 'api_marker', NOW())"
        )

    await db.execute("DELETE FROM embry0_migrations WHERE version = $1", VERSION)
    await run_migrations(db)


@pytest.mark.requires_postgres
async def test_alert_events_and_deploy_events_repositories(db_with_migrations: DatabasePool) -> None:
    alerts = AlertEventsRepository(db_with_migrations)
    deploys = DeployEventsRepository(db_with_migrations)
    now = datetime.now(UTC)

    e1 = await alerts.record(
        fingerprint="fp-warn-1",
        alertname="HighLatency",
        status="firing",
        severity="warning",
        repo="acme/widgets",
        labels={"alertname": "HighLatency"},
        starts_at=now - timedelta(minutes=2),
    )
    e2 = await alerts.record(
        fingerprint="fp-warn-1",
        alertname="HighLatency",
        status="firing",
        severity="warning",
        repo="acme/widgets",
        starts_at=now - timedelta(minutes=1),
    )
    assert e1["id"].startswith("ae-") and e2["id"] != e1["id"]
    assert await alerts.count_recent_firings("fp-warn-1", since=now - timedelta(hours=24)) == 2
    await alerts.link_case(e2["id"], "hc-123")
    recent = await alerts.list_recent(repo="Acme/Widgets", status="firing")
    assert any(r["id"] == e2["id"] and r["healing_case_id"] == "hc-123" for r in recent)

    # DeployEventsRepository idempotency & verification transitions.
    d1, created1 = await deploys.record(
        repo="Acme/Widgets",
        sha="ABCDEF1234567",
        environment="production",
        services=["api", "worker"],
        source="api_marker",
        deployed_at=now - timedelta(minutes=20),
        deployed_by="alice",
    )
    d2, created2 = await deploys.record(
        repo="acme/widgets",
        sha="abcdef1234567",
        environment="production",
        services=["api"],
        source="api_marker",
        deployed_at=now - timedelta(minutes=19),
    )
    assert created1 is True and created2 is False
    assert d1["id"] == d2["id"]
    assert d1["sha"] == "abcdef1234567"

    latest = await deploys.latest_for_repo("ACME/WIDGETS", environment="production")
    assert latest is not None and latest["id"] == d1["id"]

    pending = await deploys.list_pending_verification(ready_before=now - timedelta(minutes=10))
    assert [p["id"] for p in pending] == [d1["id"]]

    verified = await deploys.record_verification(d1["id"], status="passed", summary={"regressions": []})
    assert verified is not None and verified["verification_status"] == "passed"
    assert await deploys.list_pending_verification(ready_before=now) == []
