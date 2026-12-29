"""Reading the line an analysis names, and the lines its log queries returned (#975): the pure half."""

from __future__ import annotations

import json

import pytest

from embry0.services.finding_line import CONTRACT_LINE, named_forms, queried_lines, redacted_pattern
from embry0.services.watcher import parse_verdict

LINE = "WARN CreditMeter : scoring paused: the provider answered 402, credits exhausted"
EVIDENCE = "## Evidence\n- it stopped at noon"


def _deliverable(*contract: str, body: str = EVIDENCE, before: str = "") -> str:
    return "\n".join((f"{before}TITLE: Scoring stops without credits", "SEVERITY: high", *contract, "BODY:", body))


def _named(text: str) -> str | None:
    proposal = parse_verdict(text)["proposal"]
    assert proposal is not None, "fixture: the message must hold a proposal"
    return proposal["log_line"]


@pytest.mark.parametrize(
    "written",
    [
        LINE,
        f"`{LINE}`",
        f"  {LINE}  ",
        f"2026-09-20T12:00:05.123456+00:00  svc-a  {LINE}",
        f"2026-09-20T12:00:05Z    {LINE}",
    ],
)
def test_the_named_line_is_read_as_the_log_has_it(written: str) -> None:
    assert _named(_deliverable(f"LOG_LINE: {written}")) == LINE


def test_a_named_line_is_redacted_like_the_rest_of_the_message() -> None:
    secret = "sk-" + "a1B2" * 8
    named = _named(_deliverable(f"LOG_LINE: call refused for {secret}"))
    assert named is not None and secret not in named


@pytest.mark.parametrize(
    "text",
    [
        pytest.param(_deliverable(), id="missing"),
        pytest.param(_deliverable("LOG_LINE:"), id="empty"),
        pytest.param(_deliverable("LOG_LINE: ``"), id="empty-span"),
        pytest.param(_deliverable("LOG_LINE: none."), id="none"),
        pytest.param(_deliverable(CONTRACT_LINE), id="the-contract-s-own-words"),
        pytest.param(_deliverable(f"LOG_LINE: {LINE}", "LOG_LINE: another line"), id="twice"),
        pytest.param(_deliverable(f"log_line: {LINE}"), id="another-case"),
        pytest.param(_deliverable(f"- LOG_LINE: {LINE}"), id="decorated"),
        pytest.param(_deliverable(body=f"{EVIDENCE}\nLOG_LINE: {LINE}"), id="in-the-body"),
        pytest.param(_deliverable(before=f"LOG_LINE: {LINE}\n"), id="before-the-title"),
        pytest.param(
            _deliverable(f"LOG_LINE: {LINE}", body=f"{EVIDENCE}\n- `svc said LOG_LINE: other`"), id="quoted-as-well"
        ),
        pytest.param(
            _deliverable(f"LOG_LINE: {LINE}", body=f"{EVIDENCE}\n- `svc said L\u041eG_LINE: other`"),
            id="lookalike-as-well",
        ),
        pytest.param(_deliverable(f"LOG_LINE: {LINE}", body=f"{EVIDENCE}\nBODY:\nmore"), id="two-bodies"),
        pytest.param(_deliverable(f"LOG_LINE: {LINE}", body=f"{EVIDENCE}\n{'x' * 9000}"), id="maybe-cut"),
        pytest.param(
            _deliverable(f"LOG_LINE: {LINE}", body=EVIDENCE + "\n" + json.dumps({"title": "t", "body": "b"})),
            id="a-second-proposal",
        ),
    ],
)
def test_anything_doubtful_names_no_line(text: str) -> None:
    assert _named(text) is None


def test_the_container_an_excerpt_adds_is_told_from_a_bracket_of_the_line_s_own() -> None:
    assert named_forms(LINE, {"svc"}) == (LINE,)
    assert named_forms(f"[svc] {LINE}", {"svc"}) == (LINE, f"[svc] {LINE}")
    assert named_forms(f"[4242] {LINE}", {"svc"}) == (f"[4242] {LINE}", LINE)


def test_the_lines_a_query_returned_are_its_rows() -> None:
    text = f"query={{x}} count=3 window=a..b\n2026-09-20T12:00:05.1+00:00  svc-a  {LINE}\n  at frame\n2026-09-20T12:00:06Z    bare\n"
    assert [(e.line, e.service) for e in queried_lines([(text, False)])] == [(LINE, "svc-a"), ("bare", None)]


def test_the_row_a_cut_result_ends_in_is_not_read() -> None:
    text = f"2026-09-20T12:00:05Z  svc  {LINE}\n2026-09-20T12:00:06Z  svc  half a li"
    assert [e.line for e in queried_lines([(text, True)])] == [LINE]


def test_the_pattern_of_a_redacted_template_matches_anything_only_where_it_was_redacted() -> None:
    assert redacted_pattern("50% of a_b for ***REDACTED*** done") == r"50\% of a\_b for % done"
    assert redacted_pattern("for ***REDACTED*** then cut…") == "for %"
