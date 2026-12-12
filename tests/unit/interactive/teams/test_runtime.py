"""The Teams pieces as a deployment runs them: each reads the integration configuration and the registry's credential
when it needs them (spec 2026-12-10, section 7). Production cannot work without this wiring, and every piece would
construct happily without it, so it is pinned here."""

from __future__ import annotations

import json
import time
from typing import Any
from urllib.parse import parse_qs

import httpx
import pytest

from tests.unit.interactive.teams import botframework, keys, teams

CATALOG = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
CONFIG = {
    "teams_app_id": botframework.APP_ID,
    "teams_tenant_id": botframework.TENANT,
    "teams_catalog_app_id": CATALOG,
    "bot_public_base_url": "https://bot.example.org",
}


class _Integration:
    async def get(self) -> dict[str, Any]:
        return dict(CONFIG)


class _Credentials:
    def __init__(self, secret: str) -> None:
        self.secret = secret

    async def usable_of_kind(self, kind: str) -> list[dict[str, Any]]:
        assert kind == "bot_app"
        return [{"id": "cred-000000000001", "secret_ciphertext": "enc:" + self.secret}]


class _Secrets:
    async def decrypt(self, ciphertext: str) -> str:
        return ciphertext.removeprefix("enc:")


class _Conversations:
    async def personal(self, person_id: str, *, channel: str) -> None:
        return None

    async def claim_install(self, person_id: str, **kwargs: Any) -> dict[str, Any]:
        return {"state": "installing"}


class _Microsoft:
    """The Bot Framework's metadata and keys, the token endpoint and Graph, recording each request."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        url = str(request.url)
        if url == teams("verifier").OPENID_METADATA_URL:
            return httpx.Response(
                200, json={"jwks_uri": botframework.JWKS_URI, "id_token_signing_alg_values_supported": ["RS256"]}
            )
        if url == botframework.JWKS_URI:
            public = botframework.key("teams-key").as_dict(private=False)
            entry = {"kty": "RSA", "kid": "teams-key", "n": public["n"], "e": public["e"], "endorsements": ["msteams"]}
            return httpx.Response(200, json={"keys": [entry]})
        if url.startswith("https://login.microsoftonline.com/"):
            return httpx.Response(200, json={"access_token": "at-" + keys.client_secret(), "expires_in": 3600})
        if request.method == "GET":
            return httpx.Response(200, json={"value": []})
        return httpx.Response(201)


def _runtime(secret: str) -> tuple[Any, _Microsoft]:
    microsoft = _Microsoft()
    http = httpx.AsyncClient(transport=httpx.MockTransport(microsoft))
    runtime = teams("runtime").build_teams(
        integration=_Integration(),
        credentials=_Credentials(secret),
        secrets=_Secrets(),
        conversations=_Conversations(),
        http=http,
    )
    return runtime, microsoft


async def test_the_verifier_reads_the_configured_app_and_microsoft_s_keys() -> None:
    runtime, microsoft = _runtime(keys.client_secret())
    token = botframework.token(now=time.time())
    verified = await runtime.verifier.verify(f"Bearer {token}", botframework.activity())
    assert verified.claims["aud"] == botframework.APP_ID
    assert [str(r.url) for r in microsoft.requests] == [teams("verifier").OPENID_METADATA_URL, botframework.JWKS_URI]


async def test_tokens_sign_in_as_the_configured_app_with_the_registry_s_credential() -> None:
    secret = keys.client_secret()
    runtime, microsoft = _runtime(secret)
    await runtime.tokens.token(teams("connector").CONNECTOR_SCOPE)
    (request,) = microsoft.requests
    assert str(request.url) == f"https://login.microsoftonline.com/{botframework.TENANT}/oauth2/v2.0/token"
    form = parse_qs(request.content.decode())
    assert form["client_id"] == [botframework.APP_ID] and form["client_secret"] == [secret]


async def test_the_installer_installs_the_configured_catalog_app() -> None:
    runtime, microsoft = _runtime(keys.client_secret())
    outcome = await runtime.installer.ensure("per-0123456789ab", "pat@example.com")
    assert outcome.status == "requested"
    post = microsoft.requests[-1]
    assert post.method == "POST" and json.loads(post.content) == {
        "teamsApp@odata.bind": f"https://graph.microsoft.com/v1.0/appCatalogs/teamsApps/{CATALOG}"
    }
    assert runtime.channel.name == "teams"
    await runtime.aclose()
    assert runtime.http.is_closed


async def test_a_script_opens_it_from_the_orchestrator_s_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """The smoke script's runtime is built as the orchestrator's is: its database, its secrets, its credential."""
    import embry0.storage.database as database

    opened_pools: list[Any] = []

    class _Pool:
        def __init__(self, url: str, **kwargs: Any) -> None:
            self.url = url
            self.closed = False
            opened_pools.append(self)

        async def connect(self) -> None:
            pass

        async def close(self) -> None:
            self.closed = True

    monkeypatch.setattr(database, "DatabasePool", _Pool)
    monkeypatch.setenv("DATABASE_URL", "postgresql://embry0@db.example.org/embry0")
    monkeypatch.setenv("ENVIRONMENT_SECRET_KEY", "k" * 44)
    opened = await teams("runtime").open_from_environment()
    (pool,) = opened_pools
    assert pool.url == "postgresql://embry0@db.example.org/embry0"
    assert opened.conversations._db is pool and opened.integration._db is pool
    assert opened.teams.channel.name == "teams"
    await opened.aclose()
    assert pool.closed and opened.teams.http.is_closed
