"""Whether the daemon is the verify daemon, and whether what runs on it is kept from where it must not reach
(spec 2026-12-10, sections 8.1 and 8.3).

Two checks, each made before any run and every ten minutes:

- **identity**: the daemon says it is the one provisioned for this, rootless, on cgroup v2, able to hold a run to its
  limits, and it runs none of embry0's sandboxes or proxies. Nothing is created or removed on a daemon that fails it.
- **the egress self-test**: a throwaway container finds every blocked target unreachable and the open one reachable,
  on the daemon's default network and on the network a runner gets.

A check that could not be made, or measured nothing, fails.
"""

from __future__ import annotations

import ipaddress
import re
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Final

from embry0.workflows.verification_runs.local_runner import payloads
from embry0.workflows.verification_runs.local_runner.containers import NeverRan, run_helper
from embry0.workflows.verification_runs.local_runner.docker_api import DockerApi

#: The label ``provision-verify-daemon.sh`` gives the daemon itself (``labels`` in its daemon.json).
DAEMON_LABEL: Final = "embry0.daemon=verify"
#: The roles of the containers embry0 runs on its other daemons.
_OTHER_ROLES: Final = ("proxy", "sandbox")
_LIMITS: Final = {"MemoryLimit": "memory", "CpuCfsQuota": "CPU", "PidsLimit": "process"}
#: The networks the self-test runs on: the daemon's default one, and the one a runner gets.
SELF_TEST_NETWORKS: Final = ("bridge", "host")
_SELF_TEST_SECONDS: Final = 60.0
_RETRY_SECONDS: Final = 5.0
_ANSWER: Final = re.compile(r"^embry0-probe (\d+) (open|closed)$", re.MULTILINE)
_DONE: Final = re.compile(r"^embry0-probed (\d+)$", re.MULTILINE)


def socket_of(docker_host: str) -> str:
    """The socket's path in ``unix:///path``; "" for anything else, a TCP listener included."""
    path = docker_host.strip().removeprefix("unix://")
    return path.rstrip("/") if path.startswith("/") and docker_host.strip().startswith("unix://") else ""


def address_problem(docker_host: str, sandbox_docker_host: str) -> str:
    """Why ``VERIFY_RUNNER_DOCKER_HOST`` can name no verify daemon; "" when it may."""
    if not docker_host.strip():
        return "VERIFY_RUNNER_DOCKER_HOST is not set: this embry0 has no verify daemon"
    socket = socket_of(docker_host)
    if not socket:
        return "VERIFY_RUNNER_DOCKER_HOST must be the verify daemon's unix socket, unix:///path"
    if socket == socket_of(sandbox_docker_host) or socket in ("/var/run/docker.sock", "/run/docker.sock"):
        return "VERIFY_RUNNER_DOCKER_HOST names the sandboxes' daemon or the host's: the verify daemon is its own"
    return ""


def identity_problems(info: Mapping[str, Any]) -> list[str]:
    """Why the daemon ``info`` describes is not a verify daemon."""
    problems: list[str] = []
    if DAEMON_LABEL not in [str(label) for label in info.get("Labels") or []]:
        problems.append(f"the daemon does not carry the label {DAEMON_LABEL}: it was not provisioned as one")
    if not any("name=rootless" in str(option).split(",") for option in info.get("SecurityOptions") or []):
        problems.append("the daemon is not rootless")
    if str(info.get("CgroupVersion") or "") != "2":
        problems.append("the daemon is not on cgroup v2")
    problems += [
        f"the daemon cannot enforce {what} limits" for key, what in _LIMITS.items() if info.get(key) is not True
    ]
    # That store gives an image built here a RepoDigests entry like a pulled one's, and a sweep tells the two apart by
    # that entry alone: an image a run planted under a registry's name would stay.
    if any("containerd" in str(value) for row in info.get("DriverStatus") or [] for value in row):
        problems.append("the daemon keeps images in containerd's store: turn its containerd-snapshotter feature off")
    return problems


async def daemon_problems(api: DockerApi, info: Mapping[str, Any], *, known: str = "") -> list[str]:
    """Why the daemon, whose ``info`` this is, is not one embry0 may use. ``known`` is the id of a daemon that passed this before: what it runs
    under the labels of embry0's other containers since is a run's doing, for the sweep to remove."""
    problems = identity_problems(info)
    if known and info.get("ID") == known:
        return problems
    for role in _OTHER_ROLES:
        if await api.containers(labels=[f"{payloads.ROLE_LABEL}={role}"]):
            problems.append(f"the daemon runs embry0's {role} containers: the verify daemon is its own")
    return problems


@dataclass(frozen=True)
class SelfTest:
    ok: bool
    detail: str
    #: A container reached what it must not. Without it a test that is not ``ok`` says nothing about the rules: it did
    #: not end, had nothing to test, or found no way out at all.
    reached: bool = False


def _target(probe: str) -> tuple[str, str]:
    host, _, port = probe.rpartition(":")
    return host.removeprefix("[").removesuffix("]"), port


def _is_address(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return False
    return True


def read_answers(output: str, count: int) -> list[bool] | None:
    """Whether each of ``count`` targets answered, as the self-test's container wrote it; None unless it answered for
    each exactly once and said it was done."""
    answers = _ANSWER.findall(output)
    if [int(n) for n in _DONE.findall(output)] != [count] or sorted(int(n) for n, _ in answers) != list(range(count)):
        return None
    return [said == "open" for _, said in sorted(answers, key=lambda answer: int(answer[0]))]


async def self_test(
    api: DockerApi,
    image: str,
    blocked: Sequence[str],
    open_probe: str,
    *,
    now: Callable[[], datetime],
    sleep: Callable[[float], Awaitable[Any]],
) -> SelfTest:
    """The egress self-test (8.3) with ``image``, whose ``bash`` makes the connections."""
    if not blocked:
        return SelfTest(False, "local_egress_blocked_probes is empty: the self-test would test nothing")
    names = [probe for probe in blocked if not _is_address(_target(probe)[0])]
    if names:
        # A name that does not resolve is as unreachable as one that is blocked.
        return SelfTest(False, f"local_egress_blocked_probes names no address in {names[0]}: use addresses")
    targets = [_target(probe) for probe in (open_probe, *blocked)]
    for network in SELF_TEST_NETWORKS:
        answers: list[bool] | None = None
        for retry in range(2):  # the open target is someone else's service: one refusal is tried again
            if retry:
                await sleep(_RETRY_SECONDS)
            try:
                code, said = await run_helper(
                    api,
                    payloads.probe_payload(image, network, targets),
                    seconds=_SELF_TEST_SECONDS,
                    now=now,
                    sleep=sleep,
                )
            except NeverRan as exc:
                return SelfTest(False, f"the egress self-test did not run on the {network} network: {exc}")
            answers = read_answers(said, len(targets)) if code == 0 else None
            if answers is None or any(answers[1:]) or answers[0]:
                break
        if answers is None:
            return SelfTest(False, f"the egress self-test did not run to its end on the {network} network")
        reached = [probe for probe, answered in zip(blocked, answers[1:], strict=True) if answered]
        if reached:
            return SelfTest(False, f"a container on the {network} network reached {', '.join(reached)}", reached=True)
        if not answers[0]:
            return SelfTest(False, f"a container on the {network} network cannot reach {open_probe}")
    return SelfTest(True, f"{len(blocked)} blocked targets unreachable, {open_probe} reachable")
