"""The thin Bot Connector client: tokens, calls and the errors the outbox reads (spec 2026-12-10, section 7.3).

Every request goes to an ``httpx.MockTransport`` that records it, so a test
also sees what was *not* sent: the bot's token never goes to a host off the
Bot Framework's list.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any
from urllib.parse import parse_qs

import httpx
import pytest
from joserfc import jwt
from joserfc.jwk import RSAKey

from tests.unit.interactive.teams import keys, teams

APP_ID = "0f0e0d0c-0000-1111-2222-333344445555"
TENANT = "11111111-2222-3333-4444-555555555555"
SERVICE_URL = "https://smba.trafficmanager.net/emea/"
CONVERSATION = "a:1AbCdEf-ghIJ_kl"
TOKEN_URL = f"https://login.microsoftonline.com/{TENANT}/oauth2/v2.0/token"
NOW = 1_800_000_000.0


def _access_token() -> str:
    return "at-" + keys.client_secret()


class _Service:
    """The token endpoint and the Connector, answering with ``reply`` and recording each request."""

    def __init__(self, reply: Callable[[httpx.Request], httpx.Response] | None = None, *, expires_in: int = 3600):
        self.requests: list[httpx.Request] = []
        self.tokens: list[str] = []
        self.reply = reply or (lambda request: httpx.Response(200, json={"id": "1:activity"}))
        self.expires_in = expires_in

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if str(request.url) == TOKEN_URL:
            token = _access_token()
            self.tokens.append(token)
            return httpx.Response(200, json={"access_token": token, "expires_in": self.expires_in})
        return self.reply(request)

    def calls(self) -> list[httpx.Request]:
        return [r for r in self.requests if str(r.url) != TOKEN_URL]

    def token_requests(self) -> list[dict[str, list[str]]]:
        return [parse_qs(r.content.decode()) for r in self.requests if str(r.url) == TOKEN_URL]


def _credential(secret: str | None = None) -> Any:
    parsed = teams("credential").parse_app_secret(secret or keys.client_secret())
    return teams("credential").BotCredential(app_id=APP_ID, tenant_id=TENANT, secret=parsed)


def _client(service: _Service, *, clock: list[float] | None = None, credential: Any = None) -> tuple[Any, list[int]]:
    clock = clock if clock is not None else [NOW]
    reads: list[int] = []
    resolved = credential or _credential()

    async def read_credential() -> Any:
        reads.append(1)
        return resolved

    http = httpx.AsyncClient(transport=httpx.MockTransport(service))
    tokens = teams("connector").TokenProvider(http, read_credential, clock=lambda: clock[0])
    return teams("connector").ConnectorClient(http, tokens, clock=lambda: clock[0]), reads


async def test_a_send_posts_the_activity_with_the_bot_s_token_and_gives_its_id() -> None:
    service = _Service()
    client, _ = _client(service)
    activity = {"type": "message", "text": "hello"}
    assert await client.send(SERVICE_URL, CONVERSATION, activity) == "1:activity"
    (call,) = service.calls()
    assert call.method == "POST"
    assert str(call.url) == f"https://smba.trafficmanager.net/emea/v3/conversations/{CONVERSATION}/activities"
    assert call.headers["Authorization"] == f"Bearer {service.tokens[0]}"
    assert json.loads(call.content) == activity


async def test_an_update_puts_the_activity_under_its_id() -> None:
    service = _Service(lambda request: httpx.Response(200, json={}))
    client, _ = _client(service)
    await client.update(SERVICE_URL, CONVERSATION, "1:activity", {"type": "message"})
    (call,) = service.calls()
    assert call.method == "PUT"
    assert str(call.url).endswith(f"/v3/conversations/{CONVERSATION}/activities/1:activity")
    assert json.loads(call.content) == {"type": "message", "id": "1:activity"}


async def test_a_member_lookup_and_a_new_personal_conversation() -> None:
    def reply(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, json={"id": "29:1abc", "email": "pat@example.com"})
        return httpx.Response(201, json={"id": "a:1NewConversation"})

    service = _Service(reply)
    client, _ = _client(service)
    member = await client.member(SERVICE_URL, CONVERSATION, "29:1abc")
    assert member["email"] == "pat@example.com"
    created = await client.create_personal_conversation(
        SERVICE_URL, bot_id=APP_ID, user_id="00000000-aaaa-bbbb-cccc-000000000001", tenant_id=TENANT
    )
    assert created == "a:1NewConversation"
    get, post = service.calls()
    assert str(get.url).endswith(f"/v3/conversations/{CONVERSATION}/members/29:1abc")
    assert str(post.url) == "https://smba.trafficmanager.net/emea/v3/conversations"
    body = json.loads(post.content)
    assert body["bot"] == {"id": f"28:{APP_ID}"} and body["isGroup"] is False
    assert body["members"] == [{"id": "00000000-aaaa-bbbb-cccc-000000000001"}]
    assert body["tenantId"] == TENANT and body["channelData"] == {"tenant": {"id": TENANT}}


async def test_a_token_is_kept_until_five_minutes_before_it_expires() -> None:
    service = _Service(expires_in=3600)
    clock = [NOW]
    client, reads = _client(service, clock=clock)
    await client.send(SERVICE_URL, CONVERSATION, {})
    clock[0] = NOW + 3600 - 301
    await client.send(SERVICE_URL, CONVERSATION, {})
    assert len(service.tokens) == 1, "a token with more than five minutes left is used again"
    clock[0] = NOW + 3600 - 299
    await client.send(SERVICE_URL, CONVERSATION, {})
    assert len(service.tokens) == 2, "a token within five minutes of expiring is asked for again"
    assert len(reads) == 2, "the credential is read again for each new token, so a rotation needs no restart"
    calls = service.calls()
    assert calls[-1].headers["Authorization"] == f"Bearer {service.tokens[1]}"


async def test_a_client_secret_signs_in_with_the_client_credentials_grant() -> None:
    secret = keys.client_secret()
    service = _Service()
    client, _ = _client(service, credential=_credential(secret))
    await client.send(SERVICE_URL, CONVERSATION, {})
    (form,) = service.token_requests()
    assert form == {
        "grant_type": ["client_credentials"],
        "client_id": [APP_ID],
        "scope": ["https://api.botframework.com/.default"],
        "client_secret": [secret],
    }


async def test_a_certificate_signs_in_with_a_client_assertion() -> None:
    key = keys.rsa_key()
    cert = keys.certificate(key)
    credential = _credential(keys.key_pem(key) + keys.cert_pem(cert))
    service = _Service()
    client, _ = _client(service, credential=credential)
    await client.send(SERVICE_URL, CONVERSATION, {})
    (form,) = service.token_requests()
    assert "client_secret" not in form
    assert form["client_assertion_type"] == ["urn:ietf:params:oauth:client-assertion-type:jwt-bearer"]
    public = RSAKey.import_key(_public_pem(key))
    token = jwt.decode(form["client_assertion"][0], public, algorithms=["PS256"])
    assert token.header["alg"] == "PS256", "certificate credentials are signed PS256 with x5t#S256"
    assert token.header["x5t#S256"] == credential.secret.certificate_thumbprint
    claims = token.claims
    assert claims["aud"] == TOKEN_URL and claims["iss"] == APP_ID and claims["sub"] == APP_ID
    assert claims["exp"] - claims["iat"] == 600 and claims["nbf"] == int(NOW) and claims["jti"]


def _public_pem(key: Any) -> str:
    from cryptography.hazmat.primitives import serialization

    return (
        key.public_key()
        .public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
        .decode()
    )


def _status(status: int, *, code: str = "", headers: dict[str, str] | None = None) -> Callable[..., httpx.Response]:
    body = {"error": {"code": code, "message": "no"}} if code else {}
    return lambda request: httpx.Response(status, json=body, headers=headers or {})


@pytest.mark.parametrize("status", [429, 412, 502, 504, 500, 503])
async def test_a_busy_or_failing_service_is_retried_later(status: int) -> None:
    client, _ = _client(_Service(_status(status)))
    with pytest.raises(teams("connector").RetryLater) as later:
        await client.send(SERVICE_URL, CONVERSATION, {})
    assert f"HTTP {status}" in later.value.reason and later.value.retry_after is None


async def test_retry_after_is_honoured_in_seconds_or_as_a_date() -> None:
    client, _ = _client(_Service(_status(429, headers={"Retry-After": "7"})))
    with pytest.raises(teams("connector").RetryLater) as later:
        await client.send(SERVICE_URL, CONVERSATION, {})
    assert later.value.retry_after == 7.0
    date = "Fri, 15 Jan 2027 08:00:30 GMT"  # 30 s after the clock below
    from email.utils import parsedate_to_datetime

    clock = [parsedate_to_datetime(date).timestamp() - 30]
    client, _ = _client(_Service(_status(503, headers={"Retry-After": date})), clock=clock)
    with pytest.raises(teams("connector").RetryLater) as later:
        await client.send(SERVICE_URL, CONVERSATION, {})
    assert later.value.retry_after == pytest.approx(30.0)


async def test_a_person_who_blocked_the_app_is_undeliverable_and_another_403_is_not() -> None:
    client, _ = _client(_Service(_status(403, code="MessageWritesBlocked")))
    with pytest.raises(teams("connector").Undeliverable):
        await client.send(SERVICE_URL, CONVERSATION, {})
    client, _ = _client(_Service(_status(403, code="BotNotInConversationRoster")))
    with pytest.raises(teams("connector").ChannelError) as refused:
        await client.send(SERVICE_URL, CONVERSATION, {})
    assert type(refused.value) is teams("connector").ChannelError and "403" in refused.value.reason


@pytest.mark.parametrize(("status", "code"), [(413, ""), (400, "MessageSizeTooBig")])
async def test_a_message_too_large_is_said_so(status: int, code: str) -> None:
    client, _ = _client(_Service(_status(status, code=code)))
    with pytest.raises(teams("connector").TooLarge):
        await client.send(SERVICE_URL, CONVERSATION, {})


async def test_a_rejected_token_is_dropped_and_retried_later() -> None:
    answers = iter([httpx.Response(401, json={}), httpx.Response(200, json={"id": "1:x"})])
    service = _Service(lambda request: next(answers))
    client, _ = _client(service)
    with pytest.raises(teams("connector").RetryLater, match="rejected the bot's token"):
        await client.send(SERVICE_URL, CONVERSATION, {})
    await client.send(SERVICE_URL, CONVERSATION, {})
    assert len(service.tokens) == 2, "the next call asks for a new token"


async def test_a_token_that_cannot_be_had_is_retried_later_without_repeating_the_secret() -> None:
    secret = keys.client_secret()

    def refuse(request: httpx.Request) -> httpx.Response:
        return httpx.Response(400, json={"error": "invalid_client"})

    http = httpx.AsyncClient(transport=httpx.MockTransport(refuse))

    async def read() -> Any:
        return _credential(secret)

    tokens = teams("connector").TokenProvider(http, read, clock=lambda: NOW)
    with pytest.raises(teams("connector").RetryLater) as later:
        await tokens.token(teams("connector").CONNECTOR_SCOPE)
    assert "HTTP 400" in later.value.reason and secret not in later.value.reason

    async def missing() -> Any:
        raise teams("credential").BotNotConfigured("no usable bot_app credential")

    tokens = teams("connector").TokenProvider(http, missing, clock=lambda: NOW)
    with pytest.raises(teams("connector").RetryLater, match="not set up"):
        await tokens.token(teams("connector").CONNECTOR_SCOPE)


async def test_a_response_whose_header_cannot_be_read_is_retried_later() -> None:
    def odd(request: httpx.Request) -> httpx.Response:
        if str(request.url) == TOKEN_URL:
            return httpx.Response(200, json={"access_token": "at", "expires_in": 3600})
        raise UnicodeEncodeError("ascii", "\u00b2", 0, 1, "ordinal not in range(128)")

    client, _ = _client(_Service(odd))
    with pytest.raises(teams("connector").RetryLater, match="UnicodeEncodeError"):
        await client.send(SERVICE_URL, CONVERSATION, {})


async def test_a_call_that_cannot_connect_is_retried_later() -> None:
    def down(request: httpx.Request) -> httpx.Response:
        if str(request.url) == TOKEN_URL:
            return httpx.Response(200, json={"access_token": "at", "expires_in": 3600})
        raise httpx.ConnectError("refused", request=request)

    client, _ = _client(_Service(down))
    with pytest.raises(teams("connector").RetryLater, match="ConnectError"):
        await client.send(SERVICE_URL, CONVERSATION, {})


@pytest.mark.parametrize(
    ("service_url", "conversation"),
    [
        ("https://evil.example.com/emea/", CONVERSATION),
        ("http://smba.trafficmanager.net/emea/", CONVERSATION),
        ("https://attacker.trafficmanager.net/emea/", CONVERSATION),
        ("https://smba.trafficmanager.net:8443/emea/", CONVERSATION),
        ("https://smba.trafficmanager.net:0/", CONVERSATION),
        ("https://smba.trafficmanager.net:evil/emea/", CONVERSATION),
        ("https://smba.traffic\tmanager.net/emea/", CONVERSATION),
        ("https://smba.trafficmanager.net\n/", CONVERSATION),
        (" https://smba.trafficmanager.net/", CONVERSATION),
        ("https://smba.trafficmanager.net?x=", CONVERSATION),
        ("https://smba.trafficmanager.net#", CONVERSATION),
        ("https://smba.trafficmanager.net/amer/../../../evil", CONVERSATION),
        ("https://smba.trafficmanager.net/amer/%2e%2e/%2e%2e/x", CONVERSATION),
        (SERVICE_URL, "a:1/../../v3/conversations/x"),
        (SERVICE_URL, ".."),
        (SERVICE_URL, "."),
    ],
    ids=[
        "another-host",
        "plain-http",
        "a-host-under-the-allowed-domain",
        "a-port",
        "port-zero",
        "a-port-not-a-number",
        "a-tab",
        "a-newline",
        "a-leading-blank",
        "a-query",
        "a-fragment",
        "dot-dot-segments",
        "encoded-dot-dot-segments",
        "a-path-in-the-conversation-id",
        "conversation-id-dot-dot",
        "conversation-id-dot",
    ],
)
async def test_the_bot_s_token_goes_nowhere_but_a_bot_framework_conversation(
    service_url: str, conversation: str
) -> None:
    service = _Service()
    client, reads = _client(service)
    with pytest.raises(teams("connector").Undeliverable):
        await client.send(service_url, conversation, {})
    assert service.requests == [] and reads == [], "nothing was sent, not even a token request"


async def test_the_request_goes_to_the_service_url_rebuilt_from_its_parts() -> None:
    service = _Service()
    client, _ = _client(service)
    await client.send("https://SMBA.trafficmanager.net/emea", CONVERSATION, {})
    (call,) = service.calls()
    assert str(call.url) == f"https://smba.trafficmanager.net/emea/v3/conversations/{CONVERSATION}/activities"


@pytest.mark.parametrize("bad", ["..", ".", "a/b", "x?y", ""])
async def test_an_update_or_a_member_lookup_with_an_id_that_is_not_a_segment_sends_nothing(bad: str) -> None:
    service = _Service()
    client, reads = _client(service)
    with pytest.raises(teams("connector").ChannelError, match="message id"):
        await client.update(SERVICE_URL, CONVERSATION, bad, {"type": "message"})
    with pytest.raises(teams("connector").ChannelError, match="user id"):
        await client.member(SERVICE_URL, CONVERSATION, bad)
    assert service.requests == [] and reads == [], "nothing was sent, not even a token request"


@pytest.mark.parametrize(
    ("value", "seconds"),
    [
        ("5", 5.0),
        (" 7 ", 7.0),
        ("999999999", 3600.0),
        ("9" * 25, 3600.0),
        ("Fri, 31 Dec 9999 23:59:59 GMT", 3600.0),
        ("Wed, 21 Oct 2015 07:28:00 -0000", 0.0),
        ("Fri, 15 Jan 2027 08:00:30 GMT", 30.0),
        ("\u00b2", None),
        ("\u0663", None),
        ("-5", None),
        ("1.5", None),
        ("soon", None),
        ("9" * 65, None),
        ("", None),
        (None, None),
    ],
)
def test_retry_after_is_bounded_and_anything_malformed_leaves_the_default(value: Any, seconds: float | None) -> None:
    from email.utils import parsedate_to_datetime

    now = parsedate_to_datetime("Fri, 15 Jan 2027 08:00:00 GMT").timestamp()
    assert teams("connector").retry_after_seconds(value, now=now) == seconds


async def test_a_429_with_a_header_byte_outside_ascii_is_retried_with_the_default_backoff() -> None:
    def answer(request: httpx.Request) -> httpx.Response:
        if str(request.url) == TOKEN_URL:
            return httpx.Response(200, json={"access_token": "at", "expires_in": 3600})
        return httpx.Response(429, headers=[(b"Retry-After", b"\xb2")])

    client, _ = _client(_Service(answer))
    with pytest.raises(teams("connector").RetryLater) as later:
        await client.send(SERVICE_URL, CONVERSATION, {})
    assert later.value.retry_after is None


@pytest.mark.parametrize(
    "reply",
    [
        lambda: httpx.Response(200, text="not json"),
        lambda: httpx.Response(200, json=[1]),
        lambda: httpx.Response(200, json={"access_token": "t", "expires_in": "abc"}),
        lambda: httpx.Response(200, json={"access_token": "t", "expires_in": True}),
        lambda: httpx.Response(200, json={"access_token": "t"}),
        lambda: httpx.Response(200, json={"access_token": 5, "expires_in": 3600}),
        lambda: httpx.Response(200, json={"expires_in": 3600}),
    ],
    ids=[
        "not-json",
        "a-list",
        "lifetime-not-a-number",
        "lifetime-a-boolean",
        "no-lifetime",
        "token-a-number",
        "no-token",
    ],
)
async def test_a_token_response_unlike_the_identity_platform_s_is_retried_later(reply: Any) -> None:
    import structlog

    http = httpx.AsyncClient(transport=httpx.MockTransport(lambda request: reply()))

    async def read() -> Any:
        return _credential()

    tokens = teams("connector").TokenProvider(http, read, clock=lambda: NOW)
    with structlog.testing.capture_logs() as logs, pytest.raises(teams("connector").RetryLater):
        await tokens.token(teams("connector").CONNECTOR_SCOPE)
    assert [e["event"] for e in logs] == ["teams_token_failed"]


async def test_a_lifetime_written_as_digits_is_taken() -> None:
    http = httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda request: httpx.Response(200, json={"access_token": "t", "expires_in": "3600"})
        )
    )

    async def read() -> Any:
        return _credential()

    assert await teams("connector").TokenProvider(http, read, clock=lambda: NOW).token("scope") == "t"


async def test_tokens_are_kept_per_scope_so_graph_s_never_reaches_the_connector() -> None:
    service = _Service()
    client, _ = _client(service)
    tokens = client._tokens
    graph = await tokens.token(teams("connector").GRAPH_SCOPE)
    await client.send(SERVICE_URL, CONVERSATION, {})
    scopes = [form["scope"] for form in service.token_requests()]
    assert scopes == [["https://graph.microsoft.com/.default"], ["https://api.botframework.com/.default"]]
    (call,) = service.calls()
    assert call.headers["Authorization"] == f"Bearer {service.tokens[1]}" != f"Bearer {graph}"


async def test_the_request_goes_to_the_rebuilt_url_never_the_string_given(monkeypatch: pytest.MonkeyPatch) -> None:
    """The check and the request read one value: the URL bot_framework_url returns, not the stored string."""
    module = teams("connector")
    monkeypatch.setattr(module, "bot_framework_url", lambda url: "https://smba.trafficmanager.net/rebuilt/")
    service = _Service()
    client, _ = _client(service)
    await client.send(SERVICE_URL, CONVERSATION, {})
    (call,) = service.calls()
    assert str(call.url).startswith("https://smba.trafficmanager.net/rebuilt/v3/conversations/")


async def test_a_lifetime_of_any_size_is_kept_at_most_a_day() -> None:
    def answer(lifetime: Any) -> Any:
        return lambda request: httpx.Response(200, json={"access_token": f"t{lifetime}"[:12], "expires_in": lifetime})

    async def read() -> Any:
        return _credential()

    for lifetime in (10**9, 10**400, "999999999", 1e12):
        clock = [NOW]
        http = httpx.AsyncClient(transport=httpx.MockTransport(answer(lifetime)))
        tokens = teams("connector").TokenProvider(http, read, clock=lambda: clock[0])
        try:
            first = await tokens.token("scope")
        except OverflowError:
            pytest.fail(f"a lifetime of {len(str(lifetime))} digits is a day, not an error")
        day = teams("connector").TOKEN_MAX_SECONDS
        assert day == 24 * 3600, "a token is kept at most a day"
        clock[0] = NOW + day - 301
        assert await tokens.token("scope") == first, "kept until five minutes before a day"
        clock[0] = NOW + day - 299
        tokens._tokens["scope"].value = "stale"
        assert await tokens.token("scope") != "stale", "asked for again within five minutes of a day"
