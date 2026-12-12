"""Verification runs on the API (spec 2026-12-10, section 11): a repository's readiness.

``GET /repos/{repo}/-/verification-runs/readiness`` says whether the
repository's runs could run now, and why not, from the settings document's
``verification_runs`` section as the repository reads it
(:mod:`embry0.workflows.verification_runs.readiness`). It starts nothing,
and reads the forge only through the backend's own checks. Any authenticated
principal reads it; a repository the caller's key does not cover answers as
one nobody registered (``embry0.api.repository_reads``), and the verify
credential is shown as every resolution is (``embry0.api.resolution_view``).
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Request

from embry0.api.repo_allowlist import key_covers
from embry0.api.resolution_view import scopes_read
from embry0.api.served import ServedRoute
from embry0.settings.sections.verification_runs import VERIFICATION_RUNS
from embry0.workflows.verification_runs.readiness import readiness

router = APIRouter(route_class=ServedRoute)


@router.get("/repos/{full_repo:repo}/-/verification-runs/readiness")
async def get_verification_runs_readiness(full_repo: str, request: Request) -> dict[str, Any]:
    """Whether ``full_repo``'s verification runs are on, and each check of whether they could run now."""
    state = request.app.state
    registered = await state.repos_repo.get(full_repo) if key_covers(request, full_repo) else None
    if registered is None:
        raise HTTPException(status_code=404, detail="repo not registered")
    store = getattr(state, "settings", None)
    if store is None:
        raise HTTPException(status_code=503, detail="settings storage not initialized")
    settings = (await store.snapshot()).get(VERIFICATION_RUNS, repo=full_repo)
    found = await readiness(
        full_repo,
        str(registered["forge"]),
        settings,
        resolver=state.credential_resolver,
        backends=state.verification_backends,
        read=await scopes_read(request, full_repo),
        # Section 11: the latest commit status post, kept on the runs' rows.
        runs=getattr(getattr(state, "verification_runs", None), "repo", None),
    )
    return found.as_dict()
