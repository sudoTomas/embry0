"""GET /progression answers the service's computation, and says so when the service is not there."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from embry0.api.v1 import progression as progression_api
from embry0.services.achievements import evaluate
from embry0.services.progression import compute
from embry0.services.progression_pack import default_rules
from embry0.storage.repositories.progression import Fact, ProgressEvent


class FakeService:
    async def read(self, repos: Any = None) -> Any:
        events = [ProgressEvent("merged", "developer", datetime(2026, 10, 1, tzinfo=UTC))]
        rules = default_rules()
        progression = compute(events, ["developer"], rules=rules)
        facts = [Fact("merged", datetime(2026, 10, 1, tzinfo=UTC), 1, "o/r #1")]
        progression.achievements, progression.unlocks = evaluate(
            facts, progression.level_ups, progression.agent_level_ups, rules=rules
        )
        return progression


def _app(service: Any) -> FastAPI:
    from embry0.settings.sections import CATALOG
    from embry0.settings.store import build_snapshot

    snap = build_snapshot(
        CATALOG,
        [{"scope": "deployment", "data": {"ui": {"game": True}}, "generation": 1, "updated_at": None}],
        token=(),
        log=False,
    )

    class _Store:
        async def snapshot(self) -> Any:
            return snap

    app = FastAPI()
    app.include_router(progression_api.router, prefix="/api/v1")
    app.state.settings = _Store()
    app.state.progression = service
    return app


@pytest.mark.asyncio
async def test_the_read_answers_the_account_its_characters_and_achievements() -> None:
    async with AsyncClient(transport=ASGITransport(app=_app(FakeService())), base_url="http://test") as client:
        resp = await client.get("/api/v1/progression")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert set(body) == {
        "account",
        "skills",
        "characters",
        "achievements",
        "achievement_categories",
        "quests",
        "diaries",
        "recent",
        "computed_at",
        # the rollup the experience was folded from, null when from every raw row
        "rollup",
        # the pack's own names, colours, words and art (#176)
        "pack",
        "groups",
        "tiers",
        "rares",
        "cloaks",
        "diary_tiers",
        "messages",
        "labels",
        "curve",
    }
    assert body["account"] == {
        "xp": 60_000,
        "total_level": body["characters"][0]["total_level"],
        "characters": 1,
        "quest_points": 0,
        "cloak_trim": False,
    }
    assert len(body["skills"]) == 23 and body["skills"][0] == {
        "id": "coding",
        "name": "Coding",
        "group": "build",
        "cloak": {"base": "#4a4a52", "trim": "#e07b2a"},
    }
    developer = body["characters"][0]
    assert developer["agent_type"] == "developer" and developer["best_skill"] == "coding"
    assert len(developer["skills"]) == 23
    assert {r["kind"] for r in body["recent"]} == {"level", "agent_level", "achievement"}
    assert developer["level"] >= 1
    assert len(body["achievements"]) == 50 and body["achievements"][0]["id"] == "forged_in_fire"
    assert body["achievements"][0]["evidence"]["label"] == "o/r #1"
    assert [c["id"] for c in body["achievement_categories"]][:2] == ["shipping", "hunting"]


@pytest.mark.asyncio
async def test_a_missing_service_answers_503() -> None:
    async with AsyncClient(transport=ASGITransport(app=_app(None)), base_url="http://test") as client:
        resp = await client.get("/api/v1/progression")
    assert resp.status_code == 503
