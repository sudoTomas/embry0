"""Taking everything a run left off the verify daemon, and proving nothing is left (spec 2026-12-10, 8.5).

A run holds the daemon's socket, so it can leave anything the daemon can hold. The sweep removes it, lists the daemon
again and is clean only when that listing is: what the deletions answered counts for nothing. It is made only while no
run is on the daemon, and only after the daemon was recognised as the verify daemon (:mod:`.health`), since it removes
every container it finds.

What stays: the images pulled from the registry their name says, the runner images, and the cache volumes.
"""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Final

import structlog

from embry0.workflows.verification_runs.local_runner import payloads
from embry0.workflows.verification_runs.local_runner.containers import NeverRan, run_helper
from embry0.workflows.verification_runs.local_runner.docker_api import DockerApi, DockerError

logger = structlog.get_logger(__name__)

#: The name an operator builds the runner image under on the daemon. Nothing pulls or runs by it (embry0 runs an image
#: by its id), so it is the one local name a sweep leaves alone.
RUNNER_REPOSITORY: Final = "embry0-verify-runner"
#: The networks a daemon makes itself; no other may take their names.
_DAEMON_NETWORKS: Final = frozenset({"bridge", "host", "none"})
_CACHE_NAME: Final = re.compile(re.escape(payloads.CACHE_PREFIX) + r"[0-9a-f]{16}")
_LEFT: Final = re.compile(r"^embry0-left (\d+)$", re.MULTILINE)
#: How long it waits before it removes and lists again: a container can start another while it is being removed, and
#: the daemon is still at some removals (409) when it has answered them.
_AGAIN_AFTER: Final = (1.0, 2.0, 4.0, 8.0, 15.0)
#: How long emptying the work root may take, every try together: the engine gives a run ten minutes past its timeout.
_CLEAN_SECONDS: Final = 300.0
#: What a sweep with no image to work with says was left.
NO_IMAGE: Final = (
    "the runs' work directories: the image embry0 cleans the daemon with (local_probe_image, else the deployment's "
    "runner_image) was removed from it; load it again"
)


@dataclass(frozen=True)
class Swept:
    """What a sweep found left once it was done; clean when that is nothing."""

    left: tuple[str, ...] = ()

    @property
    def clean(self) -> bool:
        return not self.left


@dataclass(frozen=True)
class ImagePlan:
    """What a sweep does to the images it lists."""

    untag: tuple[str, ...] = ()
    delete: tuple[str, ...] = ()
    #: Runner images that would lose their last name, and with it the image: named again first.
    rename: tuple[str, ...] = ()


def _repository(reference: str) -> str:
    """``postgres`` of ``postgres:16`` or ``postgres@sha256:…``; a registry's port is not a tag."""
    if "@" in reference:
        return reference.partition("@")[0]
    head, _, last = reference.rpartition(":")
    return head if head and "/" not in last else reference


def _on_loopback(repository: str) -> bool:
    """Whether the name's registry is the run's own to serve: one on the daemon's loopback, which needs no TLS."""
    host = repository.partition("/")[0] if "/" in repository else ""
    name = host.rpartition(":")[0] if re.search(r":\d+$", host) else host
    return name in ("localhost", "[::1]", "0.0.0.0") or name.startswith("127.")  # noqa: S104 - compared, not bound


def image_plan(images: list[dict[str, Any]], *, keep: frozenset[str], before: frozenset[str] | None) -> ImagePlan:
    """``keep`` are the runner images, by id, some settings layer or live run names. ``before`` are the ids that were
    there when the last run began; None when that is not known, or no run went since the last sweep. An image is pulled
    when it names a digest of a registry not on loopback, which the daemon records only on a pull or a push."""
    untag: list[str] = []
    delete: list[str] = []
    rename: list[str] = []
    for image in images:
        identity = str(image.get("Id") or "")
        tags = [str(t) for t in image.get("RepoTags") or [] if not str(t).startswith("<none>")]
        digests = [str(d) for d in image.get("RepoDigests") or [] if not str(d).startswith("<none>")]
        pulled = {r for r in map(_repository, digests) if not _on_loopback(r)}
        named_runner = any(_repository(t) == RUNNER_REPOSITORY for t in tags)
        runner = identity in keep or (named_runner and (before is None or identity in before))
        if not runner and not pulled:
            delete.append(identity)
            continue
        good = [t for t in tags if _repository(t) in pulled or (runner and _repository(t) == RUNNER_REPOSITORY)]
        untag.extend(t for t in tags if t not in good)
        if runner and not good and len(tags) > 0:
            rename.append(identity)
    return ImagePlan(tuple(untag), tuple(delete), tuple(rename))


def is_cache(volume: Mapping[str, Any]) -> bool:
    """A cache volume embry0 made: its name, its label, and the local driver with no options, which could make it a
    bind of any directory the account reads."""
    labels = volume.get("Labels") or {}
    return (
        _CACHE_NAME.fullmatch(str(volume.get("Name") or "")) is not None
        and volume.get("Driver") == "local"
        and not volume.get("Options")
        and labels.get(payloads.ROLE_LABEL) == payloads.CACHE_ROLE
    )


@dataclass
class Sweeper:
    api: DockerApi
    paths: payloads.Paths
    now: Callable[[], datetime]
    sleep: Callable[[float], Awaitable[Any]]
    #: Plugins found by the sweep going on: removed, and the sweep is not clean even so.
    _plugins: set[str] = field(default_factory=set)

    async def sweep(self, *, image: str, keep: frozenset[str], before: frozenset[str] | None = None) -> Swept:
        """Remove what runs left and list the daemon again. ``image`` is an image of the daemon the work root is
        emptied with; "" when it is gone, and then the sweep is not clean: the work root was not emptied."""
        self._plugins = set()
        left: list[str] = []
        for wait in (0.0, *_AGAIN_AFTER):
            if wait:
                await self.sleep(wait)
            await self._remove(keep, before)
            left = await self._left(keep, before)
            if not left:
                break
        if not image:
            left.append(NO_IMAGE)
        elif not left:
            left = await self._emptied(image)
        left += self.plugins()
        if left:
            logger.error("verification_sweep_left", left=left[:20])
        return Swept(tuple(left))

    def plugins(self) -> list[str]:
        """What the sweep says of the plugins it found, one that did not end included."""
        if not self._plugins:
            return []
        logger.error("verification_plugin_found", plugins=sorted(self._plugins))
        return [f"plugins were installed: {', '.join(sorted(self._plugins))[:200]}"]

    async def _remove(self, keep: frozenset[str], before: frozenset[str] | None) -> None:
        api = self.api
        await self._try(self._leave_swarm)
        for container in await api.containers():
            await self._try(api.remove, str(container.get("Id")))
        for network in await api.networks():
            if network.get("Name") not in _DAEMON_NETWORKS:
                await self._try(api.remove_network, str(network.get("Id")))
        for volume in await api.volumes():
            if not is_cache(volume):
                await self._try(api.remove_volume, str(volume.get("Name")))
        for plugin in await api.plugins():
            self._plugins.add(str(plugin.get("Name") or plugin.get("Id")))
            await self._try(api.remove_plugin, str(plugin.get("Id")))
        plan = image_plan(await api.images(), keep=keep, before=before)
        for identity in plan.rename:
            await self._try(api.tag_image, identity, RUNNER_REPOSITORY, identity.removeprefix("sha256:")[:12])
        for tag in plan.untag:
            await self._try(api.remove_image, tag)
        for identity in plan.delete:
            await self._try(self._delete_image, identity)
        await self._try(api.prune_build_cache)

    async def _leave_swarm(self) -> None:
        if _swarm(await self.api.info()) != "inactive":
            await self.api.leave_swarm()

    async def _delete_image(self, identity: str) -> None:
        await self.api.remove_image(identity, force=True)

    async def _try(self, act: Callable[..., Awaitable[Any]], *args: Any) -> None:
        """One removal: a refusal is only noted, since what is still there is listed after. A daemon that does not
        answer ends the sweep."""
        try:
            await act(*args)
        except DockerError as exc:
            if exc.status is None:
                raise
            logger.info("verification_sweep_refused", error=str(exc))

    async def _left(self, keep: frozenset[str], before: frozenset[str] | None) -> list[str]:
        api = self.api
        left = [f"container {str(c.get('Id'))[:12]}" for c in await api.containers()]
        left += [f"network {n.get('Name')}" for n in await api.networks() if n.get("Name") not in _DAEMON_NETWORKS]
        left += [f"volume {v.get('Name')}" for v in await api.volumes() if not is_cache(v)]
        left += [f"plugin {p.get('Name')}" for p in await api.plugins()]
        plan = image_plan(await api.images(), keep=keep, before=before)
        left += [f"image name {tag}" for tag in plan.untag] + [f"image {i[:19]}" for i in plan.delete]
        cached = len(await api.build_cache())
        if cached:
            left.append(f"{cached} build cache records")
        swarm = _swarm(await api.info())
        if swarm != "inactive":
            left.append(f"swarm mode is {swarm or 'unknown'}")
        return [entry[:200] for entry in left]

    async def _emptied(self, image: str) -> list[str]:
        """Empty the work root, tried again as a removal is: right after a run that used up the daemon's processes or
        disk, the container that does it may not start yet. The tries share :data:`_CLEAN_SECONDS`."""
        left: list[str] = []
        until = self.now() + timedelta(seconds=_CLEAN_SECONDS)
        for wait in (0.0, *_AGAIN_AFTER):
            if wait:
                if self.now() + timedelta(seconds=wait) >= until:
                    break
                await self.sleep(wait)
            try:
                if wait:  # the last try's own container may still be there
                    for container in await self.api.containers():
                        await self._try(self.api.remove, str(container.get("Id")))
                left = await self._empty_work_root(image, (until - self.now()).total_seconds())
                if wait and not left:
                    left = [f"container {str(c.get('Id'))[:12]}" for c in await self.api.containers()]
            except DockerError as exc:
                if exc.status is None:
                    raise
                left = [f"the work directories could not be removed: {exc}"[:200]]
            if not left:
                break
        return left

    async def _empty_work_root(self, image: str, seconds: float) -> list[str]:
        try:
            code, said = await run_helper(
                self.api,
                payloads.clean_payload(image, self.paths),
                seconds=seconds,
                now=self.now,
                sleep=self.sleep,
            )
        except NeverRan as exc:
            return [f"the work directories could not be removed: {exc}"]
        found = _LEFT.findall(said)
        if code != 0 or len(found) != 1:
            return ["the work directories could not be removed"]
        return [f"{found[0]} work directories"] if int(found[0]) else []


def _swarm(info: Mapping[str, Any]) -> str:
    return str((info.get("Swarm") or {}).get("LocalNodeState") or "")
