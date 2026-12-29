"""The ``github_workflow`` backend (spec 2026-12-10, section 7): a run is a workflow run of a private verify repository.

Every call goes to GitHub's REST API with the repository's ``verify`` credential (section 6) and names the verify
repository only, through :class:`~embry0.execution.github_client.GitHubClient` built with that token alone
(``owner_env_tokens=False``: no environment token stands in for it, and a path outside the verify repository's owner
is refused):

- **start** dispatches the workflow with the run's eight inputs (7.2), none a secret. A dispatch answered with the
  run's id is adopted at once; one answered 204 (an older GitHub Enterprise Server) is a run not found yet.
- **find** lists the workflow's dispatched runs and adopts the one whose name carries embry0's run id, and only if
  its workflow, branch, event and actor are this run's (7.3, section 17): a copy someone dispatched by hand under the
  id is never adopted, and two that pass are ``run_ambiguous``.
- **poll** reads the run with its last ETag, so an unchanged run costs no rate limit (7.3); a completed one is read
  once: its conclusion, the ``verification-result`` artifact within its size limits, ``result.json`` checked
  against the run, and the ``run`` job's conclusion cross-checked with the exit code (7.4). Its end is kept, so every
  later poll answers the same.
- **cancel** cancels a run, and force-cancels one still running two minutes after the first cancel (7.6).
- **readiness** checks the verify repository and its workflow (section 11): private, the target's owner, not the
  target, not a repository embry0 itself runs jobs on, compared by GitHub id; the workflow active on
  ``workflow_ref``, dispatchable with the eight inputs, its ``run-name`` holding ``inputs.run_id``.

The first check before a dispatch that passes keeps the verify repository's GitHub id for its slug (section 17,
``pins``); from then on it is read and dispatched to by that id (``/repositories/{id}``), so the repository checked is
the one dispatched to.

A 401 on the verify credential quarantines it (:class:`~embry0.services.credentials.health.CredentialHealth`), as
for forge tokens: the run is then ``error`` (``no_verify_credential``). No credential value is ever put in a
dispatch, a log line or an answer.
"""

from __future__ import annotations

import asyncio
import io
import json
import posixpath
import re
import stat
import zipfile
from collections import OrderedDict
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import Any, Final

import httpx
import structlog
import yaml

from embry0.execution.github_client import GITHUB_API, GitHubClient
from embry0.services.credentials.resolver import (
    CredentialMissingError,
    CredentialUnavailableError,
    ResolvedCredential,
)
from embry0.services.log_signatures import storable
from embry0.settings.sections.verification_runs import Backend, VerificationRunsSettings
from embry0.workflows.verification_runs.backend import (
    RUN_ID,
    Cancelled,
    Check,
    ErrorReason,
    Exited,
    NoVerdict,
    Observation,
    OutFile,
    Queued,
    RunHandle,
    Running,
    RunRequest,
    TimedOut,
    run_id_time,
    trim_tail,
)

logger = structlog.get_logger(__name__)

#: The artifact the workflow's ``run`` job uploads (7.4, 7.8).
RESULT_ARTIFACT: Final = "verification-result"
#: The job that runs the command, whose conclusion is cross-checked with the exit code (7.4).
RUN_JOB: Final = "run"
#: The workflow's inputs embry0 sends, all eight of them (7.2).
INPUTS: Final = ("repository", "sha", "branch", "base", "pr", "run_id", "command", "timeout_minutes")
#: The result artifact's limits (7.4): compressed, inflated, and in entries.
ARTIFACT_MAX_BYTES: Final = 8 * 1024 * 1024
INFLATED_MAX_BYTES: Final = 32 * 1024 * 1024
ENTRIES_MAX: Final = 2000
#: The most the files under ``out/`` may hold in all (8.2, step 6, which 7.4 reads them as).
OUT_FILES_MAX_BYTES: Final = 1024 * 1024
#: How long after the first cancel a run still running is force-cancelled (7.6).
FORCE_CANCEL_AFTER: Final = timedelta(minutes=2)
#: How many of the newest ends are kept with their output (up to 1.5 MiB each), for an engine that reads an end again.
FULL_ENDS_KEPT: Final = 8
#: How long a reachability probe's answer stands (section 12): however often the metrics read it, GitHub is asked at most
#: this often.
PROBE_EVERY: Final = timedelta(minutes=1)
#: The most pages of the workflow's runs ``find`` reads (100 runs a page).
FIND_PAGES: Final = 5
#: The run statuses GitHub reports before a run's command starts.
_WAITING: Final = frozenset({"queued", "requested", "waiting", "pending"})
#: The conclusions a run ends in without judging the head, with the reason and words (7.4, step 1).
_NO_VERDICT_CONCLUSIONS: Final[Mapping[str, tuple[ErrorReason, str]]] = {
    "startup_failure": ("backend_down", "the verify workflow failed to start: check its file in the verify repository"),
    "action_required": ("backend_down", "the verify workflow run waits for an approval GitHub asks for"),
    "stale": ("runner_lost", "GitHub marked the verify workflow run stale"),
    "skipped": ("runner_lost", "GitHub skipped the verify workflow run"),
}


def run_ids_in(text: str) -> list[str]:
    """The embry0 run ids a workflow run's name carries (its ``run-name`` holds ``inputs.run_id``, 7.8)."""
    return RUN_ID.findall(text or "")


class _RunAnswered(Exception):
    """What a call answers in place of what it was asked: a run that gives no verdict."""

    def __init__(self, verdict: NoVerdict) -> None:
        super().__init__(verdict.reason)
        self.verdict = verdict


@dataclass
class GitHubWorkflowBackend:
    """The ``github_workflow`` backend. ``credentials`` resolves the verify credential (``resolve_verify``) and the
    forge one readiness reads the target with; ``health`` quarantines a verify credential GitHub refuses (401);
    ``repos`` says whether embry0 runs jobs on a repository (readiness, section 17). ``http`` is the client every API
    call goes through and ``download`` the one an artifact's blob is read with, which sends no ``Authorization``:
    each is made per call when None (a test passes one over a mock transport)."""

    credentials: Any = None
    health: Any = None
    repos: Any = None
    #: Where the GitHub id each verify repository's slug was first checked with is kept, for every verify credential
    #: (``keep_verify_repository`` and ``kept_verify_repository``: the verification runs' repository, in production).
    pins: Any = None
    #: The deployment's own GitHub token, which readiness reads the target repository with when no forge credential
    #: of the registry resolves for it.
    github_token: str = ""
    http: httpx.AsyncClient | None = None
    download: httpx.AsyncClient | None = None
    base_url: str = GITHUB_API
    now: Callable[[], datetime] = field(default=lambda: datetime.now(UTC))
    #: The last ETag and run read for each run (7.3: a 304 costs nothing).
    _etags: dict[str, tuple[str, dict[str, Any]]] = field(default_factory=dict)
    #: The end each run was read as, without its output: every later poll answers the same end. A few hundred bytes a
    #: run (an exit code, a reason and its detail), never the up to 1.5 MiB of tail and files: the dict is never
    #: pruned, and a restart empties it.
    _ended: dict[str, Observation] = field(default_factory=dict)
    #: The newest :data:`FULL_ENDS_KEPT` ends with their output, which a later poll answers instead: the engine reads
    #: an end again when its first record of it did not land (a database error, then the same attempt waited on
    #: again; a newer run's refused start giving the run back), and records the output from that read.
    _full_ends: OrderedDict[str, Observation] = field(default_factory=OrderedDict)
    #: When this process first asked GitHub to cancel each run (7.6).
    _cancelled_at: dict[str, datetime] = field(default_factory=dict)
    #: The login each verify credential acts as, by credential id: the actor a run ``find`` adopts must have.
    _logins: dict[str, str] = field(default_factory=dict)
    #: How long a reachability probe waits for GitHub's answer (section 12).
    probe_timeout: float = 10.0
    #: The GitHub id kept for each verify repository's slug, as read from ``pins`` (never changes once kept).
    _kept_ids: dict[str, int] = field(default_factory=dict)
    #: When GitHub's API was last probed, and whether it answered; the probe running in the background, if one is.
    _probed: tuple[datetime, bool] | None = None
    _probing: asyncio.Task[bool] | None = None

    @property
    def name(self) -> Backend:
        return "github_workflow"

    # ---- reachability (section 12) -----------------------------------------------------------------------------

    def probe_answer(self) -> bool | None:
        """Whether GitHub's API answered its last probe: ``embry0_verification_backend_up`` (section 12). None before
        any answer. Never waits on the network: an answer older than :data:`PROBE_EVERY` starts a probe in the
        background, at most one at a time, and the next read sees what it found. The metrics snapshot reads this
        within its own short deadline."""
        now = self.now()
        stale = self._probed is None or now - self._probed[0] >= PROBE_EVERY
        if stale and (self._probing is None or self._probing.done()):
            task = asyncio.get_running_loop().create_task(self.probe())
            self._probing = task
            task.add_done_callback(_probe_done)
        return self._probed[1] if self._probed is not None else None

    async def probe(self) -> bool:
        """Ask GitHub's API whether it answers, and keep the answer: ``GET /rate_limit``, which no rate limit counts,
        sent with no token, since the verify credentials are each repository's. Any answer but a 5xx within
        :attr:`probe_timeout` is GitHub answering (a GitHub Enterprise Server without rate limits answers 404);
        no answer within it, a 5xx or no connection is down."""
        probe_http = self.http or httpx.AsyncClient(timeout=self.probe_timeout)
        status: int | None = None
        try:
            answer = await asyncio.wait_for(
                probe_http.get(
                    f"{self.base_url}/rate_limit",
                    headers={"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"},
                    timeout=self.probe_timeout,
                ),
                self.probe_timeout,
            )
            status = answer.status_code
            up = status < 500
        except Exception as exc:  # noqa: BLE001 - a probe whose answer cannot be read is GitHub down
            up = False
            logger.debug("verification_github_probe_failed", error=type(exc).__name__)
        finally:
            if self.http is None:
                await probe_http.aclose()
        if not up and (self._probed is None or self._probed[1]):
            logger.warning("verification_github_unreachable", http_status=status)
        self._probed = (self.now(), up)
        return up

    # ---- the credential and the client ------------------------------------------------------------------------

    async def _verify_client(
        self, request: RunRequest, *, unread_ends: bool = False
    ) -> tuple[GitHubClient, ResolvedCredential, str]:
        """The client on the verify repository, with the verify credential resolved for ``request``'s repository.

        A credential that is missing ends the run (``no_verify_credential``). A registry that cannot be read (a
        database error, :class:`CredentialUnavailableError`) ends it only with ``unread_ends``, before anything is
        dispatched: on a run that may be live it raises, so the engine reads again at its next poll, within the
        run's deadline, and a stop tries again rather than taking the run for ended."""
        verify = request.settings.workflow_repository
        if request.forge != "github":
            raise _RunAnswered(
                NoVerdict("forge_unsupported", "the github_workflow backend verifies GitHub repositories only")
            )
        if self.credentials is None:
            raise _RunAnswered(
                NoVerdict("no_verify_credential", "this embry0 has no credential registry to resolve one")
            )
        try:
            credential = await self.credentials.resolve_verify(request.repo, "github")
        except CredentialMissingError as exc:
            raise _RunAnswered(NoVerdict("no_verify_credential", str(exc)[:500])) from None
        except CredentialUnavailableError as exc:
            if not unread_ends:
                raise
            raise _RunAnswered(NoVerdict("no_verify_credential", str(exc)[:500])) from None
        return self._client(credential, verify), credential, verify

    def _client(self, credential: ResolvedCredential, verify: str) -> GitHubClient:
        """A client that sends the verify credential, and only for the verify repository's owner: no environment
        token stands in for it, and a call for another owner's repository is refused before it is sent."""
        return GitHubClient(
            default_token=credential.secret,
            owner_env_tokens=False,
            token_owner=verify.split("/", 1)[0],
            http_client=self.http,
            base_url=self.base_url,
        )

    async def _refused(self, credential: ResolvedCredential, response: httpx.Response) -> None:
        """A 401 quarantines the verify credential (section 6, as for forge tokens), and the run gives no verdict."""
        if response.status_code != 401:
            return
        if self.health is not None and credential.id:
            from embry0.safety.error_codes import ErrorCode

            try:
                await self.health.report(credential.id, ErrorCode.AUTH_REJECTED)
            except Exception:  # noqa: BLE001 - the quarantine is best effort; the run's answer is not
                logger.warning("verification_verify_credential_unquarantined", credential_id=credential.id)
        raise _RunAnswered(
            NoVerdict("no_verify_credential", "GitHub refused the verify credential (HTTP 401): it is quarantined")
        )

    async def _login(self, client: GitHubClient, credential: ResolvedCredential) -> str:
        """The login the verify credential acts as (``GET /user``), kept per credential."""
        key = credential.id or credential.label
        if key in self._logins:
            return self._logins[key]
        response = await client.get("/user")
        await self._refused(credential, response)
        if response.status_code != 200:
            raise RuntimeError(f"GET /user answered HTTP {response.status_code}")
        login = str(response.json().get("login") or "")
        if not login:
            raise RuntimeError("GET /user named no login")
        self._logins[key] = login
        return login

    # ---- start (7.2) -------------------------------------------------------------------------------------------

    async def start(self, request: RunRequest) -> RunHandle | NoVerdict:
        try:
            client, credential, verify = await self._verify_client(request, unread_ends=True)
            settings = request.settings
            # Section 11's check of the verify repository, before every dispatch: readiness shows it, but only this
            # keeps a run from going where it would end refused.
            try:
                check, where = await self._verify_repository(client, credential, request.repo, verify, keep=True)
            except _RunAnswered:
                raise
            except Exception as exc:  # noqa: BLE001 - unchecked, nothing is dispatched
                logger.warning("verification_verify_repository_unread", run_id=request.run_id, exc_info=True)
                return NoVerdict("backend_down", f"the verify repository could not be checked ({type(exc).__name__})")
            if not check.ok:
                return NoVerdict(check.reason or "verify_repository_refused", check.detail[:500])
            body = {
                "ref": settings.workflow_ref,
                "inputs": {
                    "repository": request.repo,
                    "sha": request.head_sha,
                    "branch": request.branch,
                    "base": request.base_branch,
                    "pr": str(request.pr_number) if request.pr_number else "",
                    "run_id": request.run_id,
                    "command": request.command,
                    "timeout_minutes": settings.timeout_minutes,
                },
                "return_run_details": True,
            }
            try:
                # Never sent twice on an answer that may mean it was taken (a 5xx): a second dispatch is a second run.
                response = await client.post(
                    f"{where}/actions/workflows/{settings.workflow_file}/dispatches",
                    repo=verify,
                    json=body,
                    retry_transient=False,
                )
            except httpx.TransportError as exc:
                if isinstance(exc, httpx.ConnectError | httpx.ConnectTimeout | httpx.PoolTimeout):
                    return NoVerdict("backend_down", "GitHub could not be reached to dispatch the verify workflow")
                # Sent, and no answer: GitHub may have taken it. The engine's find adopts it if it did.
                logger.warning("verification_dispatch_unanswered", run_id=request.run_id, error=type(exc).__name__)
                return RunHandle(request.run_id)
            await self._refused(credential, response)
            if response.status_code == 204:
                return RunHandle(request.run_id)  # an older server: found by its run name (7.3)
            if response.status_code == 200:
                details = response.json() if response.content else {}
                run_id = details.get("workflow_run_id") if isinstance(details, dict) else None
                if run_id:
                    return RunHandle(request.run_id, str(run_id), str(details.get("html_url") or ""))
                return RunHandle(request.run_id)
            if response.status_code >= 500:
                logger.warning("verification_dispatch_5xx", run_id=request.run_id, http_status=response.status_code)
                return RunHandle(request.run_id)
            return NoVerdict(
                "backend_down",
                f"GitHub refused to dispatch the verify workflow (HTTP {response.status_code}): {_message(response)}"[
                    :500
                ],
            )
        except _RunAnswered as answer:
            return answer.verdict

    # ---- find (7.3, section 17) --------------------------------------------------------------------------------

    async def find(self, request: RunRequest) -> RunHandle | NoVerdict | None:
        try:
            client, credential, verify = await self._verify_client(request)
            matches = await self._carrying(client, credential, verify, request, strict=True)
        except _RunAnswered as answer:
            return answer.verdict
        if len(matches) > 1:
            return NoVerdict("run_ambiguous", f"{len(matches)} verify workflow runs carry this run's id")
        if not matches:
            return None
        run = matches[0]
        return RunHandle(request.run_id, str(run["id"]), str(run.get("html_url") or ""))

    async def _carrying(
        self, client: GitHubClient, credential: ResolvedCredential, verify: str, request: RunRequest, *, strict: bool
    ) -> list[dict[str, Any]]:
        """The workflow's dispatched runs whose name carries the run's id, made since the dispatch less a minute (7.3):
        the run id's own time, which comes before its dispatch. With ``strict``, only those of the workflow file on
        ``workflow_ref``, dispatched by the verify credential (section 17)."""
        settings = request.settings
        since = (run_id_time(request.run_id) - timedelta(minutes=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
        path: str | None = f"{await self._where(verify)}/actions/workflows/{settings.workflow_file}/runs"
        params: dict[str, Any] | None = {
            "event": "workflow_dispatch",
            "branch": settings.workflow_ref,
            "created": f">={since}",
            "per_page": 100,
        }
        runs: list[dict[str, Any]] = []
        for _ in range(FIND_PAGES):
            if path is None:
                break
            response = await client.get(path, repo=verify, params=params)
            await self._refused(credential, response)
            if response.status_code != 200:
                raise RuntimeError(f"listing the verify workflow's runs answered HTTP {response.status_code}")
            page = response.json().get("workflow_runs") or []
            runs.extend(r for r in page if isinstance(r, dict))
            path, params = response.links.get("next", {}).get("url"), None
        carrying = [r for r in runs if request.run_id in run_ids_in(str(r.get("display_title") or r.get("name") or ""))]
        if not strict:
            return carrying
        login = await self._login(client, credential)
        workflow_path = f".github/workflows/{settings.workflow_file}"
        return [r for r in carrying if _is_ours(r, workflow_path, settings.workflow_ref, login)]

    # ---- poll (7.3, 7.4) ---------------------------------------------------------------------------------------

    async def poll(self, request: RunRequest, handle: RunHandle) -> Observation:
        if handle.external_id is None:
            raise ValueError("poll takes a handle that names its workflow run")
        ended = self._full_ends.get(handle.external_id) or self._ended.get(handle.external_id)
        if ended is not None:
            return ended
        try:
            client, credential, verify = await self._verify_client(request)
            run = await self._read_run(client, credential, verify, handle.external_id)
            if run is None:
                return self._end(handle, NoVerdict("runner_lost", "the verify workflow run is gone from GitHub"))
            status = str(run.get("status") or "")
            if status in _WAITING:
                return Queued()
            if status != "completed":
                return Running()
            return self._end(handle, await self._concluded(client, credential, verify, request, handle, run))
        except _RunAnswered as answer:
            return self._end(handle, answer.verdict)

    def _end(self, handle: RunHandle, observation: Observation) -> Observation:
        assert handle.external_id is not None  # noqa: S101 - poll checked it
        slim = _without_output(observation)
        self._ended[handle.external_id] = slim
        if slim is not observation:
            self._full_ends[handle.external_id] = observation
            while len(self._full_ends) > FULL_ENDS_KEPT:
                self._full_ends.popitem(last=False)
        self._etags.pop(handle.external_id, None)
        return observation

    async def _read_run(
        self, client: GitHubClient, credential: ResolvedCredential, verify: str, external_id: str
    ) -> dict[str, Any] | None:
        """The workflow run, read with its last ETag: a 304 is the run as last read, and costs nothing."""
        cached = self._etags.get(external_id)
        extra = {"If-None-Match": cached[0]} if cached else None
        where = await self._where(verify)
        response = await client.get(f"{where}/actions/runs/{external_id}", repo=verify, extra_headers=extra)
        await self._refused(credential, response)
        if response.status_code == 304 and cached is not None:
            return cached[1]
        if response.status_code in (404, 410):
            return None
        if response.status_code != 200:
            raise RuntimeError(f"reading the verify workflow run answered HTTP {response.status_code}")
        run = response.json()
        etag = response.headers.get("ETag")
        if etag:
            self._etags[external_id] = (etag, run)
        return run if isinstance(run, dict) else None

    async def _concluded(
        self,
        client: GitHubClient,
        credential: ResolvedCredential,
        verify: str,
        request: RunRequest,
        handle: RunHandle,
        run: Mapping[str, Any],
    ) -> Observation:
        """What a completed run ended in (7.4): its conclusion, then its result and the ``run`` job's conclusion."""
        conclusion = str(run.get("conclusion") or "")
        if conclusion == "cancelled":
            if handle.external_id in self._cancelled_at:
                return Cancelled()
            return NoVerdict("runner_lost", "the verify workflow run was cancelled outside embry0")
        if conclusion == "timed_out":
            return TimedOut()
        if conclusion in _NO_VERDICT_CONCLUSIONS:
            reason, words = _NO_VERDICT_CONCLUSIONS[conclusion]
            return NoVerdict(reason, words)
        assert handle.external_id is not None  # noqa: S101 - poll checked it
        archive = await self._result_archive(client, credential, verify, handle.external_id)
        result, out_files = _read_result(archive, request)
        exit_code = result["exit_code"]
        job = await self._run_job(client, credential, verify, handle.external_id)
        if job is None:
            return NoVerdict("result_disagrees", f"the verify workflow run has no {RUN_JOB!r} job to cross-check")
        job_conclusion = str(job.get("conclusion") or "")
        if (job_conclusion == "success") != (exit_code == 0) or job_conclusion not in ("success", "failure"):
            return NoVerdict(
                "result_disagrees",
                f"the result says exit code {exit_code} and the {RUN_JOB!r} job ended {job_conclusion or 'unread'}",
            )
        tail = trim_tail(storable(str(result.get("tail") or "")), request.settings.output_tail_kib * 1024)
        return Exited(exit_code, tail, out_files, started_at=_moment(job.get("started_at")))

    async def _result_archive(
        self, client: GitHubClient, credential: ResolvedCredential, verify: str, external_id: str
    ) -> bytes:
        """The ``verification-result`` artifact's zip: listed, then downloaded through the one-minute URL GitHub
        redirects to, read without the ``Authorization`` header and within :data:`ARTIFACT_MAX_BYTES`."""
        response = await client.get(
            f"{await self._where(verify)}/actions/runs/{external_id}/artifacts",
            repo=verify,
            params={"name": RESULT_ARTIFACT, "per_page": 100},
        )
        await self._refused(credential, response)
        if response.status_code != 200:
            raise RuntimeError(f"listing the run's artifacts answered HTTP {response.status_code}")
        artifacts = [
            a
            for a in response.json().get("artifacts") or []
            if isinstance(a, dict) and a.get("name") == RESULT_ARTIFACT and not a.get("expired")
        ]
        if not artifacts:
            raise _RunAnswered(
                NoVerdict("result_missing", f"the verify workflow run left no {RESULT_ARTIFACT} artifact")
            )
        artifact = max(artifacts, key=lambda a: str(a.get("created_at") or ""))
        if int(artifact.get("size_in_bytes") or 0) > ARTIFACT_MAX_BYTES:
            raise _RunAnswered(NoVerdict("result_unreadable", "the result artifact is larger than 8 MiB"))
        redirect = await client.get(f"{await self._where(verify)}/actions/artifacts/{artifact['id']}/zip", repo=verify)
        await self._refused(credential, redirect)
        if redirect.status_code in (404, 410):
            raise _RunAnswered(NoVerdict("result_missing", "the result artifact expired before it was read"))
        if redirect.status_code not in (301, 302, 303, 307, 308) or not redirect.headers.get("Location"):
            raise RuntimeError(f"the result artifact's download answered HTTP {redirect.status_code}")
        return await self._download(redirect.headers["Location"])

    async def _download(self, url: str) -> bytes:
        """Read the blob at ``url`` with no credential, refusing it past :data:`ARTIFACT_MAX_BYTES`."""
        blob = self.download or httpx.AsyncClient(timeout=60.0)
        try:
            async with blob.stream("GET", url, follow_redirects=False) as response:
                if response.status_code != 200:
                    raise RuntimeError(f"the result artifact's blob answered HTTP {response.status_code}")
                data = bytearray()
                async for chunk in response.aiter_bytes():
                    data.extend(chunk)
                    if len(data) > ARTIFACT_MAX_BYTES:
                        raise _RunAnswered(NoVerdict("result_unreadable", "the result artifact is larger than 8 MiB"))
                return bytes(data)
        finally:
            if self.download is None:
                await blob.aclose()

    async def _run_job(
        self, client: GitHubClient, credential: ResolvedCredential, verify: str, external_id: str
    ) -> dict[str, Any] | None:
        response = await client.get(
            f"{await self._where(verify)}/actions/runs/{external_id}/jobs",
            repo=verify,
            params={"filter": "latest", "per_page": 100},
        )
        await self._refused(credential, response)
        if response.status_code != 200:
            raise RuntimeError(f"listing the run's jobs answered HTTP {response.status_code}")
        jobs = [j for j in response.json().get("jobs") or [] if isinstance(j, dict) and j.get("name") == RUN_JOB]
        return jobs[0] if len(jobs) == 1 else None

    # ---- cancel (7.6) ------------------------------------------------------------------------------------------

    async def cancel(self, request: RunRequest, handle: RunHandle) -> bool:
        try:
            client, credential, verify = await self._verify_client(request)
            if handle.external_id is not None:
                ids = [handle.external_id]
            else:
                # Every run carrying the id, a copy included: run ids are embry0's own (backend.py's contract).
                ids = [str(r["id"]) for r in await self._carrying(client, credential, verify, request, strict=False)]
            stopped = False
            for external_id in ids:
                stopped = await self._cancel_one(client, credential, verify, external_id) or stopped
            return stopped
        except _RunAnswered:
            return False

    async def _cancel_one(
        self, client: GitHubClient, credential: ResolvedCredential, verify: str, external_id: str
    ) -> bool:
        first = self._cancelled_at.setdefault(external_id, self.now())
        forced = self.now() - first >= FORCE_CANCEL_AFTER
        action = "force-cancel" if forced else "cancel"
        response = await client.post(
            f"{await self._where(verify)}/actions/runs/{external_id}/{action}", repo=verify, retry_transient=True
        )
        await self._refused(credential, response)
        if response.status_code == 202:
            logger.info("verification_run_cancel_asked", external_id=external_id, action=action)
            return True
        return False  # 409: it has ended; anything else: the next stop tries again

    # ---- readiness (section 11) --------------------------------------------------------------------------------

    async def readiness(self, repo: str, forge: str, settings: VerificationRunsSettings) -> tuple[Check, ...]:
        verify = settings.workflow_repository
        if forge != "github":
            return (
                Check(
                    "verify_repository", False, "the verify workflow runs for GitHub repositories", "forge_unsupported"
                ),
            )
        if self.credentials is None:
            return (
                Check("verify_repository", False, "this embry0 has no credential registry", "no_verify_credential"),
            )
        try:
            credential = await self.credentials.resolve_verify(repo, forge)
        except (CredentialMissingError, CredentialUnavailableError) as exc:
            return (Check("verify_repository", False, str(exc)[:300], "no_verify_credential"),)
        client = self._client(credential, verify)
        try:
            first, where = await self._verify_repository(client, credential, repo, verify, keep=False)
            if not first.ok:
                return (first,)
            return (first, await self._workflow(client, credential, verify, where, settings))
        except _RunAnswered as answer:
            return (Check("verify_repository", False, answer.verdict.detail, answer.verdict.reason),)
        except Exception as exc:  # noqa: BLE001 - readiness answers, never raises
            logger.warning("verification_readiness_unread", repo=repo, exc_info=True)
            return (
                Check("verify_repository", False, f"GitHub could not be read ({type(exc).__name__})", "backend_down"),
            )

    async def _verify_repository(
        self, client: GitHubClient, credential: ResolvedCredential, repo: str, verify: str, *, keep: bool
    ) -> tuple[Check, str]:
        """Section 11's check of the verify repository, and where its API is to be called from then on.

        Once a GitHub id is kept for the slug (section 17), the repository is read by that id, so a repository that
        later takes the name is never the one checked or dispatched to. Before, it is read by its slug, and with
        ``keep`` (a dispatch, never readiness) the id of a repository that passes is kept for the slug, for every
        verify credential."""
        refused: ErrorReason = "verify_repository_refused"
        where = await self._where(verify)
        response = await client.get(where, repo=verify)
        await self._refused(credential, response)
        if response.status_code != 200:
            if where.startswith("/repos/") and response.status_code in (301, 307, 308):
                why = (
                    f"{verify} was renamed or transferred (HTTP {response.status_code}): set workflow_repository to its "
                    "new name"
                )
            elif where.startswith("/repos/"):
                why = f"the verify credential cannot read {verify} (HTTP {response.status_code}): it needs access to it"
            else:
                why = (
                    f"the verify repository kept for {verify} (GitHub id {where.rsplit('/', 1)[-1]}) cannot be read "
                    f"(HTTP {response.status_code}): if the verify credential lost access to it, give it back; if it "
                    "was deleted, give its replacement another name (workflow_repository)"
                )
            return Check("verify_repository", False, why, "backend_down"), where
        found = response.json()
        named = str(found.get("full_name") or verify)
        if not where.startswith("/repos/") and named.lower() != verify.lower():
            # The repository kept for the name was renamed. It is still the one read, but every other part of embry0
            # knows a verify repository by the name its settings give: until they give the new one, nothing runs.
            return (
                Check(
                    "verify_repository",
                    False,
                    f"{verify} is now {named}: set workflow_repository to its new name",
                    refused,
                ),
                where,
            )
        # GitHub reports an internal repository as private, with its visibility "internal". A verify repository is one
        # whose visibility says private (or, where a server reports none, that is private).
        visibility = found.get("visibility")
        if not found.get("private") or (visibility is not None and visibility != "private"):
            shown = visibility if found.get("private") and isinstance(visibility, str) and visibility else "not private"
            return Check(
                "verify_repository", False, f"{named} is {shown}: a verify repository is private", refused
            ), where
        target = await self._target(repo)
        if target is None:
            return (
                Check(
                    "verify_repository",
                    False,
                    f"{repo} could not be read with its forge credential, so the owners cannot be compared",
                    "backend_down",
                ),
                where,
            )
        if found.get("id") == target.get("id"):
            return Check("verify_repository", False, "the verify repository is the repository itself", refused), where
        if (found.get("owner") or {}).get("id") != (target.get("owner") or {}).get("id"):
            return Check("verify_repository", False, f"{named} is not of {repo}'s owner", refused), where
        if self.repos is not None and await self.repos.registered_as(verify):
            return (
                Check(
                    "verify_repository",
                    False,
                    f"embry0 runs jobs on {named}: a verify repository is never a job's repository",
                    refused,
                ),
                where,
            )
        if self.pins is not None and keep and where.startswith("/repos/"):
            kept = await self.pins.keep_verify_repository(verify, int(found["id"]))
            self._kept_ids[verify.lower()] = kept
            where = f"/repositories/{kept}"
            if kept != found.get("id"):  # a concurrent first check kept another: this read is not the one kept
                return (
                    Check(
                        "verify_repository",
                        False,
                        f"{verify} names another repository than the one kept for it (GitHub id {kept})",
                        refused,
                    ),
                    where,
                )
        return (
            Check("verify_repository", True, f"{named} is private, of the same owner, and not a job repository"),
            where,
        )

    async def _where(self, verify: str) -> str:
        """Where the verify repository's API is: by the GitHub id kept for its slug once one is (section 17), so every
        read and dispatch goes to the repository first checked under the name; by its slug before."""
        kept = await self._kept(verify)
        return f"/repositories/{kept}" if kept is not None else f"/repos/{verify}"

    async def _kept(self, verify: str) -> int | None:
        key = verify.lower()
        if key in self._kept_ids:
            return self._kept_ids[key]
        kept = await self.pins.kept_verify_repository(verify) if self.pins is not None else None
        if kept is not None:
            self._kept_ids[key] = kept  # never changes once kept
        return kept

    async def _target(self, repo: str) -> dict[str, Any] | None:
        """The target repository, read with its own forge credential (the verify one may not see it)."""
        client = GitHubClient(
            default_token=self.github_token,
            credential_resolver=self.credentials if hasattr(self.credentials, "resolve_forge") else None,
            http_client=self.http,
            base_url=self.base_url,
        )
        return await client.get_repo(repo)

    async def _workflow(
        self,
        client: GitHubClient,
        credential: ResolvedCredential,
        verify: str,
        where: str,
        settings: VerificationRunsSettings,
    ) -> Check:
        name = settings.workflow_file
        response = await client.get(f"{where}/actions/workflows/{name}", repo=verify)
        await self._refused(credential, response)
        if response.status_code != 200:
            return Check(
                "workflow", False, f"{verify} has no workflow {name} (HTTP {response.status_code})", "backend_down"
            )
        if response.json().get("state") != "active":
            return Check("workflow", False, f"the workflow {name} is not active: enable it", "backend_down")
        content = await client.get(
            f"{where}/contents/.github/workflows/{name}",
            repo=verify,
            params={"ref": settings.workflow_ref},
            accept="application/vnd.github.raw+json",
        )
        await self._refused(credential, content)
        if content.status_code != 200:
            return Check(
                "workflow",
                False,
                f"the workflow {name} is not on {settings.workflow_ref} (HTTP {content.status_code})",
                "backend_down",
            )
        problem = workflow_problem(content.text)
        if problem:
            return Check(
                "workflow", False, f"the workflow {name} on {settings.workflow_ref}: {problem}", "backend_down"
            )
        return Check("workflow", True, f"{name} is active on {settings.workflow_ref}, with the inputs and run name")


def workflow_problem(text: str) -> str:
    """What keeps a workflow file from being the verify workflow (7.1): ``workflow_dispatch`` with the eight inputs,
    and a ``run-name`` holding ``inputs.run_id``. Empty when nothing does."""
    try:
        document = yaml.safe_load(text)
    except yaml.YAMLError:
        return "it is not valid YAML"
    if not isinstance(document, dict):
        return "it is not a workflow"
    # YAML 1.1 reads a bare `on` key as true.
    triggers = document.get("on", document.get(True))
    if isinstance(triggers, str):
        triggers = {triggers: None}
    elif isinstance(triggers, list):
        triggers = dict.fromkeys(triggers)
    if not isinstance(triggers, dict) or "workflow_dispatch" not in triggers:
        return "it is not dispatched by workflow_dispatch"
    dispatch = triggers.get("workflow_dispatch") or {}
    inputs = dispatch.get("inputs") if isinstance(dispatch, dict) else None
    missing = [name for name in INPUTS if not isinstance(inputs, dict) or name not in inputs]
    if missing:
        return f"its workflow_dispatch lacks the inputs {', '.join(missing)}"
    if not re.search(r"\$\{\{\s*inputs\.run_id\s*\}\}", str(document.get("run-name") or "")):
        return "its run-name does not hold ${{ inputs.run_id }}"
    return ""


def _is_ours(run: Mapping[str, Any], workflow_path: str, ref: str, login: str) -> bool:
    """Whether a run carrying the id is the one embry0 dispatched (section 17): of the workflow file, on ``ref``,
    dispatched, by the verify credential's login."""
    path = str(run.get("path") or "").split("@", 1)[0]
    actor = str(((run.get("actor") or {}).get("login")) or "")
    return (
        path == workflow_path
        and run.get("head_branch") == ref
        and run.get("event") == "workflow_dispatch"
        and actor.lower() == login.lower()
    )


def _probe_done(task: asyncio.Task[bool]) -> None:
    """A background probe's end: its answer is kept by :meth:`GitHubWorkflowBackend.probe`; anything it raised is
    logged here rather than left unretrieved."""
    if not task.cancelled() and task.exception() is not None:
        logger.warning("verification_github_probe_raised", error=type(task.exception()).__name__)


def _moment(value: Any) -> datetime | None:
    """A time as GitHub writes it; None for anything else."""
    try:
        at = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    return at if at.tzinfo is not None else None


def _without_output(observation: Observation) -> Observation:
    """``observation`` as an end is kept: its tail and files dropped, what it ended in left."""
    if isinstance(observation, Exited):
        return replace(observation, output_tail="", out_files=())
    if isinstance(observation, TimedOut | NoVerdict) and observation.output_tail:
        return replace(observation, output_tail="")
    return observation


def _message(response: httpx.Response) -> str:
    try:
        body = response.json()
    except ValueError:
        return ""
    return str(body.get("message") or "") if isinstance(body, dict) else ""


def _read_result(archive: bytes, request: RunRequest) -> tuple[dict[str, Any], tuple[OutFile, ...]]:
    """``result.json`` and the files under ``out/`` (7.4), within the archive's limits, checked against the run."""
    unreadable: ErrorReason = "result_unreadable"
    try:
        zipped = zipfile.ZipFile(io.BytesIO(archive))
        entries = zipped.infolist()
    except (zipfile.BadZipFile, ValueError):
        raise _RunAnswered(NoVerdict(unreadable, "the result artifact is not a zip archive")) from None
    if len(entries) > ENTRIES_MAX:
        raise _RunAnswered(NoVerdict(unreadable, f"the result artifact holds more than {ENTRIES_MAX} entries"))
    if sum(e.file_size for e in entries) > INFLATED_MAX_BYTES:
        raise _RunAnswered(NoVerdict(unreadable, "the result artifact inflates past 32 MiB"))
    for entry in entries:
        if _leaves_root(entry.filename):
            raise _RunAnswered(NoVerdict(unreadable, "an entry of the result artifact leaves its root"))
    by_name = {e.filename: e for e in entries}
    if "result.json" not in by_name:
        raise _RunAnswered(NoVerdict(unreadable, "the result artifact holds no result.json"))
    try:
        result = json.loads(_read_entry(zipped, by_name["result.json"], INFLATED_MAX_BYTES))
    except (ValueError, UnicodeDecodeError):
        raise _RunAnswered(NoVerdict(unreadable, "result.json is not JSON")) from None
    if not isinstance(result, dict) or result.get("schema") != 1:
        raise _RunAnswered(NoVerdict(unreadable, "result.json is not schema 1"))
    exit_code = result.get("exit_code")
    if isinstance(exit_code, bool) or not isinstance(exit_code, int) or not 0 <= exit_code <= 255:
        raise _RunAnswered(NoVerdict(unreadable, "result.json's exit_code is not 0 to 255"))
    if not isinstance(result.get("tail"), str):
        raise _RunAnswered(NoVerdict(unreadable, "result.json's tail is not text"))
    mismatch: ErrorReason = "result_mismatch"
    if result.get("run_id") != request.run_id:
        raise _RunAnswered(NoVerdict(mismatch, "the result names another run"))
    if result.get("sha") != request.head_sha:
        raise _RunAnswered(NoVerdict(mismatch, "the result names another commit"))
    if "command_digest" not in result:
        raise _RunAnswered(
            NoVerdict(mismatch, "the result names no command_digest: update the verify workflow from the example")
        )
    if result.get("command_digest") != request.command_digest:
        raise _RunAnswered(NoVerdict(mismatch, "the result ran another command"))
    return result, _out_files(zipped, entries)


def _leaves_root(name: str) -> bool:
    if name.startswith("/") or "\\" in name or re.match(r"^[A-Za-z]:", name):
        return True
    normal = posixpath.normpath(name)
    return normal == ".." or normal.startswith("../")


def _read_entry(zipped: zipfile.ZipFile, entry: zipfile.ZipInfo, limit: int) -> bytes:
    """An entry's bytes, read no further than ``limit``: a size the archive declares is not trusted."""
    with zipped.open(entry) as handle:
        data = handle.read(limit + 1)
    if len(data) > limit:
        raise _RunAnswered(NoVerdict("result_unreadable", "the result artifact inflates past its limit"))
    return data


def _out_files(zipped: zipfile.ZipFile, entries: Sequence[zipfile.ZipInfo]) -> tuple[OutFile, ...]:
    """The regular files under ``out/``, at most :data:`OUT_FILES_MAX_BYTES` in all, no links (8.2, step 6)."""
    files: list[OutFile] = []
    left = OUT_FILES_MAX_BYTES
    for entry in sorted(entries, key=lambda e: e.filename):
        if not entry.filename.startswith("out/") or entry.is_dir():
            continue
        kind = stat.S_IFMT(entry.external_attr >> 16)
        if kind and kind != stat.S_IFREG:
            continue  # a link, or anything else the archive says is not a regular file (no type bits: a file)
        if entry.file_size > left:
            break
        data = _read_entry(zipped, entry, left)
        left -= len(data)
        files.append(OutFile(entry.filename.removeprefix("out/"), data.decode("utf-8", errors="replace")))
    return tuple(files)
