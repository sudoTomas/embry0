"""What merge approvals read of a verification run, and the runs they start (spec 2026-12-10, section 9.5).

For an ask on a repository whose section has a command (and says where it
runs), the CI picture gains one entry, :class:`RunCheck`, named the section's
``status_context`` (or "verification run"), from the newest run of the ask's
head: an active run is pending, a passed one passes, anything else fails. A
head with no run (a person pushed after the job ended) gets one, started by
the merge approvals' sweep and attributed to the ask's job, with no fix round;
a run that ended with no verdict is run again up to the section's
``error_retries``. The section is the job's own copy (D13), the one its
newest run kept, else the repository's as it reads now.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Final, Literal

import structlog

from embry0.settings.sections.verification_runs import VERIFICATION_RUNS, VerificationRunsSettings
from embry0.storage.repo_renames import repo_slug_variants
from embry0.workflows.verification_runs.backend import ACTIVE_STATUSES, RUN_ID, STOPPING
from embry0.workflows.verification_runs.config import configuration_refusal
from embry0.workflows.verification_runs.engine import (
    DEADLINE_SLACK,
    VerificationRunEngine,
    new_request,
    request_of,
)

logger = structlog.get_logger(__name__)

#: The entry's name when the section names no status context.
DEFAULT_NAME: Final = "verification run"


class RunRefused(Exception):
    """A person's run again that cannot start, and why (the route answers 409)."""

    def __init__(self, detail: str) -> None:
        super().__init__(detail)
        self.detail = detail


@dataclass(frozen=True)
class RunCheck:
    """The verification run's entry in an ask's CI picture."""

    name: str
    state: Literal["pending", "passed", "failed"]
    detail: str
    run_id: str = ""
    #: The run's deadline while it is active: the ask's CI wait extends to it.
    deadline: datetime | None = None
    url: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "state": self.state,
            "detail": self.detail,
            "run_id": self.run_id,
            "url": self.url,
            "deadline": self.deadline.isoformat() if self.deadline else None,
        }


@dataclass(frozen=True)
class RunAgain:
    """A person's run again: the started run's entry, and what its audit row keeps of it (spec 9.5)."""

    entry: RunCheck
    #: Whether the repository's section as it reads now, the one the run reads, differs from the job's own copy, the
    #: one the head's earlier runs were judged under.
    section_changed: bool
    #: The head's run before this one and how it ended; empty for a head with none.
    previous_run_id: str = ""
    previous_status: str = ""


def _words(row: Mapping[str, Any]) -> str:
    status = str(row.get("status") or "")
    if status in ACTIVE_STATUSES or status == STOPPING:
        return f"run {row['id']} is {status}"
    if status == "passed":
        return f"run {row['id']} passed"
    if status == "failed":
        return f"run {row['id']} failed with exit code {row.get('exit_code')}"
    if status == "error":
        return f"run {row['id']} gave no verdict ({row.get('reason')})"
    return f"run {row['id']} {status.replace('_', ' ')}"


def _head(repo: str, head_sha: str) -> tuple[str, str]:
    return repo.lower(), head_sha


@dataclass
class MergeRuns:
    """The verification runs as merge approvals see them, over the engine's table and the settings document."""

    engine: VerificationRunEngine
    #: The settings store (``embry0.settings.store.SettingsStore``); None reads the section's defaults.
    settings_store: Any = None
    _tasks: set[asyncio.Task[Any]] = field(default_factory=set)
    #: The runs this process waits on for the merge approvals: started here, or attached to after a restart.
    _waiting: set[str] = field(default_factory=set)
    #: The run this process started for a head (repository, commit), until its waiter ends: a start whose row is not
    #: written yet is active as much as a written one, so a second start of the head waits for it.
    _started: dict[tuple[str, str], RunCheck] = field(default_factory=dict)
    #: A head's start lock, held across the read that decides a start and the start: two at once start one run.
    _start_locks: dict[tuple[str, str], tuple[asyncio.Lock, list[int]]] = field(default_factory=dict)

    @asynccontextmanager
    async def _start_lock(self, head: tuple[str, str]) -> AsyncIterator[None]:
        """The head's start lock; dropped once nobody holds or waits for it."""
        lock, users = self._start_locks.setdefault(head, (asyncio.Lock(), [0]))
        users[0] += 1
        try:
            async with lock:
                yield
        finally:
            users[0] -= 1
            if not users[0]:
                self._start_locks.pop(head, None)

    async def _section(self, repo: str, job_id: str | None) -> VerificationRunsSettings:
        """The job's copy of the section, from its newest run's row, else the repository's as it reads now."""
        if job_id:
            for row in reversed(await self.engine.repo.for_job(job_id)):
                full = await self.engine.repo.get(str(row["id"]))
                kept = request_of(full or {})
                if kept is not None:
                    return kept.settings
        return await self._repository_section(repo)

    async def _repository_section(self, repo: str) -> VerificationRunsSettings:
        """The repository's section as it reads now."""
        if self.settings_store is None:
            return VERIFICATION_RUNS.defaults()
        snapshot = await self.settings_store.snapshot()
        section: VerificationRunsSettings = snapshot.get(VERIFICATION_RUNS, repo=repo)
        return section

    async def check(self, *, repo: str, head_sha: str, job_id: str | None) -> RunCheck | None:
        """The run's entry for ``head_sha``, or None when the repository's runs are off."""
        settings = await self._section(repo, job_id)
        if not settings.command:
            return None
        refusal = configuration_refusal(repo, "github", settings)
        if refusal is not None and refusal.reason == "not_configured":
            return None
        name = settings.status_context or DEFAULT_NAME
        row = await self.engine.repo.latest_for_head(repo_slug_variants(repo), head_sha)
        if row is None:
            return RunCheck(name, "pending", "no verification run on this commit yet")
        url = str(row.get("external_url") or "") or self.engine.job_page(str(row.get("job_id") or ""))
        if row["status"] in ACTIVE_STATUSES or row["status"] == STOPPING:
            # A run being stopped has no verdict yet, and a refused newer start may give it back: pending, to its
            # deadline, never read as failed while its stop goes on.
            return RunCheck(name, "pending", _words(row), str(row["id"]), row.get("deadline_at"), url)
        if row["status"] == "passed":
            return RunCheck(name, "passed", _words(row), str(row["id"]), None, url)
        return RunCheck(name, "failed", _words(row), str(row["id"]), None, url)

    async def start_for_head(
        self,
        *,
        repo: str,
        head_sha: str,
        job_id: str | None,
        branch: str,
        base_branch: str,
        pr_number: int | None,
    ) -> RunCheck | None:
        """Start a run of ``head_sha`` when it has none, or run an error again within ``error_retries``, in the
        background, under the job's own copy of the section; the started run's entry (pending, to the deadline the
        engine gives it, so the ask waits for its verdict), or None when nothing was started (the runs are off, the
        ask names no job, or the head has a run that needs none). A run this process started for the head and still
        waits on is that run's entry: nothing more starts."""
        if not job_id or not branch or len(head_sha) != 40:
            return None
        settings = await self._section(repo, job_id)
        if not settings.command:
            return None
        refusal = configuration_refusal(repo, "github", settings)
        if refusal is not None and refusal.reason == "not_configured":
            return None
        head = _head(repo, head_sha)
        async with self._start_lock(head):
            started = self._started.get(head)
            if started is not None:
                return started
            row = await self.engine.repo.latest_for_head(repo_slug_variants(repo), head_sha)
            attempt = 1
            if row is not None:
                if row["status"] != "error" or int(row.get("attempt") or 1) > settings.error_retries:
                    return None
                attempt = int(row.get("attempt") or 1) + 1
            return self._start(repo, head_sha, job_id, branch, base_branch, pr_number, settings, attempt)

    async def run_head_again(
        self,
        *,
        repo: str,
        head_sha: str,
        job_id: str | None,
        branch: str,
        base_branch: str,
        pr_number: int | None,
    ) -> RunAgain:
        """A person's run of ``head_sha`` again (spec 9.5, the way out of an ask a run blocks): whatever its last run
        ended in, its retries spent or not, under the repository's section as it reads now, so a section an operator
        fixed since the job read its own copy (D13) takes effect. The run goes back through the gate like any: an
        approve needs it passed. What it answers says whether that section differs from the job's copy and how the
        head's run before it ended, for the audit row. Raises :class:`RunRefused` for an ask with no job or branch,
        a head whose run is active (a start of it in flight included), or a repository whose runs are off."""
        if not job_id or not branch or len(head_sha) != 40:
            raise RunRefused("the ask names no job or branch to run its head for")
        settings = await self._repository_section(repo)
        if not settings.command:
            raise RunRefused("the repository's verification runs are off")
        refusal = configuration_refusal(repo, "github", settings)
        if refusal is not None and refusal.reason == "not_configured":
            raise RunRefused(refusal.detail)
        head = _head(repo, head_sha)
        async with self._start_lock(head):
            started = self._started.get(head)
            if started is not None:
                raise RunRefused(f"run {started.run_id} of this commit is going: wait for its verdict")
            row = await self.engine.repo.latest_for_head(repo_slug_variants(repo), head_sha)
            if row is not None and (row["status"] in ACTIVE_STATUSES or row["status"] == STOPPING):
                raise RunRefused(f"run {row['id']} of this commit is {row['status']}: wait for its verdict")
            # Read before the start: the started run becomes the job's newest, and its copy the repository's.
            changed = settings != await self._section(repo, job_id)
            attempt = int(row.get("attempt") or 1) + 1 if row is not None else 1
            entry = self._start(repo, head_sha, job_id, branch, base_branch, pr_number, settings, attempt)
        return RunAgain(
            entry,
            section_changed=changed,
            previous_run_id=str(row["id"]) if row is not None else "",
            previous_status=str(row["status"]) if row is not None else "",
        )

    def _start(
        self,
        repo: str,
        head_sha: str,
        job_id: str,
        branch: str,
        base_branch: str,
        pr_number: int | None,
        settings: VerificationRunsSettings,
        attempt: int,
    ) -> RunCheck:
        request = new_request(
            job_id=job_id,
            repo=repo,
            forge="github",
            branch=branch,
            base_branch=base_branch or "main",
            head_sha=head_sha,
            pr_number=pr_number,
            settings=settings,
        )
        assert RUN_ID.fullmatch(request.run_id)  # noqa: S101 - new_request makes one
        deadline = (
            self.engine.now()
            + timedelta(minutes=settings.queue_timeout_minutes + settings.timeout_minutes)
            + DEADLINE_SLACK
        )
        entry = RunCheck(
            settings.status_context or DEFAULT_NAME,
            "pending",
            f"run {request.run_id} started for this commit",
            request.run_id,
            deadline,
        )
        # Round 0 on a head no job pushed: no fix round follows it (9.5).
        task = self._spawn(request, round=0, attempt=attempt)
        head = _head(repo, head_sha)
        self._started[head] = entry

        def ended(_finished: asyncio.Task[Any]) -> None:
            if self._started.get(head) is entry:
                del self._started[head]

        task.add_done_callback(ended)
        logger.info("verification_run_started_for_merge", repo=repo, head_sha=head_sha, job_id=job_id, attempt=attempt)
        return entry

    async def attach(self, *, repo: str, head_sha: str, job_id: str | None) -> str | None:
        """Wait in this process on the ask's head's active run of the ask's job when nothing here does: one a restart
        left with no waiter (the reconcile leaves it to the ask while the ask is open), which would otherwise never
        record its end. The run's id when a waiter was started, else None. A run of another job is that job's.

        A run whose kept request cannot be read (a restart between its insert and its request's write, or a row an
        earlier release wrote that this one's section refuses) cannot be waited on: once its deadline has passed it
        is ended ``error`` (``engine_error``), so the sweep's retry or a person's run again takes over."""
        if not job_id:
            return None
        row = await self.engine.repo.latest_for_head(repo_slug_variants(repo), head_sha)
        if row is None or row["status"] not in ACTIVE_STATUSES or str(row.get("job_id") or "") != job_id:
            return None
        run_id = str(row["id"])
        if run_id in self._waiting:
            return None
        kept = request_of(row)
        if kept is None:
            await self._end_unreadable(row)
            return None
        self._spawn(kept, round=int(row.get("round") or 0), attempt=int(row.get("attempt") or 1))
        logger.info("verification_run_attached_for_merge", run_id=run_id, repo=repo, head_sha=head_sha)
        return run_id

    async def _end_unreadable(self, row: Mapping[str, Any]) -> None:
        """End an active run nobody can wait on, once its deadline has passed: its verdict can never come."""
        now = self.engine.now()
        deadline = row.get("deadline_at")
        if deadline is None or deadline > now:
            return  # its start may still be writing its request, or its waiter may still be on its way
        ended = await self.engine.repo.finish(
            str(row["id"]),
            status="error",
            reason="engine_error",
            finished_at=now,
            report={"detail": "its request could not be read, so nothing could wait on it past its deadline"},
        )
        if ended:
            logger.warning("verification_run_unreadable_ended", run_id=str(row["id"]), job_id=row.get("job_id"))

    def _spawn(self, request: Any, *, round: int, attempt: int) -> asyncio.Task[None]:  # noqa: A002 - a column
        task = asyncio.create_task(self._run(request, round, attempt))
        self._tasks.add(task)
        self._waiting.add(request.run_id)

        def done(finished: asyncio.Task[Any]) -> None:
            self._tasks.discard(finished)
            self._waiting.discard(request.run_id)

        task.add_done_callback(done)
        return task

    async def _run(self, request: Any, round: int, attempt: int) -> None:  # noqa: A002 - the column's name
        try:
            await self.engine.run(request, round=round, attempt=attempt)
        except Exception:
            logger.warning("verification_run_for_merge_failed", run_id=request.run_id, exc_info=True)

    async def aclose(self) -> None:
        for task in list(self._tasks):
            task.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
