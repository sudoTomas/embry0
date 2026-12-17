"""Done when: the finish line a coding job works to (spec 2026-10-26, done when).

docs/superpowers/specs/2026-10-26-done-when-design.md. Triage drafts, for a
code job, 2-5 checkable conditions with how each is shown, plus what is out of
scope (``done_when_guide``); a ticket's own acceptance criteria are the base,
and the fallback when triage gives none. A person can replace the list on the
job page. The developer (or the Slopmaster) gets it as its contract, with
pacing, and ends its final JSON with a report on each item; embry0 reads that
report strictly (``check_report``). Review and QA judge against the same list.

Which ticket headings hold a ticket's criteria, how many times an unmet
report sends the work back, and what the job does once they are spent
(``on_unmet``), are the settings document's ``done_when`` section
(``embry0.settings.sections.done_when``), as the job read it when it started
(``embry0.services.job_settings``). The functions here take them as
arguments, so none of them can fall back to a value of its own.

The list is one JSON object, on ``jobs.done_when`` (migration 120) and on
``state["done_when"]``::

    {"items": [{"id": "d1", "done": "...", "shown_by": "..."}],
     "out_of_scope": ["..."], "source": "triage"|"ticket"|"person",
     "edited_by": None, "edited_at": None, "report": None}

Verification runs (spec 2026-12-10, section 9.3): an item may carry
``"checked_by": "verification_run"``, set by triage, by a person, or by the
repository's ``verification_runs.covers`` phrases (:func:`mark_covered`), once,
when ``plan_route`` stores a list no person wrote. The stored list decides
from then on: a person who removes the mark takes the item back, and nothing
marks it again. While the job's verification runs are on, the developer does not report
such an item: :func:`check_report` leaves it out of ``unmet`` and records it
in ``pending_verification``, and the run's verdict decides it
(:func:`apply_verdict`). With them off, it is an item like any other.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from datetime import UTC, datetime
from typing import Any

import structlog

logger = structlog.get_logger(__name__)

#: The most items a list keeps; triage is asked for 2-5.
MAX_ITEMS = 6
#: The most out-of-scope lines a list keeps.
MAX_OUT_OF_SCOPE = 6
#: Bounds on each written field, so a list stays a list.
ITEM_CHARS = 300
EVIDENCE_CHARS = 500
#: The key of the developer's report in its final JSON.
REPORT_KEY = "done_when"
SOURCES = ("triage", "ticket", "person")
#: The one value of an item's ``checked_by``: the job's verification run shows it (spec 2026-12-10, section 9.3).
CHECKED_BY_RUN = "verification_run"

_BULLET = re.compile(r"^\s*(?:[-*+]|\d+[.)]|\[[ xX]\])\s+(?:\[[ xX]\]\s+)?(?P<text>.+?)\s*$")
_SHOWN_SPLIT = re.compile(r"\s+(?:—|–|--|\|)\s+")

_GUIDE_HEAD = """\
## Done when

For every code job, set `done_when`: the finish line the developer works to,
and the list review and QA judge the change against. Without it a developer
does not know when to stop.
  "done_when": {
    "items": [{"done": "<a condition>", "shown_by": "<how it is shown>"}],
    "out_of_scope": ["<what this job does not take on>"]
  }
Rules:
- 2 to 5 items. Each is a condition a reviewer can check from the branch or
  the pull request, with how it is shown: a named test passes, a command
  prints something, a log line appears, a document says something, a written
  diagnosis names the cause with its evidence.
"""
_GUIDE_TAIL = """\
  keep their meaning, add `shown_by`, add none of your own beyond what the
  task asks.
- A diagnose or investigate task ends in a deliverable that can be reached,
  e.g. {"done": "the cause is written down with the log and code evidence
  that shows it, or 'cannot tell' with what is missing", "shown_by": "a
  section in the pull request description"}, plus the fix when the task asks
  for one. Never an open-ended "investigate X".
- out_of_scope names the nearby work this job must not take on (other
  services, refactors, "while I'm here" changes), 0 to 4 lines.
- Plain words, no ids. Omit `done_when` for jobs that are not code."""


def _headings_phrase(ticket_sections: Sequence[str]) -> str:
    """``"A"``, ``"A" or "B"``, ``"A", "B" or "C"``: the headings as triage is told them."""
    quoted = [f'"{heading}"' for heading in ticket_sections]
    return quoted[0] if len(quoted) == 1 else ", ".join(quoted[:-1]) + f" or {quoted[-1]}"


def done_when_guide(ticket_sections: Sequence[str]) -> str:
    """The triage prompt's "Done when" section, naming the ticket headings that hold a ticket's criteria."""
    article = "an" if ticket_sections[0][:1].lower() in "aeiou" else "a"
    line = f"- When the task has {article} {_headings_phrase(ticket_sections)} section, those are your items:\n"
    return _GUIDE_HEAD + line + _GUIDE_TAIL


def _text(value: Any, limit: int) -> str:
    text = " ".join(str(value or "").split())
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def _items(raw: Iterable[Any]) -> list[dict[str, str]]:
    items: list[dict[str, str]] = []
    for entry in raw:
        if isinstance(entry, Mapping):
            done = _text(entry.get("done") or entry.get("condition") or entry.get("text"), ITEM_CHARS)
            shown = _text(entry.get("shown_by") or entry.get("shown") or entry.get("how"), ITEM_CHARS)
        elif isinstance(entry, str):
            done, _, shown = (part.strip() for part in _split_shown(entry))
            done, shown = _text(done, ITEM_CHARS), _text(shown, ITEM_CHARS)
        else:
            continue
        if done:
            item = {"id": f"d{len(items) + 1}", "done": done, "shown_by": shown}
            if isinstance(entry, Mapping) and entry.get("checked_by") == CHECKED_BY_RUN:
                item["checked_by"] = CHECKED_BY_RUN
            items.append(item)
        if len(items) == MAX_ITEMS:
            break
    return items


def _split_shown(line: str) -> tuple[str, str, str]:
    """``condition — how it is shown`` as (condition, separator, shown); no separator, no shown."""
    match = _SHOWN_SPLIT.search(line)
    if match is None:
        return line, "", ""
    return line[: match.start()], match.group(0), line[match.end() :]


def _scope(raw: Any) -> list[str]:
    if not isinstance(raw, list | tuple):
        return []
    lines = [_text(line, ITEM_CHARS) for line in raw if isinstance(line, str)]
    return [line for line in lines if line][:MAX_OUT_OF_SCOPE]


def parse_done_when(raw: Any, *, source: str = "triage") -> dict[str, Any] | None:
    """A done-when list from what triage (or a person) gave, or None when it holds no item.

    Lenient on shape: an item may be an object (``done``/``shown_by``) or a
    line ``condition — how it is shown``; a bare list is the items. Ids are
    renumbered ``d1``..``dn`` so a report can name them.
    """
    if isinstance(raw, list | tuple):
        raw = {"items": raw}
    if not isinstance(raw, Mapping):
        return None
    entries = raw.get("items")
    items = _items(entries if isinstance(entries, list | tuple) else ())
    if not items:
        return None
    return {
        "items": items,
        "out_of_scope": _scope(raw.get("out_of_scope")),
        "source": source if source in SOURCES else "triage",
        "edited_by": None,
        "edited_at": None,
        "report": None,
    }


def _has_bullet(section: str) -> bool:
    return any(_BULLET.match(line) for line in section.splitlines())


def ticket_criteria(task: str, headings: Sequence[str]) -> str:
    """The ticket's own criteria, as written: the one rule the ticket's list and review read them by.

    ``headings`` are the job's ``done_when.ticket_sections``. The first
    section, in the order of ``headings`` and then of the ticket, that lists
    a bullet; else the first of them with any text (criteria written as
    prose still reach review); else ``""``.
    """
    from embry0.workflows.issue_to_pr.evidence import sections_under

    filled = ""
    for heading in headings:
        for section in sections_under(task or "", heading):
            if _has_bullet(section):
                return section
            filled = filled or section
    return filled


def from_ticket(task: str, *, ticket_sections: Sequence[str]) -> dict[str, Any] | None:
    """The bullets of the ticket's criteria (``ticket_criteria``) as a list (``source: ticket``), or None."""
    section = ticket_criteria(task, ticket_sections)
    lines = [m.group("text") for line in section.splitlines() if (m := _BULLET.match(line))]
    return parse_done_when({"items": lines}, source="ticket") if lines else None


def resolve(triage_raw: Any, task: str, *, ticket_sections: Sequence[str]) -> dict[str, Any] | None:
    """Triage's list when it gave a usable one, else the ticket's own criteria (``from_ticket``), else None."""
    return parse_done_when(triage_raw, source="triage") or from_ticket(task, ticket_sections=ticket_sections)


def edited(raw: Any, *, by: str, now: datetime | None = None) -> dict[str, Any] | None:
    """A person's list: their items, no report (the old one named other ids)."""
    parsed = parse_done_when(raw, source="person")
    if parsed is None:
        return None
    return {**parsed, "edited_by": by, "edited_at": (now or datetime.now(UTC)).isoformat()}


def as_list(value: Any) -> dict[str, Any] | None:
    """A ``jobs.done_when`` value as a dict: the pool may hand JSONB back as text."""
    if isinstance(value, str):
        from embry0.storage.database import read_jsonb_text

        try:
            value = read_jsonb_text(value)  # as the codec reads it, not a second copy (#597)
        except ValueError:
            return None
    return dict(value) if isinstance(value, Mapping) and items_of(value) else None


async def current(jobs_repo: Any, job_id: str, fallback: Any) -> dict[str, Any] | None:
    """The job's list as it stands on its row (a person may have edited it), else ``fallback``.

    Read at the start of every coding run, so the next run works to an edit.
    A row that cannot be read keeps ``fallback``: the list never blocks a run.
    A row holding a value too deep to read (#527) is not that: its list may
    be anything, so the read's error is raised.
    """
    from embry0.storage.database import StoredValueTooDeep

    if jobs_repo is not None and job_id:
        try:
            row = await jobs_repo.get(job_id)
        except StoredValueTooDeep:
            raise
        except Exception:  # noqa: BLE001 - the state's copy serves
            row = None
        stored = as_list(row.get("done_when")) if isinstance(row, Mapping) else None
        if stored is not None:
            return stored
    return as_list(fallback)


async def person_list(jobs_repo: Any, job_id: str, fallback: Any) -> dict[str, Any] | None:
    """The list a person set on the job, or None when the list (if any) is not theirs."""
    found = await current(jobs_repo, job_id, fallback)
    return found if found is not None and found.get("source") == "person" else None


_ARTICLE = re.compile(r"^(?:the|a|an)\s+")
_CLAUSES = re.compile(r"[,;:()\[\]]|\s+(?:and|or|—|–|-)\s+", re.IGNORECASE)


def _normal(text: str) -> str:
    """``text`` as a covers phrase is compared with it: lower case, one space between words, no leading article,
    no closing punctuation or quotes."""
    text = " ".join(str(text or "").lower().split()).strip(" .!?'\"`")
    return _ARTICLE.sub("", text)


def _clauses(text: str) -> set[str]:
    """``text`` whole, and each clause of it (split at commas, semicolons, colons, brackets, and, or, a dash),
    normalized."""
    parts = {_normal(text), *(_normal(part) for part in _CLAUSES.split(str(text or "")))}
    return {part for part in parts if part}


def covered_by(item: Mapping[str, Any], covers: Sequence[str]) -> bool:
    """Whether ``item`` names one of ``covers`` (spec 2026-12-10, 9.3): its ``done`` or its ``shown_by``, whole or
    one of its clauses, is the phrase, compared normalized. A phrase that is only a word inside the text is not:
    ``covers: [tests]`` does not mark "Add tests for the parser", which a run of the check does not show."""
    phrases = {_normal(phrase) for phrase in covers} - {""}
    return bool(phrases & (_clauses(item.get("done") or "") | _clauses(item.get("shown_by") or "")))


def mark_covered(done_when: Any, covers: Sequence[str]) -> dict[str, Any] | None:
    """``done_when`` with each item that names one of ``covers`` (:func:`covered_by`) marked as checked by the
    verification run; unchanged when no phrase is given or any item is marked already (triage or a person
    chose).

    The repository's ``verification_runs.covers``, as the job read it when it started (spec 2026-12-10, 9.3).
    ``plan_route`` applies it once, to the list triage drafted or the ticket gave, as it stores it; never to a
    person's list, nor to a list as a run reads it, so an item a person took back stays theirs.
    """
    listed = as_list(done_when) if not isinstance(done_when, Mapping) else dict(done_when)
    items = items_of(listed)
    if not listed or not items or not covers or any(i.get("checked_by") for i in items):
        return listed
    marked = [{**item, "checked_by": CHECKED_BY_RUN} if covered_by(item, covers) else item for item in items]
    return {**listed, "items": marked}


def checked_by_run(item: Mapping[str, Any]) -> bool:
    return item.get("checked_by") == CHECKED_BY_RUN


def items_of(done_when: Any) -> list[dict[str, Any]]:
    """The list's items, or [] for a job without one."""
    if not isinstance(done_when, Mapping):
        return []
    raw = done_when.get("items")
    if not isinstance(raw, list):
        return []
    return [dict(i) for i in raw if isinstance(i, Mapping) and i.get("id") and i.get("done")]


def _item_line(item: Mapping[str, Any]) -> str:
    shown = f" (shown by: {item['shown_by']})" if item.get("shown_by") else ""
    return f"- [{item['id']}] {item['done']}{shown}"


#: What a job does once its retries are spent, by ``done_when.on_unmet``: alone, and after "then".
_THEN: dict[str, tuple[str, str]] = {
    "pause": ("pauses the job", "pauses the job"),
    "review": ("hands the work to review as it stands", "hands it to review as it stands"),
    "fail": ("fails the job", "fails the job"),
}


def sent_back(retries: int, on_unmet: str) -> str:
    """What an unmet report does: "sends the work back once, then pauses the job".

    ``retries`` is the job's ``done_when.retries`` and ``on_unmet`` what it
    does once they are spent (``pause``, ``review`` or ``fail``).
    """
    alone, after = _THEN[on_unmet]
    if retries <= 0:
        return alone
    times = "once" if retries == 1 else f"up to {retries} times"
    return f"sends the work back {times}, then {after}"


def after_retries(retries: int) -> str:
    """How a pause says the retries are spent: " after a retry", " after 2 retries", or nothing for none."""
    if retries <= 0:
        return ""
    return " after a retry" if retries == 1 else f" after {retries} retries"


def contract(
    done_when: Any, *, retries: int, on_unmet: str, followup: str | None = None, verified: bool = False
) -> str:
    """The developer's prompt section: the list as its contract, how it finishes, and the report it ends with.

    ``retries`` is the job's ``done_when.retries``: how many times an unmet
    report sends the work back; ``on_unmet`` what the job then does, as it
    will do it (``nodes._done_when.unmet_action``). ``verified``: the job's
    verification runs are on, so an item they check needs no report.
    """
    items = items_of(done_when)
    if not items:
        return ""
    lines = ["## Done when (your finish line)", "This job is done when every item below holds:"]
    lines += [
        _item_line(i)
        + (" [checked by embry0's verification run: do not report it]" if verified and checked_by_run(i) else "")
        for i in items
    ]
    scope = (done_when or {}).get("out_of_scope") or []
    if scope:
        lines.append("Out of scope (do not take these on):")
        lines += [f"- {s}" for s in scope]
    lines += [
        "Work to this list, not beyond it. Pace yourself against your turn budget: by half of it commit "
        "what you have; by three quarters stop exploring and finish against the list; as soon as every "
        "item holds, commit, push and stop.",
        f'End your final JSON with "{REPORT_KEY}": one entry per item, '
        '[{"id": "d1", "met": true, "evidence": "<the test, command output, file or section that shows it>"}]. '
        "Say met: false, with what is missing, for any item you did not reach. embry0 checks this report: "
        f"an unmet or unreported item {sent_back(retries, on_unmet)}.",
    ]
    if followup:
        lines += ["", followup]
    return "\n".join(lines)


def pacing_line(max_turns: int) -> str:
    """The turn-budget note's pacing, in turns, for a coding run working to a done-when list."""
    half, three_quarters = max(1, max_turns // 2), max(1, (max_turns * 3) // 4)
    return (
        f"Pacing (done when): by turn {half} commit what you have; by turn {three_quarters} stop exploring and "
        "finish against the done-when list; once every item holds, commit, push and stop."
    )


def check_report(done_when: Any, output: str, *, now: datetime | None = None, verified: bool = False) -> dict[str, Any]:
    """The developer's report on ``done_when``, read strictly from its final JSON.

    An item counts as met only when the report names its id with ``met`` true
    and evidence; anything else, unreported included, is unmet. No report at
    all leaves every item unmet (``reported`` false). With ``verified`` (the
    job's verification runs are on), an item they check is neither: it is
    left out of ``unmet`` and listed in ``pending_verification``, whatever the
    developer said of it, for the run to decide (spec 2026-12-10, 9.3).
    """
    from embry0.orchestration.agent_json import last_object_with

    items = items_of(done_when)
    data = last_object_with(output or "", REPORT_KEY)
    raw = (data or {}).get(REPORT_KEY)
    entries = raw if isinstance(raw, list) else []
    by_id: dict[str, Mapping[str, Any]] = {}
    for entry in entries:
        if isinstance(entry, Mapping) and isinstance(entry.get("id"), str) and entry["id"] not in by_id:
            by_id[entry["id"]] = entry
    checked: list[dict[str, Any]] = []
    pending: list[str] = []
    for item in items:
        if verified and checked_by_run(item):
            pending.append(str(item["id"]))
            checked.append({"id": item["id"], "met": False, "evidence": PENDING_EVIDENCE})
            continue
        entry = by_id.get(str(item["id"]))
        evidence = _text((entry or {}).get("evidence"), EVIDENCE_CHARS)
        met = entry is not None and entry.get("met") is True and bool(evidence)
        if entry is None:
            evidence = "not reported"
        elif entry.get("met") is True and not evidence:
            evidence = "reported met with no evidence"
        checked.append({"id": item["id"], "met": met, "evidence": evidence})
    report: dict[str, Any] = {
        "items": checked,
        "unmet": [c["id"] for c in checked if not c["met"] and c["id"] not in pending],
        "reported": isinstance(raw, list),
        "checked_at": (now or datetime.now(UTC)).isoformat(),
    }
    if pending:
        report["pending_verification"] = pending
    return report


#: What a pending item's entry says until the run decides it.
PENDING_EVIDENCE = "waits for the verification run"


def apply_verdict(done_when: Any, *, passed: bool, evidence: str, keep_pending: bool = False) -> dict[str, Any] | None:
    """``done_when`` with the items its report left pending for the verification run decided: met on a passed
    run, with ``evidence``; else unmet, with the outcome as ``evidence`` (spec 2026-12-10, 9.3).

    ``keep_pending``: the items stay pending as well as unmet, for a later run to decide: a pause the job's
    ``done_when.on_unmet`` made, whose continue runs the check again (9.4). A list with nothing pending is returned
    as it is.
    """
    listed = dict(done_when) if isinstance(done_when, Mapping) else as_list(done_when)
    report = (listed or {}).get("report")
    if not listed or not isinstance(report, Mapping):
        return listed
    pending = {str(p) for p in report.get("pending_verification") or ()}
    if not pending:
        return listed
    raw_entries = report.get("items")
    entries: list[Any] = raw_entries if isinstance(raw_entries, list) else []
    decided = [
        {**e, "met": passed, "evidence": _text(evidence, EVIDENCE_CHARS)} if str(e.get("id")) in pending else e
        for e in entries
        if isinstance(e, Mapping)
    ]
    # An item the run decides is unmet exactly when the run did not pass: a pass after an earlier failure clears it.
    unmet = [str(u) for u in report.get("unmet") or () if str(u) not in pending]
    if not passed:
        unmet += [str(i["id"]) for i in items_of(listed) if str(i["id"]) in pending]
    updated = {k: v for k, v in report.items() if k != "pending_verification" or keep_pending}
    return {**listed, "report": {**updated, "items": decided, "unmet": unmet, "verified_by_run": sorted(pending)}}


#: What a run's report says, once applied to the stored list, of an item the run did not work to: one a person added
#: or reworded on the job page while the run ran (:func:`apply_report`).
NOT_CHECKED_EVIDENCE = "not checked: the list changed while this run ran"


def _wording(item: Mapping[str, Any], *, verified: bool = False) -> tuple[str, str, bool]:
    """What makes ``item`` the one a run worked to: its condition, how it is shown and, while the job's verification
    runs are on, whether the run checks it: an item a person handed to the run, or took back from it, asks the coding
    run for something else (spec 2026-12-10, 9.3)."""
    return str(item.get("done") or ""), str(item.get("shown_by") or ""), verified and checked_by_run(item)


#: The keys of a report that list item ids besides ``unmet``, re-keyed by :func:`apply_report` like its entries.
#: ``pending_verification``: the items a verification run is to decide (spec 2026-12-10, section 9.3).
ID_LIST_REPORT_KEYS: tuple[str, ...] = ("pending_verification",)


def apply_report(
    stored: Any, worked_to: Any, report: Mapping[str, Any], *, verified: bool = False
) -> dict[str, Any] | None:
    """A run's ``report`` on ``worked_to``, the list it read when it started, applied to ``stored``, the job's list as
    it is stored when the run ends (#830).

    A person may replace the list on the job page while a run works
    (``PUT /jobs/{id}/done-when``), and a run that wrote back its own copy
    with its report undid that edit. Here the stored list is kept, and each
    of its items takes the run's entry for the item the run worked to with
    the same words, its condition and how it is shown, re-keyed to the
    stored item's id: an edit numbers its items again by position, so after
    an item is removed or the list is reordered the same condition sits
    under another id, and an id alone may name another condition. An item
    with no such counterpart, one the edit added or reworded, is unmet with
    :data:`NOT_CHECKED_EVIDENCE`, so the next coding run works to it. An item
    the edit removed is dropped with its entry.

    The words are compared exactly as stored. Case and punctuation count, so
    an item recased or repunctuated reads not checked, the safe direction;
    whitespace does not need to, since a list is stored with its whitespace
    collapsed (:func:`parse_done_when`). Two items with the same words take
    the run's entries in the order they stand, deliberately even when the run
    reported one of them met and the other not: deleting either keeps the
    first entry. Whether an item stays unmet is read from the run's own entry
    for it, under the id the run used.

    Every other key of the report is the run's, but a list of item ids in it
    (``pending_verification``, the items a verification run is to decide) is
    re-keyed the same way and keeps only the items the run worked to: an id
    a new condition took over must not inherit a verdict meant for the old
    one. With no stored list, ``worked_to``'s.

    With ``verified`` (the job's verification runs are on, spec 2026-12-10,
    9.3), whether the verification run checks an item is part of its words,
    and an item with no counterpart that the verification run checks is
    pending for it with :data:`PENDING_EVIDENCE`, not unmet: the verification
    run decides it, as it decides those the run left pending.
    """
    listed = as_list(stored) or as_list(worked_to)
    if listed is None:
        return None
    raw_entries = report.get("items")
    said = {
        str(e.get("id")): dict(e)
        for e in (raw_entries if isinstance(raw_entries, list) else [])
        if isinstance(e, Mapping)
    }
    # The ids the run reported on, by the words of the item each named, in the order the run's list held them.
    by_words: dict[tuple[str, str, bool], list[str]] = {}
    for item in items_of(worked_to):
        if str(item["id"]) in said:
            by_words.setdefault(_wording(item, verified=verified), []).append(str(item["id"]))
    run_unmet = {str(u) for u in report.get("unmet") or ()}
    entries: list[dict[str, Any]] = []
    unmet: list[str] = []
    rekeyed: dict[str, str] = {}
    added_pending: list[str] = []
    for item in items_of(listed):
        ran = by_words.get(_wording(item, verified=verified)) or []
        if ran:
            ran_id = ran.pop(0)
            rekeyed[ran_id] = item["id"]
            entries.append({**said[ran_id], "id": item["id"]})
            if ran_id in run_unmet:
                unmet.append(item["id"])
        elif verified and checked_by_run(item):
            entries.append({"id": item["id"], "met": False, "evidence": PENDING_EVIDENCE})
            added_pending.append(item["id"])
        else:
            entries.append({"id": item["id"], "met": False, "evidence": NOT_CHECKED_EVIDENCE})
            unmet.append(item["id"])
    applied: dict[str, Any] = {**report, "items": entries, "unmet": unmet}
    for key in ID_LIST_REPORT_KEYS:
        if isinstance(report.get(key), list):
            applied[key] = [rekeyed[str(i)] for i in report[key] if str(i) in rekeyed]
    if added_pending:
        applied["pending_verification"] = [*(applied.get("pending_verification") or []), *added_pending]
    return {**listed, "report": applied}


#: How many times :func:`rewrite_stored` reads the list again after another writer changed it under it.
REWRITE_ATTEMPTS = 3


async def rewrite_stored(
    jobs_repo: Any,
    job_id: str,
    fallback: Any,
    change: Callable[[dict[str, Any] | None], dict[str, Any] | None],
) -> dict[str, Any] | None:
    """``change`` applied to the job's list as it is stored now, written back over that same value only (#830).

    The shared step of every node that writes a run's verdict onto the job's
    list: it reads the row again, hands its list to ``change`` (with no list
    on the row, ``fallback``, the job's own copy), and writes the result with
    a compare-and-swap on the value it read
    (``JobsRepository.replace_done_when``). A person's edit that lands in
    between makes it read and decide again, at most
    :data:`REWRITE_ATTEMPTS` times; after that it writes nothing, so the
    stored list is never one older than the row. Returns the decided list,
    which the job goes on with.

    A row too deep to read raises (#527): its list may be anything. Any other
    failure to read or write keeps the decision on the job's state only,
    logged, as the list never blocks a run.
    """
    from embry0.storage.database import StoredValueTooDeep, read_jsonb_text

    if jobs_repo is None or not job_id:
        return change(as_list(fallback))
    decided: dict[str, Any] | None = None
    for _ in range(REWRITE_ATTEMPTS):
        try:
            row = await jobs_repo.get(job_id)
        except StoredValueTooDeep:
            raise
        except Exception:  # noqa: BLE001 - the state's copy serves
            logger.warning("done_when_list_read_failed", job_id=job_id, exc_info=True)
            return change(as_list(fallback))
        held = row.get("done_when") if isinstance(row, Mapping) else None
        if isinstance(held, str):
            try:
                held = read_jsonb_text(held)  # what the row holds, compared as the codec reads it (#597)
            except ValueError:
                held = None
        stored = as_list(held)
        decided = change(stored if stored is not None else as_list(fallback))
        if decided is None or decided == stored:
            return decided
        try:
            if await jobs_repo.replace_done_when(job_id, decided, expected=held):
                return decided
        except Exception:  # noqa: BLE001 - the state's copy still drives the job
            logger.warning("done_when_list_write_failed", job_id=job_id, exc_info=True)
            return decided
    logger.warning("done_when_list_write_conflict", job_id=job_id, attempts=REWRITE_ATTEMPTS)
    return decided


def unmet_items(done_when: Any, report: Any) -> list[dict[str, Any]]:
    """The items ``report`` left unmet, with what the report said about each.

    A report of another shape (a stored row a hand or an older release wrote)
    leaves none: it is read at a job's end, where nothing may raise.
    """
    if not isinstance(report, Mapping) or not report:
        return []
    checked = report.get("items")
    said = {
        str(c.get("id")): str(c.get("evidence") or "")
        for c in (checked if isinstance(checked, list) else [])
        if isinstance(c, Mapping)
    }
    listed = report.get("unmet")
    unmet = {str(u) for u in listed} if isinstance(listed, list) else set()
    return [{**i, "evidence": said.get(str(i["id"]), "")} for i in items_of(done_when) if str(i["id"]) in unmet]


def followup_text(done_when: Any, report: Mapping[str, Any]) -> str:
    """A retry's instructions: the items still open, and the report to send again."""
    open_items = unmet_items(done_when, report)
    lines = [
        "Done-when check: your last run pushed, but these items are not met"
        + ("" if report.get("reported") else " (your final JSON had no done_when report)")
        + ". Finish them, then commit, push and report every item again:"
    ]
    lines += [f"{_item_line(i)} — last report: {i['evidence'] or 'nothing'}" for i in open_items]
    return "\n".join(lines)


def unmet_summary(done_when: Any, report: Mapping[str, Any] | None) -> str:
    """The unmet items in one line, for the pause and the status words."""
    return "; ".join(f"{i['done']}" for i in unmet_items(done_when, report))


def unmet_block(done_when: Any) -> str:
    """The items the list's report left unmet, each with how it is shown, for a pull request's body; "" for none."""
    listed = as_list(done_when)
    items = unmet_items(listed, (listed or {}).get("report"))
    if not items:
        return ""
    lines = ["Done-when items not met:"]
    lines += [f"- {i['done']} (shown by: {i['shown_by']})" if i.get("shown_by") else f"- {i['done']}" for i in items]
    return "\n".join(lines)


def review_block(done_when: Any) -> str:
    """The review prompt's finish line: the list and the developer's report on it."""
    items = items_of(done_when)
    if not items:
        return ""
    lines = ["Done when (the job's finish line; judge the change against each item):"]
    lines += [_item_line(i) for i in items]
    scope = (done_when or {}).get("out_of_scope") or []
    if scope:
        lines.append("Out of scope: " + "; ".join(scope))
    report = (done_when or {}).get("report")
    if isinstance(report, Mapping) and report.get("items"):
        lines.append("The developer's report (a claim to verify, not proof):")
        lines += [
            f"- [{c.get('id')}] {'met' if c.get('met') else 'NOT met'}: {c.get('evidence') or ''}"
            for c in report["items"]
            if isinstance(c, Mapping)
        ]
    lines.append(
        "An item the diff does not meet is a reason for changes_requested; work outside the list "
        "(out of scope, or beyond what an item asks) is a finding too."
    )
    return "\n".join(lines)


def qa_criteria(done_when: Any) -> list[str]:
    """The list as QA acceptance criteria: each condition with how it is shown."""
    return [f"{i['done']} (shown by: {i['shown_by']})" if i.get("shown_by") else i["done"] for i in items_of(done_when)]
