"""The local_runner backend (spec 2026-12-10, section 8) on a fake daemon: a run from its start to its end, and every
way it ends without a verdict. No test here reaches a real daemon."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import subprocess
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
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
from embry0.workflows.verification_runs.local_runner.probe_image import KeptImage
from tests.unit.workflows.verification_runs.docker_daemon import IMAGE, PROBE, Daemon, archive_of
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

    async def prune(self, before: datetime) -> list[str]:
        return []


@dataclass
class Runs:
    """The runs' table, as far as the backend reads it."""

    live: set[str] = field(default_factory=set)

    async def get(self, run_id: str) -> dict[str, Any] | None:
        return {"status": "running"} if run_id in self.live else {"status": "passed"}


class Store:
    """The settings store: one deployment document, and a layer that names another runner image."""

    def __init__(self, layers: dict[str, Any] | None = None, **over: Any) -> None:
        self.section = VerificationRunsSettings.model_validate(
            {"local_egress_blocked_probes": BLOCKED, "local_probe_image": PROBE, **over}
        )
        self.layers = layers or {}

    async def snapshot(self) -> Any:
        data = {
            "verification_runs": {
                "runner_image": self.section.runner_image,
                "local_probe_image": self.section.local_probe_image,
            }
        }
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
        payloads.PROBE,
        payloads.PROBE,
        payloads.ENTRY,
        payloads.CLEAN,
        payloads.PROBE,
        payloads.PROBE,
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


@pytest.mark.parametrize("state", [{"OOMKilled": True}, {"Error": "driver failed"}])
async def test_an_exit_0_the_daemon_has_more_to_say_of_is_no_pass(state: dict[str, Any]) -> None:
    """``head -c 3G /dev/zero | tail | wc -c; echo survived``: the process that counted is killed at the memory limit,
    and the shell answers 0."""
    backend, _, _ = _backend(Daemon(Clock().now, runner_state=state))
    end = await _run(backend, _request(runner_memory_gib=2))
    assert isinstance(end, NoVerdict) and end.reason == "result_disagrees" and end.output_tail == "ok\n", end
    assert ("runner_memory_gib: 2" in end.detail) == ("OOMKilled" in state)


async def test_a_failure_at_the_memory_limit_says_so() -> None:
    backend, _, _ = _backend(Daemon(Clock().now, runner_ends=(137, b"Killed", 5), runner_state={"OOMKilled": True}))
    end = await _run(backend, _request(runner_memory_gib=2, output_tail_kib=4))
    assert isinstance(end, Exited) and end.exit_code == 137 and "runner_memory_gib: 2" in end.output_tail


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


@pytest.mark.parametrize("what", ["image", "command", payloads.HEAD_LABEL, payloads.RUN_LABEL, payloads.DIGEST_LABEL])
async def test_another_container_under_the_run_s_labels_is_not_the_run(what: str) -> None:
    backend, daemon, _ = _backend()

    def swap(d: Daemon) -> None:
        config = d.runner["Config"]
        if what == "image":
            d.runner["Image"] = "sha256:" + "f" * 64
        elif what == "command":
            config["Entrypoint"] = [*config["Entrypoint"][:4], "true"]
        else:
            config["Labels"][what] = "f" * 40

    daemon.leaves = swap
    end = await _run(backend, _request())
    assert isinstance(end, NoVerdict) and end.reason == "result_mismatch", end


@pytest.mark.parametrize("code", [255, 0, 1])
async def test_a_run_whose_daemon_was_restarted_is_lost(code: int) -> None:
    """Docker records 255 for a container it finds dead when it starts: that is no answer of the command's."""
    backend, daemon, _ = _backend(Daemon(Clock().now, runner_ends=None))

    def restart(found: Daemon) -> None:
        found.restart()
        found.runner["State"]["ExitCode"] = code

    daemon.leaves = restart
    end = await _run(backend, _request())
    assert isinstance(end, NoVerdict) and end.reason == "runner_lost" and "restarted" in end.detail, end


async def test_a_run_its_daemon_killed_as_it_shut_down_is_lost() -> None:
    """While it stops its containers the daemon still answers, as the same one: 137 is asked about again after it."""
    backend, daemon, clock = _backend(Daemon(Clock().now, runner_ends=(137, b"", 5)))
    killed = clock.at + timedelta(seconds=5)

    def answer(_request: httpx.Request) -> None:
        if clock.at >= killed + timedelta(seconds=15) and daemon.networks[0]["Id"] == "net-bridge":
            daemon.restart()

    daemon.broken = answer
    end = await _run(backend, _request())
    assert isinstance(end, NoVerdict) and end.reason == "runner_lost", end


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
    assert isinstance(end, NoVerdict) and end.reason == "sweep_failed" and "label" in end.detail, end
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
    assert backend._daemon == ""  # noqa: SLF001
    assert changed == [] and "production" in daemon.volumes, f"the daemon was asked {changed}"


async def test_a_failed_egress_self_test_stops_the_run_and_the_next_ones() -> None:
    backend, daemon, clock = _backend()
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
    backend, daemon, _ = _backend()
    daemon.build_cache = [{"ID": "x"}]
    assert backend.probe_answer() is None
    await backend.check()
    assert backend.probe_answer() is True and backend.egress_answer() is True and daemon.build_cache == []


async def test_without_the_deployment_s_own_image_nothing_is_tested_and_nothing_runs() -> None:
    layers = {"repository:acme/x": {"verification_runs": {"runner_image": IMAGE}}}
    backend, daemon, _ = _backend(settings=Store(layers=layers, local_probe_image=""))
    await backend.check()
    assert backend.egress_answer() is None and backend.probe_answer() is False
    end = await _run(backend, _request())
    assert isinstance(end, NoVerdict) and "local_probe_image" in end.detail and daemon.created == []
    assert [r for r in daemon.requests if r[0] != "GET"] == [], "a daemon nothing can check was changed"
    checks = {c.name: c.ok for c in await backend.readiness("acme/x", "github", _request().settings)}
    assert checks == {"daemon": True, "image": True, "probe_image": False, "egress": False}
    plain, _, _ = _backend(settings=Store(local_probe_image="", runner_image=IMAGE))
    assert isinstance(await _run(plain, _request()), Exited), "the deployment's runner_image is its probe image too"


async def test_the_probe_image_is_local_probe_image_before_runner_image() -> None:
    backend, daemon, _ = _backend(settings=Store(runner_image=IMAGE))
    await backend.check()
    assert backend.probe_answer() is True and {p["Image"] for p in daemon.created} == {PROBE}


def _pruned(daemon: Daemon) -> None:
    """`docker system prune -af`, in a gate: every image no running container uses."""
    daemon.images = [image for image in daemon.images if image["Id"] == IMAGE]


def _with_probe_archive(**over: Any) -> tuple[Daemon, str]:
    identity, archive = archive_of([b"bash", b"timeout"])
    daemon = Daemon(Clock().now, saved={identity: archive}, **over)
    daemon.images.append({"Id": identity, "RepoTags": ["embry0-verify-runner:p"], "RepoDigests": []})
    return daemon, identity


async def test_a_run_that_removes_the_probe_image_holds_up_no_other(tmp_path: Path) -> None:
    daemon, probe = _with_probe_archive()
    store = Store(local_probe_image=probe)
    backend, daemon, clock = _backend(daemon, settings=store, kept=KeptImage(tmp_path / "kept"))
    daemon.leaves = _pruned
    assert isinstance(await _run(backend, _request()), Exited) and not backend.paused
    assert daemon.work == set(), "the work root was not emptied"
    assert [i["RepoTags"] for i in daemon.images if i["Id"] == probe] == [[f"embry0-verify-runner:{probe[7:19]}"]]
    assert isinstance(await _run(backend, _request("acme/other")), Exited), "another repository's run"
    # The copy outlives this process.
    _pruned(daemon)
    again, _, _ = _backend(daemon, settings=store, kept=KeptImage(tmp_path / "kept"))
    await again.check()
    assert again.probe_answer() is True


async def test_a_probe_image_that_cannot_be_put_back_is_an_unclean_sweep_that_says_so(tmp_path: Path) -> None:
    daemon, probe = _with_probe_archive(stuck={"load"})
    image = daemon.images[-1]
    store = Store(local_probe_image=probe)
    backend, daemon, clock = _backend(daemon, settings=store, kept=KeptImage(tmp_path / "kept"))
    daemon.leaves = _pruned
    end = await _run(backend, _request())
    assert isinstance(end, NoVerdict) and end.reason == "sweep_failed" and "local_probe_image" in end.detail, end
    refused = await backend.start(_request("acme/other"))
    assert isinstance(refused, NoVerdict) and refused.reason == "sweep_failed" and "load it again" in refused.detail
    daemon.leaves = None
    daemon.images.append(image)  # the operator does
    await backend.check()
    assert not backend.paused and daemon.work == set()
    assert isinstance(await _run(backend, _request("acme/other")), Exited)


async def test_nothing_is_loaded_on_a_daemon_that_is_not_the_verify_daemon(tmp_path: Path) -> None:
    daemon, probe = _with_probe_archive()
    backend, daemon, _ = _backend(daemon, settings=Store(local_probe_image=probe), kept=KeptImage(tmp_path))
    await backend.check()
    _pruned(daemon)
    daemon.info = {**daemon.info, "Labels": []}
    begun = len(daemon.requests)
    await backend.check()
    assert {method for method, _ in daemon.requests[begun:]} == {"GET"}


@pytest.mark.parametrize("tool", ["bash", "timeout"])
async def test_a_repository_s_bad_image_fails_its_own_runs_alone(tool: str) -> None:
    backend, daemon, _ = _backend()
    bad = "sha256:" + "d" * 64
    daemon.images.append({"Id": bad, "RepoTags": ["embry0-verify-runner:bad"], "RepoDigests": []})
    daemon.lacks[bad] = {tool}
    end = await _run(backend, _request(runner_image=bad))
    assert tool != "bash" or (isinstance(end, NoVerdict) and end.reason == "checkout_failed"), end
    assert not backend.paused and backend.egress_answer() is True
    assert isinstance(await _run(backend, _request("acme/other")), Exited)


async def test_an_image_that_cannot_start_the_command_is_its_run_s_failure() -> None:
    backend, daemon, _ = _backend()

    def lose(payload: dict[str, Any]) -> None:
        if payload["Entrypoint"][2] == payloads.CHECKOUT:
            daemon.lacks[IMAGE] = {"bash"}

    daemon.helper = lose
    end = await _run(backend, _request())
    assert isinstance(end, NoVerdict) and end.reason == "runner_lost" and "could not run the command" in end.detail
    assert not backend.paused and daemon.containers == {}


async def test_a_run_s_leftover_under_another_daemon_s_label_is_swept(tmp_path: Path) -> None:
    """Of a daemon that passed its checks once, by this process or an earlier one, such a container is a run's."""
    kept = tmp_path / "v" / "verify-daemon"
    backend, daemon, clock = _backend(recognised=kept)

    def leave(found: Daemon) -> None:
        body = b'{"Image": "i", "Entrypoint": [], "Labels": {"embry0.role": "sandbox"}}'
        found._create(httpx.Request("POST", "http://d"), body)  # noqa: SLF001

    daemon.leaves = leave
    assert isinstance(await _run(backend, _request()), Exited) and daemon.containers == {}
    leave(daemon)
    after, _, _ = _backend(daemon, recognised=kept)
    await after.check()
    assert after.probe_answer() is True and daemon.containers == {}
    leave(daemon)
    daemon.info["ID"] = "daemon-2"
    other, _, _ = _backend(daemon, recognised=kept)
    await other.check()
    assert other.probe_answer() is False and len(daemon.containers) == 1, "a daemon not seen before is not swept"


async def test_a_self_test_that_a_live_run_broke_says_nothing_and_ends_nothing() -> None:
    backend, daemon, _ = _backend(Daemon(Clock().now, runner_ends=None), settings=Store(local_max_concurrent=2))
    first, second = _request(), _request("acme/other")
    await backend.start(first)
    await _until(backend, first, Running)
    daemon.helper = lambda p: (137, "") if p["Entrypoint"][2] == payloads.PROBE else None
    await backend.check()
    assert backend.egress_answer() is None and daemon.runner["State"]["Running"]
    end = await _run(backend, second)
    assert isinstance(end, NoVerdict) and "did not run to its end" in end.detail, "a run started on an unproven daemon"
    daemon.helper = None
    daemon.finish(0)
    assert isinstance(await _until(backend, first), Exited)


@pytest.mark.parametrize("ends", [(0, b"ok\n", 30.0), (1, b"broken\n", 30.0), None])
@pytest.mark.parametrize("how", ["rules gone", "no answer", "no daemon"])
async def test_a_verdict_needs_the_self_test_to_pass_once_more_after_the_command(
    ends: tuple[int, bytes, float] | None, how: str
) -> None:
    """What the command did while the rules were out is judged by nobody, and no other test is made before the next run
    or the next ten minutes."""
    backend, daemon, _ = _backend(Daemon(Clock().now, runner_ends=ends))

    def after_it_started(found: Daemon) -> None:
        if how == "rules gone":
            found.reaches.add(BLOCKED[0])
        elif how == "no answer":
            found.helper = lambda p: (137, "") if p["Entrypoint"][2] == payloads.PROBE else None
        else:

            def no_probe(asked: httpx.Request) -> httpx.Response | None:
                made = asked.url.path.endswith("/containers/create") and payloads.PROBE in _script(asked)
                return httpx.Response(500, json={"message": "no space left"}) if made else None

            found.broken = no_probe

    daemon.leaves = after_it_started
    end = await _run(backend, _request(timeout_minutes=5))
    assert isinstance(end, NoVerdict) and end.reason == "backend_down", end
    why = {"rules gone": BLOCKED[0], "no answer": "did not run to its end", "no daemon": "no space left"}[how]
    assert why in end.detail and end.output_tail == (ends[1].decode() if ends else ""), end
    refused = await backend.start(_request("acme/other"))
    assert isinstance(refused, NoVerdict) == (how == "rules gone"), "the next run's own first self-test still decides"


def _script(asked: httpx.Request) -> list[str]:
    """What the container a create asks for would run."""
    return list(json.loads(asked.content)["Entrypoint"])


def _used_up(daemon: Daemon, *, refusals: int = 0) -> list[str]:
    """The run leaves a container that uses the daemon up: none starts beside it, nor the first ``refusals`` after it
    is gone. The scripts of those that were refused."""
    refused: list[str] = []
    gone: list[str] = []

    def leave(found: Daemon) -> None:
        body = b'{"Image": "i", "Entrypoint": ["hog"], "Labels": {}}'
        found._create(httpx.Request("POST", "http://d"), body)  # noqa: SLF001
        hog = list(found.containers)[-1]

        def no_more(asked: httpx.Request) -> httpx.Response | None:
            if not asked.url.path.endswith("/containers/create"):
                return None
            if hog not in found.containers:
                gone.append("")
                if len(gone) > refusals:
                    return None
            refused.append(_script(asked)[2])
            return httpx.Response(500, json={"message": "resource temporarily unavailable"})

        found.leaves, found.broken = None, no_more

    daemon.leaves = leave
    return refused


@pytest.mark.parametrize("refusals", [0, 1, 4])
@pytest.mark.parametrize("ends", [(1, b"1 failed\n", 30.0), (0, b"ok\n", 30.0), None])
async def test_a_run_that_used_the_daemon_up_keeps_its_verdict_and_holds_up_nobody(
    ends: tuple[int, bytes, float] | None, refusals: int
) -> None:
    """What it left is swept before anything of embry0's has to start there, and the sweep's own container is tried
    again: the daemon may take a moment."""
    backend, daemon, _ = _backend(Daemon(Clock().now, runner_ends=ends))
    refused = _used_up(daemon, refusals=refusals)
    end = await _run(backend, _request(timeout_minutes=5))
    assert (end == Exited(ends[0], ends[1].decode())) if ends else isinstance(end, TimedOut), end
    assert refused == [payloads.CLEAN] * refusals
    assert backend.probe_answer() is True and not backend.paused
    daemon.runner_ends = (0, b"ok\n", 30.0)
    for request in (_request(), _request("acme/other")):
        assert isinstance(await _run(backend, request), Exited)


async def test_a_daemon_that_stays_used_up_is_swept_no_further_and_takes_no_run() -> None:
    backend, daemon, _ = _backend()
    refused = _used_up(daemon, refusals=1000)
    end = await _run(backend, _request())
    assert isinstance(end, NoVerdict) and end.reason == "sweep_failed" and "temporarily unavailable" in end.detail, end
    assert set(refused) == {payloads.CLEAN} and backend.paused


async def test_a_self_test_that_could_not_be_made_beside_another_run_is_held_against_no_other() -> None:
    """The daemon cannot be swept then: the run that ended has no verdict, and the next makes its own test."""
    settings = Store(local_max_concurrent=3)
    backend, daemon, _ = _backend(Daemon(Clock().now, runner_ends=None), settings=settings)
    first, second = _request(), _request()
    for request in (first, second):
        await backend.start(request)
        await _until(backend, request, Running)
    daemon.broken = lambda asked: (
        httpx.Response(500, json={"message": "resource temporarily unavailable"})
        if asked.url.path.endswith("/containers/create")
        else None
    )
    daemon.finish(1)
    end = await _until(backend, second)
    assert isinstance(end, NoVerdict) and end.reason == "backend_down" and "unavailable" in end.detail, end
    for repo in ("acme/widgets", "acme/other"):
        assert isinstance(await backend.start(_request(repo)), RunHandle), repo


async def test_a_run_that_ends_sweeps_nothing_of_another_a_restart_left() -> None:
    """The engine has yet to ask for the other: its container goes on, and the one that ended has its verdict."""
    settings = Store(local_max_concurrent=2)
    before, daemon, _ = _backend(Daemon(Clock().now, runner_ends=None), settings=settings)
    first, second = _request(), _request()
    for request in (first, second):
        await before.start(request)
        await _until(before, request, Running)
        task = before._known[request.run_id].task  # noqa: SLF001
        assert task is not None
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    after, _, _ = _backend(daemon, settings=settings, runs=Runs(live={first.run_id, second.run_id}))
    daemon.finish(1)
    end = await _until(after, second)
    assert isinstance(end, Exited) and end.exit_code == 1, end
    there = [c for c in daemon.containers.values() if c["Config"]["Labels"].get(payloads.RUN_LABEL) == first.run_id]
    assert [c["State"]["Running"] for c in there] == [True], "the other run's container was swept"


async def test_a_daemon_that_is_another_after_the_sweep_takes_no_run() -> None:
    backend, daemon, _ = _backend()

    def another(_asked: httpx.Request) -> None:
        if daemon.created[-1]["Entrypoint"][2] == payloads.CLEAN and not daemon.containers:
            daemon.info["Labels"] = []

    daemon.leaves = lambda found: setattr(found, "broken", another)
    end = await _run(backend, _request())
    assert isinstance(end, NoVerdict) and end.reason == "backend_down" and "label" in end.detail, end
    assert isinstance(await backend.start(_request("acme/other")), NoVerdict), "what is known of it was not kept"


async def test_a_daemon_that_answers_nothing_is_not_asked_again_and_again_by_the_sweep() -> None:
    backend, daemon, _ = _backend()
    asked: list[str] = []

    def silent(request: httpx.Request) -> httpx.Response | None:
        if request.url.path.endswith("/containers/create"):
            asked.append(_script(request)[2])
            raise httpx.ConnectError("nobody there")
        return None

    daemon.leaves = lambda found: setattr(found, "broken", silent)
    end = await _run(backend, _request())
    assert isinstance(end, NoVerdict) and end.reason == "sweep_failed" and asked == [payloads.CLEAN], (end, asked)


async def test_an_end_that_no_self_test_followed_is_no_verdict() -> None:
    """Whatever way a run came to it: the test is asked for, never assumed."""
    backend, _, _ = _backend()

    async def ends(_run: Any) -> Exited:
        return Exited(0)

    backend._carry = ends  # type: ignore[method-assign]  # noqa: SLF001
    end = await _run(backend, _request())
    assert isinstance(end, NoVerdict) and end.reason == "backend_down" and "no egress self-test" in end.detail, end


async def test_a_breach_the_last_self_test_finds_during_a_reset_is_said_to_be_one() -> None:
    backend, daemon, _ = _backend()
    resets = Resets(backend)

    def leave(found: Daemon) -> None:
        resets.on = True
        found.reaches.add(BLOCKED[0])

    daemon.leaves = leave
    end = await _run(backend, _request())
    assert isinstance(end, NoVerdict) and end.reason == "backend_down", end
    assert BLOCKED[0] in end.detail and "was reset" not in end.detail, end


@pytest.mark.parametrize("what", ["/info", "/images/"])
async def test_a_daemon_that_does_not_answer_for_the_last_self_test_gives_no_verdict(what: str) -> None:
    """For a moment alone, once the sweep was clean: nothing else would say so."""
    backend, daemon, _ = _backend()
    refused: list[str] = []

    def once(asked: httpx.Request) -> httpx.Response | None:
        swept = daemon.created[-1]["Entrypoint"][2] == payloads.CLEAN and not daemon.containers
        if refused or not swept or what not in asked.url.path:
            return None
        refused.append(asked.url.path)
        return httpx.Response(500, json={"message": "try later"})

    daemon.leaves = lambda found: setattr(found, "broken", once)
    end = await _run(backend, _request())
    assert refused and isinstance(end, NoVerdict) and end.reason == "backend_down" and "try later" in end.detail, end


async def test_the_last_self_test_is_made_for_a_run_a_restart_left() -> None:
    first, daemon, _ = _backend(Daemon(Clock().now, runner_ends=None))
    request = _request()
    await first.start(request)
    await _until(first, request, Running)
    task = first._known[request.run_id].task  # noqa: SLF001
    assert task is not None
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    second, _, _ = _backend(daemon, runs=Runs(live={request.run_id}))
    daemon.reaches.add(BLOCKED[0])
    daemon.finish(0)
    end = await _until(second, request)
    assert isinstance(end, NoVerdict) and end.reason == "backend_down" and BLOCKED[0] in end.detail, end


async def test_a_reset_that_cuts_the_last_self_test_off_is_the_reason() -> None:
    backend, daemon, _ = _backend()
    resets = Resets(backend)

    def leave(found: Daemon) -> None:
        def reset(payload: dict[str, Any]) -> tuple[int, str] | None:
            if payload["Entrypoint"][2] != payloads.PROBE:
                return None
            resets.last += 1
            return 137, ""

        found.helper = reset

    daemon.leaves = leave
    end = await _run(backend, _request())
    assert isinstance(end, NoVerdict) and end.reason == "backend_down" and "was reset while" in end.detail, end


async def test_a_run_says_when_it_started_and_wakes_the_engine_as_it_starts_and_ends() -> None:
    backend, daemon, clock = _backend(Daemon(Clock().now, runner_ends=None))
    woken: list[tuple[str, type]] = []

    def wake(run_id: str) -> None:
        run = backend._known[run_id]  # noqa: SLF001
        woken.append((run_id, type(run.end) if run.end is not None else Running if run.started else Queued))

    backend.wake = wake
    request = _request()
    await backend.start(request)
    seen = await _until(backend, request, Running)
    for _ in range(1000):
        if woken:
            break
        await asyncio.sleep(0.001)
    seen = await _step(backend, request)
    at = datetime.fromisoformat(daemon.runner["State"]["StartedAt"][:26] + "+00:00")
    assert isinstance(seen, Running) and seen.started_at == at
    daemon.finish(1)
    end = await _until(backend, request)
    assert isinstance(end, Exited) and end.started_at == at
    assert woken == [(request.run_id, Running), (request.run_id, Exited)]


async def test_a_run_that_never_started_says_so() -> None:
    fetcher = Fetched()
    fetcher.refuses = NoVerdict("head_moved", "the branch moved")
    backend, _, _ = _backend(fetcher=fetcher)
    end = await _run(backend, _request())
    assert isinstance(end, NoVerdict) and end.reason == "head_moved" and end.started_at is None


async def test_a_self_test_that_reaches_out_of_bounds_ends_the_runs_going_on() -> None:
    backend, daemon, clock = _backend(Daemon(Clock().now, runner_ends=None))
    request = _request()
    await backend.start(request)
    await _until(backend, request, Running)
    reached = clock.at
    daemon.reaches.add(BLOCKED[0])
    await backend.check()
    end = await _until(backend, request)
    assert isinstance(end, NoVerdict) and end.reason == "backend_down" and "reached" in end.detail
    assert daemon.containers == {} and clock.at - reached < timedelta(minutes=1), "it ran on to its own timeout"


async def test_a_breach_found_while_the_output_is_read_leaves_no_verdict() -> None:
    backend, daemon, _ = _backend()
    checks: list[asyncio.Task[None]] = []

    def breach(request: httpx.Request) -> None:
        if request.url.path.endswith("/logs") and not checks and daemon.of_role(payloads.RUNNER_ROLE):
            daemon.reaches.add(BLOCKED[0])
            checks.append(asyncio.create_task(backend.check()))

    real = backend.api.log_tail  # type: ignore[union-attr]

    async def slow(container: str, *, limit: int) -> bytes:
        found = await real(container, limit=limit)
        if checks and daemon.containers[container]["Config"]["Labels"][payloads.ROLE_LABEL] == payloads.RUNNER_ROLE:
            await asyncio.wait(checks)  # the check ends before the run has read all it reads
        return found

    daemon.broken = breach  # type: ignore[assignment]
    backend.api.log_tail = slow  # type: ignore[method-assign, union-attr]
    end = await _run(backend, _request())
    assert checks and isinstance(end, NoVerdict), "it passed where it could reach out of bounds"
    assert end.reason == "backend_down" and "reached" in end.detail


@pytest.mark.parametrize("closed_again", [False, True])
async def test_a_run_a_restart_left_has_no_verdict_after_a_breach(closed_again: bool) -> None:
    """The first check of the new process finds the rules broken, before the engine asks for the run. That they hold
    again by then says nothing of what the run did before."""
    daemon, clock, request = await _interrupted()
    backend = await _restarted(daemon, clock, {request.run_id})
    daemon.reaches.add(BLOCKED[0])
    await backend.check()
    assert backend.egress_answer() is False
    if closed_again:
        daemon.reaches.discard(BLOCKED[0])
        await backend.check()
        assert backend.egress_answer() is True
    daemon.finish(0)
    end = await _until(backend, request)
    assert isinstance(end, NoVerdict) and end.reason == "backend_down" and "reached" in end.detail


@pytest.mark.parametrize("found", ["by an earlier process", "by this one"])
async def test_a_breach_from_a_clock_that_was_ahead_ends_with_the_runs_there_are(tmp_path: Path, found: str) -> None:
    recognised = tmp_path / "verify-daemon"
    backend, daemon, clock = _backend(recognised=recognised)
    right, clock.at = clock.at, clock.at + timedelta(days=365)
    daemon.reaches.add(BLOCKED[0])
    await backend.check()
    daemon.reaches.discard(BLOCKED[0])
    clock.at = right
    if found == "by an earlier process":
        backend = _backend(daemon, recognised=recognised)[0]
        backend.now, backend.sleep = clock.now, clock.sleep
        daemon.now = clock.now
    await backend.check()
    clock.at += timedelta(minutes=1)
    assert isinstance(await _run(backend, _request()), Exited), "held to a breach still to come"
    again = _backend(daemon, recognised=recognised)[0]
    assert again._breach is not None and again._breach[0] <= clock.at  # noqa: SLF001


async def test_a_run_meets_a_breach_dated_ahead_only_once() -> None:
    """The clock is set right while runs go on, with no check in between."""
    backend, _, clock = _backend()
    backend._breach = (clock.at + timedelta(days=365), "reached")  # noqa: SLF001
    ends = []
    for _ in range(2):
        ends.append(await _run(backend, _request()))
        clock.at += timedelta(minutes=1)
    assert isinstance(ends[0], NoVerdict) and isinstance(ends[1], Exited), ends


async def test_a_breach_that_could_not_be_written_is_written_at_the_next_check(tmp_path: Path) -> None:
    where = tmp_path / "v"
    where.write_text("no directory")
    backend, daemon, clock = _backend(recognised=where / "verify-daemon")
    daemon.reaches.add(BLOCKED[0])
    await backend.check()
    daemon.reaches.discard(BLOCKED[0])
    where.unlink()
    await backend.check()
    assert backend.egress_answer() is True and "reached" in (where / "egress-breach").read_text()
    assert not backend._breach_unkept, "it is written at every check"  # noqa: SLF001


@pytest.mark.parametrize("kept", ["whole", "cut", "0001-01-01T00:00:00+14:00\nx"])
async def test_a_breach_the_process_before_found_is_not_forgotten(tmp_path: Path, kept: str) -> None:
    """That process ended before the run did, and the rules hold again by the next one's first check."""
    daemon, clock, request = await _interrupted()
    recognised = tmp_path / "v" / "verify-daemon"
    given = {"settings": Store(), "runs": Runs({request.run_id}), "now": clock.now, "sleep": clock.sleep}
    before = LocalRunnerBackend(PATHS, daemon.api(), Fetched(), recognised=recognised, **given)  # type: ignore[arg-type]
    daemon.reaches.add(BLOCKED[0])
    await before.check()
    daemon.reaches.discard(BLOCKED[0])
    if kept != "whole":
        (recognised.parent / "egress-breach").write_text("" if kept == "cut" else kept)
    clock.at += timedelta(minutes=1)
    after = LocalRunnerBackend(PATHS, daemon.api(), Fetched(), recognised=recognised, **given)  # type: ignore[arg-type]
    await after.check()
    assert after.egress_answer() is True
    daemon.finish(0)
    end = await _until(after, request)
    assert isinstance(end, NoVerdict) and end.reason == "backend_down" and "reached" in end.detail, end
    clock.at += timedelta(minutes=1)
    daemon.runner_ends = (0, b"ok\n", 30.0)
    assert isinstance(await _run(after, _request()), Exited), "a run from after the breach is held to it"


async def test_a_run_halted_before_its_command_never_starts_it() -> None:
    """The check beside it found the rules broken while its checkout ran; that they hold again a moment later does not
    say what the checkout's daemon did meanwhile."""
    backend, daemon, _ = _backend()
    request = _request()

    def halt(payload: dict[str, Any]) -> None:
        if payload["Entrypoint"][2] == payloads.CHECKOUT:
            backend._known[request.run_id].halted = "reached"  # noqa: SLF001

    daemon.helper = halt
    end = await _run(backend, request)
    assert isinstance(end, NoVerdict) and end.detail == "reached" and daemon.of_role(payloads.RUNNER_ROLE) == []


async def test_a_sweep_recognises_and_removes_over_one_connection() -> None:
    backend, daemon, _ = _backend()
    assert backend.api is not None
    whole, held = backend.api, 0

    @contextlib.asynccontextmanager
    async def one() -> AsyncIterator[Any]:
        nonlocal held
        held += 1
        begun = len(daemon.requests)
        yield whole
        asked = [path for _, path in daemon.requests[begun:]]
        assert asked[0] == "/info" and "/build/prune" in asked, "a daemon swept before it was recognised"

    backend.api.one_connection = one  # type: ignore[method-assign]
    assert isinstance(await _run(backend, _request()), Exited)
    assert held == 2, "each sweep, before the run and after it, on a connection of its own"


async def test_the_egress_rules_are_tested_again_right_before_the_command() -> None:
    backend, daemon, _ = _backend()

    def lose(payload: dict[str, Any]) -> None:
        if payload["Entrypoint"][2] == payloads.CHECKOUT:
            daemon.reaches.add(BLOCKED[0])  # the host's rules went while the checkout ran

    daemon.helper = lose
    end = await _run(backend, _request())
    assert isinstance(end, NoVerdict) and "reached" in end.detail and daemon.of_role(payloads.RUNNER_ROLE) == []


async def test_an_answer_nobody_can_read_ends_the_run_and_stops_new_ones() -> None:
    """A sweep that raises anything at all still ends its run, and is no clean sweep."""
    backend, daemon, _ = _backend()
    nested = "[" * 200_000
    daemon.leaves = lambda d: setattr(
        d, "broken", lambda r: httpx.Response(200, text=nested) if r.url.path.endswith("/volumes") else None
    )
    end = await _run(backend, _request())
    assert isinstance(end, NoVerdict) and end.reason == "sweep_failed" and backend.paused


@pytest.mark.parametrize("where", ["_deployment", "_sweep"])
async def test_whatever_leaving_the_daemon_raises_the_run_ends(where: str) -> None:
    backend, daemon, _ = _backend()

    async def broken(*_args: Any, **_over: Any) -> Any:
        raise TypeError("unexpected")

    daemon.leaves = lambda _d: setattr(backend, where, broken)
    end = await _run(backend, _request())
    assert isinstance(end, NoVerdict) and end.reason == "sweep_failed" and backend.paused


# ---- a reset of the daemon ---------------------------------------------------------------------------------------


class Resets:
    """The two files root writes beside the socket, for a fake daemon's API."""

    def __init__(self, backend: LocalRunnerBackend) -> None:
        self.on, self.last = False, 0
        assert backend.api is not None
        backend.api.resetting = lambda: self.on  # type: ignore[method-assign]
        backend.api.last_reset = lambda: self.last  # type: ignore[method-assign]


async def test_a_run_waits_for_a_reset_to_end() -> None:
    backend, daemon, clock = _backend()
    resets = Resets(backend)
    resets.on = True
    daemon.broken = lambda _r: httpx.Response(500, json={"message": "stopping"})
    await backend.check()
    assert backend.probe_answer() is None and daemon.requests == [], "a daemon being reset was asked"
    (check,) = await backend.readiness("acme/backend", "github", _request().settings)
    assert "being reset" in check.detail
    request = _request()
    assert isinstance(await backend.start(request), RunHandle)
    for _ in range(200):
        await asyncio.sleep(0.001)
    assert isinstance(await _step(backend, request), Queued) and daemon.requests == []
    daemon.broken, resets.on = None, False
    assert isinstance(await _until(backend, request), Exited)


async def test_a_check_during_a_reset_is_not_held_against_the_daemon_after_it() -> None:
    backend, daemon, _ = _backend()
    resets = Resets(backend)
    await backend.check()
    resets.on = True
    daemon.broken = lambda _r: httpx.Response(500, json={"message": "stopping"})
    await backend.check()
    daemon.broken, resets.on, resets.last = None, False, 1
    assert isinstance(await backend.start(_request()), RunHandle), "refused for a reset that is over"


async def test_a_check_a_reset_cut_off_is_not_held_against_the_daemon_after_it() -> None:
    backend, daemon, _ = _backend()
    resets = Resets(backend)

    def stopping(_request: httpx.Request) -> httpx.Response:
        resets.last = 1  # it began and ended between two calls of the check
        assert backend._refusal() is None  # noqa: SLF001 - another run is asked for right then
        return httpx.Response(500, json={"message": "stopping"})

    daemon.broken = stopping
    await backend.check()
    daemon.broken = None
    assert isinstance(await backend.start(_request()), RunHandle)


async def test_a_reset_clears_what_was_held_against_the_daemon() -> None:
    backend, daemon, _ = _backend()
    resets = Resets(backend)
    daemon.leaves = lambda d: (d.volumes.update(x={"Name": "x"}), d.stuck.add("x"))  # type: ignore[func-returns-value]
    end = await _run(backend, _request())
    assert isinstance(end, NoVerdict) and end.reason == "sweep_failed" and backend.paused
    assert isinstance(await backend.start(_request()), NoVerdict)
    daemon.leaves = None
    daemon.volumes.clear()
    resets.last = 1
    assert isinstance(await _run(backend, _request()), Exited) and not backend.paused


@pytest.mark.parametrize("cut", ["/containers/json", "/volumes", "/images/json"])
async def test_a_sweep_a_reset_cut_off_is_no_verdict_and_pauses_nothing(cut: str) -> None:
    """The command has ended and embry0 is cleaning up when the daemon goes."""
    backend, daemon, _ = _backend()
    resets = Resets(backend)

    def stopping(request: httpx.Request) -> httpx.Response | None:
        # The first listing of the sweep is of containers; the others come once it has removed the run's own.
        if resets.on or (request.url.path.endswith(cut) and (cut == "/containers/json" or not daemon.containers)):
            resets.on = True
            raise httpx.ConnectError("gone")
        return None

    def begin(found: Daemon) -> None:
        found.broken = stopping

    daemon.leaves = begin
    request = _request()
    end = await _run(backend, request)
    assert isinstance(end, NoVerdict) and (end.reason, backend.paused) == ("backend_down", False), end
    assert "reset" in end.detail
    daemon.leaves = daemon.broken = None
    daemon.containers.clear()
    resets.on, resets.last = False, 1
    assert isinstance(await _run(backend, _request()), Exited)


@pytest.mark.parametrize("cut", [False, True])
async def test_what_a_sweep_found_as_a_reset_came_is_said(cut: bool) -> None:
    backend, daemon, _ = _backend()
    resets = Resets(backend)

    def stopping(request: httpx.Request) -> httpx.Response | None:
        if cut and request.url.path.endswith("/images/json") and not daemon.plugins:
            raise httpx.ConnectError("gone")
        return None

    def leave(found: Daemon) -> None:
        resets.on = True
        found.plugins.append({"Id": "p", "Name": "someone/plugin"})
        found.volumes["x"] = {"Name": "x"}
        found.stuck.add("x")
        found.broken = stopping

    daemon.leaves = leave
    end = await _run(backend, _request())
    assert isinstance(end, NoVerdict) and (end.reason, backend.paused) == ("backend_down", False), end
    assert "was reset" in end.detail and "someone/plugin" in end.detail and ("volume x" in end.detail) is not cut


@pytest.mark.parametrize("reached", [False, True])
async def test_a_reset_leaves_the_egress_answer_until_the_next_self_test(reached: bool) -> None:
    """The rules are the host's: a reset repairs none of them, and an alert it cleared would come back."""
    backend, daemon, _ = _backend()
    resets = Resets(backend)
    if reached:
        daemon.reaches.add(BLOCKED[0])
    await backend.check()
    for last in (1, 2):
        resets.last = last
        assert backend._refusal() is None  # noqa: SLF001
        assert backend.egress_answer() is (not reached), "the reset changed the answer"
    daemon.reaches.discard(BLOCKED[0])
    await backend.check()
    assert backend.egress_answer() is True


@pytest.mark.parametrize("reset", [True, False])
async def test_no_command_starts_once_a_reset_has_begun(reset: bool) -> None:
    """The run had its turn before it. A reset that could not close the socket leaves its file there for good."""
    backend, daemon, _ = _backend()
    resets, checkouts = Resets(backend), list[str]()

    def checking_out(request: httpx.Request) -> None:
        if request.method == "PUT" and request.url.path.endswith("/archive"):
            checkouts.append(request.url.path)
            resets.on = reset

    daemon.broken = checking_out  # type: ignore[assignment]
    end = await _run(backend, _request())
    assert checkouts, "the reset came at no checkout"
    if not reset:
        assert isinstance(end, Exited), "control: nothing else ends it"
        return
    assert isinstance(end, NoVerdict) and end.reason == "backend_down" and "before the run's command" in end.detail, end
    assert not backend.paused


@pytest.mark.parametrize(("code", "reason"), [(0, None), (4, None), (137, "backend_down"), (255, "backend_down")])
async def test_a_run_that_ends_while_a_reset_waits_for_it_keeps_its_verdict(code: int, reason: str | None) -> None:
    """The reset stops nothing before the runs going on have ended and been swept. A code the daemon gives a container
    it stops is no such end."""
    backend, daemon, _ = _backend(Daemon(Clock().now, runner_ends=None))
    resets, request, waiting = Resets(backend), _request(), _request("acme/other")
    await backend.start(request)
    await _until(backend, request, Running)
    resets.on = True
    await backend.start(waiting)
    daemon.finish(code)
    end = await _until(backend, request)
    assert (end.reason if isinstance(end, NoVerdict) else None) == reason, end
    assert reason or (isinstance(end, Exited) and end.exit_code == code and daemon.containers == {})
    for _ in range(100):
        await asyncio.sleep(0.001)
    assert isinstance(await _step(backend, waiting), Queued), "a run was started during a reset"


async def test_a_run_whose_output_a_reset_took_is_the_daemon_s_failure() -> None:
    backend, daemon, _ = _backend()
    resets = Resets(backend)

    def gone(request: httpx.Request) -> httpx.Response | None:
        if request.url.path.endswith("/logs") and daemon.of_role(payloads.RUNNER_ROLE):
            resets.last = 1
            return httpx.Response(404, json={"message": "No such container"})
        return None

    daemon.broken = gone
    end = await _run(backend, _request())
    assert isinstance(end, NoVerdict) and end.reason == "backend_down" and "reset" in end.detail, end


async def test_a_command_the_reset_killed_did_not_fail() -> None:
    backend, daemon, _ = _backend(Daemon(Clock().now, runner_ends=None))
    resets, request = Resets(backend), _request()
    await backend.start(request)
    await _until(backend, request, Running)
    resets.on = True
    daemon.finish(137)
    end = await _until(backend, request)
    assert isinstance(end, NoVerdict) and end.reason == "backend_down" and "reset" in end.detail, end


@pytest.mark.parametrize("adopted", [False, True])
async def test_a_reset_from_before_a_run_explains_nothing_of_it(adopted: bool) -> None:
    daemon, clock, request = await _interrupted()
    runs = {request.run_id} if adopted else set()
    backend = await _restarted(daemon, clock, runs)
    Resets(backend).last = 7
    if not adopted:
        daemon.containers.clear()
        request = _request()
        await backend.start(request)
    await _until(backend, request, Running)
    daemon.containers.clear()
    end = await _until(backend, request)
    assert isinstance(end, NoVerdict) and end.reason == "runner_lost", end


async def test_a_reset_from_before_this_process_clears_nothing_it_found() -> None:
    daemon, clock, request = await _interrupted()
    api = daemon.api()
    api.last_reset = lambda: 7  # type: ignore[method-assign]
    backend = LocalRunnerBackend(
        PATHS, api, Fetched(), settings=Store(), runs=Runs({request.run_id}), now=clock.now, sleep=clock.sleep
    )
    daemon.volumes["x"] = {"Name": "x"}
    daemon.stuck.add("x")
    daemon.finish(0)
    end = await _until(backend, request)
    assert isinstance(end, NoVerdict) and end.reason == "sweep_failed"
    assert isinstance(await backend.start(_request()), NoVerdict), "an old reset cleared the unclean sweep"


async def test_a_cancel_during_the_cleanup_does_not_end_the_run_before_it() -> None:
    backend, daemon, _ = _backend()
    request = _request()
    ends: list[Observation | None] = []
    real = backend._sweep  # noqa: SLF001

    async def sweep(*args: Any, **over: Any) -> str:
        if daemon.of_role(payloads.RUNNER_ROLE):
            await backend.cancel(request, RunHandle(request.run_id))
            ends.append(backend._known[request.run_id].end)  # noqa: SLF001
        return await real(*args, **over)

    backend._sweep = sweep  # type: ignore[method-assign]  # noqa: SLF001
    assert isinstance(await _run(backend, request), Exited) and ends == [None]


@pytest.mark.parametrize("cut", ["/containers/json", "/volumes"])
async def test_a_run_a_reset_came_upon_at_its_turn_keeps_it(cut: str) -> None:
    backend, daemon, _ = _backend()
    resets = Resets(backend)

    def stopping(request: httpx.Request) -> httpx.Response | None:
        if request.url.path.endswith(cut):
            daemon.broken, resets.last = None, 1
            return httpx.Response(500, json={"message": "stopping"})
        return None

    daemon.broken = stopping
    assert isinstance(await _run(backend, _request()), Exited)


async def test_a_run_a_reset_took_is_the_daemon_s_failure() -> None:
    backend, daemon, _ = _backend(Daemon(Clock().now, runner_ends=None))
    resets, request = Resets(backend), _request()
    await backend.start(request)
    await _until(backend, request, Running)
    resets.on = True
    for _ in range(50):
        await asyncio.sleep(0.001)
    daemon.containers.clear()
    resets.on = False
    end = await _until(backend, request)
    assert isinstance(end, NoVerdict) and end.reason == "backend_down" and "reset" in end.detail


@pytest.mark.parametrize("how", ["reset", "an hour"])
async def test_a_listing_over_its_limit_stops_runs_and_is_not_read_again_until_a_reset(
    how: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    backend, daemon, clock = _backend()
    resets = Resets(backend)
    big = httpx.Response(200, content=b"[" + b" " * (9 * 1024 * 1024) + b"]")
    daemon.broken = lambda r: big if r.url.path.endswith("/containers/json") else None
    await backend.check()
    assert backend.probe_answer() is False
    asked = len(daemon.requests)
    for _ in range(5):
        clock.at += timedelta(minutes=10)
        await backend.check()
    listed = [r for r in daemon.requests[asked:] if r == ("GET", "/containers/json")]
    assert listed == [], "each check reads the whole of it again"
    daemon.broken = None
    if how == "reset":
        resets.last = 1
    else:
        monkeypatch.setattr("embry0.workflows.verification_runs.local_runner.docker_api._OVER_SECONDS", 0.0)
    await backend.check()
    assert backend.probe_answer() is True


async def test_a_container_that_is_gone_is_lost_without_a_reset() -> None:
    backend, daemon, _ = _backend(Daemon(Clock().now, runner_ends=None))
    Resets(backend)
    daemon.leaves = lambda d: d.containers.clear()
    end = await _run(backend, _request())
    assert isinstance(end, NoVerdict) and end.reason == "runner_lost"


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
    assert after == {"image": "backend_down", "probe_image": "backend_down"}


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


async def test_a_run_whose_container_was_seen_is_not_started_again_after_a_restart() -> None:
    class Rows(Runs):
        async def get(self, run_id: str) -> dict[str, Any] | None:
            return {"status": "dispatched", "external_id": "c1"}

    backend, daemon, _ = _backend(runs=Rows())
    end = await _until(backend, _request())
    assert isinstance(end, NoVerdict) and end.reason == "runner_lost", "the command ran twice"


@pytest.mark.parametrize("status", ["queued", "dispatched", "stopping", "running"])
async def test_a_run_that_only_waited_takes_its_turn_again_after_a_restart(status: str) -> None:
    class Rows(Runs):
        async def get(self, run_id: str) -> dict[str, Any] | None:
            return {"status": status, "external_id": None}

    backend, daemon, _ = _backend(runs=Rows())
    request = _request()
    end = await _until(backend, request)
    waited = status in ("queued", "dispatched")
    assert isinstance(end, Exited if waited else NoVerdict), end
    assert len(daemon.of_role(payloads.RUNNER_ROLE)) == int(waited)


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


@pytest.mark.parametrize("ended", ["before the restart", "after it"])
async def test_no_run_starts_beside_one_a_restart_left_once_another_ended(ended: str) -> None:
    """The other left things nobody could sweep, whichever process saw it end."""
    clock, settings = Clock(), Store(local_max_concurrent=2)
    backend, daemon, _ = _backend(Daemon(clock.now, runner_ends=None), settings=settings)
    stays, ends, third = _request(), _request(), _request()
    for request in (stays, ends):
        await backend.start(request)
        await _until(backend, request, Running)
    if ended == "before the restart":
        daemon.finish(1)
        assert await _until(backend, ends) == Exited(1)
    tasks = [run.task for run in backend._known.values() if run.task is not None]  # noqa: SLF001
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
    live = {stays.run_id} | ({ends.run_id} if ended == "after it" else set())
    backend, _, _ = _backend(daemon, settings=settings, runs=Runs(live))
    if ended == "after it":
        daemon.finish(1)
        assert await _until(backend, ends) == Exited(1)
    daemon.volumes["left"] = {"Name": "left", "Driver": "local", "Options": None, "Labels": None}
    assert isinstance(await _step(backend, stays), Running)
    await backend.start(third)
    for _ in range(300):
        await asyncio.sleep(0.001)
    assert isinstance(await _step(backend, third), Queued) and "left" in daemon.volumes, "started beside what was left"
    state = next(c for c in daemon.containers.values() if c["State"]["Running"])["State"]
    state.update(Status="exited", Running=False, ExitCode=0, FinishedAt=state["StartedAt"])
    assert isinstance(await _until(backend, stays), Exited)
    await _until(backend, third, Running)
    assert "left" not in daemon.volumes
    fourth = _request()
    await backend.start(fourth)
    assert isinstance(await _until(backend, fourth, Running), Running), "after a clean sweep two run at once again"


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


async def test_a_cache_dated_ahead_is_replaced() -> None:
    backend, daemon, clock = _backend()
    await _run(backend, _request())
    first = daemon.volumes[CACHE]
    first["Labels"][payloads.CACHE_SINCE_LABEL] = "2999-01-01T00:00:00Z"
    await _run(backend, _request())
    assert daemon.volumes[CACHE] is not first


async def test_dropping_a_cache_does_not_wait_for_a_sweep(monkeypatch: pytest.MonkeyPatch) -> None:
    backend, _, _ = _backend()
    monkeypatch.setattr("embry0.workflows.verification_runs.local_runner.backend._DROP_SECONDS", 0.05)
    async with backend._lock:  # noqa: SLF001 - as a sweep holds it
        with pytest.raises(DockerError, match="try again"):
            await asyncio.wait_for(backend.drop_cache("acme/backend"), 5)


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


async def test_a_fetch_goes_to_the_forge_its_token_is_for(tmp_path: Path) -> None:
    """The mirror was cloned from one forge; the repository's registration then moved to another of the same name."""
    source, sha = _origin(tmp_path)
    fetcher = _fetcher(tmp_path)
    assert await fetcher.bundle(_head(sha), tmp_path / "a") is None
    source.parent.parent.rename(tmp_path / "forge2")
    fetcher.gitlab_url = f"file://{tmp_path}/forge2"
    assert await fetcher.bundle(_head(sha), tmp_path / "b") is None, "the fetch went to the mirror's old origin"


async def test_a_mirror_no_run_reads_is_removed(tmp_path: Path) -> None:
    _, sha = _origin(tmp_path)
    fetcher = _fetcher(tmp_path)
    assert await fetcher.bundle(_head(sha), tmp_path / "a") is None
    backend, _, clock = _backend(fetcher=fetcher, settings=Store(cache_max_age_days=2))
    clock.at = datetime.now(UTC) + timedelta(days=1)
    await backend.check()
    assert await fetcher.mirror.held() == ["acme/backend"]
    clock.at += timedelta(days=2)
    await backend.check()
    assert await fetcher.mirror.held() == []


async def test_a_mirror_that_cannot_be_read_keeps_none_of_the_others(tmp_path: Path) -> None:
    _, sha = _origin(tmp_path)
    fetcher = _fetcher(tmp_path)
    assert await fetcher.bundle(_head(sha), tmp_path / "a") is None
    real, held = fetcher.mirror.fetched_at, fetcher.mirror.held

    async def with_a_bad_one() -> list[str]:
        return ["acme/a-bad-one", *await held()]

    async def fetched_at(repo: str) -> datetime | None:
        if repo == "acme/a-bad-one":
            raise PermissionError(13, "denied")
        return await real(repo)

    fetcher.mirror.held, fetcher.mirror.fetched_at = with_a_bad_one, fetched_at  # type: ignore[method-assign]
    assert await fetcher.prune(datetime.now(UTC) + timedelta(days=1)) == ["acme/backend"]


async def test_a_mirror_a_fetch_is_using_is_not_removed_under_it(tmp_path: Path) -> None:
    _, sha = _origin(tmp_path)
    fetcher = _fetcher(tmp_path)
    assert await fetcher.bundle(_head(sha), tmp_path / "a") is None
    async with fetcher._locks["acme/backend"]:  # noqa: SLF001 - as a fetch holds it
        pruning = asyncio.create_task(fetcher.prune(datetime.now(UTC) + timedelta(days=1)))
        await asyncio.wait([pruning], timeout=0.5)
        assert await fetcher.mirror.held() == ["acme/backend"], "the mirror went while a fetch read it"
    assert await pruning == ["acme/backend"]


async def test_only_the_runner_s_own_mirrors_are_removed(tmp_path: Path) -> None:
    _, sha = _origin(tmp_path)
    fetcher = _fetcher(tmp_path)
    assert await fetcher.bundle(_head(sha), tmp_path / "a") is None
    _git(fetcher.mirror.path("acme/backend"), "config", "--unset", MIRROR_MARKER)
    assert await fetcher.prune(datetime.now(UTC) + timedelta(days=1)) == []


async def test_a_slow_fetch_does_not_hold_the_daemon(tmp_path: Path) -> None:
    release = asyncio.Event()

    class Slow(Fetched):
        async def bundle(self, request: RunRequest, out: Path) -> NoVerdict | None:
            if request.repo == "acme/slow":
                await release.wait()
            return await super().bundle(request, out)

    backend, daemon, _ = _backend(fetcher=Slow())
    slow = _request("acme/slow")
    await backend.start(slow)
    for _ in range(50):
        await asyncio.sleep(0.001)
    assert daemon.requests == [] and not backend._lock.locked()  # noqa: SLF001
    assert isinstance(await _run(backend, _request("acme/quick")), Exited), "a slow fetch holds up another repository"
    release.set()
    assert isinstance(await _until(backend, slow), Exited)


async def test_a_run_cancelled_during_its_fetch_never_queues() -> None:
    release = asyncio.Event()

    class Slow(Fetched):
        async def bundle(self, request: RunRequest, out: Path) -> NoVerdict | None:
            await release.wait()
            return await super().bundle(request, out)

    backend, daemon, _ = _backend(fetcher=Slow())
    request = _request()
    await backend.start(request)
    await asyncio.sleep(0.01)
    assert await backend.cancel(request, RunHandle(request.run_id)) is True
    assert isinstance(await _step(backend, request), Cancelled)
    release.set()
    task = backend._known[request.run_id].task  # noqa: SLF001
    assert task is not None
    await asyncio.wait_for(task, 5)
    assert daemon.created == [] and not backend._waiting  # noqa: SLF001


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
    assert backend.paths.work_root == "/srv/work" and backend.recognised == Path("/data/v/verify-daemon")
    assert backend.kept is not None and backend.kept.root == Path("/data/v/probe-image")
