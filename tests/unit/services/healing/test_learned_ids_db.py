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

    def __init__(self, db: DatabasePool, mode: str, case_line: Any, other_lines: Any, fixed: bool) -> None:
        from embry0.storage.repositories.watcher_runs import WatcherRunsRepository

        self.db, self.mode, self.case_line, self.other_lines, self.fixed = db, mode, case_line, other_lines, fixed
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
        own = self.case_line(hour)
        raw = [own] * 2 if own is not None and not (self.fixed and at > DEPLOY) else []
        raw += [*self.other_lines(hour), "ERROR unrelated a", "ERROR unrelated b"]
        entries = [
            LogEntry(line=line, timestamp=start + timedelta(minutes=5 + 7 * n), service="svc")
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
    db_with_migrations: DatabasePool,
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
    db_with_migrations: DatabasePool,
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
    """A cluster with its line's frame, where clusters keep one (#832)."""
    if "frame_id" not in LogCluster.__dataclass_fields__:
        fields.pop("frame_id", None)
    return LogCluster(**fields)


#: A worker's instance id, letters only: the shape rule masks it, a name decision keeps it whole.
WORKER = "worker stalled on inst-{token}"
OWN, OTHER = "qwrtzpkd-hjkdfxvm", "bnmcxzlk-trwplkjh"


def _named(line: str, place: int = 0) -> dict[str, dict[int, str]]:
    """Decisions that keep the token at ``place`` of ``line``'s frame whole."""
    return {log_signatures.frame_id(line): {place: log_signatures.NAME}}


async def _kept_case(
    db: DatabasePool, line: str, decisions: dict[str, dict[int, str]], now: datetime, *, samples: bool = True
) -> str:
    """A case on ``line``'s template under ``decisions``, seen hourly for two days up to an hour before its fix,
    which deployed six hours ago (``samples``: its rows keep the raw line)."""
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
        tracker=TrackerRef("linear", "ENG-41", "https://linear.test/ENG-41"),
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
                    samples=[line] if samples else [],
                    first_seen=at,
                    last_seen=at + timedelta(minutes=10),
                    frame_id=log_signatures.frame_id(line),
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
                frame_id=log_signatures.frame_id(line),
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
    db_with_migrations: DatabasePool, samples: bool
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
    "where", ["before-the-deploy", "another-stack", "nothing-decided-a-name"], ids=lambda where: where
)
async def test_a_line_of_the_case_s_frame_is_similar_only_since_its_deploy_on_its_stack_where_a_name_is_kept(
    db_with_migrations: DatabasePool, where: str
) -> None:
    """The other value's line, before the case's deploy, or on another stack, or where the stack decided no place of
    the frame a name (an id elsewhere in it, so the other line differs in a token the shape rule keeps): not a
    similar line. The case's silence counts: healed, as on main."""
    db = db_with_migrations
    now = datetime.now(UTC)
    line = "upstream refused by svc-{a}-primary for payment-intent-w02707bq"
    own, other = line.format(a="orders"), line.format(a="billing")
    decisions = _named(own) if where != "nothing-decided-a-name" else {log_signatures.frame_id(own): {1: "variable"}}
    case_id = await _kept_case(db, own, decisions, now)
    if where == "before-the-deploy":
        await _seen(db, other, decisions, now - 8 * HOUR)
    elif where == "another-stack":
        await _seen(db, other, decisions, now - 2 * HOUR, repo="other/repo")
    else:
        await _seen(db, other, decisions, now - 2 * HOUR)
    verdict, evidence = await _judged(db, case_id, decisions)
    assert verdict == "healed", f"a line of the case's frame, {where}, made it {verdict}: {evidence}"


async def test_another_value_of_a_name_kept_whole_seen_in_a_quiet_window_is_a_similar_line(
    db_with_migrations: DatabasePool,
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
    assert [getattr(each, "frame_id", None) for each in sightings] == [log_signatures.frame_id(other)], (
        f"the quiet sighting did not keep its line's frame: {sightings}"
    )
