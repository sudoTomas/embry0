"""Authenticating each request the Bot Connector service sends (spec 2026-12-10, section 7.2).

Every rule of Microsoft's "Authenticate requests from the Bot Connector
service" holds, in this order, and a request that breaks one is refused with
its status and a reason (``Refused.reason``, one of :data:`REASONS`, the
label a refusal is counted under):

1. ``Authorization: Bearer <JWT>`` is present: 401 ``no_token``.
2. The token is signed by a key of the set the OpenID metadata names, with an
   RSA algorithm the metadata lists: 401 ``signature``.
3. ``iss`` is the Bot Framework's: 401 ``issuer``.
4. ``aud`` is the configured app id: 401 ``audience``.
5. ``exp`` holds, and ``nbf`` when the token has one, with five minutes of clock skew: 401 ``expired``.
6. The token's ``serviceUrl`` claim is the activity's ``serviceUrl``: 401 ``service_url``.
7. The signing key's endorsements include the activity's channel, Teams: 403 ``endorsement``.
8. The activity's tenant (``channelData.tenant.id``) is the configured tenant: 403 ``tenant``.
9. The activity's ``serviceUrl`` is a Bot Framework service URL (:func:`bot_framework_url`): 403 ``service_url``.
   The bot sends its own token there, so a forged one would leak it.
10. The conversation id is a platform id (:func:`platform_id_allowed`), since it becomes part of a URL path: 403
    ``conversation``.

A deployment with no app id or tenant configured refuses every request (403
``not_configured``), a request that arrives before any key could be read is
refused with 503 ``keys_unavailable``, and one that arrives while the
configuration cannot be read with 503 ``configuration_unavailable``.

Rules 1 to 5 need only the token: :meth:`BotFrameworkVerifier.authenticate`
checks them before a caller reads the request's body, and
:meth:`BotFrameworkVerifier.check_activity` then checks 6 to 10 against the
activity. :meth:`BotFrameworkVerifier.verify` is both.

**The keys** are read from the metadata's ``jwks_uri``, one read at a time
(concurrent requests wait for that read or use the keys already held), and
again for a key id the set lacks, at most once a minute, and every 24 hours.
A read that fails keeps the keys already held and is not tried again for a
minute, doubling with each failure in a row up to 15 minutes; held keys
serve until they are :data:`KEY_HARD_MAX_AGE_SECONDS` old. So however many
requests arrive, the keys are read at most once per window.

There is no bypass: Microsoft's guidance is that an implementer must not
expose a way to switch this off, so nothing does. A test injects its own key
set through ``fetch``; it cannot make a check pass.
"""

from __future__ import annotations

import asyncio
import base64
import json
import re
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, replace
from typing import Any, Final
from urllib.parse import urlsplit

import httpx
import structlog
from joserfc import jwt
from joserfc.errors import JoseError
from joserfc.jwk import RSAKey

from embry0.interactive.channel import VerifiedRequest

logger = structlog.get_logger(__name__)

#: Where the Bot Framework publishes its signing keys' location and algorithms.
OPENID_METADATA_URL: Final = "https://login.botframework.com/v1/.well-known/openidconfiguration"
#: The issuer of every token the Bot Connector service sends.
ISSUER: Final = "https://api.botframework.com"
#: The channel id of Microsoft Teams, which a signing key must be endorsed for.
TEAMS_CHANNEL: Final = "msteams"
#: The algorithms a token may be signed with, of those the metadata lists: RSA signatures only.
RSA_ALGORITHMS: Final = frozenset({"RS256", "RS384", "RS512"})
#: How far ``exp`` and ``nbf`` may be off.
CLOCK_SKEW_SECONDS: Final = 300
#: The least time between two reads of the keys, after one that succeeded.
KEY_REFRESH_MIN_SECONDS: Final = 60
#: The longest a failed read waits before the next, however many failed in a row.
KEY_RETRY_MAX_SECONDS: Final = 900
#: How old the keys may be before they are read again.
KEY_MAX_AGE_SECONDS: Final = 24 * 3600
#: How old held keys may be and still serve, when reading them again keeps failing.
KEY_HARD_MAX_AGE_SECONDS: Final = 48 * 3600
#: How long one read of the metadata or the keys may take.
FETCH_TIMEOUT_SECONDS: Final = 10.0
#: The hosts a ``serviceUrl`` may name, matched exactly: the commercial cloud's and the documented government clouds'.
SERVICE_URL_HOSTS: Final = frozenset(
    {
        "smba.trafficmanager.net",
        "smba.infra.gcc.teams.microsoft.com",
        "smba.infra.gov.teams.microsoft.us",
        "smba.infra.dod.teams.microsoft.us",
    }
)
#: A ``serviceUrl``'s path: segments of letters, digits and ``._~-`` that do not start with a dot.
_SERVICE_PATH: Final = re.compile(r"(?:/[A-Za-z0-9_~-][A-Za-z0-9._~-]{0,63}){0,8}/?")
#: A conversation, message or user id as Teams writes one (``a:1Xyz``, ``19:abc@thread.v2``, ``;messageid=1``): no
#: ``/``, ``?``, ``#``, ``%`` or blank, so it stays one segment of a URL path.
PLATFORM_ID: Final = re.compile(r"[A-Za-z0-9:@._;=,!-]{1,512}")
#: Every reason a request is refused for: the labels the refusals are counted under, each seeded at zero.
REASONS: Final = (
    "no_token",
    "signature",
    "issuer",
    "audience",
    "expired",
    "service_url",
    "endorsement",
    "tenant",
    "conversation",
    "not_configured",
    "keys_unavailable",
    "configuration_unavailable",
)

#: Reads a JSON document from a URL: an HTTP GET in production, a fake in a test.
Fetch = Callable[[str], Awaitable[Mapping[str, Any]]]


class Refused(Exception):
    """A request refused: the status to answer and the reason it is counted under. ``detail`` says why in words,
    never repeating a token or a claim's value."""

    def __init__(self, status: int, reason: str, detail: str) -> None:
        super().__init__(detail)
        self.status = status
        self.reason = reason
        self.detail = detail


def bot_framework_url(service_url: Any) -> str | None:
    """``service_url`` as the bot sends to it, rebuilt from its parts (``https://<host><path>/``), when it is a Bot
    Framework service URL; None otherwise.

    It is: printable, with no blank; ``https``; a host of :data:`SERVICE_URL_HOSTS`, exactly, so not one under it; no
    user, password or port; no query or fragment; and a path of plain ASCII segments, none of them ``.`` or ``..`` or
    percent-encoded. The bot's token goes only to the URL this returns, never to the string it was given.
    """
    if not isinstance(service_url, str) or len(service_url) > 512:
        return None
    if any(c.isspace() or not c.isprintable() for c in service_url) or "?" in service_url or "#" in service_url:
        return None
    try:
        parts = urlsplit(service_url)
    except ValueError:
        return None
    host = parts.hostname or ""
    if parts.scheme != "https" or host not in SERVICE_URL_HOSTS or parts.netloc.lower() != host:
        return None
    if not _SERVICE_PATH.fullmatch(parts.path):
        return None
    return f"https://{host}{parts.path.rstrip('/')}/"


def service_url_allowed(service_url: Any) -> bool:
    """Whether the bot's own token may be sent to ``service_url`` (:func:`bot_framework_url`)."""
    return bot_framework_url(service_url) is not None


def platform_id_allowed(value: Any) -> bool:
    """Whether ``value`` is a conversation, message or user id that stays one plain segment of a URL path: of
    :data:`PLATFORM_ID`'s characters, and not ``.`` or ``..`` or any other run of dots alone."""
    return isinstance(value, str) and PLATFORM_ID.fullmatch(value) is not None and value.strip(".") != ""


def conversation_id_allowed(conversation_id: Any) -> bool:
    return platform_id_allowed(conversation_id)


@dataclass(frozen=True)
class Authenticated:
    """A token the Bot Framework signed for this bot, read before its activity: its claims, the endorsements of the key
    that signed it, and the tenant configured when it was read."""

    claims: Mapping[str, Any]
    endorsements: frozenset[str]
    tenant_id: str


@dataclass(frozen=True)
class _KeySet:
    keys: Mapping[str, RSAKey]
    endorsements: Mapping[str, frozenset[str]]
    algorithms: frozenset[str]
    read_at: float


def _header(token: str) -> Mapping[str, Any]:
    segment = token.split(".", 1)[0]
    try:
        decoded = json.loads(base64.urlsafe_b64decode(segment + "=" * (-len(segment) % 4)))
    except (ValueError, UnicodeDecodeError, RecursionError):
        return {}
    return decoded if isinstance(decoded, Mapping) else {}


def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


#: The largest a timestamp claim may be, in seconds either side of 1970: past it (the year 33658) a value is no time.
MAX_TIMESTAMP: Final = 10**12


def _number(value: Any) -> float | None:
    """A JSON number claim within :data:`MAX_TIMESTAMP` of 1970; None for a string, a boolean, a value too large to be
    a time (bounded before it becomes a float: an int past 1e308 would not convert), or anything else."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    # The comparison also refuses NaN and infinity.
    return float(value) if -MAX_TIMESTAMP <= value <= MAX_TIMESTAMP else None


def _normal_url(url: Any) -> str:
    return str(url or "").rstrip("/")


class BotFrameworkVerifier:
    """Verifies an inbound request, reading the app id and the tenant from the integration configuration on each one
    (``app_id``, ``tenant_id``), so a change needs no restart."""

    def __init__(
        self,
        *,
        fetch: Fetch,
        app_id: Callable[[], Awaitable[str]],
        tenant_id: Callable[[], Awaitable[str]],
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._fetch = fetch
        self._app_id = app_id
        self._tenant_id = tenant_id
        self._clock = clock
        self._keys: _KeySet | None = None
        self._last_read: float | None = None
        self._failures = 0
        self._reading = asyncio.Lock()

    async def verify(self, authorization: str | None, activity: Mapping[str, Any]) -> VerifiedRequest:
        """``activity`` with the token's claims, once every rule holds; :class:`Refused` naming the first that does
        not: :meth:`authenticate`, then :meth:`check_activity`."""
        return self.check_activity(await self.authenticate(authorization), activity)

    async def authenticate(self, authorization: str | None) -> Authenticated:
        """The token's rules (1 to 5), which need neither the activity nor its body: a caller checks them before it
        reads the body, so a request without a token the Bot Framework signed costs no more than this."""
        scheme, _, token = (authorization or "").partition(" ")
        if scheme.lower() != "bearer" or not token.strip():
            raise Refused(401, "no_token", "no bearer token")
        token = token.strip()
        app_id, tenant_id = await self._configuration()

        header = _header(token)
        kid, alg = header.get("kid"), header.get("alg")
        if not isinstance(kid, str) or not isinstance(alg, str):
            raise Refused(401, "signature", "the token names no key id and algorithm")
        keys = await self._key_set(kid)
        if alg not in keys.algorithms or alg not in RSA_ALGORITHMS:
            raise Refused(401, "signature", "the token is signed with an algorithm not accepted")
        key = keys.keys.get(kid)
        if key is None:
            raise Refused(401, "signature", "the token is signed by a key outside the Bot Framework's set")
        try:
            claims = dict(jwt.decode(token, key, algorithms=[alg]).claims)
        except (JoseError, ValueError, TypeError, RecursionError):
            raise Refused(401, "signature", "the token's signature does not verify") from None

        if claims.get("iss") != ISSUER:
            raise Refused(401, "issuer", "the token is not the Bot Framework's")
        self._check_audience_and_time(claims, app_id)
        return Authenticated(claims=claims, endorsements=keys.endorsements.get(kid, frozenset()), tenant_id=tenant_id)

    async def recheck(self, authenticated: Authenticated) -> Authenticated:
        """The token's rules that depend on the configuration or the time, again, for a caller that read the body
        after :meth:`authenticate`: that read has no deadline of its own, and meanwhile the configuration may have
        changed or stopped being readable, or the token expired. The token as checked now, with the tenant now
        configured, for :meth:`check_activity`."""
        app_id, tenant_id = await self._configuration()
        self._check_audience_and_time(authenticated.claims, app_id)
        return replace(authenticated, tenant_id=tenant_id)

    async def _configuration(self) -> tuple[str, str]:
        """The configured app id and tenant, lower-cased."""
        try:
            app_id = (await self._app_id()).strip().lower()
            tenant_id = (await self._tenant_id()).strip().lower()
        except Exception:  # noqa: BLE001 - the configuration's store failed: nothing can be verified
            raise Refused(503, "configuration_unavailable", "the Teams configuration could not be read") from None
        if not app_id or not tenant_id:
            raise Refused(403, "not_configured", "the Teams app id and tenant are not configured")
        return app_id, tenant_id

    def _check_audience_and_time(self, claims: Mapping[str, Any], app_id: str) -> None:
        audience = claims.get("aud")
        audiences = audience if isinstance(audience, list) else [audience]
        if app_id not in {a.strip().lower() for a in audiences if isinstance(a, str)}:
            raise Refused(401, "audience", "the token is not for this bot")
        now = self._clock()
        expires = _number(claims.get("exp"))
        if expires is None or now > expires + CLOCK_SKEW_SECONDS:
            raise Refused(401, "expired", "the token has expired, or names no expiry")
        if "nbf" in claims:
            not_before = _number(claims.get("nbf"))
            if not_before is None or now < not_before - CLOCK_SKEW_SECONDS:
                raise Refused(401, "expired", "the token is not valid yet")

    def check_activity(self, authenticated: Authenticated, activity: Mapping[str, Any]) -> VerifiedRequest:
        """The activity's rules (6 to 10), for a token :meth:`authenticate` took."""
        claims = authenticated.claims
        service_url = activity.get("serviceUrl")
        claimed = claims.get("serviceurl", claims.get("serviceUrl"))
        if not isinstance(service_url, str) or not service_url or _normal_url(claimed) != _normal_url(service_url):
            raise Refused(401, "service_url", "the token's serviceUrl is not the activity's")

        channel = activity.get("channelId")
        if channel != TEAMS_CHANNEL or channel not in authenticated.endorsements:
            raise Refused(403, "endorsement", "the signing key is not endorsed for Teams")
        tenant = _mapping(_mapping(activity.get("channelData")).get("tenant"))
        if str(tenant.get("id") or "").strip().lower() != authenticated.tenant_id:
            raise Refused(403, "tenant", "the activity is not from this tenant")
        if not service_url_allowed(service_url):
            raise Refused(403, "service_url", "the activity's serviceUrl is not a Bot Framework service URL")
        if not platform_id_allowed(_mapping(activity.get("conversation")).get("id")):
            raise Refused(403, "conversation", "the conversation id is not one Teams writes")
        return VerifiedRequest(body=activity, claims=claims)

    def _usable(self, now: float) -> bool:
        return self._keys is not None and now - self._keys.read_at < KEY_HARD_MAX_AGE_SECONDS

    def _read_due(self, kid: str, now: float) -> bool:
        """Whether the keys should be read now: none are held, they are a day old, or they lack ``kid``; and the
        last read, or the backoff after failed ones, allows another."""
        if self._last_read is not None:
            wait = KEY_REFRESH_MIN_SECONDS
            if self._failures:
                wait = min(KEY_REFRESH_MIN_SECONDS * 2 ** (self._failures - 1), KEY_RETRY_MAX_SECONDS)
            if now - self._last_read < wait:
                return False
        keys = self._keys
        return keys is None or now - keys.read_at >= KEY_MAX_AGE_SECONDS or kid not in keys.keys

    async def _key_set(self, kid: str) -> _KeySet:
        """The keys, read again first when :meth:`_read_due`, by one request at a time: while a read runs, a request
        uses the keys already held when they still serve, and waits for the read only when none do."""
        if self._reading.locked():
            if not self._usable(self._clock()):
                async with self._reading:  # a read is in flight and nothing held serves: wait for it
                    pass
        elif self._read_due(kid, self._clock()):
            async with self._reading:
                if self._read_due(kid, self._clock()):
                    await self._read_keys()
        keys = self._keys
        if keys is None or not self._usable(self._clock()):
            raise Refused(503, "keys_unavailable", "the Bot Framework's keys could not be read")
        return keys

    async def _read_keys(self) -> None:
        """Read the metadata and its keys; on a failure keep the keys held, and count it for the backoff."""
        self._last_read = self._clock()
        try:
            metadata = await self._fetch(OPENID_METADATA_URL)
            jwks_uri = str(metadata.get("jwks_uri") or "")
            if urlsplit(jwks_uri).scheme != "https":
                raise ValueError("the metadata names no https jwks_uri")
            document = await self._fetch(jwks_uri)
            keys: dict[str, RSAKey] = {}
            endorsements: dict[str, frozenset[str]] = {}
            for entry in document.get("keys") or ():
                if not isinstance(entry, Mapping) or entry.get("kty") != "RSA" or not isinstance(entry.get("kid"), str):
                    continue
                try:
                    keys[entry["kid"]] = RSAKey.import_key({"kty": "RSA", "n": entry["n"], "e": entry["e"]})
                except (JoseError, KeyError, ValueError, TypeError):
                    continue
                endorsements[entry["kid"]] = frozenset(str(e) for e in entry.get("endorsements") or ())
            listed = metadata.get("id_token_signing_alg_values_supported") or ("RS256",)
            algorithms = frozenset(str(a) for a in listed) if isinstance(listed, list | tuple) else frozenset()
        except Exception as exc:  # noqa: BLE001 - any failure to read the keys
            self._failures += 1
            logger.warning(
                "teams_keys_unavailable", error=type(exc).__name__, failures=self._failures, held=self._keys is not None
            )
            return
        self._failures = 0
        self._keys = _KeySet(keys=keys, endorsements=endorsements, algorithms=algorithms, read_at=self._clock())


def http_fetch(client: httpx.AsyncClient) -> Fetch:
    """``fetch`` over HTTPS with ``client``: a JSON document, or the error that kept it from being read. A redirect is
    an error, never followed: the keys come only from the address the metadata names."""

    async def fetch(url: str) -> Mapping[str, Any]:
        response = await client.get(url, timeout=FETCH_TIMEOUT_SECONDS, follow_redirects=False)
        response.raise_for_status()
        if response.status_code != 200:
            raise ValueError(f"HTTP {response.status_code}")
        document = response.json()
        if not isinstance(document, Mapping):
            raise ValueError("not a JSON object")
        return document

    return fetch
