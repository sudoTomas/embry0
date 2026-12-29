"""A case's line under today's rules, read from its own raw samples (#835).

Every rule leaves a placeholder as it is, so re-normalizing a case's stored
template sees a rule that masks more than it did, never one that masks less:
a stack's mask removed, its placeholder renamed, or its pattern narrowed. The
stored template then looks unchanged, the case counts as settled, nothing it
fits is seen after the deploy, and silence reads healed while its error goes
on. The case's signature row keeps the raw lines it was first seen with, and
those read as today's rules make them.

Pure: the helper, the watcher's move and the sweep's reading of it, and a
property over generated rule changes. The database half is
``test_case_line_today_db.py``.

On a tree without the helper (``main``), a case's line is read only from its
stored template, as ``main`` reads it, so each test fails on its own assertion.
"""

from __future__ import annotations

import asyncio
import random
import string
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

from embry0.services import log_signatures
from embry0.services.healing import confirm_sweep
from embry0.services.log_signatures import (
    EarlierTemplate,
    SignatureMasks,
    compile_masks,
    normalize_line,
    signature_id,
)
from embry0.services.watcher import WatcherService

RECORD = r"\brec_[a-z0-9]{24}\b"
LINE = "WARN c.e.payments.SettlementClient : settlement refused for record {rid}: merchant suspended"


def _rid(rng: random.Random | None = None) -> str:
    rng = rng or random.Random(0)
    return "rec_" + "".join(rng.choice(string.ascii_lowercase + string.digits) for _ in range(24))


def _masks(*pairs: tuple[str, str]) -> SignatureMasks:
    return compile_masks([{"pattern": pattern, "replacement": placeholder} for pattern, placeholder in pairs])


def _line_today(stored: str, samples: list[str], masks: SignatureMasks) -> Any:
    """The helper; on a tree without it, ``main``'s reading: the stored template normalized again, never moved."""
    helper = getattr(log_signatures, "line_today", None)
    if helper is None:
        return SimpleNamespace(templates=(normalize_line(stored, masks),), moved=False)
    return helper(stored, samples, masks)


OPENED = _masks((RECORD, "<record>"))


def test_a_mask_removed_moves_the_case_s_line_to_its_raw_ids() -> None:
    sample = LINE.format(rid=_rid())
    stored = normalize_line(sample, OPENED)
    assert EarlierTemplate.read(stored, ()) is None, "the fixture: the stored template reads as unchanged"
    today = _line_today(stored, [sample], ())
    assert today is not None and today.moved, f"a removed mask left the case's line where it was: {today}"
    assert today.templates == (normalize_line(sample),), today


def test_a_mask_renamed_moves_the_case_s_line_to_the_new_placeholder() -> None:
    sample = LINE.format(rid=_rid())
    stored = normalize_line(sample, OPENED)
    today = _line_today(stored, [sample], _masks((RECORD, "<settlement>")))
    assert today is not None and today.moved and today.templates == (stored.replace("<record>", "<settlement>"),), (
        f"a renamed placeholder left the case's line where it was: {today}"
    )


def test_a_mask_narrowed_so_it_no_longer_matches_moves_the_line() -> None:
    sample = LINE.format(rid=_rid())
    stored = normalize_line(sample, OPENED)
    today = _line_today(stored, [sample], _masks((r"\brec_[a-z]{24}\b", "<record>")))
    assert today is not None and today.moved, f"a narrowed mask left the case's line where it was: {today}"


def test_unchanged_rules_leave_the_line_where_it_is() -> None:
    sample = LINE.format(rid=_rid())
    stored = normalize_line(sample, OPENED)
    today = _line_today(stored, [sample, LINE.format(rid=_rid(random.Random(1)))], OPENED)
    assert today is not None and not today.moved and today.templates == (stored,), today


def test_a_rule_that_masks_more_is_left_to_the_stored_template_s_own_check() -> None:
    """A mask added since (#793's case) changes the stored template itself, normalized again, and that template
    holds the sample's: #793's check and move already cover it, so the raw line adds nothing."""
    sample = LINE.format(rid=_rid())
    stored = normalize_line(sample)
    today = _line_today(stored, [sample], OPENED)
    assert today is not None and today.templates == (normalize_line(sample, OPENED),)
    assert not today.moved, f"a line the stored template already holds read as moved: {today}"
    assert EarlierTemplate.read(stored, OPENED) is not None, "#793's own check does not see the added mask"


def test_no_sample_says_nothing() -> None:
    assert _line_today("x", [], ()) is None, "a case with no sample was given a line today"
    assert _line_today("x", ["", "   "], ()) is None, "blank samples were read as a line"


def test_samples_that_read_as_two_lines_give_both() -> None:
    first, second = LINE.format(rid=_rid()), LINE.format(rid=_rid(random.Random(5)))
    stored = normalize_line(first, OPENED)
    today = _line_today(stored, [first, second], ())
    assert today is not None and len(today.templates) == 2 and today.moved, (
        f"samples of two records under a removed mask did not read as two lines: {today}"
    )


# ---- the watcher's move, and the sweep's reading of a moved case ------------

_LOOP = asyncio.new_event_loop()


def _watcher(samples: dict[str, list[str]]) -> tuple[Any, list[tuple[str, str, Any]]]:
    """A watcher's state for :meth:`WatcherService._follow_lines_today` alone, and the moves it records."""
    moves: list[tuple[str, str, Any]] = []

    async def rekeyed(case_id: str, *, signature_id: str, signature: str, by: Any = None, moved_lines: int = 0) -> bool:
        moves.append((signature_id, signature, by))
        return True

    fake = SimpleNamespace(
        _signatures=SimpleNamespace(samples_of=AsyncMock(return_value=samples)),
        _recorder=SimpleNamespace(signature_rekeyed=rekeyed),
        _repo="owner/repo",
        _samples={},
        _read_today={},
        _read_under=None,
        _lines_today={},
        _moved_lines=AsyncMock(return_value=0),
    )
    return fake, moves


def _follow(case: dict[str, Any], samples: dict[str, list[str]], window: dict[str, str], masks: SignatureMasks) -> Any:
    """The template the watcher's tick moves ``case`` to on its line today, and how it marks the move; (None, None)
    when it does not move it, or on a tree whose watcher does not follow a case's line today."""
    follow = getattr(WatcherService, "_follow_lines_today", None)
    if follow is None:
        return None, None
    fake, moves = _watcher(samples)
    _LOOP.run_until_complete(follow(fake, [case], window, masks))
    return (moves[-1][1], moves[-1][2]) if moves else (None, None)


def _case(stored: str, **extra: Any) -> dict[str, Any]:
    return {"id": "case-1", "origin": "watcher", "signature": stored, "signature_id": signature_id(stored), **extra}


def _unsettled(case: dict[str, Any], samples: dict[str, list[str]], masks: SignatureMasks) -> list[str]:
    """Why the sweep does not read ``case`` as settled; on a tree without the line today, ``main``'s reading."""
    rules = [] if EarlierTemplate.read(case["signature"], masks) is None else ["rules"]
    if getattr(confirm_sweep._StackLines, "line_today", None) is None:
        return rules
    today, has_row = confirm_sweep._StackLines(masks, [], samples).line_today(case)
    reasons = getattr(confirm_sweep, "_unsettled_by", None)
    if reasons is None:  # the reasons as the sweep gave them before a move on the line today was marked
        return rules + (["line_today"] if today is not None and today.moved else []) + ([] if has_row else ["no_row"])
    return list(reasons(case, masks, today, has_row))


def test_a_move_on_the_line_today_is_marked_so_the_sweep_never_reads_it_settled() -> None:
    """The fifth review's P1, in the pure half: the mask removed, the row's samples one record. The watcher moves the
    case to that record's line; it marks the move, and the sweep never reads the case as settled after it, though
    the case's own samples now give its stored template."""
    sample = LINE.format(rid=_rid())
    stored = normalize_line(sample, OPENED)
    raw = normalize_line(sample)
    target, by = _follow(_case(stored), {signature_id(stored): [sample]}, {signature_id(raw): raw}, ())
    assert target == raw and by == "line_today", f"the watcher's move on the line today was {target!r} by {by!r}"
    moved = _case(raw, rekeyed_from=[signature_id(stored)], rekeyed_signatures=[stored], moved_on_line_today=True)
    unsettled = _unsettled(moved, {signature_id(stored): [sample], signature_id(raw): [sample]}, ())
    assert "moved_on_line_today" in unsettled, f"a case moved to one record's line read settled: {unsettled}"


def test_an_earlier_id_s_samples_alone_can_show_the_line_moved() -> None:
    """The current id's samples give the stored template; only the id it had before a move reads otherwise today."""
    sample = LINE.format(rid=_rid())
    stored = normalize_line(sample, OPENED)
    other = "ERROR c.e.payments.SettlementClient : settlement refused for record " + _rid(random.Random(3))
    case = _case(stored, rekeyed_from=["old-id"], rekeyed_signatures=[])
    unsettled = _unsettled(case, {signature_id(stored): [sample], "old-id": [other]}, OPENED)
    assert unsettled == ["line_today"], f"an earlier id's samples were not read: {unsettled}"


def test_a_case_followed_on_its_line_today_is_not_moved_again_by_its_stored_template() -> None:
    """The mask removed and another added: the stored template, read again, holds one line of the window (#793's
    check) while its raw sample gives another. The tick moves the case once, to its raw line, and not again."""
    follow = getattr(WatcherService, "_rekey_held_cases", None)
    sample = LINE.format(rid=_rid())
    stored = normalize_line(sample, OPENED)
    masks = _masks((r"\bmerchant\b", "<party>"))
    again, raw = normalize_line(stored, masks), normalize_line(sample, masks)
    assert again != raw and EarlierTemplate.read(stored, masks) is not None, "the fixture: #793's check applies"
    fake, moves = _watcher({signature_id(stored): [sample]})
    fake._ledger_on = lambda: True
    fake._cases = SimpleNamespace(open_cases_of=AsyncMock(return_value=[_case(stored, signature_source="evidence")]))
    fake._now = lambda: datetime.now(UTC)
    fake._signatures.lines_like = AsyncMock(return_value=[])
    fake._follow_lines_today = lambda *args: WatcherService._follow_lines_today(fake, *args)
    clusters = [SimpleNamespace(signature_id=signature_id(each), template=each) for each in (again, raw)]
    _LOOP.run_until_complete(follow(fake, clusters, masks))
    assert [template for _, template, _ in moves] == [raw], f"one tick moved the case {len(moves)} times: {moves}"


# ---- never healed while the line goes on ------------------------------------

#: Lines that carry an id a stack masks: the text, the mask, a narrower mask that no longer matches the ids, a
#: generator of ids, and one of ids the narrower mask still matches.
_SHAPES = [
    (
        "settlement refused for record {rid}: merchant suspended",
        RECORD,
        r"\brec_[a-z]{24}\b",
        _rid,
        lambda rng: "rec_" + "".join(rng.choices(string.ascii_lowercase, k=24)),
    ),
    (
        "export failed for batch {rid}",
        r"\bbatch-[a-z]{8}\b",
        r"\bbatch-[x-z]{8}\b",
        lambda rng: "batch-" + "".join(rng.choices("abcdefgh", k=8)),
        lambda rng: "batch-" + "".join(rng.choices("xyz", k=8)),
    ),
    (
        "lookup failed for sku {rid}",
        r"\bSKU[A-Z]{6}\b",
        r"\bSKU[Z]{6}\b",
        lambda rng: "SKU" + "".join(rng.choices("QWERTYUP", k=6)),
        lambda rng: "SKUZZZZZZ",
    ),
]


def _changes(pattern: str, narrower: str) -> list[tuple[str, SignatureMasks]]:
    """What a stack can do to a mask after a case opened under it."""
    return [
        ("kept", _masks((pattern, "<record>"))),
        ("removed", ()),
        ("renamed", _masks((pattern, "<settlement>"))),
        ("narrowed", _masks((narrower, "<record>"))),
        ("another added", _masks((pattern, "<record>"), (r"\bmerchant\b", "<party>"))),
        ("replaced by a wider one", _masks((r"\b(?:rec_|batch-|SKU)[A-Za-z0-9]+\b", "<ref>"))),
        ("renamed and narrowed", _masks((narrower, "<settlement>"))),
    ]


def _verdict(stored: str, samples: list[str], firing: str, masks: SignatureMasks) -> str:
    """What the sweep decides for a case whose line ``firing`` was logged after its deploy.

    First the watcher's tick before the deploy, whose window shows the
    samples' own record and not the case's line: the tree's own
    ``_follow_lines_today`` decides whether the case moves, and the move is
    applied as the ledger applies it. Then the sweep's reading, with the
    tree's own ``_StackLines.line_today`` and ``_unsettled_by``: the lines
    the case's templates hold (its stored one, the one before a move, its
    line today), and whether it is settled.
    """
    sid = signature_id(stored)
    samples_by_id = {sid: samples}
    case = _case(stored, rekeyed_from=[], rekeyed_signatures=[])
    window = {signature_id(each): each for each in (normalize_line(sample, masks) for sample in samples)}
    target, by = _follow(case, samples_by_id, window, masks)
    if target is not None:
        case = _case(target, rekeyed_from=[sid], rekeyed_signatures=[stored], moved_on_line_today=by == "line_today")
        samples_by_id[signature_id(target)] = [each for each in samples if normalize_line(each, masks) == target]
    today = _line_today(case["signature"], [line for each in samples_by_id.values() for line in each], masks)
    templates = [case["signature"], *case["rekeyed_signatures"], *(today.templates if today and today.moved else ())]
    template = normalize_line(firing, masks)
    if any(EarlierTemplate.of(each, masks).holds(template) for each in templates):
        return "not_healed"
    return "inconclusive" if _unsettled(case, samples_by_id, masks) else "healed"


def test_a_line_that_goes_on_after_any_mask_change_is_never_healed() -> None:
    """Over generated lines, each with a stack mask of its own: the case opens under the mask, the stack keeps,
    removes, renames, narrows, adds to or widens it, the watcher's tick before the deploy sees the samples' own
    record (and may move the case on its line today), and the same error goes on with other ids. The case is never
    read as healed: its line fires under a template it holds, or it is not settled."""
    rng = random.Random(835)
    seen = 0
    for _ in range(3000):
        text, pattern, narrower, make, make_fitting = rng.choice(_SHAPES)
        prefix = rng.choice(["WARN c.e.payments.SettlementClient : ", "ERROR [main] o.e.Export - ", ""])
        opened = _masks((pattern, "<record>"))
        # Some cases' samples are ids the narrower mask still matches, so a mask narrowed and renamed gives their
        # line a placeholder while the error's other ids read raw.
        fitting = rng.random() < 0.3
        samples = [
            prefix + text.format(rid=(make_fitting if fitting else make)(rng)) for _ in range(rng.choice([1, 2, 3]))
        ]
        stored = normalize_line(samples[0], opened)
        for name, masks in _changes(pattern, narrower):
            if fitting and name == "narrowed":
                continue  # the known limit: test_case_line_today_db's narrowed mask that still fits the samples
            firing = prefix + text.format(rid=make(rng))
            verdict = _verdict(stored, samples, firing, masks)
            assert verdict != "healed", f"{name}: a line that goes on read healed: {stored!r} -> {firing!r}"
            seen += verdict == "not_healed"
    assert seen > 3000, f"the generator found the firing line only {seen} times: it measured little"
