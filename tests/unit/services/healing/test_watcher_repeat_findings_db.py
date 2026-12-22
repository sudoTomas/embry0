"""One recurring fault is one finding, however its line and its write-up vary.

A warning that came back every week or so was filed as a new draft each time,
while the earlier drafts still waited for an answer. Three things let it:

* its line carried the request's correlation id
  (``[checkout-lq3k9z2a-x81fp0ce]``), which no signature rule masked, so each
  occurrence was a new signature and the signature dedupe (#290) never matched;
* an open case keeps the signature id its line had when it was opened, so a
  rule added since leaves every reader that finds the case by that id without
  it: the dedupe, the skip check, and confirm-healed, which reads the old id
  gone quiet as healed. The watcher now re-keys such a case to its line's id;
* the briefing's list of what is already reported was the titles of the
  proposal window, so an open draft older than that was not on it, and the
  analysis read the fault as unknown.

The model's FINGERPRINT line could not have caught it either: it is worded
anew each time, and a finding with a signature is not deduped by it.

Real repositories, a scripted analysis and a fake tracker (``watcher_harness``).
"""

from __future__ import annotations

import inspect
import re
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import asyncpg
import pytest

from embry0.services import log_signatures
from embry0.services.healing.confirm_sweep import ConfirmHealedSweep
from embry0.services.healing.history import rebuild_case_row
from embry0.services.healing.lifecycle import ResolutionPath
from embry0.services.healing.service import HealingCaseService, TrackerRef
from embry0.services.log_signatures import LogCluster, normalize_line, signature_id
from embry0.storage.database import DatabasePool
from embry0.storage.repositories.healing_cases import HealingCasesRepository
from embry0.storage.repositories.log_signatures import LogSignaturesRepository
from tests.unit.services.healing.watcher_harness import _as_entries, build_watcher

pytestmark = pytest.mark.requires_postgres

REPO = "owner/repo"

#: A recurring warning that carries the request's correlation id. Invented values throughout.
_WARNING = (
    "WARN 1 --- [cart-api] [io-8080-exec-{n}] [checkout-{id}] c.e.c.InventoryClient : "
    "stock lookup failed for sku=AB-{n}: upstream answered 404"
)
_FIRST_IDS = ["lq3k9z2a-x81fp0ce", "lq3kb7d1-m2n8b4vv", "lq3kc0p9-r5t6y7u8"]
_LATER_IDS = ["lr9x2m4k-q1w2e3r4", "lr9x5p7z-a8s9d0f1", "lr9x8c3v-z6x7c8v9"]

#: Two long requests that open the same way for 189 characters and differ after ``request=``: two faults.
_SHARED_OPENING = (
    "ERROR c.e.gateway.UpstreamClient : request to upstream failed after all retries were exhausted; "
    "circuit breaker is now open and callers receive a fallback response until it closes, request="
)
_GET = (
    "GET:https://inventory.example/api/v2/warehouses/stock-levels/by-sku?include=reserved,inbound,outbound,"
    "damaged&region=us-east&format=json&page_size=500"
)
_POST = (
    "POST:https://payments.example/api/v1/charges/capture-and-settle?include=fees,refunds&currency=usd&"
    "idempotent=true&async=false&retries=3"
)


def _window(ids: list[str], *, days_later: int = 0, base: datetime | None = None) -> AsyncMock:
    start = base or datetime(2026, 10, 1, 12, 0, tzinfo=UTC) + timedelta(days=days_later)
    return AsyncMock(return_value=_as_entries([_WARNING.format(n=i, id=cid) for i, cid in enumerate(ids)], base=start))


def _proposal(title: str, fingerprint: str, quote: str) -> str:
    """A proposal as the analysis words it: a title and a fingerprint of its own each time."""
    return (
        f"TITLE: {title}\nSEVERITY: medium\nFINGERPRINT: {fingerprint}\nRATIONALE: recurring warning\n"
        f"BODY:\n## Evidence\n```\n{quote}\n```\n## Impact\nCarts show stale stock."
    )


def _template_before_the_correlation_rule(line: str) -> str:
    """The template ``line`` had before correlation ids were masked, which is what a case opened then stores.

    On a tree without that rule this is the line's template as it stands.
    """
    rule = getattr(log_signatures, "_mask_correlation_ids", None)
    original = log_signatures._RULES
    log_signatures._RULES = tuple(each for each in original if each is not rule)
    try:
        return normalize_line(line)
    finally:
        log_signatures._RULES = original


def _service(db: DatabasePool) -> HealingCaseService:
    return HealingCaseService(HealingCasesRepository(db))


async def _open_draft(
    db: DatabasePool, *, title: str, key: str, days_ago: int, repo: str = REPO, signature: str | None = None
) -> str:
    """A watcher draft filed ``days_ago`` and still waiting for an answer."""
    case = await _service(db).open_case(
        repo=repo,
        origin="watcher",
        title=title,
        signature=signature,
        signature_id=signature_id(signature) if signature else None,
        signature_source="evidence" if signature else None,
        tracker=TrackerRef("linear", key, f"https://linear.test/{key}"),
        at=datetime.now(UTC) - timedelta(days=days_ago),
    )
    return str(case["id"])


def _capture_tasks(jobs: Any) -> list[str]:
    tasks: list[str] = []
    create = jobs.create

    async def capturing(**kwargs: Any) -> str:
        tasks.append(str(kwargs["task"]))
        return str(await create(**kwargs))

    jobs.create = capturing
    return tasks


async def test_a_warning_with_a_new_correlation_id_each_time_is_one_finding(db_with_migrations: DatabasePool) -> None:
    """The same warning, eight days apart, for other requests and in other words: one case, one draft."""
    svc, linear, _ = build_watcher(
        db_with_migrations,
        repo=REPO,
        max_open=4,
        deliverables=[
            _proposal(
                "Stock lookups fail for retired items",
                "inventory stock lookup 404",
                _WARNING.format(n=0, id=_FIRST_IDS[0]),
            ),
            _proposal(
                "Inventory client logs a 404 for every retired SKU",
                "cart sku not found warning",
                _WARNING.format(n=1, id=_LATER_IDS[1]),
            ),
        ],
    )
    svc._fetch_log_entries = _window(_FIRST_IDS)  # type: ignore[method-assign]
    assert (await svc.run_once())["action"] == "proposed"

    svc._fetch_log_entries = _window(_LATER_IDS, days_later=8)  # type: ignore[method-assign]
    second = await svc.run_once()
    assert second["action"] == "skipped_duplicate", (
        f"the warning came back for other requests and was filed as a new finding: {second}"
    )
    cases = await db_with_migrations.fetch("SELECT id, occurrence_count FROM healing_cases")
    assert len(cases) == 1, f"one warning opened {len(cases)} cases"
    assert cases[0]["occurrence_count"] > 1, "the warning's return was not counted on its case"
    assert len(linear.created) == 1, f"one warning was filed {len(linear.created)} times"


async def test_a_case_opened_before_a_rule_changed_its_line_s_id_follows_the_line(
    db_with_migrations: DatabasePool,
) -> None:
    """A draft filed while the correlation id still made the signature: the tick that sees the line again moves the
    case to the line's id, in its history, and the proposal is a recurrence on it, not a second draft."""
    stored = _template_before_the_correlation_rule(_WARNING.format(n=0, id="lp1a2b3c-d4e5f6g7"))
    case_id = await _open_draft(
        db_with_migrations, title="Stock lookups fail for retired items", key="ENG-41", days_ago=9, signature=stored
    )
    svc, linear, _ = build_watcher(
        db_with_migrations,
        repo=REPO,
        first_ticket=50,
        deliverables=[
            _proposal(
                "Inventory client warns on every retired SKU",
                "retired sku lookup warning",
                _WARNING.format(n=1, id=_LATER_IDS[1]),
            )
        ],
    )
    linear.states["ENG-41"] = "backlog"  # the draft still waits in the tracker
    svc._fetch_log_entries = _window(_LATER_IDS)  # type: ignore[method-assign]

    out = await svc.run_once()
    assert out["action"] == "skipped_duplicate", (
        f"the line its open case holds under an earlier signature id was filed again: {out}"
    )
    assert linear.created == [], "a second draft was filed while the first still waited"
    today = normalize_line(_WARNING.format(n=1, id=_LATER_IDS[1]))
    case = await _service(db_with_migrations).get(case_id)
    assert case is not None
    assert (case["signature_id"], case["signature"]) == (signature_id(today), today), (
        f"the case was not moved to its line's id: it holds {case['signature_id']}, the line is {signature_id(today)}"
    )
    assert case["occurrence_count"] > 1, "the recurrence was not counted on the case that holds the line"
    [rekeyed] = [e for e in case["events"] if e["event"] == "signature_rekeyed"]
    assert rekeyed["detail"]["from_signature_id"] == signature_id(stored), rekeyed["detail"]
    assert rebuild_case_row(case["events"])["signature_id"] == signature_id(today), (
        "the case row disagrees with its own history"
    )
    assert len(await db_with_migrations.fetch("SELECT id FROM healing_cases")) == 1


async def test_a_window_its_open_case_held_under_an_earlier_id_is_not_paid_for_again(
    db_with_migrations: DatabasePool,
) -> None:
    """With skip_unchanged on, the window's only notable signature is the re-keyed case's line: held, not analysed."""
    stored = _template_before_the_correlation_rule(_WARNING.format(n=0, id="lp1a2b3c-d4e5f6g7"))
    await _open_draft(
        db_with_migrations, title="Stock lookups fail for retired items", key="ENG-41", days_ago=9, signature=stored
    )
    svc, linear, jobs = build_watcher(
        db_with_migrations, repo=REPO, deliverables=[], section_overrides={"skip_unchanged_mode": "on"}
    )
    linear.states["ENG-41"] = "backlog"
    tasks = _capture_tasks(jobs)
    svc._fetch_log_entries = _window(_LATER_IDS)  # type: ignore[method-assign]

    out = await svc.run_once()
    assert out["action"] == "no_change", f"a line its open case holds was paid for again: {out}"
    assert tasks == [], "an analysis ran for a window the ledger already holds"


_SETTLEMENT = (
    "payment provider rejected the settlement request because the merchant account configuration is incomplete "
    "for this region and the request cannot be completed until the onboarding steps are finished by the account "
    "owner in the merchant dashboard"
)


def _settlement(cid: str) -> str:
    line = f"WARN [checkout-{cid}] c.e.p.SettlementClient : {_SETTLEMENT}"
    while len(normalize_line(line)) < 296:
        line += " again"
    return line


async def test_a_case_is_not_moved_to_a_line_that_goes_on_past_its_own(db_with_migrations: DatabasePool) -> None:
    """A draft for line A, stored whole before the rule. Only line B fires: A and then a long exception name,
    cut at 320. B is another finding: it is filed, and A's case stays on A."""
    stored = _template_before_the_correlation_rule(_settlement("lq3k9z2a-x81fp0ce"))
    case_id = await _open_draft(
        db_with_migrations,
        title="Settlement rejected for incomplete onboarding",
        key="ENG-41",
        days_ago=9,
        signature=stored,
    )
    longer = [
        _settlement(cid) + " SettlementGatewayTimeoutExceptionRaisedByWorker while retrying the capture"
        for cid in _LATER_IDS
    ]
    assert normalize_line(longer[0]).endswith("…") and not stored.endswith("…"), "the fixture: whole, then cut"
    svc, linear, _ = build_watcher(
        db_with_migrations,
        repo=REPO,
        first_ticket=50,
        max_open=4,
        deliverables=[_proposal("Settlement worker times out at the gateway", "gateway timeout", longer[0])],
    )
    linear.states["ENG-41"] = "backlog"
    svc._fetch_log_entries = AsyncMock(return_value=_as_entries(longer))  # type: ignore[method-assign]

    out = await svc.run_once()
    row = await db_with_migrations.fetchrow("SELECT signature_id FROM healing_cases WHERE id = $1", case_id)
    assert row["signature_id"] == signature_id(stored), "the case for line A was moved to line B's signature"
    assert out["action"] == "proposed", f"line B, another finding, was not filed: {out}"


def _json_pair() -> tuple[str, str]:
    """Two JSON lines that open the same way past where a template stored before the rule was cut."""
    opening = (
        '{"level":"warn","rid":"checkout-lq3k9z2a-x81fp0ce","parent":"orders-lq3k9z2b-a81fp0cf",'
        '"span":"pay-lq3k9z2c-b81fp0cg","logger":"c.e.payments.SettlementClient","msg":"payment provider rejected '
        "the settlement request because the merchant account configuration is"
    )
    while len(_template_before_the_correlation_rule(opening + " z")) <= 320:
        opening += " x"
    return (
        opening + ' incomplete for region eu-west","code":"MERCHANT_INCOMPLETE","retry":"scheduled"}',
        opening + ' suspended for review","code":"ACCOUNT_SUSPENDED","retry":"never"}',
    )


async def test_a_case_whose_cut_template_opens_two_lines_of_a_window_stays_where_it_is(
    db_with_migrations: DatabasePool,
) -> None:
    """The stored template was cut before the two lines part ways; under today's rules both are longer than its
    head. It says which of them it is no more than the other: the case is not moved, once or twice."""
    first, second = _json_pair()
    stored = _template_before_the_correlation_rule(first)
    assert stored == _template_before_the_correlation_rule(second) and stored.endswith("…"), "the fixture"
    case_id = await _open_draft(
        db_with_migrations, title="Settlement rejected", key="ENG-41", days_ago=9, signature=stored
    )
    svc, linear, _ = build_watcher(db_with_migrations, repo=REPO, deliverables=["NO_ISSUE\nRATIONALE: known"])
    linear.states["ENG-41"] = "backlog"
    svc._fetch_log_entries = AsyncMock(return_value=_as_entries([first, second, first, second]))  # type: ignore[method-assign]

    await svc.run_once()
    case = await _service(db_with_migrations).get(case_id)
    assert case is not None
    moves = [e for e in case["events"] if e["event"] == "signature_rekeyed"]
    assert moves == [] and case["signature_id"] == signature_id(stored), (
        f"a case whose template opens two lines was moved: {[m['detail'] for m in moves]}"
    )


async def test_a_case_on_today_s_cut_template_is_not_pulled_to_a_line_that_opens_the_same_way(
    db_with_migrations: DatabasePool,
) -> None:
    """Today's template of a long line, cut inside a token whose head reads otherwise (``deadbeef`` of
    ``deadbeefcafez``). It is not a template an earlier rule made: another line that opens the same way is not
    its line."""
    opening = "WARN payment provider responded slowly while settling batch " + "abcdefgh " * 28
    lengths = [
        k for k in range(200, 320) if normalize_line(opening[:k] + " id deadbeefcafez and more").endswith("deadbeef…")
    ]
    assert lengths, "the fixture: no prefix puts the cut inside the token"
    prefix = opening[: lengths[0]]
    today = normalize_line(prefix + " id deadbeefcafez and more")
    assert today.endswith("deadbeef…"), f"the fixture: the cut must fall inside the token, got ...{today[-20:]!r}"
    case_id = await _open_draft(
        db_with_migrations, title="Batch settles slowly", key="ENG-41", days_ago=2, signature=today
    )
    sibling = prefix + " id cafebabe timed out instead"
    svc, linear, _ = build_watcher(db_with_migrations, repo=REPO, deliverables=["NO_ISSUE\nRATIONALE: known"])
    linear.states["ENG-41"] = "backlog"
    svc._fetch_log_entries = AsyncMock(return_value=_as_entries([sibling] * 3))  # type: ignore[method-assign]

    await svc.run_once()
    row = await db_with_migrations.fetchrow("SELECT signature_id FROM healing_cases WHERE id = $1", case_id)
    assert row["signature_id"] == signature_id(today), "a case on today's own template was moved to another line"


async def test_the_recorder_says_whether_the_case_moved(db_with_migrations: DatabasePool) -> None:
    from embry0.services.healing.recorder import CaseRecorder

    case_id = await _open_draft(db_with_migrations, title="Batch settles slowly", key="ENG-41", days_ago=2)
    recorder = CaseRecorder(_service(db_with_migrations))
    assert await recorder.signature_rekeyed(case_id, signature_id="a" * 16, signature="t") is True
    assert await recorder.signature_rekeyed(case_id, signature_id="a" * 16, signature="t") is False, (
        "a second call that moved nothing reported a move"
    )


async def test_a_rare_line_re_keyed_on_a_burst_is_not_confirmed_healed(db_with_migrations: DatabasePool) -> None:
    """Ten times in ten weeks under the old id; the move comes on a burst of three lines a second apart. The new
    id alone reads thousands an hour, and six hours after the fix would read as healed. With the old id's history
    the line is as rare as it was: too rare to judge yet."""
    service = _service(db_with_migrations)
    stored = _template_before_the_correlation_rule(_WARNING.format(n=0, id="lp1a2b3c-d4e5f6g7"))
    old_id = signature_id(stored)
    now = datetime.now(UTC)
    case_id = await _open_draft(
        db_with_migrations, title="Stock lookups fail for retired items", key="ENG-41", days_ago=60, signature=stored
    )
    signatures = LogSignaturesRepository(db_with_migrations)
    await signatures.record_window(
        [
            LogCluster(
                signature_id=old_id,
                template=stored,
                count=10,
                first_seen=now - timedelta(days=72),
                last_seen=now - timedelta(days=2),
            )
        ],
        repo=REPO,
        observed_at=now - timedelta(days=2),
    )
    svc, linear, _ = build_watcher(db_with_migrations, repo=REPO, deliverables=["NO_ISSUE\nRATIONALE: known"])
    linear.states["ENG-41"] = "backlog"
    svc._fetch_log_entries = _window(_LATER_IDS, base=now - timedelta(hours=30))  # type: ignore[method-assign]
    await svc.run_once()
    await service.record_merge(
        case_id, merge_sha="m-1", resolution_path=ResolutionPath.EMBRY0, at=now - timedelta(hours=7)
    )
    await service.record_deploy(case_id, sha="d1", marker_at=now - timedelta(hours=6))

    def sweep(at: datetime | None = None) -> ConfirmHealedSweep:
        return ConfirmHealedSweep(
            cases_repo=HealingCasesRepository(db_with_migrations),
            cases_service=service,
            signatures_repo=signatures,
            config=SimpleNamespace(watcher_repo=REPO),
            commenter=AsyncMock(),
            clock=(lambda: at) if at is not None else None,
        )

    tally = await sweep().run_once()
    case = await service.get(case_id)
    assert case is not None
    assert tally["healed"] == 0, f"a line that fires every week was confirmed healed six hours after the fix: {tally}"
    assert case["healed_verdict"] == "pending", (
        f"too rare to judge, it should watch for a week: {case['healed_verdict']!r}"
    )
    await sweep(now + timedelta(days=7)).run_once()
    case = await service.get(case_id)
    assert case is not None
    assert case["healed_verdict"] == "inconclusive", f"expected too rare to judge, got {case['healed_verdict']!r}"
    assert case["verdict_evidence"]["earlier_signature_ids"] == [old_id], case["verdict_evidence"]


async def test_only_the_watcher_s_own_cases_follow_a_line(db_with_migrations: DatabasePool) -> None:
    """Another origin's ``signature`` is not a watcher template (an alert's is its rule's expression), so it is
    never read as one, whatever it happens to say."""
    stored = _template_before_the_correlation_rule(_WARNING.format(n=0, id="lp1a2b3c-d4e5f6g7"))
    alert = await _service(db_with_migrations).open_case(
        repo=REPO, origin="alert", title="Inventory lookups failing", signature=stored
    )
    svc, _, _ = build_watcher(db_with_migrations, repo=REPO, deliverables=["NO_ISSUE\nRATIONALE: known"])
    svc._fetch_log_entries = _window(_LATER_IDS)  # type: ignore[method-assign]

    await svc.run_once()
    row = await db_with_migrations.fetchrow(
        "SELECT signature_id, signature FROM healing_cases WHERE id = $1", alert["id"]
    )
    assert (row["signature_id"], row["signature"]) == (None, stored), f"an alert's case was moved to a log line: {row}"


async def test_confirm_healed_reads_the_line_s_live_id_once_its_case_follows_it(
    db_with_migrations: DatabasePool,
) -> None:
    """A fix deployed six hours ago; the line still fires, under the id today's rules give it. The case's old id
    went quiet at the rule change, not at the fix, and must not be read as healed."""
    service = _service(db_with_migrations)
    stored = _template_before_the_correlation_rule(_WARNING.format(n=0, id="lp1a2b3c-d4e5f6g7"))
    old_id = signature_id(stored)
    now = datetime.now(UTC)
    case_id = await _open_draft(
        db_with_migrations, title="Stock lookups fail for retired items", key="ENG-41", days_ago=3, signature=stored
    )
    await service.record_merge(
        case_id, merge_sha="m-1", resolution_path=ResolutionPath.EMBRY0, at=now - timedelta(hours=7)
    )
    await service.record_deploy(case_id, sha="d1", marker_at=now - timedelta(hours=6))
    signatures = LogSignaturesRepository(db_with_migrations)
    # The old id: once an hour for two days, last seen before the deploy, then nothing under it.
    await signatures.record_window(
        [
            LogCluster(
                signature_id=old_id,
                template=stored,
                count=48,
                first_seen=now - timedelta(hours=56),
                last_seen=now - timedelta(hours=8),
            )
        ],
        repo=REPO,
        observed_at=now - timedelta(hours=9),
    )
    svc, linear, _ = build_watcher(db_with_migrations, repo=REPO, deliverables=["NO_ISSUE\nRATIONALE: known"])
    linear.states["ENG-41"] = "backlog"
    svc._fetch_log_entries = _window(_LATER_IDS, base=now - timedelta(hours=1))  # type: ignore[method-assign]
    await svc.run_once()

    comments: list[tuple[str, str]] = []

    async def _comment(key: str, body: str) -> None:
        comments.append((key, body))

    tally = await ConfirmHealedSweep(
        cases_repo=HealingCasesRepository(db_with_migrations),
        cases_service=service,
        signatures_repo=signatures,
        config=SimpleNamespace(watcher_repo=REPO),
        commenter=_comment,
    ).run_once()
    assert tally["healed"] == 0, f"a fault still firing under its new id was confirmed healed: {tally}, {comments}"
    assert tally.get("not_healed") == 1, f"the line firing since the deploy was not read as not healed: {tally}"


async def test_a_regression_of_a_case_closed_under_an_earlier_id_links_back_to_it(
    db_with_migrations: DatabasePool,
) -> None:
    """A closed case is frozen with the id its line had; a regression of that line is still linked to it."""
    stored = _template_before_the_correlation_rule(_WARNING.format(n=0, id="lp1a2b3c-d4e5f6g7"))
    closed_id = await _open_draft(
        db_with_migrations, title="Stock lookups fail for retired items", key="ENG-41", days_ago=20, signature=stored
    )
    await db_with_migrations.execute(
        "UPDATE healing_cases SET stage = 'closed', closed_at = NOW() - interval '5 days' WHERE id = $1", closed_id
    )
    svc, _, _ = build_watcher(
        db_with_migrations,
        repo=REPO,
        first_ticket=50,
        deliverables=[
            _proposal(
                "Stock lookups for retired items are back",
                "retired sku lookup regression",
                _WARNING.format(n=1, id=_LATER_IDS[1]),
            )
        ],
    )
    svc._fetch_log_entries = _window(_LATER_IDS)  # type: ignore[method-assign]

    assert (await svc.run_once())["action"] == "proposed", "a closed case must not suppress a regression"
    row = await db_with_migrations.fetchrow("SELECT parent_case_id FROM healing_cases WHERE id <> $1", closed_id)
    assert row is not None and row["parent_case_id"] == closed_id, (
        f"the regression was filed with no link back to the case that closed: {row}"
    )
    closed = await db_with_migrations.fetchrow("SELECT signature_id FROM healing_cases WHERE id = $1", closed_id)
    assert closed["signature_id"] == signature_id(stored), "a closed case's row was changed"


async def test_a_long_line_that_opens_like_an_open_case_s_is_its_own_finding(
    db_with_migrations: DatabasePool,
) -> None:
    """An open case whose template the rules today leave as it is holds only its own line: another long line that
    shares its first 189 characters is a fault of its own, filed, and the case is not touched."""
    held = normalize_line(_SHARED_OPENING + _GET)
    case_id = await _open_draft(
        db_with_migrations, title="Inventory requests fail upstream", key="ENG-41", days_ago=2, signature=held
    )
    other = _SHARED_OPENING + _POST
    svc, linear, _ = build_watcher(
        db_with_migrations,
        repo=REPO,
        first_ticket=50,
        max_open=4,
        deliverables=[_proposal("Payment captures fail upstream", "payments capture upstream", other)],
    )
    linear.states["ENG-41"] = "backlog"
    svc._fetch_log_entries = AsyncMock(return_value=_as_entries([other] * 3))  # type: ignore[method-assign]

    out = await svc.run_once()
    assert out["action"] == "proposed", f"a different request's failure was held by another case: {out}"
    row = await db_with_migrations.fetchrow("SELECT signature_id FROM healing_cases WHERE id = $1", case_id)
    assert row["signature_id"] == signature_id(held), "the open case was moved to a line that is not its own"


async def test_an_open_draft_older_than_the_proposal_window_reaches_the_analysis(
    db_with_migrations: DatabasePool,
) -> None:
    """The proposal window is 7 days; a draft filed 30 days ago and never answered is still reported."""
    await _open_draft(db_with_migrations, title="Stock lookups fail for retired items", key="ENG-41", days_ago=30)
    await _open_draft(
        db_with_migrations, title="A finding of another stack", key="ENG-42", days_ago=30, repo="other/repo"
    )
    svc, linear, jobs = build_watcher(
        db_with_migrations, repo=REPO, deliverables=["NO_ISSUE\nRATIONALE: already reported"]
    )
    linear.states.update({"ENG-41": "backlog", "ENG-42": "backlog"})
    tasks = _capture_tasks(jobs)

    await svc.run_once()
    assert tasks, "no analysis ran, so there is no briefing to read"
    reported = tasks[0][tasks[0].index("Already-reported issues") : tasks[0].index("Open tickets in the tracker")]
    assert "Stock lookups fail for retired items (ENG-41" in reported, (
        f"an open draft 30 days old was missing from what the analysis was told is reported:\n{reported}"
    )
    assert "A finding of another stack" not in reported, f"another stack's finding was listed:\n{reported}"


async def test_open_cases_of_is_every_open_case_of_the_repository_whatever_its_age(
    db_with_migrations: DatabasePool,
) -> None:
    cases = HealingCasesRepository(db_with_migrations)
    read = getattr(cases, "open_cases_of", None)
    assert read is not None, "the ledger cannot list a repository's open cases"
    service = HealingCaseService(cases)
    now = datetime.now(UTC)
    old = (await service.open_case(repo=REPO, origin="watcher", title="old", at=now - timedelta(days=60)))["id"]
    recent = (await service.open_case(repo=REPO, origin="human", title="recent", at=now - timedelta(days=1)))["id"]
    closed = (await service.open_case(repo=REPO, origin="watcher", title="closed"))["id"]
    await db_with_migrations.execute(
        "UPDATE healing_cases SET stage = 'closed', closed_at = NOW() WHERE id = $1", closed
    )
    await service.open_case(repo="other/repo", origin="watcher", title="elsewhere")

    rows = await read(repo=REPO)
    assert [row["id"] for row in rows] == [recent, old], (
        f"expected the repository's open cases, the most recently seen first, of any age: {rows}"
    )
    assert {"title", "origin", "stage", "tracker_key", "signature_id", "signature", "detected_at"} <= set(rows[1])


# ---- round 3: no healed verdict while the case's lines fire, no flips -----------


async def _sweep(db: DatabasePool, *, at: datetime | None = None, masks: Any = None) -> dict[str, int]:
    """One sweep, at ``at`` (the wall clock by default), reading the stack's masks with ``masks`` when given."""
    extra: dict[str, Any] = {}
    if masks is not None:
        assert "signature_masks" in inspect.signature(ConfirmHealedSweep).parameters, (
            "the sweep cannot be given a stack's own masks: it matches a case's template against the watcher's "
            "lines with rules other than the ones that made them"
        )
        extra["signature_masks"] = masks
    return await ConfirmHealedSweep(
        cases_repo=HealingCasesRepository(db),
        cases_service=_service(db),
        signatures_repo=LogSignaturesRepository(db),
        config=SimpleNamespace(watcher_repo=REPO),
        commenter=AsyncMock(),
        clock=(lambda: at) if at is not None else None,
        **extra,
    ).run_once()


async def _deployed(db: DatabasePool, case_id: str, now: datetime) -> None:
    service = _service(db)
    await service.record_merge(
        case_id, merge_sha="m-1", resolution_path=ResolutionPath.EMBRY0, at=now - timedelta(hours=7)
    )
    await service.record_deploy(case_id, sha="d1", marker_at=now - timedelta(hours=6))


async def _old_history(
    db: DatabasePool, stored: str, now: datetime, *, count: int, first_hours: int, last_hours: int, ticks: int = 1
) -> None:
    """``count`` sightings between ``first_hours`` and ``last_hours`` ago, written as ``ticks`` windows evenly spread
    over that time, as the watcher's ticks would record them (#838 counts the ticks, not the lines)."""
    first, last = now - timedelta(hours=first_hours), now - timedelta(hours=last_hours)
    for tick in range(ticks):
        start = first + (last - first) * tick / max(ticks - 1, 1) if ticks > 1 else first
        end = start if ticks > 1 else last
        share = count // ticks + (1 if tick < count % ticks else 0)
        if not share:
            continue
        await LogSignaturesRepository(db).record_window(
            [
                LogCluster(
                    signature_id=signature_id(stored), template=stored, count=share, first_seen=start, last_seen=end
                )
            ],
            repo=REPO,
            observed_at=end,
        )


async def test_a_case_ambiguous_once_is_not_moved_by_a_window_that_shows_one_of_its_lines(
    db_with_migrations: DatabasePool,
) -> None:
    """The first window shows both lines the case's template fits; the second, one of them. The watcher remembers
    the other: one window does not settle what two lines left open."""
    first, second = _json_pair()
    stored = _template_before_the_correlation_rule(first)
    case_id = await _open_draft(
        db_with_migrations, title="Settlement rejected", key="ENG-41", days_ago=9, signature=stored
    )
    now = datetime.now(UTC)
    svc, linear, _ = build_watcher(
        db_with_migrations, repo=REPO, deliverables=["NO_ISSUE\nRATIONALE: known", "NO_ISSUE\nRATIONALE: known"]
    )
    linear.states["ENG-41"] = "backlog"
    svc._fetch_log_entries = AsyncMock(return_value=_as_entries([first, second] * 2, base=now - timedelta(hours=3)))  # type: ignore[method-assign]
    await svc.run_once()
    svc._fetch_log_entries = AsyncMock(return_value=_as_entries([first] * 3, base=now - timedelta(hours=1)))  # type: ignore[method-assign]
    await svc.run_once()

    case = await _service(db_with_migrations).get(case_id)
    assert case is not None
    moves = [e["detail"].get("updates") for e in case["events"] if e["event"] == "signature_rekeyed"]
    assert moves == [], f"a window that showed one of two lines moved the case: {moves}"


async def test_an_ambiguous_case_whose_lines_fire_after_the_deploy_is_not_healed(
    db_with_migrations: DatabasePool,
) -> None:
    """The case stays on an id nothing gives any more; its lines fire under theirs, before and after the fix."""
    first, second = _json_pair()
    stored = _template_before_the_correlation_rule(first)
    now = datetime.now(UTC)
    case_id = await _open_draft(
        db_with_migrations, title="Settlement rejected", key="ENG-41", days_ago=3, signature=stored
    )
    await _old_history(db_with_migrations, stored, now, count=48, first_hours=56, last_hours=10)
    await _deployed(db_with_migrations, case_id, now)
    svc, linear, _ = build_watcher(
        db_with_migrations, repo=REPO, deliverables=["NO_ISSUE\nRATIONALE: known", "NO_ISSUE\nRATIONALE: known"]
    )
    linear.states["ENG-41"] = "backlog"
    for hours in (9, 1):
        svc._fetch_log_entries = AsyncMock(  # type: ignore[method-assign]
            return_value=_as_entries([first, second] * 2, base=now - timedelta(hours=hours))
        )
        await svc.run_once()

    tally = await _sweep(db_with_migrations)
    assert tally["healed"] == 0, f"a case whose lines fire since the deploy was confirmed healed: {tally}"
    assert tally.get("not_healed") == 1, (
        f"the lines it holds, seen since the deploy, were not read as not healed: {tally}"
    )
    case = await _service(db_with_migrations).get(case_id)
    assert case is not None
    [verdict] = [e for e in case["events"] if e["event"] == "verdict_recorded"]
    held = verdict["detail"]["updates"]["verdict_evidence"]["held_signature_ids"]
    assert held == sorted({signature_id(normalize_line(first)), signature_id(normalize_line(second))}), held


async def test_a_case_on_an_id_its_line_no_longer_has_is_not_judged_healed_on_silence(
    db_with_migrations: DatabasePool,
) -> None:
    """Opened before the rule, never moved: its id went quiet at the rule change, whatever the fix did. Its line was
    seen in each hourly tick of two days (#838 counts the ticks)."""
    stored = _template_before_the_correlation_rule(_WARNING.format(n=0, id="lp1a2b3c-d4e5f6g7"))
    now = datetime.now(UTC)
    case_id = await _open_draft(
        db_with_migrations, title="Stock lookups fail", key="ENG-41", days_ago=3, signature=stored
    )
    await _old_history(db_with_migrations, stored, now, count=48, first_hours=56, last_hours=8, ticks=48)
    await _deployed(db_with_migrations, case_id, now)

    tally = await _sweep(db_with_migrations)
    case = await _service(db_with_migrations).get(case_id)
    assert case is not None
    assert tally["healed"] == 0 and case["healed_verdict"] == "inconclusive", (
        f"a case on an id its line no longer has was judged {case['healed_verdict']!r} on silence: {tally}"
    )


async def test_a_line_seen_after_the_fix_is_not_healed_however_long_ago_its_case_opened(
    db_with_migrations: DatabasePool,
) -> None:
    """Opened thirty days ago on a per-request id seen once, moved at the rule change, seen again after the fix:
    not healed. The old sighting stretches the line's history to thirty days, too rare to judge on silence, and a
    sighting is decided before the rate is read."""
    stored = _template_before_the_correlation_rule(_WARNING.format(n=0, id="lp1a2b3c-d4e5f6g7"))
    now = datetime.now(UTC)
    case_id = await _open_draft(
        db_with_migrations, title="Stock lookups fail", key="ENG-41", days_ago=30, signature=stored
    )
    await _old_history(db_with_migrations, stored, now, count=1, first_hours=720, last_hours=720)
    svc, linear, _ = build_watcher(
        db_with_migrations, repo=REPO, deliverables=["NO_ISSUE\nRATIONALE: known", "NO_ISSUE\nRATIONALE: known"]
    )
    linear.states["ENG-41"] = "backlog"
    svc._fetch_log_entries = _window(_FIRST_IDS, base=now - timedelta(days=2))  # type: ignore[method-assign]
    await svc.run_once()  # the rule change: the case follows its line
    await _deployed(db_with_migrations, case_id, now)
    svc._fetch_log_entries = _window(_LATER_IDS, base=now - timedelta(hours=1))  # type: ignore[method-assign]
    await svc.run_once()  # after the fix, the line again

    tally = await _sweep(db_with_migrations)
    assert tally.get("not_healed") == 1, f"a line seen since the deploy was not judged not healed: {tally}"


async def test_a_case_moved_on_a_burst_is_not_judged_healed_on_the_burst_s_rate(
    db_with_migrations: DatabasePool,
) -> None:
    """Opened on one sighting thirty days ago, moved at the rule change on three lines a second apart, then quiet
    for a week after the fix: the burst says thousands an hour, the line fires about weekly. Its sighting under the
    old id counts too, and four in thirty days is too rare to call a week of silence healed."""
    stored = _template_before_the_correlation_rule(_WARNING.format(n=0, id="lp1a2b3c-d4e5f6g7"))
    now = datetime.now(UTC)
    case_id = await _open_draft(
        db_with_migrations, title="Stock lookups fail", key="ENG-41", days_ago=30, signature=stored
    )
    await _old_history(db_with_migrations, stored, now, count=1, first_hours=720, last_hours=720)
    svc, linear, _ = build_watcher(db_with_migrations, repo=REPO, deliverables=["NO_ISSUE\nRATIONALE: known"])
    linear.states["ENG-41"] = "backlog"
    svc._fetch_log_entries = _window(_FIRST_IDS, base=now - timedelta(days=2))  # type: ignore[method-assign]
    await svc.run_once()
    await _deployed(db_with_migrations, case_id, now)

    tally = await _sweep(db_with_migrations, at=now + timedelta(days=7))
    case = await _service(db_with_migrations).get(case_id)
    assert case is not None
    assert tally["healed"] == 0 and case["healed_verdict"] == "inconclusive", (
        f"a line seen once a month before its burst was judged {case['healed_verdict']!r} after a week of silence "
        f"since the fix: {tally}"
    )


def _pod_line(prefix: str, suffix: str) -> str:
    """A DaemonSet's pod: ``<name>-<suffix>``, which no rule masks (a Deployment's pod is read as its workload since
    #833)."""
    return f"{prefix} pod node-agent-{suffix} restarted after the probe failed"


async def test_a_case_on_a_pod_s_line_does_not_flip_between_pods(db_with_migrations: DatabasePool) -> None:
    """A DaemonSet pod name's five-character suffix is not an id a rule masks, so today's template of a long line cut
    inside it ends like one stored before the rule. Its own pod's line is among those it fits: it stays, whichever pod a
    window shows."""
    opening = "WARN readiness probe failed for the deployment while the node was draining " + "and retrying " * 20
    lengths = [k for k in range(200, 320) if normalize_line(_pod_line(opening[:k], "x2k9p")).endswith("-x2…")]
    assert lengths, "the fixture: no prefix puts the cut inside the pod's suffix"
    prefix = opening[: lengths[0]]
    stored = normalize_line(_pod_line(prefix, "x2k9p"))
    case_id = await _open_draft(
        db_with_migrations, title="Readiness probe fails", key="ENG-41", days_ago=2, signature=stored
    )
    now = datetime.now(UTC)
    svc, linear, _ = build_watcher(db_with_migrations, repo=REPO, deliverables=["NO_ISSUE\nRATIONALE: known"] * 4)
    linear.states["ENG-41"] = "backlog"
    from structlog.testing import capture_logs

    with capture_logs() as logs:
        for hours, suffix in ((4, "x2k9p"), (3, "q8w7e"), (2, "x2k9p"), (1, "z4r2t")):
            svc._fetch_log_entries = AsyncMock(  # type: ignore[method-assign]
                return_value=_as_entries([_pod_line(prefix, suffix)] * 3, base=now - timedelta(hours=hours))
            )
            await svc.run_once()
    attempts = [entry for entry in logs if entry.get("event") == "watcher_case_signature_rekeyed"]
    assert attempts == [], f"the watcher tried to move a case whose own line fires: {attempts}"

    case = await _service(db_with_migrations).get(case_id)
    assert case is not None
    moves = [e["detail"].get("from_signature_id") for e in case["events"] if e["event"] == "signature_rekeyed"]
    assert moves == [] and case["signature_id"] == signature_id(stored), f"the case flipped between pods: {moves}"


async def test_rekeyed_from_is_each_earlier_id_once_and_the_case_s_own(db_with_migrations: DatabasePool) -> None:
    """Moved X to Y, Y back to X, X to Z: its earlier ids are X and Y, once each, and another case has none of them."""
    service = _service(db_with_migrations)
    now = datetime.now(UTC)
    moved = await _open_draft(
        db_with_migrations, title="Moved three times", key="ENG-41", days_ago=3, signature="x" * 40
    )
    other = await _open_draft(db_with_migrations, title="Never moved", key="ENG-42", days_ago=3, signature="y" * 40)
    for case_id in (moved, other):
        await _deployed(db_with_migrations, case_id, now)
    x = signature_id("x" * 40)
    for target in ("y" * 16, x, "z" * 16):
        template = "x" * 40 if target == x else f"t-{target}"
        await service.rekey_signature(moved, signature_id=target, signature=template, event_key=f"k-{target}")

    rows = {row["id"]: row for row in await HealingCasesRepository(db_with_migrations).awaiting_verdict(repo=REPO)}
    assert rows[moved]["rekeyed_from"] == [x, "y" * 16], f"earlier ids not once each: {rows[moved]['rekeyed_from']}"
    assert rows[moved].get("rekeyed_signatures") == ["x" * 40, "t-" + "y" * 16], (
        f"earlier templates not once each, oldest first: {rows[moved].get('rekeyed_signatures')}"
    )
    assert (rows[other]["rekeyed_from"], rows[other].get("rekeyed_signatures")) == ([], []), (
        f"a case was given another case's earlier ids or templates: {rows[other]}"
    )


# ---- a moved case's whole history, the whole memory, the stack's masks -------

#: Lines of a window that are none of the cases' below.
_UNRELATED = [
    "INFO cache warmed for the catalogue in the north region",
    "INFO cache warmed for the catalogue in the south region",
    "INFO cache warmed for the catalogue in the east region",
]


async def _deployed_at(db: DatabasePool, case_id: str, marker_at: datetime) -> None:
    service = _service(db)
    await service.record_merge(
        case_id, merge_sha="m-1", resolution_path=ResolutionPath.EMBRY0, at=marker_at - timedelta(hours=1)
    )
    await service.record_deploy(case_id, sha="d1", marker_at=marker_at)


async def _seen(db: DatabasePool, template: str, *, count: int, first: datetime, last: datetime) -> None:
    await LogSignaturesRepository(db).record_window(
        [
            LogCluster(
                signature_id=signature_id(template), template=template, count=count, first_seen=first, last_seen=last
            )
        ],
        repo=REPO,
        observed_at=last,
    )


async def _tick(db: DatabasePool, lines: list[str], *, base: datetime, **config: Any) -> None:
    svc, linear, _ = build_watcher(db, repo=REPO, deliverables=["NO_ISSUE\nRATIONALE: known"], **config)
    linear.states["ENG-41"] = "backlog"
    svc._fetch_log_entries = AsyncMock(return_value=_as_entries(lines, base=base))  # type: ignore[method-assign]
    await svc.run_once()


async def _moves(db: DatabasePool, case_id: str) -> list[str | None]:
    case = await _service(db).get(case_id)
    assert case is not None
    return [e["detail"].get("from_signature_id") for e in case["events"] if e["event"] == "signature_rekeyed"]


async def _verdict(db: DatabasePool, case_id: str) -> str:
    case = await _service(db).get(case_id)
    assert case is not None
    return str(case["healed_verdict"])


async def test_a_weekly_warning_moved_to_its_line_s_id_is_not_healed_on_a_week_of_silence(
    db_with_migrations: DatabasePool,
) -> None:
    """Seen once under the old id fifteen days ago, once under its line's id eight days ago, the fix a week ago,
    silence since. Two sightings a week apart are too rare for a week to settle: not healed on that silence."""
    db = db_with_migrations
    now = datetime.now(UTC)
    stored = _template_before_the_correlation_rule(_WARNING.format(n=0, id="lp1a2b3c-d4e5f6g7"))
    case_id = await _open_draft(db, title="Stock lookups fail", key="ENG-41", days_ago=15, signature=stored)
    await _seen(db, stored, count=1, first=now - timedelta(days=15), last=now - timedelta(days=15))
    await _tick(db, [_WARNING.format(n=1, id=_FIRST_IDS[0]), *_UNRELATED], base=now - timedelta(days=8))
    assert await _moves(db, case_id), "the fixture: the case did not follow its line"
    await _deployed_at(db, case_id, now - timedelta(days=7, hours=1))

    tally = await _sweep(db)
    verdict = await _verdict(db, case_id)
    assert tally["healed"] == 0 and verdict == "inconclusive", (
        f"a warning seen fifteen and eight days ago was judged {verdict!r} after a week of silence: {tally}"
    )


async def test_a_moved_case_s_hour_of_sightings_does_not_size_its_window_alone(
    db_with_migrations: DatabasePool,
) -> None:
    """Seen once under the old id nine days ago; under its line's id three times across 61 minutes two days ago;
    the fix two hours ago. The hour says three an hour; with the old sighting it is three episodes in nine days
    (#838): rarer than a week's window can judge, so it watches for a sighting for a week, then is inconclusive,
    never healed."""
    db = db_with_migrations
    now = datetime.now(UTC)
    stored = _template_before_the_correlation_rule(_WARNING.format(n=0, id="lp1a2b3c-d4e5f6g7"))
    case_id = await _open_draft(db, title="Stock lookups fail", key="ENG-41", days_ago=9, signature=stored)
    await _seen(db, stored, count=1, first=now - timedelta(days=9), last=now - timedelta(days=9))
    base = now - timedelta(days=2)
    lines = [_WARNING.format(n=i, id=cid) for i, cid in enumerate(_FIRST_IDS[:2])]
    await _tick(db, [*lines, *_UNRELATED], base=base)
    assert await _moves(db, case_id), "the fixture: the case did not follow its line"
    today = normalize_line(_WARNING.format(n=2, id=_FIRST_IDS[2]))
    await _seen(db, today, count=1, first=base + timedelta(minutes=61), last=base + timedelta(minutes=61))
    await _deployed_at(db, case_id, now - timedelta(hours=2))

    tally = await _sweep(db)
    verdict = await _verdict(db, case_id)
    assert tally["healed"] == 0 and verdict == "pending", (
        f"a line seen once a week before its hour of sightings was judged {verdict!r} two hours after the fix: {tally}"
    )
    await _sweep(db, at=now + timedelta(days=7))
    verdict = await _verdict(db, case_id)
    assert verdict == "inconclusive", f"a week of watching a line too rare to judge ended {verdict!r}"


async def test_a_moved_case_with_no_earlier_history_gets_the_longest_window(db_with_migrations: DatabasePool) -> None:
    """Its old id has no row (the memory never had it): the burst it was moved on, half an hour before the fix, is
    all that is known, and a burst is not a rate. Six hours after the fix it is too early."""
    db = db_with_migrations
    now = datetime.now(UTC)
    stored = _template_before_the_correlation_rule(_WARNING.format(n=0, id="lp1a2b3c-d4e5f6g7"))
    case_id = await _open_draft(db, title="Stock lookups fail", key="ENG-41", days_ago=30, signature=stored)
    burst = [_WARNING.format(n=i, id=cid) for i, cid in enumerate(_FIRST_IDS)]
    await _tick(db, burst, base=now - timedelta(hours=6, minutes=30))
    assert await _moves(db, case_id), "the fixture: the case did not follow its line"
    await _deployed(db, case_id, now)

    tally = await _sweep(db)
    verdict = await _verdict(db, case_id)
    assert tally["healed"] == 0 and verdict == "pending", (
        f"a case known only from the burst it moved on was judged {verdict!r} six hours after the fix: {tally}"
    )


async def _many_other_lines(db: DatabasePool, count: int, *, since: datetime) -> None:
    """``count`` signatures of one line each, a second apart from ``since``: ids no rule masks."""
    await db.execute(
        """
        INSERT INTO log_signatures (signature_id, repo, template, first_seen_at, last_seen_at, occurrence_count,
                                    ticks_seen, last_window_count)
        SELECT left(md5(g::text), 16), $1, 'WARN capture refused for intent-' || md5(g::text),
               $2::timestamptz + g * interval '1 second', $2::timestamptz + g * interval '1 second', 1, 1, 1
          FROM generate_series(1, $3::int) AS g
        """,
        REPO,
        since,
        count,
    )


async def test_a_case_that_fits_two_lines_stays_put_however_many_other_lines_were_logged_since(
    db_with_migrations: DatabasePool,
) -> None:
    """Its other line was seen eight days ago, and the stack has logged more than 5,000 other signatures since (ids
    no rule masks, one each). The watcher's memory is every line of the last 30 days the case's template fits, not
    the newest few thousand of all of them: a window that shows the first line does not move it."""
    db = db_with_migrations
    now = datetime.now(UTC)
    first, second = _json_pair()
    stored = _template_before_the_correlation_rule(first)
    case_id = await _open_draft(db, title="Settlement rejected", key="ENG-41", days_ago=20, signature=stored)
    await _seen(db, normalize_line(second), count=2, first=now - timedelta(days=8), last=now - timedelta(days=8))
    await _many_other_lines(db, 5001, since=now - timedelta(days=7))
    await _tick(db, [first, first, *_UNRELATED], base=now - timedelta(hours=1))

    moves = await _moves(db, case_id)
    assert moves == [], f"a case whose template fits two lines of the last 30 days was moved: {moves}"


async def test_a_case_moved_to_one_of_two_lines_is_not_healed_while_the_other_fires(
    db_with_migrations: DatabasePool,
) -> None:
    """The other line its stored template fits was last seen 31 days ago, past the watcher's memory, so the case
    followed the line a window showed. After the fix that line is quiet and the other one fires: the template the
    case had before the move fits it, so it is not healed."""
    db = db_with_migrations
    now = datetime.now(UTC)
    first, second = _json_pair()
    stored = _template_before_the_correlation_rule(first)
    case_id = await _open_draft(db, title="Settlement rejected", key="ENG-41", days_ago=45, signature=stored)
    await _seen(db, normalize_line(second), count=2, first=now - timedelta(days=31), last=now - timedelta(days=31))
    await _tick(db, [first, first, *_UNRELATED], base=now - timedelta(days=9))
    assert await _moves(db, case_id), "the fixture: the case did not follow the line the window showed"
    await _deployed_at(db, case_id, now - timedelta(days=8))
    await _tick(db, [second, second, *_UNRELATED], base=now - timedelta(days=2))

    tally = await _sweep(db)
    assert (tally["healed"], tally["not_healed"]) == (0, 1), (
        f"the other line the case's earlier template fits fired after the fix, and the case was not judged not "
        f"healed: {tally}"
    )


#: A stack's own mask (#172) over a record id no built-in rule masks. Invented values throughout.
_RECORD_MASK = {"pattern": r"\brec_[a-z0-9]{24}\b", "replacement": "<record>"}


def _record_pair(record: str) -> tuple[str, str]:
    """Two long lines about one record that part ways past where a template made before the mask was cut."""
    opening = (
        f"WARN c.e.payments.SettlementClient : the provider refused to settle record {record}"
        " because the merchant account configuration is"
    )
    while len(opening) < 330:
        opening += " x"
    return opening + " incomplete for region eu-west, retry scheduled", opening + " suspended for review, never retried"


async def test_an_ambiguous_case_under_a_stack_mask_is_not_healed_while_its_lines_fire(
    db_with_migrations: DatabasePool,
) -> None:
    """The case's template was cut before the stack added a mask over its record id. Under the mask it fits two
    lines, so the watcher leaves it where it is, and both fire after the fix. Confirm-healed reads the lines with
    the stack's masks, as the watcher made them: not healed."""
    db = db_with_migrations
    now = datetime.now(UTC)
    first, second = _record_pair("rec_k3v8q2m7x4n9p1z6w5t2r8y3")
    stored = normalize_line(first)
    assert stored == normalize_line(second) and stored.endswith("…") and "rec_k3v8" in stored, "the fixture"
    case_id = await _open_draft(db, title="Settlement refused", key="ENG-41", days_ago=3, signature=stored)
    await _old_history(db, stored, now, count=48, first_hours=56, last_hours=10)
    await _deployed(db, case_id, now)
    for hours, record in ((5, "rec_h5g6f7d8s9a1q2w3e4r5t6y7"), (1, "rec_m1n2b3v4c5x6z7l8k9j1h2g3")):
        one, other = _record_pair(record)
        await _tick(db, [one, other] * 2, base=now - timedelta(hours=hours), watcher_signature_masks=[_RECORD_MASK])
    assert await _moves(db, case_id) == [], "the fixture: the ambiguous case was moved"

    tally = await _sweep(db, masks=AsyncMock(return_value=[_RECORD_MASK]))
    assert (tally["healed"], tally["not_healed"]) == (0, 1), (
        f"a case whose lines fire under the stack's mask since the fix was not judged not healed: {tally}"
    )


def _record_line(record: str) -> str:
    return f"WARN c.e.payments.SettlementClient : settlement refused for record {record}: merchant suspended"


async def test_a_case_on_an_id_a_stack_mask_took_from_its_line_is_not_healed_on_silence(
    db_with_migrations: DatabasePool,
) -> None:
    """Opened before the stack masked its record ids, never moved: its id went quiet when the mask was added,
    whatever the fix did. Read with the stack's masks, the case is not settled: inconclusive. Its line was seen in
    each hourly tick of two days (#838 counts the ticks)."""
    db = db_with_migrations
    now = datetime.now(UTC)
    stored = normalize_line(_record_line("rec_k3v8q2m7x4n9p1z6w5t2r8y3"))
    assert "rec_k3v8" in stored, f"the fixture: a built-in rule masks the record id: {stored}"
    case_id = await _open_draft(db, title="Settlement refused", key="ENG-41", days_ago=3, signature=stored)
    await _old_history(db, stored, now, count=48, first_hours=56, last_hours=8, ticks=48)
    await _deployed(db, case_id, now)

    tally = await _sweep(db, masks=AsyncMock(return_value=[_RECORD_MASK]))
    verdict = await _verdict(db, case_id)
    assert tally["healed"] == 0 and verdict == "inconclusive", (
        f"a case on an id the stack's mask took from its line was judged {verdict!r} on silence: {tally}"
    )


async def test_a_stack_whose_masks_cannot_be_read_waits(db_with_migrations: DatabasePool) -> None:
    """Without its masks the sweep cannot tell which lines a case holds; unreadable is not none: it waits."""
    db = db_with_migrations
    now = datetime.now(UTC)
    stored = normalize_line(_record_line("rec_k3v8q2m7x4n9p1z6w5t2r8y3"))
    case_id = await _open_draft(db, title="Settlement refused", key="ENG-41", days_ago=3, signature=stored)
    await _old_history(db, stored, now, count=48, first_hours=56, last_hours=8)
    await _deployed(db, case_id, now)

    tally = await _sweep(db, masks=AsyncMock(side_effect=ConnectionError("the stacks table is unreachable")))
    verdict = await _verdict(db, case_id)
    assert (tally["too_early"], verdict) == (1, "pending"), (
        f"a case was judged {verdict!r} while its stack's masks could not be read: {tally}"
    )


def _signature_reads(db: DatabasePool, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Every query from now on that reads the signature memory's lines by when they were last seen."""
    reads: list[str] = []
    fetch = asyncpg.connection.Connection.fetch

    async def recording(conn: Any, query: str, *args: Any, **kwargs: Any) -> list[Any]:
        if "log_signatures" in query and "last_seen_at >" in query:
            reads.append(" ".join(query.split()))
        return await fetch(conn, query, *args, **kwargs)

    # On the connection: the read of the lines like a case's runs in a transaction of its own (#832: with JIT off).
    monkeypatch.setattr(asyncpg.connection.Connection, "fetch", recording)
    return reads


async def test_a_sweep_reads_its_cases_lines_once_and_without_their_samples(
    db_with_migrations: DatabasePool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Three watcher cases of one stack, their fixes shipped: one read of the lines their templates fit for the whole
    sweep, and one of the lines like them (#833), and of ids, templates, times and counts only. Samples are most of a
    row; read whole for each waiting case on every sweep they came to megabytes a case."""
    db = db_with_migrations
    now = datetime.now(UTC)
    for what, key in (("stock lookup", "ENG-41"), ("price lookup", "ENG-42"), ("reservation", "ENG-43")):
        stored = normalize_line(f"WARN c.e.c.InventoryClient : {what} failed: upstream answered 404")
        case_id = await _open_draft(db, title=f"{what} fails", key=key, days_ago=3, signature=stored)
        await _old_history(db, stored, now, count=48, first_hours=56, last_hours=8)
        await _deployed(db, case_id, now)
    reads = _signature_reads(db, monkeypatch)

    tally = await _sweep(db)
    assert tally["checked"] == 3, f"the fixture: {tally}"
    held = [read for read in reads if "template = ANY" in read]
    alike = [read for read in reads if "embry0_signature_outline" in read]
    assert (len(held), len(alike), len(reads)) == (1, 1, 2), (
        f"the sweep read the lines {len(reads)} times for three cases of one stack: {reads}"
    )
    assert all("sample_lines" not in read and not re.search(r"SELECT \*|\w\.\*", read) for read in reads), (
        f"the sweep read whole rows: {reads}"
    )


async def test_a_tick_that_shows_none_of_a_held_case_s_lines_reads_no_signature_memory(
    db_with_migrations: DatabasePool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A case whose template fits two lines stays a candidate for as long as it is open. A tick whose window shows
    neither of them cannot move it and reads nothing for it: on a busy stack that read was every tick's."""
    db = db_with_migrations
    now = datetime.now(UTC)
    first, second = _json_pair()
    stored = _template_before_the_correlation_rule(first)
    case_id = await _open_draft(db, title="Settlement rejected", key="ENG-41", days_ago=9, signature=stored)
    reads = _signature_reads(db, monkeypatch)
    await _tick(db, [first, second] * 2, base=now - timedelta(hours=2))
    assert reads, "the check: a window that shows the case's lines read none of the memory, so none is detectable"
    assert await _moves(db, case_id) == [], "the fixture: the ambiguous case was moved"
    reads.clear()

    await _tick(db, _UNRELATED, base=now - timedelta(hours=1))
    assert reads == [], f"a tick that showed none of the case's lines read the signature memory: {reads}"


# ---- the span ends at the deploy, evidence stays small, the store matches as holds does ----


async def test_a_moved_case_known_from_two_sightings_minutes_apart_is_not_healed_minutes_after_the_fix(
    db_with_migrations: DatabasePool,
) -> None:
    """Seen once under the old id three days ago; five minutes later, after the rule change, once under its line's
    id, and the case moved; then three days of silence and the fix. Two sightings in three days do not say
    twenty-four an hour. Five minutes apart, they are one episode (#838), three days before the fix: too rare to
    judge, so it watches for a sighting for a week, then is inconclusive, never healed."""
    db = db_with_migrations
    now = datetime.now(UTC)
    start = now - timedelta(days=3)
    stored = _template_before_the_correlation_rule(_WARNING.format(n=0, id="lp1a2b3c-d4e5f6g7"))
    case_id = await _open_draft(db, title="Stock lookups fail", key="ENG-41", days_ago=3, signature=stored)
    await _seen(db, stored, count=1, first=start, last=start)
    await _tick(db, [_WARNING.format(n=1, id=_FIRST_IDS[0]), *_UNRELATED], base=start + timedelta(minutes=5))
    assert await _moves(db, case_id), "the fixture: the case did not follow its line"
    await _deployed_at(db, case_id, now - timedelta(minutes=20))

    tally = await _sweep(db)
    verdict = await _verdict(db, case_id)
    assert tally["healed"] == 0 and verdict == "pending", (
        f"a line seen twice, minutes apart, three days before the fix was judged {verdict!r} twenty minutes after "
        f"it: {tally}"
    )
    await _sweep(db, at=now + timedelta(days=7))
    verdict = await _verdict(db, case_id)
    assert verdict == "inconclusive", f"a week of watching a line too rare to judge ended {verdict!r}"


async def test_a_case_whose_template_fits_a_thousand_lines_still_gets_its_verdict(
    db_with_migrations: DatabasePool,
) -> None:
    """A cut template fits a line per request when an id past its head escapes the rules: a thousand of them seen
    since the fix. The verdict names the first fifty and counts the rest, so it stays under the ledger's 16 KiB and
    is recorded, rather than failing every sweep and leaving the case pending for good."""
    db = db_with_migrations
    now = datetime.now(UTC)
    first, _ = _json_pair()
    stored = _template_before_the_correlation_rule(first)
    case_id = await _open_draft(db, title="Settlement rejected", key="ENG-41", days_ago=3, signature=stored)
    await _old_history(db, stored, now, count=48, first_hours=56, last_hours=10)
    await _deployed(db, case_id, now)
    head = log_signatures.EarlierTemplate.of(stored).head
    assert head is not None and len(head) >= log_signatures.CUT_HEAD_MIN_CHARS, "the fixture: no head to fit lines"
    await db.execute(
        """
        INSERT INTO log_signatures (signature_id, repo, template, first_seen_at, last_seen_at, occurrence_count,
                                    ticks_seen, last_window_count)
        SELECT left(md5(g::text), 16), $1, $2 || ' intent=' || md5(g::text), $3::timestamptz, $3::timestamptz, 1, 1, 1
          FROM generate_series(1, 1000) AS g
        """,
        REPO,
        head,
        now - timedelta(hours=1),
    )

    tally = await _sweep(db)
    assert (tally["failed"], tally["not_healed"]) == (0, 1), (
        f"a case whose template fits a thousand lines seen since the fix got no verdict: {tally}"
    )
    case = await _service(db).get(case_id)
    assert case is not None
    [verdict] = [e for e in case["events"] if e["event"] == "verdict_recorded"]
    evidence = verdict["detail"]["updates"]["verdict_evidence"]
    assert (len(evidence["held_signature_ids"]), evidence.get("held_lines")) == (50, 1000), (
        f"the verdict did not name fifty held lines and count all of them: {len(evidence['held_signature_ids'])}, "
        f"{evidence.get('held_lines')}"
    )


async def test_each_case_s_lines_are_read_from_its_own_deploy(db_with_migrations: DatabasePool) -> None:
    """Two cases of one stack, fixes deployed eight days and one day ago. The first one's other line fired six days
    ago, after its own deploy and before the other's: it is read, and the first case is not healed."""
    db = db_with_migrations
    now = datetime.now(UTC)
    first, second = _json_pair()
    stored = _template_before_the_correlation_rule(first)
    case_id = await _open_draft(db, title="Settlement rejected", key="ENG-41", days_ago=45, signature=stored)
    await _seen(db, normalize_line(second), count=2, first=now - timedelta(days=41), last=now - timedelta(days=40))
    await _tick(db, [first, first, *_UNRELATED], base=now - timedelta(days=9))
    assert await _moves(db, case_id), "the fixture: the case did not follow the line the window showed"
    await _deployed_at(db, case_id, now - timedelta(days=8))
    await _tick(db, [second, second, *_UNRELATED], base=now - timedelta(days=6))
    later = normalize_line("WARN c.e.c.PriceClient : price lookup failed: upstream answered 404")
    later_id = await _open_draft(db, title="Price lookups fail", key="ENG-42", days_ago=5, signature=later)
    await _seen(db, later, count=48, first=now - timedelta(days=5), last=now - timedelta(days=2))
    await _deployed_at(db, later_id, now - timedelta(days=1))

    tally = await _sweep(db)
    case = await _service(db).get(case_id)
    assert case is not None
    verdicts = [
        e["detail"]["updates"].get("healed_verdict") for e in case["events"] if e["event"] == "verdict_recorded"
    ]
    assert verdicts == ["not_healed"], (
        f"the line the earlier-deployed case's template fits, seen after its own deploy, was not read: {verdicts}, "
        f"{tally}"
    )


#: A head with what a LIKE pattern reads as wildcards or an escape (``%``, ``_``, ``\``) and characters past ASCII,
#: one of them four bytes long, around where half a template ends. Invented text.
_SPECIAL_HEAD = (
    "ERR 100%_done path=\\\\srv\\share\\x_y c.e.payments.SettlementClient : payment provider rejected the "
    "settlement request because the merchant account for region naïveté 🚀 ünïcödé 日本語 configuration is "
    "incomplete and the onboarding steps are not finished"
)


async def test_the_store_returns_exactly_the_lines_a_head_holds(db_with_migrations: DatabasePool) -> None:
    """``lines_like`` and ``EarlierTemplate.holds`` decide the same: lines a cut head shorter or longer than the
    stored one holds, whole lines that open with it, and none of those that only share its first half or differ in a
    character a LIKE pattern would read as a wildcard or an escape. The database returns only what holds keeps, so
    lines that merely open the same way never cross the wire."""
    db = db_with_migrations
    now = datetime.now(UTC)
    head = _SPECIAL_HEAD
    floor = log_signatures.CUT_HEAD_MIN_CHARS
    earlier = log_signatures.EarlierTemplate(again="WARN a template of its own", head=head)
    corpus = [head[:k] + " qq…" for k in range(floor - 20, len(head) + 1)]
    corpus += [head[:k] + "qq…" for k in range(floor - 20, len(head) + 1)]
    corpus += [head[:k] + " and another ending" for k in (floor + 10, floor + 40, len(head) - 5)]
    corpus += [head + " goes on past the stored head…", head + " and the rest of the line", head, earlier.again]
    corpus += [head.replace(char, "X", 1) + " and the rest" for char in ("%", "_", "\\", "🚀", "ï")]
    corpus += [head[:k] + " ab-c_d9…" for k in range(floor - 5, len(head) + 1, 7)]
    corpus += [head[:k] + "-x9…" for k in range(floor - 5, len(head) + 1, 7)]
    corpus += [head[:k] + space + "tok…" for k in (floor + 10, floor + 40) for space in "\t\n\xa0\u3000\x1f"]
    corpus += [head[:100] + " " + "tok" * 80 + "…"]
    corpus = list(dict.fromkeys(corpus))
    for i, template in enumerate(corpus):
        seen_at = now - timedelta(minutes=10, seconds=i)
        await _seen(db, template, count=1, first=seen_at, last=seen_at)
    expected = {template for template in corpus if earlier.holds(template)}
    assert 100 < len(expected) < len(corpus) - 20, f"the fixture: {len(expected)} of {len(corpus)} held"
    long_head = getattr(earlier, "long_head", None)
    assert long_head == head and "heads" in inspect.signature(LogSignaturesRepository.lines_like).parameters, (
        "the store is not asked for a cut template's whole head: it can only narrow by the head's first half, and "
        "every line that opens the same way crosses the wire"
    )

    rows = await LogSignaturesRepository(db).lines_like(
        templates=[earlier.again], heads=[long_head], since=now - timedelta(days=1), repo=REPO
    )
    got = {row.template for row in rows}
    assert got == expected, (
        f"the store and holds disagree: returned but not held {sorted(got - expected)[:3]}, held but not returned "
        f"{sorted(expected - got)[:3]}"
    )


async def test_a_line_seen_once_before_the_fix_is_not_healed_hours_after_it(db_with_migrations: DatabasePool) -> None:
    """A case that never moved, on a line a watcher tick saw once, two hours before the fix. One sighting says
    nothing about how often the line fires: six hours after the fix it is too early, not healed."""
    db = db_with_migrations
    now = datetime.now(UTC)
    line = "WARN c.e.c.InventoryClient : stock reservation expired before the order was confirmed"
    stored = normalize_line(line)
    case_id = await _open_draft(db, title="Reservations expire", key="ENG-41", days_ago=1, signature=stored)
    sighting = now - timedelta(hours=8, minutes=5)
    await _tick(db, [line, *_UNRELATED], base=sighting)
    row = await LogSignaturesRepository(db).get(signature_id(stored), repo=REPO)
    assert row is not None and row.occurrence_count == 1 and row.span_seconds == 0, f"the fixture: {row}"
    await _deployed_at(db, case_id, sighting + timedelta(hours=2))

    tally = await _sweep(db)
    verdict = await _verdict(db, case_id)
    assert tally["healed"] == 0 and verdict == "pending", (
        f"a line seen once, two hours before the fix, was judged {verdict!r} six hours after it: {tally}"
    )


async def test_a_moved_case_whose_ids_were_all_seen_at_one_moment_has_no_rate(
    db_with_migrations: DatabasePool,
) -> None:
    """Seen once under the old id and once under its line's id at the same moment, the tick that moved it, two hours
    before the fix. Every row the case has is that one moment, so there is no rate however many rows there are:
    three hours after the fix it is too early, not healed."""
    db = db_with_migrations
    now = datetime.now(UTC)
    moment = now - timedelta(hours=5, minutes=5)
    stored = _template_before_the_correlation_rule(_WARNING.format(n=0, id="lp1a2b3c-d4e5f6g7"))
    case_id = await _open_draft(db, title="Stock lookups fail", key="ENG-41", days_ago=1, signature=stored)
    await _seen(db, stored, count=1, first=moment, last=moment)
    await _tick(db, [_WARNING.format(n=1, id=_FIRST_IDS[0]), *_UNRELATED], base=moment)
    assert await _moves(db, case_id), "the fixture: the case did not follow its line"
    live = normalize_line(_WARNING.format(n=1, id=_FIRST_IDS[0]))
    row = await LogSignaturesRepository(db).get(signature_id(live), repo=REPO)
    assert row is not None and row.first_seen_at == row.last_seen_at == moment, f"the fixture: {row}"
    await _deployed_at(db, case_id, moment + timedelta(hours=2))

    tally = await _sweep(db)
    verdict = await _verdict(db, case_id)
    assert tally["healed"] == 0 and verdict == "pending", (
        f"a moved case whose old and live ids were both seen at one moment, two hours before the fix, was judged "
        f"{verdict!r} three hours after it: {tally}"
    )
