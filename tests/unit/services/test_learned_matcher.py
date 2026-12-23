"""Which templates a line may have had under what its stack decided of its correlation-id tokens (#931):
``log_signatures.learned_matcher``, and the tokens a store keeps rows by (``learned_tokens``)."""

from __future__ import annotations

import itertools

import pytest

from embry0.services import log_signatures
from embry0.services.log_signatures import (
    CUT_MARK,
    NAME,
    TEMPLATE_MAX_CHARS,
    VARIABLE,
    LearnedIds,
    normalize_line,
    read_line,
    with_learned,
)

LINE = "ERROR job=inst-lq3k9z2a-x81fp0ce req=req-a81fx0ce-9z2alq3k failed"
TWIN = "ERROR job=inst-bnmcxzlk-trwplkjh req=req-a81fx0ce-9z2alq3k failed"
READING = read_line(LINE)
FRAME = READING.frame
JOB, REQ = (place for _, place, _ in READING.observations())


def _under(line: str, decided: dict[int, str]) -> str:
    return normalize_line(line, with_learned((), LearnedIds({FRAME: decided}))) if decided else read_line(line).shape


def _matches(line: str, decided: dict[str, dict[int, str]]) -> object:
    matcher = getattr(log_signatures, "learned_matcher", None)
    assert matcher is not None, "nothing tells which templates a line had under its stack's decisions"
    return matcher(line, (), decided)


def _states(decided: dict[int, str]) -> list[dict[int, str]]:
    """Every state the places may have passed: none, a name, and an id where decided an id now."""
    places = sorted(decided)
    options = [[None, NAME] if decided[place] == NAME else [None, NAME, VARIABLE] for place in places]
    return [
        {place: state for place, state in zip(places, combo, strict=True) if state is not None}
        for combo in itertools.product(*options)
    ]


@pytest.mark.parametrize(
    "decided",
    [{JOB: NAME}, {JOB: VARIABLE}, {JOB: NAME, REQ: VARIABLE}, {JOB: VARIABLE, REQ: VARIABLE}],
    ids=["a-name", "an-id", "a-name-and-an-id", "two-ids"],
)
def test_every_template_a_line_passed_is_its_own_and_its_twin_s_never(decided: dict[int, str]) -> None:
    """A decision moves only from none to a name to an id: each state the places passed is the line's, and a twin a
    name keeps apart, which shares its shape, is not (unless every place it differs in is written an id there)."""
    matches = _matches(LINE, {FRAME: decided})
    for state in _states(decided):
        template = _under(LINE, state)
        assert matches(template), f"the line under {state} ({template}) was not read as its own"  # type: ignore[operator]
        twin = _under(TWIN, state)
        if twin != template:
            assert not matches(twin), f"a twin under {state} ({twin}) was read as the line's"  # type: ignore[operator]


def test_a_place_decided_a_name_was_never_written_an_id_unless_its_shape_writes_it_so() -> None:
    """``tenant-acme-invoices`` is kept whole by its shape: decided a name, it was never ``tenant-<id>``."""
    line = "ERROR job=inst-lq3k9z2a-x81fp0ce tenant=acme-invoices-2026q4 failed"
    reading = read_line(line)
    job, tenant = (place for _, place, _ in reading.observations())
    matches = log_signatures.learned_matcher(line, (), {reading.frame: {job: NAME, tenant: NAME}})
    written = normalize_line(line, with_learned((), LearnedIds({reading.frame: {tenant: VARIABLE}})))
    assert reading.shape != written, "the fixture: the tenant's shape writes it whole"
    assert not matches(written), f"a name its shape keeps whole was read as once written an id: {written}"


def test_nothing_decided_reads_the_shape_rule_s_template_only() -> None:
    matches = _matches(LINE, {"another-frame": {JOB: NAME}})
    assert matches(READING.shape)  # type: ignore[operator]
    assert not matches(_under(LINE, {JOB: NAME}))  # type: ignore[operator]


@pytest.mark.parametrize("pad", [262, 270, 290, 300])
def test_a_cut_template_is_read_by_what_its_cut_leaves(pad: int) -> None:
    """A long line's templates are cut at 320 characters, in or past its decided tokens: each state's template is
    still the line's, however the cut falls."""
    line = "ERROR " + "w" * pad + " job=inst-lq3k9z2a-x81fp0ce req=req-a81fx0ce-9z2alq3k failed"
    reading = read_line(line)
    job, req = (place for _, place, _ in reading.observations())
    decided = {job: VARIABLE, req: NAME}
    matches = log_signatures.learned_matcher(line, (), {reading.frame: decided})
    templates = []
    for state in _states(decided):
        template = (
            normalize_line(line, with_learned((), LearnedIds({reading.frame: state}))) if state else reading.shape
        )
        templates.append(template)
        assert matches(template), f"a cut template of the line under {state} was not read as its own: {template[-60:]}"
    assert any(each.endswith(CUT_MARK) for each in templates), "the fixture: no template was cut"


def test_the_tokens_a_store_keeps_rows_by() -> None:
    """Every template of the line holds, for each decided place, its token whole or its ``<name>-<id>``."""
    decided = {FRAME: {JOB: VARIABLE, REQ: NAME}}
    tokens = log_signatures.learned_tokens([LINE], (), decided)
    assert tokens == [("inst-lq3k9z2a-x81fp0ce", "inst-<id>"), ("req-a81fx0ce-9z2alq3k", "req-<id>")], tokens
    for state in _states(decided[FRAME]):
        template = _under(LINE, state)
        assert all(whole in template or written in template for whole, written in tokens), (state, template)


def test_no_tokens_where_a_template_may_be_cut_or_the_texts_are_of_two_frames() -> None:
    """A place past the cut is in no template, and two frames' tokens say nothing of each other: every row is read."""
    long = "ERROR " + "w" * TEMPLATE_MAX_CHARS + " job=inst-lq3k9z2a-x81fp0ce failed"
    reading = read_line(long)
    assert log_signatures.learned_tokens([long], (), {reading.frame: {0: NAME}}) is None
    other = "WARN cache job=inst-lq3k9z2a-x81fp0ce stale"
    decided = {FRAME: {JOB: NAME}, read_line(other).frame: {0: NAME}}
    assert log_signatures.learned_tokens([LINE, other], (), decided) is None


def test_a_place_the_texts_read_otherwise_is_left_out_of_the_tokens() -> None:
    """A case's rows may keep samples of two values of a place (a moved case's earlier id): a row needs to hold
    neither's token there, or the other value's rows would go unread."""
    decided = {FRAME: {JOB: NAME, REQ: VARIABLE}}
    tokens = log_signatures.learned_tokens([LINE, TWIN], (), decided)
    assert tokens == [("req-a81fx0ce-9z2alq3k", "req-<id>")], f"the tokens two values agree on: {tokens}"
