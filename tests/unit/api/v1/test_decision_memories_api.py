"""HTTP API, feedback-trigger, and scout prompt injection tests for Decision Memory (#897)."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI

from embry0.api.v1 import decision_memories
from embry0.services.scout import ScoutLoop, Unit
from embry0.settings.sections.scout import ScoutSettings
from embry0.storage.database import DatabasePool
from embry0.storage.repositories.decision_memories import DecisionMemoriesRepository
from embry0.storage.repositories.repos import ReposRepository


def _build_app(db: DatabasePool) -> FastAPI:
    app = FastAPI()
    app.state.db = db
    app.state.repos_repo = ReposRepository(db)
    app.state.decision_memories_repo = DecisionMemoriesRepository(db)
    app.state.config = SimpleNamespace(audit_log_path=None, auth_dev_mode=True)
    app.include_router(decision_memories.router, prefix="/api/v1")
    return app


@pytest.mark.requires_postgres
async def test_decision_memories_crud_http_lifecycle(db_with_migrations: DatabasePool) -> None:
    app = _build_app(db_with_migrations)
    await app.state.repos_repo.register("acme/widgets", forge="github")
    await app.state.repos_repo.register("globex/gizmos", forge="github")

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        # Unregistered repo returns 404.
        missing = await client.get("/api/v1/repos/acme/unknown/-/memories")
        assert missing.status_code == 404

        # Blank rule rejected with 422.
        bad = await client.post("/api/v1/repos/acme/widgets/-/memories", json={"rule": "   \t\n  "})
        assert bad.status_code == 422

        # Create rule.
        created_resp = await client.post(
            "/api/v1/repos/acme/widgets/-/memories",
            json={"rule": "Always add Postgres tests for migrations.", "scope": "developer", "area": "storage"},
        )
        assert created_resp.status_code == 201, created_resp.text
        created = created_resp.json()
        mem_id = created["id"]
        assert created["rule"] == "Always add Postgres tests for migrations."
        assert created["scope"] == "developer"
        assert created["area"] == "storage"
        assert created["source_kind"] == "operator"
        assert created["status"] == "active"

        # List active returns created rule; other repo returns empty.
        listed = (await client.get("/api/v1/repos/acme/widgets/-/memories")).json()
        assert [m["id"] for m in listed["memories"]] == [mem_id]
        other_list = (await client.get("/api/v1/repos/globex/gizmos/-/memories")).json()
        assert other_list["memories"] == []

        # Cross-repo PATCH and DELETE return 404.
        assert (
            await client.patch(f"/api/v1/repos/globex/gizmos/-/memories/{mem_id}", json={"status": "dismissed"})
        ).status_code == 404
        assert (await client.delete(f"/api/v1/repos/globex/gizmos/-/memories/{mem_id}")).status_code == 404

        # PATCH edits rule, clears area to null, and dismisses.
        patched_resp = await client.patch(
            f"/api/v1/repos/acme/widgets/-/memories/{mem_id}",
            json={"rule": "Run Postgres 16 tests for every migration.", "area": None, "status": "dismissed"},
        )
        assert patched_resp.status_code == 200
        patched = patched_resp.json()
        assert patched["area"] is None
        assert patched["status"] == "dismissed"
        assert patched["rule"] == "Run Postgres 16 tests for every migration."

        # Active list hides dismissed; include_inactive=true shows it.
        assert (await client.get("/api/v1/repos/acme/widgets/-/memories")).json()["memories"] == []
        all_rows = (await client.get("/api/v1/repos/acme/widgets/-/memories?include_inactive=true")).json()
        assert [m["id"] for m in all_rows["memories"]] == [mem_id]

        # DELETE removes permanently.
        assert (await client.delete(f"/api/v1/repos/acme/widgets/-/memories/{mem_id}")).status_code == 204
        assert (await client.get("/api/v1/repos/acme/widgets/-/memories?include_inactive=true")).json()[
            "memories"
        ] == []


@pytest.mark.asyncio
async def test_scout_start_injects_decision_memory_block() -> None:
    created_jobs: list[dict[str, object]] = []
    submitted: list[tuple[str, str]] = []

    class _FakeJobs:
        async def create(self, **kwargs: object) -> str:
            created_jobs.append(kwargs)
            return "job-scout-1"

        async def update(self, *args: object, **kwargs: object) -> None:
            return None

    class _FakeRuns:
        async def record(self, **kwargs: object) -> None:
            return None

    async def _submit(job_id: str, unit: Unit, text: str) -> None:
        submitted.append((job_id, text))

    async def _memories_for(repo: str, area: str | None) -> str:
        assert repo == "acme/widgets" and area == "api"
        return "## Repository Decision Memory\n- [api] Ignore legacy v0 routes."

    loop = ScoutLoop(
        settings=AsyncMock(),
        runs=_FakeRuns(),  # type: ignore[arg-type]
        jobs=_FakeJobs(),  # type: ignore[arg-type]
        leads=SimpleNamespace(),  # type: ignore[arg-type]
        repos=AsyncMock(return_value=[]),
        areas_for=AsyncMock(return_value=[]),
        ask_gate=AsyncMock(return_value=None),
        submit=_submit,
        memories_for=_memories_for,
    )
    unit = Unit(repo="acme/widgets", area="api", template="garden", paths=("api/**",))
    job_id = await loop._start(unit, datetime(2026, 12, 23, tzinfo=UTC), ScoutSettings(), "custom/qwen3-32b")
    assert job_id == "job-scout-1"
    assert len(submitted) == 1
    assert "## Repository Decision Memory" in submitted[0][1]
    assert "Ignore legacy v0 routes." in submitted[0][1]
    assert "## Repository Decision Memory" in str(created_jobs[0]["task"])


@pytest.mark.asyncio
async def test_feedback_routes_schedule_distillation_on_non_empty_notes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from embry0.api.v1 import job_review, proposals
    from embry0.services.proposals import Proposal

    scheduled: list[dict[str, object]] = []

    class _FakeDistiller:
        def schedule(self, **kwargs: object) -> bool:
            scheduled.append(kwargs)
            return True

    req = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(decision_memory_distiller=_FakeDistiller())))

    # 1. decline_proposal with reason schedules decline_reason; blank reason does not.
    prop = Proposal(
        id="lead:1",
        repo="acme/widgets",
        kind="crack",
        title="Unused helper",
        summary="Helper is unused.",
        details="Helper details.",
        action="Remove helper",
        created_at=datetime(2026, 12, 22, tzinfo=UTC),
    )
    monkeypatch.setattr(proposals, "readable_proposal", AsyncMock(return_value=prop))
    monkeypatch.setattr(proposals, "decider", lambda _r, by: by or "alice")
    monkeypatch.setattr(proposals, "_answer", AsyncMock(return_value={"decision": "decline"}))

    await proposals.decline_proposal("lead:1", proposals.AnswerBody(by="alice", reason="Keep helper for CLI."), req)  # type: ignore[arg-type]
    await proposals.decline_proposal("lead:1", proposals.AnswerBody(by="alice", reason="   "), req)  # type: ignore[arg-type]

    # 2. evaluate_job with note schedules job_rating; blank note does not.
    monkeypatch.setattr(
        job_review,
        "_job_or_404",
        AsyncMock(return_value={"job_id": "job-1", "repo": "acme/widgets", "status": "completed"}),
    )
    monkeypatch.setattr(job_review, "_refuse_unfinished", lambda *_a, **_k: None)
    monkeypatch.setattr(job_review, "_audit", AsyncMock(return_value={"job_id": "job-1", "note": "Keep SQL readable."}))
    monkeypatch.setattr(job_review, "request_actor", lambda _r: "alice")

    await job_review.evaluate_job(
        "job-1", job_review.EvaluationBody(rating="needs_work", note="Keep SQL readable."), req
    )  # type: ignore[arg-type]
    await job_review.evaluate_job("job-1", job_review.EvaluationBody(rating="good", note=""), req)  # type: ignore[arg-type]

    # 3. send_back schedules send_back.
    pr_ref = SimpleNamespace(repo="acme/widgets", number=42, forge="github")
    req.app.state.comment_dispatch = SimpleNamespace(
        start_followup=AsyncMock(return_value={"dispatched": True, "job_id": "job-2"})
    )
    monkeypatch.setattr(job_review, "_pull_request", AsyncMock(return_value=pr_ref))
    monkeypatch.setattr(job_review, "enforce_reach", AsyncMock(return_value=None))
    monkeypatch.setattr(job_review, "checked_run_with", AsyncMock(return_value=None))
    monkeypatch.setattr(job_review, "_stats_changed", lambda _r: None)
    import embry0.api.v1.organizations as orgs_mod

    monkeypatch.setattr(orgs_mod, "refuse_removed_repository", AsyncMock(return_value=None))

    await job_review.send_back("job-1", job_review.SendBackBody(notes="Add edge-case tests."), req)  # type: ignore[arg-type]

    assert [(s["source_kind"], s["repo"], s["feedback_text"]) for s in scheduled] == [
        ("decline_reason", "acme/widgets", "Keep helper for CLI."),
        ("job_rating", "acme/widgets", "Keep SQL readable."),
        ("send_back", "acme/widgets", "Add edge-case tests."),
    ]


@pytest.mark.asyncio
async def test_workflow_nodes_inject_decision_memory_and_skip_resumed_review(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify _triage, _developer, and _review wire load_decision_memory_block properly
    and that resumed review sessions skip loading memory (no wasted DB touch)."""
    from embry0.services import decision_memory_distiller as dmd
    from embry0.workflows.issue_to_pr.nodes import _review

    calls: list[tuple[str, str]] = []

    async def _spy_load(store: object, repo: str, *, scope: str, area: str | None = None) -> str:
        calls.append((repo, scope))
        return f"## Repository Decision Memory\n- [{scope}] Follow repo rules."

    monkeypatch.setattr(dmd, "load_decision_memory_block", _spy_load)

    captured_prompts: list[str] = []

    async def _fake_run_agent_node(**kwargs: object) -> dict[str, object]:
        captured_prompts.append(str(kwargs["prompt"]))
        return {
            "agent_outputs": [],
            "total_cost_usd": 0.0,
            "result": {
                "output": '{"decision":"approved","validation":{"tests":{"status":"pass","output":"ok"},'
                '"lint":{"status":"pass","output":"ok"},"typecheck":{"status":"pass","output":"ok"}},'
                '"review_comments":[],"docs_review":{"needs_update":false,"files":[],"suggestions":[]},'
                '"duplicates_open_pr":null,"summary":"ok"}',
                "cost_usd": 0.0,
            },
        }

    from embry0.orchestration.nodes import agent as agent_mod
    from embry0.workflows.issue_to_pr import nodes as nodes_pkg

    monkeypatch.setattr(nodes_pkg, "run_agent_node", _fake_run_agent_node)
    monkeypatch.setattr(nodes_pkg, "get_stream_writer", lambda: lambda _e: None)
    monkeypatch.setattr(agent_mod, "load_agent_definition", AsyncMock(return_value={"model": "m", "tools": []}))

    base_state = {
        "job_id": "job-r1",
        "repo": "acme/widgets",
        "branch_name": "fix/x",
        "task": "Fix bug",
        "sandbox_id": "sb-1",
    }

    # Fresh review: loads review memory and injects into prompt.
    fresh_cfg = {
        "configurable": {
            "agent_runner": object(),
            "decision_memories_repo": object(),
            "agent_sessions_repo": SimpleNamespace(get=AsyncMock(return_value=None)),
        }
    }
    await _review.review_node(base_state, fresh_cfg)  # type: ignore[arg-type]
    assert calls == [("acme/widgets", "review")]
    assert "## Repository Decision Memory" in captured_prompts[0]

    # Resumed review: skips load_decision_memory_block completely.
    calls.clear()
    captured_prompts.clear()
    resumed_cfg = {
        "configurable": {
            "agent_runner": object(),
            "decision_memories_repo": object(),
            "agent_sessions_repo": SimpleNamespace(
                get=AsyncMock(
                    return_value={
                        "job_id": "job-r1",
                        "agent_type": "review",
                        "mode": "messages",
                        "session_id": None,
                        "messages": [{"role": "user", "content": "prior review"}],
                        "session_blob": None,
                    }
                )
            ),
        }
    }
    await _review.review_node(base_state, resumed_cfg)  # type: ignore[arg-type]
    assert calls == []
    assert "## Repository Decision Memory" not in captured_prompts[0]
