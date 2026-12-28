"""Verification runs on the API (spec 2026-12-10, section 11): a repository's readiness, and its cache on the local runner.

``GET /repos/{repo}/-/verification-runs/readiness`` says whether the
repository's runs could run now, and why not, from the settings document's
``verification_runs`` section as the repository reads it
(:mod:`embry0.workflows.verification_runs.readiness`). It starts nothing,
and reads the forge only through the backend's own checks. Any authenticated
principal reads it; a repository the caller's key does not cover answers as
one nobody registered (``embry0.api.repository_reads``), and the verify
credential is shown as every resolution is (``embry0.api.resolution_view``).

``DELETE /repos/{repo}/-/verification-runs/cache`` (admin) removes the
repository's cache volume on the verify daemon (section 8.4): what an earlier
run may have planted there is gone, and the next run fills a new one.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Request

from embry0.api.deps import request_actor, require_admin
from embry0.api.repo_allowlist import enforce_repo_allowlist, key_covers
from embry0.api.resolution_view import scopes_read
from embry0.api.served import ServedRoute
from embry0.audit.helpers import emit_audit
from embry0.settings.sections.verification_runs import VERIFICATION_RUNS
from embry0.workflows.verification_runs.local_runner.docker_api import DockerError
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


@router.delete(
    "/repos/{full_repo:repo}/-/verification-runs/cache",
    status_code=204,
    response_model=None,
    dependencies=[require_admin],
    responses={
        409: {"description": "A run of the repository is using its cache."},
        503: {"description": "This deployment has no verify daemon, or it does not answer."},
    },
)
async def delete_verification_runs_cache(full_repo: str, request: Request) -> None:
    """Remove ``full_repo``'s cache on the verify daemon (dependencies, build caches): its next run starts without."""
    await enforce_repo_allowlist(request, full_repo, action="remove a repository's verification cache")
    state = request.app.state
    if await state.repos_repo.get(full_repo) is None:
        raise HTTPException(status_code=404, detail="repo not registered")
    backend = state.verification_backends.get("local_runner")
    if backend is None:
        raise HTTPException(status_code=503, detail="this embry0 runs no local_runner backend")
    try:
        removed = await backend.drop_cache(full_repo)
    except DockerError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    if not removed:
        raise HTTPException(status_code=409, detail="a verification run of the repository is using its cache")
    await emit_audit(
        getattr(state, "db", None),
        "verification_runs.cache_removed",
        actor=request_actor(request),
        details={"repo": full_repo},
        audit_log_path=getattr(state.config, "audit_log_path", None),
    )
