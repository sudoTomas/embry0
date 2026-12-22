"""Organizations API (ADR 0010): the forge owners embry0 maintains as a whole.

Reads are operator-tier like the rest of the registry; writes are admin-tier,
because registering an owner points embry0's credentials and, later, its
spend at every repository under it. Who registered an owner (``created_by``)
is shown as ``GET /audit`` shows actors (:mod:`embry0.api.actor_visibility`).
"""

from __future__ import annotations

import asyncio
import json
from typing import Any, cast

import httpx
import structlog
from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, field_validator
from starlette.types import Scope

from embry0.api.actor_visibility import Shown, actor_shown
from embry0.api.deps import request_actor, require_admin
from embry0.api.repo_allowlist import (
    OWNER_WIDE_CREDENTIAL,
    answer_as_missing,
    covered_slugs,
    enforce_no_allowlist,
    enforce_owner_allowlist,
    enforce_owner_named,
    enforce_repo_allowlist,
    key_covers,
    restricted_key_name,
)
from embry0.api.repository_reads import covered, owner_hidden
from embry0.api.schemas import RunWithRequest
from embry0.api.schemas.repo_path import validate_repo_path
from embry0.api.served import ServedRoute
from embry0.api.v1.credentials import key_owns_credential
from embry0.api.v1.run_with import checked_run_with
from embry0.api.v1.settings import set_section_keys
from embry0.audit.helpers import emit_audit
from embry0.execution.pull_requests import PullRequests
from embry0.services import org_discovery, org_maintain, org_webhooks
from embry0.services import organizations as org_service
from embry0.services.context_audit import InvalidRun, SettingsUnreadable, UnknownRepository, UnsupportedForge
from embry0.services.org_discovery import Discovery
from embry0.services.organizations import FORGES, STATUSES, AccessProbe, Organization
from embry0.storage.repositories.org_repos import OrgReposRepository
from embry0.storage.repositories.organizations import OrganizationsRepository

logger = structlog.get_logger(__name__)
router = APIRouter(route_class=ServedRoute)


class OrganizationBody(BaseModel):
    owner: str = Field(
        min_length=1, max_length=200, description="the forge owner: a GitHub organization or user, or a GitLab group"
    )
    forge: str = Field(default="github", pattern="^(github|gitlab)$")
    credential_id: str | None = Field(
        default=None,
        description="a forge_token credential from the registry; absent means the environment token for this owner",
    )
    display_name: str | None = Field(default=None, max_length=200)
    settings: dict[str, Any] = Field(
        default_factory=dict,
        description=(
            "settings from the list PATCH takes, checked the same way; registering an owner again "
            "merges them into the stored ones"
        ),
    )
    probe: bool = Field(default=True, description="call the forge to learn what the credential can do before storing")


class ProbeBody(BaseModel):
    owner: str = Field(
        min_length=1, max_length=200, description="the forge owner: a GitHub organization or user, or a GitLab group"
    )
    forge: str = Field(default="github", pattern="^(github|gitlab)$")
    credential_id: str | None = Field(
        default=None,
        description="a forge_token credential from the registry; absent means the environment token for this owner",
    )


class StatusBody(BaseModel):
    status: str = Field(pattern="^(active|paused|removed)$")


class PatchBody(BaseModel):
    # forbid: {"auto_register": true} at the top level is a mistake that would
    # otherwise answer 200 and change nothing.
    model_config = ConfigDict(extra="forbid")

    display_name: str | None = Field(default=None, max_length=200)
    settings: dict[str, Any] | None = Field(
        default=None, description="settings to set, merged into the stored ones; an unknown key is refused"
    )


#: What a probe naming a credential the key may not see is refused, in the log and the audit row.
_PROBE_WITH = "probe an owner with a credential"


def _repo(request: Request) -> OrganizationsRepository:
    repository = getattr(request.app.state, "organizations_repo", None)
    if repository is None:
        raise HTTPException(status_code=503, detail="organization storage not initialized")
    return cast("OrganizationsRepository", repository)


async def _token_for(
    request: Request, owner: str, forge: str, credential_id: str | None, *, own_only: bool = False
) -> tuple[str, str]:
    """The secret embry0 would act with at ``owner``, and where it came from.

    ``own_only``: a credential the caller names that is not its key's own (:func:`key_owns_credential`) answers as
    one that does not exist, at the step that finds it does, before anything else about it is checked or its secret
    decrypted; the refusal logged and audited. For a route whose caller names any credential by its id.
    """
    st = request.app.state
    if credential_id:
        credentials_repo = getattr(st, "credentials_repo", None)
        secrets = getattr(st, "secrets_provider", None)
        if credentials_repo is None or secrets is None:
            raise HTTPException(status_code=503, detail="credential storage not initialized")
        row = await credentials_repo.get(credential_id)
        missing = HTTPException(status_code=404, detail="credential not found")
        if row is None:
            raise missing
        if own_only and not await key_owns_credential(request, row):
            await answer_as_missing(request, f"credential {credential_id}", missing, action=_PROBE_WITH)
        if row["kind"] != "forge_token" or row["provider"] != forge:
            raise HTTPException(status_code=422, detail=f"credential {credential_id} is not a {forge} forge token")
        if row["status"] != "ok":
            raise HTTPException(status_code=422, detail=f"credential {credential_id} is {row['status']}")
        return await secrets.decrypt(row["secret_ciphertext"]), f"registry:{row['label']}"
    config = getattr(st, "config", None)
    if forge == "gitlab":
        token = str(getattr(config, "gitlab_token", "") or "")
        key = "GITLAB_TOKEN"
    else:
        from embry0.execution.github_tokens import env_key, resolve_github_token

        resolver = getattr(st, "credential_resolver", None)
        if resolver is not None:
            # An owner's variable another registered owner reads too serves neither of them.
            token, _served = await resolver.owner_env_token(owner, "github")
        else:
            token = resolve_github_token(owner, str(getattr(config, "github_token", "") or ""))
        key = env_key(owner)
    if not token:
        raise HTTPException(
            status_code=422,
            detail=f"no {forge} credential for {owner}: pick one from the registry or set {key}",
        )
    return token, f"env:{key}"


def _owner_name(raw: str) -> str:
    owner = raw.strip().lower()
    if "/" in owner:
        raise HTTPException(status_code=422, detail="an organization is a forge owner, with no slash")
    return owner


async def probe_access(request: Request, owner: str, forge: str, token: str) -> AccessProbe:
    """Ask the forge what ``token`` can do at ``owner``.

    A forge that never answers (a refused connection, a failed name lookup, a
    timeout) is a 502 naming it (#379): the caller is told the forge could not
    be reached, which a 500 does not say and a probe result would only guess
    at. So is one that answers with an outage (a 5xx, a 429, a 403 carrying a
    rate-limit signal) once the client's retries are spent, and one that does
    not answer within the probe's deadline (#571): none is an answer about
    access, and read as one it stored "not visible" over what an earlier probe
    found.
    """
    config = getattr(request.app.state, "config", None)
    try:
        if forge == "gitlab":
            from embry0.execution.tls import load_ca_pem

            return await org_service.probe_gitlab(
                owner,
                token,
                gitlab_url=str(getattr(config, "gitlab_url", "") or ""),
                ca_pem=load_ca_pem(str(getattr(config, "gitlab_ca_bundle", "") or "")),
            )
        return await org_service.probe_github(owner, token)
    except (httpx.RequestError, org_service.ForgeOutage, org_service.ProbeOutOfTime) as exc:
        raise _forge_failed("organization_probe_unreachable", owner, forge, exc, what="the probe") from exc


def _forge_failed(event: str, owner: str, forge: str, exc: Exception, *, what: str) -> HTTPException:
    """The 502 for a call the forge did not answer about: never reached (a transport error), an outage or a rate
    limit (:class:`embry0.services.organizations.ForgeOutage`), or past the probe's deadline. Logged as ``event``
    with the owner, the forge, the error's class (not its text, which can carry the request's URL), the status and
    the wait the forge named. Shared by the probe and the organization webhook routes (#571, #579)."""
    name = "GitLab" if forge == "gitlab" else "GitHub"
    outage = exc if isinstance(exc, org_service.ForgeOutage) else None
    logger.warning(
        event,
        owner=owner,
        forge=forge,
        error=type(exc).__name__,
        status=outage.status if outage else None,
        rate_limited=outage.rate_limited if outage else None,
        wait=outage.wait if outage else None,
        cause=_root_cause(exc),
    )
    if outage is not None:
        detail = outage.says(name, what=what)
    elif isinstance(exc, org_service.CreateUnanswered):
        detail = (
            f"{name} did not answer the create in time, nor list the webhook after it: it may have been made; "
            "install again to see (a webhook already there is kept)"
        )
    elif isinstance(exc, org_service.ProbeOutOfTime):
        detail = f"{name} did not answer within {org_service.PROBE_SECONDS:g} seconds"
    else:
        detail = f"{name} could not be reached"
    return HTTPException(status_code=502, detail=detail)


def _root_cause(exc: BaseException) -> str | None:
    """The class of the error at the bottom of ``exc``'s chain, through its causes and contexts: what failed under the
    client (``ConnectionRefusedError``, ``gaierror`` for a name that does not resolve, ``SSLError``), or None when
    ``exc`` has nothing under it."""
    seen = {id(exc)}
    root: BaseException | None = None
    under = exc.__cause__ or exc.__context__
    while under is not None and id(under) not in seen:
        seen.add(id(under))
        root = under
        under = under.__cause__ or under.__context__
    return type(root).__name__ if root is not None else None


def _split_moved(settings: dict[str, Any]) -> dict[str, Any]:
    """Take the settings that moved into the settings document out of ``settings``, and return them, each as it is
    written into the organization's layer (:attr:`embry0.services.organizations.MovedSetting.write`)."""
    moved = {key: settings.pop(key) for key in list(settings) if key in org_service.MOVED}
    for key, value in moved.items():
        write = org_service.MOVED[key].write
        if write is not None and value is not None:
            moved[key] = write(value)
    return moved


def _refuse_moved(moved: dict[str, Any]) -> None:
    """Refuse, with 422 and before anything is stored, a moved setting its section would refuse as a layer's own
    value: so ``POST /orgs`` never registers an owner and then refuses the layer it writes."""
    from embry0.settings.registry import SectionRefused
    from embry0.settings.sections import CATALOG

    problems: list[str] = []
    for key, value in moved.items():
        target = org_service.MOVED[key]
        section = CATALOG.get(target.section)
        if section is None or value is None:
            continue
        try:
            section.validate_alone({target.key: value})
        except SectionRefused as exc:
            problems.extend(f"{key}: {error.get('msg')}" for error in exc.errors)
    if problems:
        raise HTTPException(status_code=422, detail="; ".join(problems))


async def _write_moved(request: Request, owner: str, moved: dict[str, Any]) -> list[dict[str, Any]]:
    """Write each moved setting into the organization's layer, as ``PATCH /config/settings/{section}?owner=``
    would, and say so: one note per setting, naming its key now and the release that stops taking it here.

    A null takes the key out of the layer, so the organization reads the deployment's value again, as a
    null here always meant.
    """
    sections: dict[str, dict[str, Any]] = {}
    for key, value in moved.items():
        target = org_service.MOVED[key]
        sections.setdefault(target.section, {})[target.key] = value
    for section, keys in sections.items():
        legacy = ", ".join(key for key in moved if org_service.MOVED[key].section == section)
        await set_section_keys(request, section, keys, owner=owner, reason=f"{legacy} on the organization (deprecated)")
    return [
        {
            "setting": key,
            "moved_to": org_service.MOVED[key].path,
            "removed_in": org_service.MOVED_SETTINGS_REMOVED_IN,
            "detail": (
                f"Deprecated: {key} is the settings document's {org_service.MOVED[key].path} now, set in the "
                f"organization's layer (PATCH /api/v1/config/settings/{org_service.MOVED[key].section}?owner={owner}). "
                f"It was written there; this route stops taking it in {org_service.MOVED_SETTINGS_REMOVED_IN}."
            ),
        }
        for key in moved
    ]


async def _org_view(request: Request, org: Organization, shown: Shown) -> dict[str, Any]:
    """An owner as a reader sees it: who registered it, as ``GET /audit`` shows actors, and the repository its forge
    probe sampled only when the caller's key covers it (embry0.api.repository_reads).

    To a key with an allowlist the owner's repository counts count only the repositories it covers: ``repo_count``
    is its newest finished discovery run's count of them (:func:`_run_view`), and the forge probe's
    ``repo_count``, a count of every repository the credential sees, is null."""
    view = {**org.to_dict(), "created_by": shown(org.created_by)}
    sample = view["access"].get("sample_repo")
    if sample is not None and not key_covers(request, str(sample)):
        view["access"] = {**view["access"], "sample_repo": None}
    if covered_slugs(request) is not None:
        runs = await _runs_shown(request, org.owner, limit=20)
        finished = next((run for run in runs if run["status"] == "done"), None)
        view["repo_count"] = finished["summary"].get("repos") if finished is not None else None
        if "repo_count" in view["access"]:
            view["access"] = {**view["access"], "repo_count": None}
    return view


def _run_view(run: dict[str, Any], rows: list[dict[str, Any]]) -> dict[str, Any]:
    """A discovery run counted over ``rows``, the facts discovery keeps of the repositories a key covers: the run's
    repository counts (``repos_total``, ``repos_seen`` and each count of its summary) are those of the rows the run
    stamped, and ``vanished``, ``vanished_confirmed`` the rows it found gone. Its comparison of the owner's record
    with the whole listing (``count_gap``) is left out: it counts repositories the key does not cover."""
    stamped = [row for row in rows if row.get("run_id") == run["id"]]
    shown = dict(run, repos_seen=len(stamped), repos_total=None if run["repos_total"] is None else len(stamped))
    if not run["summary"]:
        return shown  # a run still reading has no summary yet
    facts = [
        org_discovery.RepoFacts(
            owner=str(row["owner"]), repo=str(row["repo"]), archived=bool(row["archived"]), facts=dict(row["facts"])
        )
        for row in stamped
    ]
    summary = org_discovery.summarize(facts)
    gone = sum(1 for row in rows if (row.get("facts") or {}).get("vanished_run") == run["id"])
    summary.update(vanished=gone, vanished_confirmed=gone)
    if "listing_complete" in run["summary"]:
        summary["listing_complete"] = run["summary"]["listing_complete"]
    shown["summary"] = summary
    return shown


async def _runs_shown(request: Request, owner: str, *, limit: int) -> list[dict[str, Any]]:
    """The owner's discovery runs, newest first, as the caller reads them: to a key with an allowlist, counted over
    the facts of the repositories it covers (:func:`_run_view`)."""
    facts_repo = _facts_repo(request)
    runs = await facts_repo.list_runs(owner, limit=limit)
    slugs = covered_slugs(request)
    if slugs is None:
        return runs
    rows = covered(request, await facts_repo.list_for_owner(owner, repos=slugs))
    return [_run_view(run, rows) for run in runs]


async def _org_read(request: Request, owner: str) -> Organization | None:
    """The organization ``owner`` as the caller reads it: None when nobody registered it, and for an owner its key does
    not cover as a whole, which is not registered for it (embry0.api.repository_reads)."""
    if await owner_hidden(request, owner):
        return None
    return await _repo(request).get(owner)


@router.get("/orgs")
async def list_organizations(request: Request, include_removed: bool = False) -> dict[str, Any]:
    """The registered owners; to a key with an allowlist, those it covers as a whole."""
    orgs = [
        o
        for o in await _repo(request).list_all(include_removed=include_removed)
        if not await owner_hidden(request, o.owner)
    ]
    shown = await actor_shown(request)
    return {
        "organizations": [await _org_view(request, o, shown) for o in orgs],
        "forges": list(FORGES),
        "statuses": list(STATUSES),
    }


# Declared before every /orgs/{owner} route, so "probe" is never read as an owner.
@router.post("/orgs/probe", dependencies=[require_admin])
async def probe_organization(body: ProbeBody, request: Request) -> dict[str, Any]:
    """Ask the forge what a credential can do at an owner, and store nothing.

    The same probe ``POST /orgs`` runs before it registers, so an operator
    sees the answer before committing. A credential that cannot list the
    owner is an answer here (``read`` false), not a refusal.

    A key with a repository allowlist probes only with a credential that is
    its own, as it binds only those; any other answers as one that does not
    exist. Without a credential the probe acts with the deployment's own
    token for the owner, which answers for such a key only at an owner it
    covers as a whole, as every change to an owner takes.
    """
    owner = _owner_name(body.owner)
    if not body.credential_id:
        await enforce_owner_allowlist(request, owner, action="probe an owner with the deployment's token")
    token, source = await _token_for(request, owner, body.forge, body.credential_id, own_only=True)
    probe = await probe_access(request, owner, body.forge, token)
    return {**probe.to_dict(), "source": source}


@router.get("/orgs/{owner}")
async def get_organization(owner: str, request: Request) -> dict[str, Any]:
    org = await _org_read(request, owner)
    if org is None:
        raise HTTPException(status_code=404, detail=f"no organization {owner}")
    return await _org_view(request, org, await actor_shown(request))


@router.post("/orgs", status_code=201, dependencies=[require_admin])
async def register_organization(body: OrganizationBody, request: Request) -> dict[str, Any]:
    """Register an owner. With ``probe`` on, the forge is asked what the
    credential can do there first, and an owner the credential cannot even
    list is refused with the probe's own words.

    ``settings`` are checked as ``PATCH /orgs/{owner}`` checks them, before
    anything is stored or the forge is asked, and refused with the same 422.
    Registering an owner again merges them into its stored settings, as a
    PATCH does: a key not named keeps its value.
    """
    owner = _owner_name(body.owner)
    # As PATCH /orgs/{owner} is: registering an owner again rewrites its credential and name.
    await enforce_owner_allowlist(request, owner, action="register an organization")
    if restricted_key_name(request) is not None:
        # The organization's credential is every repository's under it, those registered later included, as an
        # owner binding is: one the call sets, or the stored one it would replace, takes a key without a list.
        stored = await _repo(request).get(owner)
        if body.credential_id is not None or (stored is not None and stored.credential_id is not None):
            await enforce_no_allowlist(
                request, f"{owner}/*", action="set an organization's credential", reason=OWNER_WIDE_CREDENTIAL
            )
    try:
        settings = org_service.validate_settings(body.settings)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    moved = _split_moved(settings)
    if moved:
        # Refused before anything is stored: the organization's layer takes a key without an allowlist.
        await enforce_repo_allowlist(request, None, action="change the settings document")
        _refuse_moved(moved)
    access: dict[str, Any] = {}
    repo_count: int | None = None
    if body.probe:
        token, source = await _token_for(request, owner, body.forge, body.credential_id)
        probe = await probe_access(request, owner, body.forge, token)
        if not probe.read:
            raise HTTPException(status_code=422, detail=f"{source} cannot list {owner}: {probe.detail}")
        access = {**probe.to_dict(), "source": source}
        repo_count = probe.repo_count
    try:
        org = await _repo(request).register(
            owner,
            body.forge,
            credential_id=body.credential_id,
            display_name=body.display_name,
            settings=settings,
            created_by=request_actor(request),
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if access:
        org = await _repo(request).update_access(owner, access, repo_count=repo_count) or org
    await emit_audit(
        getattr(request.app.state, "db", None),
        "organization.register",
        actor=request_actor(request),
        details={"owner": owner, "forge": body.forge, "credential_id": body.credential_id, "probed": body.probe},
    )
    if moved:
        # The layer is written once the organization is registered: a layer belongs to a registered one.
        return {**org.to_dict(), "deprecated": await _write_moved(request, org.owner, moved)}
    return org.to_dict()


@router.post("/orgs/{owner}/probe", dependencies=[require_admin])
async def reprobe_organization(owner: str, request: Request) -> dict[str, Any]:
    """Ask the forge again what the stored credential can do at this owner."""
    await enforce_owner_allowlist(request, owner, action="probe an organization")
    repository = _repo(request)
    org = await repository.get(owner)
    if org is None:
        raise HTTPException(status_code=404, detail=f"no organization {owner}")
    refuse_removed(org)  # #721: a removed organization is probed with nothing, its stored access left as it was
    token, source = await _token_for(request, org.owner, org.forge, org.credential_id)
    probe = await probe_access(request, org.owner, org.forge, token)
    updated = await repository.update_access(
        org.owner, {**probe.to_dict(), "source": source}, repo_count=probe.repo_count
    )
    # access.hooks authorises the webhook install and the hook action, so a
    # rewrite of it is audited like every other organization mutation.
    await emit_audit(
        getattr(request.app.state, "db", None),
        "organization.probe",
        actor=request_actor(request),
        details={"owner": org.owner, "source": source, "read": probe.read, "hooks": probe.hooks},
    )
    return (updated or org).to_dict()


@router.patch("/orgs/{owner}", dependencies=[require_admin])
async def patch_organization(owner: str, body: PatchBody, request: Request) -> dict[str, Any]:
    """Change the display name, or settings such as ``auto_register``.

    Settings merge: the keys given are set, the rest stay. Only the keys in
    :data:`embry0.services.organizations.SETTINGS` are accepted, with their
    types, so a typo cannot sit in the row as a setting nothing reads.

    A setting that moved into the settings document
    (:data:`embry0.services.organizations.MOVED_SETTINGS`) is still taken, checked
    as before, until it is removed: it is written into the organization's
    layer instead, by the rules of ``PATCH /config/settings/{section}?owner=``,
    and the answer's ``deprecated`` names its key there.
    """
    await enforce_owner_allowlist(request, owner, action="change an organization")
    repository = _repo(request)
    org = await repository.get(owner)
    if org is None:
        raise HTTPException(status_code=404, detail=f"no organization {owner}")
    settings: dict[str, Any] | None = None
    moved: dict[str, Any] = {}
    if body.settings is not None:
        try:
            settings = org_service.validate_settings(body.settings)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        moved = _split_moved(settings)
    # The layer first: a write it refuses changes nothing here either.
    notes = await _write_moved(request, org.owner, moved) if moved else []
    updated = await repository.patch(org.owner, display_name=body.display_name, settings=settings or None)
    await emit_audit(
        getattr(request.app.state, "db", None),
        "organization.patch",
        actor=request_actor(request),
        details={"owner": org.owner, "settings": settings, "display_name": body.display_name},
    )
    answer = (updated or org).to_dict()
    return {**answer, "deprecated": notes} if notes else answer


@router.put("/orgs/{owner}/status", dependencies=[require_admin])
async def set_organization_status(owner: str, body: StatusBody, request: Request) -> dict[str, Any]:
    await enforce_owner_allowlist(request, owner, action="change an organization")
    org = await _repo(request).set_status(owner, body.status)
    if org is None:
        raise HTTPException(status_code=404, detail=f"no organization {owner}")
    await emit_audit(
        getattr(request.app.state, "db", None),
        "organization.status",
        actor=request_actor(request),
        details={"owner": org.owner, "status": body.status},
    )
    return org.to_dict()


# ---- discovery (slice 2) ----


def _facts_repo(request: Request) -> OrgReposRepository:
    repository = getattr(request.app.state, "org_repos_repo", None)
    if repository is None:
        raise HTTPException(status_code=503, detail="organization storage not initialized")
    return cast("OrgReposRepository", repository)


def _hook_origins(request: Request) -> tuple[str, ...]:
    """Where this deployment's webhooks point: WEBHOOK_PUBLIC_URL, the one
    public base URL forges deliver to, or nothing when it is unset or a
    loopback address no forge can reach, and discovery then reads a
    repository's hooks as unknown, not absent.

    The SSO and dashboard origins are not webhook origins: the public
    dashboard answers 404 on webhook paths, so a hook there reaches nothing.
    """
    config = getattr(request.app.state, "config", None)
    origin = org_discovery.public_origin(str(getattr(config, "webhook_public_url", "") or ""))
    return (origin,) if origin else ()


def _tracker_map(request: Request) -> dict[str, str]:
    config = getattr(request.app.state, "config", None)
    raw = str(getattr(config, "linear_repo_map", "") or "")
    try:
        data = json.loads(raw) if raw else {}
    except ValueError:
        return {}
    return {str(k): str(v) for k, v in data.items()} if isinstance(data, dict) else {}


def embry0_state_lookup(request: Request) -> org_discovery.StateLookup:
    """What embry0 already knows about a repository, from its own tables."""
    st = request.app.state
    repos_repo = getattr(st, "repos_repo", None)
    qa_repo = getattr(st, "qa_configs_repo", None)
    stacks_repo = getattr(st, "watcher_stacks_repo", None)
    env_repo = getattr(st, "env_repo", None)
    mapped = set(_tracker_map(request).values())
    default_deploy_logql = str(getattr(getattr(st, "config", None), "watcher_deploy_logql", "") or "")
    global_keys: list[str] | None = None

    async def env_keys_set(repo: str) -> list[str]:
        """The variable names embry0 already holds for the repository, its
        own and the global ones. Names only: a value never enters the facts."""
        nonlocal global_keys
        if env_repo is None:
            return []
        if global_keys is None:
            global_keys = [str(v["key"]) for v in await env_repo.get_global()]
        own = [str(v["key"]) for v in await env_repo.get_repo(repo)]
        return sorted({*global_keys, *own})

    async def lookup(repo: str) -> dict[str, Any]:
        row = await repos_repo.get(repo) if repos_repo is not None else None
        qa = await qa_repo.get(repo) if qa_repo is not None else None
        stack = await stacks_repo.get(repo) if stacks_repo is not None else None
        settings = dict(getattr(stack, "settings", None) or {})
        return {
            "registered": row is not None,
            "active": bool(row and row.get("active")),
            "qa_config": qa is not None,
            "watcher_stack": stack is not None,
            # Whether confirm-healed can anchor a fix: the stack names a deploy
            # query, or the deployment has a global one.
            "deploy_marker": bool(stack is not None and (settings.get("deploy_logql") or default_deploy_logql)),
            "tracker_mapped": repo in mapped,
            "env_keys_set": await env_keys_set(repo),
        }

    return lookup


#: Direct reads one run makes to confirm vanished repositories. Past it the
#: run confirms none: that many active registrations leaving at once is a
#: credential's sight narrowing more likely than deletions.
VANISHED_CONFIRM_LIMIT = 50


async def note_vanished(
    facts_repo: OrgReposRepository,
    owner: str,
    run_id: str,
    found: Discovery,
    embry0_state: org_discovery.StateLookup,
    client: Any,
) -> dict[str, int]:
    """Check every repository an earlier run listed and this one did not
    (ADR 0016); the summary's ``vanished`` and ``vanished_confirmed``.

    Such a repository left the listing, or the listing missed it: it pages
    over newest push first, so a push between two page reads moves a
    repository onto a page already read. Its row keeps what the forge said
    when it was last seen, but whether embry0 holds it as an active
    registration is read now. Each one still held is then read directly on
    the forge (:func:`org_discovery.confirm_gone`), and only a confirmed
    departure is stamped ``vanished_run``, the one mark the needs list
    proposes deactivation from. Nothing is read, and nothing stamped, when
    the page cap cut the listing short, or when more candidates than
    :data:`VANISHED_CONFIRM_LIMIT` are held. A row only the webhook receiver
    wrote was never listed, so it is not one; nor is a spelling this run
    listed under another case.
    """
    listed = {facts.repo.lower() for facts in found.repos}
    candidates = [
        str(row["repo"])
        for row in await facts_repo.list_for_owner(owner)
        if row.get("run_id") not in (None, run_id) and str(row["repo"]).lower() not in listed
    ]
    counts = {"vanished": len(candidates), "vanished_confirmed": 0}
    if not found.complete:
        logger.warning(
            "org_vanished_unchecked",
            owner=owner,
            run_id=run_id,
            reason="listing_truncated",
            candidates=len(candidates),
        )
        return counts
    states: dict[str, dict[str, Any]] = {}
    for repo in candidates:
        state = await embry0_state(repo)
        states[repo] = {"registered": bool(state.get("registered")), "active": bool(state.get("active"))}
    held = [repo for repo, state in states.items() if state["registered"] and state["active"]]
    verdicts: dict[str, bool | None] = {}
    if len(held) > VANISHED_CONFIRM_LIMIT:
        logger.warning(
            "org_vanished_unchecked",
            owner=owner,
            run_id=run_id,
            reason="over_confirm_limit",
            candidates=len(held),
            limit=VANISHED_CONFIRM_LIMIT,
        )
    else:
        for repo in held:
            verdicts[repo] = await org_discovery.confirm_gone(client, repo)
            if verdicts[repo] is not True:
                logger.info(
                    "org_vanished_not_confirmed",
                    owner=owner,
                    run_id=run_id,
                    repo=repo,
                    answer="still there" if verdicts[repo] is False else "unknown",
                )
    for repo, state in states.items():
        gone = verdicts.get(repo) is True
        if gone:
            counts["vanished_confirmed"] += 1
        await facts_repo.refresh_state(repo, {**state, "vanished_run": run_id if gone else None})
    return counts


async def run_discovery(
    request: Request,
    owner: str,
    forge: str,
    token: str,
    owner_kind: str | None,
    run_id: str,
    *,
    owner_says: int | None = None,
) -> None:
    facts_repo = _facts_repo(request)
    orgs_repo = _repo(request)
    try:
        client: Any
        if forge == "gitlab":
            raise RuntimeError("GitLab discovery is not in this release")
        from embry0.execution.github_client import GitHubClient

        client = GitHubClient(default_token=token, max_attempts=2, owner_env_tokens=False, token_owner=owner)

        async def progress(seen: int, total: int) -> None:
            await facts_repo.progress(run_id, seen=seen, total=total)

        lookup = embry0_state_lookup(request)
        found = await org_discovery.discover(
            client,
            owner,
            owner_kind=owner_kind,
            hook_origins=_hook_origins(request),
            embry0_state=lookup,
            progress=progress,
        )
        for facts in found.repos:
            await facts_repo.upsert_fact(facts, run_id=run_id)
        vanished = await note_vanished(facts_repo, owner, run_id, found, lookup, client)
        summary = org_discovery.summarize(found.repos, owner_says=owner_says)
        summary.update(vanished, listing_complete=found.complete)
        await facts_repo.finish_run(run_id, summary=summary)
        await orgs_repo.mark_discovered(owner, repo_count=summary["repos"])
        logger.info(
            "org_discovery_done", owner=owner, run_id=run_id, **{k: v for k, v in summary.items() if k != "count_gap"}
        )
    except Exception as exc:  # noqa: BLE001 - the run row carries the failure
        logger.warning("org_discovery_failed", owner=owner, run_id=run_id, error=type(exc).__name__)
        await facts_repo.finish_run(run_id, error=f"{type(exc).__name__}: {str(exc)[:200]}")
        return
    # The needs are synced here, when the run finishes, and never on a plain
    # read. A failure is its own log line, never the run's: the run is left
    # unsynced, so the next GET /orgs/{owner}/needs catches up once.
    from embry0.api.v1.org_needs import needs_service

    service = needs_service(request, required=False)
    if service is not None:
        try:
            await service.sync(owner)
        except Exception as exc:  # noqa: BLE001 - logged, the run is already done
            logger.warning("org_needs_sync_failed", owner=owner, run_id=run_id, error=type(exc).__name__)


@router.post("/orgs/{owner}/discover", status_code=202, dependencies=[require_admin])
async def discover_organization(owner: str, request: Request) -> dict[str, Any]:
    """Walk every repository under the owner and store one fact row each.

    Runs in the orchestrator process and returns the run at once; poll
    ``GET /orgs/{owner}/runs`` for progress. One run per owner at a time.
    """
    await enforce_owner_allowlist(request, owner, action="discover an organization")
    org = await _repo(request).get(owner)
    if org is None:
        raise HTTPException(status_code=404, detail=f"no organization {owner}")
    if org.status != "active":
        raise HTTPException(status_code=409, detail=f"organization {owner} is {org.status}")
    running = await _facts_repo(request).running_run(org.owner)
    if running is not None:
        raise HTTPException(status_code=409, detail=f"discovery {running['id']} is already running for {owner}")
    return await start_discovery(request, org)


def app_request(app: Any) -> Request:
    """A request bound to ``app`` and to no caller, for a run nobody asked for
    over HTTP: the rediscovery schedule's (ADR 0016). The start path reads
    only ``request.app.state``; who started the run is ``actor``."""
    scope: Scope = {"type": "http", "app": app, "method": "POST", "path": "/", "headers": [], "query_string": b""}
    return Request(scope)


async def start_discovery(request: Request, org: Organization, *, actor: str | None = None) -> dict[str, Any]:
    """Start one discovery run for an active ``org`` in the background and return its run row.

    This endpoint, the organization actions (a rediscovery after a change)
    and the rediscovery schedule all start runs here. The caller has checked
    that none is running; a start that loses a race with another is refused
    with 409 by the repository's own check. ``actor`` names the starter in
    the audit row when it is not the request's caller.
    """
    refuse_removed(org)  # #721: every start, the schedule's and a rediscovery after a change included
    facts_repo = _facts_repo(request)
    token, _source = await _token_for(request, org.owner, org.forge, org.credential_id)
    run = await facts_repo.start_run(org.owner)
    if run is None:
        raise HTTPException(status_code=409, detail=f"a discovery run is already running for {org.owner}")
    access = org.access if isinstance(org.access, dict) else {}
    owner_kind = access.get("owner_kind")
    owner_says = access.get("repo_count") if isinstance(access.get("repo_count"), int) else None
    task = asyncio.create_task(
        run_discovery(request, org.owner, org.forge, token, owner_kind, run["id"], owner_says=owner_says)
    )
    tasks = getattr(request.app.state, "org_discovery_tasks", None)
    if tasks is None:
        tasks = request.app.state.org_discovery_tasks = set()
    tasks.add(task)
    task.add_done_callback(tasks.discard)
    await emit_audit(
        getattr(request.app.state, "db", None),
        "organization.discover",
        actor=actor or request_actor(request),
        details={"owner": org.owner, "run_id": run["id"]},
    )
    return run


# ---- the organization webhook (ADR 0012) ----


def webhook_origin(request: Request) -> str | None:
    """The public origin the forges deliver webhooks to, or ``None`` when it
    is unset or a loopback address no forge can reach.

    Only ``WEBHOOK_PUBLIC_URL``, read by :func:`_hook_origins` as discovery
    reads it: the dashboard origin is not a fallback, because its vhost
    answers 404 on the webhook routes on purpose.
    """
    origins = _hook_origins(request)
    return origins[0] if origins else None


def github_only(org: Organization, what: str) -> None:
    """Refuse ``what`` with 422 for an organization that is not on GitHub: the forge client these routes and loops
    read with speaks GitHub's REST API, and a GitLab organization's credential sent to GitHub, or GitHub's paths
    sent to GitLab, would fail far from here (#181). The actions on a job's pull request read through
    :func:`org_pull_requests`, which speaks both."""
    if org.forge != "github":
        raise HTTPException(status_code=422, detail=f"{what} is not supported for this forge ({org.forge})")


async def refuse_removed_repository(request: Request, repo: str | None) -> None:
    """Raise ``OrganizationRemoved`` when ``repo``'s organization was removed: no job starts on it (#721).

    Asked by an entry that writes something of its own before its job (an issue, a lead's or a proposal's answer, a
    pull request's follow-up), so a refused start leaves nothing behind; the job store refuses again where every job
    is made (``JobsRepository.create``), whatever asked. The application answers 409 with the reason.
    """
    from embry0.storage.repositories.jobs import OrganizationRemoved

    organizations = getattr(request.app.state, "organizations_repo", None)
    owner = str(repo or "").split("/", 1)[0].strip().lower()
    if organizations is None or not owner:
        return
    org = await organizations.get(owner)
    if org is not None and org.status == "removed":
        raise OrganizationRemoved(owner)


def refuse_removed(org: Organization) -> None:
    """Refuse with 409 to act with a removed organization's credential (#721). A paused organization's still acts:
    pausing stops embry0's own background work for it, not what a person asks."""
    if org.status == "removed":
        raise HTTPException(
            status_code=409, detail=f"the organization {org.owner} was removed: embry0 does not act with its credential"
        )


def make_forge_client(request: Request, org: Organization, token: str, *, forge_time: Any = None) -> Any:
    """The GitHub client the webhook routes, the context audit and the proposals' reads call the forge with; 422
    for an organization on another forge (:func:`github_only`). A module function so tests swap in a fake. With
    ``forge_time`` (:class:`embry0.services.organizations.ForgeTime`), its waits are measured against that deadline
    (#582)."""
    from embry0.execution.github_client import GitHubClient

    github_only(org, "reading an organization's repositories")

    timed = {"sleep": forge_time.sleep, "before_wait": forge_time.before_wait} if forge_time is not None else {}
    return GitHubClient(default_token=token, max_attempts=2, owner_env_tokens=False, token_owner=org.owner, **timed)


async def _org_for_hooks(request: Request, owner: str) -> tuple[Organization, Any, org_service.ForgeTime]:
    """The organization, a client with its credential, and the deadline the client waits by: the probe's (#582),
    started when the client is made, so a webhook route answers under the dashboard's own timeout."""
    org = await _org_read(request, owner)
    if org is None:
        raise HTTPException(status_code=404, detail=f"no organization {owner}")
    refuse_removed(org)  # #721: neither listing its hooks nor installing one uses a removed organization's credential
    if org.forge != "github":
        raise HTTPException(status_code=422, detail="organization webhooks are a GitHub feature in this release")
    token, _source = await _token_for(request, org.owner, org.forge, org.credential_id)
    forge_time = org_service.ForgeTime()
    return org, make_forge_client(request, org, token, forge_time=forge_time), forge_time


@router.get("/orgs/{owner}/webhook")
async def get_organization_webhook(owner: str, request: Request) -> dict[str, Any]:
    """Whether a webhook on the organization points at this deployment, and
    every organization webhook the credential can see, by asking the forge.

    A hook that points elsewhere is listed by its origin only: such URLs often
    carry another service's token, and this route is not admin-only.
    """
    org, client, forge_time = await _org_for_hooks(request, owner)
    origin = webhook_origin(request)
    target = org_webhooks.hook_target(origin) if origin else None
    try:
        hooks = await org_service.within(forge_time, org_webhooks.list_org_hooks(client, org.owner))
    except (httpx.RequestError, org_service.ForgeOutage, org_service.ProbeOutOfTime) as exc:
        # An outage says nothing of what the credential may see (#579): not "hooks_visible" false.
        raise _forge_failed("organization_webhook_unreachable", org.owner, org.forge, exc, what="the request") from exc
    hook = org_webhooks.hook_pointing_at(hooks, target) if hooks and target else None
    return {
        "owner": org.owner,
        "installed": hook is not None,
        "hook": hook.to_dict() if hook else None,
        "target_url": target,
        "hooks_visible": hooks is not None,
        # A hook at this deployment's target shows its URL bare; any other only its origin.
        "hooks": [h.to_dict(origin_only=not (target and org_webhooks.same_target(h.url, target))) for h in hooks or []],
    }


@router.post("/orgs/{owner}/webhook", dependencies=[require_admin])
async def install_organization_webhook(owner: str, request: Request) -> dict[str, Any]:
    """Install one webhook on the organization itself, for every repository
    under it, pointing at ``WEBHOOK_PUBLIC_URL`` and signed with the GitHub
    webhook secret. Refused unless the probe found the credential can manage
    hooks. Idempotent: a hook already pointing here is ``already``.
    """
    await enforce_owner_allowlist(request, owner, action="install an organization's webhook")
    org, client, forge_time = await _org_for_hooks(request, owner)
    if org.status != "active":
        raise HTTPException(status_code=409, detail=f"organization {owner} is {org.status}")
    if org.access.get("owner_kind") == "user":
        raise HTTPException(
            status_code=422, detail=f"{owner} is a user account: GitHub has no owner-level webhooks for one"
        )
    if org.access.get("hooks") is not True:
        raise HTTPException(
            status_code=422,
            detail=f"the probe did not find hook administration for {owner}; grant it and probe again",
        )
    origin = webhook_origin(request)
    if origin is None:
        raise HTTPException(
            status_code=422,
            detail="no public webhook origin: set WEBHOOK_PUBLIC_URL to an address the forge can reach, not loopback",
        )
    config = getattr(request.app.state, "config", None)
    secret = str(getattr(config, "github_webhook_secret", "") or "")
    if not secret:
        raise HTTPException(
            status_code=422, detail="GITHUB_WEBHOOK_SECRET is empty: an organization webhook must be signed"
        )
    target = org_webhooks.hook_target(origin)
    try:
        result = await org_webhooks.install_org_hook(
            client, org.owner, target=target, secret=secret, forge_time=forge_time
        )
    except (httpx.RequestError, org_service.ForgeOutage, org_service.ProbeOutOfTime) as exc:
        # The forge did not answer about the token (#579): an outage, not a missing hook administration. The attempt
        # is audited all the same, as a failed one was.
        await emit_audit(
            getattr(request.app.state, "db", None),
            "organization.webhook_install",
            actor=request_actor(request),
            details={"owner": org.owner, "outcome": "unreachable", "hook_id": None},
        )
        raise _forge_failed("organization_webhook_unreachable", org.owner, org.forge, exc, what="the request") from exc
    await emit_audit(
        getattr(request.app.state, "db", None),
        "organization.webhook_install",
        actor=request_actor(request),
        details={"owner": org.owner, "outcome": result.outcome, "hook_id": result.hook.id if result.hook else None},
    )
    if result.outcome == "failed":
        raise HTTPException(status_code=502, detail=result.detail)
    # The needs list reads the newest discovery run, which still says no repository has a hook.
    rediscovery = (
        await rediscover(request, org, event="org_webhook_rediscovery_not_started")
        if result.outcome == "done"
        else None
    )
    return {"owner": org.owner, "target_url": target, **result.to_dict(), "rediscovery": rediscovery}


async def rediscover(request: Request, org: Organization, *, event: str) -> str | None:
    """Start a discovery run for ``org`` after a change to it (an action, the organization webhook installed); None
    when one is already running or it cannot start, logged as ``event``, which never hides the change it follows."""
    try:
        if await _facts_repo(request).running_run(org.owner) is not None:
            return None
        run = await start_discovery(request, org)
    except HTTPException as exc:
        logger.warning(event, owner=org.owner, detail=str(exc.detail))
        return None
    except Exception as exc:  # noqa: BLE001 - the change it follows is done; its answer must not be lost to this
        logger.warning(event, owner=org.owner, error=type(exc).__name__, exc_info=True)
        return None
    return str(run["id"])


@router.get("/orgs/{owner}/repos")
async def organization_repositories(owner: str, request: Request, include_archived: bool = True) -> dict[str, Any]:
    """One fact row per repository, each with ``maintain_hint``, the sentence on
    what it takes embry0 to maintain it, and ``maintain_steps``, the actions
    that sentence names in the order they are taken (ADR 0015). Both are read
    from the row's facts and the organization's probe by rules, never a model.
    """
    org = await _org_read(request, owner)
    if org is None:
        raise HTTPException(status_code=404, detail=f"no organization {owner}")
    facts_repo = _facts_repo(request)
    # Only the repositories the caller's key covers, registered or not (embry0.api.repository_reads).
    found = await facts_repo.list_for_owner(owner, include_archived=include_archived, repos=covered_slugs(request))
    rows = covered(request, found)
    current = org_maintain.current_runs(await facts_repo.list_runs(owner))
    access = org.access if isinstance(org.access, dict) else {}
    from embry0.workflows.verification_runs.config import is_named, verify_repositories

    # A verify repository is never a job's: its hint asks for nothing that would set it up as one (spec 2026-12-10,
    # section 17).
    settings = getattr(request.app.state, "settings", None)
    verify = verify_repositories(await settings.snapshot()) if settings is not None else frozenset()
    repos = [
        {
            **row,
            **org_maintain.maintain_hint(
                row, access, current=current, verify=is_named(verify, str(row.get("repo") or ""))
            ).to_dict(),
        }
        for row in rows
    ]
    return {"owner": owner.lower(), "repos": repos, "count": len(repos)}


@router.get("/orgs/{owner}/runs")
async def organization_runs(owner: str, request: Request, limit: int = 20) -> dict[str, Any]:
    if await _org_read(request, owner) is None:
        raise HTTPException(status_code=404, detail=f"no organization {owner}")
    return {"owner": owner.lower(), "runs": await _runs_shown(request, owner, limit=max(1, min(limit, 100)))}


# ---- the context audit schedule (ADR 0020) ----


async def org_token(request: Request, org: Organization) -> str:
    """The organization's forge credential, the one discovery reads with (the
    slop-o-meter clones its mirrors with it). Raises HTTPException as the routes
    answer when it cannot be resolved."""
    token, _source = await _token_for(request, org.owner, org.forge, org.credential_id)
    return token


async def org_forge_client(request: Request, org: Organization) -> Any:
    """The GitHub client that reads the owner's repositories with the organization's
    credential, the one discovery reads them with. Raises HTTPException as
    the routes answer when the credential cannot be resolved, and 422 for an
    organization on another forge (:func:`github_only`)."""
    github_only(org, "reading an organization's repositories")
    token, _source = await _token_for(request, org.owner, org.forge, org.credential_id)
    return make_forge_client(request, org, token)


async def org_pull_requests(request: Request, org: Organization) -> PullRequests:
    """The organization's pull requests on its own forge (GitHub's or GitLab's), read and written with its
    credential: what the actions on a job's pull request and the guild's reads of it use (#181). Raises
    HTTPException as the routes answer when the credential cannot be resolved."""
    from embry0.execution.pull_requests import pull_requests_for

    token, _source = await _token_for(request, org.owner, org.forge, org.credential_id)
    return pull_requests_for(org.forge, make_pull_request_client(request, org, token))


async def org_own_forge_client(request: Request, org: Organization) -> Any:
    """The client of the organization's own forge (GitHub's or GitLab's) with its credential: what the leads read a
    repository with (#181). Raises HTTPException as the routes answer when the credential cannot be resolved."""
    token, _source = await _token_for(request, org.owner, org.forge, org.credential_id)
    return make_pull_request_client(request, org, token)


def make_pull_request_client(request: Request, org: Organization, token: str) -> Any:
    """The client of ``org``'s forge with ``token``: the deployment's GitLab (``GITLAB_URL`` and its CA bundle) for
    a GitLab organization, GitHub's otherwise. A module function so tests swap in a fake."""
    if org.forge == "gitlab":
        from embry0.execution.gitlab_client import GitLabClient
        from embry0.execution.tls import load_ca_pem

        config = getattr(request.app.state, "config", None)
        return GitLabClient(
            default_token=token,
            gitlab_url=str(getattr(config, "gitlab_url", "") or ""),
            ca_pem=load_ca_pem(str(getattr(config, "gitlab_ca_bundle", "") or "")),
            max_attempts=2,
            owner_env_tokens=False,
            token_owner=org.owner,
        )
    return make_forge_client(request, org, token)


@router.get("/orgs/{owner}/context-audit")
async def organization_context_audit(owner: str, request: Request, refresh: bool = False) -> dict[str, Any]:
    """Each active registered repository under the owner with files that steer
    a coding agent: how many, their fingerprint, the newest context-audit job
    with what its report counted, and whether the schedule would start one
    now, and why.

    Serves each repository's last reading of its default branch, the
    schedule's or an earlier read's, with the jobs as they are now; a
    repository never read, or every one with ``refresh``, is read with the
    organization's credential. Starts nothing, whatever
    ``context_audit.days`` says.
    """
    org = await _org_read(request, owner)
    if org is None:
        raise HTTPException(status_code=404, detail=f"no organization {owner}")
    refuse_removed(org)  # #721: a survey reads trees with the organization's credential
    schedule = getattr(request.app.state, "context_audit", None)
    if schedule is None:
        raise HTTPException(status_code=503, detail="the context audit schedule is not initialized")
    # A repository the caller's key does not cover is left out of the survey, unread (embry0.api.repository_reads).
    hidden = None if covered_slugs(request) is None else (lambda repo: not key_covers(request, repo))
    try:
        survey = await schedule.survey(org, refresh=refresh, reports=True, hidden=hidden)
    except UnsupportedForge as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except SettingsUnreadable as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    return cast("dict[str, Any]", survey.to_dict())


class ContextAuditRunBody(BaseModel):
    # forbid: a misspelled "force" would otherwise answer 200 and force nothing.
    model_config = ConfigDict(extra="forbid")

    repo: str | None = Field(
        default=None, description="one registered repository under the owner; absent runs every due one"
    )
    force: bool = Field(default=False, description="with repo: start it whatever the due rule says, never while live")
    limit: int | None = Field(
        default=None, ge=1, le=50, description="the most jobs a run without repo starts; absent is the owner's cap"
    )
    run_with: RunWithRequest | None = Field(default=None, description="the model and key the jobs run with")

    @field_validator("repo")
    @classmethod
    def _validate_repo(cls, v: str | None) -> str | None:
        return None if v is None else validate_repo_path(v)


@router.post("/orgs/{owner}/context-audit/run")
async def run_organization_context_audit(owner: str, body: ContextAuditRunBody, request: Request) -> dict[str, Any]:
    """Start the owner's due context audits now, whether or not its schedule is on.

    Without ``repo``, every due repository, at most ``limit``, the owner's
    cap per tick when absent; with ``repo``, that one when it is due, or
    whatever the due rule says with ``force``. Never while a context-audit
    job of the repository is live. Each job starts through the schedule's own
    start, under its actor, so the schedule anchors on it; the
    ``organization.context_audit_run`` audit row names the caller. The tier
    of ``POST /jobs``, with its repository allowlist: a key limited to some
    repositories names one of them. Both the owner and that repository are
    checked before the organization is read, so a refusal says nothing of it.
    """
    # The run is the repository's work, under an owner of the key's: both before the organization is read.
    await enforce_owner_named(request, owner, action="start a context audit")
    await enforce_repo_allowlist(request, body.repo, action="start a context audit")
    org = await _repo(request).get(owner)
    if org is None:
        raise HTTPException(status_code=404, detail=f"no organization {owner}")
    if org.status != "active":
        raise HTTPException(status_code=409, detail=f"organization {org.owner} is {org.status}")
    schedule = getattr(request.app.state, "context_audit", None)
    if schedule is None:
        raise HTTPException(status_code=503, detail="the context audit schedule is not initialized")
    run_with = await checked_run_with(request, body.run_with, body.repo)
    try:
        result = await schedule.run(org, repo=body.repo, force=body.force, limit=body.limit, run_with=run_with)
    except (UnsupportedForge, InvalidRun) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except UnknownRepository as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except SettingsUnreadable as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    await emit_audit(
        getattr(request.app.state, "db", None),
        "organization.context_audit_run",
        actor=request_actor(request),
        details={
            "owner": org.owner,
            "repo": result.repo,
            "force": body.force,
            "limit": result.limit,
            "started": [s.job_id for s in result.started],
            "skipped": len(result.skipped),
        },
    )
    return cast("dict[str, Any]", result.to_dict())
