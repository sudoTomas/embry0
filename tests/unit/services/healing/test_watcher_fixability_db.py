"""#957 end to end on real repositories: the label reaches the case, the ticket, the
notifications and the API, and the drafts auto-accept weighs carry it."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from embry0.api.schemas.cases import CaseDetailResponse
from embry0.services.watcher_auto_accept import AutoAcceptBar, auto_accept
from embry0.storage.repositories.healing_cases import HealingCasesRepository
from embry0.storage.repositories.proposals import ProposalsRepository
from tests.unit.services.healing.watcher_harness import build_watcher

REPO = "acme/backend"
ACTION = "Renew the expired registry credential"
BAR = AutoAcceptBar(after_hours=0, min_severity="low", min_occurrences=0, max_per_day=9)


def _finding(title: str, *lines: str) -> str:
    return "\n".join((f"TITLE: {title}", "SEVERITY: high", *lines, "BODY:", "## Evidence", f"{title} x40"))


async def _file(db: Any, deliverable: str, monkeypatch: pytest.MonkeyPatch) -> tuple[dict[str, Any], str, dict, str]:
    """The case, its ticket's text, the webhook's data and the Telegram text of one filed finding."""
    svc, linear, jobs = build_watcher(db, repo=REPO, deliverables=[deliverable])
    svc._webhook_notifier = notifier = MagicMock()
    svc._integrations.get_telegram_credentials = AsyncMock(return_value=("bot", "chat"))
    sent = AsyncMock(return_value=1)
    monkeypatch.setattr("embry0.notifications.telegram.send_message", sent)
    out = await svc.run_once()
    assert out["action"] == "proposed", out
    data = notifier.emit_soon.call_args.args[1]
    case = await HealingCasesRepository(db).get_detail(data["case_id"])
    assert case is not None
    return case, linear.created[0]["description"], data, sent.await_args.args[2]


async def _auto_accepted(db: Any) -> list[str]:
    drafts = await HealingCasesRepository(db).tracked_watcher_drafts(repo=REPO)
    assert len(drafts) == 1
    accept = AsyncMock(return_value="job-1")
    done = await auto_accept(
        candidates=drafts,
        bar=BAR,
        accepted_today=0,
        answered=lambda _: False,
        accept=accept,
        now=datetime.now(UTC) + timedelta(minutes=1),
    )
    return [d["case_id"] for d in done]


@pytest.mark.asyncio
async def test_a_finding_that_needs_access_goes_to_a_person(db_with_migrations, monkeypatch) -> None:
    db = db_with_migrations
    case, ticket, data, ping = await _file(
        db, _finding("Pulls are refused", "FIXABILITY: access", f"ACTION_NEEDED: {ACTION}"), monkeypatch
    )
    assert (case.get("fixability"), case.get("action_needed")) == ("access", ACTION)
    assert ticket.startswith("## Needs a person, not a code change") and f"**Action needed:** {ACTION}" in ticket
    assert "fixability: access" in ticket and "Never accepted without a person: needs access" in ticket
    assert (data.get("fixability"), data.get("action_needed")) == ("access", ACTION)
    assert f"Action needed: {ACTION}" in ping
    served = CaseDetailResponse.from_row(case)
    assert (served.fixability, served.action_needed) == ("access", ACTION)
    assert "not a code change" in str(served.auto_accept_blocked)
    assert await _auto_accepted(db) == [], "a finding no code change fixes started a job by itself"
    await db.execute("INSERT INTO watcher_stacks (repo, logql, enabled) VALUES ($1, '{a=\"b\"}', true)", REPO)
    (row,) = await ProposalsRepository(db).cases()
    assert (row["fixability"], row["action_needed"]) == ("access", ACTION)


@pytest.mark.asyncio
async def test_a_code_finding_is_accepted_as_before(db_with_migrations, monkeypatch) -> None:
    case, ticket, data, ping = await _file(db_with_migrations, _finding("Retry loop", "FIXABILITY: code"), monkeypatch)
    assert (case.get("fixability"), case.get("action_needed")) == ("code", None)
    assert ticket.startswith("## Evidence") and "Never accepted" not in ticket and "Action needed" not in ping
    assert data.get("fixability") == "code"
    assert CaseDetailResponse.from_row(case).auto_accept_blocked is None
    assert await _auto_accepted(db_with_migrations) == [case["id"]]


@pytest.mark.asyncio
async def test_an_unlabelled_finding_is_filed_and_waits(db_with_migrations, monkeypatch) -> None:
    case, ticket, data, ping = await _file(db_with_migrations, _finding("Retry loop"), monkeypatch)
    assert await _auto_accepted(db_with_migrations) == [], "an unlabelled finding started a job by itself"
    assert case["fixability"] is None and data.get("fixability") is None and "Action needed" not in ping
    assert "Never accepted without a person: not labelled" in ticket and ticket.startswith("## Evidence")


@pytest.mark.asyncio
async def test_a_deferred_finding_keeps_its_label(db_with_migrations) -> None:
    findings = [
        _finding("Alpha", "FIXABILITY: code"),
        _finding("Beta", "FIXABILITY: external", "ACTION_NEEDED: Top up the balance"),
    ]
    svc, _linear, _jobs = build_watcher(
        db_with_migrations, repo=REPO, deliverables=findings, max_open=1, distinct_windows=True
    )
    assert (await svc.run_once())["action"] == "proposed"
    assert (await svc.run_once())["action"] == "deferred"
    row = await db_with_migrations.fetchrow("SELECT * FROM healing_cases WHERE title = 'Beta'")
    assert (row["stage"], row["fixability"]) == ("detected", "external")
    assert row["action_needed"] == "Top up the balance"


@pytest.mark.asyncio
async def test_only_a_waiting_watcher_draft_says_why_it_waits(db_with_migrations, monkeypatch) -> None:
    case, *_ = await _file(db_with_migrations, _finding("Retry loop"), monkeypatch)
    said = CaseDetailResponse.from_row(case).model_dump().get("auto_accept_blocked")
    assert said == "not labelled as fixable by a code change"
    for over in ({"stage": "closed"}, {"stage": "detected"}, {"origin": "human"}):
        assert CaseDetailResponse.from_row({**case, **over}).auto_accept_blocked is None, over
