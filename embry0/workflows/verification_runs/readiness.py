"""Whether a repository's verification runs could run now, and why not (spec 2026-12-10, section 11).

Read without starting anything, in this order, each step only once the ones
before it hold:

1. **configuration**: the rules that need the repository
   (:func:`~.config.configuration_refusal`);
2. **credential**, for ``github_workflow``: a ``verify`` credential resolves
   for the repository, from its own binding or its owner's;
3. **backend**: this process runs the section's backend, which then adds
   its own checks (the verify repository and its workflow, or the daemon,
   its image and the egress self-test);
4. **status**, when the section names a ``status_context``: whether the
   forge credential may post a commit status, as the latest post said (a
   post is the only way to know; none yet holds until one says otherwise).

The answer is the same whether or not the section has a command, so an
operator can make a repository ready before turning its runs on;
``enabled`` says whether they are on, and ``ready`` is both.

The credential is shown as every credential resolution is
(:mod:`embry0.services.credentials.shown`): a reader that does not read the
owner's bindings reads no label from there.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any, Protocol

import structlog

from embry0.services.credentials.resolver import (
    CredentialMissingError,
    CredentialUnavailableError,
    ResolvedCredential,
)
from embry0.services.credentials.shown import Read, error_shown, resolution_shown
from embry0.settings.sections.verification_runs import Backend, VerificationRunsSettings
from embry0.workflows.verification_runs.backend import Backends, Check
from embry0.workflows.verification_runs.config import configuration_refusal

logger = structlog.get_logger(__name__)


class VerifyResolver(Protocol):
    """What resolves a repository's verify credential (:meth:`CredentialResolver.resolve_verify`)."""

    async def resolve_verify(self, repo: str, forge: str, *, job_id: str = "") -> ResolvedCredential: ...


@dataclass(frozen=True)
class Readiness:
    """A repository's readiness: whether its runs are on, the backend they use, and each check in order."""

    repo: str
    enabled: bool
    backend: Backend
    checks: tuple[Check, ...]
    #: The verify credential as the reader sees it (``id``, ``label``, ``source``, ``trace``); None when none resolved.
    credential: dict[str, Any] | None = None

    @property
    def ready(self) -> bool:
        """On, and every check holds."""
        return self.enabled and bool(self.checks) and all(check.ok for check in self.checks)

    def as_dict(self) -> dict[str, Any]:
        return {
            "repo": self.repo,
            "enabled": self.enabled,
            "backend": self.backend,
            "ready": self.ready,
            "checks": [asdict(check) for check in self.checks],
            "credential": self.credential,
        }


def _configured(settings: VerificationRunsSettings) -> str:
    if settings.backend == "local_runner":
        return f"local_runner runs image {settings.runner_image}"
    return (
        f"github_workflow runs {settings.workflow_file} of {settings.workflow_repository} "
        f"on its branch {settings.workflow_ref}"
    )


async def _credential(
    repo: str, forge: str, resolver: VerifyResolver, read: Read
) -> tuple[Check, dict[str, Any] | None]:
    try:
        resolved = await resolver.resolve_verify(repo, forge)
    except (CredentialMissingError, CredentialUnavailableError) as exc:
        return Check("credential", False, error_shown(exc, read), "no_verify_credential"), None
    view = resolution_shown(
        {"id": resolved.id, "label": resolved.label, "source": resolved.source, "trace": list(resolved.trace)}, read
    )
    return Check("credential", True, f"embry0 reads the verify repository as {view['label']}"), view


async def _backend_checks(
    repo: str, forge: str, settings: VerificationRunsSettings, backends: Backends
) -> tuple[Check, ...]:
    backend = backends.get(settings.backend)
    if backend is None:
        return (Check("backend", False, f"this embry0 runs no {settings.backend} backend", "backend_down"),)
    try:
        return tuple(await backend.readiness(repo, forge, settings))
    except Exception as exc:  # noqa: BLE001 - a readiness that broke is a backend that is not ready
        logger.warning("verification_readiness_failed", repo=repo, backend=settings.backend, error=type(exc).__name__)
        return (
            Check(
                "backend",
                False,
                f"the {settings.backend} backend's own check failed ({type(exc).__name__})",
                "backend_down",
            ),
        )


async def _status_check(repo: str, runs: Any) -> Check:
    from embry0.storage.repo_renames import repo_slug_variants

    latest = await runs.latest_status_post(repo_slug_variants(repo))
    if latest is None:
        return Check(
            "status",
            True,
            "no commit status posted yet: the first run's post says whether the forge credential may post one",
        )
    if latest.get("ok"):
        return Check("status", True, f"the latest commit status ({latest.get('state')}) was posted")
    refused = latest["refused"] if "refused" in latest else latest.get("http_status") in (401, 403, 404)
    if refused:
        return Check("status", False, str(latest.get("detail") or "the forge refused the latest commit status"))
    # A post that failed otherwise (a 5xx, a rate limit, no answer) says nothing about the credential's right.
    return Check(
        "status",
        True,
        f"the latest commit status post failed ({latest.get('detail') or 'no answer'}), which says nothing about the "
        "forge credential's right to post",
    )


async def readiness(
    repo: str,
    forge: str,
    settings: VerificationRunsSettings,
    *,
    resolver: VerifyResolver,
    backends: Backends,
    read: Read,
    runs: Any = None,
) -> Readiness:
    """``repo``'s readiness on ``forge`` under ``settings``, the section as it reads it now, shown to a reader of
    ``read`` (:func:`embry0.api.resolution_view.scopes_read`). ``runs`` is the runs' table
    (``VerificationRunsRepository``), which keeps the latest commit status post; None leaves that check out."""
    enabled = bool(settings.command)
    # Section 11, both backends: the forge credential's right to post the status, as the latest post the forge took
    # or refused said. Whatever the other checks say: a run posts whether a backend runs or not (one with no verdict
    # posts error), so a refused credential is a fact even while the backend check fails.
    status = (await _status_check(repo, runs),) if settings.status_context and runs is not None else ()
    refusal = configuration_refusal(repo, forge, settings)
    if refusal is not None:
        checks = (Check("configuration", False, refusal.detail, refusal.reason), *status)
        return Readiness(repo, enabled, settings.backend, checks)
    found = [Check("configuration", True, _configured(settings))]
    credential: dict[str, Any] | None = None
    if settings.backend == "github_workflow":
        check, credential = await _credential(repo, forge, resolver, read)
        found.append(check)
        if not check.ok:
            return Readiness(repo, enabled, settings.backend, (*found, *status))
    found.extend(await _backend_checks(repo, forge, settings, backends))
    return Readiness(repo, enabled, settings.backend, (*found, *status), credential)
