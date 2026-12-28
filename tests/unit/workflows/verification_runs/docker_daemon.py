"""A Docker daemon for tests, behind an httpx mock transport: the Engine API's answers as Docker documents and gives
them, over a state the tests read and change. No test here talks to a real daemon.

A container runs when it is started: a helper of embry0's own ends at once with what :attr:`Daemon.helper` says, and a
runner runs until :meth:`Daemon.finish`, or until :attr:`Daemon.runner_ends` says it ended by itself.
"""

from __future__ import annotations

import hashlib
import inspect
import io
import json
import re
import tarfile
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

import httpx

from embry0.workflows.verification_runs.local_runner import payloads
from embry0.workflows.verification_runs.local_runner.docker_api import DockerApi

IMAGE = "sha256:" + "a" * 64
#: The deployment's own image, which embry0 checks and cleans the daemon with.
PROBE = "sha256:" + "e" * 64
PULLED = "sha256:" + "b" * 64
ZERO = "0001-01-01T00:00:00Z"


def stamp(at: datetime) -> str:
    return at.strftime("%Y-%m-%dT%H:%M:%S.%f") + "123Z"  # nanoseconds, as the daemon writes them


def frames(text: bytes, stream: int = 1) -> bytes:
    return bytes([stream, 0, 0, 0]) + len(text).to_bytes(4, "big") + text


def over_the_wire(answer: Callable[[httpx.Request], Any]) -> httpx.MockTransport:
    """A mock transport whose answers are still to be read, as a connection's are: httpx has read the body of one made
    with ``json`` or ``content`` already, and hands it on however it is asked for."""

    async def handle(request: httpx.Request) -> httpx.Response:
        found = answer(request)
        made: httpx.Response = await found if inspect.isawaitable(found) else found
        if not made.is_stream_consumed:
            return made
        return httpx.Response(made.status_code, headers=made.headers, stream=httpx.ByteStream(made.content))

    return httpx.MockTransport(handle)


def tar_of(files: dict[str, bytes]) -> bytes:
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w") as tar:
        root = tarfile.TarInfo("out")
        root.type = tarfile.DIRTYPE
        tar.addfile(root)
        for name, data in files.items():
            entry = tarfile.TarInfo(f"out/{name}")
            entry.size = len(data)
            tar.addfile(entry, io.BytesIO(data))
    return out.getvalue()


def archive_of(
    layers: list[bytes], *, config: bytes | None = None, extra: int = 0, tags: list[str] | None = None
) -> tuple[str, bytes]:
    """An image of ``layers``, as ``docker save`` writes one: its id and its archive. ``config`` is what the archive
    holds in place of the image's own configuration, ``extra`` how many more entries it has."""

    def digest(data: bytes) -> str:
        return hashlib.sha256(data).hexdigest()

    own = json.dumps({"rootfs": {"type": "layers", "diff_ids": [f"sha256:{digest(at)}" for at in layers]}}).encode()
    held = own if config is None else config
    blobs = {f"blobs/sha256/{digest(data)}": data for data in (*layers, held)}
    listed = {
        "Config": f"blobs/sha256/{digest(held)}",
        "RepoTags": tags,
        "Layers": [f"blobs/sha256/{digest(at)}" for at in layers],
    }
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w") as tar:
        for name, data in [*((f"x{n}", b"") for n in range(extra)), *blobs.items()]:
            entry = tarfile.TarInfo(name)
            entry.size = len(data)
            tar.addfile(entry, io.BytesIO(data))
        entry = tarfile.TarInfo("manifest.json")
        data = json.dumps([listed]).encode()
        entry.size = len(data)
        tar.addfile(entry, io.BytesIO(data))
    return f"sha256:{digest(own)}", out.getvalue()


def info(**over: Any) -> dict[str, Any]:
    """``GET /info`` of the daemon the provisioning script sets up."""
    return {
        "ID": "daemon-1",
        "Labels": ["embry0.daemon=verify"],
        "SecurityOptions": ["name=seccomp,profile=builtin", "name=rootless", "name=cgroupns"],
        "CgroupVersion": "2",
        "MemoryLimit": True,
        "CpuCfsQuota": True,
        "PidsLimit": True,
        "DriverStatus": [["Backing Filesystem", "extfs"], ["userxattr", "true"]],
        "Swarm": {"LocalNodeState": "inactive"},
        **over,
    }


@dataclass
class Daemon:
    now: Callable[[], datetime]
    info: dict[str, Any] = field(default_factory=info)
    containers: dict[str, dict[str, Any]] = field(default_factory=dict)
    images: list[dict[str, Any]] = field(
        default_factory=lambda: [
            {"Id": IMAGE, "RepoTags": ["embry0-verify-runner:1"], "RepoDigests": []},
            {"Id": PROBE, "RepoTags": ["embry0-verify-runner:probe"], "RepoDigests": []},
            {"Id": PULLED, "RepoTags": ["postgres:16"], "RepoDigests": ["postgres@sha256:" + "c" * 64]},
        ]
    )
    networks: list[dict[str, Any]] = field(
        default_factory=lambda: [{"Id": f"net-{n}", "Name": n} for n in ("bridge", "host", "none")]
    )
    volumes: dict[str, dict[str, Any]] = field(default_factory=dict)
    plugins: list[dict[str, Any]] = field(default_factory=list)
    build_cache: list[dict[str, Any]] = field(default_factory=list)
    #: The run directories on its disk.
    work: set[str] = field(default_factory=set)
    #: Targets a container on it can connect to.
    reaches: set[str] = field(default_factory=lambda: {"registry-1.docker.io:443"})
    #: What a runner does once started: None runs until finish(); else (exit code, output, seconds it takes).
    #: What the kernel or the daemon says of that end beside its exit code: State's OOMKilled and Error.
    runner_state: dict[str, Any] = field(default_factory=dict)
    #: Commands an image does not have: a container of it that starts with one is refused.
    lacks: dict[str, set[str]] = field(default_factory=dict)
    #: Names of what the daemon is still removing: how many more times it answers 409 and lists it.
    removing: dict[str, int] = field(default_factory=dict)
    runner_ends: tuple[int, bytes, float] | None = (0, b"ok\n", 30.0)
    out: dict[str, bytes] = field(default_factory=dict)
    #: What the run leaves on the daemon, called when a runner starts.
    leaves: Callable[[Daemon], None] | None = None
    #: What answers instead of the daemon, when it answers something.
    broken: Callable[[httpx.Request], httpx.Response | None] | None = None
    #: What a helper container answers instead: given its payload, (exit code, output) or None.
    helper: Callable[[dict[str, Any]], tuple[int, str] | None] | None = None
    #: Containers and other things that cannot be removed.
    stuck: set[str] = field(default_factory=set)
    #: What ``docker save`` of an image gives, by its id.
    saved: dict[str, bytes] = field(default_factory=dict)
    created: list[dict[str, Any]] = field(default_factory=list)
    archives: list[tuple[str, bytes]] = field(default_factory=list)
    requests: list[tuple[str, str]] = field(default_factory=list)

    def api(self) -> DockerApi:
        http = httpx.AsyncClient(transport=over_the_wire(self._answer), base_url="http://verify-daemon")
        return DockerApi("/run/embry0-verify/docker.sock", http=http)

    # ---- what a test does to it ----------------------------------------------------------------------------------

    def of_role(self, role: str) -> list[dict[str, Any]]:
        return [p for p in self.created if p["Labels"].get(payloads.ROLE_LABEL) == role]

    @property
    def runner(self) -> dict[str, Any]:
        """The state of the newest runner container still there."""
        return [
            c for c in self.containers.values() if c["Config"]["Labels"].get("embry0.role") == payloads.RUNNER_ROLE
        ][-1]

    def restart(self) -> None:
        """The daemon stops and starts again: every container is dead, and its default network is a new one."""
        for found in self.containers.values():
            if found["State"]["Running"]:
                found["State"].update(Status="exited", Running=False, ExitCode=255, FinishedAt=stamp(self.now()))
        self.networks[0] = {**self.networks[0], "Id": self.networks[0]["Id"] + "+"}

    def finish(self, code: int, output: bytes = b"") -> None:
        state = self.runner["State"]
        self.runner["log"] += frames(output)
        state.update(Status="exited", Running=False, ExitCode=code, FinishedAt=stamp(self.now()))

    # ---- the API -------------------------------------------------------------------------------------------------

    async def _answer(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        assert path.startswith("/v1.44/"), path
        path = path.removeprefix("/v1.44")
        self.requests.append((request.method, path))
        if self.broken is not None and (answer := self.broken(request)) is not None:
            return answer
        body = await request.aread()
        for method, pattern, handler in self._routes():
            found = re.fullmatch(pattern, path)
            if method == request.method and found:
                return handler(request, body, *found.groups())
        raise AssertionError(f"the backend asked the daemon {request.method} {path}")

    def _routes(self) -> list[tuple[str, str, Callable[..., httpx.Response]]]:
        return [
            ("GET", "/info", lambda r, b: httpx.Response(200, json=self.info)),
            ("GET", "/containers/json", self._list),
            ("POST", "/containers/create", self._create),
            ("GET", "/containers/([^/]+)/json", self._inspect),
            ("POST", "/containers/([^/]+)/start", self._start),
            ("POST", "/containers/([^/]+)/kill", self._kill),
            ("DELETE", "/containers/([^/]+)", self._remove),
            ("PUT", "/containers/([^/]+)/archive", self._put),
            ("GET", "/containers/([^/]+)/archive", self._archive),
            ("GET", "/containers/([^/]+)/logs", self._logs),
            ("GET", "/images/json", lambda r, b: httpx.Response(200, json=self.images)),
            ("GET", "/images/(.+)/json", self._image),
            ("GET", "/images/(.+)/get", self._save),
            ("POST", "/images/load", self._load),
            ("POST", "/images/(.+)/tag", self._tag),
            ("DELETE", "/images/(.+)", self._untag),
            ("GET", "/networks", lambda r, b: httpx.Response(200, json=self.networks)),
            ("DELETE", "/networks/(.+)", self._drop_network),
            (
                "GET",
                "/volumes",
                lambda r, b: httpx.Response(200, json={"Volumes": list(self.volumes.values()) or None}),
            ),
            ("POST", "/volumes/create", self._create_volume),
            ("GET", "/volumes/(.+)", self._volume),
            ("DELETE", "/volumes/(.+)", self._drop_volume),
            ("GET", "/plugins", lambda r, b: httpx.Response(200, json=self.plugins)),
            ("DELETE", "/plugins/(.+)", self._drop_plugin),
            ("POST", "/build/prune", self._prune),
            ("GET", "/system/df", lambda r, b: httpx.Response(200, json={"BuildCache": self.build_cache or None})),
            ("POST", "/swarm/leave", self._leave_swarm),
        ]

    def _list(self, request: httpx.Request, _body: bytes) -> httpx.Response:
        assert request.url.params["all"] == "true"
        wanted = json.loads(request.url.params.get("filters", "{}")).get("label", [])
        rows = []
        for identity, found in self.containers.items():
            labels = found["Config"]["Labels"]
            if all(labels.get(w.partition("=")[0]) == w.partition("=")[2] for w in wanted):
                rows.append({"Id": identity, "Labels": labels, "State": found["State"]["Status"]})
        return httpx.Response(200, json=rows)

    def _create(self, request: httpx.Request, body: bytes) -> httpx.Response:
        payload = json.loads(body)
        for mount in payload.get("HostConfig", {}).get("Mounts", []):
            source = mount["Source"]
            if mount["Type"] != "bind" or source.endswith(("/docker.sock", "/work")) or source in self.work:
                continue
            if not mount.get("BindOptions", {}).get("CreateMountpoint"):
                words = f'invalid mount config for type "bind": bind source path does not exist: {source}'
                return httpx.Response(400, json={"message": words})
            self.work.add(source)
        self.created.append(payload)
        identity = hashlib.sha256(str(len(self.created)).encode()).hexdigest()
        self.containers[identity] = {
            "Id": identity,
            "Image": payload["Image"],
            "Name": "/" + request.url.params.get("name", identity[:8]),
            "Config": {"Labels": payload["Labels"], "Entrypoint": payload["Entrypoint"]},
            # What Docker answers for a container nobody started: exit code 0.
            "State": {
                "Status": "created",
                "Running": False,
                "OOMKilled": False,
                "Error": "",
                "ExitCode": 0,
                "StartedAt": ZERO,
                "FinishedAt": ZERO,
            },
            "log": b"",
            "ends": None,
        }
        return httpx.Response(201, json={"Id": identity, "Warnings": []})

    def _settle(self, found: dict[str, Any]) -> None:
        """End a runner whose time has come."""
        if found["ends"] is not None and found["State"]["Running"]:
            code, output, at = found["ends"]
            if self.now() >= at:
                found["log"] += frames(output)
                found["State"].update(Status="exited", Running=False, ExitCode=code, FinishedAt=stamp(at))
                found["State"].update(self.runner_state)

    def _inspect(self, _request: httpx.Request, _body: bytes, identity: str) -> httpx.Response:
        found = self.containers.get(identity)
        if found is None:
            return httpx.Response(404, json={"message": f"No such container: {identity}"})
        self._settle(found)
        return httpx.Response(200, json={k: v for k, v in found.items() if k not in ("log", "ends")})

    def _start(self, _request: httpx.Request, _body: bytes, identity: str) -> httpx.Response:
        found = self.containers[identity]
        payload = next(p for p in self.created if p["Labels"] is found["Config"]["Labels"])
        now = self.now()
        missing = payload["Entrypoint"][0] if payload["Entrypoint"] else ""
        if missing in self.lacks.get(payload["Image"], set()):
            words = f'exec: "{missing}": executable file not found in $PATH'
            found["State"].update(ExitCode=127, Error=words)
            return httpx.Response(400, json={"message": f"failed to create task for container: {words}"})
        found["State"].update(Status="running", Running=True, StartedAt=stamp(now))
        if payload["Labels"]["embry0.role"] == payloads.RUNNER_ROLE:
            if self.runner_ends is not None:
                code, output, seconds = self.runner_ends
                found["ends"] = (code, output, now + timedelta(seconds=seconds))
            if self.leaves is not None:
                self.leaves(self)
        else:
            if "timeout" in self.lacks.get(payload["Image"], set()) and payload["Entrypoint"][2] == payloads.PROBE:
                count = len(payload["Entrypoint"][4:]) // 2
                said_closed = [f"embry0-probe {n} closed" for n in range(count)]
                found["log"] = frames("\n".join([*said_closed, f"embry0-probed {count}", ""]).encode())
                found["State"].update(Status="exited", Running=False, ExitCode=0, FinishedAt=stamp(now))
                return httpx.Response(204)
            code, said = (self.helper and self.helper(payload)) or self._help(payload)
            found["log"] = frames(said.encode())
            found["State"].update(Status="exited", Running=False, ExitCode=code, FinishedAt=stamp(now))
        return httpx.Response(204)

    def _help(self, payload: dict[str, Any]) -> tuple[int, str]:
        script, args = payload["Entrypoint"][2], payload["Entrypoint"][4:]
        if script == payloads.CHECKOUT:
            self.work.add(args[0])
            return 0, f"embry0-head {args[1]}\n"
        if script == payloads.CLEAN:
            if "work" not in self.stuck:
                self.work.clear()
            return 0, f"embry0-left {len(self.work)}\n"
        assert script == payloads.PROBE, script
        targets = [f"{host}:{port}" for host, port in zip(args[::2], args[1::2], strict=True)]
        lines = [f"embry0-probe {n} {'open' if t in self.reaches else 'closed'}" for n, t in enumerate(targets)]
        return 0, "\n".join([*reversed(lines), f"embry0-probed {len(targets)}", ""])

    def _kill(self, _request: httpx.Request, _body: bytes, identity: str) -> httpx.Response:
        found = self.containers.get(identity)
        if found is None:
            return httpx.Response(404, json={"message": "No such container"})
        self._settle(found)
        if not found["State"]["Running"]:
            return httpx.Response(409, json={"message": f"container {identity} is not running"})
        if "kill" not in self.stuck:
            found["State"].update(Status="exited", Running=False, ExitCode=137, FinishedAt=stamp(self.now()))
        return httpx.Response(204)

    def _still_removing(self, name: str) -> bool:
        if self.removing.get(name, 0) <= 0:
            return False
        self.removing[name] -= 1
        return True

    def _remove(self, _request: httpx.Request, _body: bytes, identity: str) -> httpx.Response:
        if self._still_removing(identity):
            return httpx.Response(409, json={"message": f"removal of container {identity} is already in progress"})
        if identity in self.stuck:
            return httpx.Response(500, json={"message": "device or resource busy"})
        if self.containers.pop(identity, None) is None:
            return httpx.Response(404, json={"message": "No such container"})
        return httpx.Response(204)

    def _put(self, request: httpx.Request, body: bytes, _identity: str) -> httpx.Response:
        if request.headers.get("content-type") != "application/x-tar":
            return httpx.Response(400, json={"message": "unsupported Content-Type for an archive"})
        try:
            with tarfile.open(fileobj=io.BytesIO(body), mode="r|") as tar:
                assert tar.next() is not None
        except tarfile.TarError as exc:
            return httpx.Response(500, json={"message": f"Error processing tar file(exit status 1): {exc}"})
        self.archives.append((request.url.params["path"], body))
        return httpx.Response(200)

    def _archive(self, _request: httpx.Request, _body: bytes, _identity: str) -> httpx.Response:
        if not self.out:
            return httpx.Response(404, json={"message": "Could not find the file"})
        return httpx.Response(200, content=tar_of(self.out))

    def _logs(self, _request: httpx.Request, _body: bytes, identity: str) -> httpx.Response:
        return httpx.Response(200, content=self.containers[identity]["log"])

    def _image(self, _request: httpx.Request, _body: bytes, name: str) -> httpx.Response:
        for image in self.images:
            if name == image["Id"] or name in image["RepoTags"]:
                return httpx.Response(200, json=image)
        return httpx.Response(404, json={"message": f"No such image: {name}"})

    def _save(self, _request: httpx.Request, _body: bytes, name: str) -> httpx.Response:
        if name not in self.saved:
            return httpx.Response(404, json={"message": f"reference does not exist: {name}"})
        return httpx.Response(200, content=self.saved[name])

    def _load(self, _request: httpx.Request, body: bytes) -> httpx.Response:
        """As the daemon does: every image of the manifest, with its names, each layer checked against its
        configuration; and status 200 with the failure in the body."""
        try:
            with tarfile.open(fileobj=io.BytesIO(body)) as tar:
                held = {entry.name: tar.extractfile(entry).read() for entry in tar if entry.isreg()}  # type: ignore[union-attr]
            for listed in json.loads(held["manifest.json"]):
                config = held[listed["Config"]]
                layers = [f"sha256:{hashlib.sha256(held[at]).hexdigest()}" for at in listed["Layers"]]
                if layers != json.loads(config)["rootfs"]["diff_ids"] or "load" in self.stuck:
                    raise ValueError("invalid diffID")
                identity = f"sha256:{hashlib.sha256(config).hexdigest()}"
                self.images.append({"Id": identity, "RepoTags": list(listed["RepoTags"] or []), "RepoDigests": []})
        except (KeyError, ValueError, tarfile.TarError) as exc:
            return httpx.Response(200, json={"errorDetail": {"message": str(exc)}})
        return httpx.Response(200, json={"stream": "Loaded\n"})

    def _tag(self, request: httpx.Request, _body: bytes, name: str) -> httpx.Response:
        image = next(i for i in self.images if i["Id"] == name)
        image["RepoTags"].append(f"{request.url.params['repo']}:{request.url.params['tag']}")
        return httpx.Response(201)

    def _untag(self, _request: httpx.Request, _body: bytes, name: str) -> httpx.Response:
        for image in list(self.images):
            if name in image["RepoTags"]:
                image["RepoTags"].remove(name)
                if not image["RepoTags"]:  # as the daemon does: the last name gone, the image goes
                    self.images.remove(image)
                return httpx.Response(200, json=[])
            if name == image["Id"]:
                if any(other.get("ParentId") == name for other in self.images):
                    return httpx.Response(409, json={"message": "image has dependent child images"})
                self.images.remove(image)
                return httpx.Response(200, json=[])
        return httpx.Response(404, json={"message": f"No such image: {name}"})

    def _drop_network(self, _request: httpx.Request, _body: bytes, identity: str) -> httpx.Response:
        self.networks = [n for n in self.networks if n["Id"] != identity]
        return httpx.Response(204)

    def _create_volume(self, _request: httpx.Request, body: bytes) -> httpx.Response:
        asked = json.loads(body)
        self.volumes[asked["Name"]] = {**asked, "Options": None}
        return httpx.Response(201, json=self.volumes[asked["Name"]])

    def _volume(self, _request: httpx.Request, _body: bytes, name: str) -> httpx.Response:
        found = self.volumes.get(name)
        return httpx.Response(200, json=found) if found else httpx.Response(404, json={"message": "no such volume"})

    def _drop_volume(self, _request: httpx.Request, _body: bytes, name: str) -> httpx.Response:
        if name in self.stuck:
            return httpx.Response(409, json={"message": "volume is in use"})
        return httpx.Response(204 if self.volumes.pop(name, None) else 404, json=None)

    def _drop_plugin(self, _request: httpx.Request, _body: bytes, identity: str) -> httpx.Response:
        self.plugins = [p for p in self.plugins if p["Id"] != identity]
        return httpx.Response(200, json={})

    def _prune(self, _request: httpx.Request, _body: bytes) -> httpx.Response:
        self.build_cache = []
        return httpx.Response(200, json={"CachesDeleted": None, "SpaceReclaimed": 0})

    def _leave_swarm(self, _request: httpx.Request, _body: bytes) -> httpx.Response:
        self.info["Swarm"] = {"LocalNodeState": "inactive"}
        return httpx.Response(200)
