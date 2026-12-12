"""LeadsRepository (spec 2026-10-25): upsert keeps first_seen, a whole read closes what it no longer sees."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from embry0.services.leads import Lead
from embry0.storage.database import DatabasePool
from embry0.storage.repositories.leads import LeadsRepository

T0 = datetime(2026, 10, 25, 12, tzinfo=UTC)


def _lead(name: str, severity: str = "high") -> Lead:
    return Lead(
        kind="ci",
        repo="acme/web",
        source_key=f"check:{name}",
        title=f"{name} fails on main",
        summary="s",
        details="d",
        action="a",
        severity=severity,
        paths=("src/app.py",),
        data={"check": name},
    )


@pytest.mark.requires_postgres
@pytest.mark.asyncio
async def test_leads_are_kept_up_to_date_closed_and_reopened(db_with_migrations: DatabasePool) -> None:
    repo = LeadsRepository(db_with_migrations)
    build, lint = _lead("build"), _lead("lint", "medium")
    await repo.upsert([build, lint], now=T0, areas={build.id: "Web"})
    row = await repo.get(build.id)
    assert (
        row is not None
        and row["area"] == "Web"
        and row["data"] == {"check": "build", "paths": ["src/app.py"], "labels": []}
    )
    assert await repo.new_since("acme/web", "ci", T0 - timedelta(hours=1)) == 2
    assert await repo.open_sources("acme/web", "ci") == {build.id: "check:build", lint.id: "check:lint"}

    assert await repo.mark_gone("acme/web", "ci", {build.id}, now=T0 + timedelta(hours=1)) == 1
    assert [r["id"] for r in await repo.open_leads()] == [build.id]
    assert {r["id"] for r in await repo.list(state="gone")} == {lint.id}

    await repo.upsert([lint], now=T0 + timedelta(hours=2))
    back = await repo.get(lint.id)
    assert back is not None and back["state"] == "open" and back["first_seen"] == T0 and back["gone_at"] is None
    assert await repo.known_ids("acme/web", "ci") == {build.id, lint.id}
    assert [r["id"] for r in await repo.list(repo="ACME/web", kind="ci", state=None, limit=1)] == [lint.id]


@pytest.mark.requires_postgres
@pytest.mark.asyncio
async def test_an_expired_lead_seen_again_stays_expired_unless_graded_worse(db_with_migrations: DatabasePool) -> None:
    """#798: an expiry holds against a repeat of the same finding, but never hides a worse one: seen graded worse, an
    expired lead is open again, its offer counted from then (``offered_at``)."""
    repo = LeadsRepository(db_with_migrations)

    def scout(name: str, severity: str) -> Lead:
        return Lead(
            kind="crack",
            repo="acme/web",
            source_key=f"::{name}",
            title=name,
            summary="s",
            details="d",
            action="a",
            severity=severity,
            data={"template": "kintsugi-trace"},
        )

    leads = {name: scout(name, "medium") for name in ("worse", "same", "milder")}
    await repo.upsert(list(leads.values()), now=T0)
    expired = await repo.expire(
        before={"medium": T0 + timedelta(days=1)}, now=T0 + timedelta(days=2), templates=["kintsugi-trace"]
    )
    assert len(expired) == 3

    later = T0 + timedelta(days=5)
    await repo.upsert([scout("worse", "high"), scout("same", "medium"), scout("milder", "low")], now=later)
    rows = {name: await repo.get(lead.id) for name, lead in leads.items()}
    states = {name: (row["state"], row["severity"]) for name, row in rows.items() if row}
    assert states == {"worse": ("open", "high"), "same": ("expired", "medium"), "milder": ("expired", "medium")}, (
        f"only a lead found again graded worse is offered again; one that stays expired keeps its severity: {states}"
    )
    offered = await db_with_migrations.fetchval("SELECT offered_at FROM leads WHERE id = $1", leads["worse"].id)
    assert offered == later and rows["worse"]["gone_at"] is None
    assert await repo.expire(before={"high": T0 + timedelta(days=3)}, now=later, templates=["kintsugi-trace"]) == [], (
        "its offer counts from when it was found again, not from when it was first seen"
    )


@pytest.mark.requires_postgres
@pytest.mark.asyncio
async def test_milder_sightings_of_an_expired_lead_never_lower_the_bar_a_worse_one_must_clear(
    db_with_migrations: DatabasePool,
) -> None:
    """Review of #805: an expired high lead seen again graded low became expired and low, so a third sighting at
    medium counted as worse and reopened it, though it was no worse than the lead had been. While it stays expired, a
    lead keeps its severity and what it said; only a grade worse than that reopens it."""
    repo = LeadsRepository(db_with_migrations)

    def sighting(severity: str, title: str) -> Lead:
        return Lead(
            kind="crack",
            repo="acme/web",
            source_key="::the lead",
            title=title,
            summary="s",
            details=f"graded {severity}",
            action="a",
            severity=severity,
            data={"template": "kintsugi-trace", "grade": severity},
        )

    await repo.upsert([sighting("high", "as first found")], now=T0)
    (lead_id,) = [
        r["id"]
        for r in await repo.expire(
            before={"high": T0 + timedelta(days=1)}, now=T0 + timedelta(days=2), templates=["kintsugi-trace"]
        )
    ]
    for day, severity in ((3, "low"), (4, "medium")):
        await repo.upsert([sighting(severity, f"seen {severity}")], now=T0 + timedelta(days=day))
        row = await repo.get(lead_id)
        assert row is not None and (row["state"], row["severity"], row["title"]) == (
            "expired",
            "high",
            "as first found",
        ), (
            f"seen again graded {severity}, the expired high lead stays as it was: "
            f"{row and (row['state'], row['severity'], row['title'])}"
        )
    await repo.upsert([sighting("critical", "seen critical")], now=T0 + timedelta(days=5))
    row = await repo.get(lead_id)
    assert row is not None and (row["state"], row["severity"], row["title"]) == ("open", "critical", "seen critical"), (
        "seen graded worse than it was, it is offered again as critical"
    )
