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

from collections.abc import Mapping
from dataclasses import dataclass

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
