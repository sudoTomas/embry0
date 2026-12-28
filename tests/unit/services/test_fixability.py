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


@pytest.mark.parametrize("label", ["code", None])
def test_a_code_or_unlabelled_case_is_proposed_as_before(label: str | None) -> None:
    before = case_proposal(_case()).to_dict()
    assert case_proposal(_case(fixability=label, action_needed=None)).to_dict() == before
