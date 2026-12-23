"""Repository Decision Memory endpoints (#897).

``GET /repos/{full_repo:repo}/-/memories`` reads the stored engineering rules
distilled from human feedback or added by operators for a repository;
``POST``, ``PATCH``, and ``DELETE`` manage them with full repository allowlist
checks and audit logging.

A read by a key whose allowlist does not cover the repository answers 404
byte-for-byte as an unregistered repository (:mod:`embry0.api.repository_reads`).
``created_by`` is rendered through :func:`embry0.api.actor_visibility.actor_shown`.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field

from embry0.api.actor_visibility import actor_shown
from embry0.api.deps import request_actor
from embry0.api.repo_allowlist import enforce_repo_allowlist, key_covers
from embry0.audit.actions import AuditAction
from embry0.audit.helpers import emit_audit
from embry0.services.decision_memory import (
    MAX_AREA_CHARS,
    MAX_RULE_CHARS,
    MemoryScope,
    MemoryStatus,
    normalize_rule_text,
)
from embry0.storage.repositories.decision_memories import DecisionMemoriesRepository

router = APIRouter()

CHANGE_MEMORIES = "change a repository's decision memories"


class MemoryCreateBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    rule: str = Field(min_length=1, max_length=MAX_RULE_CHARS)
    scope: MemoryScope = "all"
    area: str | None = Field(default=None, max_length=MAX_AREA_CHARS)


class MemoryPatchBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    rule: str | None = Field(default=None, min_length=1, max_length=MAX_RULE_CHARS)
    scope: MemoryScope | None = None
    area: str | None = Field(default=None, max_length=MAX_AREA_CHARS)
    status: MemoryStatus | None = None


def _store(request: Request) -> Any:
    repo = getattr(request.app.state, "decision_memories_repo", None)
    if repo is not None:
        return repo
    db = getattr(request.app.state, "db", None)
    if db is None:
        raise HTTPException(status_code=503, detail="decision_memories_repo is not initialized")
    return DecisionMemoriesRepository(db)


async def _registered(request: Request, full_repo: str, *, reads: bool = True) -> str:
    registry = getattr(request.app.state, "repos_repo", None)
    registered = await registry.registered_as(full_repo) if registry is not None and reads else None
    if registered is None:
        raise HTTPException(status_code=404, detail=f"{full_repo} is not a registered repository")
    return str(registered)


async def _audit(request: Request, action: AuditAction, details: dict[str, Any]) -> None:
    config = getattr(request.app.state, "config", None)
    await emit_audit(
        getattr(request.app.state, "db", None),
        action,
        actor=request_actor(request),
        details=details,
        audit_log_path=getattr(config, "audit_log_path", None),
    )


def _iso(value: Any) -> str | None:
    return value.isoformat() if value is not None else None


def _serialize(row: dict[str, Any], shown: Any) -> dict[str, Any]:
    return {
        "id": row["id"],
        "repo": row["repo"],
        "area": row["area"],
        "scope": row["scope"],
        "rule": row["rule"],
        "source_kind": row["source_kind"],
        "source_id": row["source_id"],
        "created_by": shown(row.get("created_by")),
        "confirmed_count": row["confirmed_count"],
        "status": row["status"],
        "created_at": _iso(row.get("created_at")),
        "updated_at": _iso(row.get("updated_at")),
        "last_applied_at": _iso(row.get("last_applied_at")),
    }


@router.get("/repos/{full_repo:repo}/-/memories")
async def list_memories(
    full_repo: str,
    request: Request,
    include_inactive: bool = Query(default=False),
    scope: MemoryScope | None = Query(default=None),
) -> dict[str, Any]:
    """List decision memory rules for ``full_repo``."""
    repo = await _registered(request, full_repo, reads=key_covers(request, full_repo))
    rows = await _store(request).list_for_repo(
        repo,
        status=None if include_inactive else "active",
        scope=scope,
    )
    shown = await actor_shown(request)
    return {"repo": repo, "memories": [_serialize(r, shown) for r in rows]}


@router.post("/repos/{full_repo:repo}/-/memories", status_code=201)
async def create_memory(full_repo: str, body: MemoryCreateBody, request: Request) -> dict[str, Any]:
    """Add an operator-authored decision memory rule for ``full_repo``."""
    await enforce_repo_allowlist(request, full_repo, action=CHANGE_MEMORIES)
    repo = await _registered(request, full_repo)
    cleaned = normalize_rule_text(body.rule)
    if not cleaned:
        raise HTTPException(status_code=422, detail="rule must contain non-whitespace text")
    actor = request_actor(request)
    row = await _store(request).create(
        repo=repo,
        rule=cleaned,
        scope=body.scope,
        area=body.area,
        source_kind="operator",
        source_id="",
        created_by=actor,
    )
    await _audit(
        request,
        "repo.decision_memory.created",
        {"repo": repo, "memory_id": row["id"], "agent_scope": row["scope"], "area": row["area"]},
    )
    shown = await actor_shown(request)
    return _serialize(row, shown)


@router.patch("/repos/{full_repo:repo}/-/memories/{memory_id}")
async def patch_memory(
    full_repo: str,
    memory_id: str,
    body: MemoryPatchBody,
    request: Request,
) -> dict[str, Any]:
    """Edit, dismiss, or reactivate one decision memory rule."""
    await enforce_repo_allowlist(request, full_repo, action=CHANGE_MEMORIES)
    repo = await _registered(request, full_repo)
    fields = body.model_fields_set
    kwargs: dict[str, Any] = {}
    if "rule" in fields:
        if body.rule is None or not normalize_rule_text(body.rule):
            raise HTTPException(status_code=422, detail="rule must contain non-whitespace text")
        kwargs["rule"] = body.rule
    if "scope" in fields:
        if body.scope is None:
            raise HTTPException(status_code=422, detail="scope must not be null")
        kwargs["scope"] = body.scope
    if "area" in fields:
        kwargs["area"] = body.area
    if "status" in fields:
        if body.status is None:
            raise HTTPException(status_code=422, detail="status must not be null")
        kwargs["status"] = body.status

    row = await _store(request).update(memory_id, repo=repo, **kwargs)
    if row is None:
        raise HTTPException(status_code=404, detail="decision memory not found")
    if kwargs:
        await _audit(
            request,
            "repo.decision_memory.updated",
            {"repo": repo, "memory_id": memory_id, "fields": sorted(kwargs)},
        )
    shown = await actor_shown(request)
    return _serialize(row, shown)


@router.delete("/repos/{full_repo:repo}/-/memories/{memory_id}", status_code=204, response_model=None)
async def delete_memory(full_repo: str, memory_id: str, request: Request) -> None:
    """Permanently delete a decision memory rule."""
    await enforce_repo_allowlist(request, full_repo, action=CHANGE_MEMORIES)
    repo = await _registered(request, full_repo)
    deleted = await _store(request).delete(memory_id, repo=repo)
    if not deleted:
        raise HTTPException(status_code=404, detail="decision memory not found")
    await _audit(
        request,
        "repo.decision_memory.deleted",
        {"repo": repo, "memory_id": memory_id},
    )
