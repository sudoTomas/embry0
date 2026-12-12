"""#797: a scout finding seen again is the lead stored before only when nothing a run found can be lost.

Each test harvests real ledgers and weed cards into the test database. The same claim, word for word, at the same
place and graded no worse is the lead stored before: its last_seen moves, its answer holds, and the repeat is recorded
on it. Everything else is a new lead, however alike it reads: the cases a review of word-overlap matching found it
losing are each here.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

import pytest

from embry0.services.scout import ScoutLoop, crack_leads, weed_leads
from tests.unit.services.test_scout import LEDGER, T0, WEED_HEADINGS, FakeJobs, FakeRuns, make_loop

pytestmark = [pytest.mark.requires_postgres]

HEADER = "| ID | Crack | Evidence | Grade | Seal |\n|---|---|---|---|---|\n"


def _ledger(*rows: str) -> str:
    return "## Ledger\n\n" + HEADER + "\n".join(rows) + "\n"


def _row(crack: str, evidence: str, grade: str = "fracture", key: str = "K-01") -> str:
    return f"| {key} | {crack} | {evidence} | {grade} | Mend it (small) |"


async def _setup(db: Any) -> tuple[ScoutLoop, FakeRuns, FakeJobs, Any, Any, list[datetime]]:
    from embry0.storage.repositories.leads import LeadsRepository
    from embry0.storage.repositories.proposals import ProposalsRepository

    loop, runs, jobs, _, _ = make_loop(repos=["acme/a"])
    clock = [T0]
    loop.leads = LeadsRepository(db)
    loop.clock = lambda: clock[0]
    return loop, runs, jobs, loop.leads, ProposalsRepository(db), clock


async def _harvest(
    loop: ScoutLoop, runs: FakeRuns, jobs: FakeJobs, job_id: str, report: str, template: str = "kintsugi-trace", area=""
) -> int:
    await runs.record(job_id=job_id, repo="acme/a", area=area, template=template, now=loop.clock())
    jobs.rows[job_id] = {"status": "completed", "result_summary": report}
    return await loop.harvest()


async def _titles(store: Any, kind: str = "crack") -> dict[str, dict[str, Any]]:
    return {row["title"]: row for row in await store.list(repo="acme/a", kind=kind, state=None)}


async def _all(db: Any) -> list[str]:
    """Every crack stored, by its key: two leads making the same claim are two entries."""
    return [str(r["source_key"]) for r in await db.fetch("SELECT source_key FROM leads WHERE kind = 'crack'")]


async def _decline(decisions: Any, lead_id: str, kind: str = "crack") -> None:
    await decisions.record(proposal_id=lead_id, repo="acme/a", kind=kind, decision="decline", decided_by="github:al")


async def _two_runs(db: Any, first: str, second: str, *, decline: bool = True) -> tuple[int, dict[str, Any]]:
    """``first`` harvested and declined, then ``second`` a week later: how many new leads ``second`` added, and every
    crack stored, by title."""
    loop, runs, jobs, store, decisions, clock = await _setup(db)
    await _harvest(loop, runs, jobs, "job-1", _ledger(first))
    if decline:
        for row in (await _titles(store)).values():
            await _decline(decisions, row["id"])
    clock[0] = T0 + timedelta(days=7)
    added = await _harvest(loop, runs, jobs, "job-2", _ledger(second))
    return added, await _titles(store)


# ---- the same crack found again ----

LEDGER_SAME = _ledger(
    "| K-01 | A hardcoded service KEY is committed! | `lib/probe.mjs:5`, `_old/probe.mjs:5` | break | Rotate (small) |",
    "| K-02 | Status filter matches one spelling, only. | `server.mjs:220` | fracture | Match both (small) |",
    "| K-03 | README lists 11 of 41 files | `grep` of README.md -> 11 | hairline | Regenerate it (small) |",
)


async def test_the_same_claim_at_its_place_is_the_lead_stored_before_keeps_its_answer_and_is_recorded(
    db_with_migrations: Any,
) -> None:
    """Each run's rewording was a new lead, so a declined crack came back: the same claim at the same place is the
    lead stored before. What found it again is kept on that lead, never thrown away."""
    loop, runs, jobs, store, decisions, clock = await _setup(db_with_migrations)
    assert await _harvest(loop, runs, jobs, "job-1", LEDGER) == 3
    first = await _titles(store)
    declined = first["A hardcoded service key is committed"]
    await _decline(decisions, declined["id"])

    clock[0] = T0 + timedelta(days=7)
    added = await _harvest(loop, runs, jobs, "job-2", LEDGER_SAME)
    assert added == 0, f"three cracks found again, the same claims at their places, are no new leads: {added}"
    rows = await _titles(store)
    assert set(rows) == set(first), f"the leads keep the words their owners read: {sorted(rows)}"
    assert all(row["last_seen"] == clock[0] for row in rows.values()), "each repeat moved its lead's last_seen"
    assert (await decisions.decisions())[declined["id"]].decision == "decline", "the decline still answers it"
    repeats = (await store.get(declined["id"]))["data"].get("repeats")
    assert [(r["job_id"], r["claim"], r["grade"]) for r in repeats or []] == [
        ("job-2", "A hardcoded service KEY is committed!", "break")
    ], f"what found the lead again is kept on it: {repeats}"


# ---- what is never a repeat (the review's cases) ----


@pytest.mark.parametrize(
    ("first", "second"),
    [
        (
            _row("The DELETE route does not check the session", "`api/routes.py:50`", "break"),
            _row("The PATCH route does not check the session", "`api/routes.py:53`", "break"),
        ),
        (
            _row("README documents a --verbose flag the CLI does not take", "README.md usage", "hairline"),
            _row("README documents a --config flag the CLI does not take", "README.md usage", "hairline"),
        ),
        (
            _row("The default port in the README does not match the code", "`README.md:12`", "hairline"),
            _row("The default timeout in the README does not match the code", "`README.md:13`", "hairline"),
        ),
        (
            _row("The status filter builds its query from the request", "`server.mjs:218-222`"),
            _row("The status filter builds its SQL query from user input", "`server.mjs:224`"),
        ),
        (
            _row("The retry limit is 10", "`jobs/retry.py:7`"),
            _row("The retry limit is 100", "`jobs/retry.py:7`"),
        ),
        (
            _row("The export checks the role", "`api/export.py:30`"),
            _row("The export does not check the role", "`api/export.py:30`"),
        ),
    ],
    ids=["another-route", "another-flag", "port-timeout", "under-graded-sql", "number", "negation"],
)
async def test_a_claim_that_merely_reads_alike_is_a_new_lead(db_with_migrations: Any, first: str, second: str) -> None:
    """Two claims that share most of their words are two cracks, answered or not: none may vanish into the other."""
    added, rows = await _two_runs(db_with_migrations, first, second)
    claim = second.split("|")[2].strip()
    assert added == 1 and claim in rows, f"{claim!r} is a new lead beside the declined one: {sorted(rows)}"


@pytest.mark.parametrize(
    ("first", "second"),
    [
        (
            _row("README has no install section", "README.md as a whole", "hairline"),
            _row("README has no install section", "`README.md:3`", "hairline"),
        ),
        (
            _row("The entry point swallows errors", "`index.ts:3`"),
            _row("The entry point swallows errors", "`apps/web/src/index.ts:3`"),
        ),
    ],
    ids=["line-and-whole-file", "path-tail"],
)
async def test_the_same_claim_at_another_place_is_a_new_lead(db_with_migrations: Any, first: str, second: str) -> None:
    """A citation of a line is not a citation of the whole file, and a path's tail is another file."""
    added, _ = await _two_runs(db_with_migrations, first, second)
    stored = await _all(db_with_migrations)
    assert added == 1 and len(stored) == 2, f"the same words at another place are a new lead: {stored}"


async def test_the_same_claim_in_another_area_is_a_new_lead(db_with_migrations: Any) -> None:
    loop, runs, jobs, store, _, clock = await _setup(db_with_migrations)
    claim = _row("The handler swallows errors", "`lib/handler.py:9`")
    await _harvest(loop, runs, jobs, "job-1", _ledger(claim), area="Billing")
    clock[0] = T0 + timedelta(days=7)
    assert await _harvest(loop, runs, jobs, "job-2", _ledger(claim), area="Search") == 1, (
        "a crack found by a run of another area is a lead of that area"
    )


async def test_a_worse_grade_or_another_row_of_the_same_job_is_a_new_lead(db_with_migrations: Any) -> None:
    loop, runs, jobs, store, decisions, clock = await _setup(db_with_migrations)
    stored = _row("Status filter matches one spelling only", "`server.mjs:218-222`")
    await _harvest(loop, runs, jobs, "job-1", _ledger(stored))
    await _decline(decisions, (await _titles(store))["Status filter matches one spelling only"]["id"])
    clock[0] = T0 + timedelta(days=7)
    added = await _harvest(
        loop,
        runs,
        jobs,
        "job-2",
        _ledger(
            _row("Status filter matches one spelling only", "`server.mjs:219`", "break"),
            _row("The users endpoint answers without checking who asks", "`api/users.py:40`", "break", "K-02"),
            _row("The user id reaches SQL unescaped", "`api/users.py:41`", "break", "K-03"),
            _row("The users endpoint returns every column", "`api/users.py:40`", "fracture", "K-04"),
        ),
    )
    assert added == 4, f"the same claim graded worse, and three rows of one job, are four new leads: {added}"


# ---- what is cheap to see as the same place ----


async def test_a_line_cited_another_way_is_the_same_place(db_with_migrations: Any) -> None:
    """#L41, line 40, (L42), :L40 and (40) all cite a line of the file, as :40 does."""
    forms = ["`api/x.py#L41`", "api/x.py line 40", "api/x.py (L42)", "`api/x.py:L40`", "api/x.py (40)"]
    cited = [crack_leads("acme/a", "", "job-0", _ledger(_row("C", form)))[0].data.get("places") for form in forms]
    assert cited == [[["api/x.py", n, n]] for n in (41, 40, 42, 40, 40)], f"each form cites a line: {cited}"

    loop, runs, jobs, store, _, clock = await _setup(db_with_migrations)
    await _harvest(loop, runs, jobs, "job-1", _ledger(_row("The parser drops a field", "`api/x.py:40`")))
    for step, form in enumerate(forms, start=2):
        clock[0] = T0 + timedelta(days=step)
        added = await _harvest(loop, runs, jobs, f"job-{step}", _ledger(_row("The parser drops a field", form)))
        assert added == 0, f"the same claim cited as {form} is the lead stored before"
    (row,) = (await _titles(store)).values()
    assert len(row["data"]["repeats"]) == len(forms), "each repeat is recorded on the lead"


async def test_a_job_s_identical_rows_are_one_lead_counted_once(db_with_migrations: Any) -> None:
    """What harvest reports and records is what was stored."""
    loop, runs, jobs, store, _, _ = await _setup(db_with_migrations)
    row = _row("A failed save answers ok", "`api/save.py:40` returns ok on error")
    added = await _harvest(loop, runs, jobs, "job-1", _ledger(row, row.replace("K-01", "K-02")))
    assert added == 1, f"one crack written twice is one lead, and harvest counts what it stored: {added}"
    assert runs.rows[-1]["harvested"] == 1, "and so does the run's record"


# ---- leads stored before #797 ----


async def test_leads_stored_by_their_words_are_read_once_and_a_repeat_of_several_is_the_answered_one(
    db_with_migrations: Any,
) -> None:
    """Leads stored before this change were keyed by their words, so one crack may be several leads, one of them
    answered: the same claim at their place repeats the answered one. Each is read from its evidence once, and what was
    read is written back."""
    from embry0.services.leads import Lead

    loop, runs, jobs, store, decisions, clock = await _setup(db_with_migrations)

    def stored_before(key: str) -> Lead:
        return Lead(
            kind="crack",
            repo="acme/a",
            source_key=f":server.mjs:{key}",
            title="Status filter matches one spelling only",
            summary="s",
            details="Evidence: server.mjs:218-222",
            action="Mend it",
            severity="medium",
            paths=("server.mjs",),
            data={"template": "kintsugi-trace", "grade": "fracture", "evidence": "server.mjs:218-222"},
        )

    older, answered = stored_before("status filter matches one spelling only"), stored_before("a twin")
    await store.upsert([older], now=T0)
    await store.upsert([answered], now=T0 + timedelta(days=1))
    await _decline(decisions, answered.id)

    clock[0] = T0 + timedelta(days=9)
    finding = _ledger(_row("Status filter matches one spelling only", "`server.mjs:221`"))
    assert await _harvest(loop, runs, jobs, "job-1", finding) == 0, "the same claim at their place is no new lead"
    assert (await store.get(answered.id))["last_seen"] == clock[0], "its repeat is the lead a person answered"
    assert (await store.get(older.id))["last_seen"] == T0, "the older unanswered twin is left as it was"
    for lead in (older, answered):
        data = (await store.get(lead.id))["data"]
        assert (data.get("anchor"), data.get("places")) == ("server.mjs", [["server.mjs", 218, 222]]), (
            f"a lead stored before anchors were kept is read once and written back: {data}"
        )


# ---- weeds ----

WEED_SAME_FILE = """## Weed kind
Dead code.

## Weed
`legacyPing` in `lib/probe.mjs` is exported and never called.

## Pull
```diff
diff --git a/lib/probe.mjs b/lib/probe.mjs
--- a/lib/probe.mjs
+++ b/lib/probe.mjs
@@ -9,3 +9,0 @@
-export function legacyPing() {
-  return true;
-}
```
"""


def _weed(path: str, *removed: str) -> str:
    lines = "\n".join(f"-{line}" for line in removed)
    return (
        "## Weed kind\nDead code.\n\n## Weed\nA leftover nothing reads.\n\n## Pull\n```diff\n"
        f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n@@ -1,{len(removed)} +1,0 @@\n{lines}\n```\n"
    )


def test_a_weed_is_its_changes_to_its_files() -> None:
    """A weed was keyed by its files alone, so two weeds in one file shared an id and the second overwrote the first.
    Its identity is the changes it makes, file by file: a removed SQL comment is a change, not a diff header, and
    spacing is no change."""
    (sql_a,) = weed_leads("acme/app", "", "job-1", _weed("db/schema.sql", "-- the legacy view"))
    (sql_b,) = weed_leads("acme/app", "", "job-2", _weed("db/schema.sql", "-- the old trigger"))
    assert sql_a.id != sql_b.id, "two weeds removing different SQL comments from one file are two weeds"
    (in_a,) = weed_leads("acme/app", "", "job-3", _weed("app/a.py", "import os"))
    (in_b,) = weed_leads("acme/app", "", "job-4", _weed("app/b.py", "import os"))
    assert in_a.id != in_b.id, "the same line removed from another file is another weed"
    (spaced,) = weed_leads("acme/app", "", "job-5", _weed("app/a.py", "import  os"))
    assert spaced.id == in_a.id, "a change that differs only in its spacing is the same weed"


async def test_a_second_weed_in_the_same_file_is_a_new_lead_and_never_overwrites_the_first(
    db_with_migrations: Any,
) -> None:
    """The second weed took the first's id, and storing it overwrote the first's title, details and diff."""
    loop, runs, jobs, store, decisions, clock = await _setup(db_with_migrations)
    assert await _harvest(loop, runs, jobs, "job-1", WEED_HEADINGS, "garden") == 1
    (first,) = await store.list(repo="acme/a", kind="weed")
    await decisions.record(
        proposal_id=first["id"], repo="acme/a", kind="weed", decision="accept", decided_by="github:alice"
    )
    clock[0] = T0 + timedelta(days=7)
    await _harvest(loop, runs, jobs, "job-2", WEED_SAME_FILE, "garden")
    rows = await store.list(repo="acme/a", kind="weed", state=None)
    assert len(rows) == 2, f"a different weed in lib/probe.mjs is a lead of its own: {len(rows)} weed leads"
    kept = await store.get(first["id"])
    assert kept is not None and (kept["title"], kept["details"], kept["data"]["pull"]) == (
        first["title"],
        first["details"],
        first["data"]["pull"],
    ), "the accepted weed keeps its own title, details and diff"
