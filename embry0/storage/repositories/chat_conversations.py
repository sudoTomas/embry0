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
from typing import Any, Final

from embry0.storage.database import DatabasePool

#: A conversation's states (``chat_conversations.state``).
STATES: Final = ("installing", "active", "removed", "uninstalled_by_user", "pending_name")
#: The states the sender stops sending to: the person removed the app, or the bot was removed from the chat.
GONE: Final = ("removed", "uninstalled_by_user")


def new_conversation_ref() -> str:
    """A ``chat_conversations`` row's id."""
    return f"chat-{secrets.token_hex(6)}"


class ChatConversationsRepository:
    def __init__(self, db: DatabasePool) -> None:
        self._db = db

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
    ) -> dict[str, Any] | None:
        """A person's personal conversation, from its install event: added, or made active again with what the event
        says of it. Its person is linked elsewhere (identity mapping), and kept here. None when the conversation is a
        group's."""
        row = await self._db.fetchrow(
            """
            INSERT INTO chat_conversations
                   (id, channel, kind, conversation_id, service_url, tenant_id, platform_user_id, entra_object_id,
                    state, installed_at, created_at, updated_at)
            VALUES ($1, $2, 'personal', $3, $4, $5, NULLIF($6, ''), NULLIF($7, ''), 'active', $8, $8, $8)
            ON CONFLICT (channel, conversation_id) WHERE conversation_id IS NOT NULL DO UPDATE
               SET service_url = EXCLUDED.service_url,
                   tenant_id = EXCLUDED.tenant_id,
                   platform_user_id = COALESCE(EXCLUDED.platform_user_id, chat_conversations.platform_user_id),
                   entra_object_id = COALESCE(EXCLUDED.entra_object_id, chat_conversations.entra_object_id),
                   state = 'active',
                   installed_at = EXCLUDED.installed_at,
                   removed_at = NULL,
                   updated_at = EXCLUDED.updated_at
             WHERE chat_conversations.kind = 'personal'
            RETURNING *
            """,
            new_conversation_ref(),
            channel,
            conversation_id,
            service_url,
            tenant_id,
            platform_user_id,
            entra_object_id,
            now,
        )
        return dict(row) if row else None

    async def record_group(
        self, conversation_id: str, *, channel: str, service_url: str, tenant_id: str, now: datetime
    ) -> dict[str, Any] | None:
        """A group chat the bot was added to: ``pending_name`` until an admin names it. One it was removed from and is
        added to again keeps its name, and is active again when it has one. None when the conversation is a
        person's."""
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

    async def claim_install(
        self, person_id: str, *, channel: str, now: datetime, every: timedelta
    ) -> dict[str, Any] | None:
        """``person_id``'s personal conversation, ``installing`` and stamped ``now``, when embry0 may ask for its app
        to be installed for them: they have none yet, or theirs is still ``installing`` and was last asked for at
        least ``every`` ago. None otherwise: it is active, they removed the app, or it was asked for too lately."""
        row = await self._db.fetchrow(
            """
            INSERT INTO chat_conversations
                   (id, channel, kind, person_id, state, install_attempted_at, created_at, updated_at)
            VALUES ($1, $2, 'personal', $3, 'installing', $4, $4, $4)
            ON CONFLICT (channel, person_id) WHERE kind = 'personal' AND person_id IS NOT NULL DO UPDATE
               SET install_attempted_at = EXCLUDED.install_attempted_at,
                   updated_at = EXCLUDED.updated_at
             WHERE chat_conversations.state = 'installing'
               AND (chat_conversations.install_attempted_at IS NULL
                    OR chat_conversations.install_attempted_at <= EXCLUDED.install_attempted_at - $5::interval)
            RETURNING *
            """,
            new_conversation_ref(),
            channel,
            person_id,
            now,
            every,
        )
        return dict(row) if row else None
