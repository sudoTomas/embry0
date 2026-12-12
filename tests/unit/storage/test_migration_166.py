"""Migration 166: the Teams integration configuration, and the ``bot_app`` and ``signing_key`` credential kinds
(question cards, spec 2026-12-10, section 6).

embry0 is its own Teams bot. The ids the operator's Entra app and Teams app
catalog gave it, and the bot's own hostname, are integration configuration;
the app's secret or certificate, and the key card image URLs are signed
with, are credentials in the registry. Neither new provider is an LLM
provider's name, and every credential the table held before keeps. The number
is ``VERSION`` alone: renumbering the migration changes that line and this
file's name.
"""

from __future__ import annotations

import asyncpg
import pytest

from embry0.storage.database import DatabasePool
from embry0.storage.migrations.runner import MIGRATIONS, run_migrations

#: This migration's number.
VERSION = 166

pytestmark = [pytest.mark.requires_postgres]

TEAMS_COLUMNS = (
    "teams_app_id",
    "teams_tenant_id",
    "teams_catalog_app_id",
    "bot_public_base_url",
    "teams_bot_name",
    "teams_bot_short_description",
)
#: Every (kind, provider) the table took before, an LLM provider's by the catalogue's rule.
BEFORE = [
    ("forge_token", "github"),
    ("forge_token", "gitlab"),
    ("ssh_key", "ssh"),
    ("tailnet_api_key", "tailscale"),
    ("llm_oauth", "anthropic"),
    ("llm_api_key", "openrouter"),
    ("llm_api_key", "custom"),
]


def test_the_teams_configuration_migration_is_listed_once() -> None:
    """The last-entry assertion is tests/unit/storage/test_migration_168.py's."""
    assert [v for v, _, _ in MIGRATIONS].count(VERSION) == 1, f"migration {VERSION} must be listed once"


async def _before(db: DatabasePool) -> None:
    """The tables as they stood before this migration."""
    await db.execute("DELETE FROM embry0_migrations WHERE version = $1", VERSION)
    for column in TEAMS_COLUMNS:
        await db.execute(f"ALTER TABLE integration_config DROP COLUMN IF EXISTS {column}")
    await db.execute("ALTER TABLE credentials DROP CONSTRAINT IF EXISTS credentials_kind_check")
    await db.execute(
        "ALTER TABLE credentials ADD CONSTRAINT credentials_kind_check "
        "CHECK (kind IN ('forge_token', 'llm_oauth', 'llm_api_key', 'ssh_key', 'tailnet_api_key'))"
    )
    await db.execute("ALTER TABLE credentials DROP CONSTRAINT IF EXISTS credentials_provider_check")
    await db.execute(
        "ALTER TABLE credentials ADD CONSTRAINT credentials_provider_check CHECK (CASE WHEN kind IN ('llm_oauth', "
        "'llm_api_key') THEN provider ~ '^[a-z][a-z0-9_-]{0,39}$' AND provider NOT IN ('github', 'gitlab', 'ssh', "
        "'tailscale') ELSE provider IN ('github', 'gitlab', 'ssh', 'tailscale') END)"
    )


async def _stored(db: DatabasePool, kind: str, provider: str) -> bool:
    try:
        await db.execute(
            "INSERT INTO credentials (id, kind, provider, host, label, secret_ciphertext, masked_preview, created_by) "
            "VALUES ($1, $2, $3, '', $1, 'x', '****', 'test')",
            f"c-{kind}-{provider}"[:60],
            kind,
            provider,
        )
    except asyncpg.CheckViolationError:
        return False
    return True


async def test_an_upgrade_stores_the_bot_s_credentials_and_keeps_every_other(db_with_migrations: DatabasePool) -> None:
    db = db_with_migrations
    await _before(db)
    for kind, provider in BEFORE:
        assert await _stored(db, kind, provider), f"({kind}, {provider}) is stored before the upgrade"
    await run_migrations(db)
    assert await _stored(db, "bot_app", "teams"), "the Teams app's secret or certificate is a credential"
    assert await _stored(db, "signing_key", "card_images"), "the card images' signing key is a credential"
    assert await db.fetchval("SELECT count(*) FROM credentials") == len(BEFORE) + 2, "every credential before keeps"
    for provider in ("teams", "card_images"):
        assert not await _stored(db, "llm_api_key", provider), f"{provider} is no LLM provider's name"


async def test_the_repository_and_the_table_agree_on_the_new_kinds(db_with_migrations: DatabasePool) -> None:
    from embry0.storage.repositories import credentials

    for kind, provider in [("bot_app", "teams"), ("signing_key", "card_images"), ("llm_api_key", "teams")]:
        assert credentials.known_provider(kind, provider) == await _stored(db_with_migrations, kind, provider), (
            f"the repository and credentials_provider_check disagree on ({kind}, {provider})"
        )
    assert {"bot_app", "signing_key"} <= set(credentials.KINDS), "the registry knows the two question cards kinds"
    repo = credentials.CredentialsRepository(db_with_migrations)
    made = await repo.create(
        kind="bot_app",
        provider="teams",
        host="login.microsoftonline.com",
        label="bot",
        secret_ciphertext="x",
        masked_preview="****",
        created_by="test",
    )
    assert made["kind"] == "bot_app", "the registry stores a bot_app credential"


async def test_the_teams_configuration_starts_empty_and_refuses_what_it_cannot_be(
    db_with_migrations: DatabasePool,
) -> None:
    db = db_with_migrations
    await _before(db)
    await db.execute("INSERT INTO integration_config (id) VALUES ('default') ON CONFLICT (id) DO NOTHING")
    await run_migrations(db)
    found = {
        r["column_name"]
        for r in await db.fetch(
            "SELECT column_name FROM information_schema.columns WHERE table_name = 'integration_config'"
        )
    }
    assert set(TEAMS_COLUMNS) <= found, f"migration {VERSION} adds {sorted(set(TEAMS_COLUMNS) - found)}"
    row = await db.fetchrow(f"SELECT {', '.join(TEAMS_COLUMNS)} FROM integration_config WHERE id = 'default'")
    assert dict(row) == dict.fromkeys(TEAMS_COLUMNS, ""), "an upgraded deployment has no Teams set up"
    good = {
        "teams_app_id": "0f0e0d0c-0000-1111-2222-333344445555",
        "bot_public_base_url": "https://bot.example.com:8443",
        "teams_bot_name": "x" * 30,
        "teams_bot_short_description": "y" * 80,
    }
    for column, value in good.items():
        await db.execute(f"UPDATE integration_config SET {column} = $1 WHERE id = 'default'", value)
    bad = {
        "teams_tenant_id": "not-a-guid",
        "teams_catalog_app_id": "0F0E0D0C-0000-1111-2222-333344445555",
        "bot_public_base_url": "https://bot.example.com/api",
        "teams_bot_name": "x" * 31,
        "teams_bot_short_description": "y" * 81,
    }
    for column, value in bad.items():
        with pytest.raises(asyncpg.CheckViolationError):
            await db.execute(f"UPDATE integration_config SET {column} = $1 WHERE id = 'default'", value)
