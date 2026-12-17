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
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Any

import httpx
import structlog

from embry0.interactive.channel import Address, PlatformIdentity
from embry0.interactive.identity import IdentityMapper
from embry0.interactive.teams.channel import TeamsChannel
from embry0.interactive.teams.connector import ConnectorClient, TokenProvider
from embry0.interactive.teams.credential import BotCredential, resolve_bot_credential
from embry0.interactive.teams.installer import GraphInstaller, PersonInstaller
from embry0.interactive.teams.verifier import BotFrameworkVerifier, http_fetch

logger = structlog.get_logger(__name__)

#: How long a call to Microsoft may take, at most, before the client gives up on it.
HTTP_TIMEOUT_SECONDS = 30.0
#: How long the integration configuration read is kept: each request reads the app id and the tenant, and a change
#: takes effect within this long. A read that failed is not tried again within it either.
SETTINGS_SECONDS = 5.0
#: How long the last configuration read serves while reading it again fails: past it, requests are refused (503).
SETTINGS_STALE_SECONDS = 300.0
#: How long one read of the configuration may take before it counts as failed: a store that hangs (a pool with no
#: free connection, a database that does not answer) holds no request up for longer.
SETTINGS_READ_SECONDS = 2.0
#: How long a read given up on holds back the next one while it is still finishing. Its connection may never answer
#: (a half-open connection, which nothing in the pool times out), so past this another read is tried: at most one
#: connection is held this way in each such span.
SETTINGS_ABANDONED_SECONDS = 300.0


class SettingsUnavailable(Exception):
    """The integration configuration could not be read, and no read recent enough is held."""


class CachedSettings:
    """The integration configuration, read at most once every :data:`SETTINGS_SECONDS`, however many requests ask.

    One read runs at a time, given at most :data:`SETTINGS_READ_SECONDS`. The request that starts it waits for it;
    a request that arrives while it runs uses the last good read when one serves, as the verifier's key cache does,
    and waits for it only when none does. When a read fails or times out (the database is down or hangs), the last
    good read keeps serving for up to :data:`SETTINGS_STALE_SECONDS`, and the store is not asked again within
    :data:`SETTINGS_SECONDS`. With no good read that recent, :class:`SettingsUnavailable` is raised, without a read
    per request.

    A read that times out is cancelled and left to finish on its own: no request waits for it. A database
    connection's cancellation can itself wait for the server to answer (asyncpg returns a connection to its pool
    only once the server acknowledges the cancel), so no new read starts until that one has finished, or for
    :data:`SETTINGS_ABANDONED_SECONDS` after it was given up on: a connection that never answers then holds back the
    configuration that long, not for good, and at most one connection is held this way in each such span.
    """

    def __init__(self, integration: Any, *, clock: Callable[[], float] | None = None) -> None:
        self._integration = integration
        self._clock = clock or time.monotonic
        self._value: Mapping[str, Any] | None = None
        self._read_at = 0.0
        self._failed_at: float | None = None
        self._lock = asyncio.Lock()
        #: A read given up on (it timed out, or its request was cancelled), which may still be finishing, and when.
        self._abandoned: asyncio.Future[Mapping[str, Any]] | None = None
        self._abandoned_at = 0.0

    def _due(self) -> bool:
        now = self._clock()
        if (
            self._abandoned is not None
            and not self._abandoned.done()
            and now - self._abandoned_at < SETTINGS_ABANDONED_SECONDS
        ):
            return False
        if self._failed_at is not None and now - self._failed_at < SETTINGS_SECONDS:
            return False
        return self._value is None or now - self._read_at >= SETTINGS_SECONDS

    def _serves(self) -> bool:
        """Whether the last good read may still serve: it exists and is at most :data:`SETTINGS_STALE_SECONDS`
        old."""
        return self._value is not None and self._clock() - self._read_at < SETTINGS_STALE_SECONDS

    async def get(self, key: str) -> str:
        if self._due() and not (self._lock.locked() and self._serves()):
            async with self._lock:
                if self._due():
                    await self._read()
        value = self._value
        if value is None or not self._serves():
            raise SettingsUnavailable("the integration configuration could not be read")
        return str(value.get(key) or "")

    async def _read(self) -> None:
        reading = asyncio.ensure_future(self._integration.get())
        reading.add_done_callback(_settle)
        try:
            await asyncio.wait({reading}, timeout=SETTINGS_READ_SECONDS)
        except asyncio.CancelledError:
            # The request was cancelled: the read is too, and counts as failed, so the next request does not start
            # another at once.
            self._abandon(reading)
            self._failed("CancelledError")
            raise
        if not reading.done():
            self._abandon(reading)
            self._failed("TimeoutError")
            return
        try:
            value = dict(reading.result())
        except (Exception, asyncio.CancelledError) as exc:  # noqa: BLE001 - any failure of the store
            self._failed(type(exc).__name__)
        else:
            self._value, self._read_at, self._failed_at = value, self._clock(), None

    def _abandon(self, reading: asyncio.Future[Mapping[str, Any]]) -> None:
        """Cancel ``reading`` without waiting for it, as its cancellation may wait on the server; no read starts
        until it has finished, or for :data:`SETTINGS_ABANDONED_SECONDS`."""
        reading.cancel()
        self._abandoned, self._abandoned_at = reading, self._clock()

    def _failed(self, error: str) -> None:
        self._failed_at = self._clock()
        logger.warning("teams_configuration_unreadable", error=error, serving_last=self._serves())


def _settle(reading: asyncio.Future[Any]) -> None:
    """Take a finished read's outcome, so one given up on does not leave an exception nobody retrieved."""
    if not reading.cancelled():
        reading.exception()


@dataclass
class TeamsRuntime:
    http: httpx.AsyncClient
    verifier: BotFrameworkVerifier
    tokens: TokenProvider
    connector: ConnectorClient
    channel: TeamsChannel
    graph: GraphInstaller
    #: Who a Teams account is (identity mapping, spec section 9).
    identity: IdentityMapper
    #: Sees that a person can be messaged: links an installed account, else installs the app for them.
    installer: PersonInstaller

    async def aclose(self) -> None:
        await self.http.aclose()


def build_teams(
    *,
    integration: Any,
    credentials: Any,
    secrets: Any,
    people: Any,
    conversations: Any,
    http: httpx.AsyncClient | None = None,
) -> TeamsRuntime:
    """The Teams pieces over ``http`` (a new client when None), reading the integration configuration, the
    credential registry and its secrets provider, the people and the chat conversations."""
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

    async def member(address: Address, actor: PlatformIdentity) -> Mapping[str, Any]:
        return await connector.member(address.service_url, address.conversation_id, actor.user_id)

    graph = GraphInstaller(http, tokens, catalog_app_id=catalog_app_id)
    return TeamsRuntime(
        http=http,
        verifier=BotFrameworkVerifier(fetch=http_fetch(http), app_id=app_id, tenant_id=tenant_id),
        tokens=tokens,
        connector=connector,
        channel=TeamsChannel(connector),
        graph=graph,
        identity=IdentityMapper(
            people=people,
            lookup=member,
            tenant=tenant_id,
            app_id=app_id,
            declined=_declines(conversations),
        ),
        installer=PersonInstaller(graph, conversations, people),
    )


def _declines(conversations: Any) -> Callable[[str, str], Awaitable[bool]] | None:
    """Whether an admin took a Teams account from a person, read from ``conversations``; None without them."""
    if conversations is None:
        return None

    async def declined(person_id: str, entra_object_id: str) -> bool:
        return bool(await conversations.declined(person_id, entra_object_id, channel="teams"))

    return declined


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
    from embry0.storage.repositories.people import PeopleRepository

    config = Embry0Config()
    db = DatabasePool(config.database_url, min_size=1, max_size=2)
    await db.connect()
    integration = IntegrationConfigRepository(db)
    conversations = ChatConversationsRepository(db)
    secrets = FernetSecretsProvider(
        secret_key=config.environment_secret_key, old_secret_keys=config.environment_secret_keys_old_list
    )
    teams = build_teams(
        integration=integration,
        credentials=CredentialsRepository(db),
        secrets=secrets,
        people=PeopleRepository(db),
        conversations=conversations,
    )
    return OpenedTeams(teams=teams, db=db, conversations=conversations, integration=integration)
