"""Merge approvals (#319 phase 2): read the asks, and relay a human's decision.

``POST /merge-approvals/{id}/decide`` is what the chat relay calls (through
the ``merge_decide`` MCP tool) when someone in the operator's approval chat
answers "merge it" or "don't", and what the dashboard calls with ``decision``
alone when an admin answers there (spec 3.8). Every check that decides
whether a merge may happen lives in
:class:`embry0.services.merge_approvals.MergeApprovalService`; this module
only translates.

A ``merge``-scope key — the one the relay holds — may call ``decide`` but no
other mutation; that restriction is enforced in ``embry0.api.deps``. The
relay's form in turn is accepted only from that key, the master key or an
admin: it names the person who answered, so anyone else who could send it
would be attributing a decision to a name of their choosing.

Who decided (``decided_by``) is shown as ``GET /audit`` shows actors
(:mod:`embry0.api.actor_visibility`): an admin sees every name, anyone else
their own and ``null`` for anyone else's.

A merge approval is a job's. To a key with a repository allowlist, the list
holds only the approvals of the repositories it covers, narrowed before its
limit, and another repository's approval reads, and is decided, as one that
does not exist (404), the decision's refusal logged and audited
(``embry0.api.job_allowlist``).
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Literal, cast

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, Field

from embry0.api.actor_visibility import Shown, actor_shown, with_actors
from embry0.api.answers import audit_answer, refuse_unless_merge_theirs, request_answerer, request_via
from embry0.api.case_allowlist import without_hidden_cases
from embry0.api.deps import TIER_MERGE, ensure_admin, request_actor
from embry0.api.repo_allowlist import covered_slugs, hide_unless_covered, key_covers, record_refusal
from embry0.api.schemas.person_name import PersonName
from embry0.api.served import ServedRoute
from embry0.audit.helpers import emit_audit
from embry0.services.answer_rule import Answerer, person_answerer
from embry0.services.merge_approvals import DASHBOARD_CHANNEL, DecisionRefused, MergeApprovalService

router = APIRouter(route_class=ServedRoute)

#: Route template a merge-scope key may POST to (see deps.MERGE_SCOPE_MUTATIONS).
DECIDE_PATH = "/merge-approvals/{approval_id}/decide"
#: A person's run again of the ask's head's verification run (spec 2026-12-10, 9.5); not the merge key's.
RUN_AGAIN_PATH = "/merge-approvals/{approval_id}/verification-run"
#: Hold on a merge card (plan decision 4): the person saw it; nothing is decided.
ACKNOWLEDGE_PATH = "/merge-approvals/{approval_id}/acknowledge"


class DecideBody(BaseModel):
    """Two forms on one route. The relay's carries ``decided_by`` and ``chat_id``
    (who answered, in which chat); the dashboard's carries ``decision`` alone,
    and the route names the actor from who authenticated (spec 3.8)."""

    decision: str = Field(min_length=1, max_length=20, description="'approve' or 'reject'")
    decided_by: PersonName | None = Field(
        default=None, min_length=1, max_length=200, description="who answered in the chat (the relay's form)"
    )
    chat_id: str | None = Field(
        default=None, min_length=1, max_length=300, description="the chat the answer came from (the relay's form)"
    )


RELAY_FORM_REFUSED = 'the relay\'s form is for the merge key; decide from the dashboard with {"decision"} instead'


async def _ensure_relay(request: Request) -> None:
    """The relay's form is for the merge-scope key, the master key or an admin.

    The merge key is read off the principal the router's auth resolved for
    this request; every other caller gets the admin gate's answer, with a
    detail that points at the dashboard's form instead. Under AUTH_DEV_MODE
    the admin gate admits, as every gate does.
    """
    principal = getattr(request.state, "principal", None)
    if principal is not None and principal.tier == TIER_MERGE:
        return
    try:
        await ensure_admin(request)
    except HTTPException as refused:
        if refused.status_code != 403:
            raise
        raise HTTPException(status_code=403, detail=RELAY_FORM_REFUSED) from None


def _service(request: Request) -> MergeApprovalService:
    # Duck-typed on purpose: an isinstance gate here 503s on any stand-in,
    # which is how the watcher-stacks route failed its own tests (#391).
    service = getattr(request.app.state, "merge_approvals", None)
    if service is None:
        raise HTTPException(status_code=503, detail="merge approvals are not available on this deployment")
    return cast("MergeApprovalService", service)


def _serialize(row: dict[str, Any], shown: Shown) -> dict[str, Any]:
    out = {k: (v.isoformat() if hasattr(v, "isoformat") else v) for k, v in row.items()}
    return with_actors(out, shown, "decided_by", "acknowledged_by")


@router.get("/merge-approvals")
async def list_merge_approvals(
    request: Request,
    status: str | None = Query(
        default=None, pattern="^(pending|approved|rejected|merged|failed|stale|closed|expired)$"
    ),
    limit: int = Query(default=50, ge=1, le=200),
) -> dict[str, Any]:
    service = _service(request)
    rows = await service.list_recent(status=status, limit=limit, repos=covered_slugs(request))
    # An approval names no case the key does not read (embry0.api.case_allowlist).
    await without_hidden_cases(request, rows)
    shown = await actor_shown(request)
    return {"items": [_serialize(r, shown) for r in rows], "mode": service.mode}


@router.get("/merge-approvals/{approval_id}")
async def get_merge_approval(approval_id: str, request: Request) -> dict[str, Any]:
    row = await _service(request).get(approval_id)
    missing = HTTPException(status_code=404, detail=f"no merge approval {approval_id!r}")
    if row is None:
        raise missing
    await hide_unless_covered(request, row.get("repo"), missing)
    await without_hidden_cases(request, [row])
    return _serialize(row, await actor_shown(request))


@router.post(DECIDE_PATH)
async def decide_merge_approval(approval_id: str, body: DecideBody, request: Request) -> dict[str, Any]:
    service = _service(request)
    if (body.decided_by is None) != (body.chat_id is None):
        raise HTTPException(
            status_code=422,
            detail="decided_by and chat_id come together: both for the relay's form, neither for the dashboard's",
        )
    via: Literal["chat", "dashboard"]
    decided_by: str
    chat_id: str
    if body.decided_by is None or body.chat_id is None:
        # The dashboard's form: who authenticated, judged by the merge rule (the repository's named approvers when
        # it names any, else an owner; the person it was handed to; an admin), with no chat in the loop.
        answerer = await request_answerer(request)
        via, decided_by, chat_id = "dashboard", answerer.actor, DASHBOARD_CHANNEL
    else:
        # The relay's form: the relay's key, or an admin standing in for it, for the person it verified, who is
        # judged by the same rule.
        await _ensure_relay(request)
        answerer = await person_answerer(request.app.state, body.decided_by)
        via, decided_by, chat_id = "chat", body.decided_by, body.chat_id
    row = await service.get(approval_id)
    if row is not None and key_covers(request, row.get("repo")):
        # An unknown ask, or another repository's for a key that does not cover it, is left to decide()'s 404.
        await refuse_unless_merge_theirs(request, answerer, row)

    async def hidden(row: Mapping[str, Any]) -> bool:
        """Another repository's ask answers as one that does not exist, where decide() answers an unknown id;
        the refusal is logged and audited."""
        if key_covers(request, row.get("repo")):
            return False
        await record_refusal(request, str(row.get("repo") or "(no repository)"), "decide a merge")
        return True

    try:
        result = await service.decide(
            approval_id,
            decision=body.decision,
            decided_by=decided_by,
            chat_id=chat_id,
            via=via,
            hidden=hidden if covered_slugs(request) is not None else None,
        )
    except DecisionRefused as refused:
        raise HTTPException(status_code=refused.status_code, detail=refused.detail) from None
    if result.get("decided_by") != decided_by:
        # Already decided by someone else: their name, as the reads show it.
        result = with_actors(result, await actor_shown(request), "decided_by")

    config = request.app.state.config
    await emit_audit(
        getattr(request.app.state, "db", None),
        "merge.decided",
        # Relay's form: the caller is the relay (its merge-scope key), the person
        # is decided_by. Dashboard's form: both are who authenticated.
        actor=request_actor(request),
        details={
            "approval_id": approval_id,
            "decision": body.decision,
            "decided_by": decided_by,
            "via": via,
            "outcome": result["outcome"],
            "status": result["status"],
            "dry_run": result["dry_run"],
            "pr_url": result["pr_url"],
            "head_sha": result["head_sha"],
        },
        audit_log_path=getattr(config, "audit_log_path", None),
    )
    decided = await service.get(approval_id)
    if decided is not None and decided.get("job_id"):
        from embry0.services.handoffs import settle

        await settle(
            request.app.state,
            f"done:{decided['job_id']}",
            "merge" if body.decision == "approve" else "reject",
            decided_by,
        )
    return result


@router.post(ACKNOWLEDGE_PATH)
async def acknowledge_merge_approval(approval_id: str, request: Request) -> dict[str, Any]:
    """Say that the caller saw a pending merge approval: recorded, audited, and its next reminder spared. It decides
    nothing. For whoever may decide the merge (the merge rule)."""
    return await acknowledge_merge_as(approval_id, request, await request_answerer(request), via=request_via(request))


async def acknowledge_merge_as(
    approval_id: str, request: Request, answerer: Answerer, *, via: str, card_id: str | None = None
) -> dict[str, Any]:
    """The one path a merge approval is acknowledged by (Hold, plan decision 4), as ``answerer``, under the merge
    rule. Records who saw it and when, spares the next reminder of each live ask about its decision, and writes
    ``merge.acknowledged`` with ``via`` and ``card_id``. 404 for an unknown ask or one the key does not cover, 409
    for one no longer pending."""
    service = _service(request)
    row = await service.get(approval_id)
    if row is not None and key_covers(request, row.get("repo")):
        await refuse_unless_merge_theirs(request, answerer, row)

    async def hidden(found: Mapping[str, Any]) -> bool:
        if key_covers(request, found.get("repo")):
            return False
        await record_refusal(request, str(found.get("repo") or "(no repository)"), "acknowledge a merge")
        return True

    try:
        acknowledged = await service.acknowledge(
            approval_id, by=answerer.actor, hidden=hidden if covered_slugs(request) is not None else None
        )
    except DecisionRefused as refused:
        raise HTTPException(status_code=refused.status_code, detail=refused.detail) from None
    asks = getattr(request.app.state, "asks_repo", None)
    spared = 0
    if asks is not None and acknowledged.get("job_id"):
        spared = await asks.spare_reminder(f"done:{acknowledged['job_id']}")
    await audit_answer(
        request,
        "merge.acknowledged",
        answerer,
        via=via,
        card_id=card_id,
        approval_id=approval_id,
        reminders_spared=spared,
    )
    return _serialize(acknowledged, await actor_shown(request))


@router.post(RUN_AGAIN_PATH)
async def run_merge_approval_verification_again(approval_id: str, request: Request) -> dict[str, Any]:
    """Run the ask's head's verification run again (spec 2026-12-10, 9.5): the way out of an ask a run blocks. For
    whoever may decide the merge (the merge rule: its repository's named approvers when it names any, else an
    owner; the person it was handed to; an admin). The run goes back through the gate: an approve needs it passed.
    409 when the ask is decided, its pull request is not open or its head moved, or its head cannot be run now; 503
    while GitHub cannot say the pull request's head; another repository's ask answers 404 to a key that does not
    cover it."""
    service = _service(request)
    row = await service.get(approval_id)
    if row is not None and key_covers(request, row.get("repo")):
        await refuse_unless_merge_theirs(request, await request_answerer(request), row)

    async def hidden(row: Mapping[str, Any]) -> bool:
        if key_covers(request, row.get("repo")):
            return False
        await record_refusal(request, str(row.get("repo") or "(no repository)"), "run a merge's verification again")
        return True

    try:
        result = await service.run_verification_again(
            approval_id, hidden=hidden if covered_slugs(request) is not None else None
        )
    except DecisionRefused as refused:
        raise HTTPException(status_code=refused.status_code, detail=refused.detail) from None
    config = request.app.state.config
    await emit_audit(
        getattr(request.app.state, "db", None),
        "merge.verification_run_again",
        actor=request_actor(request),
        details={
            "approval_id": approval_id,
            "run_id": result["run_id"],
            "head_sha": result["head_sha"],
            # The gate's record (spec 9.5): a run under a section other than the job's copy, after what ended.
            "section_changed": result.get("section_changed"),
            "previous_run_id": result.get("previous_run_id"),
            "previous_status": result.get("previous_status"),
        },
        audit_log_path=getattr(config, "audit_log_path", None),
    )
    return result
