"""The Bot Connector service's requests, verified rule by rule (spec 2026-12-10, sections 7.2 and 17).

The keys are a generated RSA set served by an injected fake metadata
endpoint, never a switch in the verifier: one key endorsed for Teams, one
not, and a third outside the set. One valid token passes; each rule refuses
with its status and reason; the keys are read again for an unknown key id
at most once a minute, and every 24 hours. Each test of a rule is shown
failing when its check is taken out of the verifier (the mutation check run
for this pull request).
"""

from __future__ import annotations

import time
from collections.abc import Mapping
from typing import Any

import pytest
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


def _key(kid: str) -> RSAKey:
    if kid not in _KEYS:
        _KEYS[kid] = RSAKey.generate_key(2048, parameters={"kid": kid}, private=True)
    return _KEYS[kid]


class _Endpoint:
    """The Bot Framework's metadata and keys, as a test serves them, counting each read."""

    def __init__(self, keys: Mapping[str, list[str]], algorithms: tuple[str, ...] = ("RS256",)) -> None:
        self.keys = dict(keys)
        self.algorithms = algorithms
        self.reads: list[str] = []

    async def __call__(self, url: str) -> Mapping[str, Any]:
        self.reads.append(url)
        if url == teams("verifier").OPENID_METADATA_URL:
            return {"jwks_uri": JWKS_URI, "id_token_signing_alg_values_supported": list(self.algorithms)}
        assert url == JWKS_URI, url
        out = []
        for kid, endorsements in self.keys.items():
            public = _key(kid).as_dict(private=False)
            out.append({"kty": "RSA", "kid": kid, "n": public["n"], "e": public["e"], "endorsements": endorsements})
        return {"keys": out}


def _verifier(endpoint: _Endpoint, clock: list[float]) -> Any:
    async def app_id() -> str:
        return APP_ID

    async def tenant_id() -> str:
        return TENANT

    return teams("verifier").BotFrameworkVerifier(
        fetch=endpoint, app_id=app_id, tenant_id=tenant_id, clock=lambda: clock[0]
    )


def _token(kid: str = "teams-key", alg: str = "RS256", **claims: Any) -> str:
    body = {
        "iss": "https://api.botframework.com",
        "aud": APP_ID,
        "exp": int(NOW) + 3600,
        "nbf": int(NOW) - 60,
        "serviceurl": SERVICE_URL,
        **claims,
    }
    body = {k: v for k, v in body.items() if v is not None}
    registry = JWSRegistry(algorithms=[alg])  # RS512 too: the verifier, not the encoder, must refuse it
    return jwt.encode({"alg": alg, "kid": kid, "typ": "JWT"}, body, _key(kid), registry=registry)


def _activity(**changes: Any) -> dict[str, Any]:
    activity = {
        "type": "invoke",
        "channelId": "msteams",
        "serviceUrl": SERVICE_URL,
        "conversation": {"id": "a:1AbCdEf-ghIJ_kl"},
        "channelData": {"tenant": {"id": TENANT}},
    }
    activity.update(changes)
    return activity


async def _refused(token: str | None, activity: Mapping[str, Any], *, endpoint: _Endpoint | None = None) -> Any:
    verifier = _verifier(endpoint or _Endpoint({"teams-key": ["msteams"], "web-key": ["webchat"]}), [NOW])
    with pytest.raises(teams("verifier").Refused) as refused:
        await verifier.verify(None if token is None else f"Bearer {token}", activity)
    return refused.value


async def test_a_valid_token_passes_with_its_claims() -> None:
    endpoint = _Endpoint({"teams-key": ["msteams"]})
    verified = await _verifier(endpoint, [NOW]).verify(f"Bearer {_token()}", _activity())
    assert verified.body["channelId"] == "msteams" and verified.claims["aud"] == APP_ID
    assert endpoint.reads == [teams("verifier").OPENID_METADATA_URL, JWKS_URI], "the metadata, then its keys"


@pytest.mark.parametrize(
    ("token", "activity", "status", "reason"),
    [
        (None, {}, 401, "no_token"),
        (lambda: _token(iss="https://sts.windows.net/x/"), {}, 401, "issuer"),
        (lambda: _token(aud="99999999-0000-1111-2222-333344445555"), {}, 401, "audience"),
        (lambda: _token(exp=int(NOW) - 301), {}, 401, "expired"),
        (lambda: _token(nbf=int(NOW) + 301), {}, 401, "expired"),
        (lambda: _token(kid="stranger"), {}, 401, "signature:outside"),
        (lambda: _token(alg="RS512"), {}, 401, "signature:algorithm"),
        (lambda: _token(serviceurl="https://smba.trafficmanager.net/amer/"), {}, 401, "service_url"),
        (lambda: _token(kid="web-key"), {}, 403, "endorsement"),
        (lambda: _token(), {"channelData": {"tenant": {"id": "99999999-2222-3333-4444-555555555555"}}}, 403, "tenant"),
        (
            lambda: _token(serviceurl="https://evil.example.com/emea/"),
            {"serviceUrl": "https://evil.example.com/emea/"},
            403,
            "service_url",
        ),
        (lambda: _token(), {"conversation": {"id": "a:1/../../x"}}, 403, "conversation"),
    ],
    ids=[
        "no-header",
        "wrong-issuer",
        "wrong-audience",
        "expired",
        "not-yet-valid",
        "unknown-key-after-one-refresh",
        "algorithm-outside-the-metadata",
        "service-url-claim-not-the-activity-s",
        "key-not-endorsed-for-teams",
        "another-tenant",
        "service-url-host-not-the-bot-framework-s",
        "conversation-id-a-path",
    ],
)
async def test_each_rule_refuses_with_its_status_and_reason(
    token: Any, activity: dict[str, Any], status: int, reason: str
) -> None:
    reason, _, says = reason.partition(":")
    refused = await _refused(token() if callable(token) else token, _activity(**activity))
    assert (refused.status, refused.reason) == (status, reason), refused.detail
    assert says in refused.detail, f"refused for another cause of the same reason: {refused.detail}"


async def test_a_signature_from_a_key_outside_the_set_is_refused() -> None:
    """Signed by a key the Bot Framework never published, under the id of one it did."""
    stranger = RSAKey.generate_key(2048, parameters={"kid": "teams-key"}, private=True)
    body = {"iss": "https://api.botframework.com", "aud": APP_ID, "exp": int(NOW) + 60, "serviceurl": SERVICE_URL}
    forged = jwt.encode({"alg": "RS256", "kid": "teams-key"}, body, stranger)
    refused = await _refused(forged, _activity())
    assert (refused.status, refused.reason) == (401, "signature")
    assert "does not verify" in refused.detail, refused.detail


async def test_the_skew_allowed_is_five_minutes() -> None:
    passing = _token(exp=int(NOW) - 299, nbf=int(NOW) + 299)
    await _verifier(_Endpoint({"teams-key": ["msteams"]}), [NOW]).verify(f"Bearer {passing}", _activity())


async def test_an_unknown_key_reads_the_keys_again_at_most_once_a_minute_and_they_age_out_in_a_day() -> None:
    endpoint = _Endpoint({"teams-key": ["msteams"]})
    clock = [NOW]
    verifier = _verifier(endpoint, clock)
    await verifier.verify(f"Bearer {_token()}", _activity())
    assert len(endpoint.reads) == 2
    endpoint.keys["rotated-key"] = ["msteams"]
    clock[0] = NOW + 30
    with pytest.raises(teams("verifier").Refused):
        await verifier.verify(f"Bearer {_token(kid='rotated-key')}", _activity())
    assert len(endpoint.reads) == 2, "within a minute of the last read, an unknown key reads nothing"
    clock[0] = NOW + 61
    await verifier.verify(f"Bearer {_token(kid='rotated-key')}", _activity())
    assert len(endpoint.reads) == 4, "a minute on, an unknown key reads the metadata and the keys again"
    clock[0] = NOW + 61 + 24 * 3600
    await verifier.verify(f"Bearer {_token(exp=int(clock[0]) + 60)}", _activity())
    assert len(endpoint.reads) == 6, "keys a day old are read again"


async def test_a_deployment_with_no_app_configured_refuses_everything() -> None:
    async def empty() -> str:
        return ""

    verifier = teams("verifier").BotFrameworkVerifier(
        fetch=_Endpoint({"teams-key": ["msteams"]}), app_id=empty, tenant_id=empty, clock=lambda: NOW
    )
    with pytest.raises(teams("verifier").Refused) as refused:
        await verifier.verify(f"Bearer {_token()}", _activity())
    assert (refused.value.status, refused.value.reason) == (403, "not_configured")


def test_the_bot_s_token_goes_only_to_the_bot_framework_s_hosts() -> None:
    allowed = teams("verifier").service_url_allowed
    assert allowed("https://smba.trafficmanager.net/amer/") and allowed("https://smba.infra.gcc.teams.microsoft.com/")
    for url in (
        "http://smba.trafficmanager.net/amer/",
        "https://smba.trafficmanager.net.evil.example/",
        "https://user@smba.trafficmanager.net/",
        "https://example.com/",
    ):
        assert not allowed(url), url


def test_nothing_in_the_verifier_turns_a_check_off() -> None:
    """Microsoft's guidance: no way to disable this validation. The verifier takes no flag that could."""
    import inspect

    parameters = set(inspect.signature(teams("verifier").BotFrameworkVerifier).parameters)
    assert parameters == {"fetch", "app_id", "tenant_id", "clock"}, parameters
    assert time.time() > 0


async def test_keys_that_cannot_be_read_refuse_the_request_and_a_failed_refresh_keeps_the_old_ones() -> None:
    async def down(url: str) -> Mapping[str, Any]:
        raise OSError("unreachable")

    verifier = _verifier(_Endpoint({}), [NOW])
    verifier._fetch = down
    with pytest.raises(teams("verifier").Refused) as refused:
        await verifier.verify(f"Bearer {_token()}", _activity())
    assert (refused.value.status, refused.value.reason) == (503, "keys_unavailable")

    endpoint = _Endpoint({"teams-key": ["msteams"]})
    clock = [NOW]
    verifier = _verifier(endpoint, clock)
    await verifier.verify(f"Bearer {_token()}", _activity())
    verifier._fetch = down
    clock[0] = NOW + 24 * 3600
    await verifier.verify(f"Bearer {_token(exp=int(clock[0]) + 60)}", _activity())


async def test_a_jwks_uri_that_is_not_https_is_not_read() -> None:
    class Plain(_Endpoint):
        async def __call__(self, url: str) -> Mapping[str, Any]:
            document = await super().__call__(url)
            return dict(document, jwks_uri="http://login.botframework.com/keys") if "jwks_uri" in document else document

    endpoint = Plain({"teams-key": ["msteams"]})
    with pytest.raises(teams("verifier").Refused) as refused:
        await _verifier(endpoint, [NOW]).verify(f"Bearer {_token()}", _activity())
    assert refused.value.reason == "keys_unavailable" and len(endpoint.reads) == 1
