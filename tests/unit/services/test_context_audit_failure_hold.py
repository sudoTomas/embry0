"""A change to the files after a failed context audit waits before it starts another (#818).

A change to a repository's instruction files makes it due at once, so a
repository whose files a person edited again and again had an audit started
on every wake while each one failed, ``ERR_UPSTREAM_HTTP`` or the turn cap,
each start paid for. A failed audit now holds such a change: a full interval
when its own run is too big for its limits (its turn cap, its own budget: the
same run hits them again), and ``context_audit.failure_retry_hours`` of the
settings document after any other failure, doubled for each earlier failure in
a row and at most the interval. A completed audit, and a start refused before a
job existed, hold nothing; a completed audit, or one a person forced, starts the
count of failures in a row again.
"""

from __future__ import annotations

import dataclasses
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
        (failed(7, "ERR_BUDGET_OVERRUN"), EDITED, 7, 6.0, HELD),
        # A start the recording clock put ahead of this one holds until its own start plus the wait.
        (failed(-7), EDITED, 7, 6.0, HELD),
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


def _in_a_row(attempt: Attempt | None, failures: int) -> Attempt:
    """``attempt``, the newest of ``failures`` failed audits in a row."""
    assert attempt is not None
    if "failures_in_a_row" not in {f.name for f in dataclasses.fields(Attempt)}:
        pytest.fail("Attempt carries no count of failures in a row: every failure waits the same, without backoff")
    return dataclasses.replace(attempt, failures_in_a_row=failures)


#: One code of every failure category, and none: the hours a change waits after the 1st, 2nd and 3rd failure in a
#: row, with failure_retry_hours 6 and days 7 (168 hours). Only a run too big for its own limits waits the interval.
WAITS = [
    ("infra", UPSTREAM, (6, 12, 24)),
    ("infra: the sandbox image", "ERR_SANDBOX_IMAGE_STALE", (6, 12, 24)),
    ("agent: its turn cap", TURNS, (168, 168, 168)),
    ("agent: the CLI's catch-all, where an overload lands", "ERR_AGENT_PROCESS_FAILED", (6, 12, 24)),
    ("agent: its time", "ERR_AGENT_TIMEOUT", (6, 12, 24)),
    ("budget: its own hard cap", "ERR_BUDGET_OVERRUN", (168, 168, 168)),
    ("budget: a call the day or month cap refused", "ERR_BUDGET_CALL_REFUSED", (6, 12, 24)),
    ("config: a provider's quota", "ERR_PROVIDER_QUOTA_EXHAUSTED", (6, 12, 24)),
    ("config: credentials", "ERR_AUTH_REJECTED", (6, 12, 24)),
    ("verification, which an audit cannot reach", "ERR_MAX_RETRIES", (6, 12, 24)),
    ("cancelled", "ERR_ABANDONED", (6, 12, 24)),
    ("unknown", "ERR_UNKNOWN", (6, 12, 24)),
    ("a code this build does not know", "ERR_NOT_A_CODE_THIS_BUILD_KNOWS", (6, 12, 24)),
    ("no code", None, (6, 12, 24)),
]


@pytest.mark.parametrize(("category", "code", "hours"), WAITS, ids=[w[0] for w in WAITS])
def test_each_failure_waits_by_its_code_and_doubles_with_each_failure_in_a_row(
    category: str, code: str | None, hours: tuple[int, int, int]
) -> None:
    waited = []
    for failures in (1, 2, 3):
        wait = hours[failures - 1]
        held = _in_a_row(failed(wait - 0.01, code), failures)
        due = _in_a_row(failed(wait, code), failures)
        reasons = (
            _due(held, EDITED, days=7, failure_retry_hours=6.0),
            _due(due, EDITED, days=7, failure_retry_hours=6.0),
        )
        waited.append(reasons)
    assert waited == [(HELD, CHANGED)] * 3, (
        f"{category} ({code}): after failures 1, 2 and 3 in a row a change must wait {hours} hours, "
        f"held just before and due at it: {waited}"
    )


def test_the_doubling_stops_at_the_interval() -> None:
    sixth = _in_a_row(failed(24 * 7 - 0.01), 6)  # 6 h doubled five times is 192 h, past the 168 of 7 days
    assert _due(sixth, EDITED, days=7, failure_retry_hours=6.0) == HELD
    assert _due(_in_a_row(failed(24 * 7), 6), EDITED, days=7, failure_retry_hours=6.0) == CHANGED
    many = _in_a_row(failed(24 * 7), 10_000)
    assert _due(many, EDITED, days=7, failure_retry_hours=6.0) == CHANGED, "a long streak never waits past days"


@pytest.mark.parametrize(
    ("statuses", "count"),
    [
        (["failed", "failed", "completed", "failed"], 2),
        (["failed", "cancelled", "expired", "partial", "failed"], 5),
        (["failed", "skipped", "failed"], 1),
        (["failed", "pr_merged", "failed"], 1),
        (["failed", "failed!", "failed", "failed"], 2),  # "failed!": failed, forced by a person
        (["failed!", "failed"], 1),
        (["completed", "failed"], 0),
        ([], 0),
    ],
)
def test_failures_in_a_row_stop_at_a_completed_audit_and_count_a_forced_one_as_the_first(
    statuses: list[str], count: int
) -> None:
    counter = getattr(context_audit, "failures_in_a_row", None)
    if counter is None:
        pytest.fail("embry0.services.context_audit has no failures_in_a_row: failures are not counted")
    rows = [{"status": s.rstrip("!"), "pipeline_config": {"forced": True} if s.endswith("!") else {}} for s in statuses]
    assert counter(rows) == count, statuses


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


async def _failing_hourly(world: Any, hours: int, *, force_at: int | None = None) -> list[int]:
    """A tick every hour for ``hours``, the instruction file edited before each; every audit fails upstream at once.
    At ``force_at`` a person forces a run instead of the tick. Returns the hours audits started at."""
    started: list[int] = []
    for hour in range(hours):
        world.clock.now = T0 + timedelta(hours=hour)
        world.forge.put("acme/web", f"{hour + 1:040}", {"CLAUDE.md": f"{hour + 1:040x}"})
        if hour == force_at:
            run = await world.loop.run(org("acme", days=7), repo="acme/web", force=True)
            begun = [s.repo for s in run.started]
        else:
            begun = await world.loop.tick()
        if begun:
            started.append(hour)
            _fail(world, "acme/web", UPSTREAM, world.clock.now + timedelta(minutes=1))
    return started


@pytest.mark.asyncio
async def test_each_failure_in_a_row_doubles_the_wait_up_to_the_interval() -> None:
    """With an edit before every wake and every audit failing upstream, the starts are 6, 12, 24, 48, 96 hours apart,
    then an interval (168 h): over 30 days 9 audits, not the 120 a fixed 6-hour wait starts."""
    world = World(org("acme", days=7), repos=(reg("acme/web"),))
    started = await _failing_hourly(world, 30 * 24)
    assert started == [0, 6, 18, 42, 90, 186, 354, 522, 690], f"audits started at hours {started}"


@pytest.mark.asyncio
async def test_a_forced_run_starts_the_count_of_failures_in_a_row_again() -> None:
    world = World(org("acme", days=7), repos=(reg("acme/web"),))
    started = await _failing_hourly(world, 40, force_at=20)
    # 0, 6, 18 fail: the next waits 24 h, to 42. A person forces one at 20, which fails: it is the first again.
    assert started == [0, 6, 18, 20, 26, 38], f"audits started at hours {started}"
    assert world.jobs.rows[3]["pipeline_config"].get("forced") is True, "the forced job records it"


@pytest.mark.asyncio
async def test_an_audit_that_did_its_work_starts_the_count_again() -> None:
    world = World(org("acme", days=7), repos=(reg("acme/web"),))
    assert await _failing_hourly(world, 7) == [0, 6], "two failures: the next waits 12 hours"
    world.jobs.finish("acme/web", "completed", T0 + timedelta(hours=7))  # the second one did its work after all
    world.clock.now = T0 + timedelta(hours=8)
    world.forge.put("acme/web", "8" * 40, {"CLAUDE.md": "8" * 40})
    assert await world.loop.tick() == ["acme/web"], "a change after an audit that did its work is due at once"
    _fail(world, "acme/web", UPSTREAM, world.clock.now + timedelta(minutes=1))
    world.clock.now = T0 + timedelta(hours=14)
    world.forge.put("acme/web", "9" * 40, {"CLAUDE.md": "9" * 40})
    assert await world.loop.tick() == ["acme/web"], "one failure since it did its work: 6 hours, not 24"


@pytest.mark.asyncio
async def test_the_read_endpoint_says_until_when_a_repository_is_held() -> None:
    world = World(org("acme", days=7), repos=(reg("acme/web"),))
    assert await _failing_hourly(world, 7) == [0, 6]
    world.forge.put("acme/web", "8" * 40, {"CLAUDE.md": "8" * 40})  # edited again after the second failure
    survey = await world.loop.survey(org("acme", days=7))
    state = survey.repos[0]
    expected = T0 + timedelta(hours=6 + 12)
    assert (state.reason, getattr(state, "held_until", None)) == (HELD, expected), "the second failure waits 12 h"
    assert state.to_dict().get("held_until") == expected.isoformat()
    world.clock.now = T0 + timedelta(hours=18)
    current = await world.loop.survey(org("acme", days=7))
    assert current.repos[0].to_dict()["held_until"] is None, "a repository that is due is held until nothing"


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
