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


async def test_k_values_in_one_tick_decide_at_once(db_with_migrations: DatabasePool) -> None:
    db = db_with_migrations
    await _observe(db, [ESCAPED.format(rid=rid) for rid in ESCAPED_IDS[:3]], at=datetime.now(UTC))
    assert await _decision(db, ESCAPED.format(rid=ESCAPED_IDS[0])) == "variable"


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
    await _observe(db, [ESCAPED.format(rid=rid) for rid in ESCAPED_IDS[:3]], at=now - HOUR)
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
    await _observe(db, [ESCAPED.format(rid=rid) for rid in ESCAPED_IDS[:3]], at=now - HOUR)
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
    assert "_parts" in vars(svc), "a watcher has nowhere to keep what its stack learned of its ids"
    svc._parts = _parts(db)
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
    await _observe(db, [ESCAPED.format(rid=rid) for rid in ESCAPED_IDS[:3]], at=now - 20 * HOUR)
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
    await _observe(db, [ESCAPED.format(rid=rid) for rid in ESCAPED_IDS[:3]], at=datetime.now(UTC))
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
