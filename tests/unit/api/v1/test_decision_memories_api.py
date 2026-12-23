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
