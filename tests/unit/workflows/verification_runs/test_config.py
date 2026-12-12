"""What a repository's section must say before a run can start (spec 2026-12-10, section 5, at read time).

The verify repository must be of the repository's own owner and not the
repository itself, both compared with ``REPO_RENAMES`` applied and in any
case; ``github_workflow`` verifies GitHub repositories only; and each backend
needs its own key. Each refusal names the reason a run would end in error.
"""

from __future__ import annotations

from typing import Any

import pytest

from embry0.settings.sections.verification_runs import VerificationRunsSettings
from embry0.workflows.verification_runs.config import configuration_refusal

IMAGE = "sha256:" + "0" * 64


def _settings(**values: Any) -> VerificationRunsSettings:
    return VerificationRunsSettings(command="bash gate.sh", **values)


def test_a_verify_repository_of_the_same_owner_is_accepted() -> None:
    settings = _settings(workflow_repository="Acme/Verify")
    assert configuration_refusal("acme/backend", "github", settings, renames={}) is None


@pytest.mark.parametrize(
    ("repo", "verify", "renames"),
    [
        ("acme/backend", "acme/backend", {}),
        ("acme/backend", "ACME/Backend", {}),
        ("acme/backend", "acme/old-backend", {"acme/old-backend": "acme/backend"}),
        ("acme/old-backend", "acme/backend", {"acme/old-backend": "acme/backend"}),
        ("acme/backend", "globex/verify", {}),
        ("acme/backend", "acme-verify/verify", {}),
        ("acme/backend", "old-acme/verify", {"old-acme/verify": "globex/verify"}),
    ],
)
def test_a_verify_repository_that_is_the_repository_or_another_owner_s_is_refused(
    repo: str, verify: str, renames: dict[str, str]
) -> None:
    refusal = configuration_refusal(repo, "github", _settings(workflow_repository=verify), renames=renames)
    assert refusal is not None and refusal.reason == "verify_repository_refused", (
        f"{verify} must not verify {repo} (renames {renames}): {refusal}"
    )
    assert verify not in refusal.detail and repo not in refusal.detail, "the detail is the rule, not the names"


def test_each_backend_needs_its_own_key() -> None:
    missing_repository = configuration_refusal("acme/backend", "github", _settings(), renames={})
    assert missing_repository is not None and missing_repository.reason == "not_configured"
    missing_image = configuration_refusal("acme/backend", "github", _settings(backend="local_runner"), renames={})
    assert missing_image is not None and missing_image.reason == "not_configured"
    local = _settings(backend="local_runner", runner_image=IMAGE)
    assert configuration_refusal("acme/backend", "gitlab", local, renames={}) is None, "local_runner is any forge's"


def test_github_workflow_verifies_github_repositories_only() -> None:
    refusal = configuration_refusal("acme/backend", "gitlab", _settings(workflow_repository="acme/verify"), renames={})
    assert refusal is not None and refusal.reason == "forge_unsupported", refusal


def test_a_section_with_no_verify_repository_is_not_configured_on_any_forge() -> None:
    """Section 17: not_configured is verification off for the repository. A deployment-wide command with no
    workflow_repository reaches GitLab repositories too, and must not be an error there that fails their jobs."""
    refusal = configuration_refusal("acme/backend", "gitlab", _settings(), renames={})
    assert refusal is not None and refusal.reason == "not_configured", (
        f"a GitLab repository with no verify repository named must read as off, not as {refusal}"
    )
