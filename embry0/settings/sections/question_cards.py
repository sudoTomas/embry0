"""The ``question_cards`` section: which questions embry0 sends people as interactive chat cards, and where.

embry0 asks people things (an agent's question, a pause, a merge approval, an
offer of work). A question card carries one of them to a chat as a card with
buttons, a text box and facts (spec 2026-12-10, question cards). An operator
writes::

    question_cards:
      enabled: true            # the master switch: while false nothing is sent
      dry_run: true            # build and store each card, and log it; send nothing
      pauses: true             # one switch per tier
      merge_approvals: true
      approval_group: approvers  # a chat_conversations row's name

Each tier is its own top-level key, never one object, because a layer
replaces a field whole: an organization that turns pauses on must not restate
the other tiers (spec 2026-10-29, L2). Every tier is off until an operator
turns it on.

The deployment's ``enabled`` is required for any tier: while it is off, no
tier is on anywhere, whatever a layer sets. With it on, the deployment's
document, an organization's layer or a repository's layer turns a tier on or
off for its own scope, so a tier can be turned on for one repository first.
A tier is read only through :meth:`QuestionCardsSettings.tier_on`, which
applies the master switch: reading the field itself is refused, so no reader
can skip the switch. The document, the API and the layers read the stored
keys as usual (``model_dump``).

``group`` and ``approval_group`` name a row of ``chat_conversations`` (the
name an admin gave a chat the bot was added to), never a platform's own id.
"""

from __future__ import annotations

import re
from typing import Any, Final, Literal, get_args

from pydantic import Field, field_validator

from embry0.settings.registry import Section, SectionModel

#: An interactive channel embry0 can send cards through.
Channel = Literal["teams"]
#: Every such channel, in the order the section offers them.
CHANNELS: Final[tuple[Channel, ...]] = get_args(Channel)
#: A tier of cards: what kind of question a switch of this section turns on.
Tier = Literal["agent_questions", "pauses", "merge_approvals", "offers"]
#: Every tier, in the section's order.
TIERS: Final[tuple[Tier, ...]] = get_args(Tier)
#: The form of a chat's name, as ``chat_conversations.name`` holds it (migration 167).
GROUP_NAME_PATTERN: Final = r"^[A-Za-z0-9_.-]*$"
#: The longest a chat's name may be.
GROUP_NAME_MAX: Final = 64
#: The most named approvers one repository has.
MERGE_APPROVERS_MAX: Final = 50
#: A person's id, as the people repository makes it.
PERSON_ID: Final = re.compile(r"per-[0-9a-f]{12}")
#: An address: something, an @, a domain with a dot; no blanks. Who it is, is read from the people at decision time.
EMAIL: Final = re.compile(r"[^@\s]{1,200}@[^@\s.]+(\.[^@\s.]+)+")
#: Why reading a tier's field is refused.
_TIER_READ: Final = "question_cards.{name} is read with tier_on({name!r}), under the master switch"
#: The longest an hours key may be: a year.
_MAX_HOURS: Final = 8760


class QuestionCardsSettings(SectionModel):
    enabled: bool = Field(
        default=False,
        description=(
            "The master switch. While false no card is sent and every tier below reads as off, whatever a layer "
            "sets; cards already queued wait."
        ),
    )
    dry_run: bool = Field(
        default=False,
        description="Build and store each card, and log it, but send nothing: its card is stored as dry_run.",
    )
    channels: tuple[Channel, ...] = Field(
        default=("teams",),
        min_length=1,
        description="The interactive channels cards go through, in order of preference. teams is the one there is.",
    )
    agent_questions: bool = Field(
        default=False,
        description="Send a card for each blocking question an agent asks a person (ask_user).",
    )
    pauses: bool = Field(default=False, description="Send a card for each job that pauses for a person's choice.")
    merge_approvals: bool = Field(default=False, description="Send a card for each merge approval embry0 asks for.")
    offers: bool = Field(
        default=False,
        description="Send a card for each ask the ask loop finds due: work on offer, and finished work to review.",
    )
    group: str = Field(
        default="",
        max_length=GROUP_NAME_MAX,
        pattern=GROUP_NAME_PATTERN,
        description=(
            "The name of the chat that takes the blocking cards of a job with no known starter (the watcher's, "
            "the scout's, a key's, or one a forge login or an address nobody has started). While it is set, any "
            "person of the organization (one who owns a repository of it, by its owners preference or an area) "
            "may also answer or stop such a job, besides its owners and an admin. Empty: those cards are sent to "
            "nobody and wait on the dashboard."
        ),
    )
    approval_group: str = Field(
        default="",
        max_length=GROUP_NAME_MAX,
        pattern=GROUP_NAME_PATTERN,
        description=(
            "The name of the chat merge approvals go to, where the repository's named approvers answer them. "
            "Empty: each goes as a direct card to the pull request's owner."
        ),
    )
    merge_approvers: tuple[str, ...] = Field(
        default=(),
        max_length=MERGE_APPROVERS_MAX,
        description=(
            "The people who decide this repository's merge approvals, each by person id (per-…) or email. Empty: "
            "an owner of the repository decides. An admin, and the person a merge's decision is handed to, decide "
            "either way."
        ),
    )
    send_blocking_outside_hours: bool = Field(
        default=True,
        description=(
            "Send a blocking card (an agent's question, a pause, a merge approval) at once, whatever the hour. "
            "False: it waits for its recipient's working hours."
        ),
    )
    remind_hours: float = Field(
        default=24.0,
        gt=0,
        le=_MAX_HOURS,
        description="Hours a card waits unanswered before its one reminder, which is sent in working hours.",
    )
    images: bool = Field(
        default=False,
        description=(
            "Attach the QA run's screenshots to this repository's cards. Anyone holding an image's address can "
            "open it until it expires or is revoked, so turn it on only where the screenshots may be shown so."
        ),
    )
    image_ttl_hours: float = Field(
        default=48.0,
        gt=0,
        le=_MAX_HOURS,
        description="How long a card image's address works, never longer than its card does.",
    )
    max_cards_per_person_per_hour: int = Field(
        default=10,
        ge=1,
        description=(
            "The most cards one person is sent in any hour, across every tier. Offers wait before blocking cards do."
        ),
    )

    @field_validator("merge_approvers")
    @classmethod
    def _merge_approvers(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        cleaned = tuple(v.strip() for v in value)
        for entry in cleaned:
            if not (PERSON_ID.fullmatch(entry) or EMAIL.fullmatch(entry)):
                raise ValueError(f"name each approver by person id (per-…) or email, not {entry[:80]!r}")
        if len({v.lower() for v in cleaned}) != len(cleaned):
            raise ValueError("name each approver once")
        return cleaned

    @field_validator("channels")
    @classmethod
    def _channels(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if len(set(value)) != len(value):
            raise ValueError("name each channel once")
        return value

    def __getattribute__(self, name: str) -> Any:
        # A tier read on its own would skip the master switch: tier_on() is its one reading.
        if name in TIERS:
            raise AttributeError(_TIER_READ.format(name=name))
        return super().__getattribute__(name)

    def __getattr__(self, name: str) -> Any:
        # Python calls this once __getattribute__ refuses; pydantic's own would replace the refusal's words.
        if name in TIERS:
            raise AttributeError(_TIER_READ.format(name=name))
        return super().__getattr__(name)  # type: ignore[misc]

    def tier_on(self, tier: Tier) -> bool:
        """Whether cards of ``tier`` are sent as these values read: the master switch on, and the tier on.

        ``enabled`` is the deployment's alone, so for one repository's values (``PerRepository.repo``) this is
        its tier, as its organization's and its own layer set it, under the deployment's switch.
        """
        if tier not in TIERS:
            raise ValueError(f"{tier!r} is not a tier of question cards: {', '.join(TIERS)}")
        return bool(self.enabled) and bool(self.__dict__[tier])


QUESTION_CARDS = Section(
    name="question_cards",
    model=QuestionCardsSettings,
    summary=(
        "Which questions embry0 sends people as interactive chat cards, and where. No tier sends a card yet: each "
        "takes effect with the release that builds it (the question cards spec, section 18)."
    ),
    # The master switch, dry run, the channels, how long an image works and
    # the per-person ceiling are the deployment's: they bound what the one bot
    # sends. An organization may choose its tiers, its chats, its pacing; a
    # repository its blocking tiers, its pacing and whether its screenshots
    # are shown. Offers are paced by the ask loop, which reads an
    # organization's layer and no repository's (asks).
    org_keys=frozenset(
        {
            "agent_questions",
            "pauses",
            "merge_approvals",
            "offers",
            "group",
            "approval_group",
            "send_blocking_outside_hours",
            "remind_hours",
        }
    ),
    repo_keys=frozenset(
        {
            "agent_questions",
            "pauses",
            "merge_approvals",
            "merge_approvers",
            "send_blocking_outside_hours",
            "remind_hours",
            "images",
        }
    ),
)
