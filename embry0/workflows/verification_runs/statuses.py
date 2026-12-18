"""The commit status a verification run posts on the head it verifies (spec 2026-12-10, D4, D17, sections 6 and 11).

embry0 posts it, for every backend, under the context the repository's
``status_context`` names (none when it is empty): ``pending`` when the run is
dispatched, then ``success``, ``failure`` or ``error`` when it ends, with a
link to the run (the GitHub run's page) or to the job's page. It posts with
the job's own forge credential (role ``forge``), never the verify one. A post
the forge refuses (a 403: the credential lacks "Commit statuses: write") is
logged, counted and kept on the run's row, where the readiness check reads
it; the run itself goes on.

GitLab names the states its own way: an ``error`` posts as ``failed``, the
one state it has for "this commit did not pass".
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Final, Literal, Protocol

import structlog

logger = structlog.get_logger(__name__)

#: A commit status's state as GitHub names it, and what ``verification_runs.status_posted`` holds.
StatusState = Literal["pending", "success", "failure", "error"]
STATUS_STATES: Final[tuple[StatusState, ...]] = ("pending", "success", "failure", "error")
#: How GitLab names each state (its commit status API has no ``error`` and no ``failure``).
_GITLAB_STATE: Final[Mapping[StatusState, str]] = {
    "pending": "pending",
    "success": "success",
    "failure": "failed",
    "error": "failed",
}
#: The longest description GitHub keeps.
DESCRIPTION_CHARS: Final = 140

#: Each ended status, as the commit status that says it.
_ENDED_STATE: Final[Mapping[str, StatusState]] = {
    "passed": "success",
    "failed": "failure",
    "timed_out": "failure",
    "error": "error",
    "superseded": "error",
    "cancelled": "error",
}


def state_of(status: str) -> StatusState:
    """The commit status a run's row status posts: ``pending`` while it is active."""
    return _ENDED_STATE.get(status, "pending")


@dataclass(frozen=True)
class StatusPost:
    """What one post did: whether the forge took it, and its answer, kept on the run's row (``report.status_post``)."""

    state: StatusState
    ok: bool
    #: The forge's HTTP status; None when it never answered.
    http_status: int | None = None
    detail: str = ""
    #: The answer carried a rate-limit signal (GitHub's 403 with ``x-ratelimit-remaining: 0`` or ``Retry-After``): a
    #: post to make again, never an answer about the credential.
    rate_limited: bool = False

    @property
    def refused(self) -> bool:
        """The forge said the credential may not post: what the readiness check reports (sections 6 and 11)."""
        return self.http_status in (401, 403, 404) and not self.rate_limited

    def as_record(self, *, context: str, at: datetime | None = None) -> dict[str, Any]:
        return {
            "state": self.state,
            "context": context,
            "ok": self.ok,
            "refused": self.refused,
            "http_status": self.http_status,
            "detail": self.detail[:300],
            "at": (at or datetime.now(UTC)).isoformat(),
        }


class StatusPoster(Protocol):
    """Posts a commit status on a commit of a repository, with the repository's own forge credential."""

    async def post(
        self, *, repo: str, forge: str, sha: str, state: StatusState, context: str, description: str, target_url: str
    ) -> StatusPost: ...


def _description(text: str) -> str:
    text = " ".join(text.split())
    return text if len(text) <= DESCRIPTION_CHARS else text[: DESCRIPTION_CHARS - 1] + "…"


@dataclass(frozen=True)
class ForgeStatusPoster:
    """The production poster: GitHub's ``POST /repos/{repo}/statuses/{sha}``, GitLab's
    ``POST /projects/:id/statuses/:sha``, through the clients that resolve the repository's forge credential."""

    #: ``embry0.services.unfinished_note.ForgeAccess``: the orchestrator's GitHub token, its config (GitLab) and the
    #: credential resolver.
    access: Any

    async def post(
        self, *, repo: str, forge: str, sha: str, state: StatusState, context: str, description: str, target_url: str
    ) -> StatusPost:
        description = _description(description)
        try:
            if forge == "gitlab":
                from embry0.execution.gitlab_client import encode_project, make_gitlab_client

                lab = make_gitlab_client(self.access.config, credential_resolver=self.access.credential_resolver)
                resp = await lab.request(
                    "POST",
                    f"/projects/{encode_project(repo)}/statuses/{sha}",
                    repo=repo,
                    json={
                        "state": _GITLAB_STATE[state],
                        "name": context,
                        "description": description,
                        **({"target_url": target_url} if target_url else {}),
                    },
                    retry_transient=True,
                )
            else:
                from embry0.execution.github_client import GitHubClient

                client = GitHubClient(
                    default_token=self.access.github_token, credential_resolver=self.access.credential_resolver
                )
                resp = await client.post(
                    f"/repos/{repo}/statuses/{sha}",
                    repo=repo,
                    json={
                        "state": state,
                        "context": context,
                        "description": description,
                        **({"target_url": target_url} if target_url else {}),
                    },
                    # The same state under the same context on the same commit, posted twice, is one status.
                    retry_transient=True,
                )
        except Exception as exc:  # noqa: BLE001 - a status that could not be posted never stops the run
            logger.warning("verification_status_post_failed", repo=repo, sha=sha, error=type(exc).__name__)
            return StatusPost(state, ok=False, detail=f"the forge could not be reached ({type(exc).__name__})")
        from embry0.execution.forge_client import rate_limited

        ok = 200 <= resp.status_code < 300
        limited = not ok and rate_limited(resp)
        if not ok:
            logger.warning("verification_status_post_refused", repo=repo, sha=sha, http_status=resp.status_code)
        if ok:
            detail = "posted"
        elif limited:
            # A rate limit, however the forge's status reads (GitHub answers 403): never the credential's right.
            detail = f"the forge's rate limit was reached (HTTP {resp.status_code}); the post is made again later"
        elif resp.status_code in (401, 403, 404):
            detail = (
                f"the forge refused the commit status (HTTP {resp.status_code}): the repository's forge credential "
                "needs Commit statuses: write (a fine-grained token) or repo (a classic one)"
            )
        else:
            detail = f"the forge answered HTTP {resp.status_code}"
        return StatusPost(state, ok=ok, http_status=resp.status_code, detail=detail, rate_limited=limited)
