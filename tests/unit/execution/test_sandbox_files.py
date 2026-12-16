"""sandbox_files: staging bytes in as root, reading bytes out as the agent.

Two layers: the command shape with a fake docker (write runs as root from
stdin into a root-only drop; read runs as the agent, isolated, cwd ``/``), and
the embedded scripts run for real on the host (they are plain ``python3 -I``),
proving the write makes a fresh root-only reader-readable file and the read
refuses a link, a non-regular file (without blocking on a FIFO), a file past
its limit, a missing file and one it may not read, each distinctly. The
cross-container, cap-dropped behaviour is proven in
``tests/integration/test_sandbox_files_e2e.py``.
"""

from __future__ import annotations

import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from embry0.execution import sandbox_files
from embry0.execution.sandbox_files import SandboxReadRefused


class _FakeDocker:
    def __init__(self, write_returns: str = "/run/embry0/drop/t/f", read_returns: bytes = b"") -> None:
        self.calls: list[dict] = []
        self._w, self._r = write_returns, read_returns

    def build_exec_cmd(self, container, command, **kw):
        user = ["-u", kw["user"]] if kw.get("user") else []
        wd = ["-w", kw["workdir"]] if kw.get("workdir") else []
        interactive = ["-i"] if kw.get("interactive") else []
        return ["docker", "exec", *interactive, *user, *wd, container, *command]

    async def run_cmd(self, cmd, timeout=60, stdin_data=None):
        self.calls.append({"cmd": cmd, "timeout": timeout, "stdin_data": stdin_data})
        return self._w

    async def run_cmd_bytes(self, cmd, timeout=60, max_bytes=None):
        self.calls.append({"cmd": cmd, "timeout": timeout, "max_bytes": max_bytes})
        return self._r


# ---- command shape --------------------------------------------------------


async def test_put_writes_as_root_isolated_from_stdin_into_a_root_only_drop():
    docker = _FakeDocker(write_returns="/run/embry0/drop/abc/areas.yml\n")
    path = await sandbox_files.put_bytes_for_reader(docker, "C1", b"payload", name="areas.yml")
    assert path == "/run/embry0/drop/abc/areas.yml"
    (call,) = docker.calls
    cmd = call["cmd"]
    assert cmd[:7] == ["docker", "exec", "-i", "-u", "root", "-w", "/"], "root, isolated, cwd /"
    assert cmd[7] == "C1" and cmd[8:11] == ["python3", "-I", "-c"]
    assert cmd[11] == sandbox_files._WRITE
    assert cmd[12] == sandbox_files.DROP_ROOT and cmd[14:] == ["areas.yml", "644"]
    assert cmd[13] and cmd[13] != "areas.yml", "a fresh random drop token"
    assert call["stdin_data"] == b"payload" and not any("payload" in str(w) for w in cmd)


@pytest.mark.parametrize("bad", ["a/b", "/abs", "", ".", "..", "x/"])
async def test_put_refuses_a_name_that_is_not_a_bare_file(bad):
    with pytest.raises(ValueError, match="bare filename"):
        await sandbox_files.put_bytes_for_reader(_FakeDocker(), "C1", b"x", name=bad)


async def test_read_runs_as_the_agent_isolated_cwd_root_with_a_limit():
    docker = _FakeDocker(read_returns=b"\x89PNG")
    data = await sandbox_files.read_regular_file(docker, "C1", "/tmp/shot.png", limit=1234)
    assert data == b"\x89PNG"
    cmd = docker.calls[0]["cmd"]
    assert cmd[:6] == ["docker", "exec", "-u", "agent", "-w", "/"], "read as the agent, not root"
    assert cmd[7:10] == ["python3", "-I", "-c"] and cmd[10] == sandbox_files._READ
    assert cmd[-2:] == ["/tmp/shot.png", "1234"]


async def test_read_caps_what_the_orchestrator_buffers():
    # The orchestrator-side cap: the pipe may carry the limit plus a few bytes, never more.
    docker = _FakeDocker(read_returns=b"x")
    await sandbox_files.read_regular_file(docker, "C1", "/x", limit=1024)
    max_bytes = docker.calls[0]["max_bytes"]
    assert max_bytes is not None and 1024 <= max_bytes <= 1024 + 4096, f"run_cmd_bytes got max_bytes={max_bytes}"


async def test_a_pipe_past_the_cap_is_refused_as_too_large():
    from embry0.execution import docker_client

    OutputTooLargeError = getattr(docker_client, "OutputTooLargeError", None)
    assert OutputTooLargeError is not None, "a read past its cap must be refused (docker_client.OutputTooLargeError)"

    class _Flooded(_FakeDocker):
        async def run_cmd_bytes(self, cmd, timeout=60, max_bytes=None):
            raise OutputTooLargeError(f"command output passed its {max_bytes}-byte cap")

    with pytest.raises(SandboxReadRefused) as caught:
        await sandbox_files.read_regular_file(_Flooded(), "C1", "/x", limit=1024)
    assert caught.value.reason == "too_large"


async def test_bytes_over_the_limit_but_inside_the_slack_are_still_refused():
    # Another process can write into the reader's pipe; anything past the limit is refused.
    docker = _FakeDocker(read_returns=b"x" * 1030)
    with pytest.raises(SandboxReadRefused) as caught:
        await sandbox_files.read_regular_file(docker, "C1", "/x", limit=1024)
    assert caught.value.reason == "too_large"


@pytest.mark.parametrize(
    ("exit_code", "reason"),
    [(3, "link"), (4, "missing"), (5, "permission_denied"), (6, "not_regular"), (7, "too_large")],
)
async def test_read_maps_each_exit_to_a_distinct_reason(exit_code, reason):
    class _Fail(_FakeDocker):
        async def run_cmd_bytes(self, cmd, timeout=60, max_bytes=None):
            raise RuntimeError(f"Docker command failed: exit code {exit_code}")

    with pytest.raises(SandboxReadRefused) as caught:
        await sandbox_files.read_regular_file(_Fail(), "C1", "/x", limit=10)
    assert caught.value.reason == reason


def test_place_as_reader_script_never_follows_a_link_at_the_destination():
    frag = sandbox_files.place_as_reader_script("/run/embry0/drop/t/f", "/home/agent/.claude/x/s.jsonl")
    assert (
        frag
        == "mkdir -p /home/agent/.claude/x && cp --remove-destination /run/embry0/drop/t/f /home/agent/.claude/x/s.jsonl"
    )


def test_drop_root_sits_under_a_root_only_parent_not_tmp():
    # Under /run (root-owned and not agent-writable in the sandbox image), never /tmp:
    # a /tmp drop could be planted by the agent before the write.
    assert sandbox_files.DROP_ROOT == "/run/embry0/drop"
    assert sandbox_files.DROP_ROOT.startswith("/run/")
    assert not sandbox_files.DROP_ROOT.startswith("/tmp")


@pytest.mark.parametrize(
    ("line", "why"),
    [
        (
            "run, run_mode = open_dir(rname, os.open(top, os.O_RDONLY | os.O_DIRECTORY), run_path)",
            "/run is opened through a descriptor on /, not by its path",
        ),
        (
            "drop = own_dir(base, own_dir(pname, run, 0o755, parent), 0o711, drop_root)",
            "/run/embry0 is opened through /run's checked descriptor, and the drop root through /run/embry0's",
        ),
        ("    os.mkdir(token, 0o711, dir_fd=drop)", "the token dir is made fresh, through the drop root's descriptor"),
        (
            "fd = os.open(os.path.join(token, name), os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, mode, "
            "dir_fd=drop)",
            "the file is made new (O_EXCL), following no link (O_NOFOLLOW), through the drop root's descriptor",
        ),
    ],
    ids=["run", "parent and drop root", "token dir", "file"],
)
def test_the_write_reaches_each_step_through_the_one_before(line, why):
    # Source invariants. A race could tell each of these apart, a unit test
    # cannot: opening the same directory by path, or the file without
    # O_NOFOLLOW (O_EXCL already refuses a link there), behaves the same in a
    # quiet tree. So each line is pinned whole; a substring like "O_NOFOLLOW"
    # would be found in the directory checks as well.
    assert line in sandbox_files._WRITE, why


def test_the_write_never_chowns():
    assert "os.fchown" not in sandbox_files._WRITE, "no chown: the file stays root-owned and reader-readable"


def test_the_read_opens_no_follow_and_non_blocking():
    assert "O_NOFOLLOW" in sandbox_files._READ and "O_NONBLOCK" in sandbox_files._READ
    assert "S_ISREG" in sandbox_files._READ, "a non-regular file is refused"


_HEX32 = "a" * 32  # a drop directory name: 32 lowercase hex digits


@pytest.mark.parametrize(
    "path",
    [f"/run/embry0/drop/{_HEX32}/areas.yml", f"/run/embry0/./drop//{_HEX32}/areas.yml"],
    ids=["exact", "an equivalent spelling, normalised"],
)
async def test_discard_drop_removes_the_dir_as_root(path):
    docker = _FakeDocker()
    await sandbox_files.discard_drop(docker, "C1", path)
    (call,) = docker.calls
    assert call["cmd"] == ["docker", "exec", "-u", "root", "-w", "/", "C1", "rm", "-rf", f"/run/embry0/drop/{_HEX32}"]


@pytest.mark.parametrize(
    "path",
    [
        "/etc/passwd",
        f"/run/embry0/drop/{_HEX32}/../../../etc/x",  # .. climbs out
        f"/run/embry0/drop/{_HEX32}/..",
        "/run/embry0/drop/../git/config",
        "/run/embry0/drop/tok/areas.yml",  # not a drop token
        f"/run/embry0/drop/{_HEX32}",  # the directory itself, no file
        f"/run/embry0/drop/{_HEX32}/sub/f",  # one level too deep
        f"/run/embry0/drop/{_HEX32.upper()}/f",
    ],
)
async def test_discard_drop_ignores_anything_but_an_exact_drop_path(path):
    docker = _FakeDocker()
    await sandbox_files.discard_drop(docker, "C1", path)
    assert docker.calls == [], f"discard must not touch {path!r}"


# ---- the embedded scripts, run for real on the host -----------------------


def _run_write(drop_root: Path, name: str, mode: str, data: bytes, *, umask: int = -1, prelude: str = ""):
    return subprocess.run(
        [sys.executable, "-I", "-c", prelude + sandbox_files._WRITE, str(drop_root), "tok0", name, mode],
        input=data,
        capture_output=True,
        umask=umask,
    )


def _drop_root(tmp_path: Path) -> Path:
    """``<tmp>/run/embry0/drop``, laid out as ``DROP_ROOT`` is: ``run`` exists, writable by its owner only, and the
    script makes the rest."""
    run = tmp_path / "run"
    run.mkdir()
    run.chmod(0o755)
    return run / "embry0" / "drop"


def _someone_elses(*dirs: Path) -> str:
    """A prelude for the write script that reports ``dirs`` as owned by another user, as ``fstat`` would show a
    directory someone else made: an unprivileged test cannot make one."""
    keys = {(d.stat().st_dev, d.stat().st_ino) for d in dirs}
    return (
        "import os\n"
        f"_fstat, _theirs = os.fstat, {keys!r}\n"
        "def _fake_fstat(fd):\n"
        "    st = _fstat(fd)\n"
        "    if (st.st_dev, st.st_ino) not in _theirs:\n"
        "        return st\n"
        "    fields = list(st)\n"
        "    fields[4] = st.st_uid + 1\n"
        "    return os.stat_result(fields)\n"
        "os.fstat = _fake_fstat\n"
    )


def test_write_script_makes_a_fresh_root_only_reader_readable_file(tmp_path):
    res = _run_write(_drop_root(tmp_path), "areas.yml", "600", b"hello")
    assert res.returncode == 0, res.stderr
    staged = Path(res.stdout.decode())
    assert staged.read_bytes() == b"hello"
    assert stat.S_IMODE(staged.parent.stat().st_mode) == 0o711, "drop dir is root-only to write"
    assert stat.S_IMODE(staged.stat().st_mode) & 0o044, "the reader can read it (other bits set)"


@pytest.mark.parametrize("umask", [0o077, 0o022, 0o000], ids=["strict", "usual", "none"])
def test_write_script_makes_the_same_modes_whatever_the_umask(tmp_path, umask):
    """#836: the script runs with whatever umask ``docker exec`` hands it. Under a strict one the drop dir was made
    0700, and ``/run/embry0``, when the script made it, too: a reader other than root could not reach its file.
    Every directory the script makes, and the file, has the script's own mode."""
    drop = _drop_root(tmp_path)
    run = drop.parent.parent
    res = _run_write(drop, "areas.yml", "600", b"hello", umask=umask)
    assert res.returncode == 0, res.stderr
    staged = Path(res.stdout.decode())
    made = [run / "embry0", run / "embry0" / "drop", staged.parent]
    modes = {str(d.relative_to(run)): oct(stat.S_IMODE(d.stat().st_mode)) for d in made}
    assert modes == {"embry0": "0o755", "embry0/drop": "0o711", "embry0/drop/tok0": "0o711"}, (
        f"under umask {umask:04o} the directories were made {modes}"
    )
    assert stat.S_IMODE(staged.stat().st_mode) == 0o644, "the file is root-only to write, readable by the reader"


def test_write_script_will_not_reuse_a_drop_dir(tmp_path):
    drop = _drop_root(tmp_path)
    (drop / "tok0").mkdir(parents=True)  # pre-made: the fresh os.mkdir must refuse
    res = _run_write(drop, "f", "600", b"x")
    assert res.returncode == 3, f"a token dir that was already there: exit {res.returncode}, {res.stderr!r}"
    assert f"embry0-write-refused: {drop / 'tok0'} already exists" in res.stderr.decode()
    assert list((drop / "tok0").iterdir()) == [], "nothing was written in it"


@pytest.mark.parametrize(
    ("run_mode", "refused"),
    [(0o777, True), (0o757, True), (0o775, True), (0o1777, False), (0o1775, False), (0o755, False)],
    ids=["writable by all", "by others", "by its group", "sticky", "sticky, by its group", "by its owner only"],
)
def test_write_script_refuses_a_run_others_can_write_unless_it_is_sticky(tmp_path, run_mode, refused):
    """Only ``/run``'s owner may add or move entries there; in a sticky ``/run`` others may move only their own.
    Otherwise the write is refused before anything is made under it."""
    drop = _drop_root(tmp_path)
    run = drop.parent.parent
    run.chmod(run_mode)
    res = _run_write(drop, "f", "644", b"x")
    if refused:
        assert res.returncode == 3, f"/run at {run_mode:04o}: exit {res.returncode}, {res.stderr!r}"
        assert f"embry0-write-refused: {run} is writable by others and not sticky" in res.stderr.decode()
        assert list(run.iterdir()) == [], "nothing was made under it"
    else:
        assert res.returncode == 0, f"/run at {run_mode:04o}: {res.stderr!r}"


@pytest.mark.parametrize("before", [0o700, 0o777], ids=["narrower", "wider"])
def test_write_script_gives_an_existing_drop_root_and_parent_their_modes(tmp_path, before):
    """A drop root, or ``/run/embry0``, that is already there keeps no mode of its own: the script sets 0711 and
    0755 on them as it does on directories it makes."""
    drop = _drop_root(tmp_path)
    drop.mkdir(parents=True)
    for d in (drop.parent, drop):
        d.chmod(before)
    res = _run_write(drop, "f", "600", b"x")
    assert res.returncode == 0, res.stderr
    modes = {d.name: oct(stat.S_IMODE(d.stat().st_mode)) for d in (drop.parent, drop)}
    assert modes == {"embry0": "0o755", "drop": "0o711"}, f"directories that were {before:04o} were left {modes}"


@pytest.mark.parametrize(
    ("asked", "made"),
    [("600", 0o644), ("644", 0o644), ("666", 0o644), ("755", 0o755), ("777", 0o755), ("4755", 0o755), ("3777", 0o755)],
)
def test_write_script_caps_the_staged_files_mode_at_0755(tmp_path, asked, made):
    """The reader can always read the file; nobody but root can write it, and it is never set-id or sticky,
    whatever mode the caller asks for."""
    res = _run_write(_drop_root(tmp_path), "f", asked, b"x")
    assert res.returncode == 0, res.stderr
    got = stat.S_IMODE(Path(res.stdout.decode()).stat().st_mode)
    assert got == made, f"asked for {asked}, the file was made {got:04o}"


def _plant(at: Path, what: str, elsewhere: Path) -> None:
    if what == "link":
        at.symlink_to(elsewhere, target_is_directory=True)
    else:
        at.write_bytes(b"")


@pytest.mark.parametrize("what", ["link", "file"])
@pytest.mark.parametrize("where", ["run", "parent", "drop root"])
def test_write_script_refuses_a_drop_root_or_parent_that_is_not_a_directory(tmp_path, where, what):
    """A link at ``/run``, ``/run/embry0`` or the drop root, or anything else not a directory, is refused before
    anything is written, and a link's target is left as it was."""
    drop = _drop_root(tmp_path)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir(mode=0o700)
    if where == "run":
        drop.parent.parent.rmdir()
        _plant(drop.parent.parent, what, elsewhere)
        refused = drop.parent.parent
    elif where == "parent":
        _plant(drop.parent, what, elsewhere)
        refused = drop.parent
    else:
        drop.parent.mkdir()
        _plant(drop, what, elsewhere)
        refused = drop
    res = _run_write(drop, "f", "644", b"x")
    assert res.returncode == 3, f"{what} at the {where}: exit {res.returncode}, {res.stderr!r}"
    assert f"embry0-write-refused: {refused} is a link or not a directory" in res.stderr.decode()
    assert res.stdout == b"", "no path is reported"
    assert list(elsewhere.iterdir()) == [], "nothing was made in the link's target"
    assert stat.S_IMODE(elsewhere.stat().st_mode) == 0o700, "the link's target keeps its mode"


@pytest.mark.parametrize("where", ["run", "parent", "drop root"])
def test_write_script_refuses_a_drop_root_or_parent_someone_else_owns(tmp_path, where):
    """``/run``, ``/run/embry0`` and the drop root must be the writer's own (root's, in a sandbox): one someone else
    owns is refused before anything is written or any mode is changed."""
    drop = _drop_root(tmp_path)
    drop.mkdir(parents=True, mode=0o700)
    drop.parent.chmod(0o700)
    refused = {"run": drop.parent.parent, "parent": drop.parent, "drop root": drop}[where]
    res = _run_write(drop, "f", "644", b"x", prelude=_someone_elses(refused))
    assert res.returncode == 3, f"{where} owned by someone else: exit {res.returncode}, {res.stderr!r}"
    assert f"embry0-write-refused: {refused} is not the writer's own" in res.stderr.decode()
    assert list(drop.iterdir()) == [], "nothing was written in the drop root"
    modes = {d.name: oct(stat.S_IMODE(d.stat().st_mode)) for d in (drop.parent.parent, drop.parent, drop)}
    # Only a directory checked before the refusal has its mode set; the refused one and those after it keep theirs.
    parent_after = "0o755" if where == "drop root" else "0o700"
    assert modes == {"run": "0o755", "embry0": parent_after, "drop": "0o700"}, f"modes after the refusal: {modes}"


def test_the_ownership_check_reports_only_the_directories_it_is_given(tmp_path):
    """The prelude the ownership tests use changes nothing else: the same write, with it naming an unrelated
    directory, succeeds."""
    unrelated = tmp_path / "unrelated"
    unrelated.mkdir()
    res = _run_write(_drop_root(tmp_path), "f", "644", b"x", prelude=_someone_elses(unrelated))
    assert res.returncode == 0, res.stderr


def _run_read(path, limit: int = 1 << 20):
    return subprocess.run([sys.executable, "-I", "-c", sandbox_files._READ, str(path), str(limit)], capture_output=True)


def test_read_script_returns_a_regular_files_bytes(tmp_path):
    f = tmp_path / "f"
    f.write_bytes(b"\x00\x01regular")
    res = _run_read(f)
    assert res.returncode == 0 and res.stdout == b"\x00\x01regular"


def test_read_script_refuses_a_symlink(tmp_path):
    secret = tmp_path / "secret"
    secret.write_bytes(b"not-yours")
    link = tmp_path / "link"
    link.symlink_to(secret)
    res = _run_read(link)
    assert res.returncode == 3 and res.stdout == b"" and b"link" in res.stderr


def test_read_script_refuses_a_directory(tmp_path):
    res = _run_read(tmp_path)
    assert res.returncode == 6 and res.stdout == b""


def test_read_script_refuses_a_fifo_without_blocking(tmp_path):
    fifo = tmp_path / "pipe"
    os.mkfifo(fifo)
    # No writer is attached; a blocking open would hang. O_NONBLOCK + the
    # regular-file check must return at once with a refusal.
    res = subprocess.run(
        [sys.executable, "-I", "-c", sandbox_files._READ, str(fifo), "1024"], capture_output=True, timeout=10
    )
    assert res.returncode in (3, 6) and res.stdout == b"", res.stderr


def test_read_script_refuses_a_file_over_the_limit(tmp_path):
    f = tmp_path / "big"
    f.write_bytes(b"x" * 100)
    assert _run_read(f, limit=99).returncode == 7
    assert _run_read(f, limit=100).returncode == 0, "exactly the limit is allowed"


def test_read_script_reports_missing_and_permission_distinctly(tmp_path):
    assert _run_read(tmp_path / "nope").returncode == 4
    f = tmp_path / "noread"
    f.write_bytes(b"secret")
    f.chmod(0o000)
    try:
        assert _run_read(f).returncode == 5, "a file the reader may not read is a permission refusal"
    finally:
        f.chmod(0o600)
