"""The time the local runner's tests run on: a sleep moves it on, and lets the other tasks run.

A sleep also takes a millisecond of real time. Without it a waiting task spins the clock past another run's timeout
while that run waits on a thread (a file read, a mock's answer), and the test ends as the machine's load decides.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta


@dataclass
class Clock:
    at: datetime = datetime(2026, 12, 28, 10, 0, tzinfo=UTC)

    def now(self) -> datetime:
        return self.at

    async def sleep(self, seconds: float) -> None:
        self.at += timedelta(seconds=seconds)
        await asyncio.sleep(0.001)
