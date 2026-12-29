"""The ``github_workflow`` backend against a mocked GitHub (spec 2026-12-10, sections 6, 7, 11 and 13).

Every HTTP shape the fake answers is GitHub's REST API as the spec section named in each test describes it; what a
mock cannot prove (the live response shapes, the App's token in the workflow) is left to one live run. The verify
token is built at runtime and checked to appear nowhere but the ``Authorization`` header.
"""

from __future__ import annotations

import asyncio
import io
import json
import os
import re
import stat
import zipfile
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest

from embry0.services.credentials.resolver import (
    CredentialMissingError,
    CredentialUnavailableError,
    ResolvedCredential,
)
from embry0.settings.sections.verification_runs import VERIFICATION_RUNS
from embry0.workflows.verification_runs.backend import (
    Cancelled,
    Exited,
    NoVerdict,
    Queued,
    RunHandle,
    Running,
    RunRequest,
    TimedOut,
    command_digest,
    new_run_id,
)
from embry0.workflows.verification_runs.github_workflow import (
    ARTIFACT_MAX_BYTES,
    ENTRIES_MAX,
    FULL_ENDS_KEPT,
    INPUTS,
    GitHubWorkflowBackend,
    workflow_problem,
)

HEAD = "0123456789abcdef0123456789abcdef01234567"
VERIFY = "acme/verify"
TARGET = "acme/backend"
BLOB = "https://blob.invalid/result.zip"
#: The verify token, built at runtime so no literal of a token's shape is in the tree.
TOKEN = "-".join(["verify", "token", "for", "tests"])
FORGE_TOKEN = "-".join(["forge", "token", "for", "tests"])
LOGIN = "verify-bot"


def _settings(**over: Any) -> Any:
    values: dict[str, Any] = {
        "command": "bash scripts/gate.sh",
        "workflow_repository": VERIFY,
        "status_context": "ci/gate",
        **over,
    }
    return VERIFICATION_RUNS.validate(values)


def _request(run_id: str | None = None, **over: Any) -> RunRequest:
    return RunRequest(
        run_id=run_id or new_run_id(),
        job_id="job-1",
        repo=TARGET,
        forge="github",
        branch="embry0/fix-rounding",
        base_branch="main",
        head_sha=HEAD,
        pr_number=42,
        settings=_settings(**over),
    )


def _credential(secret: str, credential_id: str = "cred-1") -> ResolvedCredential:
    return ResolvedCredential(
        id=credential_id,
        kind="forge_token",
        provider="github",
        host="github.com",
        label="verify",
        secret=secret,
        git_author_name=None,
        git_author_email=None,
        source="registry",
        trace=(),
    )


@dataclass
class Resolver:
    """The credential resolver: the verify token for the target (section 6), and the target's own forge token."""

    missing: bool = False
    #: The verify credential's id: another one stands in when the repository's own is quarantined or unbound.
    verify_id: str = "cred-1"

    async def resolve_verify(self, repo: str, forge: str, *, job_id: str = "") -> ResolvedCredential:
        if self.missing:
            raise CredentialMissingError(f"no verify credential for {repo}: bind one (role verify)")
        return _credential(TOKEN, self.verify_id)

    async def resolve_forge(self, repo: str, forge: str, **_: Any) -> ResolvedCredential:
        return _credential(FORGE_TOKEN)


@dataclass
class Unreadable(Resolver):
    """A registry that cannot be read (CredentialUnavailableError), until ``unreadable`` is cleared."""

    unreadable: bool = True

    async def resolve_verify(self, repo: str, forge: str, *, job_id: str = "") -> ResolvedCredential:
        if self.unreadable:
            raise CredentialUnavailableError("the credential registry could not be read")
        return await super().resolve_verify(repo, forge, job_id=job_id)


@dataclass
class Health:
    reported: list[tuple[str, str]] = field(default_factory=list)

    async def report(self, credential_id: str, code: str, **_: Any) -> None:
        self.reported.append((credential_id, str(code)))


@dataclass
class Repos:
    registered: set[str] = field(default_factory=set)

    async def registered_as(self, repo: str) -> str | None:
        return repo if repo.lower() in self.registered else None


@dataclass
class Pins:
    """The GitHub id kept for each verify repository's slug (the verification runs' repository, in production)."""

    kept: dict[str, int] = field(default_factory=dict)

    async def keep_verify_repository(self, repo: str, github_id: int) -> int:
        return self.kept.setdefault(repo.lower(), github_id)

    async def kept_verify_repository(self, repo: str) -> int | None:
        return self.kept.get(repo.lower())


def _zip(files: dict[str, bytes], *, mode: int | None = None) -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, data in files.items():
            info = zipfile.ZipInfo(name)
            info.compress_type = zipfile.ZIP_DEFLATED
            if mode is not None and name.startswith("out/"):
                info.external_attr = mode << 16
            archive.writestr(info, data)
    return out.getvalue()


def _result(request: RunRequest, **over: Any) -> bytes:
    body = {
        "schema": 1,
        "run_id": request.run_id,
        "sha": request.head_sha,
        "exit_code": 0,
        "tail": "all green\n",
        "command_digest": command_digest(request.command),
        **over,
    }
    return json.dumps(body).encode()


@dataclass
class GitHub:
    """GitHub's REST API as sections 7.2 to 7.6 and 11 use it, recording every request."""

    requests: list[httpx.Request] = field(default_factory=list)
    dispatch: httpx.Response = field(default_factory=lambda: httpx.Response(204))
    runs: list[dict[str, Any]] = field(default_factory=list)
    run: dict[str, Any] = field(default_factory=dict)
    etag: str = '"run-etag-1"'
    artifacts: list[dict[str, Any]] | None = None
    archive: bytes = b""
    jobs: list[dict[str, Any]] = field(default_factory=lambda: [{"name": "run", "conclusion": "success"}])
    cancel_status: int = 202
    repo: dict[str, Any] = field(
        default_factory=lambda: {"id": 2, "private": True, "owner": {"login": "acme", "id": 10}}
    )
    target: dict[str, Any] = field(default_factory=lambda: {"id": 1, "owner": {"login": "acme", "id": 10}})
    workflow: dict[str, Any] = field(default_factory=lambda: {"state": "active"})
    workflow_text: str = ""
    status_for: dict[str, int] = field(default_factory=dict)
    #: Repositories readable by id though the verify repository's name now names another (renamed, transferred).
    by_id: dict[int, dict[str, Any]] = field(default_factory=dict)
    #: Other names GitHub answers for, by the id each names (a renamed verify repository's new name).
    named: dict[str, int] = field(default_factory=dict)

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path
        for prefix, status in self.status_for.items():
            if path.startswith(prefix):
                return httpx.Response(status, json={"message": "refused"})
        for name, rid in self.named.items():
            if path == f"/repos/{name}" or path.startswith(f"/repos/{name}/"):
                path = f"/repositories/{rid}" + path[len(f"/repos/{name}") :]
        by_id = re.match(r"^/repositories/(\d+)(/.*)?$", path)
        if by_id:
            # GitHub's routes by repository id: the repository with that id, whatever its name now.
            known = self.by_id.get(int(by_id[1])) or (self.repo if self.repo.get("id") == int(by_id[1]) else None)
            if known is None:
                return httpx.Response(404, json={"message": "Not Found"})
            if not by_id[2]:
                return httpx.Response(200, json=known)
            path = f"/repos/{VERIFY}{by_id[2]}"
        if str(request.url) == BLOB:
            return httpx.Response(200, content=self.archive)
        if path == "/user":
            return httpx.Response(200, json={"login": LOGIN})
        if path == f"/repos/{VERIFY}/actions/workflows/verify.yml/dispatches":
            return self.dispatch
        if path == f"/repos/{VERIFY}/actions/workflows/verify.yml/runs":
            return httpx.Response(200, json={"total_count": len(self.runs), "workflow_runs": self.runs})
        if path.startswith(f"/repos/{VERIFY}/actions/runs/") and path.endswith("/artifacts"):
            listed = (
                self.artifacts
                if self.artifacts is not None
                else [{"id": 77, "name": "verification-result", "size_in_bytes": len(self.archive), "expired": False}]
            )
            return httpx.Response(200, json={"total_count": len(listed), "artifacts": listed})
        if path == f"/repos/{VERIFY}/actions/artifacts/77/zip":
            return httpx.Response(302, headers={"Location": BLOB})
        if path.startswith(f"/repos/{VERIFY}/actions/runs/") and path.endswith("/jobs"):
            return httpx.Response(200, json={"total_count": len(self.jobs), "jobs": self.jobs})
        if path.startswith(f"/repos/{VERIFY}/actions/runs/") and (
            path.endswith("/cancel") or path.endswith("/force-cancel")
        ):
            return httpx.Response(self.cancel_status, json={})
        if path.startswith(f"/repos/{VERIFY}/actions/runs/"):
            if request.headers.get("If-None-Match") == self.etag:
                return httpx.Response(304)
            return httpx.Response(200, json=self.run, headers={"ETag": self.etag})
        if path == f"/repos/{VERIFY}":
            return httpx.Response(200, json=self.repo)
        if path == f"/repos/{TARGET}":
            return httpx.Response(200, json=self.target)
        if path == f"/repos/{VERIFY}/actions/workflows/verify.yml":
            return httpx.Response(200, json=self.workflow)
        if path == f"/repos/{VERIFY}/contents/.github/workflows/verify.yml":
            return httpx.Response(200, text=self.workflow_text)
        return httpx.Response(404, json={"message": "Not Found"})

    def sent(self, method: str, suffix: str) -> list[httpx.Request]:
        return [r for r in self.requests if r.method == method and r.url.path.endswith(suffix)]


@dataclass
class Clock:
    at: datetime = datetime(2026, 12, 19, 12, 0, tzinfo=UTC)

    def now(self) -> datetime:
        return self.at


def _backend(github: GitHub, **over: Any) -> tuple[GitHubWorkflowBackend, Clock]:
    clock = Clock()
    transport = httpx.MockTransport(github.handler)
    backend = GitHubWorkflowBackend(
        credentials=over.pop("credentials", Resolver()),
        health=over.pop("health", None),
        repos=over.pop("repos", None),
        http=httpx.AsyncClient(transport=transport),
        download=httpx.AsyncClient(transport=transport),
        now=clock.now,
        **over,
    )
    return backend, clock


def _ours(request: RunRequest, run_id: int = 501, **over: Any) -> dict[str, Any]:
    """A workflow run as GitHub lists it (7.3): embry0's run name, workflow, branch, event and actor."""
    return {
        "id": run_id,
        "display_title": f"verify {TARGET}@{HEAD} ({request.run_id})",
        "path": ".github/workflows/verify.yml",
        "head_branch": "main",
        "event": "workflow_dispatch",
        "actor": {"login": LOGIN},
        "html_url": f"https://github.invalid/{VERIFY}/actions/runs/{run_id}",
        **over,
    }


# --- 7.2: dispatch --------------------------------------------------------------------------------------------------


async def test_a_dispatch_sends_the_eight_inputs_and_no_credential_value() -> None:
    """7.2: ``POST …/actions/workflows/{file}/dispatches`` with the ref, ``return_run_details`` and the eight inputs, the
    timeout a number; the verify token travels in the ``Authorization`` header alone (section 6)."""
    github = GitHub()
    backend, _clock = _backend(github)
    request = _request()
    await backend.start(request)
    (sent,) = github.sent("POST", "/dispatches")
    body = json.loads(sent.content)
    assert (body["ref"], body["return_run_details"]) == ("main", True), body
    assert tuple(sorted(body["inputs"])) == tuple(sorted(INPUTS)), body["inputs"]
    assert body["inputs"] == {
        "repository": TARGET,
        "sha": HEAD,
        "branch": "embry0/fix-rounding",
        "base": "main",
        "pr": "42",
        "run_id": request.run_id,
        "command": "bash scripts/gate.sh",
        "timeout_minutes": 60,
    }, body["inputs"]
    assert TOKEN not in sent.content.decode(), "the verify token is in the dispatch body"
    assert sent.headers["Authorization"] == f"Bearer {TOKEN}"
    assert sent.headers["X-GitHub-Api-Version"] == "2022-11-28"


async def test_a_dispatch_answered_with_the_run_s_id_adopts_it_at_once() -> None:
    """7.3, primary: a dispatch answered with ``workflow_run_id`` (``return_run_details``) is that run."""
    url = f"https://github.invalid/{VERIFY}/actions/runs/9001"
    github = GitHub(dispatch=httpx.Response(200, json={"workflow_run_id": 9001, "run_url": "x", "html_url": url}))
    backend, _clock = _backend(github)
    request = _request()
    handle = await backend.start(request)
    assert handle == RunHandle(request.run_id, "9001", url), handle


async def test_a_dispatch_answered_204_is_a_run_found_later() -> None:
    """7.3, fallback: an older server answers 204 and no id: the run exists and is not found yet."""
    backend, _clock = _backend(GitHub(dispatch=httpx.Response(204)))
    request = _request()
    assert await backend.start(request) == RunHandle(request.run_id), "a 204 is a run not found yet"


async def test_a_dispatch_answered_5xx_is_sent_once_and_found_later() -> None:
    """7.2: a dispatch GitHub may have taken (a 502) is never sent again, since a second is a second run: the run is
    one not found yet, which ``find`` adopts if it exists."""
    github = GitHub(dispatch=httpx.Response(502))
    backend, _clock = _backend(github)
    request = _request()
    handle = await backend.start(request)
    assert (handle, len(github.sent("POST", "/dispatches"))) == (RunHandle(request.run_id), 1), github.requests


async def test_a_refused_dispatch_gives_no_verdict() -> None:
    """A dispatch GitHub refuses (422: a ref or input it does not take) starts nothing: ``backend_down``."""
    backend, _clock = _backend(GitHub(dispatch=httpx.Response(422, json={"message": "Unexpected inputs"})))
    answer = await backend.start(_request())
    assert isinstance(answer, NoVerdict) and answer.reason == "backend_down", answer
    assert "Unexpected inputs" in answer.detail


async def test_no_verify_credential_starts_nothing() -> None:
    """Section 6: with no verify credential, never a guessed one, the run is ``no_verify_credential``."""
    github = GitHub()
    backend, _clock = _backend(github, credentials=Resolver(missing=True))
    answer = await backend.start(_request())
    assert isinstance(answer, NoVerdict) and answer.reason == "no_verify_credential", answer
    assert github.requests == [], "a request went out with no credential"


async def test_a_401_quarantines_the_verify_credential() -> None:
    """Section 6: ``CredentialHealth`` quarantines a verify credential GitHub refuses with 401, as for forge tokens."""
    health = Health()
    backend, _clock = _backend(GitHub(dispatch=httpx.Response(401, json={"message": "Bad credentials"})), health=health)
    answer = await backend.start(_request())
    assert isinstance(answer, NoVerdict) and answer.reason == "no_verify_credential", answer
    assert health.reported == [("cred-1", "ERR_AUTH_REJECTED")], health.reported


async def test_a_gitlab_repository_is_refused() -> None:
    """The backend verifies GitHub repositories only."""
    backend, _clock = _backend(GitHub())
    request = _request()
    answer = await backend.start(RunRequest(**{**request.__dict__, "forge": "gitlab"}))
    assert isinstance(answer, NoVerdict) and answer.reason == "forge_unsupported", answer


@pytest.mark.parametrize(
    ("case", "reason"),
    [
        ("public", "verify_repository_refused"),
        ("internal", "verify_repository_refused"),
        ("visibility public", "verify_repository_refused"),
        ("another owner", "verify_repository_refused"),
        ("the target", "verify_repository_refused"),
        ("a job's repository", "verify_repository_refused"),
        ("the kept repository gone", "backend_down"),
        ("unreadable", "backend_down"),
        ("the target unreadable", "backend_down"),
        ("credential refused", "no_verify_credential"),
    ],
)
async def test_start_checks_the_verify_repository_before_every_dispatch(case: str, reason: str) -> None:
    """Section 11's check of the verify repository is made before each dispatch, not only on readiness: a check that
    fails, or cannot be made, sends nothing and ends the run in the reason readiness names (spec 11: a check's reason
    is the error a run would end in)."""
    github = GitHub(dispatch=httpx.Response(200, json={"workflow_run_id": 900}))
    repos, pins, health = Repos(), Pins(), Health()
    if case == "public":
        github.repo = {**github.repo, "private": False}
    elif case == "internal":  # GitHub reports an internal repository as private, with its visibility
        github.repo = {**github.repo, "private": True, "visibility": "internal"}
    elif case == "visibility public":
        github.repo = {**github.repo, "private": True, "visibility": "public"}
    elif case == "the kept repository gone":
        pins.kept[VERIFY] = 3  # the repository first checked under this name, since deleted: nothing answers its id
    elif case == "credential refused":
        github.status_for = {f"/repos/{VERIFY}": 401}
    elif case == "another owner":
        github.repo = {**github.repo, "owner": {"login": "acme", "id": 11}}
    elif case == "the target":
        github.repo = {**github.repo, "id": 1}
    elif case == "a job's repository":
        repos.registered.add(VERIFY)
    elif case == "unreadable":
        github.status_for = {f"/repos/{VERIFY}": 404}
    elif case == "the target unreadable":
        github.status_for = {f"/repos/{TARGET}": 404}
    backend, _clock = _backend(github, repos=repos, pins=pins, health=health)
    answer = await backend.start(_request())
    assert isinstance(answer, NoVerdict) and answer.reason == reason, f"{case}: {answer}"
    assert github.sent("POST", "/dispatches") == [], f"{case}: dispatched all the same"
    if case == "the kept repository gone":
        assert "give its replacement another name" in answer.detail, answer.detail
    if case == "credential refused":
        assert health.reported == [("cred-1", "ERR_AUTH_REJECTED")], health.reported


async def test_a_private_verify_repository_passes_with_or_without_its_visibility() -> None:
    """A server that reports ``visibility: private``, and one that reports no visibility, both dispatch."""
    for repo in ({"visibility": "private"}, {}):
        github = GitHub(dispatch=httpx.Response(200, json={"workflow_run_id": 900}))
        github.repo = {"id": 2, "private": True, "owner": {"login": "acme", "id": 10}, **repo}
        backend, _clock = _backend(github, repos=Repos())
        assert isinstance(await backend.start(_request()), RunHandle), repo


async def test_the_slug_keeps_the_repository_first_checked_and_every_read_and_dispatch_goes_to_it() -> None:
    """Section 17: a slug can come to name another repository (a rename or transfer frees it); the GitHub id cannot.
    The first check before a dispatch that passes keeps the id for the slug, for every verify credential; from then on
    every call goes to that id (GitHub's /repositories/{id} routes): the check, the dispatch, the runs listing ``find``
    reads, the run, its artifacts, the artifact's zip, its jobs and its cancel, and readiness's workflow reads."""
    original = {"id": 2, "private": True, "visibility": "private", "owner": {"login": "acme", "id": 10}}
    github = GitHub(
        dispatch=httpx.Response(200, json={"workflow_run_id": 900}), repo=dict(original), workflow_text=WORKFLOW
    )
    pins, resolver = Pins(), Resolver()
    backend, _clock = _backend(github, repos=Repos(), pins=pins, credentials=resolver)
    request = _request()
    first = await backend.start(request)
    assert isinstance(first, RunHandle), f"the first dispatch was refused: {first}"
    assert pins.kept == {VERIFY: 2}, pins.kept
    checked = len(github.requests)  # the first check read the name: nothing after it may
    resolver.verify_id = "cred-owner"  # the repository's own verify credential quarantined: the owner's stands in
    second = _request()
    assert isinstance(await backend.start(second), RunHandle), "the kept repository was refused for a stand-in"
    github.runs = [_ours(request, 900)]
    found = await backend.find(request)
    assert isinstance(found, RunHandle) and found.external_id == "900", f"find did not adopt the run: {found}"
    await backend.cancel(request, RunHandle(request.run_id, "900"))
    github.run = {"id": 900, "status": "completed", "conclusion": "success"}
    github.etag = '"run-etag-ended"'
    github.archive = _zip({"result.json": _result(request)})
    answer = await backend.poll(request, RunHandle(request.run_id, "900"))
    assert isinstance(answer, Exited) and answer.exit_code == 0, answer
    checks = await backend.readiness(TARGET, "github", _settings())
    assert [c.ok for c in checks] == [True, True], checks
    after = [r.url.path for r in github.requests[checked:]]
    assert [p for p in after if p.startswith(f"/repos/{VERIFY}")] == [], (
        f"read by the name once an id was kept: {after}"
    )
    for route in (
        "/dispatches",
        "/actions/workflows/verify.yml/runs",
        "/actions/runs/900",
        "/artifacts",
        "/zip",
        "/jobs",
        "/cancel",
        "/actions/workflows/verify.yml",
        "/contents/.github/workflows/verify.yml",
    ):
        assert any(p.startswith("/repositories/2/") and p.endswith(route) for p in after), f"no {route} by id: {after}"


async def test_a_renamed_kept_repository_runs_nothing_until_the_setting_names_it() -> None:
    """S-d: the kept repository renamed (and another taking its old name) is never dispatched to, the one that took
    the name never read: start and readiness refuse, naming the new name to set, since every other part of embry0
    knows a verify repository by the name its settings give. Set to the new name, the same repository runs again."""
    original = {"id": 2, "private": True, "visibility": "private", "owner": {"login": "acme", "id": 10}}
    github = GitHub(dispatch=httpx.Response(200, json={"workflow_run_id": 900}), repo=dict(original))
    github.repo["full_name"] = VERIFY
    pins = Pins()
    backend, _clock = _backend(github, repos=Repos(), pins=pins)
    assert isinstance(await backend.start(_request()), RunHandle)
    github.by_id = {2: {**original, "full_name": "acme/verify-old"}}
    github.repo = {**original, "id": 7, "full_name": VERIFY}  # another private repository of the owner, the old name
    refused = await backend.start(_request())
    assert isinstance(refused, NoVerdict) and refused.reason == "verify_repository_refused", refused
    assert "acme/verify is now acme/verify-old: set workflow_repository" in refused.detail, refused.detail
    checks = await backend.readiness(TARGET, "github", _settings())
    assert [(c.name, c.ok, c.reason) for c in checks] == [("verify_repository", False, "verify_repository_refused")]
    assert len(github.sent("POST", "/dispatches")) == 1, "a dispatch went out after the rename"
    impostor = [r.url.path for r in github.requests if r.url.path.startswith("/repositories/7")]
    assert impostor == [], impostor
    github.named = {"acme/verify-old": 2}
    moved = await backend.start(_request(workflow_repository="acme/verify-old"))
    assert isinstance(moved, RunHandle), f"the setting names the new name and the repository was refused: {moved}"
    assert pins.kept["acme/verify-old"] == 2, pins.kept


async def test_a_kept_repository_s_name_is_compared_as_github_compares_names() -> None:
    """Letter case aside: a setting written ``Acme/Verify`` names the repository GitHub calls ``acme/verify``."""
    github = GitHub(dispatch=httpx.Response(200, json={"workflow_run_id": 900}))
    github.repo = {**github.repo, "full_name": VERIFY}
    backend, _clock = _backend(github, repos=Repos(), pins=Pins(kept={VERIFY: 2}))
    answer = await backend.start(_request(workflow_repository="Acme/Verify"))
    assert isinstance(answer, RunHandle), f"a name in other letter case read as a rename: {answer}"


@pytest.mark.parametrize("call", ["dispatch", "runs listing"])
async def test_an_id_route_github_refuses_is_never_tried_again_by_the_name(call: str) -> None:
    """No name fallback on the dispatch or the runs listing: with an id kept, the name may name another repository,
    so an id route GitHub refuses (404) refuses the start, or the find, and nothing is sent by the name, which here
    would answer."""
    github = GitHub(dispatch=httpx.Response(200, json={"workflow_run_id": 900}))
    request = _request()
    github.runs = [_ours(request, 900)]
    refused = "dispatches" if call == "dispatch" else "runs"
    github.status_for = {f"/repositories/2/actions/workflows/verify.yml/{refused}": 404}
    backend, _clock = _backend(github, repos=Repos(), pins=Pins(kept={VERIFY: 2}))
    if call == "dispatch":
        answer = await backend.start(request)
        assert isinstance(answer, NoVerdict) and answer.reason == "backend_down", answer
    else:
        with pytest.raises(RuntimeError, match="HTTP 404"):
            await backend.find(request)
    by_name = [r.url.path for r in github.requests if r.url.path.startswith(f"/repos/{VERIFY}")]
    assert by_name == [], f"the {call} was tried again by the name: {by_name}"


@pytest.mark.parametrize("status", [301, 307, 308])
async def test_a_redirect_before_any_id_is_kept_says_the_repository_was_renamed(status: int) -> None:
    github = GitHub(status_for={f"/repos/{VERIFY}": status})
    backend, _clock = _backend(github, repos=Repos(), pins=Pins())
    answer = await backend.start(_request())
    assert isinstance(answer, NoVerdict) and "renamed or transferred" in answer.detail, answer


async def test_a_dispatch_goes_to_the_id_just_checked_before_any_is_kept() -> None:
    """The first dispatch is sent to the id its own check read, not to the name a second time."""
    github = GitHub(dispatch=httpx.Response(200, json={"workflow_run_id": 900}))
    backend, _clock = _backend(github, repos=Repos(), pins=Pins())
    answer = await backend.start(_request())
    sent = github.sent("POST", "/dispatches")
    assert len(sent) == 1, f"no dispatch: {answer}"
    assert sent[0].url.path == "/repositories/2/actions/workflows/verify.yml/dispatches", sent[0].url.path


async def test_a_check_whose_slug_another_check_kept_first_for_another_id_is_refused() -> None:
    """Two first checks at once: the one whose id was not the one kept (another process's commit came first) is not
    the repository kept for the name, and dispatches nothing."""
    github = GitHub(dispatch=httpx.Response(200, json={"workflow_run_id": 900}))

    class KeptFirst(Pins):
        async def keep_verify_repository(self, repo: str, github_id: int) -> int:
            return self.kept.setdefault(repo.lower(), 5)  # another check kept id 5 between the read and the keep

        async def kept_verify_repository(self, repo: str) -> int | None:
            return None  # nothing kept yet when this check began

    backend, _clock = _backend(github, repos=Repos(), pins=KeptFirst())
    answer = await backend.start(_request())
    assert isinstance(answer, NoVerdict) and answer.reason == "verify_repository_refused", answer
    assert "GitHub id 5" in answer.detail and github.sent("POST", "/dispatches") == [], answer


async def test_readiness_keeps_nothing() -> None:
    """Readiness, a read, checks the repository the name or the kept id points to, and records no id: the first
    dispatch does."""
    github = GitHub(workflow_text=WORKFLOW)
    pins = Pins()
    backend, _clock = _backend(github, repos=Repos(), pins=pins)
    checks = await backend.readiness(TARGET, "github", _settings())
    assert [c.ok for c in checks] == [True, True] and pins.kept == {}, (checks, pins.kept)


async def test_a_kept_repository_renamed_to_a_job_s_repository_is_refused() -> None:
    """A kept repository renamed to one embry0 now runs jobs on is never dispatched to (refused as renamed)."""
    github = GitHub(dispatch=httpx.Response(200, json={"workflow_run_id": 900}))
    github.by_id = {2: {**github.repo, "full_name": "acme/renamed"}}
    pins = Pins(kept={VERIFY: 2})
    backend, _clock = _backend(github, repos=Repos(registered={"acme/renamed"}), pins=pins)
    answer = await backend.start(_request())
    assert isinstance(answer, NoVerdict) and answer.reason == "verify_repository_refused", answer
    assert github.sent("POST", "/dispatches") == []


def test_a_refusal_for_private_false_says_not_private() -> None:
    """A repository GitHub reports ``private: false`` is "not private", whatever its visibility says."""
    github = GitHub(dispatch=httpx.Response(200, json={"workflow_run_id": 900}))
    github.repo = {**github.repo, "private": False, "visibility": "private"}
    backend, _clock = _backend(github, repos=Repos())
    answer = asyncio.run(backend.start(_request()))
    assert isinstance(answer, NoVerdict) and "is not private" in answer.detail, answer


async def test_a_refused_verify_repository_is_never_kept() -> None:
    """Only a check that passes keeps an id: a repository refused (public) does not become the one kept."""
    github = GitHub(dispatch=httpx.Response(200, json={"workflow_run_id": 900}))
    github.repo = {**github.repo, "private": False}
    pins = Pins()
    backend, _clock = _backend(github, repos=Repos(), pins=pins)
    await backend.start(_request())
    assert pins.kept == {}, pins.kept


async def test_a_check_github_does_not_answer_dispatches_nothing() -> None:
    """A check that cannot be made (GitHub unreachable while it is read) is no check passed: nothing is dispatched."""
    github = GitHub(dispatch=httpx.Response(200, json={"workflow_run_id": 900}))

    def handler(sent: httpx.Request) -> httpx.Response:
        if sent.url.path == f"/repos/{VERIFY}":
            raise httpx.ConnectError("unreachable", request=sent)
        return github.handler(sent)

    backend, _clock = _backend(github, repos=Repos())
    backend.http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    answer = await backend.start(_request())
    assert isinstance(answer, NoVerdict) and answer.reason == "backend_down", answer
    assert github.sent("POST", "/dispatches") == [], "dispatched with the verify repository unchecked"


async def test_the_check_is_made_again_for_every_dispatch() -> None:
    """Not cached: a verify repository made public between two runs refuses the second."""
    github = GitHub(dispatch=httpx.Response(200, json={"workflow_run_id": 900}))
    backend, _clock = _backend(github, repos=Repos())
    assert isinstance(await backend.start(_request()), RunHandle)
    github.repo = {**github.repo, "private": False}
    answer = await backend.start(_request())
    assert isinstance(answer, NoVerdict) and answer.reason == "verify_repository_refused", answer
    assert len(github.sent("POST", "/dispatches")) == 1, "the second run was dispatched"
    assert len(github.sent("GET", f"/repos/{VERIFY}")) == 2, "the verify repository was read once for two dispatches"


async def test_the_target_is_read_with_its_forge_credential_and_the_verify_repository_with_the_verify_one() -> None:
    """Section 6: the verify token sees nothing on the targets, so the owner check reads the target with its forge
    credential, and the verify repository with the verify credential."""
    github = GitHub(dispatch=httpx.Response(200, json={"workflow_run_id": 900}))
    backend, _clock = _backend(github, repos=Repos())
    await backend.start(_request())
    targets, verifies = github.sent("GET", f"/repos/{TARGET}"), github.sent("GET", f"/repos/{VERIFY}")
    assert (len(targets), len(verifies)) == (1, 1), f"before the dispatch: {len(targets)} target reads, {len(verifies)}"
    (target,), (verify,) = targets, verifies
    assert target.headers["Authorization"] == f"Bearer {FORGE_TOKEN}", "the target was read with the verify token"
    assert verify.headers["Authorization"] == f"Bearer {TOKEN}"


@pytest.mark.parametrize(
    "written",
    ["bash scripts/gate.sh\n\n", "bash scripts/gate.sh  \n", "\n\tbash scripts/gate.sh \t", "  bash scripts/gate.sh"],
    ids=["trailing-line-breaks", "trailing-spaces", "leading-blank-line-and-tabs", "leading-spaces"],
)
async def test_a_command_s_surrounding_whitespace_is_never_sent(written: str) -> None:
    """A ``command: |`` block ends in a line break, and no surrounding space, tab or line break means anything to
    ``bash -c``. They are dropped before the dispatch and before the digest, so a GitHub that trims what it is sent
    cannot make every result another command's."""
    github = GitHub()
    backend, _clock = _backend(github, repos=Repos())
    request = _request(command=written)
    await backend.start(request)
    (sent,) = github.sent("POST", "/dispatches")
    assert json.loads(sent.content)["inputs"]["command"] == "bash scripts/gate.sh", sent.content
    assert request.command_digest == command_digest("bash scripts/gate.sh"), "the digest is not the command sent's"


async def test_a_dispatch_left_unanswered_is_found_later_never_sent_again() -> None:
    """7.2: a dispatch sent with no answer (a read timeout) may have been taken: it is a run found later."""
    github = GitHub()

    def handler(sent: httpx.Request) -> httpx.Response:
        if sent.url.path.endswith("/dispatches"):
            github.requests.append(sent)
            raise httpx.ReadTimeout("no answer", request=sent)
        return github.handler(sent)

    backend, _clock = _backend(github, repos=Repos())
    backend.http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    request = _request()
    answer = await backend.start(request)
    assert answer == RunHandle(request.run_id), answer
    assert len(github.sent("POST", "/dispatches")) == 1, "a dispatch GitHub may have taken was sent again"


async def test_a_dispatch_answered_200_without_the_run_s_id_is_found_later() -> None:
    backend, _clock = _backend(GitHub(dispatch=httpx.Response(200, json={})), repos=Repos())
    request = _request()
    assert await backend.start(request) == RunHandle(request.run_id)


async def test_an_unreadable_registry_ends_a_run_only_before_its_dispatch() -> None:
    """A registry that cannot be read (a database error) before the dispatch ends the run, with nothing sent; on a
    run that may be live, find, poll and cancel raise instead, so the engine reads again at its next poll and a stop
    tries again (R1): no run is taken for ended while it still runs."""
    resolver = Unreadable()
    github = GitHub(run={"id": 501, "status": "in_progress"}, runs=[])
    backend, _clock = _backend(github, credentials=resolver, repos=Repos())
    request = _request()
    answer = await backend.start(request)
    assert isinstance(answer, NoVerdict) and answer.reason == "no_verify_credential", answer
    handle = RunHandle(request.run_id, "501")
    for call in (backend.poll(request, handle), backend.find(request), backend.cancel(request, handle)):
        with pytest.raises(CredentialUnavailableError):
            await call
    assert github.requests == [], "a request went out with no credential"
    resolver.unreadable = False
    assert await backend.poll(request, handle) == Running(), "the registry back, the live run is still running"


# --- 7.3 and section 17: finding the run -------------------------------------------------------------------------------


async def test_find_adopts_the_run_carrying_the_id_and_never_a_decoy() -> None:
    """7.3: the workflow's dispatched runs are listed on its branch, made since the dispatch less one minute (the run
    id's own time, which comes before the dispatch), and the one whose name carries the run id is adopted; a run
    carrying another id never is."""
    made = datetime(2026, 12, 19, 11, 30, 15, 250000, tzinfo=UTC)
    request = _request(new_run_id(now_ms=int(made.timestamp() * 1000)))
    other = _request()
    github = GitHub(runs=[_ours(other, 400), _ours(request, 501)])
    backend, _clock = _backend(github)
    handle = await backend.find(request)
    assert isinstance(handle, RunHandle) and handle.external_id == "501", handle
    (listed,) = github.sent("GET", "/actions/workflows/verify.yml/runs")
    assert dict(listed.url.params) == {
        "event": "workflow_dispatch",
        "branch": "main",
        "created": ">=2026-12-19T11:29:15Z",
        "per_page": "100",
    }, listed.url.params


async def test_two_runs_carrying_the_id_are_ambiguous() -> None:
    """7.3: two runs that both pass every check make the run ``run_ambiguous``: neither is adopted."""
    request = _request()
    backend, _clock = _backend(GitHub(runs=[_ours(request, 501), _ours(request, 502)]))
    answer = await backend.find(request)
    assert isinstance(answer, NoVerdict) and answer.reason == "run_ambiguous", answer


@pytest.mark.parametrize(
    "copy",
    [
        {"path": ".github/workflows/other.yml"},
        {"head_branch": "feature"},
        {"event": "push"},
        {"actor": {"login": "someone-else"}},
    ],
    ids=["workflow", "ref", "event", "actor"],
)
async def test_find_never_adopts_a_copy_someone_else_dispatched(copy: dict[str, Any]) -> None:
    """Section 17: a run carrying the id that is not of the workflow file, on ``workflow_ref``, dispatched, by the
    verify credential's login, is a copy: never adopted."""
    request = _request()
    backend, _clock = _backend(GitHub(runs=[_ours(request, 501, **copy)]))
    assert await backend.find(request) is None, f"a copy differing in {copy} was adopted"


# --- 7.3: waiting ------------------------------------------------------------------------------------------------------


async def test_a_poll_sends_its_last_etag_and_a_304_reads_as_before() -> None:
    """7.3: each poll is a conditional request with the last ETag; a 304 (which costs no rate limit) is the run as
    last read."""
    github = GitHub(run={"id": 501, "status": "in_progress"})
    backend, _clock = _backend(github)
    request = _request()
    handle = RunHandle(request.run_id, "501")
    first, second = await backend.poll(request, handle), await backend.poll(request, handle)
    reads = github.sent("GET", "/actions/runs/501")
    assert (first, second) == (Running(), Running()), (first, second)
    assert ("If-None-Match" not in reads[0].headers, reads[1].headers.get("If-None-Match")) == (True, github.etag)


@pytest.mark.parametrize("status", ["queued", "requested", "waiting", "pending"])
async def test_a_run_not_started_is_queued(status: str) -> None:
    backend, _clock = _backend(GitHub(run={"id": 501, "status": status}))
    request = _request()
    assert await backend.poll(request, RunHandle(request.run_id, "501")) == Queued()


@pytest.mark.parametrize("status", [404, 410])
async def test_a_run_gone_from_github_is_lost(status: int) -> None:
    backend, _clock = _backend(GitHub(status_for={f"/repos/{VERIFY}/actions/runs/501": status}))
    request = _request()
    answer = await backend.poll(request, RunHandle(request.run_id, "501"))
    assert isinstance(answer, NoVerdict) and answer.reason == "runner_lost", answer


# --- 7.4: reading the result -------------------------------------------------------------------------------------------


def _completed(
    request: RunRequest, *, conclusion: str = "success", archive: bytes | None = None, **over: Any
) -> GitHub:
    return GitHub(
        run={"id": 501, "status": "completed", "conclusion": conclusion},
        archive=_zip({"result.json": _result(request)}) if archive is None else archive,
        **over,
    )


async def test_a_passed_run_reads_its_result_through_the_redirect_without_the_credential() -> None:
    """7.4: the ``verification-result`` artifact is listed, its zip is a 302 to a short-lived URL read without the
    ``Authorization`` header, ``result.json`` and the files under ``out/`` are read, and the ``run`` job's conclusion
    agrees with the exit code. Every later poll answers the same end, and asks GitHub nothing."""
    request = _request()
    archive = _zip({"result.json": _result(request), "out/junit.xml": b"<testsuite/>", "out/notes.txt": b"ok"})
    github = _completed(request, archive=archive)
    backend, _clock = _backend(github)
    handle = RunHandle(request.run_id, "501")
    answer = await backend.poll(request, handle)
    assert isinstance(answer, Exited) and answer.exit_code == 0 and answer.output_tail == "all green\n", answer
    assert [(f.path, f.text) for f in answer.out_files] == [("junit.xml", "<testsuite/>"), ("notes.txt", "ok")]
    (blob,) = [r for r in github.requests if str(r.url) == BLOB]
    assert "Authorization" not in blob.headers, "the artifact's blob was read with the credential"
    asked = len(github.requests)
    again = await backend.poll(request, handle)
    assert again == answer and len(github.requests) == asked, f"an end was read again: {again}"


async def test_a_link_under_out_is_never_read() -> None:
    """8.2, step 6, as 7.4 reads it: only regular files under ``out/``; an entry the archive marks as a link is not."""
    request = _request()
    archive = _zip({"result.json": _result(request), "out/link": b"/etc/passwd"}, mode=stat.S_IFLNK | 0o777)
    backend, _clock = _backend(_completed(request, archive=archive))
    answer = await backend.poll(request, RunHandle(request.run_id, "501"))
    assert isinstance(answer, Exited) and answer.out_files == (), answer


async def test_the_files_under_out_are_kept_to_one_mib_in_all() -> None:
    """8.2, step 6, as 7.4 reads it: at most 1 MiB in all; a file past what is left is not read."""
    request = _request()
    big = b"x" * (700 * 1024)
    archive = _zip({"result.json": _result(request), "out/a.txt": big, "out/b.txt": big})
    backend, _clock = _backend(_completed(request, archive=archive))
    answer = await backend.poll(request, RunHandle(request.run_id, "501"))
    assert isinstance(answer, Exited) and [f.path for f in answer.out_files] == ["a.txt"], answer.out_files


async def test_a_failed_run_is_its_command_s_exit_code() -> None:
    request = _request()
    github = _completed(
        request,
        conclusion="failure",
        archive=_zip({"result.json": _result(request, exit_code=3, tail="2 tests failed\n")}),
        jobs=[{"name": "run", "conclusion": "failure"}],
    )
    backend, _clock = _backend(github)
    answer = await backend.poll(request, RunHandle(request.run_id, "501"))
    assert isinstance(answer, Exited) and (answer.exit_code, answer.output_tail) == (3, "2 tests failed\n"), answer


@pytest.mark.parametrize(
    ("said", "read"),
    [
        ("2026-12-10T10:00:07Z", datetime(2026, 12, 10, 10, 0, 7, tzinfo=UTC)),
        ("2026-12-10T10:00:07", None),
        ("soon", None),
        (None, None),
        (7, None),
    ],
)
async def test_an_end_says_when_its_job_started(said: Any, read: datetime | None) -> None:
    """A short run ends between two polls: its row's start is only here. An older end keeps it without its output."""
    request = _request()
    github = _completed(request, archive=_zip({"result.json": _result(request)}))
    github.jobs = [{"name": "run", "conclusion": "success", "started_at": said}]
    backend, _clock = _backend(github)
    for _ in range(2):
        answer = await backend.poll(request, RunHandle(request.run_id, "501"))
        assert isinstance(answer, Exited) and answer.started_at == read, answer
        for i in range(FULL_ENDS_KEPT):
            other = _request()
            github.archive = _zip({"result.json": _result(other)})
            await backend.poll(other, RunHandle(other.run_id, str(600 + i)))


def _bomb(result: bytes) -> bytes:
    """A valid result beside an entry that inflates past 32 MiB from a few KiB."""
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("result.json", result)
        archive.writestr("out/huge.bin", b"\0" * (33 * 1024 * 1024))
    return out.getvalue()


@pytest.mark.parametrize(
    ("case", "reason"),
    [
        ("another run", "result_mismatch"),
        ("another commit", "result_mismatch"),
        ("another command", "result_mismatch"),
        ("disagreeing job", "result_disagrees"),
        ("no run job", "result_disagrees"),
        ("no artifact", "result_missing"),
        ("expired artifact", "result_missing"),
        ("oversized artifact", "result_unreadable"),
        ("oversized blob", "result_unreadable"),
        ("traversing entry", "result_unreadable"),
        ("too many entries", "result_unreadable"),
        ("inflates too far", "result_unreadable"),
        ("not json", "result_unreadable"),
        ("not schema 1", "result_unreadable"),
        ("exit code out of range", "result_unreadable"),
        ("exit code true", "result_unreadable"),
        ("absolute entry", "result_unreadable"),
        ("backslash entry", "result_unreadable"),
        ("no tail", "result_unreadable"),
        ("no command digest", "result_mismatch"),
        ("run job cancelled", "result_disagrees"),
        ("two run jobs", "result_disagrees"),
        ("zip gone (404)", "result_missing"),
        ("zip gone (410)", "result_missing"),
    ],
)
async def test_a_result_that_cannot_be_trusted_gives_no_verdict(case: str, reason: str) -> None:
    """7.4, 13: a mismatched run id, commit or command (section 17), a disagreeing conclusion, a missing artifact, an
    oversized or traversing archive, and a result that is not schema 1 each give no verdict."""
    request = _request()
    files: dict[str, bytes] = {"result.json": _result(request)}
    github = _completed(request)
    if case == "another run":
        files["result.json"] = _result(request, run_id=new_run_id())
    elif case == "another commit":
        files["result.json"] = _result(request, sha="f" * 40)
    elif case == "another command":
        files["result.json"] = _result(request, command_digest=command_digest("true"))
    elif case == "disagreeing job":
        github.jobs = [{"name": "run", "conclusion": "failure"}]
    elif case == "no run job":
        github.jobs = [{"name": "fetch", "conclusion": "success"}]
    elif case == "no artifact":
        github.artifacts = []
    elif case == "expired artifact":
        github.artifacts = [{"id": 77, "name": "verification-result", "size_in_bytes": 10, "expired": True}]
    elif case == "oversized artifact":
        github.artifacts = [{"id": 77, "name": "verification-result", "size_in_bytes": ARTIFACT_MAX_BYTES + 1}]
    elif case == "traversing entry":
        files["../escape.txt"] = b"x"
    elif case == "absolute entry":
        files["/etc/escape.txt"] = b"x"
    elif case == "backslash entry":
        files["out\\..\\..\\escape.txt"] = b"x"
    elif case == "exit code true":
        files["result.json"] = _result(request, exit_code=True)
    elif case == "run job cancelled":
        # A failing exit code with a run job that neither failed nor passed: the conclusion is not the command's.
        files["result.json"] = _result(request, exit_code=3)
        github.jobs = [{"name": "run", "conclusion": "cancelled"}]
    elif case == "two run jobs":
        github.jobs = [{"name": "run", "conclusion": "success"}, {"name": "run", "conclusion": "failure"}]
    elif case.startswith("zip gone"):
        github.status_for = {f"/repos/{VERIFY}/actions/artifacts/77/zip": int(case[-4:-1])}
    elif case == "too many entries":
        files.update({f"out/{i}.txt": b"" for i in range(ENTRIES_MAX)})
    elif case == "not json":
        files["result.json"] = b"{not json"
    elif case == "not schema 1":
        files["result.json"] = _result(request, schema=2)
    elif case == "exit code out of range":
        files["result.json"] = _result(request, exit_code=300)
    elif case == "no tail":
        files["result.json"] = json.dumps(
            {k: v for k, v in json.loads(_result(request)).items() if k != "tail"}
        ).encode()
    elif case == "no command digest":
        body = {k: v for k, v in json.loads(_result(request)).items() if k != "command_digest"}
        files["result.json"] = json.dumps(body).encode()
    github.archive = _zip(files)
    if case == "oversized blob":
        # A valid result in an archive past 8 MiB that the listing understates: only the stream's own count stops it.
        github.archive = _zip({"result.json": _result(request), "out/big.bin": os.urandom(ARTIFACT_MAX_BYTES)})
        github.artifacts = [{"id": 77, "name": "verification-result", "size_in_bytes": 10}]
    if case == "inflates too far":
        github.archive = _bomb(_result(request))
    backend, _clock = _backend(github)
    answer = await backend.poll(request, RunHandle(request.run_id, "501"))
    assert isinstance(answer, NoVerdict) and answer.reason == reason, f"{case}: {answer}"
    if case == "no command digest":
        assert "update the verify workflow" in answer.detail, (
            f"a workflow older than the example is not named: {answer}"
        )


async def test_a_re_run_s_newest_artifact_is_the_one_read() -> None:
    """A run attempted again keeps each attempt's artifact: the newest is the run's result."""
    request = _request()
    github = _completed(request)
    github.artifacts = [
        {"id": 76, "name": "verification-result", "size_in_bytes": 10, "created_at": "2026-12-19T12:00:00Z"},
        {"id": 77, "name": "verification-result", "size_in_bytes": 10, "created_at": "2026-12-19T12:05:00Z"},
    ]  # GitHub lists them in no promised order: the first is the earlier attempt's
    backend, _clock = _backend(github)
    answer = await backend.poll(request, RunHandle(request.run_id, "501"))
    assert isinstance(answer, Exited) and answer.exit_code == 0, f"an earlier attempt's artifact was read: {answer}"


async def test_only_the_newest_ends_keep_their_output_in_memory() -> None:
    """Every ended run's end is kept for the life of the process, so all but the newest FULL_ENDS_KEPT are kept
    without their tail and files (up to 1.5 MiB a run): memory stays bounded however many runs end."""
    import gc
    import tracemalloc

    first = _request()
    github = _completed(first)
    backend, _clock = _backend(github)
    tracemalloc.start()
    try:
        gc.collect()
        before = tracemalloc.get_traced_memory()[0]
        for i in range(40):
            request = _request()
            github.archive = _zip({"result.json": _result(request), "out/report.xml": b"x" * (900 * 1024)})
            answer = await backend.poll(request, RunHandle(request.run_id, str(1000 + i)))
            assert isinstance(answer, Exited) and answer.out_files, answer
            del answer
        github.archive, github.requests = b"", []
        gc.collect()
        held = tracemalloc.get_traced_memory()[0] - before
    finally:
        tracemalloc.stop()
    full = [end for end in backend._ended.values() if end != Exited(0)]  # noqa: SLF001
    assert full == [] and len(backend._full_ends) == FULL_ENDS_KEPT, backend._full_ends.keys()  # noqa: SLF001
    assert held < (FULL_ENDS_KEPT + 4) * 2**20, f"40 ended runs keep {held / 2**20:.1f} MiB"


async def test_an_end_read_again_soon_keeps_its_output() -> None:
    """The engine reads an end again when its first record did not land (a database error, then the same attempt; a
    refused newer start giving the run back): the newest ends answer with their output; an older one without."""
    request = _request()
    github = _completed(request, archive=_zip({"result.json": _result(request, exit_code=1, tail="2 != 3\n")}))
    github.jobs = [{"name": "run", "conclusion": "failure"}]
    backend, _clock = _backend(github)
    first = await backend.poll(request, RunHandle(request.run_id, "501"))
    again = await backend.poll(request, RunHandle(request.run_id, "501"))
    assert again == first and isinstance(again, Exited) and again.output_tail == "2 != 3\n", again
    github.jobs = [{"name": "run", "conclusion": "success"}]
    for i in range(FULL_ENDS_KEPT):
        other = _request()
        github.archive = _zip({"result.json": _result(other)})
        await backend.poll(other, RunHandle(other.run_id, str(600 + i)))
    assert await backend.poll(request, RunHandle(request.run_id, "501")) == Exited(1), "an old end kept its output"


@pytest.mark.parametrize(
    ("conclusion", "expected"),
    [
        ("timed_out", TimedOut()),
        ("startup_failure", "backend_down"),
        ("action_required", "backend_down"),
        ("stale", "runner_lost"),
        ("skipped", "runner_lost"),
        ("cancelled", "runner_lost"),
    ],
)
async def test_each_conclusion_with_no_result_ends_as_section_7_4_says(conclusion: str, expected: Any) -> None:
    """7.4, step 1: ``timed_out`` is timed out; ``startup_failure``, ``action_required``, ``stale`` and ``skipped`` give
    no verdict; a run cancelled by someone other than embry0 gives none either."""
    request = _request()
    backend, _clock = _backend(GitHub(run={"id": 501, "status": "completed", "conclusion": conclusion}))
    answer = await backend.poll(request, RunHandle(request.run_id, "501"))
    if isinstance(expected, str):
        assert isinstance(answer, NoVerdict) and answer.reason == expected, answer
    else:
        assert answer == expected, answer


# --- 7.6: cancel -------------------------------------------------------------------------------------------------------


async def test_a_cancel_is_forced_two_minutes_after_the_first() -> None:
    """7.6: cancel, then force-cancel if the run is still running two minutes later; a run embry0 cancelled reads
    as cancelled once it completes."""
    github = GitHub(run={"id": 501, "status": "in_progress"})
    backend, clock = _backend(github)
    request = _request()
    handle = RunHandle(request.run_id, "501")
    assert await backend.cancel(request, handle) is True
    clock.at += timedelta(minutes=1)
    await backend.cancel(request, handle)
    clock.at += timedelta(minutes=1)
    await backend.cancel(request, handle)
    asked = [r.url.path.rsplit("/", 1)[1] for r in github.requests if r.method == "POST"]
    assert asked == ["cancel", "cancel", "force-cancel"], asked
    github.run = {"id": 501, "status": "completed", "conclusion": "cancelled"}
    github.etag = '"run-etag-2"'
    assert await backend.poll(request, handle) == Cancelled()


async def test_a_cancel_of_an_unfound_run_stops_every_run_carrying_the_id() -> None:
    """backend.py's contract: given a handle with no id, cancel stops every run carrying the run id, a copy included,
    since run ids are embry0's own."""
    request = _request()
    github = GitHub(runs=[_ours(request, 501), _ours(request, 502, actor={"login": "someone-else"})])
    backend, _clock = _backend(github)
    assert await backend.cancel(request, RunHandle(request.run_id)) is True
    cancelled = sorted(r.url.path for r in github.requests if r.method == "POST")
    assert cancelled == [f"/repos/{VERIFY}/actions/runs/501/cancel", f"/repos/{VERIFY}/actions/runs/502/cancel"]


async def test_a_cancel_of_an_ended_run_stops_nothing() -> None:
    backend, _clock = _backend(GitHub(cancel_status=409))
    request = _request()
    assert await backend.cancel(request, RunHandle(request.run_id, "501")) is False


# --- section 11: readiness ---------------------------------------------------------------------------------------------

WORKFLOW = """
name: verify
run-name: verify ${{ inputs.repository }} (${{ inputs.run_id }})
on:
  workflow_dispatch:
    inputs:
      repository: {type: string}
      sha: {type: string}
      branch: {type: string}
      base: {type: string}
      pr: {type: string}
      run_id: {type: string}
      command: {type: string}
      timeout_minutes: {type: number}
jobs: {}
"""


async def test_a_ready_verify_repository_and_workflow() -> None:
    """Section 11: the verify repository is private, of the target's owner, not the target, not one embry0 runs jobs
    on; the workflow is active on ``workflow_ref``, dispatchable with the inputs, its run name holding the run id."""
    github = GitHub(workflow_text=WORKFLOW)
    backend, _clock = _backend(github, repos=Repos())
    checks = await backend.readiness(TARGET, "github", _settings())
    assert [(c.name, c.ok) for c in checks] == [("verify_repository", True), ("workflow", True)], checks
    (content,) = github.sent("GET", "/contents/.github/workflows/verify.yml")
    assert content.url.params["ref"] == "main"


@pytest.mark.parametrize(
    ("case", "name", "reason"),
    [
        ("public", "verify_repository", "verify_repository_refused"),
        ("another owner", "verify_repository", "verify_repository_refused"),
        ("the target", "verify_repository", "verify_repository_refused"),
        ("a job's repository", "verify_repository", "verify_repository_refused"),
        ("unreadable", "verify_repository", "backend_down"),
        ("no workflow", "workflow", "backend_down"),
        ("inactive workflow", "workflow", "backend_down"),
        ("a missing input", "workflow", "backend_down"),
        ("no run id in the name", "workflow", "backend_down"),
    ],
)
async def test_readiness_names_what_keeps_the_runs_from_running(case: str, name: str, reason: str) -> None:
    """Section 11 and 17: compared by GitHub id, not slug (a renamed or transferred repository keeps its id)."""
    github = GitHub(workflow_text=WORKFLOW)
    repos = Repos()
    if case == "public":
        github.repo = {**github.repo, "private": False}
    elif case == "another owner":
        github.repo = {**github.repo, "owner": {"login": "acme", "id": 11}}  # the same login, another owner
    elif case == "the target":
        github.repo = {**github.repo, "id": 1}  # another slug, the target's id
    elif case == "a job's repository":
        repos.registered.add(VERIFY)
    elif case == "unreadable":
        github.status_for = {f"/repos/{VERIFY}": 404}
    elif case == "no workflow":
        github.status_for = {f"/repos/{VERIFY}/actions/workflows/verify.yml": 404}
    elif case == "inactive workflow":
        github.workflow = {"state": "disabled_manually"}
    elif case == "a missing input":
        github.workflow_text = WORKFLOW.replace("      timeout_minutes: {type: number}\n", "")
    elif case == "no run id in the name":
        github.workflow_text = WORKFLOW.replace(" (${{ inputs.run_id }})", "")
    backend, _clock = _backend(github, repos=repos)
    checks = await backend.readiness(TARGET, "github", _settings())
    failing = [c for c in checks if not c.ok]
    assert [(c.name, c.reason) for c in failing] == [(name, reason)], f"{case}: {checks}"


def test_the_workflow_check_reads_yaml_s_bare_on_as_the_trigger() -> None:
    """YAML 1.1 reads a bare ``on:`` key as true: the check reads it either way."""
    assert workflow_problem(WORKFLOW) == ""
    assert (
        workflow_problem(WORKFLOW.replace("workflow_dispatch:", "push:")) == "it is not dispatched by workflow_dispatch"
    )


async def test_readiness_of_a_gitlab_repository_asks_github_nothing() -> None:
    github = GitHub(workflow_text=WORKFLOW)
    backend, _clock = _backend(github, repos=Repos())
    checks = await backend.readiness(TARGET, "gitlab", _settings())
    assert [(c.name, c.ok, c.reason) for c in checks] == [("verify_repository", False, "forge_unsupported")], checks
    assert github.requests == [], "readiness of a GitLab repository asked GitHub"


async def test_readiness_without_a_verify_credential_asks_github_nothing() -> None:
    github = GitHub(workflow_text=WORKFLOW)
    backend, _clock = _backend(github, credentials=Resolver(missing=True))
    checks = await backend.readiness(TARGET, "github", _settings())
    assert [(c.name, c.ok, c.reason) for c in checks] == [("verify_repository", False, "no_verify_credential")]
    assert github.requests == []


# --- section 12: reachability -----------------------------------------------------------------------------------------


async def test_the_probe_asks_github_s_rate_limit_with_no_token() -> None:
    """``embry0_verification_backend_up``: GitHub's API answers. ``GET /rate_limit`` costs no rate limit; it carries no
    credential, since the verify ones are each repository's. A 5xx is down; a 404 (an Enterprise Server without rate
    limits) is GitHub answering."""
    asked: list[httpx.Request] = []
    answers = iter([httpx.Response(200, json={}), httpx.Response(503), httpx.Response(404)])

    def handler(request: httpx.Request) -> httpx.Response:
        asked.append(request)
        return next(answers)

    backend, _clock = _backend(GitHub())
    backend.http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    assert [await backend.probe(), await backend.probe(), await backend.probe()] == [True, False, True]
    assert [r.url.path for r in asked] == ["/rate_limit"] * 3, asked
    assert all("Authorization" not in r.headers for r in asked), "the probe carried a credential"


async def test_the_probe_of_a_github_that_cannot_be_reached_is_down() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("unreachable", request=request)

    backend, _clock = _backend(GitHub())
    backend.http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    assert await backend.probe() is False


async def test_a_probe_that_fails_any_other_way_is_down_too() -> None:
    """An error the probe did not foresee (here a RuntimeError from inside the client) is GitHub not answering: down,
    with no earlier answer to stand in for it."""

    def handler(request: httpx.Request) -> httpx.Response:
        raise RuntimeError("the client broke")

    backend, _clock = _backend(GitHub())
    backend.http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    assert await backend.probe() is False
    assert backend.probe_answer() is False, "a probe that failed left the answer up"


async def test_the_probe_of_a_github_that_hangs_is_down_once_its_timeout_passes() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(3600)
        return httpx.Response(200)

    backend, _clock = _backend(GitHub(), probe_timeout=0.05)
    backend.http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    assert await asyncio.wait_for(backend.probe(), 5) is False


async def test_the_probe_s_answer_is_read_without_waiting_and_refreshed_in_the_background() -> None:
    """N1: the metrics read the last answer and never wait on GitHub: a stale answer starts one probe in the
    background, at most one at a time, at most once a minute; the next read sees what it found."""
    asked: list[httpx.Request] = []
    release = asyncio.Event()

    async def handler(request: httpx.Request) -> httpx.Response:
        asked.append(request)
        await release.wait()
        return httpx.Response(503 if len(asked) > 1 else 200)

    backend, clock = _backend(GitHub())
    backend.http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    assert backend.probe_answer() is None and backend.probe_answer() is None, "a read waited, or knew an answer"
    await asyncio.sleep(0.01)
    assert len(asked) == 1, f"{len(asked)} probes for two reads of an answer not yet known"
    release.set()
    await asyncio.sleep(0.01)
    assert backend.probe_answer() is True
    await asyncio.sleep(0.01)
    assert len(asked) == 1, "a fresh answer started another probe"
    clock.at += timedelta(minutes=1)
    assert backend.probe_answer() is True, "a stale answer is read as it was until the probe answers"
    await asyncio.sleep(0.01)
    assert backend.probe_answer() is False and len(asked) == 2, asked


async def test_output_no_database_holds_is_read_as_text_one_does() -> None:
    """JSON can name any character: NUL, or half of a surrogate pair, which UTF-8 cannot encode."""
    request = _request()
    tail = "nul \x00 half \ud800 end\n"
    github = _completed(request, archive=_zip({"result.json": _result(request, tail=tail)}))
    backend, _ = _backend(github)
    answer = await backend.poll(request, RunHandle(request.run_id, "42"))
    assert isinstance(answer, Exited) and answer.output_tail == "nul \ufffd half \ufffd end\n", answer
