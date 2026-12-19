"""What the removal of a person's ``teams`` identity writes, written and read as production does but on a transaction
of its own: the admin's decision that the chat account is not theirs (:func:`decline_on`), and the unlinking of its
chat (:func:`unlink_on`). The people repository writes both with the removal itself."""

from __future__ import annotations

from datetime import UTC, datetime

from embry0.storage.database import DatabasePool
from embry0.storage.repositories.chat_conversations import decline_on, declined_on, unlink_on


async def decline(
    db: DatabasePool,
    person_id: str,
    entra_object_id: str,
    *,
    channel: str = "teams",
    actor: str = "admin",
    now: datetime | None = None,
) -> None:
    async with db.transaction() as conn:
        await decline_on(
            conn,
            channel=channel,
            entra_object_id=entra_object_id,
            person_id=person_id,
            actor=actor,
            now=now or datetime.now(UTC),
            into=[],
        )


async def declined(db: DatabasePool, person_id: str, entra_object_id: str, *, channel: str = "teams") -> bool:
    async with db.transaction() as conn:
        return await declined_on(conn, channel, person_id, entra_object_id)


async def unlink(
    db: DatabasePool,
    person_id: str,
    entra_object_id: str,
    *,
    channel: str = "teams",
    actor: str = "admin",
    reason: str = "identity_removed",
    now: datetime | None = None,
) -> int:
    async with db.transaction() as conn:
        return await unlink_on(
            conn,
            channel=channel,
            person_id=person_id,
            entra_object_id=entra_object_id,
            now=now or datetime.now(UTC),
            actor=actor,
            reason=reason,
            into=[],
        )
