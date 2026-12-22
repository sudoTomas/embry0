"""One rule for a name a request body gives for a person.

Some routes record who answered or acted under a name the body carries
(``by``, ``accepted_by``, ``closed_by``), taken only from the relay's own
credential (:func:`embry0.api.answers.named_actor`): the person a chat
assistant's key speaks for. The name is recorded as given, but it may not start
with ``embry0:``, the namespace of embry0's own service actors, nor with
``user:``, the form a user without a verified address is recorded under
(:mod:`embry0.orchestration.dispatch_actors`), so a recorded answer never reads
as one of them, nor names a user as a job's starter.
``trackers.models.actor_of`` holds a tracker payload's sender to the same rule.
"""

from __future__ import annotations

from typing import Annotated

from pydantic import AfterValidator

from embry0.orchestration.dispatch_actors import RESERVED_PREFIX, USER_PREFIX, names_an_actor_form

PERSON_NAME_ERROR = (
    f"a name starting with {RESERVED_PREFIX!r} or {USER_PREFIX!r} is one of embry0's own actors, not a person"
)


def validate_person_name(v: str) -> str:
    """Return ``v`` unchanged, or raise ValueError when it takes the form of an actor embry0 records for itself
    (``embry0:`` or ``user:``, any case, any leading space)."""
    if names_an_actor_form(v):
        raise ValueError(PERSON_NAME_ERROR)
    return v


#: A ``str`` field holding a person's name: refused with a 422 when it names an embry0 actor.
PersonName = Annotated[str, AfterValidator(validate_person_name)]
