"""Credential registry endpoints (spec 2026-09-29 §3.8). No reveal endpoint, by design.

Who made a binding (``created_by``) is shown as ``GET /audit`` shows actors
(:mod:`embry0.api.actor_visibility`).
"""

from __future__ import annotations

import asyncio
import json
import math
import re
import secrets
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any, Literal, NoReturn
from urllib.parse import urlparse

import asyncpg
import httpx
from cryptography.fernet import InvalidToken
from fastapi import APIRouter, HTTPException, Query, Request, Response
from fastapi.encoders import jsonable_encoder
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from embry0.api.actor_visibility import actor_shown, with_actors
from embry0.api.deps import request_actor, require_admin
from embry0.api.repo_allowlist import (
    OWNER_WIDE_CREDENTIAL,
    answer_as_missing,
    deployment_writes,
    enforce_deployment_allowlist,
    enforce_no_allowlist,
    enforce_repo_allowlist,
    key_covers,
    record_refusal,
    restricted_key_name,
)
from embry0.api.repository_reads import owner_hidden
from embry0.api.resolution_view import scopes_read
from embry0.api.schemas.credentials import (
    BindingsSet,
    CredentialCreate,
    CredentialOut,
    CredentialRotate,
    CredentialUpdate,
    ImportEnvRequest,
    ResolveOut,
    ScopedBindingsSet,
    XaiDeviceLoginPoll,
    XaiDeviceLoginStart,
    XaiDeviceLoginStarted,
    app_secret,
    one_line_secret,
)
from embry0.api.schemas.repo_path import validate_repo_path
from embry0.api.served import ServedRoute
from embry0.audit.actions import AuditAction
from embry0.audit.helpers import emit_audit
from embry0.json_text import STORED_DEPTH, nested_deeper_than
from embry0.safety.redaction import register_known_secrets
from embry0.services.credentials.discovery import ForgeCredentialEntry, forge_credential_entries
from embry0.services.credentials.import_env import import_from_env
from embry0.services.credentials.preview import masked_preview
from embry0.services.credentials.providers import base_url_host, default_host, llm_providers
from embry0.services.credentials.resolver import CredentialMissingError, CredentialUnavailableError
from embry0.services.credentials.shown import Read, as_missing, error_shown, model_scopes, resolution_shown
from embry0.services.hosts import TAILNET_API_BASE
from embry0.storage.repositories.credentials import (
    FORGE_ROLES,
    BindingValidationError,
    CredentialBoundError,
    Held,
    normalize_scope_value,
)
from embry0.storage.repositories.repos import UnregisteredRepoError

router = APIRouter(route_class=ServedRoute)

TAILNET_API_HOST = urlparse(TAILNET_API_BASE).hostname or ""


def _state(request: Request) -> Any:
    return request.app.state


def _repo_path(value: str) -> str:
    """The validated path as given (the ``repos`` registry is keyed on it); 422 when malformed."""
    try:
        return validate_repo_path(value)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None


def _expected_host(config: Any, provider: str, metadata: Mapping[str, Any] | None = None) -> str:
    if provider == "custom":
        return base_url_host(str((metadata or {}).get("base_url") or ""))
    if provider in llm_providers():
        return default_host(provider)
    if provider == "tailscale":
        return TAILNET_API_HOST
    if provider == "teams":
        # Where the Teams app's secret is sent: the Microsoft identity platform's token endpoint.
        return "login.microsoftonline.com"
    if provider == "gitlab":
        return (urlparse(str(getattr(config, "gitlab_url", "") or "")).hostname or "gitlab.com").lower()
    return "github.com"


async def _audit(request: Request, action: AuditAction, details: dict[str, Any]) -> None:
    await emit_audit(
        _state(request).db,
        action,
        actor=request_actor(request),
        details=details,
        audit_log_path=_state(request).config.audit_log_path,
    )


def _invalidate_resolver(request: Request) -> None:
    resolver = getattr(_state(request), "credential_resolver", None)
    if resolver is not None:
        resolver.invalidate()


async def _refresh_scrub_set(request: Request) -> None:
    resolver = getattr(_state(request), "credential_resolver", None)
    if resolver is not None:
        resolver.invalidate()
        register_known_secrets(await resolver.known_secret_values(refresh=True))


# Words the device-login handlers may put in an HTTP body. Anything else is "error".
_DEVICE_LOGIN_REASONS = frozenset(
    {"endpoint_rejected", "unreachable", "error", "unknown", "expired_token", "access_denied"}
)


def _device_login_http(reason: str) -> HTTPException:
    shown = reason if reason in _DEVICE_LOGIN_REASONS else "error"
    return HTTPException(status_code=502 if shown == "unreachable" else 400, detail=shown)


def _device_logins(st: Any) -> dict[str, dict[str, Any]]:
    logins = getattr(st, "xai_device_logins", None)
    if logins is None:
        logins = {}
        st.xai_device_logins = logins
    return logins


async def _drop_device_login(st: Any, login_id: str) -> None:
    pending = _device_logins(st).pop(login_id, None)
    if pending is None:
        return
    http = pending.get("http")
    if http is not None:
        await http.aclose()


def _xai_oauth_secret(refresh_token: str, client_id: str, token_endpoint: str) -> str:
    """The plaintext ``RegistryXaiStore`` decrypts. The access token is not part of it."""
    return json.dumps({"refresh_token": refresh_token, "client_id": client_id, "token_endpoint": token_endpoint})


# Path fragments whose request bodies carry secrets or environment values; their 422s never echo input:
# credentials, environment variables, sandbox profiles (env_defaults), agents (an MCP server's env) and the
# integrations (the webhook secret, the chat and tracker keys).
_NO_ECHO_PATH_MARKERS: tuple[str, ...] = (
    "/credentials",
    "/environment",
    "/sandbox-profiles",
    "/agents",
    "/config/integrations",
)


def _not_json(value: Any) -> bool:
    """Whether an answer cannot echo ``value``: it holds a float JSON cannot write (NaN, Infinity), or nests
    deeper than ``STORED_DEPTH`` levels, past what encoding the answer can walk.

    Walked without recursion, so a body nested thousands of levels deep is answered too.
    """
    if nested_deeper_than(value, STORED_DEPTH):
        return True
    stack = [value]
    while stack:
        item = stack.pop()
        if isinstance(item, float) and not math.isfinite(item):
            return True
        if isinstance(item, dict):
            stack.extend(item.values())
        elif isinstance(item, list | tuple):
            stack.extend(item)
    return False


def _echoes(err: Mapping[str, Any]) -> bool:
    """Whether a 422 may carry an error's ``input``. Never for a field the body may not hold (``extra_forbidden``):
    naming the field says what is wrong, and its value may be a secret sent under a misspelled key
    (``slack_webhook_ur``). Never for a value no JSON answer can write (:func:`_not_json`)."""
    return err.get("type") != "extra_forbidden" and not _not_json(err.get("input"))


async def validation_error_handler(request: Request, exc: RequestValidationError) -> JSONResponse:
    """FastAPI's 422 echoes the offending ``input``, which for a credential body is the secret.

    Credential, environment, sandbox profile and agent routes get the same error list
    without ``input``: an env var's ``value`` may be a secret, and a model-level error's
    input is the whole body, every value included. Every other route keeps FastAPI's
    default, but for a field the body may not hold, whose value is never echoed on any
    route (:func:`_echoes`). Registered app-wide in ``create_app`` (handlers cannot be
    per-router).
    """
    if not any(marker in request.url.path for marker in _NO_ECHO_PATH_MARKERS):
        if all(_echoes(err) for err in exc.errors()):
            return await request_validation_exception_handler(request, exc)
        # A JSON body may hold NaN or Infinity, which no JSON answer can echo: FastAPI's own handler then
        # failed with a 500. Such an input is left out, as an unknown field's is, and the 422 stands.
        errors = [err if _echoes(err) else {k: v for k, v in err.items() if k != "input"} for err in exc.errors()]
        return JSONResponse(status_code=422, content={"detail": jsonable_encoder(errors)})
    # A dict key in ``loc`` is cut at its first "=": in a variable's name, what follows it is a value.
    errors = [
        {
            **{k: v for k, v in err.items() if k not in ("input", "ctx", "loc")},
            "loc": [part.partition("=")[0] if isinstance(part, str) else part for part in err.get("loc", ())],
        }
        for err in exc.errors()
    ]
    return JSONResponse(status_code=422, content={"detail": jsonable_encoder(errors)})


def _out(row: dict[str, Any]) -> CredentialOut:
    return CredentialOut(**{k: v for k, v in row.items() if k in CredentialOut.model_fields})


async def _out_with_count(request: Request, row: dict[str, Any]) -> CredentialOut:
    bound = await _state(request).credentials_repo.bindings_for_credential(row["id"])
    return _out(dict(row, binding_count=len(bound)))


async def _bindings_view(request: Request, bindings: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Bindings as a reader sees them: who made each, as ``GET /audit`` shows actors."""
    shown = await actor_shown(request)
    return [with_actors(b, shown, "created_by") for b in bindings]


def _creating_key(request: Request) -> str | None:
    """The id of the API key making the request, which a credential it creates records: what makes the credential
    that key's (:func:`_standing`), as its name, which another key may share, cannot. None for a session or the
    master key."""
    principal = getattr(request.state, "principal", None)
    return principal.key_id if principal is not None and principal.kind == "key" else None


# Literal paths first: /credentials/resolve, /credentials/bindings,
# /credentials/import-env and /credentials/xai/device-login must never be
# captured by /credentials/{credential_id}.


@router.get("/credentials", response_model=list[CredentialOut])
async def list_credentials(request: Request) -> list[CredentialOut]:
    """Every credential; to a key with an allowlist, its own (:func:`readable_credentials`)."""
    return [_out(r) for r in await readable_credentials(request)]


async def readable_credentials(request: Request) -> list[dict[str, Any]]:
    """The registry's rows the caller reads: every one; to a key with an allowlist, its own (:func:`_standing`),
    those only its repositories use and those nothing uses that it created."""
    repo = _state(request).credentials_repo
    rows: list[dict[str, Any]] = await repo.list_all()
    if restricted_key_name(request) is None:
        return rows
    holders = await repo.all_holders()
    return [
        r
        for r in rows
        if await _standing(request, Held(r.get("created_by_key_id"), holders.get(str(r["id"]), []))) == OWN
    ]


@router.post(
    "/credentials",
    response_model=CredentialOut,
    status_code=201,
    # A new secret joins the scrub set every repository's job output and logs are redacted with, and a new account
    # joins every unrestricted caller's discovery: the deployment's, whatever the credential is later bound to.
    dependencies=[require_admin, deployment_writes("create a credential")],
)
async def create_credential(req: CredentialCreate, request: Request) -> CredentialOut:
    st = _state(request)
    expected = _expected_host(st.config, req.provider, req.metadata)
    host = (req.host.strip() or expected).lower()
    if host != expected:
        raise HTTPException(status_code=422, detail=f"host for {req.provider} must be {expected!r} in this deployment")
    base_url = str((req.metadata or {}).get("base_url") or "")
    if base_url:
        # ADR 0032: the schema refused this machine and link-local in any spelling; a name is read here, every
        # address it resolves to. A name that resolves to nothing here is checked again where a call connects.
        from embry0.execution.proxy.server_address import server_refusal

        refused = await asyncio.to_thread(server_refusal, base_url)
        if refused is not None:
            raise HTTPException(status_code=422, detail=f"metadata.base_url may not be a model server: {refused}")
    try:
        row = await st.credentials_repo.create(
            kind=req.kind,
            provider=req.provider,
            host=host,
            label=req.label,
            secret_ciphertext=await st.secrets_provider.encrypt(req.secret),
            masked_preview=masked_preview(req.secret),
            created_by=request_actor(request),
            created_by_key_id=_creating_key(request),
            git_author_name=req.git_author_name,
            git_author_email=req.git_author_email,
            metadata=req.metadata,
        )
    except asyncpg.UniqueViolationError:
        raise HTTPException(
            status_code=409, detail=f"a {req.provider} credential labelled {req.label!r} already exists"
        ) from None
    await _audit(
        request, "credential.created", {"credential_id": row["id"], "provider": req.provider, "label": req.label}
    )
    await _refresh_scrub_set(request)
    return _out(dict(row, binding_count=0))


def _resolve_out(r: Any, read: Read) -> ResolveOut:
    """The resolved credential ``r`` as a caller reading the scopes ``read`` sees it (``credentials.shown``)."""
    view = {"id": r.id, "label": r.label, "provider": r.provider, "host": r.host, "source": r.source}
    return ResolveOut(**resolution_shown({**view, "trace": list(r.trace)}, read))


@router.get("/credentials/resolve", response_model=ResolveOut)
async def resolve_credential(
    request: Request,
    repo: str = Query(...),
    role: str = Query(default="forge"),
    provider: str = Query(default=""),
) -> ResolveOut:
    st = _state(request)
    repo = _repo_path(repo)
    # Names a repository rather than an item, as GET /run-with/keys does: another repository is refused whatever is
    # stored, so the answer tells nothing about it.
    await enforce_repo_allowlist(request, repo, action="resolve a repository's credential")
    # To a key with an allowlist, a step at the host's, the global pool's or the environment's names no credential.
    read = await scopes_read(request, repo)
    if role == "llm":
        if not provider:
            raise HTTPException(status_code=422, detail="provider is required when role=llm")
        # A model account its owner or the global pool binds is one a job here may run with: the caller's to choose.
        llm_read = model_scopes(read)
        try:
            resolved = await st.credential_resolver.resolve_llm(repo.lower(), provider)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from None
        except (CredentialMissingError, CredentialUnavailableError) as exc:
            raise _unresolved(exc, llm_read) from None
        return _resolve_out(resolved, llm_read)
    if role not in ("forge", "verify"):
        raise HTTPException(status_code=422, detail="role must be forge, llm or verify")
    try:
        forge = await st.repos_repo.forge_for(repo)
    except UnregisteredRepoError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from None
    resolve = st.credential_resolver.resolve_verify if role == "verify" else st.credential_resolver.resolve_forge
    try:
        r = await resolve(repo.lower(), forge)
    except (CredentialMissingError, CredentialUnavailableError) as exc:
        raise _unresolved(exc, read) from None
    return _resolve_out(r, read)


def _unresolved(exc: Exception, read: Read) -> HTTPException:
    """A resolution that failed, as the caller reading ``read`` is answered: 404 when nothing resolves, 409 when a
    pinned credential cannot be used; to a key with an allowlist, a pinned one of a scope it does not read answers as
    nothing resolving does (``credentials.shown``)."""
    return HTTPException(status_code=404 if as_missing(exc, read) else 409, detail=error_shown(exc, read))


@router.get("/credentials/bindings")
async def get_bindings(
    request: Request,
    scope_kind: Literal["repo", "owner", "host", "global"] = Query(...),
    scope_value: str = Query(default=""),
) -> dict[str, Any]:
    """One scope's bindings. To a key with an allowlist, a repository it does not cover, or an owner it does not
    cover as a whole, has none (embry0.api.repository_reads), and neither has a host nor the global pool: what they
    bind is every repository's, the deployment's. A read: nothing is refused, logged or audited."""
    value = scope_value.strip()
    hidden = (
        (scope_kind == "repo" and not key_covers(request, value))
        or (scope_kind == "owner" and await owner_hidden(request, value.partition(":")[2] or value))
        or (scope_kind in ("host", "global") and restricted_key_name(request) is not None)
    )
    bindings = [] if hidden else await _state(request).credentials_repo.bindings_for_scope(scope_kind, value)
    return {"bindings": await _bindings_view(request, bindings)}


@router.put("/credentials/bindings", dependencies=[require_admin])
async def set_bindings(req: ScopedBindingsSet, request: Request) -> dict[str, Any]:
    st = _state(request)
    if req.scope_kind in ("host", "global"):
        # Every repository on the host, or every repository, reads these: the deployment's.
        await enforce_deployment_allowlist(request, action="bind the deployment's credentials")
    scope_value = normalize_scope_value(req.scope_kind, req.scope_value.strip())
    # The resolver only ever asks for '<forge>:<owner>' and the forge's own host
    # (CredentialResolver.resolve_forge); a binding anywhere else is never read.
    owner_forge = ""
    if req.scope_kind == "owner":
        owner_forge, sep, owner = scope_value.partition(":")
        if not sep or owner_forge not in ("github", "gitlab") or not owner:
            raise HTTPException(
                status_code=422,
                detail=f"owner scope_value must be 'github:<owner>' or 'gitlab:<owner>', got {scope_value!r}",
            )
        # The owner's repositories read their forge credential from it, those registered later too.
        await enforce_no_allowlist(
            request, f"{owner}/*", action="bind credentials to an owner", reason=OWNER_WIDE_CREDENTIAL
        )
    for b in req.bindings if req.scope_kind in ("owner", "host") else []:
        cred = await st.credentials_repo.get(b.credential_id)
        if b.role not in FORGE_ROLES or cred is None:
            continue  # replace_bindings reports a missing credential or a wrong kind
        provider = str(cred["provider"])
        if owner_forge and provider != owner_forge:
            raise HTTPException(
                status_code=422,
                detail=f"owner scope is on forge '{owner_forge}' but credential '{cred['label']}' is for '{provider}'",
            )
        if req.scope_kind == "host" and provider in ("github", "gitlab"):
            expected = _expected_host(st.config, provider)
            if scope_value != expected:
                raise HTTPException(
                    status_code=422,
                    detail=f"host scope for {provider} credential '{cred['label']}' must be {expected!r}",
                )
    try:
        rows = await st.credentials_repo.replace_bindings(
            req.scope_kind,
            scope_value,
            [b.model_dump() for b in req.bindings],
            created_by=request_actor(request),
            **await _bind_check(request),
        )
    except BindingValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    await _audit(
        request,
        "credential.bound",
        {
            "scope_kind": req.scope_kind,
            "scope_value": scope_value,
            "credential_ids": [b.credential_id for b in req.bindings],
        },
    )
    _invalidate_resolver(request)
    return {"bindings": rows}


#: How a credential stands to a key with an allowlist: its own to bind and change; used beyond its list, the
#: deployment's; or created by someone else and used by nothing, not there for it at all.
OWN, BEYOND, HIDDEN = "own", "beyond", "hidden"


async def _standing(request: Request, held: Held) -> str:
    """How the credential ``held`` stands to the caller's key: :data:`OWN` when only repositories its list covers use
    it, or nothing does and the key created it; :data:`BEYOND` when anything else uses it, an owner or an
    organization included, since those reach repositories registered later; :data:`HIDDEN` when nothing uses it and
    something else created it: another key, a session, the master key, the importer, or anything before the key's id
    was recorded. The key that created it is the one whose id it records, never one of the same name. Always
    :data:`OWN` for a caller without an allowlist."""
    if restricted_key_name(request) is None:
        return OWN
    if not held.holders:
        created_it = held.created_by_key_id is not None and held.created_by_key_id == request.state.principal.key_id
        return OWN if created_it else HIDDEN
    return OWN if all(kind == "repo" and key_covers(request, value) for kind, value in held.holders) else BEYOND


_MISSING = HTTPException(status_code=404, detail="credential not found")


async def key_owns_credential(request: Request, row: Mapping[str, Any]) -> bool:
    """Whether the credential ``row`` is the caller's key's own (:func:`_standing`), read without holding its row: for
    a route that only uses a credential, never changes it, such as a probe of what it can do. Always for a caller
    without an allowlist."""
    if restricted_key_name(request) is None:
        return True
    held = Held(row.get("created_by_key_id"), await _state(request).credentials_repo.holders(str(row["id"])))
    return await _standing(request, held) == OWN


async def discovery_entries(request: Request, forge: str) -> list[ForgeCredentialEntry]:
    """The accounts a repository listing of ``forge`` uses (``GET /github/discoverable-repos``, ``GET /github/repos``,
    ``GET /gitlab/discoverable-projects``). To a key with an allowlist, only the registry credentials that are its own
    (:func:`key_owns_credential`): never one another repository, an owner or the deployment uses, nor the
    environment's tokens, so it lists nothing with a credential it may not use. Every account, the environment's
    included, for a caller without an allowlist."""
    st = _state(request)
    repo, secrets = getattr(st, "credentials_repo", None), getattr(st, "secrets_provider", None)
    if restricted_key_name(request) is None:
        return await forge_credential_entries(repo, secrets, st.config, forge)

    async def own(row: Mapping[str, Any]) -> bool:
        return await key_owns_credential(request, row)

    return await forge_credential_entries(repo, secrets, st.config, forge, keep=own, with_env=False)


async def _refuse_unless_own(request: Request, standing: str, credential_id: str, *, action: str) -> None:
    """Refuse ``action`` on a credential that is not the key's: one used beyond its list as the deployment's (403),
    one it may not see as a credential that does not exist (404), the refusal logged and audited either way."""
    if standing == BEYOND:
        await enforce_deployment_allowlist(request, action=action)
    if standing == HIDDEN:
        await answer_as_missing(request, f"credential {credential_id}", _MISSING, action=action)


async def _refuse_beyond_allowlist(request: Request, credential_id: str, *, action: str) -> None:
    """:func:`_refuse_unless_own` read without holding the row: for a check that stands before a slow step, a
    forge's answer; the write that follows checks again (:func:`_held`)."""
    if restricted_key_name(request) is None:
        return
    repo = _state(request).credentials_repo
    row = await repo.get(credential_id)
    if row is not None:
        held = Held(row.get("created_by_key_id"), await repo.holders(credential_id))
        await _refuse_unless_own(request, await _standing(request, held), credential_id, action=action)


@asynccontextmanager
async def _held(request: Request, credential_id: str, *, action: str) -> AsyncIterator[Any]:
    """For a key with an allowlist, the connection of a transaction holding the credential's row, refused first as
    :func:`_refuse_unless_own` refuses: who uses it cannot change between the check and the write made on the
    connection yielded. Without an allowlist there is nothing to check, and None: the write takes the pool."""
    if restricted_key_name(request) is None:
        yield None
        return
    async with _state(request).credentials_repo.held([credential_id]) as (conn, taken):
        if credential_id in taken:
            await _refuse_unless_own(
                request, await _standing(request, taken[credential_id]), credential_id, action=action
            )
        yield conn


def _on(conn: Any) -> dict[str, Any]:
    """The ``conn`` a repository write takes, when :func:`_held` holds the credential's row."""
    return {} if conn is None else {"conn": conn}


_BIND = "bind a credential"


async def _not_there(request: Request, credential_id: str) -> NoReturn:
    """Answer a bind of a credential the key may not see as a bind of one that does not exist, in
    :meth:`replace_bindings`' own words, the refusal logged and audited."""
    await record_refusal(request, f"credential {credential_id}", _BIND)
    raise BindingValidationError(f"credential {credential_id!r} does not exist")


async def _bind_check(request: Request) -> dict[str, Any]:
    """For a key with an allowlist, what :meth:`replace_bindings` awaits: ``hidden``, at the step that finds each
    bound credential exists, so one the key may not see answers as a missing one whatever else is wrong with the
    bindings, the refusal logged and audited; and ``check``, with their rows held: a credential not the key's own is
    not its to bind, even to its own repository. Nothing to pass for a caller without an allowlist."""
    if restricted_key_name(request) is None:
        return {}
    repo = _state(request).credentials_repo

    async def hidden(row: dict[str, Any]) -> bool:
        cid = str(row["id"])
        if await _standing(request, Held(row.get("created_by_key_id"), await repo.holders(cid))) != HIDDEN:
            return False
        await record_refusal(request, f"credential {cid}", _BIND)
        return True

    async def check(taken: dict[str, Held]) -> None:
        for cid, held in taken.items():
            standing = await _standing(request, held)
            if standing == HIDDEN:
                await _not_there(request, cid)
            if standing == BEYOND:
                await enforce_deployment_allowlist(request, action="bind a credential used beyond its repositories")

    return {"check": check, "hidden": hidden}


@router.post(
    "/credentials/import-env",
    dependencies=[require_admin, deployment_writes("import the deployment's credentials")],
)
async def import_env(req: ImportEnvRequest, request: Request) -> dict[str, list[str]]:
    st = _state(request)
    report = await import_from_env(
        st.credentials_repo, st.secrets_provider, st.config, replace=req.replace, actor=request_actor(request)
    )
    await _audit(request, "credential.imported", report.as_dict())
    await _refresh_scrub_set(request)
    return report.as_dict()


@router.post(
    "/credentials/xai/device-login",
    response_model=XaiDeviceLoginStarted,
    # The account it signs in is bound for every repository's jobs.
    dependencies=[require_admin, deployment_writes("sign in the deployment's model account")],
)
async def start_xai_device_login(req: XaiDeviceLoginStart, request: Request) -> XaiDeviceLoginStarted:
    """RFC 8628. ``device_code`` stays in ``app.state.xai_device_logins``."""
    from embry0.execution.xai_device_login import XAI_DEVICE_CLIENT_ID, XaiDeviceLogin, XaiDeviceLoginError

    st = _state(request)
    http = httpx.AsyncClient(timeout=30.0)
    stored = False
    try:
        login = XaiDeviceLogin(http)
        started = await login.start(XAI_DEVICE_CLIENT_ID)
        device_code = str(started.get("device_code") or "")
        user_code = str(started.get("user_code") or "")
        verification = str(started.get("verification_uri_complete") or "")
        if not device_code or not user_code or not verification:
            raise HTTPException(status_code=400, detail="error")
        try:
            expires_in = int(started.get("expires_in") or 0)
        except (TypeError, ValueError):
            expires_in = 0
        try:
            interval = int(started.get("interval") or 5)
        except (TypeError, ValueError):
            interval = 5
        logins = _device_logins(st)
        login_id = secrets.token_urlsafe(16)
        while login_id in logins:
            login_id = secrets.token_urlsafe(16)
        expires_at = datetime.now(UTC) + timedelta(seconds=max(expires_in, 0))
        logins[login_id] = {
            "label": req.label,
            "device_code": device_code,
            "expires_at": expires_at,
            "login": login,
            "http": http,
        }
        stored = True
        return XaiDeviceLoginStarted(
            login_id=login_id,
            verification_uri_complete=verification,
            user_code=user_code,
            expires_at=expires_at,
            interval=interval,
        )
    except XaiDeviceLoginError as exc:
        raise _device_login_http(exc.reason) from None
    finally:
        if not stored:
            await http.aclose()


@router.get(
    "/credentials/xai/device-login/{login_id}",
    response_model=XaiDeviceLoginPoll,
    response_model_exclude_none=True,
    dependencies=[require_admin],
)
async def poll_xai_device_login(login_id: str, request: Request) -> XaiDeviceLoginPoll:
    from embry0.execution.xai_device_login import XaiDeviceLoginError, _pin_xai

    # A read that writes: the finished login stores a credential bound for every repository's jobs. Refused before the
    # login is looked up, so the answer is the same whether it exists.
    await enforce_deployment_allowlist(request, action="sign in the deployment's model account")
    st = _state(request)
    pending = _device_logins(st).get(login_id)
    if pending is None:
        raise HTTPException(status_code=404, detail="device login not found")
    if datetime.now(UTC) >= pending["expires_at"]:
        await _drop_device_login(st, login_id)
        return XaiDeviceLoginPoll(status="expired")
    try:
        result = await pending["login"].poll(pending["device_code"])
    except XaiDeviceLoginError as exc:
        await _drop_device_login(st, login_id)
        raise _device_login_http(exc.reason) from None
    if result.get("status") == "pending":
        return XaiDeviceLoginPoll(status="pending")
    refresh = str(result.get("refresh_token") or "")
    client_id = str(result.get("client_id") or "")
    token_endpoint = str(result.get("token_endpoint") or "")
    if not refresh or not client_id or not token_endpoint:
        await _drop_device_login(st, login_id)
        raise HTTPException(status_code=400, detail="error")
    try:
        # The refresher will POST this URL later. Refuse anything off x.ai.
        _pin_xai(token_endpoint)
    except XaiDeviceLoginError as exc:
        await _drop_device_login(st, login_id)
        raise _device_login_http(exc.reason) from None
    label = str(pending["label"])
    await _drop_device_login(st, login_id)
    register_known_secrets([refresh])
    try:
        row = await st.credentials_repo.create(
            kind="llm_oauth",
            provider="xai",
            host=default_host("xai"),
            label=label,
            secret_ciphertext=await st.secrets_provider.encrypt(_xai_oauth_secret(refresh, client_id, token_endpoint)),
            masked_preview=masked_preview(refresh),
            created_by=request_actor(request),
            created_by_key_id=_creating_key(request),
        )
    except asyncpg.UniqueViolationError:
        raise HTTPException(status_code=409, detail=f"a xai credential labelled {label!r} already exists") from None
    await _audit(
        request,
        "credential.created",
        {"credential_id": row["id"], "provider": "xai", "kind": "llm_oauth", "label": label},
    )
    existing = await st.credentials_repo.bindings_for_scope("global", "")
    # replace_bindings deletes every binding of the scope, so the existing list goes back in.
    if not any(b.get("role") == "llm" and b.get("provider") == "xai" for b in existing):
        keep = [
            {
                "credential_id": b["credential_id"],
                "role": b["role"],
                "pinned": bool(b.get("pinned", False)),
                "priority": int(b.get("priority") or 0),
            }
            for b in existing
        ]
        await st.credentials_repo.replace_bindings(
            "global",
            "",
            [*keep, {"credential_id": row["id"], "role": "llm", "pinned": False, "priority": 0}],
            created_by=request_actor(request),
        )
        await _audit(
            request,
            "credential.bound",
            {
                "scope_kind": "global",
                "scope_value": "",
                "credential_ids": [b["credential_id"] for b in keep] + [row["id"]],
            },
        )
    await _refresh_scrub_set(request)
    return XaiDeviceLoginPoll(status="done", credential=await _out_with_count(request, row))


@router.put("/credentials/{credential_id}", response_model=CredentialOut, dependencies=[require_admin])
async def update_credential(credential_id: str, req: CredentialUpdate, request: Request) -> CredentialOut:
    repo = _state(request).credentials_repo
    # #440: an author field present in the body is written, null included
    # (null clears it back to branding); an omitted one is kept.
    author = req.model_dump(include={"git_author_name", "git_author_email"}, exclude_unset=True)
    try:
        async with _held(request, credential_id, action="change a credential") as conn:
            row = await repo.update_meta(credential_id, label=req.label, **_on(conn), **author)
            if row is None:
                raise HTTPException(status_code=404, detail="credential not found")
            if req.status is not None:
                row = await repo.set_status(credential_id, req.status, **_on(conn))
    except asyncpg.UniqueViolationError:
        raise HTTPException(status_code=409, detail=f"a credential labelled {req.label!r} already exists") from None
    if req.status is not None:
        await _audit(request, "credential.status_changed", {"credential_id": credential_id, "status": req.status})
    meta_fields = sorted([*author, *(["label"] if req.label is not None else [])])
    if meta_fields:
        await _audit(request, "credential.updated", {"credential_id": credential_id, "fields": meta_fields})
    await _refresh_scrub_set(request)
    return await _out_with_count(request, row)


@router.post(
    "/credentials/{credential_id}/rotate",
    response_model=CredentialOut,
    # The new secret joins the deployment's scrub set, as a new credential's does.
    dependencies=[require_admin, deployment_writes("rotate a credential")],
)
async def rotate_credential(credential_id: str, req: CredentialRotate, request: Request) -> CredentialOut:
    st = _state(request)
    current = await st.credentials_repo.get(credential_id)
    if current is None:
        raise HTTPException(status_code=404, detail="credential not found")
    secret = req.secret
    try:
        # The schema let a PEM text through: only a bot_app takes one, and every other kind one line.
        secret = app_secret(secret) if current["kind"] == "bot_app" else one_line_secret(secret)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=f"secret: {exc}") from None
    secret_ciphertext = await st.secrets_provider.encrypt(secret)
    row = await st.credentials_repo.rotate(
        credential_id, secret_ciphertext=secret_ciphertext, masked_preview=masked_preview(secret)
    )
    if row is None:
        raise HTTPException(status_code=404, detail="credential not found")
    await _audit(request, "credential.rotated", {"credential_id": credential_id})
    await _refresh_scrub_set(request)
    return await _out_with_count(request, row)


_PROBE_STATUS = re.compile(r"HTTP \d{3}")
# Status words probe_llm_secret returns. Anything else in an exception can quote the secret.
_SAFE_PROBE_REASONS = frozenset({"unauthorized", "entitlement_refused", "unreachable", "not_configured", "error"})


async def _probe_login(secret: str, provider: str, config: Any) -> str:
    """Ask the forge who this token is. Raises RuntimeError with the status on rejection."""
    client: Any
    if provider == "gitlab":
        from embry0.execution.gitlab_client import GitLabClient
        from embry0.execution.tls import load_ca_pem

        client = GitLabClient(
            default_token=secret,
            gitlab_url=str(config.gitlab_url),
            ca_pem=load_ca_pem(str(getattr(config, "gitlab_ca_bundle", "") or "")),
            max_attempts=1,
            owner_env_tokens=False,
        )
        field = "username"
    else:
        from embry0.execution.github_client import GitHubClient

        client = GitHubClient(default_token=secret, max_attempts=1, owner_env_tokens=False)
        field = "login"
    resp = await client.get("/user")
    if resp.status_code != 200:
        raise RuntimeError(f"HTTP {resp.status_code}")
    return str(resp.json().get(field) or "")


@router.post("/credentials/{credential_id}/verify", response_model=CredentialOut, dependencies=[require_admin])
async def verify_credential(credential_id: str, request: Request) -> CredentialOut:
    await _refuse_beyond_allowlist(request, credential_id, action="verify a credential")
    st = _state(request)
    row = await st.credentials_repo.get(credential_id)
    if row is None:
        raise HTTPException(status_code=404, detail="credential not found")
    if row["kind"] not in ("forge_token", "llm_api_key", "llm_oauth"):
        raise HTTPException(
            status_code=422, detail="only forge tokens and llm accounts can be verified in this release"
        )
    if row["kind"] in ("llm_api_key", "llm_oauth"):
        from embry0.services.credentials.providers import llm_provider_refusal

        # A provider the catalogue no longer lists, or no longer enables: nothing to probe it with, and no answer
        # from it to report as a rejection.
        refusal = llm_provider_refusal(str(row["provider"]))
        if refusal is not None:
            raise HTTPException(status_code=422, detail=f"this credential cannot be verified: {refusal}")
    if row["provider"] == "xai" and row["kind"] == "llm_oauth":
        registry = getattr(request.app.state, "xai_refresher_registry", None)
        if registry is None:
            raise HTTPException(
                status_code=422,
                detail="xAI llm_oauth verify needs the token refresher, which is not wired yet",
            )
        secret = ""
    else:
        registry = None
        try:
            secret = await st.secrets_provider.decrypt(row["secret_ciphertext"])
        except InvalidToken:
            raise HTTPException(
                status_code=409, detail="credential cannot be decrypted (decryption_failed); rotate it"
            ) from None
    try:
        if registry is not None:
            # The row holds the refresh payload. Probe with the minted access token.
            secret = (await registry.refresh_credential(credential_id)).token
        if row["kind"] == "forge_token":
            login = await _probe_login(secret, row["provider"], st.config)
        else:
            from embry0.services.provider_probe import STATUS_OK, probe_llm_secret

            base_url = str((row.get("metadata") or {}).get("base_url") or "")
            check = await probe_llm_secret(row["provider"], row["kind"], secret, base_url=base_url)
            if check.status != STATUS_OK:
                raise RuntimeError(check.status)
            login = "ok"
    except Exception as exc:  # noqa: BLE001
        # Never str(exc): transport and protocol errors quote the request, and so the token.
        # Only the probe's own "HTTP <status>" or a known status word is safe to show.
        text = str(exc) if isinstance(exc, RuntimeError) else ""
        matched = _PROBE_STATUS.fullmatch(text)
        reason = matched.group(0) if matched else (text if text in _SAFE_PROBE_REASONS else type(exc).__name__)
        raise HTTPException(status_code=502, detail=f"{row['provider']} rejected the token: {reason}") from None
    async with _held(request, credential_id, action="verify a credential") as conn:
        await st.credentials_repo.set_verified_login(credential_id, login, **_on(conn))
    await _audit(request, "credential.verified", {"credential_id": credential_id, "login": login})
    fresh = await st.credentials_repo.get(credential_id)
    return await _out_with_count(request, fresh)


@router.delete("/credentials/{credential_id}", status_code=204, dependencies=[require_admin])
async def delete_credential(credential_id: str, request: Request) -> Response:
    try:
        async with _held(request, credential_id, action="delete a credential") as conn:
            deleted = await _state(request).credentials_repo.delete(credential_id, **_on(conn))
    except CredentialBoundError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
    if not deleted:
        raise HTTPException(status_code=404, detail="credential not found")
    await _audit(request, "credential.deleted", {"credential_id": credential_id})
    await _refresh_scrub_set(request)
    return Response(status_code=204)


@router.get("/repos/{full_repo:repo}/-/credentials")
async def get_repo_credentials(full_repo: str, request: Request) -> dict[str, Any]:
    st = _state(request)
    full_repo = _repo_path(full_repo)
    scope_value = full_repo.lower()
    if not key_covers(request, full_repo):
        # A repository the caller's key does not cover has nothing bound to it, and nothing is resolved for it: what
        # it would fall back to is its owner's and the deployment's, not the key's (embry0.api.repository_reads).
        return {"repo": scope_value, "bindings": [], "effective": {}}
    bindings = await st.credentials_repo.bindings_for_scope("repo", scope_value)
    # To a key with an allowlist, a step at the host's, the global pool's or the environment's names no credential.
    read = await scopes_read(request, full_repo)
    effective: dict[str, Any] = {}
    try:
        r = await st.credential_resolver.resolve_forge(scope_value, await st.repos_repo.forge_for(full_repo))
        effective["forge"] = resolution_shown(
            {"id": r.id, "label": r.label, "provider": r.provider, "source": r.source, "trace": list(r.trace)}, read
        )
    except (CredentialMissingError, CredentialUnavailableError, UnregisteredRepoError) as exc:
        effective["forge"] = {"error": error_shown(exc, read)}
    verify = await _effective_verify(st, full_repo, read)
    if verify is not None:
        effective["verify"] = verify
    llm: dict[str, Any] = {}
    # A model account its owner or the global pool binds is one a job here may run with: the caller's to choose.
    llm_read = model_scopes(read)
    for provider in llm_providers():
        try:
            resolved = await st.credential_resolver.resolve_llm(scope_value, provider)
        except (CredentialMissingError, CredentialUnavailableError) as exc:
            # A provider nothing resolves is left out, as is, to a key with an allowlist, one whose pinned account of
            # a scope it does not read cannot be used.
            if not as_missing(exc, llm_read):
                llm[provider] = {"error": error_shown(exc, llm_read)}
            continue
        llm[provider] = resolution_shown(
            {
                "id": resolved.id,
                "label": resolved.label,
                "provider": resolved.provider,
                "host": resolved.host,
                "source": resolved.source,
                "trace": list(resolved.trace),
            },
            llm_read,
        )
    if llm:
        effective["llm"] = llm
    return {"repo": scope_value, "bindings": await _bindings_view(request, bindings), "effective": effective}


async def _effective_verify(st: Any, full_repo: str, read: Read) -> dict[str, Any] | None:
    """The verify credential ``full_repo`` resolves (spec 2026-12-10, section 6), as a reader of ``read`` sees it;
    None when nothing resolves, as a model provider nothing resolves is left out: most repositories run no
    verification runs, and a verify credential is never the deployment's."""
    try:
        forge = await st.repos_repo.forge_for(full_repo)
        resolved = await st.credential_resolver.resolve_verify(full_repo.lower(), forge)
    except UnregisteredRepoError:
        return None
    except (CredentialMissingError, CredentialUnavailableError) as exc:
        return None if as_missing(exc, read) else {"error": error_shown(exc, read)}
    view = {
        "id": resolved.id,
        "label": resolved.label,
        "provider": resolved.provider,
        "source": resolved.source,
        "trace": list(resolved.trace),
    }
    return resolution_shown(view, read)


@router.put("/repos/{full_repo:repo}/-/credentials", dependencies=[require_admin])
async def set_repo_credentials(full_repo: str, req: BindingsSet, request: Request) -> dict[str, Any]:
    st = _state(request)
    full_repo = _repo_path(full_repo)
    await enforce_repo_allowlist(request, full_repo, action="bind credentials to a repository")
    from embry0.workflows.verification_runs.config import is_verify_repository

    if await is_verify_repository(getattr(request.app.state, "settings", None), full_repo):
        # Binding would register it as a job's repository (spec 2026-12-10, section 17). Clearing what it holds (bound
        # before a layer named it) registers nothing, so an empty list is taken.
        if req.bindings:
            raise HTTPException(
                status_code=422,
                detail=(
                    f"{full_repo} is a verify repository (a verification_runs section names it workflow_repository): "
                    "bind its verify credential at the repository it verifies, or that repository's owner; an empty "
                    "list clears what it holds"
                ),
            )
        known = await st.repos_repo.get(full_repo)
        await bind_repo_credentials(
            request, full_repo, [], repo_forge=str((known or {}).get("forge") or "github"), actor=request_actor(request)
        )
        return await get_repo_credentials(full_repo, request)
    row = await st.repos_repo.get(full_repo)
    if row is None:
        try:
            row = await st.repos_repo.register(full_repo)  # same auto-registration the QA config write does
        except ValueError as exc:  # DEFAULT_FORGE empty: the repo needs an explicit forge first
            raise HTTPException(status_code=422, detail=str(exc)) from None
    try:
        await bind_repo_credentials(
            request,
            full_repo,
            [b.model_dump() for b in req.bindings],
            repo_forge=row["forge"],
            actor=request_actor(request),
        )
    except BindingValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    return await get_repo_credentials(full_repo, request)


async def bind_repo_credentials(
    request: Request, full_repo: str, bindings: list[dict[str, Any]], *, repo_forge: str, actor: str
) -> None:
    """Replace one repository's credential bindings, audit it and drop the
    resolver's cache.

    The one path a repository binding takes: this API, and a webhook delivery
    that auto-registers a repository under an organization (ADR 0012). Raises
    :class:`BindingValidationError`, having written nothing, when a binding
    does not fit the repository.
    """
    scope_value = full_repo.lower()
    st = _state(request)
    await st.credentials_repo.replace_bindings(
        "repo",
        scope_value,
        bindings,
        created_by=actor,
        repo_forge=repo_forge,
        **await _bind_check(request),
    )
    await emit_audit(
        st.db,
        "credential.bound",
        actor=actor,
        details={
            "scope_kind": "repo",
            "scope_value": scope_value,
            "credential_ids": [b["credential_id"] for b in bindings],
        },
        audit_log_path=st.config.audit_log_path,
    )
    _invalidate_resolver(request)
