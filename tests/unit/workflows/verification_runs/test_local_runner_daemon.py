"""The verify daemon's checks, its sweep and a container's state (spec 2026-12-10, 8.1, 8.3 and 8.5), on a fake daemon."""

from __future__ import annotations

import asyncio
import gzip
import tracemalloc
from collections.abc import AsyncIterator
from datetime import timedelta
from typing import Any

import httpx
import pytest

from embry0.workflows.verification_runs.local_runner import docker_api, payloads
from embry0.workflows.verification_runs.local_runner.containers import NeverRan, exit_of, moment
from embry0.workflows.verification_runs.local_runner.docker_api import DockerApi, DockerError, LogTail
from embry0.workflows.verification_runs.local_runner.health import (
    SelfTest,
    address_problem,
    daemon_problems,
    identity_problems,
    self_test,
    socket_of,
)
from embry0.workflows.verification_runs.local_runner.sweep import Sweeper, Swept, image_plan
from tests.unit.workflows.verification_runs.docker_daemon import (
    IMAGE,
    PROBE,
    PULLED,
    ZERO,
    Daemon,
    frames,
    info,
    over_the_wire,
)
from tests.unit.workflows.verification_runs.local_runner_clock import Clock

PATHS = payloads.Paths(socket="/run/embry0-verify/docker.sock", work_root="/var/lib/embry0-verify/work")
START, END = "2026-12-28T10:00:00.123456789Z", "2026-12-28T10:01:00Z"
BLOCKED = ("192.0.2.10:22", "[2001:db8::1]:443")
OPEN = "registry-1.docker.io:443"


# ---- a container's state ---------------------------------------------------------------------------------------


def _state(**over: Any) -> dict[str, Any]:
    state = {"Status": "exited", "Running": False, "ExitCode": 0, "StartedAt": START, "FinishedAt": END}
    return {"State": {**state, **over}}


def test_an_exit_is_the_code_of_a_container_that_ran_and_ended() -> None:
    ended = exit_of(_state(ExitCode=3))
    assert ended is not None and ended.code == 3 and 59 < ended.lasted.total_seconds() < 60


@pytest.mark.parametrize(
    "container",
    [
        _state(Status="created", StartedAt=ZERO, FinishedAt=ZERO),
        _state(Status="dead"),
        _state(StartedAt=ZERO),
        _state(FinishedAt=ZERO),
        _state(Running=True),
        _state(Status=None),
        _state(ExitCode=None),
        _state(ExitCode=False),
        _state(ExitCode=-1),
        {},
    ],
)
def test_a_state_with_no_exit_in_it_never_reads_as_exit_code_0(container: dict[str, Any]) -> None:
    """Docker answers ExitCode 0 for a container that was only created: that is no pass."""
    with pytest.raises(NeverRan):
        exit_of(container)


@pytest.mark.parametrize("status", ["running", "paused", "restarting", "removing"])
def test_a_container_that_is_alive_has_not_ended_whatever_its_exit_code(status: str) -> None:
    assert exit_of(_state(Status=status, Running=True)) is None


def test_moments() -> None:
    assert moment(ZERO) is None and moment("") is None and moment(None) is None and moment("yesterday") is None
    assert moment("2026-12-28T12:00:00.1+02:00") == moment("2026-12-28T10:00:00.100000Z")


# ---- the API's client ------------------------------------------------------------------------------------------


@pytest.mark.parametrize("size", [1, 3, 8, 1000])
def test_a_log_s_tail_is_read_from_its_frames_however_they_are_cut(size: int) -> None:
    raw = frames(b"first\n") + frames(b"", 2) + frames(b"second\n", 2) + frames(b"third\n")
    tail = LogTail(13)
    for at in range(0, len(raw), size):
        tail.feed(raw[at : at + size])
        assert len(tail._kept) <= 13  # noqa: SLF001
    assert tail.end() == b"second\nthird\n"


async def test_an_answer_that_is_no_listing_is_never_an_empty_one() -> None:
    """A sweep would read it as a clean daemon."""

    def answer(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"message": "?"})

    api = DockerApi("/x", http=httpx.AsyncClient(transport=over_the_wire(answer), base_url="http://d"))
    for read in (api.containers, api.images, api.networks, api.volumes, api.plugins, api.build_cache):
        with pytest.raises(DockerError):
            await read()


async def test_a_log_the_daemon_could_not_read_to_its_end_is_no_log() -> None:
    raw = frames(b"ok\n") + frames(b"error from daemon in stream: no such file", 3)
    api = DockerApi("/x", http=_http(lambda _r: httpx.Response(200, content=raw)))
    with pytest.raises(DockerError, match="to its end"):
        await api.log_tail("c", limit=100)


def _http(answer: Any) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=over_the_wire(answer), base_url="http://d")


async def _dripping(chunk: bytes, wait: float) -> AsyncIterator[bytes]:
    while True:
        yield chunk
        await asyncio.sleep(wait)


async def test_every_answer_has_a_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(docker_api, "_LOG_BYTES", 1024 * 1024)
    http = _http(lambda _r: httpx.Response(200, content=_dripping(bytes(65536), 0)))
    api = DockerApi("/x", http=http)
    for read in (api.info(), api.containers(), api.log_tail("c", limit=10)):
        with pytest.raises(docker_api.AnswerTooLarge):
            await asyncio.wait_for(read, 20)
    refused = DockerApi("/x", http=_http(lambda _r: httpx.Response(500, content=_dripping(b" " * 65536, 0))))
    with pytest.raises(DockerError):
        await asyncio.wait_for(refused.info(), 20)
    assert len(await api.archive("c", "/out", limit=100_000) or b"") == 100_000


@pytest.mark.parametrize("encoding", ["gzip", "gzip, gzip", "identity, gzip"])
async def test_an_encoded_answer_is_refused_before_it_unfolds(encoding: str) -> None:
    """A few KB of a listing can unfold to any size: what is counted against the limit is not what is held."""
    asked: list[str] = []
    body = b"[" + b" " * (64 * 1024 * 1024) + b"]"
    for _ in range(encoding.count("gzip")):
        body = gzip.compress(body)

    def answer(request: httpx.Request) -> httpx.Response:
        asked.append(request.headers["accept-encoding"])
        return httpx.Response(200, headers={"content-encoding": encoding}, stream=httpx.ByteStream(body))

    api = DockerApi("/x", http=_http(answer))
    tracemalloc.start()
    try:
        for read in (api.containers(), api.log_tail("c", limit=10), api.archive("c", "/out", limit=10)):
            with pytest.raises(DockerError, match="is encoded"):
                await read
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert peak < 8 * 1024 * 1024, f"{len(body)} bytes became {peak}"
    assert set(asked) == {"identity"}, "the daemon was offered an encoding"


async def test_every_answer_has_a_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    """A byte now and then keeps a read's own timeout from ever passing."""
    http = _http(lambda _r: httpx.Response(200, content=_dripping(b"", 0.01)))
    api = DockerApi("/x", http=http)
    real = api._exchange  # noqa: SLF001

    async def soon(*args: Any, **over: Any) -> bool:
        return await real(*args, **{**over, "seconds": 0.05})

    monkeypatch.setattr(api, "_exchange", soon)
    for read in (api.info(), api.log_tail("c", limit=10), api.archive("c", "/out", limit=10)):
        with pytest.raises(DockerError, match="did not end its answer"):
            await asyncio.wait_for(read, 5)


async def test_a_listing_nested_past_reading_is_refused() -> None:
    api = DockerApi("/x", http=_http(lambda _r: httpx.Response(200, text="[" * 200_000)))
    with pytest.raises(DockerError, match="not JSON"):
        await api.containers()


async def test_an_archive_goes_as_a_tar_and_one_the_daemon_cannot_extract_is_refused() -> None:
    daemon = Daemon(Clock().now)

    async def body(data: bytes) -> AsyncIterator[bytes]:
        yield data

    await daemon.api().put_archive("c", "/cache", body(payloads.cache_archive()))
    with pytest.raises(DockerError, match="processing tar"):
        await daemon.api().put_archive("c", "/cache", body(b"not a tar" * 100))


# ---- which daemon ----------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("host", "sandboxes", "words"),
    [
        ("", "", "not set"),
        ("tcp://verify:2375", "", "unix socket"),
        ("/run/embry0-verify/docker.sock", "", "unix socket"),
        ("unix:///run/embry0/docker.sock", "unix:///run/embry0/docker.sock/", "its own"),
        ("unix:///var/run/docker.sock", "tcp://dind:2376", "its own"),
        ("unix:///run/embry0-verify/docker.sock", "tcp://dind:2376", ""),
    ],
)
def test_the_address_of_a_verify_daemon(host: str, sandboxes: str, words: str) -> None:
    problem = address_problem(host, sandboxes)
    assert (words in problem) if words else problem == ""
    assert socket_of("unix:///run/v/docker.sock") == "/run/v/docker.sock"


@pytest.mark.parametrize(
    ("over", "words"),
    [
        ({"Labels": []}, "was not provisioned"),
        ({"Labels": None}, "was not provisioned"),
        ({"SecurityOptions": ["name=seccomp,profile=builtin"]}, "not rootless"),
        ({"CgroupVersion": "1"}, "cgroup v2"),
        ({"MemoryLimit": False}, "memory limits"),
        ({"CpuCfsQuota": False}, "CPU limits"),
        ({"PidsLimit": None}, "process limits"),
        ({"DriverStatus": [["driver-type", "io.containerd.snapshotter.v1"]]}, "containerd"),
    ],
)
def test_a_daemon_that_is_not_the_verify_daemon(over: dict[str, Any], words: str) -> None:
    assert identity_problems(info()) == []
    problems = identity_problems(info(**over))
    assert len(problems) == 1 and words in problems[0], problems


@pytest.mark.parametrize("role", ["proxy", "sandbox"])
async def test_a_daemon_embry0_runs_sandboxes_or_proxies_on_is_refused(role: str) -> None:
    daemon = Daemon(Clock().now)
    assert await daemon_problems(daemon.api(), await daemon.api().info()) == []
    daemon._create(  # noqa: SLF001
        httpx.Request("POST", "http://d"),
        b'{"Image": "i", "Entrypoint": [], "Labels": {"embry0.role": "%s"}}' % role.encode(),
    )
    assert role in (await daemon_problems(daemon.api(), await daemon.api().info()))[0]
    assert role in (await daemon_problems(daemon.api(), await daemon.api().info(), known="another"))[0]
    assert await daemon_problems(daemon.api(), await daemon.api().info(), known="daemon-1") == []


# ---- the egress self-test --------------------------------------------------------------------------------------


async def _test(daemon: Daemon, blocked: tuple[str, ...] = BLOCKED) -> SelfTest:
    clock = Clock()
    return await self_test(daemon.api(), IMAGE, blocked, OPEN, now=clock.now, sleep=clock.sleep)


async def test_the_self_test_passes_only_on_both_networks() -> None:
    daemon = Daemon(Clock().now)
    assert (await _test(daemon)).ok
    probes = daemon.of_role(payloads.HELPER_ROLE)
    assert [p["HostConfig"]["NetworkMode"] for p in probes] == ["bridge", "host"]
    assert probes[0]["Entrypoint"][4:] == ["registry-1.docker.io", "443", "192.0.2.10", "22", "2001:db8::1", "443"]
    assert daemon.containers == {}


async def test_a_blocked_target_that_answers_fails_it() -> None:
    daemon = Daemon(Clock().now, reaches={OPEN, "192.0.2.10:22"})
    found = await _test(daemon)
    assert not found.ok and found.reached and "reached 192.0.2.10:22" in found.detail


async def test_one_reached_from_the_runner_s_network_alone_fails_it() -> None:
    """A daemon with a detached network namespace gives a runner on ``host`` the real host's network."""

    def helper(payload: dict[str, Any]) -> tuple[int, str] | None:
        if payload["HostConfig"]["NetworkMode"] == "host":
            return 0, "embry0-probe 0 open\nembry0-probe 1 open\nembry0-probe 2 closed\nembry0-probed 3\n"
        return None

    found = await _test(Daemon(Clock().now, helper=helper))
    assert not found.ok and "host network reached" in found.detail


@pytest.mark.parametrize(
    ("blocked", "words"),
    [((), "would test nothing"), (("nas.example:22",), "names no address")],
)
async def test_a_self_test_of_nothing_fails(blocked: tuple[str, ...], words: str) -> None:
    daemon = Daemon(Clock().now)
    found = await _test(daemon, blocked)
    assert not found.ok and words in found.detail and daemon.created == []


async def test_a_daemon_with_no_way_out_fails_it() -> None:
    """Everything blocked is no proof the rules block the right things: the open target is the positive control."""
    found = await _test(Daemon(Clock().now, reaches=set()))
    assert not found.ok and not found.reached and "cannot reach" in found.detail


@pytest.mark.parametrize(
    "answer",
    [
        (0, ""),
        (1, "embry0-probe 0 open\nembry0-probe 1 closed\nembry0-probe 2 closed\nembry0-probed 3\n"),
        (0, "embry0-probe 0 open\nembry0-probe 1 closed\nembry0-probe 2 closed\n"),
        (0, "embry0-probe 0 open\nembry0-probe 1 closed\nembry0-probed 3\n"),
        (0, "embry0-probe 0 open\nembry0-probe 1 closed\nembry0-probe 1 closed\nembry0-probed 3\n"),
        (127, "bash: timeout: command not found\n"),
    ],
)
async def test_a_self_test_that_did_not_run_to_its_end_fails(answer: tuple[int, str]) -> None:
    found = await _test(Daemon(Clock().now, helper=lambda _payload: answer))
    assert not found.ok and not found.reached and "did not run to its end" in found.detail, found


async def test_an_open_target_that_refuses_once_is_tried_again() -> None:
    answers = [(0, "embry0-probe 0 closed\nembry0-probe 1 closed\nembry0-probe 2 closed\nembry0-probed 3\n")]
    clock = Clock()
    begun = clock.at
    daemon = Daemon(clock.now, helper=lambda _payload: answers.pop() if answers else None)
    found = await self_test(daemon.api(), IMAGE, BLOCKED, OPEN, now=clock.now, sleep=clock.sleep)
    assert found.ok, "one refusal of someone else's service stops every run"
    assert clock.at - begun >= timedelta(seconds=3), "asked again at once, of a service that had no time to recover"


# ---- the sweep -------------------------------------------------------------------------------------------------


async def _sweep(daemon: Daemon, *, before: frozenset[str] | None = None, keep: str = IMAGE) -> Swept:
    clock = Clock()
    return await Sweeper(daemon.api(), PATHS, clock.now, clock.sleep).sweep(
        image=IMAGE, keep=frozenset({keep}), before=before
    )


def _dirty(daemon: Daemon) -> None:
    daemon._create(httpx.Request("POST", "http://d"), b'{"Image": "i", "Entrypoint": [], "Labels": {}}')  # noqa: SLF001
    daemon.networks.append({"Id": "net-x", "Name": "tests_default"})
    daemon.volumes["anonymous"] = {"Name": "anonymous", "Driver": "local", "Options": None, "Labels": None}
    daemon.build_cache.append({"ID": "x"})
    daemon.info["Swarm"] = {"LocalNodeState": "active"}
    daemon.work.add("/var/lib/embry0-verify/work/vr_x")
    daemon.images.append({"Id": "sha256:built", "RepoTags": ["app:test"], "RepoDigests": []})
    daemon.images.append({"Id": "sha256:layer", "RepoTags": ["<none>:<none>"], "RepoDigests": ["<none>@<none>"]})


CACHE = payloads.cache_volume("acme/backend")


async def test_a_sweep_removes_all_a_run_left_and_keeps_images_and_caches() -> None:
    daemon = Daemon(Clock().now)
    labels = {payloads.ROLE_LABEL: payloads.CACHE_ROLE}
    daemon.volumes[CACHE] = {"Name": CACHE, "Driver": "local", "Options": None, "Labels": labels}
    _dirty(daemon)
    assert (await _sweep(daemon)).left == ()
    assert daemon.containers == {} and daemon.build_cache == [] and daemon.work == set()
    assert [n["Name"] for n in daemon.networks] == ["bridge", "host", "none"] and list(daemon.volumes) == [CACHE]
    assert [i["Id"] for i in daemon.images] == [IMAGE, PROBE, PULLED]
    assert daemon.info["Swarm"]["LocalNodeState"] == "inactive"


async def test_a_sweep_is_clean_by_what_it_lists_after_not_by_what_the_deletions_answered() -> None:
    daemon = Daemon(Clock().now)
    _dirty(daemon)
    container = next(iter(daemon.containers))
    daemon.stuck |= {container, "work"}
    left = (await _sweep(daemon)).left
    assert left == (f"container {container[:12]}",), left
    daemon.stuck.discard(container)
    assert (await _sweep(daemon)).left == ("1 work directories",)


async def test_a_sweep_waits_for_removals_still_going_on() -> None:
    daemon = Daemon(Clock().now)
    _dirty(daemon)
    container = next(iter(daemon.containers))
    daemon.removing[container] = 4
    daemon.images.append({"Id": "sha256:child", "RepoTags": ["app:2"], "RepoDigests": [], "ParentId": "sha256:built"})
    clock = Clock()
    begun = clock.at
    sweeper = Sweeper(daemon.api(), PATHS, clock.now, clock.sleep)
    assert (await sweeper.sweep(image=IMAGE, keep=frozenset({IMAGE}))).clean
    assert 10 <= (clock.at - begun).total_seconds() <= 40


@pytest.mark.parametrize(("path", "words"), [("/build/prune", "build cache"), ("/swarm/leave", "swarm mode")])
async def test_a_build_cache_or_a_swarm_that_stays_is_not_clean(path: str, words: str) -> None:
    daemon = Daemon(Clock().now)
    _dirty(daemon)
    daemon.broken = lambda r: httpx.Response(500, json={"message": "no"}) if r.url.path.endswith(path) else None
    left = (await _sweep(daemon)).left
    assert len(left) == 1 and words in left[0], left


async def test_a_daemon_that_goes_away_ends_the_sweep() -> None:
    daemon = Daemon(Clock().now)
    _dirty(daemon)

    def gone(request: httpx.Request) -> httpx.Response | None:
        if request.method == "DELETE":
            raise httpx.ConnectError("no socket")
        return None

    daemon.broken = gone
    with pytest.raises(DockerError):
        await _sweep(daemon)


async def test_a_plugin_is_removed_and_the_sweep_is_not_clean() -> None:
    daemon = Daemon(Clock().now, plugins=[{"Id": "p1", "Name": "evil:latest"}])
    left = (await _sweep(daemon)).left
    assert daemon.plugins == [] and len(left) == 1 and "evil:latest" in left[0]
    assert (await _sweep(daemon)).clean


@pytest.mark.parametrize(
    "volume",
    [
        {"Name": CACHE, "Driver": "local", "Options": {"type": "none", "o": "bind", "device": "/"}},
        {"Name": CACHE, "Driver": "other", "Options": None},
        {"Name": CACHE + "0", "Driver": "local", "Options": None},
        {"Name": CACHE, "Driver": "local", "Options": None, "Labels": {}},
    ],
)
async def test_a_volume_dressed_as_a_cache_goes(volume: dict[str, Any]) -> None:
    daemon = Daemon(Clock().now)
    daemon.volumes[volume["Name"]] = {"Labels": {payloads.ROLE_LABEL: payloads.CACHE_ROLE}, **volume}
    assert (await _sweep(daemon)).clean and daemon.volumes == {}


@pytest.mark.parametrize("said", [(1, "embry0-left 0\n"), (0, ""), (0, "embry0-left 0\nembry0-left 0\n")])
async def test_a_cleaning_that_did_not_say_it_is_done_is_not_clean(said: tuple[int, str]) -> None:
    assert not (await _sweep(Daemon(Clock().now, helper=lambda _payload: said))).clean


@pytest.mark.parametrize("ever", [True, False])
async def test_a_cleaning_container_that_was_not_removed_is_no_clean_sweep(ever: bool) -> None:
    """A later try that empties the directory says nothing of the container an earlier one left."""
    daemon, refused = Daemon(Clock().now), list[str]()

    def refuse(request: httpx.Request) -> httpx.Response | None:
        identity = request.url.path.rpartition("/")[2]
        if request.method != "DELETE" or (refused and (ever or identity != refused[0])):
            return None
        refused.append(identity)
        return httpx.Response(500, json={"message": "device or resource busy"})

    daemon.broken = refuse
    swept = await _sweep(daemon)
    assert refused and swept.clean is (daemon.containers == {}), "clean, with a container still there"
    assert swept.clean is ever, swept
    assert ever or swept.left == (f"container {refused[0][:12]}",)


@pytest.mark.parametrize("hangs", [False, True])
async def test_the_cleaning_ends_in_time_however_often_it_is_tried(hangs: bool) -> None:
    """The engine gives a run ten minutes past its timeout."""
    clock = Clock()
    daemon, tries = Daemon(clock.now), list[str]()

    def slow(_payload: dict[str, Any]) -> tuple[int, str]:
        clock.at += timedelta(seconds=200 if hangs else 299)
        return 0, "embry0-left 1\n"

    def start(request: httpx.Request) -> httpx.Response | None:
        if not request.url.path.endswith("/start"):
            return None
        tries.append(request.url.path.split("/")[-2])
        if not hangs or len(tries) == 1:
            return None
        daemon.containers[tries[-1]]["State"].update(Status="running", Running=True)
        return httpx.Response(204)

    daemon.helper, daemon.broken, begun = slow, start, clock.at
    sweeper = Sweeper(daemon.api(), PATHS, clock.now, clock.sleep)
    if hangs:
        with pytest.raises(DockerError, match="did not end"):
            await sweeper.sweep(image=IMAGE, keep=frozenset({IMAGE}))
    else:
        assert not (await sweeper.sweep(image=IMAGE, keep=frozenset({IMAGE}))).clean
    assert clock.at - begun <= timedelta(seconds=310) and len(tries) == 1 + hangs, "tried past its time"


async def test_a_sweep_with_no_image_to_empty_the_work_root_with_is_not_clean() -> None:
    daemon = Daemon(Clock().now)
    _dirty(daemon)
    clock = Clock()
    swept = await Sweeper(daemon.api(), PATHS, clock.now, clock.sleep).sweep(image="", keep=frozenset({IMAGE}))
    assert not swept.clean and "local_probe_image" in swept.left[0], swept
    assert daemon.containers == {} and daemon.build_cache == [], "what needs no image is still removed"


def _image(identity: str, tags: list[str], digests: list[str]) -> dict[str, Any]:
    return {"Id": identity, "RepoTags": tags, "RepoDigests": digests}


def test_an_image_planted_under_a_name_a_later_run_pulls_goes() -> None:
    images = [
        _image("built", ["postgres:16"], []),
        _image("pulled", ["evil.example/x:1", "postgres:17"], ["evil.example/x@sha256:1"]),
        _image("pushed", ["localhost:5000/x:1", "redis:7"], ["localhost:5000/x@sha256:2"]),
        _image("ip", ["127.0.0.1:5000/x:1"], ["127.0.0.1:5000/x@sha256:2"]),
        _image("v6", ["[::1]:5000/x:1"], ["[::1]:5000/x@sha256:2"]),
        _image("by-digest", [], ["postgres@sha256:3"]),
        _image("port", ["registry.example:5000/a/b:1"], ["registry.example:5000/a/b@sha256:4"]),
    ]
    plan = image_plan(images, keep=frozenset(), before=frozenset())
    assert plan.delete == ("built", "pushed", "ip", "v6") and plan.untag == ("postgres:17",), plan


def test_a_runner_image_stays_and_one_planted_beside_it_during_a_run_goes() -> None:
    images = [
        _image("configured", ["postgres:16"], []),
        _image("next", ["embry0-verify-runner:2"], []),
        _image("planted", ["embry0-verify-runner:3"], []),
    ]
    plan = image_plan(images, keep=frozenset({"configured"}), before=frozenset({"configured", "next"}))
    assert plan.delete == ("planted",) and plan.untag == ("postgres:16",) and plan.rename == ("configured",), plan


async def test_a_runner_image_a_run_renamed_keeps_its_id() -> None:
    """The daemon deletes an image with its last name: it is named again before the wrong name goes."""
    daemon = Daemon(Clock().now)
    daemon.images[0]["RepoTags"] = ["postgres:15"]
    assert (await _sweep(daemon)).clean
    assert daemon.images[0] == {"Id": IMAGE, "RepoTags": ["embry0-verify-runner:" + "a" * 12], "RepoDigests": []}
