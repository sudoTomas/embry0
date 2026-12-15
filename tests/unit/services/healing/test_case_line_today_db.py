"""Confirm-healed and the watcher read a case's line under today's rules from its raw samples (#835).

Real repositories on Postgres. A stack masks record ids, the watcher opens a
case on the masked line, the fix deploys, and the stack then removes, renames
or narrows the mask while the error goes on. On main the case's template looks
unchanged under today's rules, so it counts as settled, nothing it fits is
seen, and it is confirmed healed. The pure half is ``test_case_line_today.py``.
"""

from __future__ import annotations

import inspect
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from embry0.services.healing.confirm_sweep import ConfirmHealedSweep
from embry0.services.healing.lifecycle import ResolutionPath
from embry0.services.healing.service import HealingCaseService, TrackerRef
from embry0.services.log_signatures import LogCluster, compile_masks, normalize_line, signature_id
from embry0.storage.database import DatabasePool
from embry0.storage.repositories.healing_cases import HealingCasesRepository
from embry0.storage.repositories.log_signatures import LogSignaturesRepository
from tests.unit.services.healing.test_watcher_repeat_findings_db import (
    _FIRST_IDS,
    _WARNING,
    _template_before_the_correlation_rule,
)
from tests.unit.services.healing.watcher_harness import _as_entries, build_watcher

pytestmark = pytest.mark.requires_postgres

REPO = "owner/repo"
LINE = "WARN c.e.payments.SettlementClient : settlement refused for record {rid}: merchant suspended"
FIRST, SECOND, THIRD = "rec_k3v8q2m7x4n9p1z6w5t2r8y3", "rec_p9x2m4k7q1w2e3r4t5y6u7i8", "rec_z8y7x6w5v4u3t2s1r0q9p8o7"
MASK = {"pattern": r"\brec_[a-z0-9]{24}\b", "replacement": "<record>"}
RENAMED = {"pattern": r"\brec_[a-z0-9]{24}\b", "replacement": "<settlement>"}
NARROWED = {"pattern": r"\brec_[a-z]{24}\b", "replacement": "<record>"}
STORED = normalize_line(LINE.format(rid=FIRST), compile_masks([MASK]))
HOUR = timedelta(hours=1)


def _service(db: DatabasePool) -> HealingCaseService:
    return HealingCaseService(HealingCasesRepository(db))


async def _record(
    db: DatabasePool, template: str, *, at: datetime, lines: int = 1, samples: list[str] | None = None
) -> None:
    await LogSignaturesRepository(db).record_window(
        [
            LogCluster(
                signature_id=signature_id(template),
                template=template,
                count=lines,
                samples=list(samples or []),
                first_seen=at,
                last_seen=at + timedelta(minutes=10),
            )
        ],
        repo=REPO,
        observed_at=at,
    )


async def _opened_and_deployed(db: DatabasePool, now: datetime, *, history: bool = True) -> str:
    """#835's steps 1-3: a case on the masked line, seen in each hourly tick of the two days up to an hour before the
    fix, its first sightings kept as the row's samples; the fix six hours ago, past its three-hour window."""
    service = _service(db)
    case = await service.open_case(
        repo=REPO,
        origin="watcher",
        title="Settlement refused",
        signature=STORED,
        signature_id=signature_id(STORED),
        signature_source="evidence",
        tracker=TrackerRef("linear", "ENG-41", "https://linear.test/ENG-41"),
        at=now - 3 * 24 * HOUR,
    )
    if history:
        for hour in range(48):
            await _record(
                db,
                STORED,
                at=now - 54 * HOUR + hour * HOUR,
                samples=[LINE.format(rid=FIRST), LINE.format(rid=FIRST)] if hour == 0 else None,
            )
    case_id = str(case["id"])
    await service.record_merge(case_id, merge_sha="m-1", resolution_path=ResolutionPath.EMBRY0, at=now - 7 * HOUR)
    await service.record_deploy(case_id, sha="d-1", marker_at=now - 6 * HOUR)
    return case_id


def _sweep(db: DatabasePool, masks: list[dict[str, str]], *, at: datetime | None = None) -> ConfirmHealedSweep:
    return ConfirmHealedSweep(
        cases_repo=HealingCasesRepository(db),
        cases_service=_service(db),
        signatures_repo=LogSignaturesRepository(db),
        config=SimpleNamespace(watcher_repo=REPO),
        commenter=AsyncMock(),
        clock=(lambda: at) if at is not None else None,
        signature_masks=AsyncMock(return_value=masks),
    )


async def _verdicts(db: DatabasePool, case_id: str) -> list[str]:
    case = await _service(db).get(case_id)
    assert case is not None
    return [e["detail"]["updates"]["healed_verdict"] for e in case["events"] if e["event"] == "verdict_recorded"]


async def _fire(db: DatabasePool, now: datetime, masks: list[dict[str, str]], rids: list[str]) -> None:
    """#835's step 4: the watcher reads the same error with other record ids, under the stack's masks now."""
    await _fire_lines(
        db, now, masks, [LINE.format(rid=rid) for rid in rids] + ["ERROR unrelated a", "ERROR unrelated b"]
    )


async def _fire_lines(db: DatabasePool, now: datetime, masks: list[dict[str, str]], lines: list[str]) -> None:
    svc, linear, _ = build_watcher(
        db, repo=REPO, deliverables=["NO_ISSUE\nRATIONALE: known"], watcher_signature_masks=masks
    )
    for key in ("ENG-41", "ENG-42"):
        linear.states[key] = "backlog"
    svc._fetch_log_entries = AsyncMock(return_value=_as_entries(lines, base=now - 2 * HOUR))  # type: ignore[method-assign]
    await svc.run_once()


async def test_a_case_whose_mask_was_removed_is_not_healed(db_with_migrations: DatabasePool) -> None:
    """#835's reproduction: the mask removed after the case opened, the error going on with other record ids."""
    db = db_with_migrations
    now = datetime.now(UTC)
    case_id = await _opened_and_deployed(db, now)
    await _fire(db, now, [], [SECOND, THIRD])

    tally = await _sweep(db, []).run_once()
    verdicts = await _verdicts(db, case_id)
    assert tally["healed"] == 0 and verdicts == ["inconclusive"], (
        f"a case whose stack removed the mask it was opened under was judged {verdicts} ({tally})"
    )


async def test_a_case_whose_mask_was_narrowed_is_not_healed(db_with_migrations: DatabasePool) -> None:
    db = db_with_migrations
    now = datetime.now(UTC)
    case_id = await _opened_and_deployed(db, now)
    await _fire(db, now, [NARROWED], [SECOND, THIRD])

    await _sweep(db, [NARROWED]).run_once()
    assert await _verdicts(db, case_id) == ["inconclusive"], "a narrowed mask left the case settled"


async def test_a_case_whose_mask_was_renamed_follows_its_line_and_is_not_healed(
    db_with_migrations: DatabasePool,
) -> None:
    """The placeholder renamed: the error goes on under the new one. The watcher moves the case to that line, and
    confirm-healed reads its sightings since the fix."""
    db = db_with_migrations
    now = datetime.now(UTC)
    case_id = await _opened_and_deployed(db, now)
    await _fire(db, now, [RENAMED], [SECOND, THIRD])
    renamed = STORED.replace("<record>", "<settlement>")
    case = await _service(db).get(case_id)
    assert case is not None and case["signature_id"] == signature_id(renamed), (
        f"the watcher did not move the case to its renamed line: {case and case['signature_id']}"
    )

    tally = await _sweep(db, [RENAMED]).run_once()
    assert await _verdicts(db, case_id) == ["not_healed"], f"the renamed line fired since the fix: {tally}"


async def test_a_case_whose_mask_was_renamed_is_not_healed_before_the_watcher_moves_it(
    db_with_migrations: DatabasePool,
) -> None:
    """The sweep reads the case's line today itself: the renamed line, recorded since the fix, is a sighting."""
    db = db_with_migrations
    now = datetime.now(UTC)
    case_id = await _opened_and_deployed(db, now)
    await _record(db, STORED.replace("<record>", "<settlement>"), at=now - 2 * HOUR, lines=2)

    await _sweep(db, [RENAMED]).run_once()
    assert await _verdicts(db, case_id) == ["not_healed"], "the case's line today fired since the fix and was not read"


async def test_an_unchanged_mask_leaves_a_silent_case_healed(db_with_migrations: DatabasePool) -> None:
    """The guard: nothing changed, the line went quiet at the fix, so the case is healed as before."""
    db = db_with_migrations
    now = datetime.now(UTC)
    case_id = await _opened_and_deployed(db, now)
    await _sweep(db, [MASK]).run_once()
    assert await _verdicts(db, case_id) == ["healed"], "a case whose mask is unchanged was not judged healed"


async def test_a_case_whose_line_was_never_recorded_is_not_healed(db_with_migrations: DatabasePool) -> None:
    """No row for any id it has had: its silence says nothing. On main it waits seven days and reads healed."""
    db = db_with_migrations
    now = datetime.now(UTC)
    case_id = await _opened_and_deployed(db, now, history=False)
    await _sweep(db, [MASK], at=now + 7 * 24 * HOUR).run_once()
    verdicts = await _verdicts(db, case_id)
    assert verdicts == ["inconclusive"], f"a case never recorded was judged {verdicts} after seven days"
    case = await _service(db).get(case_id)
    assert case is not None
    [event] = [e for e in case["events"] if e["event"] == "verdict_recorded"]
    assert event["detail"]["updates"]["verdict_evidence"].get("unsettled_by") == ["no_row"], event


async def test_samples_that_read_as_two_lines_leave_the_case_and_read_both(db_with_migrations: DatabasePool) -> None:
    """The mask removed and the row's samples two records: today they are two lines, and the window shows both.
    The case stays where it is, either line firing since the fix is a sighting, and another case the same tick
    still follows its own line (#793's move)."""
    db = db_with_migrations
    now = datetime.now(UTC)
    case_id = await _opened_and_deployed(db, now, history=False)
    await _record(db, STORED, at=now - 30 * HOUR, lines=40, samples=[LINE.format(rid=FIRST), LINE.format(rid=SECOND)])
    other_line = _WARNING.format(n=0, id=_FIRST_IDS[0])
    other_stored = _template_before_the_correlation_rule(_WARNING.format(n=0, id="lp1a2b3c-d4e5f6g7"))
    other = await _service(db).open_case(
        repo=REPO,
        origin="watcher",
        title="Stock lookups fail",
        signature=other_stored,
        signature_id=signature_id(other_stored),
        signature_source="evidence",
        tracker=TrackerRef("linear", "ENG-42", "https://linear.test/ENG-42"),
        at=now - 3 * 24 * HOUR,
    )
    await _fire_lines(db, now, [], [LINE.format(rid=FIRST), LINE.format(rid=SECOND), other_line])
    case = await _service(db).get(case_id)
    assert case is not None and case["signature_id"] == signature_id(STORED), "a case moved to one of two lines"
    moved = await _service(db).get(str(other["id"]))
    assert moved is not None and moved["signature_id"] == signature_id(normalize_line(other_line)), (
        "another case did not follow its line in the tick that read a case with two lines today"
    )

    await _sweep(db, []).run_once()
    assert await _verdicts(db, case_id) == ["not_healed"], "a line the case's samples give today fired unread"


async def test_a_case_whose_own_line_still_fires_is_not_moved(db_with_migrations: DatabasePool) -> None:
    """The mask narrowed to records of letters only: the case's sample (a record with digits) reads raw today, but
    records of letters still give the case's own line, and the window shows it. The case stays on its line."""
    db = db_with_migrations
    now = datetime.now(UTC)
    case_id = await _opened_and_deployed(db, now)
    letters = "rec_" + "abcdefghijklmnopqrstuvwx"
    await _fire_lines(db, now, [NARROWED], [LINE.format(rid=letters), LINE.format(rid=FIRST), "ERROR unrelated c"])
    case = await _service(db).get(case_id)
    assert case is not None and case["signature_id"] == signature_id(STORED), (
        "a case whose own line fires in the window was moved to its raw sample's line"
    )


async def test_a_proposal_on_a_case_s_line_today_is_a_recurrence_not_a_draft(db_with_migrations: DatabasePool) -> None:
    """The mask removed; the case's samples give two lines, so it cannot move. A proposal about one of them is
    counted on the case: no new draft. On main a new draft is filed."""
    db = db_with_migrations
    now = datetime.now(UTC)
    case_id = await _opened_and_deployed(db, now, history=False)
    await _record(db, STORED, at=now - 30 * HOUR, lines=40, samples=[LINE.format(rid=FIRST), LINE.format(rid=SECOND)])
    quote = LINE.format(rid=SECOND)
    proposal = (
        "TITLE: Settlements refused for suspended merchants\nSEVERITY: medium\nFINGERPRINT: settlement refused\n"
        f"RATIONALE: recurring\nBODY:\n## Evidence\n```\n{quote}\n```\n## Impact\nPayouts wait."
    )
    svc, linear, _ = build_watcher(db, repo=REPO, deliverables=[proposal], watcher_signature_masks=[])
    linear.states["ENG-41"] = "backlog"
    svc._fetch_log_entries = AsyncMock(  # type: ignore[method-assign]
        return_value=_as_entries([quote, quote, "ERROR unrelated a"], base=now - HOUR)
    )
    out = await svc.run_once()
    assert out["action"] == "skipped_duplicate" and not linear.created, (
        f"a proposal on the case's own line today was filed again: {out['action']}, {linear.created}"
    )
    case = await _service(db).get(case_id)
    assert case is not None and any(e["event"] == "recurrence" for e in case["events"]), (
        "the recurrence was not counted"
    )


def _reads(db: DatabasePool, monkeypatch: pytest.MonkeyPatch, needle: str) -> list[str]:
    reads: list[str] = []
    fetch = db.fetch

    async def counting(query: str, *args: Any) -> Any:
        if needle in query:
            reads.append(query)
        return await fetch(query, *args)

    monkeypatch.setattr(db, "fetch", counting)
    return reads


async def test_the_sweep_reads_samples_once_for_a_stack_s_cases(
    db_with_migrations: DatabasePool, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = db_with_migrations
    now = datetime.now(UTC)
    for _ in range(3):
        await _opened_and_deployed(db, now)
    assert "samples_of" in dir(LogSignaturesRepository), "the signature memory cannot give a case's raw samples"
    reads = _reads(db, monkeypatch, "jsonb_array_elements_text(sample_lines)")
    await _sweep(db, [MASK]).run_once()
    assert len(reads) == 1, f"the samples were read {len(reads)} times for three cases of one stack"


async def test_the_watcher_reads_a_case_s_samples_once(
    db_with_migrations: DatabasePool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A row's samples never change once written, so the watcher keeps them: a second tick reads none."""
    db = db_with_migrations
    now = datetime.now(UTC)
    await _opened_and_deployed(db, now)
    reads = _reads(db, monkeypatch, "jsonb_array_elements_text(sample_lines)")
    svc, linear, _ = build_watcher(
        db, repo=REPO, deliverables=["NO_ISSUE\nRATIONALE: known"] * 2, watcher_signature_masks=[MASK]
    )
    linear.states["ENG-41"] = "backlog"
    svc._fetch_log_entries = AsyncMock(  # type: ignore[method-assign]
        return_value=_as_entries([LINE.format(rid=SECOND), "ERROR unrelated a", "ERROR unrelated b"], base=now - HOUR)
    )
    await svc.run_once()
    await svc.run_once()
    assert len(reads) == 1, f"the watcher read a case's samples {len(reads)} times over two ticks"
    assert inspect.iscoroutinefunction(LogSignaturesRepository.samples_of)
