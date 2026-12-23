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
@pytest.mark.parametrize("with_its_rows", [False, True], ids=["the-line", "its-case-s-row"])
def test_every_template_a_line_passed_is_its_own_and_its_twin_s_never(
    decided: dict[int, str], with_its_rows: bool
) -> None:
    """A decision moves only from none to a name to an id: each state the places passed is the line's. A twin, which
    shares its shape and differs at the job, is another line, unless its case's row holds every job: its template,
    the job decided an id, writes it ``inst-<id>``, and its samples may be the twin's line. Then the twin is the line
    in every state it passed too."""
    folded = log_signatures.learned_folded([_under(LINE, decided)]) if with_its_rows else None
    matches = log_signatures.learned_matcher(LINE, (), {FRAME: decided}, folded)
    folds = with_its_rows and decided[JOB] == VARIABLE
    for state in _states(decided):
        template = _under(LINE, state)
        assert matches(template), f"the line under {state} ({template}) was not read as its own"  # type: ignore[operator]
        twin = _under(TWIN, state)
        if twin != template:
            assert matches(twin) is folds, (  # type: ignore[operator]
                f"a twin under {state} ({twin}) was {'not ' if folds else ''}read as the line's"
            )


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
    """Every template of the line holds, for each decided place, its token whole or its ``<name>-<id>``. A place its
    case's rows hold every value at may hold any value of its name, so it is left out."""
    decided = {FRAME: {JOB: VARIABLE, REQ: NAME}}
    tokens = log_signatures.learned_tokens([LINE], (), decided)
    assert tokens == [("inst-lq3k9z2a-x81fp0ce", "inst-<id>"), ("req-a81fx0ce-9z2alq3k", "req-<id>")], tokens
    folded = log_signatures.learned_folded([_under(LINE, decided[FRAME])])
    assert log_signatures.learned_tokens([LINE], (), decided, folded) == [("req-a81fx0ce-9z2alq3k", "req-<id>")]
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


@pytest.mark.parametrize(
    ("value", "visible"),
    [
        *(("inst-wqrtzpxc-vbnmlkjh", visible) for visible in (21, 14, 8, 3, 0)),
        # A part the rules before folded (``inst-<hex>-vbnmlkjh``, ``inst-<n>µs-vbnmlkjh``), cut past it or inside it.
        ("inst-deadbeef00ab-vbnmlkjh", 14),
        ("inst-deadbeef00ab-vbnmlkjh", 8),
        ("inst-30µs-vbnmlkjh", 13),
        ("inst-30µs-vbnmlkjh", 8),
    ],
)
def test_a_folded_place_is_read_through_the_cut_of_another_value_s_template(value: str, visible: int) -> None:
    """The case's row holds every worker (decided an id, written ``inst-<id>``, or cut before or inside it), and the
    line's earlier row may hold another worker, written whole, in a template cut inside its token (or just before
    it): the line's own, as far as the cut lets it be read; another name there is not."""

    def line(worker: str) -> str:
        return "ERROR " + "w" * (TEMPLATE_MAX_CHARS - 13 - visible) + " worker=" + worker + " failed"

    ours, theirs = line("inst-qwrtzpkd-hjkdfxvm"), line(value)
    reading = read_line(ours)
    [worker] = [place for _, place, _ in reading.observations()]
    their_row = normalize_line(theirs, with_learned((), LearnedIds({reading.frame: {worker: NAME}})))
    assert their_row.endswith(CUT_MARK), f"the fixture: not cut: {their_row[-40:]}"
    now = {reading.frame: {worker: VARIABLE}}
    folded = log_signatures.learned_folded([normalize_line(ours, with_learned((), LearnedIds(now)))])
    matches = log_signatures.learned_matcher(ours, (), now, folded)
    assert matches(their_row), f"another value's row cut {visible} characters into its token: {their_row[-30:]}"
    other_name = line("pool-wqrtzpxc-vbnmlkjh")
    if visible > 4:
        named = normalize_line(other_name, with_learned((), LearnedIds({reading.frame: {worker: NAME}})))
        assert not matches(named), f"another name's row was read: {named[-30:]}"


@pytest.mark.parametrize("pad", range(268, 291))
def test_a_twin_cut_inside_its_named_token_is_not_the_line_s(pad: int) -> None:
    """Where a template is cut inside a place decided a name, no token check reads that place: only writing the line
    and comparing tells a twin (another value there) from the line."""
    line = "ERROR " + "w" * pad + " req=req-a81fx0ce-9z2alq3k job=inst-qwrtzpkd-hjkdfxvm failed"
    twin = line.replace("inst-qwrtzpkd-hjkdfxvm", "inst-bnmcxzlk-trwplkjh")
    reading = read_line(line)
    req, job = (place for _, place, _ in reading.observations())
    applied = {req: VARIABLE, job: NAME}
    own = normalize_line(line, with_learned((), LearnedIds({reading.frame: applied})))
    other = normalize_line(twin, with_learned((), LearnedIds({reading.frame: applied})))
    if own == other or not own.endswith(CUT_MARK) or "inst-" not in own:
        pytest.skip(f"the cut does not fall inside the named token at pad {pad}")
    matches = log_signatures.learned_matcher(line, (), {reading.frame: applied})
    assert matches(own), f"the line's own cut template was not read: {own[-50:]}"
    assert not matches(other), f"a twin cut inside its named token was read as the line's: {other[-50:]} vs {own[-50:]}"


@pytest.mark.parametrize("pad", [221, 239, 254, 272])
def test_two_folded_places_read_past_the_earlier_row_s_cut(pad: int) -> None:
    """Two places decided an id: the line's earlier row writes both whole and is cut at or inside the later one,
    while its folded row (both ``<name>-<id>``, shorter) is cut later or not at all, and holds the samples of another
    job's and worker's line. The case's texts read the earlier row as the line's; another name there is not."""

    def line(job: str, worker: str) -> str:
        return '{"level":50,"msg":"export failed ' + "w" * pad + '","job":"' + job + '","worker":"' + worker + '"}'

    ours = line("job-qwrtzpkd-hjkdfxvm", "inst-qwrtzpkd-hjkdfxvm")
    theirs = line("job-mnbvcxzl-kjhgfdsq", "inst-wqrtzpxc-vbnmlkjh")
    reading = read_line(ours)
    job, worker = (place for _, place, _ in reading.observations())
    now = {reading.frame: {job: VARIABLE, worker: VARIABLE}}
    earlier = normalize_line(ours, with_learned((), LearnedIds({reading.frame: {job: NAME, worker: NAME}})))
    folded = normalize_line(theirs, with_learned((), LearnedIds(now)))
    assert folded == normalize_line(ours, with_learned((), LearnedIds(now))), "the fixture: one folded row"
    assert earlier.endswith(CUT_MARK) and earlier != folded, f"the fixture: no cut move at pad {pad}"
    texts = [theirs, folded]
    its_rows = log_signatures.learned_folded([folded])
    assert any(log_signatures.learned_matcher(text, (), now, its_rows)(earlier) for text in texts), (
        f"pad {pad}: the line's earlier row (…{earlier[-50:]}) was read by none of its case's texts"
    )
    pool = normalize_line(
        line("job-qwrtzpkd-hjkdfxvm", "pool-qwrtzpkd-hjkdfxvm"),
        with_learned((), LearnedIds({reading.frame: {job: NAME, worker: NAME}})),
    )
    if "pool-" in pool:
        assert not any(log_signatures.learned_matcher(text, (), now, its_rows)(pool) for text in texts), (
            f"pad {pad}: pool read"
        )


def test_the_places_a_case_s_rows_hold_every_value_at() -> None:
    """A template holds every value where it writes a token ``<name>-<id>`` and from where its cut falls on."""
    whole_job = _under(LINE, {JOB: NAME, REQ: VARIABLE})
    folded = log_signatures.learned_folded([whole_job])
    assert (JOB in folded, REQ in folded, folded.beyond) == (False, True, None), folded
    assert JOB in log_signatures.learned_folded([whole_job, _under(LINE, {JOB: VARIABLE, REQ: NAME})])
    long = "ERROR " + "w" * (TEMPLATE_MAX_CHARS - 20) + " job=inst-lq3k9z2a-x81fp0ce req=req-a81fx0ce-9z2alq3k"
    reading = read_line(long)
    job, req = (place for _, place, _ in reading.observations())
    cut = normalize_line(long, with_learned((), LearnedIds({reading.frame: {job: NAME, req: NAME}})))
    assert cut.endswith(CUT_MARK) and "req" not in cut, f"the fixture: {cut[-30:]}"
    folded = log_signatures.learned_folded([cut])
    assert (job in folded, req in folded, 7 in folded) == (True, True, True), folded
    # Cut inside a token written whole, which still reads as one: the cut may have shortened it, as it may any last.
    shortened_line = "ERROR " + "w" * 289 + " job=inst-lq3k9z2a-x81fp0ce req=req-a81fx0ce-9z2alq3k"
    reading = read_line(shortened_line)
    job, req = (place for _, place, _ in reading.observations())
    shortened = normalize_line(shortened_line, with_learned((), LearnedIds({reading.frame: {job: NAME, req: NAME}})))
    assert shortened.endswith("job=inst-lq3k9z2a-x81fp0" + CUT_MARK), f"the fixture: {shortened[-30:]}"
    assert job in log_signatures.learned_folded([shortened]), "a token the cut may have shortened was read whole"
    assert log_signatures.learned_folded([]) == log_signatures.FoldedPlaces()


@pytest.mark.parametrize(("pad", "kept_by_tokens"), [(200, True), (240, False)])
def test_a_folded_place_s_longest_value_may_push_a_named_token_past_the_cut(pad: int, kept_by_tokens: bool) -> None:
    """A folded place may hold a longer value in the line's other rows than in its own: their template may then be
    cut before a later place decided a name, and hold no token of it. Where the longest value could do that, the store
    keeps every row of the shape (no tokens); where it could not, it keeps them by the named token."""
    line = "ERROR " + "w" * pad + " worker=inst-abcdef-ghijkl req=req-a81fx0ce-9z2alq3k failed"
    reading = read_line(line)
    worker, req = (place for _, place, _ in reading.observations())
    decided = {reading.frame: {worker: VARIABLE, req: NAME}}
    own = normalize_line(line, with_learned((), LearnedIds({reading.frame: {worker: VARIABLE, req: NAME}})))
    assert not own.endswith(CUT_MARK), f"the fixture: the line's own template is cut at pad {pad}"
    longer = line.replace("inst-abcdef-ghijkl", "inst-" + "q" * 24 + "-" + "z" * 24)
    their_row = normalize_line(longer, with_learned((), LearnedIds({reading.frame: {worker: NAME, req: NAME}})))
    assert ("req-a81fx0ce-9z2alq3k" in their_row) is kept_by_tokens, f"the fixture at pad {pad}: {their_row[-40:]}"
    folded = log_signatures.learned_folded([own])
    tokens = log_signatures.learned_tokens([line], (), decided, folded)
    if kept_by_tokens:
        assert tokens == [("req-a81fx0ce-9z2alq3k", "req-<id>")], tokens
    else:
        assert tokens is None, f"a row cut before the named token would be left unread: {tokens}"


@pytest.mark.parametrize(
    ("kept", "read"),
    [
        ("inst-wqrtzpxc-vbn", True),
        ("inst-<hex>-vbnmlk", True),
        ("inst-wqrtz-abcdef", False),  # a first part too short for an id
        ("inst-wqrtzpxc-vb-", False),  # a third part
        ("pool-wqrtzpxc-vbn", False),  # another name
    ],
)
def test_what_a_cut_kept_of_a_folded_token_must_be_able_to_start(kept: str, read: bool) -> None:
    """Where a cut falls inside a folded place's token, the template is the line's only if what the cut kept can be
    the start of a correlation id of the line's name."""
    visible = len(kept)

    def line(worker: str) -> str:
        return "ERROR " + "w" * (TEMPLATE_MAX_CHARS - 14 - visible) + " worker=" + worker + " failed"

    ours = line("inst-qwrtzpkd-hjkdfxvm")
    reading = read_line(ours)
    [worker] = [place for _, place, _ in reading.observations()]
    their_row = normalize_line(
        line("inst-wqrtzpxc-vbnmlkjh"), with_learned((), LearnedIds({reading.frame: {worker: NAME}}))
    )
    assert their_row.endswith("inst-wqrtzpxc-vbnmlkjh"[:visible] + CUT_MARK), f"the fixture: {their_row[-30:]}"
    template = their_row[: -len(CUT_MARK) - visible] + kept + CUT_MARK
    now = {reading.frame: {worker: VARIABLE}}
    folded = log_signatures.learned_folded([normalize_line(ours, with_learned((), LearnedIds(now)))])
    assert log_signatures.learned_matcher(ours, (), now, folded)(template) is read, f"{kept!r} read {not read}"


def test_another_name_at_a_folded_place_is_another_line() -> None:
    """A folded place holds any value of the line's name, not of another name: ``pool-…`` is another line."""
    reading = read_line(LINE)
    decided = {FRAME: {JOB: VARIABLE, REQ: NAME}}
    folded = log_signatures.learned_folded([_under(LINE, decided[FRAME])])
    matches = log_signatures.learned_matcher(LINE, (), decided, folded)
    assert matches(_under(TWIN, {JOB: NAME, REQ: NAME})), "another value of the name was not read"
    other = LINE.replace("inst-lq3k9z2a-x81fp0ce", "pool-lq3k9z2a-x81fp0ce")
    assert len(read_line(other).observations()) == len(reading.observations()), "the fixture: one frame's places"
    assert not matches(_under(other, {JOB: NAME, REQ: NAME})), "another name at the folded place was read"


def _job_worker_line(pad: int, *, msg: str = "export failed", worker: str = "inst-qwrtzpkd-hjkdfxvm") -> str:
    return '{"level":50,"msg":"' + msg + " " + "w" * pad + '","job":"job-qwrtzpkd-hjkdfxvm","worker":"' + worker + '"}'


@pytest.mark.parametrize("pad", [236, 237, 238])
def test_a_folded_place_cut_inside_its_written_id_is_the_line_s(pad: int) -> None:
    """The line's earlier row wrote the job whole and the worker ``inst-<id>``, and is cut inside that: what the cut
    kept is no start of a raw id, but of its ``<name>-<id>``, which is how the line wrote it."""
    ours = _job_worker_line(pad)
    reading = read_line(ours)
    job, worker = (place for _, place, _ in reading.observations())
    earlier = normalize_line(ours, with_learned((), LearnedIds({reading.frame: {job: NAME, worker: VARIABLE}})))
    assert earlier.endswith(CUT_MARK) and not earlier[: -len(CUT_MARK)].endswith("inst-<id>"), earlier[-24:]
    now = {reading.frame: {job: VARIABLE, worker: VARIABLE}}
    folded = log_signatures.learned_folded([normalize_line(ours, with_learned((), LearnedIds(now)))])
    assert log_signatures.learned_matcher(ours, (), now, folded)(earlier), f"pad {pad}: {earlier[-24:]} was not read"


@pytest.mark.parametrize("pad", [226, 231, 235])
def test_a_cut_template_of_another_text_is_not_the_line_s(pad: int) -> None:
    """Where a cut falls inside a folded place's token, what comes before it must be the line's: another message of
    the same length, cut at the same token, is another line."""
    ours = _job_worker_line(pad)
    reading = read_line(ours)
    job, worker = (place for _, place, _ in reading.observations())
    named = {reading.frame: {job: NAME, worker: NAME}}
    theirs = normalize_line(_job_worker_line(pad, worker="inst-wqrtzpxc-vbnmlkjh"), with_learned((), LearnedIds(named)))
    assert theirs.endswith(CUT_MARK) and "inst-wq" in theirs[-30:], f"the fixture: {theirs[-30:]}"
    foreign = theirs.replace("export failed", "import failed")
    now = {reading.frame: {job: NAME, worker: VARIABLE}}
    folded = log_signatures.learned_folded([normalize_line(ours, with_learned((), LearnedIds(now)))])
    matches = log_signatures.learned_matcher(ours, (), now, folded)
    assert matches(theirs), f"pad {pad}: another worker's row cut inside its token was not read: {theirs[-30:]}"
    assert not matches(foreign), f"pad {pad}: another message's row was read: {foreign[:60]}"
