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

:class:`PersonInstaller` sees that a person can be messaged: it links an
account already installed for them, else asks Graph at most once a day,
never again for one who removed the app, and leaves the ``installing`` row
the install event fills in.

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
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Final, Literal
from urllib.parse import quote

import httpx
import structlog

from embry0.interactive.channel import RetryLater
from embry0.interactive.identity import SYSTEM_ACTOR, VIA_INSTALL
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


def install_link(catalog_app_id: str) -> str | None:
    """The app's deep link in the Teams catalog, which a person opens to install it themselves (7.4); None until the
    catalog id is set, or when it is not one."""
    catalog = catalog_app_id.strip().lower()
    return f"https://teams.microsoft.com/l/app/{catalog}" if _GUID.fullmatch(catalog) else None


#: How often embry0 asks for its app to be installed for one person, at most.
INSTALL_EVERY: Final = timedelta(days=1)
#: How soon it asks again when Graph could not be reached.
RETRY_EVERY: Final = timedelta(minutes=15)
#: How long after asking a person counts as not reachable in Teams, when no install event came.
UNREACHABLE_AFTER: Final = timedelta(hours=1)


@dataclass(frozen=True)
class InstallOutcome:
    """What :meth:`PersonInstaller.ensure` found or did. ``status``:

    - ``active``: the person has an active personal conversation, perhaps just linked to them;
    - ``gone``: they removed the app, or the bot was removed from their chat: embry0 does not install it again;
    - ``waiting``: it was asked for lately; the install event is awaited (``reason`` ``unavailable`` when Graph
      could not be reached, which is asked again sooner);
    - ``requested``: asked for now;
    - ``refused``: it cannot be asked for (``reason``, also kept on the person's waiting row): Graph refused, the
      app is installed but its install event never came (``installed_without_event``), or the person has no
      address to install by (``no_address``); or, with no row, an admin took an account their email led to from
      them and they have no ``teams`` identity to install by instead (``account_declined``).
    """

    status: Literal["active", "gone", "waiting", "requested", "refused"]
    reason: str = ""


class PersonInstaller:
    """Sees that a person can be messaged in Teams: links an account already installed for them, else installs the
    app for them through Graph, at most once a day, and never again for one who removed it.

    The install is asked for by their ``teams`` identity's object id when they have one, else by their email. The
    install event then fills in the ``installing`` row this leaves (:func:`embry0.interactive.conversations.
    record_event`), so the person has one conversation, not two. Why an install has not arrived is kept on that
    row, for the People page.
    """

    def __init__(
        self,
        graph: GraphInstaller,
        conversations: Any,
        people: Any,
        *,
        channel: str = "teams",
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._graph = graph
        self._conversations = conversations
        self._people = people
        self._channel = channel
        self._now = now

    async def ensure(self, person_id: str) -> InstallOutcome:
        person = await self._people.get(person_id)
        if person is None or person.disabled:
            return InstallOutcome("refused", "no_such_person")
        current = await self._conversations.personal(person_id, channel=self._channel)
        object_ids, email = account_of(person)
        if current is not None and current["state"] == "active":
            account = str(current.get("entra_object_id") or "").lower()
            if account and account in {i.lower() for i in object_ids}:
                return InstallOutcome("active")
            # A chat of theirs whose account they no longer hold is not theirs: it is unlinked (checked again under
            # their lock), and they are reached as anyone with no chat is.
            await self._conversations.release_unheld(
                person_id, channel=self._channel, now=self._now(), actor=SYSTEM_ACTOR
            )
            current = await self._conversations.personal(person_id, channel=self._channel)
            if current is not None and current["state"] == "active":
                return InstallOutcome("active")
        found = await self._conversations.unlinked_matching(
            channel=self._channel, entra_object_ids=object_ids, email=email, person_id=person.id
        )
        if found is not None:
            if await link_account(
                self._conversations,
                self._people,
                person,
                found,
                now=self._now(),
                actor=SYSTEM_ACTOR,
                via=VIA_INSTALL,
            ):
                return InstallOutcome("active")
            # Not linked: the person may have changed since they were read (an admin took the account's identity from
            # them, or disabled them), so what to install by is read again rather than taken from before.
            person = await self._people.get(person_id)
            if person is None or person.disabled:
                return InstallOutcome("refused", "no_such_person")
            object_ids, email = account_of(person)
        if current is not None and current["state"] in ("removed", "uninstalled_by_user"):
            return InstallOutcome("gone")
        if not object_ids and await self._conversations.has_declines(person_id, channel=self._channel):
            # An admin took an account their email led to from them: installing by that email could reach the same
            # account again. Giving them their own teams identity installs by that instead.
            logger.info("teams_install_not_by_email", person_id=person_id)
            return InstallOutcome("refused", "account_declined")
        now = self._now()
        claimed = await self._conversations.claim_install(
            person_id, channel=self._channel, now=now, every=INSTALL_EVERY, retry_every=RETRY_EVERY
        )
        if claimed is None:
            return InstallOutcome("waiting")
        target = object_ids[0] if object_ids else (person.email or "")
        problem = ""
        try:
            if not target:
                problem = "no_address"
            elif await self._graph.install(target) == "installed":
                # Installed, yet no conversation of theirs is stored: its install event never reached embry0, or the
                # app's webApplicationInfo id is wrong (7.4). Removing and adding the app sends the event again.
                problem = "installed_without_event"
        except InstallRefused as refused:
            problem = refused.reason
        except RetryLater as later:
            logger.warning("teams_install_deferred", person_id=person_id, reason=later.reason)
            await self._conversations.note_install_problem(str(claimed["id"]), "unavailable", now=now)
            return InstallOutcome("waiting", "unavailable")
        if problem:
            logger.warning("teams_install_refused", person_id=person_id, reason=problem)
            await self._conversations.note_install_problem(str(claimed["id"]), problem, now=now)
            return InstallOutcome("refused", problem)
        logger.info("teams_install_requested", person_id=person_id)
        return InstallOutcome("requested")


def account_of(person: Any) -> tuple[list[str], str]:
    """How an unlinked account is found for ``person``: by their ``teams`` identities' object ids, and by their email
    only while they have no ``teams`` identity (an account whose email is theirs is then the one they would hold),
    and only an ASCII one, as an account's is (no case folding of the database can then make one of the other)."""
    object_ids = [i.value for i in person.identities if i.kind == "teams"]
    email = person.email or ""
    return object_ids, "" if object_ids or not email.isascii() else email


async def link_account(
    conversations: Any,
    people: Any,
    person: Any,
    found: Mapping[str, Any],
    *,
    now: datetime,
    actor: str,
    via: str,
) -> bool:
    """Link the unlinked account ``found`` (a personal conversation row) to ``person``, audited with ``actor`` and
    ``via``. Found by their ``teams`` identity, it is linked while they hold it; found by their email, they are given
    its identity in the same transaction as the link (:meth:`ChatConversationsRepository.attach`), so neither is
    written without the other. False when it is not linked: the account is another person's identity, the person
    changed meanwhile, or they already have an active conversation of their own."""
    object_id = str(found.get("entra_object_id") or "")
    if not object_id:
        return False
    holder = await people.by_identity("teams", object_id)
    if holder is not None and holder.id != person.id:
        logger.warning("teams_account_held_by_another", person_id=person.id)
        return False
    linked = await conversations.attach(
        str(found["id"]), person.id, now=now, actor=actor, via=via, held=holder is not None
    )
    return linked is not None
