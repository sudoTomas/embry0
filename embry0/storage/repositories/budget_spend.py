"""Spend rollups for the pre-dispatch budget gate.

Kept out of the API layer on purpose: ``/stats`` renders the same daily and
monthly numbers, but the gate has to read them from the orchestrator process
too. One query shape, one owner.
"""

from __future__ import annotations

from datetime import datetime

from embry0.storage.database import DatabasePool
from embry0.storage.repositories.gate_refusal import gate_refusal_sql

# GREATEST over the trace rollup matters for in-flight jobs: ``jobs.
# total_cost_usd`` is only written when a job reaches a terminal state, so a
# burst of running jobs would otherwise read as zero spend and sail past the
# cap. Traces land per agent turn, so they carry the accruing cost.
#
# What background features spend outside any job (the briefs, the
# Slop-O-Meter's judgments: ``background_spend``, #164) counts against the
# same caps, call by call.
_ROLLUP_SQL = """
WITH month_jobs AS (
    SELECT
        j.job_id,
        COALESCE(j.started_at, j.created_at) AS ts,
        j.total_cost_usd
    FROM jobs j
    WHERE COALESCE(j.started_at, j.created_at) >= date_trunc('month', NOW())
)
SELECT
    COALESCE(SUM(c.cost) FILTER (WHERE c.ts >= date_trunc('day', NOW())), 0)   AS daily,
    COALESCE(SUM(c.cost) FILTER (WHERE c.ts >= date_trunc('month', NOW())), 0) AS monthly
FROM (
    SELECT
        j.ts,
        GREATEST(j.total_cost_usd, COALESCE(t.trace_cost, 0.0)) AS cost
    FROM month_jobs j
    LEFT JOIN (
        SELECT job_id, SUM(cost_usd) AS trace_cost
        FROM traces
        WHERE job_id IN (SELECT job_id FROM month_jobs)
        GROUP BY job_id
    ) t ON t.job_id = j.job_id
    UNION ALL
    SELECT b.at AS ts, b.cost_usd AS cost
    FROM background_spend b
    WHERE b.at >= date_trunc('month', NOW())
) c
"""

# Buckets on ``jobs.dispatched_by`` — the actor that asked for the job — NOT
# on ``issues.created_by``, which is a provenance constant ("webhook-label",
# "linear-webhook", "triage") and would make this one fleet-wide throttle.
#
# Jobs the gate itself already refused are excluded: counting a refusal toward
# the next hour's budget lets one lockout extend itself indefinitely. ONLY
# those: a job that ran and was hard-stopped in-run spent money and counts —
# excluding it too let an actor pin ``budget_overrun_mode: "hard"`` with a tiny
# budget and start jobs that never counted (#331). ``gate_refusal_sql`` is the
# one definition of a refusal, shared with ``JobsRepository.count_dispatched_by``.
_ACTOR_COUNT_SQL = f"""
SELECT COUNT(*)
FROM jobs
WHERE dispatched_by = $1
  AND created_at >= $2
  AND NOT {gate_refusal_sql("jobs")}
  AND job_id IS DISTINCT FROM $3
  AND ($4::text IS NULL OR lower(repo) = lower($4))
"""


class BudgetSpendRepository:
    """Read-only aggregates over ``jobs``, ``traces`` and ``background_spend``."""

    def __init__(self, db: DatabasePool) -> None:
        self._db = db

    async def spend_rollup(self) -> dict[str, float]:
        """Spend since midnight and since the start of the month, in USD: jobs' and background calls'."""
        row = await self._db.fetchrow(_ROLLUP_SQL)
        if not row:
            return {"daily": 0.0, "monthly": 0.0}
        return {"daily": float(row["daily"] or 0.0), "monthly": float(row["monthly"] or 0.0)}

    async def dispatch_count_since(
        self, actor: str, since: datetime, *, excluding: str | None = None, repo: str | None = None
    ) -> int:
        """Jobs ``actor`` dispatched since ``since``, excluding refused ones and the job ``excluding`` names.

        ``excluding`` is the job the runner is about to start (#116): its row
        already exists, and counting it made the job count against itself.
        ``repo``, when given, counts only that repository's jobs (any case): a
        watched stack's auto-accept cap is its own (#172).
        """
        count = await self._db.fetchval(_ACTOR_COUNT_SQL, actor, since, excluding, repo)
        return int(count or 0)
