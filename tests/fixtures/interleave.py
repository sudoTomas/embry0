"""Start one operation at every point of another, to test what two concurrent writers leave behind.

A point is each statement the operation runs through a :class:`DatabasePool` (on the pool, or on a transaction's
connection) and each commit. :func:`run_at` runs ``main`` and, when it reaches point ``at``, starts ``other`` and gives
it ``wait`` seconds to finish before ``main`` goes on: ``other`` may be blocked on a lock ``main`` holds, and then
finishes after ``main``. :func:`points` lists the points ``main`` passes through, so a test can try each in turn.
:func:`fail_at` makes one point fail instead, as a lost connection or a stopped process would.
"""

from __future__ import annotations

import asyncio
import contextvars
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Any

import pytest

from embry0.storage.database import DatabasePool

Hook = Callable[[str], Awaitable[None]]

_HOOK: contextvars.ContextVar[Hook | None] = contextvars.ContextVar("interleave_hook", default=None)


class _Connection:
    """A transaction's connection that passes each statement through the hook first."""

    def __init__(self, conn: Any, hook: Hook) -> None:
        self._conn, self._hook = conn, hook

    def __getattr__(self, name: str) -> Any:
        return getattr(self._conn, name)

    async def execute(self, query: str, *args: Any, **kwargs: Any) -> Any:
        await self._hook(query)
        return await self._conn.execute(query, *args, **kwargs)

    async def fetch(self, query: str, *args: Any, **kwargs: Any) -> Any:
        await self._hook(query)
        return await self._conn.fetch(query, *args, **kwargs)

    async def fetchrow(self, query: str, *args: Any, **kwargs: Any) -> Any:
        await self._hook(query)
        return await self._conn.fetchrow(query, *args, **kwargs)

    async def fetchval(self, query: str, *args: Any, **kwargs: Any) -> Any:
        await self._hook(query)
        return await self._conn.fetchval(query, *args, **kwargs)


def instrument(monkeypatch: pytest.MonkeyPatch, db: DatabasePool) -> None:
    """Make ``db`` report each statement and commit to the hook :func:`run_at` sets (nothing outside it)."""
    real_transaction = db.transaction

    @asynccontextmanager
    async def transaction() -> AsyncIterator[Any]:
        hook = _HOOK.get()
        async with real_transaction() as conn:
            yield _Connection(conn, hook) if hook is not None else conn
        if hook is not None:
            await hook("COMMIT")

    monkeypatch.setattr(db, "transaction", transaction)
    for name in ("execute", "fetch", "fetchrow", "fetchval"):
        real = getattr(db, name)

        def reporting(real: Any = real) -> Any:
            async def statement(query: str, *args: Any) -> Any:
                hook = _HOOK.get()
                if hook is not None:
                    await hook(query)
                return await real(query, *args)

            return statement

        monkeypatch.setattr(db, name, reporting())


class _At:
    def __init__(self, at: int, other: Callable[[], Awaitable[Any]], wait: float) -> None:
        self.at, self.other, self.wait = at, other, wait
        self.points: list[str] = []
        self.task: asyncio.Task[Any] | None = None

    async def _other(self) -> Any:
        _HOOK.set(None)  # the other operation's own statements are not points
        return await self.other()

    async def __call__(self, query: str) -> None:
        here = len(self.points)
        self.points.append(" ".join(query.split()[:4])[:60])
        if here == self.at and self.task is None:
            self.task = asyncio.ensure_future(self._other())
            await asyncio.wait({self.task}, timeout=self.wait)


async def _outcome(awaitable: Awaitable[Any], timeout: float) -> Any:
    try:
        return await asyncio.wait_for(awaitable, timeout)
    except Exception as exc:  # noqa: BLE001 - the outcome is what the test compares, an error included
        return exc


async def run_at(
    main: Callable[[], Awaitable[Any]], at: int, other: Callable[[], Awaitable[Any]], *, wait: float = 1.0
) -> tuple[Any, Any]:
    """``main``'s outcome and ``other``'s, ``other`` started at point ``at`` of ``main`` (or not at all, past its
    last point: None). An exception either raises is its outcome."""
    hook = _At(at, other, wait)
    token = _HOOK.set(hook)
    try:
        got = await _outcome(main(), 60)
    finally:
        _HOOK.reset(token)
    return got, (await _outcome(hook.task, 60) if hook.task is not None else None)


async def points(main: Callable[[], Awaitable[Any]]) -> list[str]:
    """The points ``main`` passes through, each named by the start of its statement."""

    async def nothing() -> None:
        return None

    hook = _At(-1, nothing, 0)
    token = _HOOK.set(hook)
    try:
        await main()
    finally:
        _HOOK.reset(token)
    return hook.points


class _Fail:
    def __init__(self, at: int, error: Exception) -> None:
        self.at, self.error, self.seen = at, error, 0

    async def __call__(self, query: str) -> None:
        here = self.seen
        self.seen += 1
        if here == self.at:
            raise self.error


async def fail_at(main: Callable[[], Awaitable[Any]], at: int, error: Exception) -> Any:
    """``main``'s outcome when its point ``at`` raises ``error``: before that statement runs, or just after that
    commit, so what was committed before stays and nothing after it happens."""
    token = _HOOK.set(_Fail(at, error))
    try:
        return await _outcome(main(), 60)
    finally:
        _HOOK.reset(token)
