"""Authenticating each request the Bot Connector service sends (spec 2026-12-10, section 7.2).

Every rule of Microsoft's "Authenticate requests from the Bot Connector
service" holds, in this order, and a request that breaks one is refused with
its status and a reason (``Refused.reason``, the label a refusal is counted
under):

1. ``Authorization: Bearer <JWT>`` is present: 401 ``no_token``.
2. The token is signed by a key of the set the OpenID metadata names, with an
   algorithm the metadata lists: 401 ``signature``. The metadata and the keys
   are cached; the keys are read again for a key id the set lacks, at most
   once a minute, and every 24 hours.
3. ``iss`` is the Bot Framework's: 401 ``issuer``.
4. ``aud`` is the configured app id: 401 ``audience``.
5. ``exp`` and ``nbf`` hold, with five minutes of clock skew: 401 ``expired``.
6. The token's ``serviceUrl`` claim is the activity's ``serviceUrl``: 401 ``service_url``.
7. The signing key's endorsements include the activity's channel, Teams: 403 ``endorsement``.
8. The activity's tenant is the configured tenant: 403 ``tenant``.
9. The activity's ``serviceUrl`` is an HTTPS host of the Bot Framework's: 403 ``service_url``.
   The bot sends its own token to that URL, so a forged one would leak it.
10. The conversation id is of a conservative character set, since it becomes part of a URL path: 403
    ``conversation``.

A deployment with no app id or tenant configured refuses every request (403
``not_configured``). There is no bypass: Microsoft's guidance is that an
implementer must not expose a way to switch this off, so nothing does. A test
injects its own key set through ``fetch``; it cannot make a check pass.
"""

from __future__ import annotations

import base64
import json
import re
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Any, Final
from urllib.parse import urlsplit

import httpx
from joserfc import jwt
from joserfc.errors import JoseError
from joserfc.jwk import RSAKey

from embry0.interactive.channel import VerifiedRequest

#: Where the Bot Framework publishes its signing keys' location and algorithms.
OPENID_METADATA_URL: Final = "https://login.botframework.com/v1/.well-known/openidconfiguration"
#: The issuer of every token the Bot Connector service sends.
ISSUER: Final = "https://api.botframework.com"
#: The channel id of Microsoft Teams, which a signing key must be endorsed for.
TEAMS_CHANNEL: Final = "msteams"
#: How far ``exp`` and ``nbf`` may be off.
CLOCK_SKEW_SECONDS: Final = 300
#: The least time between two reads of the keys for an unknown key id.
KEY_REFRESH_MIN_SECONDS: Final = 60
#: The most time the keys are kept before they are read again.
KEY_MAX_AGE_SECONDS: Final = 24 * 3600
#: The hosts a ``serviceUrl`` may name: the commercial cloud's and the documented government clouds'.
SERVICE_URL_HOSTS: Final = frozenset(
    {
        "smba.trafficmanager.net",
        "smba.infra.gcc.teams.microsoft.com",
        "smba.infra.gov.teams.microsoft.us",
        "smba.infra.dod.teams.microsoft.us",
    }
)
#: A conversation id as Teams writes one (``a:1Xyz``, ``19:abc@thread.v2``, ``;messageid=1``): no ``/``, ``?``,
#: ``#``, ``%`` or blank, so it stays one segment of a URL path.
CONVERSATION_ID: Final = re.compile(r"[A-Za-z0-9:@._;=,!-]{1,512}")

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


def service_url_allowed(service_url: str) -> bool:
    """Whether ``service_url`` is an HTTPS URL on a Bot Framework host, with no credentials in it: the only place
    the bot's own token may be sent."""
    try:
        parts = urlsplit(service_url)
    except ValueError:
        return False
    return (
        parts.scheme == "https"
        and parts.username is None
        and parts.password is None
        and (parts.hostname or "") in SERVICE_URL_HOSTS
    )


def conversation_id_allowed(conversation_id: Any) -> bool:
    return isinstance(conversation_id, str) and CONVERSATION_ID.fullmatch(conversation_id) is not None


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
    except (ValueError, UnicodeDecodeError):
        return {}
    return decoded if isinstance(decoded, Mapping) else {}


def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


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

    async def verify(self, authorization: str | None, activity: Mapping[str, Any]) -> VerifiedRequest:
        """``activity`` with the token's claims, once every rule holds; :class:`Refused` naming the first that does
        not."""
        scheme, _, token = (authorization or "").partition(" ")
        if scheme.lower() != "bearer" or not token.strip():
            raise Refused(401, "no_token", "no bearer token")
        token = token.strip()
        app_id = (await self._app_id()).strip().lower()
        tenant_id = (await self._tenant_id()).strip().lower()
        if not app_id or not tenant_id:
            raise Refused(403, "not_configured", "the Teams app id and tenant are not configured")

        header = _header(token)
        kid, alg = header.get("kid"), header.get("alg")
        if not isinstance(kid, str) or not isinstance(alg, str):
            raise Refused(401, "signature", "the token names no key id and algorithm")
        keys = await self._key_set(kid)
        if alg not in keys.algorithms or not alg.startswith("RS"):
            raise Refused(401, "signature", "the token is signed with an algorithm the metadata does not list")
        key = keys.keys.get(kid)
        if key is None:
            raise Refused(401, "signature", "the token is signed by a key outside the Bot Framework's set")
        try:
            claims = dict(jwt.decode(token, key, algorithms=[alg]).claims)
        except JoseError:
            raise Refused(401, "signature", "the token's signature does not verify") from None

        if claims.get("iss") != ISSUER:
            raise Refused(401, "issuer", "the token is not the Bot Framework's")
        audience = claims.get("aud")
        audiences = audience if isinstance(audience, list) else [audience]
        if app_id not in {str(a).strip().lower() for a in audiences if a}:
            raise Refused(401, "audience", "the token is not for this bot")
        now = self._clock()
        expires, not_before = claims.get("exp"), claims.get("nbf")
        if not isinstance(expires, int | float) or now > expires + CLOCK_SKEW_SECONDS:
            raise Refused(401, "expired", "the token has expired")
        if isinstance(not_before, int | float) and now < not_before - CLOCK_SKEW_SECONDS:
            raise Refused(401, "expired", "the token is not valid yet")
        service_url = activity.get("serviceUrl")
        claimed = claims.get("serviceurl", claims.get("serviceUrl"))
        if not service_url or _normal_url(claimed) != _normal_url(service_url):
            raise Refused(401, "service_url", "the token's serviceUrl is not the activity's")

        channel = activity.get("channelId")
        if channel != TEAMS_CHANNEL or channel not in keys.endorsements.get(kid, frozenset()):
            raise Refused(403, "endorsement", "the signing key is not endorsed for Teams")
        tenant = _mapping(_mapping(activity.get("channelData")).get("tenant"))
        if str(tenant.get("id") or "").strip().lower() != tenant_id:
            raise Refused(403, "tenant", "the activity is from another tenant")
        if not service_url_allowed(str(service_url)):
            raise Refused(403, "service_url", "the activity's serviceUrl is not a Bot Framework host")
        if not conversation_id_allowed(_mapping(activity.get("conversation")).get("id")):
            raise Refused(403, "conversation", "the conversation id is not one Teams writes")
        return VerifiedRequest(body=activity, claims=claims)

    async def _key_set(self, kid: str) -> _KeySet:
        """The keys, read again when 24 hours old, or when they lack ``kid`` and were not read in the last minute."""
        now = self._clock()
        keys = self._keys
        if keys is None or now - keys.read_at >= KEY_MAX_AGE_SECONDS:
            keys = await self._read_keys()
        elif kid not in keys.keys and now - keys.read_at >= KEY_REFRESH_MIN_SECONDS:
            keys = await self._read_keys()
        return keys

    async def _read_keys(self) -> _KeySet:
        try:
            metadata = await self._fetch(OPENID_METADATA_URL)
            jwks_uri = str(metadata.get("jwks_uri") or "")
            if urlsplit(jwks_uri).scheme != "https":
                raise ValueError("the metadata names no https jwks_uri")
            document = await self._fetch(jwks_uri)
        except Exception as exc:  # noqa: BLE001 - any failure to read the keys
            if self._keys is not None:
                return self._keys
            raise Refused(503, "keys_unavailable", f"the Bot Framework's keys could not be read ({type(exc).__name__})")
        keys: dict[str, RSAKey] = {}
        endorsements: dict[str, frozenset[str]] = {}
        for entry in document.get("keys") or ():
            if not isinstance(entry, Mapping) or entry.get("kty") != "RSA" or not isinstance(entry.get("kid"), str):
                continue
            try:
                keys[entry["kid"]] = RSAKey.import_key({"kty": "RSA", "n": entry["n"], "e": entry["e"]})
            except (JoseError, KeyError, ValueError):
                continue
            endorsements[entry["kid"]] = frozenset(str(e) for e in entry.get("endorsements") or ())
        algorithms = frozenset(str(a) for a in metadata.get("id_token_signing_alg_values_supported") or ("RS256",))
        self._keys = _KeySet(keys=keys, endorsements=endorsements, algorithms=algorithms, read_at=self._clock())
        return self._keys


def http_fetch(client: httpx.AsyncClient) -> Fetch:
    """``fetch`` over HTTPS with ``client``: a JSON document, or the error that kept it from being read."""

    async def fetch(url: str) -> Mapping[str, Any]:
        response = await client.get(url, timeout=10.0)
        response.raise_for_status()
        document = response.json()
        if not isinstance(document, Mapping):
            raise ValueError("not a JSON object")
        return document

    return fetch
