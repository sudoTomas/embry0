"""What the local runner puts in a container (spec 2026-12-10, 8.2 to 8.4), and its scripts run for real.

The scripts are plain bash and git, so they run here on a directory of the test's own: no Docker.
"""

from __future__ import annotations

import io
import os
import socket
import subprocess
import tarfile
from pathlib import Path
from typing import Any

import pytest

from embry0.execution.auth_provider import env_override_refusal
from embry0.settings.sections.verification_runs import VerificationRunsSettings
from embry0.workflows.verification_runs.backend import RunRequest, new_run_id
from embry0.workflows.verification_runs.local_runner import payloads

HEAD = "0123456789abcdef0123456789abcdef01234567"
IMAGE = "sha256:" + "a" * 64
PATHS = payloads.Paths(socket="/run/embry0-verify/docker.sock", work_root="/var/lib/embry0-verify/work")


def _request(**over: Any) -> RunRequest:
    settings = {"command": "bash scripts/gate.sh\n", "backend": "local_runner", "runner_image": IMAGE, **over}
    return RunRequest(
        run_id=new_run_id(),
        job_id="job-1",
        repo="acme/backend",
        forge="github",
        branch="feature",
        base_branch="main",
        head_sha=HEAD,
        pr_number=7,
        settings=VerificationRunsSettings.model_validate(settings),
    )


def _all(request: RunRequest) -> dict[str, dict[str, Any]]:
    return {
        "runner": payloads.runner_payload(request, PATHS, instance="net-1"),
        "checkout": payloads.checkout_payload(request, PATHS),
        "clean": payloads.clean_payload(IMAGE, PATHS),
        "probe": payloads.probe_payload(IMAGE, "bridge", [("192.0.2.10", "22")]),
    }


def test_the_runner_s_payload_whole() -> None:
    """Pinned whole, so a change to what the code under test gets is a change to this test."""
    request = _request(runner_cpus=2, runner_memory_gib=3, runner_pids=100)
    run, work = request.run_id, f"/var/lib/embry0-verify/work/{request.run_id}"
    sock = "/run/embry0-verify/docker.sock"
    payload = payloads.runner_payload(request, PATHS, instance="net-1")
    payload["Env"] = sorted(payload["Env"])
    assert payload == {
        "Image": IMAGE,
        "Entrypoint": ["bash", "-c", 'bash -c "$1"\nexit "$?"\n', "embry0-verify", "bash scripts/gate.sh"],
        "Cmd": [],
        "Tty": False,
        "Healthcheck": {"Test": ["NONE"]},
        "WorkingDir": f"{work}/w/tree",
        "Labels": {
            "embry0.managed": "true",
            "embry0.role": "verification_run",
            "embry0.verification_run_id": run,
            "embry0.job_id": "job-1",
            "embry0.verification_head": HEAD,
            "embry0.verification_command_digest": request.command_digest,
            "embry0.verification_daemon_instance": "net-1",
        },
        "Env": sorted(
            [
                f"EMBRY0_VERIFY_RUN_ID={run}",
                f"EMBRY0_VERIFY_HEAD={HEAD}",
                "EMBRY0_VERIFY_BRANCH=feature",
                "EMBRY0_VERIFY_BASE=main",
                "EMBRY0_VERIFY_PR=7",
                f"EMBRY0_VERIFY_OUT={work}/w/out",
                "CI=true",
                f"DOCKER_HOST=unix://{sock}",
                f"TESTCONTAINERS_DOCKER_SOCKET_OVERRIDE={sock}",
                "TESTCONTAINERS_HOST_OVERRIDE=localhost",
                "TESTCONTAINERS_CONNECTION_MODE=docker_host",
                "MAVEN_ARGS=-Dmaven.repo.local=/cache/m2",
                "npm_config_cache=/cache/npm",
                "PIP_CACHE_DIR=/cache/pip",
                "POETRY_CACHE_DIR=/cache/poetry",
                "GOMODCACHE=/cache/go/mod",
                "GOCACHE=/cache/go/build",
                "GRADLE_USER_HOME=/cache/gradle",
                "XDG_CACHE_HOME=/cache/xdg",
            ]
        ),
        "HostConfig": {
            "Privileged": False,
            "CapDrop": ["ALL"],
            "SecurityOpt": ["no-new-privileges"],
            "Memory": 3 * 1024**3,
            "MemorySwap": 3 * 1024**3,
            "NanoCpus": 2_000_000_000,
            "PidsLimit": 100,
            "RestartPolicy": {"Name": "no"},
            "AutoRemove": False,
            "LogConfig": {"Type": "json-file", "Config": {"max-size": "16m", "max-file": "2"}},
            "NetworkMode": "host",
            "GroupAdd": ["0"],
            "Mounts": [
                {"Type": "bind", "Source": work, "Target": work},
                {"Type": "bind", "Source": sock, "Target": sock},
                {"Type": "volume", "Source": payloads.cache_volume("acme/backend"), "Target": "/cache"},
            ],
        },
    }


def test_no_value_of_this_process_s_environment_reaches_a_payload(monkeypatch: pytest.MonkeyPatch) -> None:
    """Spec 8.2: nothing of the job's environment, the reserved list or the registry. Each name is set here to a value
    of its own, which no payload may hold."""
    marker = "planted-" + os.urandom(8).hex()
    names = ("GITHUB_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_API_KEY", "XAI_API_KEY", "HTTPS_PROXY", "MY_VALUE")
    for name in names:
        monkeypatch.setenv(name, marker)
    monkeypatch.setenv("DOCKER_HOST", f"tcp://{marker}:2376")
    for which, payload in _all(_request()).items():
        assert marker not in repr(payload), f"the {which} payload holds a value of this process's environment"
        given = {entry.partition("=")[0] for entry in payload.get("Env", [])}
        assert which == "runner" or not given, f"the {which} container is given {given}"
        refused = {name for name in given if env_override_refusal(name, "x") and not name.startswith("DOCKER")}
        assert not refused, f"the {which} payload sets reserved variables: {refused}"


def test_the_checkout_makes_the_run_s_directory_and_the_runner_only_finds_it() -> None:
    """The orchestrator has no access to the host's path: a checkout that did not make it is refused by the daemon."""
    request = _request()
    made = payloads.checkout_payload(request, PATHS)["HostConfig"]["Mounts"][0]
    assert made["Source"] == PATHS.run(request.run_id) and made["BindOptions"] == {"CreateMountpoint": True}


def test_only_the_runner_gets_the_socket_and_only_it_and_the_probe_a_network() -> None:
    for which, payload in _all(_request()).items():
        host = payload["HostConfig"]
        assert (PATHS.socket in repr(host.get("Mounts"))) == (which == "runner"), which
        assert host["CapDrop"] == ["ALL"] and host["SecurityOpt"] == ["no-new-privileges"], which
        assert host["Privileged"] is False and host["MemorySwap"] == host["Memory"] > 0, which
        assert host["NetworkMode"] == {"runner": "host", "probe": "bridge"}.get(which, "none"), which


def test_a_cache_volume_is_one_per_repository_whatever_its_case() -> None:
    assert payloads.cache_volume("Acme/Backend") == payloads.cache_volume("acme/backend")
    assert payloads.cache_volume("acme/backend") != payloads.cache_volume("acme/frontend")


def _bash(script: str, *args: str, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", "-c", script, "embry0-verify", *args], capture_output=True, text=True, timeout=60, cwd=cwd, check=False
    )


@pytest.mark.parametrize(("command", "code"), [("exit 0", 0), ("exit 3", 3), ("false", 1), ("kill -9 $$", 137)])
def test_the_entry_script_exits_as_the_command_did(command: str, code: int) -> None:
    assert _bash(payloads.ENTRY, command).returncode == code


def test_the_entry_script_is_not_the_command_s_own_process() -> None:
    """As process 1 of its container it is what a stop signals, never the command, which could answer exit 0."""
    done = _bash(payloads.ENTRY, 'trap "exit 0" TERM; test "$PPID" = "$(ps -o ppid= -p $$ | tr -d " ")" && echo child')
    assert done.stdout == "child\n" and "exec bash" not in payloads.ENTRY


def _git(*args: str, cwd: Path) -> str:
    env = {**os.environ, "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1"}
    for who in ("AUTHOR", "COMMITTER"):
        env |= {f"GIT_{who}_NAME": "t", f"GIT_{who}_EMAIL": "t@example.invalid"}
    return subprocess.run(["git", *args], cwd=cwd, env=env, check=True, capture_output=True, text=True).stdout.strip()


def _bundle(tmp_path: Path) -> tuple[Path, str, str]:
    """A run's directory holding the bundle of a branch and its base: (it, the head, the base)."""
    source, run = tmp_path / "source", tmp_path / "run"
    source.mkdir()
    (run / "w").mkdir(parents=True)
    _git("init", "-q", "-b", "main", cwd=source)
    (source / "a").write_text("1")
    _git("add", ".", cwd=source)
    _git("commit", "-qm", "base", cwd=source)
    base = _git("rev-parse", "HEAD", cwd=source)
    _git("checkout", "-qb", "feature", cwd=source)
    (source / "a").write_text("2")
    _git("commit", "-qam", "head", cwd=source)
    head = _git("rev-parse", "HEAD", cwd=source)
    _git("bundle", "create", "-q", str(run / "head.bundle"), "refs/heads/feature", "refs/heads/main", cwd=source)
    return run, head, base


def test_the_checkout_builds_a_work_tree_detached_at_the_head(tmp_path: Path) -> None:
    run, head, base = _bundle(tmp_path)
    done = _bash(payloads.CHECKOUT, str(run), head, "feature")
    assert done.returncode == 0 and done.stdout == f"embry0-head {head}\n", done
    tree = run / "w" / "tree"
    assert (tree / "a").read_text() == "2" and (run / "w" / "out").is_dir()
    assert _git("rev-parse", "--abbrev-ref", "HEAD", cwd=tree) == "HEAD", "detached"
    assert _git("rev-parse", "origin/main", cwd=tree) == base, "the base branch is there to compare with"


def test_the_checkout_of_a_head_the_bundle_lacks_fails(tmp_path: Path) -> None:
    run, _head, _base = _bundle(tmp_path)
    done = _bash(payloads.CHECKOUT, str(run), "f" * 40, "feature")
    assert done.returncode != 0 and "embry0-head" not in done.stdout


def test_the_cleaning_empties_the_work_root_and_nothing_a_link_names(tmp_path: Path) -> None:
    root, other = tmp_path / "work", tmp_path / "other"
    (root / "vr_1" / "w").mkdir(parents=True)
    other.mkdir()
    (other / "kept").write_text("x")
    (root / ".hidden").write_text("x")
    (root / "link").symlink_to(other)
    done = _bash(payloads.CLEAN, str(root))
    assert (done.returncode, done.stdout) == (0, "embry0-left 0\n"), done
    assert list(root.iterdir()) == [] and (other / "kept").exists()


@pytest.mark.skipif(os.geteuid() == 0, reason="root removes it")
def test_the_cleaning_says_what_it_could_not_remove(tmp_path: Path) -> None:
    kept = tmp_path / "work" / "vr_1" / "locked"
    kept.mkdir(parents=True)
    (kept / "file").write_text("x")
    kept.chmod(0o500)
    try:
        assert _bash(payloads.CLEAN, str(tmp_path / "work")).stdout == "embry0-left 1\n"
    finally:
        kept.chmod(0o700)


def test_the_probe_tells_an_open_port_from_a_closed_one() -> None:
    with socket.create_server(("127.0.0.1", 0)) as server, socket.socket() as closed:
        closed.bind(("127.0.0.1", 0))  # bound and not listening: a connect is refused
        ports = [str(server.getsockname()[1]), str(closed.getsockname()[1])]
        done = _bash(payloads.PROBE, "127.0.0.1", ports[0], "127.0.0.1", ports[1])
    assert sorted(done.stdout.splitlines()) == ["embry0-probe 0 open", "embry0-probe 1 closed", "embry0-probed 2"]


def test_the_work_archive_is_a_tar_the_image_s_user_can_build_in() -> None:
    data = b"bundle" * 100
    archive = payloads.work_header(len(data)) + data + payloads.padding(len(data)) + payloads.TAR_END
    with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
        work, bundle = tar.getmembers()
        assert (work.name, work.isdir(), work.mode) == ("w", True, 0o1777)
        assert bundle.name == "head.bundle" and tar.extractfile(bundle).read() == data  # type: ignore[union-attr]
    with tarfile.open(fileobj=io.BytesIO(payloads.cache_archive())) as tar:
        assert {(m.name, m.mode) for m in tar} == {(name, 0o1777) for name in payloads.CACHE_DIRS}


def _tar(*entries: tuple[str, bytes | None, bytes]) -> bytes:
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w") as tar:
        for name, data, kind in entries:
            entry = tarfile.TarInfo(name)
            entry.type, entry.size, entry.linkname = kind, len(data or b""), "/etc/passwd"
            tar.addfile(entry, io.BytesIO(data or b""))
    return out.getvalue()


def test_out_files_are_the_regular_ones_within_their_limits() -> None:
    archive = _tar(
        ("out", None, tarfile.DIRTYPE),
        ("out/link", None, tarfile.SYMTYPE),
        ("out/hard", None, tarfile.LNKTYPE),
        ("out/device", None, tarfile.CHRTYPE),
        ("out/large", b"x" * 100, tarfile.REGTYPE),
        ("out/sub/junit.xml", b"<ok/>", tarfile.REGTYPE),
        ("out/late", b"y", tarfile.REGTYPE),
    )
    found = payloads.out_files(archive, max_bytes=50, max_entries=6)
    assert found == [("sub/junit.xml", b"<ok/>")]
    assert payloads.out_files(archive, max_bytes=200, max_entries=100)[-1] == ("late", b"y")
    assert payloads.out_files(b"not a tar", max_bytes=50, max_entries=6) == []
    cut = _tar(("out/a", b"a" * 10, tarfile.REGTYPE), ("out/b", b"b" * 5000, tarfile.REGTYPE))[:2000]
    assert payloads.out_files(cut, max_bytes=10_000, max_entries=9) == [("a", b"a" * 10)], "nothing of a cut file"
