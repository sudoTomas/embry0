"""The log line a watcher finding is about, as its analysis names it (#975).

An analysis quotes more than its own error: it also lists the lines it ruled
out, and the line that made its case may come from a drill-down query, not from
the window. Which quote is the finding's cannot be read off the body, so the
analysis names it on its ``LOG_LINE:`` contract line, copied from the log.

The line only points: embry0 normalizes it like any log line and looks it up
among the lines it has itself (:mod:`embry0.services.signature_attribution`),
so the signature stays one embry0 computes. It comes from a model that read
untrusted log lines, so it is read as strictly as the ``FIXABILITY:`` label:
anything but one well-formed line in the proposal's own contract block is none.
"""

from __future__ import annotations

import re
from collections.abc import Collection, Iterable
from typing import Final

from embry0.safety.redaction import REDACTED, redact_log_text
from embry0.services.fixability import marker_lines, one_proposal
from embry0.services.log_signatures import CUT_MARK, LogEntry

#: The contract line, rendered into the analysis prompt before BODY:.
CONTRACT_LINE = """\
LOG_LINE: <the one log line this finding is about, on one line, copied exactly from \
the excerpts or from a log query result, without the container name in front. Never a \
line you rule out or call known. Leave this line out when no single log line shows \
the finding; write it once, and "LOG_LINE:" nowhere else in the message>"""

#: The tool an analysis drills down with, as its job's events name it.
LOGS_TOOL: Final = "mcp__context__logs_query"
#: More than any template reads of a line; a longer value is cut, not refused.
_LINE_CHARS = 4096
_LINE_RE = re.compile(r"^LOG_LINE:[ \t]*(.+)$", re.MULTILINE)
_LINES = marker_lines("LOG_LINE")
_NONE = frozenset({"none", "n/a", "na", "-", "unknown"})
#: The container an excerpt puts before a line.
_CONTAINER = re.compile(r"^\[([^\]\s]{1,128})\][ \t]+(?=\S)")
#: One row of a ``logs_query`` result (``embry0.sandbox.context_mcp``): time, container, line.
_ROW = re.compile(r"\d{4}-\d{2}-\d{2}T[0-9:.]+(?:Z|\+00:00)  (\S*)  (.*)")


def parse_log_line(text: str, block: str) -> str | None:
    """The line a deliverable ``text`` names, whose contract lines, TITLE: to BODY:, are ``block``; None without one.

    Every doubt reads as none: the message must be whole and hold one
    proposal (:func:`~embry0.services.fixability.one_proposal`), and the
    marker must stand once in it, in ``block``. A quoted log line that carries
    a ``LOG_LINE:`` of its own therefore takes the field away, never sets it.
    """
    named = _LINE_RE.search(block)
    if named is None or not one_proposal(text, also_once=_LINES):
        return None
    line = named.group(1).strip()
    if len(line) > 1 and line[0] == line[-1] == "`":
        line = line[1:-1].strip()
    row = _ROW.fullmatch(line)
    line = row.group(2).strip() if row is not None else line
    if not line or line.startswith("<the one log line") or line.lower().rstrip(".") in _NONE:
        return None
    return redact_log_text(line[:_LINE_CHARS])


def named_forms(line: str, services: Collection[str]) -> tuple[str, ...]:
    """What a named line may be in the log: itself, and without a container an excerpt put before it.

    A log line may open with a bracket of its own (``[4242] ERROR: …``), so
    both are looked for, the likelier first: without the bracket when it names
    one of ``services``.
    """
    prefix = _CONTAINER.match(line)
    if prefix is None:
        return (line,)
    bare = line[prefix.end() :].strip()
    return (bare, line) if prefix.group(1) in services else (line, bare)


def redacted_pattern(template: str) -> str:
    """The ``LIKE`` pattern of the templates a redacted line's could have been: anything where a token was redacted,
    and after it once the template was cut, as the token's length moves the cut."""
    cut = template.endswith(CUT_MARK)
    parts = [re.sub(r"([\\%_])", r"\\\1", part) for part in template.removesuffix(CUT_MARK).split(REDACTED)]
    if cut:
        parts[-1] = ""
    return "%".join(parts)


def queried_lines(results: Iterable[tuple[str, bool]]) -> list[LogEntry]:
    """The log lines in these ``logs_query`` results, each a text and whether it was cut short.

    A cut result's last row is dropped: it may be half a line, and half a
    line has another signature.
    """
    entries: list[LogEntry] = []
    for text, cut in results:
        rows = text.splitlines()
        for row in rows[:-1] if cut else rows:
            found = _ROW.fullmatch(row)
            if found is not None and found.group(2).strip():
                entries.append(LogEntry(line=found.group(2), service=found.group(1) or None))
    return entries
