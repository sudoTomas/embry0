"""A case opened on a line its stack's learned ids moved reads the line's history before the move (#931).

Played in time order through the watcher's own clustering and learning (``_learn_ids``), as #832's history probes
are: an hourly tick reads the hour's lines, learns from them in the mode of that hour, clusters them with the masks it
returns, writes them, and re-keys the open cases (``_rekey_held_cases``). A sweep runs every half hour, reading the
stack's decisions through the app's own readers. Fixes are deployed on a schedule, each a new case opened on its line
as that tick's masks make it, linked to the one before; a healed case is closed at once.

The line holds a long-lived instance id, which learning decides a name: once that decision is applied, the line moves
to a template that keeps the id whole. Every fix is useless: the line comes back after each, in its next cycle.
"""

from __future__ import annotations

import inspect
import itertools
import json
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from embry0.services.healing.confirm_sweep import ConfirmHealedSweep
from embry0.services.healing.lifecycle import ResolutionPath
from embry0.services.healing.service import HealingCaseService, TrackerRef
from embry0.services.log_signatures import (
    NAME,
    VARIABLE,
    LearnedIds,
    LogCluster,
    LogEntry,
    cluster_entries,
    normalize_line,
    read_line,
    signature_id,
    with_learned,
)
from embry0.storage.database import DatabasePool
from embry0.storage.repositories.healing_cases import HealingCasesRepository
from embry0.storage.repositories.log_signatures import LogSignaturesRepository
from embry0.storage.repositories.signature_parts import SignaturePartsRepository
from embry0.storage.repositories.watcher_runs import WatcherRunsRepository
from tests.unit.services.healing.watcher_harness import build_watcher

pytestmark = pytest.mark.requires_postgres

REPO = "owner/repo"
HOUR, DAY, MINUTE = timedelta(hours=1), timedelta(days=1), timedelta(minutes=1)
MONDAY = datetime(2026, 11, 2, tzinfo=UTC)
#: When ``late_on`` turns the stack's learned ids on, and ``back_to_shadow`` turns them off again: a Wednesday.
SWITCH = MONDAY + 2 * DAY
LINE = '{"level":50,"msg":"order export failed","worker":"inst-qwrtzpkd-hjkdfxvm"}'
MODES = ["off", "shadow", "on", "late_on", "back_to_shadow"]


def _days(weekdays: set[int], start: timedelta, hours: float, weeks: int, first: datetime = MONDAY) -> list[datetime]:
    """Every ten minutes for ``hours`` from ``start`` into each of ``weekdays`` (0 = ``first``'s) of ``weeks`` weeks."""
    out: list[datetime] = []
    for week in range(weeks):
        for day in sorted(weekdays):
            at = first + (7 * week + day) * DAY + start
            stop = at + hours * HOUR
            while at <= stop:
                out.append(at)
                at += 10 * MINUTE
    return out


#: name -> (the line's sightings, the useless fixes: (deploy, label), the end of the history)
SHAPES: dict[str, Callable[[], tuple[list[datetime], list[tuple[datetime, str]], datetime]]] = {
    # Mondays and Tuesdays, 08:00 to 17:00; a fix at Tuesday 17:05 of two weeks. Back each next Monday (+5 d 14 h 55).
    "mondays-and-tuesdays": lambda: (
        _days({0, 1}, 8 * HOUR, 9, 3),
        [(MONDAY + (7 * week + 1) * DAY + 17 * HOUR + 5 * MINUTE, f"week-{week + 1}") for week in range(2)],
        MONDAY + 14 * DAY + 12 * HOUR,
    ),
    # A weekly job, every ten minutes for 26 hours from Sunday 22:00; a fix at Tuesday 00:05 of two weeks. Back each
    # next Sunday (+5 d 21 h 55).
    "a-weekly-job-of-26-hours": lambda: (
        _days({6}, 22 * HOUR, 26, 3, first=MONDAY - 7 * DAY),
        [(MONDAY + (7 * week + 1) * DAY + 5 * MINUTE, f"week-{week + 1}") for week in range(2)],
        MONDAY + 14 * DAY + 12 * HOUR,
    ),
}


class Stack:
    """One stack in one mode: the watcher's ticks with its learning, the sweep with the app's readers."""

    def __init__(self, db: DatabasePool, mode: str, lines: list[datetime]) -> None:
        self.db, self.mode, self.lines = db, mode, lines
        self.service = HealingCaseService(HealingCasesRepository(db))
        self.runs = WatcherRunsRepository(db)
        self.parts = SignaturePartsRepository(db)
        self.svc, _, _ = build_watcher(
            db, repo=REPO, deliverables=[], section_overrides={"learned_ids": self.mode_at(MONDAY)}
        )
        self.svc._parts = self.parts
        self.masks: Any = ()
        self.open: list[str] = []

    def mode_at(self, at: datetime) -> str:
        if self.mode == "late_on":
            return "shadow" if at < SWITCH else "on"
        if self.mode == "back_to_shadow":
            return "on" if at < SWITCH else "shadow"
        return self.mode

    def entries(self, start: datetime, at: datetime) -> list[LogEntry]:
        """The stack's lines in ``[start, at)``: the case's line's."""
        return [LogEntry(line=self.line(), timestamp=each, service="svc") for each in self.lines if start <= each < at]

    def line(self) -> str:
        """The case's line, as it is logged."""
        return LINE

    def first(self) -> datetime:
        """The first tick's end: the hour of the stack's first line."""
        return self.lines[0]

    async def tick(self, at: datetime) -> None:
        start = at - HOUR
        entries = self.entries(start, at)
        entries += [
            LogEntry(line="ERROR unrelated a", timestamp=start + 7 * MINUTE, service="svc"),
            LogEntry(line="ERROR unrelated b", timestamp=start + 9 * MINUTE, service="svc"),
        ]
        self.svc._now = lambda: at  # type: ignore[method-assign]
        self.svc._config.section_overrides = {"learned_ids": self.mode_at(at)}
        self.masks = await self.svc._learn_ids(entries, (), await self.svc._settings_now())
        clusters = cluster_entries(entries, masks=self.masks)
        await LogSignaturesRepository(self.db).record_window(
            clusters, repo=REPO, observed_at=start, read_time=await self.svc._read_time(start, at, start)
        )
        await self.runs.create(
            window_start=start,
            window_end=at,
            action="no_change",
            log_lines=max(len(entries), 8),
            repo=REPO,
            recorded_from=start,
            recorded_to=at - 2 * MINUTE,
        )
        if self.open:
            await self.svc._rekey_held_cases(clusters, self.masks)

    def _readers(self, at: datetime) -> dict[str, Any]:
        """The sweep's readers of the stack's decisions, as the app builds them (``embry0.api.app``)."""
        from embry0.api import app as app_module
        from embry0.services.watcher_stacks import WatcherStack
        from embry0.settings.sections.watcher import WATCHER

        rows = {REPO: WatcherStack(repo=REPO, logql="{x=1}", settings={"learned_ids": self.mode_at(at)})}
        state = SimpleNamespace(
            watcher_stacks_repo=SimpleNamespace(get=AsyncMock(side_effect=lambda repo: rows.get(repo))),
            settings=SimpleNamespace(
                snapshot=AsyncMock(return_value=SimpleNamespace(get=lambda _section: WATCHER.defaults()))
            ),
            signature_parts_repo=self.parts,
        )
        app = SimpleNamespace(state=state)
        readers = {"learned_ids": app_module._stack_learned_ids(app)}
        if "decided_ids" in inspect.signature(ConfirmHealedSweep.__init__).parameters:
            readers["decided_ids"] = app_module._stack_decided_ids(app)
        return readers

    async def sweep(self, at: datetime) -> None:
        await ConfirmHealedSweep(
            cases_repo=HealingCasesRepository(self.db),
            cases_service=self.service,
            signatures_repo=LogSignaturesRepository(self.db),
            config=SimpleNamespace(watcher_repo=REPO),
            commenter=AsyncMock(),
            clock=lambda: at,
            recorded_spans=self.runs.recorded_spans,
            **self._readers(at),
        ).run_once()
        # The ledger stamps a verdict with the wall clock, weeks after this sweep's own: stamp it with the sweep's.
        await self.db.execute(
            "UPDATE healing_cases SET verdict_checked_at = $1::timestamptz "
            "WHERE verdict_checked_at > $1::timestamptz + INTERVAL '1 day'",
            at,
        )

    async def deploy(self, at: datetime, parent: str | None, n: int) -> str:
        stored = normalize_line(self.line(), self.masks)
        case = await self.service.open_case(
            repo=REPO,
            origin="watcher",
            title="Order export fails",
            signature=stored,
            signature_id=signature_id(stored),
            signature_source="evidence",
            tracker=TrackerRef("linear", f"ENG-{n}", f"https://linear.test/ENG-{n}"),
            parent_case_id=parent,
            at=at - 2 * HOUR,
        )
        case_id = str(case["id"])
        await self.service.record_merge(
            case_id, merge_sha=f"m-{n}", resolution_path=ResolutionPath.EMBRY0, at=at - HOUR
        )
        await self.service.record_deploy(case_id, sha=f"d-{n}", marker_at=at)
        return case_id

    async def run(self, fixes: list[tuple[datetime, str]], *, end: datetime) -> list[dict[str, Any]]:
        waiting = sorted(fixes)
        state: list[dict[str, Any]] = []
        parent: str | None = None
        at, n = min(self.first(), waiting[0][0]) - HOUR, 0
        while at <= end:
            while waiting and waiting[0][0] <= at:
                deployed, label = waiting.pop(0)
                n += 1
                parent = await self.deploy(deployed, parent, n)
                self.open.append(parent)
                state.append({"label": label, "case_id": parent, "deployed": deployed, "verdict": "pending"})
            if at.minute == 0:
                await self.tick(at)
            await self.sweep(at)
            for fix in state:
                if fix["verdict"] != "pending":
                    continue
                case = await self.service.get(fix["case_id"])
                assert case is not None
                verdicts = [e for e in case["events"] if e["event"] == "verdict_recorded"]
                if verdicts:
                    fix["verdict"] = str(verdicts[0]["detail"]["updates"]["healed_verdict"])
                    fix["after"] = at - fix["deployed"]
                    fix["evidence"] = verdicts[0]["detail"]["updates"].get("verdict_evidence") or {}
                    if fix["verdict"] == "healed":
                        await self.service.close(fix["case_id"], at=at)
            at += 30 * MINUTE
        return state


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("shape", sorted(SHAPES))
async def test_a_re_fix_of_a_line_whose_error_goes_on_is_not_healed_in_any_mode(
    db_with_migrations: DatabasePool, shape: str, mode: str
) -> None:
    """#931: turned on mid-history, the line's id moves over its quiet part, so the week-2 case, opened on the new
    id, had read only the history since the move (a day and a half), shorter than the line's cycle, and read healed
    before the line was back. Its line's row under the shape rule holds that quiet; in every mode the re-fix waits it
    out and reads not healed when the line is back."""
    lines, fixes, end = SHAPES[shape]()
    stack = Stack(db_with_migrations, mode, lines)
    state = await stack.run(fixes, end=end)
    refix = state[1]
    back = min(each for each in lines if each > refix["deployed"])
    assert refix["verdict"] == "not_healed", (
        f"the useless week-2 fix read {refix['verdict']!r} {refix.get('after')} after it, with learned ids "
        f"{mode!r}; the line is back at {back - refix['deployed']} (evidence {refix.get('evidence')})"
    )


# ---- the sweep's reads, on rows written by hand ------------------------------------------------------------------

READING = read_line(LINE)
FRAME = READING.frame
PLACE = READING.observations()[0][1]
SHAPE = READING.shape
NAMED = normalize_line(LINE, with_learned((), LearnedIds({FRAME: {PLACE: NAME}})))
TWIN = '{"level":50,"msg":"order export failed","worker":"inst-bnmcxzlk-trwplkjh"}'
TWIN_NAMED = normalize_line(TWIN, with_learned((), LearnedIds({FRAME: {PLACE: NAME}})))
#: A Tuesday 17:05, a week and a day after MONDAY.
DEPLOY = MONDAY + 8 * DAY + 17 * HOUR + 5 * MINUTE


async def _row(db: DatabasePool, template: str, days: list[int], *, raw: str | None = LINE, repo: str = REPO) -> None:
    """The line under ``template``, hourly from 08:00 to 17:00 on each of ``days`` (from MONDAY), one tick each;
    ``raw`` its sample (None: a row that keeps none). A row its stack's decisions gave another template than the shape
    rule's keeps the shape-rule template of its lines beside it (``signature_shapes``), as the watcher writes it."""
    store = LogSignaturesRepository(db)
    line = read_line(raw if raw is not None else LINE)
    places = [place for _, place, _ in line.observations()]
    under = {
        line.template(LearnedIds({line.frame: dict(zip(places, states, strict=True))}))
        for states in itertools.product((NAME, VARIABLE), repeat=len(places))
    }
    decided = template != line.shape and template in under
    for day in days:
        for hour in range(8, 18):
            at = MONDAY + day * DAY + hour * HOUR
            cluster = LogCluster(
                signature_id=signature_id(template),
                template=template,
                count=1,
                samples=[raw] if raw is not None else [],
                first_seen=at,
                last_seen=at,
                shapes={signature_id(line.shape): at} if decided else {},
            )
            await store.record_window([cluster], repo=repo, observed_at=at)


async def _case(db: DatabasePool, template: str, *, repo: str = REPO) -> str:
    service = HealingCaseService(HealingCasesRepository(db))
    case = await service.open_case(
        repo=repo,
        origin="watcher",
        title="Order export fails",
        signature=template,
        signature_id=signature_id(template),
        signature_source="evidence",
        tracker=TrackerRef("linear", "ENG-1", "https://linear.test/ENG-1"),
        at=DEPLOY - 2 * HOUR,
    )
    case_id = str(case["id"])
    await service.record_merge(case_id, merge_sha="m-1", resolution_path=ResolutionPath.EMBRY0, at=DEPLOY - HOUR)
    await service.record_deploy(case_id, sha="d-1", marker_at=DEPLOY)
    return case_id


async def _judged(
    db: DatabasePool,
    at: datetime,
    *,
    decided: Any = None,
    applied: bool = True,
    recorded: bool = False,
    store: LogSignaturesRepository | None = None,
) -> dict[str, tuple[str | None, dict[str, Any]]]:
    """One sweep at ``at``, each case's first verdict. ``decided``: ``(repo) -> decisions``, what the stack decided
    of its ids, read whatever it applies (the app's ``_stack_decided_ids``); ``applied``: whether it applies them
    (``learned_ids`` on, the app's ``_stack_learned_ids``)."""

    async def learned(repo: str) -> Any:
        return await decided(repo) if decided is not None and applied else None

    readers: dict[str, Any] = {"learned_ids": learned}
    if decided is not None and "decided_ids" in inspect.signature(ConfirmHealedSweep.__init__).parameters:
        readers["decided_ids"] = decided
    service = HealingCaseService(HealingCasesRepository(db))
    await ConfirmHealedSweep(
        cases_repo=HealingCasesRepository(db),
        cases_service=service,
        signatures_repo=store or LogSignaturesRepository(db),
        config=SimpleNamespace(watcher_repo=REPO),
        commenter=AsyncMock(),
        clock=lambda: at,
        recorded_spans=WatcherRunsRepository(db).recorded_spans if recorded else None,
        **readers,
    ).run_once()
    judged: dict[str, tuple[str | None, dict[str, Any]]] = {}
    for row in await db.fetch("SELECT id FROM healing_cases"):
        case = await service.get(str(row["id"]))
        assert case is not None
        verdicts = [e["detail"]["updates"] for e in case["events"] if e["event"] == "verdict_recorded"]
        judged[str(row["id"])] = (
            (str(verdicts[-1]["healed_verdict"]), dict(_evidence(verdicts[-1].get("verdict_evidence"))))
            if verdicts
            else (None, {})
        )
    return judged


def _evidence(stored: Any) -> Any:
    if isinstance(stored, str):
        return json.loads(stored)
    return stored or {}


def _decisions(decision: str = NAME) -> Any:
    async def read(repo: str) -> dict[str, dict[int, str]]:
        return {FRAME: {PLACE: decision}}

    return read


GAP = MONDAY + 7 * DAY + 8 * HOUR - (MONDAY + 17 * HOUR)


@pytest.mark.parametrize(
    ("before", "after", "decision", "applied", "raw"),
    [
        (SHAPE, NAMED, NAME, True, LINE),
        (SHAPE, NAMED, NAME, True, None),
        (NAMED, SHAPE, NAME, False, LINE),
        (NAMED, SHAPE, VARIABLE, True, LINE),
    ],
    ids=["turned-on", "turned-on-rows-with-no-sample", "turned-off-again", "a-name-then-an-id"],
)
async def test_a_case_opened_after_a_move_waits_out_the_quiet_between_its_line_s_rows(
    db_with_migrations: DatabasePool, before: str, after: str, decision: str, applied: bool, raw: str | None
) -> None:
    """The line fired on a Monday under one template, was quiet six days and a half, and fired the next Monday and
    Tuesday under another its stack's decisions gave it: turned on, turned off again, or a name later decided an id
    (a decision moves from none to a name to an id). A case opened on the second, fixed uselessly on the Tuesday,
    reads only its own two days without the line's other rows (healed on its 45-hour window, as before the line's
    first row was there). With them, the quiet between the rows is the line's longest silence: too rare to judge, so
    inconclusive after the week. Rows that kept no sample are found by the case's template, read under the
    decisions."""
    db = db_with_migrations
    await _row(db, after, [7, 8], raw=raw)
    case_id = await _case(db, after)
    at = DEPLOY + 7 * DAY + HOUR
    alone = (await _judged(db, at, decided=_decisions(decision), applied=applied))[case_id]
    assert alone[0] == "healed", f"the fixture: the case alone read {alone}"
    await db.execute("DELETE FROM healing_cases")
    await _row(db, before, [0], raw=raw)
    case_id = await _case(db, after)
    verdict, evidence = (await _judged(db, at, decided=_decisions(decision), applied=applied))[case_id]
    assert (verdict, evidence.get("rate_basis"), evidence.get("longest_silence_s")) == (
        "inconclusive",
        "longest_silence",
        int(GAP.total_seconds()),
    ), f"a case opened after its line moved read {verdict!r} ({evidence})"
    assert evidence.get("learned_signature_ids") == [signature_id(before)], evidence


async def test_a_sighting_since_the_deploy_under_the_line_s_other_template_is_not_healed(
    db_with_migrations: DatabasePool,
) -> None:
    """The line back under the template it had before the move (turned off again since the deploy): a sighting."""
    db = db_with_migrations
    await _row(db, SHAPE, [0])
    await _row(db, NAMED, [7, 8])
    await _row(db, SHAPE, [9])
    case_id = await _case(db, NAMED)
    verdict, evidence = (await _judged(db, DEPLOY + 2 * DAY, decided=_decisions()))[case_id]
    assert verdict == "not_healed", f"the line seen since the deploy under its other template read {verdict!r}"


async def test_a_quiet_tick_s_sighting_under_the_line_s_other_template_is_not_healed(
    db_with_migrations: DatabasePool,
) -> None:
    """A quiet window's lines are never written to the memory (#841): a quiet tick since the deploy saw the line under
    the template it had before the move. Without that template's row, the sighting is only a line like the case's
    (#832's similar lines, ``inconclusive``); with it, it is the case's own line, so a sighting."""
    from embry0.storage.repositories.watcher_runs import QuietSighting

    db = db_with_migrations
    await _row(db, NAMED, [7, 8])
    runs = WatcherRunsRepository(db)
    start = MONDAY + 7 * DAY + 8 * HOUR
    await runs.create(
        window_start=start,
        window_end=DEPLOY,
        action="no_change",
        log_lines=8,
        repo=REPO,
        recorded_from=start,
        recorded_to=DEPLOY,
    )
    seen = DEPLOY + 20 * HOUR
    await runs.create(
        window_start=DEPLOY,
        window_end=seen + HOUR,
        action="skipped_quiet",
        log_lines=1,
        repo=REPO,
        recorded_from=DEPLOY,
        recorded_to=seen + HOUR,
        quiet_sightings=[QuietSighting(signature_id(SHAPE), SHAPE, seen)],
    )
    await runs.create(
        window_start=seen + HOUR,
        window_end=DEPLOY + 3 * DAY,
        action="no_change",
        log_lines=8,
        repo=REPO,
        recorded_from=seen + HOUR,
        recorded_to=DEPLOY + 3 * DAY,
    )
    case_id = await _case(db, NAMED)
    at = DEPLOY + 3 * DAY
    alone = (await _judged(db, at, decided=_decisions(), recorded=True))[case_id]
    assert alone[0] == "inconclusive", f"the fixture: the case with no other row of its line read {alone}"
    await db.execute("DELETE FROM healing_cases")
    await _row(db, SHAPE, [0])
    case_id = await _case(db, NAMED)
    verdict, evidence = (await _judged(db, at, decided=_decisions(), recorded=True))[case_id]
    assert verdict == "not_healed", f"a quiet sighting under the line's other template read {verdict!r} ({evidence})"


async def test_a_twin_a_name_keeps_apart_is_not_the_case_s_line(db_with_migrations: DatabasePool) -> None:
    """Another value of the decided name is another line: its row, which shares the case's line's shape, seen since
    the deploy, is neither a sighting of the case's line nor its history. (It is a line like the case's, #832's
    similar lines, so the case reads ``inconclusive``: not this change's to decide.)"""
    db = db_with_migrations
    await _row(db, NAMED, [7, 8])
    await _row(db, TWIN_NAMED, [0, 9, 10], raw=TWIN)
    case_id = await _case(db, NAMED)
    store = LogSignaturesRepository(db)
    real = store.templates_of_shapes
    found: dict[str, str] = {}

    async def templates_of_shapes(
        shape_ids: Any, *, repo: str | None = None, tokens: Any = None, beside: Any = ()
    ) -> Any:
        found.update(await real(shape_ids, repo=repo, tokens=tokens, beside=beside))
        return found

    store.templates_of_shapes = templates_of_shapes  # type: ignore[method-assign]
    verdict, evidence = (await _judged(db, DEPLOY + 3 * DAY, decided=_decisions(), store=store))[case_id]
    assert signature_id(TWIN_NAMED) not in found, f"the store read the twin's row, which holds neither token: {found}"
    assert "learned_signature_ids" not in evidence, f"a twin's row was read as the case's line's: {evidence}"
    assert verdict != "not_healed", f"a twin's sighting was read as the case's line's: {verdict!r} ({evidence})"


async def test_the_quiet_between_a_line_s_rows_counts_as_long_as_the_store_keeps_a_silence(
    db_with_migrations: DatabasePool,
) -> None:
    """Seen daily under its new template for over two 15-day periods, the line is judged by the silences its own row
    shows since (its nights), as the store ages every silence (``log_signatures.silence_kept``)."""
    db = db_with_migrations
    await _row(db, SHAPE, [0])
    await _row(db, NAMED, list(range(7, 50)))
    deploy = MONDAY + 49 * DAY + 17 * HOUR + 5 * MINUTE
    service = HealingCaseService(HealingCasesRepository(db))
    case = await service.open_case(
        repo=REPO,
        origin="watcher",
        title="Order export fails",
        signature=NAMED,
        signature_id=signature_id(NAMED),
        signature_source="evidence",
        tracker=TrackerRef("linear", "ENG-1", "https://linear.test/ENG-1"),
        at=deploy - 2 * HOUR,
    )
    case_id = str(case["id"])
    await service.record_merge(case_id, merge_sha="m-1", resolution_path=ResolutionPath.EMBRY0, at=deploy - HOUR)
    await service.record_deploy(case_id, sha="d-1", marker_at=deploy)
    verdict, evidence = (await _judged(db, deploy + 7 * DAY + HOUR, decided=_decisions()))[case_id]
    assert verdict == "healed", f"a move 43 days old still sized the window: {verdict!r} ({evidence})"


async def test_a_stack_that_moved_no_line_is_judged_as_before(db_with_migrations: DatabasePool) -> None:
    """In shadow the stack decides but never applies: its lines keep the shape rule's templates, no row is under
    another, and a case reads exactly as it does with nothing decided, verdict and evidence. A stack that decided
    nothing is not asked for its lines' other rows at all."""
    db = db_with_migrations
    for repo in ("owner/decided", "owner/none"):
        await _row(db, SHAPE, [7, 8], repo=repo)
    decided_case = await _case(db, SHAPE, repo="owner/decided")
    plain_case = await _case(db, SHAPE, repo="owner/none")

    async def decided(repo: str) -> dict[str, dict[int, str]]:
        return {FRAME: {PLACE: NAME}} if repo == "owner/decided" else {}

    store = LogSignaturesRepository(db)
    real = store.templates_of_shapes
    asked: list[str | None] = []

    async def templates_of_shapes(
        shape_ids: Any, *, repo: str | None = None, tokens: Any = None, beside: Any = ()
    ) -> Any:
        asked.append(repo)
        return await real(shape_ids, repo=repo, tokens=tokens, beside=beside)

    store.templates_of_shapes = templates_of_shapes  # type: ignore[method-assign]
    judged = await _judged(db, DEPLOY + 3 * DAY, decided=decided, applied=False, store=store)
    assert asked == ["owner/decided"], f"the stacks asked for their lines' other rows: {asked}"
    (verdict, evidence), (plain_verdict, plain_evidence) = judged[decided_case], judged[plain_case]
    evidence.pop("repo"), plain_evidence.pop("repo")
    assert (verdict, evidence) == (plain_verdict, plain_evidence), f"{judged[decided_case]} != {judged[plain_case]}"
    assert judged[plain_case][0] == "healed", f"the fixture: {judged[plain_case]}"


async def test_a_stack_whose_decisions_cannot_be_read_waits(db_with_migrations: DatabasePool) -> None:
    """Judged without them, a case opened after a move would read only its history since; it waits for the next
    sweep instead, as for masks it cannot read."""
    db = db_with_migrations
    await _row(db, SHAPE, [0])
    await _row(db, NAMED, [7, 8])
    case_id = await _case(db, NAMED)

    async def failing(repo: str) -> Any:
        raise RuntimeError("the store is down")

    verdict, _ = (await _judged(db, DEPLOY + 7 * DAY + HOUR, decided=failing, applied=False))[case_id]
    assert verdict is None, f"a stack whose decisions could not be read was judged: {verdict!r}"


# ---- frames with many decided places, the window that only grows, and what it costs ------------------------------

WIDE = [
    "svc-qwrtzpkd-hjkdfxvm",
    "db-bnmcxzlk-trwplkjh",
    "q-zxcvbnml-pqrstvwx",
    "rg-mnbvcxzl-kjhgfdsq",
    "az-plkjhgfd-wqrtzxcv",
    "tn-dfghjklz-xcvbnmqw",
]


def _wide(places: int, tenant: str = "acme-invoices-2026q4", worker: str = "inst-qwrtzpkd-hjkdfxvm") -> str:
    """A line of ``places`` correlation-id tokens: a tenant the shape rule keeps whole, constant names, a worker."""
    body = ",".join(f'"k{i}":"{value}"' for i, value in enumerate(WIDE[: places - 2]))
    return f'{{"level":50,"msg":"order export failed","tenant":"{tenant}",{body},"worker":"{worker}"}}'


@pytest.mark.parametrize("places", [6, 7, 8])
async def test_a_case_opened_after_an_intermediate_state_reads_that_state_s_row(
    db_with_migrations: DatabasePool, places: int
) -> None:
    """The line passed through a state between none and its decisions now: every place a name, then its worker place
    decided an id. It never had a row under the shape rule (its frame's places were decided from other lines of the
    frame, and its tenant, kept whole by the shape rule, is its own). Its week-1 row, under the intermediate template,
    holds its quiet days; a case opened on its current template must read it, however many places are decided."""
    db = db_with_migrations
    line = _wide(places)
    reading = read_line(line)
    found = [place for _, place, _ in reading.observations()]
    assert len(found) == places, f"the fixture: {found}"
    worker = found[-1]
    now = {reading.frame: {**{place: NAME for place in found[:-1]}, worker: VARIABLE}}
    intermediate = normalize_line(line, with_learned((), LearnedIds({reading.frame: {p: NAME for p in found}})))
    current = normalize_line(line, with_learned((), LearnedIds(now)))
    assert len({intermediate, current, reading.shape}) == 3, "the fixture: three templates"

    async def decided(repo: str) -> Any:
        return now

    await _row(db, intermediate, [0], raw=line)
    await _row(db, current, [7, 8], raw=line)
    case_id = await _case(db, current)
    verdict, evidence = (await _judged(db, DEPLOY + 2 * DAY, decided=decided))[case_id]
    assert verdict != "healed", (
        f"{places} decided places: a useless fix read healed 2 days after its deploy; the line's week-1 row under "
        f"the intermediate template was not read (learned ids {evidence.get('learned_signature_ids')}, longest "
        f"silence {evidence.get('longest_silence_s')} s, window {evidence.get('window_s')} s)"
    )


class _WideStack(Stack):
    """A frame whose places are decided from other lines of it first (tenant globex, in week 0), so the case's line
    (tenant acme) is written under a decided template from its first tick: every place a name. On the Saturday of
    week 1 a third worker id arrives on a globex line, so the worker place is decided an id and acme's line moves.
    ``third_tenant`` acme: the third worker's line is acme's, so it is written first into acme's folded row, whose
    samples (its first window's) are then that worker's line, not the case's."""

    def __init__(
        self, db: DatabasePool, mode: str, lines: list[datetime], places: int, third_tenant: str = "globex"
    ) -> None:
        super().__init__(db, mode, lines)
        self.ours = _wide(places)
        first = _wide(places, "globex-invoices-2026q4", "inst-lkjhgfdz-mnbvcxzq")
        third = _wide(places, f"{third_tenant}-invoices-2026q4", "inst-wqrtzpxc-vbnmlkjh")
        # Five past the hour: the learning step reads only lines after the last window's end.
        self.siblings = [
            *((first, at + 5 * MINUTE) for at in _days({2, 3, 4}, 8 * HOUR, 9, 1, first=MONDAY - 7 * DAY)),
            *((third, at + 5 * MINUTE) for at in _days({5}, 8 * HOUR, 9, 1)),
        ]
        self.siblings = [(text, at) for text, at in self.siblings if at.minute == 5]

    def entries(self, start: datetime, at: datetime) -> list[LogEntry]:
        return [
            *super().entries(start, at),
            *(LogEntry(line=text, timestamp=each, service="svc") for text, each in self.siblings if start <= each < at),
        ]

    def line(self) -> str:
        return self.ours

    def first(self) -> datetime:
        return min(each for _, each in self.siblings).replace(minute=0)


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("places", [6, 7, 8])
async def test_a_re_fix_after_an_intermediate_state_is_not_healed_in_any_mode(
    db_with_migrations: DatabasePool, places: int, mode: str
) -> None:
    """Played in time order (the frame's places decided from its other lines, the case's line moved by a third
    worker id over its weekend): the week-2 useless fix reads not healed when the line is back, however many places
    are decided, in every mode."""
    lines = _days({0, 1}, 8 * HOUR, 9, 3)
    fixes = [(MONDAY + (7 * week + 1) * DAY + 17 * HOUR + 5 * MINUTE, f"week-{week + 1}") for week in range(2)]
    stack = _WideStack(db_with_migrations, mode, lines, places)
    state = await stack.run(fixes, end=MONDAY + 14 * DAY + 12 * HOUR)
    refix = state[1]
    back = min(each for each in lines if each > refix["deployed"])
    assert refix["verdict"] == "not_healed", (
        f"{places} decided places, learned ids {mode!r}: the useless week-2 fix read {refix['verdict']!r} "
        f"{refix.get('after')} after it; the line is back at {back - refix['deployed']} (evidence "
        f"{refix.get('evidence')})"
    )


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("places", [2, 3, 6])
async def test_a_re_fix_whose_folded_row_began_with_another_worker_is_not_healed_in_any_mode(
    db_with_migrations: DatabasePool, places: int, mode: str
) -> None:
    """The third worker id, the one whose arrival decides the worker place an id, comes on the case's own tenant: it
    is written first into the folded row the case is opened on, whose samples are that worker's line. The case's
    line's week-1 row, under the template before the fold, holds the worker whole: another value than the samples',
    which the fold makes the line's. The week-2 useless fix reads not healed when the line is back, in every mode."""
    lines = _days({0, 1}, 8 * HOUR, 9, 3)
    fixes = [(MONDAY + (7 * week + 1) * DAY + 17 * HOUR + 5 * MINUTE, f"week-{week + 1}") for week in range(2)]
    stack = _WideStack(db_with_migrations, mode, lines, places, third_tenant="acme")
    state = await stack.run(fixes, end=MONDAY + 14 * DAY + 12 * HOUR)
    refix = state[1]
    back = min(each for each in lines if each > refix["deployed"])
    assert refix["verdict"] == "not_healed", (
        f"{places} decided places, learned ids {mode!r}: the useless week-2 fix read {refix['verdict']!r} "
        f"{refix.get('after')} after it; the line is back at {back - refix['deployed']} (evidence "
        f"{refix.get('evidence')})"
    )


THEIRS = "inst-wqrtzpxc-vbnmlkjh"


def _folded_line(
    tenant: str = "acme-invoices-2026q4", job: str | None = None, worker: str = "inst-qwrtzpkd-hjkdfxvm", pad: int = 0
) -> str:
    job_part = f',"job":"{job}"' if job else ""
    return (
        '{"level":50,"msg":"order export failed'
        + (" " + "w" * pad if pad else "")
        + '","tenant":"'
        + tenant
        + '"'
        + job_part
        + ',"worker":"'
        + worker
        + '"}'
    )


async def _folded(
    db: DatabasePool, ours: str, theirs: str, before: dict[int, str], now: dict[int, str], *, moved: bool = False
) -> tuple[str | None, dict[str, Any]]:
    """The case's line's row before a fold (``before``, day 0) and its folded row now (``now``), whose first window
    (day 5) held ``theirs``: another line its fold makes the case's. A useless fix on day 8, judged 5 days on, before
    the line is back."""
    reading = read_line(ours)
    earlier = normalize_line(ours, with_learned((), LearnedIds({reading.frame: before})))
    current = normalize_line(ours, with_learned((), LearnedIds({reading.frame: now})))
    assert current == normalize_line(theirs, with_learned((), LearnedIds({reading.frame: now}))), "the fixture: one row"
    assert earlier != current, "the fixture: the line moved"

    async def decided(repo: str) -> Any:
        return {reading.frame: now}

    await _row(db, earlier, [0], raw=ours)
    await _row(db, current, [5], raw=theirs)
    await _row(db, current, [7, 8], raw=ours)
    if moved:  # opened on another template of its line (a rule since changed), whose row's samples are its own
        other = '{"level":<n>,"msg":"order export failed","worker":"<masked>"}'
        await _row(db, other, [6], raw=ours)
        case_id = await _case(db, other)
        await HealingCaseService(HealingCasesRepository(db)).rekey_signature(
            case_id, signature_id=signature_id(current), signature=current
        )
    else:
        case_id = await _case(db, current)
    return (await _judged(db, DEPLOY + 5 * DAY, decided=decided))[case_id]


@pytest.mark.parametrize("places", [3, 6])
async def test_a_folded_row_whose_samples_are_another_value_s_reads_the_line_s_rows(
    db_with_migrations: DatabasePool, places: int
) -> None:
    """A row keeps its first window's samples only. The case's row folds the worker (decided an id), and its first
    window held another worker's line; the case's line's row before the fold, the worker whole, holds its quiet
    days."""
    ours, theirs = _wide(places), _wide(places, worker=THEIRS)
    found = [place for _, place, _ in read_line(ours).observations()]
    before = {place: NAME for place in found}
    verdict, evidence = await _folded(db_with_migrations, ours, theirs, before, {**before, found[-1]: VARIABLE})
    assert verdict != "healed", (
        f"{places} places: the case's line's row before the fold was not read, as its folded row's samples are "
        f"another worker's: {verdict!r} (learned ids {evidence.get('learned_signature_ids')}, longest silence "
        f"{evidence.get('longest_silence_s')} s, window {evidence.get('window_s')} s)"
    )


@pytest.mark.parametrize(
    "variant", ["two-folded-places", "a-folded-tenant-its-shape-keeps-whole", "texts-of-its-line-and-another"]
)
async def test_a_folded_row_s_other_values_in_every_shape(db_with_migrations: DatabasePool, variant: str) -> None:
    """The same class: the case's texts come from another line its fold makes its own. Two places folded, the line
    and the samples differing at both; a folded tenant, whose shape keeps each value whole, so the line's earlier row
    has another shape than the samples' (found by the shapes kept beside the case's own row); a moved case whose
    earlier row's samples are the line's own."""
    db = db_with_migrations
    if variant == "two-folded-places":
        ours, theirs = (
            _folded_line(job="job-qwrtzpkd-hjkdfxvm"),
            _folded_line(job="job-mnbvcxzl-kjhgfdsq", worker=THEIRS),
        )
        tenant, job, worker = (place for _, place, _ in read_line(ours).observations())
        before, now = {tenant: NAME, job: NAME, worker: NAME}, {tenant: NAME, job: VARIABLE, worker: VARIABLE}
    elif variant == "a-folded-tenant-its-shape-keeps-whole":
        ours, theirs = _folded_line(), _folded_line(tenant="acme-payments-2026q4")
        tenant, worker = (place for _, place, _ in read_line(ours).observations())
        before, now = {tenant: NAME, worker: NAME}, {tenant: VARIABLE, worker: NAME}
    else:
        ours, theirs = _folded_line(), _folded_line(worker=THEIRS)
        tenant, worker = (place for _, place, _ in read_line(ours).observations())
        before, now = {tenant: NAME, worker: NAME}, {tenant: NAME, worker: VARIABLE}
    verdict, evidence = await _folded(db, ours, theirs, before, now, moved=variant == "texts-of-its-line-and-another")
    assert verdict != "healed", (
        f"{variant}: the case's line's row before the fold was not read: {verdict!r} ({evidence})"
    )


@pytest.mark.parametrize("twin_is", ["going-on", "quiet-since"])
async def test_a_row_the_case_left_never_folds_its_line(db_with_migrations: DatabasePool, twin_is: str) -> None:
    """The row a case is keyed on now defines its line. A case moved while open from the shape rule's row, which holds
    every worker, to its worker's row under a name decision: another worker's row is a twin, not its line, though the
    row it left held both. A working fix while the twin goes on is not read ``not_healed`` from the twin's lines, and
    the twin's silences, longer than the line's, do not hold its fix back once the twin is quiet."""
    db = db_with_migrations
    ours, twin = LINE, LINE.replace("inst-qwrtzpkd-hjkdfxvm", THEIRS)
    reading = read_line(ours)
    [worker] = [place for _, place, _ in reading.observations()]
    now = {worker: NAME}
    current = normalize_line(ours, with_learned((), LearnedIds({reading.frame: now})))
    twin_row = normalize_line(twin, with_learned((), LearnedIds({reading.frame: now})))
    assert reading.shape == read_line(twin).shape != current != twin_row, "the fixture: one shape row, two name rows"

    async def decided(repo: str) -> Any:
        return {reading.frame: now}

    await _row(db, reading.shape, [3, 4], raw=ours)
    await _row(db, current, [5, 6, 7, 8], raw=ours)
    await _row(db, twin_row, [5, 6, 9] if twin_is == "going-on" else [1, 5, 6], raw=twin)
    case_id = await _case(db, reading.shape)
    await HealingCaseService(HealingCasesRepository(db)).rekey_signature(
        case_id, signature_id=signature_id(current), signature=current
    )
    verdict, evidence = (await _judged(db, DEPLOY + 2 * DAY, decided=decided))[case_id]
    read = [*(evidence.get("learned_signature_ids") or []), *(evidence.get("learned_history_signature_ids") or [])]
    assert signature_id(twin_row) not in read, (
        f"the twin's row was read as the line's, as the row the case left held every worker: {evidence}"
    )
    if twin_is == "going-on":
        assert verdict != "not_healed", f"the twin's lines read as the line's: {verdict!r} ({evidence})"
    else:
        assert verdict == "healed", f"the twin's silences held the line's working fix back: {verdict!r} ({evidence})"


#: Tenants the shape rule keeps whole: with a digit (#833's outline folds it) and without one (it does not).
TENANTS = {
    "with-digits": ("acme-invoices-2026q4", "acme-payments-2026q4", "acme-refunds-2026q4"),
    "no-digit": ("acme-invoices-primary", "acme-payments-primary", "acme-refunds-primary"),
}


@pytest.mark.parametrize("who", ["another-tenant", "its-own-tenant"])
@pytest.mark.parametrize("tenants", sorted(TENANTS))
@pytest.mark.parametrize("worker_is", ["a-name", "undecided"])
async def test_a_line_since_the_deploy_in_a_row_only_the_fold_reads_is_similar(
    db_with_migrations: DatabasePool, who: str, tenants: str, worker_is: str
) -> None:
    """The case's row folds the tenant (decided an id; the shape keeps each tenant whole), and its samples are another
    tenant's line. A tenant's row under the shape rule is the line's only through the fold: its lines may be another
    tenant's, so a line there since the deploy is a similar line, not a sighting. Another tenant failing on reads
    ``inconclusive``, not ``not_healed``; the case's own tenant back there is never healed. By construction: with no
    digit in the tenant and no name decision in its frame, #833 does not find the line."""
    db = db_with_migrations
    our_tenant, their_tenant, other_tenant = TENANTS[tenants]
    ours, theirs = _folded_line(tenant=our_tenant), _folded_line(tenant=their_tenant)
    other = _folded_line(tenant=other_tenant) if who == "another-tenant" else ours
    reading = read_line(ours)
    tenant, worker = (place for _, place, _ in reading.observations())
    now = {tenant: VARIABLE, worker: NAME} if worker_is == "a-name" else {tenant: VARIABLE}
    folded = normalize_line(ours, with_learned((), LearnedIds({reading.frame: now})))
    assert folded == normalize_line(theirs, with_learned((), LearnedIds({reading.frame: now}))), "the fixture: one row"
    main_row = read_line(other).shape

    async def decided(repo: str) -> Any:
        return {reading.frame: now}

    await _row(db, folded, [5], raw=theirs)
    await _row(db, folded, [6, 7, 8], raw=other)
    await _row(db, main_row, [1, 9] if who == "another-tenant" else [9], raw=other)
    case_id = await _case(db, folded)
    verdict, evidence = (await _judged(db, DEPLOY + 2 * DAY, decided=decided))[case_id]
    assert signature_id(main_row) not in (evidence.get("learned_signature_ids") or []), (
        f"{who}: a row only the fold reads counted its lines as the line's: {evidence}"
    )
    assert verdict == "inconclusive", (
        f"{who}, {tenants}, the worker {worker_is}: a line in a row only the fold reads, since the deploy: {verdict!r} "
        f"({evidence})"
    )


def _svc_line(value: str) -> str:
    return '{"level":50,"msg":"order export failed","svc":"' + value + '"}'


#: One place, decided an id, whose values the shape rule keeps whole: the case's line's and its samples' values.
SVC_VALUES = {
    "words": ("svc-orders-primary", "svc-billing-primary"),
    "digits": ("svc-orders01-primary", "svc-billing01-primary"),
}


@pytest.mark.parametrize("applied", [False, True], ids=["not-applied", "applied"])
@pytest.mark.parametrize("values", sorted(SVC_VALUES))
async def test_a_line_going_on_only_in_a_row_only_the_fold_reads_is_never_healed(
    db_with_migrations: DatabasePool, values: str, applied: bool
) -> None:
    """The case is keyed on a row that folds its one place (decided an id), whose first window, so its only samples,
    is another value's line. After the deploy the stack wrote the case's line under the shape rule, whole, every day
    (turned to ``shadow`` for a while): a row only the fold reads, seen since the deploy. Whether the stack applies
    its decisions when the case is judged or not, and whether the value holds a digit or not, the case is never
    healed: such a line is a similar line by construction, not only where #833 or #835 find it."""
    db = db_with_migrations
    ours, theirs = (_svc_line(value) for value in SVC_VALUES[values])
    reading = read_line(ours)
    [place] = [each for _, each, _ in reading.observations()]
    now = {reading.frame: {place: VARIABLE}}
    folded = normalize_line(ours, with_learned((), LearnedIds(now)))
    assert folded == normalize_line(theirs, with_learned((), LearnedIds(now))), "the fixture: one folded row"
    assert reading.shape != folded and SVC_VALUES[values][0] in reading.shape, "the fixture: the shape keeps it whole"

    async def decided(repo: str) -> Any:
        return now

    await _row(db, folded, [5], raw=theirs)
    await _row(db, folded, [7, 8], raw=ours)
    await _row(db, reading.shape, [9, 10, 11, 12, 13], raw=ours)
    verdicts = []
    for days in (3, 5, 6):
        case_id = await _case(db, folded)
        verdict, evidence = (await _judged(db, DEPLOY + days * DAY, decided=decided, applied=applied))[case_id]
        verdicts.append((days, verdict, evidence.get("learned_similar_signature_ids")))
        await db.execute("DELETE FROM healing_cases")
    assert all(verdict != "healed" for _, verdict, _ in verdicts), (
        f"{values}, decisions applied {applied}: the case's line went on every day since the deploy in a row only "
        f"its fold reads, and the case read healed: {verdicts}"
    )


@pytest.mark.parametrize("with_row", [False, True], ids=["no-row", "a-row-before"])
async def test_a_quiet_tick_s_line_only_the_fold_reads_is_never_healed(
    db_with_migrations: DatabasePool, with_row: bool
) -> None:
    """The case's line seen since the deploy only by a quiet tick (#841), whose lines are never written to the
    memory, under the shape rule's template, which only the case's fold reads (a value with no digit, no name
    decision in its frame): a similar line, never healed. ``with_row``: that template has a row from before the
    deploy, its history."""
    from embry0.storage.repositories.watcher_runs import QuietSighting

    db = db_with_migrations
    ours, theirs = (_svc_line(value) for value in SVC_VALUES["words"])
    reading = read_line(ours)
    [place] = [each for _, each, _ in reading.observations()]
    now = {reading.frame: {place: VARIABLE}}
    folded = normalize_line(ours, with_learned((), LearnedIds(now)))

    async def decided(repo: str) -> Any:
        return now

    if with_row:
        await _row(db, reading.shape, [0], raw=ours)
    await _row(db, folded, [5], raw=theirs)
    await _row(db, folded, [7, 8], raw=ours)
    runs = WatcherRunsRepository(db)
    start = MONDAY + 5 * DAY
    await runs.create(
        window_start=start,
        window_end=DEPLOY,
        action="no_change",
        log_lines=8,
        repo=REPO,
        recorded_from=start,
        recorded_to=DEPLOY,
    )
    seen = DEPLOY + 20 * HOUR
    await runs.create(
        window_start=DEPLOY,
        window_end=seen + HOUR,
        action="skipped_quiet",
        log_lines=1,
        repo=REPO,
        recorded_from=DEPLOY,
        recorded_to=seen + HOUR,
        quiet_sightings=[QuietSighting(signature_id(reading.shape), reading.shape, seen)],
    )
    await runs.create(
        window_start=seen + HOUR,
        window_end=DEPLOY + 6 * DAY,
        action="no_change",
        log_lines=8,
        repo=REPO,
        recorded_from=seen + HOUR,
        recorded_to=DEPLOY + 6 * DAY,
    )
    case_id = await _case(db, folded)
    verdict, evidence = (await _judged(db, DEPLOY + 5 * DAY + HOUR, decided=decided, recorded=True))[case_id]
    assert verdict != "healed", (
        f"with a row before: {with_row}: the case's line seen by a quiet tick since the deploy, under a template only "
        f"its fold reads, read healed ({evidence})"
    )
    if verdict is not None:  # with a row before, its history may still hold the case back: it waits
        assert evidence.get("learned_similar_signature_ids") == [signature_id(reading.shape)], evidence


@pytest.mark.parametrize("pad", [215, 222, 228, 230])
async def test_a_folded_place_the_earlier_row_s_cut_shortens(db_with_migrations: DatabasePool, pad: int) -> None:
    """The case's line's row before the fold wrote the worker whole, in a template cut inside the worker's token (and
    the case's own template may be cut inside its ``inst-<id>``): read as far as the cut leaves it."""
    ours, theirs = _folded_line(pad=pad), _folded_line(pad=pad, worker=THEIRS)
    tenant, worker = (place for _, place, _ in read_line(ours).observations())
    verdict, evidence = await _folded(
        db_with_migrations, ours, theirs, {tenant: NAME, worker: NAME}, {tenant: NAME, worker: VARIABLE}
    )
    assert verdict != "healed", f"pad {pad}: a folded place the earlier row's cut shortens: {verdict!r} ({evidence})"


async def test_merging_the_line_s_other_rows_never_shortens_its_longest_silence(
    db_with_migrations: DatabasePool,
) -> None:
    """A case moved by a rule change has the quiet between its earlier row and its own as its longest silence. Its
    line's shape-rule row, which also holds a twin that fired every day in between, spans that quiet: merged with it,
    the spans leave a shorter gap, which must never replace the longer silence the case's own rows show."""
    db = db_with_migrations
    earlier = '{"level":<n>,"msg":"order export failed","worker":"<masked>"}'
    await _row(db, earlier, [0])
    await _row(db, NAMED, [7, 8])
    await _row(db, SHAPE, [0, 1, 2, 3, 4, 5, 6], raw=TWIN)
    case_id = await _case(db, earlier)
    service = HealingCaseService(HealingCasesRepository(db))
    await service.rekey_signature(case_id, signature_id=signature_id(NAMED), signature=NAMED)
    verdict, evidence = (await _judged(db, DEPLOY + 2 * DAY, decided=_decisions()))[case_id]
    assert verdict != "healed", (
        f"the line's other row shortened the case's longest silence: {verdict!r} 2 days after a useless fix "
        f"(longest silence {evidence.get('longest_silence_s')} s, learned ids {evidence.get('learned_signature_ids')}, "
        f"earlier ids {evidence.get('earlier_signature_ids')})"
    )


async def test_the_quiet_before_the_case_s_rows_is_aged_from_their_first_sighting(
    db_with_migrations: DatabasePool,
) -> None:
    """The 15-to-30-day rule counts from the sighting that ended the quiet, the case's own rows' first, not from the
    other rows': an old shape row and a young row of the case still count the quiet between them."""
    db = db_with_migrations
    await _row(db, SHAPE, [-40])
    await _row(db, NAMED, [7, 8])
    case_id = await _case(db, NAMED)
    verdict, evidence = (await _judged(db, DEPLOY + 2 * DAY, decided=_decisions()))[case_id]
    assert verdict != "healed", (
        f"the quiet before the case's young row was aged from the old row: {verdict!r} {evidence}"
    )


async def test_a_line_s_other_row_that_cannot_be_read_makes_the_case_wait(db_with_migrations: DatabasePool) -> None:
    """Unreadable is not absent: judged without it, the case would read only its history since the move."""
    db = db_with_migrations
    await _row(db, SHAPE, [0])
    await _row(db, NAMED, [7, 8])
    case_id = await _case(db, NAMED)
    store = LogSignaturesRepository(db)
    real = store.get

    async def get(sid: str, *, repo: str | None = None) -> Any:
        if sid == signature_id(SHAPE):
            raise RuntimeError("the store is down for this row")
        return await real(sid, repo=repo)

    store.get = get  # type: ignore[method-assign]
    verdict, _ = (await _judged(db, DEPLOY + 7 * DAY + HOUR, decided=_decisions(), store=store))[case_id]
    assert verdict is None, f"a case whose line's other row could not be read was judged: {verdict!r}"


async def test_a_new_value_of_a_long_decided_name_reads_inconclusive_never_healed(
    db_with_migrations: DatabasePool,
) -> None:
    """The cost the change takes on the safe side: a long-lived instance id, decided a name 27 days ago, changes at a
    restart, and the fix of the case opened on the new id's row works. The line's row under the old id is another
    value of the name, not read; its shape-rule row was last written when the frame was decided, so the quiet since
    counts as the line's. Too rare to judge: ``inconclusive`` after the full week, for a person to decide, where
    ``main`` reads ``healed``. Never ``healed``."""
    db = db_with_migrations
    old = LINE
    new = '{"level":50,"msg":"order export failed","worker":"inst-bnmcxzlk-trwplkjh"}'
    named_old = normalize_line(old, with_learned((), LearnedIds({FRAME: {PLACE: NAME}})))
    named_new = normalize_line(new, with_learned((), LearnedIds({FRAME: {PLACE: NAME}})))
    await _row(db, SHAPE, [-20], raw=old)
    await _row(db, named_old, list(range(-19, 7)), raw=old)
    await _row(db, named_new, [7, 8], raw=new)
    seen = []
    for days in (2, 3, 7, 8):
        case_id = await _case(db, named_new)
        verdict, evidence = (await _judged(db, DEPLOY + days * DAY, decided=_decisions()))[case_id]
        seen.append((days, verdict, evidence.get("rate_basis")))
        await db.execute("DELETE FROM healing_cases")
    assert all(verdict != "healed" for _, verdict, _ in seen), f"a new value of a long-decided name read healed: {seen}"
    assert seen[-1][1:] == ("inconclusive", "longest_silence"), f"judged on each day after its deploy: {seen}"
