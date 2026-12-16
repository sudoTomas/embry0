"""A person's done-when edit made while a coding run works, on a job whose verification runs are on (spec 2026-12-10,
section 9.3, with #830).

The run's report is applied to the list as the row holds it when the run
ends, and an item it did not work to is not taken as met. Who checks an item
is part of what the run worked to: an item a person hands to the
verification run, or adds for it to check, waits for that run instead of
going back to the developer as not checked, and one taken back from it is
the developer's again. With the runs off, who checks an item changes nothing.
"""

from __future__ import annotations

import copy
import json
from typing import Any

import pytest

from embry0.services.done_when import PENDING_EVIDENCE, edited, parse_done_when
from embry0.workflows.issue_to_pr.nodes._done_when import check_done_when

HEADER = {"done": "The export writes a header row", "shown_by": "test_export_header"}
GATE = {"done": "The integration gate passes", "shown_by": "bash scripts/gate.sh"}
CHANGELOG = {"done": "The changelog names the header", "shown_by": "CHANGELOG.md"}
BY_RUN = {"checked_by": "verification_run"}


class Row:
    """One job row's ``done_when``, read and swapped as the jobs repository does."""

    def __init__(self, value: Any) -> None:
        self.value = copy.deepcopy(value)

    async def get(self, job_id: str) -> dict[str, Any]:
        return {"job_id": job_id, "done_when": copy.deepcopy(self.value)}

    async def replace_done_when(self, job_id: str, done_when: Any, *, expected: Any) -> bool:
        if expected != self.value:
            return False
        self.value = copy.deepcopy(done_when)
        return True


def _output(entries: list[dict[str, Any]]) -> dict[str, Any]:
    final = {"pr_url": None, "branch": "b", "summary": "s", "done_when": entries}
    return {"agent_outputs": [{"agent_type": "developer", "is_error": False, "output": "done\n" + json.dumps(final)}]}


def _met(*ids: str) -> list[dict[str, Any]]:
    return [{"id": i, "met": True, "evidence": f"{i} shown"} for i in ids]


async def _run_end(worked_to: list[Any], edit: list[Any], met: list[str], *, verified: bool) -> tuple[Any, Any, Any]:
    """A coding run that worked to ``worked_to`` and reported ``met``, ending after a person saved ``edit``."""
    ran = parse_done_when({"items": worked_to})
    row = Row(edited({"items": edit}, by="person@example.com"))
    updates, goto = await check_done_when(
        {"job_id": "J"}, {"jobs_repo": row}, _output(_met(*met)), ran, writer=lambda _e: None, verified=verified
    )
    return row.value["report"], updates, goto


def _entry(report: Any, item_id: str) -> tuple[bool, str]:
    found = {e["id"]: (e["met"], e["evidence"]) for e in report["items"]}
    return found[item_id]


@pytest.mark.asyncio
async def test_an_item_a_person_hands_to_the_verification_run_mid_run_waits_for_it() -> None:
    report, updates, goto = await _run_end([HEADER, GATE], [HEADER, {**GATE, **BY_RUN}], ["d1", "d2"], verified=True)
    assert _entry(report, "d2") == (False, PENDING_EVIDENCE) and "d2" in (report.get("pending_verification") or []), (
        f"an item handed to the verification run mid-run stays met on the developer's word: {report}"
    )
    assert report["unmet"] == [] and goto is None, (report["unmet"], goto)
    assert _entry(report, "d1")[0] is True, "the item the run worked to keeps its entry"


@pytest.mark.asyncio
async def test_an_item_added_mid_run_for_the_verification_run_waits_for_it_not_for_the_developer() -> None:
    report, updates, goto = await _run_end([HEADER], [HEADER, {**GATE, **BY_RUN}], ["d1"], verified=True)
    assert "d2" in (report.get("pending_verification") or []) and "d2" not in report["unmet"], (
        f"an item added for the verification run mid-run goes back to the developer as not checked: {report}"
    )
    assert _entry(report, "d2") == (False, PENDING_EVIDENCE) and goto is None, (report, goto)
    assert updates["done_when"]["report"] == report, "the job goes on with the list as written"


@pytest.mark.asyncio
async def test_an_item_taken_back_from_the_verification_run_mid_run_is_the_developer_s_again() -> None:
    report, _updates, goto = await _run_end([HEADER, {**GATE, **BY_RUN}], [HEADER, GATE], ["d1"], verified=True)
    assert "d2" in report["unmet"] and not report.get("pending_verification"), (
        f"an item taken back from the verification run still waits for it: {report}"
    )
    assert _entry(report, "d2")[0] is False and goto is not None, (report, goto)


@pytest.mark.asyncio
async def test_with_the_runs_off_who_checks_an_item_changes_nothing() -> None:
    report, _updates, goto = await _run_end([HEADER, GATE], [HEADER, {**GATE, **BY_RUN}], ["d1", "d2"], verified=False)
    assert _entry(report, "d2")[0] is True and report["unmet"] == [] and goto is None, (
        f"with the runs off, marking an item for them made the developer's report on it not count: {report}"
    )
    report, _updates, _goto = await _run_end([HEADER], [HEADER, {**CHANGELOG, **BY_RUN}], ["d1"], verified=False)
    assert "d2" in report["unmet"] and not report.get("pending_verification"), (
        f"with the runs off, an added item waits for a run that never comes: {report}"
    )
