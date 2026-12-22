"""The answer rule (:mod:`embry0.services.answer_rule`) at a route: who authenticated, as an answerer, the
refusal a route answers, and the audit row each answer writes."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any, Final

from fastapi import HTTPException, Request

from embry0.audit.actions import AuditAction
from embry0.audit.helpers import emit_audit
from embry0.services.answer_rule import Answerer, answerer_of, job_refusal, merge_refusal, person_answerer
from embry0.services.owner_people import email_key

#: A caller other than the relay's own credential naming someone else on a route that takes a ``person``.
NAMES_ONLY_ITSELF = (
    "only the relay's own credential may name another person: a signed-in user, or a key bound to a user, answers"
    " as itself"
)


async def request_answerer(request: Request) -> Answerer:
    """Who authenticated ``request``, as the rule sees them.

    A signed-in user is their users row's person, the row found by the session's subject (by its email only for a
    session that carries no subject), and an admin by their tier; a session with no email is judged the same way.
    Their address names a person only when the identity provider verified it (``users.email_verified``).
    A key bound to a user acts as that user's person, the row found by the key's user id. The master key and an
    admin-scope key are an admin. A key with no user, of any other scope, is nobody: it answers nothing. A request
    with no identity at all is an admin only under ``AUTH_DEV_MODE``, where authentication is off; anywhere else it
    is refused (``unidentified_caller_tier``).
    """
    from embry0.api.deps import request_actor, unidentified_caller_tier
    from embry0.api.session import TIER_ADMIN

    state = request.app.state
    actor = request_actor(request)
    users = getattr(state, "users_repo", None)
    session = getattr(request.state, "session", None)
    if session is not None:
        sub = str(getattr(session, "sub", "") or "")
        if users is None:
            user = None
        elif sub:
            user = await users.get_by_sub(sub)
        else:
            user = await users.get_by_email(str(getattr(session, "email", "") or ""))
        return await answerer_of(
            state,
            actor=actor,
            email=user.email if user is not None else None,
            account=user,
            admin=getattr(session, "tier", "") == TIER_ADMIN,
            address_verified=bool(getattr(user, "email_verified", False)),
        )
    principal = getattr(request.state, "principal", None)
    if principal is None:
        return Answerer(actor=actor, admin=unidentified_caller_tier(request) == TIER_ADMIN, known=True)
    if principal.kind == "master":
        return Answerer(actor=actor, admin=True, known=True)
    if principal.kind == "key" and principal.user_id:
        user = await users.get(principal.user_id) if users is not None else None
        return await answerer_of(
            state,
            actor=actor,
            email=user.email if user is not None else None,
            account=user,
            admin=principal.tier == TIER_ADMIN,
            address_verified=bool(getattr(user, "email_verified", False)),
        )
    return Answerer(actor=actor, admin=getattr(principal, "tier", "") == TIER_ADMIN, known=False)


#: The scopes of a key with no user that is the relay's own credential on the routes that take a person (the asks'),
#: and on the merge route's relay form.
RELAY_SCOPES: Final = frozenset({"propose", "admin"})
MERGE_RELAY_SCOPES: Final = frozenset({"merge", "admin"})


def relay_credential(request: Request, scopes: frozenset[str] = RELAY_SCOPES) -> bool:
    """Whether ``request`` carries the relay's own credential, the one that may name the person it verified: the
    master key, or a key with no user of one of ``scopes`` (a propose-scope key is a chat assistant's, a merge-scope
    key the approval chat's). A signed-in user answers as themselves, whatever their tier, and so does every key
    bound to a user, an admin-scope one included; a key with no user of another scope names no one. With no
    identity at all, only ``AUTH_DEV_MODE`` admits it, as every gate does."""
    from embry0.api.deps import unidentified_caller_tier
    from embry0.api.session import TIER_ADMIN

    if getattr(request.state, "session", None) is not None:
        return False
    principal = getattr(request.state, "principal", None)
    if principal is None:
        return unidentified_caller_tier(request) == TIER_ADMIN
    if principal.kind == "master":
        return True
    if principal.kind != "key" or principal.user_id is not None:
        return False
    return principal.tier in scopes


#: The relay's own credentials on the routes whose body names who acted (``by``, ``accepted_by``, ``closed_by``):
#: either relay's. A propose-scope key reaches only the proposals routes and a merge-scope key only a finding's
#: accept (``embry0.api.deps``), so each names a person only where its relay acts.
NAMING_SCOPES: Final = RELAY_SCOPES | MERGE_RELAY_SCOPES

#: What the relay's credential is told when it names no one on a route where it must.
SAY_WHO = "by: the relay's credential names the person it acts for"


def named_actor(request: Request, said: str | None, *, required: bool = False) -> str:
    """Who acted, on a route whose body may name them (``by``, ``accepted_by``, ``closed_by``): the person the body
    names when the relay's own credential sends it (:func:`relay_credential` over :data:`NAMING_SCOPES`), else whoever
    authenticated (``request_actor``): a signed-in user, an admin included, and every key bound to a user act as
    themselves, whatever the body says, and a key with no user of another scope as itself.

    A call with no caller at all (no session, no key) is embry0's own, such as the watcher's auto-accept, or
    ``AUTH_DEV_MODE``'s: the name it gives is taken. ``required``: the relay's credential, or a call with no caller,
    naming no one is refused (422), as the routes that always took a name refuse it; elsewhere it is recorded as
    itself."""
    from embry0.api.deps import request_actor

    name = (said or "").strip()
    no_caller = getattr(request.state, "session", None) is None and getattr(request.state, "principal", None) is None
    if no_caller or relay_credential(request, NAMING_SCOPES):
        if name:
            return name
        if required:
            raise HTTPException(status_code=422, detail=SAY_WHO)
    return request_actor(request)


async def named_answerer(request: Request, person: str) -> Answerer:
    """Who answers when ``request`` names ``person`` (the relay's routes): that person when the caller is the
    relay's own credential (:func:`relay_credential`), else the caller as themselves, who may name only their own
    address: anyone else is refused (403, :data:`NAMES_ONLY_ITSELF`)."""
    if relay_credential(request):
        return await person_answerer(request.app.state, person)
    answerer = await request_answerer(request)
    if email_key(person) not in answerer.emails():
        raise HTTPException(status_code=403, detail=NAMES_ONLY_ITSELF)
    return answerer


def named_via(request: Request) -> str:
    """How an answer naming a person came: ``chat`` from the relay's own credential, else as :func:`request_via`."""
    return "chat" if relay_credential(request) else request_via(request)


def request_via(request: Request) -> str:
    """How an answer from ``request`` came: ``dashboard`` for a signed-in user, ``api`` for a key."""
    return "dashboard" if getattr(request.state, "session", None) is not None else "api"


async def refuse_unless_theirs(request: Request, answerer: Answerer, job: Mapping[str, Any]) -> None:
    """403 with the reason, unless ``answerer`` may answer ``job``'s question or pause."""
    refusal = await job_refusal(request.app.state, answerer, job)
    if refusal is not None:
        raise HTTPException(status_code=403, detail=refusal)


async def refuse_unless_all_theirs(request: Request, answerer: Answerer, jobs: Iterable[Mapping[str, Any]]) -> None:
    """403 with the first reason, unless ``answerer`` may stop every one of ``jobs`` (a path that stops several)."""
    for job in jobs:
        await refuse_unless_theirs(request, answerer, job)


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
