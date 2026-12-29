"""A watcher case is keyed on the line its finding is about, or says that it is not known (#975).

An evidence section also quotes the lines the analysis ruled out, and the
finding's own line may come from a log query, not from the window. The only
quoted line the window held then became the case's signature, marked certain.

These run a real ``WatcherService`` on real repositories, the job's log
queries included.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock

import pytest
import structlog

from embry0.execution import events
from embry0.safety.redaction import redact_log_text
from embry0.services.healing.lifecycle import Origin, ResolutionPath
from embry0.services.healing.service import HealingCaseService, TrackerRef
from embry0.services.log_signatures import cluster_entries, normalize_line, signature_id
from embry0.services.watcher import proposal_fingerprint
from embry0.storage.repositories.healing_cases import HealingCasesRepository
from embry0.storage.repositories.jobs import JobsRepository
from embry0.storage.repositories.log_signatures import LogSignaturesRepository
from tests.unit.services.healing.watcher_harness import ScriptedJobs, _as_entries, build_watcher

pytestmark = [pytest.mark.requires_postgres, pytest.mark.asyncio]

REPO = "owner/repo"
#: The window's loud line, which every proposal here rules out.
KNOWN = "WARN GlobalExceptionHandler : Access denied: the account is not active"
#: A quieter line of the window.
QUIET = "ERROR ExportJob : column d.thread_ref does not exist at character 66"
#: A line no window holds: a log query finds it.
DRILLED = "WARN CreditMeter : scoring paused: the provider answered 402, credits exhausted"
TITLE = "Fix lead scoring stalling once provider credits run out"
SET_ASIDE = f"Everything else in this window is known: `[svc] {KNOWN}`."


def _sig(line: str) -> str:
    return signature_id(normalize_line(line))


def _deliverable(
    evidence: str, *, title: str = TITLE, line: str | None = None, fingerprint: str = "", contract: tuple[str, ...] = ()
) -> str:
    named = (f"LOG_LINE: {line}",) if line else ()
    slug = (f"FINGERPRINT: {fingerprint}",) if fingerprint else ()
    return "\n".join(
        (
            f"TITLE: {title}",
            "SEVERITY: high",
            *slug,
            *named,
            *contract,
            "BODY:",
            "## Evidence",
            evidence,
            "## Impact",
            "x",
        )
    )


class QueryingJobs(ScriptedJobs):
    """Analysis jobs whose log queries are kept as events, as the orchestrator keeps them."""

    def __init__(self, db: Any, deliverables: list[str], calls: list[dict[str, Any]]) -> None:
        super().__init__(deliverables)
        self.repo, self.calls, self.tasks = JobsRepository(db), calls, []

    async def create(self, **kwargs: Any) -> str:
        self.tasks.append(kwargs["task"])
        job_id = await self.repo.create(repo=REPO, task="analysis")
        base = {"run_id": "run-1", "node": "agent", "agent": "analysis"}
        for number, call in enumerate(self.calls):
            tool = call.get("tool", "mcp__context__logs_query")
            for event in (
                events.tool_call(tool_id=f"t{number}", tool_name=tool, summary="", tool_input={}, **base),
                events.tool_result(
                    tool_id=f"t{number}", content=call["content"], is_error=call.get("is_error", False), **base
                ),
            ):
                await self.repo.append_log_event(job_id, event)
        self.rows[job_id] = {"job_id": job_id, "status": "completed", "result_summary": self.deliverables.pop(0)}
        return job_id

    async def tool_results(self, job_id: str, tool_name: str) -> list[tuple[str, bool]]:
        return await self.repo.tool_results(job_id, tool_name)


def _result(*lines: str) -> str:
    rows = [f"2026-09-20T11:00:{n:02d}.5+00:00  svc  {line}" for n, line in enumerate(lines)]
    return "\n".join((f"query={{x}} count={len(rows)} window=a..b", *rows))


def _watcher(
    db: Any,
    *deliverables: str,
    window: tuple[tuple[str, int], ...] = ((KNOWN, 8), (QUIET, 3)),
    calls: tuple[dict[str, Any], ...] = (),
    **config: Any,
) -> Any:
    svc, _, _ = build_watcher(db, repo=REPO, deliverables=[], max_open=9, **config)
    svc._jobs = QueryingJobs(db, list(deliverables), list(calls))
    _logs(svc, *window)
    return svc


def _logs(svc: Any, *window: tuple[str, int]) -> None:
    lines = [line for line, count in window for _ in range(count)]
    svc._fetch_log_entries = AsyncMock(return_value=_as_entries(lines))


async def _cases(db: Any) -> list[tuple[str | None, str | None]]:
    rows = await db.fetch("SELECT signature_id, signature_source FROM healing_cases ORDER BY created_at, id")
    return [(row["signature_id"], row["signature_source"]) for row in rows]


async def _act(svc: Any) -> str:
    return str((await svc.run_once())["action"])


# ---- without a named line ---------------------------------------------------


@pytest.mark.parametrize("title", [TITLE, "Scoring paused for every active account"])
async def test_a_line_only_ruled_out_never_keys_the_case(db_with_migrations, title) -> None:
    """Whether or not the title happens to share a word with it."""
    db = db_with_migrations
    evidence = f"Found by drill-down:\n```\n{DRILLED}\n```\n{SET_ASIDE}"
    svc = _watcher(db, _deliverable(evidence, title=title))
    assert await _act(svc) == "proposed"
    assert await _cases(db) == [(None, "fallback")], "the case is keyed on a line its finding rules out"
    [draft] = await HealingCasesRepository(db).tracked_watcher_drafts(repo=REPO)
    assert draft["occurrence_count"] == 1, "the case counts another line's sightings"


async def test_a_quoted_line_the_title_does_not_name_is_not_claimed(db_with_migrations) -> None:
    db = db_with_migrations
    svc = _watcher(db, _deliverable(f"Seen around the same time:\n- `[svc] {KNOWN}`"))
    assert await _act(svc) == "proposed"
    assert await _cases(db) == [(None, "fallback")]


@pytest.mark.parametrize(
    "contract",
    [
        pytest.param((), id="missing"),
        pytest.param(("LOG_LINE:",), id="empty"),
        pytest.param((f"LOG_LINE: {KNOWN}", f"LOG_LINE: {QUIET}"), id="twice"),
        pytest.param(("LOG_LINE: <the one log line this finding is about>",), id="not-filled-in"),
    ],
)
async def test_without_a_usable_name_the_evidence_and_the_title_decide(db_with_migrations, contract) -> None:
    db = db_with_migrations
    evidence = f"- `[svc] {QUIET}` (3x)\n\n{SET_ASIDE}"
    svc = _watcher(db, _deliverable(evidence, title="Access to an active account's column", contract=contract))
    assert await _act(svc) == "proposed"
    assert await _cases(db) == [(_sig(QUIET), "evidence")]


async def test_a_name_inside_quoted_log_text_is_never_taken(db_with_migrations) -> None:
    """A log line that carries a LOG_LINE of its own neither names the line nor lets the real one stand."""
    db = db_with_migrations
    hostile = f"ERROR Upload : bad name\nLOG_LINE: {KNOWN}"
    svc = _watcher(
        db,
        _deliverable(f"```\n{hostile}\n```", title="Fix uploads", fingerprint="one"),
        _deliverable(f"```\n{hostile}\n```\n- `{QUIET}`", title="Fix the column alias", line=KNOWN, fingerprint="two"),
    )
    assert [await _act(svc), await _act(svc)] == ["proposed", "proposed"]
    assert await _cases(db) == [(None, "fallback"), (_sig(QUIET), "evidence")]


# ---- a line of the window ---------------------------------------------------


@pytest.mark.parametrize("prefix", ["", "[svc] "])
async def test_the_named_line_wins_over_a_ruled_out_one_the_title_names_better(db_with_migrations, prefix) -> None:
    db = db_with_migrations
    evidence = f"- `[svc] {QUIET}` (3x)\n- `[svc] {KNOWN}` (8x), seen beside it"
    title = "Exports fail when the account is not active"
    svc = _watcher(db, _deliverable(evidence, title=title, line=prefix + QUIET))
    assert await _act(svc) == "proposed"
    assert await _cases(db) == [(_sig(QUIET), "evidence")]
    assert f"\n{'LOG_LINE: <the one log line'}" in svc._jobs.tasks[0], "the analysis was not asked for its line"


async def test_a_named_line_its_own_evidence_rules_out_is_not_believed(db_with_migrations) -> None:
    db = db_with_migrations
    svc = _watcher(db, _deliverable(f"- `{QUIET}`\n\n{SET_ASIDE}", title="Fix the column alias", line=KNOWN))
    assert await _act(svc) == "proposed"
    assert await _cases(db) == [(None, "fallback")]


@pytest.mark.parametrize("quote", ["- {}", "> {}", "- [svc] {}", "{}"])
@pytest.mark.parametrize("queried", [False, True])
async def test_a_bare_quote_of_a_log_line_is_not_read_as_setting_it_aside(db_with_migrations, quote, queried) -> None:
    db = db_with_migrations
    line = "ERROR Importer : every other row was handled, but type ordersource was ruled out by the cast"
    svc = _watcher(
        db,
        _deliverable(quote.format(line), title="Fix the ordersource cast", line=line if queried else None),
        window=((KNOWN, 8),) if queried else ((KNOWN, 8), (line, 3)),
        calls=({"content": _result(line)},) if queried else (),
    )
    assert await _act(svc) == "proposed"
    assert await _cases(db) == [(_sig(line), "evidence")]


@pytest.mark.parametrize("queried", [False, True])
async def test_a_log_line_quoted_bare_above_the_named_one_does_not_set_it_aside(db_with_migrations, queried) -> None:
    db = db_with_migrations
    above = "WARN Audit : every other rule is handled:"
    svc = _watcher(
        db,
        _deliverable(f"- {above}\n- `{QUIET}`", line=QUIET),
        window=((QUIET, 8),) if queried else ((QUIET, 8), (above, 1)),
        calls=({"content": _result(above)},) if queried else (),
    )
    assert await _act(svc) == "proposed"
    assert await _cases(db) == [(_sig(QUIET), "evidence")]


async def test_a_named_line_that_opens_with_a_bracket_is_read_whole(db_with_migrations) -> None:
    db = db_with_migrations
    line = "[scheduler] tick failed: no worker answered"
    svc = _watcher(db, _deliverable("- see above", line=line), window=((KNOWN, 8), (line, 2)))
    assert await _act(svc) == "proposed"
    assert await _cases(db) == [(_sig(line), "evidence")]


async def test_a_shortened_copy_of_a_window_line_is_that_line(db_with_migrations) -> None:
    db = db_with_migrations
    svc = _watcher(db, _deliverable("- see above", line="ERROR ExportJob : column d.thread_ref does not exi…"))
    assert await _act(svc) == "proposed"
    assert await _cases(db) == [(_sig(QUIET), "evidence")]


@pytest.mark.parametrize("evidence", ["- it stopped", f"- `{DRILLED}`", f"- `ERROR Relay : got {{{DRILLED}}}`"])
async def test_a_line_only_the_memory_holds_is_not_known_to_be_the_finding_s(db_with_migrations, evidence) -> None:
    """Neither in the window nor in a query: its history is not this finding's count, quoted or not."""
    db = db_with_migrations
    svc = _watcher(db, "NO_ISSUE", _deliverable(evidence, line=DRILLED), window=((DRILLED, 45),))
    assert await _act(svc) == "no_issue"
    _logs(svc, (KNOWN, 8))
    assert await _act(svc) == "proposed"
    assert await _cases(db) == [(_sig(DRILLED), "named")]
    [draft] = await HealingCasesRepository(db).tracked_watcher_drafts(repo=REPO)
    assert draft["occurrence_count"] == 1, "the case counts a line nothing ties to it"


SIBLING = "INFO CreditMeter : scoring resumed for the provider"


@pytest.mark.parametrize(
    ("line", "window", "returned", "key", "match", "source"),
    [
        pytest.param(QUIET, QUIET, DRILLED, QUIET, "line", "evidence", id="the-window"),
        pytest.param(DRILLED, QUIET, DRILLED, DRILLED, "drill_down", "evidence", id="a-query"),
        pytest.param(SIBLING, QUIET, DRILLED, SIBLING, "recorded", "named", id="the-memory"),
        pytest.param(DRILLED[:-12], QUIET, DRILLED, DRILLED, "drill_down", "evidence", id="a-copy-of-a-query-s"),
        # A copy of the window's line that a query returned whole: it is the query's.
        pytest.param(
            QUIET[:-16], QUIET, QUIET[:-16], QUIET[:-16], "drill_down", "evidence", id="whole-before-shortened"
        ),
    ],
)
async def test_where_a_named_line_is_looked_for(db_with_migrations, line, window, returned, key, match, source) -> None:
    db = db_with_migrations
    svc = _watcher(
        db,
        "NO_ISSUE",
        _deliverable(f"- `[svc] {line}`", line=line),
        window=((SIBLING, 3),),
        calls=({"content": _result(returned)},),
    )
    assert await _act(svc) == "no_issue"
    _logs(svc, (KNOWN, 8), (window, 3))
    with structlog.testing.capture_logs() as logs:
        assert await _act(svc) == "proposed"
    assert await _cases(db) == [(_sig(key), source)]
    [anchored] = [entry for entry in logs if entry["event"] == "watcher_signature_anchored"]
    assert (anchored["match"], anchored["signature_id"]) == (match, _sig(key))


# ---- a line found by drill-down ---------------------------------------------


async def test_a_drilled_down_line_keys_the_case_and_the_next_finding_on_it(db_with_migrations) -> None:
    db = db_with_migrations
    svc = _watcher(
        db,
        _deliverable(SET_ASIDE, line=DRILLED, fingerprint="credits"),
        _deliverable("- again", title="Scoring paused by a 402", line=DRILLED, fingerprint="scoring paused"),
        calls=({"content": _result("INFO CreditMeter : up", DRILLED)},),
    )
    assert await _act(svc) == "proposed"
    assert await _cases(db) == [(_sig(DRILLED), "evidence")]
    assert await _act(svc) == "skipped_duplicate"


@pytest.mark.parametrize(
    "calls",
    [
        pytest.param((), id="no-query"),
        pytest.param(({"content": _result("INFO CreditMeter : up")},), id="not-in-the-results"),
        pytest.param(({"content": _result(DRILLED), "is_error": True},), id="an-error"),
        pytest.param(({"content": _result(DRILLED), "tool": "Bash"},), id="another-tool-s-output"),
        pytest.param(({"content": _result(*["x" * 90] * 60, DRILLED)},), id="past-what-the-event-keeps"),
    ],
)
async def test_a_named_line_found_nowhere_is_not_called_evidence(db_with_migrations, calls) -> None:
    """It still tells the same finding again, however it is worded, and no count is taken from it."""
    db = db_with_migrations
    svc = _watcher(
        db,
        _deliverable(SET_ASIDE, line=DRILLED, fingerprint="credits"),
        _deliverable("- again", title="Scoring paused by a 402", line=DRILLED, fingerprint="scoring paused"),
        calls=calls,
    )
    assert await _act(svc) == "proposed"
    assert await _cases(db) == [(_sig(DRILLED), "named")]
    assert await _act(svc) == "skipped_duplicate"
    # The line shows up at last, thirty times: the case was never sure of it, so they are not its count.
    _logs(svc, (DRILLED, 30))
    svc._jobs.deliverables.append("NO_ISSUE")
    await _act(svc)
    [draft] = await HealingCasesRepository(db).tracked_watcher_drafts(repo=REPO)
    assert draft["occurrence_count"] == 2, "a line that was never verified gave the case its count"


async def test_a_drilled_down_line_is_never_the_window_line_it_resembles(db_with_migrations) -> None:
    db = db_with_migrations
    line = "WARN FeedAudit : audit failed for thread 12 (rule {}): request to the classifier timed out after 30s"
    svc = _watcher(
        db,
        _deliverable(f"- `{line.format('invitation')}`", title="Fix the feed audit", line=line.format("invitation")),
        window=((line.format("tender"), 5),),
    )
    assert await _act(svc) == "proposed"
    assert await _cases(db) == [(_sig(line.format("invitation")), "named")]


@pytest.mark.parametrize("alike", [False, True])
async def test_a_redacted_line_is_found_by_the_one_recorded_line_it_was(db_with_migrations, alike) -> None:
    """The message and the kept results are redacted, so neither has the id the line is recorded under. Two recorded
    lines that read the same once redacted leave it unverified."""
    db = db_with_migrations
    raw = "scoring paused for {}: credits exhausted"
    one, two = raw.format("471186e6-0096-464a-bb61-da2a0ec8ec9f"), raw.format("9f86d081" * 8)
    shown = redact_log_text(one)
    assert shown == redact_log_text(two) and len({_sig(shown), _sig(one), _sig(two)}) == 3, "the fixture"
    # Another repository's lines are not looked at.
    await LogSignaturesRepository(db).record_window(cluster_entries(_as_entries([two])), repo="owner/other")
    svc = _watcher(
        db,
        "NO_ISSUE",
        _deliverable(f"- `{shown}`\n\n{SET_ASIDE}", line=shown),
        window=((one, 3), (two, 3 if alike else 0)),
        calls=({"content": _result(shown)},),
    )
    assert await _act(svc) == "no_issue"
    _logs(svc, (KNOWN, 8))
    assert await _act(svc) == "proposed"
    assert await _cases(db) == [(_sig(shown) if alike else _sig(one), "named")]


async def test_results_that_cannot_be_read_cost_no_finding(db_with_migrations) -> None:
    db = db_with_migrations
    svc = _watcher(db, _deliverable(SET_ASIDE, line=DRILLED))
    svc._jobs.tool_results = AsyncMock(side_effect=RuntimeError("down"))
    assert await _act(svc) == "proposed"
    assert await _cases(db) == [(_sig(DRILLED), "named")]


# ---- dedup without a line ---------------------------------------------------


async def test_two_findings_whose_lines_are_not_known_are_two_cases(db_with_migrations) -> None:
    """Both fell back on the window's loudest line before, so the second was swallowed."""
    db = db_with_migrations
    svc = _watcher(
        db,
        _deliverable(SET_ASIDE, fingerprint="credits"),
        _deliverable(SET_ASIDE, title="Rotate the expired registry token", fingerprint="registry token"),
    )
    assert [await _act(svc), await _act(svc)] == ["proposed", "proposed"]


@pytest.mark.parametrize("known_first", [False, True])
async def test_the_same_fingerprint_is_the_same_open_finding_when_one_line_is_not_known(
    db_with_migrations, known_first
) -> None:
    """However old the case: the proposal window, zero days here, bounds only what no case holds."""
    db = db_with_migrations
    unknown = _deliverable(SET_ASIDE, fingerprint="credits")
    known = _deliverable("- quoted", title="Exports fail", line=QUIET, fingerprint="credits")
    svc = _watcher(
        db, *((known, unknown) if known_first else (unknown, known)), unknown, watcher_proposal_window_days=0
    )
    assert [await _act(svc) for _ in range(3)] == ["proposed", "skipped_duplicate", "skipped_duplicate"]
    row = await db.fetchrow("SELECT COUNT(*) AS n FROM healing_case_events WHERE event = 'recurrence'")
    assert row["n"] == 2, "the sightings are the case's"
    if not known_first:
        row = await db.fetchrow("SELECT occurrence_count FROM healing_cases")
        assert row["occurrence_count"] == 3, "one for each analysis: the three lines of the other are not known its"


async def test_a_closed_case_without_a_line_does_not_hold_its_finding_for_good(db_with_migrations) -> None:
    db = db_with_migrations
    svc = _watcher(db, *[_deliverable(SET_ASIDE, fingerprint="credits")] * 2, watcher_proposal_window_days=0)
    assert await _act(svc) == "proposed"
    old = await db.fetchval("SELECT id FROM healing_cases")
    await HealingCaseService(HealingCasesRepository(db)).close(old, resolution_path=ResolutionPath.OUT_OF_BAND)
    assert await _act(svc) == "proposed"
    parent = await db.fetchval("SELECT parent_case_id FROM healing_cases WHERE id <> $1", old)
    assert parent is None, "a slug the model chose does not make it that case's regression"


async def test_a_named_line_and_a_known_one_with_one_fingerprint_are_one_finding(db_with_migrations) -> None:
    db = db_with_migrations
    svc = _watcher(
        db,
        _deliverable("- one", line=DRILLED, fingerprint="credits"),
        _deliverable("- two", title="Another", line=QUIET, fingerprint="credits"),
    )
    assert [await _act(svc), await _act(svc)] == ["proposed", "skipped_duplicate"]
    assert await _cases(db) == [(_sig(DRILLED), "named")]


async def test_two_known_lines_with_one_fingerprint_are_two_findings(db_with_migrations) -> None:
    db = db_with_migrations
    svc = _watcher(
        db,
        _deliverable("- one", line=QUIET, fingerprint="credits"),
        _deliverable("- two", title="Another", line=KNOWN, fingerprint="credits"),
    )
    assert [await _act(svc), await _act(svc)] == ["proposed", "proposed"]


#: How a case that carries its window's loudest line says so: nothing, before #657 recorded it.
LOUDEST = pytest.mark.parametrize("source", ["fallback", None])


async def _case_on_the_loudest_line(
    db: Any, source: str | None, origin: Origin = Origin.WATCHER, **over: Any
) -> tuple[HealingCaseService, str]:
    """A case opened before #975 whose line was not known: it carries its window's loudest."""
    service = HealingCaseService(HealingCasesRepository(db))
    fields: dict[str, Any] = {
        "repo": REPO,
        "origin": origin,
        "title": "Something else",
        "fingerprint": proposal_fingerprint("something else"),
        "signature_id": _sig(KNOWN),
        "signature": normalize_line(KNOWN),
        "signature_source": source,
        "tracker": TrackerRef("linear", "ENG-900", None),
        **over,
    }
    case = await service.open_case(**fields)
    return service, str(case["id"])


@LOUDEST
@pytest.mark.parametrize("closed", [False, True])
async def test_an_earlier_case_on_its_window_s_loudest_line_holds_no_finding_on_it(
    db_with_migrations, closed, source
) -> None:
    db = db_with_migrations
    service, old = await _case_on_the_loudest_line(db, source)
    if closed:
        await service.close(old, resolution_path=ResolutionPath.OUT_OF_BAND)
    svc = _watcher(
        db,
        _deliverable(f"- `{KNOWN}`", title="Access denied to accounts", line=KNOWN),
        section_overrides={"skip_unchanged_mode": "on"},
        window=((KNOWN, 8),),
    )
    assert await _act(svc) == "proposed", "the finding was swallowed by a case that is not about its line"
    row = await db.fetchrow("SELECT parent_case_id, signature_source FROM healing_cases WHERE id <> $1", old)
    assert dict(row) == {"parent_case_id": None, "signature_source": "evidence"}, "it is no regression of that case"
    [draft] = [d for d in await HealingCasesRepository(db).tracked_watcher_drafts(repo=REPO) if d["id"] != old]
    assert draft["occurrence_count"] == 8, "it does not count its line's whole history"


@LOUDEST
async def test_an_earlier_case_on_its_window_s_loudest_line_is_found_by_its_fingerprint(
    db_with_migrations, source
) -> None:
    db = db_with_migrations
    await _case_on_the_loudest_line(db, source)
    svc = _watcher(db, _deliverable("- see above", line=QUIET, fingerprint="something else"))
    assert await _act(svc) == "skipped_duplicate"


@pytest.mark.parametrize("closed", [False, True])
async def test_a_case_of_another_origin_still_holds_its_signature(db_with_migrations, closed) -> None:
    """Its signature was never the watcher's guess, though it records no source either."""
    db = db_with_migrations
    service, old = await _case_on_the_loudest_line(db, None, Origin.ALERT)
    if closed:
        await service.close(old, resolution_path=ResolutionPath.OUT_OF_BAND)
    svc = _watcher(db, _deliverable("- see above", line=KNOWN), window=((KNOWN, 8),))
    assert await _act(svc) == ("proposed" if closed else "skipped_duplicate")
    if closed:
        assert await db.fetchval("SELECT parent_case_id FROM healing_cases WHERE id <> $1", old) == old


async def test_an_earlier_case_without_a_signature_is_not_matched_to_a_known_line(db_with_migrations) -> None:
    db = db_with_migrations
    await _case_on_the_loudest_line(db, None, signature_id=None, signature=None)
    svc = _watcher(db, _deliverable("- see above", line=QUIET, fingerprint="something else"))
    assert await _act(svc) == "proposed"


@LOUDEST
async def test_a_closed_case_on_its_window_s_loudest_line_is_no_parent_by_its_template_either(
    db_with_migrations, source
) -> None:
    db = db_with_migrations
    service, old = await _case_on_the_loudest_line(db, source)
    # As a rule added since would leave it: today's rules read its template as this line's.
    line = f"{KNOWN} 12"
    await db.execute("UPDATE healing_cases SET signature = $2, signature_id = 'old' WHERE id = $1", old, line)
    await service.close(old, resolution_path=ResolutionPath.OUT_OF_BAND)
    svc = _watcher(db, _deliverable("- see above", line=line), window=((line, 8),))
    assert await _act(svc) == "proposed"
    assert await db.fetchval("SELECT parent_case_id FROM healing_cases WHERE id <> $1", old) is None


@LOUDEST
async def test_an_earlier_case_on_its_window_s_loudest_line_follows_no_line(db_with_migrations, source) -> None:
    db = db_with_migrations
    _, old = await _case_on_the_loudest_line(db, source)
    # As a rule added since would leave it: its template is one today's rules read as KNOWN's.
    await db.execute("UPDATE healing_cases SET signature = $2, signature_id = 'old' WHERE id = $1", old, KNOWN + " 12")
    svc = _watcher(db, "NO_ISSUE", window=((KNOWN + " 12", 8),))
    await _act(svc)
    row = await db.fetchrow("SELECT signature_id FROM healing_cases WHERE id = $1", old)
    assert row["signature_id"] == "old", "a line that was never the case's was followed"
