"""Unified prioritized human-attention inbox API (#896)."""

from __future__ import annotations

from typing import Any, Literal

from fastapi import APIRouter, Query, Request

from embry0.services.inbox import collect_inbox

router = APIRouter()


@router.get("/inbox")
async def get_inbox(
    request: Request,
    for_: Literal["me", "all"] = Query(
        default="all", alias="for", description="me: only items awaiting this viewer; all: every covered item"
    ),
    repo: str | None = Query(default=None, description="owner/name: only this repository's items"),
    limit: int = Query(default=100, ge=1, le=500),
) -> dict[str, Any]:
    """Tiered human attention inbox: Tier 0 unblock now, Tier 1 ready to ship, Tier 2 offered work."""
    return await collect_inbox(request, for_=for_, repo=repo, limit=limit)


@router.get("/inbox/counts")
async def get_inbox_counts(
    request: Request,
    for_: Literal["me", "all"] = Query(default="all", alias="for"),
    repo: str | None = Query(default=None),
) -> dict[str, int]:
    """Exact bucket counts for the unified attention inbox badge."""
    data = await collect_inbox(request, for_=for_, repo=repo, limit=1)
    return dict(data["counts"])
