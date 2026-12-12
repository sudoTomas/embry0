"""Installing embry0's Teams app for a person through Graph (spec 2026-12-10, section 7.4, D9)."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any
from urllib.parse import parse_qs, unquote

import httpx
import pytest

from tests.unit.interactive.teams import keys, teams

CATALOG = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
TENANT = "11111111-2222-3333-4444-555555555555"
APP_ID = "0f0e0d0c-0000-1111-2222-333344445555"
GRAPH_TOKEN_URL = f"https://login.microsoftonline.com/{TENANT}/oauth2/v2.0/token"
INSTALLED = "https://graph.microsoft.com/v1.0/users/pat@example.com/teamwork/installedApps"


class _Graph:
    def __init__(self, *, listed: list[dict[str, Any]] | None = None, post: int = 201, get: int = 200) -> None:
        self.listed = listed or []
        self.post = post
        self.get = get
        self.requests: list[httpx.Request] = []
        self.scopes: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if str(request.url) == GRAPH_TOKEN_URL:
            self.scopes.append(parse_qs(request.content.decode())["scope"][0])
            return httpx.Response(200, json={"access_token": "gt-" + keys.client_secret(), "expires_in": 3600})
        self.requests.append(request)
        if request.method == "GET":
            return httpx.Response(self.get, json={"value": self.listed})
        if request.url.path.endswith("/upgrade"):
            return httpx.Response(204)
        return httpx.Response(self.post)


def _graph(service: _Graph, catalog: str = CATALOG) -> Any:
    credential = teams("credential").BotCredential(
        app_id=APP_ID, tenant_id=TENANT, secret=teams("credential").parse_app_secret(keys.client_secret())
    )

    async def read() -> Any:
        return credential

    async def catalog_id() -> str:
        return catalog

    http = httpx.AsyncClient(transport=httpx.MockTransport(service))
    tokens = teams("connector").TokenProvider(http, read)
    return teams("installer").GraphInstaller(http, tokens, catalog_app_id=catalog_id)


def _entry(catalog: str = CATALOG, installation: str = "inst-1") -> dict[str, Any]:
    return {"id": installation, "teamsApp": {"id": catalog, "externalId": APP_ID}}


async def test_an_app_already_installed_is_found_and_not_installed_again() -> None:
    service = _Graph(listed=[_entry()])
    graph = _graph(service)
    assert await graph.installation_id("pat@example.com") == "inst-1"
    assert await graph.install("pat@example.com") == "installed"
    assert [r.method for r in service.requests] == ["GET", "GET"]
    assert unquote(str(service.requests[0].url)) == INSTALLED + "?$expand=teamsApp"
    assert service.scopes == ["https://graph.microsoft.com/.default"], "Graph's token, asked for once"


async def test_an_absent_app_is_installed_from_the_catalog() -> None:
    service = _Graph(listed=[_entry("99999999-bbbb-cccc-dddd-eeeeeeeeeeee")])
    assert await _graph(service).install("pat@example.com") == "requested"
    get, post = service.requests
    assert post.method == "POST" and str(post.url) == INSTALLED
    assert json.loads(post.content) == {
        "teamsApp@odata.bind": f"https://graph.microsoft.com/v1.0/appCatalogs/teamsApps/{CATALOG}"
    }


async def test_a_conflict_on_install_means_it_is_installed() -> None:
    assert await _graph(_Graph(post=409)).install("pat@example.com") == "installed"


@pytest.mark.parametrize(("status", "reason"), [(404, "user_not_found"), (403, "forbidden"), (400, "bad_request")])
async def test_graph_s_refusals_name_their_reason(status: int, reason: str) -> None:
    with pytest.raises(teams("installer").InstallRefused) as refused:
        await _graph(_Graph(get=status)).install("pat@example.com")
    assert refused.value.reason == reason


@pytest.mark.parametrize("status", [429, 500, 503])
async def test_a_busy_graph_is_retried_later(status: int) -> None:
    with pytest.raises(teams("connector").RetryLater):
        await _graph(_Graph(get=status)).install("pat@example.com")


async def test_without_a_catalog_id_nothing_is_asked_of_graph() -> None:
    service = _Graph()
    with pytest.raises(teams("installer").InstallRefused) as refused:
        await _graph(service, catalog="").install("pat@example.com")
    assert refused.value.reason == "not_configured" and service.requests == []


@pytest.mark.parametrize("user", ["pat@example.com/../../me", "pat", "pat@example.com?x=1", ""])
async def test_a_user_that_is_not_a_sign_in_name_or_an_id_is_refused_unsent(user: str) -> None:
    service = _Graph()
    with pytest.raises(teams("installer").InstallRefused, match="bad_request"):
        await _graph(service).install(user)
    assert service.requests == []


async def test_a_guest_s_sign_in_name_is_quoted_into_the_path() -> None:
    service = _Graph()
    await _graph(service).installation_id("pat_example.com#EXT#@tenant.example.org")
    assert service.requests[0].url.raw_path.startswith(b"/v1.0/users/pat_example.com%23EXT%23@tenant.example.org/")


async def test_an_upgrade_posts_to_the_installation() -> None:
    service = _Graph()
    await _graph(service).upgrade("pat@example.com", "inst-1")
    (post,) = service.requests
    assert post.method == "POST" and str(post.url) == INSTALLED + "/inst-1/upgrade"


class _Conversations:
    def __init__(self, current: dict[str, Any] | None, claim: dict[str, Any] | None) -> None:
        self.current = current
        self.claim = claim
        self.claims: list[dict[str, Any]] = []

    async def personal(self, person_id: str, *, channel: str) -> dict[str, Any] | None:
        return self.current

    async def claim_install(self, person_id: str, **kwargs: Any) -> dict[str, Any] | None:
        self.claims.append(dict(kwargs, person_id=person_id))
        return self.claim


class _Installer:
    def __init__(self, result: Any) -> None:
        self.result = result
        self.users: list[str] = []

    async def install(self, user: str) -> str:
        self.users.append(user)
        if isinstance(self.result, Exception):
            raise self.result
        return str(self.result)


NOW = datetime(2026, 12, 12, 9, 0, tzinfo=UTC)


@pytest.mark.parametrize(
    ("current", "claim", "result", "status", "asked"),
    [
        ({"state": "active"}, None, "requested", "active", False),
        ({"state": "uninstalled_by_user"}, None, "requested", "gone", False),
        ({"state": "installing"}, None, "requested", "waiting", False),
        (None, {"state": "installing"}, "requested", "requested", True),
        ({"state": "installing"}, {"state": "installing"}, "installed", "installed", True),
    ],
    ids=["active", "removed-by-them", "asked-within-a-day", "asked-now", "installed-but-not-stored"],
)
async def test_a_person_is_installed_for_at_most_once_a_day(
    current: Any, claim: Any, result: str, status: str, asked: bool
) -> None:
    installer = _Installer(result)
    conversations = _Conversations(current, claim)
    person = teams("installer").PersonInstaller(installer, conversations, now=lambda: NOW)
    outcome = await person.ensure("per-0123456789ab", "pat@example.com")
    assert outcome.status == status
    assert installer.users == (["pat@example.com"] if asked else [])
    if conversations.claims:
        assert conversations.claims == [
            {"channel": "teams", "now": NOW, "every": teams("installer").INSTALL_EVERY, "person_id": "per-0123456789ab"}
        ]


async def test_a_refused_install_is_reported_with_its_reason() -> None:
    refusal = teams("installer").InstallRefused("forbidden")
    person = teams("installer").PersonInstaller(
        _Installer(refusal), _Conversations(None, {"state": "installing"}), now=lambda: NOW
    )
    outcome = await person.ensure("per-0123456789ab", "pat@example.com")
    assert (outcome.status, outcome.reason) == ("refused", "forbidden")
