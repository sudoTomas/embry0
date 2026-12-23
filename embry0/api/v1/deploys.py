"""First-class Deploy Event API endpoints (#898).

- ``POST /api/v1/deploys`` records a deploy event (CI/CD script or operator),
  immediately anchors any awaiting ``healing_cases``, and schedules automated
  post-deploy signature verification for ``production`` deploys.
- ``GET /api/v1/repos/{full_repo:repo}/-/deploys`` lists recent deploys and
  their verification status for a repository.
"""

from __future__ import annotations

import re
from datetime import datetime
from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field, field_validator

from embry0.api.actor_visibility import actor_shown
from embry0.api.deps import request_actor
from embry0.api.repo_allowlist import enforce_repo_allowlist, key_covers
from embry0.api.schemas.repo_path import validate_repo_path
from embry0.api.served import ServedRoute
from embry0.audit.helpers import emit_audit
from embry0.services.deploy_events import DeployEventService
from embry0.storage.repositories.deploy_events import DeployEventsRepository

router = APIRouter(route_class=ServedRoute)

_SHA_RE = re.compile(r"^[0-9a-fA-F]{7,40}$")


class DeployRecordBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    repo: str
    sha: str = Field(min_length=7, max_length=40)
    environment: str = Field(default="production", min_length=1, max_length=64)
    services: list[str] = Field(default_factory=list, max_length=50)
    external_id: str | None = Field(default=None, max_length=200)
    deployed_at: datetime | None = None

    @field_validator("repo")
    @classmethod
    def _valid_repo(cls, v: str) -> str:
        return validate_repo_path(v)

    @field_validator("sha")
    @classmethod
    def _valid_sha(cls, v: str) -> str:
        cleaned = v.strip().lower()
        if _SHA_RE.fullmatch(cleaned) is None:
            raise ValueError("sha must be 7-40 hexadecimal characters")
        return cleaned


def _service(request: Request) -> DeployEventService:
    svc = getattr(request.app.state, "deploy_events_service", None)
    if svc is not None:
        return svc  # type: ignore[no-any-return]
    repo = getattr(request.app.state, "deploy_events_repo", None)
    if repo is not None:
        return DeployEventService(repo)
    db = getattr(request.app.state, "db", None)
    if db is None:
        raise HTTPException(status_code=503, detail="deploy_events_repo is not initialized")
    return DeployEventService(DeployEventsRepository(db))


def _repo_store(request: Request) -> Any:
    repo = getattr(request.app.state, "deploy_events_repo", None)
    if repo is not None:
        return repo
    db = getattr(request.app.state, "db", None)
    if db is None:
        raise HTTPException(status_code=503, detail="deploy_events_repo is not initialized")
    return DeployEventsRepository(db)


async def _registered(request: Request, full_repo: str, *, reads: bool = True) -> str:
    registry = getattr(request.app.state, "repos_repo", None)
    registered = await registry.registered_as(full_repo) if registry is not None and reads else None
    if registered is None:
        raise HTTPException(status_code=404, detail=f"{full_repo} is not a registered repository")
    return str(registered)


def _iso(value: Any) -> str | None:
    return value.isoformat() if value is not None else None


def _serialize(row: dict[str, Any], shown: Any) -> dict[str, Any]:
    out: dict[str, Any] = {
        "id": row["id"],
        "repo": row["repo"],
        "environment": row["environment"],
        "sha": row["sha"],
        "services": list(row.get("services") or ()),
        "source": row["source"],
        "external_id": row.get("external_id"),
        "deployed_at": _iso(row.get("deployed_at")),
        "deployed_by": shown(row.get("deployed_by")),
        "verification_status": row["verification_status"],
        "verification_summary": row.get("verification_summary"),
        "created_at": _iso(row.get("created_at")),
    }
    if "created" in row:
        out["created"] = bool(row["created"])
    if "anchored_cases" in row:
        out["anchored_cases"] = int(row["anchored_cases"])
    return out


@router.post("/deploys", status_code=201)
async def record_deploy(body: DeployRecordBody, request: Request) -> dict[str, Any]:
    """Record a deploy event for ``body.repo`` and immediately anchor awaiting healing cases."""
    await enforce_repo_allowlist(request, body.repo, action="record a deploy event")
    repo = await _registered(request, body.repo)
    actor = request_actor(request)
    row = await _service(request).record(
        repo=repo,
        sha=body.sha,
        environment=body.environment,
        services=body.services,
        source="api_marker",
        external_id=body.external_id,
        deployed_at=body.deployed_at,
        deployed_by=actor,
    )
    config = getattr(request.app.state, "config", None)
    await emit_audit(
        getattr(request.app.state, "db", None),
        "deploy.recorded",
        actor=actor,
        details={
            "repo": repo,
            "deploy_id": row["id"],
            "environment": row["environment"],
            "sha": row["sha"],
            "source": row["source"],
        },
        audit_log_path=getattr(config, "audit_log_path", None),
    )
    shown = await actor_shown(request)
    return _serialize(row, shown)


@router.get("/repos/{full_repo:repo}/-/deploys")
async def list_repo_deploys(
    full_repo: str,
    request: Request,
    environment: str | None = Query(default=None, max_length=64),
    limit: int = Query(default=50, ge=1, le=200),
) -> dict[str, Any]:
    """List recent deploy events and post-deploy verification outcomes for ``full_repo``."""
    repo = await _registered(request, full_repo, reads=key_covers(request, full_repo))
    rows = await _repo_store(request).list_for_repo(repo, environment=environment, limit=limit)
    shown = await actor_shown(request)
    return {"repo": repo, "deploys": [_serialize(r, shown) for r in rows]}
