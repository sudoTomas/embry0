"""The earlier fixes of a line that held (#838): ``HealingCasesRepository.held_fixes``.

A silence of a line that spans the deploy of such a fix ends there: the quiet after it is the fix holding. A fix
held when its case read ``healed``, with its deploy and window known, deployed once the stack's ticks recorded time;
it counts for a silence that lasted twice its window past the deploy, and not before its verdict. Real Postgres.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from embry0.services.healing.lifecycle import ResolutionPath
from embry0.services.healing.service import HealingCaseService, TrackerRef
from embry0.storage.database import DatabasePool
from embry0.storage.repositories.healing_cases import HealingCasesRepository
from embry0.storage.repositories.watcher_runs import QuietSighting, WatcherRunsRepository

pytestmark = pytest.mark.requires_postgres

REPO = "owner/repo"
T0 = datetime(2026, 11, 2, tzinfo=UTC)
HOUR = timedelta(hours=1)
DAY = timedelta(days=1)
LINE = "aaaaaaaaaaaaaaaa"
OTHER = "bbbbbbbbbbbbbbbb"


async def _read_from(db: DatabasePool, start: datetime, *, repo: str = REPO) -> None:
    """The stack's first recorded tick (#841): its read time begins here."""
    await WatcherRunsRepository(db).create(
        window_start=start,
        window_end=start + HOUR,
        action="no_change",
        log_lines=8,
        repo=repo,
        recorded_from=start,
        recorded_to=start + HOUR - timedelta(minutes=2),
    )


async def _case(
    db: DatabasePool,
    *,
    sid: str = LINE,
    deployed: datetime | None = T0 + DAY,
    verdict: str | None = "healed",
    window: timedelta | None = 3 * HOUR,
    basis: str | None = "episodes",
    checked: datetime | None = None,
    repo: str = REPO,
    tracker_key: str = "ENG-1",
) -> str:
    service = HealingCaseService(HealingCasesRepository(db))
    case = await service.open_case(
        repo=repo,
        origin="watcher",
        title="Order export fails",
        signature=f"line {sid}",
        signature_id=sid,
        signature_source="evidence",
        tracker=TrackerRef("linear", tracker_key, f"https://linear.test/{tracker_key}"),
        at=T0,
    )
    case_id = str(case["id"])
    if deployed is not None:
        await service.record_merge(case_id, merge_sha="m-1", resolution_path=ResolutionPath.EMBRY0, at=deployed - HOUR)
        await service.record_deploy(case_id, sha="d-1", marker_at=deployed)
    if verdict is not None:
        evidence: dict[str, object] = {} if window is None else {"window_s": int(window.total_seconds())}
        if basis is not None:
            evidence["rate_basis"] = basis
        await service.record_verdict(
            case_id, verdict, evidence=evidence, checked_at=checked or ((deployed or T0) + window_or(window))
        )
    return case_id


def window_or(window: timedelta | None) -> timedelta:
    return window if window is not None else 3 * HOUR


async def _held(db: DatabasePool, ids: list[str], case_ids: list[str] | None = None) -> list:
    cases = HealingCasesRepository(db)
    assert hasattr(cases, "held_fixes"), "the cases say nothing of the earlier fixes of a line that held"
    return await cases.held_fixes(repo=REPO, signature_ids=ids, case_ids=case_ids or [], held_windows=2)


async def test_a_healed_fix_holds_from_twice_its_window_after_its_deploy(db_with_migrations: DatabasePool) -> None:
    db = db_with_migrations
    await _read_from(db, T0)
    case_id = await _case(db)
    [fix] = await _held(db, [LINE])
    assert (fix.case_id, fix.deployed_at, fix.held_from, fix.signature_ids) == (
        case_id,
        T0 + DAY,
        T0 + DAY + 6 * HOUR,
        frozenset({LINE}),
    ), f"a healed fix of the line read as {fix}"


async def test_a_fix_holds_no_earlier_than_its_verdict(db_with_migrations: DatabasePool) -> None:
    db = db_with_migrations
    await _read_from(db, T0)
    await _case(db, checked=T0 + DAY + 10 * HOUR)
    [fix] = await _held(db, [LINE])
    assert fix.held_from == T0 + DAY + 10 * HOUR, f"a fix held before its verdict was recorded: {fix.held_from}"


@pytest.mark.parametrize("verdict", ["not_healed", "inconclusive", None], ids=["not-healed", "inconclusive", "pending"])
async def test_a_fix_that_did_not_read_healed_did_not_hold(
    db_with_migrations: DatabasePool, verdict: str | None
) -> None:
    """The third review's (a): an ineffective fix deployed in the line's natural silence reads not healed (the line
    came back within its window) or could not be judged: the silence stays the line's."""
    db = db_with_migrations
    await _read_from(db, T0)
    await _case(db, verdict=verdict)
    assert await _held(db, [LINE]) == [], f"a fix whose case reads {verdict or 'pending'} counted as held"


async def test_a_fix_with_no_deploy_or_window_known_did_not_hold(db_with_migrations: DatabasePool) -> None:
    """The third review's (e): a case that read healed with no deploy (it resolved itself), or a verdict that names
    no window, is not a fix whose deploy can end a silence."""
    db = db_with_migrations
    await _read_from(db, T0)
    await _case(db, deployed=None, tracker_key="ENG-1")
    await _case(db, window=None, tracker_key="ENG-2")
    assert await _held(db, [LINE]) == [], "a fix with no deploy or no window counted as held"


async def test_a_verdict_main_judged_did_not_hold(db_with_migrations: DatabasePool) -> None:
    """The fourth review's guard (b): a verdict that names no ``rate_basis`` was judged on the rate of lines, before
    #838, its window minutes long: nearly every false ``healed`` of that time would count as held."""
    db = db_with_migrations
    await _read_from(db, T0)
    await _case(db, window=30 * timedelta(minutes=1), basis=None)
    assert await _held(db, [LINE]) == [], "a verdict that names no rate basis counted as held"


@pytest.mark.parametrize(
    ("seen", "sid", "stack", "held"),
    [
        (T0 + DAY + 4 * HOUR, LINE, REPO, False),
        (T0 + DAY + 7 * HOUR, LINE, REPO, True),
        (T0 + DAY - HOUR, LINE, REPO, True),
        (T0 + DAY + 4 * HOUR, OTHER, REPO, True),
        (T0 + DAY + 4 * HOUR, LINE, "owner/other", True),
        (T0 + DAY + 6 * HOUR, LINE, REPO, True),
        (T0 + DAY, LINE, REPO, True),
    ],
    ids=[
        "inside-its-second-window",
        "once-it-held",
        "before-its-deploy",
        "another-line",
        "another-stack",
        "as-it-counts-as-held",
        "at-its-deploy",
    ],
)
async def test_a_quiet_tick_s_sighting_of_the_line_before_it_held_means_it_did_not(
    db_with_migrations: DatabasePool, seen: datetime, sid: str, stack: str, held: bool
) -> None:
    """A quiet window's lines are never written to the memory, so the store's silence does not end at them: the
    line back once in a quiet window inside the fix's second window would leave the fix counted as held."""
    db = db_with_migrations
    await _read_from(db, T0)
    await _case(db)
    await WatcherRunsRepository(db).create(
        window_start=seen - HOUR,
        window_end=seen + 5 * timedelta(minutes=1),
        action="skipped_quiet",
        log_lines=1,
        repo=stack,
        quiet_sightings=[QuietSighting(sid, f"line {sid}", seen)],
    )
    found = await _held(db, [LINE])
    assert (found != []) is held, (
        f"a quiet sighting of {'the line' if sid == LINE else 'another line'} on {stack} at {seen - (T0 + DAY)} "
        f"after the deploy left the fix {'not ' if found == [] else ''}held"
    )


async def test_a_fix_deployed_before_the_stack_recorded_time_did_not_hold(db_with_migrations: DatabasePool) -> None:
    """The third review's (e): deployed before #841's first recorded span (or on a stack that never recorded), the
    silence it was judged on was never read."""
    db = db_with_migrations
    await _case(db)
    assert await _held(db, [LINE]) == [], "a fix on a stack that never recorded time counted as held"
    await _read_from(db, T0 + 2 * DAY)
    assert await _held(db, [LINE]) == [], "a fix deployed before the stack's read time began counted as held"


async def test_a_moved_fix_holds_for_each_id_it_had(db_with_migrations: DatabasePool) -> None:
    """The third review's (c): a case moved from one id to another is a fix of the line under both."""
    db = db_with_migrations
    await _read_from(db, T0)
    case_id = await _case(db, sid=OTHER)
    await HealingCaseService(HealingCasesRepository(db)).rekey_signature(
        case_id, signature_id=LINE, signature="line moved", at=T0 + 2 * HOUR
    )
    for ids in ([LINE], [OTHER]):
        found = await _held(db, ids)
        assert [fix.signature_ids for fix in found] == [frozenset({LINE, OTHER})], (
            f"a moved fix was not found by {ids}: {found}"
        )


async def test_a_quiet_sighting_under_a_moved_fix_s_old_id_means_it_did_not_hold(
    db_with_migrations: DatabasePool,
) -> None:
    """Keyed on OTHER when it shipped, moved to LINE later: a quiet tick inside its windows saw it as OTHER."""
    db = db_with_migrations
    await _read_from(db, T0)
    case_id = await _case(db, sid=OTHER)
    await HealingCaseService(HealingCasesRepository(db)).rekey_signature(
        case_id, signature_id=LINE, signature="line moved", at=T0 + DAY + 8 * HOUR
    )
    seen = T0 + DAY + 4 * HOUR
    await WatcherRunsRepository(db).create(
        window_start=seen - HOUR,
        window_end=seen,
        action="skipped_quiet",
        log_lines=1,
        repo=REPO,
        quiet_sightings=[QuietSighting(OTHER, f"line {OTHER}", seen)],
    )
    assert await _held(db, [LINE]) == [], "a quiet sighting under a moved fix's old id left it held"


async def test_a_case_named_by_its_link_holds_whatever_its_id(db_with_migrations: DatabasePool) -> None:
    """A closed case a regression links back to by its template, under another id: named by case id."""
    db = db_with_migrations
    await _read_from(db, T0)
    case_id = await _case(db, sid=OTHER)
    assert await _held(db, [LINE]) == [], "another line's fix counted for this one"
    assert [fix.case_id for fix in await _held(db, [LINE], [case_id])] == [case_id], "a linked case was not found"


async def test_another_stack_s_fix_did_not_hold_for_this_one(db_with_migrations: DatabasePool) -> None:
    db = db_with_migrations
    await _read_from(db, T0)
    await _read_from(db, T0, repo="owner/other")
    await _case(db, repo="owner/other")
    assert await _held(db, [LINE]) == [], "another stack's fix counted as held"
