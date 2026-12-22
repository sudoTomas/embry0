"""Who may answer what: one person rule for every caller (question cards, spec 2026-12-10, D6 and section 15).

The dashboard, a key, the chat relay, a forge comment, Telegram and, from step 3c, a card all answer through the
same rule, judged on the person behind the caller (:class:`Answerer`):

- **An agent's question, a pause, or stopping the job** (a job's): the person who started the job, an owner of its
  repository, or an admin. A job whose starter embry0 cannot name (the watcher's, the scout's, a key's, or a forge
  login or an address no person or user has) is also any person's of the job's organization (one who owns a
  repository of it, by its ``owners`` preference or an area's owners) while the organization sends such cards to a
  group (``question_cards.group``, set for the deployment or the organization); a user with no person is not one.
- **A merge approval:** the repository's named approvers (``question_cards.merge_approvers``) when it names any,
  else an owner of its repository; an admin; and the person its decision was handed to.

A disabled user or person answers nothing. An owner is a person holding one of the logins the repository's own
owners name (its ``owners`` preference, or its area's for a job in an area); ``CODEOWNERS`` is not read here.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

import structlog

from embry0.forge_logins import LOGIN_PATTERNS
from embry0.orchestration.dispatch_actors import USER_PREFIX
from embry0.services.job_starters import whom_to_tell
from embry0.services.owner_people import Directory, directory_of, email_key
from embry0.storage.repositories.jobs import job_repository

logger = structlog.get_logger(__name__)

#: How a user whose address is not verified is recorded as having acted (``embry0.api.deps.own_actor``).
USER_ACTOR = USER_PREFIX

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
    #: Their own address, as :func:`email_key` compares it ("" for none): how a hand-off names whom it is for.
    email: str = ""
    admin: bool = False
    disabled: bool = False
    #: A person, or a user, embry0 knows: the one condition a job no person started asks of a group's member.
    known: bool = False
    #: Their users row, when they have one: whose a job started as ``user:<id>`` is.
    user_id: str = ""

    def emails(self) -> set[str]:
        """Their addresses, their own and their people's, as :func:`email_key` compares them; never ""."""
        found = {key for p in self.people if (key := email_key(getattr(p, "email", None)))}
        return found | ({key} if (key := email_key(self.email)) else set())


async def answerer_of(
    state: Any, *, actor: str, email: str | None, account: Any, admin: bool, address_verified: bool
) -> Answerer:
    """Who answers, by their ``account`` (their users row, or None) and ``email``: the people they are, an admin by
    ``admin`` or their account's tier, and disabled when the account or any of the people is.

    ``email`` is theirs only when ``address_verified``: the identity provider verified it at the account's last
    sign-in, or the relay verified it. An address that is not verified names no person and is not the answerer's
    own, so it reaches nothing addressed to it; what they do is theirs as their user (``user:<id>``). The person an
    admin linked to the account (its ``user_id``) is theirs either way."""
    directory = await directory_of(state, ())
    people = tuple(directory.claimants(email if address_verified else None, getattr(account, "id", None)))
    own = email_key(email) if address_verified else ""
    disabled = bool(getattr(account, "disabled", False)) or any(p.disabled for p in people)
    admin = admin or (account is not None and getattr(account, "tier", "") == "admin")
    return Answerer(
        actor=actor,
        people=people,
        email=own,
        admin=admin and not disabled,
        disabled=disabled,
        known=bool(people) or account is not None,
        user_id=str(getattr(account, "id", "") or ""),
    )


async def person_answerer(state: Any, email: str) -> Answerer:
    """The person an address names (the chat relay's, once it verified who pressed): that person, and their user's
    tier. An address :func:`email_key` cannot compare (blank, or not ASCII) names no one, and the user is the one
    whose own address it is, verified: a row holding it unverified is no one's, and its state is not the person's."""
    if not email_key(email):
        return Answerer(actor=email)
    users = getattr(state, "users_repo", None)
    user = await users.get_verified_by_email(email_key(email)) if users is not None else None
    # The relay verified the address it names: it names the person with it.
    return await answerer_of(state, actor=email, email=email, account=user, admin=False, address_verified=True)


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
    return Answerer(
        actor=actor,
        people=(person,),
        email=email_key(person.email),
        admin=admin,
        disabled=disabled,
        known=True,
        user_id=str(person.user_id or ""),
    )


@dataclass(frozen=True)
class Starter:
    """Who started a job, as far as embry0 can name them: the people (``people``), the user (``user_id``) when a
    user whose address is not verified started it as ``user:<id>``, and whether anyone is named at all (``named``:
    a person, or a user, whose address or id started it)."""

    people: tuple[Any, ...] = ()
    named: bool = False
    user_id: str = ""


async def starter_of(state: Any, directory: Directory, job: Mapping[str, Any]) -> Starter:
    """Who started ``job``, by what it was dispatched by: an address names the person with it, the person standing
    for the user whose verified address it is, and that user; ``user:<id>`` (a user whose address is not verified)
    that user and the person standing for them; a forge login (``<forge>:<login>``, or bare on the job's
    repository's forge) the person holding it. A key, the watcher, the scout and every other actor of embry0's
    start a job as nobody, and so do a login no person holds and an address no person or verified user has."""
    by = str(job.get("dispatched_by") or "").strip()
    if not by:
        return Starter()
    users = getattr(state, "users_repo", None)
    if by.startswith(USER_ACTOR):
        user = await users.get(by.removeprefix(USER_ACTOR)) if users is not None else None
        if user is None:
            return Starter()
        linked = directory.by_user(user.id)
        return Starter(people=(linked,) if linked is not None else (), named=True, user_id=str(user.id))
    if "@" in by:
        address = email_key(by)
        if not address:
            return Starter()  # not an address embry0 compares (not ASCII): no one's
        user = await users.get_verified_by_email(address) if users is not None else None
        people = tuple(directory.claimants(address, getattr(user, "id", None)))
        return Starter(people=people, named=bool(people) or user is not None)
    named, colon, _login = by.partition(":")
    if colon and named.strip().lower() not in LOGIN_PATTERNS:
        return Starter()  # embry0:…, key:…, linear:…: no forge login
    holder = directory.holder(job_repository(job), by)
    return Starter(people=(holder,), named=True) if holder is not None else Starter()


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


async def owns_in_organization(state: Any, people: Iterable[Any], repo: str | None) -> bool:
    """Whether one of ``people`` owns a repository of ``repo``'s organization: is named by that repository's
    ``owners`` preference, or by one of its areas' owners. What makes a person one of an organization's, for the
    group that answers its jobs with no named starter."""
    from embry0.settings.scope import organization_of

    mine = [p for p in people if not p.disabled]
    if not repo or not mine:
        return False
    organization = organization_of(repo)
    owned: dict[str, list[str]] = {}
    proposals = getattr(state, "proposals_repo", None)
    if proposals is not None:
        for name, owners in (await proposals.owners()).items():
            if organization_of(name) == organization:
                owned.setdefault(name, []).extend(owners)
    store = getattr(state, "areas", None)
    if store is not None:
        names = [name for name in await store.repos() if organization_of(name) == organization]
        for name, areas in (await store.areas_of(names)).items():
            for area in areas:
                owned.setdefault(name, []).extend(str(o) for o in area.owners or ())
    if not owned:
        return False
    directory = await directory_of(state, owned)
    return any(_owns(directory, mine, name, owners) for name, owners in owned.items())


async def unowned_group(state: Any, repo: str | None) -> str:
    """The group the cards of a job with no starter embry0 can name go to, for ``repo``'s organization:
    ``question_cards.group``, set for the deployment or the organization; "" for none."""
    from embry0.settings.scope import organization_of
    from embry0.settings.sections.question_cards import QUESTION_CARDS

    store = getattr(state, "settings", None)
    if store is None:
        return ""
    owner = organization_of(repo) if repo else None
    return str((await store.snapshot()).scoped(QUESTION_CARDS).owner(owner).group or "")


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
    starter = await starter_of(state, directory, job)
    by = str(job.get("dispatched_by") or "").strip()
    if (
        any(p.id in mine for p in starter.people)
        or (starter.user_id and starter.user_id == answerer.user_id)
        or ("@" in by and email_key(by) in answerer.emails())
    ):
        return None  # whoever started it: their person, their user, or their verified address
    if _owns(directory, answerer.people, repo, await owners_of_job(state, job)):
        return None
    if (
        not starter.named
        and await unowned_group(state, repo)
        and await owns_in_organization(state, answerer.people, repo)
    ):
        # a job whose starter embry0 cannot name, while its organization sends such cards to a group: any person of
        # the organization's, one who owns a repository of it
        return None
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
    return held is not None and email_key(held.get("to_email")) in answerer.emails()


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
        wanted = {key for n in named if (key := email_key(n))}  # person ids are ASCII, so they compare the same
        for person in answerer.people:
            if not person.disabled and (person.id.lower() in wanted or email_key(person.email) in wanted):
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


#: A finished job's decision, which carries its merge: ``done:<job_id>``.
DONE_PREFIX = "done:"


def merge_of_decision(decision: Mapping[str, Any]) -> dict[str, Any] | None:
    """The merge ``decision`` carries, as :func:`merge_refusal` reads one: a finished job's (``done:<job_id>``),
    with its repository and area; None for any other decision."""
    decision_id = str(decision.get("id") or "")
    if not decision_id.startswith(DONE_PREFIX):
        return None
    return {"job_id": decision_id.removeprefix(DONE_PREFIX), "repo": decision.get("repo"), "area": decision.get("area")}


async def handoff_refusal(state: Any, sender: Answerer, decision: Mapping[str, Any]) -> str | None:
    """Why ``sender`` may not hand ``decision`` to someone; None when they may. A finished job's decision carries its
    merge, which the person it is handed to then decides (:func:`merge_refusal`), so only someone who may decide
    that merge hands it on. Any other decision is left to its own gates."""
    merge = merge_of_decision(decision)
    if merge is None:
        return None
    return await merge_refusal(state, sender, merge)


@dataclass(frozen=True)
class CloseGate:
    """Whether the forge account ``login`` that closed an issue may end each of its jobs' waits: a closed issue's
    waiting or paused job is stopped (#518, #521), which the job rule gives to its starter, an owner or an admin
    (:func:`job_refusal`), judged on the person holding that login. A wait it may not end is kept and logged
    (``issue_close_wait_kept``): the job's own people stop it. A close that names no account ends none. Compared by
    the account, so two deliveries of one close carry equal gates."""

    state: Any = field(repr=False)
    forge: str
    login: str

    async def __call__(self, job: Mapping[str, Any]) -> bool:
        refusal: str | None = NOBODY
        if self.login:
            answerer = await forge_answerer(self.state, job_repository(job), self.forge, self.login)
            refusal = await job_refusal(self.state, answerer, job)
        if refusal is not None:
            closer = f"{self.forge}:{self.login}" if self.login else None  # a close that names no account
            logger.info("issue_close_wait_kept", job_id=job.get("job_id"), closer=closer, reason=refusal)
            # The job's people are told: the job keeps waiting, its answers are refused while its issue is closed
            # (answer_recorder.ended_issue_takes_no_answer), and they stop it or start again.
            notifier = getattr(self.state, "webhook_notifier", None)
            if notifier is not None:
                notifier.emit_soon(
                    "job.close_kept",
                    {
                        "job_id": job.get("job_id"),
                        "issue_id": job.get("issue_id"),
                        "repo": job_repository(job),
                        "closed_by": closer,
                        # As the other job events carry it: the address the job was started by, else null.
                        "started_by": await whom_to_tell(getattr(self.state, "db", None), job),
                    },
                )
        return refusal is None


def close_gate(state: Any, forge: str, login: str) -> CloseGate:
    """The :class:`CloseGate` of a close by ``login`` on ``forge``."""
    return CloseGate(state=state, forge=forge, login=login)
