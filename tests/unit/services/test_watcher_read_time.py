"""The time a tick's line silences count over (#838): the runs' read time, and the window's own from its cut.

The query is ``tests/unit/storage/test_watcher_runs_read_time.py``'s; a real tick writing it is
``tests/unit/services/healing/test_confirm_episodes_db.py``'s.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

from embry0.services.watcher import WatcherService

START = datetime(2026, 11, 2, 6, tzinfo=UTC)
END = START + timedelta(hours=1)
EARLIER = [(START - timedelta(hours=9), START + timedelta(minutes=1))]


def _read_time(runs: Any) -> Any:
    method = getattr(WatcherService, "_read_time", None)
    assert method is not None, "the watcher does not say which time a line's silence counts over"
    return lambda recorded_from: method(SimpleNamespace(_runs=runs, _repo="owner/repo"), START, END, recorded_from)


async def test_a_window_counts_its_own_time_from_where_loki_cut_it() -> None:
    runs = SimpleNamespace(read_spans=AsyncMock(return_value=list(EARLIER)))
    cut = START + timedelta(minutes=40)
    assert await _read_time(runs)(cut) == [*EARLIER, (cut, END)], (
        "the part of the window Loki never returned counted as read"
    )
    assert await _read_time(runs)(START) == [*EARLIER, (START, END)], "an uncut window's own time was not read time"


async def test_the_runs_are_asked_back_thirty_days_with_three_minutes_of_slack() -> None:
    runs = SimpleNamespace(read_spans=AsyncMock(return_value=[]))
    await _read_time(runs)(START)
    kwargs = runs.read_spans.await_args.kwargs
    assert kwargs == {"repo": "owner/repo", "since": START - timedelta(days=30), "slack": timedelta(minutes=3)}, (
        f"the runs were asked {kwargs}"
    )


async def test_a_read_that_fails_or_answers_no_spans_counts_all_the_time() -> None:
    failing = SimpleNamespace(read_spans=AsyncMock(side_effect=RuntimeError("database gone")))
    assert await _read_time(failing)(START) is None, "a failed read did not fall back to all the time between"
    # A test double that answers any attribute: its answer is no read time.
    assert await _read_time(MagicMock(read_spans=AsyncMock()))(START) is None, "a non-list answer was passed on"
