"""End-to-end tests for discovery acceptance-rate throttling in LeadsRepository, LeadsLoop, proposal_briefs, and API (#897)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from prometheus_client import CollectorRegistry

from embry0.api.v1 import proposals as proposals_api
from embry0.config import Embry0Config
from embry0.metrics.loop import LoopMetrics, sample
from embry0.services.leads import FinderResult, Lead
from embry0.services.leads.loop import LeadsLoop
from embry0.services.proposal_briefs import BriefSettings, ProposalBriefs, held, with_briefs
from embry0.services.proposals import Proposal
from embry0.settings.sections.leads import LeadsSettings
from embry0.storage.database import DatabasePool
from embry0.storage.repositories.leads import LeadsRepository
from embry0.storage.repositories.proposals import ProposalsRepository

NOW = datetime(2026, 12, 22, 12, 0, tzinfo=UTC)
REPO = "acme/widgets"


class _PolicySection:
    def __init__(self, policy: LeadsSettings) -> None:
        self._policy = policy

    def deployment(self) -> LeadsSettings:
        return self._policy

    def repo(self, _repo: str | None) -> LeadsSettings:
        return self._policy


def _lead(source_key: str, *, kind: str = "ci", repo: str = REPO, title: str = "CI red") -> Lead:
    return Lead(
        kind=kind,
        repo=repo,
        source_key=source_key,
        title=title,
        summary="red build",
        details="failing check on main",
        action="open a fix issue",
        url=f"https://example.com/{source_key}",
        severity="high",
    )


class _FakeLeadsRepo:
    def __init__(self, counts: dict[tuple[str, str], tuple[int, int]] | Exception) -> None:
        self._counts = counts
        self.upserted: list[Lead] = []
        self.marked_gone: list[tuple[str, str]] = []

    async def acceptance_counts(self, repos: Any, *, since: datetime) -> dict[tuple[str, str], tuple[int, int]]:
        if isinstance(self._counts, Exception):
            raise self._counts
        return dict(self._counts)

    async def known_ids(self, repo: str, kind: str) -> set[str]:
        return set()

    async def new_since(self, repo: str, kind: str, since: datetime) -> int:
        return 0

    async def upsert(self, leads: list[Lead], *, now: datetime, areas: dict[str, str | None]) -> None:
        self.upserted.extend(leads)

    async def mark_gone(self, repo: str, kind: str, seen: set[str], *, now: datetime) -> int:
        self.marked_gone.append((repo, kind))
        return 0

    async def open_sources(self, repo: str, kind: str) -> dict[str, str]:
        return {}


@pytest.mark.requires_postgres
@pytest.mark.asyncio
async def test_leads_repository_acceptance_counts_handles_latest_decision_snooze_shadow_and_filters(
    db_with_migrations: DatabasePool,
) -> None:
    db = db_with_migrations
    leads_repo = LeadsRepository(db)
    prop_repo = ProposalsRepository(db)

    # Proposal 0: accept -> decline (latest is decline).
    await prop_repo.record(
        proposal_id="lead:0", repo="Acme/Widgets", kind="ci", decision="accept", decided_by="op@example.com"
    )
    await db.execute(
        "UPDATE proposal_decisions SET created_at = $1 WHERE proposal_id = 'lead:0'", NOW - timedelta(days=10)
    )
    await prop_repo.record(
        proposal_id="lead:0",
        repo="Acme/Widgets",
        kind="ci",
        decision="decline",
        decided_by="op@example.com",
        reason="noisy",
    )
    # Proposal 1: accept within window.
    await prop_repo.record(
        proposal_id="lead:1", repo="Acme/Widgets", kind="ci", decision="accept", decided_by="op@example.com"
    )
    # Proposal 2: decline -> later snooze (snooze shadows earlier decline, so excluded).
    await prop_repo.record(
        proposal_id="lead:2", repo="Acme/Widgets", kind="ci", decision="decline", decided_by="op@example.com"
    )
    await db.execute(
        "UPDATE proposal_decisions SET created_at = $1 WHERE proposal_id = 'lead:2'", NOW - timedelta(days=5)
    )
    await prop_repo.record(
        proposal_id="lead:2",
        repo="Acme/Widgets",
        kind="ci",
        decision="snooze",
        decided_by="op@example.com",
        until=NOW + timedelta(days=1),
    )
    # Proposal 3: declined within window.
    await prop_repo.record(
        proposal_id="lead:3", repo="Acme/Widgets", kind="ci", decision="decline", decided_by="op@example.com"
    )
    # Proposal 4: declined 45 days ago -> outside 30-day window.
    await prop_repo.record(
        proposal_id="lead:4", repo="Acme/Widgets", kind="ci", decision="decline", decided_by="op@example.com"
    )
    await db.execute(
        "UPDATE proposal_decisions SET created_at = $1 WHERE proposal_id = 'lead:4'", NOW - timedelta(days=45)
    )
    # Proposal 5: different kind ('ticket') on same repo -> counted separately.
    await prop_repo.record(
        proposal_id="lead:5", repo="Acme/Widgets", kind="ticket", decision="decline", decided_by="op@example.com"
    )
    # Proposal 6: different repo -> excluded when only acme/widgets requested.
    await prop_repo.record(
        proposal_id="lead:6", repo="acme/other", kind="ci", decision="decline", decided_by="op@example.com"
    )
    # Proposal 7: bulk age-out cleanup decline -> excluded so housekeeping purges don't trigger throttling.
    await prop_repo.record(
        proposal_id="lead:7",
        repo="Acme/Widgets",
        kind="ci",
        decision="decline",
        decided_by="op@example.com",
        reason="Aged out: untouched for 30 days",
    )

    counts = await leads_repo.acceptance_counts(["acme/widgets"], since=NOW - timedelta(days=30))
    assert counts == {("acme/widgets", "ci"): (1, 2), ("acme/widgets", "ticket"): (0, 1)}, counts


@pytest.mark.asyncio
async def test_leads_loop_pause_throttle_skips_ci_and_ticket_and_clears_when_removed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    registry = CollectorRegistry()
    metrics = LoopMetrics(registry)
    fake_repo = _FakeLeadsRepo({(REPO, "ci"): (1, 9), (REPO, "ticket"): (0, 12)})

    finder_called = False

    async def _fake_ci(client: Any, repo: str) -> FinderResult:
        nonlocal finder_called
        finder_called = True
        return FinderResult([_lead("x", repo=repo)], complete=True)

    monkeypatch.setattr("embry0.services.leads.loop.find_failing_checks", _fake_ci)

    tracker = SimpleNamespace(list_backlog=AsyncMock())
    policy_holder = [
        _PolicySection(
            LeadsSettings(
                enabled=True,
                finders=("ticket", "ci"),
                min_acceptance_rate=0.15,
                acceptance_min_samples=10,
                throttle_action="pause",
            )
        )
    ]
    targets_holder = [[REPO]]
    loop = LeadsLoop(
        settings=AsyncMock(side_effect=lambda: policy_holder[0]),
        leads=fake_repo,
        targets=AsyncMock(side_effect=lambda _s: list(targets_holder[0])),
        client_for=AsyncMock(return_value=object()),
        forge_of=AsyncMock(return_value="github"),
        trackers=AsyncMock(return_value={"linear": tracker}),
        tracked=AsyncMock(return_value=False),
        trigger_labels=AsyncMock(return_value=[]),
        areas_for=AsyncMock(return_value=[]),
        metrics=metrics,
        clock=lambda: NOW,
    )

    summary = await loop.tick(backlog=True)

    assert not finder_called, "paused ci finder must not execute"
    tracker.list_backlog.assert_not_called()
    assert fake_repo.upserted == [] and fake_repo.marked_gone == []
    assert summary[REPO]["ci"]["throttled"]["action"] == "pause"
    assert summary[REPO]["ticket"]["throttled"]["action"] == "pause"
    assert sample(registry, "embry0_discovery_throttled", {"repo": "acme_widgets", "kind": "ci"}) == 1.0
    assert sample(registry, "embry0_discovery_throttled", {"repo": "acme_widgets", "kind": "ticket"}) == 1.0

    # Removing 'ci' from policy.finders clears its throttle entry and resets its gauge to 0.
    policy_holder[0] = _PolicySection(
        LeadsSettings(
            enabled=True,
            finders=("ticket",),
            min_acceptance_rate=0.15,
            acceptance_min_samples=10,
            throttle_action="pause",
        )
    )
    await loop.tick(backlog=False)
    assert sample(registry, "embry0_discovery_throttled", {"repo": "acme_widgets", "kind": "ci"}) == 0.0
    assert sample(registry, "embry0_discovery_throttled", {"repo": "acme_widgets", "kind": "ticket"}) == 1.0

    # Removing repo from targets on a full pass clears remaining throttle entries & resets gauge to 0.
    targets_holder[0] = []
    await loop.tick(backlog=False)
    assert sample(registry, "embry0_discovery_throttled", {"repo": "acme_widgets", "kind": "ticket"}) == 0.0


@pytest.mark.asyncio
async def test_digest_only_throttle_holds_proposals_deprioritizes_briefs_and_filters_api(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    registry = CollectorRegistry()
    metrics = LoopMetrics(registry)
    fake_repo = _FakeLeadsRepo({(REPO, "ci"): (1, 9)})
    ci_lead = _lead("wf1", kind="ci")
    alert_lead = _lead("al1", kind="alert", title="Alert high")

    async def _fake_ci(client: Any, repo: str) -> FinderResult:
        return FinderResult([ci_lead], complete=True)

    monkeypatch.setattr("embry0.services.leads.loop.find_failing_checks", _fake_ci)

    policy_sec = _PolicySection(
        LeadsSettings(
            enabled=True,
            finders=("ci",),
            min_acceptance_rate=0.15,
            acceptance_min_samples=10,
            throttle_action="digest_only",
        )
    )
    loop = LeadsLoop(
        settings=AsyncMock(return_value=policy_sec),
        leads=fake_repo,
        targets=AsyncMock(return_value=[REPO]),
        client_for=AsyncMock(return_value=object()),
        forge_of=AsyncMock(return_value="github"),
        trackers=AsyncMock(return_value={}),
        tracked=AsyncMock(return_value=False),
        trigger_labels=AsyncMock(return_value=[]),
        areas_for=AsyncMock(return_value=[]),
        metrics=metrics,
        clock=lambda: NOW,
    )

    summary = await loop.tick()
    assert len(fake_repo.upserted) == 1, "digest_only still records leads"
    assert summary[REPO]["ci"]["throttled"]["action"] == "digest_only"
    throttled_set = loop.throttled_digest_only()
    assert throttled_set == frozenset({(REPO, "ci")})
    assert sample(registry, "embry0_discovery_throttled", {"repo": "acme_widgets", "kind": "ci"}) == 1.0

    ci_prop = Proposal(
        id=ci_lead.id,
        kind="ci",
        repo="Acme/Widgets",
        title="CI red",
        summary="red build",
        details="failing check on main",
        action="open a fix issue",
        url="https://e/ci",
        owners=("alice",),
        created_at=NOW,
        extra={"severity": "high"},
    )
    alert_prop = Proposal(
        id=alert_lead.id,
        kind="alert",
        repo="Acme/Widgets",
        title="Alert high",
        summary="dep alert",
        details="high vuln",
        action="open a fix issue",
        url="https://e/alert",
        owners=("alice",),
        created_at=NOW - timedelta(minutes=5),
        extra={"severity": "high"},
    )

    # ProposalBriefs.pending() orders unheld alert_prop BEFORE newer digest_only-throttled ci_prop.
    brief_store = SimpleNamespace(prune=AsyncMock(), all=AsyncMock(return_value={}))
    pb = ProposalBriefs(
        proposals=AsyncMock(return_value=[ci_prop, alert_prop]),
        store=brief_store,
        throttled=loop.throttled_digest_only,
    )
    pending = await pb.pending(BriefSettings(models=AsyncMock(), leads=policy_sec, voice=""))  # type: ignore[arg-type]
    assert [p.id for p, _, _ in pending] == [alert_prop.id, ci_prop.id]

    assert not held(ci_prop, policy_sec.deployment())
    assert held(ci_prop, policy_sec.deployment(), throttled_digest_only=throttled_set)
    shown = with_briefs([ci_prop], {}, policy_sec, throttled_digest_only=throttled_set)  # type: ignore[arg-type]
    assert shown[0]["held"] is True

    # HTTP-level test against /api/v1/proposals and /api/v1/proposals/{id}.
    app = FastAPI()
    app.state.config = Embry0Config(_env_file=None, auth_dev_mode=True, webhook_dev_mode=True)
    app.state.leads_loop = loop
    app.state.proposal_briefs_repo = None
    app.include_router(proposals_api.router, prefix="/api/v1")
    monkeypatch.setattr(proposals_api, "feed", AsyncMock(return_value=[ci_prop, alert_prop]))
    monkeypatch.setattr(proposals_api, "leads_policy", AsyncMock(return_value=policy_sec))
    monkeypatch.setattr(proposals_api, "readable", lambda _req, items: items)
    monkeypatch.setattr(proposals_api, "owned_by", AsyncMock(side_effect=lambda _req, items, _owner: items))
    monkeypatch.setattr(proposals_api, "readable_proposal", AsyncMock(return_value=ci_prop))

    client = TestClient(app)
    r_default = client.get("/api/v1/proposals")
    assert r_default.status_code == 200
    assert [p["id"] for p in r_default.json()["proposals"]] == [alert_prop.id]

    r_all = client.get("/api/v1/proposals?include_held=true")
    assert r_all.status_code == 200
    by_id = {p["id"]: p for p in r_all.json()["proposals"]}
    assert by_id[ci_prop.id]["held"] is True and by_id[alert_prop.id]["held"] is False

    r_one = client.get(f"/api/v1/proposals/{ci_prop.id}")
    assert r_one.status_code == 200 and r_one.json()["held"] is True

    # Fail-open when acceptance_counts raises a DB error.
    loop.leads = _FakeLeadsRepo(RuntimeError("db blip"))
    await loop.tick()
    assert loop.throttled_digest_only() == frozenset()
    assert sample(registry, "embry0_discovery_throttled", {"repo": "acme_widgets", "kind": "ci"}) == 0.0
