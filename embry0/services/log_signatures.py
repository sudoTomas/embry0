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
* **Quoted identifiers keep their words.** `duplicate key value violates
  unique constraint "idx_email_message_external_id"` is one signature per
  constraint, not one signature for all of them — the constraint name is the
  whole diagnostic value. Inside quotes, as outside, digits are normalized and
  a generated id is masked (a JSON log quotes its correlation ids); a name,
  numbered or not, is kept.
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
import itertools
import re
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from functools import cached_property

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


#: A part a built-in rule already folded: hex, a number, a number with its unit.
_FOLDED_PART = r"<(?:hex|n)>(?:ms|s|m|h|ns|us|µs|KB|MB|GB|kB|B)?"
#: A correlation id a service stamps on each request, job or instance: a name, then two hyphen-joined
#: parts, standing alone (no word character and no hyphen on either side). A part is six to 24 lower-case
#: letters and digits, or one the rules before folded (:data:`_FOLDED_PART`). ``checkout-lq3k9z2a-x81fp0ce``
#: is a base-36 clock and a base-36 random part joined to the name of the flow, the shape
#: ``Date.now().toString(36)`` and ``Math.random().toString(36)`` make. Tried only where a token starts, and
#: every part is bounded, so it takes time linear in the line.
_CORRELATION_ID = re.compile(
    r"(?<![\w-])([A-Za-z][A-Za-z0-9_]{0,31})"
    rf"-([a-z0-9]{{6,24}}|{_FOLDED_PART})-([a-z0-9]{{6,24}}|{_FOLDED_PART})(?![\w-])"
)
#: A part that reads as a name rather than a generated value: a word, with a number after it or not
#: (``primary``, ``worker1``, ``psycopg2``, ``jsr310``); a number with a word after it (``3dsecure``); a year
#: with a period (``2026q4``); a version (``v2``, ``v1beta1``).
_NAME_PART = re.compile(r"[a-z]+\d*|\d{1,2}[a-z]+|(?:19|20)\d\d[a-z]{1,2}\d{0,2}|v\d+(?:[a-z]+\d*)?")
#: A name with a number inside it, and perhaps one after it: ``i18next``, ``jdk18on``, ``c5xlarge``,
#: ``pg15primary``, ``pcm16le``, ``log4j2``. Read as a name only when each of its runs of letters is one a name
#: holds (:func:`_name_letters`).
_NUMBERED_NAME = re.compile(r"[a-z]+\d+[a-z]+\d*")
_LETTERS = re.compile(r"[a-z]+")
_VOWEL = re.compile(r"[aeiouy]")
_FOUR_CONSONANTS = re.compile(r"[^aeiouy]{4}")


def _pronounceable(letters: str) -> bool:
    """Whether a run of letters could be said: it has a vowel and never four consonants in a row."""
    return _VOWEL.search(letters) is not None and _FOUR_CONSONANTS.search(letters) is None


def _name_letters(letters: str) -> bool:
    """Whether a name could hold this run of letters: an abbreviation (three letters at most) or a word to say."""
    return len(letters) <= 3 or _pronounceable(letters)


def _folded(part: str) -> bool:
    """A part a rule before already folded: ``<hex>``, ``<n>``, a number with its unit."""
    return part.startswith("<")


def _reads_as_name(part: str) -> bool:
    """Whether one part of a hyphenated token reads as a name: folded already, or a word as names write them."""
    if _folded(part) or _NAME_PART.fullmatch(part):
        return True
    return _NUMBERED_NAME.fullmatch(part) is not None and all(_name_letters(r) for r in _LETTERS.findall(part))


def _a_word(part: str) -> bool:
    """Whether a part is a word to say, with a number after it or not (``primary``, ``useast1``, ``psycopg2``)."""
    letters = part.rstrip("0123456789")
    return bool(letters) and letters.isalpha() and letters.isascii() and _pronounceable(letters)


#: A word with a number after it, the number present: ``mssql19``, ``sqlsrv1``.
_NUMBERED_WORD = re.compile(r"[a-z]+\d+")


def _beside_an_id(first: str, second: str) -> str | None:
    """The part beside one an earlier rule folded as an id or as a leading number, or None.

    A run of hex (``trace-<hex>-…``) is an id itself, and a number in front
    (``upload-<n>-…``) is a clock or a counter; a version number comes last
    (``bcprov-jdk18on-<n>``) and is not one of these.
    """
    if _folded(second) and second != "<hex>":
        return None if first != "<hex>" else second
    if first == "<hex>" or first.startswith("<n>"):
        return second
    if second == "<hex>":
        return first
    return None


def _correlation_id(match: re.Match[str]) -> str:
    """``<name>-<id>`` for a correlation id, the token otherwise.

    None of the other rules sees such an id whole or at all: the opaque-token
    rule needs upper case, the hex rule stops at the first letter past ``f``,
    and the number rule leaves digits that touch a letter. So a recurring
    line that carried a fresh id on every request was a new signature every
    time it was logged: never a recurrence, never deduplicated.

    The pair is judged, not each part. Two parts an earlier rule folded are
    that rule's (``sess-<hex>-<hex>``). Beside a run of hex or a leading
    number (:func:`_beside_an_id`), the other part is a name only as a word
    to say with no digit in it (``node-<n>-alpine``): next to an id, a part
    that mixes letters and digits is one too. Otherwise the pair is a name's
    when both parts read as names (:func:`_reads_as_name`) and one of them is
    a word to say or a version number after it, or both are words with a
    number after them: ``redis-cache01-primary``, ``react-i18next-provider``,
    ``node-c5xlarge-useast1``, ``acme-invoices-2026q4``,
    ``bcprov-jdk18on-<n>`` and ``db-mssql19-sqlsrv1`` keep their words,
    quoted or not. Anything else is an id: a part no name has
    (``lq3k9z2a-hokwenu4``, though ``hokwenu4`` alone reads as a name), or two
    parts that each pass for a name but neither is a word to say
    (``mwxqdbkz-kzx4vbn``).

    What a rule on one token cannot tell apart, measured over generated ids:
    about one in twenty-four base-36 clock-and-random ids reads as a name and
    a word; beside a word (``payment-intent-<random>``) a random part reads as
    a numbered name about two times in five, since ``abc7defo`` is built as
    ``pcm16le`` and ``h264main`` are; and two numbered names side by side
    (``pg15primary-pg15replica``, ``h264main-aac128k``) read as an id.

    The name before the id is kept: it says which flow the request belongs
    to. Standing alone keeps a longer hyphenated name whole
    (``spring-security-oauth2-client``).
    """
    first, second = match.group(2), match.group(3)
    if _folded(first) and _folded(second):
        return match.group(0)
    beside = _beside_an_id(first, second)
    if beside is not None:
        return match.group(0) if beside.isalpha() and _a_word(beside) else f"{match.group(1)}-<id>"
    if _reads_as_name(first) and _reads_as_name(second):
        if _folded(first) or _folded(second) or _a_word(first) or _a_word(second):
            return match.group(0)
        if _NUMBERED_WORD.fullmatch(first) and _NUMBERED_WORD.fullmatch(second):
            return match.group(0)
    return f"{match.group(1)}-<id>"


#: The characters Kubernetes makes a pod's suffix of: no vowels, so it never spells a word (``rand.String`` in
#: k8s.io/apimachinery).
KUBERNETES_ALPHABET = "bcdfghjklmnpqrstvwxz2456789"
#: The characters of a pod-template hash: ``SafeEncodeString`` maps each digit of a decimal number to the alphabet
#: above by its byte, so only ten of its characters appear, ``4`` to ``9``, ``b``, ``c``, ``d`` and ``f``.
KUBERNETES_HASH = "4-9bcdf"
#: Five-character words of the suffix's alphabet that name a protocol, a format or a file system. A pod's suffix is
#: random, so it is one of them for about one pod in 900,000; a host or an artifact name that ends in one is common
#: (``listener-443-https``, ``dump-20261215-pgsql``). A name that ends in one is no pod.
NOT_A_POD_SUFFIX = tuple(
    "btrfs dhcp6 html5 http2 httpd https mssql pgsql pkcs7 pkcs8 rtmps smtps tcp46 tmpfs xhtml xmlns".split()
)
#: The workload's name: a DNS label's characters, up to 63, tried only where a token starts.
_POD_WORKLOAD = r"(?<![\w-])([a-z][a-z0-9-]{0,62}?)"
#: A pod's five-character suffix, ending the token.
_POD_SUFFIX = rf"-(?!{'|'.join(NOT_A_POD_SUFFIX)})[{KUBERNETES_ALPHABET}]{{5}}(?![\w-])"
#: A Deployment's pod name, standing alone: the workload's name, its pod-template hash and a five-character suffix,
#: ``checkout-7d9f8c6b5-x2k4p``. The hash is up to ten of :data:`KUBERNETES_HASH`'s characters, read before the hex
#: rule could fold it. Older controllers, OpenShift and CronJobs put a decimal number there. Every part is bounded,
#: so the match takes time linear in the line.
_POD_NAME = re.compile(rf"{_POD_WORKLOAD}-(?:[{KUBERNETES_HASH}]{{1,10}}|\d{{1,12}}){_POD_SUFFIX}")
#: A pod name in a template stored before :data:`_POD_NAME` existed, whose hash or number a rule of its day had
#: already folded: ``checkout-<hex>-x2k4p``, OpenShift's ``api-<n>-x2k4p``. Read only when a stored template is read
#: again (:func:`_stored_pod_names`), never on a line: there a ``<hex>`` or ``<n>`` is a stack mask's, which says
#: nothing about a pod.
_STORED_POD_NAME = re.compile(rf"{_POD_WORKLOAD}-(?:<hex>|<n>){_POD_SUFFIX}")


def _mask_pod_names(text: str) -> str:
    """``text`` with each Deployment pod name read as ``<workload>-<pod>`` (#833).

    JSON loggers write the host name into every line (pino's ``hostname``),
    and on Kubernetes that is the pod's name. A deploy replaces every pod, so
    a line that carried its pod's name became a new signature at each deploy:
    filed again as new, and the fix's own deploy silenced the id of a case
    whose error went on in the new pods. The suffix is five characters, below
    the correlation-id rule's six, and the hash is often folded to ``<hex>``,
    so no other rule masks the name. The workload's name is kept: it says
    which service logged the line. A DaemonSet's or a Job's pod
    (``<name>-<suffix>``) is not read so: five letters without a vowel after
    a name are also ``proxy-https`` and ``db-pgsql``. Nor is a name that ends
    in one of :data:`NOT_A_POD_SUFFIX` (``listener-443-https``).
    """
    return _POD_NAME.sub(r"\1-<pod>", text)


def _stored_pod_names(stored: str) -> str:
    """``stored``, a template written under the rules of its day, with each pod name whose hash a rule of that day
    had folded read as ``<workload>-<pod>``, as :func:`_mask_pod_names` reads the line today.

    Applied before a stored template is normalized again (:func:`_rules_changed`, :meth:`EarlierTemplate.of`), so a
    case opened before the pod rule moves to its workload's line by #793's path. A template written since can hold
    the same shape where no pod was: a hex run of another shape, a decimal or a number of 13 digits or more, folded by
    the hex or number rule, before a five-character vowel-less word. It reads otherwise again, so its case is settled
    only by its own raw samples (:meth:`LineToday.reads_as`).
    """
    return _STORED_POD_NAME.sub(r"\1-<pod>", stored)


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
    # IPv4, optionally with a port.
    _sub(r"\b\d{1,3}(?:\.\d{1,3}){3}(?::\d+)?\b", "<ip>"),
    # Kubernetes Deployment pod names (#833): before the hex rule, so a
    # pod-template hash is read by its own ten characters and a hex run of
    # any other shape (a git sha, a trace id) is no hash; before the duration
    # and number rules, which would read a suffix such as "2456m" or "-24567"
    # as a number.
    _mask_pod_names,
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
    # Per-request correlation ids, e.g. "[checkout-lq3k9z2a-x81fp0ce]". After
    # every rule that folds part of a line, so it reads what an earlier
    # template holds: a token those rules folded whole (an opaque run, hex and
    # number parts, a thread field) keeps the template it had, and a template
    # stored before this rule, normalized again, is the line's template now.
    _mask_correlation_ids,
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


#: What a Postgres TEXT or JSONB value cannot hold: NUL, and a lone UTF-16 surrogate, which UTF-8 cannot encode.
_UNSTORABLE = re.compile("[\x00\ud800-\udfff]")


def storable(text: str) -> str:
    """``text`` with every character the database refuses (NUL, a lone surrogate) read as U+FFFD (#841).

    A log line may hold one: Loki returns NUL as ``\\u0000``. Stored as it
    is, the write of its signature fails, and with it every line written in
    the same statement or transaction, the case's own line among them.
    """
    return _UNSTORABLE.sub("\ufffd", text)


def _masked(line: str, masks: SignatureMasks) -> str:
    """``line`` under the stack's own masks, cut to what the built-in rules read."""
    out = storable(line) if isinstance(line, str) else ""
    if masks:
        out = out[:MASKED_TEXT_MAX_CHARS]
    for mask, placeholder in masks:
        out = mask.sub(placeholder, out)[:MASKED_TEXT_MAX_CHARS]
    return out[:RULES_LINE_MAX_CHARS]


def normalize_line(line: str, masks: SignatureMasks = ()) -> str:
    """One raw log line -> its template, with variable parts masked.

    Deterministic and side-effect free: the same line always yields the same
    template, which is what makes the signature id stable across ticks. A
    character the database refuses is read as U+FFFD first (:func:`storable`),
    so a template can always be stored.
    ``masks`` are the stack's own (:func:`compile_masks`), applied to the raw
    line first, its first :data:`MASKED_TEXT_MAX_CHARS` characters only. Each
    replacement is literal: a placeholder, never a template with group
    references. The built-in rules then read the first
    :data:`RULES_LINE_MAX_CHARS` characters of what the masks leave (of the
    line, for a stack without masks). When ``masks`` carry what the stack
    learned of its ids (:func:`with_learned`, #832), those decisions judge the
    correlation-id tokens they cover; every other token is judged by its
    shape, as without them.
    """
    before, correlation, after = _split_rules()
    out = _masked(line, masks)
    for rule in before:
        out = rule(out)
    if correlation is None:
        return _finish(out, after)
    learned = learned_of(masks)
    if learned is None:
        return _finish(correlation(out), after)
    return LineReading.of(out).template(learned)


def _split_rules() -> tuple[
    Sequence[Callable[[str], str]], Callable[[str], str] | None, Sequence[Callable[[str], str]]
]:
    """:data:`_RULES` before the correlation-id rule, that rule, and the rules after it (read each time, as a test may
    replace them)."""
    rules = _RULES
    for index, rule in enumerate(rules):
        if rule is _mask_correlation_ids:
            return rules[:index], rule, rules[index + 1 :]
    return rules, None, ()


def _finish(text: str, after: Sequence[Callable[[str], str]]) -> str:
    """``text`` past the correlation-id rule: the rules after it, then trimmed and cut as a template is."""
    for rule in after:
        text = rule(text)
    text = text.strip()
    return text[:TEMPLATE_MAX_CHARS] + CUT_MARK if len(text) > TEMPLATE_MAX_CHARS else text


# ---- ids learned from how parts vary (#832) ------------------------------------------------------------------------

#: A ``<name>-<id>`` token: a correlation id the shape rule or a decision already wrote, or a stack's mask left.
_WRITTEN_ID = r"(?<![\w-])[A-Za-z][A-Za-z0-9_]{0,31}-<id>(?![\w-])"
#: The tokens a frame leaves out: every correlation-id candidate, raw or already written. A raw one's groups are its
#: name and its two parts; a written one has none.
_FRAME_TOKEN = re.compile(f"{_CORRELATION_ID.pattern}|{_WRITTEN_ID}")
#: What stands for a left-out token in a frame.
FRAME_PLACE = "<?>"
#: What a part of a frame may be decided to be: an id (its token is written ``<name>-<id>``) or a name (kept whole).
VARIABLE, NAME = "variable", "name"


@dataclass(frozen=True)
class LearnedIds:
    """What a stack has learned of its correlation-id tokens (#832): for each frame, by the place of a token in it,
    whether that token is an id (``variable``) or a name (``name``). A token with no decision is judged by its shape.
    ``version`` changes whenever the decisions do, for a reader that keeps what it made with them.
    """

    decisions: Mapping[str, Mapping[int, str]]
    version: int = 0

    def names_in(self, frame: str) -> bool:
        """Whether a place of ``frame`` is decided a name: its token is kept whole, whatever its value."""
        return NAME in self.decisions.get(frame, {}).values()


class _LearnedMasks(tuple):  # type: ignore[type-arg]
    """A stack's masks carrying what it learned of its ids. Every call that turns one of the stack's lines into a
    signature already takes its masks, so they all apply the same decisions."""

    learned: LearnedIds


def with_learned(masks: SignatureMasks, learned: LearnedIds | None) -> SignatureMasks:
    """``masks`` carrying ``learned`` (:func:`normalize_line`); ``masks`` themselves when there is nothing learned."""
    if learned is None:
        return tuple(masks)
    carried = _LearnedMasks(masks)
    carried.learned = learned
    return carried


def learned_of(masks: SignatureMasks) -> LearnedIds | None:
    """What ``masks`` carry of the stack's learned ids, if anything."""
    return getattr(masks, "learned", None)


def _pre_correlation(line: str, masks: SignatureMasks) -> str:
    """``line`` under the stack's masks and every built-in rule before the correlation-id rule."""
    before, _, _ = _split_rules()
    out = _masked(line, masks)
    for rule in before:
        out = rule(out)
    return out


@dataclass(frozen=True)
class LineReading:
    """One line as it reaches the correlation-id rule (#832): what every learned reading of it starts from, computed
    once. ``shape`` is the template the shape rule makes of it, :attr:`frame` its frame's id (:meth:`of`)."""

    text: str
    shape: str
    #: The shape rule's template before it is cut, what the frame is read from.
    uncut: str

    @classmethod
    def of(cls, text: str) -> LineReading:
        """``text``, a line as it reaches the correlation-id rule. Its frame is the template the shape rule makes of
        it, with each correlation-id token in it, raw or written, as :data:`FRAME_PLACE`: cut where that template is
        cut, so lines that share a template under the shape rule share a frame, and two lines with one frame differ
        only in those tokens. A template not cut has its line's frame."""
        _, correlation, after = _split_rules()
        uncut = _finish_uncut(correlation(text) if correlation is not None else text, after)
        return cls(text, uncut[:TEMPLATE_MAX_CHARS] + CUT_MARK if len(uncut) > TEMPLATE_MAX_CHARS else uncut, uncut)

    @cached_property
    def frame(self) -> str:
        """The id of the line's frame (:meth:`of`), read when first asked for: clustering needs it once a signature."""
        framed = (
            _FRAME_TOKEN.sub(FRAME_PLACE, self.uncut[:TEMPLATE_MAX_CHARS]) + CUT_MARK
            if len(self.uncut) > TEMPLATE_MAX_CHARS
            else _FRAME_TOKEN.sub(FRAME_PLACE, self.uncut)
        )
        return signature_id(framed)

    def observations(self) -> list[tuple[str, int, str]]:
        """What the line shows of its correlation-id tokens: for each raw one, its frame id, its place among the
        frame's tokens and a 12-hex hash of its name and two parts. Never the value itself."""
        return [
            (self.frame, place, _value_id(found.group(1), found.group(2), found.group(3)))
            for place, found in enumerate(_FRAME_TOKEN.finditer(self.text))
            if found.group(2) is not None
        ]

    def template(self, learned: LearnedIds | None) -> str:
        """The line's template, its tokens judged by ``learned`` where it decided them and by their shape elsewhere."""
        decided = learned.decisions.get(self.frame) if learned is not None else None
        if not decided:
            return self.shape
        _, _, after = _split_rules()
        return _finish(_written(self.text, decided), after)


@dataclass(frozen=True)
class _LearnedPlace:
    """One decided place of a line's frame that holds a raw token in the line (#931): the token whole, its
    ``<name>-<id>``, and how the decisions may have written it, the shape rule's way among them."""

    whole: str
    written_id: str
    forms: frozenset[str]


def _learned_places(reading: LineReading, decided: Mapping[str, Mapping[int, str]]) -> dict[int, _LearnedPlace]:
    places = decided.get(reading.frame) or {}
    found: dict[int, _LearnedPlace] = {}
    for place, token in enumerate(_FRAME_TOKEN.finditer(reading.text)):
        if place not in places or token.group(2) is None:
            continue
        shape = NAME if _correlation_id(token) == token.group(0) else VARIABLE
        # A decision only moves from none to a name to an id, so the place was each of those at most, in that order.
        forms = {shape, NAME} if places[place] == NAME else {shape, NAME, VARIABLE}
        found[place] = _LearnedPlace(token.group(0), f"{token.group(1)}-<id>", frozenset(forms))
    return found


def _token_name(token: re.Match[str]) -> str:
    """The name of a correlation-id token, raw (``inst-lq3k9z2a-x81fp0ce``) or written (``inst-<id>``): ``inst``."""
    return token.group(1) if token.group(2) is not None else token.group(0)[: -len("-<id>")]


#: The longest a correlation-id token of a name can be past its name: two hyphens and two parts of at most 24
#: characters (a folded part, :data:`_FOLDED_PART`, is shorter).
_TOKEN_TAIL_MAX = 2 + 24 + 24
#: A part of a correlation id, whole (:data:`_CORRELATION_ID`), and every folded one there is.
_TOKEN_PART = re.compile(rf"[a-z0-9]{{6,24}}|{_FOLDED_PART}")
_FOLDED_PARTS = tuple(
    fold + unit
    for fold in ("<hex>", "<n>")
    for unit in ("", "ms", "s", "m", "h", "ns", "us", "µs", "KB", "MB", "GB", "kB", "B")
)


def _starts_a_part(visible: str) -> bool:
    """Whether ``visible`` may be the start of a part of a correlation id."""
    return bool(re.fullmatch(r"[a-z0-9]{0,24}", visible)) or any(part.startswith(visible) for part in _FOLDED_PARTS)


def _starts_a_token(visible: str, name: str) -> bool:
    """Whether ``visible``, what a template's cut kept of a token, may be the start of a raw token of ``name``."""
    if len(visible) <= len(name):
        return name.startswith(visible)
    if not visible.startswith(name + "-"):
        return False
    parts = visible[len(name) + 1 :].split("-")
    if len(parts) == 1:
        return _starts_a_part(parts[0])
    return len(parts) == 2 and bool(_TOKEN_PART.fullmatch(parts[0])) and _starts_a_part(parts[1])


@dataclass(frozen=True)
class FoldedPlaces:
    """The places of a line at which a row holds every value (#931, :func:`learned_folded`)."""

    places: frozenset[int] = frozenset()
    #: Every place from this one on: a template cut before or inside its token.
    beyond: int | None = None

    def __contains__(self, place: object) -> bool:
        return isinstance(place, int) and (place in self.places or (self.beyond is not None and place >= self.beyond))

    def __bool__(self) -> bool:
        return bool(self.places) or self.beyond is not None


def learned_folded(templates: Iterable[str]) -> FoldedPlaces:
    """The places at which the rows of ``templates`` hold every value (#931): a template writes its token
    ``<name>-<id>`` there (an id decision, or a shape that writes it so), or is cut before or inside it. A row keeps
    the samples of its first window only, so its samples may be another value's line there, and the line's rows
    under other templates may hold any value of its name."""
    places: set[int] = set()
    beyond: int | None = None
    for template in templates:
        tokens = list(_FRAME_TOKEN.finditer(template))
        cut = template.endswith(CUT_MARK)
        readable = len(tokens) - 1 if cut else len(tokens)
        places.update(place for place, token in enumerate(tokens[: max(readable, 0)]) if token.group(2) is None)
        if cut:
            beyond = max(readable, 0) if beyond is None else min(beyond, max(readable, 0))
    return FoldedPlaces(frozenset(places), beyond)


def learned_matcher(
    line: str,
    masks: SignatureMasks,
    decided: Mapping[str, Mapping[int, str]],
    folded: FoldedPlaces | None = None,
) -> Callable[[str], bool]:
    """``template -> whether line may have had it`` under what its stack decided of its correlation-id tokens (#931).

    A stack's line moves to another template when a decision on its frame is
    applied: when it is made on a stack that applies them, when the stack
    turns them on, and back when it turns them off. ``decided`` is every
    decision the stack made, whether it applies them or not. Each decided
    place of the line's frame may have been written whole or as its
    ``<name>-<id>``, within what its decision allows (a place decided a name
    was never ``<name>-<id>`` unless its shape writes it so); every other
    place is written by its shape. The template says which: a token neither
    the line's whole one nor its ``<name>-<id>`` is another line's (a twin a
    name keeps apart), and otherwise the line is written that way, as the
    watcher writes it, and compared. At a place ``folded``, where the row
    the line's case is keyed on holds every value (:func:`learned_folded`),
    the line's rows may hold any value of its name, since a row keeps the
    samples of its first window only, which may be another value's: the
    template's value is written in its place before comparing. Elsewhere
    twins a name keeps apart stay apart.

    Where the template is cut, the places from its last token on cannot be
    read off it, so each way they may be written is tried: at most two
    places, since every later one lies past the cut and changes nothing of
    it. A folded place there is read off the template as far as the cut
    leaves it: whole, and written in, where its token ends before the cut;
    the start of one of its name's tokens where the cut falls inside it, and
    nothing past it can then be read. One template is a check, whatever the
    number of decided places.
    """
    reading = read_line(line, masks)
    places = _learned_places(reading, decided)
    line_tokens = list(_FRAME_TOKEN.finditer(reading.text))
    wild = {place: _token_name(token) for place, token in enumerate(line_tokens) if folded and place in folded}
    if not places and not wild:
        return lambda template: template == reading.shape
    _, _, after = _split_rules()

    def with_values(values: Mapping[int, str]) -> str:
        text = reading.text
        for place in sorted(values, reverse=True):
            start, end = line_tokens[place].span()
            text = text[:start] + values[place] + text[end:]
        return text

    def written_as(template: str) -> Iterator[tuple[dict[int, str], dict[int, str], list[int]]]:
        found_tokens = list(_FRAME_TOKEN.finditer(template))
        readable = len(found_tokens) - 1 if template.endswith(CUT_MARK) else len(found_tokens)
        fixed: dict[int, str] = {}
        values: dict[int, str] = {}
        open_wild: list[int] = []
        for place, name in sorted(wild.items()):
            if place >= readable:
                open_wild.append(place)
                continue
            if _token_name(found_tokens[place]) != name:
                return
            values[place] = found_tokens[place].group(0)
            fixed[place] = VARIABLE if found_tokens[place].group(2) is None else NAME
        open_places: list[int] = []
        for place, learned in sorted(places.items()):
            if place in wild:
                continue
            if place >= readable:
                open_places.append(place)
                continue
            if found_tokens[place].group(0) == learned.whole:
                form = NAME
            elif found_tokens[place].group(0) == learned.written_id:
                form = VARIABLE
            else:
                return
            if form not in learned.forms:
                return
            fixed[place] = form
        tried = [sorted(places[place].forms & {NAME, VARIABLE}) for place in open_places[:2]]
        for forms in itertools.product(*tried):
            yield {**fixed, **dict(zip(open_places, forms, strict=False))}, values, open_wild

    def compare(text: str, applied: Mapping[int, str], template: str) -> bool:
        written = LineReading.of(text) if text != reading.text else reading
        # The decisions by the place, not by the frame: a written-in token may move a long line's frame cut.
        return written.template(LearnedIds({written.frame: applied})) == template

    def cut_inside(template: str, applied: dict[int, str], values: dict[int, str], open_wild: list[int]) -> bool:
        """A cut template whose folded places from its last token on are read off it as far as the cut leaves them."""
        body = template[: -len(CUT_MARK)]
        for place in open_wild:
            text = with_values(values)
            full = _finish_uncut(_written(text, {**applied, place: NAME}), after)
            tokens = list(_FRAME_TOKEN.finditer(full))
            start = tokens[place].start() if place < len(tokens) else len(full)
            if start >= len(body):
                break  # past the cut: its value changes nothing of the template
            if full[:start] != body[:start]:
                return False
            visible = body[start:]
            token = _FRAME_TOKEN.match(visible)
            if token is not None and token.end() < len(visible):
                # Whole before the cut: written in, as a value read off the template.
                if _token_name(token) != wild[place]:
                    return False
                values[place] = token.group(0)
                applied[place] = VARIABLE if token.group(2) is None else NAME
                continue
            if f"{wild[place]}-<id>".startswith(visible) and compare(text, {**applied, place: VARIABLE}, template):
                return True
            # The cut falls inside its token: nothing past it can be read.
            return _starts_a_token(visible, wild[place])
        return compare(with_values(values), applied, template)

    def matches(template: str) -> bool:
        for applied, values, open_wild in written_as(template):
            if open_wild and template.endswith(CUT_MARK):
                if cut_inside(template, dict(applied), dict(values), open_wild):
                    return True
            elif compare(with_values(values), applied, template):
                return True
        return False

    return matches


def learned_tokens(
    texts: Iterable[str],
    masks: SignatureMasks,
    decided: Mapping[str, Mapping[int, str]],
    folded: FoldedPlaces | None = None,
) -> list[tuple[str, str]] | None:
    """What every template the line of ``texts`` may have had under ``decided`` holds (#931, :func:`learned_matcher`):
    for each decided place, its token whole or its ``<name>-<id>``. A store reads only the rows that hold one of each
    pair, before the line is written to compare. A place the texts read otherwise is left out, and so is a place
    ``folded``, where any value of its name is the line's. None, so that nothing is left unread, when the texts are of
    different frames, or the line written its longest way, any value at a folded place as long as one can be, would
    be cut: a place past the cut is in no template."""
    _, _, after = _split_rules()
    agreed: dict[int, tuple[str, str] | None] = {}
    frames: set[str] = set()
    for text in texts:
        reading = read_line(text, masks)
        frames.add(reading.frame)
        places = _learned_places(reading, decided)
        longest = {
            place: NAME if len(learned.whole) >= len(learned.written_id) else VARIABLE
            for place, learned in places.items()
        }
        tokens = list(_FRAME_TOKEN.finditer(reading.text))
        any_value = [place for place in range(len(tokens)) if folded and place in folded]
        longer = sum(
            len(_token_name(tokens[place])) + _TOKEN_TAIL_MAX - len(tokens[place].group(0)) for place in any_value
        )
        if len(_finish_uncut(_written(reading.text, longest), after)) + max(longer, 0) > TEMPLATE_MAX_CHARS:
            return None
        for place, learned in places.items():
            if place in any_value:
                agreed[place] = None  # any value of its name
                continue
            pair = (learned.whole, learned.written_id)
            agreed[place] = pair if agreed.get(place, pair) == pair else None
    if len(frames) > 1:
        return None
    return [pair for _, pair in sorted(agreed.items()) if pair is not None]


def _finish_uncut(text: str, after: Sequence[Callable[[str], str]]) -> str:
    for rule in after:
        text = rule(text)
    return text.strip()


def read_line(line: str, masks: SignatureMasks = ()) -> LineReading:
    """``line`` read once as it reaches the correlation-id rule under ``masks`` (:class:`LineReading`)."""
    return LineReading.of(_pre_correlation(line, masks))


def frame_id(line: str, masks: SignatureMasks = ()) -> str:
    """The id of ``line``'s frame under ``masks`` (:meth:`LineReading.of`)."""
    return LineReading.of(_pre_correlation(line, masks)).frame


def _value_id(name: str, first: str, second: str) -> str:
    return hashlib.sha256(f"{name}-{first}-{second}".encode("utf-8", "replace")).hexdigest()[:12]


def observe(line: str, masks: SignatureMasks = ()) -> list[tuple[str, int, str]]:
    """What ``line`` shows of its correlation-id tokens (#832, :meth:`LineReading.observations`)."""
    return LineReading.of(_pre_correlation(line, masks)).observations()


def _written(text: str, decided: Mapping[int, str]) -> str:
    """:func:`_mask_correlation_ids`, but each token ``decided`` covers, by its place, is written as decided: an id as
    ``<name>-<id>``, as the shape rule writes it, so a decision never reshapes a masked token; a name whole. A token
    already written stays as it is, and one with no decision is judged by its shape."""
    place = -1

    def write(found: re.Match[str]) -> str:
        nonlocal place
        place += 1
        if found.group(2) is None:
            return found.group(0)
        decision = decided.get(place)
        if decision == VARIABLE:
            return f"{found.group(1)}-<id>"
        if decision == NAME:
            return found.group(0)
        return _correlation_id(found)

    return _FRAME_TOKEN.sub(write, text)


def signature_id(template: str) -> str:
    """Stable short id for a template.

    Truncated SHA-256 rather than :func:`hash`, which is salted per process and
    would give a different id on every restart — the id is persisted and
    compared across ticks, so it has to survive one.
    """
    return hashlib.sha256(template.encode("utf-8", "replace")).hexdigest()[:16]


#: What :func:`normalize_line` puts after a template it cut at :data:`TEMPLATE_MAX_CHARS`.
CUT_MARK = "…"

#: The characters of the token a cut may have split: ASCII letters, digits, underscores and hyphens (a hyphenated id
#: is one token, so its parts go with it). Hyphen last, so the set reads the same as a regex bracket expression.
CUT_TOKEN_CHARS = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz_-"

#: Every character :meth:`str.isspace` calls whitespace, which :meth:`str.rstrip` strips when given nothing: what a
#: cut template's head loses at its end, here and in the store (``LogSignaturesRepository.lines_like``). The
#: normalizer leaves only single spaces in a template, but the two must not depend on that.
WHITESPACE_CHARS = (
    "\t\n\x0b\x0c\r\x1c\x1d\x1e\x1f \x85\xa0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008"
    "\u2009\u200a\u2028\u2029\u202f\u205f\u3000"
)

#: The least of a cut template's head that may decide it is a line's: half a template. A head the rules
#: shrank below this says too little about its line to match one on.
CUT_HEAD_MIN_CHARS = TEMPLATE_MAX_CHARS // 2


def _without_cut_token(text: str) -> str:
    """``text`` without the run of :data:`CUT_TOKEN_CHARS` it ends in: the token a cut may have split."""
    end = len(text)
    while end and text[end - 1] in CUT_TOKEN_CHARS:
        end -= 1
    return text[:end]


def _cut_head(template: str) -> str | None:
    """A cut template up to the token its cut may have split; None for a template that was not cut."""
    if not template.endswith(CUT_MARK):
        return None
    return _without_cut_token(template[: -len(CUT_MARK)]).rstrip(WHITESPACE_CHARS)


#: A cut that fell inside a correlation id's last part: the name, a whole first part, and the start of the last.
_CUT_INSIDE_AN_ID = re.compile(r"(?<![\w-])[A-Za-z][A-Za-z0-9_]{0,31}-([a-z0-9]{6,24})-[a-z0-9]*\Z")


def _rules_changed(stored: str, masks: SignatureMasks, *, stored_pods: bool = True) -> bool:
    """Whether today's rules change what ``stored`` holds whole.

    A template that was not cut is compared whole. A cut one is compared
    without the token its cut may have split: a split token can read
    otherwise than it did whole (the head of ``deadbeefcafez`` is hex), so
    today's own cut templates would read as changed, and a case on one would
    be moved every tick to whatever line opens the same way. The split token
    counts only when it is the start of a correlation id whose first part is
    generated: a template stored before the rule, cut inside an id the rule
    masks today. A template of today's ends so only when the token was
    id-like but not one the rule masks (a pod name's short suffix, a third
    part, a part past 24 characters); a case on it holds its own line, and
    the watcher leaves it there (``WatcherService._rekey_held_cases``).
    """
    if not stored.endswith(CUT_MARK):
        return normalize_line(_stored_pod_names(stored) if stored_pods else stored, masks) != stored
    body = stored[: -len(CUT_MARK)]
    head = _without_cut_token(body).rstrip()
    if normalize_line(_stored_pod_names(head) if stored_pods else head, masks) != head:
        return True
    cut_id = _CUT_INSIDE_AN_ID.search(body)
    return cut_id is not None and not _reads_as_name(cut_id.group(1))


@dataclass(frozen=True)
class EarlierTemplate:
    """A template stored under the rules of its day, read again under today's (:func:`same_signature`).

    ``again`` is the whole template normalized again. ``head`` is, for a
    template that was cut, its head without the token the cut may have split,
    normalized again; None for one that was not.
    """

    again: str
    head: str | None

    @classmethod
    def of(cls, stored: str, masks: SignatureMasks = (), *, stored_pods: bool = True) -> EarlierTemplate:
        """``stored`` under today's rules, whether or not they change it: what confirm-healed asks which of today's
        lines a case holds, so that a sighting of any of them since its deploy reads as not healed."""
        head = None
        if stored.endswith(CUT_MARK):
            cut = _without_cut_token(stored[: -len(CUT_MARK)])
            head = normalize_line(_stored_pod_names(cut) if stored_pods else cut, masks)
        return cls(normalize_line(_stored_pod_names(stored) if stored_pods else stored, masks), head)

    @classmethod
    def read(cls, stored: str, masks: SignatureMasks = ()) -> EarlierTemplate | None:
        """``stored`` under today's rules, or None when they leave what it holds as it is.

        A template today's rules leave as it is has the id its line has
        today: nothing was taken from it, so nothing is matched on its behalf
        (:func:`_rules_changed`). This is what keeps the comparison to the
        templates a rule change re-keyed; a cut head compared with every new
        line would hold any line that happens to open the same way.
        """
        if not stored or not _rules_changed(stored, masks):
            return None
        return cls.of(stored, masks)

    def holds(self, template: str) -> bool:
        """Whether ``template``, one today's rules make, is this one's line.

        Equal to it normalized again; or, for a stored template that was cut,
        its head opens ``template`` (or, both cut, the shorter head opens the
        other) and is at least :data:`CUT_HEAD_MIN_CHARS` long: a rule that
        shortens a line moves where the cut falls, so a long line's stored
        template and today's differ in their last words. A stored template
        that was not cut holds its whole line, so it holds only the template
        equal to it: one that goes on past it is another line.
        """
        if not template:
            return False
        if self.again == template:
            return True
        if self.head is None:
            return False
        new_head = _cut_head(template)
        if new_head is None:
            return _opens(self.head, template)
        shorter, longer = sorted((self.head, new_head), key=len)
        return _opens(shorter, longer)

    @property
    def long_head(self) -> str | None:
        """Its head when the head can decide a match, at least :data:`CUT_HEAD_MIN_CHARS` long; None when it holds
        ``again`` alone.

        What a store is asked for besides ``again``: ``LogSignaturesRepository.lines_like``
        matches a head the way :meth:`holds` does, so only the lines this
        template holds come back.
        """
        if self.head is None or len(self.head) < CUT_HEAD_MIN_CHARS:
            return None
        return self.head


def _opens(head: str, text: str) -> bool:
    return len(head) >= CUT_HEAD_MIN_CHARS and text.startswith(head)


def rules_change_beyond_stored_pods(stored: str, masks: SignatureMasks = ()) -> bool:
    """Whether today's rules change ``stored`` other than by reading a stored pod hash (:func:`_stored_pod_names`)."""
    return _rules_changed(stored, masks, stored_pods=False)


def same_signature(stored: str, template: str, masks: SignatureMasks = ()) -> bool:
    """Whether ``stored``, a template written under the rules of its day, is ``template``'s line under these.

    ``template`` is one :func:`normalize_line` makes now, with ``masks``. A
    rule added since ``stored`` was written (a built-in one, or a mask the
    stack added, #172) changes a line's template and so its
    :func:`signature_id`, and whatever was keyed on the old id, an open case
    above all, stops matching the line it is about. Every rule leaves a
    placeholder as it is and :func:`_mask_correlation_ids` runs last, so
    ``stored`` normalized again is what today's rules make of its line
    (:class:`EarlierTemplate`). Only a template today's rules change can have
    lost its line this way; one they leave as it is is that line's only if
    it is equal.
    """
    if not stored or not template:
        return False
    if stored == template:
        return True
    earlier = EarlierTemplate.read(stored, masks)
    return earlier is not None and earlier.holds(template)


@dataclass(frozen=True)
class LineToday:
    """What today's rules make of a case's own line, read from the raw sample lines its signature rows keep (#835).

    ``templates`` holds each sample's template today, each once. ``moved``
    says whether one of them is neither the case's stored template nor one
    the stored template holds (:meth:`EarlierTemplate.holds`): today's rules
    give the case's line another template, so its signature id may no longer
    be its line's. Re-normalizing the stored template cannot see that when a
    rule masks less than it did (a stack's mask removed, renamed or narrowed;
    a part later learned to be a name), since every rule leaves a placeholder
    as it is. The raw line shows it.
    """

    templates: tuple[str, ...]
    moved: bool

    def reads_as(self, stored: str) -> bool:
        """Whether every sample reads today as ``stored`` itself: nothing was taken from the case's line, whatever
        reading ``stored`` again makes of it (#833: a ``<hex>`` or ``<n>`` before a vowel-less word that was no pod
        reads as one again, :func:`_stored_pod_names`)."""
        return self.templates == (stored,)


def line_today(stored: str, samples: Iterable[str], masks: SignatureMasks = ()) -> LineToday | None:
    """``stored``'s line under today's rules, from its raw ``samples``; None when there is no sample to read."""
    templates = tuple(
        dict.fromkeys(
            template
            for sample in samples
            if isinstance(sample, str) and sample.strip()
            if (template := normalize_line(sample.strip(), masks))
        )
    )
    if not templates:
        return None
    earlier = EarlierTemplate.of(stored, masks)
    return LineToday(templates, any(each != stored and not earlier.holds(each) for each in templates))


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
    #: #832: the ids of the templates the shape rule alone makes of its lines (:attr:`LineReading.shape`), where
    #: that is not its own, each at its latest line in the window (None when no line of it had a time): what main
    #: would have filed them under. Every one, uncapped: the store keeps them beside the row
    #: (``signature_shapes``), which confirm-healed reads a case's similar lines by where decisions split or folded
    #: main's templates. Empty where no decision changed its lines, as on every stack that does not apply them.
    shapes: dict[str, datetime | None] = field(default_factory=dict)
    #: #832: the frames of those same lines, each at its latest line (``signature_frames``): what confirm-healed asks
    #: instead of the templates for a case whose rows held too many of them (``SHAPES_ASKED_MAX``).
    frames: dict[str, datetime | None] = field(default_factory=dict)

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
    learned = learned_of(masks)
    for raw in entries:
        entry = LogEntry(line=raw) if isinstance(raw, str) else raw
        if not entry.line or not entry.line.strip():
            continue
        # Read once: the template (as normalize_line makes it) and the shape rule's own (#832) from one reading.
        reading = read_line(entry.line, masks)
        template = reading.template(learned)
        if not template:
            continue
        sig = signature_id(template)
        cluster = buckets.get(sig)
        if cluster is None:
            cluster = LogCluster(signature_id=sig, template=template, count=0)
            buckets[sig] = cluster
        if template != reading.shape:
            for kept, key in ((cluster.shapes, signature_id(reading.shape)), (cluster.frames, reading.frame)):
                seen = kept.get(key)
                if entry.timestamp is not None and (seen is None or entry.timestamp > seen):
                    seen = entry.timestamp
                kept[key] = seen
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
