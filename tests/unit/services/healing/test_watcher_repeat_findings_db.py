"""One recurring fault is one finding, however its line and its write-up vary.

A warning that came back every week or so was filed as a new draft each time,
while the earlier drafts still waited for an answer. Three things let it:

* its line carried the request's correlation id
  (``[checkout-lq3k9z2a-x81fp0ce]``), which no signature rule masked, so each
  occurrence was a new signature and the signature dedupe (#290) never matched;
* an open case keeps the signature id its line had when the case was opened,
  so a rule added since leaves the line's next proposal with an id no case is
  keyed on;
* the briefing's list of what is already reported was the titles of the
  proposal window, so an open draft older than that was not on it, and the
  analysis read the fault as unknown.

The model's FINGERPRINT line could not have caught it either: it is worded
anew each time, and a finding with a signature is not deduped by it.

Real repositories, a scripted analysis and a fake tracker (``watcher_harness``).
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock

import pytest

from embry0.services import log_signatures
from embry0.services.healing.service import HealingCaseService, TrackerRef
from embry0.services.log_signatures import normalize_line, signature_id
from embry0.storage.database import DatabasePool
from embry0.storage.repositories.healing_cases import HealingCasesRepository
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


def _window(ids: list[str], *, days_later: int = 0) -> AsyncMock:
    base = datetime(2026, 10, 1, 12, 0, tzinfo=UTC) + timedelta(days=days_later)
    return AsyncMock(return_value=_as_entries([_WARNING.format(n=i, id=cid) for i, cid in enumerate(ids)], base=base))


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


async def _open_draft(
    db: DatabasePool, *, title: str, key: str, days_ago: int, repo: str = REPO, signature: str | None = None
) -> str:
    """A watcher draft filed ``days_ago`` and still waiting for an answer."""
    case = await HealingCaseService(HealingCasesRepository(db)).open_case(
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


async def test_a_case_opened_before_a_rule_changed_its_line_s_id_still_holds_the_line(
    db_with_migrations: DatabasePool,
) -> None:
    """A draft filed while the correlation id still made the signature: today's line has another id, the case keeps
    its own, and the line's next proposal is a recurrence on it, not a second draft."""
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
    row = await db_with_migrations.fetchrow("SELECT occurrence_count FROM healing_cases WHERE id = $1", case_id)
    assert row["occurrence_count"] > 1, "the recurrence was not counted on the case that holds the line"
    assert len(await db_with_migrations.fetch("SELECT id FROM healing_cases")) == 1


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
