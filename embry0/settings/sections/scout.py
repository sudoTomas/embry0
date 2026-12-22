"""The ``scout`` section: what the scout runs, how often it comes back, and what it may start and spend.

An operator writes it the way they would say it::

    scout:
      templates: [garden]   # garden, kintsugi-trace, or both
      max_in_flight: 1
      revisit_hours: 48
      max_leads_per_job: 3
      job_budget_usd: 0.5
      max_jobs_per_day: 20  # null, the default, sets no daily cap
      lead_expiry_days:     # days an unanswered crack or weed stays offered, by severity; null never
        high: 120           # named entry by entry: low, medium and critical keep 21, 21 and 90

Which model the scout runs on is ``background_models.scout`` (#164), off
until a model is named for it, and which repositories it reads is
``background.scout`` (#165), the one repository scope rule every background
feature follows, off until a repository, an organization or the deployment
is enrolled. Without a model or an enrolled repository the scout starts
nothing, so this section holds no ``enabled`` key: ``max_in_flight: 0``
stops it starting jobs, as does ``scout: false`` in ``background_models``.
"""

from __future__ import annotations

from typing import Annotated, Final, Literal, get_args

from pydantic import Field, field_validator

from embry0.settings.registry import Section, SectionModel

#: A template a scout may run: read-only, with a deliverable the scout reads into leads.
Template = Literal["garden", "kintsugi-trace"]
#: Every template a scout may run, in the order it runs them.
TEMPLATES: Final[tuple[Template, ...]] = get_args(Template)
#: A lead's severity, as ``scout.lead_expiry_days`` names it.
Severity = Literal["low", "medium", "high", "critical"]
#: How many days one severity of the scout's leads stays offered unanswered.
ExpiryDays = Annotated[int, Field(ge=1, le=3650)]
#: The default: a low or medium lead nobody answers is offered three weeks, a high or critical one 90 days.
DEFAULT_LEAD_EXPIRY_DAYS: Final[dict[Severity, int | None]] = {"low": 21, "medium": 21, "high": 90, "critical": 90}


class ScoutSettings(SectionModel):
    templates: tuple[Template, ...] = Field(
        default=TEMPLATES,
        description=(
            "The templates the scout runs on each repository and area, at least one and each named once: "
            "garden (one provable weed) and kintsugi-trace (a ledger of graded cracks)."
        ),
    )
    max_in_flight: int = Field(
        default=2,
        ge=0,
        le=64,
        description=(
            "Most scouting jobs out at once; 0 starts none, and the jobs already out are still read into leads. "
            "Keep it below the local model server's slots so the watcher and briefs still get one."
        ),
    )
    revisit_hours: float = Field(
        default=24.0,
        gt=0,
        le=8760,
        description="Hours before a repository or area is scouted again with the same template.",
    )
    max_leads_per_job: int = Field(
        default=5, ge=1, le=100, description="Most leads one scouting job adds, the worst first."
    )
    job_budget_usd: float = Field(
        default=1.0,
        gt=0,
        le=1000,
        description=(
            "The hard cap of one scouting job, in US dollars. A job pinned to the local model bills nothing; "
            "this stops one whose pin is ever lost."
        ),
    )
    max_jobs_per_day: int | None = Field(
        default=None,
        ge=0,
        le=10000,
        description="Most scouting jobs started in any 24 hours; null sets no cap, and 0 starts none.",
    )
    skip_unchanged_commits: bool = Field(
        default=True,
        description=(
            "Skip re-scouting a repository or area when its default branch HEAD commit SHA has not changed "
            "since the last non-failed scouting run for that unit. Set false to re-scout on revisit_hours alone."
        ),
    )
    max_open_leads_per_repo: int | None = Field(
        default=15,
        ge=0,
        le=500,
        description=(
            "Pause starting new scouting jobs for a repository while it already has at least this many open, "
            "unanswered scout leads; null sets no backlog cap, and 0 pauses scouting."
        ),
    )
    lead_expiry_days: dict[Severity, ExpiryDays | None] | None = Field(
        default_factory=lambda: dict(DEFAULT_LEAD_EXPIRY_DAYS),
        description=(
            "Days a crack or weed the scout found stays offered while nobody answers it (no accept, decline or "
            "snooze), by its severity. Then it expires: it leaves the page and the chat, is never asked again, and "
            "the scout never reopens it: found again graded no worse it stays expired, and graded worse it is a new "
            "lead. An expiry is no decision, so it never reads as a decline. A severity the key does not name keeps its default (21 days for low and medium, 90 for high "
            "and critical), so a document that names only high changes only high. A severity set to null never "
            "expires; the whole key null keeps every scout lead open until someone answers it."
        ),
    )

    @field_validator("lead_expiry_days")
    @classmethod
    def _lead_expiry_days(cls, value: dict[Severity, int | None] | None) -> dict[Severity, int | None] | None:
        # A severity the document does not name keeps its default, so {high: 120} changes only high.
        return None if value is None else {**DEFAULT_LEAD_EXPIRY_DAYS, **value}

    @field_validator("templates")
    @classmethod
    def _templates(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if not value:
            raise ValueError("name at least one template; max_in_flight: 0 stops the scout")
        if len(set(value)) != len(value):
            raise ValueError("name each template once")
        return value


SCOUT = Section(
    name="scout",
    model=ScoutSettings,
    summary="What the scout runs, how often it comes back to a repository, and how much it may start and spend.",
    # What an organization may set for its own repositories, which the
    # scout reads per repository: which templates run on them, how often
    # they are scouted again, and how many leads one job may add. How many
    # run at once, how many start a day and the hard cap of each bound what
    # the scout starts and spends across every organization, so they stay
    # the deployment's. So does how long an unanswered lead stays offered:
    # one statement expires every repository's leads at each tick (#798).
    org_keys=frozenset(
        {"templates", "revisit_hours", "max_leads_per_job", "skip_unchanged_commits", "max_open_leads_per_repo"}
    ),
    repo_keys=frozenset(),
)
