"""Durable memory for deterministic log signatures (#289, SH-P3.1).

One row per (signature, repo). The clustering in
:mod:`embry0.services.log_signatures` is stateless and answers "what is in this
window"; this table answers the two questions a single window never could:

* **Is this new?** — ``first_seen_at`` versus the tick's window start.
* **Is this getting worse?** — ``occurrence_count`` over the first/last span,
  against ``last_window_count``.

Deliberately no stored ``rate`` column: a persisted rate is stale the moment the
next line lands, and #312 needs the rate a signature ran at *before* its fix
shipped, which is derivable from the counts. :meth:`SignatureRow.rate_per_hour`
computes it on read.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import structlog

from embry0.services.log_signatures import (
    CUT_HEAD_MIN_CHARS,
    CUT_MARK,
    CUT_TOKEN_CHARS,
    RULES_LINE_MAX_CHARS,
    SHAPES_KEPT,
    WHITESPACE_CHARS,
    LogCluster,
    storable,
)
from embry0.storage.database import DatabasePool

logger = structlog.get_logger(__name__)

#: Sample lines retained per signature. Enough for a model to recognise the
#: shape; small enough that a noisy signature cannot bloat the row.
MAX_STORED_SAMPLES = 3

#: Services retained per signature — a guard against an unbounded array if a
#: signature somehow appears across a large fleet.
MAX_STORED_SERVICES = 12

#: How a line's longest silence ages out (#838). The upsert keeps the longest
#: per period of this length, by the period of the line's last sighting:
#: ``longest_silence`` for the current one, ``longest_silence_before`` for the
#: one before; a sighting in a later period moves the current one back, or
#: drops both after a whole period without one. The reader takes the longer of
#: the two, so a silence counts for at least one period after the sighting that
#: ended it and at most two, then the line is judged by the silences it shows
#: since: a regression after a fix that held a week can be confirmed healed
#: again. Two periods, not one value with a date: one value dropped when old
#: would forget every shorter silence of the same days with it.
SILENCE_PERIOD = timedelta(days=15)
#: Where the periods start counting (a Monday). Any fixed instant would do.
_SILENCE_EPOCH = datetime(2000, 1, 3, tzinfo=UTC)


#: #838: a line's silence between its last recording and this one: the read time between them (``$12``, ``$13``, the
#: starts and stops of the stack's read spans) summed, or all of it where the write names no read time. The two
#: sightings' range is empty, not inverted, when a late line comes before the last one.
_SILENCE = """CASE
        WHEN $12::timestamptz[] IS NULL THEN EXCLUDED.first_seen_at - log_signatures.last_seen_at
        ELSE COALESCE((
            SELECT sum(upper(piece) - lower(piece))
              FROM unnest(
                   (SELECT range_agg(tstzrange(read.start, read.stop))
                      FROM unnest($12::timestamptz[], $13::timestamptz[]) AS read(start, stop))
                   * tstzmultirange(tstzrange(
                       LEAST(log_signatures.last_seen_at, EXCLUDED.first_seen_at), EXCLUDED.first_seen_at))
              ) AS piece
        ), INTERVAL '0')
    END"""

_UPSERT = (
    """
    INSERT INTO log_signatures (
        signature_id, repo, template, first_seen_at, last_seen_at,
        occurrence_count, ticks_seen, last_window_count, services, sample_lines, longest_silence, shape_ids
    )
    -- $6 and $7 are both the cluster's count, passed twice on
    -- purpose: reusing one placeholder for a BIGINT column and an
    -- INTEGER column makes asyncpg refuse to prepare the statement
    -- ("inconsistent types deduced for parameter $6").
    VALUES ($1, $2, $3, $4, $5, $6, 1, $7, $8, $9::jsonb, INTERVAL '0', $14::text[])
    ON CONFLICT (signature_id, repo) DO UPDATE SET
        template          = EXCLUDED.template,
        -- #838: the silence between the line's last recording and
        -- this one, the read time between them ($12, $13) summed,
        -- kept if the longest of the period of the line's last
        -- sighting ($10 long, from $11); a later period moves it to
        -- longest_silence_before, or drops both after a whole
        -- period without a sighting. Computed before last_seen_at
        -- moves on (every SET reads the old row).
        longest_silence   = CASE
            WHEN date_bin($10::interval, GREATEST(log_signatures.last_seen_at, EXCLUDED.last_seen_at),
                          $11::timestamptz)
               = date_bin($10::interval, log_signatures.last_seen_at, $11::timestamptz)
            THEN GREATEST(
                log_signatures.longest_silence,
                {silence},
                INTERVAL '0'
            )
            ELSE GREATEST(
                {silence},
                INTERVAL '0'
            )
        END,
        longest_silence_before = CASE
            WHEN date_bin($10::interval, GREATEST(log_signatures.last_seen_at, EXCLUDED.last_seen_at),
                          $11::timestamptz)
               = date_bin($10::interval, log_signatures.last_seen_at, $11::timestamptz)
            THEN log_signatures.longest_silence_before
            WHEN date_bin($10::interval, GREATEST(log_signatures.last_seen_at, EXCLUDED.last_seen_at),
                          $11::timestamptz)
               = date_bin($10::interval, log_signatures.last_seen_at, $11::timestamptz) + $10::interval
            THEN log_signatures.longest_silence
        END,
        first_seen_at     = LEAST(log_signatures.first_seen_at, EXCLUDED.first_seen_at),
        last_seen_at      = GREATEST(log_signatures.last_seen_at, EXCLUDED.last_seen_at),
        occurrence_count  = log_signatures.occurrence_count + EXCLUDED.occurrence_count,
        ticks_seen        = log_signatures.ticks_seen + 1,
        last_window_count = EXCLUDED.last_window_count,
        services          = (
            SELECT COALESCE(array_agg(DISTINCT s), '{}')
              FROM unnest(log_signatures.services || EXCLUDED.services) AS s
        ),
        sample_lines      = CASE
            WHEN log_signatures.sample_lines = '[]'::jsonb THEN EXCLUDED.sample_lines
            ELSE log_signatures.sample_lines
        END,
        -- #832: the shape-rule templates of its lines, this window's first, then those it kept, at most $15. A row
        -- from before they were kept starts with none and takes this window's.
        shape_ids         = ARRAY(
            SELECT u.s FROM unnest(EXCLUDED.shape_ids || log_signatures.shape_ids) WITH ORDINALITY AS u(s, n)
             GROUP BY u.s ORDER BY min(u.n) LIMIT $15
        ),
        updated_at        = NOW()
"""
).replace("{silence}", _SILENCE)


@dataclass(frozen=True)
class SignatureRow:
    """A stored signature, as the ranked table and #312 read it."""

    signature_id: str
    repo: str
    template: str
    first_seen_at: datetime
    last_seen_at: datetime
    occurrence_count: int
    ticks_seen: int
    last_window_count: int
    services: list[str]
    sample_lines: list[str]
    #: The longest the line went unseen between two ticks that recorded it, over time the stack's ticks read, in
    #: the last 15 to 30 days of its sightings (#838, :data:`SILENCE_PERIOD`); None on a row older than the column,
    #: until its next recording.
    longest_silence: timedelta | None = None

    @property
    def span_seconds(self) -> float:
        return max((self.last_seen_at - self.first_seen_at).total_seconds(), 0.0)

    @property
    def rate_per_hour(self) -> float | None:
        """Lifetime occurrences per hour, or None when the span is zero.

        None rather than a large invented number: a signature seen once, or many
        times inside one second, has no meaningful rate yet.
        """
        span = self.span_seconds
        if span <= 0:
            return None
        return self.occurrence_count * 3600.0 / span

    def is_new_since(self, since: datetime) -> bool:
        """Was this signature first seen only within the current window?"""
        return self.first_seen_at >= since


@dataclass(frozen=True)
class SignatureLine:
    """A stored signature's id, template, times and counts, without its samples and services
    (:meth:`LogSignaturesRepository.lines_like`)."""

    signature_id: str
    template: str
    first_seen_at: datetime
    last_seen_at: datetime
    occurrence_count: int
    last_window_count: int


@dataclass(frozen=True)
class SimilarAsk:
    """One case's question to :meth:`LogSignaturesRepository.similar_lines` (#833): its ``templates`` under today's
    rules, its deploy (``since``), and the ids it already reads (``known``), which are not similar lines of it.
    ``shapes`` (#832) are the ids of the templates the shape rule alone makes of its line, asked for where the stack
    decided a place of its frame a name: a line main would have filed under one of them is similar too, whatever its
    characters."""

    key: str
    templates: Sequence[str]
    since: datetime
    known: Sequence[str] = ()
    shapes: Sequence[str] = ()


@dataclass(frozen=True)
class SimilarLines:
    """How many lines are like a case's since its deploy, and the first of their ids in order."""

    lines: int
    signature_ids: tuple[str, ...]


class LogSignaturesRepository:
    """Upsert/read operations for the ``log_signatures`` table."""

    def __init__(self, db: DatabasePool) -> None:
        self._db = db

    async def record_window(
        self,
        clusters: Sequence[LogCluster],
        *,
        repo: str | None = None,
        observed_at: datetime | None = None,
        read_time: Sequence[tuple[datetime, datetime]] | None = None,
    ) -> int:
        """Fold one tick's clusters into the table. Returns rows written.

        ``first_seen_at`` only ever moves **earlier** and ``last_seen_at`` only
        ever moves **later**, via LEAST/GREATEST — so a tick whose window
        overlaps an earlier one cannot rewrite history, and an out-of-order
        replay cannot make a signature look newer than it is.

        Counts accumulate; ``last_window_count`` is replaced, because it means
        "how loud was this in the most recent tick", not a running total.

        Services union rather than overwrite. Samples are only replaced when the
        row has none, so the first concrete examples of a signature survive the
        churn of later windows.

        ``read_time`` (#838): the time the stack's ticks read, this window's
        included (``WatcherRunsRepository.read_spans``). A line's silence is
        the read time between its last sighting and this window's first,
        summed: time no tick read (the watcher or Loki down past the
        look-back, the part of a window Loki cut, lines a tick could not keep)
        is not the line's silence, and read time on either side of such a hole
        is. None counts all the time between the two sightings. The longest
        silence is kept per :data:`SILENCE_PERIOD`.
        """
        if not clusters:
            return 0
        scope = repo or ""
        written = 0
        starts = None if read_time is None else [start for start, stop in read_time if start < stop]
        stops = None if read_time is None else [stop for start, stop in read_time if start < stop]
        for cluster in clusters:
            first_seen = cluster.first_seen or observed_at
            last_seen = cluster.last_seen or observed_at
            if first_seen is None or last_seen is None:
                # Without any timestamp there is no honest first/last to store —
                # skip rather than stamping NOW() and inventing a span.
                logger.debug(
                    "log_signature_skipped_no_timestamp",
                    signature_id=cluster.signature_id,
                    repo=scope or None,
                )
                continue
            # The list itself: the pool's JSONB codec encodes it once. A
            # json.dumps here stored a JSON *string* (#382).
            # #841: what the database refuses (a NUL in a line) would fail the
            # write, and the case's line with it; normalize_line already reads
            # it so in templates.
            samples = [storable(str(line)) for line in cluster.samples[:MAX_STORED_SAMPLES]]
            services = [storable(str(service)) for service in cluster.services[:MAX_STORED_SERVICES]]
            await self._db.execute(
                _UPSERT,
                cluster.signature_id,
                scope,
                storable(cluster.template),
                first_seen,
                last_seen,
                cluster.count,  # $6 occurrence_count (BIGINT)
                cluster.count,  # $7 last_window_count (INTEGER) — see the note above
                services,
                samples,
                SILENCE_PERIOD,
                _SILENCE_EPOCH,
                starts,
                stops,
                list(cluster.shape_ids[:SHAPES_KEPT]),  # $14, #832
                SHAPES_KEPT,
            )
            written += 1
        return written

    async def mark_analysed(
        self, counts: Mapping[str, int], *, repo: str | None = None, verdict: str, at: datetime
    ) -> None:
        """Remember that an analysis read these signatures, what it found, and at what volume.

        ``counts`` maps each signature id in the analysed window to its count
        there. The watcher's novelty gate reads this back (:meth:`clean_since`)
        to not pay again for a signature an analysis found nothing in a moment ago.
        """
        if not counts:
            return
        await self._db.execute(
            """
            UPDATE log_signatures AS s
               SET analysed_at = $3, analysed_verdict = $4, analysed_count = c.count
              FROM unnest($2::text[], $5::int[]) AS c(signature_id, count)
             WHERE s.repo = $1 AND s.signature_id = c.signature_id
            """,
            repo or "",
            list(counts),
            at,
            verdict,
            [int(v) for v in counts.values()],
        )

    async def clean_since(
        self, signature_ids: Sequence[str], *, repo: str | None = None, since: datetime
    ) -> dict[str, int]:
        """The signatures among these whose last analysis, at or after ``since``, found no issue: id to the count it read."""
        if not signature_ids:
            return {}
        rows = await self._db.fetch(
            """
            SELECT signature_id, analysed_count FROM log_signatures
             WHERE repo = $1 AND signature_id = ANY($2::text[])
               AND analysed_verdict = 'no_issue' AND analysed_at >= $3
            """,
            repo or "",
            list(signature_ids),
            since,
        )
        return {r["signature_id"]: int(r["analysed_count"] or 0) for r in rows}

    async def get(self, signature_id: str, *, repo: str | None = None) -> SignatureRow | None:
        row = await self._db.fetchrow(
            "SELECT * FROM log_signatures WHERE signature_id = $1 AND repo = $2",
            signature_id,
            repo or "",
        )
        return _row(row) if row else None

    async def lines_like(
        self,
        *,
        templates: Sequence[str],
        heads: Sequence[str],
        since: datetime,
        repo: str | None = None,
    ) -> list[SignatureLine]:
        """Every signature this repo logged at or after ``since`` whose template is one of ``templates`` or that one
        of ``heads`` holds, the most recently seen first.

        A head holds what :meth:`EarlierTemplate.holds
        <embry0.services.log_signatures.EarlierTemplate.holds>` says it holds
        (each head at least :data:`CUT_HEAD_MIN_CHARS` long, its
        :attr:`~embry0.services.log_signatures.EarlierTemplate.long_head`): a
        template that was not cut and opens with it; or a cut one whose head,
        without the token the cut may have split, opens with it, or is at
        least :data:`CUT_HEAD_MIN_CHARS` long and opens it. A cut template's
        own head drops the token the cut may have split (:data:`CUT_TOKEN_CHARS`)
        and then every whitespace character Python's ``rstrip`` drops
        (:data:`WHITESPACE_CHARS`), as ``holds`` does. The database
        decides, so the answer is whole however many other lines the repo
        logged, and only lines a head holds cross the wire, however many open
        the same way. Ids, templates, times and counts only: the samples are
        most of a row, and neither reader looks at them. What the watcher
        reads to tell whether a case's template fits one line of late or
        several, and confirm-healed to tell whether a line a case's template
        fits was seen since its deploy.
        """
        if not templates and not heads:
            return []
        rows = await self._db.fetch(
            """
            SELECT signature_id, template, first_seen_at, last_seen_at, occurrence_count, last_window_count
              FROM log_signatures
             WHERE repo = $1 AND last_seen_at >= $2
               AND (template = ANY($3::text[])
                    OR EXISTS (
                        SELECT 1 FROM unnest($4::text[]) AS h(head)
                         WHERE CASE
                                 -- Every line a head holds opens with its first CUT_HEAD_MIN_CHARS characters: the
                                 -- cheap test first, the cut template's own head only for what passes it.
                                 WHEN NOT starts_with(template, left(h.head, $5)) THEN false
                                 WHEN right(template, 1) <> $6 THEN starts_with(template, h.head)
                                 ELSE (SELECT starts_with(c.cut_head, h.head)
                                              OR (char_length(c.cut_head) >= $5 AND starts_with(h.head, c.cut_head))
                                         FROM (SELECT rtrim(regexp_replace(left(template, -1), $7, ''), $8)
                                                      AS cut_head) AS c)
                               END))
             ORDER BY last_seen_at DESC, signature_id
            """,
            repo or "",
            since,
            list(dict.fromkeys(templates)),
            list(dict.fromkeys(heads)),
            CUT_HEAD_MIN_CHARS,
            CUT_MARK,
            f"[{CUT_TOKEN_CHARS}]+$",
            WHITESPACE_CHARS,
        )
        return [
            SignatureLine(
                signature_id=r["signature_id"],
                template=r["template"],
                first_seen_at=r["first_seen_at"],
                last_seen_at=r["last_seen_at"],
                occurrence_count=int(r["occurrence_count"]),
                last_window_count=int(r["last_window_count"]),
            )
            for r in rows
        ]

    async def similar_lines(
        self, asks: Sequence[SimilarAsk], *, repo: str | None = None, ids_kept: int = 50
    ) -> dict[str, SimilarLines]:
        """For each ask, the lines this repo logged after its ``since`` whose outline is one of its templates' (#833):
        lines that differ from it only in id-like tokens, other than its ``known`` ids. One row per ask that has any:
        their count and the first ``ids_kept`` of their ids, so the read returns a bounded answer however many rows
        share an outline (a stack that logs an id the rules let through gains a row per id).

        A template's outline writes every token that holds a digit or a
        placeholder, and every hyphenated token ending in five characters of
        Kubernetes' alphabet, as ``<*>`` (``embry0_signature_outline``,
        migration 174). The database computes it for the stored lines (a
        generated column, indexed) and for the asks' templates, with the one
        function. Cut templates compare their outlines whole, so a cut that
        falls elsewhere because a token before it changed length is not
        similar. The signatures quiet windows fetched and did not write
        (``watcher_quiet_sightings``, #841) are read too, each a line seen
        once at its time. A line whose shape-rule templates include one of an
        ask's ``shapes`` (#832: each row and sighting keeps its lines') is
        similar too: where a stack decided a token a name, another value of
        it is another template, which the outline sees only when the token
        holds a digit, while main would have filed it under the case's own.
        """
        wanted = [(ask.key, template, ask.since) for ask in asks for template in dict.fromkeys(ask.templates)]
        shaped = [(ask.key, shape, ask.since) for ask in asks for shape in dict.fromkeys(ask.shapes)]
        if not wanted and not shaped:
            return {}
        known = [(ask.key, sid) for ask in asks for sid in dict.fromkeys(ask.known)]
        rows = await self._db.fetch(
            """
            WITH ask AS (
                SELECT a.k, embry0_signature_outline(a.t) AS outline, a.since
                  FROM unnest($2::text[], $3::text[], $4::timestamptz[]) AS a(k, t, since)
            ), shape AS (
                SELECT f.k, f.shape, f.since FROM unnest($8::text[], $9::text[], $10::timestamptz[]) AS f(k, shape, since)
            ), hit AS (
                SELECT a.k, s.signature_id
                  FROM ask a
                  JOIN log_signatures s ON s.repo = $1 AND s.outline = a.outline AND s.last_seen_at > a.since
                UNION
                SELECT a.k, q.signature_id
                  FROM ask a
                  JOIN watcher_quiet_sightings q
                    ON q.repo = $1 AND q.seen_at > a.since AND embry0_signature_outline(q.template) = a.outline
                UNION
                SELECT f.k, s.signature_id
                  FROM shape f
                  JOIN log_signatures s ON s.repo = $1 AND s.shape_ids @> ARRAY[f.shape] AND s.last_seen_at > f.since
                UNION
                SELECT f.k, q.signature_id
                  FROM shape f
                  JOIN watcher_quiet_sightings q ON q.repo = $1 AND q.shape_ids @> ARRAY[f.shape] AND q.seen_at > f.since
            )
            SELECT h.k, count(*) AS lines, (array_agg(h.signature_id ORDER BY h.signature_id))[1:$7] AS ids
              FROM hit h
             WHERE NOT EXISTS (
                   SELECT 1 FROM unnest($5::text[], $6::text[]) AS kn(k, sid) WHERE kn.k = h.k AND kn.sid = h.signature_id
             )
             GROUP BY h.k
            """,
            repo or "",
            [k for k, _, _ in wanted],
            [t for _, t, _ in wanted],
            [since for _, _, since in wanted],
            [k for k, _ in known],
            [sid for _, sid in known],
            ids_kept,
            [k for k, _, _ in shaped],
            [shape for _, shape, _ in shaped],
            [since for _, _, since in shaped],
        )
        return {str(r["k"]): SimilarLines(int(r["lines"]), tuple(str(each) for each in r["ids"] or ())) for r in rows}

    async def samples_of(self, signature_ids: Sequence[str], *, repo: str | None = None) -> dict[str, list[str]]:
        """The raw sample lines these signatures keep, each cut to :data:`RULES_LINE_MAX_CHARS`, by id (#835).

        What a case's line is under today's rules is read from them
        (:func:`~embry0.services.log_signatures.line_today`). A row's samples
        are written once, with its first lines, and never change. Each is cut
        to what :func:`~embry0.services.log_signatures.normalize_line` reads of
        a line, so the cut changes no template, and a line of Loki's 256 KiB
        costs no more than one of 16. An id with a row but no samples maps to
        an empty list; an id with no row is absent.
        """
        if not signature_ids:
            return {}
        rows = await self._db.fetch(
            """
            SELECT signature_id,
                   ARRAY(SELECT left(sample, $3) FROM jsonb_array_elements_text(sample_lines) WITH ORDINALITY AS s(sample, n)
                          ORDER BY n) AS samples
              FROM log_signatures
             WHERE repo = $1 AND signature_id = ANY($2::text[])
            """,
            repo or "",
            list(dict.fromkeys(signature_ids)),
            RULES_LINE_MAX_CHARS,
        )
        return {r["signature_id"]: [str(each) for each in r["samples"] or []] for r in rows}

    async def known_ids(self, signature_ids: Sequence[str], *, repo: str | None = None) -> set[str]:
        """Which of these signatures has this repo seen before?

        One round trip for the whole window — the ranked table flags every
        signature as new or recurring, and doing that per signature would be a
        query per cluster.
        """
        if not signature_ids:
            return set()
        rows = await self._db.fetch(
            "SELECT signature_id FROM log_signatures WHERE repo = $1 AND signature_id = ANY($2::text[])",
            repo or "",
            list(signature_ids),
        )
        return {r["signature_id"] for r in rows}

    async def rows_for(self, signature_ids: Sequence[str], *, repo: str | None = None) -> dict[str, SignatureRow]:
        """The stored rows for these signatures, keyed by signature id.

        The richer sibling of :meth:`known_ids`: #290 and #291 need
        ``last_window_count`` and ``last_seen_at`` to tell a spike from steady
        traffic, and a regression from a signature that never went away.
        "Have I seen this?" answers neither.

        Call it **before** :meth:`record_window`, which replaces
        ``last_window_count`` with this window's own count — fold first and
        every signature compares equal to itself.
        """
        if not signature_ids:
            return {}
        rows = await self._db.fetch(
            "SELECT * FROM log_signatures WHERE repo = $1 AND signature_id = ANY($2::text[])",
            repo or "",
            list(signature_ids),
        )
        return {r["signature_id"]: _row(r) for r in rows}

    async def top(self, *, repo: str | None = None, limit: int = 25) -> list[SignatureRow]:
        rows = await self._db.fetch(
            """
            SELECT * FROM log_signatures
             WHERE repo = $1
             ORDER BY occurrence_count DESC, signature_id
             LIMIT $2
            """,
            repo or "",
            limit,
        )
        return [_row(r) for r in rows]


def _row(row: Any) -> SignatureRow:
    # Decoded by the pool's JSONB codec. A tolerant json.loads of strings used
    # to sit here and hid that every row was double-encoded (#382).
    samples = list(row["sample_lines"] or [])
    return SignatureRow(
        signature_id=row["signature_id"],
        repo=row["repo"],
        template=row["template"],
        first_seen_at=row["first_seen_at"],
        last_seen_at=row["last_seen_at"],
        occurrence_count=int(row["occurrence_count"]),
        ticks_seen=int(row["ticks_seen"]),
        last_window_count=int(row["last_window_count"]),
        services=list(row["services"] or []),
        sample_lines=[str(s) for s in samples],
        longest_silence=_longest(row.get("longest_silence"), row.get("longest_silence_before")),
    )


def _longest(*silences: timedelta | None) -> timedelta | None:
    """The longest of the silences a row keeps for its current period and the one before (#838); None when it keeps
    none."""
    kept = [silence for silence in silences if silence is not None]
    return max(kept) if kept else None
