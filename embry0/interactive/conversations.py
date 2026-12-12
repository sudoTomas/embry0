"""What a channel's install and membership events do to ``chat_conversations`` (spec 2026-12-10, section 7.4).

- A person installed the app (or the bot joined their personal chat): their
  personal conversation is stored, or made active again, with its service
  URL and their platform ids. Linking it to a person is identity mapping's
  (section 9).
- The bot was added to a group chat (or its app installed there): the chat
  is stored as ``pending_name`` until an admin names it; one it is added to
  again keeps its name.
- A person removed the app: ``uninstalled_by_user``, and embry0 never
  installs it for them again. The bot was removed from a chat: ``removed``.

An event for a conversation of the other kind than the one stored is left
alone, and so is one with no conversation id.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

import structlog

from embry0.interactive.channel import ChannelEvent

logger = structlog.get_logger(__name__)


async def record_event(
    conversations: Any, event: ChannelEvent, *, channel: str, now: datetime
) -> dict[str, Any] | None:
    """Store what ``event`` says of its conversation; the row it wrote, or None when it wrote none."""
    address = event.address
    if not address.conversation_id:
        return None
    if event.kind in ("installed", "added_to_chat"):
        if address.kind == "personal":
            actor = event.actor
            row: dict[str, Any] | None = await conversations.record_personal(
                address.conversation_id,
                channel=channel,
                service_url=address.service_url,
                tenant_id=address.tenant_id,
                platform_user_id=actor.user_id if actor is not None else "",
                entra_object_id=actor.value if actor is not None else "",
                now=now,
            )
        else:
            row = await conversations.record_group(
                address.conversation_id,
                channel=channel,
                service_url=address.service_url,
                tenant_id=address.tenant_id,
                now=now,
            )
        logger.info(
            "chat_conversation_recorded",
            channel=channel,
            kind=address.kind,
            conversation_ref=row["id"] if row else None,
            state=row["state"] if row else None,
            background=event.background,
        )
        return row
    row = await conversations.by_conversation(address.conversation_id, channel=channel)
    if row is None:
        return None
    gone = "uninstalled_by_user" if row["kind"] == "personal" else "removed"
    await conversations.mark_gone(row["id"], state=gone, now=now)
    logger.info("chat_conversation_gone", channel=channel, conversation_ref=row["id"], state=gone)
    fresh: dict[str, Any] | None = await conversations.get(row["id"])
    return fresh
