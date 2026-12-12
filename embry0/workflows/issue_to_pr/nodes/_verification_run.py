"""The ``verification_run`` node: the job's check that its sandbox cannot run, run on the head it pushed.

Spec 2026-12-10, sections 4 and 9. A coding run that pushed, and whose
done-when check lets the route go on, comes here instead of its next step
while the job's verification runs are on (:func:`runs_on`); the step it
would have gone to waits in ``verification_run_next``. No agent runs here and
nothing is spent on a model. The node:

1. reads the commit the coding run pushed (the sandbox's tip of the job's
   branch) and the branch's tip on the forge, at the URL embry0 cloned from;
   when they differ the run is ``error`` (``head_moved``);
2. asks the engine (:class:`~embry0.workflows.verification_runs.engine.VerificationRunEngine`,
   ``configurable["verification_runs"]``) for the run's verdict, re-running a
   run that gave none up to ``error_retries`` times (D10);
3. decides (9.1): ``passed`` meets the items the run shows and goes on to
   ``verification_run_next``; ``failed`` or ``timed_out`` starts a fix round
   while rounds remain (no pause, no question, no card: 9.6); once they are
   spent, or after an ``error`` past its retries, the job's
   ``done_when.on_unmet`` decides (9.4).

A repository whose section says what it runs but not where (``not_configured``)
has verification off: the route goes on as if it had no command, and the job
says so once (section 17). Like every node here it self-routes via
``Command`` exclusively (RAV-1152).
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import structlog
from langchain_core.runnables import RunnableConfig
from langgraph.graph import END
from langgraph.types import Command

import embry0.workflows.issue_to_pr.nodes as _nodes
from embry0.execution import events, sandbox_git
from embry0.safety.redaction import job_secret_values
from embry0.services.job_settings import job_section
from embry0.settings.sections.verification_runs import VERIFICATION_RUNS, VerificationRunsSettings
from embry0.workflows.issue_to_pr.nodes._common import job_repository
from embry0.workflows.verification_runs.config import configuration_refusal
from embry0.workflows.verification_runs.engine import RunVerdict, VerificationRunEngine, new_request
from embry0.workflows.verification_runs.guidance import followup, outcome_words

logger = structlog.get_logger(__name__)

NODE = "verification_run"
#: The stage while the job waits on its run; it keeps its sandbox meanwhile (spec section 4).
RUNNING_STAGE = "verification_running"
#: The stage of a fix round: the coding step goes again with the failing run's output.
FIX_ROUND_STAGE = "verification_fix_round"
#: The stage a pause's continue gives a run that gave no verdict: one more run, no coding run.
RETRY_STAGE = "verification_run_retry"
#: The stages the job's done_when.on_unmet applies at: a failed or timed-out run with no fix round left, and a run
#: with no verdict after its retries (9.4).
FAILED_STAGE = "verification_run_failed"
ERRORED_STAGE = "verification_run_errored"
#: Where the route goes when a checkpoint carries no ``verification_run_next`` (a job resumed across a release).
_DEFAULT_NEXT = "review"


async def _forge_of(configurable: dict[str, Any], repo: str, job_id: str) -> str:
    from embry0.services.forge_resolver import resolve_forge

    try:
        return await resolve_forge(configurable.get("repos_repo"), repo, job_id=job_id)
    except Exception:  # noqa: BLE001 - the clone resolved it the same way; github is its default too
        logger.warning("verification_run_forge_unresolved", job_id=job_id, repo=repo, exc_info=True)
        return "github"


async def runs_on(state: dict[str, Any], configurable: dict[str, Any]) -> bool:
    """Whether the job's verification runs are on: its section (as it read it at start, D13) has a command, and
    says where it runs (anything but ``not_configured``, which is verification off: section 17)."""
    settings = job_section(state, VERIFICATION_RUNS)
    if not settings.command:
        return False
    repo = job_repository(state)
    forge = await _forge_of(configurable, repo, str(state.get("job_id") or ""))
    refusal = configuration_refusal(repo, forge, settings)
    return refusal is None or refusal.reason != "not_configured"


async def _pushed_head(state: dict[str, Any], configurable: dict[str, Any]) -> tuple[str | None, str | None]:
    """``(head, problem)``: the commit the coding run pushed (the sandbox's tip of the job's branch), and why it is
    not the branch's tip on the forge, or None when it is (spec section 4: the gate's tip read, three tries)."""
    from embry0.workflows.issue_to_pr.nodes._developer import _PROBE_NO_BRANCH, _branch_tip_command
    from embry0.workflows.issue_to_pr.nodes._verify import _forge_url
    from embry0.workflows.verification.runner import _branch_tip

    docker = configurable.get("docker")
    container = state.get("sandbox_container_id")
    branch = str(state.get("branch_name") or "")
    job_id = str(state.get("job_id") or "")
    if docker is None or not container or not branch:
        return None, "the job's sandbox or branch is not known"
    try:
        local = (
            await sandbox_git.run(
                docker, str(container), _branch_tip_command(branch), step=sandbox_git.GitStep.BRANCH_PROBE, timeout=15
            )
        ).strip()
    except Exception:  # noqa: BLE001 - an unreadable sandbox is no head
        logger.warning("verification_run_head_unreadable", job_id=job_id, exc_info=True)
        return None, "the sandbox's tip of the job's branch could not be read"
    if not local or local == _PROBE_NO_BRANCH or len(local) != 40:
        return None, "the sandbox has no tip of the job's branch"
    forge_url = await _forge_url(configurable, job_repository(state), job_id)
    if not forge_url:
        return local, "the job's repository on the forge is not known"
    try:
        listing = await sandbox_git.run_from_forge(
            docker,
            str(container),
            sandbox_git.command("ls-remote", forge_url, f"refs/heads/{branch}"),
            step=sandbox_git.GitStep.BRANCH_PROBE,
            timeout=30,
        )
    except Exception as exc:  # noqa: BLE001 - a branch the forge would not show is not the pushed head
        refused = sandbox_git.refusal_of(exc)
        return local, str(refused) if refused is not None else "the job's branch could not be read from the forge"
    tip = _branch_tip(listing or "", branch)
    if tip is None:
        return local, "the job's branch is not on the forge"
    if tip != local:
        return local, f"the branch's tip on the forge is {tip[:12]}, not the pushed {local[:12]}"
    return local, None


def _pr_number(state: dict[str, Any]) -> int | None:
    from embry0.forge_urls import parse_pr_url

    parsed = parse_pr_url(state.get("pr_url"))
    return parsed.number if parsed is not None else None


def _without_row(state: dict[str, Any], *, round: int, attempt: int, reason: str, detail: str) -> RunVerdict:  # noqa: A002
    """A run that could not even be asked for (no engine, no head): no row, an error all the same (D10)."""
    return RunVerdict(
        run_id="",
        status="error",
        head_sha="",
        round=round,
        attempt=attempt,
        reason=reason,  # type: ignore[arg-type]
        detail=detail,
        recorded=False,
    )


async def _persist_list(configurable: dict[str, Any], job_id: str, listed: dict[str, Any] | None) -> None:
    jobs_repo = configurable.get("jobs_repo")
    if listed is None or jobs_repo is None or not job_id:
        return
    try:
        await jobs_repo.update(job_id, done_when=listed)
    except Exception:  # noqa: BLE001 - the state's copy still drives the job
        logger.warning("verification_run_list_persist_failed", job_id=job_id, exc_info=True)


def _after(settings: VerificationRunsSettings, rounds: int) -> str:
    return "" if rounds <= 0 else (" after a fix round" if rounds == 1 else f" after {rounds} fix rounds")


async def verification_run_node(state: dict[str, Any], config: RunnableConfig) -> Command[str]:
    writer = _nodes.get_stream_writer()
    writer(events.node_started(node=NODE))
    configurable = (config or {}).get("configurable", {}) if isinstance(config, dict) else {}
    job_id = str(state.get("job_id") or "")
    settings = job_section(state, VERIFICATION_RUNS)
    nxt: Any = state.get("verification_run_next") or _DEFAULT_NEXT

    def say(message: str) -> None:
        writer(events.progress(message=message, node=NODE))

    def go_on(update: dict[str, Any]) -> Command[str]:
        writer(events.node_completed(node=NODE, action=str(update.get("current_stage") or "")))
        return Command(goto=nxt, update={"verification_run_next": None, **update})

    if not settings.command:
        return go_on({})
    repo = job_repository(state)
    forge = await _forge_of(configurable, repo, job_id)
    refusal = configuration_refusal(repo, forge, settings)
    if refusal is not None and refusal.reason == "not_configured":
        # Section 17: a command that says not where it runs is verification off for this repository (a
        # deployment-wide command reaches every repository), never an error that fails the fleet.
        if not state.get("verification_off_said"):
            say(
                f"Verification run: off for this repository, which has a command but no place to run it: {refusal.detail}."
            )
            logger.info("verification_run_not_configured", job_id=job_id, repo=repo, detail=refusal.detail)
        return go_on({"verification_off_said": True})

    jobs_repo = configurable.get("jobs_repo")
    if jobs_repo is not None and job_id:
        try:
            await jobs_repo.update(job_id, current_stage=RUNNING_STAGE)
        except Exception:  # noqa: BLE001 - a stage write never fails the job
            logger.warning("verification_run_stage_persist_failed", job_id=job_id, exc_info=True)

    engine: VerificationRunEngine | None = configurable.get("verification_runs")
    round_ = int(state.get("verification_fix_rounds") or 0)
    attempts = 1 + settings.error_retries + int(state.get("verification_extra_attempts") or 0)
    scrub_values = job_secret_values(state.get("user_env_vars"))
    verdict: RunVerdict | None = None
    for attempt in range(1, attempts + 1):
        head, problem = await _pushed_head(state, configurable)
        if engine is None:
            # Production always passes the engine (the app's wiring test): a graph without one runs no check, which
            # must never read as a pass.
            verdict = _without_row(
                state, round=round_, attempt=attempt, reason="backend_down", detail="no verification-run engine here"
            )
        elif head is None:
            verdict = _without_row(state, round=round_, attempt=attempt, reason="head_moved", detail=problem or "")
        else:
            request = new_request(
                job_id=job_id,
                repo=repo,
                forge=forge,
                branch=str(state.get("branch_name") or ""),
                base_branch=str(state.get("base_branch") or "main"),
                head_sha=head,
                pr_number=_pr_number(state),
                settings=settings,
            )
            if refusal is not None:
                verdict = await engine.no_verdict(
                    request, round=round_, attempt=attempt, reason=refusal.reason, detail=refusal.detail
                )
            elif problem is not None:
                verdict = await engine.no_verdict(
                    request, round=round_, attempt=attempt, reason="head_moved", detail=problem
                )
            else:
                verdict = await engine.run(request, round=round_, attempt=attempt, scrub_values=scrub_values, say=say)
        if verdict.status in ("passed", "failed", "timed_out"):
            break
        if attempt < attempts:
            say(
                f"Verification run {verdict.run_id or ''}: {outcome_words(verdict)}; running it again.".replace(
                    "  ", " "
                )
            )
    assert verdict is not None  # noqa: S101 - one attempt at least
    say(
        f"Verification run {verdict.run_id or ''} {outcome_words(verdict)}"
        + (f" on {verdict.head_sha[:12]}" if verdict.head_sha else "")
        + "."
    )
    summary = verdict.summary()
    from embry0.services.done_when import apply_verdict, as_list

    listed = as_list(state.get("done_when"))
    if verdict.status == "passed":
        decided = apply_verdict(
            listed, passed=True, evidence=f"verification run {verdict.run_id} passed on {verdict.head_sha[:12]}"
        )
        await _persist_list(configurable, job_id, decided)
        return go_on(
            {
                "verification_run": summary,
                "verification_followup": None,
                "current_stage": "verification_run_passed",
                **({"done_when": decided} if decided is not None else {}),
            }
        )

    rounds_allowed = settings.fix_rounds + int(state.get("verification_extra_rounds") or 0)
    if verdict.status in ("failed", "timed_out") and round_ < rounds_allowed:
        left = rounds_allowed - round_ - 1
        say(f"Verification run: fix round {round_ + 1} of {rounds_allowed}; the developer goes again on it.")
        writer(events.node_completed(node=NODE, action=FIX_ROUND_STAGE))
        return Command(
            goto="developer",
            update={
                "verification_run": summary,
                "verification_fix_rounds": round_ + 1,
                "verification_followup": followup(verdict, settings, rounds_left=left),
                "current_stage": FIX_ROUND_STAGE,
            },
        )
    return await _rounds_spent(state, configurable, verdict, settings, listed, go_on=go_on, say=say)


async def _rounds_spent(
    state: dict[str, Any],
    configurable: dict[str, Any],
    verdict: RunVerdict,
    settings: VerificationRunsSettings,
    listed: dict[str, Any] | None,
    *,
    go_on: Callable[[dict[str, Any]], Command[str]],
    say: Callable[[str], None],
) -> Command[str]:
    """The job's done_when.on_unmet, as it read it at start, for a run that did not pass after its rounds (9.4)."""
    from embry0.services.done_when import apply_verdict
    from embry0.workflows.issue_to_pr.nodes._done_when import unmet_action

    job_id = str(state.get("job_id") or "")
    judged = verdict.status in ("failed", "timed_out")
    stage = FAILED_STAGE if judged else ERRORED_STAGE
    rounds = int(state.get("verification_fix_rounds") or 0)
    words = outcome_words(verdict)
    evidence = f"verification run {verdict.run_id or '(not started)'} {words}"
    decided = apply_verdict(listed, passed=False, evidence=evidence)
    action = unmet_action(state)
    if action == "review" and decided is not None and isinstance(decided.get("report"), dict):
        decided = {**decided, "report": {**decided["report"], "on_unmet": "review"}}
    await _persist_list(configurable, job_id, decided)
    after = _after(settings, rounds)
    entry = f"The verification run {words}{after}" + (
        f"; failing tests: {', '.join(verdict.failing_tests[:10])}" if verdict.failing_tests else ""
    )
    followup_text = followup(verdict, settings, rounds_left=0) if judged and verdict.recorded else None
    update: dict[str, Any] = {
        "verification_run": verdict.summary(),
        "verification_followup": followup_text,
        **({"done_when": decided} if decided is not None else {}),
    }
    logger.info("verification_run_rounds_spent", job_id=job_id, status=verdict.status, action=action, rounds=rounds)
    if action == "review":
        say(f"{entry}. The change goes on along its route as it stands, and review judges it with the outcome.")
        return go_on({**update, "current_stage": stage})
    if action == "fail":
        from embry0.safety.error_codes import ErrorCode

        say(f"{entry}. The job fails, as its done_when.on_unmet says.")
        return Command(
            goto=END,
            update={
                **update,
                "verification_run_next": None,
                "current_stage": stage,
                "errors": [entry],
                "error_code": ErrorCode.VERIFICATION_RUN_FAILED.value,
            },
        )
    say(f"{entry}. The job pauses for a person.")
    return Command(goto="max_retries", update={**update, "current_stage": stage, "errors": [entry]})
