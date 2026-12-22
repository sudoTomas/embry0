"""Organization actions: register, hook, onboard, watch and deactivate from the facts (ADR 0010).

Discovery leaves one fact row per repository under an owner and the needs
list turns those into things a person can act on. This module is the acting:
each action is a thin, idempotent wrapper over a code path embry0 already
has (the repo registry, the forge's webhook API, the onboard job, the
watcher stacks table), run over a list of repositories and reported one
outcome per repository. Nothing here decides; it does what it was asked and
says what happened, so the same call made twice reports ``already`` for
every repository it changed and changes nothing.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from typing import Any, Protocol

import httpx
import structlog

from embry0.services import org_webhooks
from embry0.services.org_discovery import OrgHookState, hook_points_here, public_origin
from embry0.services.org_needs import contents_unread
from embry0.services.org_webhooks import RELIST_SECONDS, send_create, timed
from embry0.services.organizations import CreateUnanswered, ForgeOutage, ForgeTime, ProbeOutOfTime, outage_of
from embry0.services.watcher_stacks import WatcherStack

logger = structlog.get_logger(__name__)

ACTIONS = ("register", "hook", "onboard", "watch", "deactivate")
#: The actions that set a repository up as a job's, never run on a verify repository (spec 2026-12-10, section 17).
#: ``hook`` and ``deactivate`` set nothing up: a webhook only delivers, and deactivating is how a verify repository
#: registered before a settings layer named it is switched off.
SETS_UP_A_JOBS_REPOSITORY = frozenset({"register", "onboard", "watch"})
OUTCOMES = ("done", "already", "skipped", "failed")

#: The job statuses that mean an onboard job is still in flight.
LIVE_JOB_STATUSES = frozenset({"pending", "running", "awaiting_input", "paused"})

#: The events docs/webhooks.md subscribes a GitHub webhook to.
GITHUB_HOOK_EVENTS = org_webhooks.INTAKE_EVENTS

#: The path the GitHub webhook route is mounted at; the organization
#: webhook posts to the same one.
GITHUB_HOOK_PATH = org_webhooks.WEBHOOK_PATH


class Registry(Protocol):
    async def registered_as(self, repo: str) -> str | None: ...

    async def register(self, repo: str, notes: str = "", forge: str = "") -> dict[str, Any]: ...

    async def get(self, repo: str) -> dict[str, Any] | None: ...

    async def set_active(self, repo: str, active: bool) -> dict[str, Any] | None: ...


class QaConfigs(Protocol):
    async def get(self, repo: str) -> dict[str, Any] | None: ...


class Stacks(Protocol):
    async def list_all(self) -> list[WatcherStack]: ...

    async def upsert(self, stack: WatcherStack) -> WatcherStack: ...


class Jobs(Protocol):
    async def list_all(self, **kwargs: Any) -> tuple[list[dict[str, Any]], int]: ...


class JobStarter(Protocol):
    """The path ``POST /jobs {"pipeline": "onboard"}`` takes, with every check it runs first.

    ``refusal`` is what those checks would say about the caller on ``repo``,
    with no side effect, so a dry run can answer honestly; None means they
    would pass. ``start_onboard_job`` runs them for real and raises
    :class:`Refused` when one says no.
    """

    def refusal(self, repo: str) -> str | None: ...

    async def start_onboard_job(self, repo: str, branch: str) -> str: ...


class ForgeClient(Protocol):
    async def get(self, path: str, **kwargs: Any) -> Any: ...

    async def post(self, path: str, **kwargs: Any) -> Any: ...


class Refused(Exception):
    """A path an action reuses said no; the message is its reason, shown as the result's detail."""


@dataclass(frozen=True)
class ActionResult:
    repo: str
    outcome: str
    detail: str
    #: For the ``hook`` action: ``slow`` when the repository was tried and used up its share of the request's time,
    #: ``answered`` when it was tried and answered within it, empty when it was not tried (#586). Not part of the answer.
    timing: str = field(default="", compare=False)

    def to_dict(self) -> dict[str, Any]:
        return {"repo": self.repo, "outcome": self.outcome, "detail": self.detail}


@dataclass
class ActionContext:
    """Everything an action may touch, so the service never reaches for app state.

    ``facts`` maps a repository (any case) to its discovery row. A ``None``
    collaborator fails only the action that needs it, with the reason, so a
    deployment without a watcher or an executor still gets an honest answer
    for the other actions. ``org_hook`` is what the owner's organization
    webhook does for this deployment (``org_discovery.organization_hook_state``),
    read live by the caller for the hook action: a repository hook next to one
    that delivers, or next to one switched off that someone later switches on,
    would make the forge send each event twice.
    ``force`` is for onboard only: start another job even when the last one
    completed without storing a QA config.
    ``refusal`` says what the caller is refused with on a repository, or
    None: a repository it is refused on fails with that reason, and the
    action does not touch it.
    """

    owner: str
    forge: str
    facts: dict[str, dict[str, Any]]
    registry: Registry | None = None
    qa_configs: QaConfigs | None = None
    stacks: Stacks | None = None
    jobs: Jobs | None = None
    job_starter: JobStarter | None = None
    forge_client: ForgeClient | None = None
    hooks_allowed: bool | None = None
    webhook_url: str | None = None
    webhook_secret: str = ""
    org_hook: OrgHookState | None = None
    force: bool = False
    refusal: Callable[[str], Awaitable[str | None]] | None = None
    #: The deadline ``forge_client`` waits by, started again for each repository's ``hook`` (#582).
    forge_time: ForgeTime | None = None
    #: The whole request's time for the ``hook`` action, under the dashboard's timeout: each repository's share comes
    #: out of it, and the repositories it does not reach are not tried (#582).
    request_time: ForgeTime | None = None
    #: Repositories (any case) known to use up their share, the one noted longest ago first (note_slowness): acted on
    #: after the rest, in that order, so that repositories that never answer do not take every request's time ahead of
    #: them, and one noted slow that answers again is reached as the others are noted again (#586). The results are in
    #: the order asked whatever the order acted in.
    slow: tuple[str, ...] = ()


#: The most of the request's time one repository's ``hook`` may take, so a slow one does not leave the rest none (#582).
HOOK_REPO_SECONDS = 10.0
#: A repository's ``hook`` is tried only with this much of the request's time left: enough for its listing, its create
#: and the look after it. The rest are skipped, not tried, and a second run (the action is idempotent) goes on.
HOOK_MIN_SECONDS = 2 * RELIST_SECONDS
#: The detail of a repository the request's time did not reach.
NOT_TRIED = "not tried: out of time, run again"
#: The most repositories an owner's known-slow set holds (note_slowness), as many as one request may ask; past it the
#: one noted longest ago is dropped.
SLOW_REPOS_CAP = 500


def note_slowness(slow: dict[str, None], results: list[ActionResult]) -> None:
    """Update ``slow``, an owner's repositories known to use up their share (lowercased, the one noted longest ago
    first), from a ``hook`` request's results (#586).

    Only a repository the request tried changes it: one that used up its share is added, one that answered within
    it is removed. One it did not try (out of time, refused, not seen by discovery) changes nothing, so a request for
    other repositories, a dry run or a key limited to a few never undoes what earlier requests learned. Bounded at
    :data:`SLOW_REPOS_CAP` entries."""
    for result in results:
        key = result.repo.lower()
        if result.timing == "slow":
            slow.pop(key, None)
            slow[key] = None
        elif result.timing == "answered":
            slow.pop(key, None)
    while len(slow) > SLOW_REPOS_CAP:
        slow.pop(next(iter(slow)))


def webhook_url_for(config: Any) -> str | None:
    """The URL a GitHub webhook on this deployment posts to, or None when unknown.

    Only ``WEBHOOK_PUBLIC_URL`` names it. The dashboard's public origin is
    not a fallback: its vhost answers 404 on the webhook paths, and the
    webhook tunnel is a hostname of its own. A loopback value is one no
    forge can reach, so it counts as unknown too: the rule the organization
    webhook install and discovery apply (``org_discovery.public_origin``).
    """
    origin = public_origin(str(getattr(config, "webhook_public_url", "") or ""))
    return org_webhooks.hook_target(origin) if origin else None


def _json(resp: Any) -> Any:
    try:
        return resp.json()
    except Exception:  # noqa: BLE001 - a non-JSON body is "nothing"
        return None


def _default_logql(repo: str) -> str:
    """A placeholder selector naming the whole repository, so it matches no other owner's repository of the name."""
    return f'{{repo="{repo}"}}'


async def _register(ctx: ActionContext, repo: str, facts: dict[str, Any], dry_run: bool) -> ActionResult:
    if ctx.registry is None:
        return ActionResult(repo, "failed", "repo registry not initialized")
    existing = await ctx.registry.registered_as(repo)
    if existing is not None:
        return ActionResult(repo, "already", "registered" if existing == repo else f"registered as {existing}")
    if dry_run:
        return ActionResult(repo, "done", f"would register on {ctx.forge}")
    await ctx.registry.register(repo, notes=f"registered from organization {ctx.owner}", forge=ctx.forge)
    return ActionResult(repo, "done", f"registered on {ctx.forge}")


async def _hook(ctx: ActionContext, repo: str, facts: dict[str, Any], dry_run: bool) -> ActionResult:
    """Create the repository's webhook, its calls within its share of the request's time (#582): what is left of
    ``request_time``, at most :data:`HOOK_REPO_SECONDS`. With less than :data:`HOOK_MIN_SECONDS` left it is not tried,
    and says so, so that a request of many repositories is answered under the dashboard's timeout."""
    if ctx.forge_time is None:
        return await _hook_now(ctx, repo, facts, dry_run)
    left = ctx.request_time.left() if ctx.request_time is not None else HOOK_REPO_SECONDS
    if left < HOOK_MIN_SECONDS:
        return ActionResult(repo, "skipped", NOT_TRIED)
    share = min(HOOK_REPO_SECONDS, left)
    ctx.forge_time.restart(share)
    try:
        result = await _hook_now(ctx, repo, facts, dry_run)
    except ProbeOutOfTime:
        result = ActionResult(repo, "failed", f"GitHub did not answer within {round(share, 1):g} seconds")
    except ForgeOutage as exc:
        # A wait the forge asked for, longer than what is left of the deadline: answered at once.
        result = ActionResult(repo, "failed", exc.says("GitHub", what="the request"))
    # Within the time kept back for the look after a create: it took its share, all but that look at least.
    return replace(result, timing="slow" if ctx.forge_time.left() <= org_webhooks.RELIST_SECONDS else "answered")


async def _hook_now(ctx: ActionContext, repo: str, facts: dict[str, Any], dry_run: bool) -> ActionResult:
    # Only the live listing decides "already", and only a hook on the
    # WEBHOOK_PUBLIC_URL origin counts: discovery's hook_present may be stale
    # or set by another origin, and the dashboard's public vhost answers 404
    # on the webhook paths, so a hook there delivers nothing.
    if ctx.forge != "github":
        return ActionResult(repo, "skipped", f"webhooks on {ctx.forge} are not created in this release")
    if ctx.hooks_allowed is not True:
        said = "nothing" if ctx.hooks_allowed is None else "no"
        return ActionResult(
            repo, "skipped", f"the credential cannot manage webhooks (the probe said {said}); probe the owner again"
        )
    if not ctx.webhook_url:
        return ActionResult(repo, "skipped", "the public webhook URL is unknown: set WEBHOOK_PUBLIC_URL")
    if not ctx.webhook_secret:
        return ActionResult(repo, "skipped", "GITHUB_WEBHOOK_SECRET is not set, so deliveries could not be verified")
    if ctx.forge_client is None:
        return ActionResult(repo, "failed", "no forge client for the owner's credential")
    if ctx.org_hook == "delivers":
        return ActionResult(
            repo, "already", "the organization webhook delivers its events here, so it needs no hook of its own"
        )
    if ctx.org_hook == "inert":
        return ActionResult(
            repo,
            "skipped",
            "the organization webhook points here but is switched off, does not send issue, issue comment and "
            "pull request events, or posts them as form data rather than JSON: fix it on GitHub, then run discovery "
            "again",
        )
    # An outage says nothing of the credential (#579): the action fails, naming what the forge did, rather than
    # being skipped as a webhook it cannot list.
    try:
        listing = await timed(ctx.forge_time, ctx.forge_client.get(f"/repos/{repo}/hooks", params={"per_page": 100}))
    except httpx.RequestError:
        return ActionResult(repo, "failed", "GitHub could not be reached")
    outage = outage_of(listing)
    if outage is not None:
        return ActionResult(repo, "failed", outage.says("GitHub", what="the request"))
    if listing.status_code != 200:
        return ActionResult(repo, "skipped", f"cannot list webhooks (HTTP {listing.status_code})")
    hooks = _json(listing)
    origin = ctx.webhook_url.removesuffix(GITHUB_HOOK_PATH)
    if hook_points_here(hooks if isinstance(hooks, list) else [], (origin,)):
        return ActionResult(repo, "already", f"a webhook already posts to {origin}")
    if dry_run:
        return ActionResult(repo, "done", f"would create a webhook posting to {ctx.webhook_url}")
    # Sent once, or again only after a rate limit (send_create, #582): a forge that stored the hook and whose answer
    # was an outage, or was lost, would answer a second create with a 422. After such an answer, or none in its time,
    # the hooks are listed once more instead; a rate-limited create was not made, and is not looked for.
    lost_answer: str | None = None
    try:
        created = await send_create(
            ctx.forge_client,
            f"/repos/{repo}/hooks",
            {
                "name": "web",
                "active": True,
                "events": list(GITHUB_HOOK_EVENTS),
                "config": {"url": ctx.webhook_url, "content_type": "json", "secret": ctx.webhook_secret},
            },
            forge_time=ctx.forge_time,
        )
    except httpx.RequestError:
        lost_answer = "GitHub could not be reached"
    except CreateUnanswered:
        lost_answer = "GitHub did not answer the create in time, nor list the webhook after it: it may have been made"
    else:
        outage = outage_of(created)
        if outage is not None and outage.rate_limited:
            return ActionResult(repo, "failed", outage.says("GitHub", what="the request"))
        lost_answer = outage.says("GitHub", what="the request") if outage is not None else None
    if lost_answer is not None:
        try:
            again = await timed(ctx.forge_time, ctx.forge_client.get(f"/repos/{repo}/hooks", params={"per_page": 100}))
        except (httpx.RequestError, ForgeOutage, ProbeOutOfTime):
            return ActionResult(repo, "failed", lost_answer)
        listed = _json(again) if again.status_code == 200 else None
        if hook_points_here(listed if isinstance(listed, list) else [], (origin,)):
            return ActionResult(
                repo, "done", f"webhook created, posting to {ctx.webhook_url} (GitHub's answer was lost)"
            )
        return ActionResult(repo, "failed", lost_answer)
    if created.status_code != 201:
        return ActionResult(repo, "failed", f"the forge refused the webhook (HTTP {created.status_code})")
    return ActionResult(repo, "done", f"webhook created, posting to {ctx.webhook_url}")


async def _onboard_jobs(ctx: ActionContext, repo: str) -> list[dict[str, Any]]:
    """The repository's recent onboard jobs, newest first."""
    if ctx.jobs is None:
        return []
    # Filtered in the query: a filter applied after a LIMIT would let newer
    # jobs of other pipelines push the last onboard job out of the window.
    rows, _total = await ctx.jobs.list_all(repo=repo, pipeline_template="onboard", limit=10)
    return rows


async def _onboard(ctx: ActionContext, repo: str, facts: dict[str, Any], dry_run: bool) -> ActionResult:
    if ctx.registry is None:
        return ActionResult(repo, "failed", "repo registry not initialized")
    # The onboard job clones through the registry's forge and fails with
    # ERR_REPO_UNREGISTERED otherwise, so an unregistered repository is a
    # skip here rather than a job that cannot succeed.
    registered = await ctx.registry.registered_as(repo)
    if registered is None:
        return ActionResult(repo, "skipped", "not registered: run register first")
    if ctx.qa_configs is not None and await ctx.qa_configs.get(registered) is not None:
        return ActionResult(repo, "already", "a QA config is stored")
    jobs = await _onboard_jobs(ctx, registered)
    live = next((row for row in jobs if row.get("status") in LIVE_JOB_STATUSES), None)
    if live is not None:
        return ActionResult(repo, "already", f"onboard job {live.get('job_id')} is {live.get('status')}")
    # A job that completed and left no QA config would most likely do the
    # same again, and it spends; starting another takes a person's say-so.
    last = jobs[0] if jobs else None
    if last is not None and last.get("status") == "completed" and not ctx.force:
        return ActionResult(
            repo,
            "skipped",
            f"onboard job {last.get('job_id')} completed without storing a QA config; pass force=true to start another",
        )
    if not facts.get("boot_hint"):
        if contents_unread(facts):
            # #627 review: nobody read its contents, so whether there is something to start is not known.
            return ActionResult(
                repo,
                "skipped",
                "its contents could not be read, so whether the onboard job has something to start is unknown; "
                "run discovery again",
            )
        return ActionResult(repo, "skipped", "no boot hint was found, so the onboard job has nothing to start")
    branch = str(facts.get("default_branch") or "main")
    if ctx.job_starter is None:
        return ActionResult(repo, "failed", "executor not initialized")
    if dry_run:
        refusal = ctx.job_starter.refusal(registered)
        if refusal is not None:
            return ActionResult(repo, "failed", refusal)
        return ActionResult(repo, "done", f"would start an onboard job on {branch}")
    job_id = await ctx.job_starter.start_onboard_job(registered, branch)
    return ActionResult(repo, "done", f"onboard job {job_id} started on {branch}")


async def _watch(ctx: ActionContext, repo: str, facts: dict[str, Any], dry_run: bool) -> ActionResult:
    if ctx.stacks is None:
        return ActionResult(repo, "failed", "watcher storage not initialized")
    # Forge repository names are case-insensitive and the stacks table keys
    # on the exact spelling, so a stack under any case is this repository's.
    key = repo.lower()
    existing = next((s for s in await ctx.stacks.list_all() if s.repo.lower() == key), None)
    if existing is not None:
        same = existing.repo == repo
        return ActionResult(
            repo, "already", "a watcher stack exists" if same else f"a watcher stack exists as {existing.repo}"
        )
    tracker = "gitlab" if ctx.forge == "gitlab" else "github"
    if dry_run:
        return ActionResult(repo, "done", f"would add a disabled watcher stack filing to {tracker}")
    await ctx.stacks.upsert(WatcherStack(repo=repo, logql=_default_logql(repo), tracker=tracker, enabled=False))
    return ActionResult(repo, "done", f"disabled watcher stack added filing to {tracker}; set its LogQL and enable it")


async def _deactivate(ctx: ActionContext, repo: str, facts: dict[str, Any], dry_run: bool) -> ActionResult:
    # The answer to a repository that left the listing (ADR 0016). The row
    # goes inactive through the call PUT /repos/{repo}/-/active makes: it stays
    # registered and is hidden from listings, never deleted, and the same
    # route turns it back on.
    if ctx.registry is None:
        return ActionResult(repo, "failed", "repo registry not initialized")
    registered = await ctx.registry.registered_as(repo)
    row = await ctx.registry.get(registered) if registered is not None else None
    if registered is None or row is None:
        return ActionResult(repo, "already", "not registered, so nothing is active")
    if not row.get("active"):
        return ActionResult(repo, "already", "inactive" if registered == repo else f"inactive as {registered}")
    if dry_run:
        return ActionResult(repo, "done", f"would deactivate the registration {registered}")
    await ctx.registry.set_active(registered, False)
    return ActionResult(repo, "done", f"registration {registered} deactivated")


_Action = Callable[[ActionContext, str, dict[str, Any], bool], Awaitable[ActionResult]]
_RUNNERS: dict[str, _Action] = {
    "register": _register,
    "hook": _hook,
    "onboard": _onboard,
    "watch": _watch,
    "deactivate": _deactivate,
}


async def _act(
    ctx: ActionContext,
    runner: _Action,
    action: str,
    asked: str,
    key: str,
    prefix: str,
    facts_by_key: dict[str, dict[str, Any]],
    dry_run: bool,
) -> ActionResult:
    """One repository's outcome (:func:`run_action`)."""
    if not key.startswith(prefix):
        return ActionResult(asked, "skipped", f"not under {ctx.owner}")
    refused = await ctx.refusal(asked) if ctx.refusal is not None else None
    if refused is not None:
        return ActionResult(asked, "failed", refused)
    row = facts_by_key.get(key)
    if row is None:
        return ActionResult(asked, "skipped", "not seen by discovery; run discovery first")
    repo = str(row.get("repo") or key)
    if row.get("archived") and action != "deactivate":
        return ActionResult(repo, "skipped", "archived")
    facts = dict(row.get("facts") or {})
    facts.setdefault("default_branch", row.get("default_branch"))
    try:
        return await runner(ctx, repo, facts, dry_run)
    except Refused as exc:
        return ActionResult(repo, "failed", str(exc))
    except Exception as exc:  # noqa: BLE001 - one repository's error is its own result
        logger.warning("org_action_repo_failed", owner=ctx.owner, action=action, repo=repo, error=type(exc).__name__)
        return ActionResult(repo, "failed", f"{type(exc).__name__}: {str(exc)[:200]}")


async def run_action(ctx: ActionContext, action: str, repos: list[str], *, dry_run: bool = False) -> list[ActionResult]:
    """One outcome per repository, in the order asked, duplicates folded.

    A repository is acted on only when discovery saw it under this owner
    and, for every action but ``deactivate``, it is not archived; anything
    else is a skip that says why. An archived repository takes no new work,
    but its registration can still be switched off: one archived when it
    was last listed and deleted since is what the ``repo_vanished`` need
    proposes deactivating (ADR 0016). It is acted on under the spelling the
    forge reported, whatever case was asked. One repository's error, or a refusal from the path an action
    reuses, is its own ``failed`` result and the rest still run.

    A repository the caller may not act on (``ctx.refusal``) is refused before discovery's facts are read: its
    ``failed`` result, under the name it was asked by, is the same whether or not discovery saw it.
    """
    runner = _RUNNERS.get(action)
    if runner is None:
        raise ValueError(f"unknown action {action!r}; expected one of {list(ACTIONS)}")
    facts_by_key = {key.lower(): row for key, row in ctx.facts.items()}
    prefix = f"{ctx.owner.lower()}/"
    asked_once: list[tuple[str, str]] = []
    seen: set[str] = set()
    for asked in repos:
        key = asked.strip().lower()
        if not key or key in seen:
            continue
        seen.add(key)
        asked_once.append((asked.strip(), key))
    # Acted on in the order asked, those known slow after the rest, the one noted longest ago first (#586): one noted
    # again moves to the end, so one that answers again comes forward. Answered in the order asked.
    slow = {r.lower(): rank for rank, r in enumerate(ctx.slow)}
    order = sorted(range(len(asked_once)), key=lambda n: (asked_once[n][1] in slow, slow.get(asked_once[n][1], 0)))
    answers: dict[int, ActionResult] = {}
    for n in order:
        asked, key = asked_once[n]
        answers[n] = await _act(ctx, runner, action, asked, key, prefix, facts_by_key, dry_run)
    results = [answers[n] for n in range(len(asked_once))]
    logger.info(
        "org_action_run",
        owner=ctx.owner,
        action=action,
        dry_run=dry_run,
        **{outcome: sum(1 for r in results if r.outcome == outcome) for outcome in OUTCOMES},
    )
    return results
