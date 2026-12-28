"""The ``local_runner`` backend (spec 2026-12-10, section 8): a run is a container on the deployment's verify daemon.

The run holds that daemon's socket, so everything here assumes the code under test is hostile. Two rules come before
the rest:

- **Nothing runs on a daemon that did not just pass its checks.** Before each run the daemon is recognised as the verify
  daemon, swept clean, and its egress rules tested (:mod:`.health`, :mod:`.sweep`). One that fails ends the run in
  ``error`` and stops new ones until a later check passes. With ``VERIFY_RUNNER_DOCKER_HOST`` unset nothing runs.
- **A verdict is an exit code the daemon recorded for the very container this run created**, on the work tree that was
  proved to be on the head. Whatever else happened is :class:`NoVerdict`, :class:`TimedOut` or :class:`Cancelled`.

A run waits its turn, is prepared and is followed by a task of this process, which :meth:`LocalRunnerBackend.poll`
reads. A task a shutdown cancels leaves the daemon as it is: the next process finds the container by its label and
follows it to its end (8.2, "After an orchestrator restart"). A run that had no container by then takes its turn again.
"""

from __future__ import annotations

import asyncio
import tempfile
from collections import OrderedDict, deque
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Final

import structlog

from embry0.settings.sections.verification_runs import VERIFICATION_RUNS, Backend, VerificationRunsSettings
from embry0.workflows.verification_runs.backend import (
    LIVE_STATUSES,
    Cancelled,
    Check,
    Exited,
    NoVerdict,
    Observation,
    OutFile,
    Queued,
    RunHandle,
    Running,
    RunRequest,
    TimedOut,
    trim_tail,
)
from embry0.workflows.verification_runs.config import runner_images
from embry0.workflows.verification_runs.local_runner import payloads
from embry0.workflows.verification_runs.local_runner.checkout import Fetcher, check_out, labels_of
from embry0.workflows.verification_runs.local_runner.containers import Exit, NeverRan, exit_of, moment, started_at
from embry0.workflows.verification_runs.local_runner.docker_api import DockerApi, DockerError
from embry0.workflows.verification_runs.local_runner.health import daemon_problems, self_test
from embry0.workflows.verification_runs.local_runner.sweep import Sweeper, Swept, is_cache

logger = structlog.get_logger(__name__)

#: The external id of a run no container carries: one that ended before it had one, or that a restart lost.
_NO_CONTAINER: Final = "none:"
#: How often a waiting run asks for its turn, and a running one's container is read.
_EVERY_SECONDS: Final = 2.0
#: How long past its timeout a run is still followed when it cannot be read or killed. Under the engine's own slack, so
#: the run ends with this backend's reason.
_GIVE_UP: Final = timedelta(minutes=5)
#: A failed check asked about again sooner than this is not made again.
_RECHECK: Final = timedelta(minutes=1)
#: The most a run's ``out`` files come to, and the most of its archive read for them (each file has a header there).
_OUT_BYTES: Final = 1024 * 1024
_OUT_ARCHIVE_BYTES: Final = 4 * 1024 * 1024
_OUT_ENTRIES: Final = 2000
_READ_TRIES: Final = 3
#: How long an admin's removal of a cache waits for the daemon, a sweep of it included.
_DROP_SECONDS: Final = 20.0
#: How far ahead of this clock a cache's date may be: a clock set back, never one a run wrote to keep its cache.
_CLOCK_SLACK: Final = timedelta(minutes=5)
#: Exit codes a container gets from its daemon too: killed as it shuts down, or found dead when it starts again.
_DAEMON_CODES: Final = frozenset({137, 255})
#: How long a daemon that is shutting down may still answer: its own time for stopping containers, and some.
_SHUTDOWN_SECONDS: Final = 20.0
_NO_PROBE_IMAGE: Final = "neither local_probe_image nor the deployment's runner_image is on the verify daemon"
_RESETTING: Final = "the verify daemon is being reset"
#: How many ended runs keep their output for a later poll (the engine reads one again when its record did not land).
_FULL_ENDS_KEPT: Final = 8


@dataclass
class _Run:
    request: RunRequest
    container: str = ""
    stop: bool = False
    end: Observation | None = None
    #: Why its container cannot be read now; "" while it can.
    unreadable: str = ""
    #: Why it is ended with no verdict whatever its command does; "" while it may go on.
    halted: str = ""
    #: The daemon was being reset while the run was on it.
    reset: bool = False
    task: asyncio.Task[None] | None = None


@dataclass(frozen=True)
class Health:
    """What the last check of the daemon found."""

    at: datetime
    #: Why it is not a verify daemon embry0 may use, or does not answer; "" when it is.
    daemon: str = ""
    #: True when the egress self-test passed, False when a container reached a blocked target; None when the test says
    #: neither: it was not made, or did not end.
    egress: bool | None = None
    egress_detail: str = (
        "the egress self-test has not run: neither local_probe_image nor the deployment's runner_image is on the daemon"
    )

    @property
    def refuses(self) -> str:
        """Why no run may start; "" when one may. A self-test that says nothing refuses none here: each run makes its own first, which must pass."""
        return self.daemon or (self.egress_detail if self.egress is False else "")


@dataclass
class LocalRunnerBackend:
    """The ``local_runner`` backend. ``api`` is None, and ``problem`` says why, when no verify daemon is configured."""

    paths: payloads.Paths
    api: DockerApi | None
    fetcher: Fetcher | None
    problem: str = ""
    #: The settings store: the deployment's own keys and every layer's runner image, as they are now.
    settings: Any = None
    #: The runs' repository: whether a container a restart left belongs to a run still live. Without it every one
    #: does, and none is swept.
    runs: Any = None
    #: Where the id of the daemon that was recognised is kept, across restarts of this process.
    recognised: Path | None = None
    now: Callable[[], datetime] = field(default=lambda: datetime.now(UTC))
    sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep
    _known: dict[str, _Run] = field(default_factory=dict)
    _full: OrderedDict[str, None] = field(default_factory=OrderedDict)
    _waiting: deque[str] = field(default_factory=deque)
    #: The runs that hold the daemon, from their admission to their cleaning.
    _active: dict[str, _Run] = field(default_factory=dict)
    #: Held while the daemon is checked, swept or admits a run.
    _lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    #: A run ended while another went on: none starts until those have ended and a sweep is clean.
    _draining: bool = False
    #: The image ids there were when the runs now on the daemon began; None when that is not known.
    _before: frozenset[str] | None = None
    _paused: str = ""
    _swept: bool = False
    _daemon: str = ""
    _health: Health | None = None
    _checking: asyncio.Task[None] | None = None

    @property
    def name(self) -> Backend:
        return "local_runner"

    # ---- the contract ------------------------------------------------------------------------------------------

    async def start(self, request: RunRequest) -> RunHandle | NoVerdict:
        if self.api is None or self.fetcher is None:
            return NoVerdict("no_runner_daemon", self.problem)
        refused = self._refusal()
        if refused is not None and not self.api.resetting():  # a reset ends by itself: the run waits its turn
            self._recheck()
            return refused
        self._enqueue(request)
        return RunHandle(request.run_id)

    async def find(self, request: RunRequest) -> RunHandle | NoVerdict | None:
        if self.api is None:
            return NoVerdict("no_runner_daemon", self.problem)
        run = self._known.get(request.run_id)
        if run is None:
            containers = await self._containers_of(request.run_id)
            if len(containers) > 1:
                return NoVerdict("run_ambiguous", f"{len(containers)} containers carry the run's id")
            if not containers and await self._never_began(request.run_id):
                self._enqueue(request)
                return None
            run = self._adopt(request, containers[0] if containers else "")
        if run.container:
            return RunHandle(request.run_id, run.container)
        return RunHandle(request.run_id, _NO_CONTAINER + request.run_id) if run.end is not None else None

    async def poll(self, request: RunRequest, handle: RunHandle) -> Observation:
        if not handle.external_id:
            raise ValueError("a poll names the run's external id")
        if self.api is None:
            return NoVerdict("no_runner_daemon", self.problem)
        run = self._known.get(request.run_id)
        if run is None:
            external = handle.external_id
            run = self._adopt(request, "" if external.startswith(_NO_CONTAINER) else external)
        if run.end is not None:
            return run.end
        if run.unreadable:
            raise DockerError(run.unreadable)
        return Running() if run.container else Queued()

    async def cancel(self, request: RunRequest, handle: RunHandle) -> bool:
        if self.api is None:
            return False
        run = self._known.get(request.run_id)
        if run is None:
            containers = await self._containers_of(request.run_id)
            if len(containers) != 1:
                for container in containers:
                    await self.api.remove(container)
                return bool(containers)
            run = self._adopt(request, containers[0])
        if run.end is not None:
            return False
        run.stop = True
        if request.run_id in self._waiting:
            self._waiting.remove(request.run_id)
            self._ended(run, Cancelled())
        elif run.container:
            await self.api.kill(run.container)
        return True

    async def readiness(self, repo: str, forge: str, settings: VerificationRunsSettings) -> tuple[Check, ...]:
        if self.api is None:
            return (Check("daemon", False, self.problem, "no_runner_daemon"),)
        health = self._health
        if health is None or health.refuses or health.egress is None or self._paused:
            self._recheck()
        try:
            problems = [_RESETTING] if self.api.resetting() else await self._problems(self.api)
        except DockerError as exc:
            problems = [str(exc)]
        if problems:
            return (Check("daemon", False, "; ".join(problems), "backend_down"),)
        found = [Check("daemon", True, "the verify daemon answers, rootless and able to enforce limits")]
        present = await self.api.image(settings.runner_image) is not None
        found.append(
            Check("image", True, "the runner image is on the daemon")
            if present
            else Check("image", False, f"{settings.runner_image} is not on the verify daemon", "backend_down")
        )
        deployment, _ = await self._deployment(None)
        if self.settings is not None and not await self._probe_image(deployment):
            found.append(Check("probe_image", False, _NO_PROBE_IMAGE, "backend_down"))
        if self._paused:
            found.append(Check("sweep", False, self._paused, "sweep_failed"))
        if health is None:
            found.append(Check("egress", False, "the egress self-test has not run yet: ask again", "backend_down"))
        elif health.egress:
            found.append(Check("egress", True, health.egress_detail))
        else:
            found.append(Check("egress", False, health.egress_detail, "backend_down"))
        return tuple(found)

    # ---- what the metrics and the API read ---------------------------------------------------------------------

    def probe_answer(self) -> bool | None:
        """Whether the last check found the daemon fit to run on; None before any."""
        if self.api is None:
            return False
        return None if self._health is None else not self._health.daemon and self._health.egress is True

    def egress_answer(self) -> bool | None:
        """Whether the last egress self-test passed; None when none was made."""
        return None if self._health is None else self._health.egress

    @property
    def paused(self) -> bool:
        return bool(self._paused)

    async def drop_cache(self, repo: str) -> bool:
        """Remove ``repo``'s cache volume; its next run makes a new one. False while a run uses it."""
        if self.api is None:
            raise DockerError(self.problem)
        name = payloads.cache_volume(repo)
        try:
            async with asyncio.timeout(_DROP_SECONDS), self._lock, self.api.one_connection() as api:
                if any(payloads.cache_volume(run.request.repo) == name for run in self._active.values()):
                    return False
                problems = await self._problems(api)
                if problems:
                    raise DockerError("; ".join(problems))
                return await api.remove_volume(name)
        except TimeoutError as exc:
            raise DockerError("the verify daemon is being checked or swept: try again in a few minutes") from exc

    async def check(self) -> None:
        """Check the daemon now, and sweep it when no run is on it and none was swept yet or the last sweep was not
        clean: at startup and every ten minutes (8.1). Never raises."""
        await self._prune_mirrors()
        if self.api is None:
            return
        if self.api.resetting():
            self._health, self._swept = Health(self.now(), daemon=_RESETTING), False
            return
        try:
            async with self._lock:
                settings, keep = await self._deployment(None)
                image = await self._probe_image(settings)
                await self._probe(settings, image)
                fit = image and self._health is not None and not self._health.refuses
                if fit and (self._paused or not self._swept):
                    if not self._active and not await self._others():
                        await self._sweep(image, keep)
        except DockerError as exc:
            self._health = Health(self.now(), daemon=str(exc))
        except Exception as exc:  # noqa: BLE001 - what the check could not read is a daemon no run starts on
            logger.warning("verification_daemon_check_failed", error=type(exc).__name__, exc_info=True)
            self._health = Health(self.now(), daemon=f"the daemon could not be checked ({type(exc).__name__})")

    async def _prune_mirrors(self) -> None:
        """Remove the mirrors no run read for ``cache_max_age_days``: they hold a repository's code."""
        if self.fetcher is None:
            return
        try:
            settings, _ = await self._deployment(None)
            await self.fetcher.prune(self.now() - timedelta(days=settings.cache_max_age_days))
        except Exception as exc:  # noqa: BLE001 - tried again at the next check
            logger.warning("verification_mirror_prune_failed", error=type(exc).__name__, exc_info=True)

    # ---- a run -------------------------------------------------------------------------------------------------

    def _refusal(self) -> NoVerdict | None:
        if self._paused:
            return NoVerdict("sweep_failed", self._paused)
        if self._health is not None and self._health.refuses:
            return NoVerdict("backend_down", self._health.refuses)
        return None

    def _enqueue(self, request: RunRequest) -> None:
        if request.run_id not in self._known:
            run = _Run(request)
            self._known[request.run_id] = run
            self._waiting.append(request.run_id)
            run.task = asyncio.create_task(self._drive(run))

    async def _never_began(self, run_id: str) -> bool:
        """Whether the run's row still waits for its command to start: one an earlier process queued takes its turn
        again. One that is asked to stop, or whose container was seen, does not."""
        row = await self.runs.get(run_id) if self.runs is not None else None
        return row is not None and row.get("status") in ("queued", "dispatched") and not row.get("external_id")

    def _recheck(self) -> None:
        """Check the daemon again in the background, unless a check is going on or was just made."""
        fresh = self._health is not None and self.now() - self._health.at < _RECHECK
        if not fresh and (self._checking is None or self._checking.done()):
            self._checking = asyncio.create_task(self.check())

    def _adopt(self, request: RunRequest, container: str) -> _Run:
        """Follow a run an earlier process started; without a container there is nothing left of it."""
        run = self._known.get(request.run_id)
        if run is None:
            run = _Run(request, container=container)
            self._known[request.run_id] = run
            if container:
                self._active[request.run_id] = run
                run.task = asyncio.create_task(self._drive(run))
            else:
                self._ended(run, NoVerdict("runner_lost", "no container of the run is on the verify daemon"))
        return run

    def _ended(self, run: _Run, end: Observation) -> None:
        """Keep ``end``: whole for the newest runs, without its output for the others."""
        if run.end is not None:
            return
        run.end = end
        self._full[run.request.run_id] = None
        while len(self._full) > _FULL_ENDS_KEPT:
            older = self._known[self._full.popitem(last=False)[0]]
            if isinstance(older.end, Exited):
                older.end = replace(older.end, output_tail="", out_files=())
            elif isinstance(older.end, TimedOut | NoVerdict):
                older.end = replace(older.end, output_tail="")

    async def _drive(self, run: _Run) -> None:
        """The run from its turn, or from its container when it was adopted, to its end. A cancelled task (this
        process stopping) ends and cleans nothing."""
        try:
            end = await self._carry(run)
        except DockerError as exc:
            end = NoVerdict("backend_down", str(exc))
        except Exception as exc:  # noqa: BLE001 - never a verdict, and never a run nobody ends
            logger.error("verification_local_run_failed", run_id=run.request.run_id, exc_info=True)
            end = NoVerdict("backend_down", f"the local runner failed ({type(exc).__name__})")
        if run.request.run_id in self._waiting:
            self._waiting.remove(run.request.run_id)
        if run.stop:
            end = Cancelled()
        left = ""
        if run.request.run_id in self._active:
            try:
                left = await self._leave(run)
            except Exception as exc:  # noqa: BLE001 - a run is always ended, and a daemon not swept takes no other
                logger.error("verification_leave_failed", run_id=run.request.run_id, exc_info=True)
                left = self._paused = f"the sweep did not run ({type(exc).__name__})"
        if left and isinstance(end, Exited | TimedOut):  # an end with no verdict keeps its own reason
            end = NoVerdict("sweep_failed", left, end.output_tail)
        self._ended(run, end)

    async def _carry(self, run: _Run) -> Observation:
        if not run.container:
            assert self.api is not None and self.fetcher is not None  # start refuses without them
            request = run.request
            with tempfile.TemporaryDirectory(prefix="embry0-verify-") as scratch:
                # Before its turn: a slow forge holds up nobody else's run.
                bundle = Path(scratch) / "head.bundle"
                refused = await self.fetcher.bundle(request, bundle) or await self._admitted(run)
                if refused is not None:
                    return refused
                await self._cache(request)
                refused = await check_out(self.api, bundle, request, self.paths, now=self.now, sleep=self.sleep)
            if refused is not None:
                return refused
            # Again, right before the command: a checkout can take minutes, and the rules are the host's to lose.
            async with self._lock:
                settings, _ = await self._deployment(request)
                refused = await self._probe(settings, await self._probe_image(settings))
            if refused is not None:
                return refused
            if run.stop:
                return Cancelled()
            if run.halted:
                return NoVerdict("backend_down", run.halted)
            payload = payloads.runner_payload(request, self.paths, instance=await self.api.instance())
            container = await self.api.create(payload, name=f"embry0-verify-{request.run_id}")
            try:
                await self.api.start(container)
            except DockerError as exc:
                if exc.status is None:
                    raise
                return NoVerdict("runner_lost", f"the runner image could not run the command: {exc}")
            run.container = container
        return await self._follow(run)

    async def _follow(self, run: _Run) -> Observation:
        """Wait for the run's container to end, killing it at the run's timeout or when it is asked to stop."""
        assert self.api is not None
        limit = timedelta(minutes=run.request.settings.timeout_minutes)
        since, killed = self.now(), False
        while True:
            overdue = self.now() - since >= limit + _GIVE_UP
            run.reset = run.reset or self.api.resetting()
            try:
                found = await self.api.inspect(run.container)
                if found is None and run.reset:
                    return NoVerdict("backend_down", "the verify daemon was reset while the run was on it")
                if found is None:
                    return NoVerdict("runner_lost", "the run's container is gone, with no exit recorded")
                wrong = _not_the_run(found, run.request)
                if wrong:
                    return NoVerdict("result_mismatch", wrong)
                since = started_at(found) or since
                try:
                    ended = exit_of(found)
                except NeverRan as exc:
                    return NoVerdict("runner_lost", str(exc))
                if ended is not None and run.halted:
                    return NoVerdict("backend_down", run.halted)
                if ended is not None:
                    if ended.code in _DAEMON_CODES and not killed and not run.stop:
                        await self.sleep(_SHUTDOWN_SECONDS)
                    if labels_of(found).get(payloads.INSTANCE_LABEL) != await self.api.instance():
                        return NoVerdict("runner_lost", "the verify daemon was restarted while the run was on it")
                    return await self._collect(run, ended, limit)
                if overdue:
                    return NoVerdict("backend_down", "the run's container could not be stopped at its timeout")
                if run.stop or run.halted or self.now() - since >= limit:
                    killed = await self.api.kill(run.container) or killed
                run.unreadable = ""
            except DockerError as exc:
                if overdue:
                    return NoVerdict("backend_down", str(exc))
                run.unreadable = str(exc)
            await self.sleep(_EVERY_SECONDS)

    async def _collect(self, run: _Run, ended: Exit, limit: timedelta) -> Observation:
        assert self.api is not None
        if run.stop:
            return Cancelled()
        keep = run.request.settings.output_tail_kib * 1024
        timed_out = ended.lasted >= limit
        for attempt in range(1, _READ_TRIES + 1):
            try:
                raw = await self.api.log_tail(run.container, limit=keep)
                tail = trim_tail(raw.decode("utf-8", errors="replace"), keep)
                if timed_out:
                    return TimedOut(tail)
                archive = await self.api.archive(
                    run.container, self.paths.out(run.request.run_id), limit=_OUT_ARCHIVE_BYTES
                )
                break
            except DockerError as exc:
                if attempt == _READ_TRIES:
                    # Past its time whatever it wrote; a verdict is never given without the output that explains it.
                    return TimedOut() if timed_out else NoVerdict("result_unreadable", str(exc))
                await self.sleep(_EVERY_SECONDS)
        why = _not_whole(ended, run.request.settings.runner_memory_gib)
        if why and ended.code == 0:
            return NoVerdict("result_disagrees", f"the command exited 0, but {why}", tail)
        if why:
            tail = trim_tail(f"{tail}\n[embry0] {why}\n", keep)
        files = payloads.out_files(archive or b"", max_bytes=_OUT_BYTES, max_entries=_OUT_ENTRIES)
        return Exited(
            ended.code, tail, tuple(OutFile(name, data.decode("utf-8", errors="replace")) for name, data in files)
        )

    # ---- the daemon: its turns, checks and cleaning --------------------------------------------------------------

    async def _admitted(self, run: _Run) -> NoVerdict | None:
        """Wait for the run's turn, first in, first out, then check and sweep the daemon for it. None once the run
        holds the daemon."""
        run_id = run.request.run_id
        while run_id in self._waiting:
            if self._waiting[0] == run_id:
                async with self._lock:
                    settings, keep = await self._deployment(run.request)
                    if self.api is not None and self.api.resetting():
                        pass  # the run keeps its turn: the reset ends, or the engine's queue timeout does
                    elif run_id in self._waiting and await self._room(settings.local_max_concurrent):
                        refused = await self._prepare(run.request, settings, keep)
                        if run_id not in self._waiting:
                            break  # cancelled meanwhile
                        self._waiting.remove(run_id)
                        if refused is None:
                            self._active[run_id] = run
                        return refused
            await self.sleep(_EVERY_SECONDS)
        return NoVerdict("backend_down", "the run was asked to stop before its turn")

    async def _room(self, most: int) -> bool:
        if self._active:
            return not self._draining and len(self._active) < most
        return most > 0 and not await self._others()

    async def _prepare(
        self, request: RunRequest, settings: VerificationRunsSettings, keep: frozenset[str]
    ) -> NoVerdict | None:
        assert self.api is not None
        image = request.settings.runner_image
        problems = await self._problems(self.api)
        if problems:
            self._health = Health(self.now(), daemon="; ".join(problems))
            return NoVerdict("backend_down", self._health.daemon)
        if await self.api.image(image) is None:
            return NoVerdict("backend_down", f"{image} is not on the verify daemon")
        probe_image = await self._probe_image(settings)
        if not probe_image:
            return NoVerdict("backend_down", _NO_PROBE_IMAGE)
        if not self._active:
            left = await self._sweep(probe_image, keep)
            if left:
                return NoVerdict("sweep_failed", left)
            self._draining = False
            self._before = frozenset(str(row.get("Id")) for row in await self.api.images())
        return await self._probe(settings, probe_image)

    async def _probe(self, settings: VerificationRunsSettings, image: str) -> NoVerdict | None:
        """Check the daemon's identity and its egress rules, and keep what was found: None only when both passed."""
        assert self.api is not None
        try:
            problems = await self._problems(self.api)
            health = Health(self.now(), daemon="; ".join(problems))
            if not problems and image:
                tested = await self_test(
                    self.api,
                    image,
                    settings.local_egress_blocked_probes,
                    settings.local_egress_open_probe,
                    now=self.now,
                    sleep=self.sleep,
                )
                said = True if tested.ok else False if tested.reached else None
                health = replace(health, egress=said, egress_detail=tested.detail)
        except DockerError as exc:
            health = Health(self.now(), daemon=str(exc))
        except Exception as exc:  # noqa: BLE001 - an answer that cannot be read is no passed check
            health = Health(self.now(), daemon=f"the daemon could not be checked ({type(exc).__name__})")
        if health.egress is False:
            for run in self._active.values():  # what a run did where it can reach out of bounds is no verdict
                run.halted = run.halted or health.egress_detail
        if health.refuses:
            logger.error("verification_daemon_unfit", why=health.refuses)
        self._health = health
        if health.refuses or health.egress is not True:
            return NoVerdict("backend_down", health.refuses or health.egress_detail)
        return None

    async def _problems(self, api: DockerApi) -> list[str]:
        """:func:`daemon_problems`, with the daemon that passes them remembered: later, only a run can have put a
        container of embry0's other daemons on it."""
        if not self._daemon and self.recognised is not None:
            try:
                self._daemon = self.recognised.read_text(encoding="utf-8").strip()
            except (OSError, ValueError):
                pass  # not kept yet, or not readable: every check is made
        info = await api.info()
        problems = await daemon_problems(api, info, known=self._daemon)
        if not problems:
            self._remember(str(info.get("ID") or ""))
        return problems

    def _remember(self, daemon: str) -> None:
        if not daemon or daemon == self._daemon:
            return
        self._daemon = daemon
        if self.recognised is not None:
            try:
                self.recognised.parent.mkdir(parents=True, exist_ok=True)
                self.recognised.write_text(daemon, encoding="utf-8")
            except OSError as exc:
                logger.warning("verification_daemon_not_kept", error=type(exc).__name__)

    async def _sweep(self, image: str, keep: frozenset[str]) -> str:
        """Sweep the daemon, with nothing of a live run on it; why it is not clean, which stops new runs."""
        assert self.api is not None
        try:
            # One connection: what is swept is the daemon that was recognised, not one that took its place since.
            async with self.api.one_connection() as api:
                problems = await self._problems(api)
                swept = (
                    Swept(tuple(problems))
                    if problems
                    else await Sweeper(api, self.paths, self.now, self.sleep).sweep(
                        image=image, keep=keep, before=self._before
                    )
                )
        except DockerError as exc:
            swept = Swept((f"the sweep did not end: {exc}",))
        except Exception as exc:  # noqa: BLE001 - a daemon that was not swept takes no run
            logger.warning("verification_sweep_failed", error=type(exc).__name__, exc_info=True)
            swept = Swept((f"the sweep did not end ({type(exc).__name__})",))
        self._paused = "" if swept.clean else f"the sweep left: {'; '.join(swept.left)}"[:500]
        if swept.clean:
            self._swept, self._before = True, None
        return self._paused

    async def _leave(self, run: _Run) -> str:
        """The run is done with the daemon: sweep it, unless another run is still on it. Why it is not clean."""
        async with self._lock:
            self._active.pop(run.request.run_id, None)
            if self._active:
                self._draining = True
                return ""
            try:
                if await self._others(but=run.request.run_id):
                    return ""  # another run a restart left; the next run's turn waits for it, then sweeps
                settings, keep = await self._deployment(run.request)
            except Exception as exc:  # noqa: BLE001 - a daemon that was not swept takes no run
                self._paused = f"the sweep did not run ({type(exc).__name__})"
                return self._paused
            return await self._sweep(await self._probe_image(settings), keep)

    async def _containers_of(self, run_id: str) -> list[str]:
        assert self.api is not None
        rows = await self.api.containers(
            labels=[f"{payloads.ROLE_LABEL}={payloads.RUNNER_ROLE}", f"{payloads.RUN_LABEL}={run_id}"]
        )
        return [str(row.get("Id")) for row in rows]

    async def _others(self, *, but: str = "") -> bool:
        """Whether the daemon holds the runner container of a run that is live and that this process does not follow:
        a restart left it, and the engine has yet to ask for it."""
        assert self.api is not None
        for row in await self.api.containers(labels=[f"{payloads.ROLE_LABEL}={payloads.RUNNER_ROLE}"]):
            run_id = str(labels_of(row).get(payloads.RUN_LABEL) or "")
            if run_id == but or run_id in self._known:
                continue
            if self.runs is None:
                return True
            kept = await self.runs.get(run_id)
            if kept is not None and kept.get("status") in LIVE_STATUSES:
                return True
        return False

    async def _deployment(self, request: RunRequest | None) -> tuple[VerificationRunsSettings, frozenset[str]]:
        """The deployment's section as it is now, and the images a sweep keeps: every layer's and every live run's."""
        images = {run.request.settings.runner_image for run in self._active.values()}
        if request is not None:
            images.add(request.settings.runner_image)
        if self.settings is None:
            return request.settings if request is not None else VerificationRunsSettings(), frozenset(images)
        snapshot = await self.settings.snapshot()
        return snapshot.get(VERIFICATION_RUNS), frozenset(images) | runner_images(snapshot)

    async def _probe_image(self, settings: VerificationRunsSettings) -> str:
        """The deployment's own image to check and clean the daemon with, when it is there; "" otherwise. Never a
        repository's: one that lacks a tool would fail a check every repository's runs wait on."""
        assert self.api is not None
        image = settings.local_probe_image or settings.runner_image
        return image if image and await self.api.image(image) is not None else ""

    async def _cache(self, request: RunRequest) -> None:
        """Make sure the repository's cache volume is there, embry0's own and not past ``cache_max_age_days``."""
        assert self.api is not None
        name = payloads.cache_volume(request.repo)
        async with self._lock:
            settings, _ = await self._deployment(request)
            found = await self.api.volume(name)
            if found is not None:
                since = moment(labels_of(found).get(payloads.CACHE_SINCE_LABEL))
                age = timedelta(days=settings.cache_max_age_days)
                if is_cache(found) and since is not None and -_CLOCK_SLACK <= self.now() - since < age:
                    return
                if not await self.api.remove_volume(name):
                    if is_cache(found):
                        return  # another run of the repository uses it: the next one replaces it
                    raise DockerError("the repository's cache volume is not embry0's, and is in use")
            name_, _, value = payloads.MANAGED.partition("=")
            labels = {
                name_: value,
                payloads.ROLE_LABEL: payloads.CACHE_ROLE,
                payloads.CACHE_SINCE_LABEL: self.now().astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            }
            await self.api.create_volume(name, labels)


def _not_whole(ended: Exit, memory_gib: int) -> str:
    """What the daemon says of the container beside its exit code; "" for nothing."""
    if ended.out_of_memory:
        return f"a process of it was killed at the container's memory limit (runner_memory_gib: {memory_gib})"
    return f"its daemon noted an error: {ended.error}" if ended.error else ""


def _not_the_run(container: Mapping[str, Any], request: RunRequest) -> str:
    """Why ``container`` (an inspect's answer) is not the one this run created; "" when it is. A run holds the socket,
    so it can remove its container and start another under the same name and labels."""
    config = container.get("Config") or {}
    labels = labels_of(container)
    expected = {
        payloads.ROLE_LABEL: payloads.RUNNER_ROLE,
        payloads.RUN_LABEL: request.run_id,
        payloads.HEAD_LABEL: request.head_sha,
        payloads.DIGEST_LABEL: request.command_digest,
    }
    if any(labels.get(name) != value for name, value in expected.items()):
        return "the container carries another run's labels"
    if container.get("Image") != request.settings.runner_image:
        return "the container runs another image"
    if config.get("Entrypoint") != ["bash", "-c", payloads.ENTRY, "embry0-verify", request.command]:
        return "the container runs another command"
    return ""
