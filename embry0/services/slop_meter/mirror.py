"""The Slop-O-Meter's bare mirrors (spec 2026-10-26, slop-o-meter): :mod:`embry0.services.git_mirror`, and the history
log the meter reads from one."""

from __future__ import annotations

from collections.abc import Sequence

from embry0.services import git_mirror
from embry0.services.git_mirror import (
    DEEPEST,
    MARKER,
    WALK_WARN,
    GitError,
    MirrorRefused,
    Runner,
    auth_env,
    has_marker,
    run_git,
)
from embry0.services.slop_meter.history import LOG_ARGS

__all__ = [
    "DEEPEST",
    "MARKER",
    "WALK_WARN",
    "GitError",
    "GitMirror",
    "MirrorRefused",
    "Runner",
    "auth_env",
    "has_marker",
    "run_git",
]


class GitMirror(git_mirror.GitMirror):
    """A mirror the meter reads its history from."""

    async def log(self, repo: str, shas: Sequence[str]) -> str:
        """``git log`` text (``history.LOG_FORMAT`` with ``--numstat``) of ``shas``, in their order."""
        if not shas:
            return ""
        args = [*LOG_ARGS, "--no-walk=unsorted", "--stdin"]
        return await self._in_mirror(repo, args, stdin=("\n".join(shas) + "\n").encode())
