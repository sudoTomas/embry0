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

import pytest

from embry0.api._watcher_helpers import _watcher_auto_acceptor
from embry0.api.v1 import cases as cases_api
from embry0.services.healing.lifecycle import Origin, ResolutionPath, SignatureSource
from embry0.services.healing.service import HealingCaseService, TrackerRef
from embry0.services.log_signatures import LogCluster, LogEntry, normalize_line, signature_id
from embry0.services.proposals import case_proposal
from embry0.storage.repositories.healing_cases import HealingCasesRepository
from embry0.storage.repositories.log_signatures import LogSignaturesRepository
from embry0.storage.repositories.proposals import ProposalsRepository
from tests.unit.services.healing.watcher_harness import build_watcher

pytestmark = [pytest.mark.requires_postgres, pytest.mark.asyncio]

REPO = "owner/repo"
LINE = "ERROR export worker: column thread_ref does not exist"
FIRST_SEEN = datetime(2026, 9, 1, 12, 0, tzinfo=UTC)

FINDING = (
    "TITLE: The export job reads a column that does not exist\nSEVERITY: high\nRATIONALE: deterministic\n"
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
        "INSERT INTO watcher_stacks (repo, logql, enabled) VALUES ($1, $2, TRUE)", REPO, '{app="x"}'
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


async def test_a_rekeyed_case_keeps_its_count_and_counts_no_line_twice(ledger):
    """The window read again at a rule change is in both rows, so they are not summed."""
    renamed = "ERROR export worker: column <column> does not exist"
    await ledger.lines(LINE, 30)
    case_id = await ledger.open()
    template = normalize_line(renamed)
    await ledger.lines(renamed, 3)
    await ledger.service.rekey_signature(case_id, signature_id=signature_id(template), signature=template)
    assert await ledger.seen(case_id) == 30, "the count fell, or lines in both rows were added up"
    await ledger.lines(renamed, 40, at=FIRST_SEEN + timedelta(hours=1))
    assert await ledger.seen(case_id) == 43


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
