"""What each stack has learned of its correlation-id tokens: an id, or a name (#832).

One row per stack, frame and place: the lines and ticks that showed the
token, up to K hashes of its name and parts (never a value), and how many
ticks brought a value it had not kept. The watcher folds in
each tick's fresh lines (:meth:`SignaturePartsRepository.observe`), and the
decisions it reads back judge those tokens in every template the stack's lines
make (:class:`~embry0.services.log_signatures.LearnedIds`).
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime

from embry0.services.log_signatures import NAME, VARIABLE
from embry0.storage.database import DatabasePool

#: (frame id, place) -> (lines, value ids) for one tick.
Observations = Mapping[tuple[str, int], tuple[int, set[str]]]


class SignaturePartsRepository:
    """Upsert and read the ``signature_parts`` table (migration 179)."""

    def __init__(self, db: DatabasePool) -> None:
        self._db = db

    async def observe(
        self, observations: Observations, *, repo: str | None, at: datetime, min_values: int, min_ticks: int
    ) -> None:
        """Fold one tick's fresh lines in, then decide every part they touched.

        Each part counts the tick once, however many of its lines showed it,
        and keeps at most ``min_values`` value hashes, and how many ticks
        brought a value it did not keep before. Once it has ``min_values``
        values, brought by more than one tick, it is an id, for good: one
        window cannot make it one, however many values its lines show (one
        noisy source, a client that sets the token). One that has been seen in
        ``min_ticks`` ticks with fewer values is a name, until it is an id. A
        decision never goes back (none, name, id), and ``decided_at`` marks
        each change.
        """
        if not observations:
            return
        keys = list(observations)
        await self._db.execute(
            """
            WITH o AS (
                SELECT o.frame_id, o.part, o.lines, string_to_array(o.joined, ',') AS vals
                  FROM unnest($2::text[], $3::int[], $4::bigint[], $7::text[]) AS o(frame_id, part, lines, joined)
            ), prior AS (
                SELECT p.frame_id, p.part, p.value_ids
                  FROM signature_parts p JOIN o ON p.frame_id = o.frame_id AND p.part = o.part
                 WHERE p.repo = $1
            )
            INSERT INTO signature_parts AS p
                   (repo, frame_id, part, lines, ticks, value_ids, value_ticks, first_seen_at, last_seen_at)
            SELECT $1, o.frame_id, o.part, o.lines, 1,
                   ARRAY(SELECT DISTINCT v FROM unnest(o.vals) AS v ORDER BY v LIMIT $6),
                   CASE WHEN pr.value_ids IS NULL OR EXISTS (SELECT 1 FROM unnest(o.vals) AS v WHERE v <> ALL(pr.value_ids))
                        THEN 1 ELSE 0 END,
                   $5, $5
              FROM o LEFT JOIN prior pr ON pr.frame_id = o.frame_id AND pr.part = o.part
            ON CONFLICT (repo, frame_id, part) DO UPDATE SET
                lines        = p.lines + EXCLUDED.lines,
                ticks        = p.ticks + 1,
                value_ids    = ARRAY(SELECT DISTINCT v FROM unnest(p.value_ids || EXCLUDED.value_ids) AS v ORDER BY v LIMIT $6),
                value_ticks  = p.value_ticks + EXCLUDED.value_ticks,
                last_seen_at = GREATEST(p.last_seen_at, EXCLUDED.last_seen_at)
            """,
            repo or "",
            [frame for frame, _ in keys],
            [place for _, place in keys],
            [observations[key][0] for key in keys],
            at,
            min_values,
            [",".join(sorted(observations[key][1])) for key in keys],
        )
        await self._db.execute(
            """
            UPDATE signature_parts AS p
               SET decision = d.decision, decided_at = $5
              FROM (SELECT q.frame_id, q.part,
                           CASE WHEN q.decision = $6 OR (cardinality(q.value_ids) >= $4 AND q.value_ticks >= 2) THEN $6
                                WHEN q.ticks >= $7 AND cardinality(q.value_ids) < $4 THEN $8
                                ELSE q.decision END AS decision
                      FROM signature_parts q
                      JOIN unnest($2::text[], $3::int[]) AS o(frame_id, part)
                        ON q.frame_id = o.frame_id AND q.part = o.part
                     WHERE q.repo = $1) AS d
             WHERE p.repo = $1 AND p.frame_id = d.frame_id AND p.part = d.part
               AND p.decision IS DISTINCT FROM d.decision
            """,
            repo or "",
            [frame for frame, _ in keys],
            [place for _, place in keys],
            min_values,
            at,
            VARIABLE,
            min_ticks,
            NAME,
        )

    async def decided(self, *, repo: str | None) -> int:
        """How many of the stack's parts are decided now: a reader that keeps its decisions and finds fewer than it
        holds knows the store went back (rows deleted or pruned), and reads them all again."""
        return int(
            await self._db.fetchval(
                "SELECT count(*) FROM signature_parts WHERE repo = $1 AND decision IS NOT NULL", repo or ""
            )
            or 0
        )

    async def prune(self, *, repo: str | None, before: datetime) -> int:
        """Forget the stack's parts last seen before ``before``: frames it no longer logs, or that a change of its
        masks orphaned. A frame seen again is learned again from its lines. Returns how many rows went."""
        result = await self._db.execute(
            "DELETE FROM signature_parts WHERE repo = $1 AND last_seen_at < $2", repo or "", before
        )
        return int(str(result).rsplit(" ", 1)[-1]) if result else 0

    async def decisions(
        self, *, repo: str | None, since: datetime | None = None
    ) -> tuple[dict[str, dict[int, str]], datetime | None]:
        """The stack's decided parts, by frame and place, made after ``since`` (all of them when None), and when the
        latest of them was made: what a caller that keeps them asks for next time."""
        rows = await self._db.fetch(
            """
            SELECT frame_id, part, decision, decided_at FROM signature_parts
             WHERE repo = $1 AND decision IS NOT NULL AND ($2::timestamptz IS NULL OR decided_at > $2)
            """,
            repo or "",
            since,
        )
        found: dict[str, dict[int, str]] = {}
        latest = since
        for r in rows:
            found.setdefault(r["frame_id"], {})[int(r["part"])] = str(r["decision"])
            if latest is None or r["decided_at"] > latest:
                latest = r["decided_at"]
        return found, latest
