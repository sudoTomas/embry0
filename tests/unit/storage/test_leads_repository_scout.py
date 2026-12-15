"""LeadsRepository's reads and writes for the scout (#797): a new finding never overwrites a stored lead, and a
finding is compared only with the leads it could repeat."""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta

import pytest

from embry0.services.leads import Lead
from embry0.storage.database import DatabasePool
from embry0.storage.repositories.leads import LeadsRepository

T0 = datetime(2026, 10, 25, 12, tzinfo=UTC)


def _scout(name: str, *, anchor: str | None, template: str = "kintsugi-trace", title: str = "") -> Lead:
    data: dict[str, object] = {"template": template, "evidence": f"{name}:1"}
    if anchor is not None:
        data["anchor"] = anchor
    return Lead(
        kind="crack",
        repo="acme/web",
        source_key=f"::{name}",
        title=title or f"a crack in {name}",
        summary="s",
        details="the details a person reads",
        action="a",
        data=data,
    )


@pytest.mark.requires_postgres
@pytest.mark.asyncio
async def test_add_never_overwrites_a_stored_lead_and_counts_what_it_stored(db_with_migrations: DatabasePool) -> None:
    """#797: a new finding must never replace what an owner read and answered; harvest counts what ``add`` stored."""
    repo = LeadsRepository(db_with_migrations)
    first = _scout("a.py", anchor="a.py", title="what the owner read")
    assert await repo.add([first], now=T0) == 1
    other = Lead(**{**first.__dict__, "title": "another finding", "details": "other details", "severity": "high"})
    assert other.id == first.id
    assert await repo.add([other], now=T0 + timedelta(hours=1)) == 0, "a lead stored already is not stored again"
    row = await repo.get(first.id)
    assert row is not None and (row["title"], row["details"], row["severity"], row["last_seen"]) == (
        "what the owner read",
        "the details a person reads",
        "medium",
        T0,
    ), f"add overwrote a stored lead: {row}"


@pytest.mark.requires_postgres
@pytest.mark.asyncio
async def test_scout_leads_reads_only_the_candidates_and_a_lead_read_once_is_written_back(
    db_with_migrations: DatabasePool,
) -> None:
    repo = LeadsRepository(db_with_migrations)
    near, far, old, garden = (
        _scout("lib/a.py", anchor="a.py"),
        _scout("lib/b.py", anchor="b.py"),
        _scout("lib/c.py", anchor=None),
        _scout("lib/a.py", anchor="a.py", template="garden"),
    )
    await repo.add([near, far, old, garden], now=T0)
    rows = await repo.scout_leads("acme/web", "crack", "kintsugi-trace", ["a.py"])
    assert {r["id"] for r in rows} == {near.id, old.id}, (
        "only leads of the anchors asked for, and those stored before anchors were kept, of the job's template"
    )
    assert all("details" not in r and "summary" not in r for r in rows), "never the text a person reads"
    assert next(r for r in rows if r["id"] == old.id)["evidence"] == "lib/c.py:1", "an unread lead brings its evidence"
    await repo.annotate({old.id: {"anchor": "c.py", "places": [["lib/c.py", 1, 1]]}})
    stored = await repo.get(old.id)
    assert stored is not None and stored["data"]["anchor"] == "c.py" and stored["title"] == old.title
    assert {r["id"] for r in await repo.scout_leads("acme/web", "crack", "kintsugi-trace", ["a.py"])} == {near.id}, (
        "a lead written back is found by its anchor from then on"
    )


@pytest.mark.requires_postgres
@pytest.mark.asyncio
async def test_the_states_scout_leads_names_are_every_state_the_table_allows(db_with_migrations: DatabasePool) -> None:
    """The lookup names the states so the (state, lower(repo), kind) index can serve it: a state the table gains and the
    list lacks would hide its leads from every comparison, and their repeats would come back as new leads."""
    from embry0.storage.repositories.leads import LEAD_STATES

    check = await db_with_migrations.fetchval(
        "SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conname = 'leads_state_check'"
    )
    allowed = set(re.findall(r"'([a-z_]+)'::text", str(check)))
    assert allowed and allowed <= set(LEAD_STATES), f"LEAD_STATES lacks a state the table allows: {check}"
    # Enough leads over enough repositories that the planner chooses by the predicate, as on a real table.
    await db_with_migrations.execute(
        "INSERT INTO leads (id, kind, repo, source_key, title, data, state, first_seen, last_seen)"
        " SELECT 'x:' || g, 'crack', 'Org/Repo' || (g % 300), 'k' || g, 't' || g, '{}'::jsonb,"
        " (ARRAY['open','gone','expired'])[1 + g % 3], now(), now() FROM generate_series(1, 3000) g"
    )
    await db_with_migrations.execute("ANALYZE leads")
    async with db_with_migrations.transaction() as conn:
        await conn.execute("SET LOCAL enable_seqscan = off")
        plan = "\n".join(
            r[0]
            for r in await conn.fetch(
                "EXPLAIN SELECT id FROM leads WHERE state = ANY($1::text[]) AND lower(repo) = lower($2) AND kind = $3",
                list(LEAD_STATES),
                "acme/web",
                "crack",
            )
        )
    assert "idx_leads_state_lower_repo_kind" in plan, f"the lookup by the repository in any case uses its index: {plan}"


@pytest.mark.requires_postgres
@pytest.mark.asyncio
async def test_scout_leads_finds_a_repository_s_leads_however_its_name_is_cased(
    db_with_migrations: DatabasePool,
) -> None:
    """A lead's id lowercases its repository, so a run that spells the repository otherwise collides with the stored
    lead on insert: unless the lookup finds that lead too, the finding adds nothing and records no repeat."""
    repo = LeadsRepository(db_with_migrations)
    assert await repo.add([_scout("a.py", anchor="a.py")], now=T0) == 1
    found = await repo.scout_leads("Acme/Web", "crack", "kintsugi-trace", ["a.py"])
    assert [row["title"] for row in found] == ["a crack in a.py"], (
        f"the stored lead is a candidate in any case: {found}"
    )
