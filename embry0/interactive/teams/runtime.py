"""The Teams pieces as one deployment runs them (spec 2026-12-10, section 7).

:func:`build_teams` puts the verifier, the Connector client, the channel and
the installer together over one HTTP client. Each reads the integration
configuration and the bot's credential when it needs them, so a change to
either needs no restart. The orchestrator builds one at startup
(``app.state.teams``); :func:`open_from_environment` builds one the same way
for an operator's script inside the orchestrator's container, as the smoke
test in ``docs/teams.md`` does.

Nothing here sends a card by itself: the card sender is given the channel in
step 3, with card actions.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

import httpx

from embry0.interactive.teams.channel import TeamsChannel
from embry0.interactive.teams.connector import ConnectorClient, TokenProvider
from embry0.interactive.teams.credential import BotCredential, resolve_bot_credential
from embry0.interactive.teams.installer import GraphInstaller
from embry0.interactive.teams.verifier import BotFrameworkVerifier, http_fetch

#: How long a call to Microsoft may take, at most, before the client gives up on it.
HTTP_TIMEOUT_SECONDS = 30.0
#: How long the integration configuration read is kept: each request reads the app id and the tenant, and a change
#: takes effect within this long.
SETTINGS_SECONDS = 5.0


class CachedSettings:
    """The integration configuration, read at most once every :data:`SETTINGS_SECONDS`, however many requests ask."""

    def __init__(self, integration: Any, *, clock: Callable[[], float] | None = None) -> None:
        self._integration = integration
        self._clock = clock or time.monotonic
        self._value: Mapping[str, Any] | None = None
        self._read_at = 0.0
        self._lock = asyncio.Lock()

    async def get(self, key: str) -> str:
        if self._value is None or self._clock() - self._read_at >= SETTINGS_SECONDS:
            async with self._lock:
                if self._value is None or self._clock() - self._read_at >= SETTINGS_SECONDS:
                    self._value = dict(await self._integration.get())
                    self._read_at = self._clock()
        return str(self._value.get(key) or "")


@dataclass
class TeamsRuntime:
    http: httpx.AsyncClient
    verifier: BotFrameworkVerifier
    tokens: TokenProvider
    connector: ConnectorClient
    channel: TeamsChannel
    graph: GraphInstaller

    async def aclose(self) -> None:
        await self.http.aclose()


def build_teams(
    *, integration: Any, credentials: Any, secrets: Any, http: httpx.AsyncClient | None = None
) -> TeamsRuntime:
    """The Teams pieces over ``http`` (a new client when None), reading the integration configuration, the
    credential registry and its secrets provider."""
    http = http or httpx.AsyncClient(timeout=HTTP_TIMEOUT_SECONDS, follow_redirects=False)

    settings = CachedSettings(integration)

    async def setting(key: str) -> str:
        return await settings.get(key)

    async def app_id() -> str:
        return await setting("teams_app_id")

    async def tenant_id() -> str:
        return await setting("teams_tenant_id")

    async def catalog_app_id() -> str:
        return await setting("teams_catalog_app_id")

    async def credential() -> BotCredential:
        return await resolve_bot_credential(integration=integration, credentials=credentials, secrets=secrets)

    tokens = TokenProvider(http, credential)
    connector = ConnectorClient(http, tokens)
    return TeamsRuntime(
        http=http,
        verifier=BotFrameworkVerifier(fetch=http_fetch(http), app_id=app_id, tenant_id=tenant_id),
        tokens=tokens,
        connector=connector,
        channel=TeamsChannel(connector),
        graph=GraphInstaller(http, tokens, catalog_app_id=catalog_app_id),
    )


@dataclass
class OpenedTeams:
    """A runtime with the database it reads, for a script: close it when done."""

    teams: TeamsRuntime
    db: Any
    conversations: Any
    integration: Any

    async def aclose(self) -> None:
        await self.teams.aclose()
        await self.db.close()


async def open_from_environment() -> OpenedTeams:
    """The runtime as the orchestrator builds it, from the orchestrator's environment: run inside its container."""
    from embry0.config import Embry0Config
    from embry0.storage.database import DatabasePool
    from embry0.storage.encryption import FernetSecretsProvider
    from embry0.storage.repositories.chat_conversations import ChatConversationsRepository
    from embry0.storage.repositories.credentials import CredentialsRepository
    from embry0.storage.repositories.integration_config import IntegrationConfigRepository

    config = Embry0Config()
    db = DatabasePool(config.database_url, min_size=1, max_size=2)
    await db.connect()
    integration = IntegrationConfigRepository(db)
    conversations = ChatConversationsRepository(db)
    secrets = FernetSecretsProvider(
        secret_key=config.environment_secret_key, old_secret_keys=config.environment_secret_keys_old_list
    )
    teams = build_teams(integration=integration, credentials=CredentialsRepository(db), secrets=secrets)
    return OpenedTeams(teams=teams, db=db, conversations=conversations, integration=integration)
