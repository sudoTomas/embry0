"""Tests for DecisionMemoryDistiller and fail-open prompt loader (#897)."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest

from embry0.services.background_models import BackgroundCallRefused, Endpoint
from embry0.services.decision_memory import DecisionMemoryRule
from embry0.services.decision_memory_distiller import (
    DecisionMemoryDistiller,
    load_decision_memory_block,
)


class _FakeMemoriesRepo:
    def __init__(self, initial: list[DecisionMemoryRule] | None = None) -> None:
        self.rules: list[DecisionMemoryRule] = list(initial or [])
        self.created: list[dict[str, Any]] = []
        self.reinforced: list[tuple[str, str]] = []
        self.touched: list[list[str]] = []

    async def list_rules_for_prompt(self, repo: str, *, scope: Any = None) -> list[DecisionMemoryRule]:
        return [
            r
            for r in self.rules
            if r.repo.lower() == repo.lower() and r.status == "active" and (scope is None or r.scope in (scope, "all"))
        ]

    async def create(self, **kwargs: Any) -> dict[str, Any]:
        row = {"id": f"mem-{len(self.created) + 1}", **kwargs, "confirmed_count": 1, "status": "active"}
        self.created.append(row)
        return row

    async def reinforce(self, memory_id: str, *, repo: str) -> dict[str, Any] | None:
        self.reinforced.append((memory_id, repo))
        return {"id": memory_id, "repo": repo, "confirmed_count": 2}

    async def touch_applied(self, memory_ids: list[str]) -> None:
        self.touched.append(list(memory_ids))


class _FakeCalls:
    def __init__(self, response: str = "", *, refuse: bool = False, no_endpoint: bool = False) -> None:
        self.response = response
        self.refuse = refuse
        self.no_endpoint = no_endpoint
        self.calls: list[dict[str, Any]] = []

    async def endpoint(self, feature: str, model: str, repo: str | None) -> Endpoint | None:
        if self.no_endpoint:
            return None
        return Endpoint(model=model, root="https://api.example.test/v1", key="k", upstream_model=model, local=False)

    async def ask(self, feature: str, endpoint: Endpoint, client: Any, **kwargs: Any) -> str:
        self.calls.append({"feature": feature, "model": endpoint.model, **kwargs})
        if self.refuse:
            raise BackgroundCallRefused(feature, endpoint.model, object())
        return self.response


@pytest.mark.asyncio
async def test_distiller_adds_new_rule_from_human_feedback() -> None:
    repo = _FakeMemoriesRepo()
    calls = _FakeCalls(
        '{"action": "add", "rule": "Do not propose refactors under migrations/.", "scope": "scout", "area": null}'
    )

    async def lookup() -> Any:
        return lambda _r: "custom/qwen3-32b"

    distiller = DecisionMemoryDistiller(memories=repo, calls=calls, model_reader=lookup)
    try:
        out = await distiller.distill_once(
            repo="acme/widgets",
            source_kind="decline_reason",
            source_id="lead:1",
            feedback_text="Please stop proposing refactors under migrations/",
            context_summary="Crack proposal on migrations/runner.py",
            actor="alice",
        )
    finally:
        await distiller.close()

    assert out is not None and out["action"] == "add"
    assert len(repo.created) == 1
    assert repo.created[0]["rule"] == "Do not propose refactors under migrations/."
    assert repo.created[0]["scope"] == "scout"
    assert repo.created[0]["created_by"] == "alice"
    assert len(calls.calls) == 1 and calls.calls[0]["feature"] == "decision_memory"


@pytest.mark.asyncio
async def test_distiller_reinforces_existing_rule() -> None:
    existing = DecisionMemoryRule(
        id="mem-42",
        repo="acme/widgets",
        scope="review",
        rule="Always add unit tests for error paths.",
        source_kind="send_back",
        source_id="job-1",
        created_at=datetime(2026, 12, 20, tzinfo=UTC),
    )
    repo = _FakeMemoriesRepo([existing])
    calls = _FakeCalls('{"action": "reinforce", "reinforce_rule_id": "mem-42"}')

    async def lookup() -> Any:
        return lambda _r: "custom/qwen3-32b"

    distiller = DecisionMemoryDistiller(memories=repo, calls=calls, model_reader=lookup)
    try:
        out = await distiller.distill_once(
            repo="acme/widgets",
            source_kind="send_back",
            source_id="job-2",
            feedback_text="Missing unit tests for the 404 path again.",
            context_summary="PR #12 send-back",
            actor="bob",
        )
    finally:
        await distiller.close()

    assert out is not None and out["action"] == "reinforce"
    assert repo.reinforced == [("mem-42", "acme/widgets")]
    assert repo.created == []


@pytest.mark.asyncio
async def test_distiller_skips_bulk_aged_out_and_blank_feedback_without_calling_llm() -> None:
    repo = _FakeMemoriesRepo()
    calls = _FakeCalls('{"action": "add", "rule": "Should never run"}')

    async def lookup() -> Any:
        return lambda _r: "custom/qwen3-32b"

    distiller = DecisionMemoryDistiller(memories=repo, calls=calls, model_reader=lookup)
    try:
        assert (
            await distiller.distill_once(
                repo="acme/widgets",
                source_kind="decline_reason",
                source_id="lead:9",
                feedback_text="  Aged out: older than 30 days  ",
                context_summary="bulk cleanup",
                actor="alice",
            )
            is None
        )
        assert (
            await distiller.distill_once(
                repo="acme/widgets",
                source_kind="job_rating",
                source_id="job-9",
                feedback_text="   ",
                context_summary="empty note",
                actor="alice",
            )
            is None
        )
    finally:
        await distiller.close()

    assert calls.calls == []
    assert repo.created == []


@pytest.mark.asyncio
async def test_distiller_fails_open_on_budget_refusal_or_unconfigured_model() -> None:
    repo = _FakeMemoriesRepo()
    refusing_calls = _FakeCalls(refuse=True)

    async def lookup_on() -> Any:
        return lambda _r: "hosted/model"

    async def lookup_off() -> Any:
        return lambda _r: ""

    d1 = DecisionMemoryDistiller(memories=repo, calls=refusing_calls, model_reader=lookup_on)
    d2 = DecisionMemoryDistiller(memories=repo, calls=refusing_calls, model_reader=lookup_off)
    try:
        assert (
            await d1.distill_once(
                repo="acme/widgets",
                source_kind="send_back",
                source_id="job-1",
                feedback_text="Prefer explicit transactions.",
                context_summary="PR review",
                actor="alice",
            )
            is None
        )
        assert (
            await d2.distill_once(
                repo="acme/widgets",
                source_kind="send_back",
                source_id="job-1",
                feedback_text="Prefer explicit transactions.",
                context_summary="PR review",
                actor="alice",
            )
            is None
        )
    finally:
        await d1.close()
        await d2.close()


@pytest.mark.asyncio
async def test_load_decision_memory_block_renders_and_touches_only_applied_rules() -> None:
    r1 = DecisionMemoryRule(
        id="mem-1",
        repo="acme/widgets",
        scope="developer",
        rule="Keep public API responses backwards compatible.",
        source_kind="send_back",
        source_id="job-1",
        confirmed_count=3,
        created_at=datetime(2026, 12, 20, tzinfo=UTC),
    )
    r2 = DecisionMemoryRule(
        id="mem-2",
        repo="acme/widgets",
        scope="scout",
        rule="Scout-only rule.",
        source_kind="decline_reason",
        source_id="lead-1",
        created_at=datetime(2026, 12, 21, tzinfo=UTC),
    )
    repo = _FakeMemoriesRepo([r1, r2])
    block = await load_decision_memory_block(repo, "acme/widgets", scope="developer")
    assert "## Repository Decision Memory" in block
    assert "Keep public API responses backwards compatible. (confirmed 3x)" in block
    assert "Scout-only rule." not in block
    assert repo.touched == [["mem-1"]]


@pytest.mark.asyncio
async def test_load_decision_memory_block_fails_open_when_repo_raises() -> None:
    class _BrokenRepo:
        async def list_rules_for_prompt(self, repo: str, *, scope: Any = None) -> list[DecisionMemoryRule]:
            raise RuntimeError("db unavailable")

    assert await load_decision_memory_block(_BrokenRepo(), "acme/widgets", scope="triage") == ""


@pytest.mark.asyncio
async def test_load_decision_memory_block_fails_open_on_non_iterable_mock_return() -> None:
    class _WeirdRepo:
        async def list_rules_for_prompt(self, repo: str, *, scope: Any = None) -> Any:
            return None

    assert await load_decision_memory_block(_WeirdRepo(), "acme/widgets", scope="developer") == ""


@pytest.mark.asyncio
async def test_schedule_consumes_unexpected_task_exception_cleanly() -> None:
    import asyncio

    repo = _FakeMemoriesRepo()
    calls = _FakeCalls()

    async def lookup() -> Any:
        return lambda _r: "custom/qwen3-32b"

    distiller = DecisionMemoryDistiller(memories=repo, calls=calls, model_reader=lookup)

    async def _boom(**_kwargs: Any) -> Any:
        raise RuntimeError("unexpected failure")

    distiller.distill_once = _boom  # type: ignore[method-assign]
    scheduled = distiller.schedule(
        repo="acme/widgets",
        source_kind="send_back",
        source_id="job-1",
        feedback_text="Avoid mutating shared globals.",
        context_summary="PR review",
    )
    assert scheduled is True
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    await distiller.close()
