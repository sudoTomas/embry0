"""Leads API (spec 2026-10-25): what embry0's finders found, a pass by hand, and starting one on an owner's yes.

``GET /leads`` lists the stored leads (open by default), each with what a
person or a game-like view needs: kind, repository, area, severity, effort,
when it was first and last seen. ``GET /leads/status`` says what the last
pass did on each repository, by kind, a finder it skipped with the reason.
``POST /leads/run`` runs one pass of the finders now. Owners answer leads
through the owner proposals routes, which call :func:`start_lead` on a yes.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field

from embry0.api.repo_allowlist import covered_slugs, enforce_repo_allowlist, key_covers
from embry0.api.served import ServedRoute
from embry0.services.leads import LEAD_KINDS, as_utc_iso
from embry0.services.leads.tasks import lead_task
from embry0.services.run_with import RunWith, apply_run_with

router = APIRouter(route_class=ServedRoute)


def _repo(request: Request) -> Any:
    leads = getattr(request.app.state, "leads_repo", None)
    if leads is None:
        raise HTTPException(status_code=503, detail="leads are not initialized")
    return leads


def lead_view(row: dict[str, Any]) -> dict[str, Any]:
    """A stored lead as the API shows it."""
    data = dict(row.get("data") or {})
    return {
        "id": row["id"],
        "kind": row["kind"],
        "repo": row["repo"],
        "area": row.get("area"),
        "title": row["title"],
        "summary": row.get("summary") or "",
        "details": row.get("details") or "",
        "url": row.get("url"),
        "severity": row.get("severity"),
        "effort": row.get("effort"),
        "action": row.get("action") or "",
        "state": row.get("state"),
        "first_seen": as_utc_iso(row.get("first_seen")),
        "last_seen": as_utc_iso(row.get("last_seen")),
        "gone_at": as_utc_iso(row.get("gone_at")),
        "paths": list(data.get("paths") or []),
        "labels": list(data.get("labels") or []),
        "source": {k: v for k, v in data.items() if k not in ("paths", "labels")},
    }


@router.get("/leads")
async def list_leads(
    request: Request,
    repo: str | None = Query(default=None),
    kind: str | None = Query(default=None, description=", ".join(LEAD_KINDS)),
    state: str = Query(default="open", pattern="^(open|gone|expired|all)$"),
    limit: int = Query(default=200, ge=1, le=1000),
) -> dict[str, Any]:
    """The leads the finders stored, most recently seen first, in the repositories the caller's key covers."""
    if kind is not None and kind not in LEAD_KINDS:
        raise HTTPException(status_code=422, detail=f"kind is one of {', '.join(LEAD_KINDS)}")
    if repo:
        await enforce_repo_allowlist(request, repo, action="read a repository's leads")
    rows = await _repo(request).list(
        repo=repo, kind=kind, state=None if state == "all" else state, limit=limit, repos=covered_slugs(request)
    )
    rows = [r for r in rows if key_covers(request, r.get("repo"))]
    return {"leads": [lead_view(r) for r in rows], "count": len(rows)}


@router.get("/leads/status")
async def leads_status(request: Request) -> dict[str, Any]:
    """What the last pass did on each repository the caller's key covers, by kind: what each finder found, stored,
    capped and closed, or why it was skipped (``skipped``), such as a finder enabled on a forge it does not read."""
    loop = getattr(request.app.state, "leads_loop", None)
    if loop is None:
        raise HTTPException(status_code=503, detail="the leads loop is not initialized")
    status = loop.status()
    repos = {repo: entry for repo, entry in status["repos"].items() if key_covers(request, repo)}
    return {"last_pass_at": status["last_pass_at"], "repos": repos}


class RunBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    repo: str | None = Field(default=None, description="one repository; absent reads every repository the loop reads")
    backlog: bool | None = Field(
        default=None, description="run the backlog intake whatever its interval says (true), or not (false)"
    )


@router.post("/leads/run")
async def run_leads(request: Request, body: RunBody | None = None) -> dict[str, Any]:
    """Run one pass of the finders now and say what each found, stored and closed."""
    body = body or RunBody()
    await enforce_repo_allowlist(request, body.repo, action="run the finders")
    loop = getattr(request.app.state, "leads_loop", None)
    if loop is None:
        raise HTTPException(status_code=503, detail="the leads loop is not initialized")
    repos = [body.repo] if body.repo else None
    return {"repos": await loop.tick(repos, backlog=body.backlog)}


# ---- an owner's yes ----


async def _dispatch_issue(
    request: Request, issue_id: str, status: str, *, tracker: str, by: str, run_with: RunWith | None
) -> str:
    from embry0.trackers.dispatch import dispatch_open_issue

    executor = getattr(request.app.state, "issue_executor", None)
    if executor is None:
        raise HTTPException(status_code=503, detail="executor not initialized")
    job_id = await dispatch_open_issue(
        issue_id,
        status,
        request.app.state.issues_repo,
        executor,
        tracker=tracker,
        reason="lead_accepted",
        actor=by,
        run_with=run_with,
    )
    if job_id is None:
        raise HTTPException(status_code=502, detail="the dispatch failed; the issue was returned to open, accept again")
    return job_id


async def _start_ticket(request: Request, row: dict[str, Any], by: str, run_with: RunWith | None) -> str:
    """A backlog ticket runs through its tracker's own path, as if its trigger label had gone on."""
    from embry0.storage.schemas import IssueStatus
    from embry0.trackers.dispatch import create_tracked_issue
    from embry0.trackers.models import TrackerIssue

    data = dict(row.get("data") or {})
    repo, tracker, key = str(row["repo"]), str(data.get("tracker") or ""), str(data.get("key") or "")
    if tracker == "linear":
        from embry0.api.trigger_context import current_linear_sync, linear_trigger_context
        from embry0.api.v1.cases import _linear_refusal

        linear = await current_linear_sync(request)
        if linear is None:
            raise HTTPException(status_code=503, detail="the Linear integration is not configured")
        ctx = await linear_trigger_context(request, actor=by)
        ctx.run_with = run_with
        result = await linear.label_and_dispatch(key, ctx, created_by="lead-accept", expected_repo=repo)
        job_id = str(result.get("job_id") or "")
        if result.get("action") != "dispatched" or not job_id:
            raise _linear_refusal(key, result)
        return job_id
    if tracker not in ("github", "gitlab"):
        raise HTTPException(status_code=409, detail=f"a {tracker or 'trackerless'} ticket cannot be started here")
    fetched = await _forge_issue(request, tracker, repo, key)
    forge = "GitHub" if tracker == "github" else "GitLab"
    if fetched is None:
        raise HTTPException(status_code=502, detail=f"{forge} could not serve {repo}#{key}")
    if fetched["state"] != "open":
        raise HTTPException(status_code=409, detail=f"{repo}#{key} is {fetched['state']} on {forge}")
    issues = request.app.state.issues_repo
    existing = await issues.get_by_tracker_ref(tracker, repo, key)
    if existing is not None:
        issue_id, status = str(existing["id"]), str(existing.get("status") or "")
    else:
        issue_id = await create_tracked_issue(
            issues,
            TrackerIssue(
                tracker=tracker,
                key=key,
                title=fetched["title"] or str(row.get("title") or ""),
                body=fetched["body"],
                url=fetched["url"] or str(row.get("url") or ""),
                labels=fetched["labels"],
                repo=repo,
                state="open",
            ),
            created_by="lead-accept",
        )
        status = str(IssueStatus.OPEN)
    if status != IssueStatus.OPEN:
        raise HTTPException(status_code=409, detail=f"{repo}#{key} has a job already, or is closed in embry0")
    return await _dispatch_issue(request, issue_id, status, tracker=tracker, by=by, run_with=run_with)


async def _forge_issue(request: Request, tracker: str, repo: str, key: str) -> dict[str, Any] | None:
    """The issue ``key`` of ``repo`` on its forge's tracker, read now: title, body, url, labels and ``state``
    (``open`` or what the forge calls it otherwise); None when the forge cannot serve it."""
    from embry0.trackers.models import extract_labels

    if not key.isdigit():
        return None
    if tracker == "gitlab":
        # Read with the organization's own client, as the backlog that found the lead was read: a lead found is one
        # that can be accepted, whatever the deployment's own GitLab credential reaches.
        from embry0.api.v1.organizations import org_own_forge_client

        org = await request.app.state.organizations_repo.get(repo.split("/", 1)[0])
        if org is None or org.status != "active" or org.forge != "gitlab":
            raise HTTPException(status_code=409, detail=f"{repo} has no active GitLab organization to read it with")
        issue = await (await org_own_forge_client(request, org)).get_issue(repo, int(key))
        if issue is None:
            return None
        state = str(issue.get("state") or "opened")
        return {
            "title": str(issue.get("title") or ""),
            "body": str(issue.get("description") or ""),
            "url": str(issue.get("web_url") or ""),
            "labels": extract_labels(issue.get("labels")),
            "state": "open" if state == "opened" else state,
        }
    from embry0.api.v1.cases import _github_issues

    issue = await _github_issues(request).get_issue(repo, int(key))
    if issue is None:
        return None
    return {
        "title": str(issue.get("title") or ""),
        "body": str(issue.get("body") or ""),
        "url": str(issue.get("html_url") or ""),
        "labels": extract_labels(issue.get("labels")),
        "state": str(issue.get("state") or "open"),
    }


async def _start_review(request: Request, row: dict[str, Any], by: str, run_with: RunWith | None) -> str:
    """A follow-up job on the pull request's own branch, started as a tagged comment or a send-back starts one
    (``CommentDispatchService.start_followup``): the pull request is read again now, and a fork's, one whose head is
    the repository's default branch, or one no longer open gets none. The branch the lead stored is not trusted."""
    from embry0.forge_urls import parse_pr_url

    data = dict(row.get("data") or {})
    repo = str(row["repo"])
    pr = parse_pr_url(str(row.get("url") or ""))
    number = pr.number if pr is not None else data.get("number")
    if not isinstance(number, int) or isinstance(number, bool) or number <= 0:
        raise HTTPException(status_code=409, detail="the lead names no pull request; it cannot be followed up")
    dispatch = getattr(request.app.state, "comment_dispatch", None)
    if dispatch is None:
        raise HTTPException(status_code=503, detail="comment dispatch not initialized")
    result = await dispatch.start_followup(
        repo,
        number,
        request=f"from a review lead accepted by {by}:\n\n{lead_task(row)}",
        dispatched_by=by,
        title=f"[review] {repo}#{number}",
        kind="lead",
        asks="the lead",
        pipeline_config=apply_run_with(None, run_with),
        # The review finder reads GitHub's pull requests (leads.loop.FINDER_FORGES).
        forge=pr.forge if pr is not None else "github",
    )
    if not result.get("dispatched"):
        raise HTTPException(
            status_code=409, detail=f"not followed up: {str(result.get('reason') or 'refused').replace('_', ' ')}"
        )
    return str(result["job_id"])


async def start_lead(request: Request, lead_id: str, *, by: str, run_with: RunWith | None) -> str:
    """Start the work an open lead offers and return the job's id; HTTPException as the routes answer.

    The budget gate is asked first, as whoever answered, whatever the kind: a refused start creates nothing and
    records no answer, so the lead stays open to answer again, rather than becoming a failed job behind a yes.
    """
    row = await _repo(request).get(lead_id)
    if row is None or row.get("state") != "open":
        raise HTTPException(status_code=404, detail="no open lead with that id")
    from embry0.api.v1.organizations import refuse_removed_repository

    # #721: before the lead's issue, ticket or follow-up is written, so a refused start leaves the lead as it was.
    await refuse_removed_repository(request, str(row.get("repo") or ""))
    executor = getattr(request.app.state, "issue_executor", None)
    refusal = await executor.dispatch_refusal(actor=by) if executor is not None else None
    if refusal is not None:
        raise HTTPException(status_code=429, detail=refusal.public_message)
    kind = str(row["kind"])
    if kind == "ticket":
        return await _start_ticket(request, row, by, run_with)
    if kind == "review":
        return await _start_review(request, row, by, run_with)
    # ci, flaky, alert, crack, weed: work nobody wrote up becomes an issue in embry0 with the task, then runs as one.
    # #180: labelled leads.labels as the lead's repository reads it, and lead:<kind>, never with a trigger label.
    from embry0.services.own_issues import own_issue_labels, section_for
    from embry0.settings.sections.leads import LEADS

    repo_name = str(row.get("repo") or "")
    wanted = [*(await section_for(request.app.state, LEADS, repo_name)).labels, f"lead:{kind}"]
    if row.get("area"):
        from embry0.services.areas import Area

        wanted.append(f"area:{Area(str(row['area'])).slug}")
    labels = await own_issue_labels(request.app.state, repo_name, wanted)
    issue_id = await request.app.state.issues_repo.create(
        title=str(row["title"])[:300],
        body=lead_task(row),
        labels=labels,
        repo=str(row["repo"]),
        created_by="lead-accept",
    )
    return await _dispatch_issue(request, issue_id, "open", tracker="", by=by, run_with=run_with)
