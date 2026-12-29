"""Which log signature a watcher finding is about (#657).

#290 keys a finding on a log signature instead of on the model's wording, and
chooses that signature deterministically from the window's clusters. The rule
it used, :attr:`~embry0.services.signature_delta.WindowDelta.primary`, is the
window's loudest notable cluster — whatever the proposal is about. When the
model wrote up a quieter error than the window's loudest line, the case was
anchored to a line its ticket never mentions: the confirm-healed verdict (#312)
then judged that unrelated line, and dedup keyed on it, so one root cause could
open several cases under several signatures.

This module keeps #290's property — the signature is always one embry0
computes, chosen by a deterministic rule, never a key the model writes — and
adds one input: the lines the proposal itself quotes as evidence. A quoted line maps to a cluster in any of three ways:

* **Signature id.** With ``LOG_CLUSTERING_MODE=on`` the model reads a ranked
  table naming each cluster's ``sig=`` id; an id quoted back points at it.
* **Line.** A quoted line is normalized with the same :func:`normalize_line`
  and :func:`signature_id` the clustering uses, with the stack's own masks
  (#172), so a verbatim quote lands on its own cluster. The proposal reaches the watcher redacted (#294) — a UUID
  or a long token in a quote has become ``***REDACTED***`` — so each
  cluster's sample lines are redacted the same way and compared as well.
* **Similarity.** Models reformat what they quote: they drop the logger
  preamble, shorten a class name, cut a long line. A single quoted line then
  maps to a cluster when it carries most of that cluster's template, word by
  word, each word weighted by how rare it is among the window's templates —
  the service name and log level every line shares count for little, the
  words that make one error different from the next count for a lot. A line
  cut short needs less of the template, provided nearly all of its own words
  are the template's. It is judged per line, not over the whole body, so a
  body that mentions a few of a template's words in passing does not map.

An evidence section quotes more than its error: a stack trace's generic
first line, a client abort seen in the same minute, a line it rules out
("everything else in this window is known: …"). And the finding's own line may
be one the analysis found by drill-down, which no cluster of the window holds.
So which quote is the finding's is asked of the analysis (#975): it names one
line (:mod:`embry0.services.finding_line`), and :func:`map_named` finds that
line among those embry0 has itself. The name is never the key.

Without a usable name, the evidence decides, and must earn it
(:func:`anchor_signature`): lines a passage sets aside are not read, and of the
clusters the rest maps to, the one whose template shares the most weighted
words with the proposal's **title** is chosen. The title names the finding; it
only orders and rejects clusters the evidence already quoted and never adds
one. A cluster that shares no telling word with it is not chosen, however
alone it is: a wrong line claimed as certain costs more than none. A tie is
settled by #290's own rule, the loudest notable, else the loudest.

Otherwise the finding's line is not known (:func:`unknown_anchor`), and the
case says so: :attr:`SignatureSource.FALLBACK`, with no signature. Before
#975 it carried the window's loudest line, on which unrelated findings then
deduplicated.

Pure: no I/O, no clock, no model.
"""

from __future__ import annotations

import math
import re
from collections.abc import Callable, Collection, Sequence
from dataclasses import dataclass
from enum import StrEnum

from embry0.safety.redaction import redact_log_text
from embry0.services.healing.lifecycle import SignatureSource
from embry0.services.log_signatures import (
    MASKED_TEXT_MAX_CHARS,
    LogCluster,
    SignatureMasks,
    normalize_line,
    signature_id,
)
from embry0.services.signature_delta import WindowDelta

#: Weighted share of a template's words one quoted line must carry before the
#: line counts as a quote of that cluster. High on purpose: a wrong mapping
#: anchors a case to an unrelated line and claims to know it, while no mapping
#: only falls back to the old rule and says so.
SIMILARITY_THRESHOLD = 0.7

#: A quote the model cut short ("…", "...") carries only the head of its
#: template, so it can fall below :data:`SIMILARITY_THRESHOLD` however exact it
#: is. It still maps when nearly every word it has is the template's (a weighted
#: share of at least ``CUT_LINE_PRECISION``) and it carries at least
#: ``CUT_LINE_COVERAGE`` of the template.
CUT_LINE_COVERAGE = 0.5
CUT_LINE_PRECISION = 0.9

#: A line must also share at least this many distinct words with the template,
#: so a two-word template is not matched by any line that happens to use them.
MIN_SHARED_WORDS = 3


class AnchorMatch(StrEnum):
    """How the evidence reached the chosen cluster, strongest first."""

    SIGNATURE_ID = "signature_id"
    LINE = "line"
    SIMILARITY = "similarity"
    #: A named line (#975): in the results of the analysis's own log queries.
    DRILL_DOWN = "drill_down"
    #: A named line in neither, that the signature memory holds: :attr:`SignatureSource.NAMED`, on its signature.
    RECORDED = "recorded"
    #: A named line embry0 has nowhere: :attr:`SignatureSource.NAMED`, on that line's own signature.
    UNVERIFIED = "unverified"
    #: Nothing says which line the finding is about: a fallback with no signature.
    UNKNOWN = "unknown"


_STRENGTH = {AnchorMatch.SIGNATURE_ID: 0, AnchorMatch.LINE: 1, AnchorMatch.SIMILARITY: 2}


@dataclass(frozen=True)
class SignatureAnchor:
    """The signature a finding is filed under, and how it was chosen."""

    #: None, with ``template``, when the finding's line is not known (:func:`unknown_anchor`).
    signature_id: str | None
    template: str | None
    count: int
    #: Stored as ``healing_cases.signature_source``.
    source: SignatureSource
    match: AnchorMatch
    #: Every cluster the evidence mapped to, in window order (empty for a fallback).
    mapped: tuple[str, ...] = ()


# ---- reading the proposal ------------------------------------------------

_HEADING = re.compile(r"^ {0,3}(#{1,6})[ \t]+(.*?)[ \t#]*$")
_EVIDENCE_HEADING = re.compile(r"^evidence\b", re.IGNORECASE)
_DECORATION = re.compile(r"^(?:>[ \t]*)*(?:(?:[-*+]|\d{1,3}[.)])[ \t]+)?")
_CODE_SPAN = re.compile(r"`([^`\n]+)`")
# The excerpt the model reads prefixes every line with its container.
_CONTAINER_PREFIX = re.compile(r"^\[[^\]\s]{1,128}\][ \t]+")
_LISTED = re.compile(r"^\s*(?:[-*+]|\d{1,3}[.)])\s")
_SIGNATURE_ID = re.compile(r"(?<![0-9a-f])[0-9a-f]{16}(?![0-9a-f])")


def evidence_text(body: str) -> str:
    """The proposal's ``## Evidence`` section, or the whole body without one.

    The contract asks for quoted log lines under ``## Evidence``; the other
    sections (impact, suspected cause, next step) discuss and speculate, and
    a line named there is not evidence of what the finding is. A body with no
    such heading (an older contract, a model that ignored it) is read whole.
    """
    lines = body.splitlines()
    for start, line in enumerate(lines):
        heading = _HEADING.match(line)
        if heading is None or not _EVIDENCE_HEADING.match(heading.group(2)):
            continue
        level = len(heading.group(1))
        end = len(lines)
        for index in range(start + 1, len(lines)):
            following = _HEADING.match(lines[index])
            if following is not None and len(following.group(1)) <= level:
                end = index
                break
        return "\n".join(lines[start + 1 : end])
    return body


# How a passage says its lines are not the finding's. Read only without a named line, and only to leave lines out: a
# phrase it does not know leaves the title's words to decide, and one it misreads costs the anchor, not a wrong one.
_SET_ASIDE = re.compile(
    r"\b(?:every(?:thing|\s+other)|all\s+(?:the\s+)?other|the\s+(?:rest|others?)|other\s+(?:lines?|signals?|errors?))\b"
    r"[^.:`]{0,120}\b(?:known|benign|families|unrelated|handled|catalogued|established|noise)\b"
    r"|\bknown\s+(?:lines?|noise|benign|signals?)\b[^.`]{0,60}:"
    r"|\bnot\s+(?:this\s+(?:ticket|finding|issue|proposal)|the\s+subject|part\s+of\s+this)\b"
    r"|\b(?:ruled|ruling)\s+out\b|\bunrelated\s+to\s+this\b|\bnot\s+ticket-?\s?worthy\b",
    re.IGNORECASE,
)
_EMPHASIS = re.compile(r"[*_]{1,3}(?=\S)|(?<=\S)[*_]{1,3}")


def own_evidence(text: str, log_ids: Collection[str] = (), masks: SignatureMasks = ()) -> str:
    """``text`` without the lines it sets aside: each line that says so, and the list or fence it introduces with ":".

    Only the analysis's own words set a line aside, never those of a log line it quotes: in a code span, in a fence,
    or bare, where the whole line has one of ``log_ids``, the signatures of the lines embry0 has.
    """
    return _split_evidence(text, log_ids, masks)[0]


def _split_evidence(text: str, log_ids: Collection[str], masks: SignatureMasks) -> tuple[str, str]:
    """The lines of ``text`` it does not set aside, and those it does (:func:`own_evidence`)."""

    def logged(line: str) -> bool:
        bare = _DECORATION.sub("", line.strip(), count=1).strip()
        forms = (bare, _CONTAINER_PREFIX.sub("", bare, count=1))
        return any(signature_id(normalize_line(form, masks)) in log_ids for form in forms)

    kept: list[str] = []
    aside: list[str] = []
    introduced = fenced = False
    for line in text.splitlines():
        bare = line.strip()
        if bare.startswith(("```", "~~~")):
            fenced = not fenced
            introduced = introduced and fenced
            continue
        if introduced and (fenced or not bare or _LISTED.match(line)):
            aside.append(line)
            continue
        introduced = False
        said = "" if fenced else _EMPHASIS.sub("", _CODE_SPAN.sub(" ", line))
        if _SET_ASIDE.search(said) and not logged(line):
            introduced = bare.rstrip("*_ ").endswith(":")
            aside.append(line)
            continue
        kept.append(line)
    return "\n".join(kept), "\n".join(aside)


def quoted_lines(text: str) -> list[str]:
    """Every candidate log line in ``text``, in order, without duplicates.

    Each line with its markdown stripped (quote marks, list markers, a code
    span wrapping the whole line), every inline code span on its own, and
    each of those again without the ``[container]`` prefix the excerpt adds.
    Code fences contribute their lines like any other text.
    """
    found: dict[str, None] = {}

    def add(candidate: str) -> None:
        candidate = candidate.strip()
        if not candidate:
            return
        found.setdefault(candidate, None)
        stripped = _CONTAINER_PREFIX.sub("", candidate, count=1).strip()
        if stripped:
            found.setdefault(stripped, None)

    for raw in text.splitlines():
        line = _DECORATION.sub("", raw.strip(), count=1).strip()
        if not line or line.startswith(("```", "~~~")):
            continue
        if len(line) > 1 and line[0] == "`" and line[-1] == "`" and line.count("`") == 2:
            line = line[1:-1]
        add(line)
        for span in _CODE_SPAN.findall(line):
            add(span)
    return list(found)


# ---- the window's vocabulary --------------------------------------------

_MASKS = re.compile(r"<(?:n|hex|uuid|ip|id|email|thread|pod)>|\*\*\*REDACTED\*\*\*")
_WORD = re.compile(r"[A-Za-z_][A-Za-z0-9_]{2,}")


def words(text: str, masks: SignatureMasks = ()) -> frozenset[str]:
    """The words of ``text`` once normalized like a log line, masks removed.

    ``masks`` are the stack's own (#172). Their placeholders are removed like
    the built-in ones, so a stack's ``<record>`` is no more a word than ``<id>``.
    """
    normalized = _MASKS.sub(" ", normalize_line(text, masks))
    for placeholder in {placeholder for _pattern, placeholder in masks}:
        normalized = normalized.replace(placeholder, " ")
    return frozenset(word.lower() for word in _WORD.findall(normalized))


#: Words of a title that say nothing of which line it is about: English's, and those every log line carries.
_COMMON_WORDS = frozenset(
    "the and for not with from that this when after before into are was has have its all any but can out per via "
    "error errors warn warning warnings info debug trace fatal critical log logs line lines fix".split()
)


def names_line(title: str, cluster: LogCluster, masks: SignatureMasks = ()) -> bool:
    """Whether a title shares a telling word with a line: one of its template or its samples that is neither common
    to all lines nor the name of a service the line came from."""
    services = {word for service in cluster.services for word in words(service, masks)}
    telling = words(title, masks) - _COMMON_WORDS - services
    # The samples too: a template is cut short, and a structured line often names its event last.
    said = {word.lower() for sample in cluster.samples for word in _WORD.findall(sample[:MASKED_TEXT_MAX_CHARS])}
    return bool(telling & (words(cluster.template, masks) | said))


class _Vocabulary:
    """Each cluster's template words, weighted by rarity across the window.

    Inverse document frequency over the window's templates: a word in every
    template still weighs something, a word in one template weighs the most.
    """

    def __init__(self, clusters: Sequence[LogCluster], masks: SignatureMasks) -> None:
        self.words = {cluster.signature_id: words(cluster.template, masks) for cluster in clusters}
        frequency: dict[str, int] = {}
        for template_words in self.words.values():
            for word in template_words:
                frequency[word] = frequency.get(word, 0) + 1
        size = len(self.words)
        self.weight = {word: math.log((size + 1) / count) for word, count in frequency.items()}

    def shared_weight(self, sig: str, other: frozenset[str]) -> float:
        return sum(self.weight[word] for word in self.words[sig] & other)

    def coverage(self, sig: str, line_words: frozenset[str]) -> float:
        """Weighted share of the template's words that ``line_words`` carries."""
        total = sum(self.weight[word] for word in self.words[sig])
        return self.shared_weight(sig, line_words) / total if total > 0 else 0.0

    def precision(self, sig: str, line_words: frozenset[str]) -> float:
        """Weighted share of the line's own words that the template has.

        A word no template in the window has weighs as much as the rarest
        one: it is exactly the kind of word that says the line is something
        else (prose around a quote, a different error).
        """
        rarest = math.log(len(self.words) + 1)
        total = sum(self.weight.get(word, rarest) for word in line_words)
        return self.shared_weight(sig, line_words) / total if total > 0 else 0.0

    def quotes(self, sig: str, line_words: frozenset[str]) -> bool:
        """Does a line with these words quote this cluster's template?"""
        if len(self.words[sig] & line_words) < MIN_SHARED_WORDS:
            return False
        coverage = self.coverage(sig, line_words)
        if coverage >= SIMILARITY_THRESHOLD:
            return True
        return coverage >= CUT_LINE_COVERAGE and self.precision(sig, line_words) >= CUT_LINE_PRECISION


# ---- mapping quoted lines onto clusters ---------------------------------


def map_evidence(
    body: str,
    clusters: Sequence[LogCluster],
    *,
    redact: Callable[[str], str] | None = redact_log_text,
    masks: SignatureMasks = (),
) -> dict[str, AnchorMatch]:
    """Every cluster the proposal's evidence quotes, with the strongest way it did.

    ``redact`` must be the redactor the proposal went through; ``None`` skips
    the redacted-sample comparison (for text that was never redacted). An
    empty dict means nothing the proposal quotes is a line of this window.
    ``masks`` must be the ones the clusters were built with.
    """
    return _map_evidence(body, clusters, redact, _Vocabulary(clusters, masks), masks)


def _map_evidence(
    body: str,
    clusters: Sequence[LogCluster],
    redact: Callable[[str], str] | None,
    vocabulary: _Vocabulary,
    masks: SignatureMasks,
) -> dict[str, AnchorMatch]:
    text = own_evidence(evidence_text(body or ""), _ids_of_lines(clusters, redact, masks), masks)
    return _map_text(text, clusters, redact, vocabulary, masks)


def sets_aside(body: str, line: str, clusters: Sequence[LogCluster] = (), masks: SignatureMasks = ()) -> bool:
    """Whether a proposal's evidence quotes ``line`` only where it sets lines aside. ``clusters`` are the lines
    embry0 has, whose own words set nothing aside."""
    template = normalize_line(line, masks)
    cluster = [LogCluster(signature_id(template), template, 1, [line])]
    vocabulary = _Vocabulary(cluster, masks)
    own, aside = (
        bool(_map_text(text, cluster, redact_log_text, vocabulary, masks))
        for text in _split_evidence(
            evidence_text(body or ""), _ids_of_lines([*cluster, *clusters], redact_log_text, masks), masks
        )
    )
    return aside and not own


def _map_text(
    text: str,
    clusters: Sequence[LogCluster],
    redact: Callable[[str], str] | None,
    vocabulary: _Vocabulary,
    masks: SignatureMasks,
) -> dict[str, AnchorMatch]:
    if not text.strip() or not clusters:
        return {}
    ids = {cluster.signature_id for cluster in clusters}
    found: dict[str, AnchorMatch] = {}

    def note(sig: str, how: AnchorMatch) -> None:
        if sig not in found or _STRENGTH[how] < _STRENGTH[found[sig]]:
            found[sig] = how

    for sig in _SIGNATURE_ID.findall(text):
        if sig in ids:
            note(sig, AnchorMatch.SIGNATURE_ID)

    by_id = _ids_of_lines(clusters, redact, masks)
    for candidate in quoted_lines(text):
        for sig in by_id.get(signature_id(normalize_line(candidate, masks)), ()):
            note(sig, AnchorMatch.LINE)
        line_words = words(candidate, masks)
        if len(line_words) < MIN_SHARED_WORDS:
            continue
        for sig in vocabulary.words:
            if vocabulary.quotes(sig, line_words):
                note(sig, AnchorMatch.SIMILARITY)
    return found


def _ids_of_lines(
    clusters: Sequence[LogCluster], redact: Callable[[str], str] | None, masks: SignatureMasks
) -> dict[str, list[str]]:
    """The clusters a line with an id is one of, in window order.

    A line with a cluster's id IS a line of that cluster. A redacted sample
    adds the id its redacted form gets, which is what a quote of a line
    carrying a UUID or a token turns into.
    """
    by_id = {cluster.signature_id: [cluster.signature_id] for cluster in clusters}
    if redact is not None:
        for cluster in clusters:
            for sample in cluster.samples:
                held = by_id.setdefault(signature_id(normalize_line(redact(sample), masks)), [])
                if cluster.signature_id not in held:
                    held.append(cluster.signature_id)
    return by_id


def map_named(
    line: str,
    clusters: Sequence[LogCluster],
    *,
    exact: bool,
    redact: Callable[[str], str] | None = redact_log_text,
    masks: SignatureMasks = (),
) -> LogCluster | None:
    """The cluster of the one line an analysis names, or None (#975).

    ``exact``: only a cluster it is a line of. Otherwise the cluster it is a
    shortened or reformatted copy of: one it quotes, with no word of its own
    but a last one cut short. A line with another word may be another line,
    which nothing here holds. More than one such cluster is none: the line
    does not say which.
    """
    by_signature = {cluster.signature_id: cluster for cluster in clusters}
    if exact:
        held = _ids_of_lines(clusters, redact, masks).get(signature_id(normalize_line(line, masks)))
        if held and held[0] == signature_id(normalize_line(line, masks)):
            return by_signature[held[0]]
        return by_signature[held[0]] if held and len(held) == 1 else None
    vocabulary, line_words = _Vocabulary(clusters, masks), words(line, masks)
    copied = [
        sig
        for sig in by_signature
        if vocabulary.quotes(sig, line_words) and _all_of(line, line_words, vocabulary.words[sig])
    ]
    return by_signature[copied[0]] if len(copied) == 1 else None


def _all_of(line: str, line_words: frozenset[str], template: frozenset[str]) -> bool:
    """Whether every word of ``line`` is the template's, its last one maybe only the start of one."""
    own = line_words - template
    if not own:
        return True
    [*_, last] = _WORD.findall(line) or [""]
    return own == {last.lower()} and any(word.startswith(last.lower()) for word in template)


def unknown_anchor() -> SignatureAnchor:
    """The finding's line is not known: a :attr:`SignatureSource.FALLBACK` with no signature."""
    return SignatureAnchor(None, None, 1, SignatureSource.FALLBACK, AnchorMatch.UNKNOWN)


def unverified_anchor(line: str, masks: SignatureMasks = ()) -> SignatureAnchor:
    """A named line embry0 has nowhere: :attr:`SignatureSource.NAMED`, on that line's own signature, so the same
    line named again is the same finding. A line of one word is too little to tell findings apart."""
    template = normalize_line(line, masks)
    if len(words(line, masks)) < 2:
        return unknown_anchor()
    return SignatureAnchor(signature_id(template), template, 1, SignatureSource.NAMED, AnchorMatch.UNVERIFIED)


def anchor_signature(
    title: str | None,
    body: str | None,
    clusters: Sequence[LogCluster],
    delta: WindowDelta | None,
    *,
    redact: Callable[[str], str] | None = redact_log_text,
    masks: SignatureMasks = (),
) -> SignatureAnchor | None:
    """The signature a proposal from this window is filed under.

    For a proposal that names no line (:func:`map_named` reads one that
    does). Of the clusters the proposal's evidence maps to and its title names
    (:func:`names_line`), the one sharing the most weighted words with the
    title, ties by #290's rule (loudest notable, else loudest). With none, the
    line is not known (:func:`unknown_anchor`). ``None`` when there is no
    delta to rank — clustering off, or no signature memory — which the caller
    already handles as the pre-#290 behaviour. ``masks`` must be the ones the
    clusters were built with, or a verbatim quote normalizes to another
    signature.
    """
    if delta is None or delta.primary is None:
        return None
    known = {change.signature_id for change in delta.changes}
    window = [cluster for cluster in clusters if cluster.signature_id in known]
    vocabulary = _Vocabulary(window, masks)
    mapped = _map_evidence(body or "", window, redact, vocabulary, masks)
    named = {c.signature_id for c in window if c.signature_id in mapped and names_line(title or "", c, masks)}
    if not named:
        return unknown_anchor()

    title_words = words(title or "", masks)
    # Rounded so two equal word sets can never differ by float noise.
    relevance = {sig: round(vocabulary.shared_weight(sig, title_words), 6) for sig in named}
    best = max(relevance.values())
    tied = tuple(c for c in delta.changes if c.signature_id in named and relevance[c.signature_id] == best)
    chosen = WindowDelta(changes=tied).primary
    if chosen is None:  # pragma: no cover - tied always holds the best-scoring one
        raise AssertionError("no mapped cluster survived the ranking")
    return SignatureAnchor(
        signature_id=chosen.signature_id,
        template=chosen.template,
        count=chosen.count,
        source=SignatureSource.EVIDENCE,
        match=mapped[chosen.signature_id],
        mapped=tuple(c.signature_id for c in delta.changes if c.signature_id in mapped),
    )
