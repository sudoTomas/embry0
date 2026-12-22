"""End-to-end tests for discovery acceptance-rate throttling in LeadsRepository, LeadsLoop, and proposal_briefs (#897)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock

import pytest
from prometheus_client import CollectorRegistry

from embry0.metrics.loop import LoopMetrics, sample
from embry0.services.leads import FinderResult, Lead
from embry0.services.leads.loop import LeadsLoop
from embry0.services.proposal_briefs import held, with_briefs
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


def _lead(source_key: str, *, repo: str = REPO, title: str = "CI red") -> Lead:
    return Lead(
        kind="ci",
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
async def test_leads_repository_acceptance_counts_uses_latest_decision_and_window(
    db_with_migrations: DatabasePool,
) -> None:
    db = db_with_migrations
    leads_repo = LeadsRepository(db)
    prop_repo = ProposalsRepository(db)

    created_ids: list[str] = []
    for i in range(5):
        lead = _lead(f"wf:{i}", repo="Acme/Widgets", title=f"CI fail {i}")
        await leads_repo.upsert([lead], now=NOW - timedelta(days=40), areas={lead.id: None})
        created_ids.append(lead.id)

    # Lead 0: accepted -> later declined (latest is decline).
    await prop_repo.record(
        proposal_id=created_ids[0], repo="Acme/Widgets", kind="ci", decision="accept", decided_by="op@example.com"
    )
    await db.execute(
        "UPDATE proposal_decisions SET created_at = $2 WHERE proposal_id = $1",
        created_ids[0],
        NOW - timedelta(days=10),
    )
    await prop_repo.record(
        proposal_id=created_ids[0],
        repo="Acme/Widgets",
        kind="ci",
        decision="decline",
        decided_by="op@example.com",
        reason="noisy",
    )
    # Lead 1: accepted within window.
    await prop_repo.record(
        proposal_id=created_ids[1], repo="Acme/Widgets", kind="ci", decision="accept", decided_by="op@example.com"
    )
    # Lead 2: snoozed only -> ignored.
    await prop_repo.record(
        proposal_id=created_ids[2],
        repo="Acme/Widgets",
        kind="ci",
        decision="snooze",
        decided_by="op@example.com",
        until=NOW + timedelta(days=1),
    )
    # Lead 3: declined within window.
    await prop_repo.record(
        proposal_id=created_ids[3], repo="Acme/Widgets", kind="ci", decision="decline", decided_by="op@example.com"
    )
    # Lead 4: declined 45 days ago -> outside 30-day window.
    await prop_repo.record(
        proposal_id=created_ids[4], repo="Acme/Widgets", kind="ci", decision="decline", decided_by="op@example.com"
    )
    await db.execute(
        "UPDATE proposal_decisions SET created_at = $2 WHERE proposal_id = $1",
        created_ids[4],
        NOW - timedelta(days=45),
    )

    counts = await leads_repo.acceptance_counts(["acme/widgets"], since=NOW - timedelta(days=30))
    assert counts == {("acme/widgets", "ci"): (1, 2)}, counts


@pytest.mark.asyncio
async def test_leads_loop_pause_throttle_skips_finder_and_updates_loop_metrics(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    registry = CollectorRegistry()
    metrics = LoopMetrics(registry)
    fake_repo = _FakeLeadsRepo({(REPO, "ci"): (1, 9)})  # 10% < 15%, total=10 >= 10

    finder_called = False

    async def _fake_ci(client: Any, repo: str) -> FinderResult:
        nonlocal finder_called
        finder_called = True
        return FinderResult([_lead("x", repo=repo)], complete=True)

    monkeypatch.setattr("embry0.services.leads.loop.find_failing_checks", _fake_ci)

    policy_sec = _PolicySection(
        LeadsSettings(
            enabled=True,
            finders=("ci",),
            min_acceptance_rate=0.15,
            acceptance_min_samples=10,
            throttle_action="pause",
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

    assert not finder_called, "paused throttled finder must not execute"
    assert fake_repo.upserted == [] and fake_repo.marked_gone == []
    assert "throttled:" in summary[REPO]["ci"]["skipped"]
    assert summary[REPO]["ci"]["throttled"]["action"] == "pause"
    assert loop.throttled_digest_only() == frozenset()
    assert sample(registry, "embry0_discovery_throttled", {"repo": "acme_widgets", "kind": "ci"}) == 1.0


@pytest.mark.asyncio
async def test_leads_loop_digest_only_throttle_holds_proposals_and_fails_open_on_db_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    registry = CollectorRegistry()
    metrics = LoopMetrics(registry)
    fake_repo = _FakeLeadsRepo({(REPO, "ci"): (1, 9)})
    sample_lead = _lead("wf1")

    async def _fake_ci(client: Any, repo: str) -> FinderResult:
        return FinderResult([sample_lead], complete=True)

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

    # Proposal of throttled (repo, kind) is held from chat asks while visible with briefs.
    prop = Proposal(
        id=sample_lead.id,
        kind="ci",
        repo="Acme/Widgets",
        title="CI red",
        summary="red build",
        details="failing check on main",
        action="open a fix issue",
        url="https://e",
        owners=("alice",),
        created_at=NOW,
        extra={"severity": "high"},
    )
    assert not held(prop, policy_sec.deployment()), "without throttle, high ci lead is not held"
    assert held(prop, policy_sec.deployment(), throttled_digest_only=throttled_set)
    shown = with_briefs([prop], {}, policy_sec, throttled_digest_only=throttled_set)  # type: ignore[arg-type]
    assert shown[0]["held"] is True

    # Fail-open when acceptance_counts raises a DB error.
    loop.leads = _FakeLeadsRepo(RuntimeError("db blip"))
    await loop.tick()
    assert loop.throttled_digest_only() == frozenset()
    assert sample(registry, "embry0_discovery_throttled", {"repo": "acme_widgets", "kind": "ci"}) == 0.0
