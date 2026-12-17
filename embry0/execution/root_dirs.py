"""Reach a root-owned directory under ``/run`` in a sandbox, one checked step at a time.

embry0 writes two things into a running sandbox as root: a staged file
(:mod:`embry0.execution.sandbox_files`) and its own git configuration
(:mod:`embry0.execution.sandbox_git`). Both live under ``/run/embry0``, so both
scripts begin with :data:`WALK`, Python source that defines ``own_path``:

* The parent of ``/run`` (``/`` in a sandbox) is opened by its path, and
  ``/run`` relative to it. Every directory below ``/run`` is made if it is
  missing, then opened relative to the one before it. Nothing is reached by
  its path again.
* Each directory is opened as a directory without following a link, and
  ``fstat`` on that descriptor must show the writer's own uid (root, in a
  sandbox). ``/run`` must also be writable by no one but its owner, unless it
  is sticky. Each directory below ``/run`` then gets its mode through the
  descriptor that was checked. ``/run`` is never changed.
* A refusal writes ``embry0-write-refused: <why>`` to stderr and exits
  :data:`REFUSED_EXIT`.

The scripts run under :data:`PYTHON` with the working directory ``/``: no
agent-owned directory is on ``sys.path`` or is the cwd, and ``site`` is not
imported, so no ``.pth`` file or ``sitecustomize`` in the image runs as root.
They need only ``os``, ``stat`` and ``sys``.
"""

from __future__ import annotations

#: The interpreter a root writer runs under: isolated (``-I``: no environment,
#: no user site, no script or working directory on ``sys.path``) and without
#: ``site`` (``-S``: no ``.pth`` file or ``sitecustomize`` runs).
PYTHON = ("python3", "-I", "-S")
#: The exit status of a script that refused a directory.
REFUSED_EXIT = 3
#: The first words of the line a refusing script writes to stderr.
REFUSED_MARK = "embry0-write-refused:"

#: Python source both root writers start with. ``own_path(path, modes)`` returns
#: a descriptor on ``path``: the last ``len(modes)`` directories of it are made
#: if missing and given those modes, the one above them is ``/run``, and the rest
#: is its parent. It also defines ``refuse`` and ``open_dir`` for the writer's
#: own steps below the directory it returns.
WALK = r"""
import os, stat, sys
os.umask(0o022)
me = os.geteuid()


def refuse(why):
    sys.stderr.write("@MARK@ " + why)
    raise SystemExit(@EXIT@)


def open_dir(name, at, shown):
    try:
        fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=at)
    except OSError as exc:
        refuse("%s is a link or not a directory (%s)" % (shown, exc.strerror))
    st = os.fstat(fd)
    if st.st_uid != me:
        refuse("%s is not the writer's own" % shown)
    return fd, st.st_mode


def own_dir(name, at, mode, shown):
    try:
        os.mkdir(name, mode, dir_fd=at)
    except FileExistsError:
        pass
    fd = open_dir(name, at, shown)[0]
    os.fchmod(fd, mode)
    return fd


def own_path(path, modes):
    parts = path.split("/")
    below = len(parts) - len(modes)
    top = "/".join(parts[: below - 1]) or "/"
    shown = os.path.join(top, parts[below - 1])
    fd, run_mode = open_dir(parts[below - 1], os.open(top, os.O_RDONLY | os.O_DIRECTORY), shown)
    if run_mode & (stat.S_IWGRP | stat.S_IWOTH) and not run_mode & stat.S_ISVTX:
        refuse("%s is writable by others and not sticky" % shown)
    for name, mode in zip(parts[below:], modes):
        shown = os.path.join(shown, name)
        fd = own_dir(name, fd, mode, shown)
    return fd
""".replace("@MARK@", REFUSED_MARK).replace("@EXIT@", str(REFUSED_EXIT))
