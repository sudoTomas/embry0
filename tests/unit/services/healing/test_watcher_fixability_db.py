"""#957 end to end on real repositories: the label reaches the case, the ticket, the
notifications and the API, and the drafts auto-accept weighs carry it."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
import structlog

from embry0.api.schemas.cases import CaseDetailResponse
from embry0.services.watcher_auto_accept import AutoAcceptBar, auto_accept
from embry0.storage.repositories.healing_cases import HealingCasesRepository
from embry0.storage.repositories.proposals import ProposalsRepository
from tests.unit.services.healing.watcher_harness import LINES, build_watcher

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
    assert ticket.startswith("## A person is likely needed") and f"**Action needed:** {ACTION}" in ticket
    assert "fixability: access" in ticket and "does not accept this draft without a person" in ticket
    assert "cannot fix" not in ticket, "triage reads the ticket after a person accepted it"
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
    assert ticket.startswith("## Evidence") and "without a person" not in ticket and "Action needed" not in ping
    assert data.get("fixability") == "code"
    assert CaseDetailResponse.from_row(case).auto_accept_blocked is None
    assert await _auto_accepted(db_with_migrations) == [case["id"]]


@pytest.mark.asyncio
async def test_an_unlabelled_finding_is_filed_and_waits(db_with_migrations, monkeypatch) -> None:
    case, ticket, data, ping = await _file(db_with_migrations, _finding("Retry loop"), monkeypatch)
    assert await _auto_accepted(db_with_migrations) == [], "an unlabelled finding started a job by itself"
    assert case["fixability"] is None and data.get("fixability") is None and "Action needed" not in ping
    assert "does not accept this draft without a person" in ticket and ticket.startswith("## Evidence")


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


@pytest.mark.asyncio
async def test_an_unlabelled_action_reaches_the_person(db_with_migrations, monkeypatch) -> None:
    case, ticket, data, ping = await _file(
        db_with_migrations, _finding("Pulls are refused", f"ACTION_NEEDED: {ACTION}"), monkeypatch
    )
    assert (case["fixability"], case["action_needed"], data["action_needed"]) == (None, ACTION, ACTION)
    assert f"**Action needed:** {ACTION}" in ticket, "the ticket leaves the action out"
    assert f"Action needed: {ACTION}" in ping, "the message leaves the action out"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("later", "label", "action"),
    [
        (("FIXABILITY: access", f"ACTION_NEEDED: {ACTION}"), "access", ACTION),
        ((), None, None),
        (("FIXABILITY: code",), "code", None),
    ],
)
async def test_a_later_analysis_of_the_same_line_takes_code_away(db_with_migrations, later, label, action) -> None:
    db = db_with_migrations
    svc, *_ = build_watcher(
        db,
        repo=REPO,
        deliverables=[
            _finding("Retry loop", "FIXABILITY: code", f"LOG_LINE: {LINES[0]}"),
            _finding("Pulls fail", *later, f"LOG_LINE: {LINES[1]}"),
        ],
    )
    assert (await svc.run_once())["action"] == "proposed"
    assert (await svc.run_once())["action"] == "skipped_duplicate"
    row = await db.fetchrow("SELECT * FROM healing_cases")
    assert (row["fixability"], row["action_needed"]) == (label, action)
    assert row["occurrence_count"] > 1, "the sighting still counts"
    event = await db.fetchrow("SELECT detail FROM healing_case_events WHERE event = 'recurrence'")
    assert event["detail"]["updates"].get("fixability", "unchanged") == (label if label != "code" else "unchanged")
    assert await _auto_accepted(db) == ([row["id"]] if label == "code" else [])


@pytest.mark.asyncio
async def test_a_later_analysis_matched_by_fingerprint_takes_code_away(db_with_migrations, monkeypatch) -> None:
    db = db_with_migrations
    svc, *_ = build_watcher(
        db,
        repo=REPO,
        deliverables=[
            _finding("Retry loop", "FIXABILITY: code"),
            _finding("Retry loop", "FIXABILITY: access", f"ACTION_NEEDED: {ACTION}"),
        ],
    )
    svc._signatures = None
    monkeypatch.setattr("embry0.services.watcher.anchor_signature", MagicMock(return_value=None))
    assert (await svc.run_once())["action"] == "proposed"
    assert (await svc.run_once())["action"] == "skipped_duplicate"
    row = await db.fetchrow("SELECT * FROM healing_cases")
    assert row["signature_id"] is None, "the fingerprint matched it"
    assert (row["fixability"], row["action_needed"]) == ("access", ACTION)


@pytest.mark.asyncio
async def test_a_deferred_finding_is_filed_with_the_label_it_has_now(db_with_migrations) -> None:
    db = db_with_migrations
    beta = _finding("Beta", "FIXABILITY: code")
    svc, linear, _ = build_watcher(
        db,
        repo=REPO,
        deliverables=[_finding("Alpha", "FIXABILITY: code"), beta, _finding("Beta", "FIXABILITY: external")],
        max_open=1,
        distinct_windows=True,
    )
    for expected in ("proposed", "deferred", "skipped_duplicate"):
        assert (await svc.run_once())["action"] == expected
    assert await svc._file_deferred_finding(7) is not None
    assert "fixability: external" in linear.created[-1]["description"], "the ticket carries the job's old label"


def _acceptor(db: Any, monkeypatch: pytest.MonkeyPatch, accept: Any) -> Any:
    from types import SimpleNamespace

    from embry0.api._watcher_helpers import _watcher_auto_acceptor
    from embry0.api.v1 import cases as cases_api

    monkeypatch.setattr(cases_api, "accept_case_as", accept)
    monkeypatch.setattr("embry0.audit.helpers.emit_audit", AsyncMock())
    state = SimpleNamespace(
        db=db, config=SimpleNamespace(audit_log_path=None), healing_cases_repo=HealingCasesRepository(db)
    )
    return _watcher_auto_acceptor(SimpleNamespace(state=state))


@pytest.mark.asyncio
async def test_auto_accept_reads_the_label_again_before_it_accepts(db_with_migrations, monkeypatch) -> None:
    db = db_with_migrations
    svc, *_ = build_watcher(db, repo=REPO, deliverables=[_finding("Retry loop", "FIXABILITY: code")])
    await svc.run_once()
    accept = AsyncMock(return_value={"job_id": "job-1"})
    run = _acceptor(db, monkeypatch, accept)
    read = HealingCasesRepository.tracked_watcher_drafts

    async def read_then_downgraded(self: Any, **kw: Any) -> Any:
        drafts = await read(self, **kw)
        case_id = drafts[0]["id"]
        assert drafts[0]["fixability"] == "code"
        await svc._recorder.finding_recurred(
            repo=REPO, watcher_run_id="wr-later", case_id=case_id, judged=("access", ACTION)
        )
        return drafts

    monkeypatch.setattr(HealingCasesRepository, "tracked_watcher_drafts", read_then_downgraded)
    with structlog.testing.capture_logs() as logs:
        assert await run(REPO, BAR) == []
    held = [entry["reason"] for entry in logs if entry["event"] == "watcher_auto_accept_held"]
    assert held and "not a code change" in held[0], f"no reason logged: {logs}"
    assert accept.await_count == 0, "accepted on the label the tick read, which was gone"


@pytest.mark.asyncio
async def test_a_label_is_not_taken_away_in_the_middle_of_an_acceptance(db_with_migrations, monkeypatch) -> None:
    import asyncio

    db = db_with_migrations
    svc, *_ = build_watcher(db, repo=REPO, deliverables=[_finding("Retry loop", "FIXABILITY: code")])
    await svc.run_once()
    seen: list[str | None] = []
    later: list[asyncio.Task[Any]] = []

    async def accept(case_id: str, *_: Any, **__: Any) -> dict[str, str]:
        later.append(
            asyncio.create_task(
                svc._recorder.finding_recurred(
                    repo=REPO, watcher_run_id="wr-later", case_id=case_id, judged=("access", ACTION)
                )
            )
        )
        await asyncio.sleep(0.3)
        seen.append(await db.fetchval("SELECT fixability FROM healing_cases WHERE id = $1", case_id))
        return {"job_id": "job-1"}

    assert len(await _acceptor(db, monkeypatch, accept)(REPO, BAR)) == 1
    assert seen == ["code"], "the job was started on a label already taken away"
    assert await asyncio.wait_for(later[0], 5) is not None
    assert await db.fetchval("SELECT fixability FROM healing_cases") == "access", "and it is taken away after"
