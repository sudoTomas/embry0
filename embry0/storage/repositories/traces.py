"""Traces repository — PostgreSQL CRUD for agent execution telemetry."""

from __future__ import annotations

import json
import math
import uuid
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import structlog

from embry0.storage.database import DatabasePool
from embry0.storage.repositories.jobs import job_repository_sql

if TYPE_CHECKING:
    from embry0.metrics import LoopMetrics

logger = structlog.get_logger(__name__)

#: The traces' token columns, all BIGINT, and that type's range.
_TOKEN_COLUMNS = ("input_tokens", "output_tokens", "cache_read_tokens", "cache_creation_tokens")
_BIGINT_MIN, _BIGINT_MAX = -(2**63), 2**63 - 1


def _counts_in_columns(trace_id: str, *counts: int) -> tuple[int, ...]:
    """The run's four token counts (:data:`_TOKEN_COLUMNS`, in order), each held to its column's range.

    A run's charge is written as its trace ends. A count past its column would fail that write, and every later
    attempt to close the trace from the same figures, so the trace would stay ``running`` with its charge unrecorded.
    A count held is logged: the proxies keep each call's ceiling far below the column (``MAX_OUTPUT_CEILING``), so
    one this large was counted wrong somewhere."""
    held: list[int] = []
    for column, count in zip(_TOKEN_COLUMNS, counts, strict=True):
        if isinstance(count, int) and not isinstance(count, bool) and not _BIGINT_MIN <= count <= _BIGINT_MAX:
            written = min(max(count, _BIGINT_MIN), _BIGINT_MAX)
            logger.error(
                "trace_count_held_to_column",
                trace_id=trace_id,
                column=column,
                counted_log10=round(math.log10(abs(count)), 1),  # the count itself may be too long to write out
                written=written,
            )
            count = written
        held.append(count)
    return tuple(held)


class TracesRepository:
    """CRUD operations for the traces table."""

    def __init__(self, db: DatabasePool, *, metrics: LoopMetrics | None = None) -> None:
        self._db = db
        # #285: every agent run writes exactly one trace row, which makes this
        # the one place spend can be counted once. None = count nothing.
        self._metrics = metrics

    async def create(
        self,
        job_id: str,
        agent_type: str,
        model: str,
        result: str,
        cost_usd: float = 0.0,
        duration_ms: int = 0,
        tools_called: dict[str, int] | None = None,
        skill_actions: dict[str, int] | None = None,
        result_summary: str = "",
        input_tokens: int = 0,
        output_tokens: int = 0,
        cache_read_tokens: int = 0,
        cache_creation_tokens: int = 0,
        error_code: str | None = None,
        stderr_tail: str | None = None,
        trace_id: str | None = None,
        fallback: dict[str, Any] | None = None,
        pricing: dict[str, Any] | None = None,
        metering: dict[str, Any] | None = None,
        sandbox_cost_usd: float | None = None,
    ) -> str:
        """Create a trace record and return its ID.

        ``trace_id`` is the run id run_agent_node mints before the sandbox
        exec (spec 3.4), so the row and the run's events share one id; a
        caller without one gets a fresh ``trc-`` id.

        ``error_code`` / ``stderr_tail`` (#281) describe an ERRORED run: the
        runner's diagnosis and the redacted, size-capped end of its stderr.
        Callers pass the tail already scrubbed — this layer stores verbatim.

        ``fallback`` is set for a run that ran on a provider-fallback model:
        what it stood in for (spec 2026-10-25-provider-fallback-design).

        ``pricing`` is what the run was priced with: its provider record's
        rates, cache factors, when they were resolved and what it is charged
        from (#173 PR 3, ``ProviderRecord.trace_pricing``).

        ``metering`` is how the run's charge (``cost_usd``) was reached from the metering proxies' tallies, and
        ``sandbox_cost_usd`` what the sandbox reported (``embry0.agents.run_charge``).
        """
        trace_id = trace_id or f"trc-{uuid.uuid4().hex[:12]}"
        input_tokens, output_tokens, cache_read_tokens, cache_creation_tokens = _counts_in_columns(
            trace_id, input_tokens, output_tokens, cache_read_tokens, cache_creation_tokens
        )
        await self._db.execute(
            """
            INSERT INTO traces (
                trace_id, job_id, agent_type, model, result,
                cost_usd, duration_ms, tools_called, result_summary,
                input_tokens, output_tokens, cache_read_tokens, cache_creation_tokens,
                error_code, stderr_tail, skill_actions, fallback, pricing, metering, sandbox_cost_usd
            )
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, $14, $15, $16, $17, $18, $19, $20)
            """,
            trace_id,
            job_id,
            agent_type,
            model,
            result,
            cost_usd,
            duration_ms,
            tools_called or {},
            result_summary,
            input_tokens,
            output_tokens,
            cache_read_tokens,
            cache_creation_tokens,
            error_code,
            stderr_tail,
            skill_actions or {},
            fallback,
            pricing,
            metering,
            sandbox_cost_usd,
        )
        logger.info("trace_created", trace_id=trace_id, job_id=job_id, agent_type=agent_type)
        if self._metrics is not None and cost_usd > 0:
            await self._count_spend(job_id, model, cost_usd)
        return trace_id

    async def finish(
        self,
        trace_id: str,
        *,
        result: str,
        cost_usd: float,
        duration_ms: int,
        tools_called: dict[str, int] | None,
        result_summary: str,
        input_tokens: int,
        output_tokens: int,
        cache_read_tokens: int,
        cache_creation_tokens: int,
        error_code: str | None,
        stderr_tail: str | None,
        skill_actions: dict[str, int] | None = None,
        metering: dict[str, Any] | None = None,
        sandbox_cost_usd: float | None = None,
    ) -> None:
        """Finalize the row written at run start (result='running').

        The running row carries no cost, so spend is counted here, once. ``metering`` and ``sandbox_cost_usd`` as in
        :meth:`create`.
        """
        input_tokens, output_tokens, cache_read_tokens, cache_creation_tokens = _counts_in_columns(
            trace_id, input_tokens, output_tokens, cache_read_tokens, cache_creation_tokens
        )
        await self._db.execute(
            """
            UPDATE traces SET result = $2, cost_usd = $3, duration_ms = $4, tools_called = $5, result_summary = $6,
                input_tokens = $7, output_tokens = $8, cache_read_tokens = $9, cache_creation_tokens = $10,
                error_code = $11, stderr_tail = $12, skill_actions = $13, metering = $14, sandbox_cost_usd = $15
            WHERE trace_id = $1
            """,
            trace_id,
            result,
            cost_usd,
            duration_ms,
            tools_called or {},
            result_summary,
            input_tokens,
            output_tokens,
            cache_read_tokens,
            cache_creation_tokens,
            error_code,
            stderr_tail,
            skill_actions or {},
            metering,
            sandbox_cost_usd,
        )
        logger.info("trace_finished", trace_id=trace_id, result=result)
        if self._metrics is not None and cost_usd > 0:
            row = await self._db.fetchrow("SELECT job_id, model FROM traces WHERE trace_id = $1", trace_id)
            if row is not None:
                await self._count_spend(str(row["job_id"]), str(row["model"]), cost_usd)

    async def running(self) -> list[dict[str, Any]]:
        """Every trace still ``running``: at start-up, the runs the previous process left unfinished (#694)."""
        rows = await self._db.fetch(
            """
            SELECT trace_id, job_id, agent_type, model, pricing, created_at
              FROM traces WHERE result = 'running' ORDER BY created_at
            """
        )
        return [dict(r) for r in rows]

    async def close_running(
        self,
        trace_id: str,
        *,
        result: str,
        cost_usd: float,
        duration_ms: int,
        result_summary: str,
        input_tokens: int,
        output_tokens: int,
        cache_read_tokens: int,
        cache_creation_tokens: int,
        error_code: str | None,
        stderr_tail: str | None,
        metering: dict[str, Any] | None,
        sandbox_cost_usd: float | None,
        tools_called: dict[str, int] | None = None,
        skill_actions: dict[str, int] | None = None,
        cost_update: dict[str, Any] | None = None,
    ) -> bool:
        """Close a run that never ended (``embry0.agents.run_close``), as :meth:`finish` does, but only while its row
        is still ``running``: a run its own finish, or an earlier close, reached first keeps what that wrote. Returns
        whether this closed it; spend is counted only then.

        ``cost_update`` is the event that adds the close's charge to the job's total, as the run's own would have:
        it is kept in the job's log and added to ``jobs.total_cost_usd`` in the same transaction as the close, so a
        process that stops between them can neither lose the charge nor add it twice.
        """
        input_tokens, output_tokens, cache_read_tokens, cache_creation_tokens = _counts_in_columns(
            trace_id, input_tokens, output_tokens, cache_read_tokens, cache_creation_tokens
        )
        async with self._db.transaction() as conn:
            row = await conn.fetchrow(
                """
                UPDATE traces SET result = $2, cost_usd = $3, duration_ms = $4, tools_called = $5, result_summary = $6,
                    input_tokens = $7, output_tokens = $8, cache_read_tokens = $9, cache_creation_tokens = $10,
                    error_code = $11, stderr_tail = $12, skill_actions = $13, metering = $14, sandbox_cost_usd = $15
                WHERE trace_id = $1 AND result = 'running'
                RETURNING job_id, model
                """,
                trace_id,
                result,
                cost_usd,
                duration_ms,
                tools_called or {},
                result_summary,
                input_tokens,
                output_tokens,
                cache_read_tokens,
                cache_creation_tokens,
                error_code,
                stderr_tail,
                skill_actions or {},
                metering,
                sandbox_cost_usd,
            )
            if row is None:
                return False
            job_id = str(row["job_id"])
            added = cost_update.get("cost_usd") if cost_update is not None else None
            if isinstance(added, int | float) and not isinstance(added, bool) and math.isfinite(added) and added > 0:
                event = {**cost_update, "job_id": job_id, "timestamp": datetime.now(UTC).isoformat()}  # type: ignore[dict-item]
                run_id_val = event.get("run_id")
                node_val = event.get("node")
                event_type_val = event.get("type")
                await conn.execute(
                    "INSERT INTO job_logs (job_id, stream, text, run_id, node, event_type)"
                    " VALUES ($1, 'pipeline', $2, $3, $4, $5)",
                    job_id,
                    json.dumps(event, default=str),
                    run_id_val if isinstance(run_id_val, str) and run_id_val else None,
                    node_val if isinstance(node_val, str) and node_val else None,
                    event_type_val if isinstance(event_type_val, str) and event_type_val else None,
                )
                await conn.execute(
                    "UPDATE jobs SET total_cost_usd = total_cost_usd + $2 WHERE job_id = $1", job_id, float(added)
                )
        logger.info("trace_closed", trace_id=trace_id, result=result, cost_usd=cost_usd)
        if self._metrics is not None and cost_usd > 0:
            await self._count_spend(job_id, str(row["model"]), cost_usd)
        return True

    async def _count_spend(self, job_id: str, model: str, cost_usd: float) -> None:
        """Best-effort: the trace is written; a metric must not fail its caller.

        Two guards for two different failures: a lookup that fails costs the
        row its attribution but the dollars are still counted (under
        "unassigned"), while the metric call is guarded in its own right
        rather than relying on the facade swallowing its errors.
        """
        assert self._metrics is not None
        pipeline: str | None = None
        try:
            # NULL until triage has routed the job, so triage's own spend
            # reads pipeline_template="unassigned" unless the job was created
            # with a template (watcher analyses are).
            pipeline = await self._db.fetchval("SELECT pipeline_template FROM jobs WHERE job_id = $1", job_id)
        except Exception:
            logger.warning("trace_spend_pipeline_lookup_failed", job_id=job_id, exc_info=True)
        try:
            self._metrics.agent_spend(pipeline_template=pipeline, model=model, cost_usd=cost_usd)
        except Exception:
            logger.warning("trace_spend_metric_failed", job_id=job_id, exc_info=True)

    async def get(self, trace_id: str) -> dict[str, Any] | None:
        """Fetch a single trace by ID."""
        row = await self._db.fetchrow("SELECT * FROM traces WHERE trace_id = $1", trace_id)
        if row is None:
            return None
        return dict(row)

    async def list_all(
        self,
        job_id: str | None = None,
        agent_type: str | None = None,
        result: str | None = None,
        limit: int = 50,
        offset: int = 0,
        repos: Sequence[str] | None = None,
    ) -> tuple[list[dict[str, Any]], int]:
        """List traces with optional filters. Returns (rows, total_count).

        ``repos`` (lower-cased slugs) keeps only the runs of jobs working on those repositories
        (``job_repository_sql``), before the count and the page; a run whose job is gone or works on no
        repository is kept by no list. None keeps every run.
        """
        conditions: list[str] = []
        args: list[Any] = []
        idx = 1

        if repos is not None:
            conditions.append(
                f"EXISTS (SELECT 1 FROM jobs j WHERE j.job_id = traces.job_id "
                f"AND lower({job_repository_sql('j')}) = ANY(${idx}::text[]))"
            )
            args.append(list(repos))
            idx += 1
        if job_id:
            conditions.append(f"job_id = ${idx}")
            args.append(job_id)
            idx += 1
        if agent_type:
            conditions.append(f"agent_type = ${idx}")
            args.append(agent_type)
            idx += 1
        if result:
            conditions.append(f"result = ${idx}")
            args.append(result)
            idx += 1

        where = f"WHERE {' AND '.join(conditions)}" if conditions else ""

        total = await self._db.fetchval(f"SELECT COUNT(*) FROM traces {where}", *args)

        args.extend([limit, offset])
        rows = await self._db.fetch(
            f"SELECT * FROM traces {where} ORDER BY created_at DESC, trace_id DESC LIMIT ${idx} OFFSET ${idx + 1}",
            *args,
        )
        return [dict(r) for r in rows], int(total or 0)

    async def failures_for_job(self, job_id: str, limit: int = 5) -> list[dict[str, Any]]:
        """The job's errored agent runs, newest first (#281): which agent, the
        runner's diagnosis, and the redacted stderr tail. Bounded — a job that
        retried fifty times must not balloon GET /jobs/{id}."""
        rows = await self._db.fetch(
            """
            SELECT trace_id, agent_type, model, error_code, result_summary, stderr_tail, created_at
            FROM traces
            WHERE job_id = $1 AND result = 'error'
            ORDER BY created_at DESC, trace_id DESC
            LIMIT $2
            """,
            job_id,
            limit,
        )
        return [dict(r) for r in rows]

    async def total_cost_for_job(self, job_id: str) -> float:
        """Sum cost_usd across every trace row for a job.

        The standalone QA fan-out subgraph does not propagate per-agent
        total_cost_usd up to the parent workflow state (only the issue→PR
        path accumulates it via run_agent_node), so the QA path's state
        value is always 0.0. Trace rows, however, are written per agent
        under the parent job_id regardless of path — and they are the same
        source GET /jobs cost_breakdown is derived from, so using them as
        the authoritative job total keeps the row and the breakdown
        consistent.
        """
        val = await self._db.fetchval(
            "SELECT COALESCE(SUM(cost_usd), 0.0) FROM traces WHERE job_id = $1",
            job_id,
        )
        return float(val or 0.0)

    async def sum_by_agent_for_job(self, job_id: str) -> list[dict[str, Any]]:
        """Aggregate traces by (agent_type, model) with cost + duration totals.

        Used to surface per-agent cost breakdown on GET /api/v1/jobs/{id}.
        Returns rows ordered by cost_usd DESC so the most expensive agents
        show first.
        """
        rows = await self._db.fetch(
            """
            SELECT agent_type, model,
                   COUNT(*) as runs,
                   COALESCE(SUM(cost_usd), 0.0) as cost_usd,
                   COALESCE(SUM(duration_ms), 0) as duration_ms,
                   COALESCE(SUM(input_tokens), 0) as input_tokens,
                   COALESCE(SUM(output_tokens), 0) as output_tokens,
                   COALESCE(SUM(cache_read_tokens), 0) as cache_read_tokens,
                   COALESCE(SUM(cache_creation_tokens), 0) as cache_creation_tokens
            FROM traces
            WHERE job_id = $1
            GROUP BY agent_type, model
            ORDER BY cost_usd DESC, agent_type, model
            """,
            job_id,
        )
        return [dict(r) for r in rows]

    async def token_stats(self) -> list[dict[str, Any]]:
        """Aggregate token usage by agent_type across all traces.

        Powers the /stats token breakdown. cache_hit_rate is derived by the
        API layer (cache_read / (input + cache_read)) so the SQL stays a
        plain rollup.
        """
        rows = await self._db.fetch(
            """
            SELECT agent_type,
                   COUNT(*) as runs,
                   COALESCE(SUM(input_tokens), 0) as input_tokens,
                   COALESCE(SUM(output_tokens), 0) as output_tokens,
                   COALESCE(SUM(cache_read_tokens), 0) as cache_read_tokens,
                   COALESCE(SUM(cache_creation_tokens), 0) as cache_creation_tokens,
                   COALESCE(SUM(cost_usd), 0.0) as cost_usd
            FROM traces
            GROUP BY agent_type
            ORDER BY cost_usd DESC, agent_type
            """
        )
        return [dict(r) for r in rows]
