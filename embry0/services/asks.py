"""Asks (spec 2026-10-27): one message to one person about one decision, tracked until answered.

embry0 decides who is asked about what, and when; a chat assistant only
renders and sends (``GET /asks/due``), reports it sent, and passes a button
press back (``POST /asks/answer``). No model turns a reply into an answer.

- **Who.** The person an open hand-off went to, and only them while it is
  open; else each owner of the decision, as the people's directory names them
  (:mod:`embry0.services.owner_people`): a person by their email, else as
  ``<forge>:<login>``. A quest on offer a chat does not ask (``held``) is
  asked of nobody.
- **When.** Within working hours, the person's own where they set them,
  field by field, else their organization's; one reminder after ``remind_hours``
  unanswered; expired ``expire_days`` after it was sent, which answers
  nothing. An ask that waits in the queue, behind its person's limit or for
  working hours, was never sent and does not expire (#295); one the feed
  handed out that was never reported sent expires ``expire_days`` after it
  was handed out, and its person may be asked again ``expire_days`` later.
- **How many.** A person holds ``max_open_per_person`` unanswered asks at once;
  the rest wait, worst first. A hand-off does not wait: someone chose this
  person, and behind the rest of their list it might never be seen.
- **Codes.** One per decision, from its id, lengthened on a collision and
  never given to another decision, so a late answer cannot land on the wrong
  quest.

The policy is the ``asks`` section of the settings document
(:mod:`embry0.settings.sections.asks`), read by the loop every tick and by
the feed on every request. An organization's layer may set when and how often
its people are asked about its decisions, so each ask is held to the values of
its decision's organization (:class:`AskPolicy`); :func:`ask_settings` turns
them into the forms used here, so this module stays pure.
"""

from __future__ import annotations

import base64
import hashlib
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, time, timedelta
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

from embry0.settings.layers import PerRepository
from embry0.settings.scope import organization_of
from embry0.settings.sections.asks import AsksSettings, parse_hours, parse_weekdays

if TYPE_CHECKING:
    from embry0.services.owner_people import Directory

#: Who an owner of a decision in a repository is asked as (``Directory.recipient``): a key, or None for nobody.
RecipientOf = Callable[[str | None, Any], str | None]

#: The states of an ask still waiting on its person.
LIVE = ("queued", "sent", "reminded")


@dataclass(frozen=True)
class AskSettings:
    """The ``asks`` section of the settings document, read into the forms the functions below use.

    No defaults here: the section's model is their only home (:func:`ask_settings`).
    """

    enabled: bool
    #: Working hours, ``(start, end)`` in ``timezone``, on ``weekdays``.
    hours: tuple[int, int]
    #: Weekday numbers, Monday 0.
    weekdays: frozenset[int]
    timezone: str
    remind_hours: float
    expire_days: float
    tick_seconds: float
    #: Unanswered asks one person holds at once about one organization's decisions; the next is
    #: sent as one is answered or expires.
    max_open_per_person: int


def ask_settings(section: AsksSettings) -> AskSettings:
    """The section as the functions here read it.

    The section refused every value that does not read when it was written,
    and a stored value the code no longer accepts reads as its default, so
    nothing here falls back: a value that still does not read raises.
    """
    return AskSettings(
        enabled=section.enabled,
        hours=parse_hours(section.hours),
        weekdays=parse_weekdays(section.weekdays),
        timezone=section.timezone,
        remind_hours=section.remind_hours,
        expire_days=section.expire_days,
        tick_seconds=section.tick_seconds,
        max_open_per_person=section.max_open_per_person,
    )


class AskPolicy:
    """The ``asks`` section of one settings snapshot, as each decision's asks are held to it.

    An ask follows its decision's organization: the values that
    organization's layer sets, and the deployment's for the rest. An ask
    about a decision with no repository, or one not among ``decisions``,
    follows the deployment's. Each repository is resolved once, in memory, so
    a tick or a feed over many decisions reads nothing more.

    Its working hours are its person's where they set them (D3 of the
    people spec): their ``timezone``, ``hours`` and ``weekdays`` win field by
    field over the organization's, read from ``directory``. A group, or a
    login no person holds, follows the organization.
    """

    def __init__(
        self,
        section: PerRepository[AsksSettings],
        decisions: Iterable[Mapping[str, Any]],
        directory: Directory | None = None,
    ) -> None:
        self._section = section
        self._directory = directory
        self._for_person: dict[tuple[str, str], AskSettings] = {}
        #: The deployment's values: what an ask about a decision with no repository is held to.
        self.deployment = ask_settings(section.deployment())
        known = list(decisions)
        self._repos = {str(d["id"]): str(d.get("repo") or "") for d in known}
        # As given: handed_to compares them as every address is, never folded past ASCII here first.
        self._handed_to = {str(d["id"]): str((d.get("assigned_to") or {}).get("email") or "") for d in known}
        self._by_repo: dict[str, tuple[str, AskSettings]] = {}

    def _of(self, decision_id: str) -> tuple[str, AskSettings]:
        repo = self._repos.get(decision_id, "")
        if not repo:
            return "", self.deployment
        found = self._by_repo.get(repo)
        if found is None:
            found = self._by_repo[repo] = (organization_of(repo), ask_settings(self._section.repo(repo)))
        return found

    def settings(self, decision_id: str, recipient: str = "") -> AskSettings:
        """The values an ask about ``decision_id`` is held to; for ``recipient``, with their own working hours."""
        organization = self._of(decision_id)[1]
        person = self._directory.of_recipient(recipient) if self._directory is not None and recipient else None
        if person is None or not (person.timezone or person.hours or person.weekdays):
            return organization
        key = (decision_id, recipient.lower())
        found = self._for_person.get(key)
        if found is None:
            found = self._for_person[key] = replace(
                organization,
                timezone=person.timezone or organization.timezone,
                hours=parse_hours(person.hours) if person.hours else organization.hours,
                weekdays=parse_weekdays(person.weekdays) if person.weekdays else organization.weekdays,
            )
        return found

    def organization(self, decision_id: str) -> str:
        """The organization whose ``max_open_per_person`` an ask about ``decision_id`` counts against;
        empty for a decision with no repository, or one not among the decisions."""
        return self._of(decision_id)[0]

    def handed_to(self, decision_id: str, person: str) -> bool:
        """Whether an open hand-off gave ``decision_id`` to ``person``, their addresses compared as every address is
        (``email_key``: an address that is not ASCII names no one)."""
        from embry0.services.owner_people import email_key

        key = email_key(person)
        return bool(key) and email_key(self._handed_to.get(decision_id)) == key


def next_working_time(now: datetime, s: AskSettings) -> datetime:
    """``now`` when it is within working hours, else the next start of them."""
    tz = ZoneInfo(s.timezone)
    local = now.astimezone(tz)
    start, end = s.hours
    for offset in range(8):
        day = (local + timedelta(days=offset)).date()
        if day.weekday() not in s.weekdays:
            continue
        opens = datetime.combine(day, time(start), tz)
        closes = datetime.combine(day, time(0), tz) + timedelta(hours=end)
        if offset == 0 and opens <= local < closes:
            return now
        if local < opens:
            return opens.astimezone(now.tzinfo)
    return now


def working(now: datetime, s: AskSettings) -> bool:
    """Whether ``now`` is within the working hours of ``s``."""
    return next_working_time(now, s) == now


def code_candidates(decision_id: str) -> list[str]:
    """Every code :func:`code_for` may give the decision, shortest first: four letters from its id, then each longer.

    So whether a code is taken need only be asked of these, never of every code stored.
    """
    digest = base64.b32encode(hashlib.sha256(decision_id.encode()).digest()).decode().rstrip("=")
    letters = "".join(c for c in digest if c.isalpha())
    return [letters[:size] for size in range(4, len(letters) + 1)]


def code_for(decision_id: str, taken: Collection[str]) -> str:
    """Four letters from the decision's id, lengthened while another decision holds them."""
    for code in code_candidates(decision_id):
        if code not in taken:
            return code
    raise ValueError("no free code")


def recipients(
    decision: Mapping[str, Any],
    recipient_of: RecipientOf,
    *,
    include_held: bool = False,
    unowned_group: str = "",
) -> list[str]:
    """Who is asked about ``decision``: its hand-off's person, else its owners, as ``recipient_of`` names each.

    ``recipient_of`` (``Directory.recipient``) asks a person by their email,
    else as ``<forge>:<login>``, and a login no person holds as
    ``<forge>:<login>`` too: the deployment may know how to reach them, or skip
    them. It names nobody for a disabled person. A decision nobody owns, or
    only disabled people do, goes to ``group:<name>`` when the deployment names
    a group. One held back from a chat is asked of nobody unless
    ``include_held``.
    """
    held_by = (decision.get("assigned_to") or {}).get("email")
    if held_by:
        return [str(held_by).lower()]
    if decision.get("held") and not include_held:
        return []
    out: list[str] = []
    for owner in decision.get("owners") or []:
        who = recipient_of(decision.get("repo"), owner)
        if who is not None and who not in out:
            out.append(who)
    # Nobody to ask: no owner, or only disabled people, who are no owners (people spec, section 3).
    if not out and unowned_group:
        out.append(f"group:{unowned_group.lower()}")
    return out


@dataclass(frozen=True)
class Plan:
    #: (decision id, recipient) pairs to ask.
    ask: list[tuple[str, str]]
    #: Ids of live asks whose decision is answered, moved on, or now someone else's.
    withdraw: list[str]


def plan(
    decisions: Iterable[Mapping[str, Any]],
    live: Sequence[Mapping[str, Any]],
    recipient_of: RecipientOf,
    *,
    include_held: bool = False,
    unowned_group: str = "",
) -> Plan:
    """What changes: the new (decision, person) pairs to ask, and the live asks no longer wanted."""
    # In the decisions' own order (worst first), so the asks queue that way.
    wanted = list(
        dict.fromkeys(
            (str(d["id"]), r)
            for d in decisions
            for r in recipients(d, recipient_of, include_held=include_held, unowned_group=unowned_group)
        )
    )
    have = {(str(a["decision_id"]), str(a["recipient"]).lower()): str(a["id"]) for a in live}
    # Sets built once: a tick reads every open decision (#273), so a comparison per pair must stay linear.
    still = set(wanted)
    return Plan(
        ask=[pair for pair in wanted if pair not in have],
        withdraw=sorted(ask_id for pair, ask_id in have.items() if pair not in still),
    )


def asked_order(decisions: Iterable[Mapping[str, Any]]) -> dict[str, int]:
    """Each decision's place in a person's queue: worst first, what a chat is otherwise spared behind the rest."""
    in_turn = sorted(decisions, key=lambda d: bool(d.get("held")))
    return {str(d["id"]): i for i, d in enumerate(in_turn)}


def release(
    live: Sequence[Mapping[str, Any]],
    order: Mapping[str, int],
    now: datetime,
    policy: AskPolicy,
    shown: Callable[[Mapping[str, Any]], bool] | None = None,
) -> list[tuple[Mapping[str, Any], bool]]:
    """The asks to send now, ``(ask, is_reminder)``: due reminders, then queued ones, worst first.

    Each ask is held to its decision's organization's values (``policy``): a
    reminder goes only within that organization's working hours, and so does a
    queued ask, only while its person holds fewer than that organization's
    ``max_open_per_person`` unanswered asks about its decisions. A person asked
    about two organizations' decisions holds each one's number.

    A hand-off goes past that limit, within working hours, ahead of every other
    queued ask: someone chose this person, and behind the rest of their list it
    might never be seen. Once sent it counts toward the limit like any other.

    ``shown`` says which asks the caller may be handed, every one when None:
    only those are released. Every unanswered ask in ``live`` counts toward
    its person's limit whether it is shown or not, so a caller that sees only
    some of a person's asks never releases one past the limit (#272).

    An ask handed out whose lease still runs (:func:`leased`, #293) is waiting
    for its report: it counts toward its person's limit, and neither it nor
    its reminder is released again. Once its lease lapses unreported it is
    released again before any other ask of its person, so a person is handed
    the same asks again rather than fresh ones past them. On the page, the
    asks never handed out come first, whatever their ranks (#295).
    """

    def counted(a: Mapping[str, Any]) -> tuple[str, str]:
        return str(a["recipient"]).lower(), policy.organization(str(a["decision_id"]))

    def rank(a: Mapping[str, Any]) -> tuple[int, datetime]:
        return order.get(str(a["decision_id"]), 1_000_000), a.get("created_at") or now

    def handed_off(a: Mapping[str, Any]) -> bool:
        return policy.handed_to(str(a["decision_id"]), str(a["recipient"]))

    held: dict[tuple[str, str], int] = {}
    for a in live:
        if a.get("state") in ("sent", "reminded") or (a.get("state") == "queued" and leased(a, now)):
            held[counted(a)] = held.get(counted(a), 0) + 1
    handed = [a for a in live if (shown is None or shown(a)) and not leased(a, now)]
    out: list[tuple[Mapping[str, Any], bool]] = []
    for a in handed:
        s = policy.settings(str(a["decision_id"]), str(a["recipient"]))
        if reminder_due(a, now, s) and working(now, s):
            out.append((a, True))
    queued = [a for a in handed if a.get("state") == "queued" and a["due_at"] <= now]
    picked: list[Mapping[str, Any]] = []
    # Each person's places: hand-offs, then the asks handed out before and unreported, whose leases lapsed.
    for a in sorted(queued, key=lambda a: (not handed_off(a), not _handed_out_before(a), *rank(a))):
        # Outside working hours a queued ask waits, its slot freed or not, for the next working time (#276).
        s = policy.settings(str(a["decision_id"]), str(a["recipient"]))
        key = counted(a)
        if working(now, s) and (handed_off(a) or held.get(key, 0) < s.max_open_per_person):
            picked.append(a)
            held[key] = held.get(key, 0) + 1
    out.extend((a, False) for a in sorted(picked, key=lambda a: (not handed_off(a), _handed_out_before(a), *rank(a))))
    return out


def leased(ask: Mapping[str, Any], now: datetime) -> bool:
    """Whether the feed handed ``ask`` out and its lease still runs: it waits for the assistant that took it to
    report it sent (#293)."""
    until = ask.get("lease_until")
    return isinstance(until, datetime) and until > now


def _handed_out_before(ask: Mapping[str, Any]) -> bool:
    """Whether the feed handed ``ask`` out before and no one reported it sent.

    On the page such an ask goes after every queued ask never handed out,
    whatever their ranks (#295): the asks of people the assistant skips and
    never reports would otherwise fill every page, poll after poll, ahead of
    the fresh ones of people it does reach. Among its own person's asks it
    goes first, once its lease lapsed (#293).
    """
    return ask.get("handed_out_at") is not None


def reminder_due(ask: Mapping[str, Any], now: datetime, s: AskSettings) -> bool:
    return (
        ask.get("state") == "sent"
        and int(ask.get("reminders") or 0) == 0
        and isinstance(ask.get("sent_at"), datetime)
        and now - ask["sent_at"] >= timedelta(hours=s.remind_hours)
    )


def expired(ask: Mapping[str, Any], now: datetime, s: AskSettings) -> bool:
    """Whether ``ask`` is still unanswered ``expire_days`` after it was sent, or, never reported sent, after the
    feed first handed it out (#295).

    Not counted from when it was queued: an ask that never left the queue,
    held back by its person's limit or by working hours, does not expire
    however long it waits. It is withdrawn when its decision closes. One the
    feed handed out that no one reported sent, a recipient the assistant
    cannot reach, would otherwise hold its person's slot for ever.
    """
    since = ask.get("sent_at") or ask.get("handed_out_at")
    return isinstance(since, datetime) and now - since >= timedelta(days=s.expire_days)


def still_kept_from(
    expired_pairs: Mapping[tuple[str, str], datetime | None], now: datetime, policy: AskPolicy
) -> set[tuple[str, str]]:
    """The (decision, person) pairs not to ask again now: those whose ask reached them and expired, and those
    whose ask was handed out, never reported sent, and expired less than ``expire_days`` ago (#295)."""
    return {
        pair
        for pair, since in expired_pairs.items()
        if since is None or now - since < timedelta(days=policy.settings(pair[0]).expire_days)
    }
