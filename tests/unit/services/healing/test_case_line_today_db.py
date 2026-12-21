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

from embry0.services.healing import confirm_sweep as confirm_sweep_module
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


async def _fire_lines(
    db: DatabasePool, now: datetime, masks: list[dict[str, str]], lines: list[str], *, base: datetime | None = None
) -> None:
    svc, linear, _ = build_watcher(
        db, repo=REPO, deliverables=["NO_ISSUE\nRATIONALE: known"], watcher_signature_masks=masks
    )
    for key in ("ENG-41", "ENG-42"):
        linear.states[key] = "backlog"
    svc._fetch_log_entries = AsyncMock(return_value=_as_entries(lines, base=base or now - 2 * HOUR))  # type: ignore[method-assign]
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


# ---- the first review of #835: a move onto one record's line ----------------------------------------------------

LETTERS = "rec_abcdefghijklmnopqrstuvwx"
#: A mask the release can no longer compile (a look-ahead): the watcher and the sweep both read it as no masks.
BROKEN = {"pattern": r"\brec_[a-z0-9]{24}(?=:)", "replacement": "<record>"}
RENAMED_NARROWED = {"pattern": r"\brec_[a-z]{24}\b", "replacement": "<settlement>"}


async def _moved_on_one_record(
    db: DatabasePool, now: datetime, masks: list[dict[str, str]], samples: list[str], *, after: list[str]
) -> tuple[str, str]:
    """The review's P1: a case opened on the masked line, its row's samples one record, seen hourly for a day. The
    stack changes the mask 30 hours before the fix; from then that record's line reads as today's rules make it, hourly
    up to the fix, and a tick that shows it (and not the case's line) moves the case to it. The fix deploys six hours
    ago; the record it names stops there, while ``after`` records go on. Returns the case and the line it moved to."""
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
    for hour in range(24):
        await _record(db, STORED, at=now - 54 * HOUR + hour * HOUR, samples=samples if hour == 0 else None)
    case_id = str(case["id"])
    await service.record_merge(case_id, merge_sha="m-1", resolution_path=ResolutionPath.EMBRY0, at=now - 7 * HOUR)
    await service.record_deploy(case_id, sha="d-1", marker_at=now - 6 * HOUR)
    try:
        compiled = compile_masks(masks)
    except Exception:  # noqa: BLE001 - a set that does not compile is none, for the watcher and the sweep alike
        compiled = ()
    today = normalize_line(samples[0], compiled)
    for hour in range(23):
        await _record(db, today, at=now - 30 * HOUR + hour * HOUR, samples=samples if hour == 0 else None)
    await _fire_lines(db, now, masks, [samples[0], "ERROR unrelated a", "ERROR unrelated b"], base=now - 8 * HOUR)
    for record in after:
        await _record(db, normalize_line(LINE.format(rid=record), compiled), at=now - 3 * HOUR, lines=4)
    return case_id, today


async def _unsettled_by(db: DatabasePool, case_id: str) -> Any:
    case = await _service(db).get(case_id)
    assert case is not None
    events = [e for e in case["events"] if e["event"] == "verdict_recorded"]
    return events[-1]["detail"]["updates"]["verdict_evidence"].get("unsettled_by") if events else None


@pytest.mark.parametrize(
    ("masks", "samples"),
    [
        ([], [LINE.format(rid=FIRST)] * 2),
        ([], [LINE.format(rid=FIRST)] * 3),
        ([NARROWED], [LINE.format(rid=FIRST)] * 2),
        ([BROKEN], [LINE.format(rid=FIRST)] * 2),
        ([RENAMED_NARROWED], [LINE.format(rid=LETTERS)] * 2),
    ],
    ids=["removed", "removed-a-retried-record", "narrowed", "no-longer-compiles", "renamed-and-narrowed"],
)
async def test_a_case_moved_to_one_record_s_line_is_never_healed_while_others_go_on(
    db_with_migrations: DatabasePool, masks: list[dict[str, str]], samples: list[str]
) -> None:
    """The review's P1 and its variants: the case's samples are one record, so the line they give today carries that
    record's id (or, renamed and narrowed, a placeholder only that record's ids fit). The watcher moves the case to it,
    the record stops at the fix, and the error goes on for other records. Before this round the case read healed four
    hours after the fix, `main` four days after it; it is never settled now, so silence reads inconclusive."""
    db = db_with_migrations
    now = datetime.now(UTC)
    case_id, today = await _moved_on_one_record(db, now, masks, samples, after=[SECOND, THIRD])
    case = await _service(db).get(case_id)
    assert case is not None and case["signature_id"] == signature_id(today), (
        f"the fixture: the watcher did not move the case to its one record's line: {case and case['signature_id']}"
    )
    tally = await _sweep(db, masks).run_once()
    verdicts = await _verdicts(db, case_id)
    assert verdicts == ["inconclusive"], (
        f"a case moved to one record's line read {verdicts} while other records' error went on ({tally})"
    )
    assert "moved_on_line_today" in (await _unsettled_by(db, case_id) or []), await _unsettled_by(db, case_id)


PARTY = {"pattern": r"\bmerchant\b", "replacement": "<party>"}


async def test_a_later_move_by_the_stored_template_keeps_the_line_today_mark(db_with_migrations: DatabasePool) -> None:
    """The second review's Q3: the mask removed, the case moved to its one record's line (marked). Eighteen hours
    before the fix a mask is added, so #793 moves the case on to that record's line with the new placeholder, a move
    that is not marked. The case is still one record's: the mark is read from every move it made, not its latest."""
    db = db_with_migrations
    now = datetime.now(UTC)
    case_id, raw = await _moved_on_one_record(db, now, [], [LINE.format(rid=FIRST)] * 2, after=[])
    party = normalize_line(LINE.format(rid=FIRST), compile_masks([PARTY]))
    for hour in range(12):
        await _record(
            db, party, at=now - 18 * HOUR + hour * HOUR, samples=[LINE.format(rid=FIRST)] if hour == 0 else None
        )
    await _fire_lines(
        db, now, [PARTY], [LINE.format(rid=FIRST), "ERROR unrelated a", "ERROR unrelated b"], base=now - 7 * HOUR
    )
    case = await _service(db).get(case_id)
    assert case is not None and case["signature_id"] == signature_id(party), (
        f"the fixture: #793 did not move the case on from {raw!r}: it is on {case and case['signature']!r}"
    )
    for record in (SECOND, THIRD):
        await _record(db, normalize_line(LINE.format(rid=record), compile_masks([PARTY])), at=now - 3 * HOUR, lines=4)
    await _sweep(db, [PARTY]).run_once()
    verdicts = await _verdicts(db, case_id)
    assert verdicts == ["inconclusive"], (
        f"a case moved to one record's line and then on by #793 read {verdicts} while other records went on"
    )
    assert "moved_on_line_today" in (await _unsettled_by(db, case_id) or []), await _unsettled_by(db, case_id)


@pytest.mark.parametrize(
    ("fixed", "expected"), [(True, "healed"), (False, "not_healed")], ids=["fix-works", "fix-fails"]
)
async def test_a_move_by_the_stored_template_after_a_mask_added_is_not_marked(
    db_with_migrations: DatabasePool, fixed: bool, expected: str
) -> None:
    """The second review's Q8, the mark's other side: a mask added 30 hours before the fix. The case's stored
    template, read again, is the window's line, so #793 moves it, not its line today, and the move is not marked. A
    fix that works reads healed, as on `main`; one that does nothing reads not healed."""
    db = db_with_migrations
    now = datetime.now(UTC)
    masks = [MASK, PARTY]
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
    case_id = str(case["id"])
    for hour in range(24):
        await _record(
            db, STORED, at=now - 54 * HOUR + hour * HOUR, samples=[LINE.format(rid=FIRST)] * 2 if hour == 0 else None
        )
    await service.record_merge(case_id, merge_sha="m-1", resolution_path=ResolutionPath.EMBRY0, at=now - 7 * HOUR)
    await service.record_deploy(case_id, sha="d-1", marker_at=now - 6 * HOUR)
    added = normalize_line(LINE.format(rid=FIRST), compile_masks(masks))
    for hour in range(23):
        await _record(
            db, added, at=now - 30 * HOUR + hour * HOUR, samples=[LINE.format(rid=FIRST)] if hour == 0 else None
        )
    await _fire_lines(
        db, now, masks, [LINE.format(rid=FIRST), "ERROR unrelated a", "ERROR unrelated b"], base=now - 8 * HOUR
    )
    moved = await service.get(case_id)
    assert moved is not None and moved["signature_id"] == signature_id(added), (
        f"the fixture: #793 did not move the case to its line with the added mask: {moved and moved['signature']!r}"
    )
    if not fixed:
        await _record(db, normalize_line(LINE.format(rid=SECOND), compile_masks(masks)), at=now - 3 * HOUR, lines=4)
    await _sweep(db, masks).run_once()
    verdicts = await _verdicts(db, case_id)
    assert verdicts == [expected], (
        f"a case #793 moved after a mask added, its fix {'working' if fixed else 'failing'}, read {verdicts}"
    )


async def test_a_renamed_placeholder_s_working_fix_reads_inconclusive(db_with_migrations: DatabasePool) -> None:
    """The cost of the guard above: the placeholder renamed, the watcher moves the case to the renamed line, and the
    fix works. The case cannot be told from one moved onto one record's line (a rename can narrow the mask too), so
    it reads inconclusive. `main` reads it healed four days after the fix; before this round it read healed at +4 h."""
    db = db_with_migrations
    now = datetime.now(UTC)
    case_id, today = await _moved_on_one_record(db, now, [RENAMED], [LINE.format(rid=FIRST)] * 2, after=[])
    assert today == STORED.replace("<record>", "<settlement>"), "the fixture: the line today is the renamed one"
    await _sweep(db, [RENAMED]).run_once()
    verdicts = await _verdicts(db, case_id)
    assert verdicts == ["inconclusive"], f"a case moved on its line today read {verdicts}"


@pytest.mark.parametrize(
    ("narrowed", "sample", "others", "expected"),
    [
        (NARROWED, LETTERS, (SECOND, THIRD), "inconclusive"),
        (
            {"pattern": r"\brec_[a-m]{24}\b", "replacement": "<record>"},
            "rec_abcdefghijklmabcdefghijk",
            ("rec_nopqrstuvwxyznopqrstuvw", "rec_zyxwvutsrqponzyxwvutsrqp"),
            "healed",
        ),
    ],
    ids=["other-ids-hold-a-digit", "other-ids-hold-none"],
)
async def test_a_narrowed_mask_that_still_fits_the_samples_is_seen_only_through_similar_lines(
    db_with_migrations: DatabasePool, narrowed: dict[str, str], sample: str, others: tuple[str, str], expected: str
) -> None:
    """#835's known limit, and what #833's similar lines make of it: the mask narrowed so that the row's samples (one
    record) still fit it. Its line today is its stored template, so the case is settled, and the records that no
    longer fit read raw and are not its lines. Where their ids hold a digit, their lines are similar to the case's
    (its placeholder and their id both outline to one token), so silence is inconclusive. Where they hold none, the
    case reads healed when its window passes, four days after the fix, as on `main`: the limit that remains."""
    db = db_with_migrations
    now = datetime.now(UTC)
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
    for hour in range(24):
        await _record(
            db, STORED, at=now - 54 * HOUR + hour * HOUR, samples=[LINE.format(rid=sample)] if hour == 0 else None
        )
    case_id = str(case["id"])
    await service.record_merge(case_id, merge_sha="m-1", resolution_path=ResolutionPath.EMBRY0, at=now - 7 * HOUR)
    await service.record_deploy(case_id, sha="d-1", marker_at=now - 6 * HOUR)
    for record in others:
        await _record(db, normalize_line(LINE.format(rid=record), compile_masks([narrowed])), at=now - 3 * HOUR)
    await _sweep(db, [narrowed], at=now + 5 * 24 * HOUR).run_once()
    verdicts = await _verdicts(db, case_id)
    assert verdicts == [expected], f"a narrowed mask the samples still fit read {verdicts}: say so where it is listed"


async def test_a_stack_s_samples_are_its_own(db_with_migrations: DatabasePool) -> None:
    """The review's K1: two stacks share a line and so its signature id, each with its own samples; the other stack
    has a line of its own too. Only this stack's rows are read."""
    db = db_with_migrations
    now = datetime.now(UTC)
    mine, theirs = LINE.format(rid=FIRST), LINE.format(rid=SECOND)
    only_theirs = normalize_line("ERROR c.e.Billing : invoice run failed")
    await _record(db, STORED, at=now - HOUR, samples=[mine])
    await LogSignaturesRepository(db).record_window(
        [
            LogCluster(
                signature_id=signature_id(template),
                template=template,
                count=1,
                samples=[sample],
                first_seen=now - HOUR,
                last_seen=now - HOUR,
            )
            for template, sample in ((STORED, theirs), (only_theirs, "ERROR c.e.Billing : invoice run failed"))
        ],
        repo="owner/other",
        observed_at=now - HOUR,
    )
    read = getattr(LogSignaturesRepository(db), "samples_of", None)
    asked = [signature_id(STORED), signature_id(only_theirs)]
    found = await read(asked, repo=REPO) if read is not None else {}
    assert found == {signature_id(STORED): [mine]}, f"a stack's samples were read as {found}"


async def test_a_samples_read_that_fails_holds_the_stack_s_cases(
    db_with_migrations: DatabasePool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The review's K3: the samples cannot be read this sweep. The stack's cases wait for the next one; read as no
    samples, every case would be one never recorded, a final inconclusive on one failed read."""
    db = db_with_migrations
    now = datetime.now(UTC)
    case_id = await _opened_and_deployed(db, now)
    monkeypatch.setattr(
        LogSignaturesRepository, "samples_of", AsyncMock(side_effect=ConnectionError("down")), raising=False
    )
    tally = await _sweep(db, [MASK]).run_once()
    verdicts = await _verdicts(db, case_id)
    assert verdicts == [], f"a sweep that could not read the samples decided the case: {verdicts} ({tally})"


async def _proposal(db: DatabasePool, now: datetime, quote: str, *, svc: Any = None) -> tuple[Any, Any]:
    proposal = (
        "TITLE: Settlements refused for suspended merchants\nSEVERITY: medium\nFINGERPRINT: settlement refused\n"
        f"RATIONALE: recurring\nBODY:\n## Evidence\n```\n{quote}\n```\n## Impact\nPayouts wait."
    )
    if svc is None:
        svc, linear, _ = build_watcher(db, repo=REPO, deliverables=[proposal], watcher_signature_masks=[])
        for key in ("ENG-41", "ENG-42"):
            linear.states[key] = "backlog"
    svc._fetch_log_entries = AsyncMock(  # type: ignore[method-assign]
        return_value=_as_entries([quote, quote, "ERROR unrelated a"], base=now - HOUR)
    )
    return svc, await svc.run_once()


async def _recurrences(db: DatabasePool, case_id: str) -> int:
    case = await _service(db).get(case_id)
    assert case is not None
    return sum(1 for e in case["events"] if e["event"] == "recurrence")


async def test_a_case_on_the_proposal_s_own_id_counts_it_before_a_line_today(db_with_migrations: DatabasePool) -> None:
    """The mask removed: one case's samples give two lines today, and another case is keyed on one of them. A
    proposal on that line is the other case's recurrence: the case on its id comes first."""
    db = db_with_migrations
    now = datetime.now(UTC)
    case_id = await _opened_and_deployed(db, now, history=False)
    await _record(db, STORED, at=now - 30 * HOUR, lines=40, samples=[LINE.format(rid=FIRST), LINE.format(rid=SECOND)])
    quote = LINE.format(rid=SECOND)
    own = await _service(db).open_case(
        repo=REPO,
        origin="watcher",
        title="Settlement refused for one record",
        signature=normalize_line(quote),
        signature_id=signature_id(normalize_line(quote)),
        signature_source="evidence",
        tracker=TrackerRef("linear", "ENG-42", "https://linear.test/ENG-42"),
        at=now - 2 * 24 * HOUR,
    )
    await _proposal(db, now, quote)
    assert (await _recurrences(db, str(own["id"])), await _recurrences(db, case_id)) == (1, 0), (
        "a proposal on a case's own id was counted on another case's line today"
    )


async def test_a_line_today_is_read_again_each_tick(db_with_migrations: DatabasePool) -> None:
    """A case's lines today are this tick's: once it is closed, a proposal on one of them is not counted on it."""
    db = db_with_migrations
    now = datetime.now(UTC)
    case_id = await _opened_and_deployed(db, now, history=False)
    await _record(db, STORED, at=now - 30 * HOUR, lines=40, samples=[LINE.format(rid=FIRST), LINE.format(rid=SECOND)])
    quote = LINE.format(rid=SECOND)
    proposal = (
        "TITLE: Settlements refused for suspended merchants\nSEVERITY: medium\nFINGERPRINT: settlement refused\n"
        f"RATIONALE: recurring\nBODY:\n## Evidence\n```\n{quote}\n```\n## Impact\nPayouts wait."
    )
    svc, linear, _ = build_watcher(
        db, repo=REPO, deliverables=["NO_ISSUE\nRATIONALE: known", proposal], watcher_signature_masks=[]
    )
    linear.states["ENG-41"] = "backlog"
    svc._fetch_log_entries = AsyncMock(  # type: ignore[method-assign]
        return_value=_as_entries([quote, "ERROR unrelated a", "ERROR unrelated b"], base=now - 2 * HOUR)
    )
    await svc.run_once()
    await _service(db).close(case_id, at=now - HOUR)
    await _proposal(db, now, quote, svc=svc)
    assert await _recurrences(db, case_id) == 0, "a closed case's line today from an earlier tick counted a proposal"


async def test_a_case_s_line_today_is_read_once_while_nothing_changes(
    db_with_migrations: DatabasePool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The review's cost: each open case's line today is read once and kept while its template, its samples and the
    stack's masks stay as they are; a mask change reads it again, and a closed case's is dropped."""
    import embry0.services.watcher as watcher_module

    db = db_with_migrations
    now = datetime.now(UTC)
    case_id = await _opened_and_deployed(db, now)
    reads: list[str] = []
    real = getattr(watcher_module, "line_today", None)

    def counting(stored: str, samples: Any, masks: Any) -> Any:
        reads.append(stored)
        assert real is not None
        return real(stored, samples, masks)

    monkeypatch.setattr(watcher_module, "line_today", counting, raising=False)
    svc, linear, _ = build_watcher(
        db, repo=REPO, deliverables=["NO_ISSUE\nRATIONALE: known"] * 4, watcher_signature_masks=[MASK]
    )
    linear.states["ENG-41"] = "backlog"
    svc._fetch_log_entries = AsyncMock(  # type: ignore[method-assign]
        return_value=_as_entries([LINE.format(rid=SECOND), "ERROR unrelated a", "ERROR unrelated b"], base=now - HOUR)
    )
    await svc.run_once()
    await svc.run_once()
    assert len(reads) == 1, f"a case's line today was read {len(reads)} times over two ticks with nothing changed"
    svc._masks = compile_masks([RENAMED])
    await svc.run_once()
    assert len(reads) == 2, f"a mask change did not read the case's line today again: {len(reads)} reads"
    other = normalize_line("ERROR c.e.Billing : invoice run failed")
    await _record(db, other, at=now - 2 * HOUR, samples=["ERROR c.e.Billing : invoice run failed"])
    await _service(db).open_case(
        repo=REPO,
        origin="watcher",
        title="Invoice runs fail",
        signature=other,
        signature_id=signature_id(other),
        signature_source="evidence",
        tracker=TrackerRef("linear", "ENG-42", "https://linear.test/ENG-42"),
        at=now - HOUR,
    )
    await _service(db).close(case_id, at=now)
    await svc.run_once()
    for name in ("_samples", "_read_today"):
        kept = getattr(svc, name, {})
        assert signature_id(STORED) not in kept and signature_id(other) in kept, (
            f"the watcher's {name} after a case closed, another still open: {sorted(kept)}"
        )


async def test_a_case_whose_line_today_is_not_in_the_window_stays(db_with_migrations: DatabasePool) -> None:
    """The mask removed, the samples one record: a window that shows only other records' lines moves nothing."""
    db = db_with_migrations
    now = datetime.now(UTC)
    case_id = await _opened_and_deployed(db, now)
    await _fire_lines(db, now, [], [LINE.format(rid=SECOND), LINE.format(rid=THIRD), "ERROR unrelated a"])
    case = await _service(db).get(case_id)
    assert case is not None and case["signature_id"] == signature_id(STORED), (
        f"a case was moved to a line today its window does not show: {case and case['signature_id']}"
    )


async def test_the_sweep_reads_a_case_s_line_today_once(
    db_with_migrations: DatabasePool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The review's cost, in the sweep: a case's line today is read once a sweep, for its lines and its verdict."""
    db = db_with_migrations
    now = datetime.now(UTC)
    await _opened_and_deployed(db, now)
    reads: list[str] = []
    real = getattr(confirm_sweep_module, "line_today", None)

    def counting(stored: str, samples: Any, masks: Any) -> Any:
        reads.append(stored)
        assert real is not None
        return real(stored, samples, masks)

    monkeypatch.setattr(confirm_sweep_module, "line_today", counting, raising=False)
    await _sweep(db, [MASK]).run_once()
    assert len(reads) == 1, f"the sweep read a case's line today {len(reads)} times"


async def test_a_case_s_samples_written_after_its_first_tick_are_read(db_with_migrations: DatabasePool) -> None:
    """A case whose id had no row at the first tick: once its row is written, the next tick reads its line today."""
    db = db_with_migrations
    now = datetime.now(UTC)
    case_id = await _opened_and_deployed(db, now, history=False)
    svc, linear, _ = build_watcher(
        db, repo=REPO, deliverables=["NO_ISSUE\nRATIONALE: known"] * 2, watcher_signature_masks=[]
    )
    linear.states["ENG-41"] = "backlog"
    raw = LINE.format(rid=FIRST)
    svc._fetch_log_entries = AsyncMock(  # type: ignore[method-assign]
        return_value=_as_entries(["ERROR unrelated a", "ERROR unrelated b", "ERROR unrelated c"], base=now - 9 * HOUR)
    )
    await svc.run_once()
    await _record(db, STORED, at=now - 30 * HOUR, samples=[raw])
    svc._fetch_log_entries = AsyncMock(  # type: ignore[method-assign]
        return_value=_as_entries([raw, "ERROR unrelated a", "ERROR unrelated b"], base=now - 8 * HOUR)
    )
    await svc.run_once()
    case = await _service(db).get(case_id)
    assert case is not None and case["signature_id"] == signature_id(normalize_line(raw)), (
        f"the samples written after the first tick were not read: the case is on {case and case['signature_id']}"
    )
