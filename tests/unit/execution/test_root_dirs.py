"""``root_dirs.WALK``, the walk from ``/`` both root writers start with, run for real on the host for each writer.

The drop writer (``sandbox_files._WRITE``) and the git config writer (``sandbox_git._WRITE_CONFIG``) run here
under the interpreter flags production uses (``root_dirs.PYTHON``) in ``<tmp>/run``, laid out as ``/run`` is. For
each:

- the directories it makes get their modes, whatever the umask, and existing ones are given them;
- a link, a file or someone else's directory at any step is refused, exit 3, before anything is written, and a
  ``/run`` others can write is refused unless it is sticky;
- a ``.pth`` file in the interpreter's site-packages does not run;
- a trace of every path the script hands the kernel shows that after the top directory each step is one name
  relative to the descriptor of the directory above it, opened without following a link.

An unprivileged test cannot make a directory another user owns, so ownership refusals use a prelude that reports
chosen directories as another user's through ``os.fstat``; production sends the scripts unchanged.
"""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from embry0.execution import root_dirs, sandbox_files, sandbox_git


@dataclass(frozen=True)
class Writer:
    script: str
    #: The directories below ``/run`` the writer makes, outermost first, with their modes.
    made: tuple[tuple[str, int], ...]
    #: The script's arguments, given the innermost directory it makes.
    args: Callable[[Path], list[str]]


WRITERS = {
    "drop": Writer(sandbox_files._WRITE, (("embry0", 0o755), ("drop", 0o711)), lambda d: [str(d), "tok0", "f", "644"]),
    "git config": Writer(sandbox_git._WRITE_CONFIG, (("embry0", 0o755), ("git", 0o755)), lambda d: [str(d / "config")]),
}


@pytest.fixture(params=sorted(WRITERS))
def writer(request: pytest.FixtureRequest) -> Writer:
    return WRITERS[request.param]


def _run_dir(tmp_path: Path) -> Path:
    """``<tmp>/run``, writable by its owner only, as a sandbox image's ``/run`` is."""
    run = tmp_path / "run"
    run.mkdir()
    run.chmod(0o755)
    return run


def _steps(writer: Writer, run: Path) -> list[Path]:
    """``/run`` and every directory the writer makes below it, outermost first."""
    steps = [run]
    for name, _mode in writer.made:
        steps.append(steps[-1] / name)
    return steps


def _write(writer: Writer, run: Path, *, umask: int = -1, prelude: str = "") -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        [sys.executable, *root_dirs.PYTHON[1:], "-c", prelude + writer.script, *writer.args(_steps(writer, run)[-1])],
        input=b"bytes",
        capture_output=True,
        umask=umask,
        cwd="/",
    )


def _mode(path: Path) -> str:
    return oct(stat.S_IMODE(path.stat().st_mode))


def _someone_elses(*dirs: Path) -> str:
    """A prelude reporting ``dirs`` as owned by another user, as ``fstat`` would show a directory someone else made."""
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


@pytest.mark.parametrize("umask", [0o077, 0o022, 0o000], ids=["strict", "usual", "none"])
def test_makes_its_directories_with_their_modes_whatever_the_umask(writer: Writer, tmp_path: Path, umask: int) -> None:
    """#836: the script runs with whatever umask ``docker exec`` hands it; every directory it makes has its own mode,
    and ``/run`` is left as it is."""
    run = _run_dir(tmp_path)
    res = _write(writer, run, umask=umask)
    assert res.returncode == 0, res.stderr
    modes = [_mode(d) for d in _steps(writer, run)]
    assert modes == ["0o755", *(oct(mode) for _name, mode in writer.made)], f"under umask {umask:04o}: {modes}"


@pytest.mark.parametrize("before", [0o700, 0o777], ids=["narrower", "wider"])
def test_gives_existing_directories_their_modes(writer: Writer, tmp_path: Path, before: int) -> None:
    run = _run_dir(tmp_path)
    made = _steps(writer, run)[1:]
    made[-1].mkdir(parents=True)
    for d in made:
        d.chmod(before)
    res = _write(writer, run)
    assert res.returncode == 0, res.stderr
    modes = [_mode(d) for d in made]
    assert modes == [oct(mode) for _name, mode in writer.made], f"directories that were {before:04o} were left {modes}"


def _plant(at: Path, what: str, elsewhere: Path) -> None:
    if what == "link":
        at.symlink_to(elsewhere, target_is_directory=True)
    else:
        at.write_bytes(b"")


def _nothing_written(steps: list[Path], *, planted: Path | None = None, elsewhere: Path | None = None) -> None:
    files = {p for d in steps if d.is_dir() and not d.is_symlink() for p in d.rglob("*") if not p.is_dir()}
    assert files - {planted} == set(), f"files were written: {sorted(files)}"
    if elsewhere is not None:
        assert list(elsewhere.iterdir()) == [], "nothing was made in the link's target"
        assert _mode(elsewhere) == "0o700", "the link's target keeps its mode"


@pytest.mark.parametrize("what", ["link", "file"])
@pytest.mark.parametrize("step", [0, 1, 2], ids=["run", "below run", "innermost"])
def test_refuses_a_link_or_a_file_at_any_step(writer: Writer, tmp_path: Path, step: int, what: str) -> None:
    run = _run_dir(tmp_path)
    steps = _steps(writer, run)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir(mode=0o700)
    if step == 0:
        run.rmdir()
    else:
        steps[step].parent.mkdir(parents=True, exist_ok=True)
    _plant(steps[step], what, elsewhere)
    res = _write(writer, run)
    assert res.returncode == root_dirs.REFUSED_EXIT, f"{what} at {steps[step]}: exit {res.returncode}, {res.stderr!r}"
    assert f"{root_dirs.REFUSED_MARK} {steps[step]} is a link or not a directory" in res.stderr.decode()
    assert res.stdout == b"", "no path is reported"
    _nothing_written(steps, planted=steps[step], elsewhere=elsewhere)


def test_a_pth_file_in_site_packages_does_not_run(writer: Writer, tmp_path: Path) -> None:
    """The writers run as root under ``-I -S``: ``site`` is never imported, so a ``.pth`` file (or
    ``sitecustomize``) someone could plant in the image's site-packages does not run. Shown in a throwaway venv,
    whose site-packages ``site`` reads; the same interpreter without ``-S`` runs the file, so the plant works."""
    venv = tmp_path / "venv"
    subprocess.run([sys.executable, "-I", "-m", "venv", "--without-pip", str(venv)], check=True)
    python = venv / "bin" / "python"
    (site,) = (venv / "lib").glob("python*/site-packages")
    ran = tmp_path / "pth-ran"
    (site / "zz-planted.pth").write_text(f"import os; os.close(os.open({str(ran)!r}, os.O_CREAT | os.O_WRONLY))\n")
    flags = [f for f in root_dirs.PYTHON[1:] if f != "-S"]
    subprocess.run([python, *flags, "-c", "pass"], check=True)
    assert ran.exists(), "the planted .pth did not run without -S: the test shows nothing"
    ran.unlink()
    run = _run_dir(tmp_path)
    res = subprocess.run(
        [python, *root_dirs.PYTHON[1:], "-c", writer.script, *writer.args(_steps(writer, run)[-1])],
        input=b"bytes",
        capture_output=True,
        cwd="/",
    )
    assert res.returncode == 0, res.stderr
    assert not ran.exists(), f"a .pth in site-packages ran under {root_dirs.PYTHON}"


@pytest.mark.parametrize("step", [0, 1, 2], ids=["run", "below run", "innermost"])
def test_refuses_a_directory_someone_else_owns_at_any_step(writer: Writer, tmp_path: Path, step: int) -> None:
    """Every directory must be the writer's own (root's, in a sandbox). One someone else owns is refused before
    anything is written; only the directories checked before it have their modes set."""
    run = _run_dir(tmp_path)
    steps = _steps(writer, run)
    steps[-1].mkdir(parents=True, mode=0o700)
    steps[1].chmod(0o700)
    res = _write(writer, run, prelude=_someone_elses(steps[step]))
    assert res.returncode == root_dirs.REFUSED_EXIT, f"{steps[step]} someone else's: exit {res.returncode}"
    assert f"{root_dirs.REFUSED_MARK} {steps[step]} is not the writer's own" in res.stderr.decode()
    _nothing_written(steps)
    expected = ["0o755"] + [oct(mode) if i < step else "0o700" for i, (_name, mode) in enumerate(writer.made, 1)]
    assert [_mode(d) for d in steps] == expected, "only the directories checked before the refusal have their modes"


def test_the_ownership_prelude_reports_only_the_directories_it_is_given(writer: Writer, tmp_path: Path) -> None:
    unrelated = tmp_path / "unrelated"
    unrelated.mkdir()
    res = _write(writer, _run_dir(tmp_path), prelude=_someone_elses(unrelated))
    assert res.returncode == 0, res.stderr


@pytest.mark.parametrize(
    ("run_mode", "refused"),
    [(0o777, True), (0o757, True), (0o775, True), (0o1777, False), (0o1775, False), (0o755, False)],
    ids=["writable by all", "by others", "by its group", "sticky", "sticky, by its group", "by its owner only"],
)
def test_refuses_a_run_others_can_write_unless_it_is_sticky(
    writer: Writer, tmp_path: Path, run_mode: int, refused: bool
) -> None:
    """Only ``/run``'s owner may add or move entries there; in a sticky ``/run`` others may move only their own.
    Otherwise the write is refused before anything is made under it."""
    run = _run_dir(tmp_path)
    run.chmod(run_mode)
    res = _write(writer, run)
    if refused:
        assert res.returncode == root_dirs.REFUSED_EXIT, f"/run at {run_mode:04o}: exit {res.returncode}"
        assert f"{root_dirs.REFUSED_MARK} {run} is writable by others and not sticky" in res.stderr.decode()
        assert list(run.iterdir()) == [], "nothing was made under it"
    else:
        assert res.returncode == 0, f"/run at {run_mode:04o}: {res.stderr!r}"


# ---- every step through the descriptor above it ---------------------------

#: The ``os`` functions that take a path, each wrapped by the tracing prelude.
_TRACED = (
    "open stat lstat mkdir makedirs chmod chown lchown rename replace remove unlink rmdir listdir scandir link "
    "symlink readlink access utime truncate mkfifo mknod chdir statvfs"
).split()


def _tracing(into: Path) -> str:
    """A prelude recording every call the script makes to a path-taking ``os`` function or to ``open``: its path
    arguments, its ``*dir_fd`` arguments and, for ``os.open``, its flags. Written to ``into`` at exit."""
    return f"""
import atexit, builtins, json, os
_calls, _dump = [], builtins.open
def _traced(name, real):
    def call(*args, **kwargs):
        paths = [os.fsdecode(a) for a in args[: 1 if name in ("open", "builtins.open") else 2]
                 if isinstance(a, (str, bytes, os.PathLike))]
        fds = {{k: v for k, v in kwargs.items() if k.endswith("dir_fd")}}
        flags = args[1] if name == "open" and len(args) > 1 else kwargs.get("flags")
        _calls.append({{"call": name, "paths": paths, "fds": fds, "flags": flags}})
        return real(*args, **kwargs)
    return call
for _name in {_TRACED!r}:
    if hasattr(os, _name):
        setattr(os, _name, _traced(_name, getattr(os, _name)))
builtins.open = _traced("builtins.open", builtins.open)
atexit.register(lambda: _dump({str(into)!r}, "w").write(json.dumps(_calls)))
"""


_TWO_DIRS = {"rename": ("src_dir_fd", "dst_dir_fd"), "replace": ("src_dir_fd", "dst_dir_fd"), "link": ("src_dir_fd",)}


def _not_through_a_descriptor(calls: list[dict[str, Any]], top: Path) -> list[str]:
    """What, after the first call (``os.open`` of ``top`` as a directory), is not one name opened relative to a
    descriptor: a path with a ``/``, a call without the descriptor it needs, a directory opened following a link,
    a file made without ``O_EXCL | O_NOFOLLOW``."""
    first, *rest = calls
    wrong = []
    if first["call"] != "open" or first["paths"] != [str(top)] or not first["flags"] & os.O_DIRECTORY:
        wrong.append(f"the first step is not an open of {top} as a directory: {first}")
    for call in rest:
        needed = _TWO_DIRS.get(call["call"], ("dir_fd",))
        if any("/" in p or p in ("", ".", "..") for p in call["paths"]) or any(
            call["fds"].get(k) is None for k in needed
        ):
            wrong.append(f"by its path: {call}")
        elif call["call"] == "open":
            made = call["flags"] & os.O_CREAT
            want = os.O_EXCL | os.O_NOFOLLOW if made else os.O_DIRECTORY | os.O_NOFOLLOW
            if call["flags"] & want != want:
                wrong.append(f"{'made' if made else 'opened'} without {want:#o}: {call}")
    return wrong


def test_reaches_every_step_through_the_descriptor_above_it(writer: Writer, tmp_path: Path) -> None:
    """After the top directory, each step is one name relative to the descriptor of the directory above it: nothing
    is reached by its path again, so a directory moved in between is never the one used. A line pin cannot see an
    extra step by path added beside the pinned ones (a second stat of /run, a second open of the drop root);
    this trace does."""
    run = _run_dir(tmp_path)
    trace = tmp_path / "trace.json"
    res = _write(writer, run, prelude=_tracing(trace))
    assert res.returncode == 0, res.stderr
    calls = json.loads(trace.read_text())
    assert len(calls) > len(writer.made) + 2, f"the trace saw too little to mean anything: {calls}"
    assert _not_through_a_descriptor(calls, tmp_path) == []


def test_the_trace_sees_a_step_taken_by_its_path(tmp_path: Path) -> None:
    """The trace's check can fire: a stat by path, after the top directory's open, is named."""
    trace = tmp_path / "trace.json"
    script = (
        f"import os\nos.open({str(tmp_path)!r}, os.O_RDONLY | os.O_DIRECTORY)\nos.stat({str(tmp_path / 'run')!r})\n"
    )
    _run_dir(tmp_path)
    subprocess.run([sys.executable, "-I", "-c", _tracing(trace) + script], check=True)
    wrong = _not_through_a_descriptor(json.loads(trace.read_text()), tmp_path)
    assert len(wrong) == 1 and wrong[0].startswith("by its path: {'call': 'stat'"), wrong
