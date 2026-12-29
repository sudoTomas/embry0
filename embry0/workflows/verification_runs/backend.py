"""What a verification-run backend is: what it is asked, and the closed vocabulary it answers in.

The engine (spec 2026-12-10, sections 4 and 9) owns the run's row, its
verdict and the job: it builds a :class:`RunRequest`, asks the backend named
by the repository's section to :meth:`~VerificationBackend.start` it, keeps
the :class:`RunHandle` it gets on the row, reads the run with
:meth:`~VerificationBackend.poll` until it has ended, and
:meth:`~VerificationBackend.cancel`\\ s it when a newer run supersedes it or
its job is cancelled. A backend owns only its own place: a workflow run on
GitHub (``github_workflow``) or a container on the verify daemon
(``local_runner``).

The contract every backend keeps, the fake included (:mod:`.fake`):

- **start** answers a handle, or :class:`NoVerdict` when the run cannot be
  started at all (no credential, the daemon down), never raises for that.
  The handle may name no external id yet: a dispatch a server answers with
  no run id (an older GitHub Enterprise Server's 204) is a run that exists
  and is not found yet.
- **find** answers the run started for a request, matched on at least
  embry0's run id (the run name that carries it, a container's label; a
  backend may also check more, such as the workflow and its ref): its handle
  with the external id, None while there is none, or :class:`NoVerdict`
  (``run_ambiguous``) when more than one carries the id. It is how the
  engine finds a run whose start it never saw answered: the 204 fallback,
  or a crash between the dispatch and storing the id on the row.
- **poll** takes a handle that names its external id, and answers
  :class:`Queued`, :class:`Running`, or one of the ends: :class:`Exited`
  (the command ran to an exit status, read from where the command cannot
  write it), :class:`TimedOut`, :class:`NoVerdict` or :class:`Cancelled`.
  Once a run has ended, every later poll answers the same end. An answer
  names when the command started (``started_at``) where the backend knows it:
  a run may end before it is ever polled as running. It is no part of what the
  run ended in, so it does not tell two answers apart.
- **cancel** stops an active run, whose polls then answer
  :class:`Cancelled`, and does nothing to one that has ended. Given a handle
  with no external id, it finds the run by its run id first, and stops
  every run carrying that id when more than one does: run ids are embry0's
  own, so none of them is another's. It answers whether it stopped any,
  and neither answer ends the engine's find-then-cancel loop: False is no
  promise that nothing runs (a dispatched run may not be found yet), and
  True may have stopped only a copy someone dispatched with the id, which a
  strict ``find`` would not adopt. The engine repeats find-then-cancel until
  ``find`` sees the run itself ended or the run's deadline passes, and
  records the row only then.
- A handle rebuilt from the row's ``id``, ``external_id`` and
  ``external_url`` reads the same run: the engine re-attaches to an active
  run after a deploy or a restart.
- **readiness** says, without starting anything, whether the backend could
  run the repository's runs now (:class:`Check`).
- **Output** is answered as its end, at most the request's
  ``output_tail_kib`` KiB of UTF-8, cut by bytes on a character boundary
  (:func:`trim_tail`); an observation refuses a tail over
  :data:`OUTPUT_TAIL_MAX_BYTES`, the most ``verification_runs.output_tail``
  holds. A backend decodes the bytes a run wrote with ``errors="replace"``:
  the output is the repository's, any bytes at all, and a lone surrogate
  that ``surrogateescape`` would leave in the text cannot be encoded, so
  :func:`trim_tail` raises on it.

What a backend answers is unreviewed: its output tail and details come from
the repository's code. The engine scrubs every text before it is stored,
logged or shown; a backend never puts a credential in what it sends or
answers.
"""

from __future__ import annotations

import hashlib
import re
import secrets
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Final, Literal, Protocol, runtime_checkable

from embry0.settings.sections.verification_runs import BACKENDS, Backend, VerificationRunsSettings

__all__ = [
    "ACTIVE_STATUSES",
    "LIVE_STATUSES",
    "STOPPING",
    "BACKENDS",
    "ENDED_STATUSES",
    "Backend",
    "Backends",
    "Cancelled",
    "Check",
    "ENDED",
    "ErrorReason",
    "Exited",
    "Forge",
    "NoVerdict",
    "OUTPUT_TAIL_MAX_BYTES",
    "Observation",
    "OutFile",
    "Queued",
    "RunHandle",
    "RunRequest",
    "RunStatus",
    "Running",
    "TimedOut",
    "VerificationBackend",
    "command_digest",
    "new_run_id",
    "trim_tail",
]

#: The forges a repository a run verifies may be on.
Forge = Literal["github", "gitlab"]
#: The most output a run's row keeps, in bytes of UTF-8: ``verification_runs.output_tail``'s cap, and the section's
#: largest ``output_tail_kib``.
OUTPUT_TAIL_MAX_BYTES: Final = 512 * 1024

#: A run's status on its row (``verification_runs.status``).
RunStatus = Literal[
    "queued",
    "dispatched",
    "running",
    "stopping",
    "passed",
    "failed",
    "error",
    "timed_out",
    "superseded",
    "cancelled",
]
#: The statuses of a run that is the branch's live run: at most one per repository and branch (D11).
ACTIVE_STATUSES: Final[tuple[RunStatus, ...]] = ("queued", "dispatched", "running")
#: A run asked to stop that its backend has not shown ended (migration 171): no longer the branch's run, not ended.
STOPPING: Final = "stopping"
#: The statuses of a run that has not ended.
LIVE_STATUSES: Final[tuple[RunStatus, ...]] = (*ACTIVE_STATUSES, "stopping")
#: The statuses of a run that has ended.
ENDED_STATUSES: Final[tuple[RunStatus, ...]] = ("passed", "failed", "error", "timed_out", "superseded", "cancelled")

#: Why a run gave no verdict (``verification_runs.reason``). A closed set, since metrics label by it; a backend
#: that finds a new way to fail adds it here.
ErrorReason = Literal[
    # The section or the repository does not let the run start.
    "not_configured",  # the backend lacks what it needs: workflow_repository, runner_image
    "forge_unsupported",  # github_workflow verifies GitHub repositories only
    "verify_repository_refused",  # the verify repository is another owner's, or the repository itself
    "no_verify_credential",  # nothing resolves for role verify (github_workflow)
    "no_runner_daemon",  # VERIFY_RUNNER_DOCKER_HOST is not set (local_runner)
    "backend_down",  # the backend is not there, or its health probe failed
    # The run did not judge the head.
    "head_moved",  # the branch tip is not the commit the coding run pushed
    "queue_timeout",  # still waiting to start after queue_timeout_minutes
    "error_exit_code",  # the command exited with one of error_exit_codes
    "result_mismatch",  # the result names another run, another commit or another command
    "result_missing",  # the run left no result to read (github_workflow: no verification-result artifact)
    "result_unreadable",  # the result could not be read within its limits (too large, a path leaving it, not JSON)
    "result_disagrees",  # the result's exit code and the run's own conclusion disagree
    "checkout_failed",  # the local runner could not build the head's work tree on its daemon
    "sweep_failed",  # the local runner's daemon kept something a run left
    "runner_lost",  # the run's container or workflow run is gone with no exit recorded
    "run_ambiguous",  # more than one run carries the run's id, so none is adopted
    # embry0's own side.
    "head_unreadable",  # the branch's tip could not be read from the forge (three tries), so no head was verified
    "engine_error",  # embry0 could not record or read the run (its database); logged and counted
]

#: The id of a run: ``vr_`` and a ULID, 26 characters of lowercase Crockford base32 (no i, l, o or u).
_ALPHABET: Final = "0123456789abcdefghjkmnpqrstvwxyz"
RUN_ID: Final = re.compile(r"vr_[0-9a-hjkmnp-tv-z]{26}")
_SHA: Final = re.compile(r"[0-9a-f]{40}")


def new_run_id(*, now_ms: int | None = None) -> str:
    """A new run id: ``vr_``, then 48 bits of the time in milliseconds and 80 random bits, in base32.

    Ids sort by when they were made, and one is told from another by its
    random part alone, so two made in one millisecond still differ.
    """
    millis = int(time.time() * 1000) if now_ms is None else now_ms
    value = (millis & ((1 << 48) - 1)) << 80 | secrets.randbits(80)
    chars = []
    for _ in range(26):
        chars.append(_ALPHABET[value & 31])
        value >>= 5
    return "vr_" + "".join(reversed(chars))


def run_id_time(run_id: str) -> datetime:
    """When ``run_id`` was made, to the millisecond: the 48 bits of time :func:`new_run_id` put first. A run is
    dispatched after its id is made, so this bounds from below when the forge can have created it."""
    if not RUN_ID.fullmatch(run_id):
        raise ValueError(f"not a run id: {run_id!r}")
    value = 0
    for char in run_id[3:]:
        value = value << 5 | _ALPHABET.index(char)
    return datetime.fromtimestamp((value >> 80) / 1000, tz=UTC)


def trim_tail(text: str, max_bytes: int) -> str:
    """The end of ``text``, at most ``max_bytes`` bytes of UTF-8, cut on a character boundary.

    A character the cut would split is left out whole, so the tail is always
    valid UTF-8 and never longer than asked. Text holding a lone surrogate
    raises :class:`UnicodeEncodeError`: decode output with ``errors="replace"``.
    """
    if max_bytes < 0:
        raise ValueError("a tail is 0 bytes or more")
    data = text.encode("utf-8")
    if len(data) <= max_bytes:
        return text
    return data[len(data) - max_bytes :].decode("utf-8", errors="ignore")


def _check_tail(tail: str) -> None:
    if len(tail.encode("utf-8")) > OUTPUT_TAIL_MAX_BYTES:
        raise ValueError(f"an output tail is at most {OUTPUT_TAIL_MAX_BYTES} bytes of UTF-8: trim it with trim_tail")


#: What :attr:`RunRequest.command` strips from either end of the section's command.
COMMAND_SURROUNDINGS: Final = " \t\n"


def command_digest(command: str) -> str:
    """The sha256 of ``command`` as UTF-8, hex: what tells two runs of one head apart when the command changed."""
    return hashlib.sha256(command.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class RunRequest:
    """One run, as the engine asks a backend for it: the head a job pushed, and the job's copy of the section."""

    run_id: str
    job_id: str
    #: ``owner/name``, as the forge names it.
    repo: str
    #: The forge ``repo`` is on: what the local runner fetches from, and what github_workflow refuses but GitHub.
    forge: Forge
    branch: str
    base_branch: str
    #: The commit to verify: the branch tip the coding run pushed, 40 hex.
    head_sha: str
    pr_number: int | None
    #: The section as the job read it when it started (D13).
    settings: VerificationRunsSettings

    def __post_init__(self) -> None:
        if RUN_ID.fullmatch(self.run_id) is None:
            raise ValueError("a run id is vr_ and 26 characters of lowercase base32 (new_run_id)")
        if _SHA.fullmatch(self.head_sha) is None:
            raise ValueError("the head is a commit id of 40 lowercase hex digits")
        if not (self.job_id and self.repo and self.branch and self.base_branch):
            raise ValueError("a run names its job, repository, branch and base branch")
        if self.forge not in ("github", "gitlab"):
            raise ValueError("a run's repository is on github or gitlab")
        if self.pr_number is not None and self.pr_number < 1:
            raise ValueError("a pull request number is 1 or more")
        if not self.settings.command:
            raise ValueError("a run needs a command: an empty command turns verification runs off")

    @property
    def command(self) -> str:
        """The command a backend runs: the section's, without its surrounding spaces, tabs and line breaks. A
        ``command: |`` block ends in a line break, and none of these means anything to ``bash -c`` (the section
        refuses a last line ending in a line continuation, the one case where it would); a forge that trims what it
        is sent would otherwise make every result's digest another command's (github_workflow, 7.4)."""
        return self.settings.command.strip(COMMAND_SURROUNDINGS)

    @property
    def command_digest(self) -> str:
        """The digest of :attr:`command`, the command run, which a result must carry (section 17)."""
        return command_digest(self.command)


@dataclass(frozen=True)
class RunHandle:
    """How a backend finds a run again: what the engine keeps on the row, enough to re-attach after a restart."""

    run_id: str
    #: The GitHub workflow run's id, or the runner container's; None for a run dispatched and not found yet, which
    #: :meth:`VerificationBackend.find` finds by ``run_id``.
    external_id: str | None = None
    #: Where a person reads the run: the GitHub run's page; empty when there is none.
    external_url: str = ""

    def __post_init__(self) -> None:
        if RUN_ID.fullmatch(self.run_id) is None:
            raise ValueError("a handle names the run's id, vr_ and 26 characters of lowercase base32")
        if self.external_id is not None and not self.external_id:
            raise ValueError("an external id is None until the run is found, never empty")


@dataclass(frozen=True)
class OutFile:
    """A file the command wrote under ``$EMBRY0_VERIFY_OUT``, such as a JUnit report, read back as text."""

    path: str
    text: str


@dataclass(frozen=True)
class Queued:
    """Waiting to start: in GitHub's queue, or the local runner's."""


@dataclass(frozen=True)
class Running:
    """The command is running."""

    #: When it started, by the backend's own word; None where it does not say.
    started_at: datetime | None = field(default=None, compare=False)


@dataclass(frozen=True)
class Exited:
    """The command ran to an exit status, taken from the run's state (a container's, or the run job's conclusion
    cross-checked with its result), never from its output. What the status means is the engine's (spec 9.1)."""

    exit_code: int
    output_tail: str = ""
    out_files: tuple[OutFile, ...] = ()
    started_at: datetime | None = field(default=None, compare=False)

    def __post_init__(self) -> None:
        if not 0 <= self.exit_code <= 255:
            raise ValueError("an exit status is 0 to 255")
        _check_tail(self.output_tail)


@dataclass(frozen=True)
class TimedOut:
    """The command ran past ``timeout_minutes`` and was stopped."""

    output_tail: str = ""
    started_at: datetime | None = field(default=None, compare=False)

    def __post_init__(self) -> None:
        _check_tail(self.output_tail)


@dataclass(frozen=True)
class NoVerdict:
    """The run ended, or could not start, without judging the head."""

    reason: ErrorReason
    #: Why, in words a person reads on the job page: names no credential.
    detail: str = ""
    output_tail: str = ""
    #: None when the command never started too.
    started_at: datetime | None = field(default=None, compare=False)

    def __post_init__(self) -> None:
        _check_tail(self.output_tail)


@dataclass(frozen=True)
class Cancelled:
    """The run was stopped at embry0's request: a newer run superseded it, or its job was cancelled."""


#: What a poll answers.
Observation = Queued | Running | Exited | TimedOut | NoVerdict | Cancelled
#: The observations of a run that has ended: every later poll answers the same.
ENDED: Final = (Exited, TimedOut, NoVerdict, Cancelled)


@dataclass(frozen=True)
class Check:
    """One line of a repository's readiness: what was checked, whether it holds, and why not."""

    #: What is checked, such as ``configuration``, ``credential``, ``backend``, ``workflow``, ``daemon``.
    name: str
    ok: bool
    #: What holds, or what to do: names no credential a reader may not read.
    detail: str
    #: The reason a run would end in error while this check fails; None when it holds.
    reason: ErrorReason | None = None


@runtime_checkable
class VerificationBackend(Protocol):
    """A place a verification run runs. Every method keeps the contract in this module's docstring."""

    @property
    def name(self) -> Backend: ...

    async def start(self, request: RunRequest) -> RunHandle | NoVerdict: ...

    async def find(self, request: RunRequest) -> RunHandle | NoVerdict | None: ...

    async def poll(self, request: RunRequest, handle: RunHandle) -> Observation: ...

    async def cancel(self, request: RunRequest, handle: RunHandle) -> bool: ...

    async def readiness(self, repo: str, forge: str, settings: VerificationRunsSettings) -> tuple[Check, ...]: ...


#: The backends one process runs, by name. A name missing here is a backend this process cannot run.
Backends = Mapping[Backend, VerificationBackend]
