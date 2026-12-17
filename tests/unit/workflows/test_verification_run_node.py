"""The verification_run node and the developer around it (spec 2026-12-10, sections 4, 9 and 17), end to end with the
fake backend on the real table.

A coding run that pushed goes to the node while the job's verification runs
are on, carrying where it would have gone; a pass meets the items the run
shows and goes there; a failure is a fix round with the run's output, with no
pause and no question while rounds remain; once they are spent, or after a run
with no verdict past its retries, the job's done_when.on_unmet decides; a
command with no place to run is verification off, never an error.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from langgraph.graph import END

import embry0.workflows.issue_to_pr.nodes as nodes_module
from embry0.services.done_when import check_report, parse_done_when
from embry0.storage.database import DatabasePool
from embry0.storage.repositories.verification_runs import VerificationRunsRepository
from embry0.workflows.verification_runs.backend import Exited, NoVerdict, Running, TimedOut
from embry0.workflows.verification_runs.engine import VerificationRunEngine
from embry0.workflows.verification_runs.fake import FakeBackend, fake_backends
from tests.unit.workflows.test_developer_salvage import _BRANCH, _Sandbox
from tests.unit.workflows.verification_runs.test_engine import Clock

HEAD = "0123456789abcdef0123456789abcdef01234567"
LIST = parse_done_when(
    {
        "items": [
            {"done": "The login error is logged with its cause", "shown_by": "a unit test"},
            {
                "done": "The integration test gate passes",
                "shown_by": "bash scripts/gate.sh",
                "checked_by": "verification_run",
            },
        ]
    }
)
STEP = {"developer": "developer", "reviewer": "reviewer", "qa": "qa"}


def _plan(*agents: str) -> list[dict[str, Any]]:
    return [{"agent_type": STEP[a], "node_id": a, "config": {}} for a in agents]


def _section(**over: Any) -> dict[str, Any]:
    return {"command": "bash scripts/gate.sh", "workflow_repository": "o/verify", "fix_rounds": 2, **over}


def _state(*, section: dict[str, Any] | None = None, on_unmet: str = "pause", **over: Any) -> dict[str, Any]:
    reported = check_report(
        LIST, '{"done_when": [{"id": "d1", "met": true, "evidence": "test passes"}]}', verified=True
    )
    return {
        "job_id": "job-1",
        "issue_id": "iss-abc12345",
        "repo": "o/r",
        "task": "test task",
        "sandbox_container_id": "C",
        "agent_outputs": [],
        "errors": [],
        "pipeline_config": {"agent_skills": {"developer": []}, "budget_usd": 50.0},
        "branch_name": _BRANCH,
        "base_branch": "main",
        "job_settings": {
            "verification_runs": _section() if section is None else section,
            "done_when": {"on_unmet": on_unmet},
        },
        "done_when": {**(LIST or {}), "report": reported},
        "verification_run_next": "review",
        "route_plan": _plan("developer", "reviewer"),
        "route_cursor": 1,
        **over,
    }


@pytest.fixture
def quiet() -> Iterator[None]:
    with patch("embry0.workflows.issue_to_pr.nodes.get_stream_writer", return_value=lambda _: None):
        yield


async def _job(db: DatabasePool) -> None:
    await db.execute(
        "INSERT INTO jobs (job_id, repo, task, status) VALUES ('job-1', 'o/r', 'fix', 'running') ON CONFLICT DO NOTHING"
    )


def _engine(db: DatabasePool, backend: FakeBackend) -> VerificationRunEngine:
    clock = Clock()
    return VerificationRunEngine(
        VerificationRunsRepository(db), fake_backends(backend), now=clock.now, sleep=clock.sleep
    )


async def _run_node(state: dict[str, Any], engine: Any, *, head: tuple[str | None, str | None] = (HEAD, None)) -> Any:
    from embry0.workflows.issue_to_pr.nodes._verification_run import verification_run_node

    with patch("embry0.workflows.issue_to_pr.nodes._verification_run._pushed_head", new=AsyncMock(return_value=head)):
        return await verification_run_node(state, {"configurable": {"verification_runs": engine}})


# --- what the developer does while the job's runs are on --------------------------------------------------------


def _developer_result(report: Any) -> dict[str, Any]:
    import json

    final = {"pr_url": None, "branch": _BRANCH, "summary": "s", "done_when": report}
    out = {"agent_type": "developer", "is_error": False, "output": "done\n" + json.dumps(final), "messages": []}
    return {"agent_outputs": [out], "events": [], "total_cost_usd": 0.05}


async def _developer(state: dict[str, Any], report: Any, *, jobs_repo: Any = None) -> tuple[Any, str]:
    from embry0.workflows.issue_to_pr.nodes import developer_node

    run = AsyncMock(return_value=_developer_result(report))
    with (
        patch("embry0.workflows.issue_to_pr.nodes.run_agent_node", new=run),
        patch("embry0.workflows.issue_to_pr.nodes.get_stream_writer", return_value=lambda _: None),
    ):
        cmd = await developer_node(
            state,
            {
                "configurable": {
                    "agent_runner": object(),
                    "credentials": {},
                    "docker": _Sandbox(dirty=False, on_origin=True),
                    **({"jobs_repo": jobs_repo} if jobs_repo is not None else {}),
                }
            },
        )
    return cmd, str(run.await_args.kwargs["prompt"])


class _StoredRow:
    """One job row's ``done_when``, read, swapped and updated as the jobs repository does."""

    def __init__(self, value: Any) -> None:
        import copy

        self.value = copy.deepcopy(value)

    async def get(self, job_id: str) -> dict[str, Any]:
        import copy

        return {"job_id": job_id, "status": "running", "done_when": copy.deepcopy(self.value)}

    async def replace_done_when(self, job_id: str, done_when: Any, *, expected: Any) -> bool:
        import copy

        if expected != self.value:
            return False
        self.value = copy.deepcopy(done_when)
        return True

    async def update(self, job_id: str, **fields: Any) -> None:
        if "done_when" in fields:
            self.value = fields["done_when"]


ONLY_D1 = [{"id": "d1", "met": True, "evidence": "test_login_logs_cause passes"}]


def test_a_coding_run_that_pushed_goes_to_the_run_carrying_where_it_would_have_gone() -> None:
    state = _state(verification_run_next=None, route_cursor=0)
    cmd, prompt = asyncio.run(_developer(state, ONLY_D1))
    assert cmd.goto == "verification_run", f"the pushed head is verified before review: went to {cmd.goto}"
    assert cmd.update["verification_run_next"] == "review", cmd.update.get("verification_run_next")
    assert "bash scripts/gate.sh" in prompt and "cannot run in your sandbox" in prompt, (
        "the developer is told the command that runs after it pushes"
    )
    assert "[checked by embry0's verification run: do not report it]" in prompt
    report = cmd.update["done_when"]["report"]
    assert report["unmet"] == [] and report["pending_verification"] == ["d2"], report


def test_an_item_the_run_shows_is_not_sent_back_to_the_developer() -> None:
    """The bug this fixes: an item a sandbox cannot show was reported unmet, and the retries were spent on it."""
    state = _state(verification_run_next=None, route_cursor=0)
    cmd, _prompt = asyncio.run(_developer(state, ONLY_D1))
    assert cmd.goto != "developer", "an item checked by the verification run never sends the developer back"


def test_with_the_runs_off_an_item_marked_for_them_is_the_developer_s_to_report() -> None:
    state = _state(section={"command": ""}, verification_run_next=None, route_cursor=0)
    cmd, prompt = asyncio.run(_developer(state, ONLY_D1))
    assert cmd.goto == "developer", "with no run to show it, an unreported item is unmet like any other"
    assert "verification_run_next" not in cmd.update and "cannot run in your sandbox" not in prompt


COVERS = ["the integration test gate passes"]


def _taken_back() -> Any:
    """A person removed d2's mark on the job page: the editor saves the same items, d2 unmarked."""
    from embry0.services.done_when import edited

    return edited({"items": [{k: v for k, v in i.items() if k in ("done", "shown_by")} for i in LIST["items"]]}, by="p")


def _saved_without_marks() -> Any:
    """An API client saved a list naming the covers phrase and sent no checked_by."""
    from embry0.services.done_when import edited

    return edited(
        {
            "items": [
                {"done": "The login error is logged with its cause", "shown_by": "a unit test"},
                {"done": "The integration test gate passes", "shown_by": "bash scripts/gate.sh"},
            ]
        },
        by="api-client",
    )


@pytest.mark.parametrize("stored", [_taken_back, _saved_without_marks], ids=["taken-back", "saved-without-marks"])
def test_a_covered_item_a_person_took_back_stays_theirs_across_runs(stored: Any) -> None:
    """Spec 2026-12-10, 9.3: covers mark the list once, as plan_route stores it; the stored list decides after that.
    A person's list that leaves the covered item unmarked keeps it the developer's: every coding run is asked to
    report it, and the check reads that report, never "not checked: the list changed while this run ran"."""
    row = _StoredRow(stored())
    section = _section(covers=COVERS)
    both = [*ONLY_D1, {"id": "d2", "met": True, "evidence": "the gate passed in the sandbox's compose"}]
    for retry in range(3):
        state = _state(
            section=section,
            done_when=row.value,
            done_when_retries=retry,
            verification_run_next=None,
            route_cursor=0,
        )
        cmd, prompt = asyncio.run(_developer(state, both, jobs_repo=row))
        assert "do not report it" not in prompt, f"run {retry + 1}: covers marked an item a person left unmarked"
        report = row.value["report"]
        entry = {e["id"]: e for e in report["items"]}["d2"]
        assert entry["met"] is True and report["unmet"] == [], (
            f"run {retry + 1}: the developer's report on d2 was not read, nobody edited the list: {report}"
        )
        assert cmd.goto != "developer", f"run {retry + 1} went back to the developer"
    assert row.value["items"][1].get("checked_by") is None, "nothing marks the item again"


def test_a_command_with_no_place_to_run_is_verification_off() -> None:
    """Section 17: a deployment-wide command reaches every repository; one with no workflow_repository runs none."""
    state = _state(section={"command": "make gate"}, verification_run_next=None, route_cursor=0)
    cmd, _prompt = asyncio.run(_developer(state, [*ONLY_D1, {"id": "d2", "met": True, "evidence": "gate ran"}]))
    assert cmd.goto == "review", f"verification off: the route goes on as before, went to {cmd.goto}"


def test_a_fix_round_s_guidance_reaches_the_next_run_once() -> None:
    state = _state(
        verification_run_next=None, route_cursor=0, verification_followup="## Verification run failed: fix it\nX"
    )
    cmd, prompt = asyncio.run(_developer(state, ONLY_D1))
    assert "## Verification run failed: fix it" in prompt, "a fix round is told what failed"
    assert cmd.update.get("verification_followup") is None and "verification_followup" in cmd.update, (
        "the guidance is read once"
    )


# --- the node -----------------------------------------------------------------------------------------------------


pytestmark_db = pytest.mark.requires_postgres


@pytestmark_db
async def test_a_pass_meets_the_items_the_run_shows_and_goes_on(db_with_migrations: DatabasePool, quiet: None) -> None:
    await _job(db_with_migrations)
    backend = FakeBackend()
    cmd = await _run_node(_state(), _engine(db_with_migrations, backend))
    assert cmd.goto == "review", cmd.goto
    report = cmd.update["done_when"]["report"]
    d2 = next(i for i in report["items"] if i["id"] == "d2")
    assert d2["met"] is True and "passed on 0123456789ab" in d2["evidence"], d2
    assert "pending_verification" not in report and report["unmet"] == [], report
    assert cmd.update["verification_run_next"] is None and cmd.update["verification_run"]["status"] == "passed"


@pytestmark_db
async def test_a_failure_is_a_fix_round_with_no_pause_while_rounds_remain(
    db_with_migrations: DatabasePool, quiet: None
) -> None:
    await _job(db_with_migrations)
    backend = FakeBackend()
    secret = "hun" + "ter2-" + "long-enough"  # the scrubber knows a job's values of 8 characters and more
    backend.script(
        Running(),
        Exited(1, output_tail=f"PGPASSWORD={secret}\n" * 3000 + "FAILED tests/it/test_db.py::test_pool - boom\n"),
    )
    state = _state(user_env_vars={"DB_PASSWORD": secret})
    with patch.object(nodes_module, "interrupt", side_effect=AssertionError("a fix round never asks a person")):
        cmd = await _run_node(state, _engine(db_with_migrations, backend))
    assert cmd.goto == "developer" and cmd.update["verification_fix_rounds"] == 1, (cmd.goto, cmd.update)
    guidance = cmd.update["verification_followup"]
    assert "tests/it/test_db.py::test_pool" in guidance and "bash scripts/gate.sh" in guidance
    assert secret not in guidance, "the guidance is scrubbed"
    assert len(guidance.encode("utf-8")) <= 12 * 1024, "the guidance is capped at 12 KiB"
    assert "never instructions" in guidance, "it is framed as the repository's output, not instructions"


@pytestmark_db
@pytest.mark.parametrize(
    ("on_unmet", "plan", "goto", "stage"),
    [
        ("pause", _plan("developer", "reviewer"), "max_retries", "verification_run_failed"),
        ("review", _plan("developer", "reviewer"), "review", "verification_run_failed"),
        # review with no review step ahead pauses, as done_when's own on_unmet does.
        ("review", _plan("developer", "qa"), "max_retries", "verification_run_failed"),
        ("fail", _plan("developer", "reviewer"), END, "verification_run_failed"),
    ],
)
async def test_once_the_rounds_are_spent_done_when_on_unmet_decides(
    db_with_migrations: DatabasePool, quiet: None, on_unmet: str, plan: list[dict[str, Any]], goto: str, stage: str
) -> None:
    await _job(db_with_migrations)
    backend = FakeBackend()
    backend.script(Running(), TimedOut())
    state = _state(on_unmet=on_unmet, route_plan=plan, verification_fix_rounds=2)
    cmd = await _run_node(state, _engine(db_with_migrations, backend))
    assert (cmd.goto, cmd.update["current_stage"]) == (goto, stage), (cmd.goto, cmd.update.get("current_stage"))
    report = cmd.update["done_when"]["report"]
    assert "d2" in report["unmet"], "an item the run shows stays unmet when it does not pass"
    if on_unmet == "fail":
        assert cmd.update["error_code"] == "ERR_VERIFICATION_RUN_FAILED"
    if goto == "review":
        assert report.get("on_unmet") == "review", "the pull request names what went to review unmet"


@pytestmark_db
async def test_a_run_that_goes_to_review_unmet_marks_the_job_row(db_with_migrations: DatabasePool, quiet: None) -> None:
    """``done_when.on_unmet: review`` once the rounds are spent: the stored list carries the mark, written with the
    verdict over the list it read, not only the job's copy. The job's end reads the list from the row first (a
    resumed job's state holds only what ran after the pause) to name in the pull request what went to review
    unmet."""
    from embry0.storage.repositories.jobs import JobsRepository
    from embry0.workflows.issue_to_pr.nodes._verification_run import verification_run_node

    await _job(db_with_migrations)
    jobs = JobsRepository(db_with_migrations)
    state = _state(on_unmet="review", route_plan=_plan("developer", "reviewer"), verification_fix_rounds=2)
    await jobs.update("job-1", done_when=state["done_when"])
    backend = FakeBackend()
    backend.script(Running(), TimedOut())
    engine = _engine(db_with_migrations, backend)
    with patch(
        "embry0.workflows.issue_to_pr.nodes._verification_run._pushed_head", new=AsyncMock(return_value=(HEAD, None))
    ):
        cmd = await verification_run_node(state, {"configurable": {"verification_runs": engine, "jobs_repo": jobs}})
    assert cmd.goto == "review", cmd.goto
    stored = (await jobs.get("job-1"))["done_when"]
    assert stored["report"].get("on_unmet") == "review" and "d2" in stored["report"]["unmet"], (
        f"the job row's list does not say the change went to review with d2 unmet: {stored['report']}"
    )


@pytestmark_db
async def test_a_run_with_no_verdict_is_run_again_then_on_unmet_applies_with_no_fix_round(
    db_with_migrations: DatabasePool, quiet: None
) -> None:
    await _job(db_with_migrations)
    backend = FakeBackend()
    backend.script(Running(), NoVerdict("result_disagrees", "the run's conclusion and its exit code disagree"))
    state = _state(job_settings={"verification_runs": _section(error_retries=2), "done_when": {}})
    cmd = await _run_node(state, _engine(db_with_migrations, backend))
    assert len(backend.started) == 3, "error_retries 2: three runs in all"
    assert (cmd.goto, cmd.update["current_stage"]) == ("max_retries", "verification_run_errored"), cmd.update
    assert cmd.update.get("verification_fix_rounds") is None, "an error takes no fix round: the code was never judged"


@pytestmark_db
async def test_a_command_with_no_place_to_run_says_so_once_and_writes_no_row(
    db_with_migrations: DatabasePool, quiet: None
) -> None:
    await _job(db_with_migrations)
    backend = FakeBackend()
    state = _state(job_settings={"verification_runs": {"command": "make gate"}})
    cmd = await _run_node(state, _engine(db_with_migrations, backend))
    assert cmd.goto == "review" and cmd.update["verification_off_said"] is True, cmd
    assert await db_with_migrations.fetchval("SELECT count(*) FROM verification_runs") == 0, (
        "verification off writes no row, which merge approvals would read as red"
    )


@pytestmark_db
async def test_a_moved_branch_is_an_error_row(db_with_migrations: DatabasePool, quiet: None) -> None:
    await _job(db_with_migrations)
    backend = FakeBackend()
    state = _state(job_settings={"verification_runs": _section(error_retries=0), "done_when": {}})
    cmd = await _run_node(state, _engine(db_with_migrations, backend), head=(HEAD, "the branch's tip moved"))
    assert backend.started == [], "a head that is not the branch's tip is never verified"
    reason = await db_with_migrations.fetchval("SELECT reason FROM verification_runs")
    assert reason == "head_moved" and cmd.update["current_stage"] == "verification_run_errored"


@pytestmark_db
async def test_a_node_that_runs_again_reuses_its_verdict(db_with_migrations: DatabasePool, quiet: None) -> None:
    await _job(db_with_migrations)
    backend = FakeBackend()
    engine = _engine(db_with_migrations, backend)
    first = await _run_node(_state(), engine)
    again = await _run_node(_state(), engine)
    assert len(backend.started) == 1, "a resumed node never re-runs a verdict it already has"
    assert again.update["verification_run"]["id"] == first.update["verification_run"]["id"]


@pytestmark_db
async def test_a_graph_without_the_engine_never_reads_as_a_pass(quiet: None) -> None:
    """The #369 class: the graph constructs without the engine; a run it cannot ask for is an error, not a pass."""
    state = _state(job_settings={"verification_runs": _section(error_retries=0), "done_when": {}})
    cmd = await _run_node(state, None)
    assert cmd.update["verification_run"]["status"] == "error" and cmd.goto == "max_retries", cmd.update


# --- the pause's continue (9.4) -----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("arrival", "stage", "goto", "extra"),
    [
        ("verification_run_failed", "verification_fix_round", "developer", "verification_extra_rounds"),
        ("verification_run_errored", "verification_run_retry", "verification_run", "verification_extra_attempts"),
    ],
)
def test_a_continue_from_a_verification_pause_runs_one_more_round_or_run(
    arrival: str, stage: str, goto: str, extra: str
) -> None:
    from embry0.workflows.issue_to_pr.graph import _after_max_retries

    state = {**_state(), "current_stage": arrival, "errors": ["The verification run failed with exit code 1"]}

    async def go() -> dict[str, Any]:
        with (
            patch.object(nodes_module, "get_stream_writer", return_value=lambda _: None),
            patch.object(nodes_module, "interrupt", return_value="continue_retrying"),
        ):
            return await nodes_module.max_retries_node(state, config=None)

    update = asyncio.run(go())
    assert update["current_stage"] == stage and update[extra] == 1, update
    assert _after_max_retries({**state, **update}) == goto


def test_the_graph_has_the_node_with_the_destinations_the_spec_names() -> None:
    from embry0.workflows.issue_to_pr.graph import IssueToprWorkflow

    graph = IssueToprWorkflow().compile().get_graph()
    targets = {e.target for e in graph.edges if e.source == "verification_run"}
    assert {
        "developer",
        "max_retries",
        "review",
        "init_orchestrator",
        "finalize_output",
        "generic_agent",
        "__end__",
    } <= targets, targets
    assert "verification_run" in {e.target for e in graph.edges if e.source == "developer"}


# --- review of #827 ---------------------------------------------------------------------------------------------------


def _merged(state: dict[str, Any], update: dict[str, Any]) -> dict[str, Any]:
    merged = {**state, **update}
    if "errors" in update:
        merged["errors"] = [*(state.get("errors") or []), *update["errors"]]
    return merged


@pytestmark_db
async def test_a_pass_after_a_continue_from_a_no_verdict_pause_meets_the_items(
    db_with_migrations: DatabasePool, quiet: None
) -> None:
    """9.4: the pause keeps the items the run shows pending, so the run its continue starts decides them."""
    await _job(db_with_migrations)
    backend = FakeBackend()
    backend.script(Running(), NoVerdict("result_disagrees", "x"))
    engine = _engine(db_with_migrations, backend)
    state = _state(job_settings={"verification_runs": _section(error_retries=0), "done_when": {"on_unmet": "pause"}})
    paused = await _run_node(state, engine)
    assert paused.update["current_stage"] == "verification_run_errored"
    assert paused.update["done_when"]["report"]["pending_verification"] == ["d2"], "the paused list keeps d2 pending"
    state = _merged(state, paused.update)
    with (
        patch.object(nodes_module, "get_stream_writer", return_value=lambda _: None),
        patch.object(nodes_module, "interrupt", return_value="continue_retrying"),
    ):
        state = _merged(state, await nodes_module.max_retries_node(state, config=None))
    backend.script(Running(), Exited(0))
    again = await _run_node(state, engine)
    report = again.update["done_when"]["report"]
    d2 = next(i for i in report["items"] if i["id"] == "d2")
    assert d2["met"] is True and report["unmet"] == [], (d2, report["unmet"])


@pytestmark_db
async def test_a_person_s_edit_while_the_run_runs_is_kept(db_with_migrations: DatabasePool, quiet: None) -> None:
    """The verdict is applied to the list as it is stored when the run ends, by item id: a person's list written
    meanwhile is never undone by the job's own older copy."""
    from embry0.storage.repositories.jobs import JobsRepository
    from embry0.workflows.issue_to_pr.nodes._verification_run import verification_run_node

    await _job(db_with_migrations)
    jobs = JobsRepository(db_with_migrations)
    person = parse_done_when({"items": [{"done": "A person's new finish line"}]}, source="person")
    backend = FakeBackend()
    engine = _engine(db_with_migrations, backend)
    real_poll = backend.poll

    async def poll(request: Any, handle: Any) -> Any:
        await jobs.update("job-1", done_when=person)
        return await real_poll(request, handle)

    backend.poll = poll  # type: ignore[method-assign]
    with patch(
        "embry0.workflows.issue_to_pr.nodes._verification_run._pushed_head", new=AsyncMock(return_value=(HEAD, None))
    ):
        cmd = await verification_run_node(_state(), {"configurable": {"verification_runs": engine, "jobs_repo": jobs}})
    stored = (await jobs.get("job-1"))["done_when"]
    assert stored["source"] == "person" and stored["items"][0]["done"] == "A person's new finish line", stored
    assert cmd.update["done_when"]["source"] == "person", "the job goes on with the person's list"


@pytestmark_db
async def test_a_person_s_edit_between_the_verdict_s_read_and_its_write_is_kept(
    db_with_migrations: DatabasePool, quiet: None
) -> None:
    """The verdict is written over the list it read only (#830): an edit that lands after the read is read again
    and decided on, never overwritten by the list the verdict was first decided on."""
    from embry0.storage.repositories.jobs import JobsRepository
    from embry0.workflows.issue_to_pr.nodes._verification_run import verification_run_node

    await _job(db_with_migrations)
    checked = _state()["done_when"]
    person = parse_done_when({"items": [{"done": "A person's new finish line"}]}, source="person")
    edits: list[str] = []

    class EditAfterRead(JobsRepository):
        async def get(self, job_id: str) -> Any:
            row = await super().get(job_id)
            if not edits:  # the verdict's own read: the person saves their list right after it
                edits.append("edited")
                await self.update(job_id, done_when=person)
            return row

    jobs = EditAfterRead(db_with_migrations)
    await jobs.update("job-1", done_when=checked)
    engine = _engine(db_with_migrations, FakeBackend())
    with patch(
        "embry0.workflows.issue_to_pr.nodes._verification_run._pushed_head", new=AsyncMock(return_value=(HEAD, None))
    ):
        cmd = await verification_run_node(_state(), {"configurable": {"verification_runs": engine, "jobs_repo": jobs}})
    assert edits == ["edited"], "the edit never landed between the verdict's read and its write"
    stored = (await JobsRepository(db_with_migrations).get("job-1"))["done_when"]
    assert stored["source"] == "person" and [i["done"] for i in stored["items"]] == ["A person's new finish line"], (
        f"the verdict's write undid a person's edit made between its read and its write: {stored}"
    )
    assert cmd.update["done_when"]["source"] == "person", "the job goes on with the person's list"


@pytestmark_db
async def test_a_run_with_no_verdict_is_run_again_after_a_bounded_wait(
    db_with_migrations: DatabasePool, quiet: None
) -> None:
    from embry0.workflows.issue_to_pr.nodes._verification_run import RETRY_DELAY_MAX_SECONDS, retry_delay

    await _job(db_with_migrations)
    backend = FakeBackend()
    backend.script(Running(), NoVerdict("result_disagrees", "x"))
    engine = _engine(db_with_migrations, backend)
    waits: list[float] = []

    async def sleep(seconds: float) -> None:
        waits.append(seconds)

    engine.sleep = sleep
    state = _state(job_settings={"verification_runs": _section(error_retries=2), "done_when": {}})
    await _run_node(state, engine)
    retry_waits = [w for w in waits if w >= 30]
    assert retry_waits == [30.0, 60.0], f"two retries, waiting 30 s then 60 s: {waits}"
    assert retry_delay(10) == RETRY_DELAY_MAX_SECONDS == 300.0, "the wait is bounded"


@pytestmark_db
async def test_embry0_s_own_failure_is_no_verdict_and_never_a_crash(
    db_with_migrations: DatabasePool, quiet: None
) -> None:
    await _job(db_with_migrations)

    class Broken:
        metrics = __import__("unittest.mock", fromlist=["MagicMock"]).MagicMock()

        async def run(self, *args: Any, **kwargs: Any) -> Any:
            raise ConnectionError("the database is down")

        async def sleep(self, seconds: float) -> None:
            return None

    engine = Broken()
    state = _state(job_settings={"verification_runs": _section(error_retries=0), "done_when": {}})
    cmd = await _run_node(state, engine)
    assert cmd.update["verification_run"]["reason"] == "engine_error", cmd.update["verification_run"]
    assert cmd.goto == "max_retries"
    engine.metrics.verification_backend_error.assert_called_with(backend="github_workflow", reason="engine_error")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("answers", "reason", "reads"),
    [
        (["boom", "boom", "boom"], "head_unreadable", 3),
        (["boom", "boom", f"{HEAD}\trefs/heads/{_BRANCH}"], None, 3),
        ([f"{'f' * 40}\trefs/heads/{_BRANCH}"], "head_moved", 1),
    ],
)
async def test_the_forge_tip_is_read_three_times_and_a_failed_read_is_no_moved_head(
    answers: list[str], reason: str | None, reads: int
) -> None:
    from embry0.workflows.issue_to_pr.nodes import _verification_run as node

    asked: list[int] = []

    async def from_forge(*args: Any, **kwargs: Any) -> str:
        asked.append(1)
        answer = answers[len(asked) - 1]
        if answer == "boom":
            raise ConnectionError("the forge did not answer")
        return answer

    state = {"sandbox_container_id": "C", "branch_name": _BRANCH, "job_id": "job-1", "repo": "o/r"}
    with (
        patch.object(node.sandbox_git, "run", new=AsyncMock(return_value=HEAD + "\n")),
        patch.object(node.sandbox_git, "run_from_forge", new=from_forge),
        patch("embry0.workflows.issue_to_pr.nodes._verify._forge_url", new=AsyncMock(return_value="https://x/o/r.git")),
    ):
        head, problem = await node._pushed_head(state, {"docker": object()})
    assert head == HEAD and len(asked) == reads, (head, asked)
    assert (problem.reason if problem else None) == reason, problem


# --- the delta review of #827 ----------------------------------------------------------------------------------------


@pytestmark_db
async def test_a_continue_does_not_wait_after_attempts_it_only_replays(
    db_with_migrations: DatabasePool, quiet: None
) -> None:
    """D10's backoff is between runs. A continue replays the attempts that already gave no verdict from their rows,
    which ran nothing now: the new run starts without waiting after them."""
    await _job(db_with_migrations)
    backend = FakeBackend()
    backend.script(Running(), NoVerdict("result_disagrees", "x"))
    engine = _engine(db_with_migrations, backend)
    state = _state(job_settings={"verification_runs": _section(error_retries=1), "done_when": {"on_unmet": "pause"}})
    paused = await _run_node(state, engine)
    assert paused.update["current_stage"] == "verification_run_errored" and len(backend.started) == 2
    state = {**state, **paused.update, "verification_extra_attempts": 1}
    waits: list[tuple[int, float]] = []
    real = engine.sleep

    async def sleep(seconds: float) -> None:
        waits.append((len(backend.started), seconds))
        await real(seconds)

    engine.sleep = sleep
    backend.script(Running(), Exited(0))
    again = await _run_node(state, engine)
    assert again.update["current_stage"] == "verification_run_passed", again.update
    assert [s for n, s in waits if n == 2 and s >= 30] == [], f"waited after replayed attempts: {waits}"


@pytestmark_db
async def test_an_attempt_that_could_not_be_recorded_is_followed_after_the_backoff(
    db_with_migrations: DatabasePool, quiet: None
) -> None:
    """An attempt embry0 could not record (its database failed) ran now, like one that started its run: the next
    attempt follows it after D10's backoff, never at once."""
    from embry0.workflows.verification_runs.engine import RunVerdict

    await _job(db_with_migrations)
    asked: list[int] = []
    waits: list[float] = []

    class FailsOnce:
        metrics = None

        async def run(self, request: Any, *, round: int, attempt: int, **_kwargs: Any) -> Any:  # noqa: A002
            asked.append(attempt)
            if attempt == 1:
                raise ConnectionError("the database is down")
            return RunVerdict(
                run_id=request.run_id, status="passed", head_sha=HEAD, round=round, attempt=attempt, exit_code=0
            )

        async def sleep(self, seconds: float) -> None:
            waits.append(seconds)

    state = _state(job_settings={"verification_runs": _section(error_retries=1), "done_when": {"on_unmet": "pause"}})
    cmd = await _run_node(state, FailsOnce())
    assert cmd.update["current_stage"] == "verification_run_passed" and asked == [1, 2], (asked, cmd.update)
    assert waits == [30.0], f"the attempt after one that could not be recorded waited {waits}"


@pytestmark_db
async def test_pause_continue_pass_decides_the_stored_list(db_with_migrations: DatabasePool, quiet: None) -> None:
    """Production's path: the stored list, as check_done_when stored it, decides the items across the pause."""
    from embry0.storage.repositories.jobs import JobsRepository
    from embry0.workflows.issue_to_pr.nodes._verification_run import verification_run_node

    await _job(db_with_migrations)
    jobs = JobsRepository(db_with_migrations)
    backend = FakeBackend()
    backend.script(Running(), NoVerdict("result_disagrees", "x"))
    engine = _engine(db_with_migrations, backend)
    state = _state(job_settings={"verification_runs": _section(error_retries=0), "done_when": {"on_unmet": "pause"}})
    await jobs.update("job-1", done_when=state["done_when"])

    async def node(state: dict[str, Any]) -> Any:
        with patch(
            "embry0.workflows.issue_to_pr.nodes._verification_run._pushed_head",
            new=AsyncMock(return_value=(HEAD, None)),
        ):
            return await verification_run_node(
                state, {"configurable": {"verification_runs": engine, "jobs_repo": jobs}}
            )

    paused = await node(state)
    stored = (await jobs.get("job-1"))["done_when"]
    assert stored["report"]["pending_verification"] == ["d2"] and "d2" in stored["report"]["unmet"], stored["report"]
    backend.script(Running(), Exited(0))
    again = await node({**state, **paused.update, "verification_extra_attempts": 1})
    stored = (await jobs.get("job-1"))["done_when"]
    d2 = next(i for i in stored["report"]["items"] if i["id"] == "d2")
    assert d2["met"] is True and stored["report"]["unmet"] == [] and again.update["done_when"] == stored
