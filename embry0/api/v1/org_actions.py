"""Organization actions API (ADR 0010): act on the needs list.

``POST /orgs/{owner}/actions`` runs one action (register, hook, onboard,
watch, deactivate) over a list of repositories under the owner and reports
one outcome per repository. Admin-tier like every other organization write:
a hook or a registration points embry0's credentials, and later its spend,
at a repository. Every action is idempotent and ``dry_run`` answers what
would happen without touching anything.

Onboard and watch go through the same functions as ``POST /jobs`` and
``PUT /watcher/stacks/{owner}/{name}``, so they run the same checks (the
caller's repository allowlist among them) and write the same audit rows.
Watch is refused outright to a key with a repository allowlist: a stack's
selector, tracker and spend are the deployment's.
A run that changed anything starts a rediscovery the way
``POST /orgs/{owner}/discover`` does, so the needs list catches up.
"""

from __future__ import annotations

from functools import partial
from typing import Any

import structlog
from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from embry0.api.deps import request_actor, require_admin
from embry0.api.repo_allowlist import (
    enforce_deployment_allowlist,
    enforce_owner_allowlist,
    enforce_repo_allowlist,
    refusal_detail,
)
from embry0.api.schemas import RunWithRequest
from embry0.api.v1 import jobs as jobs_api
from embry0.api.v1.organizations import _facts_repo, _repo, _token_for, rediscover
from embry0.api.v1.run_with import checked_run_with
from embry0.api.v1.watcher_stacks import save_stack
from embry0.audit.helpers import emit_audit
from embry0.services import org_actions, org_discovery
from embry0.services.org_actions import ActionContext
from embry0.services.watcher_stacks import WatcherStack
from embry0.storage.repositories.repos import RegistrationRefused

logger = structlog.get_logger(__name__)
router = APIRouter()


class ActionBody(BaseModel):
    action: str = Field(pattern="^(register|hook|onboard|watch|deactivate)$")
    repos: list[str] = Field(min_length=1, max_length=500, description="full repository paths under the owner")
    dry_run: bool = Field(default=False, description="report what would happen; change nothing")
    force: bool = Field(
        default=False,
        description="onboard only: start another onboard job even when the last one completed without a QA config",
    )
    run_with: RunWithRequest | None = Field(
        default=None, description="onboard only: the model and key the onboard jobs run with"
    )


class _JobStarter:
    """Onboard jobs through ``POST /jobs``'s own function, as the calling principal."""

    def __init__(self, request: Request, run_with: RunWithRequest | None = None) -> None:
        self._request = request
        self._run_with = run_with

    def refusal(self, repo: str) -> str | None:
        return jobs_api.onboard_refusal(self._request, repo)

    async def start_onboard_job(self, repo: str, branch: str) -> str:
        try:
            # Checked per repository: the key must be one each of them may use.
            run_with = await checked_run_with(self._request, self._run_with, repo)
            return await jobs_api.start_onboard_job(self._request, repo=repo, branch=branch, run_with=run_with)
        except HTTPException as exc:
            raise org_actions.Refused(str(exc.detail)) from None
        except RegistrationRefused as exc:
            # A layer named it a verify repository after the action's own refusal: refused as that would have.
            raise org_actions.Refused(str(exc)) from None


class _Stacks:
    """The watcher stacks table, written through ``PUT /watcher/stacks``'s own function."""

    def __init__(self, request: Request, repository: Any) -> None:
        self._request = request
        self._repository = repository

    async def list_all(self) -> list[WatcherStack]:
        return list(await self._repository.list_all())

    async def upsert(self, stack: WatcherStack) -> WatcherStack:
        try:
            return await save_stack(self._request, stack)
        except HTTPException as exc:
            raise org_actions.Refused(str(exc.detail)) from None


async def _forge_client(
    request: Request, owner: str, forge: str, credential_id: str | None, forge_time: Any = None
) -> Any:
    """A GitHub client acting with the owner's credential, as probe and discovery do; with ``forge_time``, its waits
    measured against that deadline (#582)."""
    token, _source = await _token_for(request, owner, forge, credential_id)
    from embry0.execution.github_client import GitHubClient

    timed = {"sleep": forge_time.sleep, "before_wait": forge_time.before_wait} if forge_time is not None else {}
    return GitHubClient(default_token=token, max_attempts=2, owner_env_tokens=False, token_owner=owner, **timed)


async def _refusal(request: Request, name: str, repo: str, *, dry_run: bool) -> str | None:
    """What running the action ``name`` on ``repo`` is refused with, or None. A real run logs and audits a key's
    refusal, as every route that refuses a repository does; a dry run only says what it would be. An action that sets
    a repository up as a job's (``SETS_UP_A_JOBS_REPOSITORY``) is refused on a verify repository (spec 2026-12-10,
    section 17); ``hook`` and ``deactivate`` are not."""
    from embry0.workflows.verification_runs.config import verify_repository_refusal

    action = f"run the {name} action"
    if name in org_actions.SETS_UP_A_JOBS_REPOSITORY:
        verify = await verify_repository_refusal(getattr(request.app.state, "settings", None), repo, action=action)
        if verify is not None:
            return verify
    if dry_run:
        return refusal_detail(request, repo, action=action)
    try:
        await enforce_repo_allowlist(request, repo, action=action)
    except HTTPException as exc:
        return str(exc.detail)
    return None


@router.post("/orgs/{owner}/actions", dependencies=[require_admin])
async def run_organization_action(owner: str, body: ActionBody, request: Request) -> dict[str, Any]:
    """Run one action over repositories the owner's discovery saw.

    Outcomes per repository: ``done`` (changed, or would change under
    ``dry_run``), ``already`` (the state exists), ``skipped`` (a reason the
    caller can fix, in ``detail``), ``failed``. A second identical call
    reports ``already`` for every repository the first one changed, and
    changes nothing. ``rediscovery`` is the discovery run a real call that
    changed something started, or null.
    """
    await enforce_owner_allowlist(request, owner, action=f"run the {body.action} action")
    if body.action == "watch":
        # A stack's selector, tracker and spend are the deployment's to choose, and watch makes stacks with a
        # placeholder for them: refused to a key with an allowlist, a dry run included (embry0.api.v1.watcher_stacks).
        await enforce_deployment_allowlist(request, action="add watched stacks")
    org = await _repo(request).get(owner)
    if org is None:
        raise HTTPException(status_code=404, detail=f"no organization {owner}")
    if org.status != "active":
        raise HTTPException(status_code=409, detail=f"organization {org.owner} is {org.status}")
    facts = {row["repo"].lower(): row for row in await _facts_repo(request).list_for_owner(org.owner)}
    st = request.app.state
    config = getattr(st, "config", None)
    access = org.access if isinstance(org.access, dict) else {}
    hooks_allowed = access.get("hooks") if isinstance(access.get("hooks"), bool) else None
    webhook_url = org_actions.webhook_url_for(config)
    webhook_secret = str(getattr(config, "github_webhook_secret", "") or "")
    forge_client = None
    forge_time = request_time = None
    # The owner's token is fetched only when a hook could actually be made:
    # an action that is skipped for every repository needs no credential.
    org_hook = None
    if body.action == "hook" and org.forge == "github" and hooks_allowed and webhook_url and webhook_secret:
        from embry0.services.organizations import ForgeTime

        # The request's time, under the dashboard's timeout, and the clock each repository's share runs on.
        request_time, forge_time = ForgeTime(), ForgeTime()
        forge_client = await _forge_client(request, org.owner, org.forge, org.credential_id, forge_time)
        # Read once for the whole run, in at most a repository's share of the request's time: the organization's
        # own webhook delivers for every repository (ADR 0012). Not read in time, it is unknown, and each
        # repository's own hooks decide.
        origin = org_discovery.public_origin(str(getattr(config, "webhook_public_url", "") or ""))
        # Only an organization carries hooks of its own, as discovery reads them; a user's repositories have theirs.
        if access.get("owner_kind") == "organization":
            org_hook = await org_discovery.organization_hook_state(
                forge_client,
                org.owner,
                (origin,) if origin else (),
                forge_time=ForgeTime(min(org_actions.HOOK_REPO_SECONDS, request_time.left())),
            )
    stacks_repo = getattr(st, "watcher_stacks_repo", None)
    ctx = ActionContext(
        owner=org.owner,
        forge=org.forge,
        facts=facts,
        registry=getattr(st, "repos_repo", None),
        qa_configs=getattr(st, "qa_configs_repo", None),
        stacks=_Stacks(request, stacks_repo) if stacks_repo is not None else None,
        jobs=getattr(st, "jobs_repo", None),
        job_starter=_JobStarter(request, body.run_with),
        forge_client=forge_client,
        hooks_allowed=hooks_allowed,
        webhook_url=webhook_url,
        webhook_secret=webhook_secret,
        org_hook=org_hook,
        force=body.force,
        refusal=partial(_refusal, request, body.action, dry_run=body.dry_run),
        forge_time=forge_time,
        request_time=request_time,
    )
    # The hook action tries last the owner's repositories known to use up their share, so that repositories that
    # never answer do not take every identical request's time ahead of the rest (#586). What a request learns is noted
    # for the repositories it tried, and only those (org_actions.note_slowness). Kept in this process, one set per
    # organization, each bounded: a restart only forgets which repositories were slow.
    slow: dict[str, None] | None = None
    if forge_time is not None:
        slow_by_owner: dict[str, dict[str, None]] | None = getattr(st, "org_hook_slow", None)
        if slow_by_owner is None:
            slow_by_owner = st.org_hook_slow = {}
        slow = slow_by_owner.setdefault(org.owner.lower(), {})
        ctx.slow = tuple(slow)
    results = await org_actions.run_action(ctx, body.action, body.repos, dry_run=body.dry_run)
    if slow is not None:
        org_actions.note_slowness(slow, results)
        if not slow:
            st.org_hook_slow.pop(org.owner.lower(), None)
    rediscovery = None
    if not body.dry_run:
        await emit_audit(
            getattr(st, "db", None),
            "organization.action",
            actor=request_actor(request),
            details={
                "owner": org.owner,
                "action": body.action,
                "force": body.force,
                "results": [{"repo": r.repo, "outcome": r.outcome} for r in results],
            },
            audit_log_path=getattr(config, "audit_log_path", None),
        )
        if any(r.outcome == "done" for r in results):
            rediscovery = await rediscover(request, org, event="org_action_rediscovery_not_started")
    return {
        "owner": org.owner,
        "action": body.action,
        "dry_run": body.dry_run,
        "results": [r.to_dict() for r in results],
        "rediscovery": rediscovery,
    }
