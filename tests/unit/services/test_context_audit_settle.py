"""A change to a repository's instruction files starts an audit once they settled (``context_audit.settle_minutes``).

A person editing a repository's CLAUDE.md commits again and again, and each
commit that changed the files made the repository due at the next wake: a
burst of edits after an audit that did its work cost one audit per wake. A
change now waits until the files have stayed unchanged on the branch for
``settle_minutes``, 60 by default, counted from the commit the schedule first
read them at as they are. After a failed audit the later of that and the
failure's wait (#818) wins. A run by hand with ``force`` does not wait.
"""

from __future__ import annotations

import dataclasses
import inspect
from datetime import datetime, timedelta
from typing import Any

import pytest

from embry0.services import context_audit
from embry0.services.context_audit import (
    AGED,
    CHANGED,
    FIRST,
    FORCED,
    Attempt,
    ContextAuditLoop,
    RepoContext,
    due_reason,
)
from tests.unit.services.test_context_audit import FP, HEAD, T0, World, ctx, org, reg
from tests.unit.services.test_context_audit_settings import Audits, Documents, _blobs

#: What a settling repository reads, and a held one, named here so a tree without them fails on its own assertion.
SETTLING = getattr(context_audit, "SETTLING", "settling")
HELD = getattr(context_audit, "HELD", "held")
UPSTREAM = "ERR_UPSTREAM_HTTP"
TURNS = "ERR_AGENT_MAX_TURNS"


def _iso(when: datetime) -> str:
    return when.isoformat().replace("+00:00", "Z")


def _row(status: str, started: datetime, code: str | None = None) -> dict[str, Any]:
    finished = started + timedelta(minutes=5) if status == "completed" else None
    return {
        "status": status,
        "created_at": started,
        "finished_at": finished,
        "error_code": code,
        "pipeline_config": {"context_fingerprint": FP, "head_sha": HEAD},
    }


def completed(minutes_ago: float) -> Attempt | None:
    return Attempt.from_job(_row("completed", T0 - timedelta(minutes=minutes_ago)))


def failed(minutes_ago: float, code: str = UPSTREAM) -> Attempt | None:
    return Attempt.from_job(_row("failed", T0 - timedelta(minutes=minutes_ago), code))


def edited(minutes_ago: float | None, **current: str) -> RepoContext:
    """A reading whose files differ from the newest audit's, last changed ``minutes_ago`` (None: not known)."""
    if "unchanged_since" not in {f.name for f in dataclasses.fields(RepoContext)}:
        pytest.fail("RepoContext does not carry when its files last changed: a change is due at the next wake")
    since = None if minutes_ago is None else T0 - timedelta(minutes=minutes_ago)
    return dataclasses.replace(ctx(**({"fp": "e" * 64, "head": "2" * 40} | current)), unchanged_since=since)


def _due(newest: Attempt | None, current: RepoContext, **rule: Any) -> str:
    """:func:`due_reason` at T0. A rule that takes no ``settle_minutes`` (or ``failure_retry_hours``) is asked without
    it, so each case fails on what it reads, not on the call."""
    rule = {"days": 7, "failure_retry_hours": 6.0, "settle_minutes": 60} | rule
    takes = inspect.signature(due_reason).parameters
    return due_reason(newest, current, now=T0, **{k: v for k, v in rule.items() if k in takes})


@pytest.mark.parametrize(
    ("newest", "minutes_ago", "rule", "reason"),
    [
        # After an audit that did its work: a change waits until the files stayed unchanged settle_minutes.
        (completed(120), 10, {}, SETTLING),
        (completed(120), 59, {}, SETTLING),
        (completed(120), 60, {}, CHANGED),
        (completed(120), 10, {"settle_minutes": 0}, CHANGED),
        (completed(120), 10, {"settle_minutes": 5}, CHANGED),
        (completed(120), None, {}, CHANGED),  # no time known: no wait
        # After a failed audit both waits apply, and the later end wins; on a tie, the failure's.
        (failed(60), 10, {}, HELD),  # the failure's 6 hours end after the settle
        (failed(20), 5, {"failure_retry_hours": 0.5}, SETTLING),  # the failure's half hour ends first
        (failed(30), 30, {"failure_retry_hours": 1.0}, HELD),  # both end in 30 minutes
        (failed(60 * 7), 61, {}, CHANGED),  # both over
        (failed(60 * 7), 10, {}, SETTLING),  # the failure's wait over, the edits not settled
        (failed(60, TURNS), 600, {}, HELD),  # the run's own failure waits its interval
    ],
)
def test_a_change_waits_for_its_edits_to_settle_and_for_a_failure_whichever_ends_later(
    newest: Attempt | None, minutes_ago: float | None, rule: dict[str, Any], reason: str
) -> None:
    assert _due(newest, edited(minutes_ago), **rule) == reason


def test_a_first_audit_and_an_aged_one_do_not_wait_to_settle() -> None:
    assert _due(None, edited(1)) == FIRST
    moved = edited(1, fp=FP)  # the files as the audit read them, the branch moved since, an interval ago
    assert _due(completed(60 * 24 * 8), moved) == AGED


@pytest.mark.parametrize(
    ("pending_minutes", "days", "reason"),
    [
        (60 * 24 * 8, 7, CHANGED),  # pending 8 days with days 7: due, edits paused or not
        (60 * 24 * 7, 7, CHANGED),  # exactly the interval
        (60 * 24 * 7 - 1, 7, SETTLING),  # a minute short of it
        (5, 7, SETTLING),  # a change first seen 5 minutes ago, after an audit 30 days old: the burst settles first
        (60 * 24 * 30, None, SETTLING),  # no interval (a run by hand with the schedule off): nothing caps it
    ],
)
def test_a_change_pending_an_interval_no_longer_waits_to_settle(
    pending_minutes: int, days: int | None, reason: str
) -> None:
    """Files edited without a pause as long as settle_minutes would never settle: a change pending days, since the
    schedule first saw the files differ from the newest audit's, is due anyway. Counted from the change, not from the
    audit: an edit after a quiet period longer than days still waits for its burst to settle."""
    newest = completed(60 * 24 * 30)
    since = T0 - timedelta(minutes=pending_minutes)
    assert _due(newest, edited(5), days=days, by_hand=days is None, pending_since=since) == reason


def test_settle_minutes_0_never_waits_whatever_the_time_reads() -> None:
    ahead = dataclasses.replace(edited(5), unchanged_since=T0 + timedelta(seconds=2))
    assert _due(completed(120), ahead, settle_minutes=0) == CHANGED, "0 is due at the wake that reads the change"


def test_by_hand_with_the_schedule_off_a_change_still_waits_to_settle() -> None:
    assert _due(completed(120), edited(10), days=None, by_hand=True) == SETTLING
    assert _due(completed(120), edited(61), days=None, by_hand=True) == CHANGED


# ---- the schedule ----


async def _first_audit(world: World) -> None:
    world.forge.put("acme/web", HEAD, {"CLAUDE.md": "a" * 40})
    assert await world.loop.tick() == ["acme/web"]
    world.jobs.finish("acme/web", "completed", T0 + timedelta(minutes=5))


def _commit(world: World, minutes: int, files: dict[str, str] | None = None, *, dated: bool = True) -> None:
    """A commit at T0 + ``minutes`` to the default branch, editing CLAUDE.md unless ``files`` names others."""
    when = T0 + timedelta(minutes=minutes)
    world.forge.put(
        "acme/web",
        f"{minutes:040}",
        files if files is not None else {"CLAUDE.md": f"{minutes:040x}"},
        committed=_iso(when) if dated else None,
    )


async def _ticks(world: World, minutes: range, commits: dict[int, dict[str, str] | None]) -> list[tuple[int, str]]:
    """A tick every 15 minutes over ``minutes``, the commits landing before the tick after them; each started audit
    does its work at once, as a good audit does."""
    started: list[tuple[int, str]] = []
    for minute in minutes:
        for at in sorted(at for at in commits if minute - 15 < at <= minute):
            _commit(world, at, commits[at])
        world.clock.now = T0 + timedelta(minutes=minute)
        for repo in await world.loop.tick():
            started.append((minute, repo))
            world.jobs.finish(repo, "completed", world.clock.now + timedelta(minutes=1))
    return started


@pytest.mark.asyncio
async def test_a_burst_of_edits_after_a_good_audit_costs_one_audit_once_it_settled() -> None:
    world = World(org("acme", days=7), repos=(reg("acme/web"),), settle_minutes=60)
    await _first_audit(world)
    edits = {10: None, 25: None, 40: None, 55: None}
    started = await _ticks(world, range(15, 180, 15), edits)
    assert started == [(120, "acme/web")], (
        f"audits started at {started}: the last edit landed at +55, so one audit at the first tick an hour after it"
    )
    assert world.jobs.rows[-1]["pipeline_config"]["context_fingerprint"] == world.fp("acme/web"), "the settled files"


@pytest.mark.asyncio
async def test_commits_to_other_files_do_not_keep_a_change_from_settling() -> None:
    """The branch moving on with the instruction files as they are keeps the time they changed: a busy repository's
    edit settles an hour after it, not an hour after its branch last moved."""
    world = World(org("acme", days=7), repos=(reg("acme/web"),), settle_minutes=60)
    await _first_audit(world)
    edit = {"CLAUDE.md": "e" * 40}
    commits = {10: edit, **{at: {**edit, "src/app.py": f"{at:040x}"} for at in range(20, 180, 15)}}
    started = await _ticks(world, range(15, 180, 15), commits)
    assert started == [(75, "acme/web")], f"audits started at {started}: the edit landed at +10, so at +75"


@pytest.mark.asyncio
async def test_a_restart_reads_the_time_from_the_branch_not_from_the_clock_it_restarted_at() -> None:
    world = World(org("acme", days=7), repos=(reg("acme/web"),), settle_minutes=60)
    await _first_audit(world)
    _commit(world, 10)
    world.clock.now = T0 + timedelta(minutes=30)
    assert await world.loop.tick() == [], "an edit 20 minutes old started an audit"
    # The orchestrator restarts: a new loop over the same jobs and forge reads the change from the head's date.
    restarted = ContextAuditLoop(
        organizations=world.loop._organizations,
        registry=world.loop._registry,
        jobs=world.jobs,
        client_for=world.loop._client_for,
        start_job=world.loop._start_job,
        ask_gate=world.loop._ask_gate,
        budget=world.loop._budget,
        clock=world.clock,
    )
    world.clock.now = T0 + timedelta(minutes=75)
    assert await restarted.tick() == ["acme/web"], "the restart started the settle time again from its own clock"


@pytest.mark.asyncio
async def test_a_head_with_no_date_or_one_ahead_of_this_clock_settles_from_when_it_was_read() -> None:
    world = World(org("acme", days=7), repos=(reg("acme/web"),), settle_minutes=60)
    await _first_audit(world)
    _commit(world, 10, dated=False)
    started = await _ticks(world, range(15, 120, 15), {})
    assert started == [(75, "acme/web")], f"no commit date: from the read at +15, so at +75, not {started}"

    ahead = World(org("acme", days=7), repos=(reg("acme/web"),), settle_minutes=60)
    await _first_audit(ahead)
    ahead.forge.put("acme/web", "3" * 40, {"CLAUDE.md": "f" * 40}, committed=_iso(T0 + timedelta(hours=5)))
    started = await _ticks(ahead, range(15, 120, 15), {})
    assert started == [(75, "acme/web")], f"a date ahead of this clock: from the read at +15, so at +75, not {started}"


@pytest.mark.asyncio
async def test_after_a_failed_audit_the_later_of_the_failure_s_wait_and_the_settle_wins() -> None:
    world = World(org("acme", days=7), repos=(reg("acme/web"),), settle_minutes=60)
    world.forge.put("acme/web", HEAD, {"CLAUDE.md": "a" * 40})
    assert await world.loop.tick() == ["acme/web"]
    world.jobs.finish("acme/web", "failed", T0 + timedelta(minutes=1))
    world.jobs.rows[-1]["error_code"] = UPSTREAM
    started = await _ticks(world, range(15, 9 * 60, 15), {5 * 60 + 50: None})
    assert started == [(6 * 60 + 60, "acme/web")], (
        f"audits started at {started}: the failure's wait ends at +6h and the edit at +5h50 settles at +6h50, the "
        "later, so the first tick after it, +7h"
    )


@pytest.mark.asyncio
async def test_a_run_by_hand_waits_for_the_edits_to_settle_unless_it_names_the_repository_with_force() -> None:
    world = World(org("acme", days=7), repos=(reg("acme/web"),), settle_minutes=60)
    await _first_audit(world)
    _commit(world, 10)
    world.clock.now = T0 + timedelta(minutes=20)
    run = await world.loop.run(org("acme", days=7))
    assert ([s.repo for s in run.started], [(s.repo, s.reason) for s in run.skipped]) == ([], [("acme/web", SETTLING)])
    survey = await world.loop.survey(org("acme", days=7))
    assert [(s.reason, s.due) for s in survey.repos] == [(SETTLING, False)], "the read endpoint says why it waits"
    forced = await world.loop.run(org("acme", days=7), repo="acme/web", force=True)
    assert [(s.repo, s.reason) for s in forced.started] == [("acme/web", FORCED)], "force does not wait to settle"


@pytest.mark.asyncio
async def test_files_edited_every_45_minutes_are_still_audited_every_interval() -> None:
    """With settle_minutes 60 and an edit every 45 minutes the files never settle; with days 1 the repository is still
    audited once a day."""
    world = World(org("acme", days=1), repos=(reg("acme/web"),), settle_minutes=60)
    await _first_audit(world)
    edits: dict[int, dict[str, str] | None] = {at: None for at in range(10, 3 * 24 * 60, 45)}
    started = await _ticks(world, range(15, 3 * 24 * 60, 15), edits)
    assert [minute for minute, _ in started] == [1440 + 15, 1495 + 1440 + 5], (
        f"audits started at {started}: none while the edits never paused, then one an interval after the change "
        "first seen pending (+10, then +1495 after the first audit)"
    )


@pytest.mark.asyncio
async def test_a_commit_that_reached_the_branch_long_after_it_was_made_settles_from_the_read_before() -> None:
    """A commit made at +0 and pushed at +100 carries the date it was made. The wake at +90 had read the files as
    they were, so the change landed after +90: it settles from there, and the follow-up at +110 joins the same
    burst. Counted from the commit date it read as settled at once, and the burst cost two audits."""
    world = World(org("acme", days=7), repos=(reg("acme/web"),), settle_minutes=60)
    await _first_audit(world)
    started: list[tuple[int, str]] = []
    for minute in range(15, 300, 15):
        if minute == 105:
            world.forge.put("acme/web", "a" * 40, {"CLAUDE.md": "1" * 40}, committed=_iso(T0))
        if minute == 120:
            world.forge.put("acme/web", "b" * 40, {"CLAUDE.md": "2" * 40}, committed=_iso(T0 + timedelta(minutes=110)))
        world.clock.now = T0 + timedelta(minutes=minute)
        for repo in await world.loop.tick():
            started.append((minute, repo))
            world.jobs.finish(repo, "completed", world.clock.now + timedelta(minutes=1))
    assert started == [(180, "acme/web")], f"audits started at {started}: the burst landed +100 to +110"


@pytest.mark.asyncio
async def test_settle_minutes_0_starts_at_the_wake_that_reads_the_change_while_the_clock_moves() -> None:
    """A tick takes its time once, before it reads the forge; a head dated after that (by a second or two, as the
    clock moves during the tick) must not read as settling while settle_minutes is 0."""
    widgets = "acme/widgets"
    world = Audits(Documents({"deployment": {"settle_minutes": 0}}), widgets)
    world.forge.put(widgets, "1" * 40, _blobs("CLAUDE.md"))
    assert await world.loop.tick() == [widgets]
    world.jobs.finish(widgets, "completed", T0 + timedelta(minutes=5))
    base = T0 + timedelta(minutes=15)
    world.forge.put(widgets, "2" * 40, _blobs("CLAUDE.md", "AGENTS.md"), committed=_iso(base + timedelta(seconds=2)))
    calls = {"n": 0}

    def moving() -> Any:
        calls["n"] += 1
        return base + timedelta(seconds=3 * (calls["n"] - 1))

    world.loop._clock = moving
    assert await world.loop.tick() == [widgets], "settle_minutes 0 started nothing at the wake that read the change"


@pytest.mark.asyncio
async def test_the_change_is_timed_no_later_than_the_wake_that_read_it() -> None:
    """The time is capped at the wake's own time, taken before it reads the forge, not at the clock when it reads:
    a head dated two seconds after the wake began settles an hour after the wake began."""
    world = World(org("acme", days=7), repos=(reg("acme/web"),), settle_minutes=60)
    await _first_audit(world)
    base = T0 + timedelta(minutes=15)
    world.forge.put("acme/web", "2" * 40, {"CLAUDE.md": "e" * 40}, committed=_iso(base + timedelta(seconds=2)))
    calls = {"n": 0}

    def moving() -> Any:
        calls["n"] += 1
        return base + timedelta(seconds=3 * (calls["n"] - 1))

    world.loop._clock = moving
    state = (await world.loop.survey(org("acme", days=7))).repos[0]
    assert (state.reason, getattr(state, "settles_at", None)) == (SETTLING, base + timedelta(minutes=60))


@pytest.mark.asyncio
async def test_the_read_endpoint_says_when_a_settling_repository_settles() -> None:
    world = World(org("acme", days=7), repos=(reg("acme/web"),), settle_minutes=60)
    await _first_audit(world)
    _commit(world, 10)
    world.clock.now = T0 + timedelta(minutes=20)
    state = (await world.loop.survey(org("acme", days=7))).repos[0]
    expected = T0 + timedelta(minutes=70)
    assert (state.reason, getattr(state, "settles_at", None)) == (SETTLING, expected), "an hour after the edit"
    assert state.to_dict().get("settles_at") == expected.isoformat()
    world.clock.now = T0 + timedelta(minutes=70)
    assert (await world.loop.survey(org("acme", days=7))).repos[0].to_dict()["settles_at"] is None, "due: nothing"


async def _burst(days: int, quiet_minutes: int, *, restart_at: int | None = None) -> list[tuple[int, str]]:
    """A first audit at T0 that did its work, nothing committed for ``quiet_minutes``, then CLAUDE.md edited at +10,
    +25, +40 and +55 after the quiet period, with a wake every 15 minutes from the end of the quiet period and the
    orchestrator restarting before the wake at ``restart_at`` after it. Returns the audits started, in minutes
    after the quiet period."""
    world = World(org("acme", days=days), repos=(reg("acme/web"),), settle_minutes=60)
    await _first_audit(world)
    edits = {quiet_minutes + k for k in (10, 25, 40, 55)}
    started: list[tuple[int, str]] = []
    for minute in range(quiet_minutes, quiet_minutes + 4 * 60, 15):
        for at in sorted(e for e in edits if minute - 15 < e <= minute):
            world.forge.put(
                "acme/web", f"{at:040}", {"CLAUDE.md": f"{at:040x}"}, committed=_iso(T0 + timedelta(minutes=at))
            )
        if restart_at is not None and minute == quiet_minutes + restart_at:
            _restart(world)
        world.clock.now = T0 + timedelta(minutes=minute)
        for repo in await world.loop.tick():
            started.append((minute - quiet_minutes, repo))
            world.jobs.finish(repo, "completed", world.clock.now + timedelta(minutes=1))
    return started


@pytest.mark.parametrize(
    ("days", "quiet_minutes"),
    [(7, 3 * 24 * 60), (7, 8 * 24 * 60), (1, 25 * 60), (30, 31 * 24 * 60)],
    ids=["inside the interval", "8 quiet days, days 7", "25 quiet hours, days 1", "31 quiet days, days 30"],
)
@pytest.mark.asyncio
async def test_a_burst_after_a_quiet_period_costs_one_audit_of_the_settled_files(days: int, quiet_minutes: int) -> None:
    """The cap counts from the change, not from the newest audit: a burst that starts once the newest audit is
    already days old does not make its first edit due at once, so it costs one audit, not one of the half-edited
    files at +15 and another at +120."""
    started = await _burst(days, quiet_minutes)
    assert started == [(120, "acme/web")], f"the burst cost {started}"


@pytest.mark.parametrize(
    ("quiet_minutes", "expected"),
    [(36 * 60, [120]), (3 * 24 * 60, [30, 120])],
    ids=["36 quiet hours: under two intervals", "3 quiet days: over two intervals"],
)
@pytest.mark.asyncio
async def test_a_restart_mid_burst_costs_an_audit_only_two_intervals_after_the_newest(
    quiet_minutes: int, expected: list[int]
) -> None:
    """Days 1, the orchestrator restarting at +30 in the middle of a short burst. The first read after it counts the
    cap from one interval after the newest audit at most: a burst over before two intervals after it still settles
    into one audit; one after two intervals costs the files as they stood at +30 at once, then the rest of it."""
    started = await _burst(1, quiet_minutes, restart_at=30)
    assert [minute for minute, _ in started] == expected, f"the burst cost {started}"


@pytest.mark.parametrize(
    ("restart_at", "expected"),
    [(None, [885]), (30, [735, 885])],
    ids=["no restart", "a restart 30 minutes in"],
)
@pytest.mark.asyncio
async def test_a_restart_in_a_burst_still_going_two_intervals_after_the_newest_costs_an_audit(
    restart_at: int | None, expected: list[int]
) -> None:
    """Days 1, a burst of edits every 45 minutes from 36 hours after the newest audit (more than one interval, under
    two) for 14 hours, so past two intervals after it. Without a restart it settles into one audit, at +885 after
    it began. A restart 30 minutes in makes the first read after it count the cap from one interval after the
    newest audit, so it is due at two intervals (+735 after the burst began), mid-burst, before the settled one."""
    world = World(org("acme", days=1), repos=(reg("acme/web"),), settle_minutes=60)
    await _first_audit(world)
    begin = 36 * 60
    started = await _edits_every_45_minutes(
        world,
        begin + 2 * 24 * 60,
        edit_from=begin + 10,
        edit_until=begin + 14 * 60,
        restarts=frozenset() if restart_at is None else frozenset({begin + restart_at}),
    )
    assert [minute - begin for minute in started] == expected, f"audits started at {started}"


@pytest.mark.asyncio
async def test_settles_at_is_the_earlier_of_the_settle_and_the_cap() -> None:
    """With days 1 and an edit every 45 minutes the files never settle; the change first seen pending at +10 is due
    at +1450 by the cap, before the settle of the edit at +1405 would end (+1465)."""
    world = World(org("acme", days=1), repos=(reg("acme/web"),), settle_minutes=60)
    await _first_audit(world)
    edits: dict[int, dict[str, str] | None] = {at: None for at in range(10, 1440, 45)}
    assert await _ticks(world, range(15, 1441, 15), edits) == []
    state = (await world.loop.survey(org("acme", days=1), refresh=False)).repos[0]
    assert (state.reason, getattr(state, "settles_at", None)) == (SETTLING, T0 + timedelta(minutes=1450)), (
        "settles_at says when the repository is due: the cap, which ends first"
    )


async def _late_push(world: World, *, unread_at: int | None = None, restart_at: int | None = None) -> list[Any]:
    """A commit made at +0 and pushed at +100, then a follow-up made and pushed at +110; a wake every 15 minutes, the
    forge failing at ``unread_at`` or the orchestrator restarting at ``restart_at``."""
    started: list[tuple[int, str]] = []
    real_get = world.forge.get

    async def flaky(path: str, **kwargs: Any) -> Any:
        if unread_at is not None and world.clock.now == T0 + timedelta(minutes=unread_at):
            raise RuntimeError("the forge did not answer")
        return await real_get(path, **kwargs)

    world.forge.get = flaky  # type: ignore[method-assign]
    for minute in range(15, 300, 15):
        if minute == 105:
            world.forge.put("acme/web", "a" * 40, {"CLAUDE.md": "1" * 40}, committed=_iso(T0))
        if minute == 120:
            world.forge.put("acme/web", "b" * 40, {"CLAUDE.md": "2" * 40}, committed=_iso(T0 + timedelta(minutes=110)))
        if minute == restart_at:
            _restart(world)
        world.clock.now = T0 + timedelta(minutes=minute)
        for repo in await world.loop.tick():
            started.append((minute, repo))
            world.jobs.finish(repo, "completed", world.clock.now + timedelta(minutes=1))
    return started


@pytest.mark.asyncio
async def test_a_failed_read_keeps_the_read_before_for_a_late_push() -> None:
    """The wake at +90 could not read the branch; the one at +75 had read the files as they were, so the change
    landed after +75, and the late push still settles into one audit."""
    world = World(org("acme", days=7), repos=(reg("acme/web"),), settle_minutes=60)
    await _first_audit(world)
    started = await _late_push(world, unread_at=90)
    assert started == [(180, "acme/web")], f"after an unread wake the burst cost {started}"


@pytest.mark.asyncio
async def test_after_a_restart_a_late_push_is_timed_by_its_commit_date_alone() -> None:
    """As documented: a restart forgets the read before, so a push read first after it is timed by its commit date
    alone. A commit made long before it was pushed then reads as settled at once, as before settle_minutes."""
    world = World(org("acme", days=7), repos=(reg("acme/web"),), settle_minutes=60)
    await _first_audit(world)
    started = await _late_push(world, restart_at=105)
    assert started == [(105, "acme/web"), (180, "acme/web")], started


@pytest.mark.asyncio
async def test_an_always_failing_repository_edited_before_every_wake_is_audited_once_an_interval() -> None:
    """Every audit fails upstream and an edit lands before every hourly wake: with settle_minutes 60 the edits never
    settle, so the failure's backoff never gets to retry; the cap starts one audit an interval, 5 in 30 days."""
    world = World(org("acme", days=7), repos=(reg("acme/web"),), settle_minutes=60)
    started: list[int] = []
    for hour in range(30 * 24):
        world.clock.now = T0 + timedelta(hours=hour)
        world.forge.put(
            "acme/web", f"{hour + 1:040}", {"CLAUDE.md": f"{hour + 1:040x}"}, committed=_iso(world.clock.now)
        )
        if await world.loop.tick():
            started.append(hour)
            world.jobs.finish("acme/web", "failed", world.clock.now + timedelta(minutes=1))
            world.jobs.rows[-1]["error_code"] = "ERR_UPSTREAM_HTTP"
    assert [h // 24 for h in started] == [0, 7, 14, 21, 28], f"audits started at hours {started}"


def _restart(world: World) -> None:
    """The orchestrator restarts: a new loop over the same jobs and forge, its memory gone."""
    world.loop = ContextAuditLoop(
        organizations=world.loop._organizations,
        registry=world.loop._registry,
        jobs=world.jobs,
        client_for=world.loop._client_for,
        start_job=world.loop._start_job,
        ask_gate=world.loop._ask_gate,
        budget=world.loop._budget,
        clock=world.clock,
    )


async def _edits_every_45_minutes(
    world: World,
    span: int,
    *,
    edit_from: int = 10,
    edit_until: int | None = None,
    restarts: frozenset[int] = frozenset(),
    reverts: frozenset[int] = frozenset(),
) -> list[int]:
    """A wake every 15 minutes over [15, span); CLAUDE.md edited every 45 minutes from ``edit_from`` until
    ``edit_until`` (to the end by default), so the files never stay unchanged an hour meanwhile (a minute in
    ``reverts`` puts the audited files back instead); the orchestrator restarts before the wakes in ``restarts``;
    each audit does its work a minute after it starts. Returns when audits started."""
    edits = set(range(edit_from, span if edit_until is None else edit_until, 45)) | set(reverts)
    started: list[int] = []
    for minute in range(15, span, 15):
        for at in sorted(e for e in edits if minute - 15 < e <= minute):
            files = {"CLAUDE.md": "a" * 40} if at in reverts else {"CLAUDE.md": f"{at:040x}"}
            world.forge.put("acme/web", f"{at:040}", files, committed=_iso(T0 + timedelta(minutes=at)))
        if minute in restarts:
            _restart(world)
        world.clock.now = T0 + timedelta(minutes=minute)
        if await world.loop.tick():
            started.append(minute)
            world.jobs.finish("acme/web", "completed", world.clock.now + timedelta(minutes=1))
    return started


@pytest.mark.parametrize(
    ("days", "restart_every", "span_days"),
    [(1, 20 * 60, 6), (7, 3 * 24 * 60, 30)],
    ids=["days 1, a restart every 20 hours", "days 7, a restart every 3 days"],
)
@pytest.mark.asyncio
async def test_restarts_more_often_than_days_never_hold_a_change_past_two_intervals(
    days: int, restart_every: int, span_days: int
) -> None:
    """The pending time is held in the process. Counted from the latest change after each restart, restarts more
    often than days held a repository edited without a pause unaudited for good: 0 audits in 6 days with days 1,
    and in 30 days with days 7. After a restart it counts from the earlier of the change and the newest audit's
    interval end, so no change waits more than two intervals."""
    world = World(org("acme", days=days), repos=(reg("acme/web"),), settle_minutes=60)
    await _first_audit(world)
    span = span_days * 24 * 60
    started = await _edits_every_45_minutes(world, span, restarts=frozenset(range(restart_every, span, restart_every)))
    gaps = [b - a for a, b in zip([0, *started], started, strict=False)]
    assert started and max(gaps) <= 2 * days * 24 * 60 + 30, (
        f"audits started at {started} (gaps {gaps}): a change waited more than two intervals"
    )
    assert span - started[-1] <= 2 * days * 24 * 60 + 30, (
        f"audits started at {started}: none in the last {span - started[-1]} minutes"
    )


@pytest.mark.asyncio
async def test_after_a_restart_the_cap_counts_the_repositorys_own_interval() -> None:
    """The organization's interval is 7 days and acme/web's own layer says 1. With an edit every 45 minutes and a
    restart every 20 hours, the first survey after each restart counts one of the repository's intervals after the
    newest audit, so audits come at most two days apart. Counted with the organization's 7 there would be none in
    6 days."""
    docs = Documents(settle_minutes=60)
    docs.write("repository:acme/web", days=1)
    world: Any = Audits(docs, "acme/web")
    await _first_audit(world)
    span = 6 * 24 * 60
    started = await _edits_every_45_minutes(world, span, restarts=frozenset(range(20 * 60, span, 20 * 60)))
    gaps = [b - a for a, b in zip([0, *started], started, strict=False)]
    assert started and max(gaps) <= 2 * 24 * 60 + 30 and span - started[-1] <= 2 * 24 * 60 + 30, (
        f"audits started at {started} (gaps {gaps}): the floor did not count the repository's own interval"
    )


@pytest.mark.asyncio
async def test_a_restart_inside_the_interval_counts_the_cap_from_the_change_it_reads() -> None:
    """Days 1, the orchestrator restarting at +705. Its first read sees the change by the head's commit date, +685,
    earlier than one interval after the newest audit (+1445), so the cap counts from +685: due at +2130, not at
    the wake after +2885."""
    world = World(org("acme", days=1), repos=(reg("acme/web"),), settle_minutes=60)
    await _first_audit(world)
    started = await _edits_every_45_minutes(world, 2400, restarts=frozenset({705}))
    assert started == [2130], f"audits started at {started}"


@pytest.mark.asyncio
async def test_after_a_restart_the_cap_counts_from_when_the_newest_audit_finished() -> None:
    """The first audit started at +0 and did its work at +600. Nothing changes until the edits every 45 minutes from
    +2110; the orchestrator restarts at +2130. The cap counts from the earlier of the change (+2110) and one
    interval after the audit finished (+2040), so it is due at +3480: from the audit's start it would be due at
    once, and from the change alone at +3555."""
    world = World(org("acme", days=1), repos=(reg("acme/web"),), settle_minutes=60)
    world.forge.put("acme/web", HEAD, {"CLAUDE.md": "a" * 40})
    assert await world.loop.tick() == ["acme/web"]
    world.jobs.finish("acme/web", "completed", T0 + timedelta(minutes=600))
    started = await _edits_every_45_minutes(world, 3700, edit_from=2110, restarts=frozenset({2130}))
    assert started == [3480], f"audits started at {started}"


@pytest.mark.parametrize(
    ("restart", "read_at"),
    [(True, 3 * 24 * 60), (False, None), (False, 120), (False, 3 * 24 * 60)],
    ids=[
        "a restart and a read while off",
        "the same process",
        "the same process, read early while off",
        "the same process, read just before turned on",
    ],
)
@pytest.mark.asyncio
async def test_turning_the_schedule_on_counts_a_change_pending_while_off_from_the_interval(
    restart: bool, read_at: int | None
) -> None:
    """Days 1: audited at +0 and surveyed with the interval until +60, then the schedule is off for 3 days while
    CLAUDE.md is edited every 45 minutes and the loop keeps waking. Turned on again, the change pending since +70
    is due at the next wake: its cap counts from one interval after the newest audit, not from the edit the first
    survey after it sees, which would hold it nearly another day. That holds whether or not the orchestrator
    restarted or the repository was read while the schedule was off."""
    stored = org("acme", days=1)
    world = World(stored, repos=(reg("acme/web"),), settle_minutes=60)
    await _first_audit(world)
    for minute in (15, 30, 45, 60):
        world.clock.now = T0 + timedelta(minutes=minute)
        assert await world.loop.tick() == []
    stored.settings.pop("context_audit_days")
    for minute in range(75, 3 * 24 * 60 + 1, 15):
        for at in range(70, minute + 1, 45):
            if at > minute - 15:
                _commit(world, at)
        world.clock.now = T0 + timedelta(minutes=minute)
        if restart and minute == 3 * 24 * 60:
            _restart(world)
        if minute == read_at:
            await world.loop.survey(stored)
        assert await world.loop.tick() == []
    stored.settings["context_audit_days"] = 1
    world.clock.now = T0 + timedelta(days=3, minutes=15)
    started = await world.loop.tick()
    reason = "" if started else (await world.loop.survey(stored, refresh=False)).repos[0].reason
    assert started == ["acme/web"], f"turned on 3 days after the newest audit, the repository read {reason!r}"


@pytest.mark.parametrize(
    ("toggle", "expected"),
    [("off for a wake", [45, 120]), ("off and on within a wake, read while off", [30, 120])],
    ids=["off for a wake", "off and on within a wake, read while off"],
)
@pytest.mark.asyncio
async def test_turning_the_schedule_on_mid_burst_costs_an_audit_as_a_restart_does(
    toggle: str, expected: list[int]
) -> None:
    """Days 1, a burst at +10, +25, +40 and +55 after 3 quiet days. The schedule goes off before the +30 wake and
    back on either before the +45 wake (the +30 tick skips the repository) or before the +30 wake itself, with the
    read endpoint reading the repository while it was off. Either way the first survey with the interval again
    counts the cap from one interval after the newest audit, long passed, so the files as they stood are audited
    then, and the settled ones at +120: the cost the docs give for a restart in such a burst."""
    stored = org("acme", days=1)
    world = World(stored, repos=(reg("acme/web"),), settle_minutes=60)
    await _first_audit(world)
    quiet = 3 * 24 * 60
    edits = {quiet + k for k in (10, 25, 40, 55)}
    started: list[int] = []
    for minute in range(quiet, quiet + 4 * 60, 15):
        for at in sorted(e for e in edits if minute - 15 < e <= minute):
            _commit(world, at)
        world.clock.now = T0 + timedelta(minutes=minute)
        if minute == quiet + 30:
            stored.settings.pop("context_audit_days")
            if toggle != "off for a wake":
                await world.loop.survey(stored)
                stored.settings["context_audit_days"] = 1
        if minute == quiet + 45 and toggle == "off for a wake":
            stored.settings["context_audit_days"] = 1
        if await world.loop.tick():
            started.append(minute - quiet)
            world.jobs.finish("acme/web", "completed", world.clock.now + timedelta(minutes=1))
    assert started == expected, f"audits started at {started} after the quiet days"


@pytest.mark.parametrize("read_each_wake", [False, True], ids=["ticks only", "a read before every tick"])
@pytest.mark.asyncio
async def test_another_repository_with_the_schedule_off_does_not_make_this_one_s_survey_a_first_one(
    read_each_wake: bool,
) -> None:
    """acme/web's own layer says days 1 and acme/api's turns the schedule off for it. acme/web is audited at +0, and
    after 3 quiet days a burst at +10, +25, +40 and +55 settles into one audit at +120. Forgetting is per
    repository: a tick skipping acme/api, or a read of the organization while acme/api is off, must not make
    acme/web's next survey a first one, which would audit its half-edited files at +15."""
    docs = Documents(settle_minutes=60)
    docs.write("repository:acme/web", days=1)
    docs.write("repository:acme/api", days=False)
    world: Any = Audits(docs, "acme/web", "acme/api")
    world.forge.put("acme/api", HEAD, {"CLAUDE.md": "b" * 40})
    await _first_audit(world)
    stored = world.loop._organizations.orgs[0]
    quiet = 3 * 24 * 60
    edits = {quiet + k for k in (10, 25, 40, 55)}
    started: list[int] = []
    for minute in range(15, quiet + 4 * 60, 15):
        for at in sorted(e for e in edits if minute - 15 < e <= minute):
            _commit(world, at)
        world.clock.now = T0 + timedelta(minutes=minute)
        if read_each_wake:
            await world.loop.survey(stored)
        for repo in await world.loop.tick():
            started.append(minute - quiet)
            world.jobs.finish(repo, "completed", world.clock.now + timedelta(minutes=1))
    assert started == [120], (
        f"acme/web's audits after the quiet days: {started}: acme/api's schedule being off made its survey a first one"
    )


@pytest.mark.asyncio
async def test_files_back_as_audited_clear_the_pending_change() -> None:
    """The files go back to what the newest audit read at +700, read by the +705 wake, so the change pending since
    +10 is cleared, and the cap counts again from the next change, +730: due at +2175, not at +1455."""
    world = World(org("acme", days=1), repos=(reg("acme/web"),), settle_minutes=60)
    await _first_audit(world)
    started = await _edits_every_45_minutes(world, 2400, reverts=frozenset({700}))
    assert started == [2175], f"audits started at {started}"


# ---- read from the settings document, as each repository resolves it ----


@pytest.mark.asyncio
async def test_the_settle_time_is_settle_minutes_as_each_repository_resolves_it_at_the_wake() -> None:
    """Production passes the section's value: a tick that read none would wait the default hour for each."""
    widgets, gizmos, gadgets = "acme/widgets", "acme/gizmos", "globex/gadgets"
    docs = Documents({"deployment": {"settle_minutes": 45}, f"repository:{widgets}": {"settle_minutes": 0}})
    world = Audits(docs, widgets, gizmos, gadgets)
    for repo in (widgets, gizmos, gadgets):
        world.forge.put(repo, HEAD, _blobs("CLAUDE.md"))
    assert sorted(await world.loop.tick()) == [gizmos, widgets, gadgets]
    for repo in (widgets, gizmos, gadgets):
        world.jobs.finish(repo, "completed", T0 + timedelta(minutes=5))
        world.forge.put(repo, "2" * 40, _blobs("CLAUDE.md", "AGENTS.md"), committed=_iso(T0 + timedelta(minutes=10)))
    world.clock.now = T0 + timedelta(minutes=15)
    assert await world.loop.tick() == [widgets], "only the repository whose layer says 0 is due at once"
    docs.write("organization:globex", settle_minutes=20)
    world.clock.now = T0 + timedelta(minutes=30)
    assert await world.loop.tick() == [gadgets], "the organization's 20 minutes, written between wakes, applies"
    world.clock.now = T0 + timedelta(minutes=45)
    assert await world.loop.tick() == [], "the deployment's 45 minutes are not over at +45"
    world.clock.now = T0 + timedelta(minutes=60)
    assert await world.loop.tick() == [gizmos], "the deployment's 45 minutes, not the default hour"
