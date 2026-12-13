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
    {"done": "The Gate passes.", "shown_by": "ci, scripts/gate.sh"},
    {"done": "Add tests for the gateway", "shown_by": "a pull request section"},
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


def test_covers_marks_an_item_that_says_a_phrase_whole_or_as_a_clause() -> None:
    """A phrase matches an item's condition or its "shown by", whole or one clause of it, without case, a leading
    article or closing punctuation."""
    listed = mark_covered(parse_done_when({"items": ITEMS}), ["gate passes"])
    assert listed is not None
    assert [i.get("checked_by") for i in listed["items"]] == [None, "verification_run", None], listed["items"]
    by_clause = mark_covered(parse_done_when({"items": ITEMS}), ["scripts/gate.sh"])
    assert [i.get("checked_by") for i in (by_clause or {})["items"]] == [None, "verification_run", None]


def test_a_phrase_that_is_only_a_word_inside_an_item_does_not_mark_it() -> None:
    """The over-mark: ``covers: [tests]`` must not mark "Add tests for the gateway", nor ``gate`` "The Gate
    passes", which name the check no more than any text that holds the word does."""
    for covers in (["tests"], ["gate"], ["login"]):
        listed = mark_covered(parse_done_when({"items": ITEMS}), covers)
        assert [i.get("checked_by") for i in (listed or {})["items"]] == [None, None, None], (covers, listed)


def test_covers_leaves_a_list_someone_marked_and_a_list_with_no_phrase_alone() -> None:
    chosen = parse_done_when({"items": [{**ITEMS[0], "checked_by": "verification_run"}, ITEMS[1]]})
    assert mark_covered(chosen, ["gate passes"]) == chosen, "a list triage or a person marked is theirs"
    plain = parse_done_when({"items": ITEMS})
    assert mark_covered(plain, []) == plain


def test_while_the_runs_are_on_a_marked_item_is_pending_not_unmet() -> None:
    listed = mark_covered(parse_done_when({"items": ITEMS}), ["gate passes"])
    output = '{"done_when": [{"id": "d1", "met": true, "evidence": "t"}, {"id": "d3", "met": true, "evidence": "c"}]}'
    on = check_report(listed, output, verified=True)
    assert on["unmet"] == [] and on["pending_verification"] == ["d2"], on
    off = check_report(listed, output, verified=False)
    assert off["unmet"] == ["d2"] and "pending_verification" not in off, "with the runs off it is the developer's"
    terms = contract(listed, retries=1, on_unmet="pause", verified=True)
    assert "[d2] The Gate passes. (shown by: ci, scripts/gate.sh) [checked by embry0's verification run" in terms


@pytest.mark.parametrize(("passed", "unmet"), [(True, []), (False, ["d2"])])
def test_the_run_s_verdict_decides_the_pending_items(passed: bool, unmet: list[str]) -> None:
    listed = mark_covered(parse_done_when({"items": ITEMS}), ["gate passes"])
    output = '{"done_when": [{"id": "d1", "met": true, "evidence": "t"}, {"id": "d3", "met": true, "evidence": "c"}]}'
    reported = {**(listed or {}), "report": check_report(listed, output, verified=True)}
    decided = apply_verdict(reported, passed=passed, evidence="verification run vr_x passed on abc")
    assert decided is not None
    report = decided["report"]
    assert report["unmet"] == unmet and "pending_verification" not in report, report
    entry = next(e for e in report["items"] if e["id"] == "d2")
    assert entry["met"] is passed and entry["evidence"] == "verification run vr_x passed on abc", entry


def test_a_clause_is_split_at_and_or_or_in_any_case() -> None:
    listed = mark_covered(
        parse_done_when({"items": [{"done": "The parser is fixed And the docs build", "shown_by": "x"}]}),
        ["the docs build"],
    )
    assert (listed or {})["items"][0].get("checked_by") == "verification_run", listed
