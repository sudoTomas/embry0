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

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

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

    tally = await ConfirmHealedSweep(
        cases_repo=HealingCasesRepository(db_with_migrations),
        cases_service=service,
        signatures_repo=signatures,
        config=SimpleNamespace(watcher_repo=REPO),
        commenter=AsyncMock(),
    ).run_once()
    case = await service.get(case_id)
    assert case is not None
    assert tally["healed"] == 0, f"a line that fires every week was confirmed healed six hours after the fix: {tally}"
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


async def _sweep(db: DatabasePool) -> dict[str, int]:
    return await ConfirmHealedSweep(
        cases_repo=HealingCasesRepository(db),
        cases_service=_service(db),
        signatures_repo=LogSignaturesRepository(db),
        config=SimpleNamespace(watcher_repo=REPO),
        commenter=AsyncMock(),
    ).run_once()


async def _deployed(db: DatabasePool, case_id: str, now: datetime) -> None:
    service = _service(db)
    await service.record_merge(
        case_id, merge_sha="m-1", resolution_path=ResolutionPath.EMBRY0, at=now - timedelta(hours=7)
    )
    await service.record_deploy(case_id, sha="d1", marker_at=now - timedelta(hours=6))


async def _old_history(
    db: DatabasePool, stored: str, now: datetime, *, count: int, first_hours: int, last_hours: int
) -> None:
    await LogSignaturesRepository(db).record_window(
        [
            LogCluster(
                signature_id=signature_id(stored),
                template=stored,
                count=count,
                first_seen=now - timedelta(hours=first_hours),
                last_seen=now - timedelta(hours=last_hours),
            )
        ],
        repo=REPO,
        observed_at=now - timedelta(hours=last_hours),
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
    """Opened before the rule, never moved: its id went quiet at the rule change, whatever the fix did."""
    stored = _template_before_the_correlation_rule(_WARNING.format(n=0, id="lp1a2b3c-d4e5f6g7"))
    now = datetime.now(UTC)
    case_id = await _open_draft(
        db_with_migrations, title="Stock lookups fail", key="ENG-41", days_ago=3, signature=stored
    )
    await _old_history(db_with_migrations, stored, now, count=48, first_hours=56, last_hours=8)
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
    not healed. The single old sighting must not stretch the line's history to thirty days and make it too rare."""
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
    """Moved at the rule change on three lines a second apart, then quiet since the fix: the burst says thousands an
    hour, the line fires weekly. With no history spanning an hour the window is the longest one, not fifteen
    minutes."""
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

    tally = await _sweep(db_with_migrations)
    case = await _service(db_with_migrations).get(case_id)
    assert case is not None
    assert tally["healed"] == 0 and case["healed_verdict"] == "pending", (
        f"a line known from one burst was judged {case['healed_verdict']!r} six hours after the fix: {tally}"
    )


def _pod_line(prefix: str, suffix: str) -> str:
    return f"{prefix} pod checkout-5d8f7bq9mx-{suffix} restarted after the probe failed"


async def test_a_case_on_a_pod_s_line_does_not_flip_between_pods(db_with_migrations: DatabasePool) -> None:
    """A pod name's five-character suffix is not an id the rule masks, so today's template of a long line cut inside
    it ends like one stored before the rule. Its own pod's line is among those it fits: it stays, whichever pod a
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
        await service.rekey_signature(moved, signature_id=target, signature=f"t-{target}", event_key=f"k-{target}")

    rows = {row["id"]: row for row in await HealingCasesRepository(db_with_migrations).awaiting_verdict(repo=REPO)}
    assert rows[moved]["rekeyed_from"] == [x, "y" * 16], f"earlier ids not once each: {rows[moved]['rekeyed_from']}"
    assert rows[other]["rekeyed_from"] == [], (
        f"a case was given another case's earlier ids: {rows[other]['rekeyed_from']}"
    )
