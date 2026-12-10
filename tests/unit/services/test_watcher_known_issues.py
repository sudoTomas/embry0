"""What the analysis is told is already reported: the stack's open findings, whatever their age.

The list used to be the titles filed in the proposal window
(``watcher_proposal_window_days``, 7 by default) and nothing else, beside the
tracker's open tickets, which are its most recently updated. A draft nobody
answered for eight days was on neither list, so the analysis read its fault as
unknown and proposed it again in new words. The ledger's open findings have no
age bound, and the briefing now lists them first.

Mocked collaborators; the same path runs on Postgres in
``tests/unit/services/healing/test_watcher_repeat_findings_db.py``.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock

import pytest

from tests.unit.services.test_watcher_ledger import _service

pytestmark = pytest.mark.asyncio


def _finding(title: str, *, key: str | None = "ENG-41", days_ago: int = 40, **over: Any) -> dict[str, Any]:
    detected = datetime.now(UTC) - timedelta(days=days_ago)
    return {
        "id": f"hc-{title or 'untitled'}",
        "origin": "watcher",
        "stage": "tracked" if key else "detected",
        "title": title,
        "tracker": "linear" if key else None,
        "tracker_key": key,
        "signature_id": None,
        "signature": None,
        "detected_at": detected,
        "last_seen_at": detected,
        **over,
    }


async def _task(svc: Any) -> str:
    await svc.run_once()
    svc._jobs.create.assert_awaited()
    return str(svc._jobs.create.await_args.kwargs["task"])


def _known_issues(task: str) -> str:
    """The already-reported section of the analysis task."""
    start = task.index("Already-reported issues")
    return task[start : task.index("Open tickets in the tracker", start)]


async def test_an_open_finding_older_than_the_proposal_window_is_in_the_briefing() -> None:
    svc = _service()
    old = _finding("Stock lookups for retired items flood the cart log", days_ago=40)
    svc._cases.open_cases_of = AsyncMock(return_value=[old])

    section = _known_issues(await _task(svc))
    assert "Stock lookups for retired items flood the cart log" in section, (
        f"an open draft filed 40 days ago was missing from what the analysis was told is reported:\n{section}"
    )
    assert "ENG-41" in section, f"the finding was listed without its ticket:\n{section}"
    assert f"open since {old['detected_at']:%Y-%m-%d}" in section, f"the finding did not say how old it is:\n{section}"


async def test_a_title_the_ledger_lists_is_not_listed_twice() -> None:
    svc = _service()
    svc._cases.open_cases_of = AsyncMock(return_value=[_finding("Pricing rules reject every cart", days_ago=2)])
    svc._runs.recent_proposal_titles = AsyncMock(
        return_value=["Pricing rules reject every cart", "Checkout retries exhaust the pool"]
    )

    section = _known_issues(await _task(svc))
    assert "- Pricing rules reject every cart (ENG-41, tracked" in section, (
        f"the open finding was not listed from the ledger:\n{section}"
    )
    assert section.count("Pricing rules reject every cart") == 1, f"one finding was listed twice:\n{section}"
    assert "- Checkout retries exhaust the pool" in section, f"a recent title the ledger lacks was dropped:\n{section}"


async def test_a_finding_waiting_for_a_slot_is_listed_as_having_no_ticket() -> None:
    svc = _service()
    svc._cases.open_cases_of = AsyncMock(return_value=[_finding("Session cache misses spike after deploys", key=None)])

    section = _known_issues(await _task(svc))
    assert "Session cache misses spike after deploys (no ticket yet, detected" in section, (
        f"a deferred finding was not listed as one:\n{section}"
    )


async def test_only_the_watcher_s_own_titled_findings_are_listed() -> None:
    svc = _service()
    svc._cases.open_cases_of = AsyncMock(
        return_value=[
            _finding("A ticket a person filed", origin="human"),
            _finding("An organization need", origin="org"),
            _finding("", days_ago=3),
            _finding("Search index lags behind writes"),
        ]
    )

    section = _known_issues(await _task(svc))
    assert "Search index lags behind writes" in section, f"the watcher's finding was not listed:\n{section}"
    assert "A ticket a person filed" not in section and "An organization need" not in section, (
        f"a case the watcher did not open was listed as its finding:\n{section}"
    )


async def test_past_fifty_findings_the_rest_are_counted_not_dropped_unsaid() -> None:
    svc = _service()
    svc._cases.open_cases_of = AsyncMock(
        return_value=[_finding(f"Finding number {chr(65 + i // 26)}{chr(65 + i % 26)}") for i in range(52)]
    )

    section = _known_issues(await _task(svc))
    listed = [line for line in section.splitlines() if line.startswith("- Finding number")]
    assert len(listed) == 50, f"{len(listed)} findings listed, 50 expected"
    assert "- … and 2 more open finding(s)" in section, f"the findings past the limit were dropped unsaid:\n{section}"


async def test_an_unreadable_ledger_degrades_the_briefing_and_keeps_the_titles() -> None:
    svc = _service()
    svc._cases.open_cases_of = AsyncMock(side_effect=RuntimeError("db gone"))
    svc._runs.recent_proposal_titles = AsyncMock(return_value=["Checkout retries exhaust the pool"])

    section = _known_issues(await _task(svc))
    assert "- Checkout retries exhaust the pool" in section, f"the recent titles were lost with the ledger:\n{section}"
    assert svc._runs.create.await_args.kwargs["briefing_failures"] == ["open_findings"], (
        "a ledger that could not be read was not recorded as a degraded briefing"
    )
