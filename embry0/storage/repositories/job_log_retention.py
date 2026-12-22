"""The queries behind job log retention (ADR 0017, ``embry0/services/job_log_retention.py``).

``job_logs.event_type`` is filled only for rows written since migration 95;
older rows carry the type only inside their JSON text, so every filter here
also reads the text. ``json.dumps`` writes ``"type": "tool_call"`` with exactly
that spacing, and inside a JSON string the quotes would be escaped, so the
pattern only matches the event's own type.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime

from embry0.storage.database import DatabasePool
from embry0.storage.repositories.jobs import RELEASED_JOB_STATUSES

_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)

# A tool event of either type: the column when it is filled, the text when not.
# NULLIF treats legacy empty-string event_type rows the same as NULL (#894).
_TOOL_EVENT = """
    (l.event_type IN ('tool_call', 'tool_result')
     OR (NULLIF(l.event_type, '') IS NULL
         AND (l.text LIKE '%"type": "tool_call"%' OR l.text LIKE '%"type": "tool_result"%')))
"""

# A tool event that still carries code: any result, or a call of a tool in $code_tools.
_CODE_EVENT = """
    ((COALESCE(NULLIF(l.event_type, ''), 'tool_result') = 'tool_result' AND l.text LIKE '%"type": "tool_result"%')
     OR (COALESCE(NULLIF(l.event_type, ''), 'tool_call') = 'tool_call' AND l.text LIKE '%"type": "tool_call"%'
         AND l.text ~ ('"tool_name": "(' || array_to_string($5::text[], '|') || ')"')))
"""


@dataclass(frozen=True, slots=True)
class CandidateJob:
    job_id: str
    created_at: datetime
    ended_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class LogRow:
    id: int
    created_at: datetime
    text: str


class JobLogRetentionRepository:
    def __init__(self, db: DatabasePool) -> None:
        self._db = db

    async def candidate_jobs(
        self,
        *,
        cutoff: datetime,
        after: tuple[datetime, str] | None,
        limit: int,
        code_tools: Sequence[str],
        marker: str,
        exclude_before: datetime | None = None,
    ) -> list[CandidateJob]:
        """Ended jobs, in (created_at, job_id) order after ``after``, holding a code event older than ``cutoff``.

        ``marker`` is the text a redacted event carries; such events no longer count.
        When ``exclude_before`` is given (dry-run preview with TTL row deletion
        enabled), rows that the delete pass would remove are excluded.
        """
        after_at, after_id = after or (_EPOCH, "")
        rows = await self._db.fetch(
            f"""
            SELECT j.job_id, j.created_at, COALESCE(j.finished_at, j.created_at) AS ended_at FROM jobs j
            WHERE j.status = ANY($1::text[])
              AND j.created_at < $2
              AND (j.created_at, j.job_id) > ($3, $4)
              AND EXISTS (
                SELECT 1 FROM job_logs l
                WHERE l.job_id = j.job_id AND l.stream = 'pipeline' AND l.created_at < $2
                  AND ($8::timestamptz IS NULL OR NOT (COALESCE(j.finished_at, j.created_at) < $8 AND l.created_at < $8))
                  AND l.text NOT LIKE ('%' || $6 || '%')
                  AND {_CODE_EVENT}
              )
            ORDER BY j.created_at, j.job_id
            LIMIT $7
            """,
            sorted(str(status) for status in RELEASED_JOB_STATUSES),
            cutoff,
            after_at,
            after_id,
            list(code_tools),
            marker,
            limit,
            exclude_before,
        )
        return [CandidateJob(job_id=r["job_id"], created_at=r["created_at"], ended_at=r["ended_at"]) for r in rows]

    async def count_deletable_rows(self, *, cutoff: datetime) -> tuple[int, int]:
        """Count ``(jobs, rows)`` in ``job_logs`` eligible for TTL row deletion before ``cutoff``."""
        row = await self._db.fetchrow(
            """
            SELECT COUNT(DISTINCT l.job_id) AS jobs, COUNT(*) AS rows
            FROM job_logs l
            JOIN jobs j ON j.job_id = l.job_id
            WHERE j.status = ANY($1::text[])
              AND COALESCE(j.finished_at, j.created_at) < $2
              AND l.created_at < $2
            """,
            sorted(str(status) for status in RELEASED_JOB_STATUSES),
            cutoff,
        )
        if row is None:
            return 0, 0
        return int(row["jobs"] or 0), int(row["rows"] or 0)

    async def deletable_jobs(
        self,
        *,
        cutoff: datetime,
        after: tuple[datetime, str] | None,
        limit: int,
    ) -> list[CandidateJob]:
        """Ended jobs, in (created_at, job_id) order after ``after``, with at least one log row older than ``cutoff``."""
        after_at, after_id = after or (_EPOCH, "")
        rows = await self._db.fetch(
            """
            SELECT j.job_id, j.created_at, COALESCE(j.finished_at, j.created_at) AS ended_at
            FROM jobs j
            WHERE j.status = ANY($1::text[])
              AND COALESCE(j.finished_at, j.created_at) < $2
              AND (j.created_at, j.job_id) > ($3, $4)
              AND EXISTS (
                SELECT 1 FROM job_logs l
                WHERE l.job_id = j.job_id AND l.created_at < $2
              )
            ORDER BY j.created_at, j.job_id
            LIMIT $5
            """,
            sorted(str(status) for status in RELEASED_JOB_STATUSES),
            cutoff,
            after_at,
            after_id,
            limit,
        )
        return [CandidateJob(job_id=r["job_id"], created_at=r["created_at"], ended_at=r["ended_at"]) for r in rows]

    async def delete_job_rows_batch(
        self,
        job_ids: Sequence[str],
        *,
        cutoff: datetime,
        after_id: int,
        limit: int,
    ) -> tuple[int, int, list[str]]:
        """Delete up to ``limit`` expired ``job_logs`` rows for ``job_ids`` with ``id > after_id``.

        Uses the ``(job_id, id)`` index and a monotonic ``after_id`` cursor so
        draining a large backlog runs in strictly O(N) work without re-scanning
        dead tuples or untouched jobs. Returns ``(deleted_rows, max_id, distinct_job_ids)``.
        """
        if not job_ids:
            return 0, after_id, []
        async with self._db.transaction() as conn:
            row = await conn.fetchrow(
                """
                WITH victims AS (
                    SELECT l.id
                    FROM job_logs l
                    WHERE l.job_id = ANY($1::text[])
                      AND l.created_at < $2
                      AND l.id > $3
                    ORDER BY l.id
                    LIMIT $4
                ),
                deleted AS (
                    DELETE FROM job_logs l
                    USING victims v
                    WHERE l.id = v.id
                    RETURNING l.id, l.job_id
                )
                SELECT
                    COUNT(*) AS rows,
                    COALESCE(MAX(id), $3) AS max_id,
                    COALESCE(ARRAY_AGG(DISTINCT job_id), ARRAY[]::text[]) AS job_ids
                FROM deleted
                """,
                list(job_ids),
                cutoff,
                after_id,
                limit,
            )
        if row is None:
            return 0, after_id, []
        return int(row["rows"] or 0), int(row["max_id"] or after_id), [str(j) for j in (row["job_ids"] or [])]

    async def tool_events(self, job_id: str) -> list[LogRow]:
        """Every tool event of the job, oldest first."""
        rows = await self._db.fetch(
            f"""
            SELECT l.id, l.created_at, l.text FROM job_logs l
            WHERE l.job_id = $1 AND l.stream = 'pipeline' AND {_TOOL_EVENT}
            ORDER BY l.id
            """,
            job_id,
        )
        return [LogRow(id=r["id"], created_at=r["created_at"], text=r["text"]) for r in rows]

    async def rewrite(self, rows: Sequence[tuple[int, str]]) -> None:
        """Replace the stored text of each ``(id, text)`` pair, in one transaction."""
        if not rows:
            return
        async with self._db.transaction() as conn:
            await conn.executemany("UPDATE job_logs SET text = $2 WHERE id = $1", list(rows))
