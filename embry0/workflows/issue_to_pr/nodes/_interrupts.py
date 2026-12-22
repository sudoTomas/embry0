"""retry / max_retries / ask_user interrupt nodes (RAV-1235 split of nodes.py)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Final

import structlog
from langchain_core.runnables import RunnableConfig
from langgraph.graph import END
from langgraph.types import Command

# Shared seams (run_agent_node, get_stream_writer, interrupt,
# _verify_branch_pushed) are resolved through the package namespace at CALL
# time so test patches on `embry0.workflows.issue_to_pr.nodes.<seam>` reach
# this module. The self-import is safe: the package __init__ binds the seams
# before importing the node modules.
import embry0.workflows.issue_to_pr.nodes as _nodes
from embry0.execution import events
from embry0.orchestration.budget import allowance_to_continue, continue_adds, resolve_job_cap
from embry0.orchestration.nodes.agent import load_budget_settings, retry_rounds_cap
from embry0.orchestration.routing.conditions import check_budget, refused_at_cap

logger = structlog.get_logger(__name__)


async def retry_node(state: dict[str, Any], config: RunnableConfig) -> dict[str, Any]:
    """Inject review feedback into state and increment retry count."""
    writer = _nodes.get_stream_writer()
    retry_count = state.get("retry_count", 0) + 1
    writer(events.progress(message=f"Retry {retry_count}: addressing review feedback", node="retry"))
    logger.info("retry_developer", retry_count=retry_count)

    # Extract feedback from the latest review output
    feedback = ""
    outputs = state.get("agent_outputs", [])
    review_outputs = [o for o in outputs if o.get("agent_type") == "review"]
    if review_outputs:
        feedback = review_outputs[-1].get("output", "")

    return {
        "retry_count": retry_count,
        "feedback_context": feedback,
        "current_stage": "developer_retry",
    }


def _over_budget(state: dict[str, Any]) -> bool:
    from embry0.orchestration.routing.conditions import check_budget

    return check_budget(state) == "over_budget"


async def max_retries_node(state: dict[str, Any], config: RunnableConfig) -> dict[str, Any]:
    """Max retries reached — pause pipeline and ask user what to do.

    Special case: if the job arrives here because the agent_question_rounds
    cap was exhausted (ERR_MAX_AGENT_QUESTIONS), do NOT offer 'continue_retrying'
    — the cap is already tripped, so continuing would loop. Offer only
    'merge_as_is' (if a PR was produced) or 'abandon'.
    """
    writer = _nodes.get_stream_writer()
    retry_count = state.get("retry_count", 0)
    pr_url = state.get("pr_url", "")
    exhausted = bool(state.get("agent_questions_exhausted"))

    if exhausted:
        from embry0.workflows.issue_to_pr.nodes._salvage import pause_note

        message = "Agent exceeded the ask_user round cap — cannot continue." + pause_note(state.get("unfinished_work"))
        reason = "agent_questions_exhausted"
        options = ["merge_as_is", "abandon"] if pr_url else ["abandon"]
    else:
        # RAV-1152: say what actually happened — this node is reached from
        # several paths and the old blanket "Review failed after N attempts"
        # was wrong for most of them (e.g. dev_branch_missing pauses).
        arrival_stage = state.get("current_stage", "")
        if arrival_stage == "dev_branch_missing":
            # The branch really is absent from origin, but saying only that
            # blames the agent for forgetting when the usual cause is that it
            # never got to the push: a turn-cap death, or a run spent retrying
            # a tool the safety policy will never allow. Surfacing the
            # developer's own error turns a misleading summary into an
            # actionable one — same treatment review_errored got in RAV-1260.
            _dev_err = ""
            _denials: dict[str, int] = {}
            for o in reversed(state.get("agent_outputs", []) or []):
                if o.get("agent_type") == "developer":
                    _dev_err = (o.get("error_message") or "")[:300]
                    _denials = o.get("policy_denials") or {}
                    break
            # #435: the developer explained what its push check found (not pushed, another commit on the forge,
            # or a forge it could not read); that is the pause's message. A job paused before it says what the
            # old check meant: the branch was absent.
            from embry0.workflows.issue_to_pr.nodes._developer import BRANCH_MISSING_TAILS

            _errors = state.get("errors") or []
            _why = str(_errors[-1]) if _errors else ""
            _total = sum(_denials.values())
            _worst = max(_denials.items(), key=lambda kv: kv[1])[0][:120] if _denials else ""
            if _why.endswith(BRANCH_MISSING_TAILS):
                message = _why
                if _dev_err:
                    message += f" The developer's run ended with: {_dev_err}."
                if _denials:
                    message += f" {_total} tool call(s) were blocked by safety policy, mostly: {_worst}."
            else:
                message = "Developer finished without pushing its branch to origin"
                if _dev_err:
                    message += f" ({_dev_err})"
                if _denials:
                    # A turn-cap death plus blocked tools is not a coincidence: the
                    # agent had no way to learn the tool would never be allowed, so
                    # it retried until the budget ran out. Name the tool it fought.
                    message += f" — {_total} tool call(s) blocked by safety policy, mostly: {_worst}"
        elif arrival_stage == "dev_run_unfinished":
            # #358: the opposite of dev_branch_missing — the work is NOT lost.
            # The developer ran out of turns before committing and embry0
            # committed and pushed it, so the person has something to look at
            # and something to continue from. Say which branch, and say plainly
            # that it is unfinished so nobody reads it as a delivery.
            # developer_node writes branch_name into the same updates that carry
            # this stage, so it is present; derive it the shared way if a
            # resumed checkpoint predates that key rather than guessing a name.
            _branch = str(state.get("branch_name") or "")
            if not _branch:
                from embry0.orchestration.branch_names import job_branch_name

                _branch = job_branch_name(
                    issue_id=state.get("issue_id", ""),
                    task=state.get("task", ""),
                    job_id=state.get("job_id"),
                    context=state.get("context"),
                )
            _kept = state.get("unfinished_work") or {}
            _who = (
                f"{_kept.get('agent') or 'developer'} stopped ({_kept['reason']})"
                if _kept.get("reason")
                else ("Developer hit its turn cap")
            )
            if _kept.get("push_error"):
                # #435: embry0 committed the work but its push failed: the commit is only in the sandbox.
                message = (
                    f"{_who[0].upper()}{_who[1:]} before committing — embry0 committed its work"
                    + (f" on `{_branch}`" if _branch else "")
                    + f" but could not push it ({_kept['push_error']}): the commit is only in this paused job's "
                    "sandbox, and stopping the job or letting the pause expire discards it. The change is UNFINISHED "
                    "and was never self-reviewed; continue to let the next run push it."
                )
            else:
                message = (
                    f"{_who[0].upper()}{_who[1:]} before committing — embry0 preserved its work"
                    + (f" on `{_branch}`" if _branch else "")
                    # #435: the commit was made and pushed, but the forge could not be shown to have it.
                    + (", though it could not confirm the forge has it" if _kept.get("pushed") is False else "")
                    + ". The change is UNFINISHED and was never self-reviewed; continue from that "
                    "branch rather than starting over."
                )
        elif arrival_stage == "dev_run_uncommitted":
            # #182: dev_run_unfinished for a repository whose salvage.enabled
            # is false. embry0 committed nothing, so the work is not on the
            # branch: it is in this paused job's sandbox, and goes with it.
            _kept = state.get("unfinished_work") or {}
            _who = (
                f"{_kept.get('agent') or 'developer'} stopped ({_kept['reason']})"
                if _kept.get("reason")
                else "Developer stopped"
            )
            message = (
                f"{_who[0].upper()}{_who[1:]} before committing. This repository's salvage.enabled is false, so "
                "embry0 did not commit its work: the changes are UNCOMMITTED in this paused job's sandbox, not on "
                "its branch. Continue to let the next run finish them; stopping the job, or letting the pause "
                "expire, discards them."
            )
        elif arrival_stage == "review_errored":
            # RAV-1260: the review agent ERRORED (turn cap, crash) — it never
            # emitted a verdict. Saying "requested changes" here was the
            # RAV-1152 dishonest-message family's last survivor.
            _review_err = ""
            for o in reversed(state.get("agent_outputs", []) or []):
                if o.get("agent_type") == "review":
                    _review_err = (o.get("error_message") or "")[:300]
                    break
            message = f"Review errored before emitting a verdict ({_review_err or 'unknown error'})"
        elif arrival_stage == "review_unparseable":
            # #356: the reviewer ran and did not error, but emitted no verdict
            # this pipeline acts on. Before that fix this path silently read as
            # "approved" — and looked *cleaner* than a real review, because an
            # unreadable verdict also carries no findings, no validation block
            # and no duplicate-PR flag. Name it, and show the output so the
            # person can see whether the work itself is fine.
            message = (
                "Review emitted no readable verdict (no `decision` of `approved` "
                "or `changes_requested`) — paused instead of assuming approval"
            )
        elif arrival_stage == "review_toolchain_missing":
            # The reviewer approved nothing: the compiler or test runner is
            # absent. continue_retrying re-enters the same sandbox, which
            # still does not have it, so that option is not offered.
            message = (
                "Review could not run the tests because this sandbox has no "
                "compiler or test runner. Retrying here will not install one — "
                "set the repository's sandbox profile to an image that has the "
                "toolchain, then run the job again. The branch is already pushed."
            )
        elif arrival_stage == "done_when_unmet":
            # Done when (spec 2026-10-26): the branch is pushed, but the run's
            # report left items of the job's finish line unmet after the job's
            # done_when.retries (#182).
            from embry0.services.done_when import after_retries, unmet_summary
            from embry0.services.job_settings import job_section
            from embry0.settings.sections.done_when import DONE_WHEN

            _list = state.get("done_when") or {}
            _policy = job_section(state, DONE_WHEN)
            _after = after_retries(_policy.retries)
            message = f"Done-when items still not met{_after}: " + (
                unmet_summary(_list, _list.get("report")) or "see the job's done-when list"
            )
            if _policy.on_unmet == "review":
                # The check pauses a review job only when its route has no
                # review step left (nodes._done_when.unmet_action).
                message += (
                    ". done_when.on_unmet hands such a change to review, but this job's route has no review step left"
                )
        elif arrival_stage in ("verification_run_failed", "verification_run_errored"):
            # Spec 2026-12-10, 9.4: the run failed after its fix rounds, or gave no verdict after its retries, and
            # the job's done_when.on_unmet pauses it. The run's own entry says the outcome.
            _errors = state.get("errors") or []
            message = str(_errors[-1]) if _errors else "The verification run did not pass"
            message += (
                ". Continue runs one more fix round on it."
                if arrival_stage == "verification_run_failed"
                else ". Continue runs it once more."
            )
        elif arrival_stage == "review_retries_exhausted":
            message = f"Review requested changes and the retry budget is exhausted ({retry_count} attempts)"
        elif _over_budget(state):
            # The developer node routes here on a soft budget overrun before
            # any review runs: "Review failed" was wrong for it.
            # The cap in force: the fleet ceiling bounds the cap triage picked.
            # (resolve_job_cap is the module's own import: a local one here
            # would make the name local to the whole function, unbound for
            # the budget line below whenever this branch is not taken.)
            pause = await load_budget_settings(config)
            pause_cap = resolve_job_cap(
                state, ceiling=pause.max_budget_per_job_usd, may_exceed_ceiling=pause.continue_may_exceed_ceiling
            )
            spent = float(state.get("total_cost_usd") or 0)
            message = f"The job reached its budget (${spent:.2f} of ${pause_cap:.2f})"
            if refused_at_cap(state):
                # Short of the cap: the run's next call could have taken it past, so a metering proxy refused it.
                message = (
                    f"A model call was refused: it could have taken the job past its budget "
                    f"(${spent:.2f} of ${pause_cap:.2f} spent)"
                )
        elif retry_count:
            message = f"Review failed after {retry_count} attempts"
        else:
            message = f"Pipeline paused at stage {arrival_stage or 'unknown'}"
        if arrival_stage not in ("dev_run_unfinished", "dev_run_uncommitted"):
            # Salvage (spec 2026-10-25): a budget or question stop that kept
            # the coding run's work says where it is.
            from embry0.workflows.issue_to_pr.nodes._salvage import pause_note

            message += pause_note(state.get("unfinished_work"))
        reason = "max_retries"
        if arrival_stage == "review_toolchain_missing":
            options = ["abandon"]
        else:
            options = ["continue_retrying", "merge_as_is", "abandon"]

    # #182: with salvage off, a stopped run's changes are only in this job's
    # sandbox. "Merge as is" would complete the job, open a pull request from
    # a branch without them and then destroy the sandbox, so it is not offered.
    from embry0.workflows.issue_to_pr.nodes._salvage import committed_unfinished, left_in_sandbox, not_on_the_forge

    unfinished = state.get("unfinished_work")
    in_sandbox = left_in_sandbox(unfinished)
    # #435: a salvage commit the forge was not shown to have may be only in the sandbox too.
    unpushed = not_on_the_forge(unfinished)
    if in_sandbox or unpushed:
        options = [option for option in options if option != "merge_as_is"]
    # #459: a job with neither a branch nor a change request has nothing a merge as is could deliver; offered, it
    # would come back here with "no branch" every time.
    nothing_to_merge = not pr_url and not state.get("branch_name")
    if nothing_to_merge and "merge_as_is" in options:
        options = [option for option in options if option != "merge_as_is"]
        message = message.rstrip(".") + (
            ". Merging it as it is is not offered: the job has no branch and no change request to deliver"
        )

    # A job over its cap: continuing it lets it spend one more cap (or what
    # the deployment's budget section says), so the pause says how much (the
    # person deciding is the one paying). The section is read here, at the
    # pause, and again when the person answers, since a resume runs this node
    # again from the top.
    over_budget = check_budget(state) == "over_budget"
    budget = await load_budget_settings(config) if over_budget else None
    at_ceiling = False
    budget_summary: dict[str, Any] | None = None
    if budget is not None:
        ceiling = budget.max_budget_per_job_usd
        # #179: once the job's continues past the ceiling are used up, the ceiling bounds its next one, as
        # continue_may_exceed_ceiling false makes it bound every one: a continue adds at most what is left under
        # it, offered while there is room, whatever a layer sets agent_questions.retry_rounds_cap to.
        used_up = _used_up(state, budget)
        hard_ceiling = not budget.continue_may_exceed_ceiling or used_up
        adds = continue_adds(
            state,
            ceiling=ceiling,
            default_extra=budget.continue_default_extra_usd,
            may_exceed_ceiling=not hard_ceiling,
            extra_max=budget.continue_extra_max_usd,
        )
        budget_summary = {
            "spent": round(float(state.get("total_cost_usd") or 0.0), 2),
            "cap": round(resolve_job_cap(state, ceiling=ceiling, may_exceed_ceiling=not hard_ceiling), 2),
            "continue_adds": round(adds, 2),
        }
        # A job the ceiling bounds and at it cannot be continued, so it is not offered.
        at_ceiling = hard_ceiling and ceiling > 0 and adds <= 0
        if at_ceiling and "continue_retrying" in options:
            options = [option for option in options if option != "continue_retrying"]
            message += _ceiling_words(state, ceiling, used_up)
        elif hard_ceiling and ceiling > 0 and "continue_retrying" in options:
            # The ceiling bounds what a continue adds, whatever amount a person names: say how much, and why, so
            # a named amount past it is no surprise (#651 review). The resume answer works it out again, from the
            # settings when the person answers (continue_bound).
            most = continue_bound(state, budget, budget.continue_extra_max_usd)
            because = bound_words(state, ceiling, bound_reason(state, budget) or BOUND_HARD_CEILING)
            budget_summary["continue_max"] = most.adds
            budget_summary["continue_max_because"] = because
            message += f". A continue may add at most ${most.adds:.2f}: {because}"
    # #459: a "merge as is" whose change request did not open came back here: the pause says what the forge said,
    # and offers what it offered before (merge as is again, once the forge would take it).
    merge_failed = str(state.get("merge_as_is_failed") or "")
    if merge_failed:
        message = message.rstrip(".") + f". Merging it as it is opened no change request: {merge_failed.rstrip('.')}."
    summary: dict[str, Any] = {
        "message": message,
        "reason": reason,
        "pr_url": pr_url,
        "retry_count": retry_count,
        "options": options,
    }
    if merge_failed:
        summary["merge_as_is_failed"] = merge_failed
    if budget_summary is not None:
        summary["budget"] = budget_summary

    outputs = state.get("agent_outputs", [])
    review_outputs = [o for o in outputs if o.get("agent_type") == "review"]
    if review_outputs:
        # RAV-1260: an errored review's output is truncated investigation
        # narration, not a verdict — present the error instead of passing
        # narration off as "the latest review".
        if review_outputs[-1].get("is_error"):
            summary["review_error"] = (review_outputs[-1].get("error_message") or "")[:500]
        else:
            summary["latest_review"] = review_outputs[-1].get("output", "")[:1000]

    writer(events.interrupt(node="max_retries", reason="max_retries", summary=summary))
    logger.info("max_retries_reached", retry_count=retry_count)

    user_choice = _nodes.interrupt(summary)

    extra_budget: float | None = None
    # Who answered, when the answer came through the API (POST /jobs/{id}/resume).
    answered_by = ""
    if isinstance(user_choice, str):
        choice = user_choice
        guidance = ""
    elif isinstance(user_choice, dict):
        choice = user_choice.get("choice", "abandon")
        guidance = user_choice.get("guidance", "")
        answered_by = str(user_choice.get("actor") or "")
        raw_extra = user_choice.get("extra_budget_usd")
        if isinstance(raw_extra, int | float) and not isinstance(raw_extra, bool) and raw_extra > 0:
            extra_budget = float(raw_extra)
    else:
        choice = "abandon"
        guidance = ""

    # Refuse continue_retrying when it cannot change the outcome: the
    # ask_user cap is already tripped, or the sandbox is missing the
    # compiler and another developer round runs in that same sandbox.
    if state.get("current_stage") == "review_toolchain_missing" and choice == "continue_retrying":
        logger.warning(
            "continue_retrying_rejected_toolchain_missing",
            job_id=state.get("job_id"),
        )
        choice = "abandon"
    if exhausted and choice == "continue_retrying":
        logger.warning(
            "continue_retrying_rejected_agent_questions_exhausted",
            job_id=state.get("job_id"),
        )
        choice = "abandon"
    if at_ceiling and choice == "continue_retrying":
        # Not offered: the deployment's ceiling is a hard limit and the job is at it.
        logger.warning("continue_retrying_rejected_at_ceiling", job_id=state.get("job_id"))
        choice = "abandon"
    if in_sandbox and choice == "merge_as_is":
        # Not offered (above): read as a stop, as a continue that is not offered is.
        logger.warning("merge_as_is_rejected_work_uncommitted", job_id=state.get("job_id"))
        choice = "abandon"
    if unpushed and choice == "merge_as_is":
        # Not offered (above): read as a stop, as for work left in the sandbox (#435).
        logger.warning("merge_as_is_rejected_salvage_not_on_forge", job_id=state.get("job_id"))
        choice = "abandon"
    if nothing_to_merge and choice == "merge_as_is":
        # Not offered (above): read as a stop (#459).
        logger.warning("merge_as_is_rejected_nothing_to_merge", job_id=state.get("job_id"))
        choice = "abandon"

    if choice == "continue_retrying":
        user_rounds = int(state.get("user_retry_rounds", 0) or 0)
        max_user_retries = retry_rounds_cap(state)
        if user_rounds >= max_user_retries:
            logger.warning("user_retry_rounds_exceeded", job_id=state.get("job_id"), cap=max_user_retries)
            return {
                "current_stage": "abandoned",
                "errors": [
                    f"Exceeded {max_user_retries} user-initiated retries, the most the settings document's "
                    "agent_questions.retry_rounds_cap allows this job"
                ],
            }
        updates: dict[str, Any] = {
            "retry_count": 0,
            "current_stage": "developer_retry",
            "user_retry_rounds": user_rounds + 1,
        }
        arrival = state.get("current_stage")
        if arrival == "verification_run_failed":
            # Spec 2026-12-10, 9.4: one more fix round, straight to the developer with the failing run's guidance.
            updates["current_stage"] = "verification_fix_round"
            updates["verification_extra_rounds"] = int(state.get("verification_extra_rounds") or 0) + 1
            updates["verification_fix_rounds"] = int(state.get("verification_fix_rounds") or 0) + 1
        elif arrival == "verification_run_errored":
            # One more run of the same head, no coding run: the code was never judged.
            updates["current_stage"] = "verification_run_retry"
            updates["verification_extra_attempts"] = int(state.get("verification_extra_attempts") or 0) + 1
        if merge_failed:
            updates["merge_as_is_failed"] = None
        if over_budget or extra_budget:
            # Continuing past the cap is the person's call: the job may spend
            # what it has spent plus one more cap (or what they named, at most
            # the section's continue_extra_max_usd).
            policy = budget if budget is not None else await load_budget_settings(config)
            if extra_budget is not None:
                extra_budget = min(extra_budget, policy.continue_extra_max_usd)
            # #179: a continue past the deployment's ceiling counts against its continue_past_ceiling_max, as the
            # job read it when it started; once that many have, the ceiling bounds the continue, whatever amount
            # the person named and whatever agent_questions.retry_rounds_cap allows.
            used_up = _used_up(state, policy)
            passes = not used_up and _passes_ceiling(state, policy, extra_budget)
            # Bounded when the deployment's ceiling is a hard limit, or the job may pass it no more: the rule the
            # resume answer told the person (continue_bound).
            raised = await _raise_budget(
                state, config, policy, extra_budget, answered_by, may_exceed=continue_may_exceed(state, policy)
            )
            if raised is not None:
                # The raised cap is the one in force until the next agent turn checks it again (#283).
                updates["budget_allowance_usd"], updates["budget_cap_usd"] = raised
                if passes:
                    updates["continues_past_ceiling"] = _past_ceiling(state)[0] + 1
        if guidance:
            existing = state.get("additional_context", "") or ""
            updates["additional_context"] = existing + f"\n\nUser guidance:\n{guidance}"
            # EMB-35: also carry the guidance as a one-shot field — the
            # delta prompt sends just this on a resumed session instead of
            # re-parsing it out of the accumulated additional_context.
            updates["user_retry_guidance"] = guidance
        return updates
    elif choice == "merge_as_is":
        # #182: the job completes as it stands, not by finishing, so its end
        # never settles an earlier job's "did not finish" note. A resume's
        # result holds only the nodes' updates, so the facts go with this one.
        merged: dict[str, Any] = {"merged_as_is": True}
        if pr_url:
            # The job has its change request already: it completes here, and the executor notes on it what is
            # unfinished (_open_fallback_pr).
            merged["current_stage"] = "completed"
        # Otherwise deliver_as_is_node opens it and completes the job, or sends it back here with the forge's
        # answer (#459); the stage stays the one this pause came from until then.
        if committed_unfinished(unfinished):
            # The branch ends in salvage's "Do not merge it as it is" commit:
            # the job's pull request is opened human-merge-only and says why
            # (_open_fallback_pr).
            merged["unfinished_work"] = unfinished
        return merged
    else:
        stopped: dict[str, Any] = {"current_stage": "abandoned", "errors": [f"Abandoned after {retry_count} retries"]}
        if merge_failed:
            stopped["merge_as_is_failed"] = None
        return stopped


async def deliver_as_is_node(state: dict[str, Any], config: RunnableConfig) -> Command[str]:
    """Open the change request of a job a person chose to merge as is (#459).

    It completes the job with the change request; when none opens, the job
    goes back to the pause it came from (``max_retries_node``, the stage
    unchanged) with the forge's answer, so it never ends ``completed`` with
    nothing delivered, and its sandbox is kept with the pause. The executor
    hands the opener in ``configurable["deliver_as_is"]``; without one (a
    graph run outside the executor) the job completes and the executor opens
    it afterwards, as before.
    """
    configurable = (config or {}).get("configurable", {}) if isinstance(config, dict) else {}
    deliver = configurable.get("deliver_as_is")
    if deliver is None:
        return Command(goto=END, update={"current_stage": "completed"})
    url, reason = await deliver(state)
    if url:
        return Command(
            goto=END,
            update={
                "current_stage": "completed",
                "pr_url": url,
                "merge_as_is_delivered": True,
                "merge_as_is_failed": None,
            },
        )
    writer = _nodes.get_stream_writer()
    writer(events.system(message=f"Merging it as it is opened no change request: {reason}. Back to the pause."))
    logger.warning("merge_as_is_change_request_failed", job_id=state.get("job_id"), reason=reason)
    return Command(goto="max_retries", update={"merged_as_is": None, "merge_as_is_failed": reason})


def _passes_ceiling(state: dict[str, Any], policy: Any, extra: float | None) -> bool:
    """Whether a continue granting ``extra`` (None: the default) leaves the job's cap above the deployment's ceiling.

    Only while ``budget.continue_may_exceed_ceiling`` is true: otherwise the ceiling bounds every continue.
    """
    ceiling = float(policy.max_budget_per_job_usd)
    if ceiling <= 0 or not policy.continue_may_exceed_ceiling:
        return False
    allowance = allowance_to_continue(
        state,
        ceiling=ceiling,
        extra=extra,
        default_extra=policy.continue_default_extra_usd,
        may_exceed_ceiling=True,
        extra_max=policy.continue_extra_max_usd,
    )
    return resolve_job_cap({**state, "budget_allowance_usd": allowance}, ceiling=ceiling) > ceiling


def _past_ceiling(state: dict[str, Any]) -> tuple[int, int]:
    """The continues that took ``state``'s job past the ceiling, and the most the job's kept
    ``budget.continue_past_ceiling_max`` allows (#179)."""
    from embry0.services.job_settings import job_section
    from embry0.settings.sections.budget import BUDGET

    return int(state.get("continues_past_ceiling", 0) or 0), job_section(state, BUDGET).continue_past_ceiling_max


def _used_up(state: dict[str, Any], policy: Any) -> bool:
    """Whether ``state``'s job may be continued past the deployment's ceiling no more (#179): the ceiling then
    bounds its next continue, as ``budget.continue_may_exceed_ceiling`` false makes it bound every one. Only while
    that key is true and there is a ceiling."""
    if not policy.continue_may_exceed_ceiling or policy.max_budget_per_job_usd <= 0:
        return False
    passed, most = _past_ceiling(state)
    return passed >= most


#: Why the ceiling bounds a continue: the deployment makes it a hard limit, no continue of the job may pass it
#: (``budget.continue_past_ceiling_max`` 0), or the job's continues past it are used up.
BOUND_HARD_CEILING: Final = "hard_ceiling"
BOUND_NO_PASS: Final = "no_continue_may_pass"
BOUND_USED_UP: Final = "past_ceiling_used_up"


@dataclass(frozen=True)
class ContinueBound:
    """What a continue lets a job spend past what it has spent (``adds``), as :func:`max_retries_node` grants it,
    and ``reason`` (one of the ``BOUND_*`` codes) when the ceiling holds it below the amount asked for; else None."""

    adds: float
    reason: str | None


def continue_may_exceed(state: dict[str, Any], policy: Any) -> bool:
    """Whether a continue of ``state``'s job may take it past the deployment's ceiling: while the deployment allows
    it and the job's continues past it are not used up (#179)."""
    return bool(policy.continue_may_exceed_ceiling) and not _used_up(state, policy)


def continue_bound(state: dict[str, Any], policy: Any, extra: float | None) -> ContinueBound:
    """What a continue naming ``extra`` (None: the default) lets ``state``'s job spend past what it has spent, under
    ``policy``, the budget section as read now: the rule :func:`max_retries_node` grants a continue by, the pause it
    offers, and the resume answer it gives (#651 review). Any pause: a person may name an amount on a pause that is
    not about the budget, and the ceiling bounds that too."""
    ceiling = float(policy.max_budget_per_job_usd)
    if extra is not None:
        extra = min(extra, policy.continue_extra_max_usd)
    may_exceed = continue_may_exceed(state, policy)
    terms = {
        "ceiling": ceiling,
        "extra": extra,
        "default_extra": policy.continue_default_extra_usd,
        "extra_max": policy.continue_extra_max_usd,
    }
    adds = round(continue_adds(state, may_exceed_ceiling=may_exceed, **terms), 2)
    asked = round(continue_adds(state, may_exceed_ceiling=True, **terms), 2)
    return ContinueBound(adds=adds, reason=bound_reason(state, policy) if adds < asked else None)


def bound_reason(state: dict[str, Any], policy: Any) -> str | None:
    """The ``BOUND_*`` code of why the deployment's ceiling bounds a continue of ``state``'s job; None when it does
    not (there is none, or the job may pass it)."""
    if policy.max_budget_per_job_usd <= 0 or continue_may_exceed(state, policy):
        return None
    if not policy.continue_may_exceed_ceiling:
        return BOUND_HARD_CEILING
    return BOUND_NO_PASS if _past_ceiling(state)[1] == 0 else BOUND_USED_UP


def bound_words(state: dict[str, Any], ceiling: float, reason: str) -> str:
    """Why the ceiling bounds a continue of ``state``'s job, for a ``BOUND_*`` code: fixed words, with the ceiling
    and the job's count the only values in them."""
    if reason == BOUND_NO_PASS:
        return f"no continue may pass this deployment's ${ceiling:.2f} ceiling (budget.continue_past_ceiling_max is 0)"
    if reason == BOUND_USED_UP:
        passed, most = _past_ceiling(state)
        return (
            f"its continues past this deployment's ${ceiling:.2f} ceiling are used up, {passed} of "
            f"{most} (budget.continue_past_ceiling_max)"
        )
    return (
        f"this deployment's ceiling of ${ceiling:.2f} per job is a hard limit "
        "(budget.continue_may_exceed_ceiling is false)"
    )


def _ceiling_words(state: dict[str, Any], ceiling: float, used_up: bool) -> str:
    """Why a job at the deployment's ceiling is not offered a continue, for the pause's message."""
    if not used_up:
        return (
            f". It has reached this deployment's ceiling of ${ceiling:.2f} per job, which a continue may "
            "not pass (budget.continue_may_exceed_ceiling is false)"
        )
    passed, most = _past_ceiling(state)
    if most == 0:
        return (
            f". It has reached this deployment's ceiling of ${ceiling:.2f} per job, which no continue may pass "
            "(budget.continue_past_ceiling_max is 0)"
        )
    return (
        f". It has reached this deployment's ceiling of ${ceiling:.2f} per job, and has been continued past it "
        f"{passed} times, the most budget.continue_past_ceiling_max allows"
    )


async def _raise_budget(
    state: dict[str, Any],
    config: RunnableConfig,
    policy: Any,
    extra: float | None,
    actor: str,
    *,
    may_exceed: bool | None = None,
) -> tuple[float, float] | None:
    """Let a continued job spend more: its new allowance and cap, recorded in a ``job.budget_raised`` audit row.

    None when the allowance it holds already covers it (a continue within budget
    grants none). The row names who continued it, what it had spent, and its
    cap before and after: the person deciding is the one paying, and the
    settings revisions only record changes to the caps themselves.
    """
    from embry0.audit.helpers import emit_audit
    from embry0.orchestration.budget import budget_allowance

    ceiling = policy.max_budget_per_job_usd
    # The ceiling bounds this continue when the deployment says so, or when the job may pass it no more (#179).
    may_exceed = policy.continue_may_exceed_ceiling if may_exceed is None else may_exceed
    allowance = allowance_to_continue(
        state,
        ceiling=ceiling,
        extra=extra,
        default_extra=policy.continue_default_extra_usd,
        may_exceed_ceiling=may_exceed,
        extra_max=policy.continue_extra_max_usd,
    )
    before = resolve_job_cap(state, ceiling=ceiling, may_exceed_ceiling=may_exceed)
    after = resolve_job_cap(
        {**state, "budget_allowance_usd": allowance}, ceiling=ceiling, may_exceed_ceiling=may_exceed
    )
    if allowance <= budget_allowance(state) and after <= before:
        return None
    spent = round(float(state.get("total_cost_usd") or 0.0), 2)
    job_id = str(state.get("job_id") or "")
    logger.info("budget_raised_on_continue", job_id=job_id, spent=spent, allowance=allowance, cap=after)
    configurable = (config or {}).get("configurable") or {}
    app_config = configurable.get("embry0_config")
    try:
        await emit_audit(
            configurable.get("db"),
            "job.budget_raised",
            actor=actor or "unknown",
            details={
                "job_id": job_id,
                "spent_usd": spent,
                "cap_before_usd": round(before, 2),
                "cap_after_usd": round(after, 2),
                **({"extra_usd": extra} if extra is not None else {}),
            },
            audit_log_path=getattr(app_config, "audit_log_path", None),
            issue_id=state.get("issue_id") or None,
        )
    except Exception:  # noqa: BLE001 - a lost audit row never stops the job the person continued
        logger.warning("budget_raised_audit_failed", job_id=job_id, exc_info=True)
    return allowance, after


# Resume target per asking node — answers must re-enter the node that asked
# so it sees them in its rebuilt context (RAV-1271: the old static edge sent
# every resume to the developer, so a triage QA-escalation answer never
# reached triage). Only these three nodes emit ask_user questions;
# generic_agent has no ask path by design.
_RESUME_TARGETS: dict[str, str] = {
    "triage": "triage",
    "developer": "developer",
    "review": "review",
    "generic_agent": "generic_agent",
}


async def ask_user_interrupt(state: dict[str, Any], config: RunnableConfig) -> Command[str]:
    """Pause the pipeline — raise an interrupt with the pending questions.

    When resumed via Command(resume=answers), the pending questions are
    cleared, the user's answers are stored on state, and the graph re-enters
    the ASKING node (triage / developer / review) so its next invocation can
    include the answers in its prompt.
    """
    writer = _nodes.get_stream_writer()

    questions = state.get("pending_agent_questions", []) or []

    # RAV-1271 defense-in-depth: an interrupt with nothing to ask is an
    # upstream routing bug. Raising it anyway pauses the job on a question
    # nobody can see (no input row, nothing on any channel) and the executor
    # then ends the job in a corrupt completed-without-finished_at state.
    # Fail loudly instead.
    if not questions:
        from embry0.safety.error_codes import ErrorCode

        logger.error(
            "ask_user_interrupt_zero_questions",
            job_id=state.get("job_id"),
            current_stage=state.get("current_stage"),
        )
        writer(
            events.error(
                message="ask_user_interrupt reached with zero pending questions — failing instead of pausing on nothing",
                node="ask_user_interrupt",
            )
        )
        return Command(
            goto=END,
            update={
                "current_stage": "failed",
                "error_code": ErrorCode.EMPTY_INTERRUPT.value,
                "errors": ["ask_user_interrupt reached with zero pending questions (upstream routing bug)"],
            },
        )

    asking_node = questions[0].get("asking_node", "developer")

    writer(events.agent_paused_for_input(node=asking_node, count=len(questions)))
    logger.info("agent_ask_user_interrupt", node=asking_node, count=len(questions))

    # _nodes.interrupt() raises; the graph halts here until Command(resume=...) arrives.
    answers = _nodes.interrupt(
        {
            "asking_node": asking_node,
            "questions": questions,
            "reason": "agent_needs_info",
        }
    )

    return Command(
        goto=_RESUME_TARGETS.get(asking_node, "developer"),
        update={
            "pending_agent_questions": [],
            "user_answers": answers,
        },
    )
