"""Who a chat account is: identity mapping (spec 2026-12-10, section 9).

A Teams account is named by its Entra object id (``PlatformIdentity.value``).
embry0 keeps it as the person's ``teams`` identity. An install event says
which account and which conversation; a captured token lets anyone send one
of their own making (section 15), so nothing it says is taken as given:

1. the Connector's member lookup reads the platform's own record of the
   sender in that conversation (no Graph permission is needed for it). It
   fails unless the sender is a member of the conversation;
2. the record must be the sender's: its object id is the one the event
   names (case aside), and its tenant is the configured one. Otherwise, or
   when the lookup fails, the install is not checked, and links no one;
3. an install whose conversation id is not the account's personal chat with
   the bot, by one of the shapes Microsoft documents for it (``a:...``, or
   ``19:<object id>_<app id>@unq.gbl.spaces``), maps to no one and links
   nothing, whatever the event's ``conversationType`` says;
   a checked account a person holds as an enabled person's ``teams``
   identity maps to them;
4. a checked account no one holds is linked by its email, audited as
   ``person.identity.added`` with ``via="teams-install"``, only when its
   email is ASCII, it is a member of the directory (not a guest, whose email
   is only the address it was invited with; an account whose role is not
   given counts as one), exactly one enabled person has that email, it is
   ASCII on their side too, that person has no ``teams`` identity yet, and
   no admin took this account from them. The people repository checks the
   person's side again, under their lock, as it writes the identity
   (``add_identity_by_email``), so no change an admin makes meanwhile is
   undone by it;
5. otherwise nobody is linked: the account's conversation keeps the email,
   name and role it was given, and is listed on the People page for an
   admin to link.

embry0 never makes a person by itself (people spec, D6).
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Any, Final

import structlog

from embry0.interactive.channel import Address, ChannelError, PlatformIdentity

logger = structlog.get_logger(__name__)

#: How embry0 linked an identity itself: the account's email was a person's.
VIA_INSTALL: Final = "teams-install"
#: How an admin's write linked an account: the person was given the account's email or ``teams`` identity.
VIA_ADMIN: Final = "teams-link"
#: The actor of an identity embry0 linked itself.
SYSTEM_ACTOR: Final = "system"
#: A directory member's role, the one whose email links an account by itself.
MEMBER: Final = "user"
#: A guest's role.
GUEST: Final = "guest"
#: How long a directory email may be.
MAX_EMAIL: Final = 320

#: The account a member lookup describes: the Connector's ``TeamsChannelAccount``.
Lookup = Callable[[Address, PlatformIdentity], Awaitable[Mapping[str, Any]]]


@dataclass(frozen=True)
class Identified:
    """Who an account is. ``checked``: the platform's record confirmed the account the event named, and the ids,
    email, name and role are that record's; else nothing but ``person_id = None`` may be used. ``personal``: the
    event's conversation is that account's personal chat with the bot by its id; when it is not, the account maps to
    no one and only its email, name and role may be kept, for an admin to see. ``person_id``: the person it maps to,
    None when it maps to nobody (yet)."""

    person_id: str | None
    email: str = ""
    name: str = ""
    checked: bool = False
    object_id: str = ""
    user_id: str = ""
    role: str = ""
    personal: bool = True


def email_of(account: Mapping[str, Any]) -> str:
    """The account's email, else its sign-in name: the address a person's email is compared with. ASCII only, so
    that no case folding of the database can make another address of it (the Kelvin sign lowers to ``k``)."""
    for key in ("email", "userPrincipalName"):
        value = account.get(key)
        if isinstance(value, str):
            text = value.strip()
            if "@" in text and len(text) <= MAX_EMAIL and text.isascii() and text.isprintable():
                return text
    return ""


def role_of(account: Mapping[str, Any]) -> str:
    """The account's role in the directory: ``user`` (a member) only when Teams names it so (``userRole``); anything
    else, a role not given included, counts as a guest's, whose email links nothing by itself."""
    return MEMBER if account.get("userRole") == MEMBER else GUEST


class IdentityMapper:
    """Maps a platform account to a person, checked against the platform's record, linking it the first time when
    its email is one person's."""

    def __init__(
        self,
        *,
        people: Any,
        lookup: Lookup,
        tenant: Callable[[], Awaitable[str]] | None = None,
        app_id: Callable[[], Awaitable[str]] | None = None,
        kind: str = "teams",
    ) -> None:
        self._people = people
        self._lookup = lookup
        self._tenant = tenant
        self._app_id = app_id
        self._kind = kind

    async def identify(self, actor: PlatformIdentity | None, address: Address) -> Identified:
        """Who ``actor``, met in ``address``, is."""
        if actor is None or not actor.value or not actor.user_id:
            return Identified(None)
        account = await self._record(actor, address)
        if account is None:
            return Identified(None)
        checked = Identified(
            None,
            email_of(account),
            str(account.get("name") or "")[:200],
            checked=True,
            object_id=actor.value,
            user_id=actor.user_id,
            role=role_of(account),
        )
        from embry0.storage.repositories.chat_conversations import is_personal_chat_id

        app_id = (await self._app_id()) if self._app_id is not None else ""
        if not is_personal_chat_id(address.conversation_id, object_id=actor.value, app_id=app_id):
            # Not this account's personal chat with the bot by its id, whatever the event calls it (a group chat, a
            # channel, two users' chat): its member is checked, but the account maps to no one and links nothing.
            logger.warning("chat_identity_not_a_personal_chat", kind=self._kind)
            return Identified(None, checked.email, checked.name, checked=True, role=checked.role, personal=False)
        held = await self._people.by_identity(self._kind, actor.value)
        if held is not None:
            return _for(checked, None if held.disabled else held.id)
        return _for(checked, await self._link_by_email(checked))

    async def _record(self, actor: PlatformIdentity, address: Address) -> Mapping[str, Any] | None:
        """The platform's record of ``actor`` in ``address``'s conversation, when it is the account the event names;
        None otherwise, or when it cannot be read."""
        try:
            account = await self._lookup(address, actor)
            tenant = (await self._tenant()) if self._tenant is not None else address.tenant_id
        except Exception as exc:  # noqa: BLE001 - a lookup that fails links nobody, and never loses the install
            reason = exc.reason if isinstance(exc, ChannelError) else type(exc).__name__
            logger.warning("chat_identity_lookup_failed", kind=self._kind, reason=reason)
            return None
        if not isinstance(account, Mapping):
            return None
        object_id = account.get("aadObjectId")
        account_tenant = account.get("tenantId")
        if not (isinstance(object_id, str) and object_id.lower() == actor.value.lower()):
            logger.warning("chat_identity_not_the_sender", kind=self._kind, why="object_id")
            return None
        if not (isinstance(account_tenant, str) and tenant and account_tenant.lower() == tenant.strip().lower()):
            logger.warning("chat_identity_not_the_sender", kind=self._kind, why="tenant")
            return None
        return account

    async def _link_by_email(self, account: Identified) -> str | None:
        """The person a checked account no one holds is linked to by its email, if one may be: see the module."""
        if not account.email or account.role != MEMBER:
            return None
        person = await self._people.by_email(account.email)
        if person is None or person.disabled or any(i.kind == self._kind for i in person.identities):
            return None
        if not (person.email or "").isascii():
            return None  # the database's case folding could have made the account's address of another one
        from embry0.services.people import PersonInvalid
        from embry0.storage.repositories.people import PersonConflict

        try:
            # Written with its checks, under the person's lock: enabled, the same ASCII email, no identity of the kind
            # yet, and no admin took this account from them (they may have meanwhile).
            linked = await self._people.add_identity_by_email(
                person.id, self._kind, account.object_id, email=account.email, actor=SYSTEM_ACTOR, via=VIA_INSTALL
            )
        except PersonConflict:
            # Another install of the same account linked it meanwhile: it maps to them only if it is this person.
            holder = await self._people.by_identity(self._kind, account.object_id)
            return str(holder.id) if holder is not None and holder.id == person.id else None
        except PersonInvalid as exc:
            logger.warning("chat_identity_not_linked", kind=self._kind, error=type(exc).__name__)
            return None
        if linked is None:
            return None
        logger.info("chat_identity_linked", kind=self._kind, person_id=person.id)
        return str(person.id)


def _for(checked: Identified, person_id: str | None) -> Identified:
    return Identified(
        person_id,
        checked.email,
        checked.name,
        checked=True,
        object_id=checked.object_id,
        user_id=checked.user_id,
        role=checked.role,
    )
