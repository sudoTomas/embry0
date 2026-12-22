"""An organization's actions on a verify repository (spec 2026-12-10, section 17).

A verify repository is never a job's repository: the actions that set one up as a job's (``register``, ``onboard``,
``watch``) are refused on it, per repository, dry run or not, through the path that refuses a key's repository. The
others set nothing up and run: ``deactivate`` is how a verify repository registered before a settings layer named it
is switched off, and ``hook`` adds a webhook, which only delivers.
"""

from __future__ import annotations

from functools import partial
from types import SimpleNamespace
from typing import Any

import pytest

from embry0.api.v1.org_actions import _refusal
from embry0.services import org_actions
from embry0.services.org_actions import ActionContext
from tests.unit.api.v1.test_webhooks_verification_runs import FakeSettings


def _request(verify: str) -> Any:
    """A caller whose key covers every repository (no principal), on a deployment naming ``verify``."""
    return SimpleNamespace(
        app=SimpleNamespace(state=SimpleNamespace(settings=FakeSettings(verify))), state=SimpleNamespace()
    )


@pytest.mark.parametrize("dry_run", [True, False])
@pytest.mark.parametrize("repo", ["acme/verify", "Acme/Verify"])
@pytest.mark.parametrize("action", ["register", "onboard", "watch"])
async def test_an_action_that_sets_up_a_job_s_repository_is_refused_on_a_verify_repository(
    action: str, repo: str, dry_run: bool
) -> None:
    refused = await _refusal(_request("acme/verify"), action, repo, dry_run=dry_run)
    assert refused is not None and "verify repository" in refused, f"the {action} action would run on {repo}"
    assert f"run the {action} action" in refused, refused


@pytest.mark.parametrize("dry_run", [True, False])
@pytest.mark.parametrize("action", ["hook", "deactivate"])
async def test_an_action_that_sets_nothing_up_runs_on_a_verify_repository(action: str, dry_run: bool) -> None:
    refused = await _refusal(_request("acme/verify"), action, "acme/verify", dry_run=dry_run)
    assert refused is None, f"the {action} action was refused on the verify repository: {refused}"


@pytest.mark.parametrize("dry_run", [True, False])
@pytest.mark.parametrize("action", sorted(org_actions.ACTIONS))
async def test_every_action_runs_on_another_repository(action: str, dry_run: bool) -> None:
    assert await _refusal(_request("acme/verify"), action, "acme/web", dry_run=dry_run) is None


class _Registry:
    """The registry the deactivate action reads and writes, holding acme/verify as registered and active."""

    def __init__(self) -> None:
        self.rows = {"acme/verify": {"repo": "acme/verify", "active": True}}

    async def registered_as(self, repo: str) -> str | None:
        return repo.lower() if repo.lower() in self.rows else None

    async def get(self, repo: str) -> dict[str, Any] | None:
        return self.rows.get(repo.lower())

    async def set_active(self, repo: str, active: bool) -> dict[str, Any] | None:
        self.rows[repo.lower()]["active"] = active
        return self.rows[repo.lower()]


@pytest.mark.parametrize("dry_run", [True, False])
async def test_a_verify_repository_registered_before_a_layer_named_it_is_deactivated(dry_run: bool) -> None:
    """Every run of a registered verify repository is refused; the deactivate action switches the registration off,
    with the refusal production wires (``run_organization_action``) in front of it."""
    registry = _Registry()
    ctx = ActionContext(
        owner="acme",
        forge="github",
        facts={"acme/verify": {"repo": "acme/verify", "facts": {}, "default_branch": "main"}},
        registry=registry,  # type: ignore[arg-type]
        refusal=partial(_refusal, _request("acme/verify"), "deactivate", dry_run=dry_run),
    )
    [result] = await org_actions.run_action(ctx, "deactivate", ["acme/verify"], dry_run=dry_run)
    assert result.outcome == "done", f"not deactivated: {result.to_dict()}"
    assert registry.rows["acme/verify"]["active"] is dry_run, registry.rows


async def test_an_onboard_job_refused_meanwhile_reads_as_the_action_s_own_refusal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A layer names the repository between the onboard action's refusal and its job's start: the start's refusal is
    the action's plain refusal (Refused, its message alone), never an error of the class's name."""
    from embry0.api.v1 import org_actions as api
    from embry0.storage.repositories.repos import RegistrationRefused

    message = "cannot start an onboard job: acme/verify is a verify repository"

    async def started(*_args: Any, **_kwargs: Any) -> str:
        raise RegistrationRefused(message)

    async def no_key(*_args: Any, **_kwargs: Any) -> None:
        return None

    monkeypatch.setattr(api.jobs_api, "start_onboard_job", started)
    monkeypatch.setattr(api, "checked_run_with", no_key)
    with pytest.raises(org_actions.Refused) as refused:
        await api._JobStarter(SimpleNamespace()).start_onboard_job("acme/verify", "main")  # type: ignore[arg-type]
    assert str(refused.value) == message, str(refused.value)
