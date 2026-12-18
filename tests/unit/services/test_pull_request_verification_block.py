"""The pull request's "Verification run" block (spec 2026-12-10, section 11)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock

import pytest

from embry0.settings.sections.verification_runs import VERIFICATION_RUNS
from embry0.workflows.verification_runs.guidance import pull_request_block
from tests.unit.services.test_failed_job_pr import BRANCH, PR, _executor, _patches

START = datetime(2026, 12, 12, 9, 0, tzinfo=UTC)


def _row(**over: Any) -> dict[str, Any]:
    return {
        "id": "vr_01m9mhx1e8qcmrdvab4b8ctchd",
        "job_id": "job-1",
        "repo": "acme/app",
        "branch": BRANCH,
        "base_branch": "main",
        "pr_number": None,
        "status": "passed",
        "head_sha": "abc1234" + "0" * 33,
        "round": 1,
        "exit_code": 0,
        "started_at": START,
        "finished_at": START + timedelta(minutes=31),
        "failing_tests": [],
        "external_url": "https://github.com/acme/verify/actions/runs/1",
        **over,
    }


def test_a_passed_run_reads_as_the_spec_s_example() -> None:
    line = pull_request_block(_row(), context="ci/gate", link="https://github.com/acme/verify/actions/runs/1")
    assert line == (
        "Verification run (ci/gate): passed on abc1234 after 1 fix round, 31 min. "
        "https://github.com/acme/verify/actions/runs/1"
    ), line


def test_a_red_run_names_its_failing_tests() -> None:
    line = pull_request_block(
        _row(status="failed", exit_code=1, round=2, failing_tests=["tests/test_a.py::test_b", "TestC"]),
        context="",
        link="",
    )
    assert line.startswith("Verification run (verification run): failed with exit code 1 on abc1234 after 2 fix rounds")
    assert line.endswith("Failing tests: `tests/test_a.py::test_b`, `TestC`"), line


class _Repo:
    def __init__(self, row: dict[str, Any] | None) -> None:
        self.row = row

    async def for_job(self, job_id: str) -> list[dict[str, Any]]:
        return [self.row] if self.row else []

    async def get(self, run_id: str) -> dict[str, Any] | None:
        return self.row


class _Engine:
    def __init__(self, row: dict[str, Any] | None) -> None:
        self.repo = _Repo(row)

    def job_page(self, job_id: str) -> str:
        return f"https://embry0.example/jobs/{job_id}"


@pytest.mark.asyncio
@pytest.mark.parametrize("ran", [True, False])
async def test_the_pull_request_embry0_opens_carries_the_block(ran: bool) -> None:
    settings = VERIFICATION_RUNS.validate({"command": "make gate", "status_context": "ci/gate"})
    row = _row(
        external_url="",
        report={"request": {"repo": "acme/app", "forge": "github", "settings": settings.model_dump(mode="json")}},
    )
    ex = _executor()
    ex._verification_runs = _Engine(row if ran else None)  # noqa: SLF001
    opened = AsyncMock(return_value=PR)
    a, b, c, d = _patches(opened)
    with a, b, c, d:
        await ex._handle_workflow_result(
            "iss-1",
            "job-1",
            {"triage_decision": {"action": "proceed"}, "branch_name": BRANCH, "current_stage": "completed"},
        )
    body = opened.await_args.kwargs["body"]
    block = "Verification run (ci/gate): passed on abc1234 after 1 fix round, 31 min. https://embry0.example/jobs/job-1"
    assert (block in body) is ran, body


def test_a_failing_test_s_name_neither_mentions_anyone_nor_renders() -> None:
    """A test name goes into the pull request's Markdown: a parametrize id such as ``[@org/team]`` would mention that
    team, and a name could carry a link or a heading. Each name is a code span of its own, whatever it holds."""
    names = ["test_x[@org/team]", "test_y[`a`](javascript:alert(1))", "test_z\n# heading"]
    line = pull_request_block(_row(status="failed", exit_code=1, failing_tests=names), context="ci/gate", link="")
    listed = line.split("Failing tests: ", 1)[1]
    assert listed == "`test_x[@org/team]`, `test_y['a'](javascript:alert(1))`, `test_z # heading`", listed


def test_a_passed_run_lists_no_failing_tests() -> None:
    """A passed run's block names no test, whatever its row holds."""
    line = pull_request_block(
        _row(status="passed", exit_code=0, failing_tests=["tests/test_a.py::test_b"]), context="", link=""
    )
    assert "Failing tests" not in line, line
