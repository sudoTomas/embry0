"""The confirm-healed sweep (#312, SH-P5.4) — the impure half of `confirm`.

Reads the cases whose fix is running, asks `log_signatures` what their
signature has done since the deploy marker, records a verdict and comments on
the ticket — and sends a `not_healed` case back for another attempt (#451),
a ledger write that dispatches nothing. Nothing else: the plan calls this
stage "read-only apart from ticket comments", which is why it is the one
autonomy stage that ships without a shadow period.

Three properties worth keeping:

* **Idempotent.** Every write carries an ``event_key`` derived from the case,
  its deploy anchor and the verdict, so a sweep that runs twice over the same
  state writes once. The ledger drops a repeated ``event_key`` whole.
* **Re-runnable.** A verdict is not final. `record_deploy` deliberately resets
  a recorded verdict to ``pending`` when an earlier deploy turns up late
  (`anchor_replaced_after_verdict`), and this sweep will then judge it again
  against the corrected anchor. Nothing here assumes one shot.
* **Fail-open per case.** One unreadable case must not stop the sweep: the
  remaining cases are still judged and the failure is logged.

A ``not_healed`` verdict earns the case another fix attempt (#451): after
judging, the sweep reopens every ``not_healed`` case that has been reopened
fewer than ``MAX_NOT_HEALED_RETRIES`` times, sending it back to ``tracked``
(#658). The attempt is offered, not started: the case waits there for a
person to accept it again — which dispatches the new fix job — or to close
it. Not ``accepted``, which means a job should be starting and is watched
by a critical alert, and not an automatic dispatch: a verdict can be wrong
about which error it measured, and a retry is paid for. A verdict that
finds the budget spent says so in its evidence and on the ticket, and the
case stays ``verified`` for a person to decide.
"""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol

import structlog

from embry0.services.healing.confirm import (
    EPISODE,
    KEPT_FOR,
    MIN_JUDGEABLE_RATE_PER_HOUR,
    Judgement,
    Readiness,
    judge,
    plan_verification,
)
from embry0.services.healing.lifecycle import Stage, Verdict, signature_source_of
from embry0.services.log_signatures import (
    EarlierTemplate,
    FoldedPlaces,
    LearnedIds,
    LineToday,
    SignatureMasks,
    compile_masks,
    learned_folded,
    learned_matcher,
    learned_of,
    learned_tokens,
    line_today,
    read_line,
    rules_change_beyond_stored_pods,
    signature_id,
    with_learned,
)
from embry0.services.loop_schedule import seconds_until_next_run
from embry0.storage.repositories.log_signatures import MAX_STORED_SERVICES, SimilarAsk, silence_kept
from embry0.storage.repositories.watcher_runs import RecordedTime

logger = structlog.get_logger(__name__)

#: A not-healed verdict earns the case this many further fix attempts
#: (``reopen``) — the plan's "one retry, then human". Each one is offered to a
#: person, who accepts it to dispatch the fix (#658); past the budget the case
#: stays ``verified`` and the person decides what else to do. Counted from the
#: case's own history (its ``reopened`` events) rather than kept in memory, so
#: a restart does not reset it (#451).
MAX_NOT_HEALED_RETRIES = 1


def _evidence_minutes(evidence: dict[str, object], key: str) -> int:
    """Whole minutes in one of the evidence's seconds fields, which judge() writes as int."""
    seconds = evidence.get(key, 0)
    return int(seconds) // 60 if isinstance(seconds, int | float) else 0


class _Cases(Protocol):
    async def awaiting_verdict(self, *, repo: str | None = ..., limit: int = ...) -> list[dict[str, Any]]: ...

    async def not_healed_awaiting_retry(
        self, *, max_reopens: int, repo: str | None = ..., limit: int = ...
    ) -> list[dict[str, Any]]: ...


class _Signatures(Protocol):
    async def get(self, signature_id: str, *, repo: str | None = ...) -> Any: ...

    async def samples_of(self, signature_ids: Sequence[str], *, repo: str | None = ...) -> dict[str, list[str]]: ...

    async def similar_lines(
        self, asks: Sequence[SimilarAsk], *, repo: str | None = ..., ids_kept: int = ...
    ) -> dict[str, Any]: ...

    async def lines_like(
        self, *, templates: Sequence[str], heads: Sequence[str], since: datetime, repo: str | None = ...
    ) -> list[Any]: ...

    async def templates_of_shapes(
        self,
        shape_ids: Sequence[str],
        *,
        repo: str | None = ...,
        tokens: Sequence[tuple[str, str]] | None = ...,
        beside: Sequence[str] = ...,
    ) -> dict[str, str]: ...


@dataclass(frozen=True)
class PriorRate:
    """The rate a case's window is sized from, and what it was bounded by (#838).

    ``per_hour`` is None only for a case with no history at all, which waits
    the longest window. ``basis`` says which bound set it: ``episodes``,
    ``silence_before_fix``, ``longest_silence`` or ``one_episode``.
    ``line_rate_per_hour`` is the rate from lines alone, as it was before
    episodes were counted, for the evidence. ``longest_silence`` is the
    longest the line went unseen before the fix, where its rows know it.
    """

    per_hour: float | None
    basis: str | None
    episodes: int
    line_rate_per_hour: float | None
    longest_silence: timedelta | None = None


def _longest_silence(rows: Sequence[Any]) -> timedelta | None:
    """The longest the line went unseen before the fix: the longest silence each row keeps between two of its
    recordings, and between rows (a moved case's earlier ids and its live one). Every row's, an earlier id's
    included: a line moved this morning has shown its nights under its old id. None when no row keeps one: rows
    older than ``log_signatures.longest_silence``."""
    kept: list[timedelta] = [
        silence for each in rows if (silence := getattr(each, "longest_silence", None)) is not None
    ]
    if not kept:
        return None
    spans = sorted((each.first_seen_at, each.last_seen_at) for each in rows)
    reach = spans[0][1]
    for start, stop in spans[1:]:
        if start > reach:
            kept.append(start - reach)
        reach = max(reach, stop)
    return max(kept)


def _prior_rate(
    row: Any, earlier: list[Any], *, rekeyed: bool, deployed_at: datetime, beside: Sequence[Any] = ()
) -> PriorRate:
    """The rate the window is sized from: the line's episodes before the fix, over the time from the first of them
    to the deploy (#838).

    **Episodes, not lines.** A burst, a retry loop or a stack trace's lines
    arrive together, and say once that the fault happened, not how often.
    So the history counts at most one episode per tick that recorded the line
    (``ticks_seen``) and at most one per hour of its whole span
    (:data:`~embry0.services.healing.confirm.EPISODE`). The hour cap is over
    the span, not each burst: a burst read by ticks shorter than an hour, or
    by two ticks, can count as several episodes where it was one. The next
    bound is what keeps those from shortening the window.

    **Never faster than once per its longest silence** (#838): the longest
    the line went unseen between two recordings, kept by the store
    (``log_signatures.longest_silence``). A line that fires in business
    hours, in a nightly loop or in bursts hours apart has shown a silence that
    long without any fix, so its window is at least three times it. The store
    counts a silence only over time the stack's ticks read, and for 15 to 30
    days after it ended (:data:`~embry0.storage.repositories.log_signatures.SILENCE_PERIOD`).
    Rows older than that column fall back to the bounds without it.

    **The span ends at the deploy:** the silence before the fix is part of
    how often the line fires. And the rate is never faster than once per the
    silence that preceded the fix, so the window is at least three times that
    silence: a fix gets no credit for a silence the line had already shown
    without it. Where three times it is longer than the longest window, the
    case is too rare to judge.

    **One episode** says nothing about how often the line fires, so it gets at
    most the longest window's rate
    (:data:`~embry0.services.healing.confirm.MIN_JUDGEABLE_RATE_PER_HOUR`); if
    one episode over its span to the deploy is rarer still, it is too rare to
    judge. So is a moved case none of whose earlier ids has a row: its live
    row starts at the move, not at its line's first sighting.

    Every bound only lowers the rate. Each row records at least one line per
    tick, so episodes never outnumber lines, and the rate is never above the
    rate from lines; where that had no rate (one instant, or a moved case with
    no earlier row), the longest window, the new rate is at most that
    window's. A lower rate makes a silent case wait longer or read as too rare
    to judge, never healed sooner; a sighting since the deploy is decided
    before the rate is read (:func:`~embry0.services.healing.confirm.judge`).

    ``beside`` (#931): the line's rows under the other templates its stack's
    decisions gave it, which the case was never keyed on. They count for the
    longest silence only, their own and the gaps between them and the case's
    rows: a longer silence only lowers the rate. Their episodes and their
    last sighting are left out, so they never raise it. They count as long as
    the store keeps a silence that ended at the case's rows' first sighting
    (:func:`~embry0.storage.repositories.log_signatures.silence_kept`): a
    silence counts for 15 to 30 days after the sighting that ended it, and
    then the line is judged by the silences its own rows show since. The
    shape rule's row may hold other lines than the case's, which it folds
    with it (main's own view of them): a line a name keeps apart and first
    seen long after its frame's first lines then waits out that gap too, for
    15 to 30 days.
    """
    rows = [*earlier, *([row] if row is not None else [])]
    if not rows:
        return PriorRate(None, None, 0, None)
    first = min(each.first_seen_at for each in rows)
    last = max(each.last_seen_at for each in rows)
    lines = sum(int(each.occurrence_count) for each in rows)
    ticks = sum(max(int(each.ticks_seen), 1) for each in rows)
    episodes = min(ticks, int((last - first) / EPISODE) + 1) if last > first else 1
    span_hours = (max(deployed_at, last) - first).total_seconds() / 3600.0
    line_rate = lines / span_hours if last > first and span_hours > 0 and not (rekeyed and not earlier) else None
    if span_hours <= 0:
        return PriorRate(MIN_JUDGEABLE_RATE_PER_HOUR, "one_episode", episodes, line_rate)
    rate, basis = episodes / span_hours, "episodes"
    silence_hours = (deployed_at - last).total_seconds() / 3600.0
    if silence_hours > 0 and 1.0 / silence_hours < rate:
        rate, basis = 1.0 / silence_hours, "silence_before_fix"
    longest = _longest_silence(rows)
    if beside and silence_kept(min(each.first_seen_at for each in rows), max(each.last_seen_at for each in rows)):
        moved = _longest_silence([*rows, *beside])
        if moved is not None and (longest is None or moved > longest):
            longest = moved
    longest_hours = longest.total_seconds() / 3600.0 if longest is not None else 0.0
    if longest_hours > 0 and 1.0 / longest_hours < rate:
        rate, basis = 1.0 / longest_hours, "longest_silence"
    if (episodes <= 1 or (rekeyed and not earlier)) and rate > MIN_JUDGEABLE_RATE_PER_HOUR:
        rate, basis = MIN_JUDGEABLE_RATE_PER_HOUR, "one_episode"
    return PriorRate(rate, basis, episodes, line_rate, longest)


#: Held lines a verdict names by id; the rest are counted (``held_lines``).
_HELD_IDS_KEPT = 50

#: ``(repo=, since=, until=) -> spans``: the time a stack's watcher wrote to the signature memory (#841).
#: ``WatcherRunsRepository.recorded_spans``. A reader that answers a plain sequence of spans knows only whole windows.
RecordedSpans = Callable[..., Awaitable[RecordedTime | Sequence[tuple[datetime, datetime]]]]


def recorded_within(spans: Sequence[tuple[datetime, datetime]], since: datetime, until: datetime) -> timedelta:
    """How much of ``since`` to ``until`` the spans cover, each span counted once however they overlap."""
    total = timedelta(0)
    reached = since
    for start, stop in sorted(spans):
        start, stop = max(start, reached), min(stop, until)
        if stop > start:
            total += stop - start
            reached = stop
    return total


def _merged(spans: Sequence[tuple[datetime, datetime]]) -> list[tuple[datetime, datetime]]:
    merged: list[tuple[datetime, datetime]] = []
    for start, stop in sorted(spans):
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], stop))
        else:
            merged.append((start, stop))
    return merged


def _intersected(
    left: Sequence[tuple[datetime, datetime]], right: Sequence[tuple[datetime, datetime]]
) -> list[tuple[datetime, datetime]]:
    """The time in both, in one pass over the two merged lists."""
    a, b = _merged(left), _merged(right)
    both: list[tuple[datetime, datetime]] = []
    i = j = 0
    while i < len(a) and j < len(b):
        start, stop = max(a[i][0], b[j][0]), min(a[i][1], b[j][1])
        if stop > start:
            both.append((start, stop))
        if a[i][1] < b[j][1]:
            i += 1
        else:
            j += 1
    return both


def case_services(rows: Sequence[Any]) -> list[str] | None:
    """The services a case's lines came from: every one its signature rows name (its own and each it had before a
    re-key). None when that is not known: no row names one, or a row's list is full, so it may have dropped some."""
    services: set[str] = set()
    for row in rows:
        named = list(getattr(row, "services", None) or ())
        if len(named) >= MAX_STORED_SERVICES:
            return None
        services.update(str(service) for service in named)
    return sorted(services) or None


def observed_spans(recorded: RecordedTime, services: Sequence[str] | None) -> list[tuple[datetime, datetime]]:
    """The time a case's silence counts over (#841): every window whose lines were recorded and, when the services
    its lines came from are known, the time of windows with no matching line in which every one of them was seen
    logging. Another service's logging says nothing about a dead one's silence, so a case whose services are not
    known counts recorded windows only."""
    spans = list(recorded.windows)
    if services:
        live: list[tuple[datetime, datetime]] | None = None
        for service in services:
            own = _merged(recorded.live.get(service, ()))
            live = own if live is None else _intersected(live, own)
        spans += live or []
    return spans


def _quiet_sightings_of(
    sightings: Sequence[Any],
    templates: Sequence[str],
    masks: SignatureMasks,
    *,
    known: set[str],
    plain: Collection[str] = (),
) -> list[Any]:
    """The quiet windows' sightings that are a case's: under one of its ids, or a line one of its templates fits
    under today's rules (the memory's own lines are matched the same way, ``_StackLines.held``). Whether one came
    after the deploy is the caller's to read, as for the memory's rows."""
    fits = [EarlierTemplate.of(template, masks, stored_pods=template not in plain) for template in templates]
    return [each for each in sightings if each.signature_id in known or any(fit.holds(each.template) for fit in fits)]


def _anchor(case: dict[str, Any]) -> datetime | None:
    """The deploy a case is judged from.

    deploy_marker_at is when the deploy was OBSERVED; deployed_at is when the
    ledger recorded it. The marker is the truer anchor (it is the deploy
    host's own timestamp), so prefer it and fall back.
    """
    anchor: datetime | None = case.get("deploy_marker_at") or case.get("deployed_at")
    return anchor


def _templates_of(case: dict[str, Any], today: LineToday | None = None) -> list[str]:
    """Every log template a watcher case was keyed on: its stored one, then each it had before a move, then each its
    line has today when today's rules make it otherwise (#835).

    Nothing for another origin's case: its ``signature`` is not a log
    template (an alert's is its rule's expression).
    """
    stored = case.get("signature")
    if case.get("origin") != "watcher" or not stored:
        return []
    moved = today.templates if today is not None and today.moved else ()
    return list(
        dict.fromkeys([str(stored), *(str(each) for each in case.get("rekeyed_signatures") or () if each), *moved])
    )


def _plain(case: dict[str, Any], today: LineToday | None) -> set[str]:
    """The case's stored template when its raw samples read as it: read as main reads it, with no stored-pod step."""
    stored = str(case.get("signature") or "")
    return {stored} if today is not None and today.reads_as(stored) else set()


def _main_shapes(
    case: dict[str, Any],
    samples: dict[str, list[str]],
    templates: Sequence[str],
    earlier_ids: Sequence[str],
    masks: SignatureMasks,
) -> tuple[list[str], list[str]]:
    """What a case asks for of the templates main would have filed its lines under (#832), where its stack decided a
    place of its frame a name: the ids of the shape-rule templates of its raw samples and its templates, and its
    signature ids, every such template of whose lines the store kept (:class:`SimilarAsk`). Nothing otherwise.

    A name keeps its token whole, so another value of it (an instance id
    that changed at the deploy, a twin name) is another template, held by
    none of the case's, similar to it by its outline only when the token
    holds a digit, and on a long line cut elsewhere. Main masks the value
    and files that line under the case's own template. So a line since the
    deploy that main would have filed under a template one of the case's
    lines had is read as a similar line, whatever its characters, and twins
    main keeps apart stay apart. Its samples and templates alone would not
    do: in a frame with a place decided an id, its row's two samples name
    two of the many templates main kept apart, and its template one main
    never makes; they are what a row written before the store kept its
    templates has. A variable decision alone only folds lines main keeps
    apart, so every line main files under a case is then on its own
    template: nothing to ask."""
    learned = learned_of(masks)
    if learned is None:
        return [], []
    readings = [
        read_line(line, masks)
        for line in [*(line for sid in _ids_of(case) for line in samples.get(sid, [])), *templates]
    ]
    if not any(learned.names_in(reading.frame) for reading in readings):
        return [], []
    shapes = list(dict.fromkeys(signature_id(reading.shape) for reading in readings))
    return shapes, list(dict.fromkeys([*_ids_of(case), *earlier_ids]))


def _ids_of(case: dict[str, Any]) -> list[str]:
    """Every signature id a case has had: its own, then each it was moved from, each once."""
    ids = [case.get("signature_id"), *(case.get("rekeyed_from") or ())]
    return list(dict.fromkeys(str(each) for each in ids if each))


def _settled(case: dict[str, Any], masks: SignatureMasks) -> bool:
    """Whether a watcher case's signature id is still the one today's rules, the stack's masks among them, give its
    line."""
    stored = case.get("signature")
    if case.get("origin") != "watcher" or not stored:
        return True
    return EarlierTemplate.read(str(stored), masks) is None


def _unsettled_by(case: dict[str, Any], masks: SignatureMasks, today: LineToday | None, has_row: bool) -> list[str]:
    """Why a case's signature id may no longer be its line's, so that its silence says nothing (#835): today's rules
    change its stored template (``rules``), its raw line reads otherwise today (``line_today``), the watcher moved it
    to the line its raw samples give (``moved_on_line_today``: for a mask removed or narrowed, one record's line), or
    none of its ids was ever recorded (``no_row``). Empty when it is settled.

    A stored template that reads otherwise again only by the stored pod step is not held against a case whose raw
    samples still read as it (:meth:`LineToday.reads_as`): its line's id is as it was (#833, a ``<hex>`` or ``<n>``
    before a vowel-less word that was no pod). A template today's rules change otherwise (a cut inside an id they
    leave as it is, a stack mask) is ``rules`` as before #833, whatever the samples say. Such a case's lines are read
    as main reads them (:func:`_plain`), so a pod line of another host is a similar line, not a sighting."""
    stored = str(case.get("signature") or "")
    kept = today is not None and today.reads_as(stored) and not rules_change_beyond_stored_pods(stored, masks)
    return [
        reason
        for reason, applies in (
            ("rules", not _settled(case, masks) and not kept),
            ("line_today", today is not None and today.moved),
            ("moved_on_line_today", bool(case.get("moved_on_line_today"))),
            ("no_row", not has_row),
        )
        if applies
    ]


@dataclass(frozen=True)
class _LearnedAsk:
    """A case's line as the sweep looks for its rows under its stack's other decisions (#931): its raw samples and
    templates, their shape-rule templates' ids, the tokens a row must hold (None: any), and the places at which the
    row it is keyed on holds every value (:func:`~embry0.services.log_signatures.learned_folded`)."""

    texts: list[str]
    shapes: list[str]
    tokens: list[tuple[str, str]] | None
    folded: FoldedPlaces = field(default_factory=FoldedPlaces)


@dataclass(frozen=True)
class _StackLines:
    """One repository's share of a sweep, read once for all its cases: the stack's own masks, the raw samples of
    every signature id its watcher cases have had (#835), and every line logged since the earliest deploy among
    them that one of their templates, or of their lines today, may fit (:meth:`held` decides)."""

    masks: SignatureMasks
    lines: list[Any]
    samples: dict[str, list[str]]
    #: #931: every decision the stack made of its correlation-id tokens, by frame and place, applied now or not.
    decided: Mapping[str, Mapping[int, str]] = field(default_factory=dict)
    #: #833: by case id, how many lines differ from one of its templates only in id-like tokens since its deploy,
    #: other than the ids it reads, and the first of their ids (``LogSignaturesRepository.similar_lines``).
    similar: dict[str, Any] = field(default_factory=dict)
    #: Each case's :meth:`line_today`, by its id: read once a sweep.
    read: dict[str, tuple[LineToday | None, bool]] = field(default_factory=dict, compare=False, repr=False)

    def line_today(self, case: dict[str, Any]) -> tuple[LineToday | None, bool]:
        """The case's line under today's rules, read from its raw samples, and whether any of its ids has a row.

        None when none of its rows keeps a sample: it is then judged on its
        stored template alone, as before. No row at all means its line was
        never recorded, so its silence says nothing.
        """
        key = str(case.get("id"))
        if key not in self.read:
            kept = [self.samples[each] for each in _ids_of(case) if each in self.samples]
            today = line_today(str(case.get("signature") or ""), [line for each in kept for line in each], self.masks)
            self.read[key] = (today, bool(kept))
        return self.read[key]

    def learned_ask(self, case: dict[str, Any]) -> _LearnedAsk | None:
        """How a case's line's rows under its stack's other decisions are found (#931): by the shape-rule templates of
        its raw samples and its templates, keeping only the rows that hold its decided tokens whole or as
        ``<name>-<id>`` (:func:`learned_tokens`). None when the stack decided nothing, as it never moved a line.

        A line a decision moved has a row under each template it had, and a
        case opened after the move is keyed on the new one only: unlike a case
        moved while open, it has no ``rekeyed_from``. Its own row starts at the
        move, so its history alone may be shorter than its line's cycle (#870),
        and the silence between its old row and its new one is in neither.
        Every row written under a decided template keeps its lines' shape-rule
        template beside it (``signature_shapes``), so the line's rows under
        any decision are found by an index, however many decisions its frame
        has."""
        if not self.decided:
            return None
        today = self.line_today(case)[0]
        templates = _templates_of(case, today)
        texts = [*(line for each in _ids_of(case) for line in self.samples.get(each, ())), *templates]
        shapes = list(dict.fromkeys(signature_id(read_line(text, self.masks).shape) for text in texts))
        # The row the case is keyed on defines its line (its stored template, not one it had before a move): where
        # that row holds every value, its samples may be another value's line.
        folded = learned_folded(_templates_of(case)[:1])
        return _LearnedAsk(texts, shapes, learned_tokens(texts, self.masks, self.decided, folded), folded)

    def learned_ids_of(
        self, case: dict[str, Any], ask: _LearnedAsk, found: Mapping[str, str]
    ) -> tuple[list[str], list[str]]:
        """Of the rows ``found`` by its line's shapes (id to template), none of the case's own: those whose template one
        of its raw samples or templates may have had under its stack's decisions (:func:`learned_matcher`), and those
        it may have had only with another value at a place the row it is keyed on folds (``ask.folded``). Twins a name
        keeps apart share a shape but not a template: they are not read as each other's.

        The second hold its line's history, since the case's samples may be another value's line, but a line in them
        may be another value's too: their silences count, and a line since the deploy is a similar line (#833)."""
        own = set(_ids_of(case))
        plain = [learned_matcher(text, self.masks, self.decided) for text in ask.texts]
        folding = (
            [learned_matcher(text, self.masks, self.decided, ask.folded) for text in ask.texts] if ask.folded else []
        )
        lines: list[str] = []
        history: list[str] = []
        for sid, template in found.items():
            if sid in own:
                continue
            if any(match(template) for match in plain):
                lines.append(sid)
            elif any(match(template) for match in folding):
                history.append(sid)
        return lines, history

    def reads(self, case: dict[str, Any], since: datetime) -> tuple[list[str], list[str], list[Any]]:
        """What the sweep reads of a case: its templates (its stored one, each it had before a move, its line today),
        the ids it had before a move, and the lines its templates fit under other ids logged at or after ``since``."""
        today = self.line_today(case)[0]
        templates = _templates_of(case, today)
        signature_id = case.get("signature_id")
        earlier_ids = list(
            dict.fromkeys(str(sid) for sid in case.get("rekeyed_from") or () if sid and sid != signature_id)
        )
        return (
            templates,
            earlier_ids,
            self.held(templates, since, known={str(signature_id), *earlier_ids}, plain=_plain(case, today)),
        )

    def held(
        self, templates: Sequence[str], since: datetime, *, known: set[str], plain: Collection[str] = ()
    ) -> list[Any]:
        """The lines logged at or after ``since`` that one of ``templates`` fits under today's rules, other than
        ``known`` ids."""
        earlier = [
            EarlierTemplate.of(template, self.masks, stored_pods=template not in plain) for template in templates
        ]
        return [
            line
            for line in self.lines
            if line.last_seen_at >= since
            and line.signature_id not in known
            and any(each.holds(line.template) for each in earlier)
        ]


class ConfirmHealedSweep:
    """Judge every case whose fix has shipped."""

    def __init__(
        self,
        *,
        cases_repo: _Cases,
        cases_service: Any,
        signatures_repo: _Signatures,
        config: Any,
        commenter: Any = None,
        case_commenter: Callable[[dict[str, Any], str], Awaitable[None]] | None = None,
        metrics: Any = None,
        clock: Callable[[], datetime] | None = None,
        signature_masks: Callable[[str], Awaitable[Any]] | None = None,
        recorded_spans: RecordedSpans | None = None,
        learned_ids: Callable[[str], Awaitable[Any]] | None = None,
        decided_ids: Callable[[str], Awaitable[Any]] | None = None,
    ) -> None:
        self._repo = cases_repo
        self._cases = cases_service
        self._signatures = signatures_repo
        self._config = config
        self._commenter = commenter
        self._case_commenter = case_commenter
        self._metrics = metrics
        # ``(repo) -> masks``: a stack's own signature masks as its row holds them now, None when it has no row
        # (#172). The watcher made the lines' templates with them, so a case's template is matched to them with
        # them too; without a reader (a test) there are none.
        self._signature_masks = signature_masks
        # #841: ``(repo=, since=, until=) -> spans``, the time each stack's watcher wrote to the signature memory
        # (``WatcherRunsRepository.recorded_spans``). A case's silence counts only over that time: the memory runs
        # behind the clock by up to a tick, and has gaps. Without a reader (a test) all the time since the deploy
        # counts, as before.
        self._recorded_spans = recorded_spans
        # #832: ``(repo) -> decisions``, what a stack learned of its correlation-id tokens when it applies them (None
        # when it does not). Its watcher makes the lines' templates with them, so a case's templates are read with
        # them too; without a reader (a test) there are none.
        self._learned_ids = learned_ids
        # #931: ``(repo) -> decisions``, every decision a stack made of its correlation-id tokens, whether it applies
        # them now or not. A case opened on a line its decisions moved has had other ids, whose rows hold the line's
        # history before the move (:meth:`_StackLines.learned_ids_of`); without a reader (a test) it has none.
        self._decided_ids = decided_ids
        # When a case is judged: the wall clock, or a test's fixed instant, so
        # a window is measured from the same now the test's times are.
        self._clock = clock or (lambda: datetime.now(UTC))

    @property
    def enabled(self) -> bool:
        """On unless explicitly turned off.

        The inverse of every other stage's default, and deliberately: this one
        only reads and comments, and the plan says to build it early and leave
        it on. A stage that cannot act wrongly does not need a shadow period.
        """
        return bool(getattr(self._config, "confirm_healed_enabled", True))

    @property
    def interval_seconds(self) -> float:
        return float(getattr(self._config, "confirm_healed_interval_seconds", 1800))

    async def run_once(self) -> dict[str, int]:
        """One pass. Returns a tally by outcome, for the log line and tests."""
        tally = {
            "checked": 0,
            "healed": 0,
            "not_healed": 0,
            "inconclusive": 0,
            "too_early": 0,
            "failed": 0,
            "reopened": 0,
        }
        # #890: sweep all stacks' cases rather than filtering by legacy single-repo WATCHER_REPO.
        try:
            cases = await self._repo.awaiting_verdict(repo=None)
        except Exception:
            logger.warning("confirm_healed_cases_unreadable", exc_info=True)
            return tally

        stacks = await self._read_stack_lines(cases)
        recorded = await self._read_recorded(cases)
        for case in cases:
            tally["checked"] += 1
            try:
                outcome = await self._judge_case(case, stacks, recorded)
            except Exception:
                # One bad case must not cost the rest of the sweep its pass.
                logger.warning("confirm_healed_case_failed", case_id=case.get("id"), exc_info=True)
                tally["failed"] += 1
                continue
            tally[outcome] = tally.get(outcome, 0) + 1

        tally["reopened"] = await self._reopen_not_healed(None)
        logger.info("confirm_healed_sweep", **tally)
        return tally

    async def _reopen_not_healed(self, repo: str | None) -> int:
        """Send every ``not_healed`` case with retries left back to ``tracked``,
        where it waits for a person to accept the retry (#658).

        A separate pass, not a step of ``_judge_case``: it also picks up a
        case whose verdict was recorded before this existed, or by a pass
        that stopped between the verdict and the reopen.
        """
        try:
            cases = await self._repo.not_healed_awaiting_retry(max_reopens=MAX_NOT_HEALED_RETRIES, repo=repo)
        except Exception:
            logger.warning("confirm_healed_retry_cases_unreadable", exc_info=True)
            return 0
        reopened = 0
        for case in cases:
            case_id = str(case["id"])
            attempt = int(case.get("reopens") or 0) + 1
            anchor = case.get("deploy_marker_at") or case.get("deployed_at")
            reason = (
                f"not_healed after the deploy of {case.get('deploy_sha') or 'an unknown sha'}:"
                f" retry {attempt} of {MAX_NOT_HEALED_RETRIES}"
            )
            try:
                result = await self._cases.reopen(
                    case_id,
                    reason=reason,
                    # One reopen per failed attempt: the anchor names the attempt.
                    event_key=f"confirm-reopen:{case_id}:{anchor.isoformat() if anchor else 'none'}",
                )
            except Exception:
                logger.warning("confirm_healed_reopen_failed", case_id=case_id, exc_info=True)
                continue
            if str((result or {}).get("stage")) != Stage.TRACKED:
                continue
            reopened += 1
            logger.info("confirm_healed_reopened", case_id=case_id, attempt=attempt, limit=MAX_NOT_HEALED_RETRIES)
            await self._post(
                case,
                f"**🔁 Back for a decision** — retry {attempt} of {MAX_NOT_HEALED_RETRIES}."
                f" The fix deployed in {case.get('deploy_sha') or 'unknown sha'} did not stop the error."
                " Nothing has been dispatched: accept the case again to start a new fix attempt, or close it.\n\n"
                f"<sub>embry0 confirm-healed (#451) · case `{case_id}`</sub>",
            )
        return reopened

    async def _read_stack_lines(self, cases: list[dict[str, Any]]) -> dict[str, _StackLines | None]:
        """Each repository's masks and lines for this sweep, read once whatever the number of its cases.

        Only for watcher cases with a deploy to judge from, and only the lines
        one of their templates may fit (``lines_like``): ids, times and counts,
        never samples. Their own rows' samples are read once too, cut to what
        a template reads of a line, so that each case's line under today's
        rules is known (#835) and the lines it gives are read as well. A
        repository whose masks, samples or lines cannot be read maps to None,
        and its watcher cases wait for the next sweep: matched without its
        masks, or against no lines, a case whose lines fire would read as
        silent.
        """
        waiting: dict[str, list[dict[str, Any]]] = {}
        for case in cases:
            if _templates_of(case) and _anchor(case) is not None:
                waiting.setdefault(str(case.get("repo") or ""), []).append(case)
        stacks: dict[str, _StackLines | None] = {}
        for repo, of_repo in waiting.items():
            try:
                masks = await self._read_masks(repo)
                # A stack that applies its decisions applies every one it made (``_stack_learned_ids``): read once.
                applied = learned_of(masks)
                if applied is not None:
                    decided: Mapping[str, Mapping[int, str]] = applied.decisions
                else:
                    decided = (await self._decided_ids(repo) or {}) if self._decided_ids is not None else {}
                samples = await self._signatures.samples_of(
                    [each for case in of_repo for each in _ids_of(case)], repo=repo or None
                )
                partial = _StackLines(masks, [], samples)
                templates = [
                    EarlierTemplate.of(template, masks)
                    for case in of_repo
                    for template in _templates_of(case, partial.line_today(case)[0])
                ]
                lines = await self._signatures.lines_like(
                    templates=[each.again for each in templates],
                    heads=[head for each in templates if (head := each.long_head) is not None],
                    since=min(anchor for case in of_repo if (anchor := _anchor(case)) is not None),
                    repo=repo or None,
                )
                read = _StackLines(masks, list(lines), samples, read=partial.read)
                asks = []
                for case in of_repo:
                    deployed_at = _anchor(case)
                    assert deployed_at is not None  # waiting holds only cases with one
                    templates_of, earlier_ids, competing = read.reads(case, deployed_at)
                    plain = _plain(case, read.line_today(case)[0])
                    shapes, shapes_of = _main_shapes(case, samples, templates_of, earlier_ids, masks)
                    asks.append(
                        SimilarAsk(
                            key=str(case["id"]),
                            templates=[
                                EarlierTemplate.of(each, masks, stored_pods=each not in plain).again
                                for each in templates_of
                            ],
                            since=deployed_at,
                            known=[
                                str(case.get("signature_id")),
                                *earlier_ids,
                                *(each.signature_id for each in competing),
                            ],
                            shapes=shapes,
                            shapes_of=shapes_of,
                        )
                    )
                similar = await self._signatures.similar_lines(asks, repo=repo or None, ids_kept=_HELD_IDS_KEPT)
            except Exception:
                logger.warning("confirm_healed_lines_unreadable", repo=repo or None, exc_info=True)
                stacks[repo] = None
                continue
            stacks[repo] = _StackLines(masks, list(lines), samples, dict(decided), dict(similar), partial.read)
        return stacks

    async def _read_recorded(self, cases: list[dict[str, Any]]) -> dict[str, RecordedTime | None]:
        """Each stack's recorded time since the earliest deploy among its cases that carry a signature id, read once.

        A stack whose recorded time cannot be read maps to None, and its cases
        wait for the next sweep: read as all observed, a case whose window the
        watcher has not recorded would be judged on time nobody looked at.
        Empty when there is no reader.
        """
        if self._recorded_spans is None:
            return {}
        since: dict[str, datetime] = {}
        for case in cases:
            anchor = _anchor(case)
            if case.get("signature_id") and anchor is not None:
                repo = str(case.get("repo") or "")
                since[repo] = min(anchor, since.get(repo, anchor))
        now = self._clock()
        found: dict[str, RecordedTime | None] = {}
        for repo, earliest in since.items():
            try:
                # Nothing older than KEPT_FOR is kept, or counted: a case deployed before it counts none.
                read = await self._recorded_spans(repo=repo, since=max(earliest, now - KEPT_FOR), until=now)
                found[repo] = read if isinstance(read, RecordedTime) else RecordedTime(read)
            except Exception:
                logger.warning("confirm_healed_recorded_time_unreadable", repo=repo or None, exc_info=True)
                found[repo] = None
        return found

    async def _read_masks(self, repo: str) -> SignatureMasks:
        """The stack's own signature masks (#172), compiled, as the watcher reads them: none when it has no row.

        A stored set that does not compile is none, with a warning, as it is
        for the watcher (``watcher._compiled_masks``). One that cannot be read
        raises: the caller waits rather than match without them.
        """
        masks: SignatureMasks = ()
        if self._signature_masks is not None:
            stored = await self._signature_masks(repo)
            try:
                masks = compile_masks(stored or ())
            except Exception:  # noqa: BLE001 - the watcher clusters with none too
                logger.warning("confirm_healed_signature_masks_unusable", repo=repo or None, exc_info=True)
        if self._learned_ids is not None:
            decisions = await self._learned_ids(repo)
            if decisions is not None:
                masks = with_learned(masks, LearnedIds(decisions))
        return masks

    async def _judge_case(
        self,
        case: dict[str, Any],
        stacks: dict[str, _StackLines | None],
        recorded: dict[str, RecordedTime | None] | None = None,
    ) -> str:
        case_id = str(case["id"])
        deployed_at = _anchor(case)
        if deployed_at is None:
            return "too_early"
        now = self._clock()
        observed: timedelta | None = None
        recorded_time: RecordedTime | None = None
        if self._recorded_spans is not None and case.get("signature_id"):
            recorded_time = (recorded or {}).get(str(case.get("repo") or ""))
            if recorded_time is None:
                # Its stack's recorded time could not be read this sweep (logged once for the stack).
                return "too_early"

        signature_id = case.get("signature_id")
        repo = case.get("repo")
        stack = stacks.get(str(repo or "")) if _templates_of(case) else None
        if _templates_of(case) and stack is None:
            # Its masks or lines could not be read this sweep (logged once for the repository).
            return "too_early"
        # #835: its own line under today's rules, from its raw samples. A rule that masks less than when the case was
        # opened (a stack's mask removed, renamed or narrowed) leaves the stored template as it is, so only the raw
        # line shows that its id may not be its line's any more.
        today, has_row = stack.line_today(case) if stack is not None else (None, True)
        templates = _templates_of(case, today)
        earlier_ids = list(
            dict.fromkeys(str(sid) for sid in case.get("rekeyed_from") or () if sid and sid != signature_id)
        )
        # #931: the ids its line had under its stack's other decisions, which a case opened after a move was never keyed
        # on: their sightings count, and the silences they show set the longest silence with its own. Those it had only
        # with another value at a place its row folds hold its history, but their lines may be another value's: their
        # silences count, and their lines since the deploy are similar lines.
        learned_ids: list[str] = []
        folded_rows: list[Any] = []
        fold_seen: list[Any] = []
        ask = None
        try:
            row = await self._signatures.get(str(signature_id), repo=repo) if signature_id else None
            earlier = [
                found for sid in earlier_ids if (found := await self._signatures.get(sid, repo=repo)) is not None
            ]
            ask = stack.learned_ask(case) if stack is not None else None
            if stack is not None and ask is not None and ask.shapes:
                found_shapes = await self._signatures.templates_of_shapes(
                    ask.shapes, repo=repo, tokens=ask.tokens, beside=_ids_of(case)
                )
                learned_ids, history_ids = stack.learned_ids_of(case, ask, found_shapes)
                # Only a row quiet since the deploy: one seen since holds a similar line (#833), so the case is not
                # read healed whatever its history, and the silence its row keeps may have ended after the fix.
                history_rows = [
                    found for sid in history_ids if (found := await self._signatures.get(sid, repo=repo)) is not None
                ]
                folded_rows = [each for each in history_rows if each.last_seen_at <= deployed_at]
                # A line since the deploy in one is a similar line by construction, not only where #833 finds it.
                fold_seen = [each for each in history_rows if each.last_seen_at > deployed_at]
            moved = [found for sid in learned_ids if (found := await self._signatures.get(sid, repo=repo)) is not None]
        except Exception:
            # Unreadable is not the same as absent: the counter may be back
            # next pass, so wait rather than record a verdict on nothing.
            logger.warning("confirm_healed_signature_unreadable", case_id=case_id, exc_info=True)
            return "too_early"
        if recorded_time is not None:
            services = case_services([each for each in (row, *earlier) if each is not None])
            observed = recorded_within(observed_spans(recorded_time, services), deployed_at, now)
            if now - deployed_at > KEPT_FOR:
                # Past the time quiet windows' sightings are kept, one of the case's could be gone: no time counts.
                observed = timedelta(0)
            unrecorded = recorded_time.unrecorded_until
            if unrecorded is not None and unrecorded > deployed_at:
                # A tick since the deploy fetched lines it could not keep: the case's may be among them, unseen.
                observed = timedelta(0)
        # Lines its templates fit (the one it has, and each it had before a move), under ids it was never moved to:
        # a case whose template fits two lines stays where it is, and a move to the wrong one of them must not
        # leave the other's sightings unread.
        competing = stack.reads(case, deployed_at)[2] if stack is not None else []
        # #833: lines that differ from one of its templates only in id-like tokens, seen since the deploy: a pod or
        # an id the rules let through, renamed. Not a sighting of its line, but its silence is then not sure. Read
        # with the stack's lines, for this case's deploy, leaving out the ids it reads.
        similar = stack.similar.get(case_id) if stack is not None else None

        # #841: a quiet window's lines are never written to the memory; the sightings its ticks kept, under the
        # case's ids or a line one of its templates fits, count as the memory's would.
        quiet = (
            _quiet_sightings_of(
                recorded_time.sightings,
                templates,
                stack.masks if stack is not None else (),
                known={str(signature_id), *earlier_ids, *learned_ids},
                plain=_plain(case, today),
            )
            if recorded_time is not None
            else []
        )
        # #931: a quiet tick's sightings since the deploy under its line's other templates are never written to a row,
        # so the shape read does not find them: one its line's matchers read is a similar line, never weighed away.
        if recorded_time is not None and stack is not None and ask is not None:
            known_ids = {str(signature_id), *earlier_ids, *learned_ids}
            late = {
                each.signature_id: each.template
                for each in recorded_time.sightings
                if each.last_seen_at > deployed_at and each.signature_id not in known_ids
            }
            if late:
                quiet_lines, quiet_history = stack.learned_ids_of(case, ask, late)
                read = {*quiet_lines, *quiet_history}
                fold_seen = [*fold_seen, *(each for each in recorded_time.sightings if each.signature_id in read)]

        # Any sighting since the deploy, under the case's id, an id it had before a re-key or under another of its
        # stack's decisions, or a line one of its templates fits, is not healed: whatever the rate, a sighting is
        # never weighed away.
        everything = [each for each in (row, *earlier, *moved, *competing, *quiet) if each is not None]
        seen = [each for each in everything if each.last_seen_at > deployed_at]
        last_seen = max((each.last_seen_at for each in everything), default=None)
        prior = _prior_rate(
            row, earlier, rekeyed=bool(earlier_ids), deployed_at=deployed_at, beside=[*moved, *folded_rows]
        )
        prior_rate = prior.per_hour
        unsettled_by = _unsettled_by(case, stack.masks if stack is not None else (), today, has_row)
        settled = not unsettled_by
        plan = plan_verification(
            deployed_at=deployed_at,
            now=now,
            prior_rate_per_hour=prior_rate,
            observed=observed,
        )
        # A case with no signature can never be counted, so waiting out a
        # seven-day window would only delay the same answer. Say so now.
        if plan.readiness is Readiness.TOO_EARLY and signature_id and not seen:
            logger.debug("confirm_healed_too_early", case_id=case_id, reason=plan.reason)
            return "too_early"

        judgement = judge(
            signature_id=str(signature_id) if signature_id else None,
            repo=str(repo or ""),
            seen_since_deploy=bool(seen),
            occurrences_after_at_least=max((int(each.last_window_count or 0) for each in seen), default=0),
            prior_rate_per_hour=prior_rate,
            plan=plan,
            last_seen_at=last_seen,
            deployed_at=deployed_at,
            signature_source=signature_source_of(case),
            settled=settled,
            similar_since_deploy=bool(similar and similar.lines) or bool(fold_seen),
        )

        # Keyed on the deploy anchor and the verdict, so a second sweep over
        # unchanged state writes nothing, while a re-judgement after the anchor
        # was replaced is a genuinely new event.
        event_key = f"confirm:{case_id}:{deployed_at.isoformat()}:{judgement.verdict.value}"
        evidence = dict(judgement.evidence)
        if unsettled_by:
            # Why its id may no longer be its line's (#835, _unsettled_by).
            evidence["unsettled_by"] = unsettled_by
        # How the rate was reached (#838): the episodes it counted, the bound that set it, and the rate from lines
        # alone for reference.
        evidence["episodes"] = prior.episodes
        evidence["rate_basis"] = prior.basis
        evidence["longest_silence_s"] = (
            int(prior.longest_silence.total_seconds()) if prior.longest_silence is not None else None
        )
        evidence["line_rate_per_hour"] = round(prior.line_rate_per_hour, 4) if prior.line_rate_per_hour else None
        if earlier_ids:
            # The ids the case had before a rule change moved it: their sightings count, and their history sizes
            # the window with the live id's.
            evidence["earlier_signature_ids"] = earlier_ids
        if moved:
            # The ids its line had under its stack's other decisions, with a row (#931): their sightings count, and
            # their silences set the longest one with its own.
            evidence["learned_signature_ids"] = [each.signature_id for each in moved]
        if folded_rows:
            # Its line's rows only with another value where its row folds (#931): their silences count, not their lines.
            evidence["learned_history_signature_ids"] = [each.signature_id for each in folded_rows]
        if fold_seen:
            # Rows only its fold reads, seen since the deploy (#931): a similar line, whatever #833 finds.
            evidence["learned_similar_signature_ids"] = [each.signature_id for each in fold_seen]
        if similar and similar.lines:
            # Lines like its own, seen since the deploy (#833): the first of them and how many.
            evidence["similar_signature_ids"] = list(similar.signature_ids[:_HELD_IDS_KEPT])
            evidence["similar_lines"] = similar.lines
        if competing:
            # Lines its templates fit, under ids it was never moved to (ambiguous, not moved yet, or the other line
            # an earlier template fitted): the first of them and how many, as the ledger refuses evidence over 16 KiB
            # and a template can fit a line per request.
            held = sorted(each.signature_id for each in competing)
            evidence["held_signature_ids"] = held[:_HELD_IDS_KEPT]
            evidence["held_lines"] = len(held)
        retries_spent = False
        if judgement.verdict is Verdict.NOT_HEALED:
            # Stated in the verdict itself, so the ledger says why a case that
            # is not healed stays put rather than going back for a retry.
            reopens = int(case.get("reopens") or 0)
            retries_spent = reopens >= MAX_NOT_HEALED_RETRIES
            evidence["retries"] = {
                "used": reopens,
                "allowed": MAX_NOT_HEALED_RETRIES,
                "next": "a person decides" if retries_spent else "reopen",
            }
            if retries_spent:
                logger.warning(
                    "confirm_healed_retries_exhausted",
                    case_id=case_id,
                    reopens=reopens,
                    limit=MAX_NOT_HEALED_RETRIES,
                )
        await self._cases.record_verdict(
            case_id,
            judgement.verdict,
            evidence=evidence,
            event_key=event_key,
        )
        logger.info(
            "confirm_healed_verdict",
            case_id=case_id,
            verdict=judgement.verdict.value,
            summary=judgement.summary,
            window_s=judgement.evidence.get("window_s"),
        )
        if self._metrics is not None:
            getattr(self._metrics, "case_verdict", lambda *_a, **_k: None)(judgement.verdict.value)
        await self._comment(case, judgement, retries_spent=retries_spent)
        return judgement.verdict.value

    async def _comment(self, case: dict[str, Any], judgement: Judgement, *, retries_spent: bool = False) -> None:
        """Say so on the ticket. The only thing this sweep writes outside the
        ledger, and the reason it needs no shadow period.

        Only a real answer is posted. `inconclusive` stays in the ledger: on
        the first live run all five verdicts were "no signature to verify
        against" on historical tickets, and a comment saying *we could not
        tell* on each one is noise a human then has to read.
        """
        if judgement.verdict not in (Verdict.HEALED, Verdict.NOT_HEALED):
            return
        verdict = judgement.verdict
        heading = {
            Verdict.HEALED: "✅ Confirmed healed",
            Verdict.NOT_HEALED: "❌ Not healed",
            Verdict.INCONCLUSIVE: "➖ Inconclusive",
        }.get(verdict, verdict.value)
        body = (
            f"**{heading}** — {judgement.summary}\n\n"
            f"Checked {_evidence_minutes(judgement.evidence, 'elapsed_s')} minutes after the deploy"
            f" ({case.get('deploy_sha') or 'unknown sha'}), {_evidence_minutes(judgement.evidence, 'observed_s')}"
            " of them recorded by the watcher, against a window of"
            f" {_evidence_minutes(judgement.evidence, 'window_s')} minutes sized to the signature's"
            f" own prior rate.\n\n"
            + (
                f"Its retries are spent ({MAX_NOT_HEALED_RETRIES} of {MAX_NOT_HEALED_RETRIES}), so embry0"
                " stops here: a person decides what happens next.\n\n"
                if retries_spent
                else ""
            )
            + f"<sub>embry0 confirm-healed (#312) · case `{case['id']}`</sub>"
        )
        await self._post(case, body)

    async def _post(self, case: dict[str, Any], body: str) -> None:
        if not case.get("tracker_key"):
            return
        if self._case_commenter is None and self._commenter is None:
            return
        try:
            if self._case_commenter is not None:
                await self._case_commenter(case, body)
            else:
                await self._commenter(str(case["tracker_key"]), body)
        except Exception:
            # A tracker that will not take a comment must not undo a recorded
            # write: the ledger is the record, the comment is the courtesy.
            logger.warning("confirm_healed_comment_failed", case_id=case.get("id"), exc_info=True)

    # ---- the loop ---------------------------------------------------------

    async def start(self) -> None:  # pragma: no cover - exercised by the app
        import asyncio

        last_run: datetime | None = None
        first = True
        while True:
            delay = seconds_until_next_run(
                now=datetime.now(UTC),
                interval_seconds=self.interval_seconds,
                min_delay_seconds=float(getattr(self._config, "confirm_healed_startup_delay_seconds", 120))
                if first
                else 0.0,
                last_run_at=last_run,
            )
            first = False
            await asyncio.sleep(delay)
            try:
                await self.run_once()
            except Exception:
                logger.warning("confirm_healed_sweep_failed", exc_info=True)
            last_run = datetime.now(UTC)


def linear_commenter(linear_sync: Any, team_id: str) -> Any:
    """A commenter that posts to Linear by tracker key.

    The ledger stores `tracker_key` ("RAV-1466") because that is what a person
    reads, but Linear's `commentCreate` needs the issue's UUID. The first live
    run passed the key straight to `post_issue_comment`, which expects a
    TrackerIssueRef, and every comment died with an AttributeError. This does
    the lookup, and raises on any failure so the sweep logs it — the verdict is
    already recorded by then, so a failed comment never undoes it.
    """

    async def _comment(tracker_key: str, body: str) -> None:
        native = (await linear_sync.native_ids(team_id, [tracker_key])).get(tracker_key)
        if not native:
            raise LookupError(f"no Linear issue found for {tracker_key}")
        if not await linear_sync.post_comment(native, body):
            raise RuntimeError(f"Linear rejected the comment on {tracker_key}")

    return _comment


_GITHUB_ISSUE_KEY_RE = re.compile(r"#?([1-9][0-9]*)")
_GITHUB_REPO_SLUG_RE = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")


def _validate_repo_slug(repo: str) -> str:
    if not _GITHUB_REPO_SLUG_RE.fullmatch(repo):
        raise ValueError(f"invalid GitHub repository slug: {repo!r}")
    owner, name = repo.split("/", 1)
    if owner in (".", "..") or name in (".", ".."):
        raise ValueError(f"invalid GitHub repository slug: {repo!r}")
    return repo


async def _lookup_stack(stacks_repo: Any, repo: str) -> Any:
    """Resolve a stack row by exact slug, falling back to case-insensitive ``list_all`` only on None."""
    if stacks_repo is None or not repo:
        return None
    stack = await stacks_repo.get(repo)
    if stack is not None:
        return stack
    list_all = getattr(stacks_repo, "list_all", None)
    if callable(list_all):
        matches = await list_all(repos=[repo.lower()])
        for candidate in matches or ():
            if str(getattr(candidate, "repo", "") or "").lower() == repo.lower():
                return candidate
    return None


def stack_commenter(
    *,
    stacks_repo: Any,
    linear_sync: Any = None,
    default_team_id: str = "",
    github_client: Any = None,
) -> Callable[[dict[str, Any], str], Awaitable[None]]:
    """Route confirm-healed comments through each case's tracker and stack config (#890).

    Resolves the case's ``watcher_stacks`` row by ``case["repo"]`` (with
    case-insensitive fallback on miss; errors like ``StoredValueTooDeep``
    propagate fail-closed) and honors ``case["tracker"]`` over the stack's
    current tracker so unstacked GitHub/GitLab cases and re-pointed stacks
    never misroute comments:
    - ``linear``: uses ``stack.tracker_target.team_id`` when the stack's
      tracker is Linear (failing closed if missing), otherwise falls back to
      ``default_team_id`` when configured;
    - ``github``: uses ``stack.tracker_target.repo`` when the stack's tracker
      is GitHub (else ``stack.repo`` or ``case["repo"]``), validates both the
      two-segment repo slug and strict ASCII issue number, and posts via
      ``github_client.create_issue_comment(...)``;
    - unsupported trackers (such as ``gitlab``): logs
      ``confirm_healed_tracker_unsupported`` and returns without posting.
    """

    async def _comment(case: dict[str, Any], body: str) -> None:
        tracker_key = str(case.get("tracker_key") or "").strip()
        if not tracker_key:
            return
        repo = str(case.get("repo") or "").strip()
        stack = await _lookup_stack(stacks_repo, repo)
        stack_tracker = str(getattr(stack, "tracker", "") or "").strip().lower() if stack is not None else ""
        target = (getattr(stack, "tracker_target", None) or {}) if stack is not None else {}
        case_tracker = str(case.get("tracker") or "").strip().lower()
        effective_tracker = case_tracker or stack_tracker or "linear"

        if effective_tracker == "linear":
            if stack is not None and stack_tracker == "linear":
                team_id = str(target.get("team_id") or "").strip()
                if not team_id:
                    raise LookupError(f"no Linear team_id configured for stack {repo}")
                if linear_sync is None:
                    raise LookupError(f"no Linear client configured for stack {repo}")
                await linear_commenter(linear_sync, team_id)(tracker_key, body)
                return
            if linear_sync is not None and default_team_id:
                await linear_commenter(linear_sync, default_team_id)(tracker_key, body)
            return

        if effective_tracker == "github":
            if github_client is None:
                raise LookupError(f"no GitHub client configured for stack {repo}")
            raw_target = (
                str(target.get("repo") or getattr(stack, "repo", "") or repo).strip()
                if (stack is not None and stack_tracker == "github")
                else str((getattr(stack, "repo", "") if stack is not None else "") or repo).strip()
            )
            target_repo = _validate_repo_slug(raw_target)
            match = _GITHUB_ISSUE_KEY_RE.fullmatch(tracker_key)
            if match is None:
                raise ValueError(f"invalid GitHub issue key {tracker_key!r} for stack {repo}")
            issue_num = int(match.group(1))
            if not await github_client.create_issue_comment(target_repo, issue_num, body):
                raise RuntimeError(f"GitHub rejected the comment on {target_repo}#{issue_num}")
            return

        logger.warning("confirm_healed_tracker_unsupported", repo=repo, tracker=effective_tracker)

    return _comment
