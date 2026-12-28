"""The local_runner backend (spec 2026-12-10, section 8) on a fake daemon: a run from its start to its end, and every
way it ends without a verdict. No test here reaches a real daemon."""

from __future__ import annotations

import asyncio
import os
import subprocess
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from embry0.services.credentials.resolver import CredentialUnavailableError
from embry0.services.git_mirror import GitMirror
from embry0.settings.sections.verification_runs import VerificationRunsSettings
from embry0.workflows.verification_runs.backend import (
    ENDED,
    Cancelled,
    Exited,
    NoVerdict,
    Observation,
    OutFile,
    Queued,
    RunHandle,
    Running,
    RunRequest,
    TimedOut,
    VerificationBackend,
    new_run_id,
)
from embry0.workflows.verification_runs.local_runner import LocalRunnerBackend, local_runner, payloads
from embry0.workflows.verification_runs.local_runner.checkout import MIRROR_MARKER, Fetcher
from embry0.workflows.verification_runs.local_runner.docker_api import DockerError
from tests.unit.workflows.verification_runs.docker_daemon import IMAGE, Daemon
from tests.unit.workflows.verification_runs.local_runner_clock import Clock

HEAD = "0123456789abcdef0123456789abcdef01234567"
BLOCKED = ("192.0.2.10:22",)
PATHS = payloads.Paths(socket="/run/embry0-verify/docker.sock", work_root="/var/lib/embry0-verify/work")
CACHE = payloads.cache_volume("acme/backend")


class Fetched:
    """A fetcher whose every head is there."""

    refuses: NoVerdict | None = None

    async def bundle(self, request: RunRequest, out: Path) -> NoVerdict | None:
        out.write_bytes(b"a bundle")
        return self.refuses


@dataclass
class Runs:
    """The runs' table, as far as the backend reads it."""

    live: set[str] = field(default_factory=set)

    async def get(self, run_id: str) -> dict[str, Any] | None:
        return {"status": "running"} if run_id in self.live else {"status": "passed"}


class Store:
    """The settings store: one deployment document, and a layer that names another runner image."""

    def __init__(self, layers: dict[str, Any] | None = None, **over: Any) -> None:
        self.section = VerificationRunsSettings.model_validate({"local_egress_blocked_probes": BLOCKED, **over})
        self.layers = layers or {}

    async def snapshot(self) -> Any:
        data = {"verification_runs": {"runner_image": self.section.runner_image}}
        return SimpleNamespace(get=lambda _section: self.section, data=data, layers=self.layers)


def _backend(daemon: Daemon | None = None, **over: Any) -> tuple[LocalRunnerBackend, Daemon, Clock]:
    clock = Clock()
    daemon = daemon or Daemon(clock.now)
    daemon.now = clock.now
    given: dict[str, Any] = {"fetcher": Fetched(), "settings": Store(), "runs": Runs(), **over}
    return LocalRunnerBackend(PATHS, daemon.api(), now=clock.now, sleep=clock.sleep, **given), daemon, clock


def _request(repo: str = "acme/backend", **over: Any) -> RunRequest:
    settings = {"command": "make check", "backend": "local_runner", "runner_image": IMAGE, **over}
    return RunRequest(
        run_id=new_run_id(),
        job_id="job-1",
        repo=repo,
        forge="github",
        branch="feature",
        base_branch="main",
        head_sha=HEAD,
        pr_number=None,
        settings=VerificationRunsSettings.model_validate(settings),
    )


async def _step(backend: LocalRunnerBackend, request: RunRequest) -> Observation:
    """What the engine reads of a run now: find until it has an external id, then poll."""
    located = await backend.find(request)
    if located is None:
        return Queued()
    if isinstance(located, NoVerdict):
        return located
    return await backend.poll(request, RunHandle(request.run_id, located.external_id))


async def _until(backend: LocalRunnerBackend, request: RunRequest, *wanted: type, turns: int = 20_000) -> Observation:
    for _ in range(turns):
        try:
            seen = await _step(backend, request)
        except DockerError:
            seen = Queued()
        if isinstance(seen, wanted or ENDED):
            return seen
        await asyncio.sleep(0.001)
    raise AssertionError(f"the run never became one of {wanted or ENDED}")


async def _run(backend: LocalRunnerBackend, request: RunRequest) -> Observation:
    started = await backend.start(request)
    return started if isinstance(started, NoVerdict) else await _until(backend, request)


# ---- a run ------------------------------------------------------------------------------------------------------


def test_it_is_a_backend() -> None:
    backend, _, _ = _backend()
    assert isinstance(backend, VerificationBackend) and backend.name == "local_runner"


async def test_a_run_is_checked_swept_checked_out_run_read_and_swept_again() -> None:
    backend, daemon, _ = _backend()
    daemon.out = {"junit.xml": b"<ok/>"}
    request = _request()
    end = await _run(backend, request)
    assert end == Exited(0, "ok\n", (OutFile("junit.xml", "<ok/>"),))
    scripts = [p["Entrypoint"][2] for p in daemon.created]
    assert scripts == [
        payloads.CLEAN,
        payloads.PROBE,
        payloads.PROBE,
        payloads.CHECKOUT,
        payloads.ENTRY,
        payloads.CLEAN,
    ]
    assert [path for path, _ in daemon.archives] == [PATHS.run(request.run_id), "/cache"]
    assert b"a bundle" in daemon.archives[0][1]
    assert daemon.containers == {} and daemon.work == set() and list(daemon.volumes) == [CACHE]
    assert await _step(backend, request) == end, "every later poll answers the same end"
    assert await backend.cancel(request, RunHandle(request.run_id)) is False


@pytest.mark.parametrize("code", [1, 2, 137, 255])
async def test_a_command_s_exit_code_is_the_container_s(code: int) -> None:
    backend, _, _ = _backend(Daemon(Clock().now, runner_ends=(code, b"x\xff", 5)))
    assert await _run(backend, _request()) == Exited(code, "x\ufffd")


async def test_the_output_kept_is_its_end() -> None:
    backend, _, _ = _backend(Daemon(Clock().now, runner_ends=(0, b"a" * 9000 + b"end", 5)))
    end = await _run(backend, _request(output_tail_kib=4))
    assert isinstance(end, Exited) and len(end.output_tail) == 4096 and end.output_tail.endswith("aend")


async def test_a_run_past_its_timeout_is_killed_and_timed_out() -> None:
    backend, daemon, clock = _backend(Daemon(Clock().now, runner_ends=None))
    request, begun = _request(timeout_minutes=5), clock.at
    end = await _run(backend, request)
    assert isinstance(end, TimedOut) and timedelta(minutes=5) <= clock.at - begun < timedelta(minutes=6)
    assert daemon.containers == {}


async def test_a_command_that_answers_0_after_its_time_is_timed_out() -> None:
    """Killed late, or ended by itself while nobody could kill it: the time is read from its own state."""
    backend, daemon, _ = _backend(Daemon(Clock().now, runner_ends=(0, b"", 301)))
    daemon.stuck.add("kill")
    assert isinstance(await _run(backend, _request(timeout_minutes=5)), TimedOut)


async def test_a_container_nobody_can_stop_ends_the_run_without_a_verdict() -> None:
    backend, daemon, _ = _backend(Daemon(Clock().now, runner_ends=None))
    daemon.stuck.add("kill")
    end = await _run(backend, _request(timeout_minutes=5))
    assert isinstance(end, NoVerdict) and end.reason == "backend_down"


# ---- never a pass that was not one ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ({"State": {"Status": "created", "Running": False, "ExitCode": 0}}, "runner_lost"),
        ({"State": {"Status": "dead", "Running": False, "ExitCode": 0}}, "runner_lost"),
        ({"Image": "sha256:" + "f" * 64}, "result_mismatch"),
        ({"Config": {"Labels": {}, "Entrypoint": []}}, "result_mismatch"),
    ],
)
async def test_a_container_that_is_not_the_run_s_or_did_not_run_gives_no_verdict(
    change: dict[str, Any], reason: str
) -> None:
    backend, daemon, _ = _backend()
    daemon.leaves = lambda d: d.runner.update(change)
    end = await _run(backend, _request())
    assert isinstance(end, NoVerdict) and end.reason == reason, end


@pytest.mark.parametrize("what", ["image", "command", "head"])
async def test_another_container_under_the_run_s_labels_is_not_the_run(what: str) -> None:
    backend, daemon, _ = _backend()

    def swap(d: Daemon) -> None:
        config = d.runner["Config"]
        if what == "image":
            d.runner["Image"] = "sha256:" + "f" * 64
        elif what == "command":
            config["Entrypoint"] = [*config["Entrypoint"][:4], "true"]
        else:
            config["Labels"][payloads.HEAD_LABEL] = "f" * 40

    daemon.leaves = swap
    end = await _run(backend, _request())
    assert isinstance(end, NoVerdict) and end.reason == "result_mismatch", end


async def test_a_container_that_is_gone_is_lost() -> None:
    backend, daemon, _ = _backend()
    daemon.leaves = lambda d: d.containers.clear()
    end = await _run(backend, _request())
    assert isinstance(end, NoVerdict) and end.reason == "runner_lost"


@pytest.mark.parametrize(
    "said", [(0, ""), (0, "embry0-head " + "f" * 40 + "\n"), (128, f"embry0-head {HEAD}\n"), (1, "fatal: bad object")]
)
async def test_a_checkout_that_did_not_end_on_the_head_runs_nothing(said: tuple[int, str]) -> None:
    backend, daemon, _ = _backend()
    daemon.helper = lambda p: said if p["Entrypoint"][2] == payloads.CHECKOUT else None
    end = await _run(backend, _request())
    assert isinstance(end, NoVerdict) and end.reason == "checkout_failed", end
    assert daemon.of_role(payloads.RUNNER_ROLE) == []


async def test_a_head_that_moved_runs_nothing() -> None:
    fetched = Fetched()
    fetched.refuses = NoVerdict("head_moved", "moved")
    backend, daemon, _ = _backend(fetcher=fetched)
    assert await _run(backend, _request()) == fetched.refuses
    assert daemon.of_role(payloads.RUNNER_ROLE) == [] and daemon.containers == {}


@pytest.mark.parametrize("path", ["/logs", "/archive"])
async def test_a_pass_whose_output_cannot_be_read_is_no_pass(path: str) -> None:
    backend, daemon, _ = _backend()

    def broken(request: httpx.Request) -> httpx.Response | None:
        runner = daemon.of_role(payloads.RUNNER_ROLE)
        wanted = request.method == "GET" and request.url.path.endswith(path)
        return httpx.Response(500, json={"message": "no"}) if runner and wanted else None

    daemon.broken = broken
    end = await _run(backend, _request())
    assert isinstance(end, NoVerdict) and end.reason == "result_unreadable"


async def test_a_run_whose_sweep_left_something_is_no_pass_and_stops_new_runs_until_one_is_clean() -> None:
    backend, daemon, clock = _backend()

    def leave(d: Daemon) -> None:
        d.volumes["left"] = {"Name": "left", "Driver": "local", "Options": None, "Labels": None}
        d.stuck.add("left")

    daemon.leaves = leave
    end = await _run(backend, _request())
    assert isinstance(end, NoVerdict) and end.reason == "sweep_failed" and "volume left" in end.detail
    assert end.output_tail == "ok\n" and backend.paused
    refused = await backend.start(_request())
    assert isinstance(refused, NoVerdict) and refused.reason == "sweep_failed"
    await backend.check()
    assert backend.paused, "still there"
    daemon.stuck.clear()
    clock.at += timedelta(minutes=10)
    await backend.check()
    daemon.leaves = None
    assert not backend.paused and isinstance(await _run(backend, _request()), Exited)


# ---- the daemon must have passed its checks ----------------------------------------------------------------------


async def test_a_daemon_that_cannot_be_swept_before_a_run_runs_nothing() -> None:
    backend, daemon, _ = _backend()
    daemon.volumes["held"] = {"Name": "held", "Driver": "local", "Options": None, "Labels": None}
    daemon.stuck.add("held")
    end = await _run(backend, _request())
    assert isinstance(end, NoVerdict) and end.reason == "sweep_failed" and "volume held" in end.detail, end
    assert daemon.of_role(payloads.RUNNER_ROLE) == [], "a run started on a daemon that was not clean"


async def test_a_daemon_that_stops_being_the_verify_daemon_during_a_run_is_not_swept_after_it() -> None:
    backend, daemon, _ = _backend()

    def another(found: Daemon) -> None:
        found.info["Labels"] = []
        found.volumes["someone-s"] = {"Name": "someone-s", "Driver": "local", "Options": None, "Labels": None}

    daemon.leaves = another
    end = await _run(backend, _request())
    assert isinstance(end, NoVerdict) and end.reason == "sweep_failed", end
    assert "someone-s" in daemon.volumes, "the sweep removed what is on a daemon that is not the verify daemon"


async def test_without_a_daemon_nothing_runs() -> None:
    backend = LocalRunnerBackend(PATHS, None, None, problem="VERIFY_RUNNER_DOCKER_HOST is not set")
    request = _request()
    for answer in (
        await backend.start(request),
        await backend.find(request),
        await backend.poll(request, RunHandle(request.run_id, "x")),
    ):
        assert isinstance(answer, NoVerdict) and answer.reason == "no_runner_daemon"
    (check,) = await backend.readiness("acme/backend", "github", request.settings)
    assert (check.ok, check.reason) == (False, "no_runner_daemon") and "VERIFY_RUNNER_DOCKER_HOST" in check.detail
    await backend.check()
    assert backend.egress_answer() is None and backend.probe_answer() is False


async def test_a_daemon_that_is_not_the_verify_daemon_is_never_swept() -> None:
    backend, daemon, _ = _backend()
    daemon.info["Labels"] = []
    daemon.volumes["production"] = {"Name": "production", "Driver": "local", "Options": None, "Labels": None}
    end = await _run(backend, _request())
    assert isinstance(end, NoVerdict) and end.reason == "backend_down" and "not provisioned" in end.detail
    await backend.check()
    changed = [r for r in daemon.requests if r[0] != "GET"]
    assert changed == [] and "production" in daemon.volumes, f"the daemon was asked {changed}"


async def test_a_failed_egress_self_test_stops_the_run_and_the_next_ones() -> None:
    backend, daemon, clock = _backend(settings=Store(runner_image=IMAGE))
    daemon.reaches.add(BLOCKED[0])
    end = await _run(backend, _request())
    assert isinstance(end, NoVerdict) and end.reason == "backend_down" and "reached 192.0.2.10:22" in end.detail
    assert daemon.of_role(payloads.RUNNER_ROLE) == []
    assert backend.egress_answer() is False and backend.probe_answer() is False
    refused = await backend.start(_request())
    assert isinstance(refused, NoVerdict) and refused.reason == "backend_down"
    daemon.reaches.discard(BLOCKED[0])
    clock.at += timedelta(minutes=2)
    assert isinstance(await backend.start(_request()), NoVerdict), "a start asks for a new check, and does not wait"
    await backend._checking  # type: ignore[misc]  # noqa: SLF001
    assert backend.egress_answer() is True and isinstance(await _run(backend, _request()), Exited)


async def test_the_deployment_s_blocked_targets_are_tested_as_they_are_now() -> None:
    backend, daemon, _ = _backend(settings=Store(local_egress_blocked_probes=()))
    end = await _run(backend, _request(local_egress_blocked_probes=BLOCKED))
    assert isinstance(end, NoVerdict) and "would test nothing" in end.detail
    assert daemon.of_role(payloads.RUNNER_ROLE) == []


async def test_an_image_that_is_not_there_runs_nothing() -> None:
    backend, daemon, _ = _backend()
    end = await _run(backend, _request(runner_image="sha256:" + "d" * 64))
    assert isinstance(end, NoVerdict) and end.reason == "backend_down" and "not on the verify daemon" in end.detail


async def test_the_check_at_startup_sweeps_and_tests() -> None:
    backend, daemon, _ = _backend(
        settings=Store(layers={"repository:acme/x": {"verification_runs": {"runner_image": IMAGE}}})
    )
    daemon.build_cache = [{"ID": "x"}]
    assert backend.probe_answer() is None
    await backend.check()
    assert backend.probe_answer() is True and backend.egress_answer() is True and daemon.build_cache == []


async def test_a_check_with_no_runner_image_tests_nothing_and_is_not_up() -> None:
    backend, _, _ = _backend()
    await backend.check()
    assert backend.egress_answer() is None and backend.probe_answer() is False
    assert isinstance(await _run(backend, _request()), Exited), "a run brings its own image, and tests with it"


async def test_a_daemon_that_does_not_answer_ends_the_run_and_is_down() -> None:
    backend, daemon, _ = _backend()

    def broken(_request: httpx.Request) -> httpx.Response | None:
        raise httpx.ConnectError("no socket")

    daemon.broken = broken
    end = await _run(backend, _request())
    assert isinstance(end, NoVerdict) and end.reason == "backend_down"
    await backend.check()
    assert backend.probe_answer() is False
    checks = await backend.readiness("acme/backend", "github", _request().settings)
    assert [(c.name, c.ok) for c in checks] == [("daemon", False)]


async def test_a_running_run_the_daemon_does_not_answer_for_is_not_read_as_running() -> None:
    backend, daemon, _ = _backend(Daemon(Clock().now, runner_ends=None))
    request = _request()
    await backend.start(request)
    await _until(backend, request, Running)
    daemon.broken = lambda _r: httpx.Response(500, json={"message": "no"})
    with pytest.raises(DockerError):
        for _ in range(2000):
            await _step(backend, request)
            await asyncio.sleep(0.001)
    daemon.broken = None
    await _until(backend, request, Running)
    daemon.finish(0)
    assert isinstance(await _until(backend, request), Exited)


async def test_readiness_says_each_check() -> None:
    backend, daemon, _ = _backend()
    settings = _request().settings
    first = await backend.readiness("acme/backend", "github", settings)
    assert [(c.name, c.ok) for c in first] == [("daemon", True), ("image", True), ("egress", False)]
    assert isinstance(await _run(backend, _request()), Exited)
    assert all(c.ok for c in await backend.readiness("acme/backend", "github", settings))
    daemon.images.clear()
    after = {c.name: c.reason for c in await backend.readiness("acme/backend", "github", settings) if not c.ok}
    assert after == {"image": "backend_down"}


# ---- turns ------------------------------------------------------------------------------------------------------


async def test_runs_go_one_at_a_time_first_in_first_out() -> None:
    backend, daemon, _ = _backend(Daemon(Clock().now, runner_ends=None))
    requests = [_request() for _ in range(3)]
    for request in requests:
        await backend.start(request)
    for at, request in enumerate(requests):
        await _until(backend, request, Running)
        for later in requests[at + 1 :]:
            assert isinstance(await _step(backend, later), Queued)
        daemon.finish(0)
        assert isinstance(await _until(backend, request), Exited)


async def test_no_run_starts_beside_others_once_one_ended() -> None:
    """Two at once: the first to end leaves things nobody can sweep while the other runs, so a third waits."""
    backend, daemon, _ = _backend(Daemon(Clock().now, runner_ends=None), settings=Store(local_max_concurrent=2))
    first, second, third = _request(), _request(), _request()
    await backend.start(first)
    await _until(backend, first, Running)
    await backend.start(second)
    await _until(backend, second, Running)
    daemon.finish(1)
    assert await _until(backend, second) == Exited(1), "its verdict does not wait for the other run"
    daemon.volumes["left"] = {"Name": "left", "Driver": "local", "Options": None, "Labels": None}
    await backend.start(third)
    for _ in range(200):
        await asyncio.sleep(0.001)
    assert isinstance(await _step(backend, third), Queued) and "left" in daemon.volumes
    state = next(c for c in daemon.containers.values() if c["State"]["Running"])
    state["State"].update(Status="exited", Running=False, ExitCode=0, FinishedAt=state["State"]["StartedAt"])
    assert isinstance(await _until(backend, first), Exited)
    await _until(backend, third, Running)
    assert "left" not in daemon.volumes


async def test_no_run_starts_while_local_max_concurrent_is_0() -> None:
    backend, daemon, _ = _backend(settings=Store(local_max_concurrent=0))
    request = _request()
    await backend.start(request)
    for _ in range(200):
        await asyncio.sleep(0.001)
    assert isinstance(await _step(backend, request), Queued) and daemon.created == []
    assert await backend.cancel(request, RunHandle(request.run_id))
    assert isinstance(await _step(backend, request), Cancelled)


# ---- stopping ---------------------------------------------------------------------------------------------------


async def test_a_cancelled_run_is_killed_swept_and_cancelled() -> None:
    backend, daemon, _ = _backend(Daemon(Clock().now, runner_ends=None))
    request = _request()
    await backend.start(request)
    await _until(backend, request, Running)
    assert await backend.cancel(request, RunHandle(request.run_id)) is True
    assert isinstance(await _until(backend, request), Cancelled) and daemon.containers == {}


async def test_a_waiting_run_that_is_cancelled_never_starts_and_holds_up_nobody() -> None:
    backend, daemon, _ = _backend(Daemon(Clock().now, runner_ends=None))
    first, second, third = _request(), _request(), _request()
    for request in (first, second, third):
        await backend.start(request)
    await _until(backend, first, Running)
    assert await backend.cancel(second, RunHandle(second.run_id)) is True
    assert isinstance(await _step(backend, second), Cancelled)
    daemon.finish(0)
    await _until(backend, third, Running)
    assert len(daemon.of_role(payloads.RUNNER_ROLE)) == 2


async def test_a_run_cancelled_during_its_checkout_never_runs_its_command() -> None:
    backend, daemon, _ = _backend()
    request = _request()

    def helper(payload: dict[str, Any]) -> None:
        if payload["Entrypoint"][2] == payloads.CHECKOUT:
            backend._known[request.run_id].stop = True  # noqa: SLF001 - as cancel does while the checkout runs

    daemon.helper = helper
    assert isinstance(await _run(backend, request), Cancelled)
    assert daemon.of_role(payloads.RUNNER_ROLE) == []


async def test_a_run_cancelled_while_it_fails_is_cancelled() -> None:
    backend, daemon, _ = _backend()
    request = _request()

    def helper(payload: dict[str, Any]) -> tuple[int, str] | None:
        if payload["Entrypoint"][2] != payloads.CHECKOUT:
            return None
        backend._known[request.run_id].stop = True  # noqa: SLF001 - as cancel does while the checkout runs
        return 1, "fatal: no\n"

    daemon.helper = helper
    assert isinstance(await _run(backend, request), Cancelled)


# ---- a restart --------------------------------------------------------------------------------------------------


async def _restarted(daemon: Daemon, clock: Clock, live: set[str]) -> LocalRunnerBackend:
    return LocalRunnerBackend(
        PATHS, daemon.api(), Fetched(), settings=Store(), runs=Runs(live), now=clock.now, sleep=clock.sleep
    )


async def _interrupted(**over: Any) -> tuple[Daemon, Clock, RunRequest]:
    """A run whose process stopped while its command ran."""
    backend, daemon, clock = _backend(Daemon(Clock().now, runner_ends=None))
    request = _request(**over)
    await backend.start(request)
    await _until(backend, request, Running)
    task = backend._known[request.run_id].task  # noqa: SLF001
    assert task is not None
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    assert daemon.runner["State"]["Running"], "a stopping process leaves the run as it is"
    return daemon, clock, request


@pytest.mark.parametrize("known", [True, False])
async def test_a_restart_follows_the_run_to_its_end(known: bool) -> None:
    """By the external id the row holds, or, when it was never recorded, by the container's label."""
    daemon, clock, request = await _interrupted()
    backend = await _restarted(daemon, clock, {request.run_id})
    await backend.check()
    assert daemon.runner["State"]["Running"], "the startup sweep leaves a live run's container alone"
    if known:
        assert isinstance(await backend.poll(request, RunHandle(request.run_id, daemon.runner["Id"])), Running)
    assert isinstance(await _step(backend, request), Running)
    daemon.finish(4, b"late\n")
    assert await _until(backend, request) == Exited(4, "late\n")
    assert daemon.containers == {}


async def test_a_restart_counts_the_timeout_from_the_command_s_start() -> None:
    daemon, clock, request = await _interrupted(timeout_minutes=5)
    clock.at += timedelta(minutes=5)
    begun = clock.at
    backend = await _restarted(daemon, clock, {request.run_id})
    assert isinstance(await _until(backend, request), TimedOut) and clock.at - begun < timedelta(minutes=1)


async def test_a_run_with_no_container_left_is_lost() -> None:
    daemon, clock, request = await _interrupted()
    daemon.containers.clear()
    backend = await _restarted(daemon, clock, {request.run_id})
    end = await _until(backend, request)
    assert isinstance(end, NoVerdict) and end.reason == "runner_lost"


async def test_a_new_run_waits_for_one_a_restart_left_and_sweeps_one_nobody_waits_for() -> None:
    daemon, clock, left = await _interrupted()
    runs = {left.run_id}
    backend = await _restarted(daemon, clock, runs)
    request = _request()
    await backend.start(request)
    for _ in range(200):
        await asyncio.sleep(0.001)
    assert isinstance(await _step(backend, request), Queued) and len(daemon.containers) == 1
    runs.clear()  # the engine ended the row
    daemon.runner_ends = (0, b"", 1)
    assert isinstance(await _until(backend, request), Exited) and daemon.containers == {}


async def test_two_containers_with_a_run_s_id_are_ambiguous_and_a_cancel_removes_both() -> None:
    daemon, clock, request = await _interrupted()
    copy = {**daemon.runner, "Id": "f" * 64}
    daemon.containers["f" * 64] = copy
    backend = await _restarted(daemon, clock, {request.run_id})
    found = await backend.find(request)
    assert isinstance(found, NoVerdict) and found.reason == "run_ambiguous"
    assert await backend.cancel(request, RunHandle(request.run_id)) is True and daemon.containers == {}


async def test_a_cancel_after_a_restart_stops_the_run() -> None:
    daemon, clock, request = await _interrupted()
    backend = await _restarted(daemon, clock, set())
    assert await backend.cancel(request, RunHandle(request.run_id)) is True
    assert isinstance(await _until(backend, request), Cancelled)


# ---- the cache --------------------------------------------------------------------------------------------------


async def test_a_cache_is_kept_until_its_age_then_replaced() -> None:
    backend, daemon, clock = _backend(settings=Store(cache_max_age_days=2))
    await _run(backend, _request())
    first = daemon.volumes[CACHE]
    clock.at += timedelta(days=1)
    await _run(backend, _request())
    assert daemon.volumes[CACHE] is first
    clock.at += timedelta(days=1)
    await _run(backend, _request())
    assert daemon.volumes[CACHE] is not first


async def test_a_cache_another_run_planted_is_not_used() -> None:
    """Beside another run the daemon was not swept, and that run can make a volume under any repository's cache name:
    one that is a bind of a directory of the host's."""
    backend, daemon, clock = _backend(Daemon(Clock().now, runner_ends=None), settings=Store(local_max_concurrent=2))
    other = payloads.cache_volume("acme/other")

    def plant(found: Daemon) -> None:
        since = clock.now().strftime("%Y-%m-%dT%H:%M:%SZ")
        labels = {payloads.ROLE_LABEL: payloads.CACHE_ROLE, payloads.CACHE_SINCE_LABEL: since}
        options = {"type": "none", "o": "bind", "device": "/"}
        found.volumes[other] = {"Name": other, "Driver": "local", "Options": options, "Labels": labels}

    daemon.leaves = plant
    first, second = _request(), _request("acme/other")
    await backend.start(first)
    await _until(backend, first, Running)
    daemon.leaves = None
    await backend.start(second)
    await _until(backend, second, Running)
    assert daemon.volumes[other]["Options"] is None, "the second run's cache is the first one's bind"


async def test_a_cache_is_dropped_but_not_under_a_run() -> None:
    backend, daemon, _ = _backend(Daemon(Clock().now, runner_ends=None))
    request = _request()
    await backend.start(request)
    await _until(backend, request, Running)
    assert await backend.drop_cache("Acme/Backend") is False and CACHE in daemon.volumes
    daemon.finish(0)
    await _until(backend, request)
    assert await backend.drop_cache("Acme/Backend") is True and daemon.volumes == {}
    daemon.info["Labels"] = []
    with pytest.raises(DockerError):
        await backend.drop_cache("acme/backend")


async def test_only_the_newest_ends_keep_their_output() -> None:
    backend, _, _ = _backend()
    requests = [_request() for _ in range(9)]
    for request in requests:
        assert (await _run(backend, request)) == Exited(0, "ok\n")
    assert await _step(backend, requests[0]) == Exited(0) and await _step(backend, requests[1]) == Exited(0, "ok\n")


# ---- the head, from a real repository ----------------------------------------------------------------------------


def _git(cwd: Path, *args: str) -> str:
    env = {**os.environ, "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1"}
    for who in ("AUTHOR", "COMMITTER"):
        env |= {f"GIT_{who}_NAME": "t", f"GIT_{who}_EMAIL": "t@example.invalid"}
    return subprocess.run(["git", *args], cwd=cwd, env=env, check=True, capture_output=True, text=True).stdout.strip()


def _origin(tmp_path: Path) -> tuple[Path, str]:
    source = tmp_path / "forge" / "acme" / "backend.git"
    source.mkdir(parents=True)
    _git(source, "init", "-q", "-b", "main")
    _git(source, "commit", "-q", "--allow-empty", "-m", "base")
    _git(source, "checkout", "-qb", "feature")
    _git(source, "commit", "-q", "--allow-empty", "-m", "head")
    return source, _git(source, "rev-parse", "HEAD")


def _head(sha: str) -> RunRequest:
    request = _request()
    return RunRequest(**{**request.__dict__, "forge": "gitlab", "head_sha": sha})


def _fetcher(tmp_path: Path, **over: Any) -> Fetcher:
    async def token(_repo: str, _forge: str) -> str:
        return ""

    mirror = GitMirror(tmp_path / "mirrors", marker=MIRROR_MARKER)
    return Fetcher(mirror, over.get("token_for", token), gitlab_url=f"file://{tmp_path}/forge")


async def test_the_bundle_holds_the_head_and_its_base(tmp_path: Path) -> None:
    source, sha = _origin(tmp_path)
    out = tmp_path / "head.bundle"
    fetcher = _fetcher(tmp_path)
    assert await fetcher.bundle(_head(sha), out) is None
    heads = dict(reversed(line.split()) for line in _git(source, "bundle", "list-heads", str(out)).splitlines())
    assert heads == {"refs/heads/feature": sha, "refs/heads/main": _git(source, "rev-parse", "main")}
    assert await fetcher.mirror.marked("acme/backend")


async def test_a_branch_whose_tip_is_not_the_head_is_not_verified(tmp_path: Path) -> None:
    source, sha = _origin(tmp_path)
    fetcher = _fetcher(tmp_path)
    assert await fetcher.bundle(_head(sha), tmp_path / "a") is None
    _git(source, "commit", "-q", "--allow-empty", "-m", "newer")
    moved = await fetcher.bundle(_head(sha), tmp_path / "b")
    assert moved is not None and moved.reason == "head_moved" and not (tmp_path / "b").exists()
    _git(source, "checkout", "-q", "main")
    _git(source, "branch", "-qD", "feature")
    gone = await fetcher.bundle(_head(sha), tmp_path / "c")
    assert gone is not None and gone.reason == "head_moved" and "gone" in gone.detail


async def test_a_bundle_that_does_not_hold_the_head_is_not_verified(tmp_path: Path) -> None:
    _, sha = _origin(tmp_path)
    fetcher = _fetcher(tmp_path)

    async def bundled(_repo: str, _branches: Any, _out: Path) -> dict[str, str]:
        return {"refs/heads/feature": HEAD}  # the branch moved between the read of its tip and the bundle

    fetcher.mirror.bundle = bundled  # type: ignore[method-assign]
    found = await fetcher.bundle(_head(sha), tmp_path / "a")
    assert found is not None and found.reason == "head_moved", found


async def test_a_head_that_cannot_be_fetched_is_unreadable_and_names_no_credential(tmp_path: Path) -> None:
    secret = "planted-" + os.urandom(8).hex()

    async def refuses(_repo: str, _forge: str) -> str:
        raise CredentialUnavailableError(secret)

    for fetcher in (_fetcher(tmp_path), _fetcher(tmp_path, token_for=refuses)):
        found = await fetcher.bundle(_head(HEAD), tmp_path / "a")
        assert found is not None and found.reason == "head_unreadable" and secret not in found.detail


# ---- from the configuration ---------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("host", "there"), [("", False), ("tcp://x:1", False), ("unix:///run/embry0-verify/docker.sock", True)]
)
def test_the_backend_production_builds(host: str, there: bool) -> None:
    config = SimpleNamespace(
        verify_runner_docker_host=host,
        verify_runner_work_path="/srv/work",
        verification_data_path="/data/v",
        docker_host="tcp://dind:2376",
        gitlab_url="",
    )

    async def token(_repo: str, _forge: str) -> str:
        return ""

    backend = local_runner(config, token_for=token, settings=None, runs=None)
    assert (backend.api is not None) == there == (backend.problem == "")
    assert backend.paths.work_root == "/srv/work"
