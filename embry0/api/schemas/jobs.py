"""Pydantic request models for the jobs API."""

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator


class JobResumeRequest(BaseModel):
    """POST /api/v1/jobs/{job_id}/resume body.

    `choice` drives the executor's resume action — only the three documented
    values are accepted. `guidance` is free-form prose appended to the
    developer's prompt.
    """

    model_config = ConfigDict(extra="forbid")

    choice: Literal["continue_retrying", "merge_as_is", "abandon"]
    guidance: str = Field(default="", max_length=50000)
    #: With continue_retrying on a job over its budget: how much more it may spend, at most the settings
    #: document's budget.continue_extra_max_usd (checked by the route, 422 above it). Absent, a job over
    #: its budget may spend budget.continue_default_extra_usd more, or one more cap.
    extra_budget_usd: float | None = Field(default=None, gt=0, allow_inf_nan=False)

    @field_validator("extra_budget_usd", mode="before")
    @classmethod
    def _an_amount(cls, value: Any) -> Any:
        # JSON's true would be read as 1.0 (#651 review): an amount is a number of dollars.
        if isinstance(value, bool):
            raise ValueError("give an amount of dollars, not true or false")
        return value


class DoneWhenItem(BaseModel):
    """One condition of a job's finish line, and how it is shown."""

    model_config = ConfigDict(extra="forbid")

    done: str = Field(min_length=1, max_length=300)
    shown_by: str = Field(default="", max_length=300)
    #: Spec 2026-12-10, 9.3: the job's verification run shows this item, so the developer does not report it.
    checked_by: Literal["verification_run"] | None = None


class DoneWhenEditRequest(BaseModel):
    """PUT /api/v1/jobs/{job_id}/done-when body: a person's finish line for the job (spec 2026-10-26)."""

    model_config = ConfigDict(extra="forbid")

    items: list[DoneWhenItem] = Field(min_length=1, max_length=6)
    out_of_scope: list[str] = Field(default_factory=list, max_length=6)
