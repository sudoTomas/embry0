"""Where a tick's line silences count from (#838): the watcher asks its runs, after its own window's cut.

The query is ``tests/unit/storage/test_watcher_runs_read_since.py``'s; a real tick writing the answer is
``tests/unit/services/healing/test_confirm_episodes_db.py``'s.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

from embry0.services import watcher
from embry0.services.watcher import WatcherService

START = datetime(2026, 11, 2, 6, tzinfo=UTC)


def _read_since(runs: Any) -> Any:
    method = getattr(WatcherService, "_read_since", None)
    assert method is not None, "the watcher does not say where a line's silence counts from"
    return lambda recorded_from: method(SimpleNamespace(_runs=runs, _repo="owner/repo"), START, recorded_from)


async def test_a_window_loki_cut_counts_from_its_cut_without_asking_the_runs() -> None:
    runs = SimpleNamespace(read_since=AsyncMock(return_value=START - timedelta(days=3)))
    cut = START + timedelta(minutes=40)
    assert await _read_since(runs)(cut) == cut, "a silence counted across the part of the window Loki never returned"
    runs.read_since.assert_not_awaited()


async def test_the_runs_are_asked_back_over_two_periods_with_the_margin_as_slack() -> None:
    answer = START - timedelta(hours=9)
    runs = SimpleNamespace(read_since=AsyncMock(return_value=answer))
    assert await _read_since(runs)(START) == answer, "the runs' answer was not passed on"
    kwargs = runs.read_since.await_args.kwargs
    period = watcher.SILENCE_PERIOD
    assert kwargs == {
        "repo": "owner/repo",
        "at": START,
        "horizon": START - 2 * period,
        "slack": watcher._RECORDED_MARGIN + watcher._READ_SLACK,
    }, f"the runs were asked {kwargs}"


async def test_a_read_that_fails_or_answers_no_time_counts_from_the_last_sighting() -> None:
    failing = SimpleNamespace(read_since=AsyncMock(side_effect=RuntimeError("database gone")))
    assert await _read_since(failing)(START) is None, "a failed read did not fall back to the last sighting"
    # A test double that answers any attribute: its answer is no time.
    assert await _read_since(MagicMock(read_since=AsyncMock()))(START) is None, "a non-time answer was passed on"
