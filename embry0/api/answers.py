"""The answer rule (:mod:`embry0.services.answer_rule`) at a route: who authenticated, as an answerer, the
refusal a route answers, and the audit row each answer writes."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from fastapi import HTTPException, Request

from embry0.audit.actions import AuditAction
from embry0.audit.helpers import emit_audit
from embry0.services.answer_rule import Answerer, answerer_of, job_refusal, merge_refusal


async def request_answerer(request: Request) -> Answerer:
    """Who authenticated ``request``, as the rule sees them.

    A signed-in user is their person (and an admin by their tier). A key bound to a user acts as that user's
    person. The master key and an admin-scope key are an admin. A key with no user, of any other scope, is nobody:
    it answers nothing. A request with no identity at all (only ``AUTH_DEV_MODE`` lets one in) is an admin, as
    authentication is off.
    """
    from embry0.api.deps import request_actor

    state = request.app.state
    actor = request_actor(request)
    users = getattr(state, "users_repo", None)
    session = getattr(request.state, "session", None)
    if session is not None and getattr(session, "email", None):
        user = await users.get_by_email(session.email) if users is not None else None
        return await answerer_of(
            state, actor=actor, email=session.email, account=user, admin=getattr(session, "tier", "") == "admin"
        )
    principal = getattr(request.state, "principal", None)
    if principal is None:
        return Answerer(actor=actor, admin=True, known=True)
    if principal.kind == "master":
        return Answerer(actor=actor, admin=True, known=True)
    if principal.kind == "key" and principal.email:
        user = await users.get_by_email(principal.email) if users is not None else None
        return await answerer_of(
            state, actor=actor, email=principal.email, account=user, admin=principal.tier == "admin"
        )
    return Answerer(actor=actor, admin=getattr(principal, "tier", "") == "admin", known=False)


def request_via(request: Request) -> str:
    """How an answer from ``request`` came: ``dashboard`` for a signed-in user, ``api`` for a key."""
    return "dashboard" if getattr(request.state, "session", None) is not None else "api"


async def refuse_unless_theirs(request: Request, answerer: Answerer, job: Mapping[str, Any]) -> None:
    """403 with the reason, unless ``answerer`` may answer ``job``'s question or pause."""
    refusal = await job_refusal(request.app.state, answerer, job)
    if refusal is not None:
        raise HTTPException(status_code=403, detail=refusal)


async def refuse_unless_merge_theirs(request: Request, answerer: Answerer, approval: Mapping[str, Any]) -> None:
    """403 with the reason, unless ``answerer`` may decide the merge approval ``approval``."""
    refusal = await merge_refusal(request.app.state, answerer, approval)
    if refusal is not None:
        raise HTTPException(status_code=403, detail=refusal)


async def audit_answer(
    request: Request, action: AuditAction, answerer: Answerer, *, via: str, card_id: str | None, **about: Any
) -> None:
    """The answer's audit row: who answered, how (``via``), on which card when one, and what about."""
    state = request.app.state
    await emit_audit(
        getattr(state, "db", None),
        action,
        actor=answerer.actor,
        details={**about, "via": via, "card_id": card_id},
        audit_log_path=getattr(getattr(state, "config", None), "audit_log_path", None),
    )
