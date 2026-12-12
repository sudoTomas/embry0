"""The engine: one verification run from its row to its verdict (spec 2026-12-10, sections 4, 7.6, 9 and 17).

The engine owns the run's row and its verdict; a backend owns only its own
place (:mod:`.backend`). :meth:`VerificationRunEngine.run` is what the
graph's ``verification_run`` node asks for one run of a job's head:

- **Idempotent.** A run of the same job, head, command, round and attempt
  that is still active is re-attached; one that has ended is reused. A node
  that runs again after a restart, a deploy or a resume therefore never
  starts a second run, and never re-runs a verdict it has.
- **One active run per branch (D11).** An active run of the same repository
  and branch, under its current slug or an old one (``REPO_RENAMES``), is
  superseded before the new one is written: it is marked, stopped, and
  recorded ``superseded``.
- **Stopping a run** (:meth:`VerificationRunEngine.stop`) repeats
  find-then-cancel until ``find`` sees the run itself ended or the run's
  deadline passes, whatever ``cancel`` answers (section 17), and records the
  row only then.
- **Waiting** polls with backoff from ``poll_seconds_min`` to
  ``poll_seconds_max``. A run not started after ``queue_timeout_minutes`` is
  stopped and recorded ``error`` (``queue_timeout``); one past its deadline
  (queued at, plus ``queue_timeout_minutes``, plus ``timeout_minutes``, plus
  10 minutes) is stopped and recorded ``timed_out``.
- **Scrub, then trim.** Every text a backend answers is the repository's
  code's output: it is scrubbed (:func:`embry0.workflows.verification.scrub.scrub_output`)
  before it is trimmed to ``output_tail_kib``, since a redaction can lengthen
  a text, and before it is stored, logged or shown.

The section a job read when it started (D13) goes on the row's ``report``
under ``request``, so a run can be stopped from its row alone: a job's
cancel, or a run its job no longer waits on (:meth:`VerificationRunEngine.reconcile`).
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Final, Protocol

import structlog

from embry0.settings.sections.verification_runs import VERIFICATION_RUNS, VerificationRunsSettings
from embry0.storage.repo_renames import normalize_repo_slug, repo_slug_variants
from embry0.storage.repositories.jobs import TERMINAL_JOB_STATUSES
from embry0.storage.repositories.verification_runs import NewRun, VerificationRunsRepository
from embry0.workflows.verification.gate import parse_test_output
from embry0.workflows.verification.scrub import scrub_output
from embry0.workflows.verification_runs.backend import (
    ENDED,
    Backends,
    Cancelled,
    ErrorReason,
    Exited,
    NoVerdict,
    Observation,
    OutFile,
    Queued,
    RunHandle,
    Running,
    RunRequest,
    RunStatus,
    TimedOut,
    VerificationBackend,
    command_digest,
    new_run_id,
    trim_tail,
)

logger = structlog.get_logger(__name__)

#: What the deadline adds past the command's own time and the queue's (spec 7.6).
DEADLINE_SLACK: Final = timedelta(minutes=10)
#: Most failing test names a run keeps.
MAX_FAILING_TESTS: Final = 50
#: An out file's excerpt: its last lines, and at most this many bytes of them.
OUT_FILE_LINES: Final = 200
OUT_FILE_BYTES: Final = 16 * 1024
#: Most out files whose excerpts a run keeps.
MAX_OUT_FILES: Final = 10
#: The job statuses of a job nobody waits on a run for.
ENDED_JOB_STATUSES: Final = tuple(sorted(str(s) for s in TERMINAL_JOB_STATUSES))


class RunMetrics(Protocol):
    """What the engine counts (``LoopMetrics``)."""

    def verification_run_started(self, *, backend: str, queue_seconds: float) -> None: ...

    def verification_run_ended(self, *, backend: str, outcome: str, seconds: float | None) -> None: ...

    def verification_backend_error(self, *, backend: str, reason: str) -> None: ...


@dataclass(frozen=True)
class RunVerdict:
    """How one run ended, as the job reads it. ``recorded`` is False for a run that has no row."""

    run_id: str
    status: RunStatus
    head_sha: str
    round: int
    attempt: int
    reason: ErrorReason | None = None
    detail: str = ""
    exit_code: int | None = None
    output_tail: str = ""
    failing_tests: tuple[str, ...] = ()
    out_files: tuple[Mapping[str, str], ...] = ()
    external_url: str = ""
    seconds: float | None = None
    recorded: bool = True

    def summary(self) -> dict[str, Any]:
        """What the job's state keeps of it (``verification_run``): no output, which the row holds."""
        return {
            "id": self.run_id,
            "status": self.status,
            "reason": self.reason,
            "detail": self.detail,
            "head_sha": self.head_sha,
            "round": self.round,
            "attempt": self.attempt,
            "exit_code": self.exit_code,
            "failing_tests": list(self.failing_tests),
            "external_url": self.external_url,
            "seconds": self.seconds,
        }


def _now() -> datetime:
    return datetime.now(UTC)


def request_of(row: Mapping[str, Any]) -> RunRequest | None:
    """The request a row was started for, from what the engine kept on it; None for a row that kept none."""
    report = row.get("report")
    kept = report.get("request") if isinstance(report, Mapping) else None
    if not isinstance(kept, Mapping):
        return None
    try:
        settings = VERIFICATION_RUNS.validate(dict(kept.get("settings") or {}))
        return RunRequest(
            run_id=str(row["id"]),
            job_id=str(row["job_id"]),
            repo=str(kept.get("repo") or row["repo"]),
            forge="gitlab" if kept.get("forge") == "gitlab" else "github",
            branch=str(row["branch"]),
            base_branch=str(row["base_branch"]),
            head_sha=str(row["head_sha"]),
            pr_number=row.get("pr_number"),
            settings=settings,
        )
    except Exception:  # noqa: BLE001 - a row another release wrote: it is stopped by the deadline alone
        logger.warning("verification_run_request_unreadable", run_id=row.get("id"), exc_info=True)
        return None


def handle_of(row: Mapping[str, Any]) -> RunHandle:
    """The handle a row keeps: enough for the backend to read the same run again."""
    external = row.get("external_id")
    return RunHandle(
        run_id=str(row["id"]),
        external_id=str(external) if external else None,
        external_url=str(row.get("external_url") or ""),
    )


def outcome_of(observation: Observation, settings: VerificationRunsSettings) -> tuple[RunStatus, ErrorReason | None]:
    """The status an ended observation records (spec 9.1). A cancel is ``cancelled`` here; the engine records
    ``superseded`` for a run it cancelled for a newer one."""
    if isinstance(observation, Exited):
        if observation.exit_code == 0:
            return "passed", None
        if observation.exit_code in settings.error_exit_codes:
            return "error", "error_exit_code"
        return "failed", None
    if isinstance(observation, TimedOut):
        return "timed_out", None
    if isinstance(observation, NoVerdict):
        return "error", observation.reason
    return "cancelled", None


def _last_lines(text: str, lines: int, max_bytes: int) -> str:
    return trim_tail("\n".join(text.splitlines()[-lines:]), max_bytes)


@dataclass
class _Kept:
    """What an ended run keeps, scrubbed and trimmed."""

    output_tail: str = ""
    failing_tests: tuple[str, ...] = ()
    out_files: tuple[dict[str, str], ...] = ()


def kept_output(tail: str, out_files: Sequence[OutFile], *, output_tail_kib: int, scrub_values: Iterable[str]) -> _Kept:
    """The output an ended run keeps: the tail scrubbed, then trimmed (section 17); the failing test names read
    from the tail and the out files with the gate's parsers; each out file that names a failure as its last
    lines. Everything scrubbed."""
    known = list(scrub_values)
    names: set[str] = set()
    excerpts: list[dict[str, str]] = []
    for source in (tail, *(f.text for f in out_files)):
        parsed = parse_test_output(source or "")
        names.update(parsed.failed_tests or ())
    for out in out_files:
        if len(excerpts) == MAX_OUT_FILES:
            break
        if parse_test_output(out.text or "").failed_tests:
            excerpts.append(
                {
                    "path": scrub_output(out.path, known)[:200],
                    "excerpt": _last_lines(scrub_output(out.text, known), OUT_FILE_LINES, OUT_FILE_BYTES),
                }
            )
    scrubbed_names = sorted({scrub_output(n, known)[:300] for n in names})[:MAX_FAILING_TESTS]
    return _Kept(
        output_tail=trim_tail(scrub_output(tail or "", known), output_tail_kib * 1024),
        failing_tests=tuple(scrubbed_names),
        out_files=tuple(excerpts),
    )


@dataclass
class VerificationRunEngine:
    """Runs a job's verification runs on the backends this process runs, and keeps their rows."""

    repo: VerificationRunsRepository
    backends: Backends
    metrics: RunMetrics | None = None
    now: Callable[[], datetime] = _now
    sleep: Callable[[float], Any] = asyncio.sleep
    #: ``REPO_RENAMES``; None reads the one this process installed.
    renames: Mapping[str, str] | None = None
    _stopping: set[asyncio.Task[None]] = field(default_factory=set)

    # ---- a run, from its row to its verdict --------------------------------------------------------------------

    async def run(
        self,
        request: RunRequest,
        *,
        round: int,  # noqa: A002 - the column's name
        attempt: int,
        scrub_values: Iterable[str] = (),
        say: Callable[[str], None] = lambda _message: None,
    ) -> RunVerdict:
        """The verdict of ``request``'s run for this round and attempt: an ended run's, an active run's once it
        ends, or a new run's. ``request.run_id`` names a new run; a run found again keeps its own id."""
        known = list(scrub_values)
        found = await self.repo.for_attempt(
            job_id=request.job_id,
            head_sha=request.head_sha,
            command_digest=request.command_digest,
            round=round,
            attempt=attempt,
        )
        if found is not None and found["status"] not in ("queued", "dispatched", "running"):
            return self._from_row(found)
        if found is not None:
            request = _with_id(request, str(found["id"]))
            say("Verification run: waiting on run " + request.run_id + " again.")
            return await self._wait(request, found, known, say)
        request = _with_repo(request, normalize_repo_slug(request.repo, self.renames))
        await self._supersede(request)
        queued_at = self.now()
        settings = request.settings
        deadline = (
            queued_at + timedelta(minutes=settings.queue_timeout_minutes + settings.timeout_minutes) + DEADLINE_SLACK
        )
        await self._insert(request, round=round, attempt=attempt, queued_at=queued_at, deadline=deadline)
        await self.repo.note(request.run_id, {"request": _kept_request(request)})
        row = await self.repo.get(request.run_id)
        assert row is not None  # noqa: S101 - written just above
        backend = self.backends.get(settings.backend)
        if backend is None:
            return await self._end(
                request,
                row,
                NoVerdict("backend_down", f"this embry0 runs no {settings.backend} backend"),
                known,
            )
        try:
            started = await backend.start(request)
        except Exception:  # noqa: BLE001 - a backend that raises is down, never a crash of the job
            logger.warning("verification_run_start_raised", run_id=request.run_id, exc_info=True)
            started = NoVerdict("backend_down", "the backend could not be asked to start the run")
        if isinstance(started, NoVerdict):
            return await self._end(request, row, started, known)
        await self.repo.dispatched(request.run_id, external_id=started.external_id, external_url=started.external_url)
        say(f"Verification run {request.run_id}: dispatched to {settings.backend} for {request.head_sha[:12]}.")
        row = await self.repo.get(request.run_id) or row
        return await self._wait(request, row, known, say)

    async def no_verdict(
        self,
        request: RunRequest,
        *,
        round: int,  # noqa: A002
        attempt: int,
        reason: ErrorReason,
        detail: str,
    ) -> RunVerdict:
        """Record a run that ended before its backend was asked (the head moved, the section refused it), as an
        ``error`` row of its own, superseding an active run of the branch as any run does."""
        found = await self.repo.for_attempt(
            job_id=request.job_id,
            head_sha=request.head_sha,
            command_digest=request.command_digest,
            round=round,
            attempt=attempt,
        )
        if found is not None and found["status"] not in ("queued", "dispatched", "running"):
            return self._from_row(found)
        if found is not None:
            request = _with_id(request, str(found["id"]))
            row = found
        else:
            request = _with_repo(request, normalize_repo_slug(request.repo, self.renames))
            await self._supersede(request)
            now = self.now()
            await self._insert(request, round=round, attempt=attempt, queued_at=now, deadline=now)
            await self.repo.note(request.run_id, {"request": _kept_request(request)})
            row = await self.repo.get(request.run_id) or {}
        return await self._end(request, row, NoVerdict(reason, detail), [])

    # ---- waiting ---------------------------------------------------------------------------------------------

    async def _wait(
        self, request: RunRequest, row: Mapping[str, Any], known: list[str], say: Callable[[str], None]
    ) -> RunVerdict:
        settings = request.settings
        backend = self.backends.get(settings.backend)
        if backend is None:
            return await self._end(
                request, row, NoVerdict("backend_down", f"this embry0 runs no {settings.backend} backend"), known
            )
        handle = handle_of(row)
        queued_at: datetime = row["queued_at"]
        deadline: datetime = row["deadline_at"]
        queue_deadline = queued_at + timedelta(minutes=settings.queue_timeout_minutes)
        started = row["status"] == "running"
        delay = float(settings.poll_seconds_min)
        last_error: str | None = None
        while True:
            current_row = await self.repo.get(request.run_id)
            if current_row is not None and current_row["status"] not in ("queued", "dispatched", "running"):
                # Another writer ended it (a newer run superseded it, its job's cancel): its record is the run's.
                return self._from_row(current_row)
            observation: Observation | None = None
            try:
                if handle.external_id is None:
                    located = await backend.find(request)
                    if isinstance(located, NoVerdict):
                        observation = located
                    elif located is not None and located.external_id:
                        handle = located
                        await self.repo.found(
                            request.run_id, external_id=located.external_id, external_url=located.external_url
                        )
                if handle.external_id is not None and observation is None:
                    observation = await backend.poll(request, handle)
                last_error = None
            except Exception as exc:  # noqa: BLE001 - read again at the next poll; the deadline bounds it
                last_error = type(exc).__name__
                logger.warning("verification_run_poll_raised", run_id=request.run_id, exc_info=True)
            now = self.now()
            if isinstance(observation, Running) and not started:
                started = True
                await self.repo.started(request.run_id, started_at=now)
                if self.metrics is not None:
                    self.metrics.verification_run_started(
                        backend=settings.backend, queue_seconds=max(0.0, (now - queued_at).total_seconds())
                    )
                say(f"Verification run {request.run_id}: the command started.")
            if isinstance(observation, ENDED):
                current = await self.repo.get(request.run_id) or row
                return await self._end(request, current, observation, known)
            if now >= deadline:
                await self.stop(request, handle, until=now)
                current = await self.repo.get(request.run_id) or row
                if last_error is not None:
                    ending: Observation = NoVerdict("backend_down", "the backend did not answer before the deadline")
                elif not started:
                    ending = NoVerdict("queue_timeout", "the run never started before its deadline")
                else:
                    ending = TimedOut()
                return await self._end(request, current, ending, known)
            if not started and now >= queue_deadline and (observation is None or isinstance(observation, Queued)):
                await self.stop(request, handle, until=now)
                current = await self.repo.get(request.run_id) or row
                return await self._end(
                    request,
                    current,
                    NoVerdict("queue_timeout", f"not started after {settings.queue_timeout_minutes} minutes"),
                    known,
                )
            await self.sleep(delay)
            if started:
                delay = min(delay * 2, float(settings.poll_seconds_max))

    # ---- stopping --------------------------------------------------------------------------------------------

    async def stop(self, request: RunRequest, handle: RunHandle, *, until: datetime) -> bool:
        """Find-then-cancel until ``find`` (or a poll of the handle the row names) sees the run ended, or ``until``.

        Whatever ``cancel`` answers: False is no proof nothing runs (a dispatched run may not be found yet), and
        True may have stopped only a copy a strict ``find`` would not adopt (section 17). True when the run was
        seen ended."""
        backend = self.backends.get(request.settings.backend)
        if backend is None:
            return False
        while True:
            seen_ended = False
            try:
                await backend.cancel(request, handle)
                located: RunHandle | NoVerdict | None = handle if handle.external_id else await backend.find(request)
                if isinstance(located, RunHandle) and located.external_id:
                    handle = located
                    seen_ended = isinstance(await backend.poll(request, located), ENDED)
            except Exception:  # noqa: BLE001 - tried again until the deadline
                logger.warning("verification_run_stop_raised", run_id=request.run_id, exc_info=True)
            if seen_ended:
                return True
            if self.now() >= until:
                logger.warning("verification_run_stop_unconfirmed", run_id=request.run_id)
                return False
            await self.sleep(float(request.settings.poll_seconds_min))

    async def _stop_and_end(self, row: Mapping[str, Any], status: RunStatus, report: Mapping[str, Any]) -> None:
        """Stop the run ``row`` names until its deadline, then record it ``status`` unless its waiter ended it."""
        request = request_of(row)
        if request is not None:
            await self.stop(request, handle_of(row), until=max(self.now(), row["deadline_at"]))
        ended = await self.repo.finish(str(row["id"]), status=status, finished_at=self.now(), report=report)
        if ended:
            self._count(str(row["backend"]), status, None, row)

    async def _supersede(self, request: RunRequest) -> None:
        """Stop and record ``superseded`` every active run of the branch, under any of the repository's slugs."""
        variants = repo_slug_variants(request.repo, self.renames)
        for row in await self.repo.active_on_branch(variants, request.branch):
            if str(row["id"]) == request.run_id:
                continue
            note = {"superseded_by": request.run_id, "superseded_on": request.head_sha}
            await self.repo.note(str(row["id"]), note)
            logger.info("verification_run_superseding", run_id=row["id"], by=request.run_id)
            await self._stop_and_end(row, "superseded", note)

    async def _insert(
        self,
        request: RunRequest,
        *,
        round: int,
        attempt: int,
        queued_at: datetime,
        deadline: datetime,  # noqa: A002
    ) -> None:
        import asyncpg

        run = NewRun(
            id=request.run_id,
            job_id=request.job_id,
            repo=request.repo,
            branch=request.branch,
            head_sha=request.head_sha,
            base_branch=request.base_branch,
            pr_number=request.pr_number,
            backend=request.settings.backend,
            command_digest=request.command_digest,
            round=round,
            attempt=attempt,
            queued_at=queued_at,
            deadline_at=deadline,
        )
        for _ in range(3):
            try:
                await self.repo.insert(run)
                return
            except asyncpg.UniqueViolationError:
                # Another writer started a run of the branch meanwhile: it is superseded too.
                await self._supersede(request)
        await self.repo.insert(run)

    def cancel_job(self, job_id: str) -> asyncio.Task[None]:
        """Stop every active run of a cancelled job and record it ``cancelled``, in the background: a stop may take
        until the run's deadline, and a job's cancel never waits for that (spec 7.6)."""
        task = asyncio.create_task(self._cancel_job(job_id))
        self._stopping.add(task)
        task.add_done_callback(self._stopping.discard)
        return task

    async def _cancel_job(self, job_id: str) -> None:
        try:
            for row in await self.repo.active_of_job(job_id):
                await self._stop_and_end(row, "cancelled", {"cancelled_by": "job_cancelled"})
        except Exception:  # noqa: BLE001 - the reconcile finds what is left
            logger.warning("verification_run_cancel_failed", job_id=job_id, exc_info=True)

    async def reconcile(self) -> int:
        """Stop and record ``cancelled`` the active runs whose job has ended: runs a restart left with nobody
        waiting on them. The runs of a running job are its node's, which re-attaches to them. The count found."""
        rows = await self.repo.active_of_ended_jobs(ENDED_JOB_STATUSES)
        for row in rows:
            await self._stop_and_end(row, "cancelled", {"cancelled_by": "job_ended"})
        if rows:
            logger.info("verification_runs_reconciled", runs=len(rows))
        return len(rows)

    # ---- recording -------------------------------------------------------------------------------------------

    async def _end(
        self, request: RunRequest, row: Mapping[str, Any], observation: Observation, known: list[str]
    ) -> RunVerdict:
        status, reason = outcome_of(observation, request.settings)
        report = row.get("report") if isinstance(row.get("report"), Mapping) else {}
        if isinstance(observation, Cancelled) and (report or {}).get("superseded_by"):
            status = "superseded"
        tail = getattr(observation, "output_tail", "") or ""
        out_files: Sequence[OutFile] = observation.out_files if isinstance(observation, Exited) else ()
        kept = kept_output(tail, out_files, output_tail_kib=request.settings.output_tail_kib, scrub_values=known)
        detail = scrub_output(observation.detail, known)[:500] if isinstance(observation, NoVerdict) else ""
        exit_code = observation.exit_code if isinstance(observation, Exited) else None
        if status not in ("passed", "failed"):
            exit_code = exit_code if status == "error" and reason == "error_exit_code" else None
        finished_at = self.now()
        extra: dict[str, Any] = {"out_files": list(kept.out_files)}
        if detail:
            extra["detail"] = detail
        ended = await self.repo.finish(
            request.run_id,
            status=status,
            finished_at=finished_at,
            reason=reason if status == "error" else None,
            exit_code=exit_code,
            output_tail=kept.output_tail,
            failing_tests=kept.failing_tests,
            report=extra,
        )
        current = await self.repo.get(request.run_id)
        if not ended and current is not None:
            # Another writer ended it first (a supersede, a cancel): its record is the run's.
            return self._from_row(current)
        self._count(request.settings.backend, status, reason, current or row)
        logger.info(
            "verification_run_ended",
            run_id=request.run_id,
            job_id=request.job_id,
            backend=request.settings.backend,
            status=status,
            reason=reason,
            exit_code=exit_code,
        )
        return (
            self._from_row(current)
            if current is not None
            else RunVerdict(
                run_id=request.run_id,
                status=status,
                head_sha=request.head_sha,
                round=int(row.get("round") or 0),
                attempt=int(row.get("attempt") or 1),
                reason=reason if status == "error" else None,
                detail=detail,
                exit_code=exit_code,
                output_tail=kept.output_tail,
                failing_tests=kept.failing_tests,
            )
        )

    def _count(self, backend: str, status: str, reason: str | None, row: Mapping[str, Any]) -> None:
        if self.metrics is None:
            return
        started = row.get("started_at")
        seconds = (self.now() - started).total_seconds() if isinstance(started, datetime) else None
        self.metrics.verification_run_ended(backend=backend, outcome=status, seconds=seconds)
        if status == "error" and reason:
            self.metrics.verification_backend_error(backend=backend, reason=reason)

    @staticmethod
    def _from_row(row: Mapping[str, Any]) -> RunVerdict:
        report = row.get("report") if isinstance(row.get("report"), Mapping) else {}
        tests = row.get("failing_tests")
        started, finished = row.get("started_at"), row.get("finished_at")
        seconds = (
            (finished - started).total_seconds()
            if isinstance(started, datetime) and isinstance(finished, datetime)
            else None
        )
        return RunVerdict(
            run_id=str(row["id"]),
            status=row["status"],
            head_sha=str(row["head_sha"]),
            round=int(row["round"]),
            attempt=int(row["attempt"]),
            reason=row.get("reason"),
            detail=str((report or {}).get("detail") or ""),
            exit_code=row.get("exit_code"),
            output_tail=str(row.get("output_tail") or ""),
            failing_tests=tuple(str(t) for t in tests) if isinstance(tests, list) else (),
            out_files=tuple(f for f in (report or {}).get("out_files") or () if isinstance(f, Mapping)),
            external_url=str(row.get("external_url") or ""),
            seconds=seconds,
        )


def _with_id(request: RunRequest, run_id: str) -> RunRequest:
    from dataclasses import replace

    return replace(request, run_id=run_id)


def _with_repo(request: RunRequest, repo: str) -> RunRequest:
    from dataclasses import replace

    return replace(request, repo=repo)


def _kept_request(request: RunRequest) -> dict[str, Any]:
    """What a row keeps of its request: enough to stop the run from the row alone. No credential: the section
    holds none (its command is refused one), and the forge's credential is never on a request."""
    return {"repo": request.repo, "forge": request.forge, "settings": request.settings.model_dump(mode="json")}


def new_request(
    *,
    job_id: str,
    repo: str,
    forge: str,
    branch: str,
    base_branch: str,
    head_sha: str,
    pr_number: int | None,
    settings: VerificationRunsSettings,
) -> RunRequest:
    """A request for a new run of the job's head, with a new run id."""
    return RunRequest(
        run_id=new_run_id(),
        job_id=job_id,
        repo=repo,
        forge="gitlab" if forge == "gitlab" else "github",
        branch=branch,
        base_branch=base_branch,
        head_sha=head_sha,
        pr_number=pr_number,
        settings=settings,
    )


__all__ = [
    "DEADLINE_SLACK",
    "ENDED_JOB_STATUSES",
    "RunVerdict",
    "VerificationBackend",
    "VerificationRunEngine",
    "command_digest",
    "handle_of",
    "kept_output",
    "new_request",
    "outcome_of",
    "request_of",
]
