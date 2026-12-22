"""Scout (spec 2026-10-27): units, tasks, the due rule, reading deliverables into leads, and the loop."""

from __future__ import annotations

from collections.abc import Collection, Mapping
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from structlog.testing import capture_logs

from embry0.orchestration import dispatch_actors
from embry0.services.areas import Area
from embry0.services.scout import (
    ACTOR,
    ScoutLoop,
    TickSettings,
    Unit,
    crack_leads,
    due,
    parse_ledger,
    parse_weed,
    task,
    units,
    weed_leads,
)
from embry0.settings.sections.scout import ScoutSettings
from tests.fixtures.scout import scout_enrollment, scout_read

T0 = datetime(2026, 10, 27, 12, 0, tzinfo=UTC)
LOCAL = "custom/qwen3-27b"

LEDGER = """# Kintsugi trace - acme/app

## Vessel
acme/app at abc123.

## Ledger

| ID | Crack | Evidence | Grade | Seal |
|---|---|---|---|---|
| K-01 | A hardcoded service key is committed | `lib/probe.mjs:4` and `_old/probe.mjs:4` | break | Rotate the key, delete both files (small) |
| K-02 | Status filter matches one spelling only | `server.mjs:218-222` | fracture | Match both spellings (medium, decision first) |
| K-03 | README lists 11 of 41 files | `grep` of README.md -> 11 | hairline | Regenerate the table (small) |

## Gates
- `npm test` -> 0 passing
"""

WEED_HEADINGS = """# Weed card - acme/app

## Weed kind
Dead code (a file nothing references).

## Weed
`lib/probe.mjs` - a one-off connectivity probe nothing imports.

## Proof
`grep -rn probe .` -> no output, exit 1.

## Pull
```diff
diff --git a/lib/probe.mjs b/lib/probe.mjs
deleted file mode 100644
--- a/lib/probe.mjs
+++ /dev/null
@@ -1,2 +0,0 @@
-import pg from "pg";
-console.log(1);
```

## Check
`node --check server.mjs` -> exit 0.
"""

WEED_BULLETS = """Weed kind** - dead code.
- **Weed** - `clearError` in `lib/connections.mjs` is an exported helper nothing calls.
- **Proof** - `grep -n -R clearError .` prints only its definition.
- **Pull** -
```diff
diff --git a/lib/connections.mjs b/lib/connections.mjs
--- a/lib/connections.mjs
+++ b/lib/connections.mjs
@@ -133,5 +133,0 @@
-export async function clearError() {}
```
- **Check** - `npm test` -> 12 passing.
"""


# ---- units, tasks, the due rule ----


def test_a_repository_with_areas_is_scouted_area_by_area_and_one_without_whole() -> None:
    areas = [Area("Leads", ("app/leads/**", "web/leads/")), Area("Empty"), Area("Infra", ("infra/**",))]
    got = units("acme/app", areas, ("garden", "kintsugi-trace"))
    assert [(u.area, u.template) for u in got] == [
        ("Leads", "garden"),
        ("Infra", "garden"),
        ("Leads", "kintsugi-trace"),
        ("Infra", "kintsugi-trace"),
    ], "an area with no paths cannot be scoped, so it is not a unit"
    assert units("acme/lib", [], ("garden",)) == [Unit("acme/lib", "", "garden")]


def test_the_task_names_the_template_s_deliverable_and_an_area_s_paths() -> None:
    garden = task(Unit("acme/app", "", "garden"))
    assert garden.startswith("Find the one weed in acme/app") and "diff that removes it" in garden
    trace = task(Unit("acme/app", "Leads", "kintsugi-trace", ("app/leads/**",)))
    assert trace.startswith("Trace the Leads area of acme/app") and "ledger of graded cracks" in trace
    assert trace.endswith("Look only under these paths: app/leads/**.")


def test_never_scouted_units_go_first_then_the_longest_ago_and_a_recent_one_waits() -> None:
    a, b, c = (Unit("acme/a", "", "garden"), Unit("acme/b", "", "garden"), Unit("acme/c", "", "garden"))
    last = {a.key: T0 - timedelta(hours=30), c.key: T0 - timedelta(hours=2)}
    day = {u.repo: timedelta(hours=24) for u in (a, b, c)}
    assert due([a, b, c], last, T0, day) == [b, a]
    assert due([a, b, c], last, T0, {**day, "acme/c": timedelta(hours=1)}) == [b, a, c], (
        "each unit waits its own repository's revisit: acme/c, scouted 2 hours ago, comes back after 1"
    )


# ---- reading deliverables ----


def test_the_ledger_rows_are_read_and_the_gates_after_it_are_not() -> None:
    rows = parse_ledger(LEDGER)
    assert [r["id"] for r in rows] == ["K-01", "K-02", "K-03"]
    assert rows[1]["grade"] == "fracture" and rows[1]["evidence"] == "`server.mjs:218-222`"
    assert parse_ledger("no table here") == []


LEDGER_ESCAPED_PIPES = r"""## Ledger

| ID | Crack | Evidence | Grade | Seal |
|---|---|---|---|---|
| K-01 | The README names a flag the CLI does not take | `README.md:12`; `grep -rn "\-\-fast\|\-\-quick" src` prints nothing | hairline | Drop the flag from the README (small) |
| K-02 | A failed upload is reported as saved | `api/upload.py:40` returns ok on error; `grep "ok\\|saved" api` finds no check | fracture | Return the error (small) |
"""


def test_an_escaped_pipe_stays_in_its_cell_and_the_columns_after_it_keep_their_place() -> None:
    """GitHub's tables read a pipe right after a backslash as part of its cell, whatever precedes the backslash:
    a grep alternation quoted as evidence must not shift the grade and the seal one column right, which made a
    hairline a medium crack with no seal (#796)."""
    first, second = parse_ledger(LEDGER_ESCAPED_PIPES)
    assert first["grade"] == "hairline", f"the escaped pipe split the evidence cell: grade read as {first['grade']!r}"
    assert first["seal"] == "Drop the flag from the README (small)", f"the seal moved: {first['seal']!r}"
    assert r'"\-\-fast|\-\-quick"' in first["evidence"], f"the evidence lost its pipe: {first['evidence']!r}"
    assert second["grade"] == "fracture", (
        rf"a pipe after \\ is still escaped, as GitHub reads it: grade read as {second['grade']!r}"
    )
    assert r'`grep "ok\|saved" api`' in second["evidence"], (
        rf"the code span reads grep \"ok\|saved\" as GitHub renders it: {second['evidence']!r}"
    )
    fracture, hairline = crack_leads("acme/app", "", "job-1", LEDGER_ESCAPED_PIPES)
    assert (fracture.severity, fracture.data["grade"]) == ("medium", "fracture")
    assert (hairline.severity, hairline.data["seal"]) == ("low", "Drop the flag from the README (small)"), (
        "a hairline whose evidence quotes an escaped pipe is a low lead with its own seal, not a medium one"
    )


LEDGER_UNESCAPED_PIPES = """## Ledger

| ID | Crack | Evidence | Grade | Seal |
|---|---|---|---|---|
| K-01 | A worker leaks its child processes | `ps aux | grep worker` lists 40 after a day | hairline | Reap them (small) |
| K-02 | Token check skipped | `if (!user || !token)` at api/auth.ts:41 | break | Check both (small) |
| K-03 | Health answers ok with the database down | `curl -s localhost:8080/health | jq .db` prints null | fracture | Check the database (small) |
| K-04 | A row past repair | a | b | nonsense | Seal (small) |
| K-05 | A failed upload is reported as saved | `api/upload.py:40` returns ok on error | fracture | Return the error (small) |
"""


def test_an_unescaped_pipe_in_the_evidence_is_read_back_into_it() -> None:
    """A model quotes commands and code unescaped. GitHub's table splits such a cell, and read as split, the grade
    came from the evidence (#796). The pipe goes back into its code span; a row that still makes no sense keeps
    what GitHub reads of it, with no grade, and is never dropped."""
    rows = {row["id"]: row for row in parse_ledger(LEDGER_UNESCAPED_PIPES)}
    assert sorted(rows) == ["K-01", "K-02", "K-03", "K-04", "K-05"], f"no row is dropped: {sorted(rows)}"
    assert (rows["K-02"]["evidence"], rows["K-02"]["grade"]) == ("`if (!user || !token)` at api/auth.ts:41", "break")
    assert rows["K-03"]["evidence"] == "`curl -s localhost:8080/health | jq .db` prints null", rows["K-03"]
    assert (rows["K-01"]["evidence"], rows["K-01"]["seal"]) == (
        "`ps aux | grep worker` lists 40 after a day",
        "Reap them (small)",
    )
    assert rows["K-04"]["grade"] == "", f"a row whose grade cannot be told keeps none: {rows['K-04']}"
    token = next(lead for lead in crack_leads("acme/app", "", "job-1", LEDGER_UNESCAPED_PIPES) if "Token" in lead.title)
    assert (token.severity, token.paths) == ("high", ("api/auth.ts",)), "a skipped token check graded break is high"


LEDGER_PIPES_ELSEWHERE = r"""## Ledger

| ID | Crack | Evidence | Grade | Seal |
|---|---|---|---|---|
| K-02 | The `a || b` guard lets anonymous users through | api/auth.ts:41 | break | Check both (small) |
| K-06 | Health check lies | api/health.py:12 | fracture | Pipe through `| jq .db` and check (small) |
| K-08 | Pipeline hides errors | `a | b` at run.sh:9 | hairline | Use `set -o pipefail` or `a || exit` (small) |
| K-14 | X leaks | `a | b` x.py:1 | **break** | Fix (small) |
| K-15 | Y leaks | `a | b` y.py:1 | Fracture (likely) | Fix (small) |
| K-17 | Z leaks | `a | b` z.py:1 | hairline | |
| K-20 | W leaks | w.py:1 | hairline | Fix (small) | a note past the seal |
| K-24 | Output is lost | run.sh:9 | hairline | Break up `cmd | tee log` into two steps (small) |
"""


def test_a_pipe_in_any_free_text_cell_keeps_the_row_its_words_and_its_grade() -> None:
    """Review of #802: a pipe in the seal dropped the row, a pipe in the crack cut the title to "The a", a cell past
    the seal dropped the row, an empty seal was lost, and a seal starting "Break up" with a pipe in it made a
    hairline a break. The grade is the one cell that holds a grade and nothing else, and every other cell keeps its
    words, code spans whole."""
    rows = {row["id"]: row for row in parse_ledger(LEDGER_PIPES_ELSEWHERE)}
    read = {k: (r["grade"], r["seal"]) for k, r in rows.items()}
    assert read == {
        "K-02": ("break", "Check both (small)"),
        "K-06": ("fracture", "Pipe through `| jq .db` and check (small)"),
        "K-08": ("hairline", "Use `set -o pipefail` or `a || exit` (small)"),
        "K-14": ("**break**", "Fix (small)"),
        "K-15": ("Fracture (likely)", "Fix (small)"),
        "K-17": ("hairline", ""),
        "K-20": ("hairline", "Fix (small)"),
        "K-24": ("hairline", "Break up `cmd | tee log` into two steps (small)"),
    }, f"each row keeps its grade and its seal: {read}"
    assert rows["K-02"]["crack"] == "The `a || b` guard lets anonymous users through", rows["K-02"]["crack"]
    leads = {lead.title: lead.severity for lead in crack_leads("acme/app", "", "job-1", LEDGER_PIPES_ELSEWHERE)}
    assert (leads["Output is lost"], leads["X leaks"], leads["Y leaks"]) == ("low", "high", "medium"), leads


def test_a_row_whose_grade_cannot_be_told_is_kept_with_none_and_no_grade_is_invented() -> None:
    """A row missing its grade cell (or, at five cells, holding something else there) is kept ungraded, for the grade
    rule to place; a grade word inside the evidence never becomes its grade."""
    ledger = """| ID | Crack | Evidence | Grade | Seal |
|---|---|---|---|---|
| K-21 | Loop never exits | `while x | break` run.sh:5 | Exit early (small) |
| K-22 | Shell never stops | `yes | head | break` run.sh:2 | hairline |
| K-30 | A stray note | ev.py:3 | maybe | Fix (small) |
"""
    with capture_logs() as logs:
        rows = {row["id"]: row for row in parse_ledger(ledger)}
    read = {k: (r["grade"], r["evidence"], r["seal"]) for k, r in rows.items()}
    assert read == {
        "K-21": ("", "`while x | break` run.sh:5", "Exit early (small)"),
        "K-22": ("hairline", "`yes | head | break` run.sh:2", ""),
        "K-30": ("", "ev.py:3 | maybe", "Fix (small)"),
    }, f"no grade is invented and nothing is lost: {read}"
    leads = {lead.title: lead.severity for lead in crack_leads("acme/app", "", "job-1", ledger)}
    assert leads == {"Loop never exits": "medium", "Shell never stops": "low", "A stray note": "medium"}, leads
    ungraded = sorted(e["row"] for e in logs if e["event"] == "scout_ledger_row_ungraded")
    assert ungraded == ["K-21", "K-30"], ungraded


def test_a_row_shorter_than_its_header_is_kept_with_its_missing_cells_empty() -> None:
    """#824: a header with a column more than its rows dropped every row. GitHub pads a short row with empty cells."""
    ledger = """| ID | Crack | Evidence | Grade | Seal | Notes |
|---|---|---|---|---|---|
| K-01 | A failed upload is reported as saved | api/upload.py:40 | fracture | Return the error (small) |
| K-02 | Retries never back off | api/retry.py:9 | hairline |
"""
    read = {row["id"]: (row["grade"], row["seal"]) for row in parse_ledger(ledger)}
    assert read == {"K-01": ("fracture", "Return the error (small)"), "K-02": ("hairline", "")}, (
        f"a short row is padded, not dropped: {read}"
    )


LEDGER_GRADES_WITH_NOTES = """| ID | Crack | Evidence | Grade | Seal |
|---|---|---|---|---|
| K-01 | Admin route skips auth | api/admin.py:12 | Break - any user can delete | Add the guard (small) |
| K-02 | Export skips the role check | api/export.py:8 | **Break** — confirmed | Check the role (small) |
| K-03 | A label is misspelt | ui/label.tsx:3 | hairline - cosmetic | Fix the label (small) |
| K-04 | Upload trusts its size header | api/upload.py:40 | Break. | Measure it (small) |
| K-05 | Reset link never expires | api/reset.py:9 | __Break__ | Expire it (small) |
| K-06 | Retry loop never ends | jobs/retry.py:7 | Break(likely) | Cap it (small) |
| K-07 | A log line repeats on every call | api/log.py:3 | Hairline: cosmetic | Quiet it (small) |
| K-08 | A cache key ignores the user | api/cache.py:5 | hairline | Break: key it by user (small) |
"""


def test_a_grade_with_a_note_or_dressed_up_keeps_its_grade() -> None:
    """Review of #802: a grade cell with a note outside brackets lost its grade (medium where main had high), and
    ``Break.``, ``__Break__`` and ``Break(likely)`` were medium. A cell starting with a grade word and a note after a
    dash, colon or comma is a grade, in reach of the grade column only, so a seal starting "Break:" never is."""
    severity = {lead.title: lead.severity for lead in crack_leads("acme/app", "", "job-1", LEDGER_GRADES_WITH_NOTES)}
    assert severity == {
        "Admin route skips auth": "high",
        "Export skips the role check": "high",
        "A label is misspelt": "low",
        "Upload trusts its size header": "high",
        "Reset link never expires": "high",
        "Retry loop never ends": "high",
        "A log line repeats on every call": "low",
        "A cache key ignores the user": "low",
    }, f"a grade with a note after it, bold or with a stop keeps its grade: {severity}"
    rows = {row["id"]: row for row in parse_ledger(LEDGER_GRADES_WITH_NOTES)}
    assert rows["K-08"]["seal"] == "Break: key it by user (small)", rows["K-08"]


@pytest.mark.parametrize(
    ("cell", "severity"),
    [
        ("Break because any user can delete", "high"),
        ("Break (P1) - any user can delete", "high"),
        ("Break high", "high"),
        ("Break / data loss", "high"),
        ("Break (confirmed) by a test", "high"),
        ("Break (likely), see note", "high"),
        ("Hairline (cosmetic) only", "low"),
        ("`break`", "high"),
        ("**`Break`**", "high"),
        ("`Hairline`", "low"),
        ("****Break", "high"),
        ("Breaking change", "medium"),
        ("Breakdown: see logs", "medium"),
        ("Break-glass only", "medium"),
        ("hairline-crack", "medium"),
        ("Break_glass", "medium"),
        ("Break2", "medium"),
        ("break_on_error", "medium"),
        ("hairline_crack", "medium"),
        ("Break-1", "medium"),
        ("Break-", "high"),
        ("Break\u2011glass only", "medium"),
        ("Break\u2010glass", "medium"),
        ("__Break__x", "medium"),
        ("`break;` missing", "medium"),
        ("`break;` hairline", "medium"),
    ],
)
def test_a_grade_cell_that_starts_with_a_grade_keeps_it_whatever_note_follows(cell: str, severity: str) -> None:
    """Review of #802: a note not introduced by a dash, colon or comma made a high row medium where main read it high.
    The grade column's cell gives the grade word it starts with, as main reads it; a word that only begins with one
    (Breaking, Breakdown, Break-glass) gives none."""
    ledger = f"""| ID | Crack | Evidence | Grade | Seal |
|---|---|---|---|---|
| K-01 | Admin route skips auth | api/admin.py:12 | {cell} | Add the guard (small) |
"""
    (lead,) = crack_leads("acme/app", "", "job-1", ledger)
    assert lead.severity == severity, f"a grade cell {cell!r} grades the crack {severity}, not {lead.severity}"
    assert lead.data["seal"] == "Add the guard (small)", lead.data


def test_a_seal_starting_like_a_grade_never_becomes_the_grade() -> None:
    """A grade with a note is looked for only where the grade column can be, leaving the seal its cell; where two
    cells could be it, the grade column's own is the grade."""
    ledger = """| ID | Crack | Evidence | Grade | Seal |
|---|---|---|---|---|
| K-01 | A cache key ignores the user | api/cache.py:5 | maybe | Break: key it by user (small) |
| K-02 | Admin route skips auth | api/admin.py:12 | Break - any user | Break: add the guard (small) | a note |
| K-03 | A cache key ignores the role | api/cache.py:9 | maybe | Break: key it by role (small) | a note |
| K-04 | A cache key ignores the tenant | api/cache.py:14 |  | Break: key it by tenant (small) | a note |
| K-05 | A cache key ignores the locale | api/cache.py:20 | High | Hairline: key it by locale (large) | checked on staging |
"""
    read = {row["id"]: (row["grade"], row["seal"]) for row in parse_ledger(ledger)}
    assert read == {
        "K-01": ("", "Break: key it by user (small)"),
        "K-02": ("Break - any user", "Break: add the guard (small)"),
        "K-03": ("", "Break: key it by role (small)"),
        "K-04": ("", "Break: key it by tenant (small)"),
        "K-05": ("", "Hairline: key it by locale (large)"),
    }, f"the seal keeps its cell, a cell past it is ignored, and only the grade column gives the grade: {read}"
    graded = {lead.title: (lead.severity, lead.effort) for lead in crack_leads("acme/app", "", "job-1", ledger)}
    assert graded == {
        "A cache key ignores the user": ("medium", "small"),
        "Admin route skips auth": ("high", "small"),
        "A cache key ignores the role": ("medium", "small"),
        "A cache key ignores the tenant": ("medium", "small"),
        "A cache key ignores the locale": ("medium", "large"),
    }, f"graded by the grade column alone, sized by the seal: {graded}"


def test_a_pipe_outside_a_code_span_joins_the_evidence_back_together() -> None:
    """The cells left over between the crack and the grade are the evidence a pipe split: they are joined back,
    pipe and all, so its path is still found."""
    ledger = """| ID | Crack | Evidence | Grade | Seal |
|---|---|---|---|---|
| K-01 | Root shell visible | ps aux | grep sshd at deploy/run.sh:4 | break | Drop it (small) |
"""
    (row,) = parse_ledger(ledger)
    assert (row["crack"], row["evidence"]) == ("Root shell visible", "ps aux | grep sshd at deploy/run.sh:4"), row
    (lead,) = crack_leads("acme/app", "", "job-1", ledger)
    assert (lead.severity, lead.paths) == ("high", ("deploy/run.sh",)), (lead.severity, lead.paths)


def test_a_fragment_a_pipe_pushes_into_the_grade_column_never_outranks_the_grade_cell() -> None:
    """With more cells than columns, what stands in the grade column may be the evidence a pipe split, though it
    starts with a grade word ("break at run.sh:5"): the one cell that is a grade alone is the grade."""
    ledger = """| ID | Crack | Evidence | Grade | Seal |
|---|---|---|---|---|
| K-01 | Loop never stops | while x | break at run.sh:5 | hairline | Add an exit (small) |
"""
    (row,) = parse_ledger(ledger)
    assert (row["evidence"], row["grade"]) == ("while x | break at run.sh:5", "hairline"), (
        f"the evidence's fragment rejoins the evidence and the grade cell is the grade: {row}"
    )


def test_a_backtick_nothing_closes_joins_no_cells() -> None:
    """A stray backtick opens a code span that never closes: its cell is left as it is, never joined to the next
    one, and never across a grade to a backtick in the seal."""
    ledger = """| ID | Crack | Evidence | Grade | Seal |
|---|---|---|---|---|
| K-01 | The ` key is unquoted | cfg/app.py:3 | break | Quote the ` key (small) |
| K-02 | The ` name is unquoted | cfg/app.py:9 | hairline | Quote it (small) |
"""
    read = {row["id"]: (row["crack"], row["evidence"], row["grade"]) for row in parse_ledger(ledger)}
    assert read == {
        "K-01": ("The ` key is unquoted", "cfg/app.py:3", "break"),
        "K-02": ("The ` name is unquoted", "cfg/app.py:9", "hairline"),
    }, read


@pytest.mark.parametrize(
    "separator", [" -", ":", ",", " \u2013", " \u2014"], ids=["hyphen", "colon", "comma", "en-dash", "em-dash"]
)
def test_a_code_span_is_never_joined_across_a_grade_with_a_note(separator: str) -> None:
    """A stray backtick in the evidence would pair with the first backtick of a code span in the grade cell and join
    them across the cell boundary; a grade cell with a note after it stops the join as a bare grade does, whichever
    mark introduces the note, and its own code span, pipe and all, is put back together. The plain split cannot
    stand in here: its grade cell is cut inside that span."""
    ledger = f"""| ID | Crack | Evidence | Grade | Seal |
|---|---|---|---|---|
| K-01 | The key is unquoted | the ` key at cfg/app.py:3 | Hairline{separator} cosmetic, see `a | b` | Quote the ` key (small) |
"""
    (row,) = parse_ledger(ledger)
    assert (row["evidence"], row["grade"], row["seal"]) == (
        "the ` key at cfg/app.py:3",
        f"Hairline{separator} cosmetic, see `a | b`",
        "Quote the ` key (small)",
    ), f"the grade cell keeps the evidence and the seal apart and its code span whole: {row}"
    (lead,) = crack_leads("acme/app", "", "job-1", ledger)
    assert lead.severity == "low", f"the grade with a note after {separator!r} grades it: {lead.severity}"


@pytest.mark.parametrize(
    ("row", "severity"),
    [
        (
            "| K-01 | Switch falls through | app.js:40 case 'a' | `break;` missing | Fracture - wrong branch | Add it (small) |",
            "medium",
        ),
        (
            "| K-01 | Retry loop never stops | worker.py:88 retries | break_on_error is never read | Fracture - retries "
            "forever | Read the flag (small) |",
            "medium",
        ),
        ("| K-01 | Loop spins | a.py:3 | break2 never set | Hairline - cosmetic log | Set it (small) |", "medium"),
        (
            "| K-01 | Switch falls through | app.js:40 case 'a' | ``break;`` missing | Fracture - wrong branch "
            "| Add it (small) |",
            "medium",
        ),
    ],
    ids=["code-span", "identifier", "word-and-digit", "double-backtick-span"],
)
def test_code_or_an_identifier_a_pipe_pushes_into_the_grade_column_is_no_grade(row: str, severity: str) -> None:
    """Review of #802: a bare pipe in the evidence pushes its next words into the grade column. A code span or an
    identifier that only begins with a grade word (`` `break;` ``, ``break_on_error``, ``break2``) read as that
    grade, higher than main reads the row."""
    (lead,) = crack_leads(
        "acme/app", "", "job-1", f"| ID | Crack | Evidence | Grade | Seal |\n|---|---|---|---|---|\n{row}\n"
    )
    assert lead.severity == severity, f"code pushed into the grade column is no grade: {lead.severity}, {lead.data}"


@pytest.mark.parametrize(
    ("row", "severity"),
    [
        pytest.param(
            "| K-01 | The lint misses labelled jumps | lint.sh:5 grep -nE 'continue|break' src/ "
            "| Hairline - labels are rare | Match labels (small) |",
            "medium",
            id="regex-alternation",
        ),
        pytest.param(
            '| K-01 | The scan misses returns | scan.sh:9 rg "return|break" | Hairline - noise only | Add the case (small) |',
            "medium",
            id="regex-alternation-double-quoted",
        ),
        pytest.param(
            '| K-01 | The loop stops at the first blank line | sync.sh:22 [ -n "$l" ] || break '
            "| Fracture - later lines are never synced | Use continue (small) |",
            "medium",
            id="or-break",
        ),
        pytest.param(
            "| K-01 | The handler never resumes | worker.py:88 on error | break, then nothing restarts it "
            "| Fracture - jobs pile up | Restart it (small) |",
            "medium",
            id="prose-comma",
        ),
        pytest.param(
            "| K-01 | The flag is lost | io.c:40 mode = FLAG_A | BREAK; | Fracture - mode is wrong | Keep the flag (small) |",
            "medium",
            id="c-bitwise-or",
        ),
        pytest.param(
            "| K-01 | Switch falls through | app.js:40 case a | break; missing | Fracture - wrong branch | Add it (small) |",
            "medium",
            id="unquoted-break-semicolon",
        ),
        # Accepted: five cells, the seal missing; GitHub shows "break; missing" in the grade column, and refusing it
        # would cost plain rows whose seal starts with a grade word.
        pytest.param(
            "| K-01 | Switch falls through | app.js:40 case a | break; missing | Fracture |",
            "high",
            id="five-cells-seal-missing",
        ),
        pytest.param(
            "| K-01 | Admin route skips auth | api/admin.py:12 | Break. | Break up the handler (small) |",
            "high",
            id="five-cells-seal-starts-with-a-grade",
        ),
        pytest.param(
            "| K-01 | Loop never exits | break | Hairline - log only | Add exit (small) | |",
            "low",
            id="extra-empty-cell",
        ),
        pytest.param(
            "| K-01 | Loop never exits | break | cat x | Hairline - log only | Add exit (small) |",
            "medium",
            id="lone-grade-left-of-the-grade-column",
        ),
        pytest.param(
            "| K-01 | Loop never exits | a.py:3 | Severe | Break (small) |", "medium", id="lone-seal-beside-no-grade"
        ),
        pytest.param(
            "| K-01 | Loop never exits | break | missing | Add exit (small) |",
            "medium",
            id="lone-evidence-beside-no-grade",
        ),
        pytest.param(
            "| K-01 | Output unchecked | run.sh:5 | Break. | Pipe a | b (large) |", "high", id="seal-pipe-break-dot"
        ),
        pytest.param(
            "| K-01 | Admin route skips auth | api/admin.py:12 | Break! | Add the guard (small) | note |",
            "high",
            id="extra-cell-break-bang",
        ),
        # Below main, the true grade: `|| break` is an operand, and the lone Hairline after it is the grade.
        pytest.param(
            '| K-01 | The loop stops early | sync.sh:22 [ -n "$l" ] || break | Hairline | Use continue (small) |',
            "low",
            id="or-break-then-the-grade",
        ),
    ],
)
def test_text_a_pipe_pushes_into_the_grade_column_never_reads_as_a_grade(row: str, severity: str) -> None:
    """Review of #802: a bare pipe in the evidence pushes code or prose into the grade column (``grep -nE
    'continue|break'``, ``[ -n "$l" ] || break``, ``FLAG_A | BREAK;``), and a cell elsewhere that is only a grade word
    outranked the grade column in a longer row or one whose grade column holds none. Such text gives a grade only as
    a word on its own, as main reads it; a lone grade left of the grade column or after a `||` is another column's."""
    (lead,) = crack_leads(
        "acme/app", "", "job-1", f"| ID | Crack | Evidence | Grade | Seal |\n|---|---|---|---|---|\n{row}\n"
    )
    assert lead.severity == severity, (
        f"pushed text is no grade: {lead.severity}, grade {lead.data['grade']!r}, evidence {lead.data['evidence']!r}, "
        f"seal {lead.data['seal']!r}"
    )


def test_a_cell_that_is_only_a_grade_word_never_outranks_the_grade_column() -> None:
    """Review of #802: in a row with a cell for every column, a cell elsewhere that is only a grade word (evidence
    ``break``, a seal ``Break (small)``) was taken for the grade over the grade column's own, noted grade."""
    ledger = """| ID | Crack | Evidence | Grade | Seal |
|---|---|---|---|---|
| K-01 | Loop never exits | break | Hairline - log only | Add exit (small) |
| K-02 | The switch falls through | break (missing) | Fracture - wrong branch | Add it (small) |
| K-03 | Typo in log | log.py:3 | Hairline - cosmetic | Break (small) |
"""
    read = {
        lead.title: (lead.severity, lead.data["evidence"], lead.data["seal"])
        for lead in crack_leads("acme/app", "", "job-1", ledger)
    }
    assert read == {
        "Loop never exits": ("low", "break", "Add exit (small)"),
        "The switch falls through": ("medium", "break (missing)", "Add it (small)"),
        "Typo in log": ("low", "log.py:3", "Break (small)"),
    }, f"the grade column's grade, each cell its own words: {read}"


def test_an_ungraded_row_keeps_the_code_spans_a_pipe_split() -> None:
    """Review of #802: the plain split stands in only when it gives a grade; an ungraded row keeps the code-span
    repair, so its title is whole and its seal keeps its size."""
    ledger = """| ID | Crack | Evidence | Grade | Seal |
|---|---|---|---|---|
| K-01 | The `a | b` default grants admin | api/auth.ts:41 | High | Fix it (small) |
| K-02 | Admin route skips auth | api/admin.py:12 | High | Run `make a | tee log` (large) |
| K-03 | The `role || 'admin'` default grants admin | api/auth.ts:41 | P1 | Fix it (large) |
"""
    read = sorted((lead.title, lead.effort) for lead in crack_leads("acme/app", "", "job-1", ledger))
    assert read == [
        ("Admin route skips auth", "large"),
        ("The a | b default grants admin", "small"),
        ("The role || 'admin' default grants admin", "large"),
    ], f"each title whole and each seal's size kept: {read}"


def test_stray_backticks_never_cost_a_grade_the_plain_split_reads() -> None:
    """Review of #802: a backtick alone in the evidence and another in the seal (or the crack) were joined as one code
    span across the grade cell, so a row main grades high came out medium with its seal or its path swallowed. Where
    the joined row has no grade, the plain split's stands, if its own cell opens no code span."""
    ledger = """| ID | Crack | Evidence | Grade | Seal |
|---|---|---|---|---|
| K-01 | The key is unquoted | the ` key at cfg/app.py:3 | Break high | Quote the ` key (small) |
| K-02 | Unclosed ` in the template | the ` at tpl.html:3 | Break - throws on render | Close it (small) |
"""
    read = {row["id"]: (row["evidence"], row["grade"], row["seal"]) for row in parse_ledger(ledger)}
    assert read == {
        "K-01": ("the ` key at cfg/app.py:3", "Break high", "Quote the ` key (small)"),
        "K-02": ("the ` at tpl.html:3", "Break - throws on render", "Close it (small)"),
    }, f"each cell keeps its words and the grade its cell: {read}"
    graded = {lead.title: (lead.severity, lead.paths) for lead in crack_leads("acme/app", "", "job-1", ledger)}
    assert graded == {
        "The key is unquoted": ("high", ("cfg/app.py",)),
        "Unclosed in the template": ("high", ("tpl.html",)),
    }, f"graded high as main grades them, with their paths: {graded}"


def test_a_row_ending_in_an_escaped_pipe_keeps_its_last_cell() -> None:
    ledger = """| ID | Crack | Evidence | Grade | Seal |
|---|---|---|---|---|
| K-01 | Logs are lost | run.sh:9 | hairline | Pipe them into tee \\|
"""
    (row,) = parse_ledger(ledger)
    assert row["seal"] == "Pipe them into tee |", f"an escaped pipe is the cell's own: {row}"


def test_a_row_with_two_cells_reading_as_a_grade_is_read_as_github_reads_it() -> None:
    """Which cell is the grade is told only when one cell alone reads as one; a crack that is a grade word is not,
    whether the grade column holds a grade or not."""
    ledger = """| ID | Crack | Evidence | Grade | Seal |
|---|---|---|---|---|
| K-01 | Fracture | api/x.py:1 | hairline | Fix (small) |
| K-02 | Hairline | api/y.py:2 | maybe | fracture |
| K-03 | A crack | ps aux | grep x | hairline | fracture | Fix (small) |
"""
    read = {row["id"]: (row["crack"], row["grade"], row["seal"]) for row in parse_ledger(ledger)}
    assert read == {
        "K-01": ("Fracture", "hairline", "Fix (small)"),
        "K-02": ("Hairline", "", "fracture"),
        "K-03": ("A crack", "", "hairline"),
    }, f"two cells reading as a grade: the row as GitHub reads it, its crack kept: {read}"


def test_a_header_in_bold_is_still_the_ledger_s_header() -> None:
    ledger = """| ID | **Crack** | Evidence | **Grade** | __Seal__ |
|---|---|---|---|---|
| K-01 | A failed upload is reported as saved | api/upload.py:40 | fracture | Return the error (small) |
"""
    assert [(r["crack"], r["grade"], r["seal"]) for r in parse_ledger(ledger)] == [
        ("A failed upload is reported as saved", "fracture", "Return the error (small)")
    ], "a bold header names the same columns"


def test_a_row_closed_with_two_pipes_is_read_as_github_reads_it() -> None:
    """GitHub leaves out an empty cell past the last column: a row ending in || is an ordinary row."""
    rows = parse_ledger(
        "| ID | Crack | Evidence | Grade | Seal |\n|---|---|---|---|---|\n"
        "| K-01 | README names a missing flag | README.md:12 | hairline | Drop it (small) ||\n"
    )
    assert [(row["grade"], row["seal"]) for row in rows] == [("hairline", "Drop it (small)")], (
        f"a row closed with || is read like any other: {rows}"
    )


def test_the_kintsugi_agent_is_told_to_escape_a_pipe_inside_a_cell() -> None:
    from embry0.workflows.issue_to_pr.specialist_agents import KINTSUGI_SYSTEM_PROMPT

    told = (
        "write every pipe as `\\|`" in KINTSUGI_SYSTEM_PROMPT and "a bare pipe ends the cell" in KINTSUGI_SYSTEM_PROMPT
    )
    assert told, "the kintsugi prompt asks for every pipe inside a ledger cell to be written as a backslash-pipe"


def test_markdown_escapes_read_as_github_renders_them_outside_code_spans_only() -> None:
    r"""A model escapes Markdown in a cell (``my\_mod.py``): the path is ``my_mod.py``, not ``_mod.py``. Inside a
    code span a backslash is itself."""
    ledger = r"""| ID | Crack | Evidence | Grade | Seal |
|---|---|---|---|---|
| K-01 | A helper swallows errors | my\_mod.py:7 catches \*every\* error; `re.split("a\_b")` | fracture | Re-raise (small) |
"""
    (row,) = parse_ledger(ledger)
    assert row["evidence"] == r'my_mod.py:7 catches *every* error; `re.split("a\_b")`', (
        f"backslash escapes are read outside code spans and kept inside them: {row['evidence']!r}"
    )
    (lead,) = crack_leads("acme/app", "", "job-1", ledger)
    assert lead.paths == ("my_mod.py",), f"the escaped underscore is part of the path: {lead.paths}"


def test_cracks_become_leads_graded_by_severity_sized_by_their_seal_and_placed_by_their_files() -> None:
    leads = crack_leads("acme/app", "Leads", "job-1", LEDGER)
    assert [(lead.severity, lead.effort) for lead in leads] == [
        ("high", "small"),
        ("medium", "medium"),
        ("low", "small"),
    ]
    worst = leads[0]
    assert worst.kind == "crack" and worst.title == "A hardcoded service key is committed"
    assert worst.paths == ("lib/probe.mjs", "_old/probe.mjs")
    assert "Grade: break" in worst.details and "Found by scout job job-1." in worst.details
    assert worst.data["grade"] == "break" and worst.data["job_id"] == "job-1"
    again = crack_leads("acme/app", "Leads", "job-2", LEDGER)[0]
    assert again.id == worst.id, "the same crack found again is the same lead"
    assert crack_leads("acme/app", "Infra", "job-2", LEDGER)[0].id != worst.id, "another area is another lead"


def test_a_crack_s_files_are_paths_and_names_not_the_code_its_evidence_quotes() -> None:
    from embry0.services.scout import _paths

    evidence = "`server.mjs:243` logs inside the map (`console.log`), `userInfo.name` reaches `lib/auth.mjs:5`"
    assert _paths(evidence) == ("server.mjs", "lib/auth.mjs")


@pytest.mark.parametrize("report", [WEED_HEADINGS, WEED_BULLETS])
def test_a_weed_card_becomes_one_small_low_lead_with_its_checked_diff(report: str) -> None:
    (lead,) = weed_leads("acme/app", "", "job-3", report)
    assert lead.kind == "weed" and lead.severity == "low" and lead.effort == "small"
    assert lead.title.startswith("Weed: ") and "nothing" in lead.title
    assert lead.paths and lead.paths[0].startswith("lib/")
    assert lead.data["pull"].startswith("diff --git a/lib/")
    assert "Proof:" in lead.details and "Found by scout job job-3." in lead.details


def test_no_weed_is_no_lead() -> None:
    assert parse_weed("no weeds found: looked in lib/ and scripts/") is None
    assert weed_leads("acme/app", "", "job-4", "no weeds found") == []
    assert weed_leads("acme/app", "", "job-4", None) == []


# ---- where a crack's evidence points ----


def test_a_crack_keeps_each_line_and_file_its_evidence_cites() -> None:
    ledger = """| ID | Crack | Evidence | Grade | Seal |
|---|---|---|---|---|
| K-01 | Titles reach a shell | `server.mjs:1031-33`, `:1133`; `lib/a.py:40, 52-58`; see README.md | break | Pass argv (small) |
"""
    (lead,) = crack_leads("acme/app", "", "job-1", ledger)
    assert lead.data.get("places") == [
        ["server.mjs", 1031, 1033],
        ["server.mjs", 1133, 1133],
        ["lib/a.py", 40, 40],
        ["lib/a.py", 52, 58],
        ["README.md", None, None],
    ], "a range written 1031-33 ends at 1033, a bare :1133 is the file just named, a file named with no line is whole"


# ---- the loop ----


class FakeRuns:
    def __init__(self) -> None:
        self.rows: list[dict[str, Any]] = []

    async def record(self, *, job_id: str, repo: str, area: str, template: str, now: datetime) -> None:
        self.rows.append({"job_id": job_id, "repo": repo, "area": area, "template": template, "dispatched_at": now})

    async def last_dispatched(self) -> dict[tuple[str, str, str], datetime]:
        out: dict[tuple[str, str, str], datetime] = {}
        for r in self.rows:
            key = (r["repo"].lower(), r["area"], r["template"])
            out[key] = max(out.get(key, r["dispatched_at"]), r["dispatched_at"])
        return out

    async def dispatched_since(self, since: datetime) -> int:
        return sum(1 for r in self.rows if r["dispatched_at"] >= since)

    async def unharvested(self) -> list[dict[str, Any]]:
        return [r for r in self.rows if "harvested" not in r]

    async def harvested(self, job_id: str, *, leads: int, now: datetime) -> None:
        next(r for r in self.rows if r["job_id"] == job_id)["harvested"] = leads


class FakeJobs:
    def __init__(self) -> None:
        self.rows: dict[str, dict[str, Any]] = {}

    async def create(self, **kwargs: Any) -> str:
        job_id = f"job-{len(self.rows) + 1}"
        self.rows[job_id] = {"created_with": kwargs, "status": "pending"}
        return job_id

    async def update(self, job_id: str, **kwargs: Any) -> None:
        self.rows[job_id].update(kwargs)

    async def get(self, job_id: str) -> dict[str, Any] | None:
        return self.rows.get(job_id)


async def _stored(store: Any, lead_id: str) -> dict[str, Any]:
    """A lead the test stored, read back; it must be there."""
    row = await store.get(lead_id)
    assert row is not None, f"lead {lead_id} is stored"
    return dict(row)


class FakeLeads:
    """The leads store as the scout uses it: what it added, and what it saw again."""

    def __init__(self) -> None:
        self.stored: list[tuple[list[Any], dict[str, str | None] | None]] = []
        self.seen: list[list[str]] = []

    async def expire(
        self, *, before: Mapping[str, datetime], now: datetime, templates: Collection[str]
    ) -> list[dict[str, Any]]:
        """The in-memory store expires nothing; the expiry's own tests run on the database."""
        return []

    async def scout_leads(self, repo: str, kind: str, template: str, anchors: Any) -> list[dict[str, Any]]:
        added = [lead for batch, _ in self.stored for lead in batch]
        return [
            {
                "id": lead.id,
                "kind": lead.kind,
                "title": lead.title,
                "severity": lead.severity,
                "first_seen": T0,
                "places": lead.data.get("places"),
                "fingerprint": lead.data.get("fingerprint"),
                "job_id": lead.data.get("job_id"),
                "decided": False,
            }
            for lead in added
            if lead.repo == repo and lead.kind == kind and lead.data.get("template") == template
        ]

    async def annotate(self, patches: Any) -> None:
        return None

    async def add(self, leads: Any, *, now: datetime, areas: dict[str, str | None] | None = None) -> int:
        self.stored.append((list(leads), areas))
        return len(leads)

    async def seen_again(self, ids: Any, *, now: datetime) -> None:
        self.seen.append(list(ids))


class Models:
    """``background_models`` as a test hands it to the loop: one model, or one per repository; ``set`` replaces it."""

    def __init__(self, model: str | dict[str, str]) -> None:
        self.set(model)
        self.reads = 0

    def set(self, model: str | dict[str, str]) -> None:
        self.current = model

    async def __call__(self) -> Any:
        self.reads += 1
        current = self.current
        return lambda repo: current.get(repo or "", "") if isinstance(current, dict) else current


class Policy:
    """What a tick reads, as a test hands it to the loop: the ``scout`` section of one snapshot, read per
    repository, and ``models``. ``set`` replaces the deployment's values before the next tick; ``reads``
    counts the reads, one a tick."""

    def __init__(self, models: Models, **values: Any) -> None:
        self.models = models
        self.set(**values)
        self.reads = 0
        #: ``background.scout``: every repository enrolled, unless a test says otherwise.
        self.enrollment = scout_enrollment()

    def set(self, **values: Any) -> None:
        self.current = scout_read(ScoutSettings(**values))

    async def __call__(self) -> TickSettings:
        self.reads += 1
        return TickSettings(section=self.current, models=await self.models(), enrollment=self.enrollment)


def make_loop(
    *, repos: list[str], areas: dict[str, list[Area]] | None = None, refuse: Any = None, **settings: Any
) -> tuple[Any, FakeRuns, FakeJobs, FakeLeads, Any]:
    runs, jobs, leads = FakeRuns(), FakeJobs(), FakeLeads()
    submitted: list[tuple[str, Unit, str]] = []

    async def list_repos() -> list[str]:
        return repos

    async def areas_for(repo: str) -> list[Area]:
        return (areas or {}).get(repo, [])

    async def gate() -> Any:
        return refuse

    async def submit(job_id: str, unit: Unit, text: str) -> None:
        submitted.append((job_id, unit, text))

    loop = ScoutLoop(
        settings=Policy(Models(LOCAL), **settings),
        runs=runs,
        jobs=jobs,
        leads=leads,
        repos=list_repos,
        areas_for=areas_for,
        ask_gate=gate,
        submit=submit,
        clock=lambda: T0,
    )
    return loop, runs, jobs, leads, submitted


@pytest.mark.asyncio
async def test_a_tick_starts_jobs_pinned_to_the_local_model_up_to_the_in_flight_cap() -> None:
    loop, runs, jobs, _, submitted = make_loop(
        repos=["acme/a", "acme/b"], areas={"acme/b": [Area("Web", ("web/**",))]}, max_in_flight=3
    )
    started = await loop.dispatch()
    assert len(started) == 3 and len(submitted) == 3
    created = jobs.rows[started[0]]["created_with"]
    assert created["dispatched_by"] == ACTOR == dispatch_actors.SCOUT
    assert created["pipeline_config"]["agent_models_override"] == {"*": LOCAL}, "a pin, never a preference"
    assert created["pipeline_config"]["budget_overrun_mode"] == "hard"
    assert created["pipeline_template"] in ("garden", "kintsugi-trace")
    assert {r["repo"] for r in runs.rows} <= {"acme/a", "acme/b"}
    area_jobs = [jid for jid in started if jobs.rows[jid]["created_with"]["repo"] == "acme/b"]
    assert all(jobs.rows[jid]["area"] == "Web" and jobs.rows[jid]["job_kind"] == "analysis" for jid in area_jobs)
    assert await loop.dispatch() == [], "three are out: none more until one is harvested"


@pytest.mark.asyncio
async def test_a_removed_organization_s_repository_is_skipped_and_the_others_still_start() -> None:
    """#721: the job store refuses a job on a removed organization's repository; the scout logs it and goes on to the
    next unit, of another repository, instead of ending its pass there."""

    from embry0.storage.repositories.jobs import OrganizationRemoved

    loop, runs, jobs, _, submitted = make_loop(repos=["gone/a", "acme/b"], max_in_flight=4)
    create = jobs.create

    async def refusing(**kwargs: Any) -> str:
        if str(kwargs.get("repo", "")).startswith("gone/"):
            raise OrganizationRemoved("gone")
        return str(await create(**kwargs))

    jobs.create = refusing  # type: ignore[method-assign]
    with capture_logs() as logs:
        started = await loop.dispatch()
    assert started and {jobs.rows[j]["created_with"]["repo"] for j in started} == {"acme/b"}
    assert {r["repo"] for r in runs.rows} == {"acme/b"} and len(submitted) == len(started)
    skipped = [e for e in logs if e["event"] == "scout_skipped_organization_removed"]
    assert skipped and {e["repo"] for e in skipped} == {"gone/a"}


@pytest.mark.asyncio
async def test_a_refused_gate_starts_nothing_and_writes_no_row() -> None:
    loop, runs, jobs, _, submitted = make_loop(repos=["acme/a"], refuse=SimpleNamespace(message="rate limit"))
    assert await loop.dispatch() == []
    assert runs.rows == [] and jobs.rows == {} and submitted == []


@pytest.mark.asyncio
async def test_finished_jobs_are_harvested_once_into_leads_with_their_area() -> None:
    loop, runs, jobs, leads, _ = make_loop(repos=["acme/a"], max_in_flight=2)
    await runs.record(job_id="job-9", repo="acme/a", area="Leads", template="kintsugi-trace", now=T0)
    await runs.record(job_id="job-10", repo="acme/a", area="", template="garden", now=T0)
    await runs.record(job_id="job-11", repo="acme/a", area="", template="garden", now=T0)
    jobs.rows["job-9"] = {"status": "completed", "result_summary": LEDGER}
    jobs.rows["job-10"] = {"status": "failed", "result_summary": WEED_HEADINGS}
    jobs.rows["job-11"] = {"status": "running"}

    assert await loop.harvest() == 3
    ((stored, areas),) = leads.stored
    assert areas is not None, "each lead's area is passed"
    assert [lead.kind for lead in stored] == ["crack"] * 3 and set(areas.values()) == {"Leads"}
    assert [r.get("harvested") for r in runs.rows] == [3, 0, None], "a failed job yields nothing; a running one waits"
    assert await loop.harvest() == 0 and len(leads.stored) == 1, "a harvested job is never read again"


@pytest.mark.asyncio
async def test_a_job_s_leads_are_capped_the_worst_first() -> None:
    loop, runs, jobs, leads, _ = make_loop(repos=["acme/a"], max_leads_per_job=1)
    await runs.record(job_id="job-1", repo="acme/a", area="", template="kintsugi-trace", now=T0)
    jobs.rows["job-1"] = {"status": "completed", "result_summary": LEDGER}
    assert await loop.harvest() == 1
    assert leads.stored[0][0][0].severity == "high"


@pytest.mark.asyncio
async def test_without_a_model_the_loop_harvests_but_starts_nothing() -> None:
    loop, runs, jobs, _, submitted = make_loop(repos=["acme/a"])
    loop.settings.models.set("")
    assert await loop.tick() == {"harvested_leads": 0, "started": []}
    assert submitted == []


# ---- the policy, read from the settings document's scout section every tick ----


@pytest.mark.asyncio
async def test_a_tick_reads_the_section_once_and_the_next_tick_reads_it_again() -> None:
    loop, _, jobs, _, _ = make_loop(repos=["acme/a"], templates=("garden",), max_in_flight=1)
    policy = loop.settings
    first = await loop.tick()
    assert policy.reads == 1, "harvest and dispatch read one snapshot of the section per tick"
    assert [jobs.rows[j]["created_with"]["pipeline_template"] for j in first["started"]] == ["garden"]

    policy.set(templates=("kintsugi-trace",), max_in_flight=2)
    second = await loop.tick()
    assert policy.reads == 2, "the next tick reads the section again"
    assert [jobs.rows[j]["created_with"]["pipeline_template"] for j in second["started"]] == ["kintsugi-trace"], (
        "the next tick runs the templates and the in-flight cap the section holds now, with no restart"
    )


@pytest.mark.asyncio
async def test_a_job_s_hard_cap_is_the_section_s_job_budget() -> None:
    loop, _, jobs, _, _ = make_loop(repos=["acme/a"], job_budget_usd=0.25, max_in_flight=1)
    (job_id,) = await loop.dispatch()
    config = jobs.rows[job_id]["created_with"]["pipeline_config"]
    assert (config["max_budget_usd"], config["budget_overrun_mode"]) == (0.25, "hard"), (
        "each scouting job's hard cap is scout.job_budget_usd, not a literal"
    )


@pytest.mark.asyncio
async def test_the_daily_cap_counts_the_jobs_started_in_the_last_24_hours() -> None:
    loop, runs, _, _, _ = make_loop(repos=["acme/a", "acme/b", "acme/c"], max_in_flight=5, max_jobs_per_day=2)
    for job_id, hours_ago in (("old", 25), ("recent", 3)):
        await runs.record(job_id=job_id, repo="acme/z", area="", template="garden", now=T0 - timedelta(hours=hours_ago))
        await runs.harvested(job_id, leads=0, now=T0)
    assert len(await loop.dispatch()) == 1, "one started 3 hours ago, so one more fits under 2 a day"
    assert await loop.dispatch() == [], "two in the last 24 hours: none more, though the in-flight cap has room"
    loop.settings.set(max_in_flight=5, max_jobs_per_day=None)
    assert len(await loop.dispatch()) == 4, "no daily cap: only the in-flight cap holds it, five out with one out"


@pytest.mark.asyncio
async def test_with_none_in_flight_allowed_the_loop_still_harvests_and_starts_again_when_raised() -> None:
    loop, runs, jobs, leads, submitted = make_loop(repos=["acme/a"], max_in_flight=0)
    await runs.record(job_id="job-1", repo="acme/a", area="", template="kintsugi-trace", now=T0)
    jobs.rows["job-1"] = {"status": "completed", "result_summary": LEDGER}
    assert await loop.tick() == {"harvested_leads": 3, "started": []}, "0 in flight starts none, and still harvests"
    assert submitted == []
    loop.settings.set(max_in_flight=1)
    assert len((await loop.tick())["started"]) == 1, "raised in the section: the same loop starts on its next tick"


# ---- where the leads go ----


def test_only_a_break_reaches_the_chat_the_rest_stay_on_the_page() -> None:
    from embry0.services.proposal_briefs import held
    from embry0.services.proposals import lead_proposal
    from embry0.settings.sections.leads import LeadsSettings

    def proposal(kind: str, severity: str) -> Any:
        return lead_proposal(
            {"id": f"{kind}:1", "kind": kind, "repo": "acme/a", "title": "t", "first_seen": T0, "severity": severity}
        )

    policy = LeadsSettings()
    assert held(proposal("crack", "high"), policy) is False
    assert held(proposal("crack", "medium"), policy) is True
    assert held(proposal("weed", "low"), policy) is True


def test_a_yes_on_a_crack_or_a_weed_starts_work_with_its_evidence() -> None:
    from embry0.services.leads.tasks import lead_task

    crack = lead_task(
        {
            "kind": "crack",
            "repo": "acme/a",
            "title": "Status filter matches one spelling",
            "details": "Grade: fracture",
            "area": "Leads",
            "data": {},
        }
    )
    assert crack.startswith("Mend a crack the scout found in acme/a") and "Grade: fracture" in crack
    assert "It is in the Leads area" in crack and "evidence still holds" in crack
    weed = lead_task(
        {
            "kind": "weed",
            "repo": "acme/a",
            "title": "Weed: a dead probe",
            "details": "",
            "data": {"pull": "diff --git a/x b/x"},
        }
    )
    assert "Pull a weed the scout found in acme/a: a dead probe" in weed and "```diff\ndiff --git a/x b/x\n```" in weed
    assert "Change no behavior" in weed


def test_the_world_map_knows_both_kinds() -> None:
    from embry0.services.lead_kinds import KINDS
    from embry0.services.leads import LEAD_KINDS

    assert {"crack", "weed"} <= set(LEAD_KINDS) and {"crack", "weed"} <= set(KINDS)


def test_the_scout_is_exempt_from_the_hourly_limit_its_in_flight_cap_is_its_brake() -> None:
    assert dispatch_actors.is_rate_limit_exempt(dispatch_actors.SCOUT)


# ---- expiry (#798) ----


@pytest.mark.requires_postgres
@pytest.mark.asyncio
async def test_a_scout_lead_nobody_answered_expires_after_its_severity_s_days_and_an_answered_one_never_does(
    db_with_migrations: Any,
) -> None:
    """#798: nothing closed a scout lead, so one nobody answered stayed open for ever. A low or medium one is offered
    21 days by default, a high or critical one 90."""
    from embry0.services.leads import Lead
    from embry0.storage.repositories.leads import LeadsRepository
    from embry0.storage.repositories.proposals import ProposalsRepository

    loop, runs, jobs, _, _ = make_loop(repos=["acme/a"])
    store, decisions = LeadsRepository(db_with_migrations), ProposalsRepository(db_with_migrations)
    clock = [T0]
    loop.leads, loop.clock = store, lambda: clock[0]
    await runs.record(job_id="job-1", repo="acme/a", area="", template="kintsugi-trace", now=T0)
    jobs.rows["job-1"] = {"status": "completed", "result_summary": LEDGER}
    assert await loop.harvest() == 3
    cracks = {row["title"]: row["id"] for row in await store.list(repo="acme/a", kind="crack")}
    high = cracks["A hardcoded service key is committed"]
    medium = cracks["Status filter matches one spelling only"]
    declined = cracks["README lists 11 of 41 files"]
    await decisions.record(
        proposal_id=declined, repo="acme/a", kind="crack", decision="decline", decided_by="github:al"
    )

    def other(kind: str, key: str, data: dict[str, Any], severity: str = "medium") -> Lead:
        return Lead(
            kind=kind,
            repo="acme/a",
            source_key=key,
            title=key,
            summary="s",
            details="d",
            action="a",
            severity=severity,
            data=data,
        )

    snoozed = other("crack", "::a crack someone put off", {"template": "kintsugi-trace"}, "low")
    map_weed = other("weed", "map:app:part-1", {"source": "map"}, "low")
    failing = other("ci", "check:build", {"check": "build"})
    await store.upsert([snoozed, map_weed, failing], now=T0)
    await decisions.record(
        proposal_id=snoozed.id,
        repo="acme/a",
        kind="crack",
        decision="snooze",
        decided_by="github:al",
        until=T0 + timedelta(days=60),
    )
    fresh = other("crack", "::a crack found later", {"template": "kintsugi-trace"})
    await store.upsert([fresh], now=T0 + timedelta(days=25))

    clock[0] = T0 + timedelta(days=30)
    await loop.tick()
    still_open = {row["id"] for row in await store.open_leads()}
    assert medium not in still_open, "a medium crack nobody answered for 30 days expires (21 days by default)"
    expired = await store.get(medium)
    assert expired is not None and (expired["state"], expired["gone_at"]) == ("expired", clock[0])
    assert high in still_open, "a high crack is offered 90 days by default, not 21"
    assert {declined, snoozed.id, fresh.id, map_weed.id, failing.id} <= still_open, (
        "a lead someone answered, one found 5 days ago, a map's weed and a finder's lead do not expire"
    )
    assert medium not in await decisions.decisions(), "an expiry is no decision: it never reads as a decline"
    assert [row["id"] for row in await store.list(repo="acme/a", state="expired")] == [medium]

    await runs.record(job_id="job-2", repo="acme/a", area="", template="kintsugi-trace", now=clock[0])
    jobs.rows["job-2"] = {"status": "completed", "result_summary": LEDGER}
    await loop.harvest()
    again = await store.get(medium)
    assert again is not None and (again["state"], again["last_seen"]) == ("expired", clock[0]), (
        "found again, an expired crack stays expired; only its last_seen moves"
    )

    clock[0] = T0 + timedelta(days=91)
    await loop.tick()
    assert (await _stored(store, high))["state"] == "expired", "after 90 days unanswered a high crack expires too"

    late_medium = other("crack", "::a medium crack found late", {"template": "kintsugi-trace"})
    late_low = other("crack", "::a low crack found late", {"template": "kintsugi-trace"}, "low")
    await store.upsert([late_medium, late_low], now=T0 + timedelta(days=100))
    clock[0] = T0 + timedelta(days=200)
    loop.settings.set(lead_expiry_days=None)
    assert await loop.expire() == 0, "with scout.lead_expiry_days null no lead expires"
    loop.settings.set(lead_expiry_days={"medium": None})
    assert await loop.expire() == 1, "a severity set to null never expires; the others keep their days"
    states = {lead.id: (await _stored(store, lead.id))["state"] for lead in (late_medium, late_low)}
    assert states == {late_medium.id: "open", late_low.id: "expired"}, states


@pytest.mark.requires_postgres
@pytest.mark.asyncio
async def test_an_expired_crack_found_again_graded_worse_is_offered_again_at_its_new_severity(
    db_with_migrations: Any,
) -> None:
    """Review of #805: a medium crack expired, then the same words came back graded break, and the lead was stored as
    high but kept expired, so nobody was asked about a break. Found again worse, it is offered as high, for a high
    lead's days from then: the expired lead reopened (the upsert, here) or a new lead (a store keyed by grade, #797),
    whichever the scout's store does. The upsert's own rule is pinned in tests/unit/storage."""
    from embry0.storage.repositories.leads import LeadsRepository

    loop, runs, jobs, _, _ = make_loop(repos=["acme/a"])
    store = LeadsRepository(db_with_migrations)
    clock = [T0]
    loop.leads, loop.clock = store, lambda: clock[0]
    await runs.record(job_id="job-1", repo="acme/a", area="", template="kintsugi-trace", now=T0)
    jobs.rows["job-1"] = {"status": "completed", "result_summary": LEDGER}
    await loop.harvest()
    medium = next(r["id"] for r in await store.list(repo="acme/a", kind="crack") if r["severity"] == "medium")
    clock[0] = T0 + timedelta(days=30)
    await loop.tick()
    assert (await _stored(store, medium))["state"] == "expired"

    clock[0] = T0 + timedelta(days=40)
    worse = LEDGER.replace("| fracture | Match both spellings", "| break | Match both spellings")
    await runs.record(job_id="job-2", repo="acme/a", area="", template="kintsugi-trace", now=clock[0])
    jobs.rows["job-2"] = {"status": "completed", "result_summary": worse}
    await loop.harvest()
    title = (await _stored(store, medium))["title"]
    offered = [p for p in await store.open_leads() if p["title"] == title and p["severity"] == "high"]
    assert len(offered) == 1, f"the same crack found again graded break is offered as high: {offered}"
    high = offered[0]["id"]

    clock[0] = T0 + timedelta(days=100)
    await loop.tick()
    assert (await _stored(store, high))["state"] == "open", (
        "its 90 days as a high lead count from when it was found again, not from when it was first seen"
    )
    clock[0] = T0 + timedelta(days=131)
    await loop.tick()
    assert (await _stored(store, high))["state"] == "expired", "after 90 days unanswered as a high lead it expires"


# ---- #899: commit-SHA gate & open-lead backlog cap ----


def test_due_skips_unit_when_head_sha_matches_last_scouted_sha() -> None:
    """#899: a unit whose repo HEAD SHA has not moved since its last non-failed scout run is skipped."""
    a, b, c = (Unit("acme/a", "", "garden"), Unit("acme/b", "", "garden"), Unit("acme/c", "", "garden"))
    old = T0 - timedelta(hours=30)
    last = {a.key: old, b.key: old, c.key: old}
    revisit = {u.repo: timedelta(hours=24) for u in (a, b, c)}
    got = due(
        [a, b, c],
        last,
        T0,
        revisit,
        head_shas={"acme/a": "sha-111", "acme/b": "sha-222"},
        last_shas={a.key: "sha-111", b.key: "sha-old", c.key: "sha-333"},
    )
    assert got == [b, c], f"acme/a unchanged (sha-111) must be skipped, acme/b moved and acme/c has unknown head: {got}"


@pytest.mark.asyncio
async def test_dispatch_skips_unchanged_commits_and_records_head_sha_on_start() -> None:
    """#899: ScoutLoop skips units at the same commit SHA, records scout_head_sha in pipeline_config,
    and re-dispatches when the commit moves or skip_unchanged_commits is False."""
    loop, runs, jobs, _, _ = make_loop(repos=["acme/a", "acme/b"], max_in_flight=4, templates=("garden",))
    shas = {"acme/a": "aaa111", "acme/b": "bbb222"}
    last_shas: dict[tuple[str, str, str], str] = {}

    async def head_sha_for(repo: str) -> str | None:
        return shas.get(repo)

    async def fake_last_shas() -> dict[tuple[str, str, str], str]:
        return dict(last_shas)

    runs.last_scouted_shas = fake_last_shas  # type: ignore[attr-defined]
    loop.head_sha_for = head_sha_for

    first = await loop.dispatch()
    assert len(first) == 2
    recorded = {
        jobs.rows[jid]["created_with"]["repo"]: jobs.rows[jid]["created_with"]["pipeline_config"].get("scout_head_sha")
        for jid in first
    }
    assert recorded == {"acme/a": "aaa111", "acme/b": "bbb222"}, (
        f"dispatched scouting jobs must record scout_head_sha in pipeline_config: {recorded}"
    )
    # Mark both harvested and simulate revisit_hours elapsed with acme/a unchanged and acme/b moved.
    for jid in first:
        await runs.harvested(jid, leads=0, now=T0)
        repo = jobs.rows[jid]["created_with"]["repo"]
        last_shas[(repo.lower(), "", "garden")] = shas[repo]
    # Before revisit_hours elapses, dispatch must NOT poll head_sha_for at all.
    head_calls = 0

    async def counting_head_sha_for(repo: str) -> str | None:
        nonlocal head_calls
        head_calls += 1
        return shas.get(repo)

    loop.head_sha_for = counting_head_sha_for
    loop.clock = lambda: T0 + timedelta(hours=1)
    assert await loop.dispatch() == []
    assert head_calls == 0, f"must not poll forge before revisit_hours elapses; got {head_calls} calls"

    shas["acme/b"] = "bbb333"
    loop.clock = lambda: T0 + timedelta(hours=48)

    second = await loop.dispatch()
    assert [jobs.rows[jid]["created_with"]["repo"] for jid in second] == ["acme/b"], (
        "unchanged acme/a must be skipped while moved acme/b is scouted again"
    )

    # Disabling skip_unchanged_commits allows re-scouting unchanged acme/a.
    loop.settings.set(max_in_flight=4, templates=("garden",), skip_unchanged_commits=False)
    third = await loop.dispatch()
    assert [jobs.rows[jid]["created_with"]["repo"] for jid in third] == ["acme/a"], (
        "skip_unchanged_commits=False must allow re-scouting unchanged commits"
    )


@pytest.mark.asyncio
async def test_dispatch_skips_repo_at_open_lead_backlog_cap() -> None:
    """#899: ScoutLoop pauses scouting for a repo once its unanswered open scout leads hit max_open_leads_per_repo."""
    loop, _, jobs, leads, _ = make_loop(
        repos=["acme/full", "acme/ok"],
        max_in_flight=4,
        templates=("garden",),
        max_open_leads_per_repo=5,
    )

    async def fake_open_counts(repos: list[str], *, templates: Collection[str]) -> dict[str, int]:
        return {"acme/full": 5, "acme/ok": 4}

    leads.open_scout_lead_counts = fake_open_counts  # type: ignore[attr-defined]
    started = await loop.dispatch()
    assert [jobs.rows[jid]["created_with"]["repo"] for jid in started] == ["acme/ok"], (
        "acme/full at backlog cap (5/5) must be skipped while acme/ok (4/5) still dispatches"
    )


@pytest.mark.asyncio
async def test_scout_head_reader_uses_etag_cache_and_fails_open() -> None:
    """#899: ScoutHeadReader caches (etag, sha) across GitHub 304 responses and returns None on error."""
    from embry0.services.scout import ScoutHeadReader

    calls: list[dict[str, Any]] = []

    class _FakeResp:
        def __init__(self, status_code: int, body: Any = None, headers: dict[str, str] | None = None) -> None:
            self.status_code = status_code
            self._body = body
            self.headers = headers or {}

        def json(self) -> Any:
            return self._body

    class _FakeClient:
        def __init__(self, responses: list[_FakeResp]) -> None:
            self._responses = list(responses)

        async def get(self, path: str, **kwargs: Any) -> _FakeResp:
            calls.append({"path": path, **kwargs})
            return self._responses.pop(0)

    client = _FakeClient(
        [
            _FakeResp(200, [{"sha": "deadbeef1234"}], {"ETag": '"etag-1"'}),
            _FakeResp(304, None, {}),
            _FakeResp(500, None, {}),
        ]
    )

    class _Orgs:
        async def get(self, owner: str) -> Any:
            if owner == "paused-org":
                return SimpleNamespace(owner=owner, forge="github", status="paused")
            return SimpleNamespace(owner=owner, forge="github", status="active")

    async def client_for(org: Any) -> Any:
        return client

    reader = ScoutHeadReader(organizations=_Orgs(), client_for=client_for)
    assert await reader("paused-org/app") is None, "paused orgs must never be polled in background"
    assert calls == []
    assert await reader("acme/app") == "deadbeef1234"
    assert await reader("acme/app") == "deadbeef1234", "304 must return cached SHA without re-reading body"
    assert calls[1].get("extra_headers") == {"If-None-Match": '"etag-1"'}
    assert await reader("acme/app") is None, "non-200/304 must fail open to None"


@pytest.mark.requires_postgres
@pytest.mark.asyncio
async def test_scout_runs_last_scouted_shas_and_open_lead_counts_postgres(db_with_migrations: Any) -> None:
    """#899: Postgres checks for ScoutRunsRepository.last_scouted_shas (ignores failed runs)
    and LeadsRepository.open_scout_lead_counts (counts only unanswered open scout leads)."""
    from embry0.services.leads import Lead
    from embry0.storage.repositories.jobs import JobsRepository
    from embry0.storage.repositories.leads import LeadsRepository
    from embry0.storage.repositories.scout import ScoutRunsRepository

    db = db_with_migrations
    jobs = JobsRepository(db)
    runs = ScoutRunsRepository(db)
    leads = LeadsRepository(db)

    ok_job = await jobs.create(
        repo="Acme/App",
        task="garden",
        pipeline_template="garden",
        pipeline_config={"scout_head_sha": "sha-good"},
        dispatched_by=ACTOR,
    )
    await jobs.update(ok_job, status="running")
    await jobs.update(ok_job, status="completed")
    await runs.record(job_id=ok_job, repo="Acme/App", area="", template="garden", now=T0 - timedelta(hours=2))

    # A newer failed or partial run must NOT mask sha-good or lock out retrying that commit.
    for status, sha, mins in (("failed", "sha-failed", 60), ("partial", "sha-partial", 30)):
        bad_job = await jobs.create(
            repo="Acme/App",
            task="garden",
            pipeline_template="garden",
            pipeline_config={"scout_head_sha": sha},
            dispatched_by=ACTOR,
        )
        await jobs.update(bad_job, status="running")
        await jobs.update(bad_job, status=status)
        await runs.record(job_id=bad_job, repo="Acme/App", area="", template="garden", now=T0 - timedelta(minutes=mins))

    shas = await runs.last_scouted_shas()
    assert shas == {("acme/app", "", "garden"): "sha-good"}, f"failed/partial runs must be ignored: {shas}"

    # Three scout leads: one unanswered open, one declined, one expired.
    lead_open = Lead(
        kind="weed",
        repo="Acme/App",
        source_key=":a.py:1",
        title="Weed 1",
        summary="s",
        details="d",
        action="a",
        severity="low",
        effort="small",
        data={"template": "garden"},
    )
    lead_declined = Lead(
        kind="weed",
        repo="Acme/App",
        source_key=":b.py:2",
        title="Weed 2",
        summary="s",
        details="d",
        action="a",
        severity="low",
        effort="small",
        data={"template": "garden"},
    )
    lead_expired = Lead(
        kind="weed",
        repo="Acme/App",
        source_key=":c.py:3",
        title="Weed 3",
        summary="s",
        details="d",
        action="a",
        severity="low",
        effort="small",
        data={"template": "garden"},
    )
    await leads.add([lead_open, lead_declined, lead_expired], now=T0)
    await db.execute("UPDATE leads SET state = 'expired' WHERE id = $1", lead_expired.id)
    await db.execute(
        "INSERT INTO proposal_decisions (proposal_id, kind, repo, decision, decided_by) VALUES ($1, 'weed', 'Acme/App', 'decline', 'owner')",
        lead_declined.id,
    )
    counts = await leads.open_scout_lead_counts(["Acme/App", "acme/other"], templates=("garden", "kintsugi-trace"))
    assert counts == {"acme/app": 1}, f"only unanswered open scout leads must count toward backlog cap: {counts}"
