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
    ("audited_minutes_ago", "days", "reason"),
    [
        (60 * 24 * 30, 7, CHANGED),  # 30 days old with days 7: due, edits paused or not
        (60 * 24 * 7, 7, CHANGED),  # exactly the interval
        (60 * 24 * 7 - 1, 7, SETTLING),  # a minute short of it
        (60 * 24 * 30, None, SETTLING),  # no interval (a run by hand with the schedule off): nothing overrides it
    ],
)
def test_an_interval_passed_overrides_the_settle(audited_minutes_ago: int, days: int | None, reason: str) -> None:
    """Files edited without a pause as long as settle_minutes would never settle: once the newest audit is days old,
    a change is due anyway, as the interval rule says."""
    newest = completed(audited_minutes_ago + 5)  # finished audited_minutes_ago
    assert _due(newest, edited(5), days=days, by_hand=days is None) == reason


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
    assert [minute for minute, _ in started] == [1440 + 15, 2 * 1440 + 30], (
        f"audits started at {started}: none while the edits never paused, then one an interval after the last audit"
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
