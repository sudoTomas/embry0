"""Jobs repository — PostgreSQL CRUD for job lifecycle."""

from __future__ import annotations

import uuid
from collections.abc import Collection, Mapping, Sequence
from datetime import datetime
from typing import TYPE_CHECKING, Any

import structlog

from embry0.storage.database import DatabasePool, StoredValueTooDeep, read_jsonb_text
from embry0.storage.repositories.gate_refusal import gate_refusal_sql
from embry0.storage.schemas import JobStatus

if TYPE_CHECKING:
    from embry0.metrics import LoopMetrics

logger = structlog.get_logger(__name__)


#: A removed organization of the owner the placeholder names: the one rule for "no job starts on its repositories".
_REMOVED = "SELECT 1 FROM organizations o WHERE o.owner = {owner} AND o.status = 'removed'"


def _owner_of(repo: str | None) -> str:
    """The organization's owner of ``repo``: the path's first segment, as the organizations store keys it."""
    return str(repo).split("/", 1)[0].strip().lower() if repo else ""


class OrganizationRemoved(RuntimeError):
    """A job asked for on a repository whose organization was removed: none starts (#721).

    Raised by :meth:`JobsRepository.create`, where every job is created, so no entry can start one: an API route
    answers 409 with the message, a background start logs it. A paused organization's repositories still start
    jobs; making the organization active again lets its repositories start them as before, since nothing else of
    theirs was changed.
    """

    def __init__(self, owner: str) -> None:
        super().__init__(
            f"the organization {owner} was removed: no job starts on its repositories until it is made active again"
        )
        self.owner = owner


class StatusTransitionConflict(RuntimeError):
    """Raised when a CAS status update finds no matching row.

    Indicates that another writer has already changed the job's status since
    the caller last read it. Callers should treat this as a 409 Conflict.
    """


# Valid status transitions: current_status -> set of allowed next statuses
VALID_JOB_TRANSITIONS: dict[str, set[str]] = {
    JobStatus.PENDING: {JobStatus.RUNNING, JobStatus.CANCELLED},
    JobStatus.RUNNING: {
        JobStatus.COMPLETED,
        JobStatus.SKIPPED,
        JobStatus.FAILED,
        JobStatus.PARTIAL,
        JobStatus.CANCELLED,
        JobStatus.AWAITING_INPUT,
        JobStatus.PAUSED,
    },
    JobStatus.AWAITING_INPUT: {
        JobStatus.RUNNING,
        JobStatus.CANCELLED,
        JobStatus.FAILED,
        JobStatus.EXPIRED,
    },
    JobStatus.PAUSED: {
        JobStatus.RUNNING,
        JobStatus.CANCELLED,
        JobStatus.FAILED,
        JobStatus.EXPIRED,
    },
    JobStatus.COMPLETED: {
        JobStatus.PR_MERGED,
        JobStatus.PR_CLOSED,
    },
    JobStatus.PARTIAL: set(),  # Terminal
    JobStatus.FAILED: set(),  # Terminal
    JobStatus.CANCELLED: set(),  # Terminal
    JobStatus.EXPIRED: set(),  # Terminal
    JobStatus.SKIPPED: set(),  # Terminal (#474)
    JobStatus.PR_MERGED: set(),  # Terminal
    # A closed PR can be reopened, and then merged (#279): merge sync walks
    # the status back to COMPLETED or on to PR_MERGED so it keeps saying what
    # the forge says. A merge is final.
    JobStatus.PR_CLOSED: {JobStatus.PR_MERGED, JobStatus.COMPLETED},
}


# #348, #588: a job that fails before it starts goes from PENDING straight to
# FAILED: it never ran and must not carry a started_at it did not earn. The
# writer says so (``update(..., before_start=True)``): the dispatch budget
# gate's refusal, and a run's own error handler for anything it caught before
# it marked the job running (a refusal, a row it could not read, a gate that
# raised), whatever the failure's code. There is no retry: the job fails with
# the reason, and a person runs it again, rather than staying pending until a
# restart. Every other write still has to pass through RUNNING. Kept out of
# the table above because the table cannot express the condition.
def _fails_before_start(current_status: str, new_status: str, *, before_start: bool) -> bool:
    return before_start and current_status == JobStatus.PENDING and new_status == JobStatus.FAILED


# RAV-1271: statuses a live job terminates into. Entering any of these must
# always stamp finished_at (structural invariant — see update()). PR_MERGED /
# PR_CLOSED are post-terminal follow-ups of COMPLETED and excluded: their
# finished_at was set when the job completed and must not move.
_TERMINAL_STATUSES: frozenset[str] = frozenset(
    {
        JobStatus.COMPLETED,
        JobStatus.PARTIAL,
        JobStatus.FAILED,
        JobStatus.CANCELLED,
        JobStatus.EXPIRED,
        JobStatus.SKIPPED,
    }
)

#: The statuses a live job ends in. Public so the services layer can ask
#: "is this row terminal?" with the repository's own answer (plan B).
TERMINAL_JOB_STATUSES: frozenset[str] = _TERMINAL_STATUSES

#: Statuses after which a job never runs again or writes its log: the
#: terminal ones and the pull request follow-ups of a completed job. An
#: allow-list, so a status added to JobStatus later reads as live and what
#: it holds is kept (the retention sweeps, ADR 0017).
RELEASED_JOB_STATUSES: frozenset[str] = frozenset(_TERMINAL_STATUSES | {JobStatus.PR_MERGED, JobStatus.PR_CLOSED})

#: The statuses a run's failure may replace: those the table lets go to failed (#600). ``pending`` joins them only
#: for a failure before start (``before_start``). Never ``failed`` itself: a same-status write would replace another
#: writer's failure.
FAILABLE_JOB_STATUSES: frozenset[str] = frozenset(
    status for status, allowed in VALID_JOB_TRANSITIONS.items() if JobStatus.FAILED in allowed
)

# What a terminal UPDATE returns, for the outcome metrics (#285).
_FINISHED_COLUMNS = "job_id, status, pipeline_template, error_code, created_at, started_at, finished_at"

_UPDATABLE_FIELDS = frozenset(
    {
        "status",
        "pipeline_template",
        "pipeline_config",
        "sandbox_profile",
        "total_cost_usd",
        "budget_overrun_usd",
        "pr_url",
        "error_message",
        "error_code",
        "started_at",
        "finished_at",
        "trace_id",
        "current_stage",
        "job_kind",
        "result_summary",
        "area",
        # Spent account waits (migration 116): what a parked job waits for.
        "account_wait",
        # Slop dungeon (migration 118): the slopometer's verdict on the job.
        "work_nature",
        # Done when (migration 120): the job's finish line and the report on it.
        "done_when",
        # #167 (migration 143): who coded the job and who led its template, as plan_route recorded them.
        "coding_agent",
        "leader_agent",
    }
)


def _text_or_none(value: Any) -> str | None:
    """A non-empty str as is, anything else None: the correlation columns are TEXT,
    a non-string must not fail the INSERT, and an empty string must stay NULL so
    retention and fallback queries do not mistake it for a filled type (#894)."""
    return value if isinstance(value, str) and value else None


def job_repository_sql(alias: str = "") -> str:
    """The repository a job works on, in SQL, for the ``jobs`` row named ``alias`` (or the only one): its
    ``repo``, else the repository its git context names. ``POST /jobs`` with a ``context`` and no ``repo`` stores
    the repository in the context alone, and the job clones it from there."""
    table = f"{alias}." if alias else ""
    return f"COALESCE({table}repo, {table}context->>'repo')"


def job_repository(job: Mapping[str, Any]) -> str | None:
    """The repository a job works on, as :func:`job_repository_sql` reads it from a stored row: its ``repo``, else
    its context's. None for a job with no repository, such as one over a URL (an ``http`` or ``none`` context)."""
    repo = job.get("repo")
    if repo:
        return str(repo)
    context = job.get("context")
    if isinstance(context, str):
        try:
            context = read_jsonb_text(context)  # as the codec reads it, not a second copy (#597)
        except ValueError:
            return None
    named = context.get("repo") if isinstance(context, Mapping) else None
    return str(named) if named else None


# What a finished job's decision card reads of the job (embry0/api/v1/decisions.py, done_inputs). Its ``repo`` is
# the job's repository (job_repository_sql), which the card shows and the decisions feed's allowlist reads.
_CARD_ROWS_SQL = f"""
SELECT job_id, {job_repository_sql()} AS repo, area, task, status, delivery_state, pr_url, pipeline_template,
       created_at, started_at, finished_at, total_cost_usd, error_code, error_message, work_nature, done_when,
       left(result_summary, $2) AS result_summary,
       -- A map of a repository's areas links its card to the map while it waits for a person, and only its own.
       (SELECT p.id FROM repo_areas_proposals p
         WHERE p.id = jobs.pipeline_config->>'areas_proposal_id' AND p.job_id = jobs.job_id AND p.status = 'pending')
         AS areas_proposal_id
FROM jobs
WHERE job_id = ANY($1::text[])
"""


class JobsRepository:
    """CRUD operations for the jobs table."""

    def __init__(self, db: DatabasePool, *, metrics: LoopMetrics | None = None) -> None:
        self._db = db
        # #285: every live job ends through update() or fail_orphaned(), so
        # outcomes are counted here, once. None = count nothing.
        self._metrics = metrics

    def _count_finished(self, row: Any) -> None:
        """One job reached a terminal status; ``row`` is the UPDATE's RETURNING."""
        if self._metrics is None:
            return
        try:
            fields = dict(row)
            started = fields.get("started_at") or fields.get("created_at")
            finished = fields.get("finished_at")
            duration = (finished - started).total_seconds() if started and finished else None
            self._metrics.job_finished(
                pipeline_template=fields.get("pipeline_template"),
                status=str(fields.get("status") or ""),
                error_code=fields.get("error_code"),
                duration_seconds=duration,
            )
        except Exception:
            logger.warning("job_finished_metric_failed", exc_info=True)

    async def create(
        self,
        repo: str | None = None,
        task: str | None = None,
        issue_number: int | None = None,
        issue_id: str | None = None,
        pipeline_template: str | None = None,
        pipeline_config: dict[str, Any] | None = None,
        sandbox_profile: str | None = None,
        trace_id: str | None = None,
        context: dict[str, Any] | None = None,
        dispatched_by: str | None = None,
    ) -> str:
        """Create a new job and return its ID.

        ``dispatched_by`` is the actor that asked for this job (a webhook
        sender login, an API principal). None when nobody identifiable did —
        the dispatch rate limit skips those rows rather than pooling them
        (#246). A job that names a template takes its row's leader now
        (``leader_agent``, #167), so it is known for what it is (an audit,
        say) before plan_route records it again.
        """
        if context is None:
            context = {"type": "git", "repo": repo} if repo else {"type": "none"}
        job_id = f"job-{uuid.uuid4().hex[:12]}"
        # The repository the job works on: its repo, else its git context's (a job posted with a context alone stores
        # none). Its organization's owner is the path's first segment, as the organizations store keys it.
        named = repo or (context.get("repo") if isinstance(context, Mapping) else None)
        owner = _owner_of(named)
        # #721: no job starts on a removed organization's repository. Checked in the insert itself, so a removal
        # that lands between an entry's own checks and this write is still seen.
        created = await self._db.fetchval(
            f"""
            INSERT INTO jobs (
                job_id, repo, task, issue_number, issue_id,
                pipeline_template, pipeline_config, sandbox_profile, trace_id, context,
                dispatched_by, leader_agent
            )
            SELECT $1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11,
                   (SELECT t.leader_agent FROM pipeline_templates t WHERE t.name = $6)
             WHERE NOT EXISTS ({_REMOVED.format(owner="$12")})
            RETURNING job_id
            """,  # noqa: S608 - _REMOVED is a module constant, never input
            job_id,
            repo,
            task,
            issue_number,
            issue_id,
            pipeline_template,
            pipeline_config,
            sandbox_profile,
            trace_id,
            context,
            dispatched_by,
            owner,
        )
        if created is None:
            logger.warning("job_refused_organization_removed", repo=named, owner=owner, dispatched_by=dispatched_by)
            raise OrganizationRemoved(owner)
        logger.info("job_created", job_id=job_id, repo=repo, trace_id=trace_id)
        return job_id

    async def organization_removed(self, repo: str | None) -> str | None:
        """The owner of ``repo``'s organization when it was removed, so no job starts on it (#721); else None.

        The insert's own rule (:meth:`create`), asked first by a caller that would do work before its job, so it can
        stop before that work: the watcher's tick, before it fetches logs. :meth:`create` asks again in the insert.
        """
        owner = _owner_of(repo)
        if not owner:
            return None
        removed = await self._db.fetchval(f"SELECT EXISTS ({_REMOVED.format(owner='$1')})", owner)  # noqa: S608
        return owner if removed else None

    async def status(self, job_id: str) -> str | None:
        """The job's status alone, None for a job that is gone: no JSONB column is read."""
        status = await self._db.fetchval("SELECT status FROM jobs WHERE job_id = $1", job_id)
        return None if status is None else str(status)

    async def get(self, job_id: str) -> dict[str, Any] | None:
        """Fetch a single job by ID."""
        row = await self._db.fetchrow("SELECT * FROM jobs WHERE job_id = $1", job_id)
        if row is None:
            return None
        return dict(row)

    async def replace_done_when(self, job_id: str, done_when: Mapping[str, Any] | None, *, expected: Any) -> bool:
        """Write the job's done-when list only while its row still holds ``expected``, the value the writer read
        and decided on: a compare-and-swap, so a person's edit made since is never overwritten (#830). True when
        written; False when the row holds another list now, or there is no such job."""
        written = await self._db.fetchval(
            "UPDATE jobs SET done_when = $2 WHERE job_id = $1 AND done_when IS NOT DISTINCT FROM $3 RETURNING job_id",
            job_id,
            done_when,
            expected,
        )
        return written is not None

    async def get_for_display(self, job_id: str) -> dict[str, Any] | None:
        """:meth:`get`, for a read that only shows the job (its detail) after :meth:`get` raised
        ``StoredValueTooDeep``: a JSONB value too deep to read (#527) is a stand-in, served as a document too
        deep to show. Nothing that acts on a job reads it this way."""
        row = await self._db.fetchrow_for_display("SELECT * FROM jobs WHERE job_id = $1", job_id)
        return dict(row) if row is not None else None

    async def repositories_of(self, job_ids: Collection[str]) -> dict[str, str | None]:
        """The repository each job in ``job_ids`` that exists works on (:func:`job_repository_sql`), None for a job
        with no repository. A job that does not exist is absent."""
        if not job_ids:
            return {}
        rows = await self._db.fetch(
            f"SELECT job_id, {job_repository_sql()} AS repo FROM jobs WHERE job_id = ANY($1::text[])",
            sorted(set(job_ids)),
        )
        return {str(r["job_id"]): (str(r["repo"]) if r["repo"] else None) for r in rows}

    async def latest_interrupt(self, job_id: str) -> dict[str, Any] | None:
        """The job's newest ``interrupt`` event (why it paused or what it asks), or None."""
        import json as json_mod

        row = await self._db.fetchrow(
            "SELECT text FROM job_logs WHERE job_id = $1 AND event_type = 'interrupt' ORDER BY id DESC LIMIT 1",
            job_id,
        )
        if row is None:
            return None
        try:
            event = json_mod.loads(row["text"])
        except (TypeError, ValueError):
            return None
        return event if isinstance(event, dict) else None

    async def find_by_pr_url(self, pr_url: str, limit: int = 5) -> list[dict[str, Any]]:
        """Jobs that produced (or were linked to) a given PR, newest first.

        RAV-1092: comment-driven dispatch resolves an incoming PR comment to
        the job whose developer session created that PR, so the follow-up job
        can adopt the session.
        """
        rows = await self._db.fetch(
            "SELECT * FROM jobs WHERE pr_url = $1 ORDER BY created_at DESC LIMIT $2",
            pr_url,
            limit,
        )
        return [dict(r) for r in rows]

    async def started_and_waiting(self, person: str) -> list[dict[str, Any]]:
        """The jobs ``person`` started that wait on someone, paused or asking a question, newest first, at most 50.
        ``repo`` is the job's repository (:func:`job_repository_sql`: its repo, else its git context's); ``title`` is
        the issue's, else the task's start; ``task_title`` is the task's start, for a caller that does not read the
        issue."""
        rows = await self._db.fetch(
            f"""
            SELECT j.job_id, j.status, {job_repository_sql("j")} AS repo, j.issue_id,
                   COALESCE(i.title, LEFT(j.task, 120)) AS title, LEFT(j.task, 120) AS task_title
            FROM jobs j
            LEFT JOIN issues i ON i.id = j.issue_id
            WHERE LOWER(j.dispatched_by) = LOWER($1) AND j.status IN ('paused', 'awaiting_input')
            ORDER BY j.updated_at DESC, j.job_id DESC
            LIMIT 50
            """,
            person,
        )
        return [dict(r) for r in rows]

    async def list_all(
        self,
        status: str | None = None,
        repo: str | None = None,
        issue_id: str | None = None,
        limit: int = 50,
        offset: int = 0,
        pipeline_template: str | None = None,
        exclude_dispatched_by: list[str] | None = None,
        repos: Sequence[str] | None = None,
        for_display: bool = False,
    ) -> tuple[list[dict[str, Any]], int]:
        """List jobs with optional filters. Returns (rows, total_count).

        ``repos`` (lower-cased slugs) keeps only the jobs working on those repositories, by
        :func:`job_repository_sql`, before the page is cut and the total counted; None keeps every job.

        ``for_display`` is for a read that only shows the rows (the job list): a page holding a JSONB value too
        deep to read (#527) is read again with that value as a stand-in, so the other jobs still list.
        """
        conditions: list[str] = []
        args: list[Any] = []
        idx = 1

        if repos is not None:
            conditions.append(f"lower({job_repository_sql()}) = ANY(${idx}::text[])")
            args.append(list(repos))
            idx += 1
        if status:
            conditions.append(f"status = ${idx}")
            args.append(status)
            idx += 1
        if repo:
            conditions.append(f"repo = ${idx}")
            args.append(repo)
            idx += 1
        if issue_id:
            conditions.append(f"issue_id = ${idx}")
            args.append(issue_id)
            idx += 1
        if pipeline_template:
            conditions.append(f"pipeline_template = ${idx}")
            args.append(pipeline_template)
            idx += 1
        if exclude_dispatched_by:
            conditions.append(f"NOT (COALESCE(dispatched_by, '') = ANY(${idx}::text[]))")
            args.append(list(exclude_dispatched_by))
            idx += 1

        where = f"WHERE {' AND '.join(conditions)}" if conditions else ""

        total = await self._db.fetchval(f"SELECT COUNT(*) FROM jobs {where}", *args)

        args.extend([limit, offset])
        query = f"SELECT * FROM jobs {where} ORDER BY created_at DESC, job_id DESC LIMIT ${idx} OFFSET ${idx + 1}"
        try:
            rows = await self._db.fetch(query, *args)
        except StoredValueTooDeep:
            if not for_display:
                raise
            rows = await self._db.fetch_for_display(query, *args)
        return [dict(r) for r in rows], int(total or 0)

    async def in_statuses_for_issues(
        self, issue_ids: Collection[str], statuses: Collection[str]
    ) -> list[dict[str, Any]]:
        """Every job of the issues ``issue_ids`` whose status is one of ``statuses``, oldest first, with no page: a
        delete must reach-check and cancel each active job of every issue it acts on, however many jobs an issue
        has had (#563)."""
        if not issue_ids or not statuses:
            return []
        rows = await self._db.fetch(
            "SELECT * FROM jobs WHERE issue_id = ANY($1::text[]) AND status = ANY($2::text[]) "
            "ORDER BY created_at, job_id",
            sorted(set(issue_ids)),
            sorted(set(statuses)),
        )
        return [dict(r) for r in rows]

    async def newest_per_repo(
        self,
        repos: Collection[str],
        *,
        pipeline_template: str | None = None,
        dispatched_by: str | None = None,
        exclude_dispatched_by: Collection[str] = (),
        leader_agent: str | None = None,
    ) -> dict[str, dict[str, Any]]:
        """The newest job of each repository in ``repos`` that names ``pipeline_template``, or that was led by
        ``leader_agent`` (``jobs.leader_agent``, #167: what makes a job a context audit, ``audit_jobs``).

        A job ``dispatched_by`` started counts too, whatever its template
        column says now: plan_route rewrites the column with the template it
        resolved. A job an actor in ``exclude_dispatched_by`` started never
        counts, whatever its template, neither as the newest nor in
        ``live``: the context audit reads each repository's newest audit
        this way, without a finding's fix job. Each row carries ``live``,
        whether any such job of the repository has not been released
        (``RELEASED_JOB_STATUSES``), not only the newest. One query for the
        whole set, without the task text; a repository with no such job is
        absent.

        A job the budget gate refused before any agent ran is left out
        (``gate_refusal_sql``, #331): it did no work, so it is nobody's
        newest attempt, and a repository whose only such jobs were refused
        is absent, as one with none.
        """
        if not repos:
            return {}
        rows = await self._db.fetch(
            f"""
            SELECT DISTINCT ON (repo)
                repo, job_id, status, created_at, finished_at, pipeline_config, total_cost_usd, error_code, pr_url,
                bool_or(NOT (status = ANY($4::text[]))) OVER (PARTITION BY repo) AS live
            FROM jobs
            WHERE repo = ANY($1::text[]) AND (pipeline_template = $2 OR dispatched_by = $3 OR leader_agent = $6)
              AND NOT (COALESCE(dispatched_by, '') = ANY($5::text[]))
              AND NOT {gate_refusal_sql("jobs")}
            ORDER BY repo, created_at DESC, job_id DESC
            """,
            sorted(set(repos)),
            pipeline_template,
            dispatched_by,
            sorted(str(status) for status in RELEASED_JOB_STATUSES),
            sorted(set(exclude_dispatched_by)),
            leader_agent,
        )
        return {str(r["repo"]): dict(r) for r in rows}

    async def recent_per_repo(
        self,
        repos: Collection[str],
        *,
        limit: int,
        pipeline_template: str | None = None,
        dispatched_by: str | None = None,
        exclude_dispatched_by: Collection[str] = (),
        leader_agent: str | None = None,
    ) -> dict[str, list[dict[str, Any]]]:
        """The newest ``limit`` jobs of each repository in ``repos``, newest first, that :meth:`newest_per_repo`
        would read: the same match and the same exclusions, a job the budget gate refused left out (#331). Each
        row carries ``job_id``, ``status``, ``created_at``, ``error_code`` and ``pipeline_config``. The
        context audit counts its failures in a row from them (#818); a repository with no such job is absent."""
        if not repos or limit < 1:
            return {}
        rows = await self._db.fetch(
            f"""
            SELECT repo, job_id, status, created_at, error_code, pipeline_config FROM (
                SELECT repo, job_id, status, created_at, error_code, pipeline_config,
                       row_number() OVER (PARTITION BY repo ORDER BY created_at DESC, job_id DESC) AS rank
                FROM jobs
                WHERE repo = ANY($1::text[]) AND (pipeline_template = $2 OR dispatched_by = $3 OR leader_agent = $5)
                  AND NOT (COALESCE(dispatched_by, '') = ANY($4::text[]))
                  AND NOT {gate_refusal_sql("jobs")}
            ) ranked
            WHERE rank <= $6
            ORDER BY repo, rank
            """,
            sorted(set(repos)),
            pipeline_template,
            dispatched_by,
            sorted(set(exclude_dispatched_by)),
            leader_agent,
            limit,
        )
        recent: dict[str, list[dict[str, Any]]] = {}
        for r in rows:
            recent.setdefault(str(r["repo"]), []).append(dict(r))
        return recent

    async def result_summaries(self, job_ids: Collection[str]) -> dict[str, str | None]:
        """Each job's ``result_summary``, its report, for the jobs in ``job_ids`` that exist."""
        if not job_ids:
            return {}
        rows = await self._db.fetch(
            "SELECT job_id, result_summary FROM jobs WHERE job_id = ANY($1::text[])", sorted(set(job_ids))
        )
        return {str(r["job_id"]): r["result_summary"] for r in rows}

    async def card_rows(self, job_ids: Collection[str], *, report_chars: int) -> dict[str, dict[str, Any]]:
        """The columns a finished job's decision card reads, for the jobs in ``job_ids`` that exist, in one
        statement: its report (``result_summary``) cut to ``report_chars``, and none of the job's large
        columns the card does not read, such as its context."""
        if not job_ids:
            return {}
        rows = await self._db.fetch(_CARD_ROWS_SQL, sorted(set(job_ids)), report_chars)
        return {str(r["job_id"]): dict(r) for r in rows}

    async def count_dispatched_by(
        self,
        actor: str,
        *,
        since: datetime | None = None,
        tracker: str | None = None,
        tracker_key: str | None = None,
    ) -> int:
        """How many jobs ``actor`` dispatched — optionally since a moment, or for one ticket.

        The durable counter behind an automated dispatcher's own bounds (#284).
        A job counts whatever became of it — the bound is on attempts that did
        work, not on attempts that went well — with one exception: a job the
        budget gate refused before any agent ran did no work and must not burn
        an attempt. An in-run budget hard stop did work and counts. What makes
        a refusal is defined once, in ``gate_refusal_sql`` (#331), which the
        per-actor rate limit reads too.
        ``tracker`` + ``tracker_key`` narrow the count to one tracked ticket.
        """
        conditions = [
            "j.dispatched_by = $1",
            f"NOT {gate_refusal_sql('j')}",
        ]
        args: list[Any] = [actor]
        if since is not None:
            args.append(since)
            conditions.append(f"j.created_at >= ${len(args)}")
        join = ""
        if tracker is not None and tracker_key is not None:
            join = "JOIN issues i ON i.id = j.issue_id"
            args.extend([tracker, tracker_key])
            conditions.append(f"i.tracker = ${len(args) - 1} AND i.tracker_key = ${len(args)}")
        count = await self._db.fetchval(f"SELECT COUNT(*) FROM jobs j {join} WHERE {' AND '.join(conditions)}", *args)
        return int(count or 0)

    async def update(
        self,
        job_id: str,
        *,
        before_start: bool = False,
        expected_status: Collection[str] | None = None,
        count_account_wait: bool = False,
        **fields: Any,
    ) -> None:
        """Update specific fields on a job. Validates status transitions.

        When a status transition is requested, uses a compare-and-swap UPDATE
        (WHERE status=$expected RETURNING job_id) to eliminate the read-then-write
        race. Raises StatusTransitionConflict if no row is updated (another
        writer changed the status concurrently).

        ``before_start``: the writer never marked this job running, so a job
        still pending may go straight to failed, whatever its code (#348, #588).

        ``expected_status``: the statuses a status write may replace. A job in
        any other status raises StatusTransitionConflict, and nothing is
        written: the same-status write (``failed -> failed``) included, which
        would otherwise replace another writer's code and message (#600). The
        write is a compare-and-swap on the status it checked, a same-status
        write's too, so nothing changes in between. A write without a
        ``status`` cannot name one (ValueError).

        ``count_account_wait``: the ``account_wait`` written is a wait for an
        account, which ``account_waited_seconds`` counts: its ``since`` is set
        from the database's clock in the same statement, the clock
        :meth:`claim_account_wait` subtracts it from (migration 160).
        """
        valid = {k: v for k, v in fields.items() if k in _UPDATABLE_FIELDS}
        if expected_status is not None and "status" not in valid:
            raise ValueError(f"job {job_id}: expected_status names what a status write replaces; this write has none")
        if not valid:
            return

        new_status = valid.get("status")
        current_status: str | None = None

        if new_status is not None:
            # Pre-read current status for transition validation and CAS guard.
            row = await self._db.fetchrow("SELECT status FROM jobs WHERE job_id = $1", job_id)
            if row is None:
                # Job does not exist — skip silently (existing behaviour).
                return
            current_status = row["status"]
            if expected_status is not None and current_status not in expected_status:
                raise StatusTransitionConflict(
                    f"job {job_id} is {current_status}, not {', '.join(sorted(expected_status))}"
                )

            if current_status == new_status:
                # No-op: same status; still apply other fields if any.
                valid.pop("status")
                if not valid:
                    logger.debug("job_status_update_noop", job_id=job_id, status=new_status)
                    return
                # Fall through to update remaining fields without status CAS.
                new_status = None

            else:
                allowed = VALID_JOB_TRANSITIONS.get(current_status, set())
                if new_status not in allowed and not _fails_before_start(
                    current_status, new_status, before_start=before_start
                ):
                    logger.warning(
                        "invalid_job_status_transition",
                        job_id=job_id,
                        current=current_status,
                        requested=new_status,
                        allowed=sorted(allowed),
                    )
                    raise ValueError(
                        f"Invalid job status transition: {current_status} -> {new_status}. Allowed: {sorted(allowed)}"
                    )

        # Build SET clause for all fields in valid.
        sets: list[str] = []
        args: list[Any] = [job_id]
        idx = 2
        for key, value in valid.items():
            if key == "account_wait" and count_account_wait and value is not None:
                sets.append(f"account_wait = jsonb_set(${idx}::jsonb, '{{since}}', to_jsonb(NOW()))")
            else:
                sets.append(f"{key} = ${idx}")
            args.append(value)
            idx += 1

        # #280: storing a PR URL is the first delivery fact — the job has an
        # open PR until merge sync learns otherwise. Only ever lifts `none`,
        # so a late pr_url write cannot undo a recorded merge or close.
        if valid.get("pr_url"):
            sets.append("delivery_state = CASE WHEN delivery_state = 'none' THEN 'pr_open' ELSE delivery_state END")

        # RAV-1271: structural invariant — a job can never enter a terminal
        # status without finished_at (an ask_user routing bug once produced
        # status=completed / finished_at=NULL rows that no dashboard bucket
        # or retention query could classify). Callers that forget the
        # timestamp get it stamped here; COALESCE keeps any existing value.
        if new_status is not None and new_status in _TERMINAL_STATUSES and "finished_at" not in valid:
            from datetime import UTC, datetime

            sets.append(f"finished_at = COALESCE(finished_at, ${idx})")
            args.append(datetime.now(UTC))
            idx += 1

        if not sets:
            return

        if new_status is not None:
            # CAS: add WHERE status=$current_status to detect concurrent updates.
            args.append(current_status)
            result_row = await self._db.fetchrow(
                f"UPDATE jobs SET {', '.join(sets)} WHERE job_id = $1 AND status = ${idx} RETURNING {_FINISHED_COLUMNS}",
                *args,
            )
            if result_row is None:
                raise StatusTransitionConflict(
                    f"job {job_id}: expected status={current_status!r}; "
                    "not found or status already changed by concurrent writer"
                )
            if new_status in _TERMINAL_STATUSES:
                self._count_finished(result_row)
        elif expected_status is not None:
            # A same-status write that names what it may replace (#600): a compare-and-swap on the status checked
            # above, as a status change is, so the job cannot leave it in between.
            args.append(current_status)
            written = await self._db.fetchval(
                f"UPDATE jobs SET {', '.join(sets)} WHERE job_id = $1 AND status = ${idx} RETURNING job_id",
                *args,
            )
            if written is None:
                raise StatusTransitionConflict(
                    f"job {job_id}: expected status={current_status!r}; status already changed by concurrent writer"
                )
        else:
            # No status change — plain UPDATE without CAS guard.
            await self._db.execute(
                f"UPDATE jobs SET {', '.join(sets)} WHERE job_id = $1",
                *args,
            )

    async def cas_transition_on_conn(
        self,
        conn: Any,
        job_id: str,
        new_status: str,
        expected_from: set[str],
    ) -> bool:
        """CAS status transition usable inside an external transaction (RAV-1063).

        ``update()`` always goes through the pool, so callers that must change
        status atomically with other writes (e.g. ``_handle_needs_info``'s
        input INSERTs) previously fell back to raw SQL — bypassing both the
        transition table and the CAS guard. This helper brings the lifecycle
        rules to their connection.

        Validates that ``new_status`` is a legal transition from every state
        in ``expected_from`` (ValueError otherwise — a programmer error, not
        a race). The UPDATE matches rows already in ``new_status`` too, so
        re-entry is an idempotent success. Returns False when no row matched:
        the job is missing or a concurrent writer moved it to a state outside
        ``expected_from`` — the caller decides whether that aborts its
        transaction.
        """
        for from_status in expected_from:
            allowed = VALID_JOB_TRANSITIONS.get(from_status, set())
            if new_status not in allowed:
                raise ValueError(
                    f"Invalid job status transition: {from_status} -> {new_status}. Allowed: {sorted(allowed)}"
                )
        # RAV-1271: same terminal-status invariant as update() — entering a
        # terminal status stamps finished_at (COALESCE keeps existing values).
        stamp = ", finished_at = COALESCE(finished_at, now())" if new_status in _TERMINAL_STATUSES else ""
        row = await conn.fetchrow(
            f"UPDATE jobs SET status = $2{stamp} "
            "WHERE job_id = $1 AND (status = ANY($3::text[]) OR status = $2) "
            "RETURNING job_id",
            job_id,
            new_status,
            sorted(expected_from),
        )
        if row is None:
            logger.warning(
                "job_cas_transition_unmatched",
                job_id=job_id,
                requested=new_status,
                expected_from=sorted(expected_from),
            )
            return False
        return True

    async def fail_orphaned(
        self,
        error_code: str,
        error_message: str,
        *,
        never_started_message: str,
        keep: Collection[str] = (),
        interrupted_code: str | None = None,
        interrupted_message: str | None = None,
    ) -> list[str]:
        """Boot-time reconciliation: fail every job left running/pending by a
        previous orchestrator lifecycle, except the ``keep`` ids boot is
        recovering (#307). Returns the affected job ids.

        A ``pending`` job never started: it may have waited for a run slot
        (MAX_RUNNING_JOBS, #583) for a long time. It gets
        ``never_started_message`` so its row does not claim it was running.
        A ``running`` job a drain stopped (``interrupted_at`` set) gets
        ``interrupted_code`` / ``interrupted_message`` when given, so a
        deploy-killed job reads as one.

        Deliberately set-based and outside per-row transition validation (a
        runtime write takes pending -> failed only when it says the job never
        started, #588): at startup nothing races, and the WHERE clause is its
        own from-state guard. Lives here so
        the lifecycle knowledge stays in the repository layer (RAV-1063).

        Being raw SQL, it carries the terminal-status invariant itself
        (RAV-1271): a failed row gets ``finished_at`` (#345). Without it an orphaned job
        had no duration, so the job-duration histogram never saw it.
        """
        rows = await self._db.fetch(
            """
            UPDATE jobs
            SET status = 'failed',
                error_message = CASE
                    WHEN status = 'pending' THEN $3
                    WHEN interrupted_at IS NOT NULL AND $5::text IS NOT NULL THEN $6
                    ELSE $1 END,
                error_code = CASE
                    WHEN status = 'running' AND interrupted_at IS NOT NULL AND $5::text IS NOT NULL THEN $5
                    ELSE $2 END,
                finished_at = COALESCE(finished_at, NOW())
            WHERE status IN ('running', 'pending')
              AND NOT (job_id = ANY($4::text[]))
            RETURNING job_id, status, pipeline_template, error_code, created_at, started_at, finished_at
            """,
            error_message,
            error_code,
            never_started_message,
            list(keep),
            interrupted_code,
            interrupted_message or error_message,
        )
        for row in rows:
            self._count_finished(row)
        return [r["job_id"] for r in rows]

    async def fail_jobs(self, job_ids: Collection[str], error_code: str, error_message: str) -> list[str]:
        """Boot-time: fail these in-flight jobs with one code and message.

        Set-based like :meth:`fail_orphaned`, for the jobs boot will not
        recover for a reason of its own (``ERR_RESUME_LIMIT``, #307).
        """
        if not job_ids:
            return []
        rows = await self._db.fetch(
            f"""
            UPDATE jobs
            SET status = 'failed', error_code = $2, error_message = $3,
                finished_at = COALESCE(finished_at, NOW())
            WHERE job_id = ANY($1::text[]) AND status IN ('running', 'pending')
            RETURNING {_FINISHED_COLUMNS}
            """,
            list(job_ids),
            error_code,
            error_message,
        )
        for row in rows:
            self._count_finished(row)
        return [r["job_id"] for r in rows]

    async def inflight_for_recovery(self) -> list[dict[str, Any]]:
        """The jobs a previous orchestrator left ``running`` or ``pending``,
        with what boot recovery decides on (#307)."""
        rows = await self._db.fetch(
            """
            SELECT job_id, status, pipeline_template, issue_id, launch, interrupted_at, resume_attempts
            FROM jobs
            WHERE status IN ('running', 'pending')
            ORDER BY created_at
            """
        )
        return [dict(r) for r in rows]

    async def inflight_for_recovery_readable(self) -> tuple[list[dict[str, Any]], list[str]]:
        """:meth:`inflight_for_recovery` after it raised ``StoredValueTooDeep`` (#527): each row's ``launch``
        read alone, so one row too deep to read leaves the others to recover; and the ids of those that could
        not be read, which boot fails."""
        rows = await self._db.fetch(
            """
            SELECT job_id, status, pipeline_template, issue_id, launch::text AS launch, interrupted_at,
                   resume_attempts
            FROM jobs
            WHERE status IN ('running', 'pending')
            ORDER BY created_at
            """
        )
        readable: list[dict[str, Any]] = []
        unreadable: list[str] = []
        for row in rows:
            job = dict(row)
            try:
                job["launch"] = read_jsonb_text(job["launch"]) if job["launch"] is not None else None
            except StoredValueTooDeep:
                unreadable.append(str(job["job_id"]))
                continue
            readable.append(job)
        return readable, unreadable

    async def begin_recovery(self, job_ids: Collection[str], *, counted: Collection[str]) -> list[str]:
        """Take these in-flight jobs back at boot (#307).

        Clears the drain stamp, so the next stop is judged on its own, and
        spends one ``resume_attempts`` on each ``counted`` job (its last stop
        was unclean). Returns the ids still in flight.
        """
        if not job_ids:
            return []
        rows = await self._db.fetch(
            """
            UPDATE jobs
            SET interrupted_at = NULL,
                resume_attempts = resume_attempts + CASE WHEN job_id = ANY($2::text[]) THEN 1 ELSE 0 END
            WHERE job_id = ANY($1::text[]) AND status IN ('running', 'pending')
            RETURNING job_id
            """,
            list(job_ids),
            list(counted),
        )
        return [r["job_id"] for r in rows]

    async def mark_interrupted(self, job_ids: Collection[str]) -> list[str]:
        """Stamp ``interrupted_at`` on the jobs a drain stopped or deferred
        (#307). Only jobs still in flight; returns their ids."""
        if not job_ids:
            return []
        rows = await self._db.fetch(
            """
            UPDATE jobs SET interrupted_at = NOW()
            WHERE job_id = ANY($1::text[]) AND status IN ('running', 'pending')
            RETURNING job_id
            """,
            list(job_ids),
        )
        return [r["job_id"] for r in rows]

    async def account_waiting(self) -> list[dict[str, Any]]:
        """The jobs parked to wait for an LLM account (migration 116), oldest first."""
        rows = await self._db.fetch(
            """
            SELECT job_id, issue_id, repo, status, pipeline_template, launch, account_wait
            FROM jobs
            WHERE status = 'paused' AND account_wait IS NOT NULL
            ORDER BY created_at
            """
        )
        return [dict(r) for r in rows]

    async def claim_pause(self, job_id: str) -> bool:
        """Take a paused job for its resume: ``paused`` to ``running`` in one statement (#470).

        Only one caller wins: a second resume of the same pause, sent before
        the first has run, finds the job ``running`` and is refused, instead of
        running the same checkpoint a second time. A job parked for its account
        (``account_wait``) is the account-wait loop's, which claims it with
        :meth:`claim_account_wait`.
        """
        row = await self._db.fetchrow(
            """
            UPDATE jobs SET status = 'running'
            WHERE job_id = $1 AND status = 'paused' AND account_wait IS NULL
            RETURNING job_id
            """,
            job_id,
        )
        return row is not None

    async def claim_expired_pause(self, job_id: str) -> bool:
        """Atomically expire a paused job only while ``account_wait IS NULL`` (#892).

        Mirrors :meth:`claim_pause`: a job that was resumed and immediately
        re-parked on an account wait between the reaper's SELECT and UPDATE is
        refused instead of expired. Stamps ``finished_at`` (#345) and updates
        the finished-job metrics.
        """
        row = await self._db.fetchrow(
            f"""
            UPDATE jobs SET status = 'expired', finished_at = COALESCE(finished_at, NOW())
            WHERE job_id = $1 AND status = 'paused' AND account_wait IS NULL
            RETURNING {_FINISHED_COLUMNS}
            """,
            job_id,
        )
        if row is None:
            return False
        self._count_finished(row)
        return True

    async def claim_expired_awaiting_input(self, job_id: str) -> bool:
        """Atomically expire an ``awaiting_input`` job past its TTL (#892).

        CAS ``awaiting_input -> expired`` so a concurrent human answer/resume
        racing the reaper cannot lose its sandbox. Stamps ``finished_at`` and
        updates finished-job metrics.
        """
        row = await self._db.fetchrow(
            f"""
            UPDATE jobs SET status = 'expired', finished_at = COALESCE(finished_at, NOW())
            WHERE job_id = $1 AND status = 'awaiting_input'
            RETURNING {_FINISHED_COLUMNS}
            """,
            job_id,
        )
        if row is None:
            return False
        self._count_finished(row)
        return True

    async def claim_wedged_running(
        self,
        job_id: str,
        *,
        error_code: str,
        error_message: str,
        max_wall_hours: int | None = None,
    ) -> bool:
        """Atomically fail a wedged ``running`` job past the wall-clock watchdog (#892).

        CAS ``running -> failed`` (re-checking ``updated_at`` when
        ``max_wall_hours`` is provided) so a job that legitimately progressed or
        completed right before the watchdog sweep is never overwritten.
        """
        if max_wall_hours is not None:
            row = await self._db.fetchrow(
                f"""
                UPDATE jobs
                SET status = 'failed',
                    error_code = $2,
                    error_message = $3,
                    finished_at = COALESCE(finished_at, NOW())
                WHERE job_id = $1
                  AND status = 'running'
                  AND updated_at < NOW() - INTERVAL '1 hour' * $4
                RETURNING {_FINISHED_COLUMNS}
                """,
                job_id,
                error_code,
                error_message,
                max_wall_hours,
            )
        else:
            row = await self._db.fetchrow(
                f"""
                UPDATE jobs
                SET status = 'failed',
                    error_code = $2,
                    error_message = $3,
                    finished_at = COALESCE(finished_at, NOW())
                WHERE job_id = $1 AND status = 'running'
                RETURNING {_FINISHED_COLUMNS}
                """,
                job_id,
                error_code,
                error_message,
            )
        if row is None:
            return False
        self._count_finished(row)
        return True

    async def claim_answer_wait(self, job_id: str) -> bool:
        """Take a job waiting for its answers for its resume: ``awaiting_input`` to ``running`` in one statement (#499).

        Only one caller wins, as with :meth:`claim_pause`: two answers given at
        once (or an answer and an inbound reply) each find no blocking question
        left, and only the first to claim resumes the job.
        """
        row = await self._db.fetchrow(
            """
            UPDATE jobs SET status = 'running'
            WHERE job_id = $1 AND status = 'awaiting_input'
            RETURNING job_id
            """,
            job_id,
        )
        return row is not None

    async def claim_account_wait(self, job_id: str) -> bool:
        """Take a parked job back for its account wait to end: ``paused`` to
        ``running`` and the wait cleared, in one statement, so two takers
        cannot both go on with it. A restart after this finds it ``running``
        and recovers it like any other (#307).

        The same statement adds the time since the job was parked (the wait's
        ``since``, set by the database when it parked the job, :meth:`update`'s
        ``count_account_wait``) to ``account_waited_seconds`` (migration 160),
        which ``account_wait.max_total_wait_seconds`` bounds. A wait with no
        ``since`` (for example, one from before that release) adds nothing."""
        row = await self._db.fetchrow(
            """
            UPDATE jobs SET status = 'running', account_wait = NULL,
                account_waited_seconds = account_waited_seconds + COALESCE(
                    GREATEST(0, CEIL(EXTRACT(EPOCH FROM NOW() - (account_wait->>'since')::timestamptz)))::integer, 0
                )
            WHERE job_id = $1 AND status = 'paused' AND account_wait IS NOT NULL
            RETURNING job_id
            """,
            job_id,
        )
        return row is not None

    async def record_launch(self, job_id: str, launch: dict[str, Any]) -> None:
        """Store what starting this job again takes (#307): the runner kind
        and its arguments, JSON-shaped. Boot launches a ``pending`` job, or a
        ``running`` one whose graph never began, from it."""
        await self._db.execute("UPDATE jobs SET launch = $2 WHERE job_id = $1", job_id, launch)

    async def increment_cost(self, job_id: str, cost_delta: float) -> None:
        """Atomically add cost_delta to total_cost_usd."""
        await self._db.execute(
            "UPDATE jobs SET total_cost_usd = total_cost_usd + $2 WHERE job_id = $1",
            job_id,
            cost_delta,
        )

    async def append_log_event(self, job_id: str, event: dict[str, Any]) -> int:
        """Append a pipeline event to the job_logs table.

        Returns the inserted row's ``id`` — a monotonic BIGSERIAL used as the
        event sequence number for WS replay cursoring (see Plan B1).
        """
        import json as json_mod

        row = await self._db.fetchrow(
            "INSERT INTO job_logs (job_id, stream, text, run_id, node, event_type) VALUES ($1, $2, $3, $4, $5, $6) RETURNING id",
            job_id,
            "pipeline",
            json_mod.dumps(event, default=str),
            _text_or_none(event.get("run_id")),
            _text_or_none(event.get("node")),
            _text_or_none(event.get("type")),
        )
        assert row is not None, "INSERT ... RETURNING must return a row"
        return int(row["id"])

    async def run_events(self, run_id: str, event_types: Sequence[str]) -> list[dict[str, Any]]:
        """The events of one agent run of these types, in the order they were kept (#694). A ``tool_result`` comes back
        as its type and parent alone: where it stands is what a reader needs of it, and its content can be long. An
        event that no longer parses is skipped."""
        import json as json_mod

        rows = await self._db.fetch(
            """
            SELECT event_type,
                   CASE WHEN event_type = 'tool_result' THEN NULL ELSE text END AS text,
                   CASE WHEN event_type = 'tool_result' AND text IS JSON OBJECT
                        THEN text::jsonb->>'parent_tool_use_id' END AS parent
              FROM job_logs WHERE run_id = $1 AND event_type = ANY($2::text[]) ORDER BY id
            """,
            run_id,
            list(event_types),
        )
        events: list[dict[str, Any]] = []
        for row in rows:
            if row["event_type"] == "tool_result":
                events.append({"type": row["event_type"], "parent_tool_use_id": row["parent"]})
                continue
            try:
                event = json_mod.loads(row["text"])
            except (TypeError, ValueError):
                continue
            if isinstance(event, dict):
                events.append(event)
        return events

    async def tool_results(self, job_id: str, tool_name: str, *, limit: int = 100) -> list[tuple[str, bool]]:
        """What this tool answered the job's agents, oldest first: each kept text, and whether it was cut short.

        Paired by the call's id within its run, so another tool's output is
        never taken for this one's; errors are left out. The events are
        redacted and cut when they are kept (``events.TOOL_RESULT_CAP``).
        """
        import json as json_mod

        # Decoded here, not in SQL: jsonb refuses a NUL or a lone surrogate, and one such event would hide the rest.
        rows = await self._db.fetch(
            """
            SELECT run_id, event_type, text FROM job_logs
             WHERE job_id = $1
               AND (event_type = 'tool_result' OR (event_type = 'tool_call' AND strpos(text, $2) > 0))
             ORDER BY id
            """,
            job_id,
            tool_name,
        )
        calls: set[tuple[str | None, str]] = set()
        results: list[tuple[str, bool]] = []
        for row in rows:
            try:
                event = json_mod.loads(row["text"])
            except (TypeError, ValueError, RecursionError):
                continue
            if not isinstance(event, dict):
                continue
            call = (row["run_id"], str(event.get("tool_id")))
            if row["event_type"] == "tool_call":
                if event.get("tool_name") == tool_name:
                    calls.add(call)
            elif call in calls and event.get("is_error") is False:
                results.append((str(event.get("content") or ""), bool(event.get("truncated"))))
        return results[:limit]

    async def fetch_active_sandbox_containers(self) -> set[str]:
        """Return the set of `sandbox-<job_id>` container names that back
        currently-active jobs (any non-terminal status).

        Used by ContainerReaper to avoid destroying live work.
        """
        rows = await self._db.fetch(
            "SELECT job_id FROM jobs WHERE status IN ('pending', 'running', 'awaiting_input', 'paused')"
        )
        return {f"sandbox-{row['job_id']}" for row in rows}

    async def live_job_repos(self) -> set[str]:
        """The repos with a job not yet released (any status outside RELEASED_JOB_STATUSES)."""
        rows = await self._db.fetch(
            "SELECT DISTINCT repo FROM jobs WHERE status <> ALL($1::text[])",
            sorted(str(status) for status in RELEASED_JOB_STATUSES),
        )
        return {row["repo"] for row in rows}

    async def fetch_statuses(self, job_ids: list[str]) -> dict[str, str]:
        """Return ``{job_id: status}`` for the given ids that have a row.

        Ids with no ``jobs`` row are absent from the result — the volume
        reaper (#274) relies on that to tell "terminal" from "unknown".
        """
        if not job_ids:
            return {}
        rows = await self._db.fetch(
            "SELECT job_id, status FROM jobs WHERE job_id = ANY($1::text[])",
            job_ids,
        )
        return {row["job_id"]: row["status"] for row in rows}

    async def queue_summary(self, repos: Sequence[str] | None = None) -> dict[str, int]:
        """Return per-status counts for currently-active jobs.

        Used by GET /api/v1/queue. Statuses returned:
        - pending: jobs not yet started
        - running: jobs currently executing
        - awaiting_input: jobs paused on user questions
        - paused: jobs paused by the reaper or operator

        ``repos`` (lower-cased slugs) counts only the jobs working on those repositories; None counts every job.
        """
        rows = await self._db.fetch(
            "SELECT status, COUNT(*) AS n FROM jobs "
            "WHERE status IN ('pending', 'running', 'awaiting_input', 'paused') "
            f"AND ($1::text[] IS NULL OR lower({job_repository_sql()}) = ANY($1::text[])) "
            "GROUP BY status",
            None if repos is None else list(repos),
        )
        result = {"pending": 0, "running": 0, "awaiting_input": 0, "paused": 0}
        for row in rows:
            result[row["status"]] = int(row["n"])
        return result

    async def get_log_events(
        self,
        job_id: str,
        stream: str = "pipeline",
        limit: int = 500,
        since_seq: int = 0,
    ) -> list[dict[str, Any]]:
        """Get pipeline events for a job, ordered chronologically by seq id.

        ``since_seq=N`` filters to rows with ``id > N`` — used as the WS replay
        cursor so reconnecting clients only get events they haven't seen.
        Ordering is by ``id`` (monotonic) rather than ``created_at`` (can tie).
        """
        import json as json_mod

        rows = await self._db.fetch(
            """
            SELECT * FROM job_logs
            WHERE job_id = $1 AND stream = $2 AND id > $3
            ORDER BY id ASC
            LIMIT $4
            """,
            job_id,
            stream,
            since_seq,
            limit,
        )
        result = []
        for r in rows:
            row_dict = dict(r)
            try:
                row_dict["payload"] = json_mod.loads(row_dict.get("text", "{}"))
            except (json_mod.JSONDecodeError, TypeError):
                row_dict["payload"] = {"type": "raw", "message": row_dict.get("text", "")}
            result.append(row_dict)
        return result
