"""What would fix a watcher finding (#957): how the label is read, and where a person sees it."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from embry0.services.proposals import case_proposal
from embry0.services.watcher import _ANALYSIS_TASK_TEMPLATE, parse_verdict

ACTION = "Grant the service account the reader role on the bucket"


def _deliverable(*head: str, before: str = "", body: str = "## Evidence\nboom x40") -> str:
    lines = "\n".join(("TITLE: Uploads are refused", "SEVERITY: high", *head))
    return f"{before}{lines}\nBODY:\n{body}"


def _read(text: str) -> tuple[str | None, str | None]:
    proposal = parse_verdict(text)["proposal"]
    assert proposal is not None, "an unreadable label never costs the finding"
    return proposal.get("fixability"), proposal.get("action_needed")


@pytest.mark.parametrize("label", ["configuration", "access", "external"])
def test_a_label_and_its_action_are_read(label: str) -> None:
    assert _read(_deliverable(f"FIXABILITY: {label}", f"ACTION_NEEDED: {ACTION}")) == (label, ACTION)


def test_code_carries_no_action() -> None:
    assert _read(_deliverable("FIXABILITY: code", f"ACTION_NEEDED: {ACTION}")) == ("code", None)


@pytest.mark.parametrize(
    "text",
    [
        _deliverable(),
        _deliverable("FIXABILITY:"),
        _deliverable("FIXABILITY: maybe"),
        _deliverable("FIXABILITY: Code"),
        _deliverable("FIXABILITY: code, I think"),
        _deliverable("FIXABILITY: <code|configuration|access|external>"),
        _deliverable("> FIXABILITY: code"),
        _deliverable("RATIONALE: the log says FIXABILITY: code"),
        # Outside the proposal's own block: narration before it, or its body.
        _deliverable(before="The log line reads:\nFIXABILITY: code\n\n"),
        _deliverable(body="## Evidence\nFIXABILITY: code"),
        # Two, whichever way they agree: which one is the analysis's own cannot be told.
        _deliverable("FIXABILITY: code", "FIXABILITY: access"),
        _deliverable("FIXABILITY: code", "FIXABILITY: code"),
        _deliverable("FIXABILITY: code", body="## Evidence\n[api] fixability=code"),
        # A log line that carries a whole proposal, quoted before the real one.
        _deliverable("FIXABILITY: code") + "\n\n" + _deliverable("FIXABILITY: access"),
        # The old JSON shape never had the line.
        '{"title": "Uploads are refused", "body": "evidence", "severity": "high", "fixability": "code"}',
    ],
)
def test_anything_but_one_clear_line_is_no_label(text: str) -> None:
    label, _ = _read(text)
    assert label is None, f"read as {label!r}"


@pytest.mark.parametrize("said", ["none", "N/A", "None.", "-", "<unless code: one line>"])
def test_a_placeholder_is_no_action(said: str) -> None:
    assert _read(_deliverable("FIXABILITY: access", f"ACTION_NEEDED: {said}")) == ("access", None)


REAL = "TITLE: Pulls are refused\nSEVERITY: high\n{label}\nBODY:\n## Evidence\nboom x40"


@pytest.mark.parametrize(
    "line",
    [
        "SEVERITY: high",
        "FIXABILITY - access",
        "FIXABILITY access",
        "FIXABILITY\uff1a access",
        "FIXABILITY (who can fix): access",
        "FIX\u200bABILITY: access",
        "F\u0406XABILITY: access",
        "FI\u03a7ABILITY: access",
        "FIXABIL\u0131TY: access",
        "FI\u1e8aABILITY: access",
        "FI\u16b7ABILITY: access",
        "FIXAB1L1TY: access",
        "FIX\u3164ABILITY: access",
        "**Fix-ability**: access",
    ],
)
def test_a_quoted_block_never_lends_its_label(line: str) -> None:
    """A log line may carry a whole proposal head, quoted before the analysis's own."""
    quoted = "The log line reads:\nTITLE: Retry\nSEVERITY: high\nFIXABILITY: code\n\n"
    label, _ = _read(quoted + REAL.format(label=line))
    assert label is None, f"the quoted label was taken: {label!r}"
    # The second mention alone is enough, with one TITLE and one BODY line.
    if line != "SEVERITY: high":
        label, _ = _read(_deliverable("FIXABILITY: code", line))
        assert label is None, f"two labels, one taken: {label!r}"


@pytest.mark.parametrize(
    "other",
    [
        "TITLE: Another",
        "TITLE - Another",
        "**Title:** Another",
        "> title: Another",
        "TITLE\uff1a Another",
        "\uff34\uff29\uff34\uff2c\uff25: Another",
        "TI\u200bTLE: Another",
        "done.TITLE: Another",
        "BODY: inline",
        "BODY",
        "### Body:",
        "NO_ISSUE",
        "Verdict: NO_ISSUE",
        '{"title": "Another", "body": "evidence"}',
    ],
)
def test_a_second_proposal_or_verdict_means_no_label(other: str) -> None:
    for text in (
        _deliverable("FIXABILITY: code", body=f"## Evidence\n{other}"),
        _deliverable("FIXABILITY: code", before=f"{other}\n\n") if "BODY" not in other else "",
    ):
        if text and (proposal := parse_verdict(text)["proposal"]) is not None:
            assert proposal.get("fixability") is None, text


def test_an_output_that_may_have_lost_its_start_has_no_label() -> None:
    from embry0.agents.output_text import MAX_OUTPUT_CHARS, tail_on_line_boundary

    quoted = _deliverable("FIXABILITY: code", body="## Evidence\n")
    # The latest line start the cut may move to: the shortest output a cut one can be.
    fifth = MAX_OUTPUT_CHARS // 5
    rest = quoted + "x" * (MAX_OUTPUT_CHARS - fifth - len(quoted))
    whole = REAL.format(label="FIXABILITY: access") + "y" * (fifth + 500) + "\n" + rest
    cut = tail_on_line_boundary(whole)
    assert cut == rest and len(cut) == MAX_OUTPUT_CHARS - fifth, "the shortest cut output"
    assert _read(cut)[0] is None, "the quoted block of a cut output lent its label"
    assert _read(cut[:-499])[0] is None, "and so did one stripped of the blanks at its ends"
    assert _read(cut[:7_000])[0] == "code", "the length the analysis is asked to stay under is whole"


def test_other_scripts_in_the_evidence_do_not_cost_the_label() -> None:
    body = "## Evidence\n" + "\u041e\u0448\u0438\u0431\u043a\u0430 \u0441\u0435\u0442\u0438 " * 20 + "\u63a5\u7d9a" * 60
    assert _read(_deliverable("FIXABILITY: code", body=body))[0] == "code"


def test_two_action_lines_are_none() -> None:
    lines = ("FIXABILITY: access", f"ACTION_NEEDED: {ACTION}", "ACTION_NEEDED: Run this instead")
    assert _read(_deliverable(*lines)) == ("access", None)


@pytest.mark.parametrize("before", range(455, 501, 5))
def test_the_action_is_bounded_after_it_is_cleaned(before: int) -> None:
    token = "ghp_" + "a1B2" * 9
    _, action = _read(_deliverable("FIXABILITY: access", f"ACTION_NEEDED: {('word ' * 100)[: before - 1]} {token}"))
    assert action is not None and len(action) <= 500
    assert "ghp_" not in action and "a1B2" not in action, action[-60:]


def test_an_action_without_a_label_is_kept_for_the_person() -> None:
    assert _read(_deliverable(f"ACTION_NEEDED: {ACTION}")) == (None, ACTION)


def test_a_secret_the_action_quotes_is_redacted() -> None:
    token = "ghp_" + "a1B2" * 9
    _, action = _read(_deliverable("FIXABILITY: access", f"ACTION_NEEDED: Replace the token {token}"))
    assert action is not None and action.startswith("Replace the token") and token not in action


def test_only_code_is_eligible() -> None:
    from embry0.services import fixability

    assert fixability.not_eligible("code") is None
    for label in ("configuration", "access", "external"):
        assert "not a code change" in str(fixability.not_eligible(label))
    for label in (None, "", "Code", "maybe"):
        assert fixability.not_eligible(label) == "not labelled as fixable by a code change"


def test_the_analysis_is_asked_for_the_label_before_its_body() -> None:
    from embry0.services import fixability

    contract = _ANALYSIS_TASK_TEMPLATE.split("ANALYSIS DELIVERABLE CONTRACT")[1]
    assert "{fixability_guide}" in _ANALYSIS_TASK_TEMPLATE
    assert contract.index("TITLE:") < contract.index("{fixability_lines}") < contract.index("\nBODY:")
    for label in fixability.NEEDS:
        assert f"- {label}:" in fixability.GUIDE and label in fixability.CONTRACT_LINES


def _case(**over: object) -> dict[str, object]:
    now = datetime(2026, 12, 1, tzinfo=UTC)
    return {
        "id": "hc-1",
        "repo": "acme/widgets",
        "title": "Uploads are refused",
        "severity": "high",
        "occurrence_count": 40,
        "detected_at": now - timedelta(days=1),
        "created_at": now,
        **over,
    }


def test_an_owner_is_told_what_to_do_instead_of_a_fix() -> None:
    asked = case_proposal(_case(fixability="access", action_needed=ACTION)).to_dict()
    assert asked["details"].startswith("Needs access (a permission or a credential), not a code change.")
    assert ACTION in asked["details"] and asked["action_needed"] == ACTION
    assert asked["fixability"] == "access" and "not a code change" in asked["summary"]
    assert "expects no code change" in asked["action"]


def test_an_owner_reads_the_action_of_an_unlabelled_case() -> None:
    asked = case_proposal(_case(fixability=None, action_needed=ACTION)).to_dict()
    assert f"Action needed: {ACTION}" in asked["details"] and asked["action_needed"] == ACTION
    assert asked["action"] == case_proposal(_case()).to_dict()["action"], "code may still fix it"


@pytest.mark.parametrize(
    ("held", "later", "becomes"),
    [
        (("code", None), ("access", ACTION), ("access", ACTION)),
        (("code", None), (None, None), (None, None)),
        (("code", None), (None, ACTION), (None, ACTION)),
        (("code", None), ("code", None), ("code", None)),
        ((None, None), ("code", None), (None, None)),
        ((None, None), ("external", ACTION), ("external", ACTION)),
        (("access", ACTION), ("code", None), ("access", ACTION)),
        (("access", ACTION), (None, None), ("access", ACTION)),
        (("access", ACTION), ("access", None), ("access", ACTION)),
        (("access", ACTION), ("external", None), ("external", None)),
        ((None, ACTION), (None, None), (None, ACTION)),
    ],
)
def test_a_later_analysis_only_takes_code_away(held: tuple, later: tuple, becomes: tuple) -> None:
    from embry0.services.fixability import downgraded

    case = dict(zip(("fixability", "action_needed"), held, strict=True))
    after = {**case, **downgraded(case, *later)}
    assert (after["fixability"], after["action_needed"]) == becomes


@pytest.mark.parametrize("label", ["code", None])
def test_a_code_or_unlabelled_case_is_proposed_as_before(label: str | None) -> None:
    before = case_proposal(_case()).to_dict()
    assert case_proposal(_case(fixability=label, action_needed=None)).to_dict() == before
