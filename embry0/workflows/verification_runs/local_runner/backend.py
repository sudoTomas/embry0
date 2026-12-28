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
follows it to its end (8.2, "After an orchestrator restart"). A run that had no container by then is ``runner_lost``.
"""

from __future__ import annotations

import asyncio
from collections import OrderedDict, deque
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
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
    task: asyncio.Task[None] | None = None


@dataclass(frozen=True)
class Health:
    """What the last check of the daemon found."""

    at: datetime
    #: Why it is not a verify daemon embry0 may use, or does not answer; "" when it is.
    daemon: str = ""
    #: Whether the egress self-test passed; None when it was not made (no runner image to make it with).
    egress: bool | None = None
    egress_detail: str = "the egress self-test has not run: no configured runner_image is on the daemon"

    @property
    def refuses(self) -> str:
        """Why no run may start; "" when one may. A self-test not made refuses none: each run makes its own first."""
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
        if refused is not None:
            self._recheck()
            return refused
        if request.run_id not in self._known:
            run = _Run(request)
            self._known[request.run_id] = run
            self._waiting.append(request.run_id)
            run.task = asyncio.create_task(self._drive(run))
        return RunHandle(request.run_id)

    async def find(self, request: RunRequest) -> RunHandle | NoVerdict | None:
        if self.api is None:
            return NoVerdict("no_runner_daemon", self.problem)
        run = self._known.get(request.run_id)
        if run is None:
            containers = await self._containers_of(request.run_id)
            if len(containers) > 1:
                return NoVerdict("run_ambiguous", f"{len(containers)} containers carry the run's id")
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
            problems = await daemon_problems(self.api)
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
        async with self._lock:
            if any(payloads.cache_volume(run.request.repo) == name for run in self._active.values()):
                return False
            problems = await daemon_problems(self.api)
            if problems:
                raise DockerError("; ".join(problems))
            return await self.api.remove_volume(name)

    async def check(self) -> None:
        """Check the daemon now, and sweep it when no run is on it and none was swept yet or the last sweep was not
        clean: at startup and every ten minutes (8.1). Never raises."""
        if self.api is None:
            return
        try:
            async with self._lock:
                settings, keep = await self._deployment(None)
                image = await self._any_image(settings.runner_image, keep)
                if await self._probe(settings, image) is None and (self._paused or not self._swept):
                    if not self._active and not await self._others():
                        await self._sweep(image, keep)
        except Exception as exc:  # noqa: BLE001 - what the check could not read is a daemon no run starts on
            logger.warning("verification_daemon_check_failed", error=type(exc).__name__, exc_info=True)
            self._health = Health(self.now(), daemon=f"the daemon could not be checked ({type(exc).__name__})")

    # ---- a run -------------------------------------------------------------------------------------------------

    def _refusal(self) -> NoVerdict | None:
        if self._paused:
            return NoVerdict("sweep_failed", self._paused)
        if self._health is not None and self._health.refuses:
            return NoVerdict("backend_down", self._health.refuses)
        return None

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
        left = await self._leave(run) if run.request.run_id in self._active else ""
        if left and isinstance(end, Exited | TimedOut):  # an end with no verdict keeps its own reason
            end = NoVerdict("sweep_failed", left, end.output_tail)
        self._ended(run, end)

    async def _carry(self, run: _Run) -> Observation:
        if not run.container:
            assert self.api is not None and self.fetcher is not None  # start refuses without them
            refused = await self._admitted(run)
            if refused is not None:
                return refused
            request = run.request
            await self._cache(request)
            refused = await check_out(self.api, self.fetcher, request, self.paths, now=self.now, sleep=self.sleep)
            if refused is not None:
                return refused
            if run.stop:
                return Cancelled()
            container = await self.api.create(
                payloads.runner_payload(request, self.paths), name=f"embry0-verify-{request.run_id}"
            )
            await self.api.start(container)
            run.container = container
        return await self._follow(run)

    async def _follow(self, run: _Run) -> Observation:
        """Wait for the run's container to end, killing it at the run's timeout or when it is asked to stop."""
        assert self.api is not None
        limit = timedelta(minutes=run.request.settings.timeout_minutes)
        since = self.now()
        while True:
            overdue = self.now() - since >= limit + _GIVE_UP
            try:
                found = await self.api.inspect(run.container)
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
                if ended is not None:
                    return await self._collect(run, ended, limit)
                if overdue:
                    return NoVerdict("backend_down", "the run's container could not be stopped at its timeout")
                if run.stop or self.now() - since >= limit:
                    await self.api.kill(run.container)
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
                    if run_id in self._waiting and await self._room(settings.local_max_concurrent):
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
        problems = await daemon_problems(self.api)
        if problems:
            self._health = Health(self.now(), daemon="; ".join(problems))
            return NoVerdict("backend_down", self._health.daemon)
        if await self.api.image(image) is None:
            return NoVerdict("backend_down", f"{image} is not on the verify daemon")
        if not self._active:
            left = await self._sweep(image, keep)
            if left:
                return NoVerdict("sweep_failed", left)
            self._draining = False
            self._before = frozenset(str(row.get("Id")) for row in await self.api.images())
        return await self._probe(settings, image)

    async def _probe(self, settings: VerificationRunsSettings, image: str) -> NoVerdict | None:
        """Check the daemon's identity and its egress rules, and keep what was found."""
        assert self.api is not None
        try:
            problems = await daemon_problems(self.api)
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
                health = replace(health, egress=tested.ok, egress_detail=tested.detail)
        except DockerError as exc:
            health = Health(self.now(), daemon=str(exc))
        if health.refuses:
            logger.error("verification_daemon_unfit", why=health.refuses)
        self._health = health
        return NoVerdict("backend_down", health.refuses) if health.refuses else None

    async def _sweep(self, image: str, keep: frozenset[str]) -> str:
        """Sweep the daemon, with nothing of a live run on it; why it is not clean, which stops new runs."""
        assert self.api is not None
        try:
            problems = await daemon_problems(self.api)
            swept = (
                Swept(tuple(problems))
                if problems
                else await Sweeper(self.api, self.paths, self.now, self.sleep).sweep(
                    image=image, keep=keep, before=self._before
                )
            )
        except DockerError as exc:
            swept = Swept((f"the sweep did not end: {exc}",))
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
                _, keep = await self._deployment(run.request)
            except Exception as exc:  # noqa: BLE001 - a daemon that was not swept takes no run
                self._paused = f"the sweep did not run ({type(exc).__name__})"
                return self._paused
            return await self._sweep(run.request.settings.runner_image, keep)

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

    async def _any_image(self, first: str, others: frozenset[str]) -> str:
        """A configured runner image that is on the daemon, the deployment's own first; "" for none."""
        assert self.api is not None
        for image in dict.fromkeys([first, *sorted(others)]):
            if image and await self.api.image(image) is not None:
                return image
        return ""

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
                if is_cache(found) and since is not None and self.now() - since < age:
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
