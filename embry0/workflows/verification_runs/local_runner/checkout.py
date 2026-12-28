"""The head a run judges, from the forge to a work tree on the verify daemon (spec 2026-12-10, 8.2, step 3).

The orchestrator fetches with the repository's forge credential and hands the daemon a git bundle: the credential goes
no further than the fetch.
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Final

import structlog

from embry0.services.git_mirror import GitError, GitMirror, MirrorRefused
from embry0.workflows.verification_runs.backend import NoVerdict, RunRequest
from embry0.workflows.verification_runs.local_runner import payloads
from embry0.workflows.verification_runs.local_runner.containers import NeverRan, run_helper
from embry0.workflows.verification_runs.local_runner.docker_api import DockerApi, DockerError

logger = structlog.get_logger(__name__)

#: The git config key the runner's mirrors carry, so no other reader's cleaning takes one for its own.
MIRROR_MARKER: Final = "embry0.verificationRuns"
_CHECKOUT_SECONDS: Final = 900.0
_CHUNK: Final = 1024 * 1024
_HEAD: Final = re.compile(r"^embry0-head ([0-9a-f]{40})$", re.MULTILINE)

#: The forge token a repository is fetched with ("" for none), given the repository and its forge.
TokenFor = Callable[[str, str], Awaitable[str]]


@dataclass
class Fetcher:
    """Reads a run's head from its forge into a mirror of the orchestrator's own, and bundles it."""

    mirror: GitMirror
    token_for: TokenFor
    gitlab_url: str = ""
    _locks: dict[str, asyncio.Lock] = field(default_factory=dict)

    async def bundle(self, request: RunRequest, out: Path) -> NoVerdict | None:
        """Write the head, as its branch, and the base branch to ``out``; why there is none otherwise."""
        head = f"refs/heads/{request.branch}"
        try:
            token = await self.token_for(request.repo, request.forge)
            async with self._locks.setdefault(request.repo.lower(), asyncio.Lock()):
                await self.mirror.sync(request.repo, forge=request.forge, token=token, gitlab_url=self.gitlab_url)
                tip = await self.mirror.tip(request.repo, request.branch)
                if tip != request.head_sha:
                    where = f"is at {tip[:12]}" if tip else "is gone"
                    return NoVerdict("head_moved", f"the branch {where}, not at the head to verify")
                branches = [request.branch]
                if await self.mirror.tip(request.repo, request.base_branch):
                    branches.append(request.base_branch)
                heads = await self.mirror.bundle(request.repo, branches, out)
        except (GitError, MirrorRefused, OSError) as exc:
            logger.warning("verification_fetch_failed", run_id=request.run_id, error=type(exc).__name__)
            return NoVerdict("head_unreadable", f"the head could not be fetched ({type(exc).__name__})")
        except Exception as exc:  # noqa: BLE001 - a credential that cannot be read; its text may name more than it should
            logger.warning("verification_fetch_credential_failed", run_id=request.run_id, error=type(exc).__name__)
            return NoVerdict("head_unreadable", f"no forge credential to fetch the head with ({type(exc).__name__})")
        if heads.get(head) != request.head_sha:
            return NoVerdict("head_moved", "the bundle does not hold the head to verify")
        return None

    async def prune(self, before: datetime) -> list[str]:
        """Remove the runner's own mirrors last fetched before ``before``: the repositories removed. One that cannot be
        read or removed is left for the next time, and keeps none of the others."""
        gone: list[str] = []
        for repo in await self.mirror.held():
            try:
                async with self._locks.setdefault(repo, asyncio.Lock()):
                    fetched = await self.mirror.fetched_at(repo)
                    if fetched is None or fetched >= before or not await self.mirror.marked(repo):
                        continue
                    if await self.mirror.remove(repo):
                        gone.append(repo)
            except (GitError, MirrorRefused, OSError) as exc:
                logger.warning("verification_mirror_not_pruned", repo=repo, error=type(exc).__name__)
        if gone:
            logger.info("verification_mirrors_removed", repos=gone)
        return gone


async def _read(path: Path) -> AsyncIterator[bytes]:
    with path.open("rb") as handle:
        while chunk := await asyncio.to_thread(handle.read, _CHUNK):
            yield chunk


async def _work_archive(bundle: Path) -> AsyncIterator[bytes]:
    size = (await asyncio.to_thread(bundle.stat)).st_size
    yield payloads.work_header(size)
    async for chunk in _read(bundle):
        yield chunk
    yield payloads.padding(size) + payloads.TAR_END


async def _once(data: bytes) -> AsyncIterator[bytes]:
    yield data


async def check_out(
    api: DockerApi,
    bundle: Path,
    request: RunRequest,
    paths: payloads.Paths,
    *,
    now: Callable[[], datetime],
    sleep: Callable[[float], Awaitable[Any]],
) -> NoVerdict | None:
    """Build ``request``'s work tree on the daemon from ``bundle``, detached at its head; why it could not otherwise."""

    async def fill(container: str) -> None:
        await api.put_archive(container, paths.run(request.run_id), _work_archive(bundle))
        await api.put_archive(container, payloads.CACHE_MOUNT, _once(payloads.cache_archive()))

    try:
        code, said = await run_helper(
            api, payloads.checkout_payload(request, paths), seconds=_CHECKOUT_SECONDS, now=now, sleep=sleep, fill=fill
        )
    except NeverRan as exc:
        return NoVerdict("checkout_failed", f"the checkout did not run: {exc}")
    except DockerError as exc:
        return NoVerdict("checkout_failed" if exc.status else "backend_down", str(exc))
    if code != 0:
        return NoVerdict("checkout_failed", f"the checkout exited {code}", said[-4000:])
    if _HEAD.findall(said) != [request.head_sha]:
        return NoVerdict("checkout_failed", "the checkout did not end on the head to verify", said[-4000:])
    return None


def labels_of(container: Mapping[str, Any]) -> Mapping[str, Any]:
    """The labels in an inspect's answer or in a listing's row."""
    found = container.get("Labels") or (container.get("Config") or {}).get("Labels")
    return found if isinstance(found, Mapping) else {}
