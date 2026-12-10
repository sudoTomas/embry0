"""Deterministic log-signature clustering (SH-P3.1, #289).

The watcher used to hand the model the newest N raw lines and let it do the
grouping. Two things go wrong with that. A volume spike crowds everything else
out of the window — measured on this deployment, **87 of 309 analysed ticks
(28.2%) carried 120+ lines**, and a 9,073-line frontend DNS storm on 2026-09-18
was never filed because it buried every other signature. And nothing tracks a
signature *over time*, so "is this new?" and "is this getting worse?" were
questions no tick could answer.

This module is the deterministic half: normalize each line to a template, hash
the template into a stable signature id, and cluster. It is pure — no I/O, no
database, no model — so it is testable on a real corpus and gives the same
answer twice.

Design notes worth keeping:

* **Normalization order matters.** UUIDs before bare hex before numbers, or a
  UUID's digits get eaten by the number rule first and two different UUIDs stop
  collapsing to the same template.
* **Quoted identifiers are kept.** `duplicate key value violates unique
  constraint "idx_email_message_external_id"` is one signature per constraint,
  not one signature for all of them — the constraint name is the whole
  diagnostic value. Only digits inside quotes are normalized.
* **Templates are capped.** A Java stack frame chain can run to kilobytes; the
  head carries the identity.
* **Each rule takes time linear in the line, and reads at most
  :data:`RULES_LINE_MAX_CHARS` of it.** A line is whatever a service logged,
  so its length and content are not ours to choose. Two rules searched in
  time quadratic in a long run of the characters they start with, the email
  addresses and the bracketed thread names; each is now found by a search
  that gives the same answer in linear time (:func:`_mask_emails`,
  :func:`_mask_thread_fields`).
* Clustering ranks by **count**, and `LogCluster.rate_per_hour` is derived from
  the cluster's own first/last timestamps rather than the tick window, so a
  burst that lasted 90 seconds does not read as a low hourly rate just because
  the window was an hour wide.
* **A stack can add masks of its own** (#172): a record-id format only its logs
  carry. They run on the raw line, before the built-in rules, so a pattern is
  written against the line as it reads in Loki and sees the whole id before
  the number and hex rules cut it into pieces. Every place that turns one of
  that stack's lines into a signature must pass the same masks, or one line
  gets two signatures. A stack's pattern is matched in time linear in the
  line, whatever the pattern (:mod:`embry0.services.linear_regex`), and reads
  at most :data:`MASKED_TEXT_MAX_CHARS` of it; the built-in rules are this
  module's own and run on ``re``.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime

from embry0.services.linear_regex import LinearPattern, compile_linear


def _is_opaque_token(token: str) -> bool:
    """Does this look like a generated id rather than a meaningful word?

    Requires all three of digit, upper and lower case. That is what separates
    ``AAMkADAwMDBhYWFhLTExMTEt…`` from ``LazyInitializationException`` (no
    digits) and from ``MAX_CONNECTIONS_EXCEEDED`` (no lower case) — masking
    either of those would destroy the signature's diagnostic value.
    """
    if "." in token:
        return False
    return any(c.isdigit() for c in token) and any(c.islower() for c in token) and any(c.isupper() for c in token)


#: An upper-case record id: letters and digits, at least 8 long, at least 5 of them digits.
_MIN_RECORD_ID_LEN = 8
_MIN_RECORD_ID_DIGITS = 5


def _record_id(match: re.Match[str]) -> str:
    """``<id>`` for a generated record id such as an order or shipment number, the token otherwise.

    The opaque-token rule needs lower case too, so ids such as
    ``ORD00000000001`` and ``ORD7A000000042`` passed through it, and a
    recurring warning that named a different record each time became a new
    signature per record. Codes stay
    as they are (``E11000``, ``SHA256``, ``PGRST002``, ``HTTP2``): too short or
    too few digits.
    """
    token = match.group(0)
    digits = sum(c.isdigit() for c in token)
    return "<id>" if len(token) >= _MIN_RECORD_ID_LEN and digits >= _MIN_RECORD_ID_DIGITS else token


#: An email address, as the rule below masks it.
_EMAIL = r"[\w.+-]+@[\w-]+\.[\w.-]+"
#: An email address starting where a run of the characters its local part is made of starts.
_EMAIL_AT_A_RUN_START = re.compile(r"(?<![\w.+-])" + _EMAIL)
_EMAIL_HERE = re.compile(_EMAIL)


def _mask_emails(text: str) -> str:
    """``text`` with each email address read as ``<email>``: ``re.sub(_EMAIL, "<email>", text)``, in time linear
    in the text.

    That search tries every position, and from each one in a run of the
    characters a local part is made of (``[\\w.+-]``) reads the run to its
    end before failing, so a long run with no address in it took time
    quadratic in its length. A match only ever starts where such a run starts:
    one starting later in the run would also match from the run's start,
    which the search reaches first. Or where the previous match ended, before
    a ``+`` the domain leaves (``a@b.c+d@e.f`` is two). So the search is
    anchored to a run's start, and the place the previous match ended is tried
    on its own.
    """
    if "@" not in text:
        return text
    pieces: list[str] = []
    last = 0
    while True:
        found = _EMAIL_HERE.match(text, last) if pieces else None
        if found is None:
            found = _EMAIL_AT_A_RUN_START.search(text, last)
        if found is None:
            break
        pieces.append(text[last : found.start()])
        pieces.append("<email>")
        last = found.end()
    if not pieces:
        return text
    pieces.append(text[last:])
    return "".join(pieces)


#: A correlation id a service stamps on each request, job or instance: a name, then two hyphen-joined
#: segments of six to 24 lower-case letters and digits, standing alone (no word character and no hyphen on
#: either side). ``checkout-lq3k9z2a-x81fp0ce`` is a base-36 clock and a base-36 random part, the shape
#: ``Date.now().toString(36)`` and ``Math.random().toString(36)`` make, joined to the name of the flow.
#: The match is tried only where a token starts and every part is bounded, so it takes time linear in the line.
_CORRELATION_ID = re.compile(r"(?<![\w-])([A-Za-z][A-Za-z0-9_]{0,31})-([a-z0-9]{6,24})-([a-z0-9]{6,24})(?![\w-])")


def _correlation_id(match: re.Match[str]) -> str:
    """``<name>-<id>`` for a correlation id, the token otherwise.

    None of the other rules sees such an id whole or at all: the opaque-token
    rule needs upper case, the hex rule stops at the first letter past ``f``,
    and the number rule leaves digits that touch a letter. So a recurring
    line that carried a fresh id on every request was a new signature every
    time it was logged: never a recurrence, never deduplicated.

    The name before the id is kept, since it says which flow the request
    belongs to. A digit somewhere in the two segments is what tells an id
    from words: ``database-connection-refused`` keeps its words. Standing
    alone is what keeps a longer hyphenated name such as
    ``spring-security-oauth2-client`` whole. What it does merge is a
    three-part name whose last part counts, ``kafka-consumer-listener1``
    and ``…-listener2``: a worker slot, which the thread-name rule merges
    too.
    """
    if any(char.isdigit() for char in match.group(2) + match.group(3)):
        return f"{match.group(1)}-<id>"
    return match.group(0)


def _mask_correlation_ids(text: str) -> str:
    """``text`` with each correlation id read as ``<name>-<id>`` (:func:`_correlation_id`)."""
    return _CORRELATION_ID.sub(_correlation_id, text)


def _is_ascii_letter(char: str) -> bool:
    return "a" <= char <= "z" or "A" <= char <= "Z"


def _mask_thread_fields(text: str) -> str:
    """``text`` with each bracketed field that starts with a letter and holds ``<n>`` read as ``[<thread>]``:
    ``re.sub(r"\\[[A-Za-z][^\\]]*<n>[^\\]]*\\]", "[<thread>]", text)``, in time linear in the text.

    That search reads, from each ``[``, to the next ``]`` or the line's end,
    and back again for each ``<n>`` it passed, so a line of many ``[`` and no
    ``]`` took time quadratic in its length. A match from a ``[`` always ends
    at the first ``]`` after it, and holds a ``<n>`` past its letter. So for
    the ``[`` before one ``]``, the last ``<n>`` before it is found once: the
    first of them followed by a letter matches when that ``<n>`` is past its
    letter, and if it does not, no later one before the same ``]`` can.
    """
    if "<n>" not in text:
        return text
    pieces: list[str] = []
    last = 0
    close = marker = -1
    start = text.find("[")
    while start >= 0:
        if start >= close:
            close = text.find("]", start + 1)
            if close < 0:
                break  # no ``]`` after it: neither it nor any ``[`` after it closes
            marker = text.rfind("<n>", start, close)
        if start + 1 < close and _is_ascii_letter(text[start + 1]):
            if marker >= start + 2:
                pieces.append(text[last:start])
                pieces.append("[<thread>]")
                last = close + 1
            start = text.find("[", close + 1)
        else:
            start = text.find("[", start + 1)
    if not pieces:
        return text
    pieces.append(text[last:])
    return "".join(pieces)


def _sub(pattern: str, replacement: str | Callable[[re.Match[str]], str]) -> Callable[[str], str]:
    """A rule that replaces each match of ``pattern``, a regular expression whose search takes time linear in the
    text, with ``replacement``."""
    compiled = re.compile(pattern)

    def apply(text: str) -> str:
        return compiled.sub(replacement, text)

    return apply


# Ordered deliberately — see the module docstring. Each rule rewrites one line
# and they are applied in sequence. A replacement may be a callable for rules
# that need to inspect the match before deciding. Each takes time linear in
# the line (tests/unit/services/test_log_signatures_linear.py).
_RULES: tuple[Callable[[str], str], ...] = (
    # Leading timestamps, in the formats this fleet actually emits.
    # Postgres:  2026-09-20 20:47:09.876 UTC
    # nginx:     2026/09/21 01:44:53
    # ISO/Java:  2026-09-20T20:47:09.876Z / +00:00
    _sub(r"^\s*\d{4}[-/]\d{2}[-/]\d{2}[ T]\d{2}:\d{2}:\d{2}(?:[.,]\d+)?\s*(?:UTC|Z|[+-]\d{2}:?\d{2})?\s*", ""),
    # Bracketed pid / thread / worker, e.g. Postgres "[1913152]".
    _sub(r"\[\d+\]", "[<n>]"),
    # nginx worker#pid and connection counter: "30#30: *1"
    _sub(r"\b\d+#\d+\b", "<n>#<n>"),
    _sub(r"\*\d+\b", "*<n>"),
    # Email addresses. Two reasons, both load-bearing. Clustering: the same
    # "MS Graph fetch failed" error split into 7 signatures, one per mailbox,
    # which is one fault, not seven. Exposure: #294 measured that redaction
    # removes 100% of emails but the watcher was sending log lines to models
    # unredacted — masking them in the template means the ranked table a model
    # reads carries no addresses at all. Sample lines still do, so they remain
    # the redactor's job.
    _mask_emails,
    # UUIDs — before hex, before numbers.
    _sub(
        r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b",
        "<uuid>",
    ),
    # Per-request correlation ids, e.g. "[checkout-lq3k9z2a-x81fp0ce]". Before
    # hex and numbers, which would otherwise cut a segment that happens to be
    # all hex digits into "<hex>" and leave the id unrecognisable.
    _mask_correlation_ids,
    # IPv4, optionally with a port.
    _sub(r"\b\d{1,3}(?:\.\d{1,3}){3}(?::\d+)?\b", "<ip>"),
    # Long bare hex (object ids, sha, trace ids) — before the number rule.
    _sub(r"\b[0-9a-fA-F]{8,}\b", "<hex>"),
    # Opaque tokens the hex rule cannot see: base64url / Graph ids / JWT-ish
    # blobs, e.g. an MS Graph notification id
    # "AAMkADAwMDBhYWFhLTExMTEt…Ex4m-AAPl3Qa7AAA=". Mixed case + digits with no
    # dots is the discriminator: it keeps dotted class names
    # ("org.springframework.boot.security.oauth2…") and long single-case words
    # intact, which carry real diagnostic meaning. Must precede the number
    # rule, which would otherwise shred the token into fragments.
    _sub(r"[A-Za-z0-9_+/=-]{20,}", lambda m: "<id>" if _is_opaque_token(m.group(0)) else m.group(0)),
    # Upper-case record ids the rule above cannot see (no lower case), e.g. an
    # order number "ORD7A000000042". Before the number rule for the same reason.
    _sub(r"\b[A-Z][A-Z0-9]*\d[A-Z0-9]*\b", _record_id),
    # Durations, sizes and other number-with-unit forms.
    _sub(r"\b\d+(?:\.\d+)?(ms|s|m|h|ns|us|µs|KB|MB|GB|kB|B)\b", r"<n>\1"),
    # Any remaining number, including decimals and negatives.
    _sub(r"(?<![\w<])-?\d+(?:\.\d+)?(?![\w>])", "<n>"),
    # Logback truncates thread names from the LEFT (`%.15t`), so
    # "[MessageBroker-11]" logs as "[essageBroker-11]" while
    # "[MessageBroker-5]" logs in full — the same logger split into two
    # signatures. Any bracketed field that starts with a letter and contains a
    # normalized number is a thread/worker slot, so mask the whole field.
    # "[backend]" (an app name, no number) is deliberately preserved,
    # and "[<n>]" (a bare pid) is left to the rule above.
    _mask_thread_fields,
    # Collapse whitespace last so earlier patterns see the original spacing.
    _sub(r"\s+", " "),
)

#: Templates longer than this are truncated — the head carries the identity.
TEMPLATE_MAX_CHARS = 320

#: How much of a line the built-in rules read: its first 16,384 characters.
#: Each rule takes time linear in what it reads, and this bounds that for a
#: line of any length (Loki's run to 256 KiB, its default ``max_line_size``).
#: A template keeps :data:`TEMPLATE_MAX_CHARS`, and the rules shorten a line
#: only where they collapse whitespace or put a placeholder for a long token,
#: so a line longer than this reads otherwise than it would whole only when
#: its first 16,384 characters normalise to fewer than 320.
RULES_LINE_MAX_CHARS = 16_384

#: Sample lines kept per cluster for the model to read.
DEFAULT_SAMPLES_PER_CLUSTER = 2


#: A stack's own masks (#172), compiled: each a pattern and the placeholder
#: that replaces whatever it matches. Applied before :data:`_RULES`.
SignatureMasks = tuple[tuple[LinearPattern, str], ...]

#: How much of a line a stack's masks read, and of what each leaves: the
#: rest is cut before the first and after each. A template keeps
#: :data:`TEMPLATE_MAX_CHARS` (320) characters, so the masks see more than
#: twelve times what reaches it: only a line whose masks and built-in rules
#: shorten its first 4,096 characters below 320 would have shown more. Each
#: mask's work is linear in what it reads (:mod:`embry0.services.linear_regex`),
#: so this bounds a line's: 50 masks that each matched every character took
#: about 0.4 s, masks of the usual kind a few milliseconds.
MASKED_TEXT_MAX_CHARS = 4096


def compile_masks(masks: Iterable[Mapping[str, str]] | None) -> SignatureMasks:
    """``[{pattern, replacement}]`` as a stack stores them, compiled in order.

    Each pattern is matched in time linear in the line
    (:func:`~embry0.services.linear_regex.compile_linear`). Raises
    :class:`re.error` for a pattern that does not compile, and
    :class:`~embry0.services.linear_regex.UnsupportedPattern` for one that
    cannot be matched that way. A stored set was checked when it was written
    (``services/watcher_stacks.py``).
    """
    return tuple((compile_linear(str(mask["pattern"])), str(mask["replacement"])) for mask in masks or ())


def normalize_line(line: str, masks: SignatureMasks = ()) -> str:
    """One raw log line -> its template, with variable parts masked.

    Deterministic and side-effect free: the same line always yields the same
    template, which is what makes the signature id stable across ticks.
    ``masks`` are the stack's own (:func:`compile_masks`), applied to the raw
    line first, its first :data:`MASKED_TEXT_MAX_CHARS` characters only. Each
    replacement is literal: a placeholder, never a template with group
    references. The built-in rules then read the first
    :data:`RULES_LINE_MAX_CHARS` characters of what the masks leave (of the
    line, for a stack without masks).
    """
    out = line if isinstance(line, str) else ""
    if masks:
        out = out[:MASKED_TEXT_MAX_CHARS]
    for mask, placeholder in masks:
        out = mask.sub(placeholder, out)[:MASKED_TEXT_MAX_CHARS]
    out = out[:RULES_LINE_MAX_CHARS]
    for rule in _RULES:
        out = rule(out)
    out = out.strip()
    if len(out) > TEMPLATE_MAX_CHARS:
        out = out[:TEMPLATE_MAX_CHARS] + "…"
    return out


def signature_id(template: str) -> str:
    """Stable short id for a template.

    Truncated SHA-256 rather than :func:`hash`, which is salted per process and
    would give a different id on every restart — the id is persisted and
    compared across ticks, so it has to survive one.
    """
    return hashlib.sha256(template.encode("utf-8", "replace")).hexdigest()[:16]


#: What :func:`normalize_line` puts after a template it cut at :data:`TEMPLATE_MAX_CHARS`.
_CUT = "…"


def _cut_head(template: str) -> str | None:
    """A cut template's head up to its last whole word, or None for a template that was not cut."""
    if not template.endswith(_CUT):
        return None
    return template[: -len(_CUT)].rsplit(" ", 1)[0]


def same_signature(stored: str, template: str, masks: SignatureMasks = ()) -> bool:
    """Whether ``stored``, a template written under the rules of its day, is ``template``'s signature under these.

    ``template`` is one :func:`normalize_line` makes now, with ``masks``. A
    rule added since ``stored`` was written (a built-in one, or a mask the
    stack added, #172) changes a line's template and so its
    :func:`signature_id`, and whatever was keyed on the old id, an open case
    above all, stops matching the line it is about. So ``stored`` is
    normalized again with the same rules: a placeholder passes through every
    rule as it is, so what the old rules masked stays masked, and what the
    new ones mask is masked now.

    A template cut at :data:`TEMPLATE_MAX_CHARS` holds only the head of its
    line, and a rule that shortens the head moves the cut. Such a template is
    the same signature when its head, up to its last whole word, opens the
    other, and is at least half a template long: a head the rules shrank
    below that says too little to match a line on.
    """
    if not stored or not template:
        return False
    return templates_match(normalize_line(stored, masks), template)


def templates_match(again: str, template: str) -> bool:
    """:func:`same_signature` for a stored template already normalized again (``again``), with the same masks.

    For a caller that holds one stored template against many lines: it
    normalizes each stored template once, not once per line.
    """
    if not again or not template:
        return False
    if again == template:
        return True
    for cut, other in ((again, template), (template, again)):
        head = _cut_head(cut)
        if head is None or len(head) < TEMPLATE_MAX_CHARS // 2:
            continue
        whole = other[: -len(_CUT)] if other.endswith(_CUT) else other
        if whole.startswith(head):
            return True
    return False


@dataclass(frozen=True)
class LogEntry:
    """One log line with whatever context the caller has.

    ``service`` and ``timestamp`` come from the log *stream* (Loki labels),
    not from parsing the line, so they stay trustworthy when a line's own
    prefix is missing or malformed.
    """

    line: str
    timestamp: datetime | None = None
    service: str | None = None


@dataclass
class LogCluster:
    """One signature, and everything a tick knows about it in this window."""

    signature_id: str
    template: str
    count: int
    samples: list[str] = field(default_factory=list)
    services: list[str] = field(default_factory=list)
    first_seen: datetime | None = None
    last_seen: datetime | None = None

    @property
    def span_seconds(self) -> float:
        """Seconds between this cluster's own first and last line (0 if unknown)."""
        if self.first_seen is None or self.last_seen is None:
            return 0.0
        return max((self.last_seen - self.first_seen).total_seconds(), 0.0)

    @property
    def rate_per_hour(self) -> float | None:
        """Occurrences per hour over the cluster's OWN span, not the window.

        None when the span is unknown or instantaneous — a single line, or a
        burst inside one second, has no meaningful rate and inventing one
        (dividing by the window) understates a spike by orders of magnitude.
        """
        span = self.span_seconds
        if span <= 0:
            return None
        return self.count * 3600.0 / span


def cluster_entries(
    entries: Iterable[LogEntry | str],
    *,
    samples_per_cluster: int = DEFAULT_SAMPLES_PER_CLUSTER,
    masks: SignatureMasks = (),
) -> list[LogCluster]:
    """Cluster log entries by signature, ranked by count (descending).

    Ties break on the template so the ordering is total and therefore
    reproducible — an unstable order would make the shadow comparison in #289
    look like disagreement when nothing had changed. ``masks`` are the
    stack's own (:func:`normalize_line`).
    """
    buckets: dict[str, LogCluster] = {}
    for raw in entries:
        entry = LogEntry(line=raw) if isinstance(raw, str) else raw
        if not entry.line or not entry.line.strip():
            continue
        template = normalize_line(entry.line, masks)
        if not template:
            continue
        sig = signature_id(template)
        cluster = buckets.get(sig)
        if cluster is None:
            cluster = LogCluster(signature_id=sig, template=template, count=0)
            buckets[sig] = cluster
        cluster.count += 1
        if len(cluster.samples) < samples_per_cluster:
            cluster.samples.append(entry.line.strip())
        if entry.service and entry.service not in cluster.services:
            cluster.services.append(entry.service)
        if entry.timestamp is not None:
            if cluster.first_seen is None or entry.timestamp < cluster.first_seen:
                cluster.first_seen = entry.timestamp
            if cluster.last_seen is None or entry.timestamp > cluster.last_seen:
                cluster.last_seen = entry.timestamp
    return sorted(buckets.values(), key=lambda c: (-c.count, c.template))


def cluster_stats(clusters: Sequence[LogCluster]) -> dict[str, int]:
    """Totals for logging and the shadow comparison."""
    return {
        "clusters": len(clusters),
        "lines": sum(c.count for c in clusters),
        "singletons": sum(1 for c in clusters if c.count == 1),
    }


def format_cluster_table(
    clusters: Sequence[LogCluster],
    *,
    max_clusters: int = 25,
    max_sample_chars: int = 220,
    redact: Callable[[str], str] | None = None,
) -> str:
    """The ranked cluster block that replaces the raw tail in the prompt.

    Ranked by count, so a spike cannot push a rarer signature out of the
    window — the whole point of #289. The omitted tail is stated rather than
    silently dropped, because "there were 40 more signatures" is itself a
    finding the model should see.

    ``redact`` is applied to each sample BEFORE it is trimmed: a cut first
    could leave half a token that no rule recognises (#294).
    """
    if not clusters:
        return "(no matching log lines in this window)"
    shown = clusters[:max_clusters]
    parts: list[str] = []
    for index, cluster in enumerate(shown, start=1):
        head = f"{index}. [{cluster.count}×] sig={cluster.signature_id}"
        if cluster.services:
            head += f" services={','.join(sorted(cluster.services))}"
        rate = cluster.rate_per_hour
        if rate is not None:
            head += f" ~{rate:,.0f}/h over {cluster.span_seconds:,.0f}s"
        parts.append(head)
        parts.append(f"   template: {cluster.template}")
        for raw_sample in cluster.samples:
            sample = redact(raw_sample) if redact is not None else raw_sample
            trimmed = sample if len(sample) <= max_sample_chars else sample[:max_sample_chars] + "…"
            parts.append(f"   sample:   {trimmed}")
    hidden = clusters[max_clusters:]
    if hidden:
        parts.append(
            f"\n… and {len(hidden)} more signature(s) accounting for "
            f"{sum(c.count for c in hidden)} line(s), omitted by rank."
        )
    return "\n".join(parts)
