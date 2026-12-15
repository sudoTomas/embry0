"""A case's line under today's rules, read from its own raw samples (#835).

Every rule leaves a placeholder as it is, so re-normalizing a case's stored
template sees a rule that masks more than it did, never one that masks less:
a stack's mask removed, its placeholder renamed, or its pattern narrowed. The
stored template then looks unchanged, the case counts as settled, nothing it
fits is seen after the deploy, and silence reads healed while its error goes
on. The case's signature row keeps the raw lines it was first seen with, and
those read as today's rules make them.

Pure: the helper and a property over generated rule changes. The database
half is ``test_case_line_today_db.py``.
"""

from __future__ import annotations

import random
import string
from typing import Any

from embry0.services import log_signatures
from embry0.services.log_signatures import EarlierTemplate, SignatureMasks, compile_masks, normalize_line

RECORD = r"\brec_[a-z0-9]{24}\b"
LINE = "WARN c.e.payments.SettlementClient : settlement refused for record {rid}: merchant suspended"


def _rid(rng: random.Random | None = None) -> str:
    rng = rng or random.Random(0)
    return "rec_" + "".join(rng.choice(string.ascii_lowercase + string.digits) for _ in range(24))


def _masks(*pairs: tuple[str, str]) -> SignatureMasks:
    return compile_masks([{"pattern": pattern, "replacement": placeholder} for pattern, placeholder in pairs])


def _line_today(stored: str, samples: list[str], masks: SignatureMasks) -> Any:
    helper = getattr(log_signatures, "line_today", None)
    assert helper is not None, "there is no way to read a case's own raw line under today's rules"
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
    assert today is not None and today.moved and today.templates == (stored.replace("<record>", "<settlement>"),), today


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
    assert _line_today("x", [], ()) is None
    assert _line_today("x", ["", "   "], ()) is None


def test_samples_that_read_as_two_lines_give_both() -> None:
    first, second = LINE.format(rid=_rid()), LINE.format(rid=_rid(random.Random(5)))
    stored = normalize_line(first, OPENED)
    today = _line_today(stored, [first, second], ())
    assert today is not None and len(today.templates) == 2 and today.moved, today


# ---- never healed while the line goes on ------------------------------------

#: Lines that carry an id a stack masks: the text, the mask, a narrower mask that no longer matches the ids, and a
#: generator of ids.
_SHAPES = [
    ("settlement refused for record {rid}: merchant suspended", RECORD, r"\brec_[a-z]{24}\b", _rid),
    (
        "export failed for batch {rid}",
        r"\bbatch-[a-z]{8}\b",
        r"\bbatch-[x-z]{8}\b",
        lambda rng: "batch-" + "".join(rng.choices("abcdefgh", k=8)),
    ),
    (
        "lookup failed for sku {rid}",
        r"\bSKU[A-Z]{6}\b",
        r"\bSKU[Z]{6}\b",
        lambda rng: "SKU" + "".join(rng.choices("QWERTYUP", k=6)),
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
    ]


def _verdict(stored: str, samples: list[str], firing: str, masks: SignatureMasks) -> str:
    """What the sweep decides for a case whose line ``firing`` was logged after its deploy, read the way it reads:
    the lines its stored template holds and those its raw line has today; settled or not."""
    today = _line_today(stored, samples, masks)
    held = [stored, *(today.templates if today is not None and today.moved else ())]
    template = normalize_line(firing, masks)
    if any(EarlierTemplate.of(each, masks).holds(template) for each in held):
        return "not_healed"
    settled = EarlierTemplate.read(stored, masks) is None and not (today is not None and today.moved)
    return "healed" if settled else "inconclusive"


def test_a_line_that_goes_on_after_any_mask_change_is_never_healed() -> None:
    """Over generated lines, each with a stack mask of its own: the case opens under the mask, the stack keeps,
    removes, renames, narrows, adds to or widens it, and the same error goes on with other ids. The case is never
    read as healed: its line fires under a template it holds, or it is not settled."""
    rng = random.Random(835)
    seen = 0
    for _ in range(3000):
        text, pattern, narrower, make = rng.choice(_SHAPES)
        prefix = rng.choice(["WARN c.e.payments.SettlementClient : ", "ERROR [main] o.e.Export - ", ""])
        opened = _masks((pattern, "<record>"))
        samples = [prefix + text.format(rid=make(rng)) for _ in range(rng.choice([1, 2, 3]))]
        stored = normalize_line(samples[0], opened)
        for name, masks in _changes(pattern, narrower):
            firing = prefix + text.format(rid=make(rng))
            verdict = _verdict(stored, samples, firing, masks)
            assert verdict != "healed", f"{name}: a line that goes on read healed: {stored!r} -> {firing!r}"
            seen += verdict == "not_healed"
    assert seen > 3000, f"the generator found the firing line only {seen} times: it measured little"
