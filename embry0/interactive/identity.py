"""Who a chat account is: identity mapping (spec 2026-12-10, section 9).

A Teams account is named by its Entra object id (``PlatformIdentity.value``).
embry0 keeps it as the person's ``teams`` identity. When an install event or
a press names an object id no person holds:

1. the Connector's member lookup reads the account's email and sign-in name
   (no Graph permission is needed for it);
2. when exactly one person has that email (people's emails are unique), the
   identity is linked to them, audited as ``person.identity.added`` with
   ``via="teams-install"``;
3. otherwise nobody is: the account's conversation keeps the email and name
   it was given, and is listed on the People page for an admin to link.

embry0 never makes a person by itself (people spec, D6), and a lookup that
fails links nobody: the account is listed, with what is known of it.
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
#: The actor of an identity embry0 linked itself.
SYSTEM_ACTOR: Final = "system"

#: The account a member lookup describes: the Connector's ``TeamsChannelAccount``.
Lookup = Callable[[Address, PlatformIdentity], Awaitable[Mapping[str, Any]]]


@dataclass(frozen=True)
class Identified:
    """Who an account is: the person it maps to (None when it maps to nobody yet), and the email and name the
    platform gave for it, when they were looked up."""

    person_id: str | None
    email: str = ""
    name: str = ""


def _email_of(account: Mapping[str, Any]) -> str:
    """The account's email, else its sign-in name: the address a person's email is compared with."""
    for key in ("email", "userPrincipalName"):
        value = account.get(key)
        if isinstance(value, str) and "@" in value and len(value) <= 320:
            return value.strip()
    return ""


class IdentityMapper:
    """Maps a platform account to a person, linking it the first time when its email is one person's."""

    def __init__(self, *, people: Any, lookup: Lookup, kind: str = "teams") -> None:
        self._people = people
        self._lookup = lookup
        self._kind = kind

    async def identify(self, actor: PlatformIdentity | None, address: Address) -> Identified:
        """Who ``actor``, met in ``address``, is."""
        if actor is None or not actor.value:
            return Identified(None)
        held = await self._people.by_identity(self._kind, actor.value)
        if held is not None:
            return Identified(held.id)
        try:
            account = await self._lookup(address, actor)
        except Exception as exc:  # noqa: BLE001 - a lookup that fails links nobody, and never loses the install
            reason = exc.reason if isinstance(exc, ChannelError) else type(exc).__name__
            logger.warning("chat_identity_lookup_failed", kind=self._kind, reason=reason)
            return Identified(None)
        if not isinstance(account, Mapping):
            return Identified(None)
        email = _email_of(account)
        name = str(account.get("name") or "")[:200]
        if not email:
            return Identified(None, email, name)
        person = await self._people.by_email(email)
        if person is None or person.disabled:
            return Identified(None, email, name)
        from embry0.services.people import PersonInvalid
        from embry0.storage.repositories.people import PersonConflict

        try:
            linked = await self._people.add_identity(
                person.id, self._kind, actor.value, actor=SYSTEM_ACTOR, via=VIA_INSTALL
            )
        except (PersonConflict, PersonInvalid) as exc:  # another person took it meanwhile, or it is no identity
            logger.warning("chat_identity_not_linked", kind=self._kind, error=type(exc).__name__)
            return Identified(None, email, name)
        if linked is None:
            return Identified(None, email, name)
        logger.info("chat_identity_linked", kind=self._kind, person_id=person.id)
        return Identified(person.id, email, name)
