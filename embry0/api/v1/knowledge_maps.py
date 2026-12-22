"""Knowledge maps API (spec 2026-10-27): upload a map, read it, mark its parts, send them to agents.

``PUT /maps/{slug}`` stores a scanner's ``embry0.map/1`` upload (gzip or
plain JSON). ``GET /maps/{slug}`` serves its parts and links as stored, with
an ETag. A part's detail, the marks people left and the work each part was
sent for have their own routes, so a viewer loads the big map once and polls
the small things.

A bloat mark on a part that lives in a repository keeps a ``weed`` lead
open; taking the last one back closes it. ``POST /maps/{slug}/send`` hands
parts to agents: a removal accepts the part's lead (the sender's bloat mark
is recorded first, because sending a removal is that decision), a fix opens
an embry0 issue and dispatches it, an analysis starts a read-only job. Every
send is recorded with the job it started or the error it met.

Each map belongs to a forge owner (migration 133), and a slug names a map
only within its owner: ``?owner=`` picks one when several owners have a map
of a slug, and an address without it still works when only one of them is
the caller's to see. A caller sees and changes the maps of the owners its
key's repository allowlist covers (every owner, without an allowlist); a
change it may not make is refused as a repository is elsewhere, a map it
may not see is not there. A map that belongs to no one is an admin's alone,
until an admin gives it an owner with ``PUT /maps/{slug}/owner``.
"""

from __future__ import annotations

import gzip
import hashlib
import io
import json
import uuid
from datetime import UTC, datetime
from typing import Annotated, Any, Literal

import structlog
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from embry0.api.actor_visibility import caller_scope
from embry0.api.answers import named_actor
from embry0.api.deps import request_actor, require_admin
from embry0.api.repo_allowlist import (
    covered_slugs,
    enforce_owner_allowlist,
    enforce_repo_allowlist,
    key_covers,
    owner_allowed,
    repo_allowed,
)
from embry0.api.repository_reads import owner_hidden
from embry0.api.schemas import RunWithRequest
from embry0.api.schemas.person_name import PersonName
from embry0.api.served import ServedRoute
from embry0.api.session import TIER_ADMIN
from embry0.api.v1.run_with import checked_run_with
from embry0.api.v1.ui import require_maps
from embry0.audit.helpers import emit_audit
from embry0.services.knowledge_maps import (
    MAX_DECODED_BYTES,
    MAX_SEND,
    SLUG,
    SOURCE_PREFIX,
    BatchTooLarge,
    MapError,
    Mark,
    batch_task,
    clean_owner,
    foreign_repos,
    map_lead,
    mark_counts,
    parse_map,
    part_repo,
    part_text,
    part_url,
    removable,
    repo_owner,
    send_task,
    source_key,
)
from embry0.services.leads import as_utc_iso, lead_id
from embry0.services.run_with import apply_run_with
from embry0.storage.repositories.knowledge_maps import OwnerTaken

logger = structlog.get_logger(__name__)
router = APIRouter(route_class=ServedRoute, dependencies=[Depends(require_maps)])

_ACTION_SEND = "send a map part"
_ACTION_OWNER = "give a map an owner"
#: The 403 detail's code when a caller who is not an admin acts on a map that belongs to no one.
UNOWNED_CODE = "map_has_no_owner"

#: ``?owner=``: which owner's map of the slug; empty names the map that belongs to no one.
OwnerParam = Annotated[
    str | None,
    Query(
        description="The map's owner, needed only when several owners have a map of this slug; "
        "empty names the map that belongs to no one"
    ),
]


def _maps(request: Request) -> Any:
    repo = getattr(request.app.state, "knowledge_maps_repo", None)
    if repo is None:
        raise HTTPException(status_code=503, detail="knowledge maps are not initialized")
    return repo


def _leads(request: Request) -> Any:
    leads = getattr(request.app.state, "leads_repo", None)
    if leads is None:
        raise HTTPException(status_code=503, detail="leads are not initialized")
    return leads


def _slug(slug: str) -> str:
    if not SLUG.fullmatch(slug):
        raise HTTPException(status_code=404, detail="no such map")
    return slug


def _owner_arg(value: str) -> str | None:
    """An owner a caller named, as stored: lowercased, None for "" (no owner); 422 when it is not an owner's name."""
    try:
        return clean_owner(value)
    except MapError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


def _covers(request: Request, tier: str, owner: str | None) -> bool:
    """Whether this caller sees and may change ``owner``'s maps.

    An owner: when the key's repository allowlist covers it, as every
    unrestricted caller's does. No owner: an admin without an allowlist only.
    """
    principal = getattr(request.state, "principal", None)
    allowed = principal.allowed_repos if principal is not None else None
    if owner is None:
        return tier == TIER_ADMIN and allowed is None
    return owner_allowed(allowed, owner)


async def _reads(request: Request, tier: str, owner: str | None, repo: str | None) -> bool:
    """Whether this caller reads ``owner``'s map of ``repo`` (None: a map of no repository).

    A map of a repository is that repository's: a key with an allowlist reads
    it when its list covers the repository. A map of no repository is the
    owner's as a whole: such a key reads it when it covers the owner as a
    whole, the rule that lets it change the owner's maps
    (embry0.api.repository_reads). Either way only of an owner the caller
    sees (:func:`_covers`).
    """
    if not _covers(request, tier, owner):
        return False
    if repo:
        return key_covers(request, repo)
    return not await owner_hidden(request, owner)


async def _may_change(request: Request, tier: str, owner: str | None, action: str) -> None:
    """Refuse with 403 a change the caller may not make to ``owner``'s maps; a key's refusal is audited."""
    if owner is None and tier != TIER_ADMIN:
        raise HTTPException(
            status_code=403,
            detail=f"{UNOWNED_CODE}: only an admin may {action} on a map that belongs to no owner, "
            "until an admin gives it one",
        )
    await enforce_owner_allowlist(request, owner, action=action)


async def _map_owner(request: Request, slug: str, owner: str | None, *, action: str | None = None) -> str | None:
    """The owner of the map an address names (``slug`` and ``?owner=``), checked for this caller.

    Without ``?owner=`` the address names the one map of ``slug`` the caller
    sees; several answer 409, none 404, whatever other owners have. With it, a
    read (``action`` None) answers 404 for a map the caller may not see, and a
    change (``action`` the verb phrase) is refused with 403, as a repository
    is, when the map is not the caller's to change.
    """
    _slug(slug)
    owners = await _maps(request).owners(slug)
    tier, _ = await caller_scope(request)
    if action is None:
        seen = [o for o in owners if await _reads(request, tier, o, await _map_repo(request, slug, o))]
    else:
        seen = [o for o in owners if _covers(request, tier, o)]
    if owner is not None:
        target = _owner_arg(owner)
        if target not in owners:
            raise HTTPException(status_code=404, detail="no such map")
    elif len(seen) == 1:
        target = seen[0]
    elif len(seen) > 1:
        named = ", ".join(o or "'' (no owner)" for o in seen)
        raise HTTPException(
            status_code=409, detail=f"several owners have a map called {slug}: name one with ?owner= ({named})"
        )
    else:
        raise HTTPException(status_code=404, detail="no such map")
    if action is not None:
        await _may_change(request, tier, target, action)
    elif target not in seen:
        raise HTTPException(status_code=404, detail="no such map")
    return target


async def _map_repo(request: Request, slug: str, owner: str | None) -> str | None:
    """The repository ``owner``'s map of ``slug`` is of, None for a map of no repository."""
    meta = await _maps(request).meta(slug, owner=owner)
    return str(meta["repo"]) if meta is not None and meta.get("repo") else None


def _allowed_repos(request: Request) -> tuple[str, ...] | None:
    """The caller's repository allowlist; None for a caller without one."""
    principal = getattr(request.state, "principal", None)
    return principal.allowed_repos if principal is not None else None


def _made_by(lead: dict[str, Any], owner: str | None) -> bool:
    """Whether a weed lead is this owner's map's: the map that made it says so (one made before owners, any map)."""
    data = lead.get("data") or {}
    return "map_owner" not in data or data["map_owner"] == owner


async def _existing_repo_allowed(request: Request, slug: str, owner: str | None, action: str) -> dict[str, Any]:
    """The stored map ``owner``'s ``slug``, refused with 403 when its repository is not the caller's.

    A change to a stored map is a change to the repository it describes, so it is checked as one: a map of no
    repository refuses a key limited to an allowlist, as work naming no repository does.
    """
    meta = await _maps(request).meta(slug, owner=owner)
    if meta is None:
        raise HTTPException(status_code=404, detail="no such map")
    await enforce_repo_allowlist(request, meta.get("repo"), action=action)
    return dict(meta)


def _base_url(request: Request) -> str:
    return str(getattr(request.app.state.config, "dashboard_public_url", "") or "http://localhost:8200")


async def _parts(request: Request, slug: str, owner: str | None) -> dict[str, Any]:
    """The map's header and its parts by id, parsed once per upload and kept."""
    stored = await _maps(request).graph_text(slug, owner=owner)
    if stored is None:
        raise HTTPException(status_code=404, detail="no such map")
    text, uploaded_at = stored
    cache: dict[tuple[str | None, str], Any] = request.app.state.__dict__.setdefault("knowledge_map_parts", {})
    hit = cache.get((owner, slug))
    if hit is None or hit["uploaded_at"] != uploaded_at:
        graph = json.loads(text)
        hit = {
            "uploaded_at": uploaded_at,
            "owner": owner,
            "title": graph.get("title") or slug,
            "repo": graph.get("repo"),
            "nodes": {n["id"]: n for n in graph.get("nodes") or []},
        }
        cache[(owner, slug)] = hit
    return hit


def _marks_of(rows: list[dict[str, Any]]) -> list[Mark]:
    return [Mark(str(r["marked_by"]), str(r["verdict"]), str(r.get("note") or ""), r["marked_at"]) for r in rows]


def _mark_view(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "by": row["marked_by"],
        "verdict": row["verdict"],
        "note": row.get("note") or "",
        "at": as_utc_iso(row.get("marked_at")),
    }


def _work_view(row: dict[str, Any], base: str) -> dict[str, Any]:
    job = row.get("job_id")
    return {
        "kind": row["kind"],
        "repo": row["repo"],
        "lead_id": row.get("lead_id"),
        "job_id": job,
        "job_url": f"{base.rstrip('/')}/jobs/{job}" if job else None,
        "status": row.get("job_status") or ("failed" if row.get("error") else None),
        "pr_url": row.get("pr_url"),
        "cost_usd": float(row["total_cost_usd"]) if row.get("total_cost_usd") is not None else None,
        "error": row.get("error") or row.get("error_message"),
        "by": row.get("sent_by"),
        "note": row.get("note") or "",
        "sent_at": as_utc_iso(row.get("sent_at")),
        "finished_at": as_utc_iso(row.get("finished_at")),
    }


#: :func:`_other_holder`'s answer when no other map holds the part's open lead.
_FREE = object()


async def _other_holder(request: Request, slug: str, part: dict[str, Any], node: dict[str, Any]) -> Any:
    """The owner of another map of ``slug`` that holds the part's open weed lead (None: the unowned map), or _FREE.

    A lead is keyed by repository, slug and part id, so an unowned map and an owned one of the same slug can name
    the same lead; the map that made an open lead keeps it.
    """
    repo = part_repo(part["repo"], node)
    if repo is None:
        return _FREE
    current = await _leads(request).get(lead_id("weed", repo, source_key(slug, node["id"])))
    if current is not None and current.get("state") == "open" and not _made_by(current, part["owner"]):
        return (current.get("data") or {}).get("map_owner")
    return _FREE


async def _held_detail(request: Request, holder: str | None) -> str:
    """Why a part cannot be sent for removal from this map: another map holds its lead.

    Named only to a caller who may see that map; anyone else learns only that an admin must release it.
    """
    tier, _ = await caller_scope(request)
    if _covers(request, tier, holder):
        return f"the map of this slug with ?owner={holder or ''} holds this part's lead: send it from there"
    return "this part's lead is held by another map: an admin must release it first"


async def _sync_lead(
    request: Request, slug: str, part: dict[str, Any], node: dict[str, Any], now: datetime
) -> str | None:
    """Keep the part's weed lead open while someone marks it bloat, closed when nobody does; its id, or None.

    A part an agent cannot remove (a whole system or repository, :func:`removable`) has no lead: one opened
    for it before is closed. An open lead another map of the slug made is left as it is (:func:`_other_holder`).
    """
    repo = part_repo(part["repo"], node)
    if repo is None or await _other_holder(request, slug, part, node) is not _FREE:
        return None
    owner = part["owner"]
    lid = lead_id("weed", repo, source_key(slug, node["id"]))
    marks = _marks_of(await _maps(request).marks(slug, node["id"], owner=owner))
    if not removable(part["repo"], node) or not any(m.verdict == "bloat" for m in marks):
        await _leads(request).close(lid, now=now)
        return None
    detail = await _maps(request).detail(slug, node["id"], owner=owner)
    lead = map_lead(
        slug=slug,
        owner=owner,
        map_title=part["title"],
        map_repo=part["repo"],
        node=node,
        detail=detail,
        marks=marks,
        url=part_url(_base_url(request), slug, node["id"], owner=owner),
    )
    if lead is None:
        return None
    await _leads(request).upsert([lead], now=now)
    return lead.id


# ---- maps ----


@router.get("/maps")
async def list_maps(request: Request) -> dict[str, Any]:
    """The maps the caller reads (:func:`_reads`): every owned map without an allowlist, and an admin's the unowned."""
    tier, _ = await caller_scope(request)
    rows = [r for r in await _maps(request).summaries() if await _reads(request, tier, r.get("owner"), r.get("repo"))]
    return {
        "maps": [
            {
                "slug": r["slug"],
                "owner": r.get("owner"),
                "title": r["title"],
                "repo": r.get("repo"),
                "commit": r.get("commit_sha"),
                "source": r.get("source") or "",
                "generated_at": as_utc_iso(r.get("generated_at")),
                "uploaded_at": as_utc_iso(r.get("uploaded_at")),
                "uploaded_by": r.get("uploaded_by") or "",
                "nodes": r.get("node_count") or 0,
                "edges": r.get("edge_count") or 0,
            }
            for r in rows
        ]
    }


@router.put("/maps/{slug}")
async def put_map(slug: str, request: Request, owner: OwnerParam = None) -> dict[str, Any]:
    """Store a scanner's upload; a part that left the map closes its lead, a marked part's lead is refreshed.

    The map's owner is the document's ``owner``, else its repository's owner, else ``?owner=``; an address
    that names another owner than the document is refused. A map of no owner is uploaded by an admin only.
    """
    _slug(slug)
    raw = await request.body()
    if "gzip" in request.headers.get("content-encoding", "").lower():
        try:
            with gzip.GzipFile(fileobj=io.BytesIO(raw)) as f:
                raw = f.read(MAX_DECODED_BYTES + 1)
        except (OSError, EOFError) as exc:
            raise HTTPException(status_code=400, detail="the body is not valid gzip") from exc
    if len(raw) > MAX_DECODED_BYTES:
        raise HTTPException(status_code=413, detail=f"a map is at most {MAX_DECODED_BYTES // (1024 * 1024)} MB of JSON")
    try:
        parsed = parse_map(json.loads(raw), slug)
    except MapError as exc:  # before ValueError, which it is
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except (ValueError, RecursionError) as exc:  # see embry0.json_text
        raise HTTPException(status_code=400, detail="the body is not JSON") from exc
    target = parsed.owner
    if owner is not None:
        named = _owner_arg(owner)
        if parsed.owner is None:
            target = named
        elif named != parsed.owner:
            raise HTTPException(status_code=422, detail="the document's owner is not the one in the address")
    tier, _ = await caller_scope(request)
    await _may_change(request, tier, target, "upload a map")
    # A key limited to an allowlist may upload only a map of a repository on it, never an organization map,
    # whose parts name only repositories on it, and replace only a map of a repository on it.
    await enforce_repo_allowlist(request, parsed.repo, action="upload a map")
    nodes = parsed.graph["nodes"]
    if target is not None and (foreign := foreign_repos(nodes, target)):
        raise HTTPException(
            status_code=422,
            detail=f"a part's repo must be one of {target}'s repositories, as the map is: {', '.join(foreign[:5])}",
        )
    for part_repo_name in sorted({str(n["repo"]) for n in nodes if n.get("repo")}):
        await enforce_repo_allowlist(request, part_repo_name, action="upload a map")
    replaced = await _maps(request).meta(slug, owner=target)
    if replaced is not None:
        await enforce_repo_allowlist(request, replaced.get("repo"), action="replace a map")
    now = datetime.now(UTC)
    try:
        generated = datetime.fromisoformat(parsed.generated_at.replace("Z", "+00:00")) if parsed.generated_at else None
    except ValueError:
        generated = None
    await _maps(request).put(
        slug=slug,
        owner=target,
        title=parsed.title,
        repo=parsed.repo,
        commit_sha=parsed.commit,
        source=parsed.source,
        generated_at=generated,
        uploaded_by=request_actor(request),
        graph=parsed.graph,
        details=parsed.details,
        now=now,
    )
    part = await _parts(request, slug, target)
    closed, allowed = 0, _allowed_repos(request)
    for row in await _leads(request).open_by_source_prefix("weed", f"{SOURCE_PREFIX}{slug}:"):
        data = row.get("data") or {}
        if not _made_by(row, target) or not repo_allowed(allowed, row.get("repo")):
            continue  # another owner's map's lead, or a repository the caller may not act on
        node_id = str(data.get("node") or "")
        if node_id not in part["nodes"] and await _leads(request).close(str(row["id"]), now=now):
            closed += 1
    marks = await _maps(request).marks(slug, owner=target)
    marked = {str(m["node_id"]) for m in marks if m["verdict"] == "bloat"}
    refreshed = 0
    for node_id in sorted(marked & set(part["nodes"])):
        if await _sync_lead(request, slug, part, part["nodes"][node_id], now):
            refreshed += 1
    logger.info(
        "knowledge_map_uploaded",
        slug=slug,
        owner=target,
        nodes=len(parsed.graph["nodes"]),
        leads=refreshed,
        closed=closed,
    )
    return {
        "slug": slug,
        "owner": target,
        "nodes": len(parsed.graph["nodes"]),
        "edges": len(parsed.graph["edges"]),
        "leads": refreshed,
        "leads_closed": closed,
    }


@router.get("/maps/{slug}")
async def get_map(slug: str, request: Request, owner: OwnerParam = None) -> Response:
    """The parts and links as stored: one fetch draws the whole map. ETag per upload and owner."""
    target = await _map_owner(request, slug, owner)
    stored = await _maps(request).graph_text(slug, owner=target)
    if stored is None:
        raise HTTPException(status_code=404, detail="no such map")
    text, uploaded_at = stored
    # The owner column is the map's owner (it can change); the stored text is spliced, never parsed. The key goes
    # last, so a JSON reader keeps it over any "owner" the stored text might hold.
    if text.startswith("{") and text.endswith("}") and text != "{}":
        text = text[:-1] + ',"owner":' + json.dumps(target) + "}"
    tag = f"{target or ''}/{slug}:{uploaded_at.isoformat()}"
    etag = '"' + hashlib.sha256(tag.encode()).hexdigest()[:20] + '"'
    headers = {"ETag": etag, "Cache-Control": "no-cache"}
    if request.headers.get("if-none-match") == etag:
        return Response(status_code=304, headers=headers)
    return Response(content=text, media_type="application/json", headers=headers)


@router.delete("/maps/{slug}", dependencies=[require_admin])
async def delete_map(slug: str, request: Request, owner: OwnerParam = None) -> dict[str, Any]:
    target = await _map_owner(request, slug, owner, action="delete a map")
    await _existing_repo_allowed(request, slug, target, "delete a map")
    if not await _maps(request).delete(slug, owner=target):
        raise HTTPException(status_code=404, detail="no such map")
    request.app.state.__dict__.get("knowledge_map_parts", {}).pop((target, slug), None)
    return {"slug": slug, "owner": target, "deleted": True}


class OwnerBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    #: The map's new owner, a forge owner's name; null leaves it to no one (an admin's alone).
    owner: str | None = Field(max_length=255)


@router.put("/maps/{slug}/owner", dependencies=[require_admin])
async def set_map_owner(slug: str, body: OwnerBody, request: Request, owner: OwnerParam = None) -> dict[str, Any]:
    """Give a map to another owner (or to none), with its marks, its sends and its leads; audited.

    ``?owner=`` names the map as on every route; the body says whose it becomes.
    """
    current = await _map_owner(request, slug, owner, action=_ACTION_OWNER)
    to = _owner_arg(body.owner or "")
    tier, _ = await caller_scope(request)
    await _may_change(request, tier, to, _ACTION_OWNER)
    meta = await _existing_repo_allowed(request, slug, current, _ACTION_OWNER)
    if to == current:
        return {"slug": slug, "owner": to, "changed": False}
    # The upload's rules: a map of a repository is its owner's, and a map's parts are in its owner's repositories.
    if meta.get("repo") and to != repo_owner(meta["repo"]):
        raise HTTPException(
            status_code=422, detail=f"a map of {meta['repo']} belongs to {repo_owner(meta['repo'])}, its owner"
        )
    if to is not None and (foreign := foreign_repos((await _parts(request, slug, current))["nodes"].values(), to)):
        raise HTTPException(
            status_code=422,
            detail=f"the map has parts in repositories that are not {to}'s: {', '.join(foreign[:5])}",
        )
    try:
        moved = await _maps(request).set_owner(slug, owner=current, to=to)
    except OwnerTaken as exc:
        raise HTTPException(status_code=409, detail=f"{to or 'no owner'} already has a map called {slug}") from exc
    if not moved:
        raise HTTPException(status_code=404, detail="no such map")
    request.app.state.__dict__.get("knowledge_map_parts", {}).pop((current, slug), None)
    config = getattr(request.app.state, "config", None)
    await emit_audit(
        getattr(request.app.state, "db", None),
        "map.owner_changed",
        actor=request_actor(request),
        details={"slug": slug, "before": current, "after": to},
        audit_log_path=getattr(config, "audit_log_path", None),
    )
    logger.info("knowledge_map_owner_changed", slug=slug, before=current, after=to)
    return {"slug": slug, "owner": to, "changed": True}


@router.get("/maps/{slug}/parts/{node_id:path}")
async def get_part(slug: str, node_id: str, request: Request, owner: OwnerParam = None) -> dict[str, Any]:
    """One part: what the map says about it, everyone's marks, and the work it was last sent for."""
    target = await _map_owner(request, slug, owner)
    part = await _parts(request, slug, target)
    node = part["nodes"].get(node_id)
    if node is None:
        raise HTTPException(status_code=404, detail="no such part on this map")
    maps = _maps(request)
    work = await maps.work(slug, node_id, owner=target, repos=covered_slugs(request))
    repo = part_repo(part["repo"], node)
    lead = await _leads(request).get(lead_id("weed", repo, source_key(slug, node_id))) if repo else None
    if lead is not None and not _made_by(lead, target):
        lead = None  # another owner's map of this slug made it
    return {
        "map": {"slug": slug, "owner": target, "title": part["title"], "repo": part["repo"]},
        "node": node,
        "repo": repo,
        "removable": removable(part["repo"], node),
        "detail": await maps.detail(slug, node_id, owner=target),
        "marks": [_mark_view(m) for m in await maps.marks(slug, node_id, owner=target)],
        "work": _work_view(work[0], _base_url(request)) if work else None,
        "lead": {"id": lead["id"], "state": lead["state"]} if lead else None,
    }


# ---- marks ----


class MarkBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    node_id: str = Field(min_length=1, max_length=300)
    verdict: Literal["bloat", "keep", "unsure", "clear"]
    note: str = Field(default="", max_length=500)
    #: Whom the relay's own credential marks it for; anyone else marks it as themselves, whatever it says
    #: (:func:`~embry0.api.answers.named_actor`), so the dashboard may send none.
    by: PersonName = Field(default="", max_length=100)


@router.get("/maps/{slug}/marks")
async def list_marks(
    slug: str,
    request: Request,
    by: str | None = Query(default=None, description="Whose verdict is 'mine': the relay's credential's person"),
    owner: OwnerParam = None,
) -> dict[str, Any]:
    target = await _map_owner(request, slug, owner)
    rows = await _maps(request).marks(slug, owner=target)
    # 'Mine' is the caller's own marks: only the relay's credential reads them as someone else's.
    return {"marks": mark_counts(rows, named_actor(request, by))}


@router.post("/maps/{slug}/marks")
async def post_mark(slug: str, body: MarkBody, request: Request, owner: OwnerParam = None) -> dict[str, Any]:
    """Mark a part, or take a mark back; the part's weed lead follows the bloat marks."""
    body = body.model_copy(update={"by": named_actor(request, body.by, required=True)})
    target = await _map_owner(request, slug, owner, action="mark a map part")
    part = await _parts(request, slug, target)
    node = part["nodes"].get(body.node_id)
    if node is None:
        raise HTTPException(status_code=404, detail="no such part on this map")
    await enforce_repo_allowlist(request, part_repo(part["repo"], node), action="mark a map part")
    maps, now = _maps(request), datetime.now(UTC)
    if body.verdict == "clear":
        await maps.clear_mark(slug, body.node_id, body.by, owner=target)
    else:
        await maps.set_mark(slug, body.node_id, body.by, body.verdict, body.note.strip(), owner=target, now=now)
    lead = await _sync_lead(request, slug, part, node, now)
    return {
        "node_id": body.node_id,
        "marks": [_mark_view(m) for m in await maps.marks(slug, body.node_id, owner=target)],
        "lead_id": lead,
    }


# ---- sending parts to agents ----


class SendBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    node_ids: list[str] = Field(min_length=1, max_length=MAX_SEND)
    #: remove, fix or analysis; none sends each part for what its sender's mark says (bloat: remove, else analysis).
    kind: Literal["remove", "fix", "analysis"] | None = None
    run_with: RunWithRequest | None = None
    note: str = Field(default="", max_length=1000)
    #: Whom the relay's own credential sends them for: the jobs' dispatcher (and the per-author dispatch limit's
    #: actor) and the marks' author. Anyone else sends as themselves, whatever it says (``named_actor``).
    by: PersonName = Field(default="", max_length=100)
    #: One job for all the parts of each repository and kind (one pull request), instead of one job per part.
    together: bool = False


async def _start_removal(
    request: Request, slug: str, part: dict[str, Any], node: dict[str, Any], body: SendBody, run_with: Any
) -> tuple[str, str]:
    """Accept the part's weed lead: the sender's bloat mark first, then the lead's own start. A lead still on offer
    has its yes recorded before the start, taken back if the start fails and naming its job once it has one, so the
    lead is never running while still on offer (``proposals.LeadYes``)."""
    from embry0.api.v1.leads import start_lead
    from embry0.api.v1.proposals import hold_lead_yes
    from embry0.services.proposals import open_or_held

    now = datetime.now(UTC)
    maps = _maps(request)
    if not removable(part["repo"], node):
        raise HTTPException(
            status_code=409,
            detail="this part is a whole system or repository, not a file in one: removing it is not a code change",
        )
    owner = part["owner"]
    mine = next((m for m in await maps.marks(slug, node["id"], owner=owner) if m["marked_by"] == body.by), None)
    if mine is None or mine["verdict"] != "bloat":
        await maps.set_mark(slug, node["id"], body.by, "bloat", body.note.strip()[:500], owner=owner, now=now)
    lid = await _sync_lead(request, slug, part, node, now)
    if lid is None:
        holder = await _other_holder(request, slug, part, node)
        if holder is not _FREE:  # another map took the lead after send_parts looked
            raise HTTPException(status_code=409, detail=await _held_detail(request, holder))
        raise HTTPException(status_code=409, detail="this part lives in no repository, so no agent can remove it")
    proposals = getattr(request.app.state, "proposals_repo", None)
    asked = open_or_held(lid, await proposals.decisions(), now) if proposals is not None else False
    row = await _leads(request).get(lid) if asked else None
    yes = await hold_lead_yes(request, row, by=body.by, reason=body.note) if row is not None else None
    try:
        job_id = await start_lead(request, lid, by=body.by, run_with=run_with)
    except BaseException:
        if yes is not None:
            await yes.withdraw()
        raise
    if yes is not None:
        await yes.started(job_id)
    return lid, job_id


async def _start_fix(
    request: Request, repo: str, node: dict[str, Any], task: str, by: str, slug: str, run_with: Any
) -> str:
    from embry0.api.v1.leads import _dispatch_issue

    issue_id = await request.app.state.issues_repo.create(
        title=f"Fix {node.get('label') or node['id']}"[:300],
        body=task,
        labels=await _map_issue_labels(request, repo, slug, remove=False),
        repo=repo,
        created_by="map-send",
    )
    return await _dispatch_issue(request, issue_id, "open", tracker="", by=by, run_with=run_with)


async def _map_issue_labels(request: Request, repo: str, slug: str, *, remove: bool) -> list[str]:
    """The labels of an issue a map's part opens in ``repo`` (#180): ``maps.labels`` and ``map:<slug>``, and for a
    removal ``leads.labels`` and ``lead:weed``, as the repository reads them, without any trigger label."""
    from embry0.services.own_issues import own_issue_labels, section_for
    from embry0.settings.sections.leads import LEADS
    from embry0.settings.sections.maps import MAPS

    state = request.app.state
    labels = [*(await section_for(state, MAPS, repo)).labels, f"map:{slug}"]
    if remove:
        labels += [*(await section_for(state, LEADS, repo)).labels, "lead:weed"]
    return await own_issue_labels(state, repo, labels)


async def _template_problem(templates: Any, name: str) -> str | None:
    """Why ``name`` cannot run a part's analysis, as a write of ``maps.analysis_template`` checks it; None when it can."""
    from embry0.workflows.row_behaviour import analysis_job_problem

    for row in await templates.list_all():
        if row.get("name") == name:
            full = await templates.get(row["id"])
            return analysis_job_problem(full or dict(row))
    return f"no pipeline template named {name!r}"


async def _analysis_template(request: Request, repo: str) -> str:
    """The template a part of ``repo`` sent for analysis runs: ``maps.analysis_template`` as the repository reads it
    (#180), checked again here.

    A write checked it records analysis jobs, and the guard refuses a change that would stop it while a document
    names it; a start-up seed rewriting a built-in's graph is not guarded (#664 review). So a template that no longer
    records analysis jobs is replaced by ``analysis-default``, logged and audited, and when that one does not either
    the send is refused, naming the key.
    """
    from embry0.audit.helpers import emit_audit
    from embry0.services.own_issues import section_for
    from embry0.settings.sections.maps import DEFAULT_ANALYSIS_TEMPLATE, MAPS

    named = (await section_for(request.app.state, MAPS, repo)).analysis_template
    templates = getattr(request.app.state, "templates_repo", None)
    if templates is None:
        return named
    problem = await _template_problem(templates, named)
    if problem is None:
        return named
    fallback = None
    if named != DEFAULT_ANALYSIS_TEMPLATE and await _template_problem(templates, DEFAULT_ANALYSIS_TEMPLATE) is None:
        fallback = DEFAULT_ANALYSIS_TEMPLATE
    logger.warning("map_analysis_template_unfit", repo=repo, template=named, problem=problem, used=fallback)
    if fallback is None:
        raise HTTPException(
            status_code=409,
            detail=f"maps.analysis_template names a template that cannot run an analysis now ({problem}): set it "
            "to one that records analysis jobs (PATCH /api/v1/config/settings/maps)",
        )
    config = getattr(request.app.state, "config", None)
    await emit_audit(
        getattr(request.app.state, "db", None),
        "map.analysis_template.replaced",
        actor="embry0:maps",
        details={"repo": repo, "template": named, "problem": problem, "used": fallback},
        audit_log_path=getattr(config, "audit_log_path", None),
    )
    return fallback


async def _start_analysis(request: Request, repo: str, title: str, task: str, by: str, run_with: Any) -> str:
    executor = getattr(request.app.state, "issue_executor", None)
    if executor is None:
        raise HTTPException(status_code=503, detail="executor not initialized")
    refusal = await executor.dispatch_refusal(actor=by)
    if refusal is not None:
        raise HTTPException(status_code=429, detail=refusal.public_message)
    template = await _analysis_template(request, repo)
    jobs = request.app.state.jobs_repo
    job_id: str = await jobs.create(
        repo=repo,
        task=task,
        trace_id=f"trc-{uuid.uuid4().hex[:12]}",
        pipeline_template=template,
        pipeline_config=apply_run_with(None, run_with),
        dispatched_by=by,
    )
    executor.submit_job(job_id, repo=repo, title=f"[map] {title}", body=task, kind="map")
    return job_id


_VERB = {"remove": "Remove", "fix": "Fix", "analysis": "Analyse"}


async def _send_together(
    request: Request,
    slug: str,
    part: dict[str, Any],
    repo: str,
    kind: str,
    members: list[tuple[str, dict[str, Any]]],
    body: SendBody,
    run_with: Any,
) -> tuple[dict[str, Any], dict[str, str]]:
    """One job for several parts of one repository: a removal accepts each part's lead with that one job.

    Returns the job's summary and each part's lead id (removals only).
    """
    from embry0.api.v1.leads import _dispatch_issue
    from embry0.api.v1.proposals import LeadYes, hold_lead_yes
    from embry0.services.proposals import open_or_held
    from embry0.storage.repositories.jobs import OrganizationRemoved

    maps, now, owner = _maps(request), datetime.now(UTC), part["owner"]
    leads: dict[str, str] = {}
    job: dict[str, Any] = {"repo": repo, "kind": kind, "parts": len(members), "job_id": None, "error": None}
    # The yes of each lead still on offer, recorded before the one job starts and taken back if it does not.
    held: list[LeadYes] = []
    try:
        if kind == "remove":
            mine = {str(m["node_id"]): m for m in await maps.marks(slug, owner=owner) if m["marked_by"] == body.by}
            for node_id, node in members:
                if mine.get(node_id, {}).get("verdict") != "bloat":
                    note = body.note.strip()[:500]
                    await maps.set_mark(slug, node_id, body.by, "bloat", note, owner=owner, now=now)
                lid = await _sync_lead(request, slug, part, node, now)
                if lid:
                    leads[node_id] = lid
        parts = [(node, await maps.detail(slug, node_id, owner=owner)) for node_id, node in members]
        try:
            task = batch_task(kind, repo=repo, parts=parts, map_title=part["title"], note=body.note.strip(), by=body.by)
        except BatchTooLarge as exc:
            raise HTTPException(status_code=413, detail=str(exc)) from exc
        proposals = getattr(request.app.state, "proposals_repo", None)
        decisions = await proposals.decisions() if proposals is not None and leads else {}
        for lid in leads.values():
            if open_or_held(lid, decisions, now) and (row := await _leads(request).get(lid)) is not None:
                held.append(await hold_lead_yes(request, row, by=body.by, reason=body.note))
        only = members[0][1]
        title = (
            f"{_VERB[kind]} {only.get('label') or only['id']}"
            if len(members) == 1
            else f"{_VERB[kind]} {len(members)} parts of the {part['title']} map"
        )[:300]
        if kind == "analysis":
            job["job_id"] = await _start_analysis(request, repo, title, task, body.by, run_with)
        else:
            labels = await _map_issue_labels(request, repo, slug, remove=kind == "remove")
            issue_id = await request.app.state.issues_repo.create(
                title=title, body=task, labels=labels, repo=repo, created_by="map-send"
            )
            job["job_id"] = await _dispatch_issue(request, issue_id, "open", tracker="", by=body.by, run_with=run_with)
    except BaseException as exc:
        for yes in held:
            await yes.withdraw()
        if isinstance(exc, HTTPException):
            job["error"] = str(exc.detail)
        elif isinstance(exc, OrganizationRemoved):  # removed after send_parts looked: the job store refused it
            job["error"] = str(exc)
        else:
            raise
        return job, leads
    for yes in held:
        await yes.started(job["job_id"])
    return job, leads


@router.post("/maps/{slug}/send", status_code=202)
async def send_parts(slug: str, body: SendBody, request: Request, owner: OwnerParam = None) -> dict[str, Any]:
    """Send parts to agents: one job each, or with ``together`` one job per repository and kind.

    A part that cannot go says why and the others still go: a part of a removed organization's repository included,
    refused before its mark, lead or issue is written (#721).
    """
    from embry0.api.v1.organizations import refuse_removed_repository
    from embry0.storage.repositories.jobs import OrganizationRemoved

    # Who sends, before any mark, lead or job is written as them: only the relay's credential names someone else.
    body = body.model_copy(update={"by": named_actor(request, body.by, required=True)})
    target = await _map_owner(request, slug, owner, action=_ACTION_SEND)
    part = await _parts(request, slug, target)
    maps = _maps(request)
    marks = await maps.marks(slug, owner=target)
    mine = {str(m["node_id"]): m["verdict"] for m in marks if m["marked_by"] == body.by}
    checked: dict[str, Any] = {}
    results: list[dict[str, Any]] = []
    groups: dict[tuple[str, str], list[tuple[str, dict[str, Any]]]] = {}
    for node_id in dict.fromkeys(body.node_ids):
        node = part["nodes"].get(node_id)
        can_remove = node is not None and removable(part["repo"], node)
        kind = body.kind or ("remove" if mine.get(node_id) == "bloat" and can_remove else "analysis")
        result: dict[str, Any] = {"node_id": node_id, "kind": kind, "lead_id": None, "job_id": None, "error": None}
        repo = part_repo(part["repo"], node) if node else None
        try:
            if node is None:
                raise HTTPException(status_code=404, detail="no such part on this map")
            if repo is None:
                raise HTTPException(status_code=409, detail="this part lives in no repository, so no agent can take it")
            await enforce_repo_allowlist(request, repo, action=_ACTION_SEND)
            await refuse_removed_repository(request, repo)
            if repo not in checked:
                checked[repo] = await checked_run_with(request, body.run_with, repo)
            run_with = checked[repo]
            if kind == "remove" and not can_remove:
                raise HTTPException(
                    status_code=409,
                    detail="this part is a whole system or repository, not a file in one: removing it is not a code change",
                )
            if kind == "remove" and (holder := await _other_holder(request, slug, part, node)) is not _FREE:
                raise HTTPException(status_code=409, detail=await _held_detail(request, holder))
            if body.together:
                groups.setdefault((repo, kind), []).append((node_id, node))
                continue
            if kind == "remove":
                result["lead_id"], result["job_id"] = await _start_removal(request, slug, part, node, body, run_with)
            else:
                text = part_text(node, await maps.detail(slug, node_id, owner=target), part["title"])
                task = send_task(kind, repo=repo, node=node, text=text, note=body.note.strip(), by=body.by)
                start = (
                    _start_fix(request, repo, node, task, body.by, slug, run_with)
                    if kind == "fix"
                    else _start_analysis(request, repo, str(node.get("label") or node["id"]), task, body.by, run_with)
                )
                result["job_id"] = await start
        except HTTPException as exc:
            result["error"] = str(exc.detail)
        except OrganizationRemoved as exc:
            result["error"] = str(exc)
        if repo is not None and node is not None and not (result["error"] or "").startswith("no such part"):
            await maps.add_send(
                slug=slug,
                owner=target,
                node_id=node_id,
                kind=kind,
                repo=repo,
                sent_by=body.by,
                note=body.note.strip(),
                lead_id=result["lead_id"],
                job_id=result["job_id"],
                error=result["error"],
                now=datetime.now(UTC),
            )
        logger.info(
            "knowledge_map_part_sent",
            slug=slug,
            node_id=node_id,
            kind=kind,
            job_id=result["job_id"],
            error=result["error"],
        )
        results.append(result)
    jobs: list[dict[str, Any]] = []
    for (repo, group_kind), members in groups.items():
        job, leads = await _send_together(request, slug, part, repo, group_kind, members, body, checked[repo])
        jobs.append(job)
        for node_id, _node in members:
            await maps.add_send(
                slug=slug,
                owner=target,
                node_id=node_id,
                kind=group_kind,
                repo=repo,
                sent_by=body.by,
                note=body.note.strip(),
                lead_id=leads.get(node_id),
                job_id=job["job_id"],
                error=job["error"],
                now=datetime.now(UTC),
            )
            results.append(
                {
                    "node_id": node_id,
                    "kind": group_kind,
                    "lead_id": leads.get(node_id),
                    "job_id": job["job_id"],
                    "error": job["error"],
                }
            )
        logger.info(
            "knowledge_map_parts_sent_together",
            slug=slug,
            repo=repo,
            kind=group_kind,
            parts=len(members),
            job_id=job["job_id"],
            error=job["error"],
        )
    sent = sum(1 for r in results if r["job_id"])
    return {"sent": sent, "failed": len(results) - sent, "results": results, "jobs": jobs}


@router.get("/maps/{slug}/work")
async def list_work(slug: str, request: Request, owner: OwnerParam = None) -> dict[str, Any]:
    """Each part's newest send and its job: running, a pull request, merged, failed. A key with a repository
    allowlist reads only the sends to the repositories it covers (``embry0.api.job_allowlist``)."""
    target = await _map_owner(request, slug, owner)
    rows = await _maps(request).work(slug, owner=target, repos=covered_slugs(request))
    base = _base_url(request)
    return {"work": {str(r["node_id"]): _work_view(r, base) for r in rows}}
