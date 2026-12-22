"""Chat conversations (spec 2026-12-10, section 7.4): every chat a question card may go to.

A person is reached through their personal conversation, once embry0's app is
installed for them; a group through the chat the bot was added to, once an
admin named it. Rows are written by the channel's install and membership
events; the sender reads them, and marks one it can no longer reach.
"""

from __future__ import annotations

import secrets
from collections.abc import Iterable
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Final

import asyncpg
import structlog

from embry0.audit.actions import AuditAction
from embry0.storage.database import DatabasePool

logger = structlog.get_logger(__name__)

#: A conversation's states (``chat_conversations.state``).
STATES: Final = ("installing", "active", "removed", "uninstalled_by_user", "pending_name")
#: The states the sender stops sending to: the person removed the app, or the bot was removed from the chat.
GONE: Final = ("removed", "uninstalled_by_user")


# The shapes of a conversation id. Microsoft documents:
# - a bot's personal chat id in the ``a:`` form ("This ID is the personal chat's unique conversation ID":
#   ``a:1qhNLqpUtmuI6U35gzjsJn7uRnCkW8NiZALHfN8AMxdbprS1uta2aT-...``, Teams bot-v3 proactive messages,
#   learn.microsoft.com/microsoftteams/platform/resources/bot-v3/bot-conversations/bots-conv-proactive);
# - the one-on-one chat between a user and an app as ``19:<id>_<id>@unq.gbl.spaces`` (Microsoft Graph, "Get chat
#   between user and teamsApp", learn.microsoft.com/graph/api/userscopeteamsappinstallation-get-chat), a form two
#   users' one-on-one chat has too ("Get chat", learn.microsoft.com/graph/api/chat-get);
# - a group chat as ``19:b8577894a63548969c5c92bb9c80c5e1@thread.v2`` and a meeting chat as
#   ``19:meeting_...@thread.v2`` ("Get chat"), and a channel as ``19:channelId@thread.tacv2`` (the proactive messages
#   page above).
#: What a group chat's, a meeting chat's or a channel's conversation id holds, and a personal chat's never does.
THREAD_ID_MARK: Final = "@thread."
#: The end of a one-on-one chat id in Graph's form, ``19:<id>_<id>@unq.gbl.spaces``.
ONE_ON_ONE_MARK: Final = "@unq.gbl.spaces"


def is_thread_id(conversation_id: str) -> bool:
    """Whether ``conversation_id`` is a group chat's, a meeting chat's or a channel's, never a personal chat's, however
    an event labels it."""
    return THREAD_ID_MARK in conversation_id.lower()


def is_personal_chat_id(conversation_id: str, *, object_id: str, app_id: str) -> bool:
    """Whether ``conversation_id`` is the personal chat between the account ``object_id`` and the bot ``app_id``, by
    one of the shapes Microsoft documents for it: ``a:...``, or ``19:<id>_<id>@unq.gbl.spaces`` whose two ids are
    that account's and the bot's (that form names any two users' one-on-one chat as well). Anything else is not, and
    an install in it maps to no one."""
    if conversation_id.startswith("a:") and len(conversation_id) > 2:
        return True
    text = conversation_id.lower()
    if not (text.startswith("19:") and text.endswith(ONE_ON_ONE_MARK)) or not object_id or not app_id:
        return False
    ids = text[len("19:") : -len(ONE_ON_ONE_MARK)].split("_")
    return len(ids) == 2 and sorted(ids) == sorted((object_id.lower(), app_id.lower()))


def new_conversation_ref() -> str:
    """A ``chat_conversations`` row's id."""
    return f"chat-{secrets.token_hex(6)}"


async def _personal_for_update(conn: Any, channel: str, person_id: str) -> Any:
    """``person_id``'s personal conversation in ``channel``, locked for the transaction; None when they have none."""
    return await conn.fetchrow(
        "SELECT * FROM chat_conversations WHERE channel = $1 AND kind = 'personal' AND person_id = $2 FOR UPDATE",
        channel,
        person_id,
    )


#: The audit events a transaction wrote, to append to the audit file once it commits.
Written = list[tuple[AuditAction, str, dict[str, Any]]]


async def _audit(conn: Any, action: AuditAction, *, actor: str, details: dict[str, Any], into: Written) -> None:
    """The change's audit row, on its transaction's connection: it commits with the change or not at all."""
    await conn.execute(
        "INSERT INTO audit_log (action, actor, details) VALUES ($1, $2, $3)", action, actor or "system", details
    )
    into.append((action, actor or "system", details))


async def _lock_person(conn: Any, person_id: str) -> bool:
    """Lock ``person_id``'s row (``FOR UPDATE``) on the transaction that writes their personal conversation: whether
    they exist and are enabled. Every write to a person, or to their personal-conversation slot, takes this lock
    first: an admin's change to them waits, or is waited for, and none can deadlock with another. Holding it, no
    other transaction can give them a conversation either (that write's foreign-key check takes ``KEY SHARE`` on the
    row), so the slot this one reads is the slot it writes."""
    enabled = await conn.fetchval("SELECT NOT disabled FROM people WHERE id = $1 FOR UPDATE", person_id)
    return bool(enabled)


async def _holds(conn: Any, person_id: str, entra_object_id: str) -> bool:
    """Whether ``person_id`` is enabled and holds ``entra_object_id`` as their ``teams`` identity, read in the
    transaction that links them; the person (:func:`_lock_person`) and the identity are held until it commits, so no
    removal or disabling can slip in between."""
    if not await _lock_person(conn, person_id):
        return False
    held = await conn.fetchval(
        """
        SELECT 1 FROM person_identities
         WHERE person_id = $1 AND kind = 'teams' AND LOWER(value) = LOWER($2)
           FOR SHARE
        """,
        person_id,
        entra_object_id,
    )
    return held is not None


async def declined_on(conn: Any, channel: str, person_id: str, entra_object_id: str) -> bool:
    """Whether an admin took the account ``entra_object_id`` from ``person_id``, read on the transaction that links
    them (:func:`~embry0.storage.repositories.people.give_identity_by_email`)."""
    found = await conn.fetchval(
        "SELECT 1 FROM chat_account_declines WHERE channel = $1 AND entra_object_id = LOWER($2) AND person_id = $3",
        channel,
        entra_object_id,
        person_id,
    )
    return found is not None


def _same_account(a: Any, b: Any) -> bool:
    """Whether two Entra object ids name one account: both known, equal but for case."""
    return bool(a) and bool(b) and str(a).lower() == str(b).lower()


async def _unlink(conn: Any, row: Any, now: datetime, *, reason: str, actor: str, into: Written) -> None:
    """A person's conversation taken from them: kept, for the cards sent to it, but no one's; an active one that
    another replaces is ``removed``."""
    await conn.execute(
        """
        UPDATE chat_conversations
           SET person_id = NULL,
               state = CASE WHEN state = 'active' AND $3 THEN 'removed' ELSE state END,
               removed_at = CASE WHEN state = 'active' AND $3 THEN COALESCE(removed_at, $2) ELSE removed_at END,
               updated_at = $2
         WHERE id = $1
        """,
        row["id"],
        now,
        reason == "replaced",
    )
    await _audit(
        conn,
        "chat_conversation.unlinked",
        actor=actor,
        details={"conversation_ref": row["id"], "person_id": row["person_id"], "reason": reason},
        into=into,
    )


async def decline_on(
    conn: Any, *, channel: str, entra_object_id: str, person_id: str, actor: str, now: datetime, into: Written
) -> None:
    """Keep, on ``conn``'s transaction, an admin's decision that the account ``entra_object_id`` is not
    ``person_id``'s, audited as ``chat_account.declined``: written with the removal of its identity, so no install
    can link it back by email between the two."""
    await conn.execute(
        """
        INSERT INTO chat_account_declines (channel, entra_object_id, person_id, declined_by, declined_at)
        VALUES ($1, LOWER($2), $3, $4, $5)
        ON CONFLICT (channel, entra_object_id, person_id) DO UPDATE
           SET declined_by = EXCLUDED.declined_by, declined_at = EXCLUDED.declined_at
        """,
        channel,
        entra_object_id,
        person_id,
        actor,
        now,
    )
    await _audit(
        conn,
        "chat_account.declined",
        actor=actor,
        details={"channel": channel, "entra_object_id": entra_object_id.lower(), "person_id": person_id},
        into=into,
    )


async def unlink_on(
    conn: Any,
    *,
    channel: str,
    person_id: str,
    entra_object_id: str,
    now: datetime,
    actor: str,
    reason: str,
    into: Written,
) -> int:
    """Unlink, on ``conn``'s transaction, ``person_id``'s conversations with the account ``entra_object_id``, each
    audited with ``reason``: written with the removal of its identity, so the chat is never left theirs once the
    account is not. The conversation stays, linked to no one, so an admin can link it again. How many were
    unlinked."""
    rows = await conn.fetch(
        """
        SELECT * FROM chat_conversations
         WHERE channel = $1 AND kind = 'personal' AND person_id = $2 AND LOWER(entra_object_id) = LOWER($3)
         FOR UPDATE
        """,
        channel,
        person_id,
        entra_object_id,
    )
    for row in rows:
        await _unlink(conn, row, now, reason=reason, actor=actor, into=into)
    return len(rows)


async def _drop_waiting(conn: Any, row: Any, *, reason: str, actor: str, into: Written) -> None:
    """A person's waiting row, which held nothing but the asking, dropped for a conversation of their own."""
    await conn.execute("DELETE FROM chat_conversations WHERE id = $1", row["id"])
    await _audit(
        conn,
        "chat_conversation.dropped",
        actor=actor,
        details={"conversation_ref": row["id"], "person_id": row["person_id"], "reason": reason},
        into=into,
    )


class ChatConversationsRepository:
    def __init__(self, db: DatabasePool, *, audit_log_path: str | Path | None = None) -> None:
        self._db = db
        self._audit_log_path = audit_log_path

    def _appended(self, written: Written) -> None:
        from embry0.storage.repositories.people import append_audit_file

        append_audit_file(written, self._audit_log_path)

    async def get(self, conversation_ref: str) -> dict[str, Any] | None:
        row = await self._db.fetchrow("SELECT * FROM chat_conversations WHERE id = $1", conversation_ref)
        return dict(row) if row else None

    async def personal(self, person_id: str, *, channel: str) -> dict[str, Any] | None:
        """``person_id``'s personal conversation on ``channel``, in whatever state; None when there is none."""
        row = await self._db.fetchrow(
            "SELECT * FROM chat_conversations WHERE channel = $1 AND kind = 'personal' AND person_id = $2",
            channel,
            person_id,
        )
        return dict(row) if row else None

    async def platform_users(self, person_ids: Iterable[str], *, channel: str) -> dict[str, str]:
        """By person: the platform user id of each one's active personal conversation on ``channel`` that has one."""
        ids = list(dict.fromkeys(person_ids))
        if not ids:
            return {}
        rows = await self._db.fetch(
            """
            SELECT person_id, platform_user_id FROM chat_conversations
             WHERE channel = $1 AND kind = 'personal' AND state = 'active' AND person_id = ANY($2::text[])
               AND COALESCE(platform_user_id, '') <> ''
            """,
            channel,
            ids,
        )
        return {str(r["person_id"]): str(r["platform_user_id"]) for r in rows}

    async def mark_gone(self, conversation_ref: str, *, state: str, now: datetime) -> None:
        """No card reaches it any more: a person's app was removed (``uninstalled_by_user``), or the bot was
        removed from a chat (``removed``)."""
        if state not in GONE:
            raise ValueError(f"a conversation no card reaches is {' or '.join(GONE)}, not {state!r}")
        await self._db.execute(
            """
            UPDATE chat_conversations SET state = $2, removed_at = $3, updated_at = $3
             WHERE id = $1 AND state NOT IN ('removed', 'uninstalled_by_user')
            """,
            conversation_ref,
            state,
            now,
        )

    async def by_conversation(self, conversation_id: str, *, channel: str) -> dict[str, Any] | None:
        """The row of the platform's conversation ``conversation_id`` on ``channel``; None when embry0 has none."""
        row = await self._db.fetchrow(
            "SELECT * FROM chat_conversations WHERE channel = $1 AND conversation_id = $2", channel, conversation_id
        )
        return dict(row) if row else None

    async def record_personal(
        self,
        conversation_id: str,
        *,
        channel: str,
        service_url: str,
        tenant_id: str,
        platform_user_id: str,
        entra_object_id: str,
        now: datetime,
        person_id: str | None = None,
        account_email: str = "",
        account_name: str = "",
        account_role: str = "",
        actor: str = "system",
    ) -> dict[str, Any] | None:
        """A personal conversation, from its install event; None when the conversation is a group's.

        It takes what identity mapping checked against the platform's own record of the account: its ids, its email,
        name and role, and the person it maps to (``person_id``). With no ``entra_object_id`` (an install that could
        not be checked), a conversation not stored yet is kept as a placeholder that no one is linked to and nothing
        matches, and a stored one is left as it is. An install naming another account than the one a conversation
        holds changes nothing either.

        A person has one personal conversation:

        - the waiting row an install embry0 asked for left (``installing``, no conversation yet) is filled in, never
          a second row added beside it; when the conversation already has a row of its own, that row is kept and
          the waiting one, which held nothing but the asking, is dropped;
        - a conversation of theirs elsewhere is replaced by this one only when both are the same account: it keeps
          its row, for the cards sent to it, unlinked and ``removed``. Another account's conversation is not theirs
          by itself: it stays unlinked, for an admin to link;
        - a conversation already linked to a person keeps that person;
        - a person identity mapping found is linked only if, in this transaction, they are still enabled and hold the
          account's ``teams`` identity;
        - a conversation whose id is a group chat's, a meeting chat's or a channel's (:func:`is_thread_id`) is never
          stored as a personal one, whatever the event calls it: None.

        With no ``entra_object_id`` but an ``account_email`` or ``account_name`` (a checked account in a chat whose
        id is no personal chat's), the placeholder keeps them, so an admin sees the account; nothing matches it.

        Every link, unlinking and dropped row is audited. Two events for one install (Teams sends both an
        ``installationUpdate`` and a ``conversationUpdate``) may arrive at once: the one that loses the race reads
        the row the other wrote and records itself on it.
        """
        try:
            return await self._record_personal(
                conversation_id,
                channel=channel,
                service_url=service_url,
                tenant_id=tenant_id,
                platform_user_id=platform_user_id,
                entra_object_id=entra_object_id,
                now=now,
                person_id=person_id,
                account_email=account_email,
                account_name=account_name,
                account_role=account_role,
                actor=actor,
            )
        except asyncpg.UniqueViolationError:
            # One retry is enough. The only index this write can collide on is the conversation's own: a person's
            # slot cannot be taken from under it, as it holds the person's lock (_lock_person) and any other write of
            # a conversation of theirs needs a lock that conflicts with it. So the collision is the twin event's row,
            # committed, and a row with a conversation is never deleted (only a waiting row, which has none, is
            # dropped): the retry reads it and records itself on it.
            logger.info("chat_conversation_recorded_meanwhile", channel=channel)
            return await self._record_personal(
                conversation_id,
                channel=channel,
                service_url=service_url,
                tenant_id=tenant_id,
                platform_user_id=platform_user_id,
                entra_object_id=entra_object_id,
                now=now,
                person_id=person_id,
                account_email=account_email,
                account_name=account_name,
                account_role=account_role,
                actor=actor,
            )

    async def _record_personal(
        self,
        conversation_id: str,
        *,
        channel: str,
        service_url: str,
        tenant_id: str,
        platform_user_id: str,
        entra_object_id: str,
        now: datetime,
        person_id: str | None,
        account_email: str,
        account_name: str,
        account_role: str,
        actor: str,
    ) -> dict[str, Any] | None:
        if is_thread_id(conversation_id):
            # A group chat, a meeting chat or a channel, whatever the event calls it: never stored as anyone's own.
            logger.warning("chat_conversation_not_personal", channel=channel)
            return None
        written: Written = []
        async with self._db.transaction() as conn:
            existing = await conn.fetchrow(
                "SELECT * FROM chat_conversations WHERE channel = $1 AND conversation_id = $2 FOR UPDATE",
                channel,
                conversation_id,
            )
            if existing is not None and existing["kind"] != "personal":
                return None
            if not entra_object_id:
                if existing is not None:
                    return dict(existing)
                placeholder = await conn.fetchrow(
                    """
                    INSERT INTO chat_conversations
                           (id, channel, kind, conversation_id, service_url, tenant_id, state, installed_at,
                            account_email, account_name, account_role, created_at, updated_at)
                    VALUES ($1, $2, 'personal', $3, $4, $5, 'active', $6,
                            NULLIF($7, ''), NULLIF($8, ''), NULLIF($9, ''), $6, $6)
                    RETURNING *
                    """,
                    new_conversation_ref(),
                    channel,
                    conversation_id,
                    service_url,
                    tenant_id,
                    now,
                    account_email,
                    account_name,
                    account_role,
                )
                return dict(placeholder)
            if existing is not None and existing["entra_object_id"]:
                if not _same_account(existing["entra_object_id"], entra_object_id):
                    logger.warning("chat_conversation_other_account", channel=channel, conversation_ref=existing["id"])
                    return dict(existing)
            if existing is not None and existing["person_id"]:
                person_id = str(existing["person_id"])
            elif person_id and not await _holds(conn, person_id, entra_object_id):
                # Taken from them, or disabled, since identity mapping found them: the account is no one's yet.
                logger.warning("chat_conversation_holder_changed", channel=channel)
                person_id = None
            target = existing
            if person_id and (existing is None or existing["person_id"] is None):
                theirs = await _personal_for_update(conn, channel, person_id)
                if theirs is not None and theirs["conversation_id"] is None:
                    if existing is None:
                        target = theirs
                    else:
                        await _drop_waiting(conn, theirs, reason="installed", actor=actor, into=written)
                elif theirs is not None and _same_account(theirs["entra_object_id"], entra_object_id):
                    await _unlink(conn, theirs, now, reason="replaced", actor=actor, into=written)
                elif theirs is not None:
                    person_id = None  # another account's conversation is theirs: an admin decides
            linking = person_id is not None and (
                target is None or target["person_id"] is None or target["conversation_id"] is None
            )
            values = (
                conversation_id,
                person_id,
                service_url,
                tenant_id,
                platform_user_id,
                entra_object_id,
                now,
                account_email,
                account_name,
                account_role,
            )
            if target is None:
                row = await conn.fetchrow(
                    """
                    INSERT INTO chat_conversations
                           (id, channel, kind, conversation_id, person_id, service_url, tenant_id, platform_user_id,
                            entra_object_id, state, installed_at, account_email, account_name, account_role,
                            created_at, updated_at)
                    VALUES ($1, $2, 'personal', $3, $4, $5, $6, NULLIF($7, ''), NULLIF($8, ''), 'active', $9,
                            NULLIF($10, ''), NULLIF($11, ''), NULLIF($12, ''), $9, $9)
                    RETURNING *
                    """,
                    new_conversation_ref(),
                    channel,
                    *values,
                )
            else:
                row = await conn.fetchrow(
                    """
                    UPDATE chat_conversations
                       SET conversation_id = $2,
                           person_id = $3,
                           service_url = $4,
                           tenant_id = $5,
                           platform_user_id = COALESCE(NULLIF($6, ''), platform_user_id),
                           entra_object_id = COALESCE(NULLIF($7, ''), entra_object_id),
                           state = 'active',
                           installed_at = $8,
                           removed_at = NULL,
                           account_email = COALESCE(NULLIF($9, ''), account_email),
                           account_name = COALESCE(NULLIF($10, ''), account_name),
                           account_role = COALESCE(NULLIF($11, ''), account_role),
                           updated_at = $8
                     WHERE id = $1
                    RETURNING *
                    """,
                    target["id"],
                    *values,
                )
            if linking:
                await _audit(
                    conn,
                    "chat_conversation.linked",
                    actor=actor,
                    details={"conversation_ref": row["id"], "person_id": person_id, "via": "teams-install"},
                    into=written,
                )
        self._appended(written)
        return dict(row) if row else None

    async def attach(
        self, conversation_ref: str, person_id: str, *, now: datetime, actor: str, via: str, held: bool
    ) -> dict[str, Any] | None:
        """Link the unlinked, active personal conversation ``conversation_ref`` of a checked account (one with an
        object id) to ``person_id``: an admin's link, or an account found by the person's email or ``teams``
        identity. A waiting row of theirs is dropped, and a conversation of theirs that is gone (removed, or the app
        uninstalled) keeps its row, unlinked. None when the row is not such a conversation (a thread's id is never
        one), or the person already has an active conversation: they keep it, and the account stays listed. Audited,
        with ``via``.

        What the account was found by is checked again in this transaction, under the person's lock
        (:func:`_lock_person`), so a change an admin made since cannot be undone by it: with ``held`` (found by the
        person's ``teams`` identity), the person must still be enabled and hold it. Else (found by their email) the
        account must be a member's, and the identity is given to them here, with the link, under the rules of
        :func:`~embry0.storage.repositories.people.give_identity_by_email`: the conversation is never theirs while
        the account is another person's, nor is the identity theirs without the conversation."""
        written: Written = []
        async with self._db.transaction() as conn:
            row = await conn.fetchrow(
                """
                SELECT * FROM chat_conversations
                 WHERE id = $1 AND kind = 'personal' AND person_id IS NULL AND state = 'active'
                   AND entra_object_id IS NOT NULL AND strpos(LOWER(conversation_id), $2) = 0
                 FOR UPDATE
                """,
                conversation_ref,
                THREAD_ID_MARK,
            )
            if row is None:
                return None
            channel = str(row["channel"])
            object_id = str(row["entra_object_id"])
            if held:
                if not await _holds(conn, person_id, object_id):
                    return None
            elif row["account_role"] != "user" or not await _lock_person(conn, person_id):
                return None
            theirs = await _personal_for_update(conn, channel, person_id)
            if theirs is not None and theirs["conversation_id"] is not None and theirs["state"] == "active":
                return None
            if not held:
                from embry0.storage.repositories.people import give_identity_by_email

                given = await give_identity_by_email(
                    conn,
                    person_id,
                    channel,  # a person's identity of a channel's kind: kind 'teams' for channel 'teams'
                    object_id,
                    email=str(row["account_email"] or ""),
                    actor=actor,
                    via=via,
                    into=written,
                )
                if given not in ("added", "theirs"):
                    logger.warning("chat_conversation_not_linked_by_email", channel=channel, why=given)
                    return None
            if theirs is not None:
                if theirs["conversation_id"] is None:
                    await _drop_waiting(conn, theirs, reason="linked", actor=actor, into=written)
                else:
                    await _unlink(conn, theirs, now, reason="replaced", actor=actor, into=written)
            linked = await conn.fetchrow(
                "UPDATE chat_conversations SET person_id = $2, updated_at = $3 WHERE id = $1 RETURNING *",
                conversation_ref,
                person_id,
                now,
            )
            await _audit(
                conn,
                "chat_conversation.linked",
                actor=actor,
                details={"conversation_ref": conversation_ref, "person_id": person_id, "via": via},
                into=written,
            )
        self._appended(written)
        return dict(linked) if linked else None

    async def release_unheld(self, person_id: str, *, channel: str, now: datetime, actor: str) -> bool:
        """Unlink ``person_id``'s active personal conversation when they no longer hold its account's identity,
        audited with the reason ``not_held``: a link is kept only while it is the person's account. Read under the
        person's lock (:func:`_lock_person`). Whether one was unlinked."""
        written: Written = []
        async with self._db.transaction() as conn:
            await _lock_person(conn, person_id)
            theirs = await _personal_for_update(conn, channel, person_id)
            if theirs is None or theirs["state"] != "active" or theirs["conversation_id"] is None:
                return False
            held = await conn.fetchval(
                "SELECT 1 FROM person_identities WHERE person_id = $1 AND kind = $2 AND LOWER(value) = LOWER($3)",
                person_id,
                channel,  # a person's identity of a channel's kind: kind 'teams' for channel 'teams'
                str(theirs["entra_object_id"] or ""),
            )
            if held is not None:
                return False
            await _unlink(conn, theirs, now, reason="not_held", actor=actor, into=written)
        self._appended(written)
        return True

    async def unlinked(self, *, channel: str, limit: int = 200) -> list[dict[str, Any]]:
        """The active personal conversations of checked accounts linked to no person, newest first: the accounts an
        admin links, and those whose chat's id is no personal chat's (no object id is kept for them, so nothing
        links them; they are listed for an admin to see). A blank placeholder, from an install that could not be
        checked, is not listed."""
        rows = await self._db.fetch(
            """
            SELECT id, conversation_id, entra_object_id, platform_user_id, account_email, account_name, account_role,
                   installed_at
              FROM chat_conversations
             WHERE channel = $1 AND kind = 'personal' AND person_id IS NULL AND state = 'active'
               AND (entra_object_id IS NOT NULL OR account_email IS NOT NULL OR account_name IS NOT NULL)
             ORDER BY installed_at DESC NULLS LAST, id
             LIMIT $2
            """,
            channel,
            limit,
        )
        return [dict(r) for r in rows]

    async def unlinked_matching(
        self, *, channel: str, entra_object_ids: Iterable[str], email: str, person_id: str | None = None
    ) -> dict[str, Any] | None:
        """The unlinked active personal conversation whose account is one of ``entra_object_ids``, else the one whose
        email is ``email`` and whose account is a member's (a guest's email is only the address it was invited
        with): the account a person's identity or email says is theirs. None when there is none, or several have
        that email. By email, an account an admin took from ``person_id`` (:func:`decline_on`) is never theirs."""
        ids = [i.lower() for i in entra_object_ids if i]
        if ids:
            row = await self._db.fetchrow(
                """
                SELECT * FROM chat_conversations
                 WHERE channel = $1 AND kind = 'personal' AND person_id IS NULL AND state = 'active'
                   AND LOWER(entra_object_id) = ANY($2::text[])
                 ORDER BY installed_at DESC NULLS LAST, id
                 LIMIT 1
                """,
                channel,
                ids,
            )
            if row is not None:
                return dict(row)
        # An address is compared as every address is: without case while both are ASCII. One that is not ASCII names
        # no account: case folding past ASCII makes other addresses of one (U+212A KELVIN SIGN lowers to "k").
        email = (email or "").strip()
        if not email or not email.isascii():
            return None
        rows = await self._db.fetch(
            """
            SELECT * FROM chat_conversations c
             WHERE c.channel = $1 AND c.kind = 'personal' AND c.person_id IS NULL AND c.state = 'active'
               AND c.account_role = 'user' AND c.entra_object_id IS NOT NULL
               AND octet_length(c.account_email) = char_length(c.account_email)
               AND LOWER(c.account_email) = LOWER($2)
               AND NOT EXISTS (
                   SELECT 1 FROM chat_account_declines d
                    WHERE d.channel = c.channel AND d.entra_object_id = LOWER(c.entra_object_id) AND d.person_id = $3
               )
             LIMIT 2
            """,
            channel,
            email,
            person_id,
        )
        return dict(rows[0]) if len(rows) == 1 else None

    async def has_declines(self, person_id: str, *, channel: str) -> bool:
        """Whether an admin took any account from ``person_id`` (:func:`decline_on`)."""
        found = await self._db.fetchval(
            "SELECT 1 FROM chat_account_declines WHERE channel = $1 AND person_id = $2 LIMIT 1", channel, person_id
        )
        return found is not None

    async def unreachable(self, *, channel: str, now: datetime, after: timedelta) -> list[dict[str, Any]]:
        """The people not reachable, each once, with their name, email and the problem, oldest first:

        - ``account_declined``: what the installer refuses (:class:`~embry0.interactive.teams.installer.
          PersonInstaller`), by its own rule: an enabled person an admin took an account from, who has no ``teams``
          identity, and whose personal conversation is none, or one still waiting (a conversation of theirs that is
          active reaches them; one that is gone, they removed the app themselves). Nothing installs for them by
          email: give them their own identity. ``install_attempted_at`` is when the account was last taken;
        - anyone else whose install was asked for and whose install event has not come: at once when the asking
          failed for a reason the platform gave (``install_problem``), else ``after`` it was asked for."""
        rows = await self._db.fetch(
            """
            WITH declined AS (
                SELECT d.person_id, max(d.declined_at) AS declined_at
                  FROM chat_account_declines d JOIN people p ON p.id = d.person_id
                 WHERE d.channel = $1 AND NOT p.disabled
                   -- a person's identity of a channel's kind: kind 'teams' for channel 'teams'
                   AND NOT EXISTS (SELECT 1 FROM person_identities i WHERE i.person_id = p.id AND i.kind = $1)
                   AND NOT EXISTS (
                       SELECT 1 FROM chat_conversations c
                        WHERE c.channel = $1 AND c.kind = 'personal' AND c.person_id = p.id
                          AND c.state <> 'installing'
                   )
                 GROUP BY d.person_id
            )
            SELECT c.id, c.person_id, c.install_attempted_at, c.install_problem, p.name, p.email
              FROM chat_conversations c JOIN people p ON p.id = c.person_id
             WHERE c.channel = $1 AND c.kind = 'personal' AND c.state = 'installing'
               AND ((c.install_problem IS NOT NULL AND c.install_problem <> 'unavailable')
                    OR c.install_attempted_at <= $2::timestamptz - $3::interval)
               AND NOT EXISTS (SELECT 1 FROM declined x WHERE x.person_id = c.person_id)
            UNION ALL
            SELECT NULL, p.id, x.declined_at, 'account_declined', p.name, p.email
              FROM declined x JOIN people p ON p.id = x.person_id
             ORDER BY install_attempted_at, person_id
            """,
            channel,
            now,
            after,
        )
        return [dict(r) for r in rows]

    async def claim_install(
        self, person_id: str, *, channel: str, now: datetime, every: timedelta, retry_every: timedelta
    ) -> dict[str, Any] | None:
        """``person_id``'s waiting personal conversation, stamped ``now`` with its problem cleared, when embry0 may
        ask for its app to be installed for them: they have no conversation yet, or theirs is still ``installing``
        and was last asked for at least ``every`` ago (``retry_every`` when the platform could not be reached then).
        None otherwise: it is active, it is gone, it was asked for too lately, or there is no such person (deleted
        meanwhile) or they are disabled. Two callers never both win. The person is locked first
        (:func:`_lock_person`), as every write to their conversation does."""
        async with self._db.transaction() as conn:
            if not await _lock_person(conn, person_id):
                return None
            row = await conn.fetchrow(
                """
                INSERT INTO chat_conversations
                       (id, channel, kind, person_id, state, install_attempted_at, created_at, updated_at)
                VALUES ($1, $2, 'personal', $3, 'installing', $4, $4, $4)
                ON CONFLICT (channel, person_id) WHERE kind = 'personal' AND person_id IS NOT NULL DO UPDATE
                   SET install_attempted_at = EXCLUDED.install_attempted_at,
                       install_problem = NULL,
                       updated_at = EXCLUDED.updated_at
                 WHERE chat_conversations.state = 'installing'
                   AND (chat_conversations.install_attempted_at IS NULL
                        OR chat_conversations.install_attempted_at <= EXCLUDED.install_attempted_at - $5::interval
                        OR (chat_conversations.install_problem = 'unavailable'
                            AND chat_conversations.install_attempted_at <= EXCLUDED.install_attempted_at - $6::interval))
                RETURNING *
                """,
                new_conversation_ref(),
                channel,
                person_id,
                now,
                every,
                retry_every,
            )
        return dict(row) if row else None

    async def note_install_problem(self, conversation_ref: str, problem: str, *, now: datetime) -> None:
        """Why the install asked for on the waiting row ``conversation_ref`` has not arrived. A row that is no longer
        waiting is left as it is."""
        await self._db.execute(
            """
            UPDATE chat_conversations SET install_problem = $2, updated_at = $3
             WHERE id = $1 AND state = 'installing'
            """,
            conversation_ref,
            problem,
            now,
        )

    async def record_group(
        self, conversation_id: str, *, channel: str, service_url: str, tenant_id: str, now: datetime
    ) -> dict[str, Any] | None:
        """A group chat the bot was added to: ``pending_name`` until an admin names it. One it was removed from and is
        added to again keeps its name, and is active again when it has one. None when the conversation is a
        person's, or its id is not a group chat's, a meeting chat's or a channel's (:func:`is_thread_id`), whatever
        the event calls it: an event never takes a personal chat's id for a group."""
        if not is_thread_id(conversation_id):
            logger.warning("chat_conversation_not_a_group", channel=channel)
            return None
        row = await self._db.fetchrow(
            """
            INSERT INTO chat_conversations
                   (id, channel, kind, conversation_id, service_url, tenant_id, state, installed_at, created_at,
                    updated_at)
            VALUES ($1, $2, 'group', $3, $4, $5, 'pending_name', $6, $6, $6)
            ON CONFLICT (channel, conversation_id) WHERE conversation_id IS NOT NULL DO UPDATE
               SET service_url = EXCLUDED.service_url,
                   tenant_id = EXCLUDED.tenant_id,
                   state = CASE WHEN chat_conversations.state <> 'removed' THEN chat_conversations.state
                                WHEN chat_conversations.name IS NULL THEN 'pending_name'
                                ELSE 'active' END,
                   installed_at = CASE WHEN chat_conversations.state = 'removed' THEN EXCLUDED.installed_at
                                       ELSE chat_conversations.installed_at END,
                   removed_at = NULL,
                   updated_at = EXCLUDED.updated_at
             WHERE chat_conversations.kind = 'group'
            RETURNING *
            """,
            new_conversation_ref(),
            channel,
            conversation_id,
            service_url,
            tenant_id,
            now,
        )
        return dict(row) if row else None

    async def note_service_url(self, conversation_id: str, *, channel: str, service_url: str, now: datetime) -> bool:
        """Keep the ``serviceUrl`` the platform last sent for a conversation embry0 has, as Microsoft asks: it can
        change. Whether a row changed."""
        status = await self._db.execute(
            """
            UPDATE chat_conversations SET service_url = $3, updated_at = $4
             WHERE channel = $1 AND conversation_id = $2 AND service_url <> $3
            """,
            channel,
            conversation_id,
            service_url,
            now,
        )
        return str(status).endswith(" 1")
