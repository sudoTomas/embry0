"""plan_route + finalize_output nodes (RAV-601/603).

``plan_route_node`` runs right after triage: it resolves the pipeline
template, validates it, linearizes it into the ``route_plan`` snapshot on
state, and mirrors ``job_kind``/``pipeline_template`` onto the job row.
``finalize_output_node`` is the terminal ``output`` template step and the
deliverable collection point (RAV-603): the last agent output becomes a
``report`` deliverable (mirrored into ``result_summary`` for list views and
completion comments), and files the agent left in /workspace/deliverables/
are uploaded to MinIO as ``artifact`` deliverables. The executor persists
``state["deliverables"]`` as rows at job completion.
"""

from __future__ import annotations

import mimetypes
import posixpath
import re
from typing import Any

import structlog
from langchain_core.runnables import RunnableConfig
from langgraph.config import get_stream_writer

from embry0.execution import events, sandbox_files
from embry0.services.slop import is_slop, parse_work_nature
from embry0.storage.database import StoredValueTooDeep
from embry0.workflows._validation import validate_graph_definition
from embry0.workflows.issue_to_pr.route_plan import (
    GENERIC_AGENT_TYPES,
    LEGACY_ROUTE_PLAN,
    build_route_plan,
    coding_agent_of,
    triage_template_config,
    with_roles,
)
from embry0.workflows.row_behaviour import (
    CODER,
    builtin_coders,
    builtin_roles,
    builtin_template,
    code_job_problem,
    coder_steps_problem,
    full_pipeline_problem,
    leader,
    offered_to_triage,
    recorded_kind,
    roles_by_type,
)

logger = structlog.get_logger(__name__)

# plan_route treats these pipeline_template values as "no explicit template":
# "standard"/"routine" are triage's pre-RAV-601 free-form vocabulary.
_LEGACY_TEMPLATE_VALUES = {"", "standard", "routine"}

RESULT_SUMMARY_MAX_CHARS = 10_000

# RAV-1074: cap for the clean, deliverable-derived one-liner that rides the
# job.completed/job.failed webhook payload (chat consumers render it as a
# single paragraph). Separate from RESULT_SUMMARY_MAX_CHARS, which bounds the
# raw denormalized copy that parse_proposal and the completion comments read.
NOTIFICATION_SUMMARY_MAX_CHARS = 280


def job_title_from_task(task: str | None, *, limit: int = 140) -> str:
    """First meaningful line of a job's task text — the title a human wrote.

    Jobs are created with ``task = issue.title + "\\n\\n" + issue.body``
    (``_executor_run``), so the first non-empty line is the title. Webhook
    consumers previously had only ``job_id`` to identify a job with, which
    makes every notification read the same and forces the reader into the
    dashboard to find out what happened.

    Markdown heading markers are stripped and the line is truncated — the rest
    of the issue body is not the caller's business. Only ``#`` runs followed
    by whitespace are markers: a title like ``#123 fix the thing`` keeps its
    issue ref.
    """
    for line in (task or "").splitlines():
        stripped = re.sub(r"^#+(\s+|$)", "", line.strip()).strip()
        if stripped:
            return stripped[:limit] + ("\u2026" if len(stripped) > limit else "")
    return ""


def build_notification_summary(result: dict[str, Any]) -> str:
    """Derive a clean one-line summary for job-completion notifications.

    RAV-1074: the webhook forwarded ``result_summary`` raw, so Telegram quoted
    the developer's stream-of-consciousness. Prefer a deliverable-derived line;
    ``result_summary`` itself is left untouched (the watcher's ``parse_proposal``
    and the Linear/GitHub completion comments still read the full raw copy).

    Order: PR link (code jobs) → watcher-proposal ``TITLE:`` line → first
    non-empty paragraph of the report/agent output → empty.
    """
    pr_url = str(result.get("pr_url") or "").strip()
    if pr_url:
        return f"PR opened: {pr_url}"

    summary = str(result.get("result_summary") or "").strip()
    if not summary:
        return ""

    # Watcher proposals carry the plain-text TITLE:/SEVERITY:/FINGERPRINT:/BODY:
    # contract — surface just the TITLE line.
    for line in summary.splitlines():
        stripped = line.strip()
        if stripped.upper().startswith("TITLE:"):
            title = stripped[len("TITLE:") :].strip()
            if title:
                return title[:NOTIFICATION_SUMMARY_MAX_CHARS]
            break

    # Otherwise the first non-empty paragraph (up to the first blank line).
    paragraph: list[str] = []
    for line in summary.splitlines():
        if line.strip():
            paragraph.append(line.strip())
        elif paragraph:
            break
    lead = " ".join(paragraph).strip() or summary
    return lead[:NOTIFICATION_SUMMARY_MAX_CHARS]


# RAV-603 artifact collection. Files the agent placed under this sandbox dir
# become artifact deliverables. Separate bucket from qa-artifacts: that one
# carries a lifecycle expiry and an attempt-numbered key layout; deliverables
# are the job's product and keep indefinitely under {job_id}/{relpath}.
DELIVERABLES_DIR = "/workspace/deliverables"
DELIVERABLES_BUCKET = "job-deliverables"
MAX_ARTIFACT_COUNT = 20
MAX_ARTIFACT_BYTES = 10 * 1024 * 1024  # per file
MAX_ARTIFACT_TOTAL_BYTES = 50 * 1024 * 1024  # across all of a job's artifacts
MAX_LISTING_BYTES = 8 * 1024 * 1024  # the NUL-delimited listing of the deliverables directory
_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f]")


class TemplateInvalidError(RuntimeError):
    """An explicitly requested template failed validation and no fallback exists."""


# RAV-1285: template agent_type → the physical LangGraph node whose
# node_started/node_completed stream events represent it. The frontend uses
# this (via each graph node's ``physical_node``) to light nodes up live.
# ``qa`` is special — the QA chain streams qa_* events, not node_started.
# Every type not listed is an agent_definitions row and runs on
# generic_agent (spec 3.5), so the lookup defaults to it, but for a coder's,
# which runs on the developer node (#395).
_PHYSICAL_NODE: dict[str, str] = {
    "triage": "triage",
    "reviewer": "review",
    "review": "review",
    "qa": "qa",
    "output": "finalize_output",
    **dict.fromkeys(GENERIC_AGENT_TYPES, "generic_agent"),
}

_NODE_SPACING_X = 230
_NODE_BASE_X = 40
_NODE_BASE_Y = 120


def build_pipeline_graph(
    *,
    job_id: str,
    plan: list[dict[str, Any]],
    graph_definition: dict[str, Any] | None = None,
    template_name: str | None = None,
    coders: frozenset[str] | None = None,
) -> dict[str, Any]:
    """The job's real pipeline graph, in the frontend PipelineGraph shape.

    RAV-1285: the job-logs page always listened for a ``pipeline_graph``
    stream event that nothing ever emitted. This builds one from the truth
    the router runs on — the resolved template's ``graph_definition`` when
    one won (positions/labels/edges preserved), or a synthesized linear
    chain from the route plan on the legacy path. A ``triage`` node is
    prepended when the template doesn't declare one: triage always runs as
    the selector, and a live view that hides the first minute of the job
    would look broken. Every node carries ``physical_node`` so the frontend
    can map node_started/node_completed events onto graph nodes. A step of one
    of ``coders`` (the agents with the coder role; the built-in ones when not
    given) is the developer node's.
    """
    coder_set = builtin_coders() if coders is None else coders

    def _mk_node(node_id: str, agent_type: str, index: int, source: dict[str, Any] | None = None) -> dict[str, Any]:
        position = (source or {}).get("position") or {}
        return {
            "node_id": node_id,
            "agent_type": agent_type,
            "label": (source or {}).get("label") or agent_type,
            "position": {
                "x": position.get("x", _NODE_BASE_X + index * _NODE_SPACING_X),
                "y": position.get("y", _NODE_BASE_Y),
            },
            "physical_node": "developer"
            if agent_type in coder_set
            else _PHYSICAL_NODE.get(agent_type, "generic_agent"),
        }

    nodes: list[dict[str, Any]] = []
    edges: list[dict[str, Any]] = []

    if graph_definition and graph_definition.get("nodes"):
        src_nodes = list(graph_definition.get("nodes") or [])
        for i, n in enumerate(src_nodes):
            nodes.append(_mk_node(str(n.get("node_id") or f"node-{i}"), str(n.get("agent_type") or ""), i, n))
        for e in graph_definition.get("edges") or []:
            edges.append(
                {
                    "edge_id": str(e.get("edge_id") or f"{e.get('source')}->{e.get('target')}"),
                    "source": str(e.get("source") or ""),
                    "target": str(e.get("target") or ""),
                    "edge_type": e.get("edge_type", "flow"),
                }
            )
        if not any(n["agent_type"] == "triage" for n in nodes):
            # Root = the node with no incoming flow edge (validated single-linear).
            targets = {e["target"] for e in edges if e["edge_type"] == "flow"}
            root = next((n for n in nodes if n["node_id"] not in targets), None)
            triage = _mk_node("triage", "triage", 0)
            if root is not None:
                triage["position"] = {
                    "x": min(n["position"]["x"] for n in nodes) - _NODE_SPACING_X,
                    "y": root["position"]["y"],
                }
                edges.insert(
                    0, {"edge_id": "triage->root", "source": "triage", "target": root["node_id"], "edge_type": "flow"}
                )
            nodes.insert(0, triage)
    else:
        chain = [{"node_id": "triage", "agent_type": "triage"}] + [
            {"node_id": str(s.get("node_id") or s.get("agent_type")), "agent_type": str(s.get("agent_type") or "")}
            for s in plan
        ]
        for i, step in enumerate(chain):
            nodes.append(_mk_node(step["node_id"], step["agent_type"], i))
            if i > 0:
                prev = chain[i - 1]["node_id"]
                edges.append(
                    {
                        "edge_id": f"{prev}->{step['node_id']}",
                        "source": prev,
                        "target": step["node_id"],
                        "edge_type": "flow",
                    }
                )

    src_meta = (graph_definition or {}).get("metadata") or {}
    return {
        "graph_id": f"route-{job_id}",
        "name": template_name or "standard pipeline",
        "description": (graph_definition or {}).get("description") or "",
        "nodes": nodes,
        "edges": edges,
        "metadata": {
            "max_total_budget_usd": src_meta.get("max_total_budget_usd", 0.0),
            "max_total_loops": src_meta.get("max_total_loops", 0),
            "created_by": "triage",
            "template_id": template_name,
        },
    }


async def _audit_slop_route_skipped(config: Any, state: dict[str, Any], template: str, problem: str) -> None:
    """The audit row of a slop route not taken because its template no longer fits; never stops the job."""
    from embry0.audit.helpers import emit_audit

    configurable = (config or {}).get("configurable") or {}
    app_config = configurable.get("embry0_config")
    try:
        await emit_audit(
            configurable.get("db"),
            "job.slop_route.skipped",
            actor="embry0:slop",
            details={"job_id": str(state.get("job_id") or ""), "template": template, "problem": problem},
            audit_log_path=getattr(app_config, "audit_log_path", None),
        )
    except Exception:  # noqa: BLE001 - a lost audit row never stops the job
        logger.warning("plan_route_slop_audit_failed", job_id=state.get("job_id"), exc_info=True)


async def _find_template(
    templates_repo: Any, *, name: str | None = None, kind: str | None = None
) -> dict[str, Any] | None:
    """Match by name or default_for_kind, then fetch the FULL row.

    list_all() is a summary projection without graph_definition — the
    follow-up get() pulls the graph the linearizer needs.
    """
    rows = await templates_repo.list_all()
    for row in rows:
        if (name is not None and row.get("name") == name) or (kind is not None and row.get("default_for_kind") == kind):
            full: dict[str, Any] | None = await templates_repo.get(row["id"])
            return full or dict(row)
    return None


async def template_row(templates_repo: Any, name: str) -> dict[str, Any] | None:
    """The template ``name``'s row, for what it says about its jobs (#167); None when there is none.

    Without a repository (no database) the built-in template as seeded
    answers (``row_behaviour.builtin_template``): every deployment has those
    rows. A read that fails raises its error: the seed's answer is no
    stand-in for it, since an operator may have changed the row. Each
    caller says what an unknown row means.
    """
    if not name or name in _LEGACY_TEMPLATE_VALUES:
        return None
    if templates_repo is None:
        return builtin_template(name)
    return await _find_template(templates_repo, name=name)


async def pinned_template(state: dict[str, Any], templates_repo: Any) -> dict[str, Any] | None:
    """The row of the template the job named up front (``pipeline_template_request``), or None.

    Only such a template is known before triage runs; one that triage picks,
    or a kind default, is resolved after it (``template_row``). None too when
    the templates cannot be read: then no route is fixed, and triage runs.
    """
    name = str(state.get("pipeline_template_request") or "")
    try:
        return await template_row(templates_repo, name)
    except Exception:
        logger.warning("template_lookup_failed", template=name, exc_info=True)
        return None


async def _offered_to_triage(templates_repo: Any, name: str) -> bool:
    """Whether triage may pick ``name``: its row's ``offered_to_triage``; a name with no row is (it is not
    found later, and logged); when the templates cannot be read, no (the kind default routes instead)."""
    try:
        return offered_to_triage(await template_row(templates_repo, name))
    except Exception:
        logger.warning("template_lookup_failed", template=name, exc_info=True)
        return False


async def pinned_triage_template_config(state: dict[str, Any], templates_repo: Any) -> dict[str, Any] | None:
    """The triage node config of the template the job named up front (#468).

    Best-effort: a lookup failure leaves triage on its usual model.
    """
    if templates_repo is None:
        return None
    return triage_config_of(await pinned_template(state, templates_repo))


def triage_config_of(row: dict[str, Any] | None) -> dict[str, Any] | None:
    """The overrides of a template row's triage node (#468); None for no row or a node that sets nothing."""
    if row is None:
        return None
    return triage_template_config(row.get("graph_definition") or {})


async def _known_agent_types(config: RunnableConfig) -> set[str] | None:
    """The agent_definitions types a job can run now (``runs_in_jobs``), for the validator; None without a database.

    A read failure is logged and treated like no database (the builtin seed
    types): a template naming a custom agent is then skipped with the usual
    log rather than crashing the job, and the kind default runs.
    """
    db = config["configurable"].get("db")
    if db is None:
        return None
    try:
        from embry0.storage.repositories.agent_definitions import AgentDefinitionsRepository

        return {
            str(row["type"]) for row in await AgentDefinitionsRepository(db).list_all() if row.get("runs_in_jobs", True)
        }
    except StoredValueTooDeep:
        raise  # routing would know no agents (#527)
    except Exception:
        logger.warning("plan_route_agent_types_unavailable", exc_info=True)
        return None


async def _known_roles(config: RunnableConfig) -> dict[str, frozenset[str]]:
    """The roles each agent a job can run holds now (#395, ``row_behaviour.roles_by_type``); the built-in ones'
    without a database.

    A read failure is logged and answered by the built-in ones, as
    :func:`_known_agent_types` treats one: a template naming an agent of the
    deployment's own is then skipped by the validator anyway.
    """
    db = config["configurable"].get("db")
    if db is None:
        return builtin_roles()
    try:
        from embry0.storage.repositories.agent_definitions import AgentDefinitionsRepository

        return roles_by_type(await AgentDefinitionsRepository(db).list_all())
    except StoredValueTooDeep:
        raise  # routing would know no agents (#527)
    except Exception:
        logger.warning("plan_route_roles_unavailable", exc_info=True)
        return builtin_roles()


async def plan_route_node(state: dict[str, Any], config: RunnableConfig) -> dict[str, Any]:
    """Resolve template → route_plan snapshot. Resolution order:

    1. triage's explicit ``pipeline_template`` name (legacy values skipped,
       and a template triage is not offered, which runs only when the job
       names it: ``offered_to_triage``, #167), or, for a code job judged
       slop, the template its repository's ``slop_policy`` routes it to
       (#169) when the policy routes and the verdict's score reaches its
       threshold;
    2. the template whose ``default_for_kind`` matches the job_kind;
    3. the legacy synthesized plan (bit-for-bit today's dev→review→qa chain).

    An invalid template falls through to the next tier — except an
    *explicitly requested* invalid template with no kind default, which
    fails loudly (silently-wrong routing would be worse). The slop route is
    a policy's, not a person's: one that is gone, invalid, no longer takes
    a code job, or lacks the review and QA steps a pinned job keeps, is
    logged and falls through, and never fails the job.

    #306: a job working a watcher-origin case (``pin_full_pipeline``) always
    runs the full code pipeline — the ``code`` kind default (review and QA),
    or the legacy plan. Triage's template pick and job kind are ignored for
    it, so triage cannot route an unattended self-healing fix to
    ``quick-fix`` or to a kind without review. An operator's explicit
    ``pipeline_template_request`` still wins: that is a person's call.
    """
    writer = get_stream_writer()
    writer(events.node_started(node="plan_route"))

    decision = state.get("triage_decision") or {}
    job_kind = str(decision.get("job_kind") or "code")
    requested = str(decision.get("pipeline_template") or "")
    if state.get("pin_full_pipeline") and (requested not in _LEGACY_TEMPLATE_VALUES or job_kind != "code"):
        logger.info(
            "plan_route_triage_pick_overridden",
            job_id=state.get("job_id"),
            reason="watcher-origin case runs the full pipeline",
            triage_template=requested or None,
            triage_kind=job_kind,
        )
        requested, job_kind = "", "code"
    explicit = requested not in _LEGACY_TEMPLATE_VALUES

    # RAV-1058: a template named on JobCreateRequest.pipeline_template is an
    # operator instruction — it outranks triage's pick. Surfaced on state by
    # IssueExecutor._run_workflow (the job-row column itself is overwritten
    # with the resolved name below, so the request rides its own state key).
    requested_user = str(state.get("pipeline_template_request") or "")
    explicit_user = requested_user not in _LEGACY_TEMPLATE_VALUES
    templates_repo = config["configurable"].get("pipeline_templates_repo")

    # A template triage is not offered (its row's offered_to_triage, #167: a
    # specialist's, say) runs only when the job names it, so triage's pick of
    # one is dropped and the kind default routes.
    if explicit and requested != requested_user and not await _offered_to_triage(templates_repo, requested):
        logger.info(
            "plan_route_triage_pick_overridden",
            job_id=state.get("job_id"),
            reason="a template triage is not offered runs only when the job names it",
            triage_template=requested,
            triage_kind=job_kind,
        )
        requested, explicit = "", False

    # Slop dungeon (spec 2026-10-25): a code job triage judged slop, not a
    # bug, runs the cleanup its repository's slop_policy names (#169), as the
    # job read it when it started: unless the policy is off for it, or the
    # verdict's score is below its threshold. A job pinned to the full
    # pipeline (a watcher-origin case, #306) takes it only when its route has
    # review and QA steps. A template a person named wins below. A route
    # template that is gone, no longer takes a code job, or lacks the steps a
    # pinned job keeps, is logged and the job takes the route its kind
    # defaults to.
    from embry0.services.job_settings import job_section
    from embry0.settings.sections.slop_policy import SLOP_POLICY

    policy = job_section(state, SLOP_POLICY)
    work_nature = parse_work_nature(decision.get("work_nature"), kinds=policy.kinds)
    slop_route: str | None = None
    if is_slop(work_nature) and job_kind == "code":
        score = int((work_nature or {}).get("slop_score") or 0)
        if not policy.enabled or score < policy.min_score_to_route:
            logger.info(
                "plan_route_slop_not_routed",
                job_id=state.get("job_id"),
                reason=(
                    "slop_policy.enabled is false"
                    if not policy.enabled
                    else f"its slop score is below slop_policy.min_score_to_route ({policy.min_score_to_route})"
                ),
                slop_score=score,
            )
        else:
            logger.info(
                "plan_route_slop_cleanup",
                job_id=state.get("job_id"),
                triage_template=requested or None,
                slop_score=score,
                template=policy.route_template,
            )
            slop_route = policy.route_template
            requested, explicit = slop_route, True

    plan: list[dict[str, Any]] | None = None
    resolved_name: str | None = None
    resolved_kind: str | None = None
    resolved_graph: dict[str, Any] | None = None
    resolved_row: dict[str, Any] | None = None
    explicit_invalid = False
    # #395: the roles each agent holds, as their rows say now; recorded on the plan's steps below.
    held = await _known_roles(config)
    coders = frozenset(name for name, roles in held.items() if CODER in roles)

    if templates_repo is not None:
        candidates: list[tuple[str, dict[str, Any] | None]] = []
        if explicit_user:
            candidates.append(("explicit", await _find_template(templates_repo, name=requested_user)))
        if explicit and requested != requested_user:
            tier = "slop" if requested == slop_route else "explicit"
            candidates.append((tier, await _find_template(templates_repo, name=requested)))
        candidates.append(("kind_default", await _find_template(templates_repo, kind=job_kind)))

        agent_types = await _known_agent_types(config)
        for tier, row in candidates:
            if row is None:
                if tier in ("explicit", "slop"):
                    logger.warning(
                        "plan_route_template_not_found",
                        requested=requested_user or requested,
                        job_kind=job_kind,
                        **({"slop_route": True} if tier == "slop" else {}),
                    )
                continue
            if tier == "slop":
                unfit = code_job_problem(row, coders)
                if unfit is None and state.get("pin_full_pipeline"):
                    unfit = full_pipeline_problem(row)
                if unfit is not None:
                    # A write checked the template, and the guard keeps an operator's change from making it unfit;
                    # a start-up seed rewriting a built-in's graph is not guarded (#664 review). The job takes the
                    # route its kind defaults to, logged and audited.
                    logger.warning("plan_route_slop_template_unfit", template=row["name"], problem=unfit)
                    await _audit_slop_route_skipped(config, state, str(row["name"]), unfit)
                    continue
            graph = row.get("graph_definition") or {}
            problems = validate_graph_definition(row["name"], graph, agent_types)
            # A role set on an agent after the template was saved can give it a second coder step.
            if (two_coders := coder_steps_problem(str(row["name"]), graph, coders)) is not None:
                problems = [*problems, two_coders]
            if problems:
                logger.warning("plan_route_template_invalid", template=row["name"], problems=problems)
                if tier == "explicit":
                    explicit_invalid = True
                continue
            plan = build_route_plan(graph)
            resolved_name = row["name"]
            resolved_kind = recorded_kind(row)
            resolved_graph = graph
            resolved_row = row
            break

    if plan is None:
        if explicit_invalid:
            raise TemplateInvalidError(
                f"Requested pipeline template {(requested_user or requested)!r} is invalid and no default "
                f"template exists for job_kind {job_kind!r}"
            )
        # Legacy fallback — today's behavior, also covers pre-RAV-601 jobs.
        plan = [dict(step) for step in LEGACY_ROUTE_PLAN]
        resolved_name = None
    # #395: each step's roles as the rows say now, so a later edit of an agent's row changes no job planned.
    plan = with_roles(plan, held)

    # RAV-1075: report the kind the resolved template actually runs, not
    # triage's opinion. When a template wins (user-requested or kind-default)
    # its ``default_for_kind`` is the honest job_kind — a watcher run pinned to
    # ``analysis-default`` is an analysis job even if triage guessed ``code``.
    # A template that is no kind's default says its jobs' kind on its row
    # (``job_kind``, #167: a specialist's is analysis). Otherwise fall back to
    # triage's kind (the legacy path, a template that says none).
    # Triage's raw opinion stays in state["triage_decision"] for audit.
    effective_kind = resolved_kind or job_kind

    # Mirror onto the job row for dashboard filtering — best-effort.
    jobs_repo = config["configurable"].get("jobs_repo")

    # Done when (spec 2026-10-26): a code job's finish line — triage's list,
    # else the ticket's acceptance criteria (under the headings of the job's
    # done_when.ticket_sections, #182), else none. A list a person set on the
    # job (an early edit is on the row before triage runs) wins.
    done_when = None
    if effective_kind == "code":
        from embry0.services.done_when import person_list, resolve
        from embry0.settings.sections.done_when import DONE_WHEN

        done_when = await person_list(jobs_repo, str(state.get("job_id") or ""), state.get("done_when"))
        done_when = done_when or resolve(
            decision.get("done_when"),
            str(state.get("task") or ""),
            ticket_sections=job_section(state, DONE_WHEN).ticket_sections,
        )
        # Spec 2026-12-10, 9.3: the list triage drafted or the ticket gave, nobody marked, is marked by the
        # repository's covers phrases once, as it is stored here, while its verification runs are on. The stored
        # list decides from then on: a person's list keeps exactly the marks the person gave it, so an item a
        # person took back from the run is never marked again.
        from embry0.services.done_when import mark_covered
        from embry0.settings.sections.verification_runs import VERIFICATION_RUNS
        from embry0.workflows.issue_to_pr.nodes._verification_run import runs_on

        if done_when and done_when.get("source") != "person" and await runs_on(state, config["configurable"]):
            done_when = mark_covered(done_when, job_section(state, VERIFICATION_RUNS).covers)
    # #167: who codes the job and who leads its template, as they are now:
    # progression and the world credit the job from these, so a later edit
    # of the template row changes no credit it earned.
    coding_agent = coding_agent_of(plan)
    if jobs_repo is not None:
        try:
            await jobs_repo.update(
                state.get("job_id", ""),
                job_kind=effective_kind,
                coding_agent=coding_agent,
                leader_agent=leader(resolved_row),
                **({"pipeline_template": resolved_name} if resolved_name else {}),
                **({"work_nature": work_nature} if work_nature is not None else {}),
                **({"done_when": done_when} if done_when is not None else {}),
            )
        except Exception:
            logger.warning("plan_route_job_row_update_failed", job_id=state.get("job_id"), exc_info=True)

    logger.info(
        "route_planned",
        job_id=state.get("job_id"),
        job_kind=effective_kind,
        triage_kind=job_kind,
        template=resolved_name or "(legacy fallback)",
        steps=[s["agent_type"] for s in plan],
    )
    # RAV-1285: the job-logs pipeline panel listens for this event — emit the
    # real graph the router will run. It rides the custom stream into
    # _broadcast_event, so it is persisted to job_logs AND broadcast: live
    # viewers, WS-replay late joiners, and the REST fallback all receive it.
    writer(
        events.pipeline_graph(
            graph=build_pipeline_graph(
                job_id=str(state.get("job_id") or ""),
                plan=plan,
                graph_definition=resolved_graph,
                template_name=resolved_name,
                coders=coders,
            ),
            node="plan_route",
        )
    )

    writer(
        events.node_completed(
            node="plan_route",
            job_kind=effective_kind,
            template=resolved_name or "legacy",
        )
    )
    return {
        "job_kind": effective_kind,
        "route_plan": plan,
        "route_cursor": 0,
        "route_template_name": resolved_name,
        "work_nature": work_nature,
        "coding_agent": coding_agent,
        "done_when": done_when,
    }


async def _collect_artifacts(state: dict[str, Any], config: RunnableConfig) -> list[dict[str, Any]]:
    """Upload /workspace/deliverables/* files to MinIO as artifact deliverables.

    Best-effort by design: no docker/minio/container (tests, minimal
    deploys, sandbox already gone) or any per-file failure returns/skips
    with a WARNING — artifact collection must never fail the job.

    Paths come from the deliverables directory NUL-delimited (a file name may
    hold a newline), each is normalised and refused unless it stays under the
    directory, and the bytes are read **as the agent** with a per-file byte
    cap, so a listing a job arranged cannot make embry0 read a file the job
    could not read itself. Caps: :data:`MAX_ARTIFACT_COUNT` files,
    :data:`MAX_ARTIFACT_BYTES` each, :data:`MAX_ARTIFACT_TOTAL_BYTES` total,
    all enforced by the reader (not by a listed size); files beyond the caps
    are logged and skipped, not silently dropped.
    """
    configurable = (config or {}).get("configurable", {}) if isinstance(config, dict) else {}
    docker = configurable.get("docker")
    minio = configurable.get("qa_minio")
    container = state.get("sandbox_container_id")
    job_id = str(state.get("job_id") or "")
    if docker is None or minio is None or not container or not job_id:
        return []

    list_cmd = [
        "bash",
        "-c",
        f"test -d {DELIVERABLES_DIR} && find {DELIVERABLES_DIR} -type f -print0 || true",
    ]
    try:
        # Bytes, capped and unstripped: a NUL-delimited name may end in a space,
        # and nothing a process in the sandbox writes into the pipe is buffered
        # past the cap.
        raw = await docker.run_cmd_bytes(
            docker.build_exec_cmd(container, list_cmd), timeout=30, max_bytes=MAX_LISTING_BYTES
        )
    except Exception:
        logger.warning("deliverables_list_failed", job_id=job_id, exc_info=True)
        return []

    base = DELIVERABLES_DIR.rstrip("/")
    paths: list[str] = []
    for entry in raw.split(b"\0"):
        if not entry:
            continue
        try:
            path = entry.decode()
        except UnicodeDecodeError:
            logger.warning("deliverable_name_refused", job_id=job_id, reason="not utf-8", path=repr(entry[:200]))
            continue
        normalised = posixpath.normpath(path)
        if normalised != base and not normalised.startswith(base + "/"):
            logger.warning("deliverable_outside_dir", job_id=job_id, path=path[:200])
            continue
        if _CONTROL_CHARS.search(normalised):
            # A newline or tab in a name would end up in a storage key and a title.
            logger.warning("deliverable_name_refused", job_id=job_id, reason="control character", path=repr(path[:200]))
            continue
        paths.append(normalised)
    if not paths:
        return []

    try:
        await minio.ensure_bucket(DELIVERABLES_BUCKET)
    except Exception:
        logger.warning("deliverables_bucket_failed", job_id=job_id, exc_info=True)
        return []

    if len(paths) > MAX_ARTIFACT_COUNT:
        logger.warning("deliverables_count_capped", job_id=job_id, found=len(paths), kept=MAX_ARTIFACT_COUNT)
    artifacts: list[dict[str, Any]] = []
    total = 0
    for path in sorted(paths)[:MAX_ARTIFACT_COUNT]:
        rel = posixpath.relpath(path, base)
        try:
            data = await sandbox_files.read_regular_file(docker, container, path, limit=MAX_ARTIFACT_BYTES)
        except sandbox_files.SandboxReadRefused as exc:
            logger.warning("deliverable_read_refused", job_id=job_id, path=rel, reason=exc.reason)
            continue
        except Exception:
            logger.warning("deliverable_read_failed", job_id=job_id, path=rel, exc_info=True)
            continue
        if total + len(data) > MAX_ARTIFACT_TOTAL_BYTES:
            logger.warning("deliverables_total_capped", job_id=job_id, path=rel, total=total)
            break
        try:
            media_type = mimetypes.guess_type(rel)[0] or "application/octet-stream"
            key = f"{job_id}/{rel}"
            await minio.put_object(DELIVERABLES_BUCKET, key, data, content_type=media_type)
        except Exception:
            logger.warning("deliverable_upload_failed", job_id=job_id, path=rel, exc_info=True)
            continue
        total += len(data)
        artifacts.append(
            {
                "type": "artifact",
                "title": rel,
                "storage_bucket": DELIVERABLES_BUCKET,
                "storage_key": key,
                "media_type": media_type,
                "size_bytes": len(data),
            }
        )
    return artifacts


async def finalize_output_node(state: dict[str, Any], config: RunnableConfig) -> dict[str, Any]:
    """Terminal ``output`` step: collect the job's deliverables (RAV-603).

    - The last non-error agent output becomes a ``report`` deliverable and
      is mirrored (truncated) into ``result_summary`` — list views and the
      Linear/GitHub completion comments keep reading the denormalized copy.
    - Files under /workspace/deliverables/ become ``artifact`` deliverables
      in MinIO (best-effort; see :func:`_collect_artifacts`).

    The ``pr`` deliverable is NOT built here: code-kind jobs usually end
    without an ``output`` step, so the executor synthesizes it from
    ``pr_url`` at completion for every job uniformly. A context audit whose
    job asks for one (``open_pr``, ADR 0022) pushes its report's patch here,
    after the artifacts are collected, and the executor opens that PR. A map
    of a repository's areas (``areas_proposal_id``, spec 2026-11-10) reads the
    document its report carries into the state instead; the executor stores
    it on the map's proposal for a person to apply.
    """
    writer = get_stream_writer()
    writer(events.node_started(node="finalize_output"))

    report = ""
    for entry in reversed(state.get("agent_outputs") or []):
        if not entry.get("is_error") and (entry.get("output") or "").strip():
            report = str(entry["output"]).strip()
            break
    summary = report[:RESULT_SUMMARY_MAX_CHARS]

    deliverables: list[dict[str, Any]] = []
    if summary:
        deliverables.append(
            {
                "type": "report",
                "title": f"{state.get('job_kind') or 'job'} report",
                "content": summary,
            }
        )
    deliverables.extend(await _collect_artifacts(state, config))

    delivered: dict[str, Any] = {}
    if state.get("areas_proposal_id"):
        from embry0.workflows.issue_to_pr.areas_report import map_outcome

        # A map of a repository's areas (spec 2026-11-10): the document its report carries waits for a person
        # on the map's proposal, which the executor stores at completion. Nothing is pushed.
        delivered = map_outcome(report)
    elif state.get("open_pr") and report:
        from embry0.workflows.issue_to_pr.audit_delivery import deliver_audit_patch

        # ADR 0022: a context audit's job pushes the patch its report carries.
        delivered = await deliver_audit_patch(state, config, report)

    writer(events.node_completed(node="finalize_output", deliverables=len(deliverables)))
    return {
        "result_summary": summary,
        "deliverables": deliverables,
        "current_stage": "output_finalized",
        **delivered,
    }
