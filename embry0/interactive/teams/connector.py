"""The thin Bot Connector client (spec 2026-12-10, sections 7.3 and 7.6, D8).

No SDK: the documented REST calls over ``httpx``.

**Tokens.** The client-credentials grant against the app's tenant, for the
Connector's scope or Graph's (:data:`CONNECTOR_SCOPE`, :data:`GRAPH_SCOPE`),
with the app's client secret or, preferred, a client assertion signed with its
certificate (PS256, ``x5t#S256``). Each token is kept, per scope, until five
minutes before it expires. The credential is read again for each new token, so
a rotation needs no restart. A token the service rejects (401) is dropped. A
token response that is not what the identity platform sends is a failure to
retry, like any other.

**Calls.** Create a personal conversation, send an activity (its id is the
message's), update one, and look up a member. ``serviceUrl`` always comes
from the stored conversation, and each request is built from its parsed parts
(:func:`~embry0.interactive.teams.verifier.bot_framework_url`), never from the
string itself, with each id checked whole first
(:func:`~embry0.interactive.teams.verifier.platform_id_allowed`): the bot's
token goes only to a Bot Framework service URL.

**Errors**, as the outbox reads them (:mod:`embry0.interactive.channel`):

- 429, 412, 502, 504 and any other 5xx, a token the service rejected, a token
  that could not be had, and a call that could not connect:
  :class:`~embry0.interactive.channel.RetryLater`, with the ``Retry-After``
  the service named, in seconds or as a date, at most an hour; a value that is
  neither leaves the outbox's own backoff;
- 403 ``MessageWritesBlocked`` (the person blocked or removed the app):
  :class:`~embry0.interactive.channel.Undeliverable`, and so is a
  ``serviceUrl`` that is not a Bot Framework service URL, or a conversation id
  that is not a platform id;
- 413 or ``MessageSizeTooBig``: :class:`~embry0.interactive.channel.TooLarge`;
- any other refusal: :class:`~embry0.interactive.channel.ChannelError`.

No message here repeats a token or a secret.
"""

from __future__ import annotations

import math
import time
import uuid
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import UTC
from email.utils import parsedate_to_datetime
from typing import Any, Final

import httpx
import structlog
from joserfc import jwt
from joserfc.jwk import RSAKey

from embry0.interactive.channel import ChannelError, RetryLater, TooLarge, Undeliverable
from embry0.interactive.teams.credential import BotCredential, BotNotConfigured
from embry0.interactive.teams.verifier import bot_framework_url, platform_id_allowed

logger = structlog.get_logger(__name__)

#: The scope of a token for the Bot Connector service.
CONNECTOR_SCOPE: Final = "https://api.botframework.com/.default"
#: The scope of a token for Microsoft Graph (the installer's).
GRAPH_SCOPE: Final = "https://graph.microsoft.com/.default"
#: A token is asked for again this many seconds before it expires.
TOKEN_EARLY_SECONDS: Final = 300
#: How long a client assertion is valid.
ASSERTION_SECONDS: Final = 600
#: The algorithm a certificate's client assertion is signed with: PS256, with the certificate's SHA-256 thumbprint in
#: ``x5t#S256``, as Microsoft's "Microsoft identity platform application authentication certificate credentials"
#: (https://learn.microsoft.com/en-us/entra/identity-platform/certificate-credentials) specifies.
ASSERTION_ALGORITHM: Final = "PS256"
#: The longest wait a ``Retry-After`` is taken for; a longer one is cut to it.
RETRY_AFTER_MAX_SECONDS: Final = 3600.0
#: The longest a token is kept, whatever lifetime its response names.
TOKEN_MAX_SECONDS: Final = 24 * 3600.0
#: The statuses that mean "try again later", beside every other 5xx (Microsoft's rate-limit guidance).
RETRY_STATUSES: Final = frozenset({429, 412, 502, 504})
#: How long one call may take.
CALL_TIMEOUT_SECONDS: Final = 20.0


def token_url(tenant_id: str) -> str:
    return f"https://login.microsoftonline.com/{tenant_id}/oauth2/v2.0/token"


def client_assertion(credential: BotCredential, *, now: float) -> str:
    """A client assertion for ``credential``'s certificate: PS256 (:data:`ASSERTION_ALGORITHM`), its thumbprint in
    ``x5t#S256``, for the tenant's token endpoint."""
    secret = credential.secret
    if not secret.private_key_pem:
        raise ValueError("a client secret signs no assertion")
    key = RSAKey.import_key(secret.private_key_pem)
    header = {"alg": ASSERTION_ALGORITHM, "typ": "JWT", "x5t#S256": secret.certificate_thumbprint}
    claims = {
        "aud": token_url(credential.tenant_id),
        "iss": credential.app_id,
        "sub": credential.app_id,
        "jti": uuid.uuid4().hex,
        "nbf": int(now),
        "iat": int(now),
        "exp": int(now) + ASSERTION_SECONDS,
    }
    return jwt.encode(header, claims, key, algorithms=[ASSERTION_ALGORITHM])


def retry_after_seconds(value: str | None, *, now: float) -> float | None:
    """``Retry-After`` in seconds, at most :data:`RETRY_AFTER_MAX_SECONDS`: ASCII digits, or an HTTP date from now.
    None when there is none or it is neither, so the outbox's own backoff applies."""
    if not value:
        return None
    text = value.strip()
    if not text.isascii() or len(text) > 64:
        return None
    if text.isdecimal():
        return min(float(int(text)), RETRY_AFTER_MAX_SECONDS)
    try:
        when = parsedate_to_datetime(text)
        if when.tzinfo is None:
            when = when.replace(tzinfo=UTC)
        wait = when.timestamp() - now
    except (TypeError, ValueError, OverflowError, OSError, IndexError):
        return None
    return min(max(0.0, wait), RETRY_AFTER_MAX_SECONDS)


def _lifetime(value: Any) -> float | None:
    """A token response's ``expires_in``: a number, or a string of digits, of seconds, at most
    :data:`TOKEN_MAX_SECONDS`; None for anything else."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        # An int of any size, bounded before it becomes a float: one past 1e308 would not convert.
        return float(min(value, int(TOKEN_MAX_SECONDS))) if value > 0 else None
    if isinstance(value, float):
        return min(value, TOKEN_MAX_SECONDS) if math.isfinite(value) and value > 0 else None
    if isinstance(value, str) and value.isascii() and value.isdecimal() and len(value) <= 9:
        seconds = float(value)
        return min(seconds, TOKEN_MAX_SECONDS) if seconds > 0 else None
    return None


@dataclass
class _Token:
    value: str
    expires_at: float


class TokenProvider:
    """Tokens for the bot, one per scope, kept until five minutes before they expire."""

    def __init__(
        self,
        http: httpx.AsyncClient,
        credential: Callable[[], Awaitable[BotCredential]],
        *,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._http = http
        self._credential = credential
        self._clock = clock
        self._tokens: dict[str, _Token] = {}

    def forget(self, scope: str) -> None:
        """Drop the token kept for ``scope``: the service rejected it."""
        self._tokens.pop(scope, None)

    async def token(self, scope: str) -> str:
        kept = self._tokens.get(scope)
        now = self._clock()
        if kept is not None and now < kept.expires_at - TOKEN_EARLY_SECONDS:
            return kept.value
        try:
            credential = await self._credential()
        except BotNotConfigured as exc:
            raise RetryLater(f"the Teams bot is not set up: {exc}") from None
        form = {"grant_type": "client_credentials", "client_id": credential.app_id, "scope": scope}
        if credential.secret.client_secret is not None:
            form["client_secret"] = credential.secret.client_secret
        else:
            form["client_assertion_type"] = "urn:ietf:params:oauth:client-assertion-type:jwt-bearer"
            form["client_assertion"] = client_assertion(credential, now=now)
        try:
            response = await self._http.post(token_url(credential.tenant_id), data=form, timeout=CALL_TIMEOUT_SECONDS)
        except (httpx.HTTPError, httpx.InvalidURL, UnicodeError) as exc:
            logger.warning("teams_token_failed", scope=scope, reason=type(exc).__name__)
            raise RetryLater(f"the token request could not be made ({type(exc).__name__})") from None
        if response.status_code != 200:
            logger.warning("teams_token_failed", scope=scope, status=response.status_code)
            raise RetryLater(f"the token request answered HTTP {response.status_code}")
        try:
            body = response.json()
        except ValueError:
            body = None
        value = body.get("access_token") if isinstance(body, Mapping) else None
        lifetime = _lifetime(body.get("expires_in")) if isinstance(body, Mapping) else None
        if not isinstance(value, str) or not value or lifetime is None:
            logger.warning("teams_token_failed", scope=scope, status=200, reason="malformed_response")
            raise RetryLater("the token response is not one the identity platform sends")
        self._tokens[scope] = _Token(value=value, expires_at=now + lifetime)
        return value


def _error_code(response: httpx.Response) -> str:
    try:
        body = response.json()
    except ValueError:
        return ""
    error = body.get("error") if isinstance(body, Mapping) else None
    return str(error.get("code") or "") if isinstance(error, Mapping) else ""


class ConnectorClient:
    """The Bot Connector's REST calls the Teams channel makes."""

    def __init__(self, http: httpx.AsyncClient, tokens: TokenProvider, *, clock: Callable[[], float] = time.time):
        self._http = http
        self._tokens = tokens
        self._clock = clock

    async def send(self, service_url: str, conversation_id: str, activity: Mapping[str, Any]) -> str:
        """Post ``activity`` to the conversation; the id the service gave the message."""
        body = await self._call("POST", service_url, conversation_id, "/activities", activity)
        activity_id = str(body.get("id") or "")
        if not activity_id:
            raise ChannelError("the service gave the message no id")
        return activity_id

    async def update(
        self, service_url: str, conversation_id: str, activity_id: str, activity: Mapping[str, Any]
    ) -> None:
        if not platform_id_allowed(activity_id):
            raise ChannelError("the message id is not one the service writes")
        await self._call(
            "PUT", service_url, conversation_id, f"/activities/{activity_id}", dict(activity, id=activity_id)
        )

    async def create_personal_conversation(self, service_url: str, *, bot_id: str, user_id: str, tenant_id: str) -> str:
        """A personal conversation with ``user_id`` (an Entra object id); its id. Only for a person whose app is
        installed and whose conversation id was lost."""
        body = await self._call(
            "POST",
            service_url,
            None,
            "",
            {
                "bot": {"id": f"28:{bot_id}"},
                "members": [{"id": user_id}],
                "tenantId": tenant_id,
                "channelData": {"tenant": {"id": tenant_id}},
                "isGroup": False,
            },
        )
        conversation_id = str(body.get("id") or "")
        if not platform_id_allowed(conversation_id):
            raise ChannelError("the service gave no conversation id")
        return conversation_id

    async def member(self, service_url: str, conversation_id: str, user_id: str) -> Mapping[str, Any]:
        """A member of the conversation, with their ``email`` and ``userPrincipalName``."""
        if not platform_id_allowed(user_id):
            raise ChannelError("the user id is not one the service writes")
        return await self._call("GET", service_url, conversation_id, f"/members/{user_id}", None)

    async def _call(
        self,
        method: str,
        service_url: str,
        conversation_id: str | None,
        suffix: str,
        body: Mapping[str, Any] | None,
    ) -> Mapping[str, Any]:
        """``method`` on ``{serviceUrl}/v3/conversations[/{conversation_id}]{suffix}``, the service URL rebuilt from
        its parsed parts. It and the conversation id are checked whole before anything is sent, a token request
        included."""
        base = bot_framework_url(service_url)
        if base is None:
            raise Undeliverable("the conversation's serviceUrl is not a Bot Framework service URL")
        path = "v3/conversations"
        if conversation_id is not None:
            if not platform_id_allowed(conversation_id):
                raise Undeliverable("the conversation id is not one Teams writes")
            path += f"/{conversation_id}"
        token = await self._tokens.token(CONNECTOR_SCOPE)
        url = base + path + suffix
        try:
            response = await self._http.request(
                method,
                url,
                json=body,
                headers={"Authorization": f"Bearer {token}"},
                timeout=CALL_TIMEOUT_SECONDS,
            )
        except (httpx.HTTPError, httpx.InvalidURL, UnicodeError) as exc:
            raise RetryLater(f"the call could not be made ({type(exc).__name__})") from None
        status = response.status_code
        if 200 <= status < 300:
            try:
                parsed = response.json() if response.content else {}
            except ValueError:
                parsed = {}
            return parsed if isinstance(parsed, Mapping) else {}
        code = _error_code(response)
        if status == 401:
            self._tokens.forget(CONNECTOR_SCOPE)
            raise RetryLater("the service rejected the bot's token")
        if status in RETRY_STATUSES or status >= 500:
            after = retry_after_seconds(response.headers.get("Retry-After"), now=self._clock())
            raise RetryLater(f"HTTP {status}{f' {code}' if code else ''}", retry_after=after)
        if status == 403 and code == "MessageWritesBlocked":
            raise Undeliverable("MessageWritesBlocked")
        if status == 413 or code == "MessageSizeTooBig":
            raise TooLarge("MessageSizeTooBig")
        raise ChannelError(f"HTTP {status}{f' {code}' if code else ''}")
