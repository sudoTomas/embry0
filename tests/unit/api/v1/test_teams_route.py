"""POST /api/v1/teams/messages: the Bot Connector service's endpoint (spec 2026-12-10, section 7.2).

The route is tested twice: in the real app, where no API key, session or
X-Requested-With reaches it and the Bot Framework's JWT is the only
authentication; and on its own router with recording fakes, for what a
verified activity does. The verifier is the real one, given the fake Bot
Framework's keys.
"""

from __future__ import annotations

import asyncio
import importlib
import json
import time
from collections.abc import Coroutine
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from tests.unit.interactive.teams import botframework, teams

BOT = "28:" + botframework.APP_ID
PAT = {"id": "29:1PatUser", "aadObjectId": "00000000-aaaa-bbbb-cccc-000000000001"}


class _Conversations:
    """chat_conversations as the route uses it, recording each call."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []

    def __getattr__(self, name: str) -> Any:
        async def record(*args: Any, **kwargs: Any) -> Any:
            self.calls.append((name, args, kwargs))
            if name in ("record_personal", "record_group"):
                return {"id": "chat-0123456789ab", "state": "active", "kind": "personal"}
            if name == "note_service_url":
                return False
            return None

        return record

    def named(self, name: str) -> list[tuple[tuple[Any, ...], dict[str, Any]]]:
        return [(args, kwargs) for called, args, kwargs in self.calls if called == name]


def _checked(person_id: str | None, actor: Any, **more: Any) -> Any:
    """What identity mapping says of an account the platform's record confirmed."""
    import dataclasses

    from embry0.interactive.identity import Identified

    if "checked" not in {f.name for f in dataclasses.fields(Identified)}:
        pytest.fail("identity mapping says whether the platform's record confirmed the account (step 3a, checked)")
    return Identified(person_id, checked=True, object_id=actor.value, user_id=actor.user_id, role="user", **more)


class _Nobody:
    """An identity mapper the platform confirms every sender to, and that maps every account to nobody."""

    async def identify(self, actor: Any, address: Any) -> Any:
        return _checked(None, actor)


def _teams_runtime() -> Any:
    async def app_id() -> str:
        return botframework.APP_ID

    async def tenant_id() -> str:
        return botframework.TENANT

    verifier = teams("verifier").BotFrameworkVerifier(
        fetch=botframework.Endpoint({"teams-key": ["msteams"]}), app_id=app_id, tenant_id=tenant_id
    )
    return SimpleNamespace(verifier=verifier, channel=teams("channel").TeamsChannel(connector=None), identity=_Nobody())


def _route() -> Any:
    try:
        return importlib.import_module("embry0.api.v1.teams")
    except ModuleNotFoundError:
        pytest.fail("embry0.api.v1.teams is the Bot Connector service's endpoint (question cards, step 2)")


def _router_app(conversations: _Conversations) -> FastAPI:
    route = _route()
    app = FastAPI()
    app.include_router(route.router, prefix="/api/v1")
    app.state.teams = _teams_runtime()
    app.state.chat_conversations_repo = conversations
    return app


def _bearer() -> dict[str, str]:
    return {"Authorization": f"Bearer {botframework.token(now=time.time())}"}


def _activity(**changes: Any) -> dict[str, Any]:
    return botframework.activity(**{"from": PAT, "recipient": {"id": BOT}, **changes})


async def _post(app: FastAPI, body: Any, headers: dict[str, str] | None = None) -> Any:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        if isinstance(body, bytes):
            return await client.post("/api/v1/teams/messages", content=body, headers=headers or {})
        return await client.post("/api/v1/teams/messages", json=body, headers=headers or {})


def test_the_route_is_mounted_without_an_api_key() -> None:
    from embry0.api.app import create_app
    from embry0.api.deps import require_auth
    from tests.fixtures.routes import app_routes

    (route,) = [r for r in app_routes(create_app()) if r.path == "/api/v1/teams/messages"] or [None]
    assert route is not None and route.methods == frozenset({"POST"}), "the Bot Connector service's endpoint is mounted"
    calls = [d.call for d in route.dependant.dependencies] if route.dependant is not None else []
    assert require_auth.dependency not in calls, "the Bot Connector service has no API key: its JWT authenticates it"


async def test_in_the_real_app_only_the_bot_framework_s_token_authenticates() -> None:
    """With API keys on, a request carrying no key, no session and no X-Requested-With reaches the handler, which
    alone decides: the Bot Framework's token, or 401."""
    from embry0.api.app import create_app
    from embry0.config import Embry0Config

    config = Embry0Config(_env_file=None, auth_dev_mode=False, webhook_dev_mode=False, api_key="k" * 40)
    app = create_app(config)
    conversations = _Conversations()
    app.state.teams = _teams_runtime()
    app.state.chat_conversations_repo = conversations
    refused = await _post(app, _activity())
    assert refused.status_code == 401 and refused.json() == {"error": "no_token"}, refused.text
    answered = await _post(app, _activity(type="message", text="hello"), _bearer())
    assert answered.status_code == 200, answered.text


async def test_a_refused_request_says_only_its_rule() -> None:
    conversations = _Conversations()
    app = _router_app(conversations)
    other_tenant = _activity(channelData={"tenant": {"id": "99999999-2222-3333-4444-555555555555"}})
    response = await _post(app, other_tenant, _bearer())
    assert (response.status_code, response.json()) == (403, {"error": "tenant"})
    assert conversations.calls == [], "a refused request touches nothing"


async def test_a_body_that_is_not_an_activity_is_a_bad_request() -> None:
    app = _router_app(_Conversations())
    assert (await _post(app, b"{not json", _bearer())).status_code == 400
    assert (await _post(app, [1, 2], _bearer())).status_code == 400


async def test_without_the_teams_runtime_the_route_is_unavailable() -> None:
    app = _router_app(_Conversations())
    app.state.teams = None
    response = await _post(app, _activity(), _bearer())
    assert (response.status_code, response.json()) == (503, {"error": "teams_unavailable"})


async def test_an_install_stores_the_person_s_conversation() -> None:
    conversations = _Conversations()
    install = _activity(
        type="installationUpdate",
        action="add",
        conversation={"id": "a:1AbCdEf-ghIJ_kl", "conversationType": "personal"},
        channelData={"tenant": {"id": botframework.TENANT}, "settings": {"backgroundInstall": True}},
    )
    response = await _post(_router_app(conversations), install, _bearer())
    assert response.status_code == 200, response.text
    ((args, kwargs),) = conversations.named("record_personal")
    assert args == ("a:1AbCdEf-ghIJ_kl",)
    assert kwargs["channel"] == "teams" and kwargs["service_url"] == botframework.SERVICE_URL
    assert (kwargs["platform_user_id"], kwargs["entra_object_id"]) == ("29:1PatUser", PAT["aadObjectId"])


async def test_an_install_is_the_person_s_the_runtime_s_identity_mapping_finds() -> None:
    asked: list[str] = []

    class Mapper:
        async def identify(self, actor: Any, address: Any) -> Any:

            asked.append(actor.value)
            return _checked("per-0123456789ab", actor, email="pat@example.com", name="Pat")

    conversations = _Conversations()
    app = _router_app(conversations)
    app.state.teams.identity = Mapper()
    install = _activity(
        type="installationUpdate",
        action="add",
        conversation={"id": "a:1AbCdEf-ghIJ_kl", "conversationType": "personal"},
        channelData={"tenant": {"id": botframework.TENANT}},
    )
    response = await _post(app, install, _bearer())
    assert response.status_code == 200, response.text
    assert asked == [PAT["aadObjectId"]], "the route maps the installing account with the runtime's mapper"
    ((_args, kwargs),) = conversations.named("record_personal")
    assert (kwargs.get("person_id"), kwargs.get("account_email")) == ("per-0123456789ab", "pat@example.com")


async def test_the_bot_added_to_a_group_chat_stores_it() -> None:
    conversations = _Conversations()
    added = _activity(
        type="conversationUpdate",
        membersAdded=[{"id": BOT}],
        conversation={"id": "19:abc@thread.v2", "conversationType": "groupChat", "isGroup": True},
    )
    assert (await _post(_router_app(conversations), added, _bearer())).status_code == 200
    ((args, kwargs),) = conversations.named("record_group")
    assert args == ("19:abc@thread.v2",) and kwargs["tenant_id"] == botframework.TENANT


async def test_a_press_is_answered_with_not_yet_until_card_actions() -> None:
    conversations = _Conversations()
    press = _activity(
        name="adaptiveCard/action",
        value={"action": {"type": "Action.Execute", "verb": "embry0.answer", "data": {"card": "qc-1", "choice": "a"}}},
    )
    response = await _post(_router_app(conversations), press, _bearer())
    assert response.status_code == 200
    assert response.json() == {
        "statusCode": 200,
        "type": "application/vnd.microsoft.activity.message",
        "value": "embry0 cannot take answers from Teams yet. Answer this on the dashboard.",
    }
    submit = _activity(type="message", value={"card": "qc-1", "choice": "a", "verb": "embry0.answer"})
    response = await _post(_router_app(conversations), submit, _bearer())
    assert response.status_code == 200 and response.content == b""


async def test_every_verified_activity_keeps_the_service_url_current() -> None:
    conversations = _Conversations()
    moved = "https://smba.trafficmanager.net/amer/"
    token = botframework.token(now=time.time(), serviceurl=moved)
    response = await _post(
        _router_app(conversations), _activity(type="typing", serviceUrl=moved), {"Authorization": f"Bearer {token}"}
    )
    assert response.status_code == 200
    ((args, kwargs),) = conversations.named("note_service_url")
    assert args == ("a:1AbCdEf-ghIJ_kl",) and kwargs["service_url"] == moved and kwargs["channel"] == "teams"


def test_the_middleware_knows_the_route() -> None:
    """Exempt from CSRF (the service sends no X-Requested-With), body-capped, and rate-limited by address under a
    bucket of its own, as the Telegram callback is."""
    from embry0.api.middleware import body_size, csrf, rate_limit

    path = "/api/v1/teams/messages"
    assert any(path.startswith(prefix) for prefix in csrf._EXEMPT_PREFIXES), "CSRF does not exempt the route"
    assert not any("/api/v1/teams/other".startswith(prefix) for prefix in csrf._EXEMPT_PREFIXES), (
        "the exemption is the route alone, not every path under /api/v1/teams/"
    )
    assert path in body_size.PROTECTED_PATHS, "the body cap does not cover the route"
    assert path in getattr(rate_limit, "_TEAMS_PREFIXES", ()), (
        "the API's per-address limit passes the route through to its own limits"
    )


async def test_a_body_nested_too_deep_to_read_is_a_bad_request() -> None:
    from embry0.api.app import create_app
    from embry0.config import Embry0Config

    app = create_app(Embry0Config(_env_file=None, auth_dev_mode=False, webhook_dev_mode=False, api_key="k" * 40))
    app.state.teams = _teams_runtime()
    app.state.chat_conversations_repo = _Conversations()
    async with AsyncClient(transport=ASGITransport(app=app, raise_app_exceptions=False), base_url="http://test") as c:
        response = await c.post(
            "/api/v1/teams/messages",
            content=b"[" * 200_000 + b"]" * 200_000,
            headers={"Content-Type": "application/json", **_bearer()},
        )
    assert response.status_code == 400, f"a body nested too deep is a bad request: {response.status_code}"
    assert response.json() == {"error": "invalid_json"}


def _limited_app(per_minute: int) -> tuple[FastAPI, _Conversations]:
    from embry0.api.app import create_app
    from embry0.config import Embry0Config

    config = Embry0Config(
        _env_file=None,
        auth_dev_mode=False,
        webhook_dev_mode=False,
        api_key="k" * 40,
        webhook_rate_limit_per_minute=per_minute,
    )
    app = create_app(config)
    conversations = _Conversations()
    app.state.teams = _teams_runtime()
    app.state.chat_conversations_repo = conversations
    return app, conversations


FORGED = {"Authorization": "Bearer a.b.c"}


async def test_a_verified_delivery_is_never_limited_by_refused_requests() -> None:
    """Behind a tunnel every request shares one address. Refused requests fill the bot's bucket; once it is full, a
    request without a token is refused before anything is checked, but a verified delivery still goes through."""
    app, conversations = _limited_app(per_minute=10)
    typing = _activity(type="typing")
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        junk = [(await c.post("/api/v1/teams/messages", json=typing)).status_code for _ in range(15)]
        assert junk == [401] * 10 + [429] * 5, junk
        verified = [
            (await c.post("/api/v1/teams/messages", json=typing, headers=_bearer())).status_code for _ in range(20)
        ]
        assert verified == [200] * 20, "verified deliveries go through a full bucket, and are never counted"


async def test_a_flood_of_forged_tokens_is_limited_while_verified_deliveries_pass() -> None:
    """A token the Bot Framework did not sign is counted and, once a minute's worth is, refused with 429. A token it
    signed never fails that check, so verified deliveries still go through the full bucket."""
    app, _ = _limited_app(per_minute=10)
    typing = _activity(type="typing")
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        forged = [(await c.post("/api/v1/teams/messages", json=typing, headers=FORGED)).status_code for _ in range(30)]
        verified = [
            (await c.post("/api/v1/teams/messages", json=typing, headers=_bearer())).status_code for _ in range(10)
        ]
        lowercase = {"Authorization": "bearer " + _bearer()["Authorization"].split(" ", 1)[1]}
        also = (await c.post("/api/v1/teams/messages", json=typing, headers=lowercase)).status_code
    assert forged == [401] * 10 + [429] * 20, f"forged tokens past the limit are refused with 429: {forged}"
    assert verified == [200] * 10 and also == 200, "verified deliveries still pass the full bucket"


async def test_a_forged_token_is_refused_before_the_body_is_parsed_or_the_database_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The token is checked first, with no body and no database: the configuration is read once for many requests."""
    import httpx

    from embry0.api.app import create_app
    from embry0.config import Embry0Config
    from tests.unit.interactive.teams import keys

    route = _route()
    parsed: list[int] = []
    real_loads = route.json.loads

    def spy(raw: Any, *args: Any, **kwargs: Any) -> Any:
        if len(raw) > 100_000:  # the body; the token's header and Microsoft's documents are far smaller
            parsed.append(len(raw))
        return real_loads(raw, *args, **kwargs)

    monkeypatch.setattr(route.json, "loads", spy)

    class Integration:
        reads = 0

        async def get(self) -> dict[str, Any]:
            Integration.reads += 1
            return {"teams_app_id": botframework.APP_ID, "teams_tenant_id": botframework.TENANT}

    def microsoft(request: httpx.Request) -> httpx.Response:
        if "openidconfiguration" in str(request.url):
            return httpx.Response(200, json={"jwks_uri": botframework.JWKS_URI})
        public = botframework.key("teams-key").as_dict(private=False)
        entry = {"kty": "RSA", "kid": "teams-key", "n": public["n"], "e": public["e"], "endorsements": ["msteams"]}
        return httpx.Response(200, json={"keys": [entry]})

    from types import SimpleNamespace as Frozen

    monkeypatch.setattr(teams("runtime"), "time", Frozen(monotonic=lambda: 1000.0), raising=False)
    runtime = teams("runtime").build_teams(
        integration=Integration(),
        credentials=None,
        secrets=None,
        people=None,
        conversations=None,
        http=httpx.AsyncClient(transport=httpx.MockTransport(microsoft)),
    )
    app = create_app(
        Embry0Config(_env_file=None, auth_dev_mode=False, webhook_dev_mode=False, api_key=keys.client_secret())
    )
    app.state.teams = runtime
    app.state.chat_conversations_repo = _Conversations()
    big = json.dumps({"a": [{}] * 150_000}).encode()
    forged_token = botframework.token(now=time.time(), kid="stranger")
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        for headers in (FORGED, {"Authorization": f"Bearer {forged_token}"}):
            for _ in range(20):
                await c.post(
                    "/api/v1/teams/messages", content=big, headers={**headers, "Content-Type": "application/json"}
                )
    assert parsed == [], f"a forged token's body was parsed ({len(parsed)} times)"
    assert Integration.reads == 1, f"40 forged requests read the configuration {Integration.reads} times, not once"


async def test_refusals_are_kept_in_a_bounded_store() -> None:
    """However many refused requests come, each address keeps at most a minute's limit of them."""
    route = _route()
    limits_class = getattr(route, "RefusalLimits", None)
    assert limits_class is not None, "refused requests are counted in a bounded store (RefusalLimits)"
    clock = [1000.0]
    limits = limits_class(120, clock=lambda: clock[0])
    for _ in range(10):
        for _ in range(2000):
            limits.record("127.0.0.1")
        clock[0] += 61
    assert limits.stored() <= 120, f"{limits.stored()} refusals kept for one address"
    assert not limits.full("127.0.0.1"), "a minute on, none of them counts"
    for n in range(5000):
        limits.record(f"10.0.{n // 250}.{n % 250}")
    assert len(limits._hits) <= route.MAX_SOURCES, "and the addresses kept are bounded too"


async def test_refused_requests_through_the_app_keep_a_bounded_store() -> None:
    app, _ = _limited_app(per_minute=120)
    route = _route()
    limits_class = getattr(route, "RefusalLimits", None)
    log_class = getattr(route, "RefusalLog", None)
    assert limits_class is not None and log_class is not None, "the route keeps its own bounded refusal count"
    clock = [1000.0]
    app.state.teams_guards = (limits_class(120, clock=lambda: clock[0]), log_class(clock=lambda: clock[0]))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        for _ in range(4):
            for _ in range(300):
                await c.post("/api/v1/teams/messages", json={}, headers=FORGED)
            clock[0] += 61
    assert app.state.teams_guards[0].stored() <= 120


async def test_refusals_are_logged_at_most_once_a_minute_per_reason() -> None:
    import structlog

    app, _ = _limited_app(per_minute=10)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        with structlog.testing.capture_logs() as logs:
            for _ in range(200):
                await c.post("/api/v1/teams/messages", json={}, headers=FORGED)
    refused = [e for e in logs if e["event"] == "teams_request_refused"]
    assert [(e["reason"], e["status"]) for e in refused] == [("signature", 401), ("signature", 429)], (
        f"one line per reason and status, a limited refusal under its own reason: {refused}"
    )
    assert "authorization" not in str(logs).lower() and "a.b.c" not in str(logs)


async def test_verified_deliveries_do_not_fill_the_bucket() -> None:
    app, _ = _limited_app(per_minute=5)
    typing = _activity(type="typing")
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        for _ in range(20):
            assert (await c.post("/api/v1/teams/messages", json=typing, headers=_bearer())).status_code == 200
        first = (await c.post("/api/v1/teams/messages", json=typing)).status_code
    assert first == 401, "twenty verified deliveries left the bucket empty: the next refused request is still answered"


async def test_a_body_over_a_mebibyte_is_refused_before_it_is_read() -> None:
    from embry0.api.app import create_app
    from embry0.config import Embry0Config

    app = create_app(Embry0Config(_env_file=None, auth_dev_mode=False, webhook_dev_mode=False, api_key="k" * 40))
    conversations = _Conversations()
    app.state.teams = _teams_runtime()
    app.state.chat_conversations_repo = conversations
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        over = await c.post(
            "/api/v1/teams/messages",
            content=b"{" + b" " * (1024 * 1024) + b"}",
            headers={"Content-Type": "application/json"},
        )
        at = await c.post(
            "/api/v1/teams/messages",
            content=b" " * (1024 * 1024 - 2) + b"{}",
            headers={"Content-Type": "application/json"},
        )
    assert (over.status_code, over.json()) == (413, {"error": "too_large"})
    assert at.status_code == 401, "a mebibyte is read, and then refused for its missing token"
    assert conversations.calls == []


async def test_a_key_outage_s_refusals_are_not_counted() -> None:
    """A 503 says the Bot Framework's keys could not be read: Microsoft's deliveries get it too, so it never fills the
    bucket that refused requests are limited by."""
    app, _ = _limited_app(per_minute=5)

    async def outage(authorization: Any) -> Any:
        raise teams("verifier").Refused(503, "keys_unavailable", "the Bot Framework's keys could not be read")

    app.state.teams.verifier.authenticate = outage
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        codes = [(await c.post("/api/v1/teams/messages", json={}, headers=_bearer())).status_code for _ in range(12)]
    assert codes == [503] * 12, f"a key outage's refusals filled the bucket: {codes}"


async def test_a_cause_such_as_another_tenant_still_shows_while_the_limit_is_reached() -> None:
    import structlog

    app, _ = _limited_app(per_minute=5)
    other_tenant = _activity(type="typing", channelData={"tenant": {"id": "99999999-2222-3333-4444-555555555555"}})
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        for _ in range(10):
            await c.post("/api/v1/teams/messages", json={}, headers=FORGED)
        with structlog.testing.capture_logs() as logs:
            answered = await c.post("/api/v1/teams/messages", json=other_tenant, headers=_bearer())
    assert answered.status_code == 429
    refused = [(e["reason"], e["status"]) for e in logs if e["event"] == "teams_request_refused"]
    assert refused == [("tenant", 429)], f"the limited refusal is logged under its own reason: {refused}"


async def test_the_api_s_own_limit_never_counts_the_route() -> None:
    """The API's per-address limit (API_RATE_LIMIT_PER_MINUTE) would put Microsoft in one bucket with every request
    behind the tunnel: the route is passed through to its own limits."""
    from embry0.api.app import create_app
    from embry0.config import Embry0Config

    config = Embry0Config(
        _env_file=None,
        auth_dev_mode=False,
        webhook_dev_mode=False,
        api_key="k" * 40,
        api_rate_limit_per_minute=20,
        webhook_rate_limit_per_minute=10_000,
    )
    app = create_app(config)
    app.state.teams = _teams_runtime()
    app.state.chat_conversations_repo = _Conversations()
    typing = _activity(type="typing")
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        forged = [(await c.post("/api/v1/teams/messages", json=typing, headers=FORGED)).status_code for _ in range(40)]
        verified = [
            (await c.post("/api/v1/teams/messages", json=typing, headers=_bearer())).status_code for _ in range(5)
        ]
    assert forged == [401] * 40, f"the API's limit of 20 a minute counted the route: {forged}"
    assert verified == [200] * 5, f"verified deliveries after 40 refused requests: {verified}"


async def test_a_database_outage_answers_503_without_a_read_per_request(monkeypatch: pytest.MonkeyPatch) -> None:
    """While the configuration's store fails, requests are answered from the last good read for a while, then 503,
    and the store is asked at most once every few seconds, however many requests come."""
    import httpx

    from embry0.api.app import create_app
    from embry0.config import Embry0Config

    clock = [5000.0]
    monkeypatch.setattr(teams("runtime"), "time", type("T", (), {"monotonic": staticmethod(lambda: clock[0])}))

    class Integration:
        reads = 0
        fail = False

        async def get(self) -> dict[str, Any]:
            Integration.reads += 1
            if Integration.fail:
                raise ConnectionError("the database is down")
            return {"teams_app_id": botframework.APP_ID, "teams_tenant_id": botframework.TENANT}

    def microsoft(request: httpx.Request) -> httpx.Response:
        if "openidconfiguration" in str(request.url):
            return httpx.Response(200, json={"jwks_uri": botframework.JWKS_URI})
        public = botframework.key("teams-key").as_dict(private=False)
        entry = {"kty": "RSA", "kid": "teams-key", "n": public["n"], "e": public["e"], "endorsements": ["msteams"]}
        return httpx.Response(200, json={"keys": [entry]})

    app = create_app(Embry0Config(_env_file=None, auth_dev_mode=False, webhook_dev_mode=False, api_key="k" * 40))
    app.state.teams = teams("runtime").build_teams(
        integration=Integration(),
        credentials=None,
        secrets=None,
        people=None,
        conversations=None,
        http=httpx.AsyncClient(transport=httpx.MockTransport(microsoft)),
    )
    app.state.chat_conversations_repo = _Conversations()
    typing = _activity(type="typing")
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://test") as c:
        assert (await c.post("/api/v1/teams/messages", json=typing, headers=_bearer())).status_code == 200
        Integration.fail = True
        clock[0] += 10
        before = Integration.reads
        stale = [(await c.post("/api/v1/teams/messages", json=typing, headers=_bearer())).status_code for _ in range(5)]
        assert stale == [200] * 5, f"the last good read serves while the store fails: {stale}"
        clock[0] += 300
        codes = [(await c.post("/api/v1/teams/messages", json={}, headers=FORGED)).status_code for _ in range(50)]
        reads = Integration.reads - before
    assert codes == [503] * 50, f"50 requests in a long outage were answered {sorted(set(codes))}, not 503"
    assert reads <= 2, f"the failing store was read {reads} times for 55 requests, not once per few seconds"


#: Turns of the event loop a request is given before it counts as held up. When nothing in its path waits on real time,
#: a thread or a socket, a request needs a fixed number of turns, set by the code and not by the host's load (about 50
#: here); this is many times that.
TURNS = 1000


async def _answered(requests: list[Coroutine[Any, Any, str]], left: list[asyncio.Task[str]]) -> list[str]:
    """Each request's answer, all run at once, or ``"held up"`` for one still waiting after :data:`TURNS` turns of the
    event loop. Those are cancelled and put in ``left``, for the caller to await once it has released what they wait
    on.

    The bound is a count of turns, not seconds: on a loaded host each turn takes longer, and the outcome is the same."""
    tasks = [asyncio.ensure_future(request) for request in requests]
    for _ in range(TURNS):
        if all(task.done() for task in tasks):
            break
        await asyncio.sleep(0)  # one turn: every callback ready to run, runs
    held = [task for task in tasks if not task.done()]
    for task in held:
        task.cancel()  # it is done only once it next runs, so it still reads as held up below
    left.extend(held)
    return ["held up" if task in held else task.result() for task in tasks]


async def test_a_configuration_read_that_hangs_holds_up_no_request(monkeypatch: pytest.MonkeyPatch) -> None:
    """A store that hangs instead of failing, and whose cancellation waits for the server as asyncpg's does: requests
    arriving meanwhile are answered from the held read, forged ones refused and verified ones taken, the request that
    started the read is answered when it times out, and once the held read is past five minutes every request is
    answered 503: another read starts then, as the one given up on is five minutes old, and it hangs and is given up
    on too without holding up a request.

    The read is given no time before it times out, so nothing here waits on real time: a request is answered within
    some turns of the event loop or waits on the hanging read, which is released only once each has had its turns."""
    import httpx

    from embry0.api.app import create_app
    from embry0.config import Embry0Config

    runtime = teams("runtime")
    clock = [5000.0]
    monkeypatch.setattr(runtime, "time", type("T", (), {"monotonic": staticmethod(lambda: clock[0])}))
    monkeypatch.setattr(runtime, "SETTINGS_READ_SECONDS", 0.0)
    release = asyncio.Event()

    class Integration:
        hang = False
        hung = 0

        async def get(self) -> dict[str, Any]:
            if Integration.hang:
                Integration.hung += 1
                try:
                    await release.wait()
                finally:
                    await asyncio.shield(release.wait())  # the connection goes back once the server answers
            return {"teams_app_id": botframework.APP_ID, "teams_tenant_id": botframework.TENANT}

    def microsoft(request: httpx.Request) -> httpx.Response:
        if "openidconfiguration" in str(request.url):
            return httpx.Response(200, json={"jwks_uri": botframework.JWKS_URI})
        public = botframework.key("teams-key").as_dict(private=False)
        entry = {"kty": "RSA", "kid": "teams-key", "n": public["n"], "e": public["e"], "endorsements": ["msteams"]}
        return httpx.Response(200, json={"keys": [entry]})

    app = create_app(Embry0Config(_env_file=None, auth_dev_mode=False, webhook_dev_mode=False, api_key="k" * 40))
    app.state.teams = runtime.build_teams(
        integration=Integration(),
        credentials=None,
        secrets=None,
        people=None,
        conversations=None,
        http=httpx.AsyncClient(transport=httpx.MockTransport(microsoft)),
    )
    app.state.chat_conversations_repo = _Conversations()
    typing = _activity(type="typing")
    async with AsyncClient(transport=ASGITransport(app=app, raise_app_exceptions=False), base_url="http://test") as c:
        before = (await c.post("/api/v1/teams/messages", json=typing, headers=_bearer())).status_code
        assert before == 200, (
            f"the request before the hang was answered {before}, not 200: was the read, given no time here, cancelled "
            "before it ran?"
        )
        Integration.hang = True
        clock[0] += 10

        async def status(body: Any, headers: dict[str, str]) -> str:
            return str((await c.post("/api/v1/teams/messages", json=body, headers=headers)).status_code)

        left: list[asyncio.Task[str]] = []
        try:
            codes = await _answered(
                [status({}, FORGED) for _ in range(50)] + [status(typing, _bearer()) for _ in range(5)], left
            )
            hung = Integration.hung
            clock[0] += 300
            late = await _answered(
                [status({}, FORGED) for _ in range(20)] + [status(typing, _bearer()) for _ in range(5)], left
            )
        finally:
            release.set()  # a read left hanging would hold up the event loop's teardown
            await asyncio.gather(*left, return_exceptions=True)
    assert sorted(codes) == sorted(["401"] * 50 + ["200"] * 5), f"while a read hangs: {sorted(set(codes))}"
    assert hung == 1, f"{hung} reads hung while the first batch was answered, not one"
    assert late == ["503"] * 25, f"past five minutes, while the read still hangs: {sorted(set(late))}"


class _Settings:
    """The configuration as the route's verifier reads it, changed or made unreadable while a body is on its way."""

    def __init__(self) -> None:
        self.values = {"app_id": botframework.APP_ID, "tenant_id": botframework.TENANT}
        self.down = False

    def reader(self, key: str) -> Any:
        async def read() -> str:
            if self.down:
                raise teams("runtime").SettingsUnavailable("the integration configuration could not be read")
            return self.values[key]

        return read


async def _post_slowly(app: FastAPI, body: bytes, headers: dict[str, str], meanwhile: Any) -> tuple[int, Any]:
    """POST ``body`` straight to the ASGI app, running ``meanwhile`` before the body arrives: the token is checked
    first, and the body comes after it. The status and the JSON answered."""
    import asyncio

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": "/api/v1/teams/messages",
        "raw_path": b"/api/v1/teams/messages",
        "query_string": b"",
        "root_path": "",
        "server": ("test", 80),
        "client": ("127.0.0.1", 50000),
        "headers": [
            (b"host", b"test"),
            (b"content-type", b"application/json"),
            (b"content-length", str(len(body)).encode()),
            *((k.lower().encode(), v.encode()) for k, v in headers.items()),
        ],
    }
    delivered = False

    async def receive() -> dict[str, Any]:
        nonlocal delivered
        if not delivered:
            delivered = True
            meanwhile()
            return {"type": "http.request", "body": body, "more_body": False}
        await asyncio.Event().wait()
        return {"type": "http.disconnect"}

    sent: list[dict[str, Any]] = []

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    await app(scope, receive, send)
    status = next(m["status"] for m in sent if m["type"] == "http.response.start")
    answer = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
    return status, json.loads(answer) if answer else None


@pytest.mark.parametrize(
    ("change", "expected"),
    [
        ("nothing changed", (200, None)),
        ("the tenant changed", (403, {"error": "tenant"})),
        ("the app id changed", (401, {"error": "audience"})),
        ("no configuration readable within five minutes", (503, {"error": "configuration_unavailable"})),
        ("the token expired", (401, {"error": "expired"})),
    ],
    ids=["unchanged", "tenant", "app-id", "unreadable", "expired"],
)
async def test_the_token_s_configuration_and_time_hold_when_the_body_arrives(
    change: str, expected: tuple[int, Any]
) -> None:
    """The body is read after the token is checked, with no deadline of its own: what changed meanwhile, the
    configuration (another tenant or app, or no readable configuration past the cache's five minutes) or the time
    (the token expired), refuses the request as it would have before the body was read."""
    clock = [botframework.NOW]
    settings = _Settings()
    verifier = teams("verifier").BotFrameworkVerifier(
        fetch=botframework.Endpoint({"teams-key": ["msteams"]}),
        app_id=settings.reader("app_id"),
        tenant_id=settings.reader("tenant_id"),
        clock=lambda: clock[0],
    )
    app = _router_app(_Conversations())
    app.state.teams = SimpleNamespace(verifier=verifier, channel=teams("channel").TeamsChannel(connector=None))

    def meanwhile() -> None:
        if change == "the tenant changed":
            settings.values["tenant_id"] = "99999999-2222-3333-4444-555555555555"
        elif change == "the app id changed":
            settings.values["app_id"] = "99999999-0000-1111-2222-333344445555"
        elif change.startswith("no configuration"):
            settings.down = True
        elif change == "the token expired":
            clock[0] += 2 * 3600

    body = json.dumps(_activity(type="typing")).encode()
    headers = {"Authorization": f"Bearer {botframework.token(now=botframework.NOW)}"}
    answered = await _post_slowly(app, body, headers, meanwhile)
    assert answered == expected, f"with {change} while the body was on its way: {answered}"
