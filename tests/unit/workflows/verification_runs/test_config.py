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


async def test_a_verify_repository_is_one_any_layer_names_under_any_spelling() -> None:
    """Section 17: the deployment's document, an organization's layer and a repository's each name one; a slug the
    renames map to it is the same repository, and an unreadable store names none."""
    from types import SimpleNamespace

    from embry0.workflows.verification_runs.config import is_verify_repository, verify_repositories

    snapshot = SimpleNamespace(
        data={"verification_runs": {"workflow_repository": "acme/verify"}},
        layers={
            "organization:globex": {"verification_runs": {"workflow_repository": "Globex/Checks"}},
            "repository:acme/web": {"verification_runs": {"command": "make test"}},
            "repository:acme/api": {"other": {"workflow_repository": "acme/not-a-verify-repository"}},
            "repository:acme/cli": {"verification_runs": {"workflow_repository": "acme/cli-checks"}},
        },
    )
    assert verify_repositories(snapshot) == {"acme/verify", "globex/checks", "acme/cli-checks"}

    class Store:
        async def snapshot(self) -> object:
            return snapshot

    assert await is_verify_repository(Store(), "ACME/Verify") and await is_verify_repository(Store(), "globex/checks")
    assert not await is_verify_repository(Store(), "acme/web")
    assert not await is_verify_repository(None, "acme/verify"), "no store names nothing"


def test_a_layer_names_a_verify_repository_of_its_own_owner_only() -> None:
    """Section 17: a layer's workflow_repository is run only when it is of the layer's own owner (configuration_refusal
    refuses any other), so only such a value names a verify repository; the deployment's document names any. A key
    that may write one repository's layer therefore names no other owner's repository as one."""
    from types import SimpleNamespace

    from embry0.workflows.verification_runs.config import verify_repositories

    snapshot = SimpleNamespace(
        data={"verification_runs": {"workflow_repository": "initech/verify"}},
        layers={
            "organization:globex": {"verification_runs": {"workflow_repository": "acme/not-globex-s"}},
            "repository:acme/web": {"verification_runs": {"workflow_repository": "globex/gizmos"}},
            "repository:acme/api": {"verification_runs": {"workflow_repository": "Acme/Verify"}},
            "organization:acme": {"verification_runs": {"workflow_repository": "acme/org-verify"}},
            "not a scope": {"verification_runs": {"workflow_repository": "acme/unparsed"}},
        },
    )
    assert verify_repositories(snapshot) == {"initech/verify", "acme/verify", "acme/org-verify"}


def test_a_repository_layer_stored_under_an_old_name_reads_its_owner_as_renamed() -> None:
    """REPO_RENAMES applies on both sides, as configuration_refusal compares them: a layer stored under a slug since
    moved to another owner names that owner's verify repository."""
    from types import SimpleNamespace

    from embry0.storage import repo_renames
    from embry0.workflows.verification_runs.config import verify_repositories

    repo_renames.configure_repo_renames('{"oldco/web": "acme/web", "oldco/verify": "acme/verify"}')
    try:
        snapshot = SimpleNamespace(
            data={},
            layers={
                "repository:oldco/web": {"verification_runs": {"workflow_repository": "acme/checks"}},
                "repository:oldco/api": {"verification_runs": {"workflow_repository": "acme/other"}},
                "repository:acme/cli": {"verification_runs": {"workflow_repository": "oldco/verify"}},
            },
        )
        assert verify_repositories(snapshot) == {"acme/checks", "oldco/verify"}
    finally:
        repo_renames.configure_repo_renames("")


def test_the_runner_images_are_every_layer_s() -> None:
    """What the local runner's sweep keeps: an image one layer names is that repository's to run by."""
    from types import SimpleNamespace

    from embry0.workflows.verification_runs.config import runner_images

    other = "sha256:" + "1" * 64
    snapshot = SimpleNamespace(
        data={"verification_runs": {"runner_image": IMAGE}},
        layers={
            "acme/app": {"verification_runs": {"runner_image": other}},
            "acme": {"verification_runs": {"runner_image": ""}},
            "acme/odd": {"verification_runs": None},
            "acme/x": {"verification_runs": {"local_probe_image": "sha256:" + "2" * 64}},
        },
    )
    assert runner_images(snapshot) == {IMAGE, other, "sha256:" + "2" * 64}


def test_what_a_run_keeps_holds_nothing_the_database_refuses() -> None:
    from embry0.workflows.verification_runs.backend import OutFile
    from embry0.workflows.verification_runs.engine import kept_output

    log = "nul \x00\nFAILED tests/test_a.py::test_\x00b - boom\n"
    kept = kept_output(log + "\udcff", [OutFile("r-\udcff\x00.txt", log)], output_tail_kib=4, scrub_values=())
    assert kept.failing_tests and kept.out_files, "nothing was read of the output, so nothing is shown"
    for text in (kept.output_tail, *kept.failing_tests, *(v for out in kept.out_files for v in out.values())):
        assert "\x00" not in text and text.encode("utf-8"), repr(text)
