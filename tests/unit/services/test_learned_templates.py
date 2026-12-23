"""Every template a line may have had under what its stack decided of its correlation-id tokens (#931):
``log_signatures.learned_templates``."""

from __future__ import annotations

import pytest

from embry0.services import log_signatures
from embry0.services.log_signatures import NAME, VARIABLE, LearnedIds, normalize_line, read_line, with_learned

LINE = "ERROR job=inst-lq3k9z2a-x81fp0ce req=req-a81fx0ce-9z2alq3k failed"
READING = read_line(LINE)
FRAME = READING.frame
JOB, REQ = (place for _, place, _ in READING.observations())


def _under(decided: dict[int, str]) -> str:
    return normalize_line(LINE, with_learned((), LearnedIds({FRAME: decided})))


def _templates(decided: dict[str, dict[int, str]]) -> list[str]:
    found = getattr(log_signatures, "learned_templates", None)
    assert found is not None, "nothing reads the templates a line had under its stack's decisions"
    return list(found(LINE, (), decided))


@pytest.mark.parametrize(
    ("decided", "expected"),
    [
        ({}, [{}]),
        ({"another-frame": {JOB: NAME}}, [{}]),
        ({FRAME: {JOB: NAME}}, [{}, {JOB: NAME}]),
        ({FRAME: {JOB: VARIABLE}}, [{}, {JOB: NAME}, {JOB: VARIABLE}]),
        (
            {FRAME: {JOB: NAME, REQ: VARIABLE}},
            [{}, {REQ: NAME}, {REQ: VARIABLE}, {JOB: NAME}, {JOB: NAME, REQ: NAME}, {JOB: NAME, REQ: VARIABLE}],
        ),
    ],
    ids=["nothing-decided", "another-frame", "a-name", "an-id", "a-name-and-an-id"],
)
def test_a_line_s_templates_are_each_decided_place_at_each_state_it_passed(
    decided: dict[str, dict[int, str]], expected: list[dict[int, str]]
) -> None:
    """A decision moves only from none to a name to an id, so a place decided a name was judged by its shape before,
    and one decided an id was a name before that, or not. The shape rule's template comes first."""
    want = list(dict.fromkeys(_under(each) if each else READING.shape for each in expected))
    got = _templates(decided)
    assert got[0] == READING.shape, f"the shape rule's template is not first: {got}"
    assert sorted(got) == sorted(want), f"the line's templates under {decided}: {got}, not {want}"


def test_a_frame_with_more_decided_places_than_are_read_has_its_two_ends(monkeypatch: pytest.MonkeyPatch) -> None:
    """Past ``LEARNED_PLACES_READ_MAX`` decided places, the line under no decision and under every one as now."""
    monkeypatch.setattr(log_signatures, "LEARNED_PLACES_READ_MAX", 1)
    decided = {FRAME: {JOB: NAME, REQ: NAME}}
    assert _templates(decided) == [READING.shape, _under({JOB: NAME, REQ: NAME})]
