"""Who may answer what: one person rule for every caller (question cards, spec 2026-12-10, D6 and section 15).

The dashboard, a key, the chat relay, a forge comment, Telegram and, from step 3c, a card all answer through the
same rule, judged on the person behind the caller (:class:`Answerer`):

- **An agent's question or a pause** (a job's): the person who started the job, an owner of its repository, or an
  admin. A job no person started (the watcher's, the scout's, a webhook's or a key's) is anyone's embry0 knows while
  the deployment sends such decisions to a group (``asks.unowned_group``); otherwise its owners' or an admin's.
- **A merge approval:** the repository's named approvers (``question_cards.merge_approvers``) when it names any,
  else an owner of its repository; an admin; and the person its decision was handed to.

A disabled user or person answers nothing. An owner is a person holding one of the logins the repository's own
owners name (its ``owners`` preference, or its area's for a job in an area); ``CODEOWNERS`` is not read here.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from embry0.forge_logins import LOGIN_PATTERNS
from embry0.services.owner_people import Directory, directory_of
from embry0.storage.repositories.jobs import job_repository

#: What a refused answer says, for the job rule and the merge rule.
NOT_THEIR_JOB = "it is not theirs to answer: the person who started the job, an owner of its repository, or an admin"
NOT_AN_APPROVER = "it is not theirs to decide: one of the repository's named approvers, or an admin"
NOT_THEIR_MERGE = "it is not theirs to decide: an owner of the repository, the person it was handed to, or an admin"
DISABLED = "a disabled user or person answers nothing"
NOBODY = "nobody embry0 knows answered: a key with no user, or a chat that names no person"


@dataclass(frozen=True)
class Answerer:
    """Who is answering, as the rule sees them: the actor recorded, the people they are, and whether they are an
    admin, disabled, or anyone embry0 knows at all."""

    #: Recorded as who answered (``answered_by``, ``decided_by``, the audit row's actor).
    actor: str
    people: tuple[Any, ...] = ()
    #: Their own address, when they have one: how a hand-off names whom it is for.
    email: str = ""
    admin: bool = False
    disabled: bool = False
    #: A person, or a user, embry0 knows: the one condition a job no person started asks of a group's member.
    known: bool = False

    def emails(self) -> set[str]:
        found = {str(p.email).lower() for p in self.people if getattr(p, "email", None)}
        return found | ({self.email.lower()} if self.email else set())


async def answerer_of(state: Any, *, actor: str, email: str | None, account: Any, admin: bool) -> Answerer:
    """Who answers, by their ``account`` (their users row, or None) and ``email``: the people they are, an admin by
    ``admin`` or their account's tier, and disabled when the account or any of the people is."""
    directory = await directory_of(state, ())
    people = tuple(directory.claimants(email, getattr(account, "id", None)))
    disabled = bool(getattr(account, "disabled", False)) or any(p.disabled for p in people)
    admin = admin or (account is not None and getattr(account, "tier", "") == "admin")
    return Answerer(
        actor=actor,
        people=people,
        email=(email or "").strip().lower(),
        admin=admin and not disabled,
        disabled=disabled,
        known=bool(people) or account is not None,
    )


async def person_answerer(state: Any, email: str) -> Answerer:
    """The person an address names (the chat relay's, once it verified who pressed): that person, and their user's
    tier."""
    users = getattr(state, "users_repo", None)
    user = await users.get_by_email(email) if users is not None else None
    return await answerer_of(state, actor=email, email=email, account=user, admin=False)


async def forge_answerer(state: Any, repo: str | None, forge: str, login: str) -> Answerer:
    """The person holding the forge login ``login`` (a comment's author), recorded as ``<forge>:<login>``."""
    directory = await directory_of(state, [repo])
    person = directory.holder(repo, f"{forge}:{login}")
    actor = f"{forge}:{login}"
    if person is None:
        return Answerer(actor=actor)
    users = getattr(state, "users_repo", None)
    user = await users.get(person.user_id) if users is not None and person.user_id else None
    disabled = person.disabled or bool(getattr(user, "disabled", False))
    admin = user is not None and getattr(user, "tier", "") == "admin" and not disabled
    return Answerer(actor=actor, people=(person,), email=person.email or "", admin=admin, disabled=disabled, known=True)


async def starters_of(state: Any, directory: Directory, job: Mapping[str, Any]) -> tuple[Any, ...]:
    """The people who started ``job``, by what it was dispatched by: an address names the person with it and the
    person standing for the user signed in with it; a forge login (``<forge>:<login>``, or bare on the job's
    repository's forge) the person holding it. A key, the watcher, the scout and every other actor of embry0's
    start a job as nobody."""
    by = str(job.get("dispatched_by") or "").strip()
    if not by:
        return ()
    if "@" in by:
        users = getattr(state, "users_repo", None)
        user = await users.get_by_email(by) if users is not None else None
        return tuple(directory.claimants(by, getattr(user, "id", None)))
    named, colon, _login = by.partition(":")
    if colon and named.strip().lower() not in LOGIN_PATTERNS:
        return ()  # embry0:…, key:…, linear:…: no forge login
    holder = directory.holder(job_repository(job), by)
    return (holder,) if holder is not None else ()


async def owners_of_job(state: Any, job: Mapping[str, Any]) -> list[str]:
    """The logins that own ``job``'s work: its area's when the job is in an area that names owners, else its
    repository's ``owners`` preference. Not ``CODEOWNERS``."""
    repo = str(job_repository(job) or "").lower()
    if not repo:
        return []
    area = job.get("area")
    store = getattr(state, "areas", None)
    if area and store is not None:
        for found in (await store.areas_of({repo})).get(repo, []):
            if found.name == area and found.owners:
                return [str(o) for o in found.owners]
    proposals = getattr(state, "proposals_repo", None)
    if proposals is None:
        return []
    return list((await proposals.owners()).get(repo, []))


def _owns(directory: Directory, people: Iterable[Any], repo: str | None, owners: Sequence[str]) -> bool:
    decision = {"repo": repo, "owners": list(owners)}
    return any(directory.owns(p, decision) for p in people)


async def _unowned_group(state: Any) -> bool:
    from embry0.settings.sections.asks import ASKS

    store = getattr(state, "settings", None)
    if store is None:
        return False
    return bool((await store.snapshot()).scoped(ASKS).deployment().unowned_group)


async def job_refusal(state: Any, answerer: Answerer, job: Mapping[str, Any]) -> str | None:
    """Why ``answerer`` may not answer ``job``'s question or pause; None when they may (the module's rule)."""
    if answerer.disabled:
        return DISABLED
    if answerer.admin:
        return None
    if not answerer.people and not answerer.known:
        return NOBODY
    repo = job_repository(job)
    directory = await directory_of(state, [repo])
    mine = {p.id for p in answerer.people if not p.disabled}
    starters = await starters_of(state, directory, job)
    by = str(job.get("dispatched_by") or "").strip().lower()
    if any(p.id in mine for p in starters) or ("@" in by and by in answerer.emails()):
        return None  # whoever started it: their person, or their address when they have no person
    if _owns(directory, answerer.people, repo, await owners_of_job(state, job)):
        return None
    if not starters and "@" not in by and await _unowned_group(state):
        return None  # a job no person started, while such decisions go to a group
    return NOT_THEIR_JOB


async def merge_approvers(state: Any, repo: str | None) -> tuple[str, ...]:
    """The repository's named approvers (``question_cards.merge_approvers``): person ids or addresses."""
    from embry0.settings.sections.question_cards import QUESTION_CARDS

    store = getattr(state, "settings", None)
    if store is None:
        return ()
    return tuple((await store.snapshot()).scoped(QUESTION_CARDS).repo(repo).merge_approvers)


async def _holds_handoff(state: Any, answerer: Answerer, approval: Mapping[str, Any]) -> bool:
    """Whether the merge's decision is handed to ``answerer``: its quest's open hand-off names them."""
    repo = getattr(state, "handoffs_repo", None)
    job_id = approval.get("job_id")
    if repo is None or not job_id:
        return False
    decision_id = f"done:{job_id}"
    held = (await repo.open_for([decision_id])).get(decision_id)
    return held is not None and str(held.get("to_email") or "").lower() in answerer.emails()


async def merge_refusal(state: Any, answerer: Answerer, approval: Mapping[str, Any]) -> str | None:
    """Why ``answerer`` may not decide the merge approval ``approval``; None when they may (the module's rule)."""
    if answerer.disabled:
        return DISABLED
    if answerer.admin:
        return None
    if await _holds_handoff(state, answerer, approval):
        return None
    if not answerer.people and not answerer.known:
        return NOBODY
    repo = approval.get("repo")
    named = await merge_approvers(state, repo)
    if named:
        wanted = {n.strip().lower() for n in named}
        for person in answerer.people:
            if not person.disabled and (person.id.lower() in wanted or (person.email or "").lower() in wanted):
                return None
        return NOT_AN_APPROVER
    directory = await directory_of(state, [repo])
    job = {"repo": repo, "area": approval.get("area")}
    jobs = getattr(state, "jobs_repo", None)
    if approval.get("job_id") and jobs is not None:
        job = dict(await jobs.get(str(approval["job_id"])) or job)
    if _owns(directory, answerer.people, repo, await owners_of_job(state, job)):
        return None
    return NOT_THEIR_MERGE
