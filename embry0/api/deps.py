"""FastAPI dependency functions."""

import asyncio
import hmac
import time
from dataclasses import dataclass, replace
from typing import Any

import structlog
from fastapi import Depends, Header, HTTPException, Request

from embry0.api.route_table import route_template
from embry0.api.session import TIER_ADMIN, TIER_OPERATOR, SessionData, request_session
from embry0.api.ttl_cache import TtlLruCache
from embry0.orchestration import dispatch_actors

logger = structlog.get_logger(__name__)

SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})

# Key-scope -> effective tier on the unified principal ladder
# (read < operate(=operator) < admin). `read` is additionally restricted to
# safe methods in the auth dependency.
#
# `merge` sits off the ladder (#319 phase 2): the key the chat relay holds
# for the operator's approval chat. It may read, relay a merge decision and,
# bound to a user, answer agent questions as that user's person (every answer
# is judged on the person behind it, so the relay's own merge key, which has
# no user, answers none) — and nothing else, so a leaked copy cannot cancel
# or create jobs, edit env vars or trigger the watcher.
TIER_MERGE = "merge"
# `propose` sits off the ladder too (owner proposals, spec 2026-10-24): the
# key a chat assistant holds to ask a repository's owners. It may read and
# answer proposals, and nothing else; accepting one runs that proposal's own
# start path, under the key's repo allowlist.
TIER_PROPOSE = "propose"
_SCOPE_TIER = {
    "read": "read",
    "operate": TIER_OPERATOR,
    "admin": TIER_ADMIN,
    "merge": TIER_MERGE,
    "propose": TIER_PROPOSE,
}

#: The only mutations a merge-scope key may make, as (method, route template).
#: Matched on the full route template (``route_template``), not the raw path,
#: so an id can never be crafted to look like an allowed route.
MERGE_SCOPE_MUTATIONS = frozenset(
    {
        ("POST", "/api/v1/merge-approvals/{approval_id}/decide"),
        # Accepting a watcher finding of a stack THIS orchestrator watches.
        # The route refuses anything else (another origin, a stack that is
        # not watched here or is disabled), so the scope grants nothing
        # beyond this deployment's own findings. Within those it grants the
        # whole acceptance, in whichever tracker the draft was filed: since
        # #460 that includes putting the trigger label on a Linear draft and
        # dispatching it — one paid job per call, as for a GitHub draft. It
        # cannot label or dispatch a ticket the watcher did not file.
        ("POST", "/api/v1/cases/{case_id}/accept"),
        ("POST", "/api/v1/jobs/{job_id}/inputs/{input_id}/answer"),
        ("POST", "/api/v1/issues/{issue_id}/inputs/{input_id}/answer"),
        # Read-only despite the verb: validates a graph, stores nothing.
        ("POST", "/api/v1/pipelines/validate"),
    }
)


#: The only mutations a propose-scope key may make, matched on the route template as the merge scope's are.
PROPOSE_SCOPE_MUTATIONS = frozenset(
    {
        ("POST", "/api/v1/proposals/{proposal_id}/accept"),
        ("POST", "/api/v1/proposals/{proposal_id}/decline"),
        ("POST", "/api/v1/proposals/{proposal_id}/snooze"),
        # Asks (spec 2026-10-27): the assistant reports a send and passes a button press back.
        ("POST", "/api/v1/asks/{ask_id}/sent"),
        ("POST", "/api/v1/asks/answer"),
        # A job's question or pause, passed on for the person who started it.
        ("POST", "/api/v1/asks/jobs/{job_id}/answer"),
        ("POST", "/api/v1/asks/jobs/{job_id}/resume"),
        ("POST", "/api/v1/asks/jobs/{job_id}/stop"),
    }
)


@dataclass(frozen=True, slots=True)
class Principal:
    """Who authenticated this request (RAV-1056 Phase B)."""

    kind: str  # "master" | "key" | "session" | "token" (READS_NOTHING)
    tier: str  # "read" | "operator" | "admin"
    key_id: str | None = None
    key_name: str | None = None
    email: str | None = None
    # The user a key is bound to (its users row id); None for the master key and a key with no user.
    user_id: str | None = None
    # Repositories this key may start work on; None = unrestricted. Enforced
    # by embry0.api.repo_allowlist at each route that starts, continues or
    # stops work.
    allowed_repos: tuple[str, ...] | None = None
    # An unowned key: minted by an admin or rotated by the orchestrator at boot.
    service: bool = False


#: Who opened a stream with a token minted for what its minter may not read (``scoped_tokens.reads_nothing``): a
#: caller whose repository allowlist covers nothing, so the stream reads as one of a resource that does not exist.
READS_NOTHING = Principal(kind="token", tier="read", allowed_repos=())


# RAV-1056 Phase A: per-request session gate against the users table
# (epoch + disabled), cached briefly — single-process deploy, and the
# mutating endpoints bust entries directly.
_USER_GATE_TTL_SECONDS = 30.0
# sub -> (expires, epoch, disabled, the row's id, the row's address when verified else "")
_user_gate_cache: dict[str, tuple[float, int, bool, str, str]] = {}


def bust_user_gate_cache(auth0_sub: str | None = None) -> None:
    if auth0_sub is None:
        _user_gate_cache.clear()
    else:
        _user_gate_cache.pop(auth0_sub, None)


async def validate_session_user(app: Any, session: SessionData) -> bool:
    """DB-backed session gate: user not disabled AND cookie epoch current.

    Fail-open when no users repo is wired (unit-test stub apps) — the
    signed cookie alone is then the whole credential, as before Phase A.
    """
    users_repo = getattr(app.state, "users_repo", None)
    if users_repo is None:
        return True
    now = time.monotonic()
    cached = _user_gate_cache.get(session.sub)
    if cached and cached[0] > now:
        _, epoch, disabled, _user_id, _email = cached
    else:
        row = await users_repo.get_by_sub(session.sub)
        if row is None:
            # No row for this sub: cookie predates the users table (or the
            # row was deleted). Stale by definition — force a fresh login,
            # which JIT-provisions the row.
            _user_gate_cache[session.sub] = (now + _USER_GATE_TTL_SECONDS, -1, True, "", "")
            return False
        epoch, disabled = row.session_epoch, row.disabled
        verified = str(row.email or "") if getattr(row, "email_verified", False) else ""
        _user_gate_cache[session.sub] = (now + _USER_GATE_TTL_SECONDS, epoch, disabled, str(row.id), verified)
    return (not disabled) and session.epoch == epoch


def recorded_session(session: SessionData) -> SessionData:
    """``session`` as its users row records it now, read by :func:`validate_session_user` (which passed first): the
    row's id, and its address only while it is verified, "" otherwise, whatever the cookie carried. So who a
    session acts as rests on its subject's row, an old cookie's address included. As it was with no users repo."""
    cached = _user_gate_cache.get(session.sub)
    if cached is None or not cached[3]:
        return session
    return replace(session, user_id=cached[3], email=cached[4])


# RAV-1056 Phase B: DB-backed API keys. Cache mirrors the user-gate cache:
# 30s TTL, busted directly by mint/revoke (single-process deploy).
_KEY_CACHE_TTL_SECONDS = 30.0
#: How many keys' rows, and how many bearers that are no key, the caches hold. A bearer is whatever a caller sends, so
#: each cache holds at most this many, the least recently used going first; the two are apart, so bearers that are no
#: key never push a key's row out.
KEY_CACHE_MAX_ENTRIES = 10_000
UNKNOWN_BEARER_CACHE_MAX_ENTRIES = 10_000
#: How long a bearer that is no key is remembered as one: a key minted after it busts the caches anyway.
_UNKNOWN_BEARER_TTL_SECONDS = 30.0
# key_hash -> (key_id, key_name, scope, user_id, revoked, expired, allowed_repos)
_api_key_cache: TtlLruCache[tuple[str, str, str, str | None, bool, bool, tuple[str, ...] | None]] = TtlLruCache(
    KEY_CACHE_MAX_ENTRIES
)
# key_hash of a bearer no key has -> True
_unknown_bearer_cache: TtlLruCache[bool] = TtlLruCache(UNKNOWN_BEARER_CACHE_MAX_ENTRIES)
# user_id -> (disabled, email) — owner gate for owned keys
_key_owner_cache: TtlLruCache[tuple[bool, str]] = TtlLruCache(KEY_CACHE_MAX_ENTRIES)


def bust_api_key_cache() -> None:
    _api_key_cache.clear()
    _unknown_bearer_cache.clear()
    _key_owner_cache.clear()


async def resolve_bearer_principal(app: Any, token: str) -> Principal | None:
    """Validate a bearer token: the master API_KEY, else a live DB key.

    Returns the Principal or None (invalid/revoked/expired/owner-disabled).
    Shared by the HTTP dependencies, ``authenticate_stream`` (the SSE
    streams) and the rate limiter. The jobs WebSocket handshake takes no key:
    it takes a token minted by ``POST /jobs/{id}/events-token`` or an SSO
    session.
    """
    config = app.state.config
    if config.api_key and hmac.compare_digest(token, config.api_key):
        return Principal(kind="master", tier=TIER_ADMIN)

    keys_repo = getattr(app.state, "api_keys_repo", None)
    if keys_repo is None or not token:
        return None

    from embry0.storage.repositories.api_keys import hash_token

    key_hash = hash_token(token)
    now = time.monotonic()
    if _unknown_bearer_cache.get(key_hash, now):
        return None
    cached = _api_key_cache.get(key_hash, now)
    if cached is not None:
        key_id, key_name, scope, user_id, revoked, expired, allowed_repos = cached
    else:
        row = await keys_repo.get_by_hash(key_hash)
        if row is None:
            _unknown_bearer_cache.put(key_hash, True, now + _UNKNOWN_BEARER_TTL_SECONDS)
            return None
        expired = row.expires_at is not None and row.expires_at.timestamp() < time.time()
        key_id, key_name, scope, user_id, revoked, allowed_repos = (
            row.id,
            row.name,
            row.scope,
            row.user_id,
            row.revoked_at is not None,
            row.allowed_repos,
        )
        _api_key_cache.put(
            key_hash,
            (key_id, key_name, scope, user_id, revoked, expired, allowed_repos),
            now + _KEY_CACHE_TTL_SECONDS,
        )
    if not key_id or revoked or expired:
        return None

    email: str | None = None
    if user_id is not None:
        users_repo = getattr(app.state, "users_repo", None)
        if users_repo is not None:
            owner = _key_owner_cache.get(user_id, now)
            if owner is not None:
                disabled, email = owner
            else:
                user = await users_repo.get(user_id)
                disabled = user is None or user.disabled
                # Only a verified address is the key's: one that is not names no one (answer_rule.answerer_of).
                email = user.email if user and getattr(user, "email_verified", False) else ""
                _key_owner_cache.put(user_id, (disabled, email or ""), now + _KEY_CACHE_TTL_SECONDS)
            if disabled:
                return None

    # Coarse activity signal; throttled repo-side, never blocks the request.
    task = asyncio.create_task(keys_repo.touch_last_used(key_id))
    task.add_done_callback(lambda t: t.exception())

    return Principal(
        kind="key",
        tier=_SCOPE_TIER[scope],
        key_id=key_id,
        key_name=key_name,
        email=email or None,
        user_id=user_id,
        allowed_repos=allowed_repos,
        service=user_id is None,
    )


async def _resolve_session_auth(request: Request) -> str | None:
    """Try SSO session auth; returns the tier on success, None when no session.

    A valid session with tier=none (authenticated account but no
    embry0 role — the default-deny gate) raises 403 with a distinct detail
    so the frontend can render access-denied instead of the login prompt.
    A session failing the users-table gate (disabled / stale epoch) is 401 —
    a fresh login re-evaluates everything.
    """
    session = request_session(request)
    if session is None:
        return None
    if session.tier in (TIER_OPERATOR, TIER_ADMIN):
        if not await validate_session_user(request.app, session):
            raise HTTPException(status_code=401, detail="Session no longer valid — sign in again")
        request.state.session = recorded_session(session)
        return session.tier
    raise HTTPException(
        status_code=403,
        detail="sso_role_required: your account has no embry0 role — ask an admin for embry0-operator",
    )


async def _auth_dependency(
    request: Request,
    authorization: str = Header(default=""),
) -> None:
    """Dual auth (RAV-1069): API-key Bearer (any origin — MCP/CLI/LAN and the
    public hostname alike) OR an Auth0 session cookie with tier operator+.

    AUTH_DEV_MODE is the only switch that skips it (#518). An empty API_KEY
    does not: startup refuses one outside AUTH_DEV_MODE, and a process that
    runs with one anyway matches no master key, so only a DB key or an SSO
    session gets in."""
    config = request.app.state.config
    if config.auth_dev_mode:
        return
    if authorization:
        principal = await _bearer_principal_or_401(request, authorization)
        if principal.tier == "read" and request.method not in SAFE_METHODS:
            raise HTTPException(status_code=403, detail="read-scope key cannot perform mutations")
        if (
            principal.tier == TIER_MERGE
            and request.method not in SAFE_METHODS
            and (request.method, route_template(request)) not in MERGE_SCOPE_MUTATIONS
        ):
            raise HTTPException(
                status_code=403,
                detail=(
                    "merge-scope key may only decide merge approvals, accept watcher findings and, bound to a user,"
                    " answer that user's agent questions"
                ),
            )
        if (
            principal.tier == TIER_PROPOSE
            and request.method not in SAFE_METHODS
            and (request.method, route_template(request)) not in PROPOSE_SCOPE_MUTATIONS
        ):
            raise HTTPException(status_code=403, detail="propose-scope key may only answer proposals")
        return
    if await _resolve_session_auth(request) is not None:
        return
    raise HTTPException(status_code=401, detail="Missing or invalid Authorization header")


async def _bearer_principal_or_401(request: Request, authorization: str) -> Principal:
    if not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Missing or invalid Authorization header")
    principal = await resolve_bearer_principal(request.app, authorization[7:])
    if principal is None:
        raise HTTPException(status_code=401, detail="Invalid API key")
    request.state.principal = principal
    return principal


async def _admin_dependency(
    request: Request,
    authorization: str = Header(default=""),
) -> None:
    """Admin-tier gate (RAV-1069): API key (the master credential) OR an SSO
    session carrying embry0-admin. Applied on top of require_auth to the
    sensitive mutations: env-secret reveals, agent updates/resets, integration
    config writes. Skipped only under AUTH_DEV_MODE, as require_auth is."""
    config = request.app.state.config
    if config.auth_dev_mode:
        return
    if authorization:
        principal = await _bearer_principal_or_401(request, authorization)
        if principal.kind == "master" or principal.tier == TIER_ADMIN:
            return
        raise HTTPException(status_code=403, detail="admin-scope key or embry0-admin role required")
    tier = await _resolve_session_auth(request)
    if tier == TIER_ADMIN:
        return
    if tier == TIER_OPERATOR:
        raise HTTPException(status_code=403, detail="embry0-admin role required")
    raise HTTPException(status_code=401, detail="Missing or invalid Authorization header")


async def _operator_dependency(
    request: Request,
    authorization: str = Header(default=""),
) -> None:
    """Operator-tier gate: an operate- or admin-scope key (or the master key)
    OR an SSO session carrying embry0-operator or embry0-admin. Applied on top
    of require_auth to reads that show more than the event stream did, such as
    an agent's stored session; a read or merge key gets 403. Skipped only under
    AUTH_DEV_MODE, as require_auth is."""
    config = request.app.state.config
    if config.auth_dev_mode:
        return
    if authorization:
        principal = await _bearer_principal_or_401(request, authorization)
        if principal.kind == "master" or principal.tier in (TIER_OPERATOR, TIER_ADMIN):
            return
        raise HTTPException(status_code=403, detail="operate-scope key or embry0-operator role required")
    # A session that resolves is operator or admin; one without a role is 403 inside.
    if await _resolve_session_auth(request) is not None:
        return
    raise HTTPException(status_code=401, detail="Missing or invalid Authorization header")


def unidentified_caller_tier(request: Request) -> str:
    """Tier of a request that reached a handler with no session and no principal.

    Only AUTH_DEV_MODE lets one through the gate, and it then has full access
    and no identity. Outside it the route has lost its auth dependency, so the
    request is refused rather than treated as admin (#518).
    """
    if request.app.state.config.auth_dev_mode:
        return TIER_ADMIN
    raise HTTPException(status_code=401, detail="Missing or invalid Authorization header")


def own_actor(request: Request) -> str | None:
    """The actor a request is recorded under when it names someone; None for the master key or no identity.

    Session email > the session's user > key owner email > the key's user >
    key name > key id. An address is a session's or a key's only when it was
    verified (the session carries only such an address, the key's principal
    only its user's verified one), so a user whose address is not verified
    is recorded as ``user:<id>``: their own, matching what they did and
    nobody else's. The one place an actor string is built from a caller:
    :func:`request_actor` records it, and :mod:`embry0.api.actor_visibility`
    matches it, so a caller always sees what it wrote itself.
    """
    session = getattr(request.state, "session", None)
    if session is not None and session.email:
        return str(session.email)
    if session is not None and (user_id := getattr(session, "user_id", None)):
        return f"{dispatch_actors.USER_PREFIX}{user_id}"
    principal = getattr(request.state, "principal", None)
    if principal is not None and principal.kind == "key":
        if principal.email:
            return str(principal.email)
        if principal.user_id:
            return f"{dispatch_actors.USER_PREFIX}{principal.user_id}"
        return f"key:{principal.key_name or principal.key_id}"
    return None


def request_actor(request: Request) -> str:
    """Audit actor, named from who authenticated.

    :func:`own_actor`, else the master key. Never the client address: behind
    the dashboard proxy every master-key request comes from the proxy, so an
    address named no one. A request with no identity (only AUTH_DEV_MODE lets
    one in) is ``embry0:anonymous``.
    """
    actor = own_actor(request)
    if actor is not None:
        return actor
    principal = getattr(request.state, "principal", None)
    if principal is not None and principal.kind == "master":
        return dispatch_actors.MASTER_KEY
    return dispatch_actors.ANONYMOUS


# Reusable dependency: requires a valid API key OR an operator+ SSO session.
require_auth = Depends(_auth_dependency)


async def authenticate_stream(request: Request, scope: str, token: str | None) -> None:
    """Auth for a browser stream: a scoped ``token`` query param, a session or a Bearer header.

    EventSource cannot send an Authorization header, so a stream route also
    accepts a short-lived token minted for ``scope`` by an authenticated POST
    (RAV-1060). The API key itself is never accepted from the query string:
    a URL lands in access logs, history and Referer. Raises 401 otherwise.

    The caller is ``request.state.principal``, as for every other route, so the
    stream applies its key's repository allowlist. A token minted for what its
    minter may not read (``scoped_tokens.reads_nothing``) makes the caller
    :data:`READS_NOTHING`, unless a session or a key authenticates it too, as
    the jobs WebSocket reads it.
    """
    from embry0.api.scoped_tokens import signing_material, token_reads

    config = request.app.state.config
    # #518: only AUTH_DEV_MODE skips this, never an empty API_KEY.
    if config.auth_dev_mode:
        return
    reads = token_reads(signing_material(config), scope, token) if token is not None else None
    if reads:
        return
    # RAV-1069: an SSO session (operator+) authenticates the stream directly —
    # same-origin EventSource sends the cookie with no header plumbing.
    # RAV-1056: subject to the users-table gate (disabled / stale epoch).
    session = request_session(request)
    if session is not None and session.tier in (TIER_ADMIN, TIER_OPERATOR):
        if await validate_session_user(request.app, session):
            return
    # RAV-1056: any live key (>= read) authenticates the stream.
    authorization = request.headers.get("authorization", "")
    if authorization.startswith("Bearer "):
        principal = await resolve_bearer_principal(request.app, authorization[7:])
        if principal is not None:
            request.state.principal = principal
            return
    if reads is False:
        request.state.principal = READS_NOTHING
        return
    raise HTTPException(status_code=401, detail="Missing or invalid credentials")


async def authenticated_reader(request: Request) -> bool:
    """Whether the caller is one :data:`require_auth` would let read, for a route mounted without it.

    The same callers, in the same order: AUTH_DEV_MODE; else a live key in a
    ``Bearer`` ``Authorization`` header, any scope (``request.state.principal``
    is then set, so the key's repository allowlist applies); else, with no
    such header, an SSO session with an embry0 role that passes the users
    gate. Refuses no one: anyone else, a header that is not a live key
    included, is a caller without a key (False), and so is an error while
    resolving the key or the session, which is logged.
    """
    config = request.app.state.config
    if getattr(config, "auth_dev_mode", False):
        return True
    authorization = request.headers.get("authorization", "")
    try:
        if authorization:
            if not authorization.startswith("Bearer "):
                return False
            principal = await resolve_bearer_principal(request.app, authorization[7:])
            if principal is None:
                return False
            request.state.principal = principal
            return True
        session = request_session(request)
        if session is None or session.tier not in (TIER_OPERATOR, TIER_ADMIN):
            return False
        return await validate_session_user(request.app, session)
    except Exception:  # noqa: BLE001 — a route without auth answers whoever asks; the caller reads as keyless
        logger.warning("authenticated_reader_unresolved", exc_info=True)
        return False


# Stricter dependency for admin-tier operations.
require_admin = Depends(_admin_dependency)
# Operator-tier reads: an operate+ key or an operator+ session, never a read or merge key.
require_operator = Depends(_operator_dependency)


async def ensure_admin(request: Request) -> None:
    """The admin gate, for a route that needs admin for only some of what it acts on."""
    await _admin_dependency(request, request.headers.get("authorization", ""))


#: The context-proxy's service key, rotated at every boot (app.py). It is
#: read scope, and the log routes admit it by name: the proxy forwards only
#: allowlisted, quota'd container queries for the sandboxes enrolled with it.
CONTEXT_PROXY_SERVICE_KEY = "svc-context-proxy"


async def _log_reader_dependency(
    request: Request,
    authorization: str = Header(default=""),
) -> None:
    """Gate for the container-log routes: operator tier and up.

    Production log lines carry personal data, so a read or merge key is
    refused; the lines that do go out are redacted in the route. The one
    read-scope key admitted is the context-proxy's own unowned service key.
    Applied on top of require_auth; skipped only under AUTH_DEV_MODE."""
    if request.app.state.config.auth_dev_mode:
        return
    if authorization:
        principal = await _bearer_principal_or_401(request, authorization)
        if principal.tier in (TIER_OPERATOR, TIER_ADMIN):
            return
        if principal.service and principal.key_name == CONTEXT_PROXY_SERVICE_KEY:
            return
        raise HTTPException(status_code=403, detail="reading container logs needs an operate-scope key or above")
    if await _resolve_session_auth(request) is not None:
        return
    raise HTTPException(status_code=401, detail="Missing or invalid Authorization header")


require_log_reader = Depends(_log_reader_dependency)


def get_config(request: Request) -> Any:
    """Return the app config from request state."""
    return request.app.state.config


def get_db(request: Request) -> Any:
    """Return the DatabasePool from request state."""
    return request.app.state.db


def get_jobs_repo(request: Request) -> Any:
    """Return the JobsRepository from request state."""
    return request.app.state.jobs_repo


def get_traces_repo(request: Request) -> Any:
    """Return the TracesRepository from request state."""
    return request.app.state.traces_repo


def get_deliverables_repo(request: Request) -> Any:
    """Return the DeliverablesRepository from request state."""
    return request.app.state.deliverables_repo


def get_profiles_repo(request: Request) -> Any:
    """Return the SandboxProfilesRepository from request state."""
    return request.app.state.profiles_repo


def get_context_repo(request: Request) -> Any:
    """Return the ContextConfigRepository from request state."""
    return request.app.state.context_repo


def get_agent_defs_repo(request: Request) -> Any:
    """Return the AgentDefinitionsRepository from request state."""
    return request.app.state.agent_defs_repo


def get_templates_repo(request: Request) -> Any:
    """Return the PipelineTemplatesRepository from request state."""
    return request.app.state.templates_repo


def get_integration_repo(request: Request) -> Any:
    """Return the IntegrationConfigRepository from request state."""
    return request.app.state.integration_repo


def get_provider_repo(request: Request) -> Any:
    """Return the ProviderConfigRepository from request state."""
    return request.app.state.provider_repo


def get_users_repo(request: Request) -> Any:
    """Return the UsersRepository from request state."""
    return request.app.state.users_repo


def get_audit_repo(request: Request) -> Any:
    """Return the AuditRepository from request state."""
    return request.app.state.audit_repo


def get_issues_repo(request: Request) -> Any:
    """Return the IssuesRepository from request state."""
    return request.app.state.issues_repo


def get_healing_cases_repo(request: Request) -> Any:
    """Return the HealingCasesRepository from request state, or 503 before startup wired it."""
    repo = getattr(request.app.state, "healing_cases_repo", None)
    if repo is None:
        raise HTTPException(status_code=503, detail="healing-case storage not initialized")
    return repo


def get_github_sync(request: Request) -> Any:
    """Return the GitHubSyncService from request state."""
    return request.app.state.github_sync


def get_issue_executor(request: Request) -> Any:
    """Return the IssueExecutor from request state."""
    return request.app.state.issue_executor


def get_inputs_repo(request: Request) -> Any:
    """Return the IssueInputsRepository from request state."""
    return request.app.state.inputs_repo


def get_qa_minio(request: Request) -> Any:
    """Return the QA MinIO client from request state, or 503 if unconfigured."""
    from fastapi import HTTPException

    minio = getattr(request.app.state, "qa_minio", None)
    if minio is None:
        raise HTTPException(status_code=503, detail="QA artifact storage unavailable")
    return minio


def get_runtime(request: Request) -> Any:
    """Return the container runtime from request state, or 503 if unconfigured."""
    from fastapi import HTTPException

    runtime = getattr(request.app.state, "runtime", None)
    if runtime is None:
        raise HTTPException(status_code=503, detail="container runtime unavailable")
    return runtime
