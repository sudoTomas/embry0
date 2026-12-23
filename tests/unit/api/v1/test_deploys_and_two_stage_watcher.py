"""Tests for #898 Part 3: decoupled Alertmanager promotion, deploy ingestion,
post-deploy verification, and two-stage watcher orchestration.
"""

from __future__ import annotations

import json
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from embry0.api.app import create_app
from embry0.config import Embry0Config
from embry0.metrics.loop import LoopMetrics
from embry0.services.deploy_events import DeployEventService
from embry0.services.log_signatures import LogCluster, LogEntry
from embry0.services.post_deploy_verify import RegressionPolicy, SignatureObservation
from embry0.services.signature_delta import Change, SignatureChange, WindowDelta
from embry0.services.watcher import WatcherService
from embry0.services.watcher_classifier import Stage1Decision
from embry0.settings.sections.watcher import WATCHER
from embry0.storage.database import DatabasePool
from embry0.storage.repositories.alert_events import AlertEventsRepository
from embry0.storage.repositories.deploy_events import DeployEventsRepository
from embry0.storage.repositories.repos import ReposRepository
from tests.fixtures.webhooks import alertmanager_alert


def _make_app(
    db: DatabasePool,
    *,
    repo_map: str = "",
    watcher_repo: str = "",
    cases: object | None = None,
    deploy_sync: object | None = None,
    metrics: LoopMetrics | None = None,
):
    @asynccontextmanager
    async def _noop_lifespan(app):
        yield

    config = Embry0Config(
        _env_file=None,
        database_url="postgresql://unused",
        auth_dev_mode=True,
        webhook_dev_mode=True,
        alertmanager_webhook_secret="",
        alertmanager_repo_map=repo_map,
        github_webhook_secret="",
        gitlab_webhook_secret="",
        watcher_repo=watcher_repo,
    )
    app = create_app(config, lifespan_override=_noop_lifespan)
    app.state.db = db
    app.state.config = config
    app.state.repos_repo = ReposRepository(db)
    app.state.alert_events_repo = AlertEventsRepository(db)
    app.state.deploy_events_repo = DeployEventsRepository(db)
    app.state.deploy_events_service = DeployEventService(
        app.state.deploy_events_repo,
        deploy_sync_for=(lambda _r: deploy_sync) if deploy_sync is not None else None,
    )
    app.state.healing_cases = cases
    app.state.loop_metrics = metrics
    return app


class _SpyCases:
    def __init__(self) -> None:
        self.opened: list[dict[str, object]] = []

    async def find_by_fingerprint(self, fingerprint: str, *, origin: object, repo: str | None = None):
        return None

    async def open_case(self, **kwargs: object):
        from embry0.services.healing.service import CaseResult, WriteOutcome

        self.opened.append(kwargs)
        return CaseResult({"id": f"hc-{len(self.opened)}"}, WriteOutcome.APPLIED)


@pytest.mark.requires_postgres
async def test_alertmanager_decouples_transient_and_unmapped_alerts_from_healing_cases(
    db_with_migrations: DatabasePool,
) -> None:
    """#898 Part B:
    - Unmapped alerts NEVER fall back to WATCHER_REPO; they persist in alert_events
      with repo=NULL and increment embry0_alert_unmapped_total.
    - Transient critical alerts (<5m old) are held in alert_events without opening a case.
    - Repeated warning alerts promote on the 3rd firing within 24h and link healing_case_id.
    """
    from prometheus_client import CollectorRegistry

    cases = _SpyCases()
    metrics = LoopMetrics(CollectorRegistry())
    app = _make_app(
        db_with_migrations,
        repo_map=json.dumps({"acme-api": "acme/api"}),
        watcher_repo="legacy/fallback",
        cases=cases,
        metrics=metrics,
    )
    now = datetime.now(UTC)

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        # 1. Unmapped alert: must NOT fall back to legacy/fallback!
        unmapped_payload = alertmanager_alert(
            alertname="OrphanAlert",
            labels={"name": "unmapped-service", "severity": "critical"},
            starts_at=(now - timedelta(minutes=20)).isoformat(),
        )
        r_unmapped = await client.post("/api/v1/webhook/alertmanager", json=unmapped_payload)
        assert r_unmapped.status_code == 200
        assert cases.opened == [], "unmapped alert must never open a case on legacy WATCHER_REPO"
        rows_unmapped = await app.state.alert_events_repo.list_recent()
        assert len(rows_unmapped) == 1 and rows_unmapped[0]["repo"] is None
        assert metrics._alert_unmapped.labels(alertname="orphanalert")._value.get() == 1.0

        # 1b. Mapped alert WITHOUT a fingerprint field must NOT be misclassified as unmapped.
        no_fp_payload = alertmanager_alert(
            alertname="MissingFpAlert",
            fingerprint="",
            labels={"name": "acme-api", "severity": "critical"},
            starts_at=(now - timedelta(minutes=1)).isoformat(),
        )
        r_no_fp = await client.post("/api/v1/webhook/alertmanager", json=no_fp_payload)
        assert r_no_fp.status_code == 200
        assert r_no_fp.json()["held"] == 1
        assert metrics._alert_unmapped.labels(alertname="missingfpalert")._value.get() == 0.0

        # 2. Brand-new critical alert (1 min old): held in alert_events, NOT promoted yet.
        fresh_crit = alertmanager_alert(
            alertname="FreshCrash",
            fingerprint="fp-fresh-crit",
            labels={"name": "acme-api", "severity": "critical"},
            starts_at=(now - timedelta(minutes=1)).isoformat(),
        )
        r_fresh = await client.post("/api/v1/webhook/alertmanager", json=fresh_crit)
        assert r_fresh.status_code == 200
        assert r_fresh.json()["held"] == 1
        assert cases.opened == []

        # 3. Warning alert: held on 1st and 2nd firing, promoted on 3rd firing within 24h.
        warn_payload = alertmanager_alert(
            alertname="SlowQuery",
            fingerprint="fp-warn-repeat",
            labels={"name": "acme-api", "severity": "warning"},
            starts_at=(now - timedelta(minutes=10)).isoformat(),
        )
        assert (await client.post("/api/v1/webhook/alertmanager", json=warn_payload)).json()["held"] == 1
        assert (await client.post("/api/v1/webhook/alertmanager", json=warn_payload)).json()["held"] == 1
        assert cases.opened == []
        third = await client.post("/api/v1/webhook/alertmanager", json=warn_payload)
        assert third.status_code == 200
        assert third.json()["recorded"] == 1
        assert len(cases.opened) == 1
        assert cases.opened[0]["repo"] == "acme/api"


@pytest.mark.requires_postgres
async def test_deploy_api_and_forge_webhooks_record_and_anchor_immediately(
    db_with_migrations: DatabasePool,
) -> None:
    anchored_calls: list[tuple[str, list[object]]] = []

    class _SpyDeploySync:
        async def record(self, repo: str, markers: list[object]) -> dict[str, int]:
            anchored_calls.append((repo, markers))
            return {"recorded": 1, "undetermined": 0}

    app = _make_app(db_with_migrations, deploy_sync=_SpyDeploySync())
    await app.state.repos_repo.register("acme/widgets", forge="github")

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        csrf = {"X-Requested-With": "XMLHttpRequest"}
        # POST /api/v1/deploys records deploy and triggers immediate anchoring.
        resp = await client.post(
            "/api/v1/deploys",
            headers=csrf,
            json={"repo": "acme/widgets", "sha": "a1b2c3d4e5f6", "environment": "production", "services": ["api"]},
        )
        assert resp.status_code == 201, resp.text
        data = resp.json()
        assert data["created"] is True
        assert data["anchored_cases"] == 1
        assert len(anchored_calls) == 1

        # Second identical POST is idempotent (created=False).
        dup = await client.post(
            "/api/v1/deploys",
            headers=csrf,
            json={"repo": "acme/widgets", "sha": "a1b2c3d4e5f6", "environment": "production", "services": ["api"]},
        )
        assert dup.status_code == 201
        assert dup.json()["created"] is False
        assert dup.json()["id"] == data["id"]

        # GitHub deployment_status webhook (state=success) records deploy.
        gh_resp = await client.post(
            "/api/v1/webhook",
            headers={"X-GitHub-Event": "deployment_status"},
            json={
                "deployment_status": {"state": "success", "environment": "production", "id": 77},
                "deployment": {"sha": "deadbeef1234", "environment": "production", "creator": {"login": "bob"}},
                "repository": {"full_name": "acme/widgets"},
            },
        )
        assert gh_resp.status_code == 200 and gh_resp.json()["status"] == "accepted"

        # GitLab deployment webhook (status=success) for staging records deploy WITHOUT anchoring prod cases.
        anchored_before_staging = len(anchored_calls)
        gl_resp = await client.post(
            "/api/v1/webhook/gitlab",
            json={
                "object_kind": "deployment",
                "status": "success",
                "environment": "staging",
                "commit_sha": "cafebabe5678",
                "deployment_id": 88,
                "project": {"path_with_namespace": "acme/widgets"},
                "user": {"username": "carol"},
            },
        )
        assert gl_resp.status_code == 200 and gl_resp.json()["status"] == "accepted"
        assert len(anchored_calls) == anchored_before_staging

        # Unregistered repo in GitHub deployment_status is ignored cleanly.
        unreg_resp = await client.post(
            "/api/v1/webhook",
            headers={"X-GitHub-Event": "deployment_status"},
            json={
                "deployment_status": {"state": "success", "environment": "production", "id": 99},
                "deployment": {"sha": "111111111111", "environment": "production"},
                "repository": {"full_name": "stranger/unregistered"},
            },
        )
        assert unreg_resp.status_code == 200 and unreg_resp.json()["status"] == "ignored"
        assert await app.state.deploy_events_repo.list_for_repo("stranger/unregistered") == []

        # GET /api/v1/repos/{repo}/-/deploys lists all 3 deploys.
        listed = await client.get("/api/v1/repos/acme/widgets/-/deploys")
        assert listed.status_code == 200
        shas = {d["sha"] for d in listed.json()["deploys"]}
        assert shas == {"a1b2c3d4e5f6", "deadbeef1234", "cafebabe5678"}


@pytest.mark.requires_postgres
async def test_deploy_event_service_verify_due_flags_regression_and_sends_card(
    db_with_migrations: DatabasePool,
) -> None:
    repo = DeployEventsRepository(db_with_migrations)
    now = datetime.now(UTC)
    sent_cards: list[tuple[str, object]] = []

    async def _read_sigs(r: str, start: datetime, end: datetime) -> list[SignatureObservation]:
        return [
            SignatureObservation(
                signature_id="sig-boom",
                level="ERROR",
                template="NullPointerException in checkout",
                service="api",
                post_deploy_count=12,
                baseline_hourly_rate=0.0,
                is_new=True,
            )
        ]

    async def _send_card(deploy: dict[str, object], card: object) -> None:
        sent_cards.append((str(deploy["id"]), card))

    svc = DeployEventService(
        repo,
        signature_reader=_read_sigs,
        card_sender=_send_card,
        policy_for=AsyncMock(return_value=(True, RegressionPolicy(verify_window_minutes=15))),
    )
    dep = await svc.record(
        repo="acme/widgets",
        sha="112233445566",
        environment="production",
        deployed_at=now - timedelta(minutes=20),
    )
    # Unwired signature_reader must leave pending deploys untouched (never rubber-stamp 'passed').
    unwired_svc = DeployEventService(repo)
    assert await unwired_svc.verify_due(now=now) == []

    outcomes = await svc.verify_due(now=now)
    assert len(outcomes) == 1
    assert outcomes[0]["id"] == dep["id"]
    assert outcomes[0]["verification_status"] == "regressed"
    assert len(sent_cards) == 1


@pytest.mark.requires_postgres
async def test_read_log_signature_observations_keeps_ongoing_crashes_and_uses_full_lifetime_baseline(
    db_with_migrations: DatabasePool,
) -> None:
    """Ongoing crash loops past window_end stay included and lifetime occurrence_count divides by full span."""
    from embry0.services.deploy_events import read_log_signature_observations

    now = datetime.now(UTC)
    deployed_at = now - timedelta(minutes=30)
    window_end = deployed_at + timedelta(minutes=15)
    # 30-day-old signature (720h) with 720 prior occurrences (~1.0/h baseline) now spiking to 30
    # and still actively crashing right now (past window_end + 2m).
    await db_with_migrations.execute(
        """
        INSERT INTO log_signatures (
            signature_id, repo, template, first_seen_at, last_seen_at,
            occurrence_count, ticks_seen, last_window_count, services
        )
        VALUES ($1, $2, $3, $4, $5, $6, 100, $7, $8::text[])
        """,
        "sig-ongoing",
        "acme/widgets",
        "ERROR timeout calling payment gateway",
        deployed_at - timedelta(days=30),
        now,
        750,
        30,
        ["payments"],
    )
    obs = await read_log_signature_observations(db_with_migrations, "acme/widgets", deployed_at, window_end)
    assert len(obs) == 1
    assert obs[0].signature_id == "sig-ongoing"
    assert obs[0].is_new is False
    assert obs[0].post_deploy_count == 30
    assert obs[0].baseline_hourly_rate == pytest.approx(1.0, rel=0.05)


@pytest.mark.asyncio
async def test_watcher_two_stage_drops_noise_without_stage2_and_clones_repo_on_escalation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#898 Part A: Stage 1 non-actionable decision records classified_no_issue with zero Stage 2 job;
    escalation runs Stage 2 with git-cloned repo at deployed SHA."""
    from embry0.services import watcher_classifier

    now = datetime.now(UTC)
    cluster = LogCluster(
        signature_id="sig-1",
        template="ERROR ConnectionResetError on /health",
        count=8,
        samples=["ERROR ConnectionResetError on /health"],
        services=["api"],
        first_seen=now - timedelta(minutes=5),
        last_seen=now,
    )
    delta = WindowDelta(
        changes=(
            SignatureChange(
                signature_id="sig-1",
                template="ERROR ConnectionResetError on /health",
                change=Change.NEW,
                count=8,
                previous_count=None,
                silent_seconds=None,
            ),
        ),
    )

    recorded_runs: list[dict[str, object]] = []
    created_jobs: list[dict[str, object]] = []

    class _FakeRuns:
        async def last_analysed_window_end(self, repo: str = "") -> datetime:
            return now - timedelta(minutes=10)

        async def unparseable_backoff(self, repo: str = "") -> None:
            return None

        async def open_proposal_tickets(self, days: int = 7, repo: str = "") -> list[dict[str, object]]:
            return []

        async def open_proposal_count(self, days: int = 7, repo: str = "") -> int:
            return 0

        async def recent_proposal_titles(self, days: int = 7, repo: str = "") -> list[str]:
            return []

        async def create(self, **kwargs: object) -> str:
            recorded_runs.append(kwargs)
            return "wr-1"

    class _FakeJobs:
        async def create(self, **kwargs: object) -> str:
            created_jobs.append(kwargs)
            return "job-stage2"

        async def get(self, job_id: str) -> dict[str, object]:
            return {
                "job_id": job_id,
                "status": "completed",
                "result_summary": "NO_ISSUE\nNo bug.",
                "total_cost_usd": 0.05,
            }

    class _FakeCalls:
        async def endpoint(self, feature: str, model: str, repo: str | None) -> object:
            return SimpleNamespace(model=model)

    full_sha = "deadbeef" * 5  # 40-char full SHA

    class _FakeDeployEvents:
        def __init__(self, sha: str = full_sha) -> None:
            self.sha = sha

        async def list_for_repo(self, repo: str, limit: int = 3) -> list[dict[str, object]]:
            return [{"sha": self.sha, "environment": "production", "services": ["api"]}]

        async def latest_for_repo(self, repo: str, environment: str | None = None) -> dict[str, object]:
            return {"sha": self.sha, "environment": "production"}

    cfg = Embry0Config(
        _env_file=None,
        database_url="postgresql://unused",
        watcher_repo="acme/widgets",
        watcher_loki_url="http://loki.test",
        watcher_logql='{app="api"}',
        watcher_min_log_lines=1,
        log_clustering_mode="on",
    )

    def _build_svc(deploy_sha: str = full_sha) -> WatcherService:
        svc = WatcherService(
            config=cfg,
            jobs_repo=_FakeJobs(),
            watcher_runs_repo=_FakeRuns(),
            integration_repo=SimpleNamespace(),
            executor=SimpleNamespace(submit_job=lambda *a, **k: None),
            filer=SimpleNamespace(list_open_titles=AsyncMock(return_value=[])),
            watcher_settings=AsyncMock(return_value=WATCHER.defaults()),
            background_calls=_FakeCalls(),
            stage1_model_reader=AsyncMock(return_value="custom/qwen3-32b"),
            deploy_events_repo=_FakeDeployEvents(deploy_sha),
        )
        svc._fetch_log_entries = AsyncMock(  # type: ignore[method-assign]
            return_value=[LogEntry(line="ERROR ConnectionResetError on /health", timestamp=now, service="api")]
        )
        svc._record_log_signatures = AsyncMock(return_value=([cluster], delta, True))  # type: ignore[method-assign]
        svc._unchanged_window = AsyncMock(return_value=None)  # type: ignore[method-assign]
        svc._remember_analysed = AsyncMock(return_value=None)  # type: ignore[method-assign]
        svc._assemble_briefing_sections = AsyncMock(  # type: ignore[method-assign]
            return_value=(
                {
                    "open_tickets": "",
                    "known_issues": "",
                    "known_benign": "",
                    "prior_findings": "",
                    "recent_changes": "",
                },
                [],
            )
        )
        svc._analysis_wait = AsyncMock(return_value=None)  # type: ignore[method-assign]
        svc._poll_job = AsyncMock(  # type: ignore[method-assign]
            return_value={
                "job_id": "job-stage2",
                "status": "completed",
                "result_summary": "NO_ISSUE\nVerified benign.",
                "total_cost_usd": 0.05,
            }
        )
        return svc

    # Case 1: Stage 1 says noise -> classified_no_issue, ZERO Stage 2 jobs created.
    monkeypatch.setattr(
        watcher_classifier,
        "classify_window_stage1",
        AsyncMock(
            return_value=Stage1Decision(
                escalate=False, reason="no_actionable_clusters", rationale="Client reset noise."
            )
        ),
    )
    svc1 = _build_svc()
    res1 = await svc1.run_once()
    assert res1["action"] == "classified_no_issue"
    assert created_jobs == []

    # Case 2: Stage 1 escalates -> Stage 2 clones repo at deployed SHA and includes Stage 1 anchor.
    monkeypatch.setattr(
        watcher_classifier,
        "classify_window_stage1",
        AsyncMock(
            return_value=Stage1Decision(
                escalate=True,
                reason="actionable_cluster",
                primary_signature_id="sig-1",
                rationale="Crash in handler.",
            )
        ),
    )
    svc2 = _build_svc(full_sha)
    await svc2.run_once()
    assert len(created_jobs) == 1
    assert created_jobs[0]["context"] == {"type": "git", "repo": "acme/widgets", "ref": full_sha}
    assert "sig-1" in str(created_jobs[0]["task"])

    # Case 3: Short 12-char SHA (e.g. Loki deploy marker) omits context["ref"] so git fetch never fails.
    svc3 = _build_svc("deadbeef1234")
    await svc3.run_once()
    assert len(created_jobs) == 2
    assert created_jobs[1]["context"] == {"type": "git", "repo": "acme/widgets"}
