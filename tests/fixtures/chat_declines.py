"""An admin's decision that a chat account is not a person's, written and read as production does: on a transaction
of its own (the people repository writes it with the identity's removal, :func:`decline_on`)."""

from __future__ import annotations

from datetime import UTC, datetime

from embry0.storage.database import DatabasePool
from embry0.storage.repositories.chat_conversations import decline_on, declined_on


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
