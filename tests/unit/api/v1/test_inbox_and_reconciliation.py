"""TDD tests for #896 Part 1: unified /api/v1/inbox, per-decision can_answer
and for=me done inclusion, merge_sync handoff settlement, and digest backlog."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from httpx import ASGITransport, AsyncClient

from embry0.api.app import create_app
from embry0.config import Embry0Config
from embry0.services.merge_sync.facts import DeliveryState, PullRequestFact
from embry0.services.merge_sync.recorder import DeliveryRecorder
from embry0.services.proposals import Proposal
from tests.fixtures.leads import MemorySettings

HEADERS = {"X-Requested-With": "XMLHttpRequest"}
NOW = datetime.now(UTC)


@pytest.mark.asyncio
async def test_delivery_recorder_settles_open_handoff_on_external_pr_merge_and_close():
    """When a PR merges or closes externally, DeliveryRecorder settles any open
    done:<job_id> handoff (and never settles on dry_run or pr_open, #896)."""
    job_row = {
        "job_id": "job-ext-1",
        "issue_id": "iss-ext-1",
        "repo": "acme/web",
        "pr_url": "https://github.com/acme/web/pull/42",
        "status": "completed",
        "delivery_state": "pr_open",
        "delivery_state_at": NOW - timedelta(hours=1),
        "created_at": NOW - timedelta(hours=2),
    }

    delivery_repo = MagicMock()
    delivery_repo.find_by_pr_urls = AsyncMock(return_value=[dict(job_row)])
    delivery_repo.find_unlinked_in_repo = AsyncMock(return_value=[])

    async def _apply(job_id: str, decide_fn: Any):
        write = decide_fn(dict(job_row))
        return dict(job_row), write

    delivery_repo.apply = AsyncMock(side_effect=_apply)

    issues_repo = MagicMock()
    issues_repo.update = AsyncMock()

    handoffs_repo = MagicMock()
    handoffs_repo.close = AsyncMock(
        return_value={"id": "ho-1", "decision_id": "done:job-ext-1", "state": "decided", "outcome": "pr_merged"}
    )

    recorder = DeliveryRecorder(delivery_repo, issues_repo, handoffs_repo=handoffs_repo)

    fact_merged = PullRequestFact(
        url="https://github.com/acme/web/pull/42",
        repo="acme/web",
        number=42,
        state=DeliveryState.MERGED,
        at=NOW,
    )

    # Dry run must NOT settle handoffs
    await recorder.record(fact_merged, source="sweep", dry_run=True)
    handoffs_repo.close.assert_not_awaited()

    # Live run settles the open done:<job_id> handoff
    await recorder.record(fact_merged, source="webhook", dry_run=False)
    handoffs_repo.close.assert_awaited_once()
    close_kwargs = handoffs_repo.close.await_args.kwargs
    assert close_kwargs["decision_id"] == "done:job-ext-1"
    assert close_kwargs["state"] == "decided"
    assert close_kwargs["outcome"] == "pr_merged"


@pytest.mark.asyncio
async def test_inbox_endpoints_return_tiered_items_and_counts(monkeypatch: pytest.MonkeyPatch):
    """GET /api/v1/inbox and /api/v1/inbox/counts unify Tier 0 blocked jobs,
    Tier 1 done/merge-ready work, and Tier 2 offered proposals (#896)."""
    from embry0.api.v1 import proposals as proposals_api
    from embry0.api.v1 import world as world_api

    app = create_app(Embry0Config(_env_file=None, auth_dev_mode=True, webhook_dev_mode=True))
    app.state.db = None
    app.state.settings = MemorySettings()

    paused_job = {
        "job_id": "job-paused-1",
        "issue_id": "iss-1",
        "repo": "acme/web",
        "task": "Fix auth retry",
        "status": "awaiting_input",
        "account_wait": None,
        "dispatched_by": "dev@example.com",
        "created_at": NOW - timedelta(hours=1),
        "updated_at": NOW - timedelta(minutes=10),
    }
    account_wait_job = {
        "job_id": "job-acct-wait",
        "issue_id": "iss-2",
        "repo": "acme/web",
        "task": "Waiting on quota",
        "status": "paused",
        "account_wait": {"provider": "anthropic", "until": (NOW + timedelta(hours=2)).isoformat()},
        "created_at": NOW - timedelta(hours=2),
        "updated_at": NOW - timedelta(hours=1),
    }
    done_job = {
        "job_id": "job-done-1",
        "repo": "acme/web",
        "area": None,
        "task": "Add rate limiter",
        "status": "completed",
        "delivery_state": None,
        "pr_url": "https://github.com/acme/web/pull/12",
        "pipeline_template": "default",
        "created_at": NOW - timedelta(hours=3),
        "finished_at": NOW - timedelta(minutes=20),
        "error_code": None,
        "error_message": None,
        "total_cost_usd": 1.25,
        "dispatched_by": "dev@example.com",
        "agent_type": "developer",
    }

    jobs_repo = MagicMock()

    async def _list_all(*, status: str | None = None, **_kw: Any):
        if status == "awaiting_input":
            return [dict(paused_job)], 1
        if status == "paused":
            return [dict(account_wait_job)], 1
        return [], 0

    jobs_repo.list_all = AsyncMock(side_effect=_list_all)
    jobs_repo.card_rows = AsyncMock(return_value={"job-done-1": {"result_summary": "Done.", "started_at": NOW}})
    jobs_repo.get = AsyncMock(return_value=dict(done_job))
    app.state.jobs_repo = jobs_repo

    inputs_repo = MagicMock()
    inputs_repo.list_for_job = AsyncMock(
        return_value=[{"id": "inp-1", "question": "Which region?", "status": "pending", "importance": "blocking"}]
    )
    app.state.inputs_repo = inputs_repo

    world_repo = MagicMock()
    world_repo.inbox = AsyncMock(return_value=[dict(done_job)])
    world_repo.merge_approvals = AsyncMock(
        return_value={"job-done-1": {"id": "ma-1", "status": "pending", "ask": "{}"}}
    )
    app.state.world_repo = world_repo
    app.state.job_briefs_repo = None
    app.state.proposal_briefs_repo = None
    app.state.job_verifications_repo = None

    offer = Proposal(
        id="crack:1",
        kind="crack",
        repo="acme/web",
        title="Tighten timeout",
        summary="Reduce idle timeout.",
        details="details",
        action="Start it",
        created_at=NOW - timedelta(hours=1),
        owners=("octocat",),
        extra={"severity": "high", "paths": ["src/app.py"]},
    )
    monkeypatch.setattr(proposals_api, "feed", AsyncMock(return_value=[offer]))
    monkeypatch.setattr(world_api, "_pr_stats", AsyncMock(return_value=None))

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get("/api/v1/inbox", headers=HEADERS)
        counts_resp = await client.get("/api/v1/inbox/counts", headers=HEADERS)

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["counts"] == {"unblock_now": 1, "ready_to_ship": 1, "offered_work": 1, "total": 3}
    tiers = [item["tier"] for item in body["items"]]
    assert tiers == [0, 1, 2], f"items must be sorted tier 0 -> 1 -> 2, got {tiers}"
    assert body["items"][0]["job_id"] == "job-paused-1"
    assert body["items"][0]["can_answer"] is True
    assert body["items"][1]["job_id"] == "job-done-1"
    assert body["items"][1]["approval_id"] == "ma-1"
    assert body["items"][2]["decision_id"] == "offer:crack:1"
    assert counts_resp.status_code == 200
    assert counts_resp.json() == {"unblock_now": 1, "ready_to_ship": 1, "offered_work": 1, "total": 3}


@pytest.mark.asyncio
async def test_decisions_for_me_includes_owned_done_and_populates_can_answer(monkeypatch: pytest.MonkeyPatch):
    """GET /api/v1/decisions?for=me must include owned stage=='done' decisions
    and every decision must carry per-item can_answer computed via answer_rule (#896)."""
    from embry0.api import answers as answers_api
    from embry0.api.v1 import decisions as decisions_api
    from embry0.api.v1 import proposals as proposals_api
    from embry0.api.v1 import world as world_api
    from embry0.services.answer_rule import Answerer

    app = create_app(Embry0Config(_env_file=None, auth_dev_mode=True, webhook_dev_mode=True))
    app.state.db = None
    app.state.settings = MemorySettings()
    app.state.job_briefs_repo = None
    app.state.proposal_briefs_repo = None
    app.state.job_verifications_repo = None

    done_owned = {
        "job_id": "job-owned",
        "repo": "acme/owned",
        "area": None,
        "task": "Owned PR",
        "status": "completed",
        "delivery_state": None,
        "pr_url": "https://github.com/acme/owned/pull/1",
        "pipeline_template": "default",
        "created_at": NOW - timedelta(hours=2),
        "finished_at": NOW - timedelta(minutes=10),
        "error_code": None,
        "error_message": None,
        "total_cost_usd": 1.0,
        "dispatched_by": "someone",
        "agent_type": "developer",
    }
    done_other = {**done_owned, "job_id": "job-other", "repo": "acme/other", "task": "Other PR"}

    world_repo = MagicMock()
    world_repo.inbox = AsyncMock(return_value=[dict(done_owned), dict(done_other)])
    world_repo.merge_approvals = AsyncMock(return_value={})
    app.state.world_repo = world_repo

    jobs_repo = MagicMock()
    jobs_repo.card_rows = AsyncMock(return_value={})
    jobs_repo.get = AsyncMock(side_effect=lambda jid: dict(done_owned) if jid == "job-owned" else dict(done_other))
    app.state.jobs_repo = jobs_repo

    person = SimpleNamespace(
        id="p-alice",
        email="alice@example.com",
        disabled=False,
        identities=[{"forge": "github", "login": "alice"}],
    )
    non_admin_viewer = Answerer(
        actor="alice@example.com",
        people=(person,),
        email="alice@example.com",
        admin=False,
        disabled=False,
        known=True,
        user_id="u-alice",
    )

    class _FakeDir:
        def owns(self, p: Any, decision: dict[str, Any]) -> bool:
            return p.id == "p-alice" and str(decision.get("repo") or "").lower() == "acme/owned"

    monkeypatch.setattr(proposals_api, "feed", AsyncMock(return_value=[]))
    monkeypatch.setattr(world_api, "_pr_stats", AsyncMock(return_value=None))
    monkeypatch.setattr(answers_api, "request_answerer", AsyncMock(return_value=non_admin_viewer))
    monkeypatch.setattr(decisions_api, "_me", AsyncMock(return_value=(_FakeDir(), [person])))

    async def _fake_merge_refusal(_state: Any, _ans: Any, approval: dict[str, Any]) -> str | None:
        return None if str(approval.get("repo") or "").lower() == "acme/owned" else "not their merge"

    monkeypatch.setattr("embry0.services.answer_rule.merge_refusal", _fake_merge_refusal)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        all_resp = await client.get("/api/v1/decisions?stage=done", headers=HEADERS)
        mine_resp = await client.get("/api/v1/decisions?for=me", headers=HEADERS)

    assert all_resp.status_code == 200
    by_id = {d["id"]: d for d in all_resp.json()["decisions"]}
    assert by_id["done:job-owned"]["can_answer"] is True
    assert by_id["done:job-other"]["can_answer"] is False

    assert mine_resp.status_code == 200
    mine_ids = [d["id"] for d in mine_resp.json()["decisions"]]
    assert mine_ids == ["done:job-owned"], f"for=me must include owned done decision only, got {mine_ids}"
