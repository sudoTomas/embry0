"""What a repository's section must say before a run can start: the rules that need the repository itself.

The section checks each value when it is written
(:mod:`embry0.settings.sections.verification_runs`); these rules need to
know which repository a run is for, so they are checked when a run is about
to start, and by the readiness check, from the values the repository reads
(spec 2026-12-10, section 5, "Per repository, at read time"):

- ``github_workflow`` runs for a GitHub repository, from a
  ``workflow_repository`` of the same owner that is not the repository
  itself, both compared with ``REPO_RENAMES`` applied and without regard to
  case;
- each backend needs its own key: ``workflow_repository`` or
  ``runner_image``. Without it the answer is ``not_configured``, checked
  first, which the engine reads as verification off for the repository
  rather than an error (section 17).

A refusal ends the run in ``error`` with its reason, before anything is
dispatched or started.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Any

from embry0.settings.sections.verification_runs import VerificationRunsSettings
from embry0.storage.repo_renames import normalize_repo_slug
from embry0.workflows.verification_runs.backend import ErrorReason


@dataclass(frozen=True)
class Refusal:
    """Why a repository's runs cannot start, and what a person does about it."""

    reason: ErrorReason
    detail: str


def _owner(slug: str) -> str:
    return slug.split("/", 1)[0]


def configuration_refusal(
    repo: str, forge: str, settings: VerificationRunsSettings, *, renames: Mapping[str, str] | None = None
) -> Refusal | None:
    """Why the section ``settings``, as ``repo`` on ``forge`` reads it, cannot start a run; None when it can.

    ``renames`` is ``REPO_RENAMES``; None reads the one this process installed.
    """
    if settings.backend == "local_runner":
        if not settings.runner_image:
            return Refusal("not_configured", "set runner_image to the runner image's id on the verify daemon")
        return None
    # Section 17: a section that names no verify repository is verification off for the repository, whatever its
    # forge, so a deployment-wide command never turns into an error on every GitLab repository.
    if not settings.workflow_repository:
        return Refusal("not_configured", "set workflow_repository to the private verify repository of this owner")
    if forge != "github":
        return Refusal("forge_unsupported", "the github_workflow backend verifies GitHub repositories only")
    target = normalize_repo_slug(repo, renames).lower()
    verify = normalize_repo_slug(settings.workflow_repository, renames).lower()
    if verify == target:
        return Refusal(
            "verify_repository_refused",
            "the verify repository is the repository being verified; name a separate private repository",
        )
    if _owner(verify) != _owner(target):
        return Refusal(
            "verify_repository_refused",
            "the verify repository is another owner's; it must be a repository of this repository's own owner",
        )
    return None


def verify_repositories(snapshot: Any) -> frozenset[str]:
    """Every repository a settings document names as its ``workflow_repository``, lowercased (section 17): the
    deployment's, and each organization's and repository's layer that names one of its own owner (the organization,
    or the repository's owner, ``REPO_RENAMES`` applied, as :func:`configuration_refusal` compares them). A layer's
    other value is never run, so it names no verify repository. Such a repository runs embry0's verify workflow: it
    is never a job's repository, and its workflow runs are never a ``ci`` case."""
    from embry0.settings.scope import Scope, ScopeError

    names: set[str] = set()

    def take(document: Any, owner: str | None) -> None:
        section = document.get("verification_runs") if isinstance(document, Mapping) else None
        name = section.get("workflow_repository") if isinstance(section, Mapping) else None
        if not isinstance(name, str) or "/" not in name:
            return
        name = name.strip().lower()
        if owner is None or _owner(normalize_repo_slug(name).lower()) == owner:
            names.add(name)

    take(getattr(snapshot, "data", None) or {}, None)
    for key, layer in (getattr(snapshot, "layers", None) or {}).items():
        try:
            scope = Scope.parse(str(key))
        except ScopeError:
            continue
        if scope.layer == "organization":
            take(layer, scope.name)
        elif scope.layer == "repository":
            take(layer, _owner(normalize_repo_slug(scope.name).lower()))
    return frozenset(names)


def runner_images(snapshot: Any) -> frozenset[str]:
    """Every image id a settings layer names as its ``runner_image`` or ``local_probe_image``: what the local runner's
    sweep never removes."""
    names: set[str] = set()
    for document in (getattr(snapshot, "data", None) or {}, *(getattr(snapshot, "layers", None) or {}).values()):
        section = document.get("verification_runs") if isinstance(document, Mapping) else None
        for key in ("runner_image", "local_probe_image"):
            image = section.get(key) if isinstance(section, Mapping) else None
            if isinstance(image, str) and image:
                names.add(image)
    return frozenset(names)


async def is_verify_repository(settings_store: Any, repo: str) -> bool:
    """Whether some settings layer names ``repo`` (under any of its slugs) as a ``workflow_repository``. False when
    there is no settings store to read."""
    if settings_store is None or not repo:
        return False
    return is_named(verify_repositories(await settings_store.snapshot()), repo)


def is_named(names: frozenset[str], repo: str) -> bool:
    """Whether ``repo``, under any of its slugs (``REPO_RENAMES``, any letter case), is one of ``names``, the lowercase
    verify repositories :func:`verify_repositories` reads."""
    from embry0.storage.repo_renames import repo_slug_variants

    return bool(repo) and any(variant.lower() in names for variant in repo_slug_variants(repo))


async def verify_repository_refusal(settings_store: Any, repo: str, *, action: str) -> str | None:
    """Why ``action`` is refused on ``repo``, when some settings layer names it as a ``workflow_repository``, else
    None (section 17): a verify repository is never a job's repository, so nothing registers it as one, nor runs a
    job's setup on it."""
    if not await is_verify_repository(settings_store, repo):
        return None
    return (
        f"cannot {action}: {repo} is a verify repository (a verification_runs section names it workflow_repository), "
        "never a job's repository"
    )


def registration_guard(settings_store: Callable[[], Any]) -> Callable[[str, str], Awaitable[str | None]]:
    """The guard the registry and the QA-config store ask before every write (``repos.RegistrationGuard``): it
    refuses a verify repository (:func:`verify_repository_refusal`) as the settings store ``settings_store()`` returns
    when asked reads now."""

    async def refusal(repo: str, action: str) -> str | None:
        return await verify_repository_refusal(settings_store(), repo, action=action)

    return refusal
