"""Done-when items a verification run shows (spec 2026-12-10, section 9.3).

The marker ``checked_by: "verification_run"`` survives the list's parsing, a
person may set it, and the repository's ``covers`` phrases set it on a list
nobody marked. While the job's runs are on, the developer's report leaves
such an item pending instead of unmet, and the run's verdict decides it.
"""

from __future__ import annotations

import pytest

from embry0.api.schemas.jobs import DoneWhenEditRequest
from embry0.services.done_when import apply_verdict, check_report, contract, edited, mark_covered, parse_done_when

ITEMS = [
    {"done": "The login error is logged", "shown_by": "a unit test"},
    {"done": "The Gate passes on the branch", "shown_by": "scripts/gate.sh"},
    {"done": "The gateway timeout is raised", "shown_by": "a config change"},
]


def test_the_marker_survives_parsing_and_only_its_one_value_does() -> None:
    listed = parse_done_when(
        {
            "items": [
                {"done": "a", "checked_by": "verification_run"},
                {"done": "b", "checked_by": "someone"},
                {"done": "c"},
            ]
        }
    )
    assert listed is not None
    assert [i.get("checked_by") for i in listed["items"]] == ["verification_run", None, None], listed["items"]


def test_a_person_may_mark_an_item_on_the_job_page() -> None:
    body = DoneWhenEditRequest.model_validate(
        {"items": [{"done": "the gate passes", "shown_by": "ci", "checked_by": "verification_run"}]}
    )
    listed = edited(body.model_dump(), by="person")
    assert listed is not None and listed["items"][0]["checked_by"] == "verification_run", listed
    with pytest.raises(ValueError, match="verification_run"):
        DoneWhenEditRequest.model_validate({"items": [{"done": "x", "checked_by": "review"}]})


def test_covers_marks_an_item_naming_a_phrase_at_a_word_boundary_in_any_case() -> None:
    listed = mark_covered(parse_done_when({"items": ITEMS}), ["gate"])
    assert listed is not None
    marked = [i.get("checked_by") for i in listed["items"]]
    assert marked == [None, "verification_run", None], f"'gateway' is not 'gate'; 'Gate' is: {marked}"


def test_covers_leaves_a_list_someone_marked_and_a_list_with_no_phrase_alone() -> None:
    chosen = parse_done_when({"items": [{**ITEMS[0], "checked_by": "verification_run"}, ITEMS[1]]})
    assert mark_covered(chosen, ["gate"]) == chosen, "a list triage or a person marked is theirs"
    plain = parse_done_when({"items": ITEMS})
    assert mark_covered(plain, []) == plain


def test_while_the_runs_are_on_a_marked_item_is_pending_not_unmet() -> None:
    listed = mark_covered(parse_done_when({"items": ITEMS}), ["gate"])
    output = '{"done_when": [{"id": "d1", "met": true, "evidence": "t"}, {"id": "d3", "met": true, "evidence": "c"}]}'
    on = check_report(listed, output, verified=True)
    assert on["unmet"] == [] and on["pending_verification"] == ["d2"], on
    off = check_report(listed, output, verified=False)
    assert off["unmet"] == ["d2"] and "pending_verification" not in off, "with the runs off it is the developer's"
    terms = contract(listed, retries=1, on_unmet="pause", verified=True)
    assert (
        "[d2] The Gate passes on the branch (shown by: scripts/gate.sh) [checked by embry0's verification run" in terms
    )


@pytest.mark.parametrize(("passed", "unmet"), [(True, []), (False, ["d2"])])
def test_the_run_s_verdict_decides_the_pending_items(passed: bool, unmet: list[str]) -> None:
    listed = mark_covered(parse_done_when({"items": ITEMS}), ["gate"])
    output = '{"done_when": [{"id": "d1", "met": true, "evidence": "t"}, {"id": "d3", "met": true, "evidence": "c"}]}'
    reported = {**(listed or {}), "report": check_report(listed, output, verified=True)}
    decided = apply_verdict(reported, passed=passed, evidence="verification run vr_x passed on abc")
    assert decided is not None
    report = decided["report"]
    assert report["unmet"] == unmet and "pending_verification" not in report, report
    entry = next(e for e in report["items"] if e["id"] == "d2")
    assert entry["met"] is passed and entry["evidence"] == "verification run vr_x passed on abc", entry
