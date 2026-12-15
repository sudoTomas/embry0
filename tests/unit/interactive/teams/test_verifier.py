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

import asyncio
import time
from collections.abc import Mapping
from typing import Any

import pytest
from joserfc import jwt
from joserfc.jwk import RSAKey

from tests.unit.interactive.teams import teams
from tests.unit.interactive.teams.botframework import APP_ID, JWKS_URI, NOW, SERVICE_URL, TENANT
from tests.unit.interactive.teams.botframework import Endpoint as _Endpoint
from tests.unit.interactive.teams.botframework import activity as _activity
from tests.unit.interactive.teams.botframework import token as _token


def _verifier(endpoint: _Endpoint, clock: list[float]) -> Any:
    async def app_id() -> str:
        return APP_ID

    async def tenant_id() -> str:
        return TENANT

    return teams("verifier").BotFrameworkVerifier(
        fetch=endpoint, app_id=app_id, tenant_id=tenant_id, clock=lambda: clock[0]
    )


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


# The keys are read at most once per window, however many requests arrive (spec 2026-12-10, 7.2).

_METADATA = "https://login.botframework.com/v1/.well-known/openidconfiguration"


def _attempts(endpoint: _Endpoint) -> int:
    """How many times the keys were read: each read starts with the metadata."""
    return endpoint.reads.count(_METADATA)


async def _outcome(verifier: Any, token: str) -> str:
    try:
        await verifier.verify(f"Bearer {token}", _activity())
    except teams("verifier").Refused as refused:
        return refused.reason
    return "verified"


async def test_an_outage_with_keys_held_reads_once_per_window_for_unknown_keys() -> None:
    endpoint = _Endpoint({"teams-key": ["msteams"]})
    clock = [NOW]
    verifier = _verifier(endpoint, clock)
    assert await _outcome(verifier, _token()) == "verified"
    endpoint.fail = True
    clock[0] = NOW + 61
    outcomes = [await _outcome(verifier, _token(kid=f"unknown-{i}")) for i in range(50)]
    assert _attempts(endpoint) == 2, "50 unknown key ids in an outage read the keys once, not once each"
    assert set(outcomes) == {"signature"}
    assert await _outcome(verifier, _token()) == "verified", "the keys held still serve"
    clock[0] = NOW + 61 + 59
    await _outcome(verifier, _token(kid="unknown-late"))
    assert _attempts(endpoint) == 2, "a failed read is not tried again within a minute"
    clock[0] = NOW + 61 + 60
    await _outcome(verifier, _token(kid="unknown-later"))
    assert _attempts(endpoint) == 3, "a minute after a failed read, the next is tried"
    clock[0] = NOW + 61 + 60 + 119
    await _outcome(verifier, _token(kid="unknown-again"))
    assert _attempts(endpoint) == 3, "after two failures in a row, the wait doubles to two minutes"


async def test_day_old_keys_in_an_outage_keep_serving_and_are_read_once() -> None:
    endpoint = _Endpoint({"teams-key": ["msteams"]})
    clock = [NOW]
    verifier = _verifier(endpoint, clock)
    await _outcome(verifier, _token())
    endpoint.fail = True
    clock[0] = NOW + 24 * 3600 + 1
    outcomes = [await _outcome(verifier, _token(now=clock[0])) for _ in range(20)]
    assert outcomes == ["verified"] * 20, "valid requests are served by the held keys"
    assert _attempts(endpoint) == 2, "and the keys are read once for all twenty"


async def test_held_keys_stop_serving_at_the_hard_maximum_age() -> None:
    endpoint = _Endpoint({"teams-key": ["msteams"]})
    clock = [NOW]
    verifier = _verifier(endpoint, clock)
    await _outcome(verifier, _token())
    endpoint.fail = True
    clock[0] = NOW + teams("verifier").KEY_HARD_MAX_AGE_SECONDS - 1
    assert await _outcome(verifier, _token(now=clock[0])) == "verified"
    clock[0] = NOW + teams("verifier").KEY_HARD_MAX_AGE_SECONDS
    assert await _outcome(verifier, _token(now=clock[0])) == "keys_unavailable"


async def test_a_cold_start_in_an_outage_reads_once_per_window() -> None:
    endpoint = _Endpoint({"teams-key": ["msteams"]})
    endpoint.fail = True
    verifier = _verifier(endpoint, [NOW])
    outcomes = [await _outcome(verifier, _token()) for _ in range(20)]
    assert outcomes == ["keys_unavailable"] * 20
    assert _attempts(endpoint) == 1, "twenty requests with no keys held read them once"


async def test_concurrent_requests_share_one_read() -> None:
    endpoint = _Endpoint({"teams-key": ["msteams"]}, delay=0.05)
    clock = [NOW]
    verifier = _verifier(endpoint, clock)
    await _outcome(verifier, _token())
    clock[0] = NOW + 61
    unknown = await asyncio.gather(*(_outcome(verifier, _token(kid=f"u{i}")) for i in range(200)))
    assert set(unknown) == {"signature"}
    assert _attempts(endpoint) == 2, "200 concurrent unknown key ids read the keys once"

    cold = _Endpoint({"teams-key": ["msteams"]}, delay=0.05)
    verifier = _verifier(cold, [NOW])
    forged = f"{_b64({'alg': 'RS256', 'kid': 'zzz'})}.e30.AAAA"
    outcomes = await asyncio.gather(*(_outcome(verifier, forged) for _ in range(200)))
    assert set(outcomes) == {"signature"}
    assert _attempts(cold) == 1, "at a cold start, 200 concurrent forged requests read the keys once"


async def test_a_request_during_a_read_uses_the_keys_held() -> None:
    endpoint = _Endpoint({"teams-key": ["msteams"]})
    clock = [NOW]
    verifier = _verifier(endpoint, clock)
    await _outcome(verifier, _token())
    endpoint.delay = 0.2
    clock[0] = NOW + 24 * 3600
    reading = asyncio.ensure_future(_outcome(verifier, _token(now=clock[0])))
    await asyncio.sleep(0.05)
    started = asyncio.get_running_loop().time()
    assert await _outcome(verifier, _token(now=clock[0])) == "verified"
    assert asyncio.get_running_loop().time() - started < 0.1, "it did not wait for the read"
    assert await reading == "verified"


def _b64(value: Any) -> str:
    import base64
    import json

    return base64.urlsafe_b64encode(json.dumps(value).encode()).rstrip(b"=").decode()


# Claims and fields, each pinned (spec 2026-12-10, 7.2).


@pytest.mark.parametrize(
    ("claims", "activity", "status", "reason"),
    [
        ({"aud": ["99999999-0000-1111-2222-333344445555", "other"]}, {}, 401, "audience"),
        ({"exp": None}, {}, 401, "expired"),
        ({"exp": str(int(NOW) + 3600)}, {}, 401, "expired"),
        ({"nbf": str(int(NOW) + 99_999)}, {}, 401, "expired"),
        ({"serviceurl": "https://smba.trafficmanager.net/"}, {}, 401, "service_url"),
        (
            {},
            {"channelData": {}, "conversation": {"id": "a:1AbCdEf-ghIJ_kl", "tenantId": TENANT}},
            403,
            "tenant",
        ),
        ({}, {"conversation": {"id": ".."}}, 403, "conversation"),
        ({}, {"conversation": {"id": "."}}, 403, "conversation"),
    ],
    ids=[
        "audience-a-list-without-the-app",
        "no-expiry",
        "expiry-a-string",
        "not-before-a-string",
        "service-url-claim-a-prefix-of-the-activity-s",
        "tenant-only-in-the-conversation",
        "conversation-id-dot-dot",
        "conversation-id-dot",
    ],
)
async def test_each_claim_and_field_is_read_strictly(
    claims: dict[str, Any], activity: dict[str, Any], status: int, reason: str
) -> None:
    refused = await _refused(_token(**claims), _activity(**activity))
    assert (refused.status, refused.reason) == (status, reason), refused.detail


async def test_an_audience_list_naming_the_app_passes() -> None:
    verifier = _verifier(_Endpoint({"teams-key": ["msteams"]}), [NOW])
    await verifier.verify(f"Bearer {_token(aud=['other', APP_ID.upper()])}", _activity())


async def test_only_rsa_signatures_are_accepted_whatever_the_metadata_lists() -> None:
    """The metadata lists PS256 too: a token the Bot Framework's key signed with it is still refused, for its
    algorithm."""
    endpoint = _Endpoint({"teams-key": ["msteams"]}, algorithms=("RS256", "PS256"))
    refused = await _refused(_token(alg="PS256"), _activity(), endpoint=endpoint)
    assert (refused.status, refused.reason) == (401, "signature")
    assert "algorithm not accepted" in refused.detail, refused.detail


@pytest.mark.parametrize(
    "token",
    [
        _b64([1, 2]) + ".e30.AAAA",
        _b64({"alg": "RS256", "kid": 5}) + ".e30.AAAA",
        "W" * 2000 + ".e30.AAAA",
        _b64({"alg": "RS256", "kid": "teams-key"}) + ".!!!!.AAAA",
        _b64({"alg": "RS256", "kid": "teams-key"}) + ".e30",
        _b64({"alg": "RS256", "kid": "teams-key"}) + "." + _b64([1]) + ".AAAA",
        _b64({"alg": "RS256", "kid": "teams-key", "crit": ["x"]}) + ".e30.AAAA",
    ],
    ids=["header-a-list", "kid-a-number", "header-garbage", "payload-garbage", "two-parts", "payload-a-list", "crit"],
)
async def test_a_malformed_token_is_refused_never_an_error(token: str) -> None:
    refused = await _refused(token, _activity())
    assert (refused.status, refused.reason) == (401, "signature"), refused.detail


async def test_a_deeply_nested_header_is_refused_never_an_error() -> None:
    import base64

    nested = base64.urlsafe_b64encode(b"[" * 5000).rstrip(b"=").decode()
    refused = await _refused(nested + ".e30.AAAA", _activity())
    assert refused.reason == "signature"


def test_every_reason_the_verifier_gives_is_listed_to_be_counted() -> None:
    """The refusals are counted by reason, each label seeded at zero (spec 16): the list is the verifier's own."""
    import inspect
    import re

    source = inspect.getsource(teams("verifier"))
    given = set(re.findall(r'Refused\(\s*\d{3},\s*"([a-z_]+)"', source))
    assert given == set(teams("verifier").REASONS), (given, teams("verifier").REASONS)


# Where the bot's token may go: a Bot Framework service URL, read exactly.


@pytest.mark.parametrize(
    ("url", "base"),
    [
        ("https://smba.trafficmanager.net/amer/", "https://smba.trafficmanager.net/amer/"),
        ("https://SMBA.trafficmanager.net/amer", "https://smba.trafficmanager.net/amer/"),
        ("https://smba.trafficmanager.net", "https://smba.trafficmanager.net/"),
        ("https://smba.infra.gcc.teams.microsoft.com/gcc/", "https://smba.infra.gcc.teams.microsoft.com/gcc/"),
    ],
)
def test_a_service_url_is_rebuilt_from_its_parts(url: str, base: str) -> None:
    assert teams("verifier").bot_framework_url(url) == base


@pytest.mark.parametrize(
    "url",
    [
        "https://attacker.trafficmanager.net/amer/",
        "https://evil.smba.trafficmanager.net/amer/",
        "https://xsmba.trafficmanager.net/amer/",
        "https://smba.trafficmanager.net.evil.example/",
        "https://smba.trafficmanager.net./amer/",
        "http://smba.trafficmanager.net/amer/",
        "https://smba.trafficmanager.net:8443/amer/",
        "https://smba.trafficmanager.net:0/",
        "https://smba.trafficmanager.net:443/",
        "https://smba.trafficmanager.net:evil/amer/",
        "https://user@smba.trafficmanager.net/",
        "https://smba.trafficmanager.net\\@evil.example/",
        "https://smba.traffic\tmanager.net/amer/",
        "https://smba.trafficmanager.net\n/",
        " https://smba.trafficmanager.net/",
        "https://smba.trafficmanager.net/ amer/",
        "https://smba.trafficmanager.net?x=@evil.example",
        "https://smba.trafficmanager.net/amer/?q=1",
        "https://smba.trafficmanager.net#@evil.example",
        "https://smba.trafficmanager.net/amer/../../evil",
        "https://smba.trafficmanager.net/./amer/",
        "https://smba.trafficmanager.net/amer/%2e%2e/%2e%2e/x",
        "https://smba.trafficmanager.net/é/",
        "https://[::1]/",
        "",
        None,
    ],
)
def test_anything_else_is_no_service_url(url: Any) -> None:
    assert teams("verifier").bot_framework_url(url) is None, url
    assert not teams("verifier").service_url_allowed(url)


@pytest.mark.parametrize("value", [".", "..", "...", "a/b", "a%2F", "a b", "", None, "x" * 513])
def test_an_id_that_is_not_one_plain_path_segment_is_refused(value: Any) -> None:
    assert not teams("verifier").platform_id_allowed(value)


@pytest.mark.parametrize("value", ["a:1AbC-_", "19:abc@thread.v2;messageid=1", "a:1..", "29:1Pat", "1:1Abc.Def"])
def test_ids_as_teams_writes_them_pass(value: str) -> None:
    assert teams("verifier").platform_id_allowed(value)


async def test_the_keys_are_fetched_without_following_a_redirect() -> None:
    import httpx

    seen: list[str] = []

    def answer(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        if request.url.host == "login.botframework.com":
            return httpx.Response(302, headers={"Location": "https://keys.example.org/"})
        return httpx.Response(200, json={"keys": []})

    fetch = teams("verifier").http_fetch(
        httpx.AsyncClient(transport=httpx.MockTransport(answer), follow_redirects=True)
    )
    with pytest.raises(httpx.HTTPStatusError):
        await fetch(_METADATA)
    assert seen == [_METADATA], "the redirect's target was never asked"

    def plain(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"jwks_uri": "https://login.botframework.com/v1/.well-known/keys"})

    fetch = teams("verifier").http_fetch(httpx.AsyncClient(transport=httpx.MockTransport(plain)))
    assert (await fetch(_METADATA))["jwks_uri"].startswith("https://")


def test_a_service_url_is_at_most_512_characters() -> None:
    near = "https://smba.trafficmanager.net" + ("/" + "a" * 63) * 7
    assert len(near) <= 512 and teams("verifier").bot_framework_url(near) is not None
    over = "https://smba.trafficmanager.net" + ("/" + "a" * 63) * 8
    assert len(over) > 512 and teams("verifier").bot_framework_url(over) is None


# The token is checked before the activity is read (question cards step 2 review).


async def test_the_token_is_checked_without_the_activity() -> None:
    verifier = _verifier(_Endpoint({"teams-key": ["msteams"]}), [NOW])
    authenticate = getattr(verifier, "authenticate", None)
    check_activity = getattr(verifier, "check_activity", None)
    assert authenticate is not None and check_activity is not None, (
        "the token's rules are checked apart from the activity's, so the body is read only for a signed token"
    )
    authenticated = await authenticate(f"Bearer {_token()}")
    assert authenticated.claims["aud"] == APP_ID and authenticated.endorsements == frozenset({"msteams"})
    assert check_activity(authenticated, _activity()).claims["aud"] == APP_ID
    with pytest.raises(teams("verifier").Refused) as refused:
        check_activity(authenticated, _activity(channelData={"tenant": {"id": "99999999-2222-3333-4444-555555555555"}}))
    assert refused.value.reason == "tenant"
    with pytest.raises(teams("verifier").Refused) as refused:
        await authenticate(f"Bearer {_token(kid='stranger')}")
    assert refused.value.reason == "signature"


@pytest.mark.parametrize(
    ("claims", "says"),
    [
        ({"exp": 10**400}, "expired"),
        ({"nbf": 10**400}, "expired"),
        ({"exp": 1e308}, "expired"),
        ({"exp": -(10**400)}, "expired"),
        ({"nbf": -(10**400)}, "expired"),
        ({"nbf": -(10**12) - 1}, "expired"),
    ],
    ids=[
        "expiry-of-400-digits",
        "not-before-of-400-digits",
        "expiry-1e308",
        "expiry-of-400-digits-before-1970",
        "not-before-of-400-digits-before-1970",
        "not-before-just-past-the-bound-before-1970",
    ],
)
async def test_a_signed_time_too_large_to_be_one_is_refused_not_an_error(claims: dict[str, Any], says: str) -> None:
    verifier = _verifier(_Endpoint({"teams-key": ["msteams"]}), [NOW])
    try:
        await verifier.verify(f"Bearer {_token(**claims)}", _activity())
    except teams("verifier").Refused as refused:
        assert refused.reason == says, refused.detail
    except Exception as exc:  # noqa: BLE001 - what the test reads is which exception
        pytest.fail(f"a signed {list(claims)} too large to be a time raised {type(exc).__name__}, not a refusal")
    else:
        pytest.fail("a signed time too large to be one was accepted")


async def test_a_configuration_that_cannot_be_read_refuses_with_503() -> None:
    async def down() -> str:
        raise ConnectionError("the database is down")

    verifier = teams("verifier").BotFrameworkVerifier(
        fetch=_Endpoint({"teams-key": ["msteams"]}), app_id=down, tenant_id=down, clock=lambda: NOW
    )
    try:
        await verifier.verify(f"Bearer {_token()}", _activity())
    except teams("verifier").Refused as refused:
        assert (refused.status, refused.reason) == (503, "configuration_unavailable"), refused.detail
    except Exception as exc:  # noqa: BLE001 - what the test reads is which exception
        pytest.fail(f"a configuration that cannot be read raised {type(exc).__name__}, not a 503")


@pytest.mark.parametrize(
    "claims",
    [{"exp": 10**12}, {"nbf": -(10**12)}],
    ids=["expiry-at-the-upper-bound", "not-before-at-the-lower-bound"],
)
async def test_a_signed_time_at_the_bound_is_one(claims: dict[str, Any]) -> None:
    """The bounds are inclusive: a time exactly at one is read as a time, and this one passes."""
    verifier = _verifier(_Endpoint({"teams-key": ["msteams"]}), [NOW])
    try:
        await verifier.verify(f"Bearer {_token(**claims)}", _activity())
    except teams("verifier").Refused as refused:
        pytest.fail(f"a signed {claims} at the bound was refused: {refused.reason}")
