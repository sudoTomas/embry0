"""The ``watcher`` section: whether the watcher starts fixes without a person, and what it need not analyse.

Each watched stack is a row (``watcher_stacks``, #378) whose settings hold
only what differs from the deployment. For the keys of this section the
deployment's value is the section's (#738): an operator writes::

    watcher:
      auto_accept: false                # true: a stack's drafts that clear the bar below start a fix
      auto_accept_after_hours: 24       # how long a draft waits first, so a person can cancel it
      auto_accept_min_severity: high    # low, medium, high or critical
      auto_accept_min_occurrences: 10   # how often its signature must have been seen
      auto_accept_max_per_day: 2        # most drafts a stack accepts in any 24 hours
      skip_unchanged_mode: "on"         # off, shadow or on: whether a window with nothing new is analysed
      skip_known_hours: 24              # 0: a signature found clean is analysed again on its return
      learned_ids: shadow               # off, shadow or on: whether a stack learns which of its tokens are ids (#832)
      learned_ids_min_values: 3         # distinct values that make a part of a correlation id an id
      learned_ids_min_ticks: 3          # ticks with fewer values that make it a name

A stack that sets one of these keys in its own row keeps its value; every
other stack reads the section. Each watcher reads it on every tick, so a
change applies to the next tick without a restart. A stack row checks these
keys with this section's types and bounds (``services/watcher_stacks.py``),
so the two cannot disagree on what a value may be.

The section is the deployment's alone: an auto-accepted draft starts a job
that spends from the shared budget, and whether an unchanged window is
analysed, and how long a clean signature is held, bound what the watcher pays
for. A stack's own value is how one stack differs, and only the deployment
sets it (``services/watcher_stacks.DEPLOYMENT_SETTINGS``).

Before this section the six keys were the variables ``WATCHER_AUTO_ACCEPT``,
``WATCHER_AUTO_ACCEPT_AFTER_HOURS``, ``WATCHER_AUTO_ACCEPT_MIN_SEVERITY``,
``WATCHER_AUTO_ACCEPT_MIN_OCCURRENCES``, ``WATCHER_AUTO_ACCEPT_MAX_PER_DAY``,
``WATCHER_SKIP_KNOWN_HOURS`` and ``WATCHER_SKIP_UNCHANGED_MODE``, which are no
longer read (:mod:`embry0.config_retired`).
"""

from __future__ import annotations

from typing import Annotated, Any, Final, Literal, get_args

from pydantic import BeforeValidator, Field

from embry0.settings.registry import Section, SectionModel


def _lower(value: Any) -> Any:
    return value.strip().lower() if isinstance(value, str) else value


#: A finding's severity, as an analysis grades it; read without regard to case or blanks around it.
Severity = Literal["low", "medium", "high", "critical"]
#: Every severity, lowest first.
SEVERITIES: Final[tuple[Severity, ...]] = get_args(Severity)
#: Whether the watcher skips a window with nothing new, spiking or regressed (#291).
SkipMode = Literal["off", "shadow", "on"]
#: Whether a stack learns which parts of its correlation-id tokens are ids and which are names (#832).
LearnedIdsMode = Literal["off", "shadow", "on"]
#: The longest a draft may wait before it is accepted, and a clean signature be held: a year, in hours.
MAX_HOURS: Final = 8760


class WatcherSettings(SectionModel):
    auto_accept: bool = Field(
        default=False,
        description=(
            "Whether each tick accepts the stack's tracked drafts that clear the bar below without a person: "
            "through the path POST /cases/{id}/accept takes, as embry0:auto-accept, each with a case_auto_accepted "
            "audit row. Only a finding its analysis labelled fixable by a code change is accepted: one that needs "
            "configuration, access or an outside service, and one with no label, wait for a person, as do a retry "
            "after a fix that did not heal and a draft an owner declined or snoozed. "
            "The actor is rate-limited and the spend caps apply to its jobs."
        ),
    )
    auto_accept_after_hours: float = Field(
        default=24.0,
        ge=0,
        le=MAX_HOURS,
        description="How long a draft waits after it is filed before it may be accepted, so a person can cancel it.",
    )
    auto_accept_min_severity: Annotated[Severity, BeforeValidator(_lower)] = Field(
        default="high",
        description="The least severity a draft must have to be accepted: low, medium, high or critical.",
    )
    auto_accept_min_occurrences: int = Field(
        default=10,
        ge=0,
        le=1_000_000,
        description=(
            "How many times a draft's log signature must have been seen for it to be accepted: its matching log lines, "
            "each counted once, over the signature's whole recorded history, whether or not an analysis read them "
            "(#956). A draft that follows a closed case counts from its own opening. A draft whose evidence quotes no "
            "line of its window counts only what later analyses report again. Lines of a window under the stack's "
            "min_log_lines are not counted, unless a later window that reaches it still holds them."
        ),
    )
    auto_accept_max_per_day: int = Field(
        default=2,
        ge=0,
        le=1000,
        description="The most drafts a stack accepts in any 24 hours; 0 accepts none.",
    )
    skip_unchanged_mode: Annotated[SkipMode, BeforeValidator(_lower)] = Field(
        default="on",
        description=(
            "Whether a window with nothing new, spiking or regressed is analysed (#291). off: every window with "
            "enough lines is. shadow: every window is, and one that would have been skipped is logged "
            "(watcher_skip_shadow), so the skips can be checked against what the analyses found. on: such a window "
            "is recorded as no_change or skipped_known, with no analysis to pay for. Write on and off in quotes: "
            "YAML reads them bare as true and false."
        ),
    )
    skip_known_hours: int = Field(
        default=24,
        ge=0,
        le=MAX_HOURS,
        description=(
            "Read while a stack skips unchanged windows (its skip_unchanged_mode): how long a log signature that "
            "an analysis found no issue in is held. A window whose notable signatures are all held so, or have "
            "an open case, is not analysed (skipped_known), unless one is louder than that analysis read by the "
            "stack's spike factor. 0 holds none."
        ),
    )

    learned_ids: Annotated[LearnedIdsMode, BeforeValidator(_lower)] = Field(
        default="shadow",
        description=(
            "Whether the stack learns, from its own lines, which parts of its correlation-id tokens "
            "(name-part-part) are ids and which are names (#832): a part that shows learned_ids_min_values distinct "
            "values between otherwise identical lines is an id, one seen in learned_ids_min_ticks ticks with fewer is "
            "a name. off: nothing is learned; every token is judged by its shape. shadow: the stack learns, and each "
            "tick logs how many lines' templates its decisions would change (watcher_learned_ids_shadow), but none is "
            "applied. on: the decisions judge the tokens they cover, in every template the stack's lines make, and a "
            "token with none is judged by its shape. Write on and off in quotes: YAML reads them bare as true and "
            "false."
        ),
    )
    learned_ids_min_values: int = Field(
        default=3,
        ge=2,
        le=50,
        description=(
            "How many distinct values a part of a correlation-id token must show, between lines otherwise the same, "
            "to be an id. Two names that differ only there stay apart below it; three or more fold into one signature."
        ),
    )
    learned_ids_min_ticks: int = Field(
        default=3,
        ge=1,
        le=1000,
        description=(
            "How many ticks must show a part of a correlation-id token, with fewer than learned_ids_min_values "
            "distinct values, for it to be a name: kept whole, even where its shape reads as an id."
        ),
    )
    two_stage_mode: Annotated[SkipMode, BeforeValidator(_lower)] = Field(
        default="on",
        description=(
            "Whether notable log windows run through the sandbox-free Stage 1 cluster classifier before "
            "spawning a Stage 2 investigation sandbox (#898). off: always run Stage 2 directly. shadow: run "
            "Stage 1 and log its verdict without skipping Stage 2. on: drop non-actionable noise windows as "
            "classified_no_issue and escalate only actionable clusters to Stage 2. Write on and off in quotes."
        ),
    )
    stage1_min_confidence: float = Field(
        default=0.65,
        ge=0.0,
        le=1.0,
        description=(
            "Minimum Stage 1 classifier confidence required for an actionable_code_bug or "
            "needs_deep_investigation verdict to escalate to Stage 2 (#898)."
        ),
    )
    alert_promote_min_minutes: float = Field(
        default=5.0,
        ge=0.0,
        le=1440.0,
        description=(
            "Minutes a critical Alertmanager alert must fire continuously before promoting from alert_events "
            "into healing_cases (#898)."
        ),
    )
    alert_promote_warning_repeats: int = Field(
        default=3,
        ge=1,
        le=100,
        description=(
            "Minimum firing occurrences within 24 hours required for a warning Alertmanager alert to promote "
            "from alert_events into healing_cases (#898)."
        ),
    )
    post_deploy_verify_enabled: bool = Field(
        default=True,
        description=(
            "Whether production deploy events automatically run deterministic post-deploy log signature "
            "regression checks after post_deploy_verify_window_minutes (#898)."
        ),
    )
    post_deploy_verify_window_minutes: int = Field(
        default=15,
        ge=5,
        le=60,
        description=(
            "Minutes after a production deploy before comparing post-deploy log_signatures against the "
            "trailing 24-hour baseline (#898)."
        ),
    )


WATCHER = Section(
    name="watcher",
    model=WatcherSettings,
    summary="Whether the watcher accepts its drafts without a person and the bar they must clear, whether it skips "
    "a window with nothing new, and how long a log signature found clean is not analysed again. A stack's own value "
    "of a key wins over the section.",
)
