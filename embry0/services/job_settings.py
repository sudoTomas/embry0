"""The settings a job reads once, when it starts (#182).

The settings document's ``done_when`` and ``salvage`` sections are policy per
repository: the deployment's values, then its organization's layer, then its
own. So is the ``context_audit`` section's choice of instruction files, which
the context auditor's command is written from when its task carries none
(#170), and the ``slop_policy`` section, which says what triage is told of
slop, where a code job judged slop is routed and what its reviewer checks
(#169). So is the ``agent_questions`` section, the caps on how often a job's
agents may stop to ask a person and how often a person may send it back to
try again (#179), the ``verification_runs`` section, what a job's verification runs run
and how its job reacts to them (spec 2026-12-10, D13), and the ``budget``
section's ``continue_past_ceiling_max``,
how many of those continues may take a job past the deployment's ceiling; the
job reads the budget's other keys when it checks them. So is the
``account_wait`` section, whether a job waits for a spent account and how
long, and the ``npm`` section, whether npm in the job's sandboxes may install
git and URL dependencies. A job reads them for its repository when it starts
(``_run_workflow``, one snapshot) and keeps what it read on its state, under
:data:`STATE_KEY`. The qa, onboard and pr-review runners read only
:data:`RUNNER_SECTIONS`: their jobs read no other. A qa app's sub-graph gets
the job's values on its own state (``initial_state_for_app``).
The state is checkpointed, so every node of the job reads the same values,
and so does the job after a pause, an answer or a restart: a change to the
document reaches the next job that starts, never one that is running. The
graph config (``configurable``) cannot keep them: it is built again for every
run and every resume. It carries the ``account_wait`` values all the same,
copied from the state for each run and each resume
(``_execute_workflow_stream``), because a qa app's sub-graph starts from a
state of its own.

A job that started before a release added these sections has no
:data:`STATE_KEY`; it reads each section's defaults, which are the values it
started under. A kept value a later release refuses reads as that key's
default alone, and is warned about once per job.
"""

from __future__ import annotations

import functools
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any, Final

import structlog

from embry0.settings.registry import Section, SectionModel, SectionRefused
from embry0.settings.sections.account_wait import ACCOUNT_WAIT
from embry0.settings.sections.agent_questions import AGENT_QUESTIONS
from embry0.settings.sections.budget import BUDGET
from embry0.settings.sections.context_audit import CONTEXT_AUDIT
from embry0.settings.sections.done_when import DONE_WHEN
from embry0.settings.sections.npm import NPM
from embry0.settings.sections.salvage import SALVAGE
from embry0.settings.sections.slop_policy import SLOP_POLICY
from embry0.settings.sections.verification_runs import VERIFICATION_RUNS

if TYPE_CHECKING:
    from embry0.settings.store import SettingsStore

logger = structlog.get_logger(__name__)

#: The sections a job reads when it starts.
JOB_SECTIONS: Final[tuple[Section[Any], ...]] = (
    ACCOUNT_WAIT,
    AGENT_QUESTIONS,
    BUDGET,
    CONTEXT_AUDIT,
    DONE_WHEN,
    NPM,
    SALVAGE,
    SLOP_POLICY,
    VERIFICATION_RUNS,
)
#: The sections a qa, onboard or pr-review job reads when it starts: the others are an issue job's.
RUNNER_SECTIONS: Final[tuple[Section[Any], ...]] = (ACCOUNT_WAIT, NPM)
#: Where a job keeps them: a ``JobState`` key, each section's values as plain JSON under its name.
STATE_KEY: Final = "job_settings"


async def read_for_job(
    store: SettingsStore | None, repo: str | None, sections: tuple[Section[Any], ...] = JOB_SECTIONS
) -> dict[str, dict[str, Any]]:
    """Each of ``sections`` (:data:`JOB_SECTIONS`) as ``repo`` reads it now, as plain JSON for the job's state.

    One snapshot of ``store`` (a :class:`embry0.settings.store.SettingsStore`).
    A job with no repository reads the deployment's values. Without a store,
    or when it cannot be read, every section's defaults: settings never stop
    a job from starting.
    """
    models: dict[str, SectionModel] = {section.name: section.defaults() for section in sections}
    if store is not None:
        try:
            snapshot = await store.snapshot()
            models = {section.name: snapshot.get(section, repo=repo or None) for section in sections}
        except Exception:  # noqa: BLE001 - the job runs on the defaults
            logger.warning("job_settings_read_failed", repo=repo, exc_info=True)
    return {name: model.model_dump(mode="json") for name, model in models.items()}


def job_section[M: SectionModel](state: Mapping[str, Any], section: Section[M]) -> M:
    """``section`` as the job read it when it started; its defaults when the job read none.

    A key a later release no longer has is dropped. A value the section now
    refuses reads as that key's default, the job's other keys as it read
    them, and is warned about once per job (:func:`_warn_refused`): the job
    goes on.
    """
    kept = state.get(STATE_KEY)
    raw = kept.get(section.name) if isinstance(kept, Mapping) else None
    if not isinstance(raw, Mapping):
        return section.defaults()
    accepted: dict[str, Any] = {}
    refused: list[str] = []
    for key, value in raw.items():
        if key not in section.model.model_fields:
            continue
        try:
            accepted.update(section.validate_alone({key: value}))
        except SectionRefused:
            refused.append(str(key))
    try:
        model = section.validate(accepted)
    except SectionRefused:
        # A check across keys refused what each key passed alone: the defaults, all of them.
        refused, model = sorted(accepted) + refused, section.defaults()
    if refused:
        _warn_refused(str(state.get("job_id") or ""), section.name, tuple(sorted(refused)))
    return model


@functools.lru_cache(maxsize=1024)
def _warn_refused(job_id: str, section: str, keys: tuple[str, ...]) -> None:
    """Log a refused kept value once per job, section and keys, not on every node that reads it."""
    logger.warning("job_settings_refused", job_id=job_id, section=section, keys=list(keys))
