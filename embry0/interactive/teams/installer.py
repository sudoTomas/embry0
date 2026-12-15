"""Installing embry0's Teams app for a person, through Microsoft Graph (spec 2026-12-10, section 7.4, D9).

A bot can message a person only once its app is installed for them. embry0
installs it itself, with the one application permission
``TeamsAppInstallation.ReadWriteSelfForUser.All``, which lets an app
install, check and upgrade only itself:

1. **Check.** ``GET /users/{upn}/teamwork/installedApps?$expand=teamsApp``.
   Under that permission it lists only embry0's own installation, and only
   when the manifest's ``webApplicationInfo.id`` is the app id; the entry
   whose ``teamsApp.id`` is the catalog id is embry0's.
2. **Install.** ``POST`` to the same URL with ``teamsApp@odata.bind`` naming
   the catalog app the operator recorded (``teams_catalog_app_id``). Teams
   then sends the install event, which stores the conversation
   (:mod:`embry0.interactive.conversations`).
3. **Upgrade**, after the operator uploads a newer package:
   ``POST …/installedApps/{installationId}/upgrade``.

Nothing calls it yet. Installs for people come with identity mapping
(question cards step 3), which links the conversation an install event
stores to the person it was asked for, asks at most once a day for each
person, and never again for one who removed the app.

Graph's errors: 401 drops the token, and it, 429 and 5xx are
:class:`~embry0.interactive.channel.RetryLater`; 404 (no such user), 403
(consent missing, or policy blocks the app for them) and 400 (a catalog id
Graph does not know) are :class:`InstallRefused`, with that reason. A
conflict on install means it is installed already.
"""

from __future__ import annotations

import re
import time
from collections.abc import Awaitable, Callable, Mapping
from typing import Any, Final, Literal
from urllib.parse import quote

import httpx
import structlog

from embry0.interactive.channel import RetryLater
from embry0.interactive.teams.connector import CALL_TIMEOUT_SECONDS, GRAPH_SCOPE, TokenProvider, retry_after_seconds

logger = structlog.get_logger(__name__)

GRAPH: Final = "https://graph.microsoft.com/v1.0"
#: A person as Graph takes them in a path: a sign-in name (a guest's carries ``#EXT#``) or an Entra object id.
_USER: Final = re.compile(r"[A-Za-z0-9._%+'#-]{1,256}@[A-Za-z0-9.-]{1,253}|[0-9a-fA-F-]{36}")
_GUID: Final = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


class InstallRefused(Exception):
    """Graph refused for good: ``reason`` is ``user_not_found``, ``forbidden``, ``bad_request`` or
    ``not_configured``."""

    def __init__(self, reason: str, detail: str = "") -> None:
        super().__init__(f"{reason}: {detail}" if detail else reason)
        self.reason = reason


def _user_path(user: str) -> str:
    if not _USER.fullmatch(user):
        raise InstallRefused("bad_request", "not a sign-in name or an object id")
    return quote(user, safe="@")


class GraphInstaller:
    """The three Graph calls of the app's own installation for one person."""

    def __init__(
        self,
        http: httpx.AsyncClient,
        tokens: TokenProvider,
        *,
        catalog_app_id: Callable[[], Awaitable[str]],
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._http = http
        self._tokens = tokens
        self._catalog_app_id = catalog_app_id
        self._clock = clock

    async def installation_id(self, user: str) -> str | None:
        """The id of embry0's installation for ``user``; None when it is not installed for them."""
        catalog = await self._catalog()
        body = await self._call("GET", f"/users/{_user_path(user)}/teamwork/installedApps?$expand=teamsApp", None)
        for entry in body.get("value") or ():
            app = entry.get("teamsApp") if isinstance(entry, Mapping) else None
            if isinstance(app, Mapping) and str(app.get("id") or "").lower() == catalog:
                return str(entry.get("id") or "") or None
        return None

    async def install(self, user: str) -> Literal["installed", "requested"]:
        """Install embry0's app for ``user`` unless it is: ``installed`` when it was, ``requested`` when it was asked
        for now (the install event follows)."""
        catalog = await self._catalog()
        if await self.installation_id(user) is not None:
            return "installed"
        bind = {"teamsApp@odata.bind": f"{GRAPH}/appCatalogs/teamsApps/{catalog}"}
        try:
            await self._call("POST", f"/users/{_user_path(user)}/teamwork/installedApps", bind)
        except _Conflict:
            return "installed"
        return "requested"

    async def upgrade(self, user: str, installation_id: str) -> None:
        """Upgrade ``user``'s installation to the catalog's current version of the app."""
        if not re.fullmatch(r"[A-Za-z0-9=_-]{1,512}", installation_id):
            raise InstallRefused("bad_request", "not an installation id")
        await self._call("POST", f"/users/{_user_path(user)}/teamwork/installedApps/{installation_id}/upgrade", None)

    async def _catalog(self) -> str:
        catalog = (await self._catalog_app_id()).strip().lower()
        if not _GUID.fullmatch(catalog):
            raise InstallRefused("not_configured", "the Teams catalog app id is not configured")
        return catalog

    async def _call(self, method: str, path: str, body: Mapping[str, Any] | None) -> Mapping[str, Any]:
        token = await self._tokens.token(GRAPH_SCOPE)
        try:
            response = await self._http.request(
                method,
                GRAPH + path,
                json=body,
                headers={"Authorization": f"Bearer {token}"},
                timeout=CALL_TIMEOUT_SECONDS,
            )
        except (httpx.HTTPError, httpx.InvalidURL, UnicodeError) as exc:
            raise RetryLater(f"the Graph call could not be made ({type(exc).__name__})") from None
        status = response.status_code
        if 200 <= status < 300:
            try:
                parsed = response.json() if response.content else {}
            except ValueError:
                parsed = {}
            return parsed if isinstance(parsed, Mapping) else {}
        if status == 401:
            self._tokens.forget(GRAPH_SCOPE)
            raise RetryLater("Graph rejected the bot's token")
        if status == 429 or status >= 500:
            after = retry_after_seconds(response.headers.get("Retry-After"), now=self._clock())
            raise RetryLater(f"Graph answered HTTP {status}", retry_after=after)
        if status == 409:
            raise _Conflict()
        reason = {404: "user_not_found", 403: "forbidden"}.get(status, "bad_request")
        raise InstallRefused(reason, f"Graph answered HTTP {status}")


class _Conflict(Exception):
    """Graph's 409: the app is installed for the person already."""
