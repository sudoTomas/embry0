"""The ``local_runner`` backend (spec 2026-12-10, section 8): verification runs on a dedicated rootless Docker daemon.

- :mod:`.backend`: the backend, its queue and a run from start to end;
- :mod:`.checkout`: the head, from the forge to a work tree on the daemon;
- :mod:`.payloads`: every container it creates, as data;
- :mod:`.health`: whether the daemon is the verify daemon, and its egress self-test;
- :mod:`.sweep`: taking what a run left off the daemon;
- :mod:`.probe_image`: embry0's copy of the image it checks and cleans the daemon with;
- :mod:`.containers` and :mod:`.docker_api`: a container's state, and the daemon's API.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from embry0.services.git_mirror import GitMirror
from embry0.workflows.verification_runs.local_runner.backend import LocalRunnerBackend
from embry0.workflows.verification_runs.local_runner.checkout import MIRROR_MARKER, Fetcher
from embry0.workflows.verification_runs.local_runner.docker_api import DockerApi
from embry0.workflows.verification_runs.local_runner.health import address_problem, socket_of
from embry0.workflows.verification_runs.local_runner.payloads import Paths
from embry0.workflows.verification_runs.local_runner.probe_image import KeptImage

__all__ = ["LocalRunnerBackend", "local_runner"]


def local_runner(
    config: Any, *, token_for: Callable[[str, str], Awaitable[str]], settings: Any, runs: Any
) -> LocalRunnerBackend:
    """The backend as production runs it, from the process's configuration. Always one, so a repository that names it
    on a deployment with no verify daemon is told so."""
    docker_host = str(config.verify_runner_docker_host or "")
    problem = address_problem(docker_host, str(config.docker_host or ""))
    socket = socket_of(docker_host)
    return LocalRunnerBackend(
        paths=Paths(socket=socket, work_root=str(config.verify_runner_work_path)),
        api=None if problem else DockerApi(socket),
        fetcher=Fetcher(
            GitMirror(Path(config.verification_data_path), marker=MIRROR_MARKER),
            token_for,
            gitlab_url=str(config.gitlab_url or ""),
        ),
        problem=problem,
        recognised=Path(config.verification_data_path) / "verify-daemon",
        kept=KeptImage(Path(config.verification_data_path) / "probe-image"),
        settings=settings,
        runs=runs,
    )
