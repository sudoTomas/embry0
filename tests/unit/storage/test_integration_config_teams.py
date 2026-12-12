"""The Teams fields of the integration configuration (question cards, spec 2026-12-10, section 6), stored.

They live in the database row alone, with no environment variable. Until an
operator sets them there is no Teams app, and the bot is named after the
project with its tagline; a stored name or description replaces those, and
an empty one is the default again.
"""

from __future__ import annotations

import pytest

from embry0.storage.database import DatabasePool
from embry0.storage.repositories.integration_config import IntegrationConfigRepository

pytestmark = pytest.mark.requires_postgres

UNSET = {
    "teams_app_id": "",
    "teams_tenant_id": "",
    "teams_catalog_app_id": "",
    "bot_public_base_url": "",
    "teams_bot_name": "embry0",
    "teams_bot_short_description": "Software that is alive.",
}


def _teams(config: dict) -> dict:
    return {key: config.get(key, "<missing>") for key in UNSET}


async def test_a_deployment_with_no_row_has_no_teams_app_and_the_project_s_name(
    db_with_migrations: DatabasePool, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TEAMS_APP_ID", "0f0e0d0c-0000-1111-2222-333344445555")
    assert _teams(await IntegrationConfigRepository(db_with_migrations).get()) == UNSET, (
        "no environment variable sets a Teams field"
    )


async def test_the_teams_fields_are_stored_and_read_back(db_with_migrations: DatabasePool) -> None:
    repo = IntegrationConfigRepository(db_with_migrations)
    await repo.update(telegram_chat_id="123")
    assert _teams(await repo.get()) == UNSET, "a row saved for another field reads the Teams defaults"
    values = {
        "teams_app_id": "0f0e0d0c-0000-1111-2222-333344445555",
        "teams_tenant_id": "11111111-2222-3333-4444-555555555555",
        "teams_catalog_app_id": "66666666-7777-8888-9999-000000000000",
        "bot_public_base_url": "https://bot.example.com",
        "teams_bot_name": "Helper",
        "teams_bot_short_description": "Asks you things.",
    }
    assert _teams(await repo.update(**values)) == values
    cleared = await repo.update(teams_bot_name="", teams_app_id="")
    assert (cleared["teams_bot_name"], cleared["teams_app_id"]) == ("embry0", ""), (
        "an emptied name is the default again, and an emptied id is unset"
    )
