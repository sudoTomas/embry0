"""Unified prioritized human-attention inbox (#896).

Consolidates the three tiers of actionable work waiting on a human:
- Tier 0 (``unblock_now``): active ``awaiting_input`` jobs and non-account-wait
  ``paused`` jobs that need an answer or resume decision to keep moving.
- Tier 1 (``ready_to_ship``): finished jobs waiting for merge approval or
  final review (``stage == "done"`` decisions).
- Tier 2 (``offered_work``): non-held proposals waiting for a human to start
  or dismiss (``stage == "offered"`` decisions).

Every item is repo-allowlist filtered (including crossing ``issue_id`` and
``issue_inputs``) and carries ``can_answer`` computed under
:mod:`embry0.services.answer_rule`.
"""

from __future__ import annotations

import asyncio
from datetime import datetime
from typing import Any, Literal

import structlog
from fastapi import Request

from embry0.api.answers import request_answerer
from embry0.api.issue_allowlist import without_hidden_issues
from embry0.api.repo_allowlist import covered_slugs, key_covers
from embry0.services.answer_rule import Answerer, job_refusal
from embry0.services.world import quest_title
from embry0.storage.repositories.jobs import job_repository

logger = structlog.get_logger(__name__)

#: Maximum blocked jobs scanned per status when building the Tier 0 inbox slice.
_BLOCKED_SCAN_LIMIT = 200


def _iso(value: Any) -> str | None:
    return value.isoformat() if isinstance(value, datetime) else (str(value) if value is not None else None)


async def _tier0_blocked_jobs(
    request: Request,
    viewer: Answerer,
    *,
    repo: str | None,
    for_me: bool,
) -> list[dict[str, Any]]:
    state = request.app.state
    jobs_repo = getattr(state, "jobs_repo", None)
    if jobs_repo is None:
        return []
    inputs_repo = getattr(state, "inputs_repo", None)
    allowed_repos = covered_slugs(request)

    awaiting_rows, paused_rows = await asyncio.gather(
        jobs_repo.list_all(
            status="awaiting_input",
            repo=repo,
            repos=allowed_repos,
            for_display=True,
            limit=_BLOCKED_SCAN_LIMIT,
            offset=0,
        ),
        jobs_repo.list_all(
            status="paused",
            repo=repo,
            repos=allowed_repos,
            for_display=True,
            limit=_BLOCKED_SCAN_LIMIT,
            offset=0,
        ),
    )
    candidates: list[dict[str, Any]] = [
        *[dict(r) for r in awaiting_rows[0]],
        # Account-wait pauses resume automatically when quota resets; they do not need human action.
        *[dict(r) for r in paused_rows[0] if r.get("account_wait") is None],
    ]

    filtered: list[dict[str, Any]] = []
    repo_lower = repo.lower() if repo else None
    for job in candidates:
        job_repo = job_repository(job)
        if not key_covers(request, job_repo):
            continue
        if repo_lower and str(job_repo or "").lower() != repo_lower:
            continue
        filtered.append(job)

    # Null out any crossing issue_id belonging to an uncovered repository (#896).
    if filtered:
        await without_hidden_issues(request, filtered)

    async def _build_one(job: dict[str, Any]) -> dict[str, Any] | None:
        job_id = str(job["job_id"])
        if viewer.disabled:
            can_answer = False
        elif viewer.admin:
            can_answer = True
        else:
            try:
                can_answer = (await job_refusal(state, viewer, job)) is None
            except Exception:
                logger.warning("inbox_tier0_answer_rule_failed", job_id=job_id, exc_info=True)
                can_answer = False
        if for_me and not can_answer:
            return None

        pending_questions: list[dict[str, Any]] = []
        if job.get("status") == "awaiting_input" and inputs_repo is not None:
            try:
                raw_inputs = await inputs_repo.list_by_job(job_id, repos=allowed_repos)
                pending_questions = [
                    {
                        "id": str(inp.get("id") or ""),
                        "question": str(inp.get("question") or ""),
                        "importance": str(inp.get("importance") or "blocking"),
                    }
                    for inp in raw_inputs
                    if inp.get("status") == "pending" and inp.get("importance", "blocking") == "blocking"
                ]
            except Exception:
                logger.warning("inbox_tier0_inputs_unread", job_id=job_id, exc_info=True)

        title = quest_title(job.get("task")) or f"Job {job_id}"
        summary = (
            pending_questions[0]["question"]
            if pending_questions
            else ("Waiting for human input" if job.get("status") == "awaiting_input" else "Job paused — needs decision")
        )
        return {
            "id": f"job:{job_id}",
            "tier": 0,
            "bucket": "unblock_now",
            "kind": str(job.get("status") or "paused"),
            "job_id": job_id,
            "issue_id": job.get("issue_id"),
            "decision_id": None,
            "approval_id": None,
            "repo": job_repository(job),
            "title": title,
            "summary": summary,
            "pr_url": job.get("pr_url"),
            "assigned_to": None,
            "can_answer": can_answer,
            "url": f"/jobs/{job_id}",
            "pending_questions": pending_questions,
            "created_at": _iso(job.get("created_at")),
            "updated_at": _iso(job.get("updated_at")),
        }

    built = await asyncio.gather(*(_build_one(j) for j in filtered))
    items = [item for item in built if item is not None]
    items.sort(key=lambda it: it.get("updated_at") or it.get("created_at") or "", reverse=True)
    return items


def _decision_to_inbox_item(decision: dict[str, Any], *, tier: int, bucket: str) -> dict[str, Any]:
    decision_id = str(decision.get("id") or "")
    raw_links = decision.get("links")
    links: dict[str, Any] = raw_links if isinstance(raw_links, dict) else {}
    job_id = links.get("job") or (decision_id.removeprefix("done:") if decision.get("stage") == "done" else None)
    approval_id = decision.get("approval_id") or links.get("merge_approval")
    pr_url = decision.get("pr_url") or links.get("pr")
    if tier == 1:
        kind = "merge_approval" if approval_id else "review_done"
        url = f"/jobs/{job_id}" if job_id else "/decisions"
    else:
        kind = "proposal"
        url = "/decisions"
    return {
        "id": decision_id,
        "tier": tier,
        "bucket": bucket,
        "kind": kind,
        "job_id": job_id,
        "issue_id": None,
        "decision_id": decision_id,
        "approval_id": approval_id,
        "repo": decision.get("repo"),
        "title": decision.get("title") or decision_id,
        "summary": decision.get("why") or decision.get("summary") or "",
        "pr_url": pr_url,
        "assigned_to": decision.get("assigned_to"),
        "can_answer": bool(decision.get("can_answer", False)),
        "url": url,
        "pending_questions": [],
        "created_at": decision.get("created_at") or decision.get("at"),
        "updated_at": decision.get("at") or decision.get("created_at"),
    }


async def collect_inbox(
    request: Request,
    *,
    for_: Literal["me", "all"] = "all",
    repo: str | None = None,
    limit: int = 100,
) -> dict[str, Any]:
    """Build the unified tiered attention inbox and exact bucket counts."""
    from embry0.api.v1 import decisions as decisions_api

    viewer = await request_answerer(request)
    for_me = for_ == "me"

    tier0, raw_done, raw_offers = await asyncio.gather(
        _tier0_blocked_jobs(request, viewer, repo=repo, for_me=for_me),
        decisions_api.waiting(
            request,
            stage="done",
            repo=repo,
            include_held=True,
            report_chars=0,
            include_pr_stats=False,
        ),
        decisions_api.waiting(
            request,
            stage="offered",
            repo=repo,
            include_held=False,
            report_chars=0,
            include_pr_stats=False,
        ),
    )

    if for_me:
        raw_done, raw_offers = await asyncio.gather(
            decisions_api.mine(request, raw_done),
            decisions_api.mine(request, raw_offers),
        )

    done_with_perm, offers_with_perm = await asyncio.gather(
        decisions_api.with_can_answer(request, raw_done, viewer=viewer),
        decisions_api.with_can_answer(request, raw_offers, viewer=viewer),
    )

    tier1 = [_decision_to_inbox_item(d, tier=1, bucket="ready_to_ship") for d in done_with_perm]
    tier2 = [_decision_to_inbox_item(d, tier=2, bucket="offered_work") for d in offers_with_perm]

    counts = {
        "unblock_now": len(tier0),
        "ready_to_ship": len(tier1),
        "offered_work": len(tier2),
        "total": len(tier0) + len(tier1) + len(tier2),
    }
    items = [*tier0, *tier1, *tier2][:limit]
    return {"items": items, "counts": counts}
