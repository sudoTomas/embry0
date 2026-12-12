"""POST /api/v1/teams/messages: the Bot Connector service's endpoint (spec 2026-12-10, section 7.2).

The route is tested twice: in the real app, where no API key, session or
X-Requested-With reaches it and the Bot Framework's JWT is the only
authentication; and on its own router with recording fakes, for what a
verified activity does. The verifier is the real one, given the fake Bot
Framework's keys.
"""

from __future__ import annotations

import importlib
import time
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


def _teams_runtime() -> Any:
    async def app_id() -> str:
        return botframework.APP_ID

    async def tenant_id() -> str:
        return botframework.TENANT

    verifier = teams("verifier").BotFrameworkVerifier(
        fetch=botframework.Endpoint({"teams-key": ["msteams"]}), app_id=app_id, tenant_id=tenant_id
    )
    return SimpleNamespace(verifier=verifier, channel=teams("channel").TeamsChannel(connector=None))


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
    assert path in getattr(rate_limit, "_TEAMS_PREFIXES", ()), "the rate limit gives the route no bucket of its own"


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
            headers={"Content-Type": "application/json"},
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


async def test_a_verified_delivery_is_never_limited_by_refused_requests() -> None:
    """Behind a tunnel every request shares one address. Refused requests fill the bot's bucket; once it is full, a
    request without a token is refused before verification, but a verified delivery still goes through."""
    app, conversations = _limited_app(per_minute=10)
    typing = _activity(type="typing")
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        junk = [(await c.post("/api/v1/teams/messages", json=typing)).status_code for _ in range(15)]
        assert junk == [401] * 10 + [429] * 5, junk
        bad = [
            (await c.post("/api/v1/teams/messages", json=typing, headers={"Authorization": "Bearer x.y.z"})).status_code
            for _ in range(5)
        ]
        assert bad == [401] * 5, "a request with a token is always verified, never refused for the bucket"
        verified = [
            (await c.post("/api/v1/teams/messages", json=typing, headers=_bearer())).status_code for _ in range(20)
        ]
        assert verified == [200] * 20, "verified deliveries go through a full bucket, and are never counted"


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
