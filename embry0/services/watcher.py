"""Watcher/proposer — scheduled log-scan → draft ticket → human ping (RAV-657, W1d).

The self-improving front of the embry0 × watched-stack loop. Each tick:

1. Query Loki for error-ish runtime logs of the watched stack over the last window.
2. If enough signal, dispatch an **analysis job** through the normal
   pipeline (issue-less, ``context={"type": "none"}`` — the excerpts ride
   the task text; triage routes it to the analysis agent, RAV-604).
3. Parse the agent's deliverable: ``NO_ISSUE`` or one proposed ticket.
4. File the proposal as a **DRAFT Linear ticket** (never labeled) and ping
   the human over Telegram when the integration is configured.

The human gate is structural: acceptance means a human adds the ``embry0``
label to the draft, which the existing Linear trigger (RAV-1023) picks up —
the watcher has no code path that could label a ticket. Guardrails: hard
disable flag, minimum-signal skip, open-proposal cap, cross-tick title
fingerprint dedup, at most one proposal per tick, every tick audited in
``watcher_runs``.

The cap limits FILING, not looking (#283). It counts the healing-case ledger's
open, unaccepted watcher drafts; while it is full the tick still fetches and
analyses its window, and a proposal is recorded as a ``deferred`` finding — a
case at ``detected`` with no ticket — instead of being filed. Deferred
findings are filed oldest first, at most one per tick, once a slot frees.
Because a full cap used to end the tick before Loki was queried, those
analyses had no cost before and so no budget of their own; they now have one
(``WATCHER_MAX_FULL_CAP_ANALYSES_PER_DAY``, counted from ``watcher_runs``).
Every finding, recurrence, released draft and deploy marker is also reported
to the ledger (#278), fail-open: the ledger never stops a tick.

Nothing raw leaves (#294): the analysis task is redacted as a whole before it
is dispatched, every briefing item is redacted before it is cut, and the
model's verdict — the draft's title and body, its rationale and memory — is
redacted as it is parsed, so the ticket, the ledger and the notifications all
carry the redacted text (``embry0/safety/redaction.py``, log-text profile).
"""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import re
import uuid
from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any, cast

import httpx
import structlog

from embry0.config_redaction import mask_url_credentials
from embry0.json_text import json_objects_in
from embry0.metrics import NULL_METRICS, LoopMetrics
from embry0.orchestration import dispatch_actors
from embry0.safety.redaction import REDACTED, redact_bounded, redact_log_text
from embry0.services import fixability
from embry0.services.finding_line import CONTRACT_LINE as FINDING_LINE_CONTRACT
from embry0.services.finding_line import LOGS_TOOL, named_forms, parse_log_line, queried_lines, redacted_pattern
from embry0.services.healing.confirm import KEPT_FOR
from embry0.services.healing.deploys import DeployMarker, parse_deploy_marker
from embry0.services.healing.lifecycle import Origin, SignatureSource, signature_source_of
from embry0.services.healing.recorder import DEFERRED_EXPIRED_NOTE, DEFERRED_UNRECOVERABLE_NOTE
from embry0.services.healing.service import TrackerRef
from embry0.services.log_levels import is_noise_line
from embry0.services.log_liveness import SERVICE_LABEL, UNKNOWN_SERVICE, Span, services_logged, stream_selector
from embry0.services.log_signatures import (
    EarlierTemplate,
    LearnedIds,
    LineReading,
    LineToday,
    LogCluster,
    LogEntry,
    SignatureMasks,
    cluster_entries,
    cluster_stats,
    compile_masks,
    format_cluster_table,
    learned_of,
    line_today,
    normalize_line,
    read_line,
    signature_id,
    storable,
    with_learned,
)
from embry0.services.logql_check import LogQLCheck, LogQLStatus, check_logql
from embry0.services.loop_schedule import seconds_until_next_run
from embry0.services.run_with import apply_run_with
from embry0.services.signature_attribution import (
    AnchorMatch,
    SignatureAnchor,
    anchor_signature,
    evidence_quotes,
    map_named,
    sets_aside,
    unknown_anchor,
    unverified_anchor,
)
from embry0.services.signature_delta import (
    DEFAULT_REGRESSION_SILENCE_SECONDS,
    DEFAULT_SPIKE_FACTOR,
    DEFAULT_SPIKE_MIN_COUNT,
    SignatureChange,
    WindowDelta,
    classify_window,
)
from embry0.services.slop import (
    WATCHER_CONTRACT_LINES,
    is_slop,
    parse_contract_lines,
    ticket_section,
)
from embry0.services.watcher_budget import resolve_watcher_job_budget
from embry0.services.watcher_recursion import drop_own_lines
from embry0.services.watcher_stacks import StackConfig, WatcherStack
from embry0.settings.sections.slop_policy import DEFAULT_KINDS, SLOP_POLICY, SlopPolicySettings
from embry0.settings.sections.watcher import WATCHER, WatcherSettings
from embry0.storage.repositories.jobs import OrganizationRemoved
from embry0.storage.repositories.log_signatures import SILENCE_PERIOD
from embry0.storage.repositories.watcher_runs import ANALYSED_ACTIONS, UNPARSEABLE_DETAIL_PREFIX, QuietSighting
from embry0.trackers.filing import DRAFT_TITLE_PREFIX

logger = structlog.get_logger(__name__)

_TERMINAL_STATUSES = {"completed", "failed", "cancelled", "partial", "expired", "skipped"}
#: What :meth:`WatcherService.run_once` answers for a stack the fleet stopped (#746): no tick ran and no row was
#: written. Not a ``watcher_runs`` action.
NOT_WATCHED = "not_watched"
_POLL_SECONDS = 20
# #335: consecutive failures to record a tick attempt before the watcher calls
# itself unhealthy. No mark, no tick (a tick that cannot be recorded would be
# repeated by every restart), so a persistent failure is silence — and silence
# has to reach readiness, not just the log.
_MARK_FAILURES_BEFORE_UNHEALTHY = 3
# One deploy marker line in the analysis briefing, rendered verbatim.
_DEPLOY_MARKER_CHARS = 160
# #283: findings that may wait for a draft slot. With the cap AND this queue
# full a proposal could be neither filed nor kept, so the analysis is not run.
_DEFAULT_MAX_DEFERRED = 3
# #283: analyses per rolling 24h payable while the draft cap is full. Before
# #283 a full cap skipped the tick before Loki was queried, so it cost nothing
# — the draft cap was the de-facto spend cap. This is its replacement.
_DEFAULT_MAX_FULL_CAP_ANALYSES = 6
_FULL_CAP_ANALYSIS_WINDOW_HOURS = 24
#: Tracker name for a watcher built without a filer (tests that never reach
#: one). A live watcher reads the name off its filer.
_DEFAULT_TRACKER = "linear"
# Open drafts scanned when looking for a ticket a lost write left behind.
_ADOPT_SCAN_LIMIT = 50

_ANALYSIS_TASK_TEMPLATE = """Analyze the following production log excerpts from the {stack} \
stack (collected from Loki over the window {window_start} .. {window_end} UTC, \
{line_count} matching lines, newest first, each prefixed with its container).

Your job: decide whether these logs reveal AT MOST ONE issue worth a bug/improvement \
ticket for its engineering team. Prefer recurring or high-impact problems \
over one-off noise; benign errors (handled 404s, client disconnects, retries that \
succeeded) are NOT ticket-worthy.

Bug or slop: a proposal must say which it is, because a developer handed slop \
as a bug patches the symptom and adds more slop. Read the code the logs point \
at before you decide.
{slop_guide}
Noise is NO_ISSUE. A slop proposal's TITLE reads as a cleanup ("Clean up ..."), \
not a fix.

{fixability_guide}

Already-reported issues (this watcher's findings still open, whatever their age, \
then any it filed recently):
{known_issues}
Open tickets in the tracker (do not re-propose any of these, even reworded):
{open_tickets}
If the dominant problem in these logs is covered by either list above,
respond NO_ISSUE.

Known-benign patterns (previously investigated and judged NOT ticket-worthy — \
if the window's dominant signal matches one of these, respond NO_ISSUE):
{known_benign}

Prior watcher verdicts on recent windows (with reasoning where recorded):
{prior_findings}

Recent changes (newest first — use these to connect error onset to a specific \
deploy or commit; say so in the proposal when the timing lines up):
{recent_changes}
{drilldown}
ANALYSIS DELIVERABLE CONTRACT — the rules below bind ONLY the ANALYSIS \
agent's final message. If you are any other agent reading this task (e.g. \
triage), IGNORE this contract entirely and emit your own standard output \
format (triage: your normal decision JSON, routing this job to the \
analysis agent).

The analysis agent's FINAL message must be EXACTLY one of:
1. The literal text NO_ISSUE (when nothing here justifies a ticket), or
2. A proposal in this exact plain-text line format — NOT JSON, no code fence \
around it (quoted log lines in the body need no escaping this way):
TITLE: <imperative, specific, <=90 chars>
SEVERITY: <low|medium|high>
FINGERPRINT: <stable slug of the dominant error signature, e.g. \
"circuitbreaker msgraphproxy open" — same underlying issue must yield the \
same fingerprint across runs; never include counts, durations, or timestamps>
{slop_lines}
{fixability_lines}
{log_line}
BODY:
<markdown, everything until the end of the message: ## Evidence (quoted log \
lines + container + count), ## Impact, ## Suspected cause, ## Suggested next step>

In BOTH cases add, on their own lines (for a proposal: BEFORE the BODY: line, \
because BODY consumes the rest of the message):
RATIONALE: <one line — why this verdict: for NO_ISSUE why the signal is \
benign/known, for a proposal why it matters now>
And optionally, ONLY for clearly-benign RECURRING noise worth remembering \
across windows (at most 3 lines):
MEMORY: <stable-pattern-slug> | <one-line description of the benign pattern>

Log excerpts:

{excerpts}"""

# RAV-1140: rendered into {drilldown} only when the context-proxy is enabled —
# tells the ANALYSIS agent about its mediated log tool. The briefing stays the
# starting point; summarize-then-decide is unchanged.
_DRILLDOWN_SECTION = """
Drill-down (ANALYSIS agent only): you have a read-only log query tool, \
mcp__context__logs_query. The excerpts above are the starting point — use the \
tool ONLY to confirm or refute a specific hypothesis (widen a window around a \
timestamp, check a sibling container, look before/after a deploy marker), not \
to re-fetch what is already quoted. Queryable containers: {containers}. Caps: \
{since_cap} minutes look-back, {limit_cap} lines per query, {quota} queries \
total for this job. Summarize findings as you go; decide from evidence \
already gathered when the quota message appears.
"""


def _loki_ts(raw: Any) -> datetime | None:
    """Loki's nanosecond-string timestamp -> datetime, or None if unusable.

    None rather than NOW(): a stamp we cannot read must not become a cluster's
    first/last seen, because every rate derived from it afterwards would be
    fiction (see LogSignaturesRepository.record_window).
    """
    try:
        return datetime.fromtimestamp(int(raw) / 1e9, tz=UTC)
    except (TypeError, ValueError):
        return None


def proposal_fingerprint(title: str) -> str:
    """Stable dedup key: lowercased title with digits/whitespace collapsed."""
    normalized = re.sub(r"\d+", "#", title.lower())
    normalized = re.sub(r"\s+", " ", normalized).strip()
    return hashlib.sha256(normalized.encode()).hexdigest()[:16]


_SEVERITIES = {"low", "medium", "high"}


# Until #329 the executors glued the agent's messages together with no
# separator, so the contract lines routinely arrived stuck to the end of earlier
# narration ("...the full stack trace lines.NO_ISSUE", "...existing
# tickets.TITLE: Fix"). New rows put each message on its own line
# (embry0/agents/output_text.py); the tolerance stays for rows stored before
# that, and for a sandbox image that has not been rebuilt yet.
# Both anchors therefore accept sentence-END punctuation as a line start — and
# nothing else: backticks, colons or asterisks would let narration that merely
# quotes the contract (`TITLE: x`, http://x:TITLE:) parse as a proposal, and a
# false positive files a real ticket.
_GLUE = r"(?:^|(?<=[.!?)]))"
_TITLE_RE = re.compile(_GLUE + r"TITLE:[ \t]*(.+)$", re.MULTILINE)
_BODY_RE = re.compile(r"^BODY:[ \t]*\n(.*)\Z", re.MULTILINE | re.DOTALL)
_BODY_MARKER_RE = re.compile(r"^BODY:", re.MULTILINE)
# BODY: with text on the same line. The contract puts the body BELOW the
# marker; this is matched only to give that defect its own reason.
_BODY_INLINE_RE = re.compile(r"^BODY:[ \t]*\S", re.MULTILINE)
# A NO_ISSUE *verdict* is the whole line — bare, in markdown emphasis, or behind
# a "Verdict:" label — or is glued to the end of the previous text block.
# Anything else on the line makes it narration: "cannot be NO_ISSUE", "not a
# case for NO_ISSUE." and "before accepting NO_ISSUE — ..." are not verdicts.
_NO_ISSUE_VERDICT_RE = re.compile(
    r"(?:^[ \t#>*_`]*(?i:(?:final[ \t]+)?verdict[ \t]*:[ \t*_`]*)?|(?<=[.!?)]))NO_ISSUE[ \t*_`.]*$",
    re.MULTILINE,
)


def _parse_line_format(text: str, *, kinds: Collection[str] = DEFAULT_KINDS) -> dict[str, Any] | None:
    """The RAV-1062 TITLE:/SEVERITY:/BODY: plain-text proposal, or None; its verdict names only ``kinds``."""
    title_m = _TITLE_RE.search(text)
    body_m = _BODY_RE.search(text)
    if not (title_m and body_m):
        return None
    body = body_m.group(1).strip()
    # Tolerate a model that fenced its whole answer despite instructions.
    body = re.sub(r"\n```[ \t]*\Z", "", body)
    title = title_m.group(1).strip()
    if not (title and body):
        return None
    sev_m = re.search(r"^SEVERITY:[ \t]*(\w+)[ \t]*$", text, re.MULTILINE)
    severity = sev_m.group(1).lower() if sev_m else "medium"
    # Optional stable dedup key (RAV-1067): the LLM rephrases titles
    # between runs, so title-derived fingerprints miss rewordings of the
    # same issue. A FINGERPRINT declared from the dominant error
    # signature survives rephrasing; absent → fall back to the title.
    fp_m = re.search(r"^FINGERPRINT:[ \t]*(.+)$", text, re.MULTILINE)
    # The proposal's own lines, TITLE: to BODY: (empty when they are the other way round).
    label, action = fixability.parse_fixability(text, text[title_m.start() : body_m.start()])
    log_line = parse_log_line(text, text[title_m.start() : body_m.start()])
    if _parse_json_fallback(text) is not None:
        label = action = log_line = None  # a second proposal, in the old shape: whose lines these are cannot be told
    return {
        "title": title[:200],
        "body": body[:20000],
        "severity": severity if severity in _SEVERITIES else "medium",
        "fingerprint_hint": (fp_m.group(1).strip()[:200] if fp_m else None),
        # Slop dungeon: the NATURE:/SLOP_* lines before BODY:, None without them.
        "work_nature": parse_contract_lines(text, kinds=kinds),
        # #957: what would fix it, and the step a person takes when code would not; None when not clearly said.
        "fixability": label,
        "action_needed": action,
        # #975: the log line it is about, as the analysis copied it; None when not clearly said.
        "log_line": log_line,
    }


def _parse_json_fallback(text: str) -> dict[str, Any] | None:
    """Old-contract JSON object carrying a non-empty title + body, or None.

    The first such object in the text; the scan's cost is bounded
    (:func:`embry0.json_text.json_objects_in`).
    """
    for obj in json_objects_in(text, scanner="watcher_json_fallback"):
        if str(obj.get("title") or "").strip() and str(obj.get("body") or "").strip():
            return {
                "title": str(obj["title"]).strip()[:200],
                "body": str(obj["body"]).strip()[:20000],
                "severity": str(obj.get("severity") or "medium"),
                "fingerprint_hint": None,
            }
    return None


def parse_proposal(text: str, *, kinds: Collection[str] = DEFAULT_KINDS) -> dict[str, Any] | None:
    """The agent's deliverable → proposal dict, or None when it carries none.

    ``kinds`` are the kinds of slop its verdict may name: the stack's
    ``slop_policy.kinds`` (#169).

    Primary contract (RAV-1062) is the TITLE:/SEVERITY:/BODY: line format —
    log-analysis bodies quote log lines that routinely contain JSON, and a
    JSON deliverable made the agent responsible for escaping them (it fumbled
    the quotes on the first real proposal, which then read as no_issue). The
    JSON object scan is kept as a fallback for old-contract outputs. The
    contract is validated (non-empty title + body) before anything is filed.

    ``None`` does NOT mean NO_ISSUE — :func:`parse_verdict` tells a clean
    NO_ISSUE apart from output that matches neither shape.
    """
    if not text or text.strip().upper().startswith("NO_ISSUE"):
        return None
    return _parse_line_format(text, kinds=kinds) or _parse_json_fallback(text)


def _unparseable_reason(text: str) -> str:
    """Why a deliverable matched neither contract shape — recorded on the tick."""
    if not text.strip():
        return "empty deliverable"
    has_title = _TITLE_RE.search(text) is not None
    has_body = _BODY_MARKER_RE.search(text) is not None
    if has_title and not has_body:
        return "TITLE: present but no BODY: line"
    if has_body and not has_title:
        return "BODY: present but no TITLE: line"
    if _BODY_INLINE_RE.search(text):
        return "BODY: must be on its own line with the body below it"
    if has_title and has_body:
        return "TITLE:/BODY: present but title or body is empty"
    return "neither a NO_ISSUE verdict nor a TITLE:/BODY: proposal"


_MAX_MEMORY_LINES = 3
# SH-P2.4: an unparseable deliverable is re-analysed this many times, no more —
# each retry is a full paid analysis job.
_MAX_PARSE_RETRIES = 1
_DEFAULT_MAX_LOOKBACK = 21600  # seconds; mirrors config.watcher_max_lookback_seconds
# SH-P2.4: after an unparseable-output error, an unchanged window is left alone
# for this many ticks before the analysis is tried again.
_UNPARSEABLE_BACKOFF_TICKS = 3
_RETRY_NOTE = """RETRY — a previous analysis of this same window ended with a final message \
that matched neither shape of the ANALYSIS DELIVERABLE CONTRACT below ({reason}). \
Analysis agent: end with EXACTLY one of the two shapes, each contract line on its own line.

"""


def parse_verdict(text: str, *, kinds: Collection[str] = DEFAULT_KINDS) -> dict[str, Any]:
    """The agent's deliverable → three-way verdict with rationale + memory.

    A proposal's slop verdict names only ``kinds``, the stack's
    ``slop_policy.kinds`` (#169).

    ``kind`` is ``"no_issue"``, ``"proposal"`` or ``"unparseable"`` (SH-P2.4):
    output matching neither contract shape used to read as NO_ISSUE, a silent
    miss — it is now its own outcome, with ``reason`` saying what was wrong.
    A proposal outranks a NO_ISSUE line found later in the text (a BODY may
    quote one); a deliverable that *opens* with NO_ISSUE is always no_issue.

    Additionally extracts (RAV-1138) the optional ``RATIONALE:`` line and up
    to ``_MAX_MEMORY_LINES`` ``MEMORY: <slug> | <summary>`` lines from anywhere
    in the deliverable — both the NO_ISSUE and the proposal shape may carry them.
    """
    text = text or ""
    proposal: dict[str, Any] | None = None
    reason: str | None = None
    if text.strip().upper().startswith("NO_ISSUE"):
        kind = "no_issue"
    elif (proposal := _parse_line_format(text, kinds=kinds)) is not None:
        kind = "proposal"
    elif _NO_ISSUE_VERDICT_RE.search(text):
        kind = "no_issue"
    elif (proposal := _parse_json_fallback(text)) is not None:
        kind = "proposal"
    else:
        kind = "unparseable"
        reason = _unparseable_reason(text)
    # Slop dungeon: a proposal its own verdict calls noise has nothing to do in it.
    if proposal is not None and (proposal.get("work_nature") or {}).get("nature") == "noise":
        kind, proposal = "no_issue", None
    rationale = None
    if text:
        rat_m = re.search(r"^RATIONALE:[ \t]*(.+)$", text, re.MULTILINE)
        if rat_m:
            rationale = rat_m.group(1).strip()[:500] or None
    memory: list[tuple[str, str]] = []
    if text:
        for mem_m in re.finditer(r"^MEMORY:[ \t]*([^|\n]+)\|(.+)$", text, re.MULTILINE):
            slug = re.sub(r"\s+", " ", mem_m.group(1)).strip().lower()[:120]
            summary = mem_m.group(2).strip()[:300]
            if slug and summary:
                memory.append((slug, summary))
            if len(memory) >= _MAX_MEMORY_LINES:
                break
    # #294: the model quotes log lines; what it wrote is filed in a tracker,
    # stored, announced and fed back into later briefings — redact it once here.
    if proposal is not None:
        proposal = {
            **proposal,
            "title": redact_log_text(proposal["title"]),
            "body": redact_log_text(proposal["body"]),
        }
        verdict = proposal.get("work_nature")
        if isinstance(verdict, dict):
            proposal["work_nature"] = {
                **verdict,
                "evidence": [
                    {"path": redact_log_text(e["path"]), "why": redact_log_text(e["why"])}
                    for e in verdict.get("evidence") or []
                ],
            }
    if rationale is not None:
        rationale = redact_log_text(rationale)
    memory = [(slug, redact_log_text(summary)) for slug, summary in memory]
    return {"kind": kind, "proposal": proposal, "reason": reason, "rationale": rationale, "memory": memory}


# Probe outcomes an operator has to fix → the /health/ready value, worst first.
_FAULT_HEALTH: dict[LogQLStatus, str] = {
    LogQLStatus.MISSING: "missing_logql",
    LogQLStatus.INVALID: "invalid_logql",
    LogQLStatus.MISCONFIGURED: "loki_misconfigured",
}


def _invalid_logql_hint(logql: str) -> str:
    if '\\"' in logql:
        return (
            'the query contains backslash-escaped quotes (\\"): .env values are read verbatim, '
            "so write plain double quotes with no backslashes"
        )
    return "fix the query in the root .env and recreate the orchestrator"


def _fresh_entries(entries: Sequence[LogEntry], prior: dict[str, Any], masks: SignatureMasks) -> list[LogEntry]:
    """Entries not yet counted against their signature (#369 follow-up).

    Keyed per signature on the stored ``last_seen_at`` rather than on a window
    watermark, so it needs no new state and holds however the query window
    moved. An entry with no timestamp cannot be placed, so it is kept — that
    is the pre-existing behaviour, and record_window already refuses to
    invent a time for it. ``masks`` are the ones the window was clustered
    with, or an entry is looked up under a signature it does not have.
    """
    fresh: list[LogEntry] = []
    for entry in entries:
        row = prior.get(signature_id(normalize_line(entry.line, masks)))
        seen = getattr(row, "last_seen_at", None) if row is not None else None
        if seen is None or entry.timestamp is None or entry.timestamp > seen:
            fresh.append(entry)
    return fresh


def _compiled_masks(stored: Any, *, stack: str) -> SignatureMasks:
    """A stack's stored signature masks, compiled; none, with a warning, when they cannot be.

    A stored set was checked when it was written and again when it was read
    (``services/watcher_stacks.py``), so this is not expected to fail. It still
    must not cost a tick its clustering.
    """
    try:
        return compile_masks(stored or ())
    except Exception:  # noqa: BLE001 - the built-in masks still apply
        logger.warning("watcher_signature_masks_unusable", stack=stack, exc_info=True)
        return ()


#: Open findings the briefing names, the most recently seen first; any more are counted, not dropped unsaid.
_KNOWN_ISSUES_MAX = 50


def _known_issue_lines(open_cases: Sequence[dict[str, Any]] | None, recent_titles: Sequence[str]) -> list[str]:
    """The briefing's already-reported list: this stack's open watcher findings, then the titles filed lately.

    The titles alone (``watcher_runs``, the proposal window) aged a finding
    out after ``watcher_proposal_window_days`` while its draft still waited
    for an answer, and the tracker's list of open tickets is its newest
    updated, which a draft nobody touched leaves. So a finding filed eight
    days before was unknown to the analysis, which proposed it again in new
    words. The ledger's open findings have no age bound:
    ``open_cases`` is every case of the stack short of ``closed``, or None
    when it could not be read, and then only the titles are listed.
    """
    findings = [case for case in open_cases or () if case.get("origin") == "watcher" and case.get("title")]
    lines: list[str] = []
    listed: set[str] = set()
    for case in findings[:_KNOWN_ISSUES_MAX]:
        title = str(case["title"])
        listed.add(title)
        ticket = case.get("tracker_key") or "no ticket yet"
        detected = case.get("detected_at")
        since = f", open since {detected:%Y-%m-%d}" if isinstance(detected, datetime) else ""
        lines.append(f"- {title} ({ticket}, {case.get('stage')}{since})")
    if len(findings) > _KNOWN_ISSUES_MAX:
        lines.append(f"- … and {len(findings) - _KNOWN_ISSUES_MAX} more open finding(s), the least recently seen")
    lines.extend(f"- {title}" for title in recent_titles if title not in listed)
    return lines


#: How much of a window's end a tick does not claim as recorded (#841): a line stamped then may reach Loki after the
#: tick read the window, through a shipper's batching or a clock ahead of the orchestrator's, and the next window
#: starts where this one ended, so it would never be read. Two minutes of each tick, about 3 % of an hour's window,
#: go unclaimed; a skew or a delay longer than that still reads as silence, about skew / interval of a tick's time.
_RECORDED_MARGIN = timedelta(minutes=2)
#: How far apart two ticks' read time may be and still be one stretch (#838), past the margin a tick leaves
#: unclaimed: a tick's clock and the time it writes its row are not the same instant.
_READ_SLACK = timedelta(minutes=1)
#: How far back the watcher looks for the lines a case's template fits before it moves the case to one of them.
_REKEY_MEMORY_DAYS = 30
#: #832: how long a stack keeps what it learned of a frame it no longer logs, as long as the watcher remembers a line
#: when it moves a case to it; and how often a watcher forgets the older ones.
_PARTS_KEPT = timedelta(days=_REKEY_MEMORY_DAYS)
_PARTS_PRUNE_EVERY = timedelta(days=1)
#: Closed cases read for the one a regression links back to by its template (:meth:`WatcherService._closed_case_holding`).
_REGRESSION_SCAN_LIMIT = 200


def _earlier_templates(
    cases: Sequence[dict[str, Any]], masks: SignatureMasks
) -> list[tuple[dict[str, Any], EarlierTemplate]]:
    """The watcher's cases among ``cases`` whose stored template today's rules change, each read under them.

    Only those can have lost their line's id to a rule change: a template
    today's rules leave as it is still has its line's id
    (:meth:`~embry0.services.log_signatures.EarlierTemplate.read`). Another
    origin's ``signature`` is not a watcher template, so it is not read as one.
    """
    found = []
    for case in cases:
        stored = case.get("signature")
        if case.get("origin") != "watcher" or not stored:
            continue
        earlier = EarlierTemplate.read(str(stored), masks)
        if earlier is not None:
            found.append((case, earlier))
    return found


def _kept_by_its_samples(case: dict[str, Any], read_today: dict[str, tuple[int, LineToday | None]]) -> bool:
    """Whether a case's own raw samples read today as its stored template, by its line today as the watcher keeps it
    (:meth:`WatcherService._follow_lines_today`).

    Then today's rules leave its line's id as it was, whatever reading the
    stored template again makes of it: a ``<hex>`` or ``<n>`` before a
    vowel-less word that was no pod reads as a pod's (#833). Such a case is no
    #793 candidate, or another host's pod line would take it, and the
    dedupe would follow that line instead of its own. A case none of whose
    rows keeps a sample is left to its stored template.
    """
    kept = read_today.get(str(case.get("signature_id") or ""))
    today = kept[1] if kept is not None else None
    return today is not None and today.reads_as(str(case.get("signature") or ""))


def _account_wait_detail(wait: Any) -> str:
    """A watcher row's words for an analysis held by a spent account. No time: the row's own times say when."""
    wait = wait if isinstance(wait, dict) else {}
    why = str(wait.get("reason") or "paused").replace("_", " ")
    return (
        f"the {wait.get('provider') or 'LLM'} account is {why} and no other model is ready, "
        "so no analysis was started; a later tick reads this window"
    )


async def _no_refusal(_repo: str) -> None:
    return None


class WatcherService:
    """One tick = ``run_once()``; ``start()`` loops it on the configured interval."""

    def __init__(
        self,
        *,
        config: Any,
        jobs_repo: Any,
        watcher_runs_repo: Any,
        integration_repo: Any,
        executor: Any,
        # #378: files this stack's drafts and reads them back. One filer per
        # stack, bound to its target — a Linear team or a GitHub repo — so the
        # watcher itself no longer names a tracker.
        filer: Any,
        http_client: httpx.AsyncClient | None = None,
        webhook_notifier: Any = None,
        patterns_repo: Any = None,
        metrics: LoopMetrics | None = None,
        # #278/#283: the healing-case ledger. cases_repo answers the cap and
        # lists deferred findings, case_recorder takes the writes, deploy_sync
        # reports deploy markers. All None in tests / legacy callers: the cap
        # then falls back to watcher_runs and nothing is deferred.
        cases_repo: Any = None,
        case_recorder: Any = None,
        deploy_sync: Any = None,
        # #289: durable log-signature memory. None in tests / legacy callers,
        # in which case clustering still runs for the shadow comparison but
        # nothing is persisted and no signature can be called "new".
        signatures_repo: Any = None,
        # #832: what the stack learned of its correlation-id tokens (``SignaturePartsRepository``). None: nothing is
        # learned, and every token is judged by its shape, whatever the stack's ``learned_ids`` says.
        parts_repo: Any = None,
        # Spec 2026-09-29 §3.1: the forge reads resolve through the registry;
        # None keeps the pre-registry env lookup.
        credential_resolver: Any = None,
        # Spec 2026-10-25: accepts this stack's tracked drafts that clear its
        # auto-accept bar, ``(repo, bar) -> accepted``. None: nothing is
        # accepted without a person, whatever the setting says.
        auto_acceptor: Any = None,
        # Local models (docs/providers.md): the model on the operator's own
        # server an analysis runs on first, '' for none. Read per analysis so
        # a change on the LLM Providers page applies to the next tick. None:
        # every analysis runs on its own model.
        local_first_model: Callable[[], Awaitable[str]] | None = None,
        # #172: ``() -> masks``, the stack's own signature masks as its row
        # holds them now (None when the row is gone). Read every tick, so a
        # PUT applies to the next one without a restart. None: the masks the
        # stack had when this watcher was built (``config``), for good.
        signature_masks: Callable[[], Awaitable[Any]] | None = None,
        # #169: ``() -> policy``, the settings document's slop_policy as the
        # stack's repository reads it now: what the analysis is told of slop,
        # the kinds its verdict may name and the heading of a slop finding's
        # ticket. None: the section's defaults, for good.
        slop_policy: Callable[[], Awaitable[SlopPolicySettings]] | None = None,
        # #738: ``() -> section``, the settings document's watcher section as the deployment sets it now: whether
        # drafts are auto-accepted and their bar, and how long a signature found clean is held. Read every tick,
        # under the stack's own values of its keys (``config.section_overrides``), so a change applies to the next
        # tick without a restart. None: the section's defaults, for good.
        watcher_settings: Callable[[], Awaitable[WatcherSettings]] | None = None,
        # #746: ``() -> stack``, this stack's row as it is stored now (None when it is gone). Read before every
        # scheduled tick and every tick started by hand (:meth:`refresh`), so a PUT applies to the next tick without
        # a restart: its settings, LogQL and whether it is enabled. None: the stack this watcher was built with
        # (``config``), for good.
        stack_reader: Callable[[], Awaitable[WatcherStack | None]] | None = None,
        # #746: ``stack -> filer``, the draft filer a stack's tracker and target build, for a row whose tracker
        # changed. None: the filer this watcher was built with, for good.
        filer_for: Callable[[WatcherStack], Any] | None = None,
        # #898: Stage 1 sandbox-free cluster classifier dependencies and first-class deploy ledger.
        # All optional (None disables Stage 1 classification and keeps existing single-stage behavior).
        background_calls: Any = None,
        stage1_model_reader: Callable[[], Awaitable[str]] | None = None,
        deploy_events_repo: Any = None,
    ) -> None:
        self._config = config
        self._stack_reader = stack_reader
        self._filer_for = filer_for
        self._background_calls = background_calls
        self._stage1_model_reader = stage1_model_reader
        self._deploy_events = deploy_events_repo
        # #746: stopped by the fleet. No tick starts from then on, one started by hand included; a tick under way
        # finishes.
        self._retired = False
        self._signature_masks = signature_masks
        self._slop_policy = slop_policy
        self._watcher_settings = watcher_settings
        # The watcher section as last read; until one read has worked, its defaults.
        self._section: WatcherSettings = WATCHER.defaults()
        # The masks the last tick clustered with; until one has, the stack's
        # masks at startup.
        self._masks: SignatureMasks = _compiled_masks(
            getattr(config, "watcher_signature_masks", ()), stack=str(getattr(config, "watcher_repo", "") or "")
        )
        # #841: where the last fetch's lines start when Loki cut it at the line cap (its oldest line), None when it
        # did not. A cut window's older lines are never fetched, so only the time after the cut is recorded.
        self._fetch_cut_at: datetime | None = None
        # #835: the raw samples of each signature id an open case is on, by id. A row's samples are written once,
        # with its first lines, and never change, so each is read once. An id with no row yet is read again. Only
        # open cases' ids are kept: one whose case closed or moved is dropped the next tick.
        self._samples: dict[str, list[str]] = {}
        # #835: each open case's line today, by its id (which its stored template is the line of), with how many
        # samples it was read from, all read under the rules in _read_under: read again only when the samples or the
        # rules change, so a tick costs a lookup per open case.
        self._read_today: dict[str, tuple[int, LineToday | None]] = {}
        self._read_under: Any = None
        # #835: this tick's open cases that today's rules no longer key on their line, by each template their raw
        # line has today: what a proposal's line is matched to when no case is on its id.
        self._lines_today: dict[str, dict[str, Any]] = {}
        self._local_first_model = local_first_model
        self._auto_acceptor = auto_acceptor
        self._credential_resolver = credential_resolver
        self._metrics = metrics or NULL_METRICS
        self._jobs = jobs_repo
        self._runs = watcher_runs_repo
        self._integrations = integration_repo
        self._executor = executor
        self._filer = filer
        self._http = http_client
        self._webhook_notifier = webhook_notifier
        self._patterns = patterns_repo
        self._signatures = signatures_repo
        self._parts = parts_repo
        # #832: the stack's learned decisions as last read, and when the latest of them was made: each tick reads
        # only the ones made since, as a decision only moves forward, and all of them again when the store went back
        # (rows deleted or pruned). Replaced, never changed in place, so a view of them stays as it was made; each
        # change bumps the view's version, what a reader that keeps what it made with them keys on.
        self._learned: dict[str, Mapping[int, str]] = {}
        self._learned_since: datetime | None = None
        self._learned_view = LearnedIds({})
        self._parts_pruned_at: datetime | None = None
        self._cases = cases_repo
        self._recorder = case_recorder
        self._deploy_sync = deploy_sync
        self._running_tick = asyncio.Lock()
        # The model and key of the tick now running, when one was started by hand.
        self._run_with: Any = None
        # #270: env var name -> Loki's verdict on that query. Empty until
        # validate_queries() has run, which reads as "unverified".
        self._query_checks: dict[str, LogQLCheck] = {}
        self._sleep = asyncio.sleep  # seam: loop tests drive the interval
        self._now: Callable[[], datetime] = lambda: datetime.now(UTC)  # seam: loop scheduling
        # #335: consecutive failures of the tick-attempt write (see health).
        self._mark_failures = 0
        # Publish the starting health LAST: `health` reads the attributes
        # above, so this has to be the final line of __init__.
        self._metrics.watcher_health(self.health, stack=self._repo)

    # ---- the stack's row (#746) ---------------------------------------------

    @property
    def stack_config(self) -> Any:
        """The config this stack's ticks read now: its row's overrides over the process config."""
        return self._config

    def retire(self) -> None:
        """Stopped by the fleet (#746): no tick starts from now on, and a tick under way finishes. A tick started by
        hand that checked the stack before it stopped answers :data:`NOT_WATCHED` and writes nothing, so a stack
        nobody watches never gets its series back."""
        self._retired = True

    @property
    def ticking(self) -> bool:
        """Whether a tick is running now; a watcher stopped meanwhile finishes it first."""
        return self._running_tick.locked()

    async def refresh(self) -> bool:
        """Read this stack's row now and apply it to the ticks that follow; False when it is gone or disabled.

        Its settings, LogQL, tracker and target apply to the next tick without a restart (#746). A changed tracker
        or target builds the stack's filer again; a changed LogQL leaves the queries unverified, so the scheduled
        loop asks Loki about them again before it ticks on them. A row that cannot be read leaves the row last read
        in force: a database blip neither stops a stack nor changes what it reads.
        """
        if self._retired:
            return False
        if self._stack_reader is None:
            return True
        try:
            stack = await self._stack_reader()
        except Exception:  # noqa: BLE001 - the row last read still applies
            logger.warning("watcher_stack_unread", stack=self._repo, exc_info=True)
            return True
        if stack is None or not stack.enabled:
            return False
        async with self._running_tick:
            self._apply_stack(stack)
        return True

    def _apply_stack(self, stack: WatcherStack) -> None:
        before = getattr(self._config, "stack", None)
        if stack == before:
            return
        base = getattr(self._config, "base", self._config)
        self._config = StackConfig(base, stack)
        changed = sorted(
            name
            for name in ("logql", "tracker", "tracker_target", "settings")
            if before is None or getattr(before, name) != getattr(stack, name)
        )
        if {"tracker", "tracker_target"} & set(changed) and self._filer_for is not None:
            self._filer = self._filer_for(stack)
        if before is None or (before.logql, before.settings.get("deploy_logql")) != (
            stack.logql,
            stack.settings.get("deploy_logql"),
        ):
            # The queries Loki judged are not the ones the stack reads now.
            self._query_checks = {}
            self._metrics.watcher_health(self.health, stack=self._repo)
        self._metrics.watcher_stack_cap(stack=self._repo, cap=int(self._config.watcher_max_open_proposals))
        logger.info("watcher_stack_reloaded", stack=self._repo, changed=changed)

    # ---- query validation (#270) -------------------------------------------

    @property
    def health(self) -> str:
        """Surfaced on /health/ready. Worst state across both queries wins.

        - ``missing_logql`` / ``invalid_logql`` / ``loki_misconfigured`` — a
          fault an operator has to fix (degrades readiness).
        - ``tick_unrecordable`` — the tick-attempt mark cannot be written, so
          no tick runs (#335). Also a fault an operator has to fix; reported
          after ``_MARK_FAILURES_BEFORE_UNHEALTHY`` in a row so one blip on
          the database does not flap readiness.
        - ``unverified`` — not probed yet, or Loki did not answer: no evidence
          that anything is wrong.
        - ``ok``
        """
        statuses = {check.status for check in self._query_checks.values()}
        for status, name in _FAULT_HEALTH.items():
            if status in statuses:
                return name
        if self._mark_failures >= _MARK_FAILURES_BEFORE_UNHEALTHY:
            return "tick_unrecordable"
        if not statuses or LogQLStatus.UNREACHABLE in statuses:
            return "unverified"
        return "ok"

    @property
    def tick_blocked(self) -> bool:
        """True while a tick could only record another error row.

        Decided by WATCHER_LOGQL alone: a faulty deploy-marker query is
        unhealthy and alarms, but that briefing section is fail-open, so it
        costs no ticks. Unverified/unreachable does not block either —
        run_once stays fail-open against a Loki that is merely down.
        """
        primary = self._query_checks.get("WATCHER_LOGQL")
        return primary is not None and primary.status in _FAULT_HEALTH

    async def validate_queries(self) -> dict[str, LogQLCheck]:
        """Ask Loki whether the configured LogQL parses; never raises.

        A missing query, one Loki refuses, or an endpoint that is not a usable
        Loki is logged CRITICAL and marks the watcher unhealthy — every tick
        would otherwise fail the same way in silence, as a backslash-escaped
        WATCHER_LOGQL did for nine days. An unreachable Loki is only a
        warning: it says nothing about the query, and the orchestrator must
        come up without its log store.
        """
        queries = {"WATCHER_LOGQL": getattr(self._config, "watcher_logql", "") or ""}
        deploy_logql = getattr(self._config, "watcher_deploy_logql", "") or ""
        if deploy_logql:  # optional: empty = the briefing skips deploy markers
            queries["WATCHER_DEPLOY_LOGQL"] = deploy_logql

        checks: dict[str, LogQLCheck] = {}
        for env_var, logql in queries.items():
            if not logql.strip():
                check = LogQLCheck(LogQLStatus.MISSING, f"{env_var} is not set")
            else:
                check = await check_logql(self._config.watcher_loki_url, logql, http_client=self._http)
            checks[env_var] = check
            if check.status is LogQLStatus.MISSING:
                logger.critical(
                    "watcher_logql_missing",
                    env_var=env_var,
                    hint=f"WATCHER_ENABLED=true but {env_var} is empty: the watcher will not tick. "
                    "Set the watched stack's LogQL in the root .env and recreate the orchestrator.",
                )
            elif check.status is LogQLStatus.INVALID:
                logger.critical(
                    "watcher_logql_invalid",
                    env_var=env_var,
                    logql=logql,
                    detail=check.detail,
                    hint=_invalid_logql_hint(logql),
                )
            elif check.status is LogQLStatus.MISCONFIGURED:
                logger.critical(
                    "watcher_loki_misconfigured",
                    env_var=env_var,
                    loki_url=mask_url_credentials(self._config.watcher_loki_url),
                    detail=check.detail,
                    hint="the endpoint answered, but not as a Loki that accepts this request: check "
                    "WATCHER_LOKI_URL (host, port, path prefix — Prometheus answers 404 here) and any "
                    "auth in front of Loki. The query itself was not judged.",
                )
            elif check.status is LogQLStatus.UNREACHABLE:
                logger.warning("watcher_logql_unverified", env_var=env_var, detail=check.detail)
            else:
                logger.info("watcher_logql_valid", env_var=env_var)
        self._query_checks = checks
        self._metrics.watcher_health(self.health, stack=self._repo)
        return checks

    # ---- loki -------------------------------------------------------------

    async def _fetch_log_lines(self, start: datetime, end: datetime) -> list[str]:
        """Matching log lines over the window, newest first, capped + prefixed.

        Kept as the string API every existing caller uses; the structured form
        below is what #289's clustering needs.
        """
        return [f"[{e.service or '?'}] {e.line}" for e in await self._fetch_log_entries(start, end)]

    async def _fetch_log_entries(self, start: datetime, end: datetime) -> list[LogEntry]:
        """Matching log entries over the window, newest first, capped.

        Keeps the two things ``_fetch_log_lines`` threw away: the Loki
        timestamp (so a cluster has a real first/last seen and therefore a real
        rate) and the container label as ``service`` — deliberately NOT folded
        into the line, so the service never lands in a signature template where
        a replica number would fragment it.
        """
        self._fetch_cut_at = None
        params = {
            "query": self._config.watcher_logql,
            "start": str(int(start.timestamp() * 1e9)),
            "end": str(int(end.timestamp() * 1e9)),
            "limit": str(self._config.watcher_max_log_lines),
            "direction": "backward",
        }
        client = self._http or httpx.AsyncClient(timeout=30.0)
        try:
            resp = await client.get(f"{self._config.watcher_loki_url}/loki/api/v1/query_range", params=params)
            resp.raise_for_status()
            body = resp.json()
        finally:
            if self._http is None:
                await client.aclose()

        entries: list[tuple[str, LogEntry]] = []  # (raw ns ts, entry)
        dropped = 0
        fetched: list[datetime | None] = []  # every line Loki returned, noise included: where its cut fell
        for stream in (body.get("data") or {}).get("result") or []:
            container = (stream.get("stream") or {}).get(SERVICE_LABEL, UNKNOWN_SERVICE)
            for ts, line in stream.get("values") or []:
                fetched.append(_loki_ts(ts))
                stripped = line.strip()
                # #368: a DEBUG/INFO/TRACE line that matched only because its
                # body contains the word "error" must not reach the prompt.
                # WATCHER_LOGQL carries the same exclusion so Loki does the
                # work and the line cap is spent on signal; this is the
                # guarantee that holds whatever an operator puts in that var.
                if is_noise_line(stripped):
                    dropped += 1
                    continue
                entries.append((ts, LogEntry(line=stripped, timestamp=_loki_ts(ts), service=container)))
        if dropped:
            # Expected to be 0 once the selector carries LOGQL_LEVEL_EXCLUSION;
            # a non-zero count means the deployed selector has drifted from it.
            logger.info("watcher_noise_lines_dropped", dropped=dropped, kept=len(entries))
        # Sort on the RAW nanosecond string, as before: it sorts identically to
        # the parsed value and cannot be thrown off by an unparseable stamp.
        entries.sort(key=lambda e: e[0], reverse=True)
        # #841: Loki returns the newest ``limit`` lines of the window, so a full answer leaves out its oldest lines,
        # and the next window starts where this one ends: they are never fetched. A stamp that cannot be read
        # cannot place the cut, so then nothing of the window counts as recorded.
        if len(fetched) >= self._config.watcher_max_log_lines:
            self._fetch_cut_at = end if any(at is None for at in fetched) else min(at for at in fetched if at)
        return [entry for _, entry in entries[: self._config.watcher_max_log_lines]]

    def _recorded_from(self, entries: Sequence[LogEntry], window_start: datetime, window_end: datetime) -> datetime:
        """Where this window's lines are all in hand (#841): its start, or where Loki cut it at the line cap.

        The fetch notes the cut (:attr:`_fetch_cut_at`). A window of as many
        lines as the cap whose fetch noted none (a source other than Loki) is
        read as cut at its oldest line, and one with a line it cannot place in
        time as holding nothing: ``window_end``, an empty span.
        """
        cut = self._fetch_cut_at
        if cut is None and len(entries) >= self._config.watcher_max_log_lines:
            stamps = [entry.timestamp for entry in entries]
            cut = window_end if any(at is None for at in stamps) else min(at for at in stamps if at is not None)
        return window_start if cut is None else min(max(cut, window_start), window_end)

    async def _read_time(
        self, window_start: datetime, window_end: datetime, recorded_from: datetime | None
    ) -> list[Span] | None:
        """The time the stack's ticks read, this window's included (#838): a line's silence counts only over it,
        summed between two sightings, so time no tick read is not kept as the line's silence and read time on either
        side of a hole still is.

        The runs' read time (:meth:`WatcherRunsRepository.read_spans`) back
        over two of the periods a silence is kept for, and this window's own
        from ``recorded_from``: Loki never returned its lines before its cut.
        None, which counts from the line's last sighting as before, when the
        runs cannot be read.
        """
        try:
            spans = await self._runs.read_spans(
                repo=self._repo, since=window_start - 2 * SILENCE_PERIOD, slack=_RECORDED_MARGIN + _READ_SLACK
            )
        except Exception:  # noqa: BLE001
            logger.warning("watcher_read_time_failed", stack=self._repo, exc_info=True)
            return None
        # isinstance, not truthiness: test doubles answer any attribute.
        if not isinstance(spans, list):
            return None
        own = max(recorded_from or window_start, window_start)
        return [*spans, (own, window_end)] if own < window_end else list(spans)

    def _records_windows(self) -> bool:
        """Whether a tick writes its window's lines to the signature memory at all: it has one, and clustering is on."""
        return self._signatures is not None and self._clustering_mode() != "off"

    async def _services_logged(self, start: datetime, end: datetime) -> dict[str, Span]:
        """For each of the stack's services, the time from ``start`` to ``end`` Loki saw it log, whatever it said
        (#841): the newest run of five-minute buckets that each hold one of its lines.

        One count from Loki over the stream selector the stack's LogQL starts
        with (:mod:`embry0.services.log_liveness`). No selector, no answer, or
        no line claims nothing.
        """
        selector = stream_selector(self._config.watcher_logql)
        if selector is None:
            logger.warning("watcher_liveness_no_selector", stack=self._repo)
            return {}
        claims = await services_logged(self._config.watcher_loki_url, selector, start, end, http_client=self._http)
        logger.info("watcher_liveness_checked", stack=self._repo, services=None if claims is None else len(claims))
        return claims or {}

    # ---- log-signature clustering (#289, SH-P3.1) --------------------------

    def _clustering_mode(self) -> str:
        """``off`` / ``shadow`` / ``on``. Anything unrecognised reads as ``off``.

        An unknown value must not silently behave like ``on`` — that would be a
        typo in the environment quietly changing what the model is shown.
        """
        mode = str(getattr(self._config, "log_clustering_mode", "shadow") or "shadow").strip().lower()
        return mode if mode in {"off", "shadow", "on"} else "off"

    async def _unchanged_window(self, delta: WindowDelta | None, settings: WatcherSettings) -> tuple[str, str] | None:
        """The action and why this window need not be analysed, or ``None`` if it must be.

        Three ways a window earns a skip:

        * **Nothing is notable.** Every signature is one this repo has seen at
          about this volume recently.
        * **Everything notable is already held.** A signature can be new to
          ``log_signatures`` and still belong to a case that is open — for
          instance the tick right after a fault was filed. Paying a model to
          re-describe a finding already in the ledger buys nothing; #290's
          dedupe would discard the proposal afterwards anyway, having paid.
          A case whose line's id a rule change replaced was re-keyed to the
          new one earlier in the tick (:meth:`_rekey_held_cases`).
        * **Everything notable was read a moment ago** (spec 2026-10-25). A
          signature an analysis found no issue in within the stack's
          ``skip_known_hours``, whose volume has not outgrown what that
          analysis read by the spike factor. A known warning that comes and
          goes reads as ``regressed`` on every return, and was paid for each
          time. That skip is ``skipped_known``; the other two ``no_change``.

        Returns a human-readable reason so the run row says *why* it skipped;
        a bare `no_change` with no detail is the sort of row that becomes
        unexplainable a month later.

        In ``shadow`` the reason is logged and discarded by the caller, so the
        decision can be compared against what the analysis actually found
        before anyone trusts it.
        """
        mode = settings.skip_unchanged_mode
        if mode == "off" or delta is None:
            return None

        hours = settings.skip_known_hours
        counts = delta.counts()
        action = "no_change"
        if not delta.has_notable:
            reason = f"no new, spiking or regressed signature in {len(delta.changes)} cluster(s)"
        else:
            notable = delta.notable_changes
            open_ids: set[str] = set()
            if self._ledger_on():
                try:
                    open_ids = await self._cases.open_signature_ids(repo=self._repo or None)
                except Exception:
                    # A ledger that cannot be read is not evidence that nothing
                    # changed. Analyse — the expensive direction is the safe one.
                    logger.warning("watcher_open_signatures_unreadable", exc_info=True)
                    return None
            unheld = [c for c in notable if c.signature_id not in open_ids]
            known = await self._recently_clean(unheld, hours=hours)
            if any(c.signature_id not in known for c in unheld):
                return None
            if known:
                action = "skipped_known"
                reason = f"{len(known)} notable signature(s) found clean by an analysis in the last {hours} h"
                if len(notable) > len(known):
                    reason += f", {len(notable) - len(known)} with an open case"
            else:
                reason = f"all {len(notable)} notable signature(s) already have an open case"

        logger.info(
            "watcher_skip_shadow" if mode == "shadow" else "watcher_skip_unchanged",
            mode=mode,
            action=action,
            reason=reason,
            **counts,
        )
        return action, reason

    async def _moved_lines(
        self, case: dict[str, Any], target: str, entries: Sequence[LogEntry], masks: SignatureMasks, recorded: bool
    ) -> int:
        """How far the new id's total in the ledger is from where the case counts on, as it moves to ``target`` (#956).

        The case counted each of this window's lines up to its own signature's last sighting, under that id. With the
        window ``recorded``, the new id's total holds the later ones too, which nothing counted yet: how many they are.
        Where its write failed, a tick that reads the window again gives the new id every line past its own last
        sighting, those the case counted included: how many of these there are, below 0. If no tick reads them again,
        the case counts that many lines too few, never one twice.
        """
        if self._signatures is None or not entries:
            return 0
        lines = [
            entry.timestamp
            for entry in entries
            if entry.timestamp is not None and signature_id(normalize_line(entry.line, masks)) == target
        ]
        own = await self._signatures.get(str(case.get("signature_id") or ""), repo=self._repo or None)
        if own is None:
            return len(lines) if recorded else 0
        if recorded:
            return sum(1 for at in lines if at > own.last_seen_at)
        new = await self._signatures.get(target, repo=self._repo or None)
        return -sum(1 for at in lines if at <= own.last_seen_at and (new is None or at > new.last_seen_at))

    async def _rekey_held_cases(
        self,
        clusters: Sequence[LogCluster],
        masks: SignatureMasks,
        entries: Sequence[LogEntry] = (),
        recorded: bool = True,
    ) -> None:
        """Re-key each open finding whose stored template is one of this window's under today's rules.

        A case is keyed on the id its line had when it was opened. A rule
        added since (a built-in mask, or one of the stack's own, #172) gives
        the line another id, and every reader that finds the case by its id
        loses it: the dedupe files the line again, the skip check pays to
        analyse it, and confirm-healed reads the old id gone quiet as healed.
        So the case is moved to the line's id now, in the ledger, before any of
        them reads it this tick. Only a case whose stored template today's
        rules change is a candidate (:func:`_earlier_templates`); once moved,
        its template is today's, so it is not read again. A case moves only
        when exactly one line it fits was logged in the last
        :data:`_REKEY_MEMORY_DAYS` days, that line is in this window, and its
        own line is not among them: a template that fits two lines stays put
        however the windows that follow fall, so none of them can flip it.
        The memory is read only for a case one of whose lines this window
        shows, and the database matches it (``lines_like``), so it is every
        such line of those days, however many others the stack logged.
        ``entries`` are the window's lines and ``recorded`` whether the ledger
        holds them, from which a moved case counts each of its own once
        (:meth:`_moved_lines`).
        Best effort: a ledger that cannot be read or written costs no tick.
        """
        self._lines_today = {}
        if not clusters or not self._ledger_on():
            return
        try:
            window = {cluster.signature_id: cluster.template for cluster in clusters}
            # A fallback signature is not the case's own line (#975): there is nothing to follow.
            open_cases = [
                case
                for case in await self._cases.open_cases_of(repo=self._repo)
                if signature_source_of(case) != SignatureSource.FALLBACK
            ]
            followed = await self._follow_lines_today(open_cases, window, masks, entries, recorded)
            candidates = [
                (case, earlier)
                for case, earlier in _earlier_templates(open_cases, masks)
                # A case none of whose lines this window shows cannot move this tick: nothing is read for it.
                if case["id"] not in followed
                and any(earlier.holds(template) for template in window.values())
                # #833: its own raw line still reads as its stored template, so nothing was taken from it.
                and not _kept_by_its_samples(case, self._read_today)
            ]
            if not candidates:
                return
            # The lines of late, not this window's alone: a case whose template fits two lines must not follow
            # whichever of them a window happens to show (the watcher's memory of them is log_signatures).
            lines = dict(window)
            if self._signatures is not None:
                since = self._now() - timedelta(days=_REKEY_MEMORY_DAYS)
                for row in await self._signatures.lines_like(
                    templates=[earlier.again for _, earlier in candidates],
                    heads=[head for _, earlier in candidates if (head := earlier.long_head) is not None],
                    since=since,
                    repo=self._repo or None,
                ):
                    lines.setdefault(row.signature_id, row.template)
            for case, earlier in candidates:
                holding = sorted(signature for signature, template in lines.items() if earlier.holds(template))
                if case.get("signature_id") in holding:
                    continue  # its own line still fires: nothing was taken from it
                if len(holding) > 1:
                    # A template that fits two lines says which of them it is no more than it says the other: the
                    # case stays where it is, and confirm-healed reads both (confirm_sweep).
                    logger.info("watcher_case_rekey_ambiguous", case_id=case["id"], signature_ids=holding)
                    continue
                if not holding or holding[0] not in window:
                    continue
                [signature] = holding
                moved = await self._recorder.signature_rekeyed(
                    str(case["id"]),
                    signature_id=signature,
                    signature=window[signature],
                    moved_lines=await self._moved_lines(case, signature, entries, masks, recorded),
                )
                logger.info(
                    "watcher_case_signature_rekeyed",
                    case_id=case["id"],
                    from_signature_id=case.get("signature_id"),
                    signature_id=signature,
                    written=moved,
                )
        except Exception:
            logger.warning("watcher_case_rekey_failed", stack=self._repo, exc_info=True)

    async def _follow_lines_today(
        self,
        cases: Sequence[dict[str, Any]],
        window: dict[str, str],
        masks: SignatureMasks,
        entries: Sequence[LogEntry] = (),
        recorded: bool = True,
    ) -> set[str]:
        """Move each open finding to the line its raw samples give under today's rules, where that is another line
        and this window shows it (#835). Returns the cases it looked at this way.

        Re-normalizing a stored template sees a rule that masks more than it
        did, never one that masks less (a stack's mask removed, renamed or
        narrowed), as every rule leaves a placeholder as it is. The case's own
        raw line, kept as its signature row's samples, reads as today's rules
        make it either way. A case whose samples give one template today, not
        its stored one, moves to that line when this window shows it and does
        not show its own; samples that give several stay where they are, as a
        template that fits two lines does. Either way the case is listed under
        each of those templates for this tick's dedupe (:attr:`_lines_today`).
        A case none of whose rows keeps a sample is left to the stored
        template's own check (:func:`_earlier_templates`).

        The move is recorded as one on the line today (``by``): for a mask
        removed or narrowed, or one that no longer compiles, the samples'
        line carries their record's raw id, so the case now follows one
        record of its error. Confirm-healed never reads such a case as
        settled.

        Each case's samples and line today are read once and kept while it is
        open, so a tick's cost is a lookup per open case.
        """
        watched = [case for case in cases if case.get("origin") == "watcher" and case.get("signature")]
        if self._signatures is None or not watched:
            self._samples, self._read_today = {}, {}
            return set()
        wanted = [str(case["signature_id"]) for case in watched if case.get("signature_id")]
        self._samples = {each: self._samples[each] for each in wanted if each in self._samples}
        self._read_today = {each: self._read_today[each] for each in wanted if each in self._read_today}
        missing = [each for each in wanted if each not in self._samples]
        if missing:
            self._samples.update(await self._signatures.samples_of(missing, repo=self._repo or None))
        # #832: on a stack that applies what it learned, the masks carry its decisions, which read a line too; the
        # decisions' version changes whenever they do.
        learned = learned_of(masks)
        rules = (
            tuple((pattern.pattern, replacement) for pattern, replacement in masks),
            None if learned is None else (id(learned.decisions), learned.version),
        )
        if rules != self._read_under:
            self._read_today, self._read_under = {}, rules
        looked: set[str] = set()
        for case in watched:
            sid = str(case.get("signature_id") or "")
            samples = self._samples.get(sid, [])
            kept = self._read_today.get(sid)
            if kept is not None and kept[0] == len(samples):
                today = kept[1]
            else:
                today = line_today(str(case["signature"]), samples, masks)
                self._read_today[sid] = (len(samples), today)
            if today is None or not today.moved:
                continue
            looked.add(str(case["id"]))
            for template in today.templates:
                self._lines_today.setdefault(template, case)
            if case.get("signature_id") in window:
                continue  # its own line still fires
            if len(today.templates) > 1:
                logger.info(
                    "watcher_case_rekey_ambiguous",
                    case_id=case["id"],
                    signature_ids=sorted(signature_id(each) for each in today.templates),
                )
                continue
            [template] = today.templates
            target = signature_id(template)
            if target not in window:
                continue
            moved = await self._recorder.signature_rekeyed(
                str(case["id"]),
                signature_id=target,
                signature=template,
                by="line_today",
                moved_lines=await self._moved_lines(case, target, entries, masks, recorded),
            )
            logger.info(
                "watcher_case_signature_rekeyed",
                case_id=case["id"],
                from_signature_id=case.get("signature_id"),
                signature_id=target,
                written=moved,
                by="line_today",
            )
        return looked

    async def _anchor(
        self,
        proposal: dict[str, Any],
        job_id: str | None,
        clusters: Sequence[LogCluster],
        delta: WindowDelta | None,
        masks: SignatureMasks,
    ) -> SignatureAnchor | None:
        """The signature a proposal is filed under: its named line's, else what its evidence and title say.

        A named line (#975) is looked for among the lines embry0 has: as one
        of the window's, of the results of its job's log queries, or, when the
        evidence quotes it too, of the signature memory, and only then as a shortened copy of one of the
        first two, so a drill-down line is never taken for a window line it
        resembles. One found nowhere is not known to be its line: its
        signature serves the dedupe alone (:attr:`SignatureSource.NAMED`).
        """
        line = proposal.get("log_line")
        if delta is None or delta.primary is None or not line:
            return anchor_signature(proposal["title"], proposal["body"], clusters, delta, masks=masks)

        def found(cluster: LogCluster, match: AnchorMatch, count: int = 1) -> SignatureAnchor:
            return SignatureAnchor(
                cluster.signature_id, cluster.template, count, SignatureSource.EVIDENCE, match, (cluster.signature_id,)
            )

        def named(among: Sequence[LogCluster], *, exact: bool) -> LogCluster | None:
            return next((hit for form in forms if (hit := map_named(form, among, exact=exact, masks=masks))), None)

        services = {service for cluster in clusters for service in cluster.services}
        forms = named_forms(line, services)
        if sets_aside(proposal["body"], forms[0], masks):
            return unknown_anchor()  # it names a line its own evidence rules out: neither can be believed
        if hit := named(clusters, exact=True):
            return found(hit, AnchorMatch.LINE, hit.count)
        queried = cluster_entries(await self._queried_lines(job_id), masks=masks)
        # What the job kept of a result is redacted: a line that lost a token to that has an id no line logged later
        # gets, so only the memory's raw samples can say which line it is.
        whole = [cluster for cluster in queried if REDACTED not in cluster.template]
        if hit := named(whole, exact=True):
            return found(hit, AnchorMatch.DRILL_DOWN)
        for form in forms:
            if hit := await self._recorded_line(form, masks):
                if evidence_quotes(proposal["body"], hit, masks):
                    return found(hit, AnchorMatch.RECORDED)
                # A line this job neither read nor quotes: that it was logged once does not make it the finding's.
                return SignatureAnchor(
                    hit.signature_id, hit.template, 1, SignatureSource.NAMED, AnchorMatch.RECORDED, ()
                )
        if hit := named(clusters, exact=False):
            return found(hit, AnchorMatch.SIMILARITY, hit.count)
        if hit := named(whole, exact=False):
            return found(hit, AnchorMatch.DRILL_DOWN)
        return unverified_anchor(forms[0], masks)

    async def _queried_lines(self, job_id: str | None) -> list[LogEntry]:
        """The log lines this job's own log queries returned; none when they cannot be read."""
        if not job_id:
            return []
        try:
            return queried_lines(await self._jobs.tool_results(job_id, LOGS_TOOL))
        except Exception:
            logger.warning("watcher_queried_lines_unreadable", job_id=job_id, exc_info=True)
            return []

    async def _recorded_line(self, line: str, masks: SignatureMasks) -> LogCluster | None:
        """The recorded signature a line is one of, by its id or, where the line is redacted, by the one signature
        whose raw sample reads the same once redacted; None when neither or several are."""
        if self._signatures is None:
            return None
        repo, template = self._repo or None, normalize_line(line, masks)
        try:
            row = await self._signatures.get(signature_id(template), repo=repo)
            if row is not None:
                return LogCluster(row.signature_id, row.template, 1, row.sample_lines)
            if REDACTED not in template:
                return None
            rows = await self._signatures.templates_matching(redacted_pattern(template), repo=repo)
        except Exception:
            logger.warning("watcher_recorded_line_unreadable", exc_info=True)
            return None
        return map_named(line, [LogCluster(sid, text, 1, kept) for sid, text, kept in rows], exact=True, masks=masks)

    async def _open_case_named_alike(self, fingerprint: str, source: str | None) -> dict[str, Any] | None:
        """The open case with this finding's fingerprint, where the line of one of the two is not known for sure
        (#975): then no signature can tell that they are one finding. Two known lines are two findings."""
        case = await self._cases.find_by_fingerprint(fingerprint, origin=Origin.WATCHER, repo=self._repo or None)
        if case is None or case["stage"] == "closed":
            return None
        unsure = {SignatureSource.NAMED, SignatureSource.FALLBACK}
        return case if source in unsure or signature_source_of(case) in unsure else None

    async def _closed_case_holding(self, template: str | None, masks: SignatureMasks) -> dict[str, Any] | None:
        """The closed case whose stored template is ``template``'s line under today's rules, if any.

        A regression is linked back to the case that closed (#290). A closed
        case is frozen with the id its line had then, so when a rule changed
        that id since, it is found by its template, among the most recently
        closed :data:`_REGRESSION_SCAN_LIMIT`.
        """
        if not template:
            return None
        closed = await self._cases.closed_watcher_cases_with_signatures(
            repo=self._repo or None, limit=_REGRESSION_SCAN_LIMIT
        )
        for case, earlier in _earlier_templates(closed, masks):
            if earlier.holds(template) and not await self._closed_kept_by_its_samples(case, masks):
                return case
        return None

    async def _closed_kept_by_its_samples(self, case: dict[str, Any], masks: SignatureMasks) -> bool:
        """Whether a closed case's own raw samples read today as its stored template (:func:`_kept_by_its_samples`):
        then its line's id is as it was, and another line its template holds when read again is not its regression.
        A store that cannot be read keeps nothing, so the case is found by its template, as before #833."""
        sid = str(case.get("signature_id") or "")
        if self._signatures is None or not sid:
            return False
        try:
            samples = (await self._signatures.samples_of([sid], repo=self._repo or None)).get(sid, [])
        except Exception:
            logger.warning("watcher_closed_case_samples_unreadable", case_id=case.get("id"), exc_info=True)
            return False
        today = line_today(str(case.get("signature") or ""), samples, masks)
        return today is not None and today.reads_as(str(case.get("signature") or ""))

    async def _recently_clean(self, changes: Sequence[SignatureChange], *, hours: int) -> set[str]:
        """The signatures among ``changes`` an analysis found no issue in lately, at no more than spike volume since.

        Lately is the last ``hours``, the stack's ``skip_known_hours`` (0: never). A memory that
        cannot be read holds nothing, so the window is analysed: the
        expensive direction is the safe one.
        """
        if hours <= 0 or self._signatures is None or not changes:
            return set()
        try:
            clean = await self._signatures.clean_since(
                [c.signature_id for c in changes], repo=self._repo or None, since=self._now() - timedelta(hours=hours)
            )
        except Exception:
            logger.warning("watcher_analysed_signatures_unreadable", exc_info=True)
            return set()
        factor = float(getattr(self._config, "watcher_spike_factor", DEFAULT_SPIKE_FACTOR))
        return {
            c.signature_id
            for c in changes
            if c.signature_id in clean and c.count <= max(clean[c.signature_id], 1) * factor
        }

    async def _remember_analysed(self, clusters: Sequence[LogCluster], verdict: str) -> None:
        """Record what this window's analysis found in each of its signatures, for the gate above. Best effort."""
        if self._signatures is None or not clusters:
            return
        try:
            await self._signatures.mark_analysed(
                {c.signature_id: c.count for c in clusters}, repo=self._repo or None, verdict=verdict, at=self._now()
            )
        except Exception:
            logger.warning("watcher_analysed_mark_failed", exc_info=True)

    async def _settings_now(self) -> WatcherSettings:
        """The settings document's watcher section now (#738), under the stack's own values of its keys.

        A section that cannot be read is the one last read (its defaults until a read has worked), with a
        warning: a database blip must not turn auto-accept on or off, nor change what is held, for a tick.
        """
        if self._watcher_settings is not None:
            try:
                self._section = await self._watcher_settings()
            except Exception:  # noqa: BLE001 - the last section read still applies
                logger.warning("watcher_settings_unread", stack=self._repo, exc_info=True)
        own = getattr(self._config, "section_overrides", None) or {}
        return self._section.model_copy(update=own) if own else self._section

    async def _auto_accept_drafts(self, settings: WatcherSettings) -> None:
        """Accept the stack's tracked drafts that clear its auto-accept bar (spec 2026-10-25). Never costs the tick.

        ``settings`` is the watcher section as this tick read it (:meth:`_settings_now`).
        """
        if self._auto_acceptor is None:
            return
        if not settings.auto_accept:
            return
        from embry0.services.watcher_auto_accept import AutoAcceptBar

        try:
            accepted = await self._auto_acceptor(self._repo, AutoAcceptBar.from_settings(settings))
        except Exception:
            logger.warning("watcher_auto_accept_failed", stack=self._repo, exc_info=True)
            return
        if accepted:
            logger.info("watcher_auto_accepted", stack=self._repo, accepted=accepted)

    async def _learn_ids(
        self, entries: Sequence[LogEntry], masks: SignatureMasks, settings: WatcherSettings
    ) -> SignatureMasks:
        """Fold this window's fresh lines into what the stack learned of its correlation-id tokens (#832), and return
        the masks its signatures are made with this tick.

        Fresh lines are those after the end of the last window the stack's
        ticks read and recorded (#841), so a window read again (a skipped tick
        does not move it on) is not counted twice and cannot make a part look
        seen in more ticks than it was. ``off`` learns nothing and changes nothing.
        ``shadow`` learns and logs how many of the window's lines its
        decisions would give another template, applying none. ``on`` returns
        the masks carrying the decisions, read after this window's lines were
        folded in, so a part this window decides is decided for it too.
        Once a day the stack forgets the parts it has not seen for
        :data:`_PARTS_KEPT`. Learning is best effort: a store that cannot be
        read or written costs no tick, and keeps the decisions last read.
        """
        mode = settings.learned_ids
        if mode == "off" or self._parts is None or not entries:
            return masks
        readings: list[LineReading] = []
        try:
            # Each line read once as it reaches the correlation-id rule: its observations, and in shadow both
            # templates.
            readings = [read_line(entry.line, masks) for entry in entries]
            since = await self._runs.read_through(repo=self._repo)
            seen: dict[tuple[str, int], tuple[int, set[str]]] = {}
            for entry, reading in zip(entries, readings, strict=True):
                if since is not None and entry.timestamp is not None and entry.timestamp <= since:
                    continue
                for frame, place, value in reading.observations():
                    lines, values = seen.get((frame, place), (0, set()))
                    values.add(value)
                    seen[(frame, place)] = (lines + 1, values)
            now = self._now()
            await self._parts.observe(
                seen,
                repo=self._repo or None,
                at=now,
                min_values=settings.learned_ids_min_values,
                min_ticks=settings.learned_ids_min_ticks,
            )
            if self._parts_pruned_at is None or now - self._parts_pruned_at >= _PARTS_PRUNE_EVERY:
                await self._parts.prune(repo=self._repo or None, before=now - _PARTS_KEPT)
                self._parts_pruned_at = now
            await self._read_decisions()
        except Exception:
            logger.warning("watcher_learned_ids_failed", stack=self._repo, exc_info=True)
        if mode == "on":
            return with_learned(masks, self._learned_view)
        changed = [
            after for reading in readings if (after := reading.template(self._learned_view)) != reading.template(None)
        ]
        logger.info(
            "watcher_learned_ids_shadow",
            stack=self._repo,
            lines=len(entries),
            would_change=len(changed),
            would_mask=sum(1 for after in changed if "<id>" in after),
            decided_frames=len(self._learned),
        )
        return masks

    async def _read_signature_masks(self) -> SignatureMasks:
        """The stack's own signature masks for this tick (#172), read from its row.

        Every signature this tick computes uses them: the clustering, the
        signature memory and the attribution of a finding, or one line would
        get two signatures. A row that cannot be read keeps the last tick's
        masks: a database blip must not re-key every masked line for a tick.
        """
        if self._signature_masks is None:
            return self._masks
        try:
            stored = await self._signature_masks()
        except Exception:  # noqa: BLE001 - the last tick's masks still apply
            logger.warning("watcher_signature_masks_unreadable", stack=self._repo, exc_info=True)
            return self._masks
        if stored is not None:
            self._masks = _compiled_masks(stored, stack=self._repo)
        return self._masks

    async def _learned_masks(self, masks: SignatureMasks, settings: WatcherSettings) -> SignatureMasks:
        """The stack's masks carrying what it learned of its correlation-id tokens (#832), on a stack that applies it
        (``on``); as they are otherwise. Reads the decisions made since the last read, learning nothing: a quiet
        window is read again, so its lines are not fresh. Best effort, as learning is."""
        if settings.learned_ids != "on" or self._parts is None:
            return masks
        try:
            await self._read_decisions()
        except Exception:
            logger.warning("watcher_learned_ids_failed", stack=self._repo, exc_info=True)
        return with_learned(masks, self._learned_view)

    async def _read_decisions(self) -> None:
        """Fold in the decisions the stack's store made since the last read (#832).

        A decision only moves forward, so those made since are all that
        changed, unless the store went back: its rows deleted (the way to
        reset a stack's learning) or pruned. Then it holds fewer decisions
        than were read, and every one is read again, so the watcher and the
        sweep, which reads the store each pass, never disagree for long.
        """
        assert self._parts is not None
        repo = self._repo or None
        found, since = await self._parts.decisions(repo=repo, since=self._learned_since)
        learned = dict(self._learned)
        for frame, places in found.items():
            learned[frame] = {**learned.get(frame, {}), **places}
        if sum(len(places) for places in learned.values()) != await self._parts.decided(repo=repo):
            found, since = await self._parts.decisions(repo=repo)
            learned = {frame: dict(places) for frame, places in found.items()}
            logger.info("watcher_learned_ids_reread", stack=self._repo, decided_frames=len(learned))
        elif not found:
            self._learned_since = since
            return
        self._learned, self._learned_since = learned, since
        self._learned_view = LearnedIds(learned, self._learned_view.version + 1)

    async def _quiet_sightings(
        self, entries: Sequence[LogEntry], window_end: datetime, settings: WatcherSettings
    ) -> list[QuietSighting]:
        """A quiet window's signatures, each at its last line (#841): what it fetched and will not write.

        Made with the stack's masks, and on a stack that applies them the ids
        it learned (#832), as the memory would have them. A line whose time
        cannot be read is taken as seen at the window's end, the latest it can
        be. Clustering that fails keeps nothing, as it records nothing for a
        window that fills.
        """
        masks = await self._learned_masks(await self._read_signature_masks(), settings)
        try:
            clusters = cluster_entries(entries, masks=masks)
        except Exception:
            logger.warning("log_clustering_failed", stack=self._repo, exc_info=True)
            return []
        return [
            QuietSighting(c.signature_id, c.template, c.last_seen or window_end, shape_ids=tuple(c.shapes))
            for c in clusters
        ]

    async def _forget_kept(self, now: datetime) -> None:
        """Drop the stack's live time and quiet sightings no case can count any more (``KEPT_FOR``). Best effort:
        keeping them costs only room."""
        try:
            await self._runs.forget_kept(repo=self._repo, before=now - KEPT_FOR)
        except Exception:  # noqa: BLE001 - a prune never costs a tick
            logger.warning("watcher_kept_time_unforgotten", stack=self._repo, exc_info=True)

    async def _record_log_signatures(
        self,
        entries: Sequence[LogEntry],
        *,
        window_start: datetime,
        masks: SignatureMasks,
        recorded_from: datetime | None = None,
        window_end: datetime | None = None,
    ) -> tuple[list[LogCluster], WindowDelta | None, bool]:
        """Cluster the window, persist it, and classify what changed.

        Returns the ranked clusters (empty when clustering is off), the
        per-signature delta (``None`` when there is no durable memory to
        compare against), and whether the window's lines are now all in the
        signature memory (#841): false when clustering is off, there is no
        memory, or clustering or the write failed. The caller decides whether
        the clusters reach the prompt and whether the delta decides anything.

        Every failure here is swallowed: clustering is an observation, and a
        broken observation must never cost a tick its analysis — the one paid
        step it has. A tick with no delta falls back to the old behaviour
        rather than refusing to work. ``masks`` are the stack's own
        (:meth:`_read_signature_masks`). ``recorded_from`` and ``window_end``:
        where the window's lines are all in hand (:meth:`_recorded_from`), the
        window's part of the time a line's silence counts over
        (:meth:`_read_time`).
        """
        if self._clustering_mode() == "off":
            return [], None, False
        if not entries:
            # Nothing logged: the memory holds the whole window, as far as there is one.
            return [], None, self._signatures is not None
        try:
            clusters = cluster_entries(entries, masks=masks)
        except Exception:
            logger.warning("log_clustering_failed", exc_info=True)
            return [], None, False

        stats = cluster_stats(clusters)
        repo = self._repo or None
        new_ids: set[str] = set()
        delta: WindowDelta | None = None
        recorded = False
        if self._signatures is not None:
            try:
                # Ask BEFORE writing, or this window's own insert makes every
                # signature look like one we already knew — and makes every
                # last_window_count compare equal to itself.
                prior = await self._signatures.rows_for([c.signature_id for c in clusters], repo=repo)
                delta = classify_window(
                    clusters,
                    prior,
                    window_start=window_start,
                    spike_factor=float(getattr(self._config, "watcher_spike_factor", DEFAULT_SPIKE_FACTOR)),
                    spike_min_count=int(getattr(self._config, "watcher_spike_min_count", DEFAULT_SPIKE_MIN_COUNT)),
                    regression_silence_seconds=float(
                        getattr(
                            self._config,
                            "watcher_regression_silence_seconds",
                            DEFAULT_REGRESSION_SILENCE_SECONDS,
                        )
                    ),
                )
                new_ids = {c.signature_id for c in clusters if c.signature_id not in prior}
                # Record only what is NEW to each signature. A tick that does
                # not advance the query window (skipped_analysis_cap,
                # skipped_backlog, error) re-reads the same lines next hour,
                # and record_window ADDS counts — so re-recording a window
                # would inflate occurrence_count for lines already counted.
                # A line older than or equal to its signature's stored
                # last_seen_at has been counted; anything later has not.
                fresh = _fresh_entries(entries, prior, masks)
                # #832: the templates and frames the stack's decisions gave another than main's go beside their rows
                # from every line read, fresh or not: a window read again may hold a late line of another template
                # in a row that moved on with a later line. Keeping no count, they only move a time forward.
                if fresh or any(c.shapes or c.frames for c in clusters):
                    await self._signatures.record_window(
                        cluster_entries(fresh, masks=masks) if fresh else [],
                        repo=repo,
                        observed_at=window_start,
                        read_time=await self._read_time(window_start, window_end or window_start, recorded_from),
                        read=clusters,
                    )
                recorded = True
            except Exception:
                logger.warning("log_signatures_persist_failed", exc_info=True)
                delta = None

        top = clusters[0] if clusters else None
        primary = delta.primary if delta is not None else None
        logger.info(
            "log_clustering_window",
            mode=self._clustering_mode(),
            lines=stats["lines"],
            clusters=stats["clusters"],
            singletons=stats["singletons"],
            new_signatures=len(new_ids),
            changes=delta.counts() if delta is not None else None,
            primary_signature=primary.signature_id if primary else None,
            primary_change=primary.change.value if primary else None,
            # The headline of the shadow comparison: how much of the window the
            # ranked table can show that a raw tail of the same size cannot.
            top_signature=top.signature_id if top else None,
            top_count=top.count if top else 0,
            top_share=round(top.count / stats["lines"], 3) if top and stats["lines"] else 0.0,
        )
        return clusters, delta, recorded

    # ---- briefing context (RAV-1106/1138/1139) ----------------------------

    async def _fetch_recent_commits(self, limit: int = 10) -> list[str]:
        """Recent default-branch commits of the watched repo, newest first.

        RAV-1139: lets the analysis agent connect error onset to a specific
        change. Empty WATCHER_REPO disables the section.
        """
        repo = self._repo
        if not repo:
            return []
        from embry0.execution.github_client import GitHubClient

        client = GitHubClient(
            default_token=getattr(self._config, "github_token", "") or "",
            http_client=self._http,
            credential_resolver=self._credential_resolver,
        )
        resp = await client.get(f"/repos/{repo}/commits", repo=repo, params={"per_page": str(limit)})
        resp.raise_for_status()
        commits = resp.json()
        out: list[str] = []
        for c in commits[:limit]:
            sha = str(c.get("sha") or "")[:7]
            commit = c.get("commit") or {}
            date = str(((commit.get("committer") or {}).get("date")) or "")
            subject = (
                redact_bounded(str(commit.get("message") or "").splitlines()[0], 100) if commit.get("message") else ""
            )
            out.append(f"commit {sha} {date} {subject}")
        return out

    async def _fetch_deploy_markers(self, end: datetime, lookback_hours: int = 24, limit: int = 10) -> list[str]:
        """Deploy markers from Loki — when the watched stack was redeployed.

        Every line ``watcher_deploy_logql`` matches is one deploy, rendered
        verbatim (bounded), so a deploy script that pushes its own marker line
        works with no code change. Watchtower lines are the one special case
        (RAV-1139): its "Session done ... Updated=N" polls fire every few
        minutes, so only N>0 counts and is rendered as a recreate count.
        """
        markers: list[tuple[str, str]] = []
        for ts, source, line in await self._query_deploy_lines(end, lookback_hours):
            m = re.search(r"Updated=(\d+)", line)
            if m:
                if int(m.group(1)) == 0:
                    continue
                what = f"recreated {m.group(1)} container(s)"
            else:
                what = redact_bounded(line.strip(), _DEPLOY_MARKER_CHARS)
                if not what:
                    continue
            when = datetime.fromtimestamp(int(ts) / 1e9, tz=UTC).strftime("%Y-%m-%d %H:%M")
            markers.append((ts, f"deploy {when} UTC [{source}] {what}"))
        markers.sort(key=lambda e: e[0], reverse=True)
        return [line for _, line in markers[:limit]]

    async def _query_deploy_lines(self, end: datetime, lookback_hours: int) -> list[tuple[str, str, str]]:
        """Raw ``(ts_ns, source, line)`` matches of ``watcher_deploy_logql``."""
        logql = getattr(self._config, "watcher_deploy_logql", "") or ""
        if not logql:
            return []
        start = end - timedelta(hours=lookback_hours)
        params = {
            "query": logql,
            "start": str(int(start.timestamp() * 1e9)),
            "end": str(int(end.timestamp() * 1e9)),
            "limit": "200",
            "direction": "backward",
        }
        client = self._http or httpx.AsyncClient(timeout=30.0)
        try:
            resp = await client.get(f"{self._config.watcher_loki_url}/loki/api/v1/query_range", params=params)
            resp.raise_for_status()
            body = resp.json()
        finally:
            if self._http is None:
                await client.aclose()
        lines: list[tuple[str, str, str]] = []
        for stream in (body.get("data") or {}).get("result") or []:
            labels = stream.get("stream") or {}
            source = labels.get("container_name") or labels.get("job") or "?"
            for ts, line in stream.get("values") or []:
                lines.append((str(ts), str(source), str(line)))
        return lines

    async def _sync_deploys(self, end: datetime) -> None:
        """Report the watched stack's deploy markers to the ledger (#278).

        Fail-open and cheap when idle: one Loki query, and the forge is asked
        about ancestry only for a case that has a merge and no anchor yet.
        """
        repo = self._repo
        if self._deploy_sync is None or not repo:
            return
        try:
            lookback = await self._deploy_sync.lookback_hours(repo)
            lines = await self._query_deploy_lines(end, lookback)
            markers: list[DeployMarker] = []
            for ts, _source, line in lines:
                marker = parse_deploy_marker(line, datetime.fromtimestamp(int(ts) / 1e9, tz=UTC))
                if marker is not None:
                    markers.append(marker)
            if lines and not markers:
                # The parser is anchored: a deploy script that gains a log
                # prefix, or a changed marker text, silently stops anchoring
                # every case. Nothing else in the system would report that.
                logger.warning(
                    "watcher_deploy_markers_unparsed",
                    lines=len(lines),
                    sample=lines[0][2].strip()[:_DEPLOY_MARKER_CHARS],
                    hint="WATCHER_DEPLOY_LOGQL matched lines but none is a deploy marker "
                    "(`deployed <sha>: <services>`): no deploy can be recorded on a case.",
                )
                return
            if not markers:
                return
            counts = await self._deploy_sync.record(repo, markers)
            if counts.get("recorded") or counts.get("undetermined"):
                logger.info("watcher_deploys_reported", markers=len(markers), lookback_hours=lookback, **counts)
        except Exception:
            logger.error("watcher_deploy_sync_failed", exc_info=True)

    async def _assemble_briefing_sections(
        self, window_days: int, recent_titles: Sequence[str] = ()
    ) -> tuple[dict[str, str], list[str]]:
        """The injected context sections, each bounded and individually
        fail-open — a Linear/GitHub/Loki hiccup degrades the briefing, never
        the tick.

        Returns the rendered sections plus the names of the sources that
        failed (SH-P2.4), so a verdict reached on a degraded briefing is
        recorded as such instead of hiding behind "(unavailable)".

        ``known_issues`` is the ledger's open findings of this stack, of any
        age, then ``recent_titles``, the titles filed in the proposal window
        (:func:`_known_issue_lines`). A ledger that cannot be read is the
        ``open_findings`` source failing; the titles are still listed.
        """
        failed: list[str] = []

        async def gather(name: str, coro: Any) -> Any:
            try:
                return await coro
            except Exception:
                logger.warning("watcher_briefing_section_failed", section=name, exc_info=True)
                failed.append(name)
                return None

        open_findings = (
            await gather("open_findings", self._cases.open_cases_of(repo=self._repo)) if self._ledger_on() else []
        )
        open_issues = await gather(
            "open_tickets",
            self._open_drafts(limit=30),
        )
        findings = await gather(
            "prior_findings", self._runs.recent_findings(days=window_days, limit=20, repo=self._repo)
        )
        patterns = (
            await gather("known_benign", self._patterns.list_recent(limit=30, repo=self._repo))
            if self._patterns
            else None
        )
        commits = await gather("commits", self._fetch_recent_commits(limit=10))
        deploys = await gather("deploys", self._fetch_deploy_markers(datetime.now(UTC), lookback_hours=24, limit=10))

        def fmt(items: list[str] | None) -> str:
            if items is None:
                return "(unavailable)"
            return "\n".join(items) if items else "(none)"

        open_lines = (
            None
            if open_issues is None
            else [f"- {i['identifier']} [{i['state']}] {redact_bounded(i['title'], 100)}" for i in open_issues]
        )
        finding_lines = (
            None
            if findings is None
            else [
                f"- {f['created_at']:%Y-%m-%d %H:%M} {f['action']}"
                + (f" [{f['fingerprint']}]" if f.get("fingerprint") else "")
                + f": {redact_bounded(f.get('rationale') or f.get('detail') or 'no rationale recorded', 200)}"
                for f in findings
            ]
        )
        pattern_lines = (
            None
            if patterns is None
            else [
                f"- {p['fingerprint']}: {redact_bounded(p['summary'], 200)} (confirmed {p['occurrences']}x)"
                for p in patterns
            ]
        )
        change_lines: list[str] | None
        if commits is None and deploys is None:
            change_lines = None
        else:
            change_lines = (deploys or []) + (commits or [])

        if failed:
            logger.warning("watcher_briefing_degraded", failed_sections=failed)
        sections = {
            "known_issues": fmt(_known_issue_lines(open_findings, recent_titles)),
            "open_tickets": fmt(open_lines),
            "prior_findings": fmt(finding_lines),
            "known_benign": fmt(pattern_lines),
            "recent_changes": fmt(change_lines),
        }
        return sections, failed

    async def _reconcile_drafts(self, window_days: int) -> None:
        """Release cap slots for drafts that died in Linear (RAV-1106/1134).

        Cancelled/Done/deleted drafts are invisible to the cap query — until
        the age-out this made the watcher blind for days (the RAV-1097
        incident). Fail-open: a Linear error leaves the cap as-is.
        """
        try:
            # What is reconciled is what pins: the ledger's cap keys, plus —
            # for the release the two predicates are compared — the legacy ones.
            tickets = await self._runs.open_proposal_tickets(days=window_days, repo=self._repo)
            tracked = [str(t["key"]) for t in tickets]
            if self._ledger_on():
                # The cap is windowed so a stale draft ages out of it. A case
                # is not: a ticket cancelled after that window must still close
                # (#415). The legacy list stays windowed; it is the old predicate.
                ledger_keys = await self._cases.open_unaccepted_watcher_tracker_keys(days=None, repo=self._repo)
                tracked += [key for key in ledger_keys if key not in tracked]
            if not tracked:
                return
            states = await self._filer.draft_states(tracked)
            for identifier in tracked:
                state_type = states.get(identifier)
                if state_type is None or state_type in ("completed", "canceled", "missing"):
                    await self._runs.release_ticket(self._tracker, identifier)
                    logger.info(
                        "watcher_draft_reconciled",
                        identifier=identifier,
                        state_type=state_type or "missing",
                    )
                    # A draft someone CANCELLED will never be accepted: its
                    # case ends here. Closing is final, so it takes that
                    # explicit answer. A draft that is merely gone (deleted,
                    # or moved to another team under a new id) and a COMPLETED
                    # one — possibly fixed outside embry0, which is for the
                    # out-of-band detection (#282) to say — stay open; their
                    # slot is already free through the released run.
                    if self._ledger_on() and state_type == "canceled":
                        await self._recorder.draft_released(
                            TrackerRef(self._tracker, identifier), state="cancelled", repo=self._repo
                        )
        except Exception:
            logger.warning("watcher_reconcile_failed", exc_info=True)

    # ---- the draft cap (#283) ----------------------------------------------

    @property
    def _tracker(self) -> str:
        """The DB tracker discriminator for whatever this stack files into."""
        return str(getattr(self._filer, "tracker", "") or _DEFAULT_TRACKER)

    @property
    def _repo(self) -> str:
        """The repo of the stack this watcher watches — its scope for every
        shared table (runs, patterns, signatures, cases). One value today;
        per-stack config (#297/#378) replaces the config read, not the seam."""
        return str(getattr(self._config, "watcher_repo", "") or "")

    def _ledger_on(self) -> bool:
        """Whether findings go to the healing-case ledger. Needs WATCHER_REPO:
        a case belongs to a repo, and the startup backfill skips repo-less
        proposals the same way."""
        return self._cases is not None and self._recorder is not None and bool(self._repo)

    async def _open_draft_count(self, window_days: int) -> int:
        """Drafts that hold a slot of the cap.

        The ledger's count is THE rule (``count_open_unaccepted_watcher_cases``:
        accepted, merged, out-of-band, non-code, cancelled and released cases
        all free their slot). For one release the pre-ledger predicate is
        computed beside it and a disagreement is logged — a wrong cap either
        blinds the watcher or floods the tracker, and neither shows up by
        itself. A ledger that cannot answer falls back to the old predicate.
        """
        legacy = int(await self._runs.open_proposal_count(days=window_days, repo=self._repo))
        if not self._ledger_on():
            return legacy
        repo = self._repo
        try:
            ledger = int(await self._cases.count_open_unaccepted_watcher_cases(days=window_days, repo=repo))
        except Exception:
            logger.error("watcher_cap_ledger_failed", fallback_open_drafts=legacy, exc_info=True)
            return legacy
        if ledger != legacy:
            try:
                ledger_keys = set(await self._cases.open_unaccepted_watcher_tracker_keys(days=window_days, repo=repo))
                legacy_keys = {
                    t["key"] for t in await self._runs.open_proposal_tickets(days=window_days, repo=self._repo)
                }
            except Exception:
                ledger_keys, legacy_keys = set(), set()
            logger.warning(
                "watcher_cap_predicates_disagree",
                ledger_open=ledger,
                legacy_open=legacy,
                # Held only by the old rule: the ledger freed them (expected
                # for a merged or out-of-band case the old rule cannot see).
                only_legacy=sorted(legacy_keys - ledger_keys),
                # Held only by the ledger: a draft the old rule thinks is gone.
                only_ledger=sorted(ledger_keys - legacy_keys),
                used="ledger",
            )
        return ledger

    async def _full_cap_analysis_budget(self) -> tuple[int, int]:
        """``(analyses paid under a full cap in the last 24h, the day's budget)``.

        Counted from ``watcher_runs``, never from memory: a restart must not
        refill the budget.

        **Fails CLOSED — the opposite default to the ledger's writers**
        (``embry0/services/healing/recorder.py``), which fail OPEN. They are
        two different questions and each has its own safe answer: a ledger
        error must never stop a ticket being filed, a job being dispatched or
        a PR being opened, but an unreadable spend counter must never
        authorise more spending. So a counter that cannot answer reports the
        budget as spent. A full-cap tick is the cheap thing to lose anyway —
        the cap means nothing it proposes could be filed.
        """
        budget = int(getattr(self._config, "watcher_max_full_cap_analyses_per_day", _DEFAULT_MAX_FULL_CAP_ANALYSES))
        try:
            spent = int(
                await self._runs.full_cap_analyses_since(hours=_FULL_CAP_ANALYSIS_WINDOW_HOURS, repo=self._repo)
            )
        except Exception:
            logger.error("watcher_analysis_cap_unknown", budget=budget, exc_info=True)
            return budget, budget
        return spent, budget

    def _bypasses_cap(self, proposal: dict[str, Any]) -> bool:
        """Whether this proposal may be filed although the cap is full.

        The seam for "high severity bypasses the cap" (#283). INERT: the
        SEVERITY line the analysis agent writes today is free-form model
        output, and an ungated bypass on it would let one over-eager verdict
        per tick past the human's review budget. It becomes live with the
        structured severity field (#292), together with its own daily cap.

        **When #292 makes this live**, note what the caller already enforces
        and what it does not: a bypass can jump the QUEUE (file while the cap
        is full) but never the PACE — a tick that already filed a deferred
        finding files nothing else, whatever this returns (there is a test).
        What #292 must still add is a durable daily cap of its own, counted
        from rows like ``_full_cap_analysis_budget``, or one noisy day of
        "high" verdicts becomes one ticket every hour.
        """
        return False

    async def _policy(self) -> SlopPolicySettings:
        """The stack's slop_policy now (#169); the section's defaults without a reader, or when it fails."""
        if self._slop_policy is None:
            return SLOP_POLICY.defaults()
        try:
            return await self._slop_policy()
        except Exception:
            logger.warning("watcher_slop_policy_unread", stack=self._repo, exc_info=True)
            return SLOP_POLICY.defaults()

    async def _recover_proposal(self, job_id: str | None) -> dict[str, Any] | None:
        """A deferred finding's proposal, re-read from its analysis job. The
        ledger holds no proposal text (it quotes log lines); the job row does."""
        if not job_id:
            return None
        job = cast("dict[str, Any] | None", await self._jobs.get(job_id))
        kinds = (await self._policy()).kinds
        verdict = parse_verdict(str((job or {}).get("result_summary") or ""), kinds=kinds)
        return cast("dict[str, Any] | None", verdict["proposal"])

    async def _drain_deferred(self, window_days: int, *, slot_free: bool) -> tuple[bool, int]:
        """File one deferred finding if a slot is free; report how many wait.

        Fail-open: a ledger that cannot be read costs this tick its deferred
        filing, never its analysis.
        """
        if not self._ledger_on():
            return False, 0
        try:
            filed = slot_free and await self._file_deferred_finding(window_days) is not None
            waiting = len(await self._cases.deferred_watcher_findings(repo=self._repo))
        except Exception:
            logger.error("watcher_deferred_drain_failed", exc_info=True)
            return False, 0
        return filed, waiting

    async def _file_deferred_finding(self, window_days: int) -> dict[str, Any] | None:
        """File the oldest deferred finding that is still worth a ticket.

        At most one — the same one-draft-per-tick pace as a fresh proposal, so
        a slot freeing after a long full cap cannot flood the tracker. Costs
        no analysis: the proposal is the one the finding's own job wrote. A
        finding not seen for a whole proposal window is dropped instead.
        Returns the filed tracker issue, or None.
        """
        stale_before = datetime.now(UTC) - timedelta(days=window_days)
        for finding in await self._cases.deferred_watcher_findings(repo=self._repo):
            case_id, run_id = finding["id"], finding["watcher_run_id"]
            if finding.get("run_identifier"):
                # Filed on an earlier tick but the ledger write was lost.
                await self._recorder.deferred_finding_filed(
                    case_id, TrackerRef(self._tracker, finding["run_identifier"]), watcher_run_id=run_id
                )
                continue
            if (finding.get("last_seen_at") or finding["detected_at"]) < stale_before:
                await self._recorder.deferred_finding_dropped(case_id, DEFERRED_EXPIRED_NOTE)
                continue
            proposal = await self._recover_proposal(finding.get("run_job_id"))
            if proposal is None:
                logger.error("watcher_deferred_unrecoverable", case_id=case_id, job_id=finding.get("run_job_id"))
                await self._recorder.deferred_finding_dropped(case_id, DEFERRED_UNRECOVERABLE_NOTE)
                continue
            # The case's label, not the job's: a later analysis may have taken `code` away since.
            proposal = {**proposal, **{k: finding.get(k) for k in ("fixability", "action_needed")}}
            issue = await self._adopt_open_draft(proposal["title"]) or await self._file_draft(
                proposal, finding.get("run_job_id"), finding["run_window_start"], finding["run_window_end"]
            )
            if issue is None:
                logger.warning("watcher_deferred_filing_failed", case_id=case_id)
                return None
            if not await self._runs.mark_filed(
                run_id, tracker=self._tracker, key=issue["identifier"], url=issue.get("url")
            ):
                logger.error("watcher_deferred_run_not_marked", run_id=run_id, identifier=issue["identifier"])
            await self._recorder.deferred_finding_filed(
                case_id, TrackerRef(self._tracker, issue["identifier"], issue.get("url")), watcher_run_id=run_id
            )
            logger.info("watcher_deferred_filed", case_id=case_id, identifier=issue["identifier"])
            await self._announce(issue, proposal, finding.get("run_job_id"))
            return issue
        return None

    async def _adopt_open_draft(self, title: str) -> dict[str, Any] | None:
        """The draft a previous attempt already filed for this finding, if any.

        Filing is two steps that cannot be one: the tracker creates the ticket,
        then the ledger and the run row record it. A crash in between leaves a
        real ticket that nothing points at — the finding comes back round and
        would be filed a SECOND time. The tracker has no idempotency key, so
        the repair is to look: an open ticket whose title is exactly the one
        this finding would file is that ticket, and it is adopted instead.
        Exact equality, never a prefix match — the title-LIKE join is what
        #278 exists to remove, and a bare (unprefixed) title is somebody
        else's ticket. Fail-open: a tracker that cannot be listed files, which
        is what would have happened anyway.
        """
        wanted = f"{DRAFT_TITLE_PREFIX}{title}"
        try:
            for draft in await self._filer.list_open_drafts(limit=_ADOPT_SCAN_LIMIT):
                if draft.title == wanted:
                    logger.warning(
                        "watcher_deferred_draft_adopted",
                        identifier=draft.key,
                        detail="a draft for this finding already existed: its filing was interrupted before "
                        "the ledger recorded it. Adopted instead of filing a second ticket.",
                    )
                    return {"identifier": draft.key, "url": draft.url}
        except Exception:
            logger.warning("watcher_deferred_adopt_lookup_failed", exc_info=True)
        return None

    async def _open_drafts(self, *, limit: int = 30) -> list[dict[str, Any]]:
        """Open drafts on this stack's tracker, in the shape the briefing
        renders. Raises, so the briefing records the section as failed."""
        drafts = await self._filer.list_open_drafts(limit=limit)
        return [{"identifier": d.key, "title": d.title, "state": d.label or d.state} for d in drafts]

    async def _file_draft(
        self, proposal: dict[str, Any], job_id: str | None, window_start: datetime, window_end: datetime
    ) -> dict[str, Any] | None:
        """Create the DRAFT tracker ticket for a proposal (never labelled)."""
        # Slop dungeon: a slop finding's ticket opens by saying so, under the
        # stack's slop_policy.ticket_heading, so whoever works it (triage
        # first) is not handed it as a bug.
        opening = ""
        if is_slop(proposal.get("work_nature")):
            heading = (await self._policy()).ticket_heading
            opening = ticket_section(proposal["work_nature"], heading=heading)
        label = proposal.get("fixability")
        # #957: the step a person takes comes first when no code change fixes it.
        opening = fixability.ticket_section(label, proposal.get("action_needed")) + opening
        waits = "*embry0 does not accept this draft without a person.*\n" if fixability.not_eligible(label) else ""
        description = (
            f"{opening}{proposal['body']}\n\n---\n"
            f"*Filed by the embry0 watcher (severity: {proposal['severity']}; fixability: {label or 'not labelled'}; "
            f"analysis job `{job_id}`; window {window_start.isoformat()} → {window_end.isoformat()}).*\n"
            f"{waits}"
            f"*Add the `embry0` label to accept and auto-dispatch the pipeline; "
            f"cancel to reject. The watcher never labels tickets itself.*"
        )
        draft = await self._filer.file_draft(title=f"{DRAFT_TITLE_PREFIX}{proposal['title']}", description=description)
        return {"identifier": draft.key, "url": draft.url} if draft else None

    async def _announce(
        self, issue: dict[str, Any], proposal: dict[str, Any], job_id: str | None, *, case_id: str | None = None
    ) -> None:
        """Tell the human about a freshly filed draft.

        ``case_id`` is what an operator (or the chat bot relaying one) hands
        to ``POST /cases/{case_id}/accept`` to accept the finding without the
        tracker's label — the address of the finding, not of the ticket.
        """
        label, action = proposal.get("fixability"), proposal.get("action_needed")
        await self._ping_human(issue["identifier"], issue["url"], proposal["title"], label=label, action=action)
        # RAV-1052: outbound webhook alongside the Telegram ping (which
        # stays as the direct fallback). Fire-and-forget.
        if self._webhook_notifier is not None:
            self._webhook_notifier.emit_soon(
                "watcher.proposed",
                {
                    "identifier": issue["identifier"],
                    "url": issue["url"],
                    "title": proposal["title"],
                    "severity": proposal.get("severity"),
                    "fixability": label,
                    "action_needed": action,
                    "job_id": job_id,
                    "case_id": case_id,
                    "tracker": self._tracker,
                    "repo": self._repo or None,
                },
            )

    # ---- pipeline dispatch ------------------------------------------------

    def _context_proxy_on(self) -> bool:
        """Whether watcher analysis jobs should get the mediated log tool (RAV-1140)."""
        return bool(getattr(self._config, "context_proxy_enabled", False)) and bool(
            str(getattr(self._config, "context_proxy_container_allowlist", "") or "").strip()
        )

    def _log_scope(self, entries: Sequence[LogEntry]) -> list[str]:
        """The containers this tick's analysis may query (:func:`~embry0.services.job_log_access.analysis_scope`):
        those its stack's own ``context_proxy_container_allowlist`` names (each exact entry, and each container the
        tick's lines came from that one of its patterns admits), or, for a stack that names none, the containers its
        own query returned in this tick; only those the deployment's allowlist admits. The analysis job is enrolled
        with these alone, never the context proxy's whole allowlist."""
        if not self._context_proxy_on():
            return []
        from embry0.services.job_log_access import analysis_scope, deployment_allowlist, own_entries
        from embry0.services.watcher_stacks import StackConfig

        if isinstance(self._config, StackConfig):
            own, deployment = own_entries(self._config.stack), deployment_allowlist(self._config.base)
        else:
            own, deployment = None, deployment_allowlist(self._config)
        return analysis_scope(own, deployment, (entry.service or "" for entry in entries))

    def _drilldown_section(self, containers: Sequence[str]) -> str:
        """Rendered {drilldown} block naming the containers the analysis may query; empty when it may query none."""
        if not containers:
            return ""
        from embry0.execution.proxy.context_proxy import MAX_LIMIT, MAX_SINCE_MINUTES

        return _DRILLDOWN_SECTION.format(
            containers=", ".join(containers),
            since_cap=MAX_SINCE_MINUTES,
            limit_cap=MAX_LIMIT,
            quota=getattr(self._config, "context_proxy_query_quota", 30),
        )

    async def _local_first(self) -> str:
        """The local-first model for this tick's analyses, '' for none. A failed read is none."""
        if self._local_first_model is None:
            return ""
        try:
            return str(await self._local_first_model() or "")
        except Exception:  # noqa: BLE001 - the analysis runs on its own model
            logger.warning("watcher_local_first_read_failed", exc_info=True)
            return ""

    async def _run_stage1(
        self,
        delta: Any,
        clusters: Sequence[Any],
        settings: WatcherSettings,
        *,
        known_titles: Sequence[str] = (),
    ) -> Any:
        """Run Stage 1 sandbox-free cluster classification (#898).

        Returns a :class:`Stage1Decision` when Stage 1 ran (or fell back on error),
        or ``None`` when Stage 1 is off, unconfigured, or has no notable changes.
        """
        if settings.two_stage_mode == "off":
            return None
        calls = self._background_calls() if callable(self._background_calls) else self._background_calls
        if calls is None or self._stage1_model_reader is None:
            return None
        if delta is None or not getattr(delta, "notable_changes", None):
            return None
        try:
            model = (await self._stage1_model_reader()).strip()
        except Exception:  # noqa: BLE001 - fail open to Stage 2
            logger.warning("watcher_stage1_model_read_failed", repo=self._repo, exc_info=True)
            return None
        if not model:
            return None
        endpoint = await calls.endpoint("watcher_classifier", model, self._repo or None)
        if endpoint is None:
            return None

        from embry0.services.watcher_classifier import classify_window_stage1

        recent_deploys: list[str] = []
        if self._deploy_events is not None and self._repo:
            try:
                deploys = await self._deploy_events.list_for_repo(self._repo, limit=3)
                recent_deploys = [
                    f"{d['sha'][:12]} ({d['environment']}) {', '.join(d.get('services') or ())}".strip()
                    for d in deploys
                ]
            except Exception:  # noqa: BLE001 - optional context
                logger.warning("watcher_stage1_deploys_read_failed", repo=self._repo, exc_info=True)

        own_client = self._http is None
        client = self._http or httpx.AsyncClient(timeout=90.0)
        try:
            return await classify_window_stage1(
                stack_name=self._repo or "watched",
                repo=self._repo or "",
                window_delta=delta,
                clusters=clusters,
                endpoint=endpoint,
                client=client,
                calls=calls,
                recent_deploys=recent_deploys,
                open_issues=list(known_titles)[:15],
                min_confidence=settings.stage1_min_confidence,
            )
        finally:
            if own_client:
                await client.aclose()

    async def _run_analysis_job(
        self,
        task: str,
        log_containers: Sequence[str] = (),
        *,
        clone_repo: bool = False,
    ) -> dict[str, Any] | None:
        """Dispatch an issue-less analysis job and poll it to a terminal state."""
        # #294: this text is the prompt, and the job row stores it. The items
        # cut to a length were redacted before the cut; this pass covers the
        # whole of it — the raw excerpt lines above all. A character the
        # database refuses (a NUL in a raw line) would fail the job's insert on
        # every tick of the window, so it is read as U+FFFD (#841).
        task = storable(redact_log_text(task))
        trace_id = f"trc-{uuid.uuid4().hex[:12]}"
        # RAV-1140: the context dict is the one job-creation channel that is
        # watcher-writable but not user-spoofable (JobContext is extra="forbid",
        # so POST /jobs with this key 422s; this repository-layer create bypasses
        # the schema deliberately). init_node reads the flag to provision the
        # mediated log tool.
        if clone_repo and self._repo:
            context: dict[str, Any] = {"type": "git", "repo": self._repo}
            if self._deploy_events is not None:
                try:
                    latest_deploy = await self._deploy_events.latest_for_repo(self._repo, environment="production")
                    sha = str((latest_deploy or {}).get("sha") or "").strip().lower()
                    # git upload-pack rejects abbreviated SHAs (e.g. 12-char Loki markers); only pass
                    # full 40-char commit SHAs to `git fetch origin -- <ref>`.
                    if len(sha) == 40:
                        context["ref"] = sha
                except Exception:  # noqa: BLE001 - fall back to default branch
                    logger.warning("watcher_stage2_deploy_sha_lookup_failed", repo=self._repo, exc_info=True)
        else:
            context = {"type": "none"}
        if self._context_proxy_on() and log_containers:
            context["watcher_log_access"] = True
            # The containers its log tool may query (_log_scope), not the proxy's whole allowlist. A ceiling: a job
            # started again copies this context, and init_node and a resume cut it again to what the stored stack and
            # the deployment admit then (job_log_access.analysis_job_scope).
            context["watcher_log_containers"] = list(log_containers)
        pipeline_config = apply_run_with(resolve_watcher_job_budget(self._config).as_pipeline_config(), self._run_with)
        local_model = await self._local_first()
        # A model a person chose for the tick (Run with) wins over the preference.
        if local_model and not ((pipeline_config or {}).get("agent_models_override") or {}):
            pipeline_config = {**(pipeline_config or {}), "local_first_model": local_model}
        job_id = await self._jobs.create(
            # #378: the job is about this stack, so the row says so — that is
            # what routes its notifications and lists it under the repo. The
            # context stays type=none: nothing is cloned, the analysis reads
            # the log excerpt in the task. It does mean the stack's repo must
            # be registered (#360), which is the point.
            repo=self._repo or None,
            task=task,
            trace_id=trace_id,
            context=context,
            # Pin the route: triage's LLM classification drifted to
            # job_kind=code once the task carried the full log evidence,
            # sending watcher ticks through developer+reviewer against an
            # empty workspace (stuck awaiting_input, wasted spend). A
            # job-created template outranks triage in plan_route (RAV-1058
            # increment 3), making this deterministic.
            pipeline_template="analysis-default",
            # #275: nobody watches a tick, so its cap is a hard stop whatever
            # the fleet-wide overrun mode is. Local models: and it may prefer
            # the local model, while a slot is free.
            pipeline_config=pipeline_config,
            # #281: a fixed actor, exempt from the per-author hourly limit
            # (see dispatch_actors) — never from the spend caps.
            dispatched_by=dispatch_actors.WATCHER,
        )
        # RAV-1062: the workflow builds the agent prompt from title+body — the
        # full task (with the Loki log excerpt) MUST ride the body. With body=""
        # the analysis agent got only the title, saw an empty workspace, and
        # either burned its whole turn cap hunting for logs (`error` ticks) or
        # vacuously reported no_issue: the watcher was blind since it shipped.
        self._executor.submit_job(
            job_id,
            repo=self._repo or None,
            title="[watcher] log analysis",
            body=task,
            kind="watcher_analysis",
        )
        deadline = asyncio.get_event_loop().time() + self._config.watcher_job_timeout_seconds
        while asyncio.get_event_loop().time() < deadline:
            job = cast("dict[str, Any] | None", await self._jobs.get(job_id))
            if job and job.get("status") in _TERMINAL_STATUSES:
                return job
            if job and job.get("status") == "paused" and isinstance(job.get("account_wait"), dict):
                # Spent account waits: an analysis that would wait hours for an
                # account is not worth keeping; the next tick reads the window.
                return job
            await asyncio.sleep(_POLL_SECONDS)
        logger.warning("watcher_analysis_timeout", job_id=job_id)
        return cast("dict[str, Any] | None", await self._jobs.get(job_id))

    async def _cancel_parked(self, job_id: str) -> None:
        """Cancel an analysis parked to wait for an account. Best-effort: a parked job harms nothing."""
        cancel = getattr(self._executor, "cancel_job", None)
        if cancel is None:
            return
        try:
            await cancel(job_id, actor=dispatch_actors.WATCHER)
        except Exception:  # noqa: BLE001
            logger.warning("watcher_parked_analysis_cancel_failed", job_id=job_id, exc_info=True)

    async def _analysis_wait(self) -> dict[str, Any] | None:
        """The wait an analysis job would start in (spent account waits), as its record; None to go ahead.

        The same question the account pre-check asks of the job, asked before
        one is created. A failed check is no wait: the job's own pre-check
        still parks it, and the tick then cancels it.
        """
        ask = getattr(self._executor, "account_wait_before_start", None)
        if ask is None:
            return None
        pipeline_config = apply_run_with(resolve_watcher_job_budget(self._config).as_pipeline_config(), self._run_with)
        local_model = await self._local_first()
        if local_model and not ((pipeline_config or {}).get("agent_models_override") or {}):
            pipeline_config = {**(pipeline_config or {}), "local_first_model": local_model}
        try:
            wait = ask(self._repo or "", pipeline_config or {})
            if inspect.isawaitable(wait):
                wait = await wait
        except Exception:  # noqa: BLE001
            logger.warning("watcher_account_wait_check_failed", stack=self._repo, exc_info=True)
            return None
        from embry0.services.account_waits import AccountWait

        # isinstance, not truthiness: test doubles answer any attribute.
        return wait.record() if isinstance(wait, AccountWait) else None

    async def _analyse(
        self,
        task: str,
        *,
        kinds: Collection[str] = DEFAULT_KINDS,
        log_containers: Sequence[str] = (),
        clone_repo: bool = False,
    ) -> dict[str, Any]:
        """Run the analysis to a parsed verdict, re-running it ONCE on garbage.

        SH-P2.4: a completed job whose deliverable matches neither contract
        shape is retried a bounded ``_MAX_PARSE_RETRIES`` times with a note
        saying what was wrong. A job that did not complete is not retried —
        that is a pipeline failure, not a formatting one. Returns ``verdict``
        (None on failure), ``failure`` (the error detail, None on success) and
        ``run_fields`` — job_id of the last attempt, retried_job_id of the
        discarded one, and the cost summed over every attempt.
        """
        job_ids: list[str | None] = []
        cost = 0.0
        verdict: dict[str, Any] | None = None
        failure: str | None = None
        for attempt in range(1 + _MAX_PARSE_RETRIES):
            job = await self._run_analysis_job(
                task if attempt == 0 else _RETRY_NOTE.format(reason=failure) + task,
                log_containers,
                clone_repo=clone_repo,
            )
            job_ids.append((job or {}).get("job_id"))
            cost += float((job or {}).get("total_cost_usd") or 0.0)
            if job and job.get("status") == "paused" and isinstance(job.get("account_wait"), dict):
                await self._cancel_parked(str(job["job_id"]))
                return {
                    "verdict": None,
                    "failure": None,
                    "account_wait": job["account_wait"],
                    "run_fields": {"job_id": job_ids[-1], "retried_job_id": None, "analysis_cost_usd": cost},
                }
            if not job or job.get("status") != "completed":
                verdict = None
                # #275: carry the job's error code so a budget stop reads
                # differently from any other failed tick.
                failure = f"analysis job status={job.get('status') if job else 'missing'}"
                if job and job.get("error_code"):
                    failure += f" error_code={job['error_code']}"
                break
            verdict = parse_verdict(str(job.get("result_summary") or ""), kinds=kinds)
            if verdict["kind"] != "unparseable":
                failure = None
                break
            failure = verdict["reason"]
            logger.warning(
                "watcher_analysis_unparseable",
                job_id=job_ids[-1],
                attempt=attempt + 1,
                reason=failure,
                will_retry=attempt < _MAX_PARSE_RETRIES,
            )
        else:
            failure = f"{UNPARSEABLE_DETAIL_PREFIX} after {len(job_ids)} attempts: {failure}"
            verdict = None
        return {
            "verdict": verdict,
            "failure": failure,
            "run_fields": {
                "job_id": job_ids[-1],
                "retried_job_id": job_ids[0] if len(job_ids) > 1 else None,
                "analysis_cost_usd": cost,
            },
        }

    # ---- query window -----------------------------------------------------

    async def _window_start(self, window_end: datetime) -> tuple[datetime, int]:
        """Start of this tick's window: where the last analysed one ended.

        SH-P2.4: a fixed ``now - interval`` window left a hole as long as the
        analysis job ran, and dropped the logs of every skipped or errored
        tick. Bounded by ``watcher_max_lookback_seconds`` (never below one
        interval) so a long outage cannot produce an unbounded Loki query.

        Also returns the seconds between the last analysed end and the
        returned start that the bound leaves out (0 = contiguous); the caller
        puts it on the run row. Contiguity is in TIME only: the excerpt is
        still capped at ``watcher_max_log_lines``, newest first.
        """
        interval = timedelta(seconds=self._config.watcher_interval_seconds)
        default_start = window_end - interval
        try:
            last_end = cast("datetime | None", await self._runs.last_analysed_window_end(repo=self._repo))
        except Exception:
            logger.warning("watcher_window_lookup_failed", exc_info=True)
            return default_start, 0
        if last_end is None or last_end >= window_end:
            return default_start, 0
        lookback = timedelta(seconds=getattr(self._config, "watcher_max_lookback_seconds", _DEFAULT_MAX_LOOKBACK))
        floor = window_end - max(lookback, interval)
        if last_end < floor:
            return floor, int((floor - last_end).total_seconds())
        return last_end, 0

    # ---- ping -------------------------------------------------------------

    async def _ping_human(
        self, identifier: str, url: str, title: str, *, label: str | None = None, action: str | None = None
    ) -> bool:
        """Telegram ping via the integration config. Absent config → logged skip.

        Uses the repository's RAW credential accessor — ``get()`` masks
        secrets by design, which made the original ping path read an empty
        token and skip every ping (RAV-657 hotfix).
        """
        try:
            token, chat_id = await self._integrations.get_telegram_credentials()
        except Exception:
            logger.warning("watcher_integration_read_failed", exc_info=True)
            return False
        if not token or not chat_id:
            logger.info("watcher_ping_skipped_unconfigured", identifier=identifier)
            return False
        from embry0.notifications.telegram import send_message

        note = fixability.person_note(label, action)
        needs = f"{note}\n\n" if note else ""
        text = (
            f"embry0 watcher proposal: {identifier}\n\n{title}\n\n{url}\n\n{needs}"
            "Review the draft — add the `embry0` label to accept and dispatch the pipeline; "
            "cancel the ticket to reject."
        )
        return await send_message(token, chat_id, text) is not None

    # ---- the tick ---------------------------------------------------------

    async def run_once(self, run_with: Any = None) -> dict[str, Any]:
        """One watcher tick. Returns {action, ...} — also persisted to watcher_runs.

        ``run_with`` is the model and key a tick started by hand runs its
        analysis with (embry0/services/run_with.py); the scheduled loop passes
        none. Every tick sets it first, under the lock, so it holds for that
        tick only.
        """
        async with self._running_tick:
            if self._retired:
                # #746: checked under the lock, so a tick started by hand after its stack was checked, and the
                # fleet stopped it meanwhile, neither pays for an analysis nor writes a row or a series.
                return {"action": NOT_WATCHED, "detail": f"{self._repo} is no longer watched"}
            self._run_with = run_with
            window_end = datetime.now(UTC)
            window_start, unanalysed_seconds = await self._window_start(window_end)
            # Diagnostics known only partway through the tick (degraded
            # briefing, analysis attempts); every row recorded after they are
            # set carries them, whichever branch ends the tick.
            # #283: every row states whether this tick paid for an analysis
            # while the draft cap was full — the column the day's budget is
            # counted from. False until the budget guard clears the spend.
            tick_fields: dict[str, Any] = {
                "unanalysed_seconds": unanalysed_seconds,
                "analysed_under_full_cap": False,
            }

            async def record(action: str, **fields: Any) -> dict[str, Any]:
                fields = {**tick_fields, **fields}
                if unanalysed_seconds:
                    # The floor slides on every tick of a skipped/errored
                    # stretch; the logs behind it are lost only once a tick
                    # analyses the clamped window and the window moves on.
                    lost = action in ANALYSED_ACTIONS
                    (logger.warning if lost else logger.debug)(
                        "watcher_window_clamped" if lost else "watcher_window_clamp_pending",
                        window_start=window_start.isoformat(),
                        unanalysed_seconds=unanalysed_seconds,
                        action=action,
                    )
                run_id = await self._runs.create(
                    window_start=window_start, window_end=window_end, action=action, repo=self._repo, **fields
                )
                await self._forget_kept(window_end)
                self._metrics.watcher_tick(
                    action,
                    stack=self._repo,
                    analysed=action in ANALYSED_ACTIONS,
                    analysis_cost_usd=fields.get("analysis_cost_usd"),
                    unanalysed_seconds=unanalysed_seconds,
                    log_lines_truncated=bool(fields.get("log_lines_truncated")),
                    briefing_failures=fields.get("briefing_failures"),
                )
                return {"action": action, "run_id": run_id, **{k: v for k, v in fields.items() if k != "detail"}}

            if self._filer is None:
                return await record("error", detail="no draft filer configured for this stack")
            if not (self._config.watcher_logql or "").strip():
                # Reachable via POST /watcher/run with WATCHER_ENABLED=false,
                # the one case the config validator does not cover (#270).
                return await record("error", detail="WATCHER_LOGQL not configured")
            # #360: an analysis job carries the stack's repo, and embry0 runs
            # no job for a repo it holds no registry row for. Refused here,
            # before logs are fetched or an analysis paid for. isinstance, not
            # truthiness: test doubles answer any attribute.
            refusal = getattr(self._executor, "unregistered_repo_refusal", _no_refusal)(self._repo)
            if inspect.isawaitable(refusal):
                refusal = await refusal
            if isinstance(refusal, str):
                return await record("error", detail=refusal[:500])
            # #721: nor for one whose organization was removed. Asked here too, so the tick records why without
            # fetching logs or recording signatures first; the job store refuses the analysis in its insert anyway,
            # so a lookup that fails only logs.
            if self._repo:
                try:
                    removed = self._jobs.organization_removed(self._repo)
                    if inspect.isawaitable(removed):
                        removed = await removed
                except Exception:  # noqa: BLE001
                    logger.warning("watcher_organization_lookup_failed", repo=self._repo, exc_info=True)
                    removed = None
                if isinstance(removed, str):
                    return await record("error", detail=str(OrganizationRemoved(removed))[:500])

            try:
                window_days = self._config.watcher_proposal_window_days
                # #738: the watcher section, read once for the whole tick: its auto-accept and its skip check
                # read the same values.
                settings = await self._settings_now()

                # RAV-1106/1134: sync draft state with Linear BEFORE the cap
                # check, so a human cancelling a draft frees its slot on the
                # very next tick instead of after the 7-day age-out.
                await self._reconcile_drafts(window_days)
                # After the reconcile, so a draft a person cancelled since the
                # last tick is closed before the bar is asked about it.
                await self._auto_accept_drafts(settings)

                await self._sync_deploys(window_end)

                # #283: the cap defers FILING only. A free slot goes to the
                # oldest deferred finding first; whatever this tick's own
                # analysis proposes after that waits its turn (one draft per
                # tick, as ever).
                max_open = self._config.watcher_max_open_proposals
                open_proposals = await self._open_draft_count(window_days)
                filed_deferred, deferred_waiting = await self._drain_deferred(
                    window_days, slot_free=open_proposals < max_open
                )
                open_proposals += int(filed_deferred)
                cap_full = open_proposals >= max_open

                self._fetch_cut_at = None  # a window source other than the fetch below notes no cut
                entries = await self._fetch_log_entries(window_start, window_end)
                recorded_from = self._recorded_from(entries, window_start, window_end)
                # #378 recursion guard: a stack whose logs include embry0's
                # own sees this watcher's tick failures. They never reach the
                # count, the signature memory or the prompt — a watcher that
                # analysed its own errors would loop, and paying for it. Here,
                # not in the fetch, so it holds for any window source.
                entries, own_dropped = drop_own_lines(entries, line_of=lambda e: e.line)
                if own_dropped:
                    logger.info("watcher_own_lines_dropped", dropped=own_dropped, kept=len(entries), stack=self._repo)
                lines = [f"[{e.service or '?'}] {e.line}" for e in entries]
                # Loki returns newest-first up to the cap, so a full excerpt
                # means the OLDEST matches of the window were dropped.
                tick_fields["log_lines_truncated"] = len(lines) >= self._config.watcher_max_log_lines
                recorded_to = window_end - _RECORDED_MARGIN
                if not entries and self._records_windows() and recorded_from < recorded_to:
                    # #841: a window with no matching line holds nothing to write, but is silence only where a
                    # service was seen logging: a service or a shipper that stopped matches nothing too. Claimed per
                    # service, for the time Loki saw it log, on every row this tick writes; confirm-healed counts
                    # it only for a case whose lines came from that service. A quiet window with a few lines claims
                    # nothing and asks nothing: they are recorded once it fills.
                    live = await self._services_logged(recorded_from, recorded_to)
                    if live:
                        tick_fields["live_spans"] = live
                if len(lines) < self._config.watcher_min_log_lines:
                    if entries and self._records_windows():
                        # #841: a quiet window writes nothing and is read again, until its lines fall past the
                        # look-back unwritten. Its signatures are kept apart from the memory, so confirm-healed
                        # sees a case's line that fired in it, while the time around it is claimed as live. Lines
                        # it could not turn into signatures are lines it cannot keep: the run says so.
                        sightings = await self._quiet_sightings(entries, window_end, settings)
                        tick_fields["quiet_sightings"] = sightings
                        tick_fields["lines_unrecorded"] = not sightings
                    return await record("skipped_quiet", log_lines=len(lines))

                # #289: deterministic clustering. In `shadow` the ranked table is
                # computed, persisted and logged but the prompt still carries the
                # raw tail, so the agent's own grouping stays the one in effect
                # and the two can be compared over time. Only `on` swaps the
                # prompt. Same off/shadow/on ladder as MERGE_SYNC_MODE and
                # VERIFICATION_MODE.
                #
                # Runs BEFORE the cap, backlog and back-off guards, not after:
                # recording a window costs no model, and a signature memory that
                # stops updating whenever the draft cap is full lets a fault that
                # is still firing look silent — which confirm-healed (#312) would
                # then read as healed. Measured on 2026-09-21: every tick for
                # 8+ hours ended skipped_analysis_cap and log_signatures stayed
                # at 0 rows. Also ahead of the briefing (#291), which costs a
                # Linear, a GitHub and a second Loki round trip.
                # #172: the stack's own masks, read once for the tick; the
                # attribution below must use the same ones.
                masks = await self._read_signature_masks()
                # #832: learn from this window's fresh lines; on a stack that applies what it learned, every signature
                # this tick makes carries the decisions with its masks.
                masks = await self._learn_ids(entries, masks, settings)
                clusters, delta, recorded = await self._record_log_signatures(
                    entries, window_start=window_start, masks=masks, recorded_from=recorded_from, window_end=window_end
                )
                if recorded and entries and recorded_from < recorded_to:
                    # #841: the time whose lines the signature memory now holds, on every row this tick writes.
                    # Confirm-healed counts only this time as observed after a deploy.
                    tick_fields["recorded_from"] = recorded_from
                    tick_fields["recorded_to"] = recorded_to
                if entries and not recorded and self._records_windows():
                    # #841: the window's lines could not be written (clustering or the write failed), and the
                    # window may still move on: a case's line among them is unseen while later time counts as
                    # observed. The run says so, and a case deployed before it counts no observed time.
                    tick_fields["lines_unrecorded"] = True
                # Before anything reads a case by its signature id this tick.
                await self._rekey_held_cases(clusters, masks, entries, recorded)

                # The analysis is the tick's one paid step. With no slot AND no
                # room to keep a finding for later, nothing it proposes could
                # be recorded, so it is not run: the row still says how loud
                # the window was. (Without a ledger nothing can be deferred.)
                max_deferred = int(getattr(self._config, "watcher_max_deferred_findings", _DEFAULT_MAX_DEFERRED))
                if cap_full and (not self._ledger_on() or deferred_waiting >= max_deferred):
                    return await record(
                        "skipped_backlog",
                        log_lines=len(lines),
                        detail=f"{open_proposals} drafts awaiting review, {deferred_waiting} findings deferred",
                    )

                # The day's budget for analyses paid under a full cap. Only
                # reached when this tick would spend one: an ordinary tick's
                # analysis is neither counted nor limited here.
                if cap_full:
                    spent, budget = await self._full_cap_analysis_budget()
                    if spent >= budget:
                        return await record(
                            "skipped_analysis_cap",
                            log_lines=len(lines),
                            detail=(
                                f"{open_proposals} drafts awaiting review; the day's budget for analyses "
                                f"run under a full cap is spent ({spent}/{budget})"
                            ),
                        )

                # An errored tick does not advance the window, so output that
                # stays unparseable would cost two jobs on every tick. Leave
                # the window alone until it has new matching lines or the
                # back-off runs out. Transient failures never enter here.
                backoff = await self._runs.unparseable_backoff(repo=self._repo)
                if (
                    backoff is not None
                    and backoff["skipped_since"] < _UNPARSEABLE_BACKOFF_TICKS
                    and len(lines) <= backoff["log_lines"]
                ):
                    return await record(
                        "skipped_unparseable",
                        log_lines=len(lines),
                        detail=(
                            f"last analysis of this window was unparseable; no new matching lines "
                            f"({backoff['skipped_since'] + 1}/{_UNPARSEABLE_BACKOFF_TICKS} ticks withheld)"
                        ),
                    )

                # SH-P3.3: nothing new, spiking or regressed -> do not pay a
                # model to read the window again.
                skip = await self._unchanged_window(delta, settings)
                # #291: the section's skip_unchanged_mode, or the stack's own (the deployment's to set).
                if skip is not None and settings.skip_unchanged_mode == "on":
                    action, reason = skip
                    return await record(action, log_lines=len(lines), detail=reason)

                # RAV-1067: syntactic fingerprints can't catch a reworded
                # re-detection of a still-live issue — tell the analysis
                # agent what has already been reported so it can dedup
                # semantically and answer NO_ISSUE. The briefing lists these
                # after the ledger's open findings, which have no age bound.
                known_titles = await self._runs.recent_proposal_titles(days=window_days, repo=self._repo)

                # #898: Stage 1 sandbox-free structured cluster classifier.
                # Runs strictly AFTER log_signatures upsert & skip_unchanged so
                # confirm-healed recorded-time accounting is completely untouched.
                stage1 = await self._run_stage1(delta, clusters, settings, known_titles=known_titles)
                stage1_context = ""
                stage2_clone = False
                if stage1 is not None:
                    if settings.two_stage_mode == "shadow":
                        logger.info(
                            "watcher_stage1_shadow",
                            repo=self._repo,
                            escalate=stage1.escalate,
                            reason=stage1.reason,
                            primary_signature_id=stage1.primary_signature_id,
                        )
                    elif not stage1.escalate:
                        await self._remember_analysed(clusters, "no_issue")
                        return await record(
                            "classified_no_issue",
                            log_lines=len(lines),
                            rationale=stage1.rationale or stage1.reason,
                            detail=f"stage1: {stage1.reason}",
                        )
                    else:
                        stage2_clone = bool(self._repo)
                        if stage1.primary_signature_id:
                            stage1_context = (
                                f"\n\n## Stage 1 Classifier Escalation\n"
                                f"- Reason: {stage1.reason}\n"
                                f"- Primary signature_id: {stage1.primary_signature_id}\n"
                                f"- Rationale: {stage1.rationale or 'actionable cluster detected'}\n"
                            )

                sections, briefing_failures = await self._assemble_briefing_sections(window_days, known_titles)
                tick_fields["briefing_failures"] = briefing_failures

                excerpt_block = "\n".join(lines)
                if clusters and self._clustering_mode() == "on":
                    excerpt_block = format_cluster_table(clusters, redact=redact_log_text)

                # #169: what the analysis is told of slop, and the kinds its verdict may name, are the
                # stack's repository's slop_policy, read for this analysis.
                policy = await self._policy()
                log_containers = self._log_scope(entries)
                task = (
                    _ANALYSIS_TASK_TEMPLATE.format(
                        window_start=window_start.strftime("%Y-%m-%d %H:%M"),
                        window_end=window_end.strftime("%Y-%m-%d %H:%M"),
                        stack=self._repo or "watched",
                        line_count=len(lines),
                        excerpts=excerpt_block,
                        drilldown=self._drilldown_section(log_containers),
                        slop_guide=policy.classifier_guide,
                        slop_lines=WATCHER_CONTRACT_LINES,
                        fixability_guide=fixability.GUIDE,
                        fixability_lines=fixability.CONTRACT_LINES,
                        log_line=FINDING_LINE_CONTRACT,
                        **sections,
                    )
                    + stage1_context
                )
                # Spent account waits: an analysis that would only wait for an
                # account is not started. The window stays for the next tick.
                waiting = await self._analysis_wait()
                if waiting is not None:
                    return await record(
                        "skipped_account_paused", log_lines=len(lines), detail=_account_wait_detail(waiting)
                    )
                if cap_full:
                    # Only Stage 2 paid analyses consume the daily full-cap analysis budget
                    # (Stage 1 classified_no_issue drops do not spawn a sandbox).
                    tick_fields["analysed_under_full_cap"] = True
                analysis = await self._analyse(
                    task, kinds=policy.kinds, log_containers=log_containers, clone_repo=stage2_clone
                )
                tick_fields.update(analysis["run_fields"])
                if analysis.get("account_wait"):
                    return await record(
                        "skipped_account_paused",
                        log_lines=len(lines),
                        detail=_account_wait_detail(analysis["account_wait"]),
                    )
                job_id = tick_fields["job_id"]
                verdict = analysis["verdict"]
                if verdict is None:
                    return await record("error", log_lines=len(lines), detail=analysis["failure"])

                # RAV-1138: persist agent-proposed benign patterns regardless
                # of verdict shape; the registry outlives the age window.
                if self._patterns is not None:
                    for slug, summary in verdict["memory"]:
                        try:
                            await self._patterns.upsert(slug, summary, repo=self._repo or None)
                        except Exception:
                            logger.warning("watcher_pattern_upsert_failed", fingerprint=slug, exc_info=True)

                proposal = verdict["proposal"]
                # What the gate reads next tick: a clean window's signatures are
                # held for a while; a proposing one's are not.
                await self._remember_analysed(clusters, "no_issue" if proposal is None else "proposed")
                if proposal is None:
                    return await record("no_issue", log_lines=len(lines), rationale=verdict["rationale"])

                fingerprint = proposal_fingerprint(proposal.get("fingerprint_hint") or proposal["title"])

                # #290: the dedup key is the log SIGNATURE this window is
                # about, not a hash of what the model called it. The title
                # hash matched 0 times in 1,339 ticks because every
                # re-detection was worded differently, so the same
                # LazyInitializationException was filed three times.
                #
                # The signature is one embry0 computes from a line it has,
                # never the model's words, because an attribution that changes
                # with the wording is the bug being fixed. The analysis only
                # points at the line (#975); without that, its evidence and
                # title decide (#657), and when neither does the case says the
                # line is not known. ``anchor`` is None when clustering is off
                # or nothing has been recorded yet, and then this degrades to
                # exactly the old behaviour.
                try:
                    anchor = await self._anchor(proposal, job_id, clusters, delta, masks)
                except Exception:
                    # Reading the evidence is an observation like the
                    # clustering itself: it must never cost the tick its
                    # finding.
                    logger.warning("watcher_signature_anchor_failed", exc_info=True)
                    anchor = unknown_anchor() if delta is not None and delta.primary is not None else None
                signature_id = anchor.signature_id if anchor else None
                signature_template = anchor.template if anchor else None
                signature_source = anchor.source.value if anchor else None
                if anchor is not None:
                    logger.info(
                        "watcher_signature_anchored",
                        source=anchor.source.value,
                        match=anchor.match.value,
                        signature_id=anchor.signature_id,
                        mapped=len(anchor.mapped),
                        # What #290's rule alone would have chosen, for comparison.
                        primary_signature=delta.primary.signature_id if delta and delta.primary else None,
                    )

                prior_case = None
                if signature_id and self._ledger_on():
                    prior_case = await self._cases.find_by_signature(signature_id, repo=self._repo or None)
                    if prior_case is None and signature_template in self._lines_today:
                        # #835: an open case whose own line is this one under today's rules, which could not be
                        # moved to it (its samples give two lines, or its own line still fires).
                        prior_case = self._lines_today[signature_template]
                    if prior_case is None or prior_case["stage"] == "closed":
                        # No open case under this id: one whose line it is was
                        # re-keyed to it this tick. A closed one is frozen with the
                        # id it had, so it is the one closed last of those with this
                        # id and those a rule change moved from it (#956), else it
                        # is found by its template.
                        prior_case = await self._cases.last_closed_case_keyed_on(
                            signature_id, repo=self._repo or None
                        ) or await self._closed_case_holding(signature_template, masks)
                by_line = prior_case is not None and prior_case["stage"] != "closed"
                if not by_line and self._ledger_on():
                    prior_case = await self._open_case_named_alike(fingerprint, signature_source) or prior_case

                # An OPEN case for this signature means the finding is already
                # held: count the recurrence, file nothing. No 7-day expiry and
                # no 30-issue window — the case itself is the memory.
                if prior_case is not None and prior_case["stage"] != "closed":
                    result = await record(
                        "skipped_duplicate",
                        log_lines=len(lines),
                        fingerprint=fingerprint,
                        detail=f"{f'signature {signature_id}' if by_line else 'finding'} already open as {prior_case['id']}",
                    )
                    await self._recorder.finding_recurred(
                        signature_id=signature_id,
                        fingerprint=fingerprint,
                        occurrences=anchor.count if anchor and by_line else 1,
                        repo=self._repo,
                        watcher_run_id=result["run_id"],
                        case_id=str(prior_case["id"]),
                        judged=(proposal.get("fixability"), proposal.get("action_needed")),
                    )
                    return result

                # A CLOSED case for this signature is a regression: file a new
                # case, linked to the one that was supposed to have fixed it.
                parent_case_id = prior_case["id"] if prior_case is not None else None

                # Without a signature the fingerprint is all there is: one
                # proposed within the window is not proposed again, whatever
                # became of its case.
                if signature_id is None and await self._runs.fingerprint_exists(
                    fingerprint, days=window_days, repo=self._repo
                ):
                    result = await record("skipped_duplicate", log_lines=len(lines), fingerprint=fingerprint)
                    if self._ledger_on():
                        await self._recorder.finding_recurred(
                            fingerprint=fingerprint,
                            repo=self._repo,
                            watcher_run_id=result["run_id"],
                            judged=(proposal.get("fixability"), proposal.get("action_needed")),
                        )
                    return result

                if filed_deferred or (cap_full and not self._bypasses_cap(proposal)):
                    # Seen, not filed: the finding waits as a case with no
                    # ticket, which holds no slot of the cap. ``filed_deferred``
                    # first and on its own: one draft per tick holds however
                    # free the cap is and whatever the bypass says, so a
                    # backlog that drains cannot burst into the tracker.
                    result = await record(
                        "deferred",
                        log_lines=len(lines),
                        detail=proposal["title"],
                        fingerprint=fingerprint,
                        rationale=verdict["rationale"],
                    )
                    await self._recorder.finding_recorded(
                        repo=self._repo,
                        title=proposal["title"],
                        watcher_run_id=result["run_id"],
                        fingerprint=fingerprint,
                        signature_id=signature_id,
                        signature=signature_template,
                        signature_source=signature_source,
                        parent_case_id=parent_case_id,
                        severity=proposal.get("severity"),
                        tracker=None,
                        work_nature=proposal.get("work_nature"),
                        fixability=proposal.get("fixability"),
                        action_needed=proposal.get("action_needed"),
                    )
                    return result

                issue = await self._file_draft(proposal, job_id, window_start, window_end)
                if issue is None:
                    return await record("error", log_lines=len(lines), detail="linear issueCreate failed")

                result = await record(
                    "proposed",
                    log_lines=len(lines),
                    # detail carries the proposal title so future ticks can
                    # feed it back as a known issue (recent_proposal_titles).
                    detail=proposal["title"],
                    fingerprint=fingerprint,
                    tracker=self._tracker,
                    tracker_key=issue["identifier"],
                    tracker_url=issue.get("url"),
                    rationale=verdict["rationale"],
                )
                # The case is opened BEFORE the announcement so the
                # notification can carry its id: that id is what accepts the
                # finding through the API when the tracker has no label path.
                case_id: str | None = None
                if self._ledger_on():
                    case_id = await self._recorder.finding_recorded(
                        repo=self._repo,
                        title=proposal["title"],
                        watcher_run_id=result["run_id"],
                        fingerprint=fingerprint,
                        signature_id=signature_id,
                        signature=signature_template,
                        signature_source=signature_source,
                        parent_case_id=parent_case_id,
                        severity=proposal.get("severity"),
                        tracker=TrackerRef(self._tracker, issue["identifier"], issue.get("url")),
                        work_nature=proposal.get("work_nature"),
                        fixability=proposal.get("fixability"),
                        action_needed=proposal.get("action_needed"),
                    )
                await self._announce(issue, proposal, job_id, case_id=case_id)
                return result
            except Exception as exc:
                logger.error("watcher_tick_failed", exc_info=True)
                return await record("error", detail=str(exc)[:500])

    # ---- the loop ---------------------------------------------------------

    async def _seconds_until_next_tick(self, *, first: bool, last_iteration_at: datetime | None) -> float:
        """Sleep before the next scheduled tick (#335); never raises.

        Anchored on what is recorded — the newest ``watcher_runs`` row and the
        tick-attempt mark — so a restart neither postpones a due tick by a
        whole interval nor repeats one that a previous process already ran or
        was killed running. ``last_iteration_at`` is this process's own last
        pass through the loop: a blocked iteration records nothing, and must
        still wait an interval rather than spin.

        If the anchors cannot be read the answer is the full interval, the
        pre-#335 behaviour: not knowing must never be what starts a job.
        """
        interval = max(1.0, float(self._config.watcher_interval_seconds))
        startup_delay = float(self._config.watcher_startup_delay_seconds)
        try:
            # Scoped to this stack: with several watchers the schedule must
            # follow the stack's own ticks, or a stack that has never ticked
            # inherits its neighbour's cadence and a stalled one looks current.
            last_run_at = await self._runs.last_tick_at(repo=self._repo or None)
            attempts = [
                t for t in (await self._runs.last_tick_attempt_at(repo=self._repo), last_iteration_at) if t is not None
            ]
            last_attempt_at = max(attempts, default=None)
            seconds = seconds_until_next_run(
                now=self._now(),
                interval_seconds=interval,
                min_delay_seconds=startup_delay if first else 0.0,
                last_run_at=last_run_at,
                last_attempt_at=last_attempt_at,
            )
        except Exception:
            logger.warning("watcher_schedule_unreadable", fallback_seconds=interval, exc_info=True)
            return interval
        if first:
            logger.info(
                "watcher_first_tick_scheduled",
                in_seconds=round(seconds),
                last_tick_at=last_run_at.isoformat() if last_run_at else None,
                last_attempt_at=last_attempt_at.isoformat() if last_attempt_at else None,
            )
        return seconds

    async def _mark_tick_attempt(self) -> bool:
        """Record that a tick is starting. False = do not tick.

        run_once writes its row when it ENDS; a tick killed during the
        analysis job leaves none. Without this mark the next process would
        find the tick overdue and start another job — one per restart of a
        crash-looping orchestrator. A tick that cannot leave the mark is
        skipped for the same reason — fail closed on cost, never "tick anyway
        after N failures". Because that is silence, a run of failures degrades
        ``health`` (and so readiness), the way a faulty query already does.
        """
        try:
            await self._runs.record_tick_attempt(self._now(), repo=self._repo)
        except Exception:
            self._mark_failures += 1
            unhealthy = self._mark_failures >= _MARK_FAILURES_BEFORE_UNHEALTHY
            (logger.critical if unhealthy else logger.error)(
                "watcher_tick_attempt_unrecorded",
                consecutive=self._mark_failures,
                hint="the watcher cannot record that a tick is starting, so it is not ticking: check the "
                "database and the watcher_tick_attempts table",
                exc_info=True,
            )
            return False
        self._mark_failures = 0
        return True

    async def start(self) -> None:
        """Interval loop; each iteration is fully isolated by run_once's try."""
        logger.info(
            "watcher_started",
            interval_seconds=self._config.watcher_interval_seconds,
            logql=self._config.watcher_logql,
        )
        await self.validate_queries()
        last_iteration_at: datetime | None = None
        while True:
            await self._sleep(
                await self._seconds_until_next_tick(
                    first=last_iteration_at is None, last_iteration_at=last_iteration_at
                )
            )
            try:
                await self._iterate()
            except Exception:
                # The loop task is fire-and-forget (add_done_callback(discard)),
                # so anything escaping here would end the watcher silently.
                logger.error("watcher_loop_iteration_failed", exc_info=True)
            finally:
                # Stamped when the iteration ENDS, so the next sleep is a full
                # interval even for one that recorded nothing (blocked, or the
                # database was away).
                last_iteration_at = self._now()

    async def _iterate(self) -> None:
        if not await self.refresh():
            # #746: disabled or deleted since the last tick. The fleet stops this loop at its next look; until
            # then, nothing is ticked.
            logger.info("watcher_stack_not_watched", stack=self._repo)
            return
        if self.health != "ok":
            # Unreachable at startup: get a verdict once Loki is back.
            # Faulty: re-probing re-raises the CRITICAL every interval, so
            # it cannot go quiet, and a fixed Loki/endpoint resumes the
            # ticks without a restart.
            await self.validate_queries()
        if self.tick_blocked:
            # #270: a tick now could only add an error row to
            # watcher_runs — the 9-day outage was exactly that, 24x a day.
            # It writes no row either, so this counter is the only trace of a
            # withheld tick (#285).
            self._metrics.watcher_tick_blocked()
            return
        if not await self._mark_tick_attempt():
            return
        try:
            result = await self.run_once()
            logger.info("watcher_tick_complete", **{k: v for k, v in result.items() if k != "detail"})
        except Exception:
            logger.error("watcher_loop_iteration_failed", exc_info=True)
