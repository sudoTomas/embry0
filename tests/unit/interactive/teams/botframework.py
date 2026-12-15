"""A fake Bot Framework for the Teams tests: its signing keys, generated when first asked for, the metadata endpoint
that serves them, and the tokens and activities the Bot Connector service would send.

The keys are injected through the verifier's ``fetch``; nothing here can make a check pass that the real keys would
fail.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from typing import Any

from joserfc import jwt
from joserfc.jwk import RSAKey
from joserfc.jws import JWSRegistry

from tests.unit.interactive.teams import teams

APP_ID = "0f0e0d0c-0000-1111-2222-333344445555"
TENANT = "11111111-2222-3333-4444-555555555555"
SERVICE_URL = "https://smba.trafficmanager.net/emea/"
JWKS_URI = "https://login.botframework.com/v1/.well-known/keys"
NOW = 1_800_000_000.0

_KEYS: dict[str, RSAKey] = {}


def key(kid: str) -> RSAKey:
    if kid not in _KEYS:
        _KEYS[kid] = RSAKey.generate_key(2048, parameters={"kid": kid}, private=True)
    return _KEYS[kid]


class Endpoint:
    """The Bot Framework's metadata and keys, as a test serves them, counting each read. With ``fail`` set, every read
    fails, as in an outage; ``delay`` makes each read take that long, so concurrent requests overlap it."""

    def __init__(
        self, keys: Mapping[str, list[str]], algorithms: tuple[str, ...] = ("RS256",), *, delay: float = 0.0
    ) -> None:
        self.keys = dict(keys)
        self.algorithms = algorithms
        self.reads: list[str] = []
        self.fail = False
        self.delay = delay

    async def __call__(self, url: str) -> Mapping[str, Any]:
        self.reads.append(url)
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.fail:
            raise OSError("the Bot Framework's endpoint is down")
        if url == teams("verifier").OPENID_METADATA_URL:
            return {"jwks_uri": JWKS_URI, "id_token_signing_alg_values_supported": list(self.algorithms)}
        assert url == JWKS_URI, url
        out = []
        for kid, endorsements in self.keys.items():
            public = key(kid).as_dict(private=False)
            out.append({"kty": "RSA", "kid": kid, "n": public["n"], "e": public["e"], "endorsements": endorsements})
        return {"keys": out}


def token(kid: str = "teams-key", alg: str = "RS256", *, now: float = NOW, **claims: Any) -> str:
    """A token as the Bot Connector service signs one, valid at ``now``; ``claims`` replace its own, None drops one."""
    body = {
        "iss": "https://api.botframework.com",
        "aud": APP_ID,
        "exp": int(now) + 3600,
        "nbf": int(now) - 60,
        "serviceurl": SERVICE_URL,
        **claims,
    }
    body = {k: v for k, v in body.items() if v is not None}
    registry = JWSRegistry(algorithms=[alg])  # RS512 too: the verifier, not the encoder, must refuse it
    return jwt.encode({"alg": alg, "kid": kid, "typ": "JWT"}, body, key(kid), registry=registry)


def activity(**changes: Any) -> dict[str, Any]:
    """An invoke from a person's personal chat, in the configured tenant; ``changes`` replace its fields."""
    sent = {
        "type": "invoke",
        "channelId": "msteams",
        "serviceUrl": SERVICE_URL,
        "conversation": {"id": "a:1AbCdEf-ghIJ_kl"},
        "channelData": {"tenant": {"id": TENANT}},
    }
    sent.update(changes)
    return sent
