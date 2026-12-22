"""A yes recorded before its start (``proposals.LeadYes``) holds its proposal only while a start could still be running
(``HELD_YES_FOR``): past that it names a start that never finished, and the proposal is on offer again. A yes that
names its job answers the proposal for good."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from embry0.services.proposals import HELD_YES_FOR, Decision, open_or_held, still_open

NOW = datetime(2026, 12, 22, 12, tzinfo=UTC)


def _yes(age: timedelta, job_id: str | None = None) -> dict[str, Decision]:
    return {"ci:1": Decision("ci:1", "accept", "ann", NOW - age, job_id=job_id)}


def test_a_held_yes_holds_its_lead_while_its_start_may_run_and_not_after() -> None:
    running, dead = _yes(HELD_YES_FOR - timedelta(seconds=1)), _yes(HELD_YES_FOR)
    assert (still_open("ci:1", running, NOW), open_or_held("ci:1", running, NOW)) == (False, True)
    assert (still_open("ci:1", dead, NOW), open_or_held("ci:1", dead, NOW)) == (True, True), (
        "a yes held past its start's time names a start that died: the lead is on offer again"
    )


def test_a_yes_naming_its_job_answers_for_good() -> None:
    named = _yes(timedelta(days=30), job_id="job-1")
    assert (still_open("ci:1", named, NOW), open_or_held("ci:1", named, NOW)) == (False, False)
