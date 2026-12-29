"""How often a case was seen follows its log line, analysed or not (#956).

A case's own ``occurrence_count`` grows only when an analysis reports its
finding again. A stack that skips unchanged windows never pays for that
analysis, so the count stayed at 1 and ``auto_accept_min_occurrences`` was
never met. An open case's count is read from the signature ledger instead.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from embry0.api._watcher_helpers import _watcher_auto_acceptor
from embry0.api.v1 import cases as cases_api
from embry0.services.healing.lifecycle import Origin, ResolutionPath, SignatureSource
from embry0.services.healing.service import HealingCaseService, TrackerRef
from embry0.services.log_signatures import LogCluster, LogEntry, compile_masks, normalize_line, signature_id
from embry0.services.proposals import case_proposal
from embry0.storage.repositories.healing_cases import HealingCasesRepository
from embry0.storage.repositories.log_signatures import LogSignaturesRepository
from embry0.storage.repositories.proposals import ProposalsRepository
from tests.unit.services.healing.watcher_harness import build_watcher

pytestmark = [pytest.mark.requires_postgres, pytest.mark.asyncio]

REPO = "owner/repo"
LINE = "ERROR export worker: column thread_ref does not exist"
#: The same fault's line as another rule makes it: another signature.
RENAMED = "ERROR export worker: column <column> does not exist"
FIRST_SEEN = datetime(2026, 9, 1, 12, 0, tzinfo=UTC)

FINDING = (
    "TITLE: The export job reads a column that does not exist\nSEVERITY: high\nRATIONALE: deterministic\nFIXABILITY: code\n"
    f"LOG_LINE: {LINE}\n"
    f"BODY:\n## Evidence\n- `[svc] {LINE}` (3x)\n\n## Impact\nEvery export fails."
)


def _windows(svc: Any) -> None:
    """Every tick reads three new lines of the one fault, ten minutes after the last."""
    ticks = 0

    async def window(*_: Any, **__: Any) -> list[LogEntry]:
        nonlocal ticks
        start = FIRST_SEEN + timedelta(minutes=10 * ticks)
        ticks += 1
        return [LogEntry(line=LINE, timestamp=start + timedelta(seconds=i), service="svc") for i in range(3)]

    svc._fetch_log_entries = window


async def test_a_line_in_skipped_windows_reaches_the_bar_and_its_draft_is_accepted(db_with_migrations, monkeypatch):
    """The whole path: the real watcher skipping unchanged windows, the real ledger, the app's own acceptor."""
    db = db_with_migrations
    cases = HealingCasesRepository(db)
    svc, _, jobs = build_watcher(
        db,
        repo=REPO,
        deliverables=[FINDING],
        section_overrides={
            "skip_unchanged_mode": "on",
            "auto_accept": True,
            "auto_accept_after_hours": 0,
            "auto_accept_min_occurrences": 10,
        },
    )
    _windows(svc)
    accepted: list[tuple[str, int]] = []

    async def accept_case_as(case_id: str, _request: Any, repo: Any, *, actor: str, run_with: Any = None):
        accepted.append((case_id, (await repo.get(case_id))["occurrence_count"]))
        return {"job_id": "job-fix"}

    monkeypatch.setattr(cases_api, "accept_case_as", accept_case_as)
    svc._auto_acceptor = _watcher_auto_acceptor(
        SimpleNamespace(
            state=SimpleNamespace(
                db=db,
                config=SimpleNamespace(audit_log_path=None),
                healing_cases_repo=cases,
                proposals_repo=ProposalsRepository(db),
            )
        )
    )

    actions = [(await svc.run_once())["action"] for _ in range(4)]
    assert actions == ["proposed", "no_change", "no_change", "no_change"], "the later windows must be skipped ones"
    assert accepted == [], "9 lines were recorded when the fourth tick asked: under the bar of 10"

    assert (await svc.run_once())["action"] == "no_change"
    [case_id] = [r["id"] for r in await db.fetch("SELECT id FROM healing_cases")]
    assert accepted == [(case_id, 12)], (
        f"a draft whose line was logged 12 times was not accepted over a bar of 10: {accepted}"
    )
    assert len(jobs.rows) == 1, "one analysis was paid for; the count must not need another"


async def test_a_window_read_again_is_not_counted_again(db_with_migrations):
    svc, _, _ = build_watcher(
        db_with_migrations, repo=REPO, deliverables=[FINDING], section_overrides={"skip_unchanged_mode": "on"}
    )

    async def same(*_: Any, **__: Any) -> list[LogEntry]:
        return [LogEntry(line=LINE, timestamp=FIRST_SEEN + timedelta(seconds=i), service="svc") for i in range(3)]

    svc._fetch_log_entries = same
    for _ in range(4):
        await svc.run_once()
    [draft] = await HealingCasesRepository(db_with_migrations).tracked_watcher_drafts(repo=REPO)
    assert draft["occurrence_count"] == 3, f"four reads of the same three lines: {draft['occurrence_count']}"


# ---- which count a case has ------------------------------------------------


class Ledger:
    def __init__(self, db: Any) -> None:
        self.db = db
        self.cases = HealingCasesRepository(db)
        self.service = HealingCaseService(self.cases)
        self.signatures = LogSignaturesRepository(db)
        self._tickets = 0

    async def lines(self, line: str, count: int, *, at: datetime = FIRST_SEEN, repo: str = REPO) -> None:
        template = normalize_line(line)
        cluster = LogCluster(
            signature_id=signature_id(template),
            template=template,
            count=count,
            first_seen=at,
            last_seen=at + timedelta(minutes=5),
            samples=[line],
            services=["svc"],
        )
        await self.signatures.record_window([cluster], repo=repo)

    async def open(self, line: str = LINE, **over: Any) -> str:
        self._tickets += 1
        fields: dict[str, Any] = {
            "repo": REPO,
            "origin": Origin.WATCHER,
            "title": "The export fails",
            "severity": "high",
            "signature": normalize_line(line),
            "signature_id": signature_id(normalize_line(line)),
            "signature_source": SignatureSource.EVIDENCE,
            "tracker": TrackerRef("linear", f"ENG-{self._tickets}", None),
            **over,
        }
        return str((await self.service.open_case(**fields))["id"])

    async def move(self, case_id: str, line: str) -> None:
        template = normalize_line(line)
        await self.service.rekey_signature(case_id, signature_id=signature_id(template), signature=template)

    async def close(self, case_id: str) -> Any:
        return await self.service.close(case_id, resolution_path=ResolutionPath.OUT_OF_BAND)

    async def seen(self, case_id: str) -> int:
        """The count, which every read of the case must agree on."""
        detail = await self.cases.get_detail(case_id)
        page, _ = await self.cases.list_page(repo=REPO)
        [listed] = [c for c in page if c["id"] == case_id]
        assert detail is not None
        counts = {"detail": detail["occurrence_count"], "list": listed["occurrence_count"]}
        if detail["stage"] == "tracked":
            [draft] = [c for c in await self.cases.tracked_watcher_drafts(repo=REPO) if c["id"] == case_id]
            counts["auto-accept"] = draft["occurrence_count"]
        assert len(set(counts.values())) == 1, f"the reads of one case disagree: {counts}"
        return int(detail["occurrence_count"])


async def _proposal_rows(ledger: Ledger) -> list[dict[str, Any]]:
    await ledger.db.execute(
        "INSERT INTO watcher_stacks (repo, logql, enabled) VALUES ($1, $2, TRUE) ON CONFLICT DO NOTHING",
        REPO,
        '{app="x"}',
    )
    return await ProposalsRepository(ledger.db).cases()


@pytest.fixture
def ledger(db_with_migrations) -> Ledger:
    return Ledger(db_with_migrations)


async def test_a_case_open_today_reads_its_signature_s_whole_history(ledger):
    """No backfill: a case whose row says 1 reads the ledger the moment this runs."""
    await ledger.lines(LINE, 400)
    case_id = await ledger.open()
    row = await ledger.db.fetchrow("SELECT occurrence_count FROM healing_cases WHERE id = $1", case_id)
    assert row["occurrence_count"] == 1
    assert await ledger.seen(case_id) == 400
    await ledger.lines(LINE, 5, at=FIRST_SEEN + timedelta(hours=1))
    assert await ledger.seen(case_id) == 405


async def test_another_repository_s_line_is_not_counted(ledger):
    case_id = await ledger.open()
    await ledger.lines(LINE, 50, repo="owner/other")
    assert await ledger.seen(case_id) == 1


@pytest.mark.parametrize(
    "over",
    [
        {"signature_source": SignatureSource.FALLBACK},
        {"signature_source": None},
        {"signature_id": None, "signature": None, "signature_source": None},
        {"origin": Origin.ALERT},
    ],
    ids=["fallback", "unknown source", "no signature", "another origin"],
)
async def test_a_line_that_is_not_the_finding_s_own_says_nothing_about_it(ledger, over):
    """A fallback signature is the window's loudest line: its thousands must not accept a finding seen once."""
    await ledger.lines(LINE, 400)
    case_id = await ledger.open(**over)
    detail = await ledger.cases.get(case_id)
    assert detail["occurrence_count"] == 1
    await ledger.service.record_recurrence(case_id, occurrences=4)
    assert (await ledger.cases.get(case_id))["occurrence_count"] == 5, "its own recurrences still count"


async def test_an_analysis_that_reports_the_line_again_does_not_count_it_twice(ledger):
    await ledger.lines(LINE, 7)
    case_id = await ledger.open()
    await ledger.service.record_recurrence(case_id, occurrences=7)
    assert await ledger.seen(case_id) == 7


async def test_a_rekeyed_case_keeps_its_count_and_counts_on_under_its_new_id(ledger):
    await ledger.lines(LINE, 30)
    case_id = await ledger.open()
    await ledger.lines(RENAMED, 3)
    await ledger.move(case_id, RENAMED)
    assert await ledger.seen(case_id) == 30, "the window that moved it was read under both ids: counted twice, or lost"
    await ledger.lines(RENAMED, 40, at=FIRST_SEEN + timedelta(hours=1))
    assert await ledger.seen(case_id) == 70


async def test_a_case_moved_to_an_older_row_does_not_inherit_its_lines(ledger):
    """There, back, and there again: each id gives only what it gained while the case was on it."""
    old = FIRST_SEEN - timedelta(days=90)
    await ledger.lines(RENAMED, 500, at=old)
    await ledger.lines(LINE, 3)
    case_id = await ledger.open()
    await ledger.move(case_id, RENAMED)
    assert await ledger.seen(case_id) == 3, "the case inherited lines from before it was keyed on them"
    await ledger.lines(RENAMED, 1, at=FIRST_SEEN + timedelta(hours=1))
    await ledger.move(case_id, LINE)
    await ledger.lines(LINE, 1, at=FIRST_SEEN + timedelta(hours=2))
    assert await ledger.seen(case_id) == 5
    [row] = await _proposal_rows(ledger)
    assert row["seen_since"] == FIRST_SEEN, "since the line it opened on was first seen, not the older row's"
    await ledger.lines(LINE, 7, at=FIRST_SEEN + timedelta(hours=3))
    await ledger.move(case_id, RENAMED)
    await ledger.lines(RENAMED, 2, at=FIRST_SEEN + timedelta(hours=4))
    assert await ledger.seen(case_id) == 14
    [row] = await _proposal_rows(ledger)
    assert row["seen_since"] == FIRST_SEEN, "since the line it opened on was first seen, not the older row's"


@pytest.mark.parametrize("before", [0, 4500], ids=["a new row", "an older row"])
async def test_a_regression_moved_to_another_id_counts_from_its_own_opening(ledger, before):
    await ledger.lines(LINE, 500)
    parent = await ledger.open()
    await ledger.close(parent)
    child = await ledger.open(parent_case_id=parent)
    if before:
        await ledger.lines(RENAMED, before)
    await ledger.lines(RENAMED, 2, at=FIRST_SEEN + timedelta(days=9))
    await ledger.move(child, RENAMED)
    assert await ledger.seen(child) == 1, "the lines before its opening were its parent's, whichever id they had"
    await ledger.lines(RENAMED, 6, at=FIRST_SEEN + timedelta(days=10))
    assert await ledger.seen(child) == 7


@pytest.mark.parametrize("lost", ["from_signature_lines", "signature_lines"])
async def test_a_case_moved_before_its_totals_were_kept_has_its_own_count(ledger, lost):
    """Nothing says which of the new id's lines are the case's: too low, never too high."""
    await ledger.lines(RENAMED, 500)
    await ledger.lines(LINE, 30)
    case_id = await ledger.open()
    await ledger.move(case_id, RENAMED)
    await ledger.db.execute(
        "UPDATE healing_case_events SET detail = detail - $2::text WHERE case_id = $1 AND event = 'signature_rekeyed'",
        case_id,
        lost,
    )
    assert await ledger.seen(case_id) == 1


async def test_another_repository_s_total_is_no_start_for_this_one(ledger):
    """One signature in two repositories: the totals kept at the opening and at a move are this repository's."""
    for line, theirs, ours in ((LINE, 40, 500), (RENAMED, 60, 700)):
        await ledger.lines(line, theirs, repo="owner/other")
        await ledger.lines(line, ours)
    parent = await ledger.open()
    await ledger.close(parent)
    child = await ledger.open(parent_case_id=parent)
    assert await ledger.seen(child) == 1, "the opening kept another repository's total"
    await ledger.move(child, RENAMED)
    assert await ledger.seen(child) == 1, "the move kept another repository's totals"


RAW = "ERROR settlement refused for record rec_qwhzkx: merchant suspended"
MASK = compile_masks([{"pattern": r"\brec_[a-z]{6}\b", "replacement": "<record>"}])


def _tick(svc: Any, windows: range, masks: Any) -> None:
    """The next tick reads these windows, each three lines of the fault and two of another one, under ``masks``."""
    svc._fetch_log_entries = AsyncMock(
        return_value=[
            LogEntry(line=line, timestamp=FIRST_SEEN + timedelta(minutes=10 * each, seconds=i), service="svc")
            for each in windows
            for i, line in enumerate([RAW, RAW, RAW, LINE, LINE])
        ]
    )
    svc._read_signature_masks = AsyncMock(return_value=masks)


@pytest.mark.parametrize("reread", [False, True], ids=["new windows", "windows that hold the last one's lines"])
async def test_a_mask_removed_and_restored_counts_each_line_once(db_with_migrations, reread):
    """The real watcher moves the case at every rule change, back to ids it had, onto a row with 500 older lines."""
    book = Ledger(db_with_migrations)
    await book.lines(RAW, 500, at=FIRST_SEEN - timedelta(days=30))
    svc, _, _ = build_watcher(
        db_with_migrations,
        repo=REPO,
        deliverables=[FINDING.replace(LINE, RAW)] * 5,
        section_overrides={"skip_unchanged_mode": "on"},
    )
    for tick, masks in enumerate([MASK, (), MASK, (), MASK]):
        _tick(svc, range(max(tick - 1, 0) if reread else tick, tick + 1), masks)
        out = await svc.run_once()
        assert out["action"] == ("skipped_duplicate" if tick else "proposed"), out
        [case] = await db_with_migrations.fetch("SELECT id, signature_id FROM healing_cases")
        assert case["signature_id"] == signature_id(normalize_line(RAW, masks)), f"tick {tick}: the case was not moved"
        assert await book.seen(case["id"]) == 3 * (tick + 1), f"tick {tick}"


async def test_a_move_whose_window_was_not_written_counts_its_lines_once_when_they_are(db_with_migrations):
    """The ledger write failed on the tick that moved the case, and the next tick reads the same window."""
    book = Ledger(db_with_migrations)
    await book.lines(RAW, 500, at=FIRST_SEEN - timedelta(days=30))
    svc, _, _ = build_watcher(
        db_with_migrations,
        repo=REPO,
        deliverables=[FINDING.replace(LINE, RAW)] * 2,
        section_overrides={"skip_unchanged_mode": "on"},
    )
    _tick(svc, range(0, 1), MASK)
    await svc.run_once()
    [case] = await db_with_migrations.fetch("SELECT id FROM healing_cases")

    _tick(svc, range(1, 2), ())
    write, svc._signatures.record_window = svc._signatures.record_window, AsyncMock(side_effect=RuntimeError("down"))
    await svc.run_once()
    moved = await db_with_migrations.fetchval("SELECT signature_id FROM healing_cases")
    assert moved == signature_id(normalize_line(RAW)), "the fixture: the case moves on that tick"
    assert await book.seen(case["id"]) == 3

    svc._signatures.record_window = write
    await svc.run_once()
    assert await book.seen(case["id"]) == 6


async def test_a_count_does_not_fall_while_the_new_signature_has_no_row(db_with_migrations):
    """The same failed write, on an id the ledger never held: it holds no line yet, and the case counts on from 0."""
    book = Ledger(db_with_migrations)
    svc, _, _ = build_watcher(
        db_with_migrations,
        repo=REPO,
        deliverables=[FINDING.replace(LINE, RAW)] * 3,
        section_overrides={"skip_unchanged_mode": "on"},
    )
    _tick(svc, range(0, 1), MASK)
    await svc.run_once()
    [case] = await db_with_migrations.fetch("SELECT id FROM healing_cases")
    _tick(svc, range(1, 2), ())
    write, svc._signatures.record_window = svc._signatures.record_window, AsyncMock(side_effect=RuntimeError("down"))
    await svc.run_once()
    assert await db_with_migrations.fetchval("SELECT signature_id FROM healing_cases") == signature_id(
        normalize_line(RAW)
    ), "the fixture: the case moves on that tick"
    assert await book.seen(case["id"]) == 3, "the count fell with the move"

    svc._signatures.record_window = write
    for tick in range(1, 4):
        _tick(svc, range(tick, tick + 1), ())
        await svc.run_once()
        assert await book.seen(case["id"]) == 3 * (tick + 1), f"tick {tick}"


@pytest.mark.parametrize("older", [0, 500], ids=["a new row", "an older row"])
@pytest.mark.parametrize("reread", [True, False], ids=["read again", "never read again"])
async def test_a_failed_write_never_counts_a_window_the_case_already_counted(db_with_migrations, older, reread):
    """The tick that moves the case reads a window its old id counted, and cannot write it."""
    book = Ledger(db_with_migrations)
    if older:
        await book.lines(RAW, older, at=FIRST_SEEN - timedelta(days=30))
    svc, _, _ = build_watcher(
        db_with_migrations,
        repo=REPO,
        deliverables=[FINDING.replace(LINE, RAW)] * 3,
        section_overrides={"skip_unchanged_mode": "on"},
    )
    _tick(svc, range(0, 10), MASK)
    await svc.run_once()
    [case] = await db_with_migrations.fetch("SELECT id FROM healing_cases")
    assert await book.seen(case["id"]) == 30

    _tick(svc, range(0, 11), ())
    write, svc._signatures.record_window = svc._signatures.record_window, AsyncMock(side_effect=RuntimeError("down"))
    await svc.run_once()
    assert await db_with_migrations.fetchval("SELECT signature_id FROM healing_cases") == signature_id(
        normalize_line(RAW)
    ), "the fixture: the case moves on that tick"
    assert await book.seen(case["id"]) == 30

    svc._signatures.record_window = write
    if reread:
        await svc.run_once()
        assert await book.seen(case["id"]) == 33, "30 lines the old id counted, and 3 no id did"
        _tick(svc, range(11, 12), ())
        await svc.run_once()
        assert await book.seen(case["id"]) == 36
    else:
        for tick, count in ((20, 30), (30, 60)):
            _tick(svc, range(tick, tick + 10), ())
            await svc.run_once()
            assert await book.seen(case["id"]) == count, "too low by the 30 lines of the window, once"


async def test_a_failed_write_leaves_out_only_what_the_next_one_gives_the_new_id(db_with_migrations):
    """Back on an id that already holds the first of the window's lines: those are not written again."""
    book = Ledger(db_with_migrations)
    svc, _, _ = build_watcher(
        db_with_migrations,
        repo=REPO,
        deliverables=[FINDING.replace(LINE, RAW)] * 4,
        section_overrides={"skip_unchanged_mode": "on"},
    )
    _tick(svc, range(0, 1), ())
    await svc.run_once()
    [case] = await db_with_migrations.fetch("SELECT id FROM healing_cases")
    _tick(svc, range(0, 2), MASK)
    await svc.run_once()
    assert await book.seen(case["id"]) == 6
    _tick(svc, range(0, 3), ())
    write, svc._signatures.record_window = svc._signatures.record_window, AsyncMock(side_effect=RuntimeError("down"))
    await svc.run_once()
    assert await db_with_migrations.fetchval("SELECT signature_id FROM healing_cases") == signature_id(
        normalize_line(RAW)
    ), "the fixture: the case moves on that tick"
    svc._signatures.record_window = write
    await svc.run_once()
    assert await book.seen(case["id"]) == 9


@pytest.mark.parametrize("fails", [False, True], ids=["written", "write failed"])
async def test_a_case_whose_old_id_has_no_row_counts_the_window_that_moves_it(db_with_migrations, fails):
    """The old id counted nothing, so each of the window's lines is the case's first count of it."""
    book = Ledger(db_with_migrations)
    masked = normalize_line(RAW, MASK)
    await book.lines(masked, 500, at=FIRST_SEEN - timedelta(days=30))
    svc, _, _ = build_watcher(
        db_with_migrations,
        repo=REPO,
        deliverables=[FINDING.replace(LINE, RAW)] * 3,
        section_overrides={"skip_unchanged_mode": "on"},
    )
    _tick(svc, range(0, 1), ())
    await svc.run_once()
    [case] = await db_with_migrations.fetch("SELECT id, signature_id FROM healing_cases")
    await db_with_migrations.execute("DELETE FROM log_signatures WHERE signature_id = $1", case["signature_id"])
    _tick(svc, range(1, 2), MASK)
    if fails:
        write = svc._signatures.record_window
        svc._signatures.record_window = AsyncMock(side_effect=RuntimeError("down"))
        await svc.run_once()
        assert await book.seen(case["id"]) >= 1, "with nothing recorded for it, a case has its own count, never 0"
        svc._signatures.record_window = write
    await svc.run_once()
    moved = await db_with_migrations.fetchval("SELECT signature_id FROM healing_cases")
    assert moved == signature_id(masked), "the fixture: the case moves"
    assert await book.seen(case["id"]) == 3


async def test_a_finding_on_an_id_a_closed_case_was_moved_from_follows_that_case(db_with_migrations):
    """The real watcher: a mask moves the case, the case closes, and the mask is removed again."""
    book = Ledger(db_with_migrations)
    svc, _, _ = build_watcher(
        db_with_migrations,
        repo=REPO,
        deliverables=[FINDING.replace(LINE, RAW)] * 5,
        section_overrides={"skip_unchanged_mode": "on"},
    )
    _tick(svc, range(0, 100), ())
    await svc.run_once()
    _tick(svc, range(100, 101), MASK)
    await svc.run_once()
    [first] = await db_with_migrations.fetch("SELECT id, signature_id FROM healing_cases")
    assert first["signature_id"] == signature_id(normalize_line(RAW, MASK)), "the fixture: the mask moves the case"
    assert (await book.close(first["id"]))["occurrence_count"] == 303

    _tick(svc, range(101, 102), ())
    out = await svc.run_once()
    assert out["action"] == "proposed", out
    [again] = await db_with_migrations.fetch(
        "SELECT id, signature_id, parent_case_id FROM healing_cases WHERE stage <> 'closed'"
    )
    assert again["signature_id"] == signature_id(normalize_line(RAW)), "the fixture: back on the id it opened with"
    assert await book.seen(again["id"]) == 1, "the new case counts the lines of the closed one"
    assert again["parent_case_id"] == first["id"]
    _tick(svc, range(102, 103), ())
    await svc.run_once()
    assert await book.seen(again["id"]) == 4


async def test_a_third_case_follows_the_one_closed_last_not_the_one_closed_on_its_id(db_with_migrations):
    """Case 1 closes on the raw id. Case 2 follows it, a mask moves it, and it closes. The mask is removed."""
    book = Ledger(db_with_migrations)
    svc, _, _ = build_watcher(
        db_with_migrations,
        repo=REPO,
        deliverables=[FINDING.replace(LINE, RAW)] * 5,
        section_overrides={"skip_unchanged_mode": "on"},
    )

    async def tick(number: int, masks: Any) -> Any:
        _tick(svc, range(number, number + 1), masks)
        await svc.run_once()
        [case] = await db_with_migrations.fetch(
            "SELECT id, signature_id, parent_case_id FROM healing_cases WHERE stage <> 'closed'"
        )
        return case

    raw = signature_id(normalize_line(RAW))
    first = await tick(0, ())
    await book.close(first["id"])
    second = await tick(1, ())
    assert second["parent_case_id"] == first["id"]
    moved = await tick(2, MASK)
    assert moved["id"] == second["id"] and moved["signature_id"] != raw, "the fixture: the mask moves case 2"
    await book.close(second["id"])
    third = await tick(3, ())
    assert third["signature_id"] == raw, "the fixture: back on the id case 1 closed on"
    assert third["parent_case_id"] == second["id"], "case 3 follows case 1, not the case closed last"


async def test_which_closed_case_a_finding_on_an_id_follows(ledger):
    """The one closed last on the id or moved from it; never an open one, another repository's, or one another
    origin's was moved from."""
    earlier = signature_id(normalize_line(LINE))
    find = ledger.cases.last_closed_case_keyed_on

    async def moved(**over: Any) -> str:
        case_id = await ledger.open(**over)
        await ledger.move(case_id, RENAMED)
        return case_id

    await ledger.close(await moved(repo="owner/other"))
    await ledger.close(await moved(origin=Origin.ALERT))
    unrelated = await ledger.open(RENAMED)
    await ledger.db.execute(
        "INSERT INTO healing_case_events (case_id, event, to_stage, detail)"
        " VALUES ($1, 'recurred', 'tracked', jsonb_build_object('from_signature_id', $2::text))",
        unrelated,
        earlier,
    )
    await ledger.close(unrelated)
    from_another_id = await ledger.open(RAW)
    await ledger.move(from_another_id, RENAMED)
    await ledger.close(from_another_id)
    still_open = await moved()
    assert await find(earlier, repo=REPO) is None
    older = await moved()
    on_it = await ledger.open()
    # Closed in the reverse of the order they were opened in: the last one closed is never the newest.
    for closing in (on_it, older, still_open):
        await ledger.close(closing)
        found = await find(earlier, repo=REPO)
        assert found is not None and found["id"] == closing, "the one closed last"


async def test_a_ledger_of_one_line_is_the_count_whatever_analyses_reported(ledger):
    """The bound is one line, not two: the ledger's count wins over a larger own one from its first line on."""
    await ledger.lines(LINE, 1)
    case_id = await ledger.open()
    await ledger.service.record_recurrence(case_id, occurrences=4)
    assert await ledger.seen(case_id) == 1


async def test_a_move_never_counts_on_from_below_an_empty_row(ledger):
    """More lines claimed than the row holds (a write another tick made meanwhile): no start below 0."""
    await ledger.lines(LINE, 3)
    case_id = await ledger.open()
    await ledger.lines(RENAMED, 2)
    template = normalize_line(RENAMED)
    await ledger.service.rekey_signature(
        case_id, signature_id=signature_id(template), signature=template, moved_lines=7
    )
    assert await ledger.seen(case_id) == 5, "3 under the old id and the 2 the new one holds"


async def test_a_regression_whose_line_has_no_row_yet_counts_on_from_its_opening(ledger):
    parent = await ledger.open()
    await ledger.close(parent)
    child = await ledger.open(parent_case_id=parent)
    assert await ledger.seen(child) == 1
    await ledger.lines(LINE, 6)
    assert await ledger.seen(child) == 7


async def test_only_a_case_with_a_parent_keeps_a_total_at_its_opening(ledger):
    """Nothing reads one on a case that counts its signature's whole history."""
    await ledger.lines(LINE, 5)
    parent = await ledger.open()
    await ledger.close(parent)
    child = await ledger.open(parent_case_id=parent)
    kept = {
        row["case_id"]: row["lines"]
        for row in await ledger.db.fetch(
            "SELECT case_id, detail ->> 'signature_lines' AS lines FROM healing_case_events WHERE event = 'opened'"
        )
    }
    assert kept == {parent: None, child: "5"}


async def test_a_closed_case_keeps_the_count_it_closed_with(ledger):
    await ledger.lines(LINE, 20)
    case_id = await ledger.open(tracker=None)
    await ledger.service.attach_tracker(case_id, TrackerRef("linear", "ENG-1", "https://tracker.test/ENG-1"))
    raw = "SELECT occurrence_count FROM healing_cases WHERE id = $1"
    assert await ledger.db.fetchval(raw, case_id) == 1, "only closing writes the ledger's count on the row"
    closed = await ledger.close(case_id)
    assert closed["occurrence_count"] == 20, "closing dropped the count back to the row's own"
    await ledger.lines(LINE, 9, at=FIRST_SEEN + timedelta(days=1))
    assert await ledger.seen(case_id) == 20, "a closed case is frozen"


async def test_a_regression_counts_from_its_own_opening(ledger):
    """The lines its parent answered for do not accept the next attempt after one more line."""
    await ledger.lines(LINE, 500)
    parent = await ledger.open()
    await ledger.close(parent)
    await ledger.lines(LINE, 3, at=FIRST_SEEN + timedelta(days=9))
    child = await ledger.open(parent_case_id=parent)
    assert await ledger.seen(child) == 1
    await ledger.lines(LINE, 11, at=FIRST_SEEN + timedelta(days=10))
    assert await ledger.seen(child) == 12

    [row] = [r for r in await _proposal_rows(ledger) if r["id"] == child]
    assert row["seen_since"] == row["detected_at"], "its count starts at its opening, not at the line's first sighting"

    await ledger.db.execute("UPDATE log_signatures SET occurrence_count = 2")
    assert await ledger.seen(child) == 1, "a ledger that lost lines since the opening says nothing about the case"


async def test_a_count_past_the_column_s_range_can_still_be_read_and_closed(ledger):
    """The ledger counts in BIGINT, a case in INTEGER."""
    await ledger.lines(LINE, 5)
    case_id = await ledger.open()
    await ledger.db.execute("UPDATE log_signatures SET occurrence_count = 3000000000")
    assert await ledger.seen(case_id) == 2**31 - 1
    assert (await ledger.close(case_id))["occurrence_count"] == 2**31 - 1


async def test_a_regression_opened_before_its_start_was_kept_has_its_own_count(ledger):
    await ledger.lines(LINE, 500)
    parent = await ledger.open()
    await ledger.close(parent)
    child = await ledger.open(parent_case_id=parent)
    await ledger.db.execute(
        "UPDATE healing_case_events SET detail = detail - 'signature_lines' WHERE case_id = $1", child
    )
    assert await ledger.seen(child) == 1


async def test_an_owner_reads_the_count_and_since_when(ledger):
    await ledger.lines(LINE, 400)
    await ledger.open()
    [row] = await _proposal_rows(ledger)
    proposal = case_proposal(row)
    assert "seen 400 times since 2026-09-01" in proposal.details, proposal.details
    assert proposal.extra["occurrences"] == 400
