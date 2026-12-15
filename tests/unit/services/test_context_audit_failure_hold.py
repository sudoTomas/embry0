"""A change to the files after a failed context audit waits before it starts another (#818).

A change to a repository's instruction files makes it due at once, so a
repository whose files a person edited again and again had an audit started
on every wake while each one failed, ``ERR_UPSTREAM_HTTP`` or the turn cap,
each start paid for. A failed audit now holds such a change: a full interval
when its own run fell short (the same run falls short the same way), and
``context_audit.failure_retry_hours`` of the settings document after any other
failure, at most the interval. A completed audit, and a start refused before a
job existed, hold nothing.
"""

from __future__ import annotations

import inspect
from datetime import timedelta
from typing import Any

import pytest

from embry0.services import context_audit
from embry0.services.context_audit import (
    AGED,
    CHANGED,
    CURRENT,
    FIRST,
    FORCED,
    LIVE,
    Attempt,
    due_reason,
)
from tests.unit.services.test_context_audit import FP, HEAD, T0, World, ctx, org, reg
from tests.unit.services.test_context_audit_settings import Audits, Documents, _blobs

#: What a held repository reads, named here so a tree without it fails each test on its own assertion.
HELD = getattr(context_audit, "HELD", "held")
UPSTREAM = "ERR_UPSTREAM_HTTP"
TURNS = "ERR_AGENT_MAX_TURNS"


def _row(status: str, started: Any, code: str | None = None, finished: Any = None) -> dict[str, Any]:
    return {
        "status": status,
        "created_at": started,
        "finished_at": finished,
        "error_code": code,
        "pipeline_config": {"context_fingerprint": FP, "head_sha": HEAD},
    }


def failed(hours_ago: float, code: str | None = UPSTREAM) -> Attempt | None:
    """The newest audit as the jobs table answers it: a job that failed with ``code``, started ``hours_ago``."""
    return Attempt.from_job(_row("failed", T0 - timedelta(hours=hours_ago), code))


def completed(hours_ago: float) -> Attempt | None:
    started = T0 - timedelta(hours=hours_ago)
    return Attempt.from_job(_row("completed", started, finished=started + timedelta(minutes=5)))


def _due(newest: Attempt | None, current: dict[str, str], **rule: Any) -> str:
    """:func:`due_reason` of ``newest`` against a reading of ``current``. A rule that takes no
    ``failure_retry_hours`` is asked without it, so each case fails on what it reads, not on the call."""
    if "failure_retry_hours" not in inspect.signature(due_reason).parameters:
        rule.pop("failure_retry_hours", None)
    return due_reason(newest, ctx(**current), now=T0, **rule)


EDITED = {"fp": "e" * 64, "head": "2" * 40}
MOVED = {"head": "2" * 40}


@pytest.mark.parametrize(
    ("newest", "current", "days", "retry_hours", "reason"),
    [
        # A failure outside the audit's own run holds a change for failure_retry_hours from its start.
        (failed(0.25), EDITED, 7, 6.0, HELD),
        (failed(5.99), EDITED, 7, 6.0, HELD),
        (failed(6), EDITED, 7, 6.0, CHANGED),
        (failed(1, None), EDITED, 7, 6.0, HELD),  # no code: not known to be the run's own
        (failed(1, "ERR_ABANDONED"), EDITED, 7, 6.0, HELD),  # cancelled
        (failed(1, "ERR_NOT_A_CODE_THIS_BUILD_KNOWS"), EDITED, 7, 6.0, HELD),
        (failed(0.25), EDITED, 7, 0.0, CHANGED),  # 0: at once
        (failed(1), EDITED, 7, 1.0, CHANGED),
        # Never longer than the interval.
        (failed(24.5), EDITED, 1, 48.0, CHANGED),
        (failed(23.5), EDITED, 1, 48.0, HELD),
        # An audit whose own run fell short holds a change for the full interval, failure_retry_hours or not.
        (failed(7, TURNS), EDITED, 7, 6.0, HELD),
        (failed(24 * 7 - 0.1, TURNS), EDITED, 7, 6.0, HELD),
        (failed(24 * 7, TURNS), EDITED, 7, 6.0, CHANGED),
        (failed(7, TURNS), EDITED, 7, 0.0, HELD),
        (failed(7, "ERR_AGENT_TIMEOUT"), EDITED, 7, 6.0, HELD),
        (failed(7, "ERR_BUDGET_OVERRUN"), EDITED, 7, 6.0, HELD),
        # A change after an audit that did its work, or after a start refused before a job existed, is due at once.
        (completed(0.25), EDITED, 7, 6.0, CHANGED),
        (Attempt(started_at=T0 - timedelta(minutes=15), fingerprint=FP, head_sha=HEAD), EDITED, 7, 6.0, CHANGED),
        (Attempt.from_job(_row("skipped", T0 - timedelta(minutes=15))), EDITED, 7, 6.0, CHANGED),
        # With the files unchanged the hold says nothing: a failure waits its interval as before.
        (failed(1), MOVED, 7, 6.0, CURRENT),
        (failed(24 * 7, TURNS), MOVED, 7, 6.0, AGED),
        (failed(24 * 7), MOVED, 7, 6.0, AGED),
        # Before it: off, live and first.
        (None, EDITED, 7, 6.0, FIRST),
    ],
)
def test_a_change_after_a_failed_audit_waits_by_the_failure(
    newest: Attempt | None, current: dict[str, str], days: int, retry_hours: float, reason: str
) -> None:
    assert _due(newest, current, days=days, failure_retry_hours=retry_hours) == reason


def test_live_and_off_come_before_the_hold() -> None:
    assert _due(failed(1), EDITED, days=7, failure_retry_hours=6.0, live=True) == LIVE
    assert _due(failed(1), EDITED, days=None, failure_retry_hours=6.0) == "off"


def test_a_run_by_hand_with_the_schedule_off_holds_a_run_s_own_failure_until_forced() -> None:
    """With no interval the run's own failure has none to wait out: the repository is held, as a current one is
    current however old its audit; any other failure waits failure_retry_hours."""
    by_hand: dict[str, Any] = {"days": None, "failure_retry_hours": 6.0, "by_hand": True}
    assert _due(failed(24 * 400, TURNS), EDITED, **by_hand) == HELD, "the turn cap is held with no interval"
    assert _due(failed(7), EDITED, **by_hand) == CHANGED, "an upstream error waits failure_retry_hours"
    assert _due(failed(1), EDITED, **by_hand) == HELD


@pytest.mark.parametrize(
    ("status", "is_failure"),
    [
        ("failed", True),
        ("cancelled", True),
        ("expired", True),
        ("partial", True),
        ("completed", False),
        ("pr_merged", False),
        ("pr_closed", False),
        ("skipped", False),
        ("running", False),
    ],
)
def test_an_attempt_reads_whether_its_job_failed_and_with_what(status: str, is_failure: bool) -> None:
    attempt = Attempt.from_job(_row(status, T0, TURNS if is_failure else None))
    assert attempt is not None
    read = (getattr(attempt, "failed", None), getattr(attempt, "error_code", None))
    assert read == (is_failure, TURNS if is_failure else None), f"a {status} job read as {read}"


# ---- the schedule ----


def _fail(world: Any, repo: str, code: str | None, when: Any) -> None:
    """The newest job of ``repo`` ends failed with ``code``, as the executor records a failure."""
    world.jobs.finish(repo, "failed", when)
    next(r for r in reversed(world.jobs.rows) if r["repo"] == repo)["error_code"] = code


@pytest.mark.asyncio
async def test_files_edited_on_every_wake_after_a_failed_audit_start_one_more_after_the_wait_not_one_per_wake() -> None:
    """The issue's case: an audit fails within a minute with an upstream error, and a person commits to the
    instruction file every few minutes. On main every wake started another audit, each failing like the first."""
    world = World(org("acme", days=7), repos=(reg("acme/web"),))
    world.forge.put("acme/web", HEAD, {"CLAUDE.md": "a" * 40})
    assert await world.loop.tick() == ["acme/web"]
    _fail(world, "acme/web", UPSTREAM, T0 + timedelta(minutes=1))
    started = []
    for minutes in range(15, 6 * 60, 15):
        world.clock.now = T0 + timedelta(minutes=minutes)
        world.forge.put("acme/web", f"{minutes:040}", {"CLAUDE.md": f"{minutes:040x}"})
        if again := await world.loop.tick():
            started += again
            _fail(world, "acme/web", UPSTREAM, world.clock.now + timedelta(minutes=1))  # as the first one did
    assert started == [], f"a change started {len(started)} more audits within the 6 hours after a failure"
    survey = await world.loop.survey(org("acme", days=7))
    assert [(s.reason, s.due) for s in survey.repos] == [(HELD, False)], "the read endpoint says why it waits"
    world.clock.now = T0 + timedelta(hours=6)
    assert await world.loop.tick() == ["acme/web"], "once the wait is over the changed files are audited"
    assert world.jobs.rows[-1]["pipeline_config"]["context_fingerprint"] == world.fp("acme/web")


@pytest.mark.asyncio
async def test_an_audit_whose_own_run_fell_short_is_not_started_again_before_its_interval_however_its_files_change() -> (
    None
):
    world = World(org("acme", days=7), repos=(reg("acme/web"),))
    world.forge.put("acme/web", HEAD, {"CLAUDE.md": "a" * 40})
    assert await world.loop.tick() == ["acme/web"]
    _fail(world, "acme/web", TURNS, T0 + timedelta(minutes=20))
    repeated = []
    for hours in (1, 6, 7, 24, 24 * 6, 24 * 7 - 1):
        world.clock.now = T0 + timedelta(hours=hours)
        world.forge.put("acme/web", f"{hours:040}", {"CLAUDE.md": f"{hours:040x}"})
        if await world.loop.tick():
            repeated.append(hours)
            _fail(world, "acme/web", TURNS, world.clock.now + timedelta(minutes=20))
    assert repeated == [], f"the turn cap was paid for again {repeated} hours after the first"
    world.clock.now = T0 + timedelta(days=7)
    assert await world.loop.tick() == ["acme/web"]


@pytest.mark.asyncio
async def test_a_completed_audit_still_makes_a_change_due_at_once() -> None:
    world = World(org("acme", days=7), repos=(reg("acme/web"),))
    world.forge.put("acme/web", HEAD, {"CLAUDE.md": "a" * 40})
    assert await world.loop.tick() == ["acme/web"]
    world.jobs.finish("acme/web", "completed", T0 + timedelta(minutes=5))
    world.clock.now = T0 + timedelta(minutes=15)
    world.forge.put("acme/web", "2" * 40, {"CLAUDE.md": "e" * 40})
    assert await world.loop.tick() == ["acme/web"], "the hold is a failure's alone"


@pytest.mark.asyncio
async def test_a_run_by_hand_passes_a_held_repository_over_unless_named_with_force() -> None:
    world = World(org("acme", days=7), repos=(reg("acme/web"),))
    world.forge.put("acme/web", HEAD, {"CLAUDE.md": "a" * 40})
    assert await world.loop.tick() == ["acme/web"]
    _fail(world, "acme/web", UPSTREAM, T0 + timedelta(minutes=1))
    world.clock.now = T0 + timedelta(minutes=30)
    world.forge.put("acme/web", "2" * 40, {"CLAUDE.md": "e" * 40})
    run = await world.loop.run(org("acme", days=7))
    assert ([s.repo for s in run.started], [(s.repo, s.reason) for s in run.skipped]) == ([], [("acme/web", HELD)])
    forced = await world.loop.run(org("acme", days=7), repo="acme/web", force=True)
    assert [(s.repo, s.reason) for s in forced.started] == [("acme/web", FORCED)]


# ---- read from the settings document, as each repository resolves it ----


def _fail_newest(world: Audits, repo: str, code: str | None) -> None:
    row = next(r for r in reversed(world.jobs.rows) if r["repo"] == repo)
    row.update(status="failed", finished_at=world.clock.now + timedelta(minutes=1), error_code=code)


@pytest.mark.asyncio
async def test_the_wait_is_failure_retry_hours_as_each_repository_resolves_it_at_the_wake() -> None:
    """Production passes the section's value: a tick that read none would wait the default 6 hours."""
    widgets, gizmos, gadgets = "acme/widgets", "acme/gizmos", "globex/gadgets"
    docs = Documents({"deployment": {"failure_retry_hours": 2}, f"repository:{widgets}": {"failure_retry_hours": 0}})
    world = Audits(docs, widgets, gizmos, gadgets)
    for repo in (widgets, gizmos, gadgets):
        world.forge.put(repo, HEAD, _blobs("CLAUDE.md"))
    assert sorted(await world.loop.tick()) == [gizmos, widgets, gadgets]
    for repo in (widgets, gizmos, gadgets):
        _fail_newest(world, repo, UPSTREAM)

    def edit(minutes: int) -> None:
        for repo in (widgets, gizmos, gadgets):
            world.forge.put(repo, f"{minutes:040}", {"CLAUDE.md": f"{minutes:040x}"})

    world.clock.now = T0 + timedelta(minutes=15)
    edit(15)
    assert await world.loop.tick() == [widgets], "only the repository whose layer says 0 is due at once"
    docs.write("organization:globex", failure_retry_hours=1)
    world.clock.now = T0 + timedelta(minutes=60)
    edit(60)
    assert await world.loop.tick() == [gadgets], "the organization's 1 hour, written between wakes, applies"
    world.clock.now = T0 + timedelta(minutes=120)
    edit(120)
    assert await world.loop.tick() == [gizmos], "the deployment's 2 hours, not the default 6"
