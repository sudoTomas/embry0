"""The engine: one verification run from its row to its verdict (spec 2026-12-10, sections 4, 7.6, 9 and 17).

The engine owns the run's row and its verdict; a backend owns only its own
place (:mod:`.backend`). :meth:`VerificationRunEngine.run` is what the
graph's ``verification_run`` node asks for one run of a job's head:

- **Idempotent.** A run of the same job, head, command, round and attempt
  that is still active is re-attached; one that has ended is reused. A node
  that runs again after a restart, a deploy or a resume therefore never
  starts a second run, and never re-runs a verdict it has.
- **One active run per branch (D11).** A run its backend is asked to start
  supersedes the active run of the same repository and branch, under its
  current slug or an old one (``REPO_RENAMES``): that one is asked to stop
  and ends ``superseded``. A run recorded without asking any backend (the
  head moved) supersedes nothing.
- **Stopping a run** (a queue timeout, the deadline, a supersede, a job's
  cancel) makes its row ``stopping`` (migration 171), with its end kept in
  ``report.stopping``, and returns that end as the verdict at once. In the
  background, :meth:`VerificationRunEngine.stop` repeats find-then-cancel
  until ``find`` sees the run itself ended or the run's deadline passes
  (a stop made at the deadline goes on for :data:`STOP_GRACE` and two tries,
  at most three minutes, so a backend's force-cancel is reached), whatever ``cancel`` answers
  (section 17), and records the end only then.
  A stopping row is no longer the branch's active run, so a newer run starts
  without waiting; it has not ended, so the reconcile resumes its stop after
  a restart, and the overdue gauge counts it. A stopping row whose kept
  request this release cannot read is ended past its deadline with the end
  its stop kept, since its stop needs the request.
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
from collections.abc import AsyncIterator, Callable, Iterable, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Final, Protocol

import structlog

from embry0.services.log_signatures import storable
from embry0.settings.sections.verification_runs import VERIFICATION_RUNS, VerificationRunsSettings
from embry0.storage.database import StoredValueTooDeep
from embry0.storage.repo_renames import normalize_repo_slug, repo_slug_variants
from embry0.storage.repositories.jobs import TERMINAL_JOB_STATUSES
from embry0.storage.repositories.verification_runs import NewRun, VerificationRunsRepository
from embry0.workflows.verification.gate import parse_test_output
from embry0.workflows.verification.scrub import scrub_output
from embry0.workflows.verification_runs.backend import (
    ACTIVE_STATUSES,
    ENDED,
    ENDED_STATUSES,
    STOPPING,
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
from embry0.workflows.verification_runs.statuses import StatusPoster, StatusState, state_of

logger = structlog.get_logger(__name__)

#: What the deadline adds past the command's own time and the queue's (spec 7.6).
DEADLINE_SLACK: Final = timedelta(minutes=10)
#: How long a stop that begins at or past its run's deadline goes on, plus two of its tries: a backend's force-cancel
#: follows its first cancel (github_workflow's two minutes later, 7.6), and has to be sent and seen (section 13: past
#: the deadline, the run is cancelled, then force-cancelled, and recorded timed_out).
STOP_GRACE: Final = timedelta(minutes=2)
#: The longest a stop waits between two tries, whatever the section's poll_seconds_min (up to 600): so the grace above
#: is at most three minutes, and a run stuck past its deadline never reaches the overdue dead-man's 15.
STOP_TRY_EVERY_MAX_SECONDS: Final = 30.0
#: How long after its end a run's owed commit status is still posted again, and how often (section 11): the reconcile
#: tries a run whose post failed once its backoff has passed, doubling per try, and gives up after the last try. Six
#: tries wait 10, 20, 40, 80 and 160 minutes between them: the last is made about 5 hours 10 minutes after the first.
OWED_POST_WINDOW: Final = timedelta(hours=24)
OWED_POST_BACKOFF: Final = timedelta(minutes=10)
OWED_POST_TRIES: Final = 6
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

    def verification_status_posted(self, *, forge: str, result: str) -> None: ...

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


def _stop_try_every(request: RunRequest) -> float:
    """How long a stop waits between two tries: the section's poll_seconds_min, at most 30 seconds."""
    return min(float(request.settings.poll_seconds_min), STOP_TRY_EVERY_MAX_SECONDS)


def request_of(row: Mapping[str, Any], *, quiet: bool = False) -> RunRequest | None:
    """The request a row was started for, from what the engine kept on it; None for a row that kept none, or one this
    release's section refuses, which is logged unless ``quiet``."""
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
        if not quiet:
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
    lines. Everything scrubbed, and with nothing in it the row could not hold: the output is the repository's, any
    characters at all, and one the database refuses would leave the run with no end."""
    known = list(scrub_values)
    tail = storable(tail or "")
    out_files = [OutFile(storable(out.path), storable(out.text or "")) for out in out_files]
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


@dataclass(frozen=True)
class Ending:
    """How a run asked to stop is recorded once it is stopped: kept in ``report.stopping`` meanwhile."""

    status: RunStatus
    reason: ErrorReason | None = None
    detail: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {"status": self.status, "reason": self.reason, "detail": self.detail[:500]}

    @staticmethod
    def of(row: Mapping[str, Any]) -> Ending:
        report = row.get("report") if isinstance(row.get("report"), Mapping) else {}
        kept = (report or {}).get("stopping")
        if not isinstance(kept, Mapping) or kept.get("status") not in ENDED_STATUSES:
            return Ending("cancelled", None, "")
        reason = kept.get("reason") if kept.get("status") == "error" else None
        return Ending(
            kept["status"],
            reason or ("backend_down" if kept.get("status") == "error" else None),
            str(kept.get("detail") or ""),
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
    #: The most stops the reconcile resumes at once: each may last until its run's deadline.
    reconcile_concurrency: int = 4
    _tasks: set[asyncio.Task[None]] = field(default_factory=set)
    #: The reconcile's pass posting owed ends again, in the background and one at a time: a forge that answers
    #: slowly never holds the reconcile's stops.
    _reposting: asyncio.Task[None] | None = None
    #: The stops this process runs now, by run id: a stop is never started twice for one run.
    _stops: dict[str, asyncio.Task[None]] = field(default_factory=dict)
    _reconcile_slots: asyncio.Semaphore | None = None
    #: The reconcile's stops still waiting for one of its slots, by run id.
    _queued: set[str] = field(default_factory=set)
    #: The runs whose own attempt waits for their stop: a stop of one takes no reconcile slot.
    _waited_on: set[str] = field(default_factory=set)
    #: The runs whose start this process is asking for now: from their supersede until the start answers.
    _starting: set[str] = field(default_factory=set)
    #: The jobs this process was asked to cancel: a give-back never makes one of their runs live again, whatever
    #: the cancel's marks and stops have reached when it lands, and stops it instead. A job goes in when its cancel
    #: is asked for, whether or not the cancel's status write lands (a lost compare-and-set, a write error that is
    #: only logged, the issue-closed path putting the job back to waiting when the cancel raises). Such a job that
    #: goes on later may have a run stopped where it would have been given back: the run reads ``superseded`` and
    #: the job spends a retry, but no run is left live with nobody waiting. Never pruned, safely: job ids are never
    #: reused, an entry is about 100 bytes per cancel, and a restart empties the set. Pruning, if ever wanted,
    #: belongs where such a job resumes, not where its cancel task ends.
    _cancelled_jobs: set[str] = field(default_factory=set)
    #: The waiters a webhook delivery may wake, by run id (7.3: a delivery only wakes; the waiter's poll decides).
    _wakers: dict[str, asyncio.Event] = field(default_factory=dict)
    #: The owed posts whose kept request this release cannot read: no post can be made for them, so the owed pass
    #: notes each once and then skips it quietly for as long as it is listed (a day). Never pruned, safely: run ids are
    #: never reused, an entry is about 100 bytes, rows like these come only from a release that changed the section's
    #: fields, and a restart empties the set.
    _unread_owed: set[str] = field(default_factory=set)
    #: Posts the commit status under the section's ``status_context`` (spec D4, section 11); None posts none.
    statuses: StatusPoster | None = None
    #: The job's page on the dashboard, the link of a status whose run has no page of its own; "" for none.
    job_page: Callable[[str], str] = lambda _job_id: ""
    #: Each head's status lock, by repository, head and context, while a post holds or waits for it
    #: (:meth:`_status_lock`).
    _status_locks: dict[tuple[str, str, str], tuple[asyncio.Lock, list[int]]] = field(default_factory=dict)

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
        found = await self._found(request, round=round, attempt=attempt)
        if found is not None:
            if found["status"] in ACTIVE_STATUSES:
                say("Verification run: waiting on run " + str(found["id"]) + " again.")
            return await self._resumed(request, found, known, say)
        request = _with_repo(request, normalize_repo_slug(request.repo, self.renames))
        settings = request.settings
        backend = self.backends.get(settings.backend)
        if backend is None:
            return await self._ended_unasked(
                request, round, attempt, "backend_down", f"this embry0 runs no {settings.backend} backend"
            )
        # A run its backend is asked to start supersedes the branch's active run (D11): that one is asked to stop
        # (it is stopping), and the new run starts at once; the old one's stop goes on in the background after the
        # start, whatever it takes. Until the start answers, the runs it asked to stop wait for it: a refusal gives
        # them back (_newer_start_in_flight).
        self._starting.add(request.run_id)
        superseded: list[tuple[RunRequest, Mapping[str, Any]]] = []
        asked = handed_off = False
        try:
            superseded = await self._supersede(request)
            queued_at = self.now()
            deadline = (
                queued_at
                + timedelta(minutes=settings.queue_timeout_minutes + settings.timeout_minutes)
                + DEADLINE_SLACK
            )
            await self._insert(request, round=round, attempt=attempt, queued_at=queued_at, deadline=deadline)
            await self.repo.note(request.run_id, {"request": _kept_request(request)})
            row = await self.repo.get(request.run_id)
            assert row is not None  # noqa: S101 - written just above
            asked = True
            try:
                started = await backend.start(request)
            except Exception:  # noqa: BLE001 - a backend that raises is down, never a crash of the job
                logger.warning("verification_run_start_raised", run_id=request.run_id, exc_info=True)
                started = NoVerdict("backend_down", "the backend could not be asked to start the run")
            if isinstance(started, NoVerdict):
                # A start the backend refused (or that raised) ran nothing: it supersedes nothing either. Its row
                # ends and the runs it asked to stop are the branch's active runs again, in one transaction, their
                # stops never started; one another run took the branch from meanwhile, or one past its deadline (its
                # waiter has returned), is stopped after all.
                return await self._give_back(request, row, started, superseded, known)
            for old_request, old_row in superseded:
                self._spawn_stop(old_request, old_row)
            await self.repo.dispatched(
                request.run_id, external_id=started.external_id, external_url=started.external_url
            )
        except StoredValueTooDeep:
            raise  # a row embry0 cannot read is never given back or stopped on a guess (#527)
        except asyncio.CancelledError:
            # Cancelled (its job's cancel, a shutdown) while it asked for the start: the runs it asked to stop are
            # given back if its backend was never asked, as after a failure, and stopped if it may have taken the
            # start. That is done in the background, with nothing awaited in a task being cancelled, and the start
            # counts as in flight until it is: their waiters wait for it, never reading a run given back after them.
            handed_off = True
            self._track(self._after_cancel(request, superseded, asked=asked))
            raise
        except Exception:
            # embry0's own failure (its database) while it asked for the start. Before the backend was asked, the
            # start ran nothing: the runs it asked to stop are given back, as a refusal gives them back. Any of them
            # not given back is stopped now, never left stopping with no stop until the reconcile. A failure inside
            # the supersede can hide one whose stopping write landed: those are looked up too.
            superseded = await self._asked_to_stop(request.run_id, superseded)
            restored = await self._give_back_unasked(request, superseded) if not asked else []
            for old_request, old_row in superseded:
                if str(old_row["id"]) not in restored:
                    self._spawn_stop(old_request, old_row)
            raise
        finally:
            if not handed_off:
                self._starting.discard(request.run_id)
        say(f"Verification run {request.run_id}: dispatched to {settings.backend} for {request.head_sha[:12]}.")
        row = await self.repo.get(request.run_id) or row
        await self._post_status(request, request.run_id)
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
        """Record a run that ended before any backend was asked (the head moved, the section refused it): an
        ``error`` row written ended. It ran nothing, so it supersedes nothing: the branch's active run, another
        job's perhaps, goes on (only a run that dispatches supersedes)."""
        found = await self._found(request, round=round, attempt=attempt)
        if found is not None:
            # This attempt's run was recorded before (a restart, a replay): it is still the one that judges this head,
            # waited on as run() waits on it.
            return await self._resumed(request, found, [], lambda _m: None)
        request = _with_repo(request, normalize_repo_slug(request.repo, self.renames))
        return await self._ended_unasked(request, round, attempt, reason, detail)

    async def _found(self, request: RunRequest, *, round: int, attempt: int) -> dict[str, Any] | None:  # noqa: A002
        return await self.repo.for_attempt(
            job_id=request.job_id,
            head_sha=request.head_sha,
            command_digest=request.command_digest,
            round=round,
            attempt=attempt,
        )

    async def _resumed(
        self, request: RunRequest, found: Mapping[str, Any], known: list[str], say: Callable[[str], None]
    ) -> RunVerdict:
        """The verdict of this attempt's run, recorded before: an ended run's own; an active run's once it ends; a
        stopping run's once its stop ends, so the job's next attempt never starts a second run over a live one
        (section 17). A run stopping for a newer run whose start this process is still asking for is waited on as
        an active one: a refused start gives it back."""
        request = _with_id(request, str(found["id"]))
        # Whatever the row says it still owes: a restart may have come between a state and its post.
        await self._post_status(request, request.run_id)
        if found["status"] in ACTIVE_STATUSES or self._newer_start_in_flight(found):
            return await self._wait(request, found, known, say)
        if found["status"] == STOPPING:
            return await self._await_stop(found)
        return self._verdict_of(found)

    async def _await_stop(self, row: Mapping[str, Any]) -> RunVerdict:
        """The verdict of this attempt's run that is stopping: once its own stop ends, as its waiter would have had
        it. A stop that waits for one of the reconcile's slots is taken out of that queue and run at once: the
        attempt waits for its own run's stop, bounded by that run's deadline, never behind other runs' stops. A
        backend that is down is never waited on: its stop goes on in the background."""
        run_id = str(row["id"])
        if Ending.of(row).reason == "backend_down":
            if run_id not in self._stops and (kept := request_of(row)) is not None:
                self._spawn_stop(kept, row)
            return self._verdict_of(await self.repo.get(run_id) or row)
        self._waited_on.add(run_id)
        try:
            task = self._stops.get(run_id)
            if task is not None and run_id in self._queued:
                task.cancel()  # still waiting for a reconcile slot: it has asked the backend nothing yet
                await asyncio.wait({task})
                task = self._stops.get(run_id)
            if task is None:
                current = await self.repo.get(run_id)
                kept = request_of(current) if current is not None and current["status"] == STOPPING else None
                task = self._spawn_stop(kept, current) if kept is not None and current is not None else None
            if task is not None:
                await asyncio.shield(task)
        finally:
            self._waited_on.discard(run_id)
        return self._verdict_of(await self.repo.get(run_id) or row)

    async def _give_back(
        self,
        request: RunRequest,
        row: Mapping[str, Any],
        refusal: NoVerdict,
        superseded: Sequence[tuple[RunRequest, Mapping[str, Any]]],
        known: list[str],
    ) -> RunVerdict:
        detail = storable(scrub_output(refusal.detail, known))[:500]
        restored = await self.repo.end_unstarted(
            request.run_id,
            reason=refusal.reason,
            finished_at=self.now(),
            report={"detail": detail} if detail else {},
            restore=[
                str(old_row["id"]) for _r, old_row in superseded if str(old_row["job_id"]) not in self._cancelled_jobs
            ],
        )
        for old_request, old_row in superseded:
            if str(old_row["id"]) in restored:
                logger.info("verification_run_restored", run_id=old_row["id"], by=request.run_id)
            else:
                self._spawn_stop(old_request, old_row)
        current = await self.repo.get(request.run_id) or row
        self._count(request.settings.backend, "error", refusal.reason, current)
        await self._post_status(request, request.run_id)
        logger.info(
            "verification_run_ended",
            run_id=request.run_id,
            job_id=request.job_id,
            status="error",
            reason=refusal.reason,
        )
        return self._verdict_of(current)

    async def _asked_to_stop(
        self, run_id: str, known: Sequence[tuple[RunRequest, Mapping[str, Any]]]
    ) -> list[tuple[RunRequest, Mapping[str, Any]]]:
        """Every run still stopping because ``run_id`` superseded it (the ``by`` of its stopping write): what a failed
        start asked to stop, ``known`` among them, and any whose stopping write landed before a failure hid it.
        ``known`` alone when the database cannot say."""
        try:
            rows = await self.repo.stopping_for(run_id)
        except StoredValueTooDeep:
            raise
        except Exception:  # noqa: BLE001 - the reconcile finds the rest
            logger.warning("verification_run_superseded_unread", run_id=run_id, exc_info=True)
            return list(known)
        return [(kept, row) for row in rows if (kept := request_of(row)) is not None]

    async def _after_cancel(
        self, request: RunRequest, known: Sequence[tuple[RunRequest, Mapping[str, Any]]], *, asked: bool
    ) -> None:
        """For a start cancelled while it asked for its run, in the background: the runs it asked to stop, found by
        what superseded them (a cancelled write's included), are given back when its backend was never asked, its
        own row ending ``cancelled``, and stopped otherwise, or when they cannot be given back. The start stops
        counting as in flight only then."""
        try:
            pairs = await self._asked_to_stop(request.run_id, known)
            restored = await self._give_back_unasked(request, pairs, cancelled=True) if not asked else []
            for old_request, old_row in pairs:
                if str(old_row["id"]) not in restored:
                    self._spawn_stop(old_request, old_row)
        except StoredValueTooDeep:
            raise
        except Exception:  # noqa: BLE001 - the reconcile finds the rest
            logger.warning("verification_run_cancelled_start_unhandled", run_id=request.run_id, exc_info=True)
        finally:
            self._starting.discard(request.run_id)

    def _track(self, coroutine: Any) -> asyncio.Task[None]:
        task = asyncio.create_task(coroutine)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    async def _give_back_unasked(
        self,
        request: RunRequest,
        superseded: Sequence[tuple[RunRequest, Mapping[str, Any]]],
        *,
        cancelled: bool = False,
    ) -> list[str]:
        """Give the branch back to the runs a start asked to stop, when its backend was never asked: embry0 failed
        first, or the start was cancelled. ``request``'s row, if written, ends ``error`` (``engine_error``), or
        ``cancelled``, whether it superseded any or none: it ran nothing, so it is never left queued for a stop or a
        replay to wait on. The ids given back; none when that cannot be written either (the caller stops them)."""
        try:
            restored = await self.repo.end_unstarted(
                request.run_id,
                reason=None if cancelled else "engine_error",
                status="cancelled" if cancelled else "error",
                finished_at=self.now(),
                report={
                    "detail": "its start was cancelled before its backend was asked"
                    if cancelled
                    else "embry0 could not record the run before asking its backend"
                },
                restore=[
                    str(old_row["id"])
                    for _r, old_row in superseded
                    if str(old_row["job_id"]) not in self._cancelled_jobs
                ],
            )
        except StoredValueTooDeep:
            raise
        except Exception:  # noqa: BLE001 - the caller stops them instead
            logger.warning("verification_run_give_back_failed", run_id=request.run_id, exc_info=True)
            return []
        await self._post_status(request, request.run_id)
        return restored

    async def _ended_unasked(
        self,
        request: RunRequest,
        round: int,
        attempt: int,
        reason: ErrorReason,
        detail: str,  # noqa: A002
    ) -> RunVerdict:
        now = self.now()
        run = self._new_run(request, round=round, attempt=attempt, queued_at=now, deadline=now)
        await self.repo.insert_ended(
            run, status="error", reason=reason, report={"request": _kept_request(request), "detail": detail[:500]}
        )
        row = await self.repo.get(request.run_id) or {}
        self._count(request.settings.backend, "error", reason, row)
        await self._post_status(request, request.run_id)
        logger.info(
            "verification_run_ended", run_id=request.run_id, job_id=request.job_id, status="error", reason=reason
        )
        return self._verdict_of(row)

    # ---- waiting ---------------------------------------------------------------------------------------------

    def wake(self, run_id: str) -> bool:
        """Wake the waiter of ``run_id`` at once, if this process has one: a webhook delivery about its workflow run
        (spec 7.3), or the local runner, whose run started or ended (8.2). The waiter then reads the run as on any
        poll: what woke it decides nothing. Whether one was woken."""
        event = self._wakers.get(run_id)
        if event is None:
            return False
        event.set()
        return True

    async def _nap(self, run_id: str, seconds: float) -> None:
        """Sleep ``seconds`` between polls, or until :meth:`wake` wakes the run's waiter."""
        event = self._wakers.get(run_id)
        if event is None:
            await self.sleep(seconds)
            return
        if event.is_set():
            event.clear()
            return
        sleeper = asyncio.ensure_future(self.sleep(seconds))
        woken = asyncio.ensure_future(event.wait())
        try:
            await asyncio.wait({sleeper, woken}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            sleeper.cancel()
            woken.cancel()
            event.clear()

    async def _wait(
        self, request: RunRequest, row: Mapping[str, Any], known: list[str], say: Callable[[str], None]
    ) -> RunVerdict:
        """Wait on the run to its end (:meth:`_waiting`), wakeable by :meth:`wake` meanwhile."""
        self._wakers.setdefault(request.run_id, asyncio.Event())
        try:
            return await self._waiting(request, row, known, say)
        finally:
            self._wakers.pop(request.run_id, None)

    async def _waiting(
        self, request: RunRequest, row: Mapping[str, Any], known: list[str], say: Callable[[str], None]
    ) -> RunVerdict:
        settings = request.settings
        backend = self.backends.get(settings.backend)
        if backend is None:
            return await self._stop_with(
                request, row, Ending("error", "backend_down", f"this embry0 runs no {settings.backend} backend")
            )
        handle = handle_of(row)
        queued_at: datetime = row["queued_at"]
        deadline: datetime = row["deadline_at"]
        queue_deadline = queued_at + timedelta(minutes=settings.queue_timeout_minutes)
        started = _was(row) == "running"
        delay = float(settings.poll_seconds_min)
        last_error: str | None = None
        answered = False
        while True:
            current = await self.repo.get(request.run_id)
            if current is not None and current["status"] not in ACTIVE_STATUSES:
                if self._newer_start_in_flight(current):
                    if self.now() < deadline:
                        # A newer run asked this one to stop and is being started: a start the backend refuses gives
                        # this run back, so it is not read as superseded until the newer one is dispatched.
                        await self.sleep(float(settings.poll_seconds_min))
                        continue
                    # Past its deadline the waiter gives up on that start, and says so on the row first: a refusal
                    # then stops the run instead of giving it back, live with nobody waiting on it. A run given back
                    # before that is active again: the read below finds it, and this waiter stops it, past its deadline.
                    await self.repo.abandon(request.run_id)
                again = await self.repo.get(request.run_id)
                if again is not None and again["status"] in ACTIVE_STATUSES:
                    continue  # given back between the two reads: the newer run's start was refused
                # Another writer ended it, or asked it to stop (a newer run superseded it, its job's cancel).
                return self._verdict_of(again or current)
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
                answered = True
            except Exception as exc:  # noqa: BLE001 - read again at the next poll; the deadline bounds it
                last_error = type(exc).__name__
                logger.warning("verification_run_poll_raised", run_id=request.run_id, exc_info=True)
            now = self.now()
            # A run may end between two polls, never seen running: its end then says when it started.
            began = (
                None if observation is None or isinstance(observation, Queued | Cancelled) else observation.started_at
            )
            if not started and (isinstance(observation, Running) or began is not None):
                started = True
                began = min(max(began or now, queued_at), now)  # a backend's clock, held to what this one saw
                await self.repo.started(request.run_id, started_at=began)
                if self.metrics is not None:
                    self.metrics.verification_run_started(
                        backend=settings.backend, queue_seconds=(began - queued_at).total_seconds()
                    )
                say(f"Verification run {request.run_id}: the command started.")
            if isinstance(observation, ENDED):
                verdict = await self._end(request, await self.repo.get(request.run_id) or row, observation, known)
                if await self._lost_to_a_start_in_flight(request.run_id):
                    continue  # given back if that start is refused, when the next poll answers the same end
                return verdict
            if now >= deadline or (not started and now >= queue_deadline and not isinstance(observation, Running)):
                latest: Mapping[str, Any] = await self.repo.get(request.run_id) or row
                if last_error is not None and not answered:
                    # Every poll raised: the backend never answered, whatever the clock says (not the run's queue).
                    ending = Ending("error", "backend_down", "the backend did not answer a single poll")
                elif last_error is not None and now >= deadline:
                    ending = Ending("error", "backend_down", "the backend did not answer before the deadline")
                elif not started:
                    ending = Ending(
                        "error", "queue_timeout", f"not started after {settings.queue_timeout_minutes} minutes"
                    )
                else:
                    ending = Ending("timed_out")
                # The waiter's own stop runs here, not in the background: the job's next attempt must not start a second
                # run while this one may still live at its backend (section 17). Not for a backend that is down: it
                # answers no stop either, and waiting for it would hold the job until the run's deadline.
                verdict = await self._stop_with(request, latest, ending, wait=ending.reason != "backend_down")
                if await self._lost_to_a_start_in_flight(request.run_id):
                    continue  # given back if that start is refused, when this run is stopped after all
                return verdict
            # Never past the run's deadline (or, not started, its queue's): a long backoff (poll_seconds_max is up to
            # ten minutes) would notice it that much later, and its stop would end that much later still.
            due = deadline if started else min(queue_deadline, deadline)
            await self._nap(request.run_id, max(0.0, min(delay, (due - self.now()).total_seconds())))
            if started:
                delay = min(delay * 2, float(settings.poll_seconds_max))

    # ---- stopping --------------------------------------------------------------------------------------------

    def _newer_start_in_flight(self, row: Mapping[str, Any]) -> bool:
        """Whether ``row`` is stopping for a newer run of its branch whose start this process is asking for now: its
        backend may refuse it, which gives this run back. A start a restart interrupted is in flight no more: the
        reconcile stops the runs it superseded."""
        if row.get("status") != STOPPING:
            return False
        report = row.get("report") if isinstance(row.get("report"), Mapping) else {}
        kept = (report or {}).get("stopping")
        newer_id = kept.get("by") if isinstance(kept, Mapping) else None  # set by a supersede's stopping write only
        return bool(newer_id) and str(newer_id) in self._starting

    async def _lost_to_a_start_in_flight(self, run_id: str) -> bool:
        """Whether the waiter's own end, or its own stop, of ``run_id`` lost to a newer run's supersede whose start is
        still in flight: the waiter waits on, as a refused start gives the run back with nobody else waiting on it."""
        current = await self.repo.get(run_id)
        return current is not None and self._newer_start_in_flight(current)

    async def stop(self, request: RunRequest, handle: RunHandle, *, until: datetime) -> bool:
        """Find-then-cancel until ``find`` (or a poll of the handle the row names) sees the run ended, or ``until``.

        Whatever ``cancel`` answers: False is no proof nothing runs (a dispatched run may not be found yet), and
        True may have stopped only a copy a strict ``find`` would not adopt (section 17). True when the run was
        seen ended."""
        backend = self.backends.get(request.settings.backend)
        if backend is None:
            return False
        every = _stop_try_every(request)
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
            left = (until - self.now()).total_seconds()
            if left <= 0:
                logger.warning("verification_run_stop_unconfirmed", run_id=request.run_id)
                return False
            await self.sleep(min(every, left))

    async def _stop_with(
        self, request: RunRequest, row: Mapping[str, Any], ending: Ending, *, wait: bool = False
    ) -> RunVerdict:
        """Ask the run ``row`` names to stop: it is ``stopping`` with ``ending`` as its end, and a stop repeats
        find-then-cancel until it is seen ended or its deadline passes, which records the end (section 17). With
        ``wait`` (the run's own waiter) the stop runs to its end before the verdict; otherwise it goes on in the
        background, and the verdict is ``ending`` at once."""
        run_id = str(row["id"])
        if await self.repo.stopping(run_id, ending.as_dict()):
            current = await self.repo.get(run_id) or row
            task = self._spawn_stop(request, current)
            if wait and task is not None:
                await asyncio.shield(task)
            return self._verdict_of(await self.repo.get(run_id) or current)
        # Ended, or asked to stop, by another writer first: its record is the run's.
        current = await self.repo.get(run_id) or row
        if wait and current.get("status") == STOPPING and run_id in self._stops:
            await asyncio.shield(self._stops[run_id])
            current = await self.repo.get(run_id) or current
        return self._verdict_of(current)

    def _spawn_stop(
        self, request: RunRequest, row: Mapping[str, Any], *, bounded: bool = False
    ) -> asyncio.Task[None] | None:
        """The stop of the run ``row`` names, started unless this process runs it already."""
        run_id = str(row["id"])
        if run_id in self._stops:
            return self._stops[run_id]
        task = asyncio.create_task(self._stop_then_end(request, row, bounded=bounded))
        self._stops[run_id] = task
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    def _stop_until(self, request: RunRequest, row: Mapping[str, Any]) -> datetime:
        """When a stop of ``row``'s run gives up: its deadline, and never before :data:`STOP_GRACE` and two tries
        from now (at most three minutes, whatever the poll setting), so a stop made at the deadline still reaches the
        backend's force-cancel."""
        grace = STOP_GRACE + timedelta(seconds=2 * _stop_try_every(request))
        deadline: datetime = row["deadline_at"]
        return max(self.now() + grace, deadline)

    async def _stop_then_end(self, request: RunRequest, row: Mapping[str, Any], *, bounded: bool) -> None:
        run_id = str(row["id"])
        try:
            current = await self.repo.get(run_id)
            if current is None or current["status"] != STOPPING:
                return  # its stop ended meanwhile (another stop of it, before a restart or in this process)
            row = current
            if bounded and run_id not in self._waited_on:
                if self._reconcile_slots is None:
                    self._reconcile_slots = asyncio.Semaphore(max(1, self.reconcile_concurrency))
                self._queued.add(run_id)
                try:
                    await self._reconcile_slots.acquire()
                finally:
                    self._queued.discard(run_id)
                try:
                    seen = await self.stop(request, handle_of(row), until=self._stop_until(request, row))
                finally:
                    self._reconcile_slots.release()
            else:
                seen = await self.stop(request, handle_of(row), until=self._stop_until(request, row))
            ending = Ending.of(row)
            ended = await self.repo.finish(
                run_id,
                status=ending.status,
                reason=ending.reason if ending.status == "error" else None,
                finished_at=self.now(),
                report={"stopped": {"seen_ended": seen}, **({"detail": ending.detail} if ending.detail else {})},
                from_statuses=(STOPPING,),
            )
            if ended:
                self._count(str(row["backend"]), ending.status, ending.reason, row)
                logger.info("verification_run_stopped", run_id=run_id, status=ending.status, seen_ended=seen)
                await self._post_status(request, run_id)
        except StoredValueTooDeep:
            raise  # a row embry0 cannot read is never stopped on a guess (#527)
        except Exception:  # noqa: BLE001 - the reconcile resumes what is left
            logger.warning("verification_run_stop_failed", run_id=run_id, exc_info=True)
        finally:
            self._stops.pop(run_id, None)

    async def _supersede(self, request: RunRequest) -> list[tuple[RunRequest, Mapping[str, Any]]]:
        """Ask every active run of the branch, under any of the repository's slugs, to stop and end ``superseded``:
        each is ``stopping``, so the new run's row can be written at once. The stops to start, once the new run is
        started: the new run never waits for them. A failure part way through loses this list: the runs it asked to
        stop are found again by the ``by`` their stopping write records (:meth:`_asked_to_stop`)."""
        to_stop: list[tuple[RunRequest, Mapping[str, Any]]] = []
        variants = repo_slug_variants(request.repo, self.renames)
        for row in await self.repo.active_on_branch(variants, request.branch):
            if str(row["id"]) == request.run_id:
                continue
            note = {"superseded_by": request.run_id, "superseded_on": request.head_sha}
            await self.repo.note(str(row["id"]), note)
            logger.info("verification_run_superseding", run_id=row["id"], by=request.run_id)
            kept = request_of(row)
            ending = Ending("superseded", None, f"superseded by {request.run_id} on {request.head_sha[:12]}")
            if kept is None:
                # A row that kept no request cannot be found at its backend again: it is recorded at once.
                await self.repo.finish(str(row["id"]), status="superseded", finished_at=self.now(), report=note)
                continue
            # Who asked it to stop goes in the stopping write itself, never in the note alone: a note outlives a
            # stopping write that lost to another writer (the job's cancel, the run's own deadline), and a start
            # that ran nothing must never give back a run it did not stop.
            if await self.repo.stopping(str(row["id"]), {**ending.as_dict(), "by": request.run_id}):
                to_stop.append((kept, row))  # its stop reads the row again before it stops anything
        return to_stop

    def _new_run(
        self,
        request: RunRequest,
        *,
        round: int,
        attempt: int,
        queued_at: datetime,
        deadline: datetime,  # noqa: A002
    ) -> NewRun:
        return NewRun(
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

    async def _insert(
        self,
        request: RunRequest,
        *,
        round: int,  # noqa: A002
        attempt: int,
        queued_at: datetime,
        deadline: datetime,
    ) -> None:
        import asyncpg

        run = self._new_run(request, round=round, attempt=attempt, queued_at=queued_at, deadline=deadline)
        for _ in range(3):
            try:
                await self.repo.insert(run)
                return
            except asyncpg.UniqueViolationError:
                # Another writer started a run of the branch meanwhile: it is superseded too, its stop at once.
                for old_request, old_row in await self._supersede(request):
                    self._spawn_stop(old_request, old_row)
        await self.repo.insert(run)

    def cancel_job(self, job_id: str) -> asyncio.Task[None]:
        """Ask every active run of a cancelled job to stop and end ``cancelled``; the stops go on in the background
        (spec 7.6), so a job's cancel never waits for them."""
        self._cancelled_jobs.add(job_id)  # at once, before any await: a refusal after this gives none of them back
        task = asyncio.create_task(self._cancel_job(job_id))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    async def _cancel_job(self, job_id: str) -> None:
        try:
            # A run of the job stopping for a newer run whose start is in flight has no waiter now: marked, a refusal
            # of that start stops it instead of giving it back (end_unstarted refuses a marked run).
            await self.repo.abandon_job(job_id)
            for row in await self.repo.active_of_job(job_id):
                await self._ask_to_stop(row, Ending("cancelled", None, "its job was cancelled"))
            # And again: a newer run's supersede that landed after the first mark took a run of the job out of
            # the active ones before its stop was asked for.
            await self.repo.abandon_job(job_id)
        except Exception:  # noqa: BLE001 - the reconcile finds what is left
            logger.warning("verification_run_cancel_failed", job_id=job_id, exc_info=True)

    async def _ask_to_stop(self, row: Mapping[str, Any], ending: Ending, *, bounded: bool = False) -> None:
        kept = request_of(row)
        if kept is None:
            await self.repo.finish(str(row["id"]), status=ending.status, reason=ending.reason, finished_at=self.now())
            return
        if await self.repo.stopping(str(row["id"]), ending.as_dict()):
            self._spawn_stop(kept, await self.repo.get(str(row["id"])) or row, bounded=bounded)

    async def reconcile(self) -> int:
        """Stop the runs nobody waits on any more: the active runs of jobs that ended (recorded ``cancelled``), and the
        runs asked to stop whose stop a restart ended. The stops go on in the background, at most
        ``reconcile_concurrency`` at once, and a run this process is stopping already is left to that stop. A run
        asked to stop whose kept request this release cannot read is ended past its deadline
        (:meth:`_end_unreadable_stop`). The count of runs taken up."""
        taken = 0
        for row in await self.repo.active_of_ended_jobs(ENDED_JOB_STATUSES):
            await self._ask_to_stop(row, Ending("cancelled", None, "its job ended"), bounded=True)
            taken += 1
        for row in await self.repo.stopping_rows():
            current = await self.repo.get(str(row["id"]))
            if current is None or current["status"] != STOPPING or str(row["id"]) in self._stops:
                continue  # ended meanwhile, or this process is stopping it already
            if self._newer_start_in_flight(current):
                continue  # the start that asked it to stop has not answered: a refusal gives it back, live
            row = current
            kept = request_of(row)
            if kept is not None:
                self._spawn_stop(kept, row, bounded=True)
                taken += 1
            elif await self._end_unreadable_stop(row):
                taken += 1
        if taken:
            logger.info("verification_runs_reconciled", runs=taken)
        if self.statuses is not None and (self._reposting is None or self._reposting.done()):
            task = asyncio.create_task(self._repost())
            self._reposting = task
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)
        return taken

    async def _repost(self) -> None:
        """The reconcile's pass of owed posts, in the background. Never raises."""
        try:
            reposted = await self._post_owed()
        except Exception:  # noqa: BLE001 - the next reconcile's pass tries again
            logger.warning("verification_status_posts_unretried", exc_info=True)
            return
        if reposted:
            logger.info("verification_status_posts_retried", runs=reposted)

    async def _end_unreadable_stop(self, row: Mapping[str, Any]) -> bool:
        """End a run asked to stop whose kept request this release cannot read (a row an earlier release wrote, whose
        section this one refuses), once its deadline has passed: its stop needs the request to go on, so nothing else
        would ever end it. It ends as its stop would have recorded it (``report.stopping``). Before its deadline it is
        left alone, since a release that can read it may still go on with its stop; past it a readable stop gives up
        too, at most :data:`STOP_GRACE` and two tries later (it waits that long only for a backend's force-cancel,
        which an unreadable request cannot send), and records this end. The write is conditional, so an end another writer
        recorded first stands. Nothing is posted: a post needs the validated request (its forge, repository and
        section), and the head keeps the run's last state under its context until a newer run posts there. Whether it
        was ended."""
        deadline = row.get("deadline_at")
        now = self.now()
        if deadline is None or deadline > now:
            return False
        ending = Ending.of(row)
        ended = await self.repo.finish(
            str(row["id"]),
            status=ending.status,
            reason=ending.reason if ending.status == "error" else None,
            finished_at=now,
            report={
                "stopped": {"unread": True},
                "detail": ending.detail or "its request could not be read, so its stop could not go on",
            },
            from_statuses=(STOPPING,),
        )
        if ended:
            self._count(str(row["backend"]), ending.status, ending.reason, row)
            logger.warning("verification_run_unreadable_stop_ended", run_id=str(row["id"]), status=ending.status)
        return ended

    async def _post_owed(self) -> int:
        """Post again the ends a failed try left owed (section 11): each status context's newest run of a head that
        ended within :data:`OWED_POST_WINDOW` and whose end the forge has not taken. Each run waits
        :data:`OWED_POST_BACKOFF`, doubled per try, since its last try, and gives up after :data:`OWED_POST_TRIES`; a
        post the forge refused is not made again (the readiness check says why). Whether a run still owes a try is
        read again under its head's lock when its turn comes (:meth:`_post_status`), and the try is counted there
        before it is made. The count of posts made."""
        if self.statuses is None:
            return 0
        made = 0
        for row in await self.repo.owed_status_posts(ENDED_STATUSES, since=self.now() - OWED_POST_WINDOW):
            run_id = str(row["id"])
            if run_id in self._unread_owed:
                continue
            kept = request_of(row, quiet=True)
            if kept is None:
                # A post needs the validated request (its forge, repository and section): none can be made. Said once.
                self._unread_owed.add(run_id)
                logger.info("verification_status_post_unreadable", run_id=run_id)
                continue
            if await self._post_status(kept, run_id, owed=True):
                made += 1
        return made

    async def _owed_try(self, run_id: str, row: Mapping[str, Any], state: str) -> int | None:
        """Count a re-post's try on the row as it reads now, before the post: the try's number, or None when the run
        owes none now (refused, its tries spent, its backoff not passed) or the count cannot be written. A try that
        cannot be counted is not made, so the bound holds whatever the database does with the post's own record."""
        report = row.get("report") if isinstance(row.get("report"), Mapping) else {}
        last = (report or {}).get("status_post")
        tries = 0
        if isinstance(last, Mapping) and last.get("state") == state:
            tries = int(last.get("tries") or 1)
            if last.get("refused") or tries >= OWED_POST_TRIES:
                return None
            at = _parsed(last.get("at"))
            if at is not None and self.now() - at < OWED_POST_BACKOFF * 2 ** (tries - 1):
                return None
        base: Mapping[str, Any] = last if tries and isinstance(last, Mapping) else {"state": state, "ok": False}
        try:
            await self.repo.note(run_id, {"status_post": {**base, "tries": tries + 1, "at": self.now().isoformat()}})
        except StoredValueTooDeep:
            raise
        except Exception:  # noqa: BLE001 - not counted, not made: the next pass tries again
            logger.warning("verification_status_post_uncounted", run_id=run_id, exc_info=True)
            return None
        return tries + 1

    async def settle(self) -> None:
        """Wait for every background stop to end, for a test. A shutdown does not wait for them (a stop may last
        until its run's deadline): the reconcile resumes a stopping run after the restart."""
        # Only the tasks not done: gathering tasks that are all done returns a finished future, and awaiting it never
        # yields, so a done task whose discard callback is still queued would keep this loop spinning for good. And
        # wait, not gather: a settle cancelled (a test's timeout) must not cancel the stops it was waiting for.
        while pending := [task for task in self._tasks if not task.done()]:
            await asyncio.wait(pending)

    # ---- recording -------------------------------------------------------------------------------------------

    async def _end(
        self, request: RunRequest, row: Mapping[str, Any], observation: Observation, known: list[str]
    ) -> RunVerdict:
        status, reason = outcome_of(observation, request.settings)
        tail = getattr(observation, "output_tail", "") or ""
        out_files: Sequence[OutFile] = observation.out_files if isinstance(observation, Exited) else ()
        kept = kept_output(tail, out_files, output_tail_kib=request.settings.output_tail_kib, scrub_values=known)
        detail = storable(scrub_output(observation.detail, known))[:500] if isinstance(observation, NoVerdict) else ""
        exit_code = observation.exit_code if isinstance(observation, Exited) else None
        if status not in ("passed", "failed"):
            exit_code = exit_code if status == "error" and reason == "error_exit_code" else None
        extra: dict[str, Any] = {"out_files": list(kept.out_files)}
        if detail:
            extra["detail"] = detail
        ended = await self.repo.finish(
            request.run_id,
            status=status,
            finished_at=self.now(),
            reason=reason if status == "error" else None,
            exit_code=exit_code,
            output_tail=kept.output_tail,
            failing_tests=kept.failing_tests,
            report=extra,
        )
        current = await self.repo.get(request.run_id)
        if not ended:
            # Another writer ended it, or asked it to stop, first (a supersede, a cancel): its record is the run's.
            return self._verdict_of(current or row)
        self._count(request.settings.backend, status, reason, current or row)
        await self._post_status(request, request.run_id)
        logger.info(
            "verification_run_ended",
            run_id=request.run_id,
            job_id=request.job_id,
            backend=request.settings.backend,
            status=status,
            reason=reason,
            exit_code=exit_code,
        )
        return self._verdict_of(current or row)

    async def _post_status(self, request: RunRequest, run_id: str, *, owed: bool = False) -> bool:
        """Post on the run's head, under the section's ``status_context``, the state its row records now: ``pending``
        while it is active or stopping, its end's once it has ended (spec D4, section 11). Only the newest run of the
        head under that context posts: an older run's end (a stop that gave up late, a retry's first try) is kept on
        its row, never shown over a newer run's state. The row is read under a lock of the head's (repository, head
        and context), so the posts of all its runs made at once (a dispatch, a stop's end) land in order, and the last
        one posted is the newest run's latest; a state the row says was posted already is not posted again. A post
        the forge refuses is kept on the row and counted, and nothing here fails the run (spec section 6). With
        ``owed`` (the reconcile's re-post, :meth:`_post_owed`), the try is counted first, from the row read under
        the lock, and only when the run still owes one. Whether a post was made."""
        context = request.settings.status_context
        if self.statuses is None or not context:
            return False
        made = False
        try:
            head = (normalize_repo_slug(request.repo, self.renames).lower(), request.head_sha, context)
            async with self._status_lock(head):
                row = await self.repo.get(run_id)
                if row is None:
                    return False
                newest = await self.repo.latest_for_head(
                    repo_slug_variants(request.repo, self.renames), str(row["head_sha"]), context=context
                )
                if newest is not None and str(newest["id"]) != run_id:
                    return False  # a newer run of the head says what the head shows under this context
                state = state_of(str(row["status"]))
                if row.get("status_posted") == state:
                    return False
                tries: int | None = None
                if owed:
                    tries = await self._owed_try(run_id, row, state)
                    if tries is None:
                        return False
                posted = await self.statuses.post(
                    repo=request.repo,
                    forge=request.forge,
                    sha=str(row.get("head_sha") or request.head_sha),
                    state=state,
                    context=context,
                    description=_status_words(row, state),
                    target_url=str(row.get("external_url") or "") or self.job_page(request.job_id),
                )
                made = True
                if posted.ok:
                    await self.repo.status_posted(run_id, state)
                if tries is None:
                    report = row.get("report") if isinstance(row.get("report"), Mapping) else {}
                    previous = (report or {}).get("status_post")
                    tries = (
                        int(previous.get("tries") or 1) + 1
                        if isinstance(previous, Mapping) and previous.get("state") == state
                        else 1
                    )
                record = {**posted.as_record(context=context, at=self.now()), "tries": tries}
                await self.repo.note(run_id, {"status_post": record})
            if self.metrics is not None:
                self.metrics.verification_status_posted(
                    forge=request.forge, result="posted" if posted.ok else ("refused" if posted.refused else "failed")
                )
        except StoredValueTooDeep:
            raise  # a row embry0 cannot read is never posted on a guess (#527)
        except Exception:  # noqa: BLE001 - a status that could not be posted or recorded never fails the run
            logger.warning("verification_status_post_unrecorded", run_id=run_id, exc_info=True)
        return made

    @asynccontextmanager
    async def _status_lock(self, head: tuple[str, str, str]) -> AsyncIterator[None]:
        """The head's status lock (repository, head and context), held while one post reads its run's row and
        posts; dropped once nobody holds or waits for it."""
        entry = self._status_locks.setdefault(head, (asyncio.Lock(), [0]))
        lock, users = entry
        users[0] += 1
        try:
            async with lock:
                yield
        finally:
            users[0] -= 1
            if not users[0]:
                self._status_locks.pop(head, None)

    def _count(self, backend: str, status: str, reason: str | None, row: Mapping[str, Any]) -> None:
        if self.metrics is None:
            return
        started = row.get("started_at")
        seconds = (self.now() - started).total_seconds() if isinstance(started, datetime) else None
        self.metrics.verification_run_ended(backend=backend, outcome=status, seconds=seconds)
        if status == "error" and reason:
            self.metrics.verification_backend_error(backend=backend, reason=reason)

    @staticmethod
    def _verdict_of(row: Mapping[str, Any]) -> RunVerdict:
        """The verdict a row gives: an ended run's own, or the end a run asked to stop will record."""
        report = row.get("report") if isinstance(row.get("report"), Mapping) else {}
        tests = row.get("failing_tests")
        started, finished = row.get("started_at"), row.get("finished_at")
        seconds = (
            (finished - started).total_seconds()
            if isinstance(started, datetime) and isinstance(finished, datetime)
            else None
        )
        status, reason, detail = row["status"], row.get("reason"), str((report or {}).get("detail") or "")
        if status == STOPPING:
            ending = Ending.of(row)
            status, reason, detail = ending.status, ending.reason, ending.detail
        return RunVerdict(
            run_id=str(row["id"]),
            status=status,
            head_sha=str(row["head_sha"]),
            round=int(row["round"]),
            attempt=int(row["attempt"]),
            reason=reason,
            detail=detail,
            exit_code=row.get("exit_code"),
            output_tail=str(row.get("output_tail") or ""),
            failing_tests=tuple(str(t) for t in tests) if isinstance(tests, list) else (),
            out_files=tuple(f for f in (report or {}).get("out_files") or () if isinstance(f, Mapping)),
            external_url=str(row.get("external_url") or ""),
            seconds=seconds,
        )

    # The verdict an ended row gives; the old name, kept for callers that read a row they know ended.
    _from_row = _verdict_of


def _was(row: Mapping[str, Any]) -> str:
    """A row's status, or for a stopping row the status it had when it was asked to stop."""
    if row.get("status") != STOPPING:
        return str(row.get("status") or "")
    report = row.get("report") if isinstance(row.get("report"), Mapping) else {}
    kept = (report or {}).get("stopping")
    return str(kept.get("was") or "") if isinstance(kept, Mapping) else ""


def _status_words(row: Mapping[str, Any], state: StatusState) -> str:
    """A commit status's description: what the run is doing, or how it ended, in a few words."""
    status = str(row.get("status") or "")
    if state == "pending":
        return "embry0 is running the verification run on this commit"
    if status == "passed":
        return "the verification run passed"
    if status == "failed":
        tests = row.get("failing_tests") if isinstance(row.get("failing_tests"), list) else []
        named = f": {', '.join(str(t) for t in tests[:3])}" if tests else ""
        return f"the verification run failed with exit code {row.get('exit_code')}{named}"
    if status == "timed_out":
        return "the verification run timed out"
    report = row.get("report") if isinstance(row.get("report"), Mapping) else {}
    if status == "superseded":
        sha = str((report or {}).get("superseded_on") or "")[:12]
        return f"superseded by {sha}" if sha else "superseded by a newer run of the branch"
    if status == "cancelled":
        return "the verification run was cancelled"
    return f"the verification run gave no verdict ({row.get('reason') or 'error'})"


def _parsed(value: Any) -> datetime | None:
    """A recorded ISO time, or None when it is missing or unreadable."""
    try:
        return datetime.fromisoformat(str(value)) if value else None
    except ValueError:
        return None


def _with_id(request: RunRequest, run_id: str) -> RunRequest:
    from dataclasses import replace

    return replace(request, run_id=run_id)


def _with_repo(request: RunRequest, repo: str) -> RunRequest:
    from dataclasses import replace

    return replace(request, repo=repo)


def _kept_request(request: RunRequest) -> dict[str, Any]:
    """What a row keeps of its request: enough to stop the run from the row alone. No credential: the section
    holds none (its command is refused one), and the forge's credential is never on a request."""
    settings = request.settings.model_dump(mode="json")
    if request.settings.backend != "local_runner" or not settings["local_probe_image"]:
        # A release from before the key refuses it (:func:`request_of`), and after a rollback could not read the row.
        del settings["local_probe_image"]
    return {"repo": request.repo, "forge": request.forge, "settings": settings}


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
