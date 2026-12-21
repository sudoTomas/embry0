"""When a scouting job's finding is a lead stored before (#797), and when it is not.

A model words and grades the same crack differently on every run, so a lead's id cannot hash its words alone. Nor
can anything that reads alike, or anything nearby, be the same crack: two claims sharing most of their words ("the
DELETE route does not check the session", "the PATCH route does not check the session") are two cracks, and so is a
worse crack beside a stored one. So a repeat is told only where nothing a run found can be lost:

- a **crack** repeats a stored one when it makes the same claim, word for word once the case of its prose,
  punctuation and spacing are set aside (numbers, signs, operators, negations and quoted code as written, its case and
  every mark, count; any script's letters count), at the same primary place (the same path in the same area, lines at
  most :data:`NEAR_LINES` apart, or neither citing a line), graded no worse, both graded one of :data:`GRADES`,
  found by another job;
- a **weed** repeats a stored one when its diff makes the same changes to the same files.

The same rules hold for a lead that expired (#805): a repeat leaves it expired, and a finding graded worse is a new
lead offered at its own severity. The line tolerance has a cost: a claim general enough to be true of two calls
three lines apart ("the result of ``fetch`` is not checked") is taken for the stored lead, recorded on it and not
asked again.

Everything else is a new lead. A crack reworded, moved, or cited at another line comes back as a new lead, not as a
lost one, until a reader of the code (the scout v2 spec's verify step) can tell; the expiry (#798) bounds how long
such duplicates stay offered. What a repeat found is never thrown away: the places it cites join the lead's, and
its job, its whole claim, its grade and its evidence are recorded on the lead it repeats (the last few in full, all
of them counted).
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from embry0.services.leads import Lead, by_severity, severity_rank
from embry0.storage.database import read_jsonb_text

#: How many lines apart two citations of one file may be and still be one place: a model cites the line a statement
#: starts on in one run and a line of its body in the next. Wider, and more claims about nearby code are taken for
#: one another; narrower, and a crack cited a few lines off comes back as a new lead.
NEAR_LINES = 3
#: A line a unified diff's header gives a file by: ``diff --git a/<old> b/<new>``.
_DIFF_GIT = re.compile(r"^diff --git a/(\S+) b/(\S+)")


@dataclass(frozen=True)
class Place:
    """Where a crack's evidence points: lines ``first`` to ``last`` of ``path``, or the whole file (no lines)."""

    path: str
    first: int | None = None
    last: int | None = None

    def lines(self) -> tuple[int, int] | None:
        if self.first is None:
            return None
        return self.first, self.last if self.last is not None else self.first

    def to_list(self) -> list[Any]:
        return [self.path, self.first, self.last]

    @classmethod
    def of(cls, stored: Any) -> Place | None:
        """A place as :meth:`to_list` stored it; None for anything else."""
        if not isinstance(stored, list | tuple) or len(stored) != 3 or not isinstance(stored[0], str):
            return None
        first, last = stored[1], stored[2]
        if not all(value is None or isinstance(value, int) for value in (first, last)):
            return None
        return cls(stored[0], first, last)


#: The kintsugi ledger's grades. A crack graded anything else, or nothing, had its row misread or its grade left out:
#: whether it is graded worse than a stored lead cannot be told, so it neither repeats one nor is repeated.
GRADES = frozenset({"break", "fracture", "hairline"})


def path_of(path: str) -> str:
    """A cited path as one file is always named: no leading ``./`` or ``/``, single slashes. Never a tail of another
    path: ``index.ts`` and ``apps/web/src/index.ts`` are two files."""
    return re.sub(r"/+", "/", re.sub(r"^(?:\./)+", "", path.strip())).lstrip("/")


def primary(found: Sequence[Place]) -> Place | None:
    """What a crack is about: the first line its evidence cites, else the first file it names."""
    return next((p for p in found if p.first is not None), found[0] if found else None)


def same_place(a: Place | None, b: Place | None) -> bool:
    """One path, and lines at most :data:`NEAR_LINES` apart, or neither citing a line. A crack citing a line and one
    citing the whole file are two places, as are two cracks of which one names a file and the other none."""
    if a is None or b is None:
        return a is None and b is None
    if path_of(a.path) != path_of(b.path):
        return False
    one, other = a.lines(), b.lines()
    if one is None or other is None:
        return one is None and other is None
    return one[0] <= other[1] + NEAR_LINES and other[0] <= one[1] + NEAR_LINES


#: A claim's tokens: words of any script, and the signs and operators a claim about code turns on (``!=`` and ``==``,
#: ``<=`` and ``<``, ``-1`` and ``1``, ``!token``); a sentence's own ``!`` is punctuation.
_CLAIM_TOKEN = re.compile(r"\w+|[!=<>]=|&&|\|\||->|=>|!(?=[\w(])|[-+*/%<>=^~&|]")
#: A quoted piece of code's tokens: its names as written and every mark on its own, so ``getUser`` and ``getuser``,
#: ``user.name`` and ``user?.name``, ``x == '0'`` and ``x == 0`` are each two pieces of code.
_CODE_TOKEN = re.compile(r"\w+|[^\w\s]")
#: An inline code span in a claim, whose words keep their case: ``getUser`` and ``getuser`` are two names.
_CODE_SPAN = re.compile(r"(`+)(.+?)\1")


#: How long a lead's title is: a crack longer than this is cut to make it.
TITLE_LENGTH = 200


def title_claim(title: str) -> str:
    """A title's claim, token by token as written (:data:`_CODE_TOKEN`): a title has lost its backticks, so its code
    cannot be told from its prose, and every word keeps its case and every mark counts, as in code. A backslash
    before punctuation is set aside, as Markdown reads it, and then bold: a title stored before ledger cells were
    unescaped kept its escapes (``user\\_id``, ``\\*\\*kwargs``), one made since has none. A backslash before
    anything else is the claim's own (``\\d+`` is not ``d+``)."""
    return " ".join(_CODE_TOKEN.findall(re.sub(r"\*\*", "", re.sub(r"\\([!-/:-@\[-`{-~])", r"\1", title or ""))))


def title_of(crack: str) -> str:
    """A crack's title as the scout writes it: no bold or backticks, spacing collapsed, cut at :data:`TITLE_LENGTH`.
    A lead stored before its whole crack was kept has only this to compare."""
    return " ".join(re.sub(r"\*\*|`", "", crack or "").split())[:TITLE_LENGTH]


def claim_of(text: str) -> str:
    """A claim as two runs that make it word for word write it: its tokens, one space apart, the prose case-folded
    and quoted code as written; every other mark and spacing set aside. Numbers, signs, operators and negations stay:
    "not 10", "100", "-1" and "!=" are other claims than "10", "1" and "==", in any script."""
    tokens: list[str] = []
    at = 0
    for code in _CODE_SPAN.finditer(text or ""):
        tokens += _CLAIM_TOKEN.findall(text[at : code.start()].casefold())
        tokens += _CODE_TOKEN.findall(code.group(2))
        at = code.end()
    tokens += _CLAIM_TOKEN.findall((text or "")[at:].casefold())
    return " ".join(tokens)


def crack_key(area: str, found: Sequence[Place], grade: str, crack: str, rest: str = "") -> str:
    """What a new crack is stored by: its area, its primary place, its grade and its claim (of ``crack`` as the ledger
    wrote it, code spans and all), so two claims at one line, or one claim graded two ways, are two leads.

    A crack graded nothing of :data:`GRADES` had its row misread or its grade left out, and two such rows can read
    alike while saying different things, so its key also holds ``rest``, the row's other cells, read as a claim is
    with their backticks dropped (case, spacing and punctuation aside): only the same row again has its key, however
    its spacing, stops, case or backticks differ."""
    where = primary(found)
    place = f"{path_of(where.path)}:{where.first if where.first is not None else ''}" if where else ":"
    if grade in GRADES:
        return f"{area}:{place}:{grade}:{hashlib.sha256(claim_of(crack).encode()).hexdigest()[:10]}"
    said = f"{claim_of(crack)}\n{claim_of(rest.replace('`', ''))}"
    return f"{area}:{place}::{hashlib.sha256(said.encode()).hexdigest()[:10]}"


def diff_fingerprint(diff: str) -> str:
    """The changes a diff makes, file by file, whatever its context, hunk order, line numbers or runs of spacing: ''
    for a diff that changes nothing. Indentation counts. A removed line that reads ``-- a comment`` (``--- a comment``
    in the diff) is a change, not a header: a header is a ``---`` line followed by a ``+++`` line."""
    lines = (diff or "").splitlines()
    changes: set[str] = set()
    path = ""
    in_hunk = False
    i = 0
    while i < len(lines):
        line = lines[i]
        following = lines[i + 1] if i + 1 < len(lines) else ""
        named = _DIFF_GIT.match(line)
        if named:
            path, in_hunk = named.group(2), False
        elif line.startswith("--- ") and following.startswith("+++ "):
            old, new = _header_path(line[4:], "a/"), _header_path(following[4:], "b/")
            path, in_hunk = new or old or path, False
            i += 1
        elif line.startswith("@@"):
            in_hunk = True
        elif in_hunk and line[:1] in ("+", "-") and line[1:].strip():
            body = line[1:]
            # Its indentation counts (a nested import is not the module's), and so does every word; a run of
            # spaces inside the line, or trailing ones, does not.
            indent = body[: len(body) - len(body.lstrip())]
            changes.add(f"{path}\t{line[0]}{indent}{' '.join(body.split())}")
        i += 1
    return hashlib.sha256("\n".join(sorted(changes)).encode()).hexdigest()[:16] if changes else ""


def _header_path(text: str, prefix: str) -> str:
    name = text.split("\t", 1)[0].strip()
    if name == "/dev/null":
        return ""
    return name[len(prefix) :] if name.startswith(prefix) else name


def file_anchor(found: Sequence[Place]) -> str:
    """The path a crack is looked up by: its primary place's, '' for none."""
    where = primary(found)
    return path_of(where.path) if where else ""


def anchor(lead: Lead) -> str:
    """What a stored lead is looked up by before it is compared: a crack's :func:`file_anchor`, a weed's
    fingerprint."""
    if lead.kind == "weed":
        return str(lead.data.get("fingerprint") or "")
    return file_anchor([p for p in (Place.of(stored) for stored in lead.data.get("places") or ()) if p])


@dataclass(frozen=True)
class Known:
    """A lead the scout stored before, as :func:`sort_out` compares a new finding with it."""

    id: str
    #: Whether a person answered it (accept, decline or snooze): its repeat keeps that answer.
    decided: bool
    first_seen: datetime
    severity: str = "medium"
    #: The area it was found in; '' for a whole repository.
    area: str = ""
    #: Its state: a repeat leaves an expired lead expired, and one graded worse is a new lead.
    state: str = "open"
    #: The job that found it; '' for none recorded.
    job_id: str = ""
    #: A crack's grade as the ledger gave it, one of :data:`GRADES` when it could be read.
    grade: str = ""
    place: Place | None = None
    #: Its claim, as :func:`claim_of` writes it, of its whole crack; for a lead stored before that was kept, of its
    #: title as :func:`title_claim` writes it, and '' when the title may have been cut, so nothing is compared with a
    #: claim not known whole.
    claim: str = ""
    #: Whether :attr:`claim` is of the whole crack (False: of a title, which a finding is compared with as its own
    #: :func:`title_of`).
    whole: bool = True
    #: A weed's :func:`diff_fingerprint`; '' for a crack, or a weed without a diff.
    fingerprint: str = ""
    #: What to write back to a lead stored before places, anchors and fingerprints were kept, so it is read from its
    #: evidence or its diff once; empty for one that holds them.
    patch: Mapping[str, Any] = field(default_factory=dict)

    @classmethod
    def of(cls, row: Mapping[str, Any], read_places: Callable[[str], Sequence[Place]]) -> Known:
        """A stored scout lead (``LeadsRepository.scout_leads``). One stored before #797's places and fingerprints
        is read from its evidence (``read_places``) and its diff, and says what to write back."""
        crack, title = str(row.get("crack") or ""), str(row.get("title") or "")
        stored = row.get("places")
        if isinstance(stored, str):
            stored = read_jsonb_text(stored)
        patch: dict[str, Any] = {}
        if isinstance(stored, list):
            found = [p for p in (Place.of(item) for item in stored) if p]
        else:
            found = list(read_places(str(row.get("evidence") or "")))
        fingerprint = str(row.get("fingerprint") or "")
        if row.get("kind") == "weed":
            if not fingerprint:
                fingerprint = diff_fingerprint(str(row.get("pull") or ""))
                patch = {"fingerprint": fingerprint, "anchor": fingerprint}
        elif not isinstance(stored, list):
            patch = {"places": [p.to_list() for p in found], "anchor": file_anchor(found)}
        return cls(
            id=str(row["id"]),
            decided=bool(row.get("decided")),
            first_seen=row["first_seen"],
            severity=str(row.get("severity") or "medium"),
            area=str(row.get("area") or ""),
            state=str(row.get("state") or "open"),
            job_id=str(row.get("job_id") or ""),
            grade=str(row.get("grade") or ""),
            place=primary(found),
            claim=claim_of(crack) if crack else (title_claim(title) if len(title) < TITLE_LENGTH else ""),
            whole=bool(crack),
            fingerprint=fingerprint,
            patch=patch,
        )


def repeats(lead: Lead, known: Known, area: str) -> bool:
    """Whether ``lead``, just found in ``area``, is ``known`` found again (the module's rules)."""
    if known.state == "expired" and severity_rank(lead.severity) > severity_rank(known.severity):
        return False
    if lead.id == known.id:
        return True
    if lead.kind == "weed":
        mine = str(lead.data.get("fingerprint") or "")
        return bool(mine) and mine == known.fingerprint
    if str(lead.data.get("grade") or "") not in GRADES or known.grade not in GRADES:
        return False
    if known.job_id and known.job_id == str(lead.data.get("job_id") or ""):
        return False
    if severity_rank(lead.severity) > severity_rank(known.severity) or area != known.area:
        return False
    where = primary([p for p in (Place.of(stored) for stored in lead.data.get("places") or ()) if p])
    claim = claim_of(full_claim(lead)) if known.whole else title_claim(title_of(full_claim(lead)))
    return bool(known.claim) and same_place(where, known.place) and claim == known.claim


def full_claim(lead: Lead) -> str:
    """What a lead claims, whole: its crack as the ledger wrote it, never its title, which is cut short."""
    return str(lead.data.get("crack") or lead.title)


@dataclass(frozen=True)
class Repeat:
    """What a job found again, kept on the lead it repeats: which job, what it said, where and on what evidence."""

    lead_id: str
    job_id: str
    claim: str
    grade: str
    places: tuple[tuple[str, int | None, int | None], ...] = ()
    evidence: str = ""

    @classmethod
    def of(cls, lead_id: str, lead: Lead) -> Repeat:
        found = tuple(
            (p.path, p.first, p.last) for p in (Place.of(stored) for stored in lead.data.get("places") or ()) if p
        )
        return cls(
            lead_id,
            str(lead.data.get("job_id") or ""),
            full_claim(lead),
            str(lead.data.get("grade") or ""),
            found,
            str(lead.data.get("evidence") or "")[:1000],
        )

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"job_id": self.job_id, "claim": self.claim, "grade": self.grade}
        if self.places:
            out["places"] = [list(p) for p in self.places]
        if self.evidence:
            out["evidence"] = self.evidence
        return out


def sort_out(found: Sequence[Lead], known: Sequence[Known], limit: int, area: str) -> tuple[list[Lead], list[Repeat]]:
    """What one job, of ``area``, found, against the leads of its repository and kind stored before: the new leads,
    at most ``limit`` and the worst first, and each repeat, with the stored lead it repeats.

    A repeat of several is the repeat of the one a person answered, else of the oldest, so an answer holds for every
    run that makes the same claim at the same place. The rows of one job are never compared with one another: two of
    them are two leads, unless they share one id, when the second is recorded as a repeat of the first."""
    order = sorted(known, key=lambda k: (not k.decided, k.first_seen, k.id))
    new: list[Lead] = []
    taken: set[str] = set()
    again: list[Repeat] = []
    for lead in by_severity(found):
        if lead.id in taken:
            again.append(Repeat.of(lead.id, lead))
            continue
        twin = next((k.id for k in order if repeats(lead, k, area)), None)
        if twin is not None:
            again.append(Repeat.of(twin, lead))
        elif len(new) < limit:
            new.append(lead)
            taken.add(lead.id)
    return new, again
