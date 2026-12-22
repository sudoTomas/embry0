"""The settings document API (spec 2026-10-28): operator policy, one section per feature.

GET reads the stored document, the effective value of every setting with
where it came from, the JSON Schema, and the revisions. PUT replaces the
whole document, YAML or a JSON object, and answers 422 listing every bad key
in FastAPI's own error shape (``loc``, ``type``, ``msg``, never the rejected
value). PATCH on ``/config/settings/{section}`` sets some keys of one section,
``null`` taking a key out, in the stored text, so a form field on another
page can change one setting without sending the document; it is checked,
recorded and refused as PUT is. ``?dry_run=1`` answers what would change and
stores nothing. Undo puts back what the newest change replaced.

**Layers** (spec 2026-10-29). ``?owner=acme`` or ``?repo=acme/widgets`` on
the document, its revisions and the effective view names an organization's
or a repository's layer instead of the deployment's document: the same
shape, holding only the keys its sections let that layer set, each a 422
``not_overridable`` otherwise. Revision ids are global, so a revision and
its undo need no layer named.

Reads take any key: no document holds secrets. Who changed it is shown as
``GET /audit`` shows actors (:mod:`embry0.api.actor_visibility`): an admin
sees everyone, anyone else only themselves. Writes take the admin tier. The
deployment's document and an organization's layer govern many repositories,
so they need a key without a repository allowlist; a repository's layer
takes a key whose allowlist covers it. A body past 256 KiB is refused before
it is read in full, with or without a ``Content-Length``.
"""

from __future__ import annotations

from collections.abc import Callable, Collection, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import replace
from typing import Any, Final, Literal, cast

from fastapi import APIRouter, Header, HTTPException, Query, Request, Response

from embry0.api.actor_visibility import ActorView, actor_shown, deployment_actor_shown
from embry0.api.deps import request_actor, require_admin
from embry0.api.document_requests import if_match_versions, read_capped_body
from embry0.api.repo_allowlist import (
    enforce_deployment_allowlist,
    enforce_repo_allowlist,
    key_covers,
    refusal_detail,
    restricted_key_name,
)
from embry0.api.repository_reads import owner_hidden
from embry0.api.served import ServedRoute
from embry0.audit.actions import AuditAction
from embry0.audit.helpers import emit_audit
from embry0.settings.document import (
    MAX_TEXT_BYTES,
    DocumentInvalid,
    DocumentTooLarge,
    changes,
    parse_body,
    parse_keys,
    unknown_parts,
)
from embry0.settings.effective import NotImported, effective_view, iso
from embry0.settings.registry import MANAGED_BY_KEY, Catalog
from embry0.settings.scope import Scope, ScopeError, current, owner_of
from embry0.settings.store import (
    WHY_NOT,
    GenerationMismatch,
    NotUndoable,
    Preview,
    RevisionInvalid,
    RevisionNotFound,
    SaveResult,
    SettingsStore,
    Snapshot,
)

router = APIRouter(route_class=ServedRoute)

_WRITE_ACTION = "change the settings document"
#: What a key with an allowlist is refused when a write sets a ``workflow_repository`` its list does not cover.
NAME_A_VERIFY_REPOSITORY = "name a verify repository outside its allowlist"
_BOTH = "Name one layer: owner or repo, not both."
_OWNER = Query(default=None, max_length=200, description="an organization's layer, by its owner")
_REPO = Query(default=None, max_length=400, description="a repository's layer, as owner/name")


def _store(request: Request) -> SettingsStore:
    store = getattr(request.app.state, "settings", None)
    if store is None:
        raise HTTPException(status_code=503, detail="settings storage not initialized")
    return cast(SettingsStore, store)


def _unprocessable(exc: DocumentInvalid) -> HTTPException:
    return HTTPException(status_code=422, detail=[problem.to_dict() for problem in exc.problems])


def _scope(owner: str | None, repo: str | None) -> Scope:
    """The document a request names: the deployment's, or one organization's or repository's layer."""
    owner, repo = (owner or "").strip() or None, (repo or "").strip() or None
    if owner and repo:
        raise HTTPException(status_code=422, detail=_BOTH)
    try:
        if owner:
            return Scope.organization(owner)
        if repo:
            return Scope.repository(repo)
    except ScopeError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    return Scope.deployment()


async def _registered(request: Request, scope: Scope) -> bool:
    """Whether the organization or repository a layer belongs to is registered here."""
    state = request.app.state
    if scope.layer == "organization":
        organizations = getattr(state, "organizations_repo", None)
        if organizations is None:
            raise HTTPException(status_code=503, detail="organization storage not initialized")
        return await organizations.get(scope.name) is not None
    if scope.layer == "repository":
        repos = getattr(state, "repos_repo", None)
        if repos is None:
            raise HTTPException(status_code=503, detail="repository storage not initialized")
        for row in await repos.list_all(include_inactive=True):
            try:
                if Scope.repository(str(row["repo"])).name == scope.name:
                    return True
            except ScopeError:
                continue
        return False
    return True


#: The sources of an effective value that a layer, not the deployment's document, set.
_LAYERS: Final = frozenset({"organization", "repository"})


async def _actors_of(request: Request, scope: Scope) -> ActorView:
    """Who changed ``scope``'s document, as the caller may see it: the deployment's is the deployment's own record
    (embry0.api.actor_visibility.deployment_actor_shown), a layer is its organization's or repository's."""
    return await (deployment_actor_shown if scope.layer == "deployment" else actor_shown)(request)


async def _hidden(request: Request, scope: Scope) -> bool:
    """Whether the layer at ``scope`` answers the caller as a layer nobody wrote of an organization or a repository
    nobody registered: a repository's for a key that does not cover it, an organization's for one that does not
    cover the owner as a whole (embry0.api.repository_reads). Never the deployment's document."""
    if scope.layer == "repository":
        return not key_covers(request, scope.name)
    if scope.layer == "organization":
        return await owner_hidden(request, scope.name)
    return False


def _without_layers(snapshot: Snapshot, hidden: Collection[Scope]) -> Snapshot:
    """``snapshot`` with no layer stored at ``hidden``, a repository's under any slug it was stored under: what the
    view reads for a caller that may not read them, as if nobody wrote them."""
    names = {str(current(scope)) for scope in hidden}

    def kept(stored: str) -> bool:
        try:
            return str(current(Scope.parse(stored))) not in names
        except ScopeError:
            return True

    layers = {stored: values for stored, values in snapshot.layers.items() if kept(stored)}
    return replace(snapshot, layers=layers, _memo={}, _logged=set(), _rows=[])


def _not_registered(scope: Scope) -> HTTPException:
    if scope.layer == "organization":
        return HTTPException(status_code=404, detail=f"No organization {scope.name} is registered; register it first.")
    return HTTPException(status_code=404, detail=f"No repository {scope.name} is registered; register it first.")


def _allowlist_target(scope: Scope) -> str | None:
    """What a key's repository allowlist is checked against to write ``scope``.

    A repository's layer is checked against its repository. Every other
    document is checked against no repository, which only an unrestricted
    key covers: the deployment's and an organization's govern many.
    """
    return scope.name if scope.layer == "repository" else None


async def _may_write(request: Request, scope: Scope) -> None:
    """A repository's layer takes a key whose allowlist covers it; every other document an unrestricted key."""
    await enforce_repo_allowlist(request, _allowlist_target(scope), action=_WRITE_ACTION)


def _workflow_repository(document: Any) -> str | None:
    """The ``verification_runs.workflow_repository`` a document's values name, or None."""
    section = document.get("verification_runs") if isinstance(document, Mapping) else None
    name = section.get("workflow_repository") if isinstance(section, Mapping) else None
    return name.strip() if isinstance(name, str) and name.strip() else None


async def _may_name(request: Request, scope: Scope, written: str | None) -> None:
    """Refuse a key with an allowlist a write that sets ``verification_runs.workflow_repository`` to ``written``, a
    repository its list does not cover, with the 403 of every deployment-wide write: a verify repository is never
    registered nor given a QA config by anyone (spec 2026-12-10, section 17), so naming one reaches beyond the key's
    repositories. The value the document holds now may stay, as whoever wrote it set it."""
    if written is None or restricted_key_name(request) is None or key_covers(request, written):
        return
    stored = _workflow_repository((await _store(request).document(scope))["data"])
    if stored is not None and stored.lower() == written.lower():
        return
    await enforce_deployment_allowlist(request, action=NAME_A_VERIFY_REPOSITORY)


def _settable(catalog: Catalog, scope: Scope) -> dict[str, list[str]]:
    """Per section, the keys the document at ``scope`` may set."""
    return {section.name: sorted(section.settable(scope.layer)) for section in catalog}


def _unknown(catalog: Catalog, scope: Scope, data: Mapping[str, Any]) -> tuple[list[str], list[str]]:
    """The stored sections this release does not know, and the stored keys it does not let this document set."""
    sections, keys = unknown_parts(catalog, data)
    extra = list(keys)
    if scope.layer != "deployment":
        for section in catalog:
            raw = data.get(section.name)
            if isinstance(raw, dict):
                allowed = section.settable(scope.layer)
                extra.extend(
                    f"{section.name}.{key}" for key in raw if key in section.model.model_fields and key not in allowed
                )
    return list(sections), sorted(set(extra))


async def _audit(request: Request, action: AuditAction, details: dict[str, Any]) -> None:
    config = getattr(request.app.state, "config", None)
    await emit_audit(
        getattr(request.app.state, "db", None),
        action,
        actor=request_actor(request),
        details=details,
        audit_log_path=getattr(config, "audit_log_path", None),
    )


@contextmanager
def _write_refusals() -> Iterator[None]:
    """A write's refusals as their statuses: 413 too large, 422 every problem, 409 a newer generation."""
    try:
        yield
    except DocumentTooLarge as exc:
        raise HTTPException(status_code=413, detail=str(exc)) from None
    except DocumentInvalid as exc:
        raise _unprocessable(exc) from None
    except GenerationMismatch as exc:
        raise HTTPException(
            status_code=409,
            detail=f"The settings changed since you read them (now generation {exc.current}). "
            "Read them again and apply your change to the new version.",
        ) from None


def _previewed(scope: Scope, preview: Preview) -> dict[str, Any]:
    return {
        "scope": scope.view(),
        "would_change": preview.would_change,
        "text_diff": preview.text_diff,
        "changes": preview.changes,
        "unknown_sections": list(preview.unknown_sections),
        "unknown_keys": list(preview.unknown_keys),
        "layers_refused": preview.layers_refused,
        "layers_refused_total": preview.layers_refused_total,
    }


def _saved(scope: Scope, result: SaveResult) -> dict[str, Any]:
    return {
        "scope": scope.view(),
        "generation": result.generation,
        "revision_id": result.revision_id,
        "changes": result.changes,
        "unknown_sections": list(result.unknown_sections),
        "unknown_keys": list(result.unknown_keys),
        "layers_refused": result.layers_refused,
        "layers_refused_total": result.layers_refused_total,
    }


def _updated(scope: Scope, result: SaveResult, *, source: str, reason: str) -> dict[str, Any]:
    """The ``settings.updated`` audit row's details: one shape for a whole document and for some keys."""
    return {
        "scope": str(scope),
        "revision_id": result.revision_id,
        "generation": result.generation,
        "keys": [change["key"] for change in result.changes],
        "source": source,
        "reason": reason,
    }


async def _writable(request: Request, owner: str | None, repo: str | None) -> Scope:
    """The document a write names, once the key may write it and its organization or repository is registered."""
    scope = _scope(owner, repo)
    await _may_write(request, scope)
    if scope.layer != "deployment" and not await _registered(request, scope):
        raise _not_registered(scope)
    return scope


async def set_section_keys(
    request: Request,
    section: str,
    keys: Mapping[str, Any],
    *,
    owner: str | None = None,
    reason: str = "",
    if_generation: int | None = None,
) -> SaveResult:
    """Set ``keys`` of ``section``, ``None`` taking a key out, in the deployment's document or ``owner``'s
    layer, as the caller of ``request``, with every rule of ``PATCH /config/settings/{section}``: the
    key's allowlist, a registered organization, the whole document checked (422 naming each key), the
    revision with source ``person`` and the ``settings.updated`` audit row.

    For a route that stands in for that one for a release: ``PUT /config/budget``,
    and a moved setting on ``PATCH /orgs/{owner}``. The admin tier is the
    route's to check.
    """
    scope = await _writable(request, owner, None)
    with _write_refusals():
        result = await _store(request).set_keys(
            section, keys, actor=request_actor(request), reason=reason, if_generation=if_generation, scope=scope
        )
    if result.revision_id is not None:
        await _audit(request, "settings.updated", _updated(scope, result, source="person", reason=reason))
    return result


@router.get("/config/settings", response_model=None)
async def get_settings(
    request: Request,
    response: Response,
    format: Literal["json", "yaml"] = "json",
    owner: str | None = _OWNER,
    repo: str | None = _REPO,
) -> dict[str, Any] | Response:
    """A stored settings document: its text, its values and its generation.

    The deployment's, or with ``owner`` or ``repo`` that layer's (404 when
    no layer is stored and the organization or repository is not
    registered). ``?format=yaml`` answers the text alone. The ``ETag`` is the
    generation, for ``If-Match`` on a later PUT; a layer nobody wrote is
    generation 0. ``managed_by`` is ``"file"`` when the document says it is
    kept in a file, else null: each layer says so for itself.
    ``allowlist_covers`` says whether the calling key's repository allowlist
    lets it write this document, by the check a PUT makes; the admin tier is
    checked apart, as for every write.
    """
    store = _store(request)
    scope = _scope(owner, repo)
    if await _hidden(request, scope):
        # Nobody wrote it, and its organization or repository is not registered, for the caller.
        raise _not_registered(scope)
    row = await store.document(scope)
    if scope.layer != "deployment" and int(row["generation"]) == 0 and not await _registered(request, scope):
        raise _not_registered(scope)
    etag = f'"{row["generation"]}"'
    if format == "yaml":
        return Response(content=row["yaml_text"], media_type="application/yaml", headers={"ETag": etag})
    response.headers["ETag"] = etag
    shown = await _actors_of(request, scope)
    unknown_sections, unknown_keys = _unknown(store.catalog, scope, row["data"])
    return {
        "scope": scope.view(),
        "yaml_text": row["yaml_text"],
        "data": row["data"],
        "schema_version": row["schema_version"],
        "generation": row["generation"],
        # Who wrote it, as /audit shows actors: an admin sees anyone, anyone else only themselves.
        "updated_by": shown(row["updated_by"]) if row["updated_by"] else row["updated_by"],
        "updated_at": iso(row["updated_at"]),
        "sections": list(store.catalog.names),
        "settable": _settable(store.catalog, scope),
        "unknown_sections": unknown_sections,
        "unknown_keys": unknown_keys,
        # "file" when the document is kept in a file (`embry0 settings apply`): the dashboard only shows it.
        "managed_by": row["data"].get(MANAGED_BY_KEY),
        # The allowlist half of what a PUT checks, answered without logging a refusal, so the
        # dashboard offers no write the key can only have refused. Always true without an allowlist.
        "allowlist_covers": refusal_detail(request, _allowlist_target(scope), action=_WRITE_ACTION) is None,
    }


@router.put("/config/settings", dependencies=[require_admin])
async def put_settings(
    request: Request,
    dry_run: bool = False,
    reason: str = Query(default="", max_length=500),
    source: Literal["person", "file"] = "person",
    if_match: str | None = Header(default=None, alias="If-Match"),
    owner: str | None = _OWNER,
    repo: str | None = _REPO,
) -> dict[str, Any]:
    """Replace a settings document: the deployment's, or with ``owner`` or ``repo`` that layer.

    The body is YAML (stored as written, comments included) or a JSON object
    (``Content-Type: application/json``, stored as the YAML it dumps to). An
    empty body puts every setting back to its default, or for a layer to what
    it inherits. 422 lists every problem, a key the layer may not set
    included; 404 for a layer of an organization or repository that is not
    registered; 409 when ``If-Match`` names no generation that is the stored
    one (``*`` matches any); 413 past 256 KiB. With ``dry_run`` nothing is
    stored, ``If-Match`` is checked the same way, and the answer says what
    would change. ``layers_refused`` lists the values of the layers under the
    document that the change makes read as inherited.
    """
    scope = await _writable(request, owner, repo)
    store = _store(request)
    expected = if_match_versions(if_match)
    body = await read_capped_body(
        request, MAX_TEXT_BYTES, f"the settings document is larger than {MAX_TEXT_BYTES} bytes"
    )
    with _write_refusals():
        text, values = parse_body(body, request.headers.get("content-type", ""))
    await _may_name(request, scope, _workflow_repository(values))
    with _write_refusals():
        if dry_run:
            return _previewed(scope, await store.preview(text, values, if_generation=expected, scope=scope))
        result = await store.save(
            text,
            values,
            actor=request_actor(request),
            source=source,
            reason=reason,
            if_generation=expected,
            scope=scope,
        )
    if result.revision_id is not None:
        await _audit(request, "settings.updated", _updated(scope, result, source=source, reason=reason))
    return _saved(scope, result)


@router.patch("/config/settings/{section}", dependencies=[require_admin])
async def patch_settings_section(
    section: str,
    request: Request,
    dry_run: bool = False,
    reason: str = Query(default="", max_length=500),
    if_match: str | None = Header(default=None, alias="If-Match"),
    owner: str | None = _OWNER,
    repo: str | None = _REPO,
) -> dict[str, Any]:
    """Set some keys of one section of a settings document, the deployment's or with ``owner`` or ``repo``
    that layer, and leave the rest of it as stored.

    The body is a JSON object of the section's keys, ``{"remind_hours": 12}``;
    ``null`` takes a key out, so it reads its default, or for a layer what
    the layer inherits. The change is made to the stored text, so its
    comments and layout stay (the whole text is written again only where
    embry0's own key writes do so too, logged as ``settings_text_rewritten``),
    and the document it makes meets every check a ``PUT`` does. It is then
    recorded as a revision with source ``person`` and ``reason``, and audited.
    422 lists every problem, each at its key, never its value: a section this
    release does not have, a key the section does not have, a key the layer
    may not set, and whatever the document it makes is refused for; 404 for a
    layer of an organization or repository that is not registered; 409 when
    ``If-Match`` names no generation that is stored. Without ``If-Match`` the
    keys go into whatever is stored now. A document kept in a file is written
    as a ``PUT`` writes it, and keeps saying so: the answer's ``managed_by``
    tells the caller. With ``dry_run`` nothing is stored and the answer says
    what would change; otherwise it answers as a ``PUT`` does.
    """
    scope = await _writable(request, owner, repo)
    store = _store(request)
    expected = if_match_versions(if_match)
    body = await read_capped_body(request, MAX_TEXT_BYTES, f"the body is larger than {MAX_TEXT_BYTES} bytes")
    with _write_refusals():
        keys = parse_keys(body, section)
    if section == "verification_runs":
        await _may_name(request, scope, _workflow_repository({section: keys}))
    with _write_refusals():
        if dry_run:
            preview = await store.preview_keys(section, keys, if_generation=expected, scope=scope)
            return {**_previewed(scope, preview), "managed_by": preview.managed_by}
        result = await store.set_keys(
            section, keys, actor=request_actor(request), reason=reason, if_generation=expected, scope=scope
        )
    if result.revision_id is not None:
        await _audit(request, "settings.updated", _updated(scope, result, source="person", reason=reason))
    return {**_saved(scope, result), "managed_by": result.managed_by}


async def _not_imported(
    request: Request, org_scope: Scope | None
) -> Mapping[str, Mapping[tuple[str, str], NotImported]]:
    """The organization's own settings the budget policy reads because its layer has not imported them yet, so
    the view shows the caps that are enforced (#171). Nothing without an organization in view or the
    application's budget policy."""
    policy = getattr(request.app.state, "budget_policy", None)
    if policy is None or org_scope is None:
        return {}
    organizations = getattr(request.app.state, "organizations_repo", None)
    org = await organizations.get(org_scope.name) if organizations is not None else None
    if org is None:
        return {}
    budget = await policy.view([org])
    found: Mapping[str, Mapping[tuple[str, str], NotImported]] = budget.not_imported(org.owner, org.settings)
    return found


@router.get("/config/settings/effective")
async def get_effective_settings(
    request: Request, owner: str | None = _OWNER, repo: str | None = _REPO
) -> dict[str, Any]:
    """Every setting of every section: the value loops read, its default, and where it came from.

    With ``owner``, as that organization reads it; with ``repo``, as that
    repository does, its organization's layer included (an ``owner`` given
    beside it must be the repository's). A layer's view adds, per key, the
    value it inherits and what each document in the view sets.
    """
    store = _store(request)
    owner, repo = (owner or "").strip() or None, (repo or "").strip() or None
    org_scope: Scope | None = None
    repo_scope: Scope | None = None
    try:
        if repo:
            repo_scope = Scope.repository(repo)
            org_scope = Scope.organization(owner_of(repo_scope.name))
            if owner and Scope.organization(owner).name != org_scope.name:
                raise HTTPException(
                    status_code=422, detail=f"{repo_scope.name} is not a repository of {owner.lower()}."
                )
        elif owner:
            org_scope = Scope.organization(owner)
    except ScopeError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    # A layer the caller may not read is one nobody wrote (embry0.api.repository_reads): the view names a layer's
    # changes only for the keys it sets. A repository the caller reads shows what its organization's layer sets for
    # it: that is its own settings.
    hidden: list[Scope] = []
    if repo_scope is not None and await _hidden(request, repo_scope):
        hidden.append(repo_scope)
    if org_scope is not None and (repo_scope is None or hidden) and await _hidden(request, org_scope):
        hidden.append(org_scope)
    # The budget policy's read comes first: a key its import has not taken yet makes it try the import again, and
    # the snapshot read after it holds what that import wrote. Read the other way round, the first read after a
    # failed boot import showed the document from before it, a key at its default while the loops read the imported
    # value (#339).
    not_imported = await _not_imported(request, None if org_scope in hidden else org_scope)
    snapshot = await store.snapshot()
    if hidden:
        snapshot = _without_layers(snapshot, hidden)
    revisions: dict[str, list[dict[str, Any]]] = {"deployment": await store.revisions(limit=100)}
    for scope in (org_scope, repo_scope):
        if scope is not None:
            revisions[str(scope)] = await store.revisions(limit=100, scope=scope)
    view = effective_view(
        store.catalog,
        snapshot,
        revisions,
        owner=org_scope.name if org_scope is not None and repo_scope is None else None,
        repo=repo_scope.name if repo_scope is not None else None,
        not_imported=not_imported,
    )
    shown, deployment = await actor_shown(request), await deployment_actor_shown(request)
    for section in view["sections"]:
        for key in section["keys"]:
            # The deployment's document set it (its source is "document" or "bootstrap"), or a layer did.
            key["set_by"] = (shown if key["source"] in _LAYERS else deployment)(key["set_by"])
            for layer in key.get("layers") or ():
                layer["set_by"] = (deployment if layer["layer"] == "deployment" else shown)(layer["set_by"])
    return view


@router.get("/config/settings/schema")
async def get_settings_schema(request: Request) -> dict[str, Any]:
    """The JSON Schema of the whole document, with each section's summary and overridable keys."""
    return _store(request).catalog.json_schema()


@router.get("/config/settings/layers")
async def list_settings_layers(request: Request) -> dict[str, Any]:
    """Every stored organization and repository layer: which, its generation, who last wrote it and the keys it sets.

    A layer cleared with an empty document is listed with no keys.
    """
    store = _store(request)
    shown = await actor_shown(request)
    out: list[dict[str, Any]] = []
    for row in await store.layers():
        try:
            stored = Scope.parse(str(row["scope"]))
        except ScopeError:
            continue
        scope = current(stored)
        if await _hidden(request, scope):
            continue  # a layer the caller may not read (embry0.api.repository_reads)
        data = row["data"]
        keys = sorted(f"{name}.{key}" for name, values in data.items() if isinstance(values, dict) for key in values)
        out.append(
            {
                **scope.view(),
                # A repository renamed since its layer was written: the old slug the layer is kept under.
                "stored_as": str(stored) if str(stored) != str(scope) else None,
                "generation": row["generation"],
                "updated_by": shown(row["updated_by"]) if row["updated_by"] else row["updated_by"],
                "updated_at": iso(row["updated_at"]),
                "keys": keys,
            }
        )
    return {"layers": out}


def _what(revision: dict[str, Any]) -> str:
    before = (revision.get("before") or {}).get("data") or {}
    after = (revision.get("after") or {}).get("data") or {}
    keys = [change.path for change in changes(before, after)]
    if not keys and revision.get("source") == "upgrade" and revision.get("reason"):
        return f"No setting changed: {revision['reason']}"
    if not keys:
        return "Comments or layout changed; no setting changed"
    verb = "Imported from the environment" if revision.get("source") == "bootstrap" else "Changed"
    return f"{verb}: {', '.join(keys)}"


def _revision_scope(revision: Mapping[str, Any]) -> Scope:
    """The document a revision changed, a repository under its current slug."""
    try:
        return current(Scope.parse(str(revision.get("scope") or "deployment")))
    except ScopeError:
        raise HTTPException(status_code=404, detail="That change was not found.") from None


def _revision_entry(
    revision: dict[str, Any], newest_id: int | None, current_text: str, shown: Callable[[str | None], str | None]
) -> dict[str, Any]:
    undoable = revision["id"] == newest_id and (revision.get("after") or {}).get("yaml_text") == current_text
    return {
        "id": revision["id"],
        "scope": _revision_scope(revision).view(),
        "what": _what(revision),
        "actor": shown(revision["actor"]),
        "source": revision["source"],
        "reason": revision["reason"],
        "created_at": iso(revision["created_at"]),
        "undoable": undoable,
        "why_not": None if undoable else WHY_NOT,
    }


@router.get("/config/settings/revisions")
async def list_settings_revisions(
    request: Request,
    limit: int = Query(50, ge=1, le=100),
    owner: str | None = _OWNER,
    repo: str | None = _REPO,
) -> dict[str, Any]:
    """A document's changes, newest first; only the newest can be undone, while it is still what is stored. A layer
    the caller may not read has none (embry0.api.repository_reads)."""
    store = _store(request)
    scope = _scope(owner, repo)
    rows = [] if await _hidden(request, scope) else await store.revisions(limit=limit, scope=scope)
    current = (await store.document(scope))["yaml_text"] if rows else ""
    newest = rows[0]["id"] if rows else None
    shown = await _actors_of(request, scope)
    return {"revisions": [_revision_entry(row, newest, current, shown) for row in rows]}


@router.get("/config/settings/revisions/{revision_id}")
async def get_settings_revision(revision_id: int, request: Request) -> dict[str, Any]:
    """One change, of whichever document it changed (``scope``): its text before and after, and each key it changed."""
    store = _store(request)
    revision = await store.revision(revision_id)
    if revision is not None and await _hidden(request, _revision_scope(revision)):
        revision = None  # a change of a layer the caller may not read (embry0.api.repository_reads)
    if revision is None:
        raise HTTPException(status_code=404, detail="That change was not found.")
    scope = _revision_scope(revision)
    newest = await store.revisions(limit=1, scope=scope)
    current = (await store.document(scope))["yaml_text"]
    entry = _revision_entry(revision, newest[0]["id"] if newest else None, current, await _actors_of(request, scope))
    before = revision.get("before") or {}
    after = revision.get("after") or {}
    return {
        **entry,
        "before_text": before.get("yaml_text"),
        "after_text": after.get("yaml_text"),
        "changes": [
            {"key": c.path, "before": c.before, "after": c.after, "set_before": c.set_before, "set_after": c.set_after}
            for c in changes(before.get("data") or {}, after.get("data") or {})
        ],
    }


@router.post("/config/settings/revisions/{revision_id}/undo", dependencies=[require_admin])
async def undo_settings_revision(revision_id: int, request: Request) -> dict[str, Any]:
    """Put back what the newest change of a document replaced. 409 for any other change; recorded with source ``restore``.

    Authorized for the document the change belongs to, as a write to it is. A change of a layer the caller may not
    read is, to it, a change that does not exist (embry0.api.repository_reads): its answer, log line and audit row
    are a missing change's, so they never name another repository.
    """
    store = _store(request)
    revision = await store.revision(revision_id)
    if revision is not None and await _hidden(request, _revision_scope(revision)):
        revision = None
    # Authorized before a missing change is reported, so a restricted key learns nothing about which exist.
    scope = _revision_scope(revision) if revision is not None else Scope.deployment()
    await _may_write(request, scope)
    if revision is None:
        raise HTTPException(status_code=404, detail="That change was not found.")
    # An undo writes back the document the change replaced: the verify repository it names is a value written.
    await _may_name(request, scope, _workflow_repository((revision.get("before") or {}).get("data")))
    try:
        result = await store.undo(revision_id, actor=request_actor(request))
    except RevisionNotFound:
        raise HTTPException(status_code=404, detail="That change was not found.") from None
    except NotUndoable:
        raise HTTPException(status_code=409, detail=WHY_NOT) from None
    except RevisionInvalid as exc:
        raise _unprocessable(exc) from None
    await _audit(
        request,
        "settings.change_undone",
        {
            "scope": str(scope),
            "revision_id": revision_id,
            "new_revision_id": result.revision_id,
            "generation": result.generation,
        },
    )
    return _saved(scope, result)
