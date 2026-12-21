"""The production scout's ticker, as a test of the real lifespan sees it (#412, #863).

The lifespan starts ``ScoutLoop.start()`` as a task: one tick at once, then one every five minutes, on the same
``scout_runs`` as a test's own loop but on the real job store. A module that drives the scout under the lifespan
stops it, by patching ``ScoutLoop.start`` before the lifespan starts, and pins that with
:func:`production_tickers`.
"""

from __future__ import annotations

import asyncio
from typing import Any


def production_tickers() -> list[asyncio.Task[Any]]:
    """The running tasks whose coroutine is the production ``ScoutLoop.start``: the lifespan's own ticker, unless it
    was stopped before the lifespan started it. A stop applied only after the lifespan started is caught, since its
    task already runs the real ``start``; a fresh call of ``start`` would not tell."""
    return [
        task
        for task in asyncio.all_tasks()
        if getattr(getattr(task.get_coro(), "cr_code", None), "co_qualname", "") == "ScoutLoop.start"
    ]
