"""Chat conversations (spec 2026-12-10, section 7.4): every chat a question card may go to.

A person is reached through their personal conversation, once embry0's app is
installed for them; a group through the chat the bot was added to, once an
admin named it. Rows are written by the channel's install and membership
events; the sender reads them, and marks one it can no longer reach.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime
from typing import Any, Final

from embry0.storage.database import DatabasePool

#: A conversation's states (``chat_conversations.state``).
STATES: Final = ("installing", "active", "removed", "uninstalled_by_user", "pending_name")
#: The states the sender stops sending to: the person removed the app, or the bot was removed from the chat.
GONE: Final = ("removed", "uninstalled_by_user")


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
