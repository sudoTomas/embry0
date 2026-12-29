"""What the local runner asks the verify daemon to create (spec 2026-12-10, sections 8.2 to 8.4), as pure functions.

Nothing here reads the process's environment, the settings store or the credential registry: a payload is made of the
run's request and of the two paths the deployment gives, so a test can pin that no other value reaches a container.
"""

from __future__ import annotations

import hashlib
import io
import posixpath
import tarfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final

from embry0.storage.repo_renames import normalize_repo_slug
from embry0.workflows.verification_runs.backend import RunRequest

#: The label every container of the local runner carries, as every container embry0 makes does.
MANAGED: Final = "embry0.managed=true"
#: The runner container, which runs the command: the one a run is found by after a restart.
RUNNER_ROLE: Final = "verification_run"
#: embry0's own containers around it: the checkout, the work directory's cleaning, the egress self-test.
HELPER_ROLE: Final = "verification_helper"
CACHE_ROLE: Final = "verification_cache"
ROLE_LABEL: Final = "embry0.role"
RUN_LABEL: Final = "embry0.verification_run_id"
JOB_LABEL: Final = "embry0.job_id"
HEAD_LABEL: Final = "embry0.verification_head"
DIGEST_LABEL: Final = "embry0.verification_command_digest"
#: Which start of the daemon the runner container was made on.
INSTANCE_LABEL: Final = "embry0.verification_daemon_instance"
CACHE_SINCE_LABEL: Final = "embry0.verification_cache_since"

CACHE_PREFIX: Final = "embry0-verify-cache-"
CACHE_MOUNT: Final = "/cache"
#: The directories the cache volume holds, one per tool, each writable by whatever user the image runs as: a fresh
#: volume's own root belongs to root.
CACHE_DIRS: Final = ("m2", "npm", "pip", "poetry", "go", "gradle", "xdg")
CACHE_ENV: Final[Mapping[str, str]] = {
    "MAVEN_ARGS": f"-Dmaven.repo.local={CACHE_MOUNT}/m2",
    "npm_config_cache": f"{CACHE_MOUNT}/npm",
    "PIP_CACHE_DIR": f"{CACHE_MOUNT}/pip",
    "POETRY_CACHE_DIR": f"{CACHE_MOUNT}/poetry",
    "GOMODCACHE": f"{CACHE_MOUNT}/go/mod",
    "GOCACHE": f"{CACHE_MOUNT}/go/build",
    "GRADLE_USER_HOME": f"{CACHE_MOUNT}/gradle",
    "XDG_CACHE_HOME": f"{CACHE_MOUNT}/xdg",
}

#: What the runner container runs: the command, as a child of this script. The script is the container's process 1, so
#: a stop of the container (its daemon shutting down) is a signal the kernel drops for it, then a kill, and never
#: reaches a command that would answer a TERM with exit 0; and it is embry0's, so an image's own entry point, which
#: could exit 0 without running anything, is never what ran.
ENTRY: Final = 'bash -c "$1"\nexit "$?"\n'

#: Builds the run's work tree from the bundle, as the image's own user, with no network and no credential: $1 the run's
#: directory, $2 the head, $3 its branch. Its last line is what proves it ran: the commit the tree is on.
CHECKOUT: Final = """\
set -euo pipefail
cd "$1/w"
export HOME="$1/w" GIT_CONFIG_NOSYSTEM=1 GIT_TERMINAL_PROMPT=0 GIT_LFS_SKIP_SMUDGE=1
git init --quiet --bare origin.git
git --git-dir=origin.git fetch --quiet "$1/head.bundle" '+refs/heads/*:refs/heads/*'
git --git-dir=origin.git symbolic-ref HEAD "refs/heads/$3"
git clone --quiet --no-checkout "$1/w/origin.git" tree
git -C tree checkout --quiet --detach "$2"
mkdir out
printf 'embry0-head %s\\n' "$(git -C tree rev-parse HEAD)"
"""
#: Empties the work root ($1), then says how many entries are left in it.
CLEAN: Final = """\
set -uo pipefail
root=${1:?}
cd "$root" || exit 1
shopt -s nullglob dotglob
for entry in *; do
  rm -rf -- "${root:?}/${entry:?}" || true
done
left=(*)
printf 'embry0-left %s\\n' "${#left[@]}"
"""
#: Tries to connect to each host and port given, all at once, and says which answered. Its last line says how many it
#: tried: a container that ran something else, or stopped half way, says no such thing.
PROBE: Final = """\
set -u
probe() { timeout 5 bash -c 'exec 3<>"/dev/tcp/$0/$1"' "$1" "$2" 2>/dev/null; }
n=0
while [ "$#" -ge 2 ]; do
  ( if probe "$1" "$2"; then echo "embry0-probe $n open"; else echo "embry0-probe $n closed"; fi ) &
  n=$((n + 1))
  shift 2
done
wait
echo "embry0-probed $n"
"""

_GIB: Final = 1024**3
#: A container's log on the daemon, so a command that writes without end fills no disk: read back whole, tail kept.
_LOG: Final[Mapping[str, Any]] = {"Type": "json-file", "Config": {"max-size": "16m", "max-file": "2"}}


@dataclass(frozen=True)
class Paths:
    """Where the deployment's verify daemon has its socket and the runs' work directories: paths on the host, which
    the daemon resolves a container's binds on, and which each container sees at the same place (Testcontainers names
    a bind by the path it sees)."""

    socket: str
    work_root: str

    def run(self, run_id: str) -> str:
        return posixpath.join(self.work_root, run_id)

    def tree(self, run_id: str) -> str:
        return posixpath.join(self.run(run_id), "w", "tree")

    def out(self, run_id: str) -> str:
        return posixpath.join(self.run(run_id), "w", "out")


def cache_volume(repo: str) -> str:
    """The cache volume of ``repo``: one per repository, under its current slug (``REPO_RENAMES``), in any case."""
    slug = normalize_repo_slug(repo).lower()
    return CACHE_PREFIX + hashlib.sha256(slug.encode()).hexdigest()[:16]


def _labels(role: str, request: RunRequest | None = None) -> dict[str, str]:
    name, _, value = MANAGED.partition("=")
    labels = {name: value, ROLE_LABEL: role}
    if request is not None:
        labels |= {
            RUN_LABEL: request.run_id,
            JOB_LABEL: request.job_id,
            HEAD_LABEL: request.head_sha,
            DIGEST_LABEL: request.command_digest,
        }
    return labels


def _bind(path: str, *, create: bool = False) -> dict[str, Any]:
    # A Mounts entry, never a Binds one: the daemon refuses a Mounts bind whose source is missing, where it would make
    # an empty directory for a Binds one and the command would judge that.
    bind: dict[str, Any] = {"Type": "bind", "Source": path, "Target": path}
    if create:
        bind["BindOptions"] = {"CreateMountpoint": True}
    return bind


def _confined(*, memory_gib: int, cpus: int, pids: int) -> dict[str, Any]:
    memory = memory_gib * _GIB
    return {
        "Privileged": False,
        "CapDrop": ["ALL"],
        "SecurityOpt": ["no-new-privileges"],
        "Memory": memory,
        "MemorySwap": memory,  # equal to Memory: no swap
        "NanoCpus": cpus * 1_000_000_000,
        "PidsLimit": pids,
        "RestartPolicy": {"Name": "no"},
        "AutoRemove": False,  # its state is where the exit code is read
        "LogConfig": dict(_LOG),
    }


def _container(image: str, script: str, args: Sequence[str], labels: Mapping[str, str]) -> dict[str, Any]:
    return {
        "Image": image,
        "Entrypoint": ["bash", "-c", script, "embry0-verify", *args],
        "Cmd": [],
        "Tty": False,
        "Labels": dict(labels),
        "Healthcheck": {"Test": ["NONE"]},
    }


def runner_environment(request: RunRequest, paths: Paths) -> dict[str, str]:
    """All the runner's environment but what its image sets (8.2, 8.4)."""
    return {
        "EMBRY0_VERIFY_RUN_ID": request.run_id,
        "EMBRY0_VERIFY_HEAD": request.head_sha,
        "EMBRY0_VERIFY_BRANCH": request.branch,
        "EMBRY0_VERIFY_BASE": request.base_branch,
        "EMBRY0_VERIFY_PR": str(request.pr_number) if request.pr_number else "",
        "EMBRY0_VERIFY_OUT": paths.out(request.run_id),
        "CI": "true",
        "DOCKER_HOST": f"unix://{paths.socket}",
        "TESTCONTAINERS_DOCKER_SOCKET_OVERRIDE": paths.socket,
        "TESTCONTAINERS_HOST_OVERRIDE": "localhost",
        # Python's alone: in a container it takes the bridge's gateway instead of a local host override, and nothing is
        # published there.
        "TESTCONTAINERS_CONNECTION_MODE": "docker_host",
        **CACHE_ENV,
    }


def runner_payload(request: RunRequest, paths: Paths, *, instance: str) -> dict[str, Any]:
    """The container that runs the command (8.2, step 4): the only one that gets the daemon's socket. ``instance`` is
    the start of the daemon it is made on."""
    settings = request.settings
    labels = {**_labels(RUNNER_ROLE, request), INSTANCE_LABEL: instance}
    payload = _container(settings.runner_image, ENTRY, [request.command], labels)
    payload["Env"] = [f"{name}={value}" for name, value in runner_environment(request, paths).items()]
    payload["WorkingDir"] = paths.tree(request.run_id)
    payload["HostConfig"] = {
        **_confined(memory_gib=settings.runner_memory_gib, cpus=settings.runner_cpus, pids=settings.runner_pids),
        # On this daemon the host network is rootlesskit's namespace, where the ports its containers publish are. The
        # egress self-test runs on it too: on a daemon with a detached namespace it would be the real host's.
        "NetworkMode": "host",
        # The socket is of the daemon's own group, which its user namespace maps to 0: an image's ordinary user opens
        # it through this group alone.
        "GroupAdd": ["0"],
        "Mounts": [
            _bind(paths.run(request.run_id)),
            _bind(paths.socket),
            {"Type": "volume", "Source": cache_volume(request.repo), "Target": CACHE_MOUNT},
        ],
    }
    return payload


def checkout_payload(request: RunRequest, paths: Paths) -> dict[str, Any]:
    """The container that builds the run's work tree (8.2, step 3), as the image's user: no network, no socket."""
    settings = request.settings
    payload = _container(
        settings.runner_image,
        CHECKOUT,
        [paths.run(request.run_id), request.head_sha, request.branch],
        _labels(HELPER_ROLE, request),
    )
    payload["HostConfig"] = {
        **_confined(memory_gib=settings.runner_memory_gib, cpus=settings.runner_cpus, pids=512),
        "NetworkMode": "none",
        "Mounts": [
            _bind(paths.run(request.run_id), create=True),
            # Not read by the checkout: mounted so the cache's directories can be written into the volume.
            {"Type": "volume", "Source": cache_volume(request.repo), "Target": CACHE_MOUNT},
        ],
    }
    return payload


def clean_payload(image: str, paths: Paths) -> dict[str, Any]:
    """The container that empties the work root: root of the account's own user namespace, with the two capabilities
    that let it delete another user's files, no network and no socket."""
    payload = _container(image, CLEAN, [paths.work_root], _labels(HELPER_ROLE))
    payload["User"] = "0:0"
    payload["HostConfig"] = {
        **_confined(memory_gib=1, cpus=1, pids=64),
        "CapAdd": ["DAC_OVERRIDE", "FOWNER"],
        "NetworkMode": "none",
        "Mounts": [_bind(paths.work_root)],
    }
    return payload


def probe_payload(image: str, network: str, targets: Sequence[tuple[str, str]]) -> dict[str, Any]:
    """The egress self-test's container on ``network`` (8.3): no mount, no socket."""
    payload = _container(image, PROBE, [part for target in targets for part in target], _labels(HELPER_ROLE))
    payload["HostConfig"] = {**_confined(memory_gib=1, cpus=1, pids=256), "NetworkMode": network}
    return payload


def _entry(name: str, *, size: int = 0, directory: bool = False, mode: int) -> bytes:
    info = tarfile.TarInfo(name)
    info.type = tarfile.DIRTYPE if directory else tarfile.REGTYPE
    info.mode, info.size = mode, size
    return info.tobuf(format=tarfile.PAX_FORMAT)


#: What ends a tar.
TAR_END: Final = b"\0" * (2 * tarfile.BLOCKSIZE)


def work_header(bundle_size: int) -> bytes:
    """The start of the archive written into a run's directory: ``w/``, writable by the image's user whoever it is
    (the directories above it are the account's alone on the host), and the header of ``head.bundle``, whose
    ``bundle_size`` bytes, padded by :func:`padding`, and :data:`TAR_END` come after."""
    return _entry("w", directory=True, mode=0o1777) + _entry("head.bundle", size=bundle_size, mode=0o644)


def padding(size: int) -> bytes:
    return b"\0" * (-size % tarfile.BLOCKSIZE)


def cache_archive() -> bytes:
    """The cache volume's directories, each writable by the image's user."""
    return b"".join(_entry(name, directory=True, mode=0o1777) for name in CACHE_DIRS) + TAR_END


def out_files(archive: bytes, *, max_bytes: int, max_entries: int) -> list[tuple[str, bytes]]:
    """The regular files of the ``out`` directory's tar, by path under it: at most ``max_bytes`` of them in all, from
    its first ``max_entries`` entries. Links, devices and sparse files are left out, and an archive cut at its read
    limit gives the files before the cut. The archive is the command's own making: nothing in it is trusted, and
    nothing is written to a disk."""
    files: list[tuple[str, bytes]] = []
    left = max_bytes
    try:
        with tarfile.open(fileobj=io.BytesIO(archive), mode="r|") as tar:
            for index, entry in enumerate(tar):
                if index >= max_entries:
                    break
                if entry.type not in (tarfile.REGTYPE, tarfile.AREGTYPE) or entry.issparse() or entry.size > left:
                    continue
                handle = tar.extractfile(entry)
                data = handle.read(left + 1) if handle is not None else b""
                if len(data) != entry.size:
                    break  # the cut
                left -= len(data)
                name = entry.name.removeprefix("./").partition("/")[2]
                if name:
                    files.append((name, data))
    except (tarfile.TarError, EOFError, ValueError, OSError):
        pass  # the cut, or not a tar from here on: the files read so far stand
    return files
