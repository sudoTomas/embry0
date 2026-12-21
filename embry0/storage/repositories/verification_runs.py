"""verification_runs: one row per run of a repository's check on a head a job pushed (spec 2026-12-10, section 10).

The engine (:mod:`embry0.workflows.verification_runs.engine`) is the only
writer. A row is written ``queued`` before the backend is asked, so a crash
between the two leaves a row the engine finds again; it moves to
``dispatched`` with the backend's handle, to ``running`` when the backend
says the command started, and to one ended status once. Every move out of
an active status is conditional on the row still being active, so two
writers (a job's waiter and the engine superseding or cancelling its run)
end a row once: the first wins, the second learns it lost.

A run asked to stop is ``stopping`` (migration 171) until its backend shows
it ended or its deadline passes: its end waits in ``report.stopping`` and is
recorded then (:meth:`VerificationRunsRepository.finish` from ``stopping``).
It is no longer the branch's active run, so a newer one can start.

The table holds what the engine needs to stay honest without trusting its
own code (migrations 165 and 171): at most one active run per repository and
branch, one row per external run, ``reason`` exactly on ``error``,
``finished_at`` exactly on an ended run.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

import asyncpg

from embry0.storage.database import DatabasePool
from embry0.storage.repo_renames import repo_slug_variants
from embry0.workflows.verification_runs.backend import ACTIVE_STATUSES, LIVE_STATUSES

#: The statuses of the branch's live run, as the table's own SQL names them (migration 165, pinned by its test).
ACTIVE: tuple[str, ...] = ACTIVE_STATUSES
#: The statuses of a run that has not ended: the active ones and ``stopping`` (migration 171).
LIVE: tuple[str, ...] = LIVE_STATUSES

#: A stopping run made active again, in the status it had, its stop and its supersede forgotten.
_RESUME = """
    UPDATE verification_runs SET
        status = report -> 'stopping' ->> 'was',
        report = report - 'stopping' - 'superseded_by' - 'superseded_on'
    WHERE id = $1 AND status = 'stopping' AND report -> 'stopping' ->> 'was' = ANY($2::text[]) AND deadline_at > $3
        AND (report -> 'stopping' ->> 'abandoned') IS DISTINCT FROM 'true'
"""

_COLUMNS = (
    "id, job_id, repo, branch, head_sha, base_branch, pr_number, backend, command_digest, round, attempt, "
    "status, reason, exit_code, external_id, external_url, queued_at, started_at, finished_at, deadline_at, "
    "output_tail, failing_tests, report, status_posted"
)
#: Every column but the code-bearing ones (``output_tail``, ``failing_tests``, ``report``): what a list reads.
_SUMMARY_COLUMNS = (
    "id, job_id, repo, branch, head_sha, base_branch, pr_number, backend, command_digest, round, attempt, "
    "status, reason, exit_code, external_id, external_url, queued_at, started_at, finished_at, deadline_at, "
    "status_posted"
)


def _context(alias: str = "") -> str:
    """The status context a run's kept section names, empty for none, as SQL over the table ``alias`` (``"v."``)."""
    return f"coalesce({alias}report -> 'request' -> 'settings' ->> 'status_context', '')"


def _unwritten(alias: str = "") -> str:
    """A run just inserted, whose request (and so its context) is not written yet, as SQL over ``alias``. Only while
    it is queued: a run that ended without one (its request's write failed) never says what a head shows."""
    return f"({alias}report -> 'request' IS NULL AND {alias}status = 'queued')"


@dataclass(frozen=True)
class NewRun:
    """A run as the engine writes it first: ``queued``, before its backend is asked."""

    id: str
    job_id: str
    repo: str
    branch: str
    head_sha: str
    base_branch: str
    pr_number: int | None
    backend: str
    command_digest: str
    round: int
    attempt: int
    queued_at: datetime
    deadline_at: datetime


class VerificationRunsRepository:
    def __init__(self, db: DatabasePool) -> None:
        self._db = db

    async def insert(self, run: NewRun) -> None:
        """Write ``run`` as ``queued``. Raises asyncpg's ``UniqueViolationError`` while another run of its repository
        and branch is active (D11): the caller supersedes that one first."""
        await self._db.execute(
            """
            INSERT INTO verification_runs (
                id, job_id, repo, branch, head_sha, base_branch, pr_number, backend, command_digest,
                round, attempt, status, queued_at, deadline_at
            )
            VALUES ($1, $2, lower($3), $4, $5, $6, $7, $8, $9, $10, $11, 'queued', $12, $13)
            """,
            run.id,
            run.job_id,
            run.repo,
            run.branch,
            run.head_sha,
            run.base_branch,
            run.pr_number,
            run.backend,
            run.command_digest,
            run.round,
            run.attempt,
            run.queued_at,
            run.deadline_at,
        )

    async def insert_ended(
        self, run: NewRun, *, status: str, reason: str | None, report: Mapping[str, Any] | None = None
    ) -> None:
        """Write ``run`` as already ended, at its queue time: a run that ended before any backend was asked (the
        head moved, the section refused it). It never was the branch's active run, so it supersedes nothing."""
        await self._db.execute(
            """
            INSERT INTO verification_runs (
                id, job_id, repo, branch, head_sha, base_branch, pr_number, backend, command_digest,
                round, attempt, status, reason, queued_at, finished_at, deadline_at, report
            )
            VALUES ($1, $2, lower($3), $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, $14, $14, $15, $16::jsonb)
            """,
            run.id,
            run.job_id,
            run.repo,
            run.branch,
            run.head_sha,
            run.base_branch,
            run.pr_number,
            run.backend,
            run.command_digest,
            run.round,
            run.attempt,
            status,
            reason,
            run.queued_at,
            run.deadline_at,
            dict(report or {}),
        )

    async def keep_verify_repository(self, repo: str, github_id: int) -> int:
        """The GitHub id kept for the verify repository ``repo`` (spec 2026-12-10, section 17): the one first given,
        which this records when none is kept. One per slug, whichever verify credential read it: a slug can come to
        name another repository; the id cannot. Concurrent first writers agree: the first commit wins."""
        row = await self._db.fetchrow(
            """
            INSERT INTO verification_verify_repositories (repo, github_id) VALUES ($1, $2)
            ON CONFLICT (repo) DO UPDATE SET repo = EXCLUDED.repo
            RETURNING github_id
            """,
            repo.lower(),
            github_id,
        )
        if row is None:  # an upsert always returns its row
            raise RuntimeError(f"no verify repository kept for {repo}")
        return int(row["github_id"])

    async def is_verify_repository_id(self, github_id: Any, names: Collection[str]) -> bool:
        """Whether ``github_id`` is the GitHub id kept for one of ``names``, the verify repositories the settings name
        now, under any of their ``REPO_RENAMES`` spellings and in any letter case (spec 2026-12-10, section 17): a
        renamed verify repository's deliveries keep its id, and an id kept under an old name an operator declared is
        the same repository's. Only for those names: an id kept for a name no setting gives any more (a mistyped one
        corrected, a verify repository replaced) is an ordinary repository's again."""
        if isinstance(github_id, bool) or not isinstance(github_id, int) or github_id <= 0 or not names:
            return False
        spellings = {variant.lower() for name in names for variant in (name, *repo_slug_variants(name))}
        return bool(
            await self._db.fetchval(
                "SELECT EXISTS (SELECT 1 FROM verification_verify_repositories WHERE github_id = $1 AND repo = ANY($2))",
                github_id,
                sorted(spellings),
            )
        )

    async def kept_verify_repository(self, repo: str) -> int | None:
        """The GitHub id kept for the verify repository ``repo``, if any (:meth:`keep_verify_repository`)."""
        row = await self._db.fetchrow(
            "SELECT github_id FROM verification_verify_repositories WHERE repo = $1", repo.lower()
        )
        return int(row["github_id"]) if row is not None else None

    async def get(self, run_id: str) -> dict[str, Any] | None:
        row = await self._db.fetchrow(f"SELECT {_COLUMNS} FROM verification_runs WHERE id = $1", run_id)
        return dict(row) if row else None

    async def for_attempt(
        self, *, job_id: str, head_sha: str, command_digest: str, round: int, attempt: int
    ) -> dict[str, Any] | None:
        """The run of this job, head, command, round and attempt, newest first: what a node that runs again after a
        restart or a resume finds, to re-attach to it or reuse its verdict instead of starting another."""
        row = await self._db.fetchrow(
            f"""
            SELECT {_COLUMNS} FROM verification_runs
            WHERE job_id = $1 AND head_sha = $2 AND command_digest = $3 AND round = $4 AND attempt = $5
            ORDER BY queued_at DESC, id DESC LIMIT 1
            """,
            job_id,
            head_sha,
            command_digest,
            round,
            attempt,
        )
        return dict(row) if row else None

    async def active_on_branch(self, repos: Collection[str], branch: str) -> list[dict[str, Any]]:
        """The active runs of ``branch`` under any of ``repos`` (a repository's current slug and its old ones)."""
        rows = await self._db.fetch(
            f"""
            SELECT {_COLUMNS} FROM verification_runs
            WHERE repo = ANY($1::text[]) AND branch = $2 AND status = ANY($3::text[])
            ORDER BY queued_at, id
            """,
            sorted({r.lower() for r in repos}),
            branch,
            list(ACTIVE),
        )
        return [dict(r) for r in rows]

    async def active_of_job(self, job_id: str) -> list[dict[str, Any]]:
        rows = await self._db.fetch(
            f"SELECT {_COLUMNS} FROM verification_runs WHERE job_id = $1 AND status = ANY($2::text[]) "
            "ORDER BY queued_at, id",
            job_id,
            list(ACTIVE),
        )
        return [dict(r) for r in rows]

    async def stopping(self, run_id: str, end: Mapping[str, Any]) -> bool:
        """An active run asked to stop: ``stopping``, with the end it records once stopped in ``report.stopping``
        (and the status it had, for :meth:`end_unstarted`). False when it is no longer active: another writer ended it, or
        asked it to stop, first."""
        result = await self._db.execute(
            "UPDATE verification_runs SET status = 'stopping', report = report || jsonb_build_object('stopping', "
            "$2::jsonb || jsonb_build_object('was', status)) WHERE id = $1 AND status = ANY($3::text[])",
            run_id,
            dict(end),
            list(ACTIVE),
        )
        return result.endswith(" 1")

    async def abandon(self, run_id: str) -> bool:
        """The run's own waiter gives up on it while it is stopping for a newer run whose start is still being asked
        for (its deadline passed): marked so, a refusal of that start can no longer give it back, live with nobody
        waiting on it (:meth:`end_unstarted` refuses it). The row's lock orders the two writes. False when the run is
        no longer stopping: given back first, or ended."""
        result = await self._db.execute(
            "UPDATE verification_runs SET report = jsonb_set(report, '{stopping,abandoned}', 'true'::jsonb) "
            "WHERE id = $1 AND status = 'stopping'",
            run_id,
        )
        return result.endswith(" 1")

    async def abandon_job(self, job_id: str) -> None:
        """Every run of a cancelled job still stopping, marked as :meth:`abandon` marks one: its waiter is gone with
        its job, so a refusal of the start that asked it to stop must stop it, never give it back. The rows are locked
        in id order, as :meth:`end_unstarted` locks its own: in the order they are found, a give-back holding one of
        them and waiting for another would deadlock with this."""
        await self._db.execute(
            "UPDATE verification_runs SET report = jsonb_set(report, '{stopping,abandoned}', 'true'::jsonb) "
            "WHERE id IN (SELECT id FROM verification_runs WHERE job_id = $1 AND status = 'stopping' ORDER BY id FOR UPDATE)",
            job_id,
        )

    async def stopping_for(self, run_id: str) -> list[dict[str, Any]]:
        """The runs stopping because ``run_id`` superseded them, as their stopping write records it
        (``report.stopping.by``): what a start that failed asked to stop, its own list of them lost with the failure.
        Never by ``report.superseded_by``, which the supersede notes before its stopping write and keeps when that
        write loses to another writer."""
        rows = await self._db.fetch(
            f"SELECT {_COLUMNS} FROM verification_runs WHERE status = 'stopping' AND report -> 'stopping' ->> 'by' = $1",
            run_id,
        )
        return [dict(r) for r in rows]

    async def end_unstarted(
        self,
        run_id: str,
        *,
        reason: str | None,
        finished_at: datetime,
        report: Mapping[str, Any],
        restore: Collection[str],
        status: str = "error",
    ) -> list[str]:
        """End a run whose start its backend refused (``error``, ``reason``; or ``cancelled``, with no reason) and give
        the branch back to the runs it asked to stop (``restore``), in one transaction, so no reader sees those runs
        stopping for a newer run that already ended. The run ends whether it is active or stopping for a still newer
        run: it ran nothing either way, and a refusal of that newer one must not give it back. The ids restored; a
        run another writer ended meanwhile, one whose branch another run took, one past its deadline at
        ``finished_at``, or one its waiter gave up on (:meth:`abandon`), is left stopping, for the caller to stop:
        nobody would wait on it."""
        restored: list[str] = []
        async with self._db.transaction() as conn:
            # Every row this writes, locked first and in one order: two refusals at once (each ending its own run and
            # giving back the other's) otherwise wait on each other, one on a row, one on the branch's active index.
            await conn.execute(
                "SELECT 1 FROM verification_runs WHERE id = ANY($1::text[]) ORDER BY id FOR UPDATE",
                sorted({run_id, *restore}),
            )
            await conn.execute(
                """
                UPDATE verification_runs SET status = $6, reason = $2, report = report || $3::jsonb,
                    finished_at = $4
                WHERE id = $1 AND status = ANY($5::text[])
                """,
                run_id,
                reason if status == "error" else None,
                dict(report),
                finished_at,
                list(LIVE),
                status,
            )
            for old_id in restore:
                try:
                    # A savepoint, rolled back when another run took the branch: that one stays the branch's run, this
                    # one stays stopping, and the transaction goes on. Caught outside the savepoint's block, so the
                    # savepoint is rolled back, not released in an aborted transaction.
                    async with conn.transaction():
                        result = await conn.execute(_RESUME, old_id, list(ACTIVE), finished_at)
                except asyncpg.UniqueViolationError:
                    continue
                if result.endswith(" 1"):
                    restored.append(old_id)
        return restored

    async def stopping_rows(self, limit: int = 100) -> list[dict[str, Any]]:
        """Runs asked to stop whose stop has not ended, oldest first: what a restart left for the reconcile."""
        rows = await self._db.fetch(
            f"SELECT {_COLUMNS} FROM verification_runs WHERE status = 'stopping' ORDER BY queued_at, id LIMIT $1",
            limit,
        )
        return [dict(r) for r in rows]

    async def active_of_ended_jobs(self, ended: Collection[str], limit: int = 100) -> list[dict[str, Any]]:
        """Active runs whose job has ended (its status one of ``ended``): runs nobody waits on any more, which a
        job's cancel or end should have stopped and a restart interrupted. A run of a head with an open merge ask of
        its job is the ask's (spec 9.5: the merge approvals' sweep starts one for a head with no run, attributed to
        the ask's job, which has ended by then) and waited on by the merge approvals: it is left to them while the
        ask is open, and taken up once the ask is gone."""
        rows = await self._db.fetch(
            f"""
            SELECT {", ".join(f"v.{c.strip()}" for c in _COLUMNS.split(","))}
            FROM verification_runs v JOIN jobs j ON j.job_id = v.job_id
            WHERE v.status = ANY($1::text[]) AND j.status = ANY($2::text[])
              AND NOT EXISTS (
                SELECT 1 FROM merge_approvals m
                WHERE m.status = 'pending' AND m.job_id = v.job_id AND m.head_sha = v.head_sha
              )
            ORDER BY v.queued_at, v.id LIMIT $3
            """,
            list(ACTIVE),
            sorted({str(s) for s in ended}),
            limit,
        )
        return [dict(r) for r in rows]

    async def for_job(self, job_id: str) -> list[dict[str, Any]]:
        """Every run of a job, oldest first, without the code-bearing columns."""
        rows = await self._db.fetch(
            f"SELECT {_SUMMARY_COLUMNS} FROM verification_runs WHERE job_id = $1 ORDER BY queued_at, id", job_id
        )
        return [dict(r) for r in rows]

    async def dispatched(self, run_id: str, *, external_id: str | None, external_url: str) -> bool:
        """``queued`` → ``dispatched`` with the backend's handle. False when the row is no longer ``queued``."""
        result = await self._db.execute(
            "UPDATE verification_runs SET status = 'dispatched', external_id = $2, external_url = $3 "
            "WHERE id = $1 AND status = 'queued'",
            run_id,
            external_id,
            external_url,
        )
        return result.endswith(" 1")

    async def found(self, run_id: str, *, external_id: str, external_url: str) -> bool:
        """Name the external run an active row has none for yet (``find``). False when it ended or has one."""
        result = await self._db.execute(
            "UPDATE verification_runs SET external_id = $2, external_url = $3 "
            "WHERE id = $1 AND external_id IS NULL AND status = ANY($4::text[])",
            run_id,
            external_id,
            external_url,
            list(ACTIVE),
        )
        return result.endswith(" 1")

    async def started(self, run_id: str, *, started_at: datetime) -> bool:
        """The command started: ``running``, with its start time. False when the row is not ``queued`` or
        ``dispatched``."""
        result = await self._db.execute(
            "UPDATE verification_runs SET status = 'running', started_at = COALESCE(started_at, $2) "
            "WHERE id = $1 AND status IN ('queued', 'dispatched')",
            run_id,
            started_at,
        )
        return result.endswith(" 1")

    async def status_posted(self, run_id: str, state: str) -> None:
        """The commit status state embry0 last posted on the run's head (``status_posted``), whatever its status."""
        await self._db.execute("UPDATE verification_runs SET status_posted = $2 WHERE id = $1", run_id, state)

    async def latest_for_head(
        self, repos: Collection[str], head_sha: str, *, context: str | None = None
    ) -> dict[str, Any] | None:
        """The newest run of ``head_sha`` under any of ``repos`` (a repository's slugs), with its ``report`` but not
        its output: what merge approvals read for an ask's head (spec 9.5). With ``context``, the newest of the runs
        whose section names that status context, or that are queued with no request written yet (a run just
        inserted, whose context is not known): the one that says what the head shows under it (section 11). Newest by
        id, which sorts by when the run was made (``new_run_id``)."""
        row = await self._db.fetchrow(
            f"SELECT {_SUMMARY_COLUMNS}, report FROM verification_runs "
            "WHERE repo = ANY($1::text[]) AND head_sha = $2 "
            f"AND ($3::text IS NULL OR {_unwritten()} OR {_context()} = $3) ORDER BY id DESC LIMIT 1",
            sorted({r.lower() for r in repos}),
            head_sha,
            context,
        )
        return dict(row) if row else None

    async def owed_status_posts(
        self, ended: Collection[str], *, since: datetime, limit: int = 200
    ) -> list[dict[str, Any]]:
        """Runs whose end the forge has not taken yet (``status_posted`` still ``pending``, or none) under a status
        context, that ended at ``since`` or later and are their head's newest run under that context: the posts a
        failed try left owed (section 11). An older run of a head owes nothing under a context a newer run posts
        under, its head showing that run's state there, nor while a newer run is queued with its request not written
        yet."""
        rows = await self._db.fetch(
            f"""
            SELECT {_COLUMNS} FROM verification_runs v
            WHERE v.status = ANY($1::text[]) AND v.finished_at >= $2
              AND (v.status_posted IS NULL OR v.status_posted = 'pending')
              AND {_context("v.")} <> ''
              AND NOT EXISTS (
                SELECT 1 FROM verification_runs n WHERE n.repo = v.repo AND n.head_sha = v.head_sha AND n.id > v.id
                  AND ({_unwritten("n.")} OR {_context("n.")} = {_context("v.")})
              )
            ORDER BY v.finished_at, v.id LIMIT $3
            """,
            sorted({str(s) for s in ended}),
            since,
            limit,
        )
        return [dict(r) for r in rows]

    async def latest_status_post(self, repos: Collection[str]) -> dict[str, Any] | None:
        """The newest record of a commit status post on any run of ``repos`` (``report.status_post``) that the forge
        took or refused, or None when it took or refused none: what the readiness check says of the forge
        credential's right to post (section 11). A post that failed otherwise (a 5xx, a rate limit, no answer) says
        nothing about that right, so an older answer is read past it."""
        value = await self._db.fetchval(
            "SELECT report -> 'status_post' FROM verification_runs "
            "WHERE repo = ANY($1::text[]) AND report ? 'status_post' "
            "AND ((report -> 'status_post' ->> 'ok')::boolean IS TRUE "
            "OR (report -> 'status_post' ->> 'refused')::boolean IS TRUE "
            # A record from before posts kept ``refused``: its HTTP status says it.
            "OR (NOT (report -> 'status_post' ? 'refused') "
            "AND report -> 'status_post' ->> 'http_status' IN ('401', '403', '404'))) "
            "ORDER BY (report -> 'status_post' ->> 'at') DESC NULLS LAST, queued_at DESC LIMIT 1",
            sorted({r.lower() for r in repos}),
        )
        if isinstance(value, str):
            from embry0.storage.database import read_jsonb_text

            value = read_jsonb_text(value)
        return dict(value) if isinstance(value, Mapping) else None

    async def note(self, run_id: str, report: Mapping[str, Any]) -> None:
        """Merge ``report`` into the row's ``report``, whatever its status (``superseded_by`` before a cancel)."""
        await self._db.execute(
            "UPDATE verification_runs SET report = report || $2::jsonb WHERE id = $1", run_id, dict(report)
        )

    async def finish(
        self,
        run_id: str,
        *,
        status: str,
        finished_at: datetime,
        reason: str | None = None,
        exit_code: int | None = None,
        output_tail: str = "",
        failing_tests: Sequence[str] = (),
        report: Mapping[str, Any] | None = None,
        from_statuses: Collection[str] = ACTIVE,
    ) -> bool:
        """End a run once, from one of ``from_statuses``: the active ones for the run's waiter, ``stopping`` for the
        stop that ends a run asked to stop. False when it is in none of them: another writer ended it, or asked it to
        stop, first."""
        result = await self._db.execute(
            """
            UPDATE verification_runs SET
                status = $2, reason = $3, exit_code = $4, output_tail = $5, failing_tests = $6::jsonb,
                report = report || $7::jsonb, finished_at = $8
            WHERE id = $1 AND status = ANY($9::text[])
            """,
            run_id,
            status,
            reason,
            exit_code,
            output_tail,
            list(failing_tests),
            dict(report or {}),
            finished_at,
            list(from_statuses),
        )
        return result.endswith(" 1")

    async def active_counts(self) -> dict[tuple[str, str], int]:
        """Active runs by backend and state, where ``queued`` counts the runs not started yet (``queued`` and
        ``dispatched``) and ``running`` the rest."""
        rows = await self._db.fetch(
            """
            SELECT backend, CASE WHEN status = 'running' THEN 'running' ELSE 'queued' END AS state, count(*) AS n
            FROM verification_runs WHERE status = ANY($1::text[]) GROUP BY 1, 2
            """,
            list(ACTIVE),
        )
        return {(str(r["backend"]), str(r["state"])): int(r["n"]) for r in rows}

    async def overdue_counts(self, *, grace_seconds: int) -> dict[str, int]:
        """Runs not ended (``stopping`` too) past their ``deadline_at`` plus ``grace_seconds``, by backend: runs nobody
        ended in time."""
        rows = await self._db.fetch(
            """
            SELECT backend, count(*) AS n FROM verification_runs
            WHERE status = ANY($1::text[]) AND deadline_at + make_interval(secs => $2) < now()
            GROUP BY 1
            """,
            list(LIVE),
            grace_seconds,
        )
        return {str(r["backend"]): int(r["n"]) for r in rows}

    async def blank_code(self, *, ended_before: datetime, ended_jobs: Collection[str], dry_run: bool = False) -> int:
        """Blank the code-bearing columns (``output_tail``, ``failing_tests``, ``report``) of runs that ended before
        ``ended_before``, of jobs that have ended; the count of runs that held any. Job log retention's part
        (spec section 10)."""
        where = """
            finished_at < $1 AND job_id IN (SELECT job_id FROM jobs WHERE status = ANY($2::text[]))
            AND (output_tail <> '' OR failing_tests <> '[]'::jsonb OR report <> '{}'::jsonb)
        """
        if dry_run:
            return int(
                await self._db.fetchval(
                    f"SELECT count(*) FROM verification_runs WHERE {where}",
                    ended_before,
                    sorted({str(s) for s in ended_jobs}),
                )
                or 0
            )
        result = await self._db.execute(
            f"UPDATE verification_runs SET output_tail = '', failing_tests = '[]'::jsonb, report = '{{}}'::jsonb "
            f"WHERE {where}",
            ended_before,
            sorted({str(s) for s in ended_jobs}),
        )
        return int(result.rsplit(" ", 1)[-1] or 0)
