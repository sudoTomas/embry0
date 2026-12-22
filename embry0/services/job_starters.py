"""Whom to tell about a job: the person who started it, read when an event about the job is built.

A job records who started it in ``jobs.dispatched_by``: an address, a forge login, a key, one of embry0's own actors,
or ``user:<id>`` for a user whose address was not verified (``embry0.api.deps.own_actor``). Only a person is told, by
an address: this module turns the record into one, or none.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import structlog

from embry0.orchestration.dispatch_actors import USER_PREFIX

logger = structlog.get_logger(__name__)


def person_who_started(job: Mapping[str, Any] | None) -> str | None:
    """The address a job was started by, when an address started it. A key or a trigger is nobody to message."""
    by = str((job or {}).get("dispatched_by") or "")
    return by if "@" in by else None


async def whom_to_tell(db: Any, job: Mapping[str, Any] | None) -> str | None:
    """Whom to tell about a job (``started_by`` of ``job.paused``, ``job.completed``, ``job.failed`` and
    ``agent.question``): the address it was started by; for a job a user without a verified address started
    (``user:<id>``), the address of the person an admin linked to that user, else the user's own once it is verified.
    Read when the event is built, so linking a person reaches their jobs already started. A disabled user or person
    is told nothing, and a key or a trigger is nobody to message."""
    by = str((job or {}).get("dispatched_by") or "")
    if not by.startswith(USER_PREFIX) or db is None:
        return person_who_started(job)
    from embry0.storage.repositories.people import PeopleRepository
    from embry0.storage.repositories.users import UsersRepository

    user_id = by.removeprefix(USER_PREFIX)
    try:
        user = await UsersRepository(db).get(user_id)
        if user is None or user.disabled:
            return None
        person = await PeopleRepository(db).by_user(user_id)
    except Exception:  # noqa: BLE001 - an event is sent whoever it names; a read that failed names no one
        logger.warning("job_starter_unread", user_id=user_id, exc_info=True)
        return None
    if person is not None and person.disabled:
        return None
    if person is not None and person.email:
        return str(person.email)
    return str(user.email) if user.email_verified and user.email else None
