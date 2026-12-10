"""EMB-35 PR-C policy tests: per-agent turn budgets, triage system-prompt
placement, TRIAGE_MODEL knob, and review input scoping by changed files."""

from unittest.mock import AsyncMock, patch

import pytest

from embry0.orchestration.nodes.agent import DEFAULT_AGENT_MAX_TURNS

# ---------------------------------------------------------------------------
# per-agent max_turns precedence (run_agent_node)
# ---------------------------------------------------------------------------


def _capture_invocation():
    """Patch resolve_agent_invocation to capture its kwargs and abort the run."""
    captured = {}

    def _resolve(**kwargs):
        captured.update(kwargs)
        raise _Sentinel

    return captured, _resolve


class _Sentinel(Exception):
    pass


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("agent_type", "explicit", "pipeline_cfg", "expected"),
    [
        ("triage", None, {}, 15),  # role default
        ("developer", None, {}, 40),
        ("review", None, {}, 25),
        ("qa", None, {}, 40),
        # It checks every instruction file against the code and its history:
        # audits of repositories with one instruction file used all of 40.
        ("context-auditor", None, {}, 60),
        ("explorer", None, {}, 40),  # unknown role -> flat fallback
        ("triage", None, {"agent_max_turns": {"triage": 22}}, 22),  # triage-emitted
        ("qa", 250, {"agent_max_turns": {"qa": 10}}, 250),  # explicit caller wins
        ("developer", None, {"agent_max_turns": {"developer": 0}}, 40),  # non-positive ignored
    ],
)
async def test_max_turns_precedence(agent_type, explicit, pipeline_cfg, expected):
    from embry0.orchestration.nodes.agent import run_agent_node

    captured, _resolve = _capture_invocation()
    state = {"pipeline_config": pipeline_cfg, "sandbox_container_id": "c"}
    with patch("embry0.orchestration.nodes.agent.resolve_agent_invocation", side_effect=_resolve):
        try:
            await run_agent_node(
                state=state,
                agent_runner=object(),
                agent_type=agent_type,
                prompt="p",
                max_turns=explicit,
            )
        except _Sentinel:
            pass
    assert captured["max_turns"] == expected, f"{agent_type} runs with {captured['max_turns']} turns, not {expected}"


def test_default_map_covers_pipeline_roles():
    # RAV-604 added the non-code roles (research/analysis/ops).
    assert set(DEFAULT_AGENT_MAX_TURNS) == {
        "triage",
        "developer",
        # The slop cleanup runs on the developer node with its budget.
        "slopmaster",
        "review",
        "qa",
        "research",
        "analysis",
        "ops",
        # The read-only specialists.
        "kintsugi",
        "gardener",
        "interrogator",
        "why",
        "how",
        "blast-radius",
        "comment-sicko",
        "design-auditor",
        "context-auditor",
        "area-mapper",
    }
    assert DEFAULT_AGENT_MAX_TURNS["developer"] == 40  # unchanged from flat era
    # RAV-1055: busy watcher log windows blew the original 25-turn analysis
    # cap; analysis is read-only so it gets the full budget.
    assert DEFAULT_AGENT_MAX_TURNS["analysis"] == 40


# ---------------------------------------------------------------------------
# PipelineConfigModel accepts agent_max_turns (extra="forbid" guard)
# ---------------------------------------------------------------------------


def test_pipeline_config_model_accepts_agent_max_turns():
    from embry0.orchestration.state import PipelineConfigModel

    model = PipelineConfigModel(agent_max_turns={"developer": 60})
    assert model.agent_max_turns == {"developer": 60}
    assert PipelineConfigModel().agent_max_turns == {}


# ---------------------------------------------------------------------------
# triage: system prompt rides agent_definition, not the user turn
# ---------------------------------------------------------------------------


TRIAGE_STATE = {
    "job_id": "J",
    "issue_id": "iss",
    "repo": "o/r",
    "task": "x",
    "sandbox_container_id": "C",
    "agent_outputs": [],
    "errors": [],
}


def _triage_result():
    return {
        "agent_outputs": [
            {
                "agent_type": "triage",
                "is_error": False,
                "output": '{"action": "proceed", "reasoning": "ok", "confidence": 0.9}',
                "messages": [{"role": "assistant", "content": "now"}],
                "mode": "anthropic_api",
            }
        ],
        "events": [],
        "total_cost_usd": 0.01,
    }


def _sessions_repo(prior_row):
    repo = AsyncMock()
    repo.get = AsyncMock(return_value=prior_row)
    repo.upsert = AsyncMock()
    return repo


@pytest.mark.asyncio
async def test_triage_system_prompt_moves_to_agent_definition(monkeypatch):
    from embry0.config import Embry0Config
    from embry0.orchestration.nodes.triage import build_triage_system_prompt
    from embry0.settings.sections.done_when import DONE_WHEN
    from embry0.settings.sections.slop_meter import SLOP_METER
    from embry0.settings.sections.slop_policy import SLOP_POLICY
    from embry0.workflows.issue_to_pr.nodes import triage_node

    # #465: the prompt is built per deployment configuration. No DB and no
    # embry0_config in this configurable, so the tiers are the config defaults.
    # #182: a job that read no settings has the default ticket headings.
    expected_system_prompt = build_triage_system_prompt(
        default_model="",
        tier_models={
            tier: Embry0Config.model_fields[tier].default for tier in ("model_heavy", "model_medium", "model_light")
        },
        ticket_sections=DONE_WHEN.defaults().ticket_sections,
        slop_policy=SLOP_POLICY.defaults(),
        level_names=SLOP_METER.defaults().level_names,
    )

    captured = {}

    async def _run(*args, **kwargs):
        captured["prompt"] = kwargs.get("prompt")
        captured["agent_definition"] = kwargs.get("agent_definition")
        return _triage_result()

    with (
        patch("embry0.workflows.issue_to_pr.nodes.run_agent_node", new=AsyncMock(side_effect=_run)),
        patch("embry0.workflows.issue_to_pr.nodes.get_stream_writer", return_value=lambda _: None),
    ):
        await triage_node(
            dict(TRIAGE_STATE),
            {
                "configurable": {
                    "agent_runner": object(),
                    "credentials": {},
                    "agent_sessions_repo": _sessions_repo(None),
                }
            },
        )

    assert captured["agent_definition"]["system_prompt"] == expected_system_prompt
    assert "Model selection (CRITICAL)" in expected_system_prompt
    # The user turn no longer carries the system prompt.
    assert not captured["prompt"].startswith(expected_system_prompt[:60])
    assert "Model selection (CRITICAL)" not in captured["prompt"]
    assert "Repository: o/r" in captured["prompt"]


@pytest.mark.asyncio
async def test_triage_model_env_knob(monkeypatch):
    from embry0.workflows.issue_to_pr.nodes import triage_node

    monkeypatch.setenv("TRIAGE_MODEL", "claude-haiku-4-5-20251001")
    captured = {}

    async def _run(*args, **kwargs):
        captured["agent_definition"] = kwargs.get("agent_definition")
        return _triage_result()

    with (
        patch("embry0.workflows.issue_to_pr.nodes.run_agent_node", new=AsyncMock(side_effect=_run)),
        patch("embry0.workflows.issue_to_pr.nodes.get_stream_writer", return_value=lambda _: None),
    ):
        await triage_node(
            dict(TRIAGE_STATE),
            {
                "configurable": {
                    "agent_runner": object(),
                    "credentials": {},
                    "agent_sessions_repo": _sessions_repo(None),
                }
            },
        )

    assert captured["agent_definition"]["model"] == "claude-haiku-4-5-20251001"


# ---------------------------------------------------------------------------
# review: changed-files scoping
# ---------------------------------------------------------------------------


REVIEW_STATE = {
    "job_id": "J",
    "repo": "o/r",
    "branch_name": "embry0/x",
    "pr_url": None,
    "sandbox_container_id": "C",
    "agent_outputs": [],
    "errors": [],
    "pipeline_config": {},
}


def _review_result():
    return {
        "agent_outputs": [
            {
                "agent_type": "review",
                "is_error": False,
                "output": '{"decision": "approved", "validation": {}, "review_comments": [], "summary": "ok"}',
                "messages": [{"role": "assistant", "content": "now"}],
                "mode": "anthropic_api",
            }
        ],
        "events": [],
        "total_cost_usd": 0.02,
    }


async def _run_review(state, configurable_extra, diff_result, captured):
    from embry0.workflows.issue_to_pr.nodes import review_node

    async def _run(*args, **kwargs):
        captured["prompt"] = kwargs.get("prompt")
        return _review_result()

    with (
        patch("embry0.workflows.issue_to_pr.nodes.run_agent_node", new=AsyncMock(side_effect=_run)),
        patch("embry0.workflows.issue_to_pr.nodes.get_stream_writer", return_value=lambda _: None),
        patch(
            "embry0.execution.workspace_diff.compute_changed_files_via_diff",
            new=AsyncMock(return_value=diff_result),
        ),
    ):
        result = await review_node(
            state,
            {
                "configurable": {
                    "agent_runner": object(),
                    "credentials": {},
                    "agent_sessions_repo": _sessions_repo(None),
                    **configurable_extra,
                }
            },
        )
        # RAV-1152: review self-routes — unwrap the Command's state update.
        from langgraph.types import Command

        return result.update if isinstance(result, Command) else result


@pytest.mark.asyncio
async def test_review_prompt_scoped_by_changed_files():
    captured = {}
    result = await _run_review(
        dict(REVIEW_STATE),
        {"docker": object()},
        ["src/api.py", "tests/test_api.py"],
        captured,
    )
    prompt = captured["prompt"]
    assert "Changed files in this branch (2):" in prompt
    assert "- src/api.py" in prompt
    assert "Focus your review on these files" in prompt
    assert "git diff main...HEAD -- <path>" in prompt
    # Change set persisted for downstream reuse.
    assert result["changed_files"] == ["src/api.py", "tests/test_api.py"]


@pytest.mark.asyncio
async def test_review_prompt_unscoped_when_diff_empty():
    captured = {}
    result = await _run_review(dict(REVIEW_STATE), {"docker": object()}, [], captured)
    prompt = captured["prompt"]
    assert "Changed files in this branch" not in prompt
    assert "4. Review the git diff: `git diff main...HEAD`" in prompt
    assert "changed_files" not in result


@pytest.mark.asyncio
async def test_review_prompt_unscoped_without_docker():
    captured = {}
    await _run_review(dict(REVIEW_STATE), {}, ["ignored.py"], captured)
    assert "Changed files in this branch" not in captured["prompt"]


@pytest.mark.asyncio
async def test_review_scoping_respects_base_branch():
    captured = {}
    state = {**REVIEW_STATE, "base_branch": "develop"}
    await _run_review(state, {"docker": object()}, ["a.py"], captured)
    assert "git diff develop...HEAD" in captured["prompt"]


@pytest.mark.asyncio
async def test_triage_is_told_the_job_s_ticket_headings():
    """#182: triage keeps the ticket's own criteria under the headings the job's repository uses."""
    from embry0.workflows.issue_to_pr.nodes import triage_node

    captured = {}

    async def _run(*args, **kwargs):
        captured["agent_definition"] = kwargs.get("agent_definition")
        return _triage_result()

    headings = {"done_when": {"ticket_sections": ["Definition of done", "User story"]}}
    with (
        patch("embry0.workflows.issue_to_pr.nodes.run_agent_node", new=AsyncMock(side_effect=_run)),
        patch("embry0.workflows.issue_to_pr.nodes.get_stream_writer", return_value=lambda _: None),
    ):
        await triage_node(
            {**TRIAGE_STATE, "job_settings": headings},
            {
                "configurable": {
                    "agent_runner": object(),
                    "credentials": {},
                    "agent_sessions_repo": _sessions_repo(None),
                }
            },
        )
    prompt = captured["agent_definition"]["system_prompt"]
    assert '- When the task has a "Definition of done" or "User story" section, those are your items:' in prompt, (
        "triage must be told the job's ticket headings, not the code's"
    )
    assert '"Acceptance criteria" section' not in prompt
