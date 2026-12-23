"""Scout (docs/leads.md, "The scout"): a local model that keeps finding work, around the clock.

The loop rotates through the repositories enrolled in it, and each area of one
that declares areas, starting a read-only scouting job on each in turn:
``garden`` (one provable weed) and ``kintsugi-trace`` (a ledger of graded
cracks). Every job is pinned to the scout's model, ``background_models.scout``
of the settings document (``false`` until a model is named for it), read
every tick for each repository (an organization may set its own): a pinned
run waits for its model, a free slot of the operator's own server for a
local one, instead of moving to another. A repository whose organization
runs the scout on no model is not scouted. A hosted model is metered and capped like any job,
and each job is held to ``scout.job_budget_usd``.

Its policy is the settings document's ``scout`` section
(:mod:`embry0.settings.sections.scout`), read at the top of every tick, so a
change applies on the next one: which templates run, how many jobs are out at
once and start in a day, each job's hard cap, how often a unit comes back and
how many leads a job adds. A tick takes one snapshot of the settings
documents and reads both this section and the scout's model from it, so a
write that lands during a tick cannot hand it two versions of them
(:func:`tick_settings`). It reads the section per repository: which
templates run on a repository, how often it is scouted again and how
many leads one of its jobs adds follow its organization's layer, and the
deployment's document for the rest. How many jobs are out at once, how many
start in a day and each job's hard cap are the deployment's alone: they bound
what the scout starts and spends across every organization.

When a job finishes, its deliverable becomes leads: one ``weed`` per weed card
and one ``crack`` per ledger row, the worst first and at most
``scout.max_leads_per_job``. The owner proposals feed offers them like every
other lead; a crack below ``break`` and every weed stay on the page instead of
being asked in chat (``embry0.services.proposal_briefs.held``).

A finder closes the leads it no longer sees; the scout cannot, since a model
leaving a finding out of one run is no proof it is gone. So each tick expires
the scout's leads that nobody answered within ``scout.lead_expiry_days`` of
being put on offer, days set per severity (#798): they leave the feed and are
asked no more. A run that finds an expired lead again by the repeat rules
below, graded no worse, records the repeat and leaves it expired; graded
worse, it is a new lead offered at that severity for its days (#797). An
expiry is no decision: what people declined stays apart from what nobody
answered.

Which repositories it reads is ``background.scout`` of the settings document,
read from the same snapshot (#165): a registered, active repository whose
organization's layer or own layer enrolls it, or every one when the
deployment's document does (:mod:`embry0.services.background_scope`). A
repository taken out is not scouted on the next tick, and a scouting job of
it that finishes after that adds no leads.

A unit (repository, area, template) is scouted again after
``scout.revisit_hours``: a model's reading differs run to run, and what it
found before keeps a plain repeat from becoming a second lead
(:mod:`embry0.services.scout_identity`): a crack making the same claim word
for word at the same primary place, graded no worse, and a weed making the
same changes. A repeat moves its lead's ``last_seen``, adds the places it
cites to the lead's and is recorded on it; the lead keeps the words its owners
read and whatever answer they gave it. Anything else is a new lead, which
never overwrites a stored one.
"""

from __future__ import annotations

import asyncio
import re
import string
import uuid
from collections.abc import Awaitable, Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol
from urllib.parse import quote

import structlog

from embry0.orchestration import dispatch_actors
from embry0.services.areas import Area
from embry0.services.background_models import ModelLookup, model_lookup
from embry0.services.background_scope import Enrollment, enrollment
from embry0.services.leads import Lead, by_severity
from embry0.services.scout_identity import (
    Known,
    Place,
    Repeat,
    anchor,
    crack_key,
    diff_fingerprint,
    file_anchor,
    sort_out,
)
from embry0.settings.layers import PerRepository
from embry0.settings.sections.scout import SCOUT, TEMPLATES, ScoutSettings
from embry0.storage.repositories.jobs import OrganizationRemoved

logger = structlog.get_logger(__name__)

#: The actor of every job the loop starts, in ``jobs.dispatched_by`` and the per-actor rate limit.
ACTOR = dispatch_actors.SCOUT
#: Seconds between ticks. Not a setting: what the scout starts is bounded by the
#: section's caps, and a tick only says how soon it looks again, and so how soon
#: a change to the section applies.
TICK_SECONDS = 300.0
#: Statuses after which a job's deliverable is final.
_DONE = frozenset({"completed", "failed", "partial", "cancelled", "expired", "skipped"})
#: Kintsugi grades to lead severities (embry0/workflows/issue_to_pr/specialist_agents.py, Grades).
_GRADES = {"break": "high", "fracture": "medium", "hairline": "low"}
_SIZES = ("small", "medium", "large")
#: What a backslash escapes in Markdown: any ASCII punctuation (CommonMark, "Backslash escapes").
_ESCAPABLE = frozenset(string.punctuation)
#: A pipe that ends a table cell: any pipe not right after a backslash.
_CELL_BOUNDARY = re.compile(r"(?<!\\)\|")
_PATH = re.compile(r"(?<![\w/.-])((?:[\w.-]+/)*[\w.-]+\.[A-Za-z][\w]{0,7})(?::(\d+))?")
#: A cited line or range of a file: ``server.mjs:120``, ``lib/a.py:40-52``, ``app.ts:1031-33``, ``a.py#L40``,
#: ``a.py#L40-L52``, ``a.py:L40``, ``a.py line 40``, ``a.py, lines 40-52``, ``a.py (L40)``, ``a.py (40)``.
_CITED = re.compile(
    r"(?<![\w/.-])((?:[\w.-]+/)*[\w.-]+\.[A-Za-z][\w]{0,7})"
    r"(?:(?:#L|:L?|,?\s+lines?\s+)(\d+)(?:\s*[-–]\s*L?(\d+))?"
    r"|\s*\((?:L|lines?\s*)?(\d+)(?:\s*[-–]\s*L?(\d+))?\))"
)
#: More lines of the file just cited: ``, :140``, ``+ :88``, ``, 90-94``.
_CITED_MORE = re.compile(r"\s*(?:,|;|\+|&|and)\s*(?::(\d+)(?:\s*[-–]\s*(\d+))?|(\d+)\s*[-–]\s*(\d+))")
#: Extensions that make a bare name a file, not ``userInfo.name`` or ``console.log`` in a quoted line.
_FILE_EXTENSIONS = frozenset(
    "py pyi js mjs cjs ts tsx jsx java kt kts go rs rb php cs swift scala c h cpp hpp sql md mdx rst txt "
    "yml yaml json jsonc toml ini cfg conf env lock sh bash ps1 html htm css scss sass less vue svelte xml "
    "gradle properties tf hcl proto graphql csv ipynb dockerfile".split()
)


# ---- what one unit is asked ----


@dataclass(frozen=True)
class Unit:
    repo: str
    #: The area's name, '' for a whole repository.
    area: str
    template: str
    paths: tuple[str, ...] = ()

    @property
    def key(self) -> tuple[str, str, str]:
        return (self.repo.lower(), self.area, self.template)


def units(repo: str, areas: Sequence[Area], templates: Iterable[str]) -> list[Unit]:
    """Each template on each area of ``repo``, or on the whole repository when it declares none."""
    out: list[Unit] = []
    for template in templates:
        if areas:
            out += [Unit(repo, a.name, template, a.paths) for a in areas if a.paths]
        else:
            out.append(Unit(repo, "", template))
    return out


def task(unit: Unit) -> str:
    where = unit.repo
    scope = ""
    if unit.area:
        where = f"the {unit.area} area of {unit.repo}"
        scope = "\n\nLook only under these paths: " + ", ".join(unit.paths) + "."
    if unit.template == "garden":
        return (
            f"Find the one weed in {where} most worth pulling: code that is dead, duplicated or carries "
            "nothing, with the proof, the diff that removes it and the check that shows nothing changed." + scope
        )
    return (
        f"Trace {where}: run its own gates, read the code against its docs, and deliver a ledger of "
        "graded cracks with the evidence for each." + scope
    )


def due(
    candidates: Iterable[Unit],
    last: dict[tuple[str, str, str], datetime],
    now: datetime,
    revisit: Mapping[str, timedelta],
    *,
    head_shas: Mapping[str, str] | None = None,
    last_shas: Mapping[tuple[str, str, str], str] | None = None,
) -> list[Unit]:
    """The units to scout, never-scouted first, then the longest ago; one scouted within its
    repository's ``revisit`` (keyed by ``Unit.repo``) waits. When ``head_shas`` and ``last_shas``
    are supplied, any unit whose repository's current HEAD SHA matches its last non-failed
    scouting run is also skipped (#899)."""
    never = datetime.min.replace(tzinfo=UTC)
    lowered_heads = {repo.lower(): sha for repo, sha in (head_shas or {}).items() if sha}
    waiting: list[Unit] = []
    for u in candidates:
        if last.get(u.key) is not None and now - last[u.key] < revisit[u.repo]:
            continue
        if last_shas:
            current_sha = lowered_heads.get(u.repo.lower())
            if current_sha and last_shas.get(u.key) == current_sha:
                continue
        waiting.append(u)
    return sorted(waiting, key=lambda u: last.get(u.key) or never)


class ScoutHeadReader:
    """Reads each repository's default-branch HEAD commit SHA with an in-memory ETag cache (#899).

    On GitHub, conditional ``If-None-Match`` requests return HTTP 304 when a branch has not
    moved (0 rate-limit cost) and reuse the cached SHA. On GitLab, reads the project's default
    branch tip. Any forge/auth/network failure returns ``None`` (fail-open to ``revisit_hours``).
    """

    _MAX_CACHE = 2048

    def __init__(self, *, organizations: Any, client_for: Callable[[Any], Awaitable[Any]]) -> None:
        self._organizations = organizations
        self._client_for = client_for
        self._cache: dict[str, tuple[str | None, str]] = {}

    @staticmethod
    def _header(resp: Any, name: str) -> str | None:
        headers = getattr(resp, "headers", None)
        if not headers:
            return None
        target = name.lower()
        for k, v in headers.items():
            if str(k).lower() == target and isinstance(v, str) and v:
                return v
        return None

    async def _org_for(self, repo: str) -> Any | None:
        if "/" not in repo:
            return None
        parent = repo.rsplit("/", 1)[0]
        org = await self._organizations.get(parent)
        if org is None and "/" in parent:
            org = await self._organizations.get(repo.split("/", 1)[0])
        if org is None or getattr(org, "status", None) != "active":
            return None
        return org

    async def __call__(self, repo: str) -> str | None:
        try:
            org = await self._org_for(repo)
            if org is None:
                return None
            client = await self._client_for(org)
            if getattr(org, "forge", "github") == "gitlab":
                project = await client.get_project(repo)
                if not isinstance(project, dict):
                    return None
                branch = project.get("default_branch")
                if not isinstance(branch, str) or not branch:
                    return None
                resp = await client.get(
                    client.project_path(repo, f"/repository/branches/{quote(branch, safe='')}"), repo=repo
                )
                if resp.status_code != 200:
                    return None
                body = resp.json()
                sha = (body.get("commit") or {}).get("id") if isinstance(body, dict) else None
                return sha if isinstance(sha, str) and sha else None

            key = repo.lower()
            cached = self._cache.get(key)
            kwargs: dict[str, Any] = {"params": {"per_page": 1}}
            if cached and cached[0]:
                kwargs["extra_headers"] = {"If-None-Match": cached[0]}
            resp = await client.get(f"/repos/{repo}/commits", repo=repo, **kwargs)
            if resp.status_code == 304 and cached is not None:
                return cached[1]
            if resp.status_code in (404, 409, 410):
                self._cache.pop(key, None)
                return None
            if resp.status_code != 200:
                return None
            body = resp.json()
            if not isinstance(body, list) or not body or not isinstance(body[0], dict):
                return None
            sha = body[0].get("sha")
            if not isinstance(sha, str) or not sha:
                return None
            if len(self._cache) >= self._MAX_CACHE and key not in self._cache:
                self._cache.clear()
            self._cache[key] = (self._header(resp, "etag"), sha)
            return sha
        except Exception:  # noqa: BLE001 - fail open so forge hiccups never halt scouting
            logger.debug("scout_head_sha_read_failed", repo=repo, exc_info=True)
            return None


# ---- what a finished job found ----


def row_segments(row: str) -> list[str]:
    """The raw text of each cell of one Markdown table row, split the way GitHub splits a table row (GFM,
    "Tables"): a pipe right after a backslash belongs to its cell, whatever comes before that backslash; every
    other pipe ends a cell. The row's opening and closing pipes hold no cell."""
    text = row.strip()
    segments = _CELL_BOUNDARY.split(text)
    if text.startswith("|"):
        segments = segments[1:]
    if len(segments) > 1 and text.endswith("|") and not text.endswith("\\|"):
        segments = segments[:-1]
    return segments


def cell_text(segment: str) -> str:
    """One cell's text as GitHub renders it: ``\\|`` reads as ``|`` (so ``grep "a\\\\|b"`` holds ``grep "a\\|b"``),
    then its backslash escapes are read (:func:`unescape_inline`)."""
    return unescape_inline(segment.replace("\\|", "|")).strip()


def unescape_inline(text: str) -> str:
    """``text`` with its Markdown backslash escapes read as GitHub renders them (CommonMark, "Backslash escapes"):
    outside a code span ``\\_`` is ``_`` and ``\\\\`` is ``\\``; inside one a backslash is itself. Code spans keep
    their backticks."""
    out: list[str] = []
    i, n = 0, len(text)
    while i < n:
        char = text[i]
        if char == "\\" and i + 1 < n and text[i + 1] in _ESCAPABLE:
            out.append(text[i + 1])
            i += 2
            continue
        if char == "`":
            run_end = i
            while run_end < n and text[run_end] == "`":
                run_end += 1
            closer = _closing_backticks(text, run_end, run_end - i)
            if closer < 0:
                # No closing run of the same length: the backticks are text.
                out.append(text[i:run_end])
                i = run_end
                continue
            out.append(text[i : closer + run_end - i])
            i = closer + run_end - i
            continue
        out.append(char)
        i += 1
    return "".join(out)


def _closing_backticks(text: str, start: int, length: int) -> int:
    """Where the first run of exactly ``length`` backticks at or after ``start`` begins; -1 when there is none."""
    i, n = start, len(text)
    while i < n:
        if text[i] != "`":
            i += 1
            continue
        end = i
        while end < n and text[end] == "`":
            end += 1
        if end - i == length:
            return i
        i = end
    return -1


def _open_run(text: str) -> int:
    """The length of a backtick run in ``text`` that no run of the same length closes after it (an inline code span
    a pipe cut short), 0 when every code span in it closes."""
    i, n = 0, len(text)
    while i < n:
        if text[i] == "\\" and i + 1 < n and text[i + 1] in _ESCAPABLE:
            i += 2
            continue
        if text[i] != "`":
            i += 1
            continue
        end = i
        while end < n and text[end] == "`":
            end += 1
        closer = _closing_backticks(text, end, end - i)
        if closer < 0:
            return end - i
        i = closer + end - i
    return 0


def _rejoin_code_spans(segments: Sequence[str]) -> list[str]:
    """``segments`` with each inline code span a pipe split put back together: a segment that opens a code span
    is joined, pipe and all, to the segments after it up to the one that closes it (``ps aux | grep x``,
    ``if (a || b)``), never across a cell that holds a grade. A span nothing closes leaves its segment as it is."""
    out: list[str] = []
    i = 0
    while i < len(segments):
        joined, j = segments[i], i
        while _open_run(joined) and j + 1 < len(segments) and not _is_grade(cell_text(segments[j + 1])):
            j += 1
            joined = f"{joined}|{segments[j]}"
            if not _open_run(joined):
                break
        if _open_run(joined) and j > i:
            joined, j = segments[i], i
        out.append(joined)
        i = j + 1
    return out


def _clean(text: str) -> str:
    return " ".join(re.sub(r"\*\*|`", "", text).split())


def _paths(text: str) -> tuple[str, ...]:
    seen: dict[str, None] = {}
    for m in _PATH.finditer(text or ""):
        path = m.group(1).lstrip("./")
        if "/" in path or path.rsplit(".", 1)[-1].lower() in _FILE_EXTENSIONS:
            seen.setdefault(path, None)
    return tuple(seen)


def _key_text(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", text.lower()).strip()[:80]


# ---- where a crack's evidence points ----


def _line_range(first: str, last: str | None) -> tuple[int, int]:
    start = int(first)
    if not last:
        return start, start
    end = int(last)
    if end < start and len(last) < len(first):
        # 1031-33: the end names only the digits that change.
        end = int(first[: len(first) - len(last)] + last)
    return (start, end) if end >= start else (start, start)


def places(evidence: str) -> tuple[Place, ...]:
    """Each line or range the evidence cites (``a.py:40``, ``a.py:40-52, :60``), in order; a file it names with
    no line is a place of the whole file."""
    found: dict[Place, None] = {}
    text = evidence or ""
    for m in _CITED.finditer(text):
        path = m.group(1).lstrip("./")
        if "/" not in path and path.rsplit(".", 1)[-1].lower() not in _FILE_EXTENSIONS:
            continue
        first, last = (m.group(2), m.group(3)) if m.group(2) else (m.group(4), m.group(5))
        found.setdefault(Place(path, *_line_range(first, last)), None)
        pos = m.end()
        while more := _CITED_MORE.match(text, pos):
            first, last = (more.group(1), more.group(2)) if more.group(1) else (more.group(3), more.group(4))
            found.setdefault(Place(path, *_line_range(first, last)), None)
            pos = more.end()
    cited = {place.path for place in found}
    for path in _paths(text):
        if path not in cited:
            found.setdefault(Place(path), None)
    return tuple(found)


def parse_ledger(report: str | None) -> list[dict[str, str]]:
    """The kintsugi ledger's rows: ``{id, crack, evidence, grade, seal}``; [] without a ledger.

    A model quotes commands and code in its cells, pipes and all, often unescaped (``ps aux | grep x``,
    ``if (!a || !b)``), and GitHub's table splits such a cell, so each row is read for what its cells say rather
    than where they stand (:func:`_columns`). A row is never dropped: one whose grade cannot be told is kept with
    no grade, for the grade rule of :func:`crack_leads` to place."""
    rows: list[dict[str, str]] = []
    header: list[str] | None = None
    for line in (report or "").splitlines():
        stripped = line.strip()
        if not stripped.startswith("|"):
            if header is not None and rows:
                break
            continue
        segments = row_segments(stripped)
        if header is None:
            lowered = [re.sub(r"[*_`]", "", cell_text(segment)).strip().lower() for segment in segments]
            if "crack" in lowered and "grade" in lowered:
                header = lowered
            continue
        if all(set(cell_text(segment)) <= set("-: ") for segment in segments):
            continue
        row = _columns(header, _rejoin_code_spans(segments))
        if not row.get("grade"):
            # Stray backticks (a quoted ` alone) can join cells across a grade that the plain split reads; that grade
            # stands when its own cell opens no code span.
            plain = _columns(header, segments)
            if plain.get("grade") and not _open_run(plain["grade"]):
                row = plain
        if row.get("crack") and not row.get("grade"):
            logger.info("scout_ledger_row_ungraded", row=row.get("id", "")[:16], cells=len(segments))
        if row.get("crack"):
            rows.append({k: row.get(k, "") for k in ("id", "crack", "evidence", "grade", "seal")})
    return rows


#: A cell that is a grade and nothing else: one grade word, perhaps bold, perhaps with a note in brackets.
_GRADE_CELL = re.compile(
    r"\s*(\*\*|__)?\s*(" + "|".join(_GRADES) + r")\s*(\*\*|__)?\s*(\([^()]*\))?\s*\.?\s*", re.IGNORECASE
)
#: The start of a cell that is a grade with a note after it: a grade word, perhaps bold, then ``-``, ``:``, ``,`` or a
#: dash (``Break - any user can delete``, ``**Break** — confirmed``), never a word it begins (``Break-glass``). A code
#: span is never joined across such a cell.
_GRADE_NOTED = re.compile(
    r"\s*(\*\*|__)?\s*(" + "|".join(_GRADES) + r")\s*(\*\*|__)?\s*(?:-(?![a-z])|[:,\u2013\u2014])", re.IGNORECASE
)
#: The grade word at the start of a grade cell, whatever follows it (``__Break__``, ``Break.``, ``Break(likely)``,
#: ``Break because any user can delete``), never a word or identifier it begins: a letter or digit of any script, a
#: lone underscore, or a hyphen (``-``, U+2010 or U+2011) joined to a word after it gives none (``Breaking``,
#: ``Breakdown``, ``Break2``, ``break_on_error``, ``Break-glass``, ``Break‑glass``), while a closing ``__`` is bold
#: unless a word follows it (``__Break__x`` is not bold).
_GRADE_WORD = re.compile(
    r"\s*(?:\*\*|__)?\s*(" + "|".join(_GRADES) + r")(?![^\W_]|_(?!_(?!\w))|[-\u2010\u2011]\w)", re.IGNORECASE
)


def _is_grade(cell: str) -> bool:
    """Whether a cell reads as a grade: one alone (:data:`_GRADE_CELL`) or one with a note (:data:`_GRADE_NOTED`)."""
    return bool(_GRADE_CELL.fullmatch(cell) or _GRADE_NOTED.match(cell))


#: An inline code span: its backtick run, its text, and a closing run of the same length.
_CODE_SPAN = re.compile(r"(`+)([^`]+)\1")


def _set_aside_code(cell: str) -> str:
    """``cell`` with each code span that starts with a grade word but holds more (`` `break;` ``,
    `` `break_on_error()` ``) replaced by a mark no grade starts with: such a span is code a pipe pushed into the
    grade column, never a grade. A span that holds only a grade (`` `break` ``, `` `**Break**` ``) stays."""

    def code(span: re.Match[str]) -> str:
        text = span.group(2)
        return (
            "\x00" if _GRADE_WORD.match(text.replace("**", "")) and not _GRADE_CELL.fullmatch(text) else span.group(0)
        )

    return _CODE_SPAN.sub(code, cell)


def grade_of(cell: str) -> str:
    """The grade word a grade cell gives, lower-cased; '' for a cell that gives none. Its bold and backticks are set
    aside first, as :func:`_clean` sets them aside (`` `break` ``, ``**`Break`**``), once a code span that holds more
    than a grade is set aside as code (:func:`_set_aside_code`)."""
    found = _GRADE_WORD.match(re.sub(r"\*\*|`", "", _set_aside_code(cell or "")))
    return found.group(1).lower() if found else ""


def _columns(header: Sequence[str], segments: Sequence[str]) -> dict[str, str]:
    """One row's cells under ``header``'s columns.

    The grade is found by what its cell says: the one cell that holds a grade and nothing else. The columns
    before it are read from the left, a pipe the code-span repair left over joining the last of them (the
    evidence) to what follows; the columns after it from the right of the grade, an extra cell past them ignored,
    as GitHub ignores it. With no such cell, or more than one, the row is read as GitHub reads it (extra cells
    ignored, missing ones empty) and keeps a grade only if its grade cell starts with one, a note after it or not
    (``Break - any user can delete``, ``Break because …``). The grade is never read from another column, so a seal
    starting "Break:" stays the seal. A row short of cells keeps its last cells for the columns after the grade, so a
    missing grade costs no seal."""
    cells = [cell_text(segment) for segment in segments]
    if "grade" not in header:
        return dict(zip(header, [*cells, *[""] * len(header)], strict=False))
    at = header.index("grade")
    before, after = header[:at], header[at + 1 :]
    graded = [i for i, cell in enumerate(cells) if _GRADE_CELL.fullmatch(cell)]
    if len(cells) > len(header):
        # A pipe only pushes the grade to the right, so a grade word alone left of the grade column is another
        # column's; one right after an empty cell is the operand of a `||` (`[ -n "$x" ] || break`).
        graded = [i for i in graded if i >= at and segments[i - 1] != ""]
    if len(cells) == len(header):
        # As many cells as columns: read as GitHub shows it, so a cell elsewhere that is only a grade word (evidence
        # `break`, a seal `Break (small)`) never outranks the grade column, whatever that holds.
        graded = []
    if len(graded) == 1:
        g = graded[0]
        left = list(segments[:g])
        if len(left) > len(before) and before:
            left = [*left[: len(before) - 1], "|".join(left[len(before) - 1 :])]
        row = dict(zip(before, [*(cell_text(segment) for segment in left), *[""] * len(before)], strict=False))
        row["grade"] = cells[g]
        row.update(zip(after, [*cells[g + 1 :], *[""] * len(after)], strict=False))
        return row
    if len(cells) < len(header):
        # No grade cell and too few cells: the grade is what is missing, so the cells keep their sides.
        tail = len(after) if len(cells) > len(before) else 0
        row = dict(zip(before, [*cells[: len(cells) - tail], *[""] * len(before)], strict=False))
        row.update(zip(after, [*[""] * (len(after) - tail), *cells[len(cells) - tail :]], strict=False))
        row["grade"] = ""
        return row
    row = dict(zip(header, cells, strict=False))
    # More cells than columns: a pipe may have pushed code or prose into the grade column (`grep -E 'continue|break'`)
    # and the grade past it. While a later cell starts with a grade, the grade column gives one only as a word on its
    # own, as the ledger was always read.
    pushed = (
        len(cells) > len(header)
        and _clean(row["grade"]).lower().split(" ")[0] not in _GRADES
        and any(grade_of(cell) for cell in cells[at + 1 :])
    )
    if pushed or not grade_of(row["grade"]):
        # What stood where the grade belongs is kept with the evidence, never read as a grade.
        if row["grade"] and "evidence" in row:
            row["evidence"] = f"{row['evidence']} | {row['grade']}".strip(" |")
        row["grade"] = ""
    return row


_LABELS = ("weed kind", "weed", "proof", "pull", "check", "catch it next time", "assumptions")
_LABEL = re.compile(
    r"^\s*(?:[-*]\s*)?(?:#{1,4}\s*)?\**\s*(" + "|".join(re.escape(x) for x in _LABELS) + r")\s*\**\s*(?:[-:—]\s*)?",
    re.IGNORECASE,
)


def parse_weed(report: str | None) -> dict[str, str] | None:
    """The weed card's fields (``weed kind``, ``weed``, ``proof``, ``pull``, ``check``); None for no weed."""
    text = report or ""
    if re.search(r"no weeds found", text, re.IGNORECASE) and not re.search(r"^diff --git", text, re.MULTILINE):
        return None
    fields: dict[str, list[str]] = {}
    current: str | None = None
    for line in text.splitlines():
        m = _LABEL.match(line)
        if m and not line.lstrip().startswith(("diff ", "---", "+++", "@@")):
            current = m.group(1).lower()
            fields[current] = [line[m.end() :]]
        elif current is not None:
            fields[current].append(line)
    card = {k: "\n".join(v).strip() for k, v in fields.items()}
    if not card.get("weed"):
        return None
    return card


def crack_leads(repo: str, area: str, job_id: str, report: str | None) -> list[Lead]:
    out: list[Lead] = []
    for row in parse_ledger(report):
        crack = _clean(row["crack"])
        grade = grade_of(row["grade"])
        seal = _clean(row["seal"])
        evidence = _clean(row["evidence"])
        size = next((s for s in _SIZES if re.search(rf"\b{s}\b", seal.lower())), "medium")
        paths = _paths(row["evidence"])
        cited = places(evidence)
        out.append(
            Lead(
                kind="crack",
                repo=repo,
                source_key=crack_key(
                    area, cited, grade, row["crack"], "|".join((row["evidence"], row["grade"], row["seal"]))
                ),
                title=crack[:200],
                summary=f"A {grade or 'graded'} crack the scout found in {repo.split('/', 1)[-1]}: {crack}"[:1000],
                details="\n".join(
                    part
                    for part in (
                        f"Grade: {grade}" if grade else "",
                        f"Evidence: {evidence}" if evidence else "",
                        f"Seal: {seal}" if seal else "",
                        f"Found by scout job {job_id}.",
                    )
                    if part
                ),
                action="Mend it: the agents fix what the crack names and open a pull request",
                severity=_GRADES.get(grade, "medium"),
                effort=size,
                paths=paths,
                data={
                    "job_id": job_id,
                    "template": "kintsugi-trace",
                    "grade": grade,
                    "evidence": evidence,
                    "seal": seal,
                    "places": [place.to_list() for place in cited],
                    "crack": row["crack"],
                    "anchor": file_anchor(cited),
                },
            )
        )
    return by_severity(out)


def weed_leads(repo: str, area: str, job_id: str, report: str | None) -> list[Lead]:
    card = parse_weed(report)
    if card is None:
        return []
    weed = _clean(card["weed"])
    kind = _clean(card.get("weed kind", ""))
    pull = card.get("pull", "")
    diff = re.search(r"```diff\n(.*?)```", pull, re.DOTALL)
    diff_text = diff.group(1) if diff else pull
    paths = tuple(dict.fromkeys(re.findall(r"^diff --git a/(\S+)", diff_text, re.MULTILINE))) or _paths(weed)
    pull = diff_text[:6000]
    fingerprint = diff_fingerprint(pull)
    where = ",".join(sorted(paths)) or _key_text(weed)
    return [
        Lead(
            kind="weed",
            repo=repo,
            # A weed is its changes: two weeds in one file are two leads, and one never takes the other's id.
            source_key=f"{area}:{where}:{fingerprint}" if fingerprint else f"{area}:{where}",
            title=f"Weed: {weed}"[:200],
            summary=f"The scout found a weed in {repo.split('/', 1)[-1]}"
            + (f" ({kind})" if kind else "")
            + f": {weed}",
            details="\n".join(
                part
                for part in (
                    f"Kind: {kind}" if kind else "",
                    f"Proof: {_clean(card.get('proof', ''))[:1500]}" if card.get("proof") else "",
                    f"Check: {_clean(card.get('check', ''))[:500]}" if card.get("check") else "",
                    f"Found by scout job {job_id}.",
                )
                if part
            ),
            action="Pull it: the agents apply the checked diff, change no behavior, and open a pull request",
            severity="low",
            effort="small",
            paths=paths,
            data={
                "job_id": job_id,
                "template": "garden",
                "weed_kind": kind,
                "pull": pull,
                "fingerprint": fingerprint,
                "anchor": fingerprint,
            },
        )
    ]


def leads_of(template: str, repo: str, area: str, job_id: str, report: str | None) -> list[Lead]:
    """Everything a finished job found, the worst first; :func:`sort_out` caps the new ones."""
    return weed_leads(repo, area, job_id, report) if template == "garden" else crack_leads(repo, area, job_id, report)


# ---- the loop ----


class _Runs(Protocol):
    async def record(self, *, job_id: str, repo: str, area: str, template: str, now: datetime) -> None: ...
    async def last_dispatched(self) -> dict[tuple[str, str, str], datetime]: ...
    async def dispatched_since(self, since: datetime) -> int: ...
    async def unharvested(self) -> list[dict[str, Any]]: ...
    async def harvested(self, job_id: str, *, leads: int, now: datetime) -> None: ...


class _Jobs(Protocol):
    async def create(self, **kwargs: Any) -> str: ...
    async def update(self, job_id: str, **kwargs: Any) -> Any: ...
    async def get(self, job_id: str) -> dict[str, Any] | None: ...


class _Leads(Protocol):
    async def scout_leads(
        self, repo: str, kind: str, template: str, anchors: Sequence[str]
    ) -> list[dict[str, Any]]: ...
    async def annotate(self, patches: Mapping[str, Mapping[str, Any]]) -> None: ...
    async def add(self, leads: Sequence[Lead], *, now: datetime, areas: dict[str, str | None] | None = None) -> int: ...
    async def seen_again(self, found: Mapping[str, Sequence[Mapping[str, Any]]], *, now: datetime) -> None: ...


@dataclass(frozen=True)
class TickSettings:
    """What one tick of the scout reads, all from one snapshot of the settings documents."""

    #: The ``scout`` section, read per repository.
    section: PerRepository[ScoutSettings]
    #: ``repo -> model`` every scouting job of that repository is pinned to (``background_models.scout``,
    #: per repository); '' leaves the repository unscouted.
    models: ModelLookup
    #: Which repositories the scout reads (``background.scout``, per repository).
    enrollment: Enrollment


#: The scout's key of the settings document's ``background`` section.
SCOPE = "scout"


def tick_settings(store: Any) -> Callable[[], Awaitable[TickSettings]]:
    """The reader the scout is built with: each call takes one snapshot of the settings documents
    (``store.snapshot()``) and reads the ``scout`` section, ``background_models.scout`` and
    ``background.scout`` from it."""

    async def read() -> TickSettings:
        snapshot = await store.snapshot()
        return TickSettings(
            section=snapshot.scoped(SCOUT), models=model_lookup(snapshot, "scout"), enrollment=enrollment(snapshot)
        )

    return read


class _ScoutLeads(_Leads, Protocol):
    async def expire(
        self, *, before: Mapping[str, datetime], now: datetime, templates: Collection[str]
    ) -> list[dict[str, Any]]: ...


@dataclass
class ScoutLoop:
    #: What a tick reads, from one snapshot of the settings documents, at the top of every tick:
    #: ``tick_settings(store)`` in production.
    settings: Callable[[], Awaitable[TickSettings]]
    runs: _Runs
    jobs: _Jobs
    leads: _ScoutLeads
    #: The registered, active repositories; the tick reads those enrolled in the scout.
    repos: Callable[[], Awaitable[list[str]]]
    #: A repository's areas; [] when it declares none or cannot be read.
    areas_for: Callable[[str], Awaitable[list[Area]]]
    #: The executor's dispatch gate for an actor: None to go, else the refusal.
    ask_gate: Callable[[], Awaitable[Any]]
    #: Starts a created job on the executor (and writes its audit row).
    submit: Callable[[str, Unit, str], Awaitable[None]]
    #: Reads a repository's default-branch HEAD commit SHA; None skips SHA gating (#899).
    head_sha_for: Callable[[str], Awaitable[str | None]] | None = None
    #: Renders bounded repo-scoped decision memory rules for scout prompts (#897); None disables injection.
    memories_for: Callable[[str, str | None], Awaitable[str]] | None = None
    clock: Callable[[], datetime] = field(default=lambda: datetime.now(UTC))
    #: Whether the last tick could start jobs (``max_in_flight`` above 0); None before the first.
    _starting: bool | None = field(default=None, init=False, repr=False)
    #: Whether the last dispatch found a model for any repository in scope; None before the first.
    _modelled: bool | None = field(default=None, init=False, repr=False)

    async def harvest(self, read: TickSettings | None = None, scope: Sequence[str] | None = None) -> int:
        """Turn every finished scouting job into leads, once, at most its repository's
        ``max_leads_per_job`` new ones each; how many new leads were stored. What a job found again
        (``scout_identity.sort_out``) moves only the ``last_seen`` of the lead stored before.

        A job of a repository no longer in the scout's scope (``scope``, else read now) is marked read
        with no leads: the operator took the repository out.
        """
        if read is None:
            read = await self.settings()
        if scope is None:
            scope = await self.scope(read)
        in_scope = {repo.lower() for repo in scope}
        stored = 0
        now = self.clock()
        for run in await self.runs.unharvested():
            job = await self.jobs.get(str(run["job_id"]))
            status = str((job or {}).get("status") or "")
            if job is not None and status not in _DONE:
                continue
            found: list[Lead] = []
            if job is not None and status == "completed":
                found = leads_of(
                    str(run["template"]),
                    str(run["repo"]),
                    str(run.get("area") or ""),
                    str(run["job_id"]),
                    job.get("result_summary"),
                )
            if found and str(run["repo"]).lower() not in in_scope:
                logger.info(
                    "scout_harvest_dropped",
                    job_id=run["job_id"],
                    repo=run["repo"],
                    leads=len(found),
                    reason="the repository left background.scout",
                )
                found = []
            added = 0
            again: list[Repeat] = []
            if found:
                rows = await self.leads.scout_leads(
                    str(run["repo"]), found[0].kind, str(run["template"]), sorted({anchor(lead) for lead in found})
                )
                known = [Known.of(row, places) for row in rows]
                # A lead stored before places and fingerprints were kept is read from its evidence once.
                patches = {k.id: k.patch for k in known if k.patch}
                if patches:
                    await self.leads.annotate(patches)
                area_name = str(run.get("area") or "")
                cap = read.section.repo(str(run["repo"])).max_leads_per_job
                new, again = sort_out(found, known, cap, area_name)
                if new:
                    added = await self.leads.add(new, now=now, areas={lead.id: area_name or None for lead in new})
                if again:
                    # A repeat is no new lead, and what it found is kept on the lead it repeats, one this job just
                    # added included: its places join the lead's, its job and claim are recorded.
                    kept: dict[str, list[dict[str, Any]]] = {}
                    for repeat in again:
                        kept.setdefault(repeat.lead_id, []).append(repeat.to_dict())
                    await self.leads.seen_again(kept, now=now)
            await self.runs.harvested(str(run["job_id"]), leads=added, now=now)
            stored += added
            logger.info("scout_harvested", job_id=run["job_id"], status=status or "gone", leads=added, again=len(again))
        return stored

    async def scope(self, read: TickSettings) -> list[str]:
        """The repositories the scout reads this tick: the registered ones ``read`` enrolls in it."""
        return read.enrollment.scope(SCOPE, await self.repos())

    async def dispatch(self, read: TickSettings | None = None, scope: Sequence[str] | None = None) -> list[str]:
        """Start the most overdue units while fewer than ``max_in_flight`` scouting jobs are out,
        and fewer than ``max_jobs_per_day`` started in the last 24 hours (the deployment's), each
        pinned to its repository's model; a repository with none is not scouted. Each repository
        runs its own ``templates`` and waits its own ``revisit_hours``. Only the repositories in
        ``scope`` (else read now) are scouted."""
        if read is None:
            read = await self.settings()
        section, lookup = read.section, read.models
        policy = section.deployment()
        in_flight = len(await self.runs.unharvested())
        room = policy.max_in_flight - in_flight
        if room <= 0:
            return []
        now = self.clock()
        if policy.max_jobs_per_day is not None:
            room = min(room, policy.max_jobs_per_day - await self.runs.dispatched_since(now - timedelta(days=1)))
            if room <= 0:
                return []
        if scope is None:
            scope = await self.scope(read)
        modelled = {repo: lookup(repo).strip() for repo in scope}
        modelled = {repo: model for repo, model in modelled.items() if model}
        if bool(modelled) != self._modelled:
            if self._modelled is not None or not modelled:
                logger.info(
                    "scout_models" if modelled else "scout_no_model",
                    repos=len(modelled),
                    reason="background_models.scout names no model for them"
                    if scope
                    else "background.scout enrolls no registered repository",
                )
            self._modelled = bool(modelled)
        open_counts: dict[str, int] = {}
        count_fn = getattr(self.leads, "open_scout_lead_counts", None)
        if count_fn is not None and modelled:
            capped_repos = [r for r in modelled if section.repo(r).max_open_leads_per_repo is not None]
            if capped_repos:
                try:
                    open_counts = await count_fn(capped_repos, templates=TEMPLATES)
                except Exception:  # noqa: BLE001 - fail open if backlog count read errors
                    logger.warning("scout_open_lead_counts_failed", exc_info=True)
                    open_counts = {}
        candidates: list[Unit] = []
        revisit: dict[str, timedelta] = {}
        skip_unchanged: dict[str, bool] = {}
        for repo in modelled:
            own = section.repo(repo)
            backlog_cap = own.max_open_leads_per_repo
            if backlog_cap is not None and open_counts.get(repo.lower(), 0) >= backlog_cap:
                logger.info(
                    "scout_skipped_lead_backlog",
                    repo=repo,
                    open_leads=open_counts.get(repo.lower(), 0),
                    cap=backlog_cap,
                )
                continue
            try:
                areas = await self.areas_for(repo)
            except Exception:  # noqa: BLE001 - a repository we cannot read is scouted whole
                areas = []
            candidates += units(repo, areas, own.templates)
            revisit[repo] = timedelta(hours=own.revisit_hours)
            skip_unchanged[repo] = own.skip_unchanged_commits

        # Filter by revisit_hours FIRST so we only poll the forge for repos that actually
        # have at least one time-due unit (#899 review fix).
        last_dispatched = await self.runs.last_dispatched()
        time_due = due(candidates, last_dispatched, now, revisit)
        head_shas: dict[str, str] = {}
        if time_due and self.head_sha_for is not None:
            for repo in dict.fromkeys(u.repo for u in time_due if skip_unchanged.get(u.repo, True)):
                try:
                    sha = await self.head_sha_for(repo)
                except Exception:  # noqa: BLE001 - fail open on forge read error
                    logger.debug("scout_head_sha_failed", repo=repo, exc_info=True)
                    sha = None
                if sha:
                    head_shas[repo] = sha
        last_shas: dict[tuple[str, str, str], str] = {}
        if head_shas:
            last_shas_fn = getattr(self.runs, "last_scouted_shas", None)
            if last_shas_fn is not None:
                try:
                    last_shas = await last_shas_fn()
                except Exception:  # noqa: BLE001 - fail open on DB read error
                    logger.warning("scout_last_shas_failed", exc_info=True)
                    last_shas = {}
        ready_units = (
            due(time_due, last_dispatched, now, revisit, head_shas=head_shas, last_shas=last_shas)
            if head_shas and last_shas
            else time_due
        )
        started: list[str] = []
        for unit in ready_units:
            if len(started) >= room:
                break
            refusal = await self.ask_gate()
            if refusal is not None:
                logger.info("scout_gate_refused", reason=getattr(refusal, "message", str(refusal))[:200])
                break
            try:
                job_id = await self._start(unit, now, policy, modelled[unit.repo], head_sha=head_shas.get(unit.repo))
            except OrganizationRemoved as exc:
                # #721: logged where the job store refused it; the next unit, of another repository, still starts.
                logger.info("scout_skipped_organization_removed", repo=unit.repo, owner=exc.owner)
                continue
            started.append(job_id)
        return started

    async def _start(
        self,
        unit: Unit,
        now: datetime,
        policy: ScoutSettings,
        model: str,
        *,
        head_sha: str | None = None,
    ) -> str:
        text = task(unit)
        if self.memories_for is not None:
            try:
                memory_block = await self.memories_for(unit.repo, unit.area or None)
            except Exception:  # noqa: BLE001 - fail open into scout prompt
                logger.warning("scout_decision_memory_load_failed", repo=unit.repo, area=unit.area, exc_info=True)
                memory_block = ""
            if memory_block:
                text = f"{text}\n\n{memory_block}"
        pipeline_config: dict[str, Any] = {
            # A pin, not a preference: with every local slot taken the run waits for one.
            "agent_models_override": {"*": model},
            "max_budget_usd": policy.job_budget_usd,
            "budget_overrun_mode": "hard",
            "actor": ACTOR,
        }
        if head_sha:
            pipeline_config["scout_head_sha"] = head_sha
        job_id = await self.jobs.create(
            repo=unit.repo,
            task=text,
            context={"type": "git", "repo": unit.repo},
            pipeline_template=unit.template,
            pipeline_config=pipeline_config,
            trace_id=f"trc-{uuid.uuid4().hex[:12]}",
            dispatched_by=ACTOR,
        )
        await self.jobs.update(job_id, job_kind="analysis", **({"area": unit.area} if unit.area else {}))
        await self.runs.record(job_id=job_id, repo=unit.repo, area=unit.area, template=unit.template, now=now)
        await self.submit(job_id, unit, text)
        logger.info("scout_started", job_id=job_id, repo=unit.repo, area=unit.area, template=unit.template, model=model)
        return job_id

    async def tick(self, read: TickSettings | None = None) -> dict[str, Any]:
        """One pass with the policy and the models read now (or ``read``, read by the caller this
        tick): one snapshot of the settings documents, which harvest and dispatch read per repository,
        with the repositories enrolled in the scout listed once.

        Finished jobs are read into leads whatever the policy; new jobs start
        only with the deployment's ``max_in_flight`` above 0, and only on a
        repository with a model.
        """
        if read is None:
            read = await self.settings()
        starting = read.section.deployment().max_in_flight > 0
        if starting != self._starting:
            # The first tick says only a pause: start() has said the scout is on.
            if self._starting is not None or not starting:
                logger.info("scout_starting" if starting else "scout_paused", reason="scout.max_in_flight")
            self._starting = starting
        scope = await self.scope(read)
        await self.expire(read)
        harvested = await self.harvest(read, scope)
        started = await self.dispatch(read, scope) if starting else []
        return {"harvested_leads": harvested, "started": started}

    async def expire(self, read: TickSettings | None = None) -> int:
        """Expire the scout's open leads nobody answered within the deployment's ``scout.lead_expiry_days`` for
        their severity, whichever repository they are of and whether or not it is still scouted; how many. None
        expire while the key is null, and no lead of a severity it sets to null."""
        if read is None:
            read = await self.settings()
        days = read.section.deployment().lead_expiry_days
        if not days:
            return 0
        now = self.clock()
        before: dict[str, datetime] = {s: now - timedelta(days=n) for s, n in days.items() if n is not None}
        expired = await self.leads.expire(before=before, now=now, templates=TEMPLATES) if before else []
        if expired:
            logger.info(
                "scout_leads_expired",
                leads=len(expired),
                by_severity={s: sum(1 for r in expired if r["severity"] == s) for s in sorted(before)},
                repos=sorted({str(r["repo"]) for r in expired}),
                reason="nobody answered them",
            )
        return len(expired)

    async def start(self) -> None:  # pragma: no cover - exercised by the app
        """Tick for ever; the sections are read every tick, so a change to either needs no restart."""
        logger.info("scout_on", models="background_models.scout, read every tick")
        while True:
            try:
                await self.tick()
            except Exception:  # noqa: BLE001 - the loop goes on
                logger.warning("scout_tick_failed", exc_info=True)
            await asyncio.sleep(TICK_SECONDS)
