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
    loop: ScoutLoop,
    runs: FakeRuns,
    jobs: FakeJobs,
    job_id: str,
    report: str,
    template: str = "kintsugi-trace",
    area: str = "",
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
    data = (await store.get(declined["id"]))["data"]
    assert [(r["job_id"], r["claim"], r["grade"]) for r in data.get("repeats") or []] == [
        ("job-2", "A hardcoded service KEY is committed!", "break")
    ], f"what found the lead again is kept on it: {data.get('repeats')}"
    assert (data.get("repeated") or {}).get("count") == 1, data.get("repeated")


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
    assert row["data"]["repeated"]["count"] == len(forms), "each repeat is counted on the lead"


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
    for lead, places in (
        (older, [["server.mjs", 218, 222]]),
        (answered, [["server.mjs", 218, 222], ["server.mjs", 221, 221]]),
    ):
        data = (await store.get(lead.id))["data"]
        assert (data.get("anchor"), data.get("places")) == ("server.mjs", places), (
            f"a lead stored before anchors were kept is read once and written back, a repeat's place joining it: {data}"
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


# ---- the second review's cases ----


@pytest.mark.parametrize(
    ("first", "second"),
    [
        (
            _row("The guard `if (user != null)` lets anonymous calls through", "`api/auth.ts:41`", "break"),
            _row("The guard `if (user == null)` lets anonymous calls through", "`api/auth.ts:41`", "break"),
        ),
        (
            _row("`i <= len` reads one past the end", "`lib/buf.c:30`", "break"),
            _row("`i < len` reads one past the end", "`lib/buf.c:30`", "break"),
        ),
        (
            _row("`parse()` returns -1 for an empty string", "`lib/parse.py:7`"),
            _row("`parse()` returns 1 for an empty string", "`lib/parse.py:7`"),
        ),
        (
            _row("`getUser` is never awaited", "`api/users.ts:12`"),
            _row("`getuser` is never awaited", "`api/users.ts:13`"),
        ),
        (
            _row("Пароль хранится открытым текстом", "`api/auth.py:10`", "break"),
            _row("Сессия не истекает никогда", "`api/auth.py:11`", "break"),
        ),
        (
            _row("パスワードが平文で保存される", "`api/auth.py:10`", "break"),
            _row("セッションが期限切れにならない", "`api/auth.py:10`", "break"),
        ),
        (
            _row("Le mot de passe n'est pas haché", "`api/auth.py:10`", "break"),
            _row("Le mot de passe n'est pas salé", "`api/auth.py:10`", "break"),
        ),
        (
            _row(("A long claim that runs on " * 9) + "and ends in one way", "`api/upload.py:40`", "break"),
            _row(("A long claim that runs on " * 9) + "and ends in another", "`api/upload.py:40`", "break"),
        ),
    ],
    ids=["neq-eq", "le-lt", "minus-one", "code-case", "cyrillic", "japanese", "accents", "past-the-title"],
)
async def test_signs_operators_any_script_and_the_whole_claim_tell_claims_apart(
    db_with_migrations: Any, first: str, second: str
) -> None:
    """Review of #803: claims were reduced to [a-z0-9], so any other script read as nothing, operators and signs
    vanished, and titles cut at 200 characters were compared. A different claim is a new lead."""
    added, _ = await _two_runs(db_with_migrations, first, second)
    assert added == 1, f"{second.split('|')[2].strip()[:60]!r} is a new lead beside the declined one"


async def test_a_repeat_s_places_join_the_lead_and_its_records_are_bounded(db_with_migrations: Any) -> None:
    """A repeat citing more places than the lead had kept none of them; and every repeat was kept whole for ever.
    Its places now join the lead's, and the lead counts its repeats and keeps the last five whole."""
    loop, runs, jobs, store, _, clock = await _setup(db_with_migrations)
    claim = "Untrusted text is written into the page as HTML"
    await _harvest(loop, runs, jobs, "job-1", _ledger(_row(claim, "`ui/a.tsx:10`", "break")))
    six = ", ".join(f"`ui/{name}.tsx:{line}`" for name, line in zip("abcdef", range(10, 70, 10), strict=True))
    for day in range(1, 9):
        clock[0] = T0 + timedelta(days=day)
        evidence = six if day == 1 else "`ui/a.tsx:10`"
        assert await _harvest(loop, runs, jobs, f"job-{day + 1}", _ledger(_row(claim, evidence, "break"))) == 0
    (row,) = (await _titles(store)).values()
    paths = [place[0] for place in row["data"]["places"]]
    assert paths == [f"ui/{name}.tsx" for name in "abcdef"], f"the places a repeat cited joined the lead's: {paths}"
    repeats, repeated = row["data"]["repeats"], row["data"]["repeated"]
    assert (repeated["count"], len(repeats)) == (8, 5), f"eight repeats counted, five kept whole: {repeated} {repeats}"
    assert repeated["first_at"] < repeated["last_at"] and repeats[-1]["job_id"] == "job-9", (repeated, repeats)


async def test_a_second_row_of_one_job_with_the_same_id_is_recorded_as_its_repeat(db_with_migrations: Any) -> None:
    loop, runs, jobs, store, _, _ = await _setup(db_with_migrations)
    first = _row("A failed save answers ok", "`api/save.py:40` returns ok on error")
    second = _row("A failed save answers ok", "`api/save.py:40`, and `api/save.py:52` logs nothing", key="K-02")
    assert await _harvest(loop, runs, jobs, "job-1", _ledger(first, second)) == 1
    (row,) = (await _titles(store)).values()
    recent = row["data"].get("repeats") or []
    assert [r["evidence"] for r in recent] == ["api/save.py:40, and api/save.py:52 logs nothing"], (
        f"the second row's evidence is kept, not skipped: {recent}"
    )


def test_a_weed_s_indentation_and_its_words_count_but_runs_of_spacing_do_not() -> None:
    (module,) = weed_leads("acme/app", "", "job-1", _weed("app/a.py", "import os"))
    (nested,) = weed_leads("acme/app", "", "job-2", _weed("app/a.py", "    import os"))
    assert module.id != nested.id, "an indented import in a function is another weed than the module's"
    (spaced,) = weed_leads("acme/app", "", "job-3", _weed("app/a.py", 'print("a b")'))
    (joined,) = weed_leads("acme/app", "", "job-4", _weed("app/a.py", 'print("ab")'))
    assert spaced.id != joined.id, "removing print('a b') is another change than removing print('ab')"


@pytest.mark.parametrize(
    ("first", "second"),
    [
        (
            _row("Status filter matches one spelling only", "`server.mjs:221`", "nonsense"),
            _row("Status filter matches one spelling only", "`server.mjs:223`", "nonsense"),
        ),
        (
            # Read by a parser that splits a cell at every pipe, these two cracks are both "The `user", graded by
            # whatever words follow the pipe; neither grade is one, so neither row is taken for the other.
            "| K-01 | The `user || guest` fallback lets anonymous calls through | `api/auth.ts:41` | break | Drop it (small) |",
            "| K-01 | The `user || token` check logs the raw token | `api/auth.ts:42` | break | Redact it (small) |",
        ),
        (
            # Two rows that a parser splitting at every pipe reads alike to the second pipe: the same cut crack and
            # the same words where the grade belongs, so the same key unless the key holds the whole row.
            "| K-01 | The `role || 'admin'` default grants admin to everyone | `api/auth.ts:41` | break | Drop it (small) |",
            "| K-01 | The `role || 'admin'` fallback hides a failed sync | `billing/sync.ts:90` | hairline | Log it (small) |",
        ),
    ],
    ids=["unknown-grade", "pipe-in-crack", "same-misread-start"],
)
async def test_a_crack_whose_grade_cannot_be_read_neither_repeats_nor_is_repeated(
    db_with_migrations: Any, first: str, second: str
) -> None:
    """Whether a finding is graded worse than the lead it would repeat cannot be told without its grade, and a row
    misread at a pipe has none: two such rows are two leads."""
    added, _ = await _two_runs(db_with_migrations, first, second)
    assert added == 1, "a row whose grade could not be read is a new lead, never another's repeat"


def test_identity_knows_every_grade_the_ledger_gives() -> None:
    from embry0.services import scout, scout_identity

    known = getattr(scout_identity, "GRADES", None)
    assert known == set(scout._GRADES), f"a grade the scout reads must be one a repeat can compare: {known}"


async def test_a_lead_stored_with_only_its_title_is_compared_by_the_title_the_finding_would_have(
    db_with_migrations: Any,
) -> None:
    """A lead stored before whole cracks were kept has only its title: the crack without bold or backticks, cut at
    200 characters. Its crack found again, quoting code in capitals, repeats it, so its decline holds; a claim that
    may differ past the cut is a new lead."""
    from embry0.services.leads import Lead

    loop, runs, jobs, store, decisions, clock = await _setup(db_with_migrations)
    long_claim = "The `retryPolicy` of the upload client " + "keeps retrying a request the server refused " * 5

    def stored_before(crack: str, path: str) -> Lead:
        title = " ".join(crack.replace("**", "").replace("`", "").split())[:200]
        return Lead(
            kind="crack",
            repo="acme/a",
            source_key=f":{path}:{title}",
            title=title,
            summary="s",
            details=f"Evidence: {path}:12",
            action="Mend it",
            severity="medium",
            paths=(path,),
            data={"template": "kintsugi-trace", "grade": "fracture", "evidence": f"{path}:12"},
        )

    short = stored_before("**`getUser`** is never awaited", "api/users.ts")
    cut = stored_before(long_claim + "and ends one way", "api/upload.ts")
    await store.upsert([short, cut], now=T0)
    for lead in (short, cut):
        await _decline(decisions, lead.id)
    clock[0] = T0 + timedelta(days=9)
    found = _ledger(
        _row("**`getUser`** is never awaited", "`api/users.ts:12`"),
        _row(long_claim + "and ends another", "`api/upload.ts:12`", key="K-02"),
    )
    assert await _harvest(loop, runs, jobs, "job-1", found) == 1, "only the claim that may differ past the cut is new"
    assert (await store.get(short.id))["last_seen"] == clock[0], "the declined crack found again is its repeat"
    assert (await store.get(cut.id))["last_seen"] == T0, "a title that may have been cut is not compared"


@pytest.mark.parametrize(
    ("first", "second"),
    [
        ("`getUser` is never awaited", "`getuser` is never awaited"),
        ("Reading `user.name` throws for guests", "Reading `user?.name` throws for guests"),
        ("`x == '0'` is never true for a count", "`x == 0` is never true for a count"),
    ],
    ids=["code-case", "optional-chaining", "quoted-zero"],
)
async def test_another_piece_of_code_at_the_same_line_is_a_new_lead(
    db_with_migrations: Any, first: str, second: str
) -> None:
    """Review of #803: a lead's key dropped backticks and the marks inside code, so two claims about different code
    at one line shared a key and the second was taken for the first, declined."""
    added, _ = await _two_runs(db_with_migrations, _row(first, "`api/users.ts:12`"), _row(second, "`api/users.ts:12`"))
    assert added == 1, f"{second!r} at the declined {first!r}'s line is a new lead"


async def _expired_then(db: Any, line: int, grade: str) -> tuple[int, list[tuple[str, str]]]:
    """A fracture at api/save.py:40 that nobody answered expires; a run then finds the same claim at ``line`` graded
    ``grade``: how many new leads, and every lead's (state, severity)."""
    loop, runs, jobs, _, _, clock = await _setup(db)
    claim = "A failed save answers ok"
    await _harvest(loop, runs, jobs, "job-1", _ledger(_row(claim, "`api/save.py:40`", "fracture")))
    clock[0] = T0 + timedelta(days=30)
    assert await loop.expire() == 1
    clock[0] = T0 + timedelta(days=31)
    added = await _harvest(loop, runs, jobs, "job-2", _ledger(_row(claim, f"`api/save.py:{line}`", grade)))
    rows = await db.fetch("SELECT state, severity FROM leads ORDER BY first_seen")
    return added, [(r["state"], r["severity"]) for r in rows]


@pytest.mark.parametrize(
    ("line", "grade", "added", "states"),
    [
        (40, "fracture", 0, [("expired", "medium")]),
        (41, "fracture", 0, [("expired", "medium")]),
        (40, "hairline", 0, [("expired", "medium")]),
        (40, "break", 1, [("expired", "medium"), ("open", "high")]),
        (44, "fracture", 1, [("expired", "medium"), ("open", "medium")]),
    ],
    ids=["same-line", "a-line-lower", "graded-milder", "graded-worse", "another-place"],
)
async def test_an_expired_lead_found_again_no_worse_stays_expired(
    db_with_migrations: Any, line: int, grade: str, added: int, states: list[tuple[str, str]]
) -> None:
    """#805: an expired lead stays expired unless it is found graded worse. The same claim at its place, graded no
    worse, is recorded on it; graded worse, or somewhere else, it is a new lead."""
    got = await _expired_then(db_with_migrations, line, grade)
    assert got == (added, states), f"found again at :{line} graded {grade}: (new leads, states) = {got}"


async def test_an_expired_lead_stored_before_this_change_stays_expired_when_found_again(
    db_with_migrations: Any,
) -> None:
    """Every lead stored before #797 has an id the scout no longer makes; once one expires, the same crack found again
    word for word at its line must leave it expired, not come back as a new lead."""
    from embry0.services.leads import Lead

    loop, runs, jobs, store, _, clock = await _setup(db_with_migrations)
    stored = Lead(
        kind="crack",
        repo="acme/a",
        source_key=":api/save.py:a failed save answers ok",
        title="A failed save answers ok",
        summary="s",
        details="Evidence: api/save.py:40",
        action="Mend it",
        severity="medium",
        paths=("api/save.py",),
        data={"template": "kintsugi-trace", "grade": "fracture", "evidence": "api/save.py:40"},
    )
    await store.upsert([stored], now=T0)
    clock[0] = T0 + timedelta(days=30)
    assert await loop.expire() == 1
    clock[0] = T0 + timedelta(days=31)
    found = _ledger(_row("A failed save answers ok", "`api/save.py:40`"))
    assert await _harvest(loop, runs, jobs, "job-1", found) == 0, "the expired lead found again is no new lead"
    row = await store.get(stored.id)
    assert (row["state"], row["data"]["repeated"]["count"]) == ("expired", 1), (row["state"], row["data"])


@pytest.mark.parametrize(
    ("stored", "found"),
    [
        ("`getUser` is never awaited", "`getuser` is never awaited"),
        ("Reading `user.name` throws for guests", "Reading `user?.name` throws for guests"),
        ("`x == '0'` is never true for a count", "`x == 0` is never true for a count"),
    ],
    ids=["code-case", "optional-chaining", "quoted-zero"],
)
async def test_a_lead_stored_with_only_its_title_tells_another_piece_of_code_apart(
    db_with_migrations: Any, stored: str, found: str
) -> None:
    """Review of #803: a lead stored before whole cracks were kept has a title without backticks, and its claim was
    case-folded with its marks dropped, so a declined old lead took in another piece of code at its line."""
    from embry0.services.leads import Lead

    loop, runs, jobs, store, decisions, clock = await _setup(db_with_migrations)
    title = stored.replace("`", "")
    old = Lead(
        kind="crack",
        repo="acme/a",
        source_key=f":api/users.ts:{title.lower()}",
        title=title,
        summary="s",
        details="Evidence: api/users.ts:12",
        action="Mend it",
        severity="medium",
        paths=("api/users.ts",),
        data={"template": "kintsugi-trace", "grade": "fracture", "evidence": "api/users.ts:12"},
    )
    await store.upsert([old], now=T0)
    await _decline(decisions, old.id)
    clock[0] = T0 + timedelta(days=7)
    added = await _harvest(loop, runs, jobs, "job-1", _ledger(_row(found, "`api/users.ts:12`")))
    assert added == 1, f"{found!r} at the declined old {title!r}'s line is a new lead"
    clock[0] = T0 + timedelta(days=8)
    again = await _harvest(loop, runs, jobs, "job-2", _ledger(_row(stored, "`api/users.ts:12`")))
    assert again == 0, f"the old lead's own crack {stored!r} found word for word is still its repeat"


@pytest.mark.parametrize(
    "variant",
    [
        "| K-01 | Admin route skips auth | `api/admin.py:12` | High | Add the guard  (small) |",
        "| K-01 | Admin route skips auth | `api/admin.py:12` | High | Add the guard. (small) |",
        "| K-01 | Admin route skips auth | `api/admin.py:12` | high | Add the guard (small) |",
        "| K-02 | Admin route skips auth | api/admin.py:12 | High | Add the guard (small) |",
        "| K-01 | Admin route skips auth | `api/admin.py:12` | High. | Add the guard (small) |",
    ],
    ids=["two-spaces", "full-stop", "lower-case", "no-backticks", "grade-stop"],
)
async def test_a_row_whose_grade_cannot_be_read_found_again_as_written_otherwise_is_one_lead(
    db_with_migrations: Any, variant: str
) -> None:
    """Review of #803: such a row is keyed by the whole row, and the key read its raw text, so a run writing it with
    two spaces, a stop, another case or no backticks made a new lead each time where main kept one."""
    loop, runs, jobs, store, _, clock = await _setup(db_with_migrations)
    first = "| K-01 | Admin route skips auth | `api/admin.py:12` | High | Add the guard (small) |"
    assert await _harvest(loop, runs, jobs, "job-1", _ledger(first)) == 1
    clock[0] = T0 + timedelta(days=7)
    added = await _harvest(loop, runs, jobs, "job-2", _ledger(variant))
    assert added == 0, f"the same row written otherwise is the same lead: {variant!r}"
    other = "| K-01 | Admin route skips auth | `api/admin.py:12` | High | Remove the route (small) |"
    clock[0] = T0 + timedelta(days=8)
    assert await _harvest(loop, runs, jobs, "job-3", _ledger(other)) == 1, "another seal is another row"


async def test_a_lead_stored_with_an_escape_in_its_title_is_found_again_word_for_word(db_with_migrations: Any) -> None:
    """Before ledger cells were unescaped, a crack written ``user\\_id`` was stored with its backslash; read now it
    has none. The same crack found again at its line is still that lead, and its decline holds."""
    from embry0.services.leads import Lead

    loop, runs, jobs, store, decisions, clock = await _setup(db_with_migrations)
    old = Lead(
        kind="crack",
        repo="acme/a",
        source_key=":api/users.ts:the user id is never set",
        title="The user\\_id is never set",
        summary="s",
        details="Evidence: api/users.ts:12",
        action="Mend it",
        severity="medium",
        paths=("api/users.ts",),
        data={"template": "kintsugi-trace", "grade": "fracture", "evidence": "api/users.ts:12"},
    )
    await store.upsert([old], now=T0)
    await _decline(decisions, old.id)
    clock[0] = T0 + timedelta(days=7)
    found = _ledger(_row("The user\\_id is never set", "`api/users.ts:12`"))
    assert await _harvest(loop, runs, jobs, "job-1", found) == 0, "the old lead's own crack, escape and all, repeats it"
    assert (await store.get(old.id))["data"]["repeated"]["count"] == 1
