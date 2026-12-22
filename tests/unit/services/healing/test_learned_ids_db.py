"""Ids learned from how parts vary (#832): the store, the watcher and confirm-healed, on Postgres.

The pure half is ``tests/unit/services/test_learned_ids.py``.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from embry0.services import log_signatures
from embry0.services.healing.confirm_sweep import ConfirmHealedSweep
from embry0.services.healing.lifecycle import ResolutionPath
from embry0.services.healing.service import HealingCaseService, TrackerRef
from embry0.services.log_signatures import LogCluster, normalize_line, signature_id
from embry0.storage.database import DatabasePool
from embry0.storage.repositories.healing_cases import HealingCasesRepository
from embry0.storage.repositories.log_signatures import LogSignaturesRepository
from tests.unit.services.healing.watcher_harness import _as_entries, build_watcher

pytestmark = pytest.mark.requires_postgres

REPO = "owner/repo"
HOUR = timedelta(hours=1)
QUIET = "NO_ISSUE\nRATIONALE: known"
#: An id the shape rule lets through: a random part beside a word.
ESCAPED = "declined payment-intent-{rid} for the order"
#: Each one the shape rule keeps (checked below).
ESCAPED_IDS = ["w02707bq", "wea5hh95", "6knffckv", "ayml3rlr", "nuabg8h1"]
#: Twin names the shape rule folds into one id.
TWIN = "disk full on node-{name}"
TWINS = ["c5xlarge-useast1a", "m5xlarge-uswest2b", "r6large-euwest1c"]


def _parts(db: DatabasePool) -> Any:
    from embry0.storage.repositories import signature_parts

    return signature_parts.SignaturePartsRepository(db)


def _observation(line: str) -> tuple[str, int, str]:
    observe = getattr(log_signatures, "observe", None)
    assert observe is not None, "nothing observes a line's correlation-id tokens"
    [found] = observe(line)
    return found


async def _observe(db: DatabasePool, lines: list[str], *, at: datetime, values: int = 3, ticks: int = 3) -> None:
    seen: dict[tuple[str, int], tuple[int, set[str]]] = {}
    for line in lines:
        frame, place, value = _observation(line)
        count, found = seen.get((frame, place), (0, set()))
        seen[(frame, place)] = (count + 1, found | {value})
    await _parts(db).observe(seen, repo=REPO, at=at, min_values=values, min_ticks=ticks)


async def _escape_is_an_id(db: DatabasePool, *, at: datetime) -> None:
    """The escape's part made an id by its three values over two ticks, the last at ``at``."""
    await _observe(db, [ESCAPED.format(rid=rid) for rid in ESCAPED_IDS[:2]], at=at - timedelta(minutes=5))
    await _observe(db, [ESCAPED.format(rid=ESCAPED_IDS[2])], at=at)


async def _decision(db: DatabasePool, line: str) -> str | None:
    frame, place, _ = _observation(line)
    decisions, _ = await _parts(db).decisions(repo=REPO)
    return decisions.get(frame, {}).get(place)


def test_the_fixture_ids_escape_the_shape_rule_and_the_twins_fold() -> None:
    assert all(normalize_line(ESCAPED.format(rid=rid)) == ESCAPED.format(rid=rid) for rid in ESCAPED_IDS)
    assert {normalize_line(TWIN.format(name=name)) for name in TWINS} == {"disk full on node-<id>"}


# ---- the store -----------------------------------------------------------------------------------


async def test_a_part_is_an_id_at_its_k_th_distinct_value(db_with_migrations: DatabasePool) -> None:
    db = db_with_migrations
    now = datetime.now(UTC)
    await _observe(db, [ESCAPED.format(rid=ESCAPED_IDS[0])], at=now - 2 * HOUR)
    await _observe(db, [ESCAPED.format(rid=ESCAPED_IDS[1])], at=now - HOUR)
    assert await _decision(db, ESCAPED.format(rid=ESCAPED_IDS[0])) is None, (
        "two values made a part an id, or two ticks a name"
    )
    await _observe(db, [ESCAPED.format(rid=ESCAPED_IDS[2])], at=now)
    assert await _decision(db, ESCAPED.format(rid=ESCAPED_IDS[0])) == "variable", (
        "three distinct values did not make an id"
    )


async def test_k_values_in_one_tick_make_no_id_until_a_later_tick_brings_one(db_with_migrations: DatabasePool) -> None:
    """One window whose lines show K values (one noisy source, a client that sets the token) does not decide a part
    an id for good: a later tick must bring a value too. Seen again with the same values, it stays undecided, and
    with K values it is no name either."""
    db = db_with_migrations
    now = datetime.now(UTC)
    await _observe(db, [ESCAPED.format(rid=rid) for rid in ESCAPED_IDS[:3]], at=now - 3 * HOUR)
    assert await _decision(db, ESCAPED.format(rid=ESCAPED_IDS[0])) is None, "one window's three values made an id"
    for hours in (2, 1):
        await _observe(db, [ESCAPED.format(rid=rid) for rid in ESCAPED_IDS[:3]], at=now - hours * HOUR)
    assert await _decision(db, ESCAPED.format(rid=ESCAPED_IDS[0])) is None, (
        "the same three values, seen again, decided the part"
    )
    await _observe(db, [ESCAPED.format(rid=ESCAPED_IDS[3])], at=now)
    assert await _decision(db, ESCAPED.format(rid=ESCAPED_IDS[0])) == "variable", (
        "a later tick's new value did not make an id"
    )


async def test_a_part_seen_in_enough_ticks_with_fewer_values_is_a_name_and_an_id_later(
    db_with_migrations: DatabasePool,
) -> None:
    db = db_with_migrations
    now = datetime.now(UTC)
    for hour in (3, 2, 1):
        await _observe(db, [TWIN.format(name=TWINS[hour % 2])], at=now - hour * HOUR)
    assert await _decision(db, TWIN.format(name=TWINS[0])) == "name", "two names seen in three ticks were not names"
    await _observe(db, [TWIN.format(name=TWINS[2])], at=now)
    assert await _decision(db, TWIN.format(name=TWINS[0])) == "variable", "a third distinct name did not fold the slot"
    for hour in (1, 2, 3):
        await _observe(db, [TWIN.format(name=TWINS[0])], at=now + hour * HOUR)
    assert await _decision(db, TWIN.format(name=TWINS[0])) == "variable", "an id went back to a name"


async def test_a_part_keeps_at_most_k_value_hashes_and_never_a_value(db_with_migrations: DatabasePool) -> None:
    db = db_with_migrations
    await _observe(db, [ESCAPED.format(rid=rid) for rid in ESCAPED_IDS], at=datetime.now(UTC))
    [row] = await db.fetch("SELECT value_ids FROM signature_parts WHERE repo = $1", REPO)
    assert len(row["value_ids"]) == 3, row
    assert not any(rid in value for rid in ESCAPED_IDS for value in row["value_ids"]), row


async def test_decisions_are_each_stack_s_own_and_read_since_a_time(db_with_migrations: DatabasePool) -> None:
    db = db_with_migrations
    now = datetime.now(UTC)
    await _escape_is_an_id(db, at=now - HOUR)
    other, _ = await _parts(db).decisions(repo="other/repo")
    assert other == {}, f"one stack's decisions were read for another: {other}"
    found, latest = await _parts(db).decisions(repo=REPO)
    assert found and latest == now - HOUR
    again, _ = await _parts(db).decisions(repo=REPO, since=latest)
    assert again == {}, "decisions read again since the latest one"


async def test_an_id_stays_an_id_when_the_threshold_is_raised(db_with_migrations: DatabasePool) -> None:
    """Decided at three values; the stack then asks for five values, and one tick for a name. A decision only moves
    forward: the part stays an id."""
    db = db_with_migrations
    now = datetime.now(UTC)
    await _escape_is_an_id(db, at=now - HOUR)
    await _observe(db, [ESCAPED.format(rid=ESCAPED_IDS[0])], at=now, values=5, ticks=1)
    assert await _decision(db, ESCAPED.format(rid=ESCAPED_IDS[0])) == "variable", "an id went back when K was raised"


async def test_value_hashes_stay_capped_across_ticks(db_with_migrations: DatabasePool) -> None:
    db = db_with_migrations
    now = datetime.now(UTC)
    await _observe(db, [ESCAPED.format(rid=rid) for rid in ESCAPED_IDS[:2]], at=now - HOUR)
    await _observe(db, [ESCAPED.format(rid=rid) for rid in ESCAPED_IDS[2:]], at=now)
    [row] = await db.fetch("SELECT value_ids FROM signature_parts WHERE repo = $1", REPO)
    assert len(row["value_ids"]) == 3, f"a part kept {len(row['value_ids'])} value hashes over two ticks"


async def test_a_tick_counts_once_however_many_lines_it_showed(db_with_migrations: DatabasePool) -> None:
    """Two ticks of three lines each, one value: two ticks, not six, so not yet a name."""
    db = db_with_migrations
    now = datetime.now(UTC)
    for hours in (2, 1):
        await _observe(db, [TWIN.format(name=TWINS[0])] * 3, at=now - hours * HOUR)
    assert await db.fetchval("SELECT ticks FROM signature_parts WHERE repo = $1", REPO) == 2
    assert await _decision(db, TWIN.format(name=TWINS[0])) is None, "two ticks made a part a name"


# ---- the watcher -------------------------------------------------------------------------------------


def _watcher(db: DatabasePool, mode: str, deliverables: list[str] | None = None, **config: Any) -> Any:
    svc, linear, _ = build_watcher(
        db,
        repo=REPO,
        deliverables=deliverables or [QUIET] * 8,
        section_overrides={"learned_ids": mode},
        **config,
    )
    # A tree with no store of learned ids (main) runs these as main's watcher: each fails on its own message.
    try:
        svc._parts = _parts(db)
    except ImportError:
        pass
    return svc, linear


async def _tick(svc: Any, lines: list[str], base: datetime | None = None) -> dict[str, Any]:
    """One tick of ``lines``, stamped now unless ``base`` says otherwise: a tick learns from lines after the time
    its stack last recorded, and the watcher's windows end at the clock."""
    svc._fetch_log_entries = AsyncMock(return_value=_as_entries(lines, base=base or datetime.now(UTC)))
    return await svc.run_once()


async def _templates(db: DatabasePool) -> set[str]:
    return {r["template"] for r in await db.fetch("SELECT template FROM log_signatures WHERE repo = $1", REPO)}


async def test_a_recurring_escape_is_one_signature_from_its_k_th_id_on(db_with_migrations: DatabasePool) -> None:
    """One line a tick, a new id each time, as a weekly warning does: the shape rule lets every id through, so on
    main each is a signature of its own. From the third on, the stack masks it."""
    db = db_with_migrations
    svc, _ = _watcher(db, "on")
    for rid in ESCAPED_IDS[:5]:
        await _tick(svc, [ESCAPED.format(rid=rid), "ERROR unrelated a", "ERROR unrelated b"])
    templates = {t for t in await _templates(db) if "declined" in t}
    masked = "declined payment-<id> for the order"
    assert masked in templates, f"the escape was never masked: {templates}"
    assert templates == {ESCAPED.format(rid=ESCAPED_IDS[0]), ESCAPED.format(rid=ESCAPED_IDS[1]), masked}, templates


@pytest.mark.parametrize(("mode", "kept"), [("on", "declined payment-<id> for the order"), ("shadow", None)])
async def test_a_quiet_window_s_sighting_is_made_with_what_the_stack_learned(
    db_with_migrations: DatabasePool, mode: str, kept: str | None
) -> None:
    """#841 and #832: a quiet window's line is kept as a sighting. On a stack that applies what it learned, it is
    kept under the template its memory would write, so a case keyed on that template sees it; in ``shadow``, as
    the memory writes it there."""
    db = db_with_migrations
    svc, _ = _watcher(db, mode)
    for rid in ESCAPED_IDS[:3]:
        await _tick(svc, [ESCAPED.format(rid=rid), "ERROR unrelated a", "ERROR unrelated b"])
    out = await _tick(svc, [ESCAPED.format(rid=ESCAPED_IDS[3])])
    assert out["action"] == "skipped_quiet", out
    [template] = [r["template"] for r in await db.fetch("SELECT template FROM watcher_quiet_sightings")]
    assert template == (kept or ESCAPED.format(rid=ESCAPED_IDS[3])), f"a quiet sighting in {mode} kept {template!r}"


async def test_shadow_learns_and_changes_no_template(db_with_migrations: DatabasePool) -> None:
    db = db_with_migrations
    svc, _ = _watcher(db, "shadow")
    for rid in ESCAPED_IDS[:4]:
        await _tick(svc, [ESCAPED.format(rid=rid), "ERROR unrelated a", "ERROR unrelated b"])
    templates = {t for t in await _templates(db) if "declined" in t}
    assert templates == {ESCAPED.format(rid=rid) for rid in ESCAPED_IDS[:4]}, f"shadow changed a template: {templates}"
    assert await _decision(db, ESCAPED.format(rid=ESCAPED_IDS[0])) == "variable", "shadow did not learn"


async def test_off_learns_nothing(db_with_migrations: DatabasePool) -> None:
    db = db_with_migrations
    svc, _ = _watcher(db, "off")
    for rid in ESCAPED_IDS[:4]:
        await _tick(svc, [ESCAPED.format(rid=rid), "ERROR unrelated a", "ERROR unrelated b"])
    assert await db.fetchval("SELECT count(*) FROM signature_parts") == 0


async def test_a_window_read_again_is_not_counted_again(db_with_migrations: DatabasePool) -> None:
    """A tick that does not move the window on reads its lines again: they were learned from already, and must not
    count as further ticks that saw a part (which would make an id seen in one request look like a name)."""
    db = db_with_migrations
    svc, _ = _watcher(db, "on")
    lines = [TWIN.format(name=TWINS[0]), "ERROR unrelated a", "ERROR unrelated b"]
    base = datetime.now(UTC) - HOUR
    for _ in range(3):
        await _tick(svc, lines, base)
    ticks = await db.fetchval("SELECT ticks FROM signature_parts WHERE repo = $1", REPO)
    assert ticks == 1, f"one window read three times counted {ticks} ticks"


async def test_a_line_at_the_end_of_a_window_read_again_is_not_counted_again(db_with_migrations: DatabasePool) -> None:
    """A tick's recorded time stops short of its window's end (#841's margin), but the tick learned from every line it
    read: a line in those last minutes, read again by the next tick, was learned from already."""
    db = db_with_migrations
    svc, _ = _watcher(db, "on")
    lines = [TWIN.format(name=TWINS[0]), "ERROR unrelated a", "ERROR unrelated b"]
    base = datetime.now(UTC) - timedelta(seconds=30)
    for _ in range(3):
        await _tick(svc, lines, base)
    ticks = await db.fetchval("SELECT ticks FROM signature_parts WHERE repo = $1", REPO)
    assert ticks == 1, f"a line from a window's last minutes, read three times, counted {ticks} ticks"


async def test_a_quiet_window_s_lines_are_learned_from_when_it_is_read_again(db_with_migrations: DatabasePool) -> None:
    """A quiet tick (fewer lines than the stack's minimum) records nothing and learns nothing; its window is read
    again until it fills. Its lines are fresh then, so a quiet tick must not move the frontier past them."""
    db = db_with_migrations
    svc, _ = _watcher(db, "on")
    base = datetime.now(UTC) - timedelta(minutes=30)
    out = await _tick(svc, [TWIN.format(name=TWINS[0])], base)
    assert out["action"] == "skipped_quiet", out
    await _tick(svc, [TWIN.format(name=TWINS[0]), "ERROR unrelated a", "ERROR unrelated b"], base)
    ticks = await db.fetchval("SELECT ticks FROM signature_parts WHERE repo = $1", REPO)
    assert ticks == 1, f"a quiet window's line, read again once the window filled, counted {ticks} ticks"


async def test_a_fleet_folds_once_it_shows_k_names(db_with_migrations: DatabasePool) -> None:
    db = db_with_migrations
    svc, _ = _watcher(db, "on")
    await _tick(svc, [TWIN.format(name=name) for name in TWINS])
    assert {t for t in await _templates(db) if "disk" in t} == {"disk full on node-<id>"}


async def test_twins_split_once_they_are_names_and_their_case_is_never_healed_while_either_fires(
    db_with_migrations: DatabasePool,
) -> None:
    """The shape rule folds two node types into one signature, and a case opens on it. Seen in three ticks with
    one name, the part is a name: the lines split. The case follows its own line (its raw samples, #835), and when
    the other twin fires after the fix it is not judged healed."""
    db = db_with_migrations
    now = datetime.now(UTC)
    folded = normalize_line(TWIN.format(name=TWINS[0]))
    assert folded == "disk full on node-<id>", "the fixture: the shape rule folds the twins"
    service = HealingCaseService(HealingCasesRepository(db))
    case = await service.open_case(
        repo=REPO,
        origin="watcher",
        title="Disks fill",
        signature=folded,
        signature_id=signature_id(folded),
        signature_source="evidence",
        tracker=TrackerRef("linear", "ENG-41", "https://linear.test/ENG-41"),
        at=now - 60 * HOUR,
    )
    case_id = str(case["id"])
    for hour in range(48):
        await LogSignaturesRepository(db).record_window(
            [
                LogCluster(
                    signature_id=signature_id(folded),
                    template=folded,
                    count=2,
                    samples=[TWIN.format(name=TWINS[0])] if hour == 0 else [],
                    first_seen=now - 58 * HOUR + hour * HOUR,
                    last_seen=now - 58 * HOUR + hour * HOUR + timedelta(minutes=5),
                )
            ],
            repo=REPO,
            observed_at=now - 58 * HOUR + hour * HOUR,
        )
    svc, linear = _watcher(db, "on")
    linear.states["ENG-41"] = "backlog"
    for _ in range(3):
        await _tick(svc, [TWIN.format(name=TWINS[0]), "ERROR unrelated a", "ERROR unrelated b"])
    moved = await service.get(case_id)
    assert moved is not None and moved["signature_id"] == signature_id(TWIN.format(name=TWINS[0])), (
        f"the case did not follow its own twin's line once the part was a name: {moved and moved['signature']}"
    )
    deploy = datetime.now(UTC)
    await service.record_merge(case_id, merge_sha="m-1", resolution_path=ResolutionPath.EMBRY0, at=deploy)
    await service.record_deploy(case_id, sha="d-1", marker_at=deploy)
    await _tick(svc, [TWIN.format(name=TWINS[1]), "ERROR unrelated a", "ERROR unrelated b"])

    tally = await ConfirmHealedSweep(
        cases_repo=HealingCasesRepository(db),
        cases_service=service,
        signatures_repo=LogSignaturesRepository(db),
        config=SimpleNamespace(watcher_repo=REPO),
        commenter=AsyncMock(),
        # Past the case's window: its line went eleven hours unseen between its last tick and the ones that moved
        # it (#838's longest silence), so it waits about a day and a half.
        clock=lambda: deploy + 48 * HOUR,
        learned_ids=AsyncMock(return_value=(await _parts(db).decisions(repo=REPO))[0]),
    ).run_once()
    assert tally["healed"] == 0 and tally["inconclusive"] == 1, (
        f"a case whose twin fired after the fix, two days of its own line's silence later, was judged: {tally}"
    )


async def test_the_sweep_reads_a_case_s_line_with_the_stack_s_decisions(db_with_migrations: DatabasePool) -> None:
    """A case opened on an escaped id's template; the stack has since learned it is an id, so the line fires after
    the fix under the masked template. With the stack's decisions the sweep reads it as the case's line."""
    db = db_with_migrations
    now = datetime.now(UTC)
    escaped = ESCAPED.format(rid=ESCAPED_IDS[0])
    service = HealingCaseService(HealingCasesRepository(db))
    case = await service.open_case(
        repo=REPO,
        origin="watcher",
        title="Payments declined",
        signature=normalize_line(escaped),
        signature_id=signature_id(normalize_line(escaped)),
        signature_source="evidence",
        tracker=TrackerRef("linear", "ENG-41", "https://linear.test/ENG-41"),
        at=now - 30 * HOUR,
    )
    await _escape_is_an_id(db, at=now - 20 * HOUR)
    await service.record_merge(
        str(case["id"]), merge_sha="m-1", resolution_path=ResolutionPath.EMBRY0, at=now - 7 * HOUR
    )
    await service.record_deploy(str(case["id"]), sha="d-1", marker_at=now - 6 * HOUR)
    masked = "declined payment-<id> for the order"
    await LogSignaturesRepository(db).record_window(
        [
            LogCluster(
                signature_id=signature_id(masked), template=masked, count=1, first_seen=now - HOUR, last_seen=now - HOUR
            )
        ],
        repo=REPO,
        observed_at=now - HOUR,
    )
    decisions, _ = await _parts(db).decisions(repo=REPO)
    tally = await ConfirmHealedSweep(
        cases_repo=HealingCasesRepository(db),
        cases_service=service,
        signatures_repo=LogSignaturesRepository(db),
        config=SimpleNamespace(watcher_repo=REPO),
        commenter=AsyncMock(),
        learned_ids=AsyncMock(return_value=decisions),
    ).run_once()
    assert tally["not_healed"] == 1, (
        f"the case's line, fired since the fix under its learned template, was missed: {tally}"
    )


async def test_the_app_reads_a_stack_s_decisions_only_when_it_applies_them(db_with_migrations: DatabasePool) -> None:
    from embry0.api import app as app_module
    from embry0.services.watcher_stacks import WatcherStack
    from embry0.settings.sections.watcher import WATCHER

    reader_for = getattr(app_module, "_stack_learned_ids", None)
    assert reader_for is not None, "the app has no reader of a stack's learned ids"
    db = db_with_migrations
    await _escape_is_an_id(db, at=datetime.now(UTC))
    rows = {
        REPO: WatcherStack(repo=REPO, logql="{x=1}", settings={"learned_ids": "on"}),
        "shadow/repo": WatcherStack(repo="shadow/repo", logql="{x=1}", settings={}),
    }
    state = SimpleNamespace(
        watcher_stacks_repo=SimpleNamespace(get=AsyncMock(side_effect=lambda repo: rows.get(repo))),
        settings=SimpleNamespace(snapshot=AsyncMock(return_value=SimpleNamespace(get=lambda _s: WATCHER.defaults()))),
        signature_parts_repo=_parts(db),
    )
    read = reader_for(SimpleNamespace(state=state))
    assert await read(REPO), "a stack that applies its learned ids got none"
    assert await read("shadow/repo") is None, "a stack in shadow had its decisions applied by the sweep"
    assert await read("gone/repo") is None


# ---- the first review: histories under ``on``, the way back, the running watcher --------------------------------

T0 = datetime(2026, 11, 2, 8, 0, tzinfo=UTC)
DEPLOY = T0 + 78 * HOUR
OPEN_HOUR = 6
#: The hour a stack in ``late_on`` goes from shadow to on: a case opened before the operator turned it on.
LATE_ON_HOUR = 40


class _History:
    """The first review's histories (#855's harness): hourly ticks on recorded time, the watcher's own learning and
    re-key each tick, a sweep every half hour after the deploy reading the stack's decisions as the app does. The
    case opens at hour 6 on its line's template, and its fix deploys at hour 78; ``fixed``: its error stops then."""

    def __init__(
        self, db: DatabasePool, mode: str, case_line: Any, other_lines: Any, fixed: bool, lines: Any = None
    ) -> None:
        """``lines``, when given, is ``(hour, stopped) -> the tick's lines in order``, the case's own among them."""
        from embry0.storage.repositories.watcher_runs import WatcherRunsRepository

        self.db, self.mode, self.case_line, self.other_lines, self.fixed = db, mode, case_line, other_lines, fixed
        self.lines = lines
        self.service = HealingCaseService(HealingCasesRepository(db))
        self.runs = WatcherRunsRepository(db)
        self.svc, _ = _watcher(db, self.mode_at(1))
        self.case_id = ""
        self.masks: Any = ()

    def mode_at(self, hour: int) -> str:
        return ("shadow" if hour < LATE_ON_HOUR else "on") if self.mode == "late_on" else self.mode

    async def tick(self, hour: int) -> None:
        from embry0.services.log_signatures import LogEntry, cluster_entries

        at = T0 + hour * HOUR
        start = at - HOUR
        if self.lines is not None:
            raw = [*self.lines(hour, self.fixed and at > DEPLOY), "ERROR unrelated a", "ERROR unrelated b"]
        else:
            own = self.case_line(hour)
            raw = [own] * 2 if own is not None and not (self.fixed and at > DEPLOY) else []
            raw += [*self.other_lines(hour), "ERROR unrelated a", "ERROR unrelated b"]
        step = min(timedelta(minutes=7), timedelta(minutes=50) / max(len(raw), 1))  # many lines: within the hour
        entries = [
            LogEntry(line=line, timestamp=start + timedelta(minutes=5) + n * step, service="svc")
            for n, line in enumerate(raw)
        ]
        self.svc._now = lambda: at  # type: ignore[method-assign]
        self.svc._config.section_overrides = {"learned_ids": self.mode_at(hour)}
        learn = getattr(self.svc, "_learn_ids", None)  # main learns nothing: its history runs as main's
        self.masks = await learn(entries, (), await self.svc._settings_now()) if learn is not None else ()
        clusters = cluster_entries(entries, masks=self.masks)
        read_time = await self.svc._read_time(start, at, start)
        await LogSignaturesRepository(self.db).record_window(
            clusters, repo=REPO, observed_at=start, read_time=read_time
        )
        await self.runs.create(
            window_start=start,
            window_end=at,
            action="no_change",
            log_lines=len(raw),
            repo=REPO,
            recorded_from=start,
            recorded_to=at - timedelta(minutes=2),
        )
        await self.opened_and_rekeyed(hour, at, clusters)

    async def opened_and_rekeyed(self, hour: int, at: datetime, clusters: Any) -> None:
        """The case opened at ``OPEN_HOUR`` on its line's template, and moved as the watcher moves it."""
        if hour == OPEN_HOUR:
            stored = normalize_line(self.case_line(hour), self.masks)
            case = await self.service.open_case(
                repo=REPO,
                origin="watcher",
                title="Case",
                signature=stored,
                signature_id=signature_id(stored),
                signature_source="evidence",
                tracker=TrackerRef("linear", "ENG-41", "https://linear.test/ENG-41"),
                at=at,
            )
            self.case_id = str(case["id"])
        if self.case_id:
            await self.svc._rekey_held_cases(clusters, self.masks)

    def reader(self, hour: int) -> Any:
        from embry0.api import app as app_module
        from embry0.services.watcher_stacks import WatcherStack
        from embry0.settings.sections.watcher import WATCHER

        rows = {REPO: WatcherStack(repo=REPO, logql="{x=1}", settings={"learned_ids": self.mode_at(hour)})}
        state = SimpleNamespace(
            watcher_stacks_repo=SimpleNamespace(get=AsyncMock(side_effect=lambda repo: rows.get(repo))),
            settings=SimpleNamespace(
                snapshot=AsyncMock(return_value=SimpleNamespace(get=lambda _s: WATCHER.defaults()))
            ),
            signature_parts_repo=_parts(self.db),
        )
        return app_module._stack_learned_ids(SimpleNamespace(state=state))

    def sweep_reader(self, hour: int) -> dict[str, Any]:
        """The sweep's reader of the stack's decisions, where the tree has one."""
        try:
            return {"learned_ids": self.reader(hour)}
        except (AttributeError, ImportError):
            return {}

    async def verdict(self) -> tuple[str | None, timedelta | None, dict[str, Any]]:
        hour = 1
        while T0 + hour * HOUR <= DEPLOY + 8 * 24 * HOUR:
            at = T0 + hour * HOUR
            await self.tick(hour)
            if at == DEPLOY:
                await self.service.record_merge(
                    self.case_id, merge_sha="m-1", resolution_path=ResolutionPath.EMBRY0, at=at - HOUR
                )
                await self.service.record_deploy(self.case_id, sha="d-1", marker_at=at)
            for half in (at, at + timedelta(minutes=30)):
                if half <= DEPLOY:
                    continue
                await ConfirmHealedSweep(
                    cases_repo=HealingCasesRepository(self.db),
                    cases_service=self.service,
                    signatures_repo=LogSignaturesRepository(self.db),
                    config=SimpleNamespace(watcher_repo=REPO),
                    clock=lambda when=half: when,
                    recorded_spans=self.runs.recorded_spans,
                    **self.sweep_reader(hour),
                ).run_once()
                case = await self.service.get(self.case_id)
                assert case is not None
                events = [e for e in case["events"] if e["event"] == "verdict_recorded"]
                if events:
                    updates = events[0]["detail"]["updates"]
                    return updates["healed_verdict"], half - DEPLOY, updates.get("verdict_evidence") or {}
            hour += 1
        return None, None, {}


def _rotating(before: str, after: str) -> Any:
    """A worker's line with its instance id, which the fix's deploy replaces, as a restart does."""
    message = '{{"level":50,"msg":"worker stalled","worker":"{token}"}}'
    return lambda hour: message.format(token=before if T0 + hour * HOUR < DEPLOY else after)


def _twins(a: str, b: str) -> tuple[Any, Any]:
    message = '{{"level":50,"msg":"disk full","node":"{token}"}}'
    return (lambda hour: message.format(token=a)), (lambda hour: [message.format(token=b)])


#: Two spellings of one error, one template under the shape rule (they part a few characters past its cut), the
#: first of which is the row's samples, the second what goes on.
BAND = '{"level":50,"msg":"worker stalled","worker":"inst-lq3k9z2a-x81fp0ce","detail":"' + "w" * 252


def _band(hour: int) -> str | None:
    if hour < 5:
        return None
    return BAND + (' alpha tail"}' if hour == 5 else ' omega tail"}')


def test_the_history_fixtures_read_as_the_review_s() -> None:
    for token in (
        "inst-qwrtzpkd-hjkdfxvm",
        "inst-bnmcxzlk-trwplkjh",
        "tls-upstream-handshake",
        "tls-downstream-handshake",
    ):
        assert normalize_line(f"x {token} y") == f"x {token.split('-')[0]}-<id> y", f"the shape rule keeps {token}"
    assert normalize_line(_band(5) or "") == normalize_line(_band(6) or ""), "the band's spellings are two templates"


async def test_a_name_kept_whole_whose_value_changes_at_the_deploy_is_not_healed(
    db_with_migrations: DatabasePool, asked: str
) -> None:
    """The first review's r_letters: one replica's instance id, letters only, shows one value for days, so the stack
    decides it a name and keeps it whole. The fix's deploy restarts the worker, the id changes, and the error goes on
    under the new value: another template, held by none of the case's, and with no digit no similar line by its
    outline. It is a line of the case's frame: similar, so the case is not healed (it read healed six hours after the
    fix; main reads not_healed at +1 h, as it masks both values)."""
    history = _History(
        db_with_migrations, "on", _rotating("inst-qwrtzpkd-hjkdfxvm", "inst-bnmcxzlk-trwplkjh"), lambda h: [], False
    )
    verdict, after, evidence = await history.verdict()
    assert verdict not in (None, "healed"), (
        f"its error going on under the new id read {verdict} at +{after}: {evidence}"
    )


async def test_a_letter_only_twin_that_goes_on_keeps_its_fixed_twin_s_case_from_healed(
    db_with_migrations: DatabasePool, asked: str
) -> None:
    """The first review's t_letters: twins the shape rule folds (four consonants in a row), decided names, so their
    lines split. The case is twin A's; its fix stops A, and twin B goes on. B's line is of the case's frame, so the
    case is not read healed while it fires (it read healed four hours after the fix), as the spec says."""
    case_line, others = _twins("tls-upstream-handshake", "tls-downstream-handshake")
    verdict, after, evidence = await _History(db_with_migrations, "on", case_line, others, True).verdict()
    assert verdict == "inconclusive", f"twin B going on beside its fixed twin read {verdict} at +{after}: {evidence}"


async def test_two_spellings_of_one_cut_template_share_a_frame_when_the_stack_turns_on(
    db_with_migrations: DatabasePool,
) -> None:
    """The first review's band: two spellings of one error share a cut template under the shape rule but parted
    past the frame's old cut, so the second's id was decided a name and the first's never was. From ``on``, the
    error went to a new template while the case, opened in shadow on the first spelling, stayed settled on the old
    one: healed five days after the fix while the error went on. Cut where the template is cut, the two share one
    frame and one decision, and the case follows its line (#835)."""
    verdict, after, evidence = await _History(db_with_migrations, "late_on", _band, lambda h: [], False).verdict()
    assert verdict == "not_healed", f"the error going on as its second spelling read {verdict} at +{after}: {evidence}"


NOISE = ["ERROR unrelated a", "ERROR unrelated b"]
MASKED = "declined payment-<id> for the order"


async def _escaped_once_masked(svc: Any) -> None:
    """The escape seen in three ticks, a new id each: an id from then on."""
    for rid in ESCAPED_IDS[:3]:
        await _tick(svc, [ESCAPED.format(rid=rid), *NOISE])


async def test_a_running_watcher_sees_a_name_become_an_id(db_with_migrations: DatabasePool) -> None:
    """The first review's x6: twins seen in three ticks are names; a third node makes the place an id. The running
    watcher reads only the decisions made since its last read, so the change must reach it: from then on it folds
    the twins, as the sweep reads them."""
    db = db_with_migrations
    svc, _ = _watcher(db, "on")
    for hour in range(3):
        await _tick(svc, [TWIN.format(name=TWINS[hour % 2]), *NOISE])
    await _tick(svc, [TWIN.format(name=TWINS[2]), *NOISE])
    await _tick(svc, [TWIN.format(name=TWINS[0]), *NOISE])
    [latest] = [
        r["template"]
        for r in await db.fetch(
            "SELECT template FROM log_signatures WHERE repo = $1 AND template LIKE 'disk%' "
            "ORDER BY last_seen_at DESC LIMIT 1",
            REPO,
        )
    ]
    assert latest == "disk full on node-<id>", f"a running watcher kept a name its store made an id: {latest!r}"


async def test_decisions_made_in_different_ticks_all_apply(db_with_migrations: DatabasePool) -> None:
    """The first review's x7: one frame's escape decided an id, another frame's later; the running watcher applies
    both (a later read adds to the decisions it holds)."""
    db = db_with_migrations
    other = "refused payment-intent-{rid} at the gateway"
    svc, _ = _watcher(db, "on")
    for rid in ESCAPED_IDS[:3]:
        await _tick(svc, [ESCAPED.format(rid=rid), *NOISE])
    for rid in ESCAPED_IDS[:3]:
        await _tick(svc, [other.format(rid=rid), *NOISE])
    await _tick(svc, [ESCAPED.format(rid=ESCAPED_IDS[4]), other.format(rid=ESCAPED_IDS[4]), *NOISE])
    raw = {t for t in await _templates(db) if ESCAPED_IDS[4] in t}
    assert not raw, f"a decision made in an earlier tick was dropped: {raw}"


async def test_a_store_that_fails_keeps_the_decisions_last_read(db_with_migrations: DatabasePool) -> None:
    """The first review's x8: the store fails in a tick of a stack ``on``; the watcher applies what it read before."""
    db = db_with_migrations
    svc, _ = _watcher(db, "on")
    await _escaped_once_masked(svc)

    class Broken:
        async def observe(self, *_a: Any, **_k: Any) -> None:
            raise RuntimeError("store down")

        async def decisions(self, *_a: Any, **_k: Any) -> Any:
            raise RuntimeError("store down")

        async def decided(self, *_a: Any, **_k: Any) -> Any:
            raise RuntimeError("store down")

        async def prune(self, *_a: Any, **_k: Any) -> Any:
            raise RuntimeError("store down")

    svc._parts = Broken()
    await _tick(svc, [ESCAPED.format(rid=ESCAPED_IDS[4]), *NOISE])
    raw = {t for t in await _templates(db) if ESCAPED_IDS[4] in t}
    assert not raw, f"a store that failed dropped the decisions last read: {raw}"


@pytest.mark.parametrize("off_meanwhile", [False, True], ids=["on", "off-then-on"])
async def test_deleting_a_stack_s_rows_resets_its_running_watcher(
    db_with_migrations: DatabasePool, off_meanwhile: bool
) -> None:
    """The first review's x1 and x2: the way to reset a stack's learning is to delete its rows. The running watcher
    holds the decisions it read; it finds the store holds fewer and reads them again, so its next tick masks nothing
    the store no longer decides, as the sweep reads it, with no restart; and after the stack was off meanwhile too."""
    db = db_with_migrations
    svc, _ = _watcher(db, "on")
    await _escaped_once_masked(svc)
    assert MASKED in await _templates(db), "the fixture: the escape is masked"
    if off_meanwhile:
        svc._config.section_overrides = {"learned_ids": "off"}
        await _tick(svc, ["ERROR other x", *NOISE])
    await db.execute("DELETE FROM signature_parts WHERE repo = $1", REPO)
    svc._config.section_overrides = {"learned_ids": "on"}
    await _tick(svc, [ESCAPED.format(rid=ESCAPED_IDS[4]), *NOISE])
    assert ESCAPED.format(rid=ESCAPED_IDS[4]) in await _templates(db), (
        "a running watcher still masked an escape whose decision was deleted"
    )


async def test_a_watcher_forgets_parts_its_stack_no_longer_logs(db_with_migrations: DatabasePool) -> None:
    """A frame unseen for 30 days (one the stack no longer logs, or a mask change orphaned) is forgotten, once a day:
    the table does not grow with every frame ever seen."""
    db = db_with_migrations
    now = datetime.now(UTC)
    await _observe(db, [TWIN.format(name=TWINS[0])], at=now - 40 * 24 * HOUR)
    await _observe(db, [ESCAPED.format(rid=ESCAPED_IDS[0])], at=now - 20 * 24 * HOUR)
    observed = _observation(TWIN.format(name=TWINS[0]))
    await _parts(db).observe(
        {observed[:2]: (1, {observed[2]})}, repo="other/repo", at=now - 40 * 24 * HOUR, min_values=3, min_ticks=3
    )
    svc, _ = _watcher(db, "shadow")
    await _tick(svc, [*NOISE, "ERROR unrelated c"])
    assert await db.fetchval("SELECT count(*) FROM signature_parts WHERE repo = 'other/repo'") == 1, (
        "a watcher forgot another stack's parts"
    )
    frames = {r["frame_id"] for r in await db.fetch("SELECT frame_id FROM signature_parts WHERE repo = $1", REPO)}
    old, recent = _observation(TWIN.format(name=TWINS[0]))[0], _observation(ESCAPED.format(rid=ESCAPED_IDS[0]))[0]
    assert old not in frames, "a part unseen for 40 days was kept"
    assert recent in frames, "a part seen 20 days ago was forgotten"


async def test_a_running_watcher_forgets_old_parts_again_a_day_later_and_not_before(
    db_with_migrations: DatabasePool,
) -> None:
    """A watcher runs for weeks: it forgets the parts its stack no longer logs once a day, not only at its first
    tick (the table would grow again), and not at every tick (a delete a tick)."""
    db = db_with_migrations
    svc, _ = _watcher(db, "shadow")
    await _tick(svc, [*NOISE, "ERROR unrelated c"])
    await _observe(db, [TWIN.format(name=TWINS[0])], at=datetime.now(UTC) - 40 * 24 * HOUR)
    old = _observation(TWIN.format(name=TWINS[0]))[0]

    async def kept() -> bool:
        return bool(
            await db.fetchval("SELECT count(*) FROM signature_parts WHERE repo = $1 AND frame_id = $2", REPO, old)
        )

    await _tick(svc, [*NOISE, "ERROR unrelated c"])
    assert await kept(), "a watcher forgot parts again within the day: a delete every tick"
    svc._parts_pruned_at -= timedelta(days=1)
    await _tick(svc, [*NOISE, "ERROR unrelated c"])
    assert not await kept(), "a watcher forgot old parts at its first tick only: one that runs for weeks never again"


async def test_a_frame_of_two_decided_places_is_not_read_again_every_tick(db_with_migrations: DatabasePool) -> None:
    """A watcher compares the places it holds decided with the store's count, to find a reset. A frame of two decided
    places counts two; counted as one frame, the store would always seem to have gone back, and every tick would read
    every decision again."""
    db = db_with_migrations
    pair = "declined payment-intent-{a} for refund-intent-{b}"
    svc, _ = _watcher(db, "on")
    for a, b in zip(ESCAPED_IDS[:3], ESCAPED_IDS[2:5], strict=True):
        await _tick(svc, [pair.format(a=a, b=b), *NOISE])
    assert await _parts(db).decided(repo=REPO) == 2, "the fixture: both places of the pair are decided"
    reads: list[Any] = []
    read = svc._parts.decisions

    async def counted(**kwargs: Any) -> Any:
        reads.append(kwargs.get("since"))
        return await read(**kwargs)

    svc._parts.decisions = counted
    for _ in range(2):
        await _tick(svc, [pair.format(a=ESCAPED_IDS[0], b=ESCAPED_IDS[1]), *NOISE])
    assert reads and None not in reads, f"a watcher read every decision again with nothing deleted: {reads}"


async def test_a_row_keeps_every_template_main_made_of_its_lines_each_at_its_latest_line(
    db_with_migrations: DatabasePool,
) -> None:
    """A row keeps every template the shape rule made of its lines, uncapped (a frame of many names main keeps apart,
    folded into one row by an id decision, holds one each), each at its own latest line (the row's last where none had
    a time): a later window moves it on, a window replayed out of order never moves it back."""
    db = db_with_migrations
    template = "ERROR the store's fixture <id>"
    at = datetime.now(UTC) - 10 * HOUR
    shapes = [f"{n:016x}" for n in range(40)]

    async def write(when: datetime, which: list[str]) -> None:
        """One window, its row seen last at ``when``; template n's latest line n minutes before, the last one's
        without a time. Each template's lines have a frame of their own, kept the same way."""
        times: dict[str, datetime | None] = {shape: when - timedelta(minutes=n) for n, shape in enumerate(which)}
        times[which[-1]] = None if len(which) > 2 else times[which[-1]]
        await LogSignaturesRepository(db).record_window(
            [
                _cluster(
                    signature_id=signature_id(template),
                    template=template,
                    count=len(which),
                    samples=[template],
                    first_seen=when - HOUR,
                    last_seen=when,
                    shapes=times,
                    frames={"f" + shape[1:]: seen for shape, seen in times.items()},
                )
            ],
            repo=REPO,
            observed_at=when - HOUR,
        )

    await write(at, shapes)
    await write(at + 5 * HOUR, shapes[:1])
    await write(at + 2 * HOUR, shapes[:2])
    kept = {
        r["shape_id"]: r["last_seen_at"]
        for r in await db.fetch(
            "SELECT shape_id, last_seen_at FROM signature_shapes WHERE repo = $1 AND signature_id = $2",
            REPO,
            signature_id(template),
        )
    }
    assert sorted(kept) == shapes, (
        f"the row did not keep every one of its 40 templates under the shape rule: {len(kept)}"
    )
    found = (kept[shapes[0]], kept[shapes[1]], kept[shapes[2]], kept[shapes[39]])
    assert found == (at + 5 * HOUR, at + 2 * HOUR - timedelta(minutes=1), at - timedelta(minutes=2), at), (
        f"a template's time is not its own latest line's, did not move on, or a replay moved it back: {found}"
    )
    if await db.fetchval("SELECT to_regclass('signature_frames')"):
        frames = {
            r["frame_id"]: r["last_seen_at"]
            for r in await db.fetch("SELECT frame_id, last_seen_at FROM signature_frames WHERE repo = $1", REPO)
        }
        found = tuple(frames.get("f" + shapes[n][1:]) for n in (0, 1, 2, 39))
        assert found == (at + 5 * HOUR, at + 2 * HOUR - timedelta(minutes=1), at - timedelta(minutes=2), at), (
            f"a frame's time is not its own latest line's, did not move on, or a replay moved it back: {found}"
        )


async def test_one_write_that_names_a_row_twice_keeps_its_template_s_latest_line(
    db_with_migrations: DatabasePool,
) -> None:
    """A write that carries one row twice (two clusters of one id) is one row of the side table, at the later of the
    two lines: not refused, and not the first one's time."""
    db = db_with_migrations
    template = "ERROR the store's fixture <id>"
    at = datetime.now(UTC) - 10 * HOUR
    clusters = [
        _cluster(
            signature_id=signature_id(template),
            template=template,
            count=1,
            samples=[template],
            first_seen=at,
            last_seen=when,
            shapes={"0" * 16: when},
        )
        for when in (at + timedelta(minutes=5), at + timedelta(minutes=30), at + timedelta(minutes=10))
    ]
    await LogSignaturesRepository(db).record_window(clusters, repo=REPO, observed_at=at)
    kept = await db.fetch("SELECT last_seen_at FROM signature_shapes WHERE repo = $1", REPO)
    assert [r["last_seen_at"] for r in kept] == [at + timedelta(minutes=30)], f"the row's template kept {kept}"


async def test_the_sweep_reads_a_case_s_line_with_the_stack_s_masks_and_decisions(
    db_with_migrations: DatabasePool,
) -> None:
    """A stack with a mask of its own and a decision at once: the case's template was made with both, and its line
    fires since the fix under it. The sweep reads the case's templates with both, so the line is the case's."""
    db = db_with_migrations
    now = datetime.now(UTC)
    masks = [{"pattern": r"\brec_[a-z0-9]{8}\b", "replacement": "<record>"}]
    line = "declined payment-intent-{rid} for rec_k3v8q2m7"
    from embry0.services.log_signatures import LearnedIds, compile_masks, observe, with_learned

    compiled = compile_masks(masks)
    for at, rids in ((now - 20 * HOUR - timedelta(minutes=5), ESCAPED_IDS[:2]), (now - 20 * HOUR, ESCAPED_IDS[2:3])):
        seen: dict[tuple[str, int], tuple[int, set[str]]] = {}
        for rid in rids:
            [(frame, place, value)] = observe(line.format(rid=rid), compiled)
            count, values = seen.get((frame, place), (0, set()))
            seen[(frame, place)] = (count + 1, values | {value})
        await _parts(db).observe(seen, repo=REPO, at=at, min_values=3, min_ticks=3)
    decisions, _ = await _parts(db).decisions(repo=REPO)
    carried = with_learned(compile_masks(masks), LearnedIds(decisions))
    template = normalize_line(line.format(rid=ESCAPED_IDS[3]), carried)
    assert template == "declined payment-<id> for <record>", f"the fixture: {template}"
    service = HealingCaseService(HealingCasesRepository(db))
    case = await service.open_case(
        repo=REPO,
        origin="watcher",
        title="Payments declined",
        signature=template,
        signature_id=signature_id(template),
        signature_source="evidence",
        tracker=TrackerRef("linear", "ENG-41", "https://linear.test/ENG-41"),
        at=now - 30 * HOUR,
    )
    await service.record_merge(
        str(case["id"]), merge_sha="m-1", resolution_path=ResolutionPath.EMBRY0, at=now - 7 * HOUR
    )
    await service.record_deploy(str(case["id"]), sha="d-1", marker_at=now - 6 * HOUR)
    await LogSignaturesRepository(db).record_window(
        [
            LogCluster(
                signature_id=signature_id(template),
                template=template,
                count=1,
                first_seen=now - HOUR,
                last_seen=now - HOUR,
            )
        ],
        repo=REPO,
        observed_at=now - HOUR,
    )
    tally = await ConfirmHealedSweep(
        cases_repo=HealingCasesRepository(db),
        cases_service=service,
        signatures_repo=LogSignaturesRepository(db),
        config=SimpleNamespace(watcher_repo=REPO),
        commenter=AsyncMock(),
        signature_masks=AsyncMock(return_value=masks),
        learned_ids=AsyncMock(return_value=decisions),
    ).run_once()
    assert tally["not_healed"] == 1, (
        f"its line, fired since the fix under the mask and the decision, was missed: {tally}"
    )


async def test_a_silent_case_on_a_template_made_with_a_stack_mask_and_a_decision_is_settled(
    db_with_migrations: DatabasePool,
) -> None:
    """Its raw samples, read under the stack's mask and its decision, give its stored template: its silence since
    the fix counts. Read without the mask, they give another line (#835), and it read inconclusive."""
    from embry0.services.log_signatures import LearnedIds, compile_masks, observe, with_learned

    db = db_with_migrations
    now = datetime.now(UTC)
    masks = [{"pattern": r"\brec_[a-z0-9]{8}\b", "replacement": "<record>"}]
    compiled = compile_masks(masks)
    raw = f"declined payment-intent-{ESCAPED_IDS[0]} for rec_k3v8q2m7"
    [(frame, place, _)] = observe(raw, compiled)
    decisions = {frame: {place: "variable"}}
    template = normalize_line(raw, with_learned(compiled, LearnedIds(decisions)))
    assert template == "declined payment-<id> for <record>", f"the fixture: {template}"
    service = HealingCaseService(HealingCasesRepository(db))
    case = await service.open_case(
        repo=REPO,
        origin="watcher",
        title="Payments declined",
        signature=template,
        signature_id=signature_id(template),
        signature_source="evidence",
        tracker=TrackerRef("linear", "ENG-41", "https://linear.test/ENG-41"),
        at=now - 3 * 24 * HOUR,
    )
    for hour in range(48):
        at = now - 54 * HOUR + hour * HOUR
        await LogSignaturesRepository(db).record_window(
            [
                LogCluster(
                    signature_id=signature_id(template),
                    template=template,
                    count=24,
                    samples=[raw],
                    first_seen=at,
                    last_seen=at + timedelta(minutes=10),
                )
            ],
            repo=REPO,
            observed_at=at,
        )
    await service.record_merge(
        str(case["id"]), merge_sha="m-1", resolution_path=ResolutionPath.EMBRY0, at=now - 7 * HOUR
    )
    await service.record_deploy(str(case["id"]), sha="d-1", marker_at=now - 6 * HOUR)
    tally = await ConfirmHealedSweep(
        cases_repo=HealingCasesRepository(db),
        cases_service=service,
        signatures_repo=LogSignaturesRepository(db),
        config=SimpleNamespace(watcher_repo=REPO),
        commenter=AsyncMock(),
        signature_masks=AsyncMock(return_value=masks),
        learned_ids=AsyncMock(return_value=decisions),
    ).run_once()
    assert tally["healed"] == 1, f"a silent case on a template made with a mask and a decision was judged: {tally}"


def _cluster(**fields: Any) -> LogCluster:
    """A cluster with the shape-rule templates of its lines (``shapes``: id to its latest line), as this tree's
    clusters keep them (#832): a map, the second round's array of ids, or none."""
    shapes = fields.pop("shapes", {})
    frames = fields.pop("frames", {})
    kept = LogCluster.__dataclass_fields__
    if "shapes" in kept:
        fields["shapes"] = dict(shapes)
    elif "shape_ids" in kept:
        fields["shape_ids"] = list(shapes)
    if "frames" in kept:
        fields["frames"] = dict(frames)
    return LogCluster(**fields)


def _shape(line: str) -> str:
    """The id of the template main makes of ``line``: the shape rule alone."""
    return signature_id(normalize_line(line))


def _shapes(lines: list[str], template: str, at: datetime) -> dict[str, datetime]:
    """What a cluster of ``lines`` on ``template`` keeps of them at ``at``: main's templates that are not its own."""
    return {_shape(line): at for line in lines if normalize_line(line) != template}


def _frames(lines: list[str], template: str, at: datetime) -> dict[str, datetime]:
    """The frames of those same lines, as a cluster keeps them."""
    return {log_signatures.frame_id(line): at for line in lines if normalize_line(line) != template}


#: A worker's instance id, letters only: the shape rule masks it, a name decision keeps it whole.
WORKER = "worker stalled on inst-{token}"
OWN, OTHER = "qwrtzpkd-hjkdfxvm", "bnmcxzlk-trwplkjh"


def _named(line: str, place: int = 0) -> dict[str, dict[int, str]]:
    """Decisions that keep the token at ``place`` of ``line``'s frame whole."""
    return {log_signatures.frame_id(line): {place: log_signatures.NAME}}


async def _kept_case(
    db: DatabasePool,
    line: str,
    decisions: dict[str, dict[int, str]],
    now: datetime,
    *,
    samples: bool = True,
    shapes: bool = True,
    first: tuple[str, ...] = (),
    tracker: str = "ENG-41",
) -> str:
    """A case on ``line``'s template under ``decisions``, seen hourly for two days up to an hour before its fix,
    which deployed six hours ago (``samples``: its rows keep the raw line, after ``first``; ``shapes``: the store
    keeps its lines' templates under the shape rule, as rows written before it did do not)."""
    from embry0.services.log_signatures import LearnedIds, with_learned

    template = normalize_line(line, with_learned((), LearnedIds(decisions)))
    service = HealingCaseService(HealingCasesRepository(db))
    case = await service.open_case(
        repo=REPO,
        origin="watcher",
        title="Workers stall",
        signature=template,
        signature_id=signature_id(template),
        signature_source="evidence",
        tracker=TrackerRef("linear", tracker, f"https://linear.test/{tracker}"),
        at=now - 3 * 24 * HOUR,
    )
    for hour in range(48):
        at = now - 54 * HOUR + hour * HOUR
        await LogSignaturesRepository(db).record_window(
            [
                _cluster(
                    signature_id=signature_id(template),
                    template=template,
                    count=24,
                    samples=[*first, line] if samples else [],
                    first_seen=at,
                    last_seen=at + timedelta(minutes=10),
                    shapes=_shapes([line], template, at + timedelta(minutes=10)) if shapes else {},
                    frames=_frames([line], template, at + timedelta(minutes=10)) if shapes else {},
                )
            ],
            repo=REPO,
            observed_at=at,
        )
    case_id = str(case["id"])
    await service.record_merge(case_id, merge_sha="m-1", resolution_path=ResolutionPath.EMBRY0, at=now - 7 * HOUR)
    await service.record_deploy(case_id, sha="d-1", marker_at=now - 6 * HOUR)
    return case_id


async def _seen(
    db: DatabasePool, line: str, decisions: dict[str, dict[int, str]], at: datetime, repo: str = REPO
) -> None:
    """``line`` recorded once at ``at``, under ``decisions``, with its frame, as the watcher records it."""
    from embry0.services.log_signatures import LearnedIds, with_learned

    template = normalize_line(line, with_learned((), LearnedIds(decisions)))
    await LogSignaturesRepository(db).record_window(
        [
            _cluster(
                signature_id=signature_id(template),
                template=template,
                count=1,
                samples=[line],
                first_seen=at,
                last_seen=at,
                shapes=_shapes([line], template, at),
                frames=_frames([line], template, at),
            )
        ],
        repo=repo,
        observed_at=at,
    )


async def _judged(db: DatabasePool, case_id: str, decisions: dict[str, dict[int, str]]) -> tuple[str, dict[str, Any]]:
    service = HealingCaseService(HealingCasesRepository(db))
    await ConfirmHealedSweep(
        cases_repo=HealingCasesRepository(db),
        cases_service=service,
        signatures_repo=LogSignaturesRepository(db),
        config=SimpleNamespace(watcher_repo=REPO),
        commenter=AsyncMock(),
        learned_ids=AsyncMock(return_value=decisions),
    ).run_once()
    case = await service.get(case_id)
    assert case is not None
    events = [e for e in case["events"] if e["event"] == "verdict_recorded"]
    assert events, "the fixture: the case was not judged"
    updates = events[0]["detail"]["updates"]
    return updates["healed_verdict"], updates.get("verdict_evidence") or {}


@pytest.mark.parametrize("samples", [True, False], ids=["samples", "no-sample"])
async def test_another_value_of_a_name_kept_whole_is_a_similar_line(
    db_with_migrations: DatabasePool, samples: bool, asked: str
) -> None:
    """The case's own line is silent since its fix; the same token, decided a name, fires since with another value,
    letters only, so its outline is no help. A line of the case's frame (read from its raw samples, or from its
    template when its rows keep none): similar, so the case is inconclusive, not healed."""
    db = db_with_migrations
    now = datetime.now(UTC)
    own = WORKER.format(token=OWN)
    decisions = _named(own)
    case_id = await _kept_case(db, own, decisions, now, samples=samples)
    await _seen(db, WORKER.format(token=OTHER), decisions, now - 2 * HOUR)
    verdict, evidence = await _judged(db, case_id, decisions)
    assert verdict == "inconclusive", f"another value of a name kept whole, since the fix, read {verdict}: {evidence}"


@pytest.mark.parametrize(
    "where", ["before-the-deploy", "another-stack", "names-main-keeps-apart"], ids=lambda where: where
)
async def test_a_line_main_would_file_under_the_case_s_is_similar_only_since_its_deploy_on_its_stack(
    db_with_migrations: DatabasePool, where: str
) -> None:
    """The other value's line, before the case's deploy, or on another stack: not a similar line. Nor twins main keeps
    apart (``svc-orders-primary`` and ``svc-billing-primary``: the shape rule keeps both whole), decided names too:
    main files them under two templates, so the other is another problem, as on main. The case's silence counts:
    healed, as on main."""
    db = db_with_migrations
    now = datetime.now(UTC)
    if where == "names-main-keeps-apart":
        line = "upstream refused by svc-{a}-primary"
        own, other = line.format(a="orders"), line.format(a="billing")
        assert normalize_line(own) != normalize_line(other), "the fixture: main keeps the twins apart"
    else:
        own, other = WORKER.format(token=OWN), WORKER.format(token=OTHER)
    decisions = _named(own)
    case_id = await _kept_case(db, own, decisions, now)
    if where == "before-the-deploy":
        await _seen(db, other, decisions, now - 8 * HOUR)
    elif where == "another-stack":
        await _seen(db, other, decisions, now - 2 * HOUR, repo="other/repo")
    else:
        await _seen(db, other, decisions, now - 2 * HOUR)
    verdict, evidence = await _judged(db, case_id, decisions)
    assert verdict == "healed", f"the other line, {where}, made it {verdict}: {evidence}"


@pytest.mark.parametrize("before", ["from-before-the-upgrade", "kept"], ids=lambda before: before)
async def test_another_value_seen_before_the_deploy_and_again_since_is_a_similar_line(
    db_with_migrations: DatabasePool, before: str, asked: str
) -> None:
    """The other value's row fired a day before the case's fix and fires again since. Its main template was kept then
    (its time moves on with the later line), or not at all, as before migration 179 (the later write keeps it): a
    similar line either way."""
    db = db_with_migrations
    now = datetime.now(UTC)
    own, other = WORKER.format(token=OWN), WORKER.format(token=OTHER)
    decisions = _named(own)
    case_id = await _kept_case(db, own, decisions, now)
    await _seen(db, other, decisions, now - 30 * HOUR)
    if before == "from-before-the-upgrade" and await db.fetchval("SELECT to_regclass('signature_shapes')"):
        from embry0.services.log_signatures import LearnedIds, with_learned

        row = signature_id(normalize_line(other, with_learned((), LearnedIds(decisions))))
        for table in ("signature_shapes", "signature_frames"):
            if await db.fetchval("SELECT to_regclass($1)", table):
                await db.execute(f"DELETE FROM {table} WHERE repo = $1 AND signature_id = $2", REPO, row)
    await _seen(db, other, decisions, now - 2 * HOUR)
    verdict, evidence = await _judged(db, case_id, decisions)
    assert verdict == "inconclusive", (
        f"an older row of the other value ({before}), fired since the fix, read {verdict}: {evidence}"
    )


async def test_a_case_from_before_the_upgrade_asks_with_its_samples(db_with_migrations: DatabasePool) -> None:
    """A case whose rows were written before the store kept their lines' main templates, in a frame with a name place
    and an id place: its template's own shape is one main never makes (``ten-<id>``), so what it asks with is its raw
    samples', each of them (the first is another tenant's). The worker's id changed at the deploy and the case's
    tenant fails on: similar."""
    db = db_with_migrations
    now = datetime.now(UTC)
    own, other = _tenant_line(W_OLD, TENANTS[0]), _tenant_line(W_NEW, TENANTS[0])
    decisions = _tenant_decisions()
    case_id = await _kept_case(db, own, decisions, now, shapes=False, first=(_tenant_line(W_OLD, TENANTS[1]),))
    await _seen(db, other, decisions, now - 2 * HOUR)
    verdict, evidence = await _judged(db, case_id, decisions)
    assert verdict == "inconclusive", f"a case from before the upgrade, its error going on, read {verdict}: {evidence}"


async def test_another_value_of_a_name_kept_whole_seen_in_a_quiet_window_is_a_similar_line(
    db_with_migrations: DatabasePool, asked: str
) -> None:
    """The other value fired since the fix only in a quiet window: its sighting keeps its line's frame, and it is
    similar as a row of the memory is."""
    from embry0.storage.repositories.watcher_runs import WatcherRunsRepository

    db = db_with_migrations
    now = datetime.now(UTC)
    own, other = WORKER.format(token=OWN), WORKER.format(token=OTHER)
    decisions = _named(own)
    case_id = await _kept_case(db, own, decisions, now)
    svc, _ = _watcher(db, "on")
    svc._learned_view = log_signatures.LearnedIds(decisions)
    sightings = await svc._quiet_sightings(
        _as_entries([other], base=now - 2 * HOUR), now - HOUR, await svc._settings_now()
    )
    await WatcherRunsRepository(db).create(
        window_start=now - 2 * HOUR, window_end=now - HOUR, action="skipped_quiet", repo=REPO, quiet_sightings=sightings
    )
    verdict, evidence = await _judged(db, case_id, decisions)
    assert verdict == "inconclusive", (
        f"another value of a name kept whole, in a quiet window, read {verdict}: {evidence}"
    )
    assert [list(getattr(each, "shape_ids", ())) for each in sightings] == [[_shape(other)]], (
        f"the quiet sighting did not keep its line's template under the shape rule: {sightings}"
    )


SHORT, LONG = "qwrtzp-hjkdfx", "qwrtzpkdbnmcxz-hjkdfxvmtrwplk"


def _long_line(token: str, word: str) -> str:
    """A line whose template under the shape rule is 308 characters: with a short value kept whole by a name decision
    it is 317, uncut; with a long one, 333, cut at 320 before its last word, where its two spellings part."""
    return '{"level":50,"msg":"worker stalled","worker":"' + token + '","detail":"' + "w" * 233 + " " + word + '"}'


async def test_a_name_kept_whole_that_comes_back_longer_on_a_cut_line_is_not_healed(
    db_with_migrations: DatabasePool, asked: str
) -> None:
    """The second review's rband: the case's instance id, decided a name, comes back longer at the deploy, and the
    error goes on in two spellings that part past where the long value's template is cut. Both land on one cut row of
    two frames, which kept the other spelling's: the case read healed six hours after the fix. The row keeps the
    templates main would have made of its lines, one of them the case's: similar. Main reads not_healed at +1 h."""

    def lines(hour: int, stopped: bool) -> list[str]:
        token = "inst-" + (SHORT if T0 + hour * HOUR < DEPLOY else LONG)
        return [] if stopped else [_long_line(token, "omega"), _long_line(token, "alpha"), _long_line(token, "alpha")]

    history = _History(db_with_migrations, "on", lambda hour: _long_line("inst-" + SHORT, "alpha"), None, False, lines)
    verdict, after, evidence = await history.verdict()
    assert verdict not in (None, "healed"), f"its error going on as a longer id read {verdict} at +{after}: {evidence}"


async def test_a_longer_twin_on_a_cut_line_keeps_its_fixed_twin_s_case_from_healed(
    db_with_migrations: DatabasePool, asked: str
) -> None:
    """The second review's tband: twins of two lengths, decided names; twin A's fix stops it, and the longer twin B
    goes on in two spellings on one cut row. It read healed four hours after the fix; main reads not_healed at +1 h."""

    def lines(hour: int, stopped: bool) -> list[str]:
        b = [_long_line("tls-" + LONG, "omega"), _long_line("tls-" + LONG, "alpha")]
        a = [
            _long_line("tls-" + SHORT, "alpha"),
            _long_line("tls-" + SHORT, "alpha"),
            _long_line("tls-" + SHORT, "omega"),
        ]
        return b if stopped else [*a, *b]

    history = _History(db_with_migrations, "on", lambda hour: _long_line("tls-" + SHORT, "alpha"), None, True, lines)
    verdict, after, evidence = await history.verdict()
    assert verdict == "inconclusive", (
        f"the longer twin going on beside its fixed twin read {verdict} at +{after}: {evidence}"
    )


async def test_twins_main_keeps_apart_are_judged_apart_when_one_is_fixed(db_with_migrations: DatabasePool) -> None:
    """The second review's t_names: ``svc-orders-primary`` and ``svc-billing-primary``, which the shape rule keeps whole,
    decided names. A's fix stops it and B goes on: another problem, as main reads it, so A's case is healed (it read
    inconclusive, as a line of its frame)."""
    case_line, others = _twins("svc-orders-primary", "svc-billing-primary")
    verdict, after, evidence = await _History(db_with_migrations, "on", case_line, others, True).verdict()
    assert verdict == "healed", f"a twin main keeps apart, going on, made its fixed twin's case {verdict}: {evidence}"


# ---- the third review: a frame with a name place and an id place -----------------------------------------------------

#: Pronounceable tenants, which the shape rule keeps whole (so main files each tenant's line under its own template)
#: and a stack learns to be an id; and a worker's instance id, letters only, which the shape rule masks and a stack
#: learns to be a name (one value at a time, or twins).
TENANTS = [
    f"ten-{word}-{region}"
    for word in (
        "orders", "billing", "payments", "catalog", "shipping", "invoices", "accounts", "ledgers", "search", "pricing",
        "returns", "refunds", "inventory", "checkout", "customers", "partners", "vendors", "reports", "settings",
        "profiles",
    )
    for region in ("primary", "replica", "eastern", "western", "central")
]  # fmt: skip
W_OLD, W_NEW = "tls-qwrtzp-hjkdfx", "tls-bnmcxz-trwplk"
#: Plain last words for the long line, one template each under the shape rule.
TAIL_WORDS = [a + b + c for a in ("ko", "mi", "du", "se") for b in ("ra", "lo", "ne") for c in ("ku", "mo", "si", "tu")]


def _tenant_line(worker: str, tenant: str) -> str:
    return '{"level":50,"msg":"tenant sync failed","worker":"' + worker + '","tenant":"' + tenant + '"}'


def _tenant_decisions() -> dict[str, dict[int, str]]:
    """The tenant line's frame with its worker decided a name and its tenant an id."""
    [(frame, worker, _), (_, tenant, _)] = log_signatures.observe(_tenant_line(W_OLD, TENANTS[0]))
    return {frame: {worker: log_signatures.NAME, tenant: log_signatures.VARIABLE}}


def test_the_third_review_s_fixtures_read_as_its_own() -> None:
    assert all(normalize_line(f"x {tenant} y") == f"x {tenant} y" for tenant in TENANTS), "main keeps tenants whole"
    assert normalize_line(_tenant_line(W_OLD, TENANTS[0])) == normalize_line(_tenant_line(W_NEW, TENANTS[0])), (
        "main masks the worker"
    )
    words = TAIL_WORDS[:40]
    assert len({normalize_line(_long_line("inst-" + SHORT, word)) for word in words}) == 40, "main keeps words apart"
    assert all(len(normalize_line(_long_line("inst-" + SHORT, word))) <= 320 for word in words)


def _cap_rotate(n: int, order: str, seed: int = 0) -> tuple[Any, Any]:
    """The worker's id changes at the deploy and every one of n tenants fails each hour; the case is tenant 0's.
    ``order``: ``rev``, the tenants reversed after the deploy; ``rand``, shuffled each hour; ``quiet01``, tenants 0
    and 1 (its row's samples) fail only in the first hour after it."""
    import random

    tenants = TENANTS[:n]

    def lines(hour: int, stopped: bool) -> list[str]:
        at = T0 + hour * HOUR
        if stopped:
            return []
        order_now = list(tenants)
        if order == "rev" and at > DEPLOY:
            order_now.reverse()
        elif order == "rand":
            random.Random(seed * 1000 + hour).shuffle(order_now)
        elif order == "quiet01" and at > DEPLOY + HOUR:
            order_now = order_now[2:]
        return [_tenant_line(W_NEW if at >= DEPLOY else W_OLD, tenant) for tenant in order_now]

    return (lambda hour: _tenant_line(W_OLD, tenants[0])), lines


def _cap_twins(n: int) -> tuple[Any, Any]:
    """Twin workers, A (the case's) and B, each failing for every one of n tenants. A's fix stops A; B goes on, its
    tenants reversed after the deploy."""
    tenants = TENANTS[:n]

    def lines(hour: int, stopped: bool) -> list[str]:
        b = list(reversed(tenants)) if T0 + hour * HOUR > DEPLOY else tenants
        return [*([] if stopped else [_tenant_line(W_OLD, t) for t in tenants]), *(_tenant_line(W_NEW, t) for t in b)]

    return (lambda hour: _tenant_line(W_OLD, tenants[0])), lines


def _samp_rotate(n: int) -> tuple[Any, Any]:
    """n tenants, the case's (0) last in each tick before the deploy, so its row's two samples are tenants 1 and 2.
    The worker's id changes at the deploy; the fix works for every tenant but the case's."""
    tenants = TENANTS[:n]

    def lines(hour: int, stopped: bool) -> list[str]:
        if T0 + hour * HOUR < DEPLOY:
            return [_tenant_line(W_OLD, t) for t in [*tenants[1:], tenants[0]]]
        return [] if stopped else [_tenant_line(W_NEW, tenants[0])]

    return (lambda hour: _tenant_line(W_OLD, tenants[0])), lines


def _rband_tail(n: int) -> tuple[Any, Any]:
    """The first rband line with its last word one of n plain words (one template each under the shape rule): no id
    place, one name place. The id comes back longer at the deploy, cut before the words; the words reversed after."""
    words = TAIL_WORDS[:n]

    def lines(hour: int, stopped: bool) -> list[str]:
        if stopped:
            return []
        token, after = ("inst-" + (SHORT if T0 + hour * HOUR < DEPLOY else LONG)), T0 + hour * HOUR > DEPLOY
        return [_long_line(token, word) for word in (reversed(words) if after else words)]

    return (lambda hour: _long_line("inst-" + SHORT, words[0])), lines


@pytest.mark.parametrize(
    ("scenario", "fixed"),
    [
        (_cap_rotate(40, "rev"), False),
        (_cap_rotate(40, "quiet01"), False),
        (_cap_rotate(100, "rand", 1), False),
        (_cap_rotate(100, "rand", 2), False),
        (_cap_twins(40), True),
        (_rband_tail(40), False),
        (_samp_rotate(8), False),
    ],
    ids=["cap_rev40", "cap_quiet01_40", "cap_rand100_s1", "cap_rand100_s2", "cap_twins_rev40", "rband_tail40",
         "samp_rotate8"],
)  # fmt: skip
async def test_an_error_that_goes_on_among_more_of_main_s_templates_than_a_window_shows_is_not_healed(
    db_with_migrations: DatabasePool, scenario: tuple[Any, Any], fixed: bool, asked: str
) -> None:
    """The third review's cap and samp histories: the case's error goes on (cap_twins: its twin's, A fixed), in a row
    that holds more of main's templates than 32 (a tenant decided an id, or the long line's last word), or that its
    two samples do not name. Each read healed on the third round's array; main reads not_healed at +1 h."""
    case_line, lines = scenario
    verdict, after, evidence = await _History(db_with_migrations, "on", case_line, None, fixed, lines).verdict()
    assert verdict not in (None, "healed"), f"its error going on read {verdict} at +{after}: {evidence}"


async def test_a_template_another_row_showed_only_before_the_deploy_is_not_a_similar_line(
    db_with_migrations: DatabasePool,
) -> None:
    """The third review's concern 4: twin workers, A (the case's, failing for tenant 0 only) and B (for 8 tenants).
    A's fix stops A; B goes on for tenant 5 alone, another template to main. B's row showed tenant 0's template before
    the deploy only, so it is not a similar line: healed, as on main (it read inconclusive)."""
    tenants = TENANTS[:8]

    def lines(hour: int, stopped: bool) -> list[str]:
        if T0 + hour * HOUR < DEPLOY:
            return [_tenant_line(W_OLD, tenants[0]), *(_tenant_line(W_NEW, t) for t in tenants)]
        return [*([] if stopped else [_tenant_line(W_OLD, tenants[0])]), _tenant_line(W_NEW, tenants[5])]

    history = _History(db_with_migrations, "on", lambda hour: _tenant_line(W_OLD, tenants[0]), None, True, lines)
    verdict, after, evidence = await history.verdict()
    assert verdict == "healed", f"a template the twin showed before the deploy made the case {verdict}: {evidence}"


@pytest.mark.parametrize("where", ["since-the-fix", "before-the-deploy", "on-another-stack"], ids=lambda where: where)
async def test_a_line_written_as_main_s_own_template_since_the_fix_is_a_similar_line(
    db_with_migrations: DatabasePool, asked: str, where: str
) -> None:
    """The stack went to ``shadow`` for a while after the fix (an operator's toggle), and the case's tenant failed on
    under the new worker: written as main writes it, a row whose template is main's own, with nothing kept beside it.
    Back ``on``, the sweep finds it by its key: similar. Before the deploy, or on another stack, it is not."""
    db = db_with_migrations
    now = datetime.now(UTC)
    decisions = _tenant_decisions()
    case_id = await _kept_case(db, _tenant_line(W_OLD, TENANTS[0]), decisions, now, samples=False)
    at = now - (8 if where == "before-the-deploy" else 2) * HOUR
    await _seen(db, _tenant_line(W_NEW, TENANTS[0]), {}, at, repo="other/repo" if where == "on-another-stack" else REPO)
    verdict, evidence = await _judged(db, case_id, decisions)
    expected = "inconclusive" if where == "since-the-fix" else "healed"
    assert verdict == expected, f"the case's line on main's own template, {where}, read {verdict}: {evidence}"


@pytest.mark.parametrize("where", ["since-the-fix", "before-the-deploy", "on-another-stack"], ids=lambda where: where)
async def test_past_the_bound_any_row_of_the_case_s_frames_since_its_deploy_is_similar(
    db_with_migrations: DatabasePool, asked: str, where: str
) -> None:
    """The twin worker fails since the fix for tenant 3, which the case's rows never showed: another problem to main
    (healed), and so to a case that asks by its templates. A case past the bound asks its frames' question, and any
    row of its frame since its deploy is similar: inconclusive, the cost of the bound. Before the deploy, or on another
    stack, it is not."""
    db = db_with_migrations
    now = datetime.now(UTC)
    decisions = _tenant_decisions()
    case_id = await _kept_case(db, _tenant_line(W_OLD, TENANTS[0]), decisions, now)
    at = now - (8 if where == "before-the-deploy" else 2) * HOUR
    repo = "other/repo" if where == "on-another-stack" else REPO
    await _seen(db, _tenant_line(W_NEW, TENANTS[3]), decisions, at, repo=repo)
    verdict, evidence = await _judged(db, case_id, decisions)
    expected = "inconclusive" if (where, asked) == ("since-the-fix", "frames") else "healed"
    assert verdict == expected, f"the twin's other tenant, {where}, asked by {asked}, read {verdict}: {evidence}"


async def test_a_window_read_again_keeps_a_late_line_s_template_though_nothing_in_it_is_fresh(
    db_with_migrations: DatabasePool,
) -> None:
    """The watcher's own write, a window read twice: the second read holds a late line of tenant 0, older than its
    row's last line (tenant 3's), and nothing fresh. Nothing is counted again, and tenant 0's template is kept beside
    the row at its own time."""
    from embry0.services.log_signatures import LearnedIds, with_learned

    db = db_with_migrations
    svc, _ = _watcher(db, "on")
    masks = with_learned((), LearnedIds(_tenant_decisions()))
    start = datetime.now(UTC) - 2 * HOUR
    late, later = _tenant_line(W_NEW, TENANTS[0]), _tenant_line(W_NEW, TENANTS[3])
    first = _as_entries([later], base=start + 10 * MINUTE)
    await svc._record_log_signatures(first, window_start=start, masks=masks)
    again = [*_as_entries([late], base=start + 5 * MINUTE), *first]
    await svc._record_log_signatures(again, window_start=start, masks=masks)
    kept = {
        r["shape_id"]: (r["last_seen_at"], r["n"])
        for r in await db.fetch(
            "SELECT ss.shape_id, ss.last_seen_at, s.occurrence_count AS n FROM signature_shapes ss "
            "JOIN log_signatures s USING (repo, signature_id) WHERE ss.repo = $1",
            REPO,
        )
    }
    assert kept.get(_shape(late), (None,))[0] == again[0].timestamp, f"the late line's template was not kept: {kept}"
    assert {n for _, n in kept.values()} == {1}, f"a line read twice was counted twice: {kept}"


async def test_the_templates_another_stack_kept_beside_the_case_s_id_are_not_the_case_s(
    db_with_migrations: DatabasePool,
) -> None:
    """Another stack logs the case's template too, for tenant 3, which the case's own stack never showed under it.
    Since the fix, the case's stack logs tenant 3 under the new worker: another problem to main, as the case's rows
    never held it, so the case is healed."""
    db = db_with_migrations
    now = datetime.now(UTC)
    decisions = _tenant_decisions()
    case_id = await _kept_case(db, _tenant_line(W_OLD, TENANTS[0]), decisions, now)
    await _seen(db, _tenant_line(W_OLD, TENANTS[3]), decisions, now - 30 * HOUR, repo="other/repo")
    await _seen(db, _tenant_line(W_NEW, TENANTS[3]), decisions, now - 2 * HOUR)
    verdict, evidence = await _judged(db, case_id, decisions)
    assert verdict == "healed", f"another stack's template of the case's row made the case {verdict}: {evidence}"


@pytest.mark.parametrize("when", ["since-the-fix", "before-the-deploy", "on-another-stack"], ids=lambda when: when)
async def test_a_quiet_window_keeps_every_template_main_made_of_its_lines(
    db_with_migrations: DatabasePool, when: str, asked: str
) -> None:
    """A quiet window holds the new worker's lines for two tenants, the case's second: its sighting keeps both of
    main's templates, so since the fix, on the case's stack, the case's line is a similar one. Before the deploy, or on
    another stack, it is not: healed."""
    from embry0.storage.repositories.watcher_runs import WatcherRunsRepository

    db = db_with_migrations
    now = datetime.now(UTC)
    decisions = _tenant_decisions()
    case_id = await _kept_case(db, _tenant_line(W_OLD, TENANTS[0]), decisions, now, samples=False)
    svc, _ = _watcher(db, "on")
    svc._learned_view = log_signatures.LearnedIds(decisions)
    quiet = [_tenant_line(W_NEW, TENANTS[3]), _tenant_line(W_NEW, TENANTS[0])]
    end = now - (7 if when == "before-the-deploy" else 1) * HOUR
    sightings = await svc._quiet_sightings(_as_entries(quiet, base=end - HOUR), end, await svc._settings_now())
    await WatcherRunsRepository(db).create(
        window_start=end - HOUR,
        window_end=end,
        action="skipped_quiet",
        repo="other/repo" if when == "on-another-stack" else REPO,
        quiet_sightings=sightings,
    )
    verdict, evidence = await _judged(db, case_id, decisions)
    expected = "inconclusive" if when == "since-the-fix" else "healed"
    assert verdict == expected, f"the case's tenant under the new worker, in a quiet window {when}, read {verdict}"
    assert [sorted(getattr(each, "shape_ids", ())) for each in sightings] == [sorted(map(_shape, quiet))], (
        f"the quiet sighting did not keep both of main's templates: {sightings}"
    )


#: The tests below that pin a branch of the read keep no raw sample on the case's rows: a sample's template is asked
#: for in every way a case asks, so it would find the line by itself and hide the branch.
@pytest.fixture(params=["templates", "frames"])
def asked(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> str:
    """How a case asks for the lines main would have filed under it (#832): by each template its rows held, or, past
    ``SHAPES_ASKED_MAX`` of them (here every case with one), by its frames' question. Both must hold the bar."""
    if request.param == "frames":
        from embry0.storage.repositories import log_signatures as repository

        if not hasattr(repository, "SHAPES_ASKED_MAX"):
            pytest.fail("the store asks for every template a case's rows held, however many: no bound")
        monkeypatch.setattr(repository, "SHAPES_ASKED_MAX", 0)
    return str(request.param)


# ---- the fourth review ----------------------------------------------------------------------------------------------


class _Timed(_History):
    """The fourth review's late line: each tick goes through the watcher's own write (``_record_log_signatures``,
    which writes only a window's fresh lines) and reads the lines stamped in [its window's start, the tick) that
    reached the log store by the tick. A tick in ``skips`` does not move its window (``skipped_backlog``), so the next
    one reads it again."""

    def __init__(self, db: DatabasePool, mode: str, case_line: Any, events: Any, fixed: bool, skips: set[int]) -> None:
        super().__init__(db, mode, case_line, None, fixed)
        self.events, self.skips, self.window_start = events(fixed), skips, T0

    async def tick(self, hour: int) -> None:
        from embry0.services.log_signatures import LogEntry

        at, start = T0 + hour * HOUR, self.window_start
        read = sorted((each for each in self.events if start <= each[0] < at and each[2] <= at), key=lambda e: e[0])
        entries = [LogEntry(line=line, timestamp=stamped, service="svc") for stamped, line, _ in read]
        self.svc._now = lambda: at  # type: ignore[method-assign]
        self.svc._config.section_overrides = {"learned_ids": self.mode_at(hour)}
        learn = getattr(self.svc, "_learn_ids", None)
        self.masks = await learn(entries, (), await self.svc._settings_now()) if learn is not None else ()
        clusters, _, recorded = await self.svc._record_log_signatures(
            entries, window_start=start, masks=self.masks, recorded_from=start, window_end=at
        )
        await self.runs.create(
            window_start=start,
            window_end=at,
            action="skipped_backlog" if hour in self.skips else "no_change",
            log_lines=max(len(entries), 8),
            repo=REPO,
            recorded_from=start if recorded else None,
            recorded_to=at - timedelta(minutes=2) if recorded else None,
        )
        if hour not in self.skips:
            self.window_start = at
        await self.opened_and_rekeyed(hour, at, clusters)


def _late(fixed: bool) -> list[tuple[datetime, str, datetime]]:
    """Eight tenants and one worker. Before the deploy every tenant fails each hour; the case opens on tenant 0. The
    deploy restarts the worker. After it the fix works for every tenant but tenant 0 (unless ``fixed``), which fails
    at +58:30 min, a line that reaches the log store a minute after the next tick read, and again at +30 h; a tenant
    no line showed before fails at +59 min and every hour after: another problem to main. (stamped, line, arrived)"""
    tenants, lines = TENANTS[:8], []
    for hour in range(1, 78):
        start = T0 + (hour - 1) * HOUR
        order = [*tenants[1:], tenants[0]]
        lines += [(start + timedelta(minutes=5 + 5 * n), _tenant_line(W_OLD, t), start) for n, t in enumerate(order)]
    if not fixed:
        lines.append(
            (DEPLOY + timedelta(minutes=58, seconds=30), _tenant_line(W_NEW, tenants[0]), DEPLOY + 61 * MINUTE)
        )
        lines.append((DEPLOY + 30 * HOUR + 10 * MINUTE, _tenant_line(W_NEW, tenants[0]), DEPLOY))
    lines += [(DEPLOY + hour * HOUR + 59 * MINUTE, _tenant_line(W_NEW, TENANTS[90]), DEPLOY) for hour in range(200)]
    return [(stamped, line, max(arrived, stamped)) for stamped, line, arrived in lines]


MINUTE = timedelta(minutes=1)


async def test_a_late_line_of_the_error_read_again_with_its_window_is_not_lost(
    db_with_migrations: DatabasePool, asked: str
) -> None:
    """The fourth review's late_skip: the tick an hour after the deploy does not move its window (a backlog), and the
    next one reads it again, with a line of the case's error stamped before it that reached the log store late. Its
    row had moved on with a later line of another tenant, so the line is not fresh and is not counted again; but its
    template is kept beside its row, as every line read is: a similar line, where it read healed at +5 h (main reads
    not_healed at +2 h)."""
    history = _Timed(db_with_migrations, "on", lambda hour: _tenant_line(W_OLD, TENANTS[0]), _late, False, {79})
    verdict, after, evidence = await history.verdict()
    assert verdict not in (None, "healed"), f"the late line of its error, read again, was lost: {verdict} +{after}"


async def test_a_late_line_s_template_is_kept_with_nothing_counted_twice(db_with_migrations: DatabasePool) -> None:
    """The same window read twice (a tick that did not move it): the late line's template is kept beside its row, and
    no line is counted twice."""
    db = db_with_migrations
    history = _Timed(db, "on", lambda hour: _tenant_line(W_OLD, TENANTS[0]), _late, False, {79})
    for hour in range(1, 81):
        await history.tick(hour)
    late = _shape(_tenant_line(W_NEW, TENANTS[0]))
    kept = await db.fetchval(
        "SELECT max(last_seen_at) FROM signature_shapes WHERE repo = $1 AND shape_id = $2", REPO, late
    )
    assert kept == DEPLOY + timedelta(minutes=58, seconds=30), f"the late line's template was not kept: {kept}"
    counts = await db.fetchval(
        "SELECT sum(occurrence_count) FROM log_signatures WHERE repo = $1 AND template LIKE $2",
        REPO,
        f"%{W_NEW}%",
    )
    assert counts == 2, f"the new worker's two counted lines up to +2 h, one read twice, were counted {counts} times"


async def test_a_quiet_sighting_on_main_s_own_template_since_the_fix_is_a_similar_line(
    db_with_migrations: DatabasePool, asked: str
) -> None:
    """The fourth review's: the stack went back to ``shadow`` after the fix, and a quiet window then held the case's
    tenant under the new worker, as main writes it: a sighting whose own id is main's template, with nothing beside
    it. Back ``on``, the case finds it by that id: similar."""
    from embry0.storage.repositories.watcher_runs import WatcherRunsRepository

    db = db_with_migrations
    now = datetime.now(UTC)
    decisions = _tenant_decisions()
    case_id = await _kept_case(db, _tenant_line(W_OLD, TENANTS[0]), decisions, now, samples=False)
    svc, _ = _watcher(db, "shadow")
    end = now - HOUR
    quiet = _as_entries([_tenant_line(W_NEW, TENANTS[0])], base=end - HOUR)
    sightings = await svc._quiet_sightings(quiet, end, await svc._settings_now())
    assert all(not each.shape_ids for each in sightings), f"the fixture: a sighting on main's own template {sightings}"
    await WatcherRunsRepository(db).create(
        window_start=end - HOUR, window_end=end, action="skipped_quiet", repo=REPO, quiet_sightings=sightings
    )
    verdict, evidence = await _judged(db, case_id, decisions)
    assert verdict == "inconclusive", f"the case's line, quiet, on main's own template since the fix: {verdict}"


def _push_line(worker: str, tenant: str) -> str:
    return '{"level":50,"msg":"tenant push failed","worker":"' + worker + '","tenant":"' + tenant + '"}'


async def test_a_quiet_sighting_between_two_cases_deploys_is_similar_to_the_earlier(
    db_with_migrations: DatabasePool, asked: str
) -> None:
    """The fourth review's: two cases on one stack, each in a frame with a name place, deployed 6 h and 1 h ago. A
    quiet window 3 h ago holds the earlier case's tenant under the new worker: its similar line, though it is before
    the later case's deploy."""
    from embry0.storage.repositories.watcher_runs import WatcherRunsRepository

    db = db_with_migrations
    now = datetime.now(UTC)
    decisions = _tenant_decisions()
    [(frame, worker, _), (_, tenant, _)] = log_signatures.observe(_push_line(W_OLD, TENANTS[0]))
    decisions[frame] = {worker: log_signatures.NAME, tenant: log_signatures.VARIABLE}
    earlier = await _kept_case(db, _tenant_line(W_OLD, TENANTS[0]), decisions, now, samples=False)
    later = await _kept_case(db, _push_line(W_OLD, TENANTS[0]), decisions, now + 5 * HOUR, tracker="ENG-42")
    assert later != earlier
    svc, _ = _watcher(db, "on")
    svc._learned_view = log_signatures.LearnedIds(decisions)
    end = now - 3 * HOUR
    quiet = _as_entries([_tenant_line(W_NEW, TENANTS[0])], base=end - HOUR)
    sightings = await svc._quiet_sightings(quiet, end, await svc._settings_now())
    await WatcherRunsRepository(db).create(
        window_start=end - HOUR, window_end=end, action="skipped_quiet", repo=REPO, quiet_sightings=sightings
    )
    verdict, evidence = await _judged(db, earlier, decisions)
    assert verdict == "inconclusive", f"the earlier case's line, quiet between the two deploys, read {verdict}"


async def test_a_row_before_a_later_case_s_deploy_is_not_its_similar_line(
    db_with_migrations: DatabasePool, asked: str
) -> None:
    """Two cases of one frame, on two workers' rows that both held tenant 0's template, deployed 6 h and 5 h 30 min
    ago. Between the two deploys tenant 0 failed under a third worker, written as main writes it (the stack in
    ``shadow`` for a while): the earlier case's similar line, and before the later case's deploy, so not its own."""
    db = db_with_migrations
    now = datetime.now(UTC)
    decisions = _tenant_decisions()
    earlier = await _kept_case(db, _tenant_line(W_OLD, TENANTS[0]), decisions, now, samples=False)
    later = await _kept_case(
        db, _tenant_line("tls-kdfxvm-plkjhq", TENANTS[0]), decisions, now + 30 * MINUTE, tracker="ENG-42", samples=False
    )
    await _seen(db, _tenant_line(W_NEW, TENANTS[0]), {}, now - 5 * HOUR - 45 * MINUTE)
    verdict, evidence = await _judged(db, earlier, decisions)
    case = await HealingCaseService(HealingCasesRepository(db)).get(later)
    assert case is not None
    judged = [e["detail"]["updates"]["healed_verdict"] for e in case["events"] if e["event"] == "verdict_recorded"]
    assert (verdict, judged) == ("inconclusive", ["healed"]), (
        f"a line between the two deploys made the earlier case {verdict} and the later {judged}"
    )


async def test_a_quiet_sighting_before_a_later_case_s_deploy_is_not_its_similar_line(
    db_with_migrations: DatabasePool, asked: str
) -> None:
    """Two cases of one frame, on two workers' rows that both held tenant 0's template, deployed 6 h and 5 h 30 min
    ago. A quiet window between the two deploys holds tenant 0 under a third worker: the earlier case's similar line,
    and before the later case's deploy, so not its own (healed)."""
    from embry0.storage.repositories.watcher_runs import WatcherRunsRepository

    db = db_with_migrations
    now = datetime.now(UTC)
    decisions = _tenant_decisions()
    earlier = await _kept_case(db, _tenant_line(W_OLD, TENANTS[0]), decisions, now, samples=False)
    later_worker = "tls-kdfxvm-plkjhq"
    later = await _kept_case(
        db, _tenant_line(later_worker, TENANTS[0]), decisions, now + 30 * MINUTE, tracker="ENG-42", samples=False
    )
    svc, _ = _watcher(db, "on")
    svc._learned_view = log_signatures.LearnedIds(decisions)
    end = now - 5 * HOUR - 40 * MINUTE
    quiet = _as_entries([_tenant_line(W_NEW, TENANTS[0])], base=end - 10 * MINUTE)
    sightings = await svc._quiet_sightings(quiet, end, await svc._settings_now())
    await WatcherRunsRepository(db).create(
        window_start=end - 15 * MINUTE, window_end=end, action="skipped_quiet", repo=REPO, quiet_sightings=sightings
    )
    verdict, evidence = await _judged(db, earlier, decisions)
    case = await HealingCaseService(HealingCasesRepository(db)).get(later)
    assert case is not None
    judged = [e["detail"]["updates"]["healed_verdict"] for e in case["events"] if e["event"] == "verdict_recorded"]
    assert (verdict, judged) == ("inconclusive", ["healed"]), (
        f"a quiet line between the two deploys made the earlier case {verdict} and the later {judged}"
    )


@pytest.mark.parametrize("fixed", [True, False], ids=["fix-works", "error-goes-on"])
async def test_a_case_past_the_bound_reads_healed_only_when_its_frames_went_silent(
    db_with_migrations: DatabasePool, monkeypatch: pytest.MonkeyPatch, fixed: bool
) -> None:
    """A case whose rows held more templates than the bound (eight tenants, past four) asks its frames' question: with
    the fix working for every tenant, no line of its frame since the deploy, healed, as main; its error going on, a
    similar line (main reads not_healed)."""
    from embry0.storage.repositories import log_signatures as repository

    monkeypatch.setattr(repository, "SHAPES_ASKED_MAX", 4)
    case_line, lines = _cap_rotate(8, "rev")
    verdict, after, evidence = await _History(db_with_migrations, "on", case_line, None, fixed, lines).verdict()
    if fixed:
        assert verdict == "healed", f"a case past the bound, its frame silent since the fix, read {verdict} +{after}"
    else:
        assert verdict not in (None, "healed"), f"a case past the bound, its error going on, read {verdict} +{after}"


async def test_a_failed_side_write_records_nothing_of_the_window(
    db_with_migrations: DatabasePool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The rows and the templates beside them are one write: when the second statement fails, the rows are not left
    without the templates, which a later read of the window would count as kept."""
    from embry0.storage.repositories import log_signatures as repository

    db = db_with_migrations
    monkeypatch.setattr(
        repository, "_FRAMES_UPSERT", "SELECT $1::text, $2::text[], $3::text[], $4::timestamptz[], 1 / 0"
    )
    template = "ERROR the store's fixture <id>"
    at = datetime.now(UTC) - HOUR
    cluster = _cluster(
        signature_id=signature_id(template), template=template, count=1, samples=[template], first_seen=at, last_seen=at
    )
    cluster.shapes, cluster.frames = {"0" * 16: at}, {"1" * 16: at}
    with pytest.raises(Exception, match="division by zero"):
        await LogSignaturesRepository(db).record_window([cluster], repo=REPO, observed_at=at)
    rows = await db.fetchval("SELECT count(*) FROM log_signatures WHERE repo = $1", REPO)
    kept = await db.fetchval("SELECT count(*) FROM signature_shapes WHERE repo = $1", REPO)
    assert (rows, kept) == (0, 0), f"a failed side write left {rows} rows and {kept} templates of the window"


# ---- the fifth review -----------------------------------------------------------------------------------------------


def _nodes(plan: dict[str, Any]) -> list[dict[str, Any]]:
    found = [plan]
    for child in plan.get("Plans", ()):
        found += _nodes(child)
    return found


@pytest.mark.parametrize("bound", [1000, 0], ids=["below", "past"])
async def test_past_the_bound_a_case_s_templates_are_not_asked_one_by_one(
    db_with_migrations: DatabasePool, monkeypatch: pytest.MonkeyPatch, bound: int
) -> None:
    """The fifth review's: what the bound is for. A case whose row holds 8 templates asks for each of them below the
    bound (a probe of the template index each); past it, none: its frames' question reads them from the row's key.
    No verdict can show this (every branch only adds lines), so the read's own plan is read back."""
    import json

    import asyncpg

    from embry0.services.log_signatures import LearnedIds, LogEntry, cluster_entries, with_learned
    from embry0.storage.repositories import log_signatures as repository

    db = db_with_migrations
    if not hasattr(repository, "SHAPES_ASKED_MAX"):
        pytest.fail("the store asks for every template a case's rows held, however many: no bound")
    monkeypatch.setattr(repository, "SHAPES_ASKED_MAX", bound)
    now = datetime.now(UTC)
    decisions = _tenant_decisions()
    case_id = await _kept_case(db, _tenant_line(W_OLD, TENANTS[0]), decisions, now, samples=False)
    at = now - 20 * HOUR
    entries = [LogEntry(line=_tenant_line(W_OLD, t), timestamp=at, service="svc") for t in TENANTS[1:8]]
    clusters = cluster_entries(entries, masks=with_learned((), LearnedIds(decisions)))
    await LogSignaturesRepository(db).record_window(clusters, repo=REPO, observed_at=at)
    held = await db.fetchval("SELECT count(*) FROM signature_shapes WHERE repo = $1", REPO)
    assert held == 8, f"the fixture: the case's row holds {held} templates"
    captured: dict[str, Any] = {}
    real = asyncpg.connection.Connection.fetch

    async def capture(conn: Any, query: str, *args: Any, **kwargs: Any) -> Any:
        if "signature_shapes" in query and "WITH ask AS" in query:
            captured["query"], captured["args"] = query, args
        return await real(conn, query, *args, **kwargs)

    monkeypatch.setattr(asyncpg.connection.Connection, "fetch", capture)
    await _judged(db, case_id, decisions)
    monkeypatch.setattr(asyncpg.connection.Connection, "fetch", real)
    assert captured, "the fixture: the sweep asked for no similar lines"
    async with db.transaction() as conn:
        await conn.execute("SET LOCAL jit = off")
        [[plan]] = await conn.fetch("EXPLAIN (ANALYZE, FORMAT JSON) " + captured["query"], *captured["args"])
    nodes = _nodes((json.loads(plan) if isinstance(plan, str) else plan)[0]["Plan"])
    # Every scan of the table that looks a row up by template, of whatever kind: once the table has statistics, the
    # planner reads one this small whole (a sequential scan a template), which no index's name would count.
    loops = sum(
        int(n.get("Actual Loops", 0))
        for n in nodes
        if n.get("Relation Name") == "signature_shapes"
        and "shape_id = " in " ".join(str(n.get(k, "")) for k in ("Index Cond", "Filter", "Recheck Cond"))
    )
    if bound:
        assert loops >= 8, f"below the bound, the case's 8 templates were asked {loops} times"
    else:
        assert loops < 8, f"past the bound, a case's templates were asked one by one ({loops} probes)"


async def test_a_window_read_again_keeps_a_late_line_s_frame_on_a_cut_row(db_with_migrations: DatabasePool) -> None:
    """A cut row holds lines of two frames: two spellings of a long line that part past where a name decision cuts
    it. Read again, a window's late line of the other spelling is not fresh, and nothing else in it is; its frame is
    kept beside the row all the same, at its own time, as its template is."""
    from embry0.services.log_signatures import LearnedIds, frame_id, with_learned

    db = db_with_migrations
    svc, _ = _watcher(db, "on")
    alpha, omega = _long_line("inst-" + LONG, "alpha"), _long_line("inst-" + LONG, "omega")
    masks = with_learned((), LearnedIds({**_named(alpha), **_named(omega)}))
    assert normalize_line(alpha, masks) == normalize_line(omega, masks), "the fixture: one cut row"
    assert frame_id(alpha) != frame_id(omega), "the fixture: two frames"
    start = datetime.now(UTC) - 2 * HOUR
    first = _as_entries([omega], base=start + 10 * MINUTE)
    await svc._record_log_signatures(first, window_start=start, masks=masks)
    again = [*_as_entries([alpha], base=start + 5 * MINUTE), *first]
    await svc._record_log_signatures(again, window_start=start, masks=masks)
    kept = {
        r["frame_id"]: r["last_seen_at"]
        for r in await db.fetch("SELECT frame_id, last_seen_at FROM signature_frames WHERE repo = $1", REPO)
    }
    assert kept.get(frame_id(alpha)) == again[0].timestamp, f"the late line's frame was not kept: {kept}"


@pytest.mark.parametrize("rows", [20, 200])
async def test_two_writes_of_one_stack_at_once_do_not_deadlock(db_with_migrations: DatabasePool, rows: int) -> None:
    """The fifth review's D1: two windows of one stack written at once (a drained tick and its successor's, or two
    orchestrators on one database), naming the same rows in opposite orders, and ranked oppositely by count, as a
    window's clusters are (loudest first). Each write is one transaction that locks its rows, and the templates beside
    them lock them again: written in one order (by row, then template), neither waits on the other in a circle."""
    import asyncio

    db = db_with_migrations
    store = LogSignaturesRepository(db)
    ids = [f"{n:016x}" for n in range(rows)]

    def cluster(sid: str, count: int, at: datetime) -> LogCluster:
        return _cluster(
            signature_id=sid,
            template=f"ERROR the store's fixture {sid}",
            count=count,
            samples=["ERROR the store's fixture"],
            first_seen=at - 5 * MINUTE,
            last_seen=at,
            shapes={f"{sid[:8]}{n:08x}": at for n in range(3)},
            frames={f"f{sid[:7]}00000000": at},
        )

    failures: list[str] = []
    for attempt in range(10):
        at = datetime.now(UTC) - 30 * HOUR + attempt * HOUR
        ranked = [cluster(sid, rows - n, at) for n, sid in enumerate(ids)]
        reversed_rank = [cluster(sid, rows - n, at + MINUTE) for n, sid in enumerate(reversed(ids))]
        results = await asyncio.gather(
            store.record_window(ranked, repo=REPO, observed_at=at - HOUR),
            store.record_window(reversed_rank, repo=REPO, observed_at=at - HOUR),
            return_exceptions=True,
        )
        failures += [type(result).__name__ for result in results if isinstance(result, BaseException)]
    assert not failures, f"two writes of one stack at once failed {len(failures)} of 20 times: {sorted(set(failures))}"


@pytest.mark.parametrize("rows", [20, 200])
async def test_two_writes_reading_the_same_older_rows_in_opposite_orders_do_not_deadlock(
    db_with_migrations: DatabasePool, rows: int
) -> None:
    """The sixth review's: two windows of one stack written at once whose fresh rows differ, but which both read late
    lines of the same older rows, in opposite orders. Their rows do not make them wait on each other; the templates
    and frames beside the older rows would, were they not written in one order (by row, then key)."""
    import asyncio

    db = db_with_migrations
    store = LogSignaturesRepository(db)
    old = [f"{n:016x}" for n in range(rows)]

    def cluster(sid: str, at: datetime) -> LogCluster:
        return _cluster(
            signature_id=sid,
            template=f"ERROR the store's fixture {sid}",
            count=1,
            samples=["ERROR the store's fixture"],
            first_seen=at - 5 * MINUTE,
            last_seen=at,
            shapes={f"{sid[:8]}{n:08x}": at for n in range(3)},
            frames={f"f{sid[:7]}00000000": at},
        )

    start = datetime.now(UTC) - 40 * HOUR
    await store.record_window([cluster(sid, start) for sid in old], repo=REPO, observed_at=start)
    failures: list[str] = []
    for attempt in range(10):
        at = start + (attempt + 1) * HOUR
        x, y = f"a{attempt:015x}", f"b{attempt:015x}"
        late, later = [cluster(sid, at) for sid in old], [cluster(sid, at + MINUTE) for sid in old]
        results = await asyncio.gather(
            store.record_window([cluster(x, at)], repo=REPO, observed_at=at - HOUR, read=[cluster(x, at), *late]),
            store.record_window(
                [cluster(y, at + MINUTE)],
                repo=REPO,
                observed_at=at - HOUR,
                read=[cluster(y, at + MINUTE), *reversed(later)],
            ),
            return_exceptions=True,
        )
        failures += [type(result).__name__ for result in results if isinstance(result, BaseException)]
    assert not failures, f"two writes reading the same older rows failed {len(failures)} of 20: {sorted(set(failures))}"
