"""Ids learned from how parts vary between otherwise identical lines (#832): the pure half.

The correlation-id rule judged each ``<name>-<part>-<part>`` token by its
characters, and got some wrong both ways: about one base-36 clock-and-random id
in twenty-five, and two in five random parts beside a word, read as names; twin
names such as ``node-c5xlarge-useast1a`` and ``node-m5xlarge-uswest2b`` read as
one id. A stack now learns, per frame (a line with its correlation-id tokens
left out) and place, whether a token's values vary. These tests hold the frame,
the observations and the rendering; the store and the watcher are in
``tests/unit/services/healing/test_learned_ids_db.py``.
"""

from __future__ import annotations

import random
import string
from typing import Any

import pytest

from embry0.services import log_signatures
from embry0.services.log_signatures import compile_masks, normalize_line
from tests.fixtures.cpu_cost import cost, same

B36 = string.ascii_lowercase + string.digits


def _api() -> Any:
    for name in ("LearnedIds", "with_learned", "observe", "frame_id"):
        assert hasattr(log_signatures, name), f"log_signatures has no {name}: nothing is learned of a stack's ids"
    return log_signatures


def _learned(decisions: dict[str, dict[int, str]], masks: Any = ()) -> Any:
    api = _api()
    return api.with_learned(masks, api.LearnedIds(decisions))


def _rid(rng: random.Random, n: int = 8) -> str:
    return "".join(rng.choices(B36, k=n))


def _token(rng: random.Random) -> str:
    roll = rng.random()
    if roll < 0.3:
        return f"[checkout-{_rid(rng)}-{_rid(rng)}]"
    if roll < 0.4:
        return rng.choice(["node-c5xlarge-useast1a", "pool-pg15primary-pg15replica", "hls-h264main-aac128k"])
    if roll < 0.5:
        return f"payment-intent-{_rid(rng)}"
    if roll < 0.55:
        return "rec-<id>"
    if roll < 0.6:
        return f"trace-{''.join(rng.choices('0123456789abcdef', k=16))}-{_rid(rng)}"
    return rng.choice(["ERROR", "failed", "[main]", "c.e.Foo", ":", "user=12", "x", '"orders-created-events1"'])


def _lines(seed: int, count: int) -> list[str]:
    rng = random.Random(seed)
    return [" ".join(_token(rng) for _ in range(rng.randint(1, 12))) for _ in range(count)]


# ---- nothing learned changes nothing ---------------------------------------------------


def test_with_no_decisions_every_template_is_today_s() -> None:
    """Empty at first: a stack whose memory holds nothing makes the templates it made before, line for line."""
    empty = _learned({})
    for line in _lines(832, 5000):
        assert normalize_line(line, empty) == normalize_line(line), repr(line)


def test_decisions_for_another_frame_change_nothing() -> None:
    other = _learned({"0123456789abcdef": {0: "variable", 1: "variable", 2: "name"}})
    for line in _lines(833, 2000):
        assert normalize_line(line, other) == normalize_line(line), repr(line)


# ---- the frame ----------------------------------------------------------------------


def test_a_raw_line_and_its_template_have_one_frame() -> None:
    """Whether its tokens were masked or not: a template stored before a decision maps to its line's frame."""
    api = _api()
    for line in _lines(834, 5000):
        template = normalize_line(line)
        if template.endswith("…"):
            continue
        assert api.frame_id(line) == api.frame_id(template), (line, template)


def test_clustering_makes_the_templates_normalize_line_makes() -> None:
    """Clustering reads each line once for its template and its frame: the template is the one normalize_line makes,
    with the stack's decisions and without, spaces and tabs included."""
    api = _api()
    lines = [line.replace(" ", space) for line, space in zip(_lines(836, 400), ["  ", "\t", " "] * 200)]
    decisions: dict[str, dict[int, str]] = {}
    for line in lines[:200]:
        for frame, place, _ in api.observe(line):
            decisions.setdefault(frame, {})[place] = "name" if place % 2 else "variable"
    for masks in ((), _learned(decisions)):
        made = {cluster.template for cluster in log_signatures.cluster_entries(lines, masks=masks)}
        assert made == {normalize_line(line, masks) for line in lines}, "clustering made other templates"


def test_lines_that_differ_only_in_their_tokens_share_a_frame() -> None:
    api = _api()
    rng = random.Random(1)
    frames = {api.frame_id(f"WARN [checkout-{_rid(rng)}-{_rid(rng)}] stock lookup failed") for _ in range(50)}
    assert len(frames) == 1, f"one message gave {len(frames)} frames"
    assert api.frame_id("WARN [checkout-a1b2c3d4-e5f6g7h8] stock lookup refused") not in frames


def test_lines_that_share_a_template_under_the_shape_rule_share_a_frame() -> None:
    """The first review's band: two spellings of one error that part a few characters past the template's cut. They
    are one template on main, so they must be one frame, and one decision judges both: a frame cut at its own length
    read further into the line than the template, and the two got two frames."""
    api = _api()
    head = '{"level":50,"msg":"worker stalled","worker":"inst-lq3k9z2a-x81fp0ce","detail":"' + "w" * 252
    alpha, omega = head + ' alpha tail"}', head + ' omega tail"}'
    assert normalize_line(alpha) == normalize_line(omega), "the fixture: one template on main"
    assert api.frame_id(alpha) == api.frame_id(omega), "two spellings that share a template got two frames"
    assert api.frame_id(head + ' alpha tail more and more"}') == api.frame_id(alpha)


def test_values_of_different_names_are_different_values() -> None:
    """A place's values hash its token's name with its parts, so tokens of two names never count as one value."""
    api = _api()
    [(frame, place, orders)] = api.observe("refused orders-x7k2p9q1-m3n8b2v4 at the gateway")
    [(other_frame, other_place, billing)] = api.observe("refused billing-x7k2p9q1-m3n8b2v4 at the gateway")
    assert (frame, place) == (other_frame, other_place), "the fixture: one frame and place"
    assert orders != billing, "two names with the same parts were one value"


def test_observations_name_each_raw_token_s_place_and_never_its_value() -> None:
    api = _api()
    line = "ERROR [checkout-lq3k9z2a-x81fp0ce] node-c5xlarge-useast1a then rec-<id> failed"
    seen = api.observe(line)
    assert [place for _, place, _ in seen] == [0, 1], f"places of the raw tokens (a written one counts a place): {seen}"
    assert len({frame for frame, _, _ in seen}) == 1
    assert all(len(value) == 12 and value not in line for _, _, value in seen), seen


def test_observations_use_the_stack_s_masks() -> None:
    """A stack's mask runs first; a token it folds is no correlation id of the line's."""
    api = _api()
    masks = compile_masks([{"pattern": r"\bnode-[a-z0-9]+-[a-z0-9]+\b", "replacement": "<node>"}])
    assert len(api.observe("node-c5xlarge-useast1a failed")) == 1
    assert api.observe("node-c5xlarge-useast1a failed", masks) == []


# ---- decisions ---------------------------------------------------------------------------


def test_a_part_decided_variable_is_masked_whatever_its_shape() -> None:
    """``payment-intent-<random>`` reads as a name two times in five by its shape."""
    api = _api()
    line = "declined payment-intent-abc7defo for the order"
    assert normalize_line(line) == line, "the fixture: this id escapes the shape rule"
    [(frame, place, _)] = api.observe(line)
    assert normalize_line(line, _learned({frame: {place: "variable"}})) == "declined payment-<id> for the order"


def test_a_part_decided_a_name_is_kept_whatever_its_shape() -> None:
    """A twin name the shape rule folds."""
    api = _api()
    line = "disk full on node-c5xlarge-useast1a"
    assert normalize_line(line) == "disk full on node-<id>", "the fixture: the shape rule folds this name"
    [(frame, place, _)] = api.observe(line)
    assert normalize_line(line, _learned({frame: {place: "name"}})) == line


def test_a_decision_judges_only_its_own_place() -> None:
    api = _api()
    line = "[checkout-lq3k9z2a-x81fp0ce] disk full on node-c5xlarge-useast1a"
    frame = api.observe(line)[0][0]
    assert normalize_line(line, _learned({frame: {1: "name"}})) == "[checkout-<id>] disk full on node-c5xlarge-useast1a"


def test_a_written_token_takes_its_place_before_a_raw_one() -> None:
    """Places count every token of the frame, written or raw, in rendering as in observing: a decision about the
    raw token after a written one judges that token."""
    api = _api()
    line = "rec-<id> then declined payment-intent-w02707bq"
    [(frame, place, _)] = api.observe(line)
    assert place == 1, f"the raw token after a written one is at place {place}"
    assert normalize_line(line, _learned({frame: {1: "variable"}})) == "rec-<id> then declined payment-<id>"


def test_a_token_already_written_stays_written() -> None:
    """A template stored with ``<name>-<id>`` cannot be unmasked: its value is gone (the case's raw line, #835,
    reads a name decision instead)."""
    api = _api()
    line = "disk full on node-<id>"
    frame = api.frame_id("disk full on node-c5xlarge-useast1a")
    assert api.frame_id(line) == frame
    assert normalize_line(line, _learned({frame: {0: "name"}})) == line


def test_learned_masks_still_mask() -> None:
    masks = compile_masks([{"pattern": r"\brec_[a-z0-9]{8}\b", "replacement": "<record>"}])
    carried = _learned({}, masks)
    assert normalize_line("refused rec_k3v8q2m7", carried) == "refused <record>"
    assert log_signatures.learned_of(masks) is None and log_signatures.learned_of(carried) is not None


# ---- cost ------------------------------------------------------------------------------------

#: As tests/unit/services/test_log_signatures_linear.py bounds each rule: passes of ``re`` over the same characters.
RULES_COST = 50.0


@pytest.mark.parametrize(
    "line",
    [
        "a-" * 100_000,  # one token start, then hyphens that each could begin a part
        " a-a1b2c3d-a1b2c3d" * 11_000,  # a candidate at every token start
        " a-<id>" * 28_000,  # written tokens at every token start
        "a-a1b2c3d-" * 20_000,  # parts that each could be an id's, in one token
    ],
)
@pytest.mark.parametrize("decision", ["variable", "name"])
def test_learned_decisions_are_applied_in_time_linear_in_the_line(line: str, decision: str) -> None:
    """Reading a line and rendering it with its own frame decided, as production does (``LineReading``): the frame
    and the rendering each try the correlation-id pattern only where a token starts, so linear in the line however it
    is built (the rule they replace is bounded the same way)."""
    api = _api()
    reading_of = getattr(log_signatures, "LineReading", None)
    assert reading_of is not None, "a line is not read once for its learned template"
    frame = reading_of.of(line).frame
    learned = api.LearnedIds({frame: dict.fromkeys(range(64), decision)})
    measured = cost(same(lambda: reading_of.of(line).template(learned)), [line])
    assert measured < RULES_COST, (
        f"rendering a line with its own frame decided ({decision}) cost {measured:.1f} passes of re over "
        f"{len(line):,} characters"
    )


# ---- never healed while the line goes on -----------------------------------------------------------

#: A decision only moves forward: none, then a name or an id; a name, then an id.
_FORWARD = {None: [None, "name", "variable"], "name": ["name", "variable"], "variable": ["variable"]}


def test_a_line_that_goes_on_as_decisions_move_forward_is_never_healed() -> None:
    """Over generated lines with a correlation-id token: a case opens with its token undecided, a name or an id; the
    stack's decision then moves forward; and the line goes on, with the same value, or with another where the token
    is now an id. Read as the sweep reads it (the templates the case holds, its raw line today, settled or not), the
    case is never healed."""
    from tests.unit.services.healing.test_case_line_today import _verdict

    api = _api()
    rng = random.Random(8320)
    prefixes = ["WARN [main] c.e.Payments : declined", "ERROR c.e.Orders : lookup failed for", "disk full on"]
    names = ["payment", "node", "checkout"]
    healed_never, not_healed = 0, 0
    for _ in range(3000):
        prefix, name = rng.choice(prefixes), rng.choice(names)
        line = f"{prefix} {name}-{_rid(rng)}-{_rid(rng)} now"
        [(frame, place, _)] = api.observe(line)
        opened = rng.choice([None, "name", "variable"])
        later = rng.choice(_FORWARD[opened])
        before = _learned({frame: {place: opened}} if opened else {})
        after = _learned({frame: {place: later}} if later else {})
        stored = normalize_line(line, before)
        firing = line if later != "variable" else f"{prefix} {name}-{_rid(rng)}-{_rid(rng)} now"
        verdict = _verdict(stored, [line], firing, after)
        assert verdict != "healed", f"{opened} -> {later}: a line that goes on read healed: {stored!r} -> {firing!r}"
        healed_never += 1
        not_healed += verdict == "not_healed"
    assert not_healed > 1500, f"the generator found the firing line only {not_healed} times"


@pytest.mark.parametrize("decision", ["variable", "name", None], ids=["variable", "name", "undecided"])
def test_the_sweep_asks_for_main_s_templates_of_a_case_only_where_a_name_is_decided(decision: str | None) -> None:
    """The sweep asks for the lines main would file under a case (by the shape rule's templates of its samples and
    its templates, and of every line its ids held) only where its frame has a place decided a name. A variable decision only folds lines main keeps
    apart, so every line main files under a case is already on its own template: asking would cost a key a case on
    every pass and change no verdict."""
    from embry0.services.healing.confirm_sweep import _main_shapes

    api = _api()
    line = "disk full on node-c5xlarge-useast1a"
    [(frame, place, _)] = api.observe(line)
    masks = _learned({frame: {place: decision}} if decision else {})
    template = normalize_line(line, masks)
    asked = _main_shapes({"signature_id": "case"}, {"case": [line]}, [template], ["earlier"], masks)
    if decision == "name":
        assert asked == ([api.signature_id(normalize_line(line))], ["case", "earlier"]), (
            f"a case whose frame has a name decided did not ask for the lines main files under it: {asked}"
        )
    else:
        assert asked == ([], []), f"a case with no name decided in its frame asked for main's templates: {asked}"


def test_a_cluster_keeps_each_of_main_s_templates_at_its_latest_line() -> None:
    """Where the stack's decisions give lines another template than the shape rule alone does, the cluster keeps
    each of the shape rule's templates of its lines, at the latest of them (whatever their order; None when none had a
    time); where they give the shape rule's own, none."""
    from datetime import UTC, datetime, timedelta

    from embry0.services.log_signatures import LogEntry, cluster_entries, signature_id

    api = _api()
    line = '{{"level":50,"msg":"tenant sync failed","worker":"tls-qwrtzp-hjkdfx","tenant":"ten-{t}-primary"}}'
    lines = [line.format(t=t) for t in ("orders", "billing", "orders", "orders", "search")]
    [(frame, worker, _), (_, tenant, _)] = api.observe(lines[0])
    masks = _learned({frame: {worker: "name", tenant: "variable"}})
    at = datetime(2026, 12, 1, tzinfo=UTC)
    times = [
        at + timedelta(minutes=5),
        at + timedelta(minutes=3),
        at + timedelta(minutes=9),
        at + timedelta(minutes=7),
        None,
    ]
    [cluster] = cluster_entries(
        [LogEntry(line=each, timestamp=t) for each, t in zip(lines, times, strict=True)], masks=masks
    )
    shape = {each: signature_id(normalize_line(each)) for each in lines}
    assert cluster.shapes == {shape[lines[0]]: times[2], shape[lines[1]]: times[1], shape[lines[4]]: None}, (
        f"the cluster did not keep each of main's templates at its latest line: {cluster.shapes}"
    )
    [plain] = cluster_entries([LogEntry(line=lines[0], timestamp=at)])
    assert plain.shapes == {}, f"a cluster on main's own template kept it again: {plain.shapes}"
