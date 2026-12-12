"""PUT /config/integrations takes the Teams fields (question cards, spec 2026-12-10, section 6) only as they can be.

An id is a GUID, stored lowercase; the bot's hostname is an HTTPS origin, a
path, a query, a fragment or credentials refused rather than dropped; the
name and description fit the Teams manifest and are one line. A refusal
names the field as one the route knows, refused for its value (a route
that did not know the field would refuse it too, naming it as unknown), and
never repeats the value. None of them is a secret, so the audit row records
them as written.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from httpx import ASGITransport, AsyncClient

from embry0.api.app import create_app
from embry0.config import Embry0Config


@pytest.fixture
def app() -> Any:
    app = create_app(Embry0Config(_env_file=None, auth_dev_mode=True, webhook_dev_mode=True))
    repo = MagicMock()
    repo.get = AsyncMock(return_value={})
    repo.update = AsyncMock(return_value={})
    app.state.integration_repo = repo
    return app


async def _put(app: Any, body: dict[str, Any]) -> Any:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        return await client.put(
            "/api/v1/config/integrations", json=body, headers={"X-Requested-With": "XMLHttpRequest"}
        )


async def test_the_teams_fields_reach_the_repository_as_stored(app: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    recorded: dict[str, Any] = {}

    async def _capture(db: Any, event: str, **kwargs: Any) -> None:
        recorded.update(kwargs.get("details") or {})

    monkeypatch.setattr("embry0.api.v1.config.emit_audit", _capture)
    response = await _put(
        app,
        {
            "teams_app_id": " 0F0E0D0C-0000-1111-2222-333344445555 ",
            "teams_tenant_id": "",
            "bot_public_base_url": "https://Bot.Example.com:8443/",
            "teams_bot_name": " Helper ",
        },
    )
    assert response.status_code == 200, response.text
    stored = {
        "teams_app_id": "0f0e0d0c-0000-1111-2222-333344445555",
        "teams_tenant_id": "",
        "bot_public_base_url": "https://bot.example.com:8443",
        "teams_bot_name": "Helper",
    }
    assert app.state.integration_repo.update.await_args.kwargs == stored, (
        "ids lowercase, the origin bare, names trimmed"
    )
    assert recorded == stored, "none of them is a secret: the audit row says what was set"


@pytest.mark.parametrize(
    ("body", "field"),
    [
        ({"teams_app_id": "my-bot"}, "teams_app_id"),
        ({"teams_catalog_app_id": "0f0e0d0c00001111222233334444555566"}, "teams_catalog_app_id"),
        ({"bot_public_base_url": "http://bot.example.com"}, "bot_public_base_url"),
        ({"bot_public_base_url": "https://bot.example.com/api/v1"}, "bot_public_base_url"),
        ({"bot_public_base_url": "https://user:hunter2@bot.example.com"}, "bot_public_base_url"),
        ({"bot_public_base_url": "https://bot.example.com/?a=1"}, "bot_public_base_url"),
        ({"bot_public_base_url": "https://bot.example.com:99999"}, "bot_public_base_url"),
        ({"teams_bot_name": "x" * 31}, "teams_bot_name"),
        ({"teams_bot_name": "two\nlines"}, "teams_bot_name"),
        ({"teams_bot_short_description": "y" * 81}, "teams_bot_short_description"),
    ],
    ids=[
        "an-id-no-guid",
        "a-guid-without-dashes",
        "http",
        "a-path",
        "credentials",
        "a-query",
        "a-port-out-of-range",
        "a-long-name",
        "a-name-on-two-lines",
        "a-long-description",
    ],
)
async def test_a_teams_field_that_cannot_be_is_refused_naming_it(app: Any, body: dict[str, Any], field: str) -> None:
    response = await _put(app, body)
    assert response.status_code == 422, f"{field}: {response.text}"
    errors = response.json()["detail"]
    assert [e["loc"] for e in errors] == [["body", field]], f"the refusal names the field: {errors}"
    assert errors[0]["type"] != "extra_forbidden", (
        f"{field} is a field the route knows, refused for its value, not as a field it does not know: {errors}"
    )
    assert "hunter2" not in response.text, "a refusal never repeats the value"
    app.state.integration_repo.update.assert_not_awaited()
