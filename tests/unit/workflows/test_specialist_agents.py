"""The nine specialist agents: their seeds, their routes, and every list of
agent types that has to accept them."""

import json
import re
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from embry0.agents.output_text import MAX_OUTPUT_CHARS, tail_on_line_boundary
from embry0.orchestration.nodes.agent import DEFAULT_AGENT_MAX_TURNS
from embry0.safety.patterns import is_dangerous_command
from embry0.services.instruction_files import INSTRUCTION_FILE_GLOBS
from embry0.services.standards import MAX_FINDING_ROWS
from embry0.storage.repositories.agent_definitions import BUILTIN_SEED
from embry0.storage.seeds.pipeline_templates_builtin import BUILTIN_PIPELINE_TEMPLATES
from embry0.workflows._validation import validate_graph_definition
from embry0.workflows.issue_to_pr import plan_route
from embry0.workflows.issue_to_pr.generic_agent import (
    DEFAULT_GENERIC_AGENT_TIMEOUT_SECONDS,
    GENERIC_AGENT_TIMEOUT_SECONDS,
    generic_agent_node,
)
from embry0.workflows.issue_to_pr.nodes import triage_node
from embry0.workflows.issue_to_pr.route_plan import (
    AGENT_TYPE_TO_NODE,
    GENERIC_AGENT_TYPES,
    build_route_plan,
    next_route,
    step_template_config,
)
from embry0.workflows.issue_to_pr.specialist_agents import (
    CONTEXT_AUDITOR_SYSTEM_PROMPT,
    REPORT_TARGET_CHARS,
    SPECIALIST_AGENT_TYPES,
)
from embry0.workflows.row_behaviour import (
    TEMPLATE_DEFAULTS,
    fixed_route,
    leader,
    offered_to_triage,
    recorded_kind,
)

# Agent type -> the template that routes a job to it. Written out rather than
# imported, so dropping or renaming one fails here.
SPECIALISTS = {
    "kintsugi": "kintsugi-trace",
    "gardener": "garden",
    "interrogator": "interrogate",
    "why": "why",
    "how": "how",
    "blast-radius": "blast-radius",
    "comment-sicko": "comment-pass",
    "design-auditor": "design-audit",
    "context-auditor": "context-audit",
    "area-mapper": "map-areas",
}
READ_ONLY_TOOLS = ["Read", "Glob", "Grep", "Bash"]


def test_the_specialists_are_these_nine():
    assert set(SPECIALIST_AGENT_TYPES) == set(SPECIALISTS)


# ---- the seed table ----------------------------------------------------------


@pytest.mark.parametrize("agent_type", sorted(SPECIALISTS))
def test_seed_is_a_read_only_agent_with_its_own_prompt(agent_type):
    seed = BUILTIN_SEED[agent_type]
    assert seed["tools"] == READ_ONLY_TOOLS, f"{agent_type} must stay read-only, got {seed['tools']}"
    assert seed["mcp_servers"] == {}
    assert seed["execution_mode"] is None and seed["auth_mode"] is None
    assert seed["description"].strip().endswith("Read-only."), agent_type
    prompt = seed["system_prompt"]
    assert prompt.startswith(f"You are embry0's {agent_type} agent."), agent_type
    # finalize_output keeps the last message: every prompt must say so.
    assert "final message" in prompt.lower(), agent_type
    assert "You are read-only." in prompt and "/tmp" in prompt, agent_type


def test_no_two_specialists_share_a_prompt():
    prompts = [BUILTIN_SEED[t]["system_prompt"] for t in SPECIALISTS]
    assert len(set(prompts)) == len(prompts)


def test_specialist_skills_are_skills_the_seed_table_already_ships():
    shipped = {skill for t, seed in BUILTIN_SEED.items() if t not in SPECIALISTS for skill in seed["skills"]}
    for agent_type in SPECIALISTS:
        unknown = set(BUILTIN_SEED[agent_type]["skills"]) - shipped
        assert not unknown, f"{agent_type} names skills no other agent ships: {sorted(unknown)}"


def test_judgment_heavy_specialists_run_on_the_developer_model():
    for agent_type in SPECIALISTS:
        expected = (
            BUILTIN_SEED["developer"]["model"] if agent_type in ("kintsugi", "interrogator") else "claude-sonnet-5"
        )
        assert BUILTIN_SEED[agent_type]["model"] == expected, agent_type


def test_each_prompt_carries_its_methods_output_contract():
    expected = {
        "kintsugi": [
            "ID | Crack | Evidence | Grade | Seal",
            "K-01",
            "hairline",
            "fracture",
            "break",
            "Run each one you can in the copy",
            "**Not covered**",
            "tracker",
        ],
        "gardener": [
            "One weed per",
            "Weed kind",
            "git apply",
            "no weeds found",
            "cd /tmp && rm -rf garden && cp -a /workspace garden",
        ],
        "interrogator": [
            "Adversarial",
            "Quality",
            "Mechanical",
            "Architecture",
            "**Verdict**",
            "in the copy under /tmp/run",
        ],
        "why": ["git blame", "[Direct]", "What we don't know", "Sources consulted"],
        "how": ["entry points", "Ownership and layering", "Where things live"],
        "blast-radius": ["one fact it is safe because of", "`unproven`", "Before you merge", "the copy under /tmp/run"],
        "comment-sicko": ["MUST KILL", "Encode instead", "never touch the code"],
        "design-auditor": ["deterministic", "font sizes", "**Conformance**", "**Hygiene**"],
        "context-auditor": ["The task ends with a section", "`git log -1 --format=%cs`", "apply --check"],
        "area-mapper": ["`Areas: N`", "## Areas file", "Never guess a login", "git ls-files -- ':(glob)"],
    }
    for agent_type, phrases in expected.items():
        prompt = BUILTIN_SEED[agent_type]["system_prompt"]
        missing = [p for p in phrases if p not in prompt]
        assert not missing, f"{agent_type} prompt lost {missing}"


def test_checks_run_in_a_copy_so_the_workspace_stays_untouched():
    # Installs, caches and build output land wherever a check runs; the
    # read-only rule holds only if every prompt sends them to the copy.
    # The rm first: cp -a onto an existing /tmp/run nests the second copy.
    for agent_type in SPECIALISTS:
        prompt = BUILTIN_SEED[agent_type]["system_prompt"]
        assert "cd /tmp && rm -rf run && cp -a /workspace run" in prompt, agent_type
        assert "never runs in /workspace" in prompt, agent_type


def test_the_prompts_say_which_end_of_a_long_report_the_job_keeps():
    # The executor keeps the tail of a final message. The prompts used to
    # promise the head, so a report that ran long lost its counts and its
    # findings table, the part they told the agent to put first.
    report = "Stale: 3\nFiles: 6\n" + "row\n" * MAX_OUTPUT_CHARS
    assert not tail_on_line_boundary(report).startswith("Stale: 3")
    assert REPORT_TARGET_CHARS < MAX_OUTPUT_CHARS
    for agent_type in SPECIALISTS:
        prompt = BUILTIN_SEED[agent_type]["system_prompt"]
        assert f"keeps only the last {MAX_OUTPUT_CHARS:,} characters" in prompt, agent_type
        assert f"under {REPORT_TARGET_CHARS:,} characters" in prompt, agent_type
        assert "wc -m /tmp/report.md" in prompt, agent_type
        assert "first 10,000" not in prompt, agent_type


def _quoted_commands(prompt: str) -> list[str]:
    """Every fenced block and every inline code span of a prompt."""
    fenced = re.findall(r"```[^\n]*\n(.*?)```", prompt, re.S)
    inline = re.findall(r"(?<!`)`([^`\n]+)`(?!`)", prompt)
    return fenced + inline


def test_no_prompt_prescribes_a_command_the_safety_policy_blocks():
    # The sandbox runs every Bash call through the same patterns: a command a
    # prompt prescribes and the policy blocks costs the agent a turn, then it
    # improvises. `rm -rf /tmp/run` did, in every specialist (an absolute path
    # after `rm -rf` is blocked whatever it names).
    blocked = {
        (agent_type, command, pattern)
        for agent_type in SPECIALISTS
        for command in _quoted_commands(BUILTIN_SEED[agent_type]["system_prompt"])
        if (pattern := is_dangerous_command(command)) is not None
    }
    assert not blocked


def test_design_audit_report_opens_with_the_score_and_the_findings_table():
    # The standards audit reads these back: parse_score takes the first line
    # that starts with Score and a number, count_findings the rows of the
    # table under the Findings heading.
    prompt = BUILTIN_SEED["design-auditor"]["system_prompt"]
    assert "The first line is `Score: N` and nothing" in prompt
    assert "where N is the conformance score" in prompt
    assert "The second line is `Hygiene: M` and nothing" in prompt
    assert prompt.index("`Score: N`") < prompt.index("`Hygiene: M`") < prompt.index("a `## Findings` heading")
    assert "a `## Findings` heading" in prompt
    assert "\n| Severity | Rule | Location | Evidence | Proposed fix |\n" in prompt
    assert "most severe first" in prompt
    assert f"at most {MAX_FINDING_ROWS} rows" in prompt, "the prompt and the audit task cap the table alike"
    assert "N/100" not in prompt, "the old Score - N/100 bullet must not compete with the first line"


def test_design_audit_states_two_scores_normalized_by_size():
    # The first formula deducted absolute counts, each capped: an app of a few
    # thousand lines hit every cap, so the reference app the standard was
    # measured from scored 2 and nothing could be ranked.
    prompt = BUILTIN_SEED["design-auditor"]["system_prompt"]
    assert "**Conformance** is how closely the interface renders the standard" in prompt
    assert "**Hygiene** is how much drift the code carries" in prompt
    assert "never changes it." in prompt, "hygiene is reported beside the score, never folded into it"
    assert "Neither score deducts absolute counts." in prompt
    assert "a rate per 1,000 lines of UI code" in prompt
    assert "per 1,000 UI lines" in prompt, "the raw-literal part is a rate, not a count"
    assert "over all distinct font sizes" in prompt and "over all distinct radius values" in prompt
    assert "(cap " not in prompt and "capped" not in prompt, "no part is an absolute count with a cap"


def test_design_audit_weights_sum_to_100_in_each_score():
    prompt = BUILTIN_SEED["design-auditor"]["system_prompt"]
    conformance, hygiene = prompt.split("Conformance is 100 times", 1)[1].split("Hygiene is 100 times", 1)
    part = re.compile(r"^   - ([a-z -]+), weight (\d+):", re.MULTILINE)
    conformance_weights = {name: int(w) for name, w in part.findall(conformance)}
    hygiene_weights = {name: int(w) for name, w in part.findall(hygiene)}
    assert conformance_weights == {"palette": 20, "accent": 20, "type": 20, "radii": 10, "shell": 15, "tables": 15}
    assert hygiene_weights == {"raw colors": 40, "off-scale sizes": 20, "off-set radii": 20, "extra families": 20}
    assert sum(conformance_weights.values()) == sum(hygiene_weights.values()) == 100


def test_context_audit_prompt_carries_no_file_list_and_no_report_shape():
    # A deployment keeps the prompt it first stored, so the file list and the
    # report shape the code reads ride in each job's task instead (#170,
    # tests/unit/services/test_context_audit_command.py). A copy left here
    # would compete with the task's.
    prompt = CONTEXT_AUDITOR_SYSTEM_PROMPT
    kept = [
        text
        for text in ("git ls-files --", "':(glob)", "':(exclude,glob)", "`Stale: N`", "| Severity | Location |")
        if text in prompt
    ]
    assert not kept, f"the context-audit prompt still fixes {kept}; the task carries them"
    for glob in INSTRUCTION_FILE_GLOBS:
        assert glob not in prompt, f"the context-audit prompt names the glob {glob}"
    assert "The task ends with a section that says how to run this audit" in prompt
    assert "The task's section gives the report's shape" in prompt


def test_context_audit_checks_references_by_script_and_proves_its_pull():
    prompt = CONTEXT_AUDITOR_SYSTEM_PROMPT
    method = prompt.split("## Method", 1)[1].split("## Report", 1)[0]
    phrases = [
        "Write one script under /tmp",
        "about twice as many",
        "`runtime`",
        "`history`",
        "unverifiable, not stale",
        "file:line only, never the value",
        "git -C /tmp/run apply --check",
        "never in /workspace",
        "a question, not a guess",
    ]
    missing = [p for p in phrases if p not in method]
    assert not missing, f"the context-audit method lost {missing}"


# ---- the routes ----------------------------------------------------------------


@pytest.mark.parametrize(("agent_type", "template"), sorted(SPECIALISTS.items()))
def test_template_validates_and_routes_to_the_generic_node(agent_type, template):
    seeded = BUILTIN_PIPELINE_TEMPLATES[template]
    graph = seeded["graph_definition"]
    assert validate_graph_definition(template, graph) == []
    # A job reaches it by name; the kind defaults stay one per JobKind.
    assert seeded.get("default_for_kind") is None
    assert seeded["description"].startswith("Read-only:"), template

    plan = build_route_plan(graph)
    assert [step["agent_type"] for step in plan] == [agent_type, "output"]
    assert next_route({"route_plan": plan, "route_cursor": 0, "qa": {}}) == "agent"
    assert AGENT_TYPE_TO_NODE[agent_type] == "generic_agent"
    # What its row says (#167): an analysis job, led by its specialist.
    assert recorded_kind(seeded) == "analysis"
    assert leader(seeded) == agent_type


def test_the_fixed_routes_triage_is_not_offered_are_the_specialist_templates():
    """The seeded rows say what SPECIALIST_TEMPLATE_NAMES said before #167, plus analysis-default (#885)."""
    fixed = {name for name, seeded in BUILTIN_PIPELINE_TEMPLATES.items() if fixed_route(seeded)}
    hidden = {name for name, seeded in BUILTIN_PIPELINE_TEMPLATES.items() if not offered_to_triage(seeded)}
    assert fixed == set(SPECIALISTS.values()) | {"analysis-default"}, f"the fixed routes: {sorted(fixed)}"
    assert hidden == set(SPECIALISTS.values()), f"the templates triage is not offered: {sorted(hidden)}"


def test_every_agent_type_list_accepts_the_specialists():
    for agent_type in SPECIALISTS:
        assert agent_type in GENERIC_AGENT_TYPES
        assert plan_route._PHYSICAL_NODE[agent_type] == "generic_agent"
        assert agent_type in DEFAULT_AGENT_MAX_TURNS, f"{agent_type} would fall back to the 40-turn default"
        # A template node that names it saves (the validator's vocabulary)...
        graph = {
            "nodes": [{"node_id": "a", "agent_type": agent_type}, {"node_id": "o", "agent_type": "output"}],
            "edges": [{"edge_id": "e", "source": "a", "target": "o", "edge_type": "flow"}],
        }
        assert validate_graph_definition("custom", graph) == []
        # ...and its per-step config reaches the agent it names.
        state = {"route_plan": [{"agent_type": agent_type, "config": {"model": "m-x"}}], "route_cursor": 0}
        assert step_template_config(state, agent_type) == {"agent_models": {agent_type: "m-x"}}


# ---- running one -----------------------------------------------------------------


@pytest.fixture
def _no_stream_writers():
    with (
        patch("embry0.workflows.issue_to_pr.generic_agent.get_stream_writer", return_value=lambda _e: None),
        patch("embry0.workflows.issue_to_pr.plan_route.get_stream_writer", return_value=lambda _e: None),
    ):
        yield


@pytest.mark.asyncio
@pytest.mark.parametrize("agent_type", sorted(SPECIALISTS))
@pytest.mark.usefixtures("_no_stream_writers")
async def test_generic_node_runs_the_specialist_with_its_definition(agent_type):
    captured: dict = {}

    async def run(**kwargs):
        captured.update(kwargs)
        return {
            "agent_outputs": [{"agent_type": kwargs["agent_type"], "is_error": False, "output": "report"}],
            "current_stage": f"{kwargs['agent_type']}_complete",
        }

    state = {
        "job_id": "job-1",
        "task": "Trace the cracks",
        "repo": "acme/widgets",
        "route_plan": [{"agent_type": agent_type, "node_id": agent_type, "config": {}}, {"agent_type": "output"}],
        "route_cursor": 0,
        "qa": {},
    }
    config = {"configurable": {"agent_runner": object(), "credentials": {}}}
    with patch("embry0.workflows.issue_to_pr.generic_agent.run_agent_node", run):
        out = await generic_agent_node(state, config)

    from embry0.workflows.issue_to_pr.hitl_tool import grant_ask_user_tool

    assert captured["agent_type"] == agent_type
    assert captured["agent_definition"] == grant_ask_user_tool(BUILTIN_SEED[agent_type], agent_type=agent_type)
    assert captured["timeout_seconds"] == GENERIC_AGENT_TIMEOUT_SECONDS.get(
        agent_type, DEFAULT_GENERIC_AGENT_TIMEOUT_SECONDS
    )
    assert out["current_stage"] == f"{agent_type}_complete"
    assert out["route_cursor"] == 1


def test_the_specialists_that_run_checks_get_more_wall_clock():
    assert DEFAULT_GENERIC_AGENT_TIMEOUT_SECONDS == 600, "research, analysis and ops keep their old limit"
    for agent_type in ("kintsugi", "interrogator", "blast-radius", "design-auditor", "context-auditor", "gardener"):
        assert GENERIC_AGENT_TIMEOUT_SECONDS[agent_type] > DEFAULT_GENERIC_AGENT_TIMEOUT_SECONDS, agent_type
    assert not set(GENERIC_AGENT_TIMEOUT_SECONDS) - set(SPECIALISTS)


class _Resolved(Exception):
    """Stops the run once the invocation is resolved: nothing reaches a sandbox."""


@pytest.mark.asyncio
@pytest.mark.usefixtures("_no_stream_writers")
async def test_a_claude_served_context_audit_resolves_to_60_turns_and_30_minutes():
    """A generic agent that reaches its turn cap fails with nothing reported, and audits
    of repositories with one instruction file used all of 40. The budget the run resolves
    to is read from the resolver itself, after the provider's factors, not from the tables."""
    from embry0.agents import resolver

    resolved = []

    def resolve(**kwargs):
        resolved.append(resolver.resolve_agent_invocation(**kwargs))
        raise _Resolved

    state = {
        "job_id": "job-1",
        "task": "Audit acme/widgets",
        "repo": "acme/widgets",
        "route_plan": [
            {"agent_type": "context-auditor", "node_id": "context-auditor", "config": {}},
            {"agent_type": "output"},
        ],
        "route_cursor": 0,
        "qa": {},
        "sandbox_container_id": "c",
    }
    config = {"configurable": {"agent_runner": object(), "credentials": {"oauth_token": "tok"}}}
    with (
        patch("embry0.orchestration.nodes.agent.resolve_agent_invocation", side_effect=resolve),
        pytest.raises(_Resolved),
    ):
        await generic_agent_node(state, config)

    (invocation,) = resolved
    assert invocation.model.startswith("claude-") and invocation.provider is None, (
        f"the audit must run on a Claude model for this budget to be Claude's: {invocation.model}"
    )
    assert invocation.max_turns == 60, f"a Claude-served context audit resolves to {invocation.max_turns} turns, not 60"
    assert invocation.timeout_seconds == 1800, (
        f"a Claude-served context audit resolves to {invocation.timeout_seconds} s, not 1800"
    )


class _TemplatesRepo:
    def __init__(self, names):
        self._rows = {
            str(i): {
                "id": str(i),
                "name": name,
                "graph_definition": BUILTIN_PIPELINE_TEMPLATES[name]["graph_definition"],
                "default_for_kind": BUILTIN_PIPELINE_TEMPLATES[name].get("default_for_kind"),
                "description": "",
                # What the row says of its jobs (#167), as seeded.
                **{key: BUILTIN_PIPELINE_TEMPLATES[name][key] for key in TEMPLATE_DEFAULTS},
            }
            for i, name in enumerate(names)
        }

    async def list_all(self):
        return [{k: v for k, v in row.items() if k != "graph_definition"} for row in self._rows.values()]

    async def get(self, template_id):
        return self._rows.get(template_id)


def _kind_default(kind):
    return next(name for name, seeded in BUILTIN_PIPELINE_TEMPLATES.items() if seeded.get("default_for_kind") == kind)


@pytest.mark.asyncio
@pytest.mark.parametrize(("agent_type", "template"), sorted(SPECIALISTS.items()))
@pytest.mark.usefixtures("_no_stream_writers")
async def test_a_named_specialist_route_is_an_analysis_job_whatever_triage_guessed(agent_type, template):
    jobs_repo = AsyncMock()
    config = {
        "configurable": {
            "pipeline_templates_repo": _TemplatesRepo([_kind_default("code"), _kind_default("analysis"), template]),
            "jobs_repo": jobs_repo,
        }
    }
    state = {
        "job_id": "job-1",
        "triage_decision": {"job_kind": "code"},
        "pipeline_template_request": template,
    }

    out = await plan_route.plan_route_node(state, config)

    assert out["route_template_name"] == template
    assert [step["agent_type"] for step in out["route_plan"]] == [agent_type, "output"]
    assert out["job_kind"] == "analysis", "a specialist route is recorded as analysis, not triage's 'code'"
    jobs_repo.update.assert_awaited_once_with(
        "job-1",
        job_kind="analysis",
        pipeline_template=template,
        # Who codes it (no coding step: the developer by default) and who leads it, recorded for its credit (#167).
        coding_agent="developer",
        leader_agent=agent_type,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("template", sorted(SPECIALISTS.values()))
@pytest.mark.usefixtures("_no_stream_writers")
async def test_triage_naming_a_specialist_template_does_not_route_to_it(template):
    # A job that names no template asked triage to route it; a specialist
    # would end it as a report with no pull request.
    code_default = _kind_default("code")
    config = {"configurable": {"pipeline_templates_repo": _TemplatesRepo([code_default, template]), "jobs_repo": None}}
    state = {"job_id": "job-1", "triage_decision": {"job_kind": "code", "pipeline_template": template}}

    out = await plan_route.plan_route_node(state, config)

    assert out["route_template_name"] == code_default
    assert out["job_kind"] == "code"
    assert not {step["agent_type"] for step in out["route_plan"]} & set(SPECIALISTS)


@pytest.mark.asyncio
async def test_triage_is_not_offered_the_specialist_templates():
    decision = {"action": "proceed", "confidence": 0.9, "job_kind": "code", "reasoning": "clear"}
    run = AsyncMock(
        return_value={
            "agent_outputs": [{"agent_type": "triage", "is_error": False, "output": json.dumps(decision)}],
            "total_cost_usd": 0.0,
            "current_stage": "triage_complete",
        }
    )
    state = {
        "job_id": "job-1",
        "repo": "owner/repo",
        "task": "Fix the login redirect",
        "sandbox_container_id": "container-1",
        "agent_outputs": [],
        "errors": [],
    }
    config = {
        "configurable": {
            "agent_runner": MagicMock(),
            "credentials": {},
            "repo_preferences_repo": None,
            "pipeline_templates_repo": _TemplatesRepo(list(BUILTIN_PIPELINE_TEMPLATES)),
        }
    }
    with (
        patch("embry0.workflows.issue_to_pr.nodes.run_agent_node", run),
        patch("embry0.workflows.issue_to_pr.nodes.get_stream_writer", return_value=lambda _e: None),
    ):
        await triage_node(state, config)

    prompt = run.await_args_list[0].kwargs["prompt"]
    listed_block = prompt.split("Available pipeline templates:\n", 1)[1].split("\n\n", 1)[0]
    listed = {line[2:].split()[0].rstrip(":") for line in listed_block.splitlines()}
    assert listed == set(BUILTIN_PIPELINE_TEMPLATES) - set(SPECIALISTS.values())
    assert "quick-fix" in listed


@pytest.mark.asyncio
@pytest.mark.usefixtures("_no_stream_writers")
async def test_a_code_template_keeps_triages_kind():
    config = {"configurable": {"pipeline_templates_repo": _TemplatesRepo(["quick-fix"]), "jobs_repo": None}}
    state = {"job_id": "job-1", "triage_decision": {"job_kind": "code", "pipeline_template": "quick-fix"}}

    out = await plan_route.plan_route_node(state, config)

    assert out["route_template_name"] == "quick-fix"
    assert out["job_kind"] == "code"
