"""The time a tick records, and confirm-healed reading only that time as observed (#841).

Real repositories on Postgres. A tick that writes its window's lines to the
signature memory says which time that covers (``watcher_runs.recorded_from``,
``recorded_to``), and the sweep counts a case's silence only over it. The pure
half is ``test_confirm_recorded_time.py``.
"""

from __future__ import annotations

import inspect
import json
import re
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
import structlog.testing

from embry0.services.healing.confirm_sweep import ConfirmHealedSweep
from embry0.services.healing.lifecycle import ResolutionPath
from embry0.services.healing.service import HealingCaseService, TrackerRef
from embry0.services.log_signatures import LogCluster, normalize_line, signature_id
from embry0.services.watcher import WatcherService
from embry0.storage.database import DatabasePool
from embry0.storage.repositories.healing_cases import HealingCasesRepository
from embry0.storage.repositories.log_signatures import LogSignaturesRepository
from embry0.storage.repositories.watcher_runs import WatcherRunsRepository
from tests.unit.services.healing.watcher_harness import _as_entries, build_watcher

pytestmark = pytest.mark.requires_postgres

REPO = "owner/repo"
HOUR = timedelta(hours=1)
LINE = "ERROR c.e.orders.OrderSync : order export failed: upstream answered 503"
QUIET = "NO_ISSUE\nRATIONALE: known"


def _margin() -> timedelta:
    from embry0.services import watcher

    margin = getattr(watcher, "_RECORDED_MARGIN", None)
    assert isinstance(margin, timedelta) and margin > timedelta(0), (
        "a tick claims its window up to its own clock: a line that reaches Loki late reads as silence"
    )
    return margin


_MATCHER = re.compile(r'\s*([A-Za-z_]\w*)\s*=\s*"((?:[^"\\]|\\.)*)"\s*,?')
_FILTER = re.compile(r'\s*(\|=|!=|\|~|!~)\s*("(?:[^"\\]|\\.)*")')
_COUNT = re.compile(r"sum by \((\w+)\) \(count_over_time\((.*) \[(\d+)s\]\)\)", re.S)
#: The first design's count: one total of the selector's lines over the window, at its end.
_TOTAL = re.compile(r"sum\(count_over_time\((.*)\[(\d+)s\]\)\)", re.S)


def _keeps(logql: str) -> Any:
    """What a LogQL log query keeps, as Loki would read it: equality matchers and line filters (all these tests use)."""
    text = logql.strip()
    selector, rest = text[1 : text.index("}")], text[text.index("}") + 1 :]
    matchers = [(m.group(1), json.loads(f'"{m.group(2)}"')) for m in _MATCHER.finditer(selector)]
    filters, pos = [], 0
    while rest[pos:].strip():
        m = _FILTER.match(rest, pos)
        assert m, f"the stub cannot read {rest[pos:]!r}"
        filters.append((m.group(1), json.loads(m.group(2))))
        pos = m.end()

    def keeps(labels: dict[str, str], line: str) -> bool:
        if any(labels.get(name) != value for name, value in matchers):
            return False
        for op, value in filters:
            if (op == "|=" and value not in line) or (op == "!=" and value in line):
                return False
            if (op == "|~" and not re.search(value, line)) or (op == "!~" and re.search(value, line)):
                return False
        return True

    return keeps


def _json(body: Any) -> httpx.Response:
    """A JSON answer, any lone surrogate escaped as JSON allows (``httpx``'s own encoder refuses one)."""
    return httpx.Response(200, content=json.dumps(body).encode(), headers={"content-type": "application/json"})


class _Loki:
    """A Loki that holds lines and answers the watcher's two questions from them, by time, stream and line filter:
    the window's matching lines (newest first, capped) and the count of lines per service and bucket. ``down``:
    it answers neither."""

    def __init__(self, *, down: bool = False) -> None:
        self.lines: list[tuple[int, dict[str, str], str]] = []
        self.asked: list[dict[str, str]] = []
        self.down = down

    def log(self, at: datetime, line: str = "INFO OrderSync: exported 12 orders", service: str = "orders") -> None:
        self.lines.append((int(at.timestamp() * 1e9), {"compose_project": "x", "container_name": service}, line))

    def counts(self) -> list[dict[str, str]]:
        return [asked for asked in self.asked if "count_over_time" in asked["query"]]

    def handle(self, request: httpx.Request) -> httpx.Response:
        params = dict(request.url.params)
        self.asked.append(params)
        if self.down:
            return httpx.Response(503, text="unavailable")
        total = _TOTAL.fullmatch(params["query"])
        if total is not None:
            keeps, at, width = _keeps(total.group(1)), int(params["time"]), int(total.group(2)) * 10**9
            n = sum(1 for ts, labels, line in self.lines if at - width < ts <= at and keeps(labels, line))
            result = [{"metric": {}, "value": [at / 1e9, str(n)]}] if n else []
            return _json({"status": "success", "data": {"resultType": "vector", "result": result}})
        start, end = int(params["start"]), int(params["end"])
        count = _COUNT.fullmatch(params["query"])
        if count is not None:
            label, keeps, width = count.group(1), _keeps(count.group(2)), int(count.group(3)) * 10**9
            per: dict[str, dict[int, int]] = {}
            for at in range(start, end + 1, int(params["step"]) * 10**9):
                for ts, labels, line in self.lines:
                    if at - width < ts <= at and keeps(labels, line):
                        points = per.setdefault(labels.get(label, ""), {})
                        points[at] = points.get(at, 0) + 1
            result = [
                {
                    "metric": {label: name} if name else {},
                    "values": [[at / 1e9, str(n)] for at, n in sorted(pts.items())],
                }
                for name, pts in per.items()
            ]
            return _json({"status": "success", "data": {"resultType": "matrix", "result": result}})
        keeps = _keeps(params["query"])
        hits = sorted(((ts, lb, ln) for ts, lb, ln in self.lines if start <= ts < end and keeps(lb, ln)), reverse=True)
        streams: dict[str, dict[str, Any]] = {}
        for ts, labels, line in hits[: int(params["limit"])]:
            key = json.dumps(labels, sort_keys=True)
            streams.setdefault(key, {"stream": labels, "values": []})["values"].append([str(ts), line])
        return _json({"status": "success", "data": {"resultType": "streams", "result": list(streams.values())}})

    def client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(self.handle))


#: The stack's LogQL in the tests that read Loki for real: its errors only, so an INFO line is not a matching one.
ERRORS = '{compose_project="x"} |~ "ERROR"'


def _reading(db: DatabasePool, loki: _Loki, **config: Any) -> WatcherService:
    """A watcher whose ticks read ``loki`` for real: the window's lines and the count."""
    svc, _, _ = build_watcher(db, repo=REPO, deliverables=[], watcher_logql=ERRORS, **config)
    svc._fetch_log_entries = WatcherService._fetch_log_entries.__get__(svc)  # type: ignore[method-assign]
    svc._http = loki.client()
    return svc


async def _live(db: DatabasePool) -> dict[str, list[tuple[datetime, datetime]]]:
    """Each service's live time, as the ticks wrote it, earliest first."""
    found = await db.fetchval("SELECT to_regclass('watcher_live_spans') IS NOT NULL")
    assert found, "a tick has nowhere to keep the time it saw each service log"
    live: dict[str, list[tuple[datetime, datetime]]] = {}
    for row in await db.fetch("SELECT service, live_from, live_to FROM watcher_live_spans ORDER BY live_from"):
        live.setdefault(row["service"], []).append((row["live_from"], row["live_to"]))
    return live


def _clock(monkeypatch: pytest.MonkeyPatch, at: datetime) -> dict[str, datetime]:
    """The watcher's clock, set per tick: ``clock["at"]``."""
    from embry0.services import watcher as watcher_module

    clock = {"at": at}

    class _Now(datetime):
        @classmethod
        def now(cls, tz: Any = None) -> datetime:  # type: ignore[override]
            return clock["at"]

    monkeypatch.setattr(watcher_module, "datetime", _Now)
    return clock


async def _flag_kept(db: DatabasePool) -> None:
    found = await db.fetchval(
        "SELECT count(*) FROM information_schema.columns "
        "WHERE table_name = 'watcher_runs' AND column_name = 'lines_unrecorded'"
    )
    assert found, "a run cannot say it fetched lines it could not keep"


async def _sightings_kept(db: DatabasePool) -> None:
    found = await db.fetchval("SELECT to_regclass('watcher_quiet_sightings') IS NOT NULL")
    assert found, "a quiet window's sightings have nowhere to be kept: its lines are lost unwritten"


def _kept_for() -> timedelta:
    from embry0.services.healing import confirm

    kept = getattr(confirm, "KEPT_FOR", None)
    assert kept is not None, "nothing bounds how long what a tick saw outside the memory is kept"
    return kept


def _buckets(start: datetime, end: datetime) -> list[datetime]:
    from embry0.services import log_liveness

    bucket_ends = getattr(log_liveness, "bucket_ends", None)
    assert bucket_ends is not None, "the liveness count is one total over the window: one line claims all of it"
    return list(bucket_ends(start, end))


def _spans_reader(runs: WatcherRunsRepository) -> Any:
    reader = getattr(runs, "recorded_spans", None)
    assert reader is not None, "the watcher's runs cannot say which time a tick recorded"
    return reader


async def _run(
    db: DatabasePool, *, start: datetime, end: datetime, recorded: tuple[datetime, datetime] | None, repo: str = REPO
) -> None:
    extra: dict[str, Any] = {}
    if recorded is not None:
        assert "recorded_from" in inspect.signature(WatcherRunsRepository.create).parameters, (
            "a watcher run cannot record which time its tick wrote to the signature memory"
        )
        extra = {"recorded_from": recorded[0], "recorded_to": recorded[1]}
    await WatcherRunsRepository(db).create(window_start=start, window_end=end, action="no_change", repo=repo, **extra)


async def _rows(db: DatabasePool) -> list[dict[str, Any]]:
    columns = {
        r["column_name"]
        for r in await db.fetch("SELECT column_name FROM information_schema.columns WHERE table_name = 'watcher_runs'")
    }
    assert {"recorded_from", "recorded_to"} <= columns, "a watcher run has nowhere to keep the time its tick recorded"
    return [
        dict(r)
        for r in await db.fetch(
            "SELECT action, window_start, window_end, recorded_from, recorded_to FROM watcher_runs "
            "ORDER BY created_at, id"
        )
    ]


# ---- the runs repository ---------------------------------------------------


async def test_a_stack_s_recorded_time_is_its_ticks_spans_merged_and_cut_to_the_bounds(
    db_with_migrations: DatabasePool,
) -> None:
    db = db_with_migrations
    at = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
    hour = timedelta(hours=1)
    await _run(db, start=at - 6 * hour, end=at - 4 * hour, recorded=(at - 6 * hour, at - 4 * hour))
    # Re-read the same window and more: overlaps the first.
    await _run(db, start=at - 5 * hour, end=at - 3 * hour, recorded=(at - 5 * hour, at - 3 * hour))
    # A gap: a window clamped to the look-back.
    await _run(db, start=at - 2 * hour, end=at - hour, recorded=(at - 2 * hour, at - hour))
    # A quiet tick recorded nothing.
    await _run(db, start=at - hour, end=at, recorded=None)
    # Another stack's time is not this one's.
    await _run(db, start=at - hour, end=at, recorded=(at - hour, at), repo="other/repo")

    recorded = await _spans_reader(WatcherRunsRepository(db))(repo=REPO, since=at - 5.5 * hour, until=at)
    assert hasattr(recorded, "windows"), "recorded time cannot tell a window's lines from a service seen logging"
    assert recorded.windows == [(at - 5.5 * hour, at - 3 * hour), (at - 2 * hour, at - hour)], recorded
    assert (await _spans_reader(WatcherRunsRepository(db))(repo=REPO, since=at, until=at)).windows == []


async def test_a_stack_s_live_time_is_kept_per_service_merged_and_cut_to_the_bounds(
    db_with_migrations: DatabasePool,
) -> None:
    db = db_with_migrations
    runs = WatcherRunsRepository(db)
    assert "live_spans" in inspect.signature(runs.create).parameters, "a run cannot carry the time it saw a service log"
    at = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
    hour = timedelta(hours=1)

    async def tick(live: dict[str, tuple[datetime, datetime]], repo: str = REPO) -> None:
        await runs.create(window_start=at - 6 * hour, window_end=at, action="skipped_quiet", repo=repo, live_spans=live)

    await tick({"orders": (at - 5 * hour, at - 3 * hour), "postgres": (at - 5 * hour, at)})
    # Read again by a later quiet tick: overlaps the first.
    await tick({"orders": (at - 4 * hour, at - 2 * hour)})
    await tick({"orders": (at - hour, at)})
    # Another stack's services are not this one's.
    await tick({"orders": (at - 6 * hour, at), "worker": (at - 6 * hour, at)}, repo="other/repo")

    recorded = await runs.recorded_spans(repo=REPO, since=at - 4.5 * hour, until=at - 0.5 * hour)
    assert recorded.windows == [], recorded
    assert recorded.live == {
        "orders": [(at - 4.5 * hour, at - 2 * hour), (at - hour, at - 0.5 * hour)],
        "postgres": [(at - 4.5 * hour, at - 0.5 * hour)],
    }, recorded.live


async def test_a_run_given_half_a_span_keeps_its_row_and_claims_no_time(db_with_migrations: DatabasePool) -> None:
    """The run row is the tick's last write (#347): a span that cannot be one must not cost it."""
    at = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
    runs = WatcherRunsRepository(db_with_migrations)
    assert "recorded_from" in inspect.signature(runs.create).parameters, "a run cannot carry its recorded time"
    await runs.create(
        window_start=at - timedelta(hours=1), window_end=at, action="no_change", repo=REPO, recorded_from=at
    )
    await runs.create(
        window_start=at - timedelta(hours=1),
        window_end=at,
        action="no_change",
        repo=REPO,
        recorded_from=at,
        recorded_to=at,
    )
    rows = await _rows(db_with_migrations)
    assert len(rows) == 2 and all(r["recorded_from"] is None and r["recorded_to"] is None for r in rows), rows


async def test_a_run_given_a_backwards_live_span_keeps_its_row_and_the_other_services(
    db_with_migrations: DatabasePool,
) -> None:
    at = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
    runs = WatcherRunsRepository(db_with_migrations)
    assert "live_spans" in inspect.signature(runs.create).parameters, "a run cannot carry the time it saw a service log"
    await runs.create(
        window_start=at - timedelta(hours=1),
        window_end=at,
        action="skipped_quiet",
        repo=REPO,
        live_spans={"orders": (at, at - timedelta(minutes=5)), "worker": (at - timedelta(minutes=5), at)},
    )
    assert len(await _rows(db_with_migrations)) == 1, "a backwards live span cost the run its row"
    assert await _live(db_with_migrations) == {"worker": [(at - timedelta(minutes=5), at)]}, (
        "a live span that runs backwards was kept, or cost the other services theirs"
    )


# ---- what a tick records ---------------------------------------------------


async def test_a_tick_that_records_its_window_says_which_time_it_recorded(db_with_migrations: DatabasePool) -> None:
    svc, _, _ = build_watcher(db_with_migrations, repo=REPO, deliverables=[QUIET])
    now = datetime.now(UTC)
    svc._fetch_log_entries = AsyncMock(  # type: ignore[method-assign]
        return_value=_as_entries([LINE] * 4, base=now - timedelta(minutes=30))
    )
    await svc.run_once()
    [row] = await _rows(db_with_migrations)
    assert row["recorded_from"] == row["window_start"] and row["recorded_to"] == row["window_end"] - _margin(), (
        f"a tick that wrote its window's lines did not say it recorded the window, up to its margin: {row}"
    )


async def test_a_quiet_tick_records_no_time(db_with_migrations: DatabasePool) -> None:
    """Fewer lines than the stack's minimum: nothing is written, and the window is read again next tick."""
    svc, _, _ = build_watcher(db_with_migrations, repo=REPO, deliverables=[])
    svc._fetch_log_entries = AsyncMock(return_value=_as_entries([LINE]))  # type: ignore[method-assign]
    await svc.run_once()
    [row] = await _rows(db_with_migrations)
    assert row["action"] == "skipped_quiet" and row["recorded_from"] is None, f"a quiet tick claimed time: {row}"


@pytest.mark.parametrize("min_log_lines", [0, 3])
async def test_an_empty_window_claims_for_each_service_the_time_it_was_seen_logging(
    db_with_migrations: DatabasePool, min_log_lines: int
) -> None:
    """Nothing matched. Loki saw orders log all through the window and postgres only in its last twenty minutes: each
    claims the buckets it logged in, and nothing claims the window whole. A quiet tick (below the minimum) and a
    stack that asks for none alike, with one count over exactly the time the tick may claim."""
    db = db_with_migrations
    now = datetime.now(UTC)
    loki = _Loki()
    for minute in range(0, 70, 4):
        loki.log(now - timedelta(minutes=minute, seconds=20))
    for minute in range(0, 20, 4):
        loki.log(now - timedelta(minutes=minute, seconds=40), "LOG:  checkpoint starting: time", service="postgres")
    await _reading(db, loki, watcher_min_log_lines=min_log_lines).run_once()
    [row] = await _rows(db)
    assert row["recorded_from"] is None, f"an empty window claimed its time for every service: {row}"
    ends = _buckets(row["window_start"], row["window_end"] - _margin())
    step = ends[0] - ends[1]
    live = await _live(db)
    assert live.get("orders") == [(ends[-1] - step, ends[0])], f"orders logged all through the window: {live}"
    [(start, stop)] = live.get("postgres", [(None, None)])
    assert stop == ends[0] and ends[0] - timedelta(minutes=20) <= start <= ends[0] - timedelta(minutes=10), (
        f"postgres claimed more than the buckets it logged in: {live}"
    )
    [count] = loki.counts()
    assert (count["start"], count["end"], count["step"]) == (
        str(int(ends[-1].timestamp()) * 10**9),
        str(int(ends[0].timestamp()) * 10**9),
        str(int(step.total_seconds())),
    ), f"the count did not cover exactly the time the tick may claim: {count}"


@pytest.mark.parametrize("min_log_lines", [0, 3])
@pytest.mark.parametrize("down", [False, True], ids=["no-line", "no-answer"])
async def test_an_empty_window_claims_nothing_when_no_service_was_seen_logging(
    db_with_migrations: DatabasePool, min_log_lines: int, down: bool
) -> None:
    """Nothing matched, and Loki saw no line at all, or cannot say: a stopped stack or shipper looks the same as a
    quiet one, so the window claims nothing."""
    db = db_with_migrations
    await _reading(db, _Loki(down=down), watcher_min_log_lines=min_log_lines).run_once()
    [row] = await _rows(db)
    assert row["recorded_from"] is None and await _live(db) == {}, f"an empty window claimed time: {row}"


async def test_a_quiet_window_with_a_few_lines_claims_nothing_and_asks_nothing(
    db_with_migrations: DatabasePool,
) -> None:
    """Its lines are not written to the memory until the window fills, so claiming it would read them as silence."""
    db = db_with_migrations
    now = datetime.now(UTC)
    loki = _Loki()
    loki.log(now - timedelta(minutes=10), LINE)
    for minute in range(0, 60, 4):
        loki.log(now - timedelta(minutes=minute, seconds=20))
    out = await _reading(db, loki).run_once()
    [row] = await _rows(db)
    assert out["action"] == "skipped_quiet" and row["recorded_from"] is None and await _live(db) == {}, (
        f"a quiet window whose line was not recorded claimed its time: {row}"
    )
    assert loki.counts() == [], f"a window that matched lines asked Loki for a count it does not use: {loki.counts()}"


async def test_an_empty_window_cut_at_the_line_cap_claims_live_time_only_after_the_cut(
    db_with_migrations: DatabasePool,
) -> None:
    """Loki filled the cap with DEBUG lines the watcher drops, so it kept no line, and the window's older lines were
    never fetched: an error among them is in no memory. The services' live time is claimed from the cut on only."""
    db = db_with_migrations
    now = datetime.now(UTC).replace(microsecond=0)
    debug = "2026-12-01T11:30:00.000Z DEBUG 1 --- [main] c.e.orders.OrderSync : polling for errors"
    loki = _Loki()
    for minute in (10, 20, 30):
        loki.log(now - timedelta(minutes=minute), debug)
    loki.log(now - timedelta(minutes=50), LINE)
    for minute in range(0, 60, 4):
        loki.log(now - timedelta(minutes=minute, seconds=20))
    svc = _reading(db, loki, watcher_max_log_lines=3)
    svc._config.watcher_logql = '{compose_project="x"} |~ "ERROR|DEBUG"'
    out = await svc.run_once()
    assert out["action"] == "skipped_quiet", out
    [(start, _stop)] = (await _live(db))["orders"]
    assert start >= now - timedelta(minutes=30), f"live time claimed from {start}, before Loki's cut at the line cap"


async def test_a_line_in_the_margin_vouches_for_nothing(
    db_with_migrations: DatabasePool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The review's L3: no line in the time the tick may claim, one in the two minutes it may not (the app came back
    just before the tick, at 11:59:50; the tick at 12:01:30 may claim to 11:59:30). The count covers the claimable
    time only, though a bucket of the window's own end would hold that line."""
    db = db_with_migrations
    now = datetime(2026, 12, 1, 12, 1, 30, tzinfo=UTC)
    case_id = await _deployed_case(db, now - timedelta(minutes=55))
    loki = _Loki()
    loki.log(datetime(2026, 12, 1, 11, 59, 50, tzinfo=UTC))
    _clock(monkeypatch, now)
    await _reading(db, loki).run_once()
    await _sweep(db, now + timedelta(minutes=1)).run_once()
    assert await _verdict(db, case_id) == "pending", "a line in the unclaimed margin vouched for the window"
    assert await _live(db) == {}, "a line in the unclaimed margin claimed live time"


async def test_the_watcher_s_own_lines_say_nothing_of_whether_the_stack_logs(db_with_migrations: DatabasePool) -> None:
    """The review's S1, on the stack that watches embry0: the only lines are the last tick's own events and a
    log-query request. Every watcher query leaves them out (#378); so does the count."""
    db = db_with_migrations
    now = datetime.now(UTC).replace(microsecond=0)
    case_id = await _deployed_case(db, now - timedelta(minutes=55), services=("embry0",))
    loki = _Loki()
    for minute in range(0, 60, 4):
        for event in ("watcher_liveness_checked", "watcher_run_recorded"):
            loki.log(now - timedelta(minutes=minute), json.dumps({"event": event, "level": "info"}), service="embry0")
        loki.log(now - timedelta(minutes=minute), 'GET /api/v1/logs/query?q=x HTTP/1.1" 200', service="embry0")
    await _reading(db, loki).run_once()
    await _sweep(db, now + timedelta(minutes=1)).run_once()
    assert await _verdict(db, case_id) == "pending", "the watcher's own lines made the stack read alive"
    assert await _live(db) == {}, "the watcher's own lines claimed live time"


async def test_a_stack_with_clustering_off_claims_no_empty_window(db_with_migrations: DatabasePool) -> None:
    """The review's g1: nothing reaches the signature memory, so a later sighting would never be read. An empty
    window claims nothing either, and Loki is not asked."""
    db = db_with_migrations
    now = datetime.now(UTC)
    loki = _Loki()
    for minute in range(0, 60, 4):
        loki.log(now - timedelta(minutes=minute, seconds=20))
    await _reading(db, loki, log_clustering_mode="off").run_once()
    assert await _live(db) == {} and loki.counts() == [], "a stack that records no window claimed live time"
    await _sightings_kept(db)
    loki.log(now - timedelta(minutes=10), LINE)
    out = await _reading(db, loki, log_clustering_mode="off").run_once()
    assert out["action"] == "skipped_quiet" and out.get("log_lines") == 1, out
    assert await db.fetchval("SELECT count(*) FROM watcher_quiet_sightings") == 0, (
        "a stack with clustering off clustered a quiet window's lines"
    )


async def test_a_stack_whose_logql_has_no_selector_claims_nothing(db_with_migrations: DatabasePool) -> None:
    """With no stream selector to count over, nothing can say the stack logged."""
    db = db_with_migrations
    loki = _Loki()
    svc = _reading(db, loki)
    svc._config.watcher_logql = 'sum(count_over_time({compose_project="x"}[5m]))'
    svc._fetch_log_entries = AsyncMock(return_value=[])  # type: ignore[method-assign]
    await svc.run_once()
    assert await _live(db) == {} and loki.counts() == [], "a LogQL with no selector claimed live time"


@pytest.mark.parametrize("matched", [True, False], ids=["lines", "empty"])
async def test_a_window_shorter_than_the_margin_claims_nothing_and_is_no_error(
    db_with_migrations: DatabasePool, matched: bool
) -> None:
    """A tick a minute after the last one (a run started by hand) reads a window shorter than the margin: the part it
    may claim is empty, so it claims nothing. That is a normal tick, not an invalid span to log as an error."""
    db = db_with_migrations
    now = datetime.now(UTC)
    await _run(db, start=now - timedelta(hours=1), end=now - timedelta(minutes=1), recorded=None)
    svc, _, _ = build_watcher(db, repo=REPO, deliverables=[QUIET] if matched else [])
    entries = _as_entries([LINE] * 4, base=now - timedelta(seconds=30)) if matched else []
    svc._fetch_log_entries = AsyncMock(return_value=entries)  # type: ignore[method-assign]
    loki = _Loki()
    loki.log(now - timedelta(seconds=30))
    svc._http = loki.client()
    with structlog.testing.capture_logs() as logs:
        await svc.run_once()
    row = max(await _rows(db), key=lambda r: r["window_end"])
    assert row["window_end"] - row["window_start"] < _margin(), (
        f"the tick did not start where the last one ended: {row}"
    )
    assert row["recorded_from"] is None and await _live(db) == {}, (
        f"a window shorter than the margin claimed time: {row}"
    )
    invalid = [
        entry
        for entry in logs
        if entry["event"] in ("watcher_run_recorded_span_invalid", "watcher_run_live_span_invalid")
    ]
    assert invalid == [], f"a window shorter than the margin was logged as an invalid span: {invalid}"


async def test_a_tick_with_clustering_off_records_no_time(db_with_migrations: DatabasePool) -> None:
    svc, _, _ = build_watcher(db_with_migrations, repo=REPO, deliverables=[QUIET], log_clustering_mode="off")
    svc._fetch_log_entries = AsyncMock(return_value=_as_entries([LINE] * 4))  # type: ignore[method-assign]
    await svc.run_once()
    [row] = await _rows(db_with_migrations)
    assert row["recorded_from"] is None, f"a tick that wrote nothing to the signature memory claimed time: {row}"


async def test_a_tick_whose_write_failed_records_no_time(db_with_migrations: DatabasePool) -> None:
    svc, _, _ = build_watcher(db_with_migrations, repo=REPO, deliverables=[QUIET])
    svc._signatures.record_window = AsyncMock(side_effect=RuntimeError("disk full"))  # type: ignore[union-attr]
    svc._fetch_log_entries = AsyncMock(return_value=_as_entries([LINE] * 4))  # type: ignore[method-assign]
    await svc.run_once()
    [row] = await _rows(db_with_migrations)
    assert row["recorded_from"] is None, f"a tick whose write failed claimed time: {row}"


async def test_a_window_at_the_line_cap_records_only_from_its_oldest_kept_line(
    db_with_migrations: DatabasePool,
) -> None:
    """Loki answers with the newest lines up to the cap; the window's older lines are never fetched."""
    svc, _, _ = build_watcher(db_with_migrations, repo=REPO, deliverables=[QUIET], watcher_max_log_lines=4)
    oldest = datetime.now(UTC) - timedelta(minutes=20)
    svc._fetch_log_entries = AsyncMock(return_value=_as_entries([LINE] * 4, base=oldest))  # type: ignore[method-assign]
    await svc.run_once()
    [row] = await _rows(db_with_migrations)
    assert row["recorded_from"] == oldest and row["recorded_to"] == row["window_end"] - _margin(), (
        f"a window cut at the line cap claimed the time before its oldest kept line: {row}"
    )


def _loki_window(values: list[tuple[datetime | str, str]]) -> httpx.AsyncClient:
    """A Loki that answers the window's query with ``values`` (a stamp, or text it cannot read as one, and a line)."""

    def stamp(at: datetime | str) -> str:
        return at if isinstance(at, str) else str(int(at.timestamp() * 1e9))

    body = {
        "data": {"result": [{"stream": {"container_name": "orders"}, "values": [[stamp(a), t] for a, t in values]}]}
    }
    return httpx.AsyncClient(transport=httpx.MockTransport(lambda _request: httpx.Response(200, json=body)))


async def test_a_tick_claims_its_window_from_where_loki_cut_it_however_few_lines_it_kept(
    db_with_migrations: DatabasePool,
) -> None:
    """The review's k3: the cap is three; Loki answers with two errors and a DEBUG line it counts against the cap,
    the oldest; the watcher keeps the two errors. The tick claims the window from the DEBUG line, not from its start,
    though its two kept lines are fewer than the cap."""
    svc, _, _ = build_watcher(
        db_with_migrations, repo=REPO, deliverables=[QUIET], watcher_max_log_lines=3, watcher_min_log_lines=1
    )
    now = datetime.now(UTC).replace(microsecond=0)
    debug = "2026-12-01T11:30:00.000Z DEBUG 1 --- [main] c.e.orders.OrderSync : polling for errors"
    svc._fetch_log_entries = WatcherService._fetch_log_entries.__get__(svc)  # type: ignore[method-assign]
    svc._http = _loki_window(
        [(now - timedelta(minutes=10), LINE), (now - timedelta(minutes=20), LINE), (now - timedelta(minutes=30), debug)]
    )
    await svc.run_once()
    [row] = await _rows(db_with_migrations)
    assert row["recorded_from"] == now - timedelta(minutes=30), (
        f"the tick claimed the time before where Loki cut its window: {row}"
    )


async def test_a_window_cut_where_a_stamp_cannot_be_read_claims_nothing(db_with_migrations: DatabasePool) -> None:
    """The review's a2: Loki's answer fills the cap and one of its stamps cannot be read, so where it cut cannot be
    placed: the tick claims nothing rather than the time from its oldest readable line."""
    svc, _, _ = build_watcher(
        db_with_migrations, repo=REPO, deliverables=[QUIET], watcher_max_log_lines=3, watcher_min_log_lines=1
    )
    now = datetime.now(UTC).replace(microsecond=0)
    svc._fetch_log_entries = WatcherService._fetch_log_entries.__get__(svc)  # type: ignore[method-assign]
    svc._http = _loki_window(
        [(now - timedelta(minutes=10), LINE), (now - timedelta(minutes=20), LINE), ("not-a-stamp", LINE)]
    )
    await svc.run_once()
    [row] = await _rows(db_with_migrations)
    assert row["recorded_from"] is None, f"a cut that cannot be placed claimed time: {row}"


async def test_loki_s_cut_counts_the_noise_lines_it_returned(db_with_migrations: DatabasePool) -> None:
    """Loki's limit counts every line it returns; a DEBUG line the watcher then drops still took a place, so the
    window was cut at the oldest line Loki returned, whatever the watcher kept."""
    svc, _, _ = build_watcher(db_with_migrations, repo=REPO, deliverables=[], watcher_max_log_lines=3)
    start = datetime(2026, 12, 1, 11, 0, tzinfo=UTC)
    stamp = lambda minute: str(int((start + timedelta(minutes=minute)).timestamp() * 1e9))  # noqa: E731
    body = {
        "data": {
            "result": [
                {
                    "stream": {"container_name": "orders"},
                    "values": [
                        [stamp(50), LINE],
                        [stamp(40), LINE],
                        [
                            stamp(30),
                            "2026-12-01T11:30:00.000Z DEBUG 1 --- [main] c.e.orders.OrderSync : polling for errors",
                        ],
                    ],
                }
            ]
        }
    }
    svc._http = httpx.AsyncClient(transport=httpx.MockTransport(lambda _request: httpx.Response(200, json=body)))
    svc._fetch_cut_at = None
    entries = await WatcherService._fetch_log_entries(svc, start, start + timedelta(hours=1))
    assert len(entries) == 2, entries
    assert getattr(svc, "_fetch_cut_at", None) == start + timedelta(minutes=30), (
        f"Loki's answer filled the cap and the cut fell at its oldest line, not at {getattr(svc, '_fetch_cut_at', None)}"
    )


async def test_a_fetch_under_the_cap_clears_the_last_fetch_s_cut(db_with_migrations: DatabasePool) -> None:
    """A cut belongs to one fetch: the next window, under the cap, is recorded whole."""
    svc, _, _ = build_watcher(db_with_migrations, repo=REPO, deliverables=[], watcher_max_log_lines=2)
    start = datetime(2026, 12, 1, 11, 0, tzinfo=UTC)
    stamp = lambda minute: str(int((start + timedelta(minutes=minute)).timestamp() * 1e9))  # noqa: E731
    answers = [[[stamp(50), LINE], [stamp(40), LINE]], [[stamp(55), LINE]]]

    def respond(_request: httpx.Request) -> httpx.Response:
        values = answers.pop(0)
        return httpx.Response(
            200, json={"data": {"result": [{"stream": {"container_name": "orders"}, "values": values}]}}
        )

    svc._http = httpx.AsyncClient(transport=httpx.MockTransport(respond))
    await WatcherService._fetch_log_entries(svc, start, start + timedelta(hours=1))
    assert getattr(svc, "_fetch_cut_at", None) == start + timedelta(minutes=40), (
        "the fetch did not note where Loki cut a window at the line cap"
    )
    await WatcherService._fetch_log_entries(svc, start, start + timedelta(hours=1))
    assert svc._fetch_cut_at is None, f"a fetch under the cap kept the last fetch's cut at {svc._fetch_cut_at}"


# ---- end to end ------------------------------------------------------------


def _service(db: DatabasePool) -> HealingCaseService:
    return HealingCaseService(HealingCasesRepository(db))


async def _record(
    db: DatabasePool, *, count: int, first: datetime, last: datetime, services: tuple[str, ...] = ("orders",)
) -> None:
    template = normalize_line(LINE)
    await LogSignaturesRepository(db).record_window(
        [
            LogCluster(
                signature_id=signature_id(template),
                template=template,
                count=count,
                first_seen=first,
                last_seen=last,
                services=list(services),
            )
        ],
        repo=REPO,
        observed_at=first,
    )


async def _deployed_case(
    db: DatabasePool, deploy: datetime, *, per_hour: int = 24, services: tuple[str, ...] = ("orders",)
) -> str:
    template = normalize_line(LINE)
    service = _service(db)
    case = await service.open_case(
        repo=REPO,
        origin="watcher",
        title="Order export fails",
        signature=template,
        signature_id=signature_id(template),
        signature_source="evidence",
        tracker=TrackerRef("linear", "ENG-1", "https://linear.test/ENG-1"),
        at=deploy - timedelta(hours=11),
    )
    case_id = str(case["id"])
    # Ten hourly ticks of ``per_hour`` lines before the fix (from ``services``), each recording its window; the last
    # ended five minutes before it.
    for hour in range(10, 0, -1):
        end = deploy - timedelta(hours=hour - 1, minutes=5)
        await _record(db, count=per_hour, first=end - timedelta(minutes=55), last=end, services=services)
        await _run(db, start=end - timedelta(hours=1), end=end, recorded=(end - timedelta(hours=1), end))
    await service.record_merge(
        case_id, merge_sha="m-1", resolution_path=ResolutionPath.EMBRY0, at=deploy - timedelta(hours=1)
    )
    await service.record_deploy(case_id, sha="d-1", marker_at=deploy)
    return case_id


def _sweep(db: DatabasePool, at: datetime) -> ConfirmHealedSweep:
    assert "recorded_spans" in inspect.signature(ConfirmHealedSweep).parameters, (
        "the sweep cannot be told which time the watcher recorded"
    )
    return ConfirmHealedSweep(
        cases_repo=HealingCasesRepository(db),
        cases_service=_service(db),
        signatures_repo=LogSignaturesRepository(db),
        config=SimpleNamespace(watcher_repo=REPO),
        commenter=AsyncMock(),
        clock=lambda: at,
        recorded_spans=_spans_reader(WatcherRunsRepository(db)),
    )


async def test_a_case_is_not_healed_on_time_the_watcher_had_not_recorded(db_with_migrations: DatabasePool) -> None:
    """#841: swept four hours after the deploy, past the line's window on the clock (about three hours: ten
    episodes in ten hours), with the last window ending five minutes before the deploy, the case waits; the next
    tick records the line firing since the deploy, and the case is not healed. On main it is healed at the first
    sweep, and stays healed."""
    db = db_with_migrations
    deploy = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
    case_id = await _deployed_case(db, deploy)

    await _sweep(db, deploy + timedelta(hours=4)).run_once()
    first = await _service(db).get(case_id)
    assert first is not None and first["healed_verdict"] == "pending", (
        f"judged {first and first['healed_verdict']!r} with no window recorded since the deploy"
    )

    await _record(db, count=90, first=deploy + timedelta(minutes=1), last=deploy + timedelta(hours=3, minutes=55))
    await _run(
        db,
        start=deploy - timedelta(minutes=5),
        end=deploy + timedelta(hours=3, minutes=55),
        recorded=(deploy - timedelta(minutes=5), deploy + timedelta(hours=3, minutes=55)),
    )
    tally = await _sweep(db, deploy + timedelta(hours=4, minutes=20)).run_once()
    later = await _service(db).get(case_id)
    assert later is not None
    verdicts = [e["detail"]["updates"]["healed_verdict"] for e in later["events"] if e["event"] == "verdict_recorded"]
    assert verdicts == ["not_healed"], f"a line recorded firing since the deploy gave the verdicts {verdicts} ({tally})"


async def _verdict(db: DatabasePool, case_id: str) -> str:
    case = await _service(db).get(case_id)
    assert case is not None
    return str(case["healed_verdict"])


async def _verdicts(db: DatabasePool, case_id: str) -> list[str]:
    """Every verdict the sweep recorded for the case, in order (a not_healed one reopens it, and its own field is
    then pending again)."""
    case = await _service(db).get(case_id)
    assert case is not None
    return [e["detail"]["updates"]["healed_verdict"] for e in case["events"] if e["event"] == "verdict_recorded"]


@pytest.mark.parametrize(
    ("logging", "first", "eighth_day"),
    [("orders", "healed", "healed"), (None, "pending", "inconclusive"), ("postgres", "pending", "inconclusive")],
    ids=["its-service-logs", "nothing-logs", "only-a-sibling-logs"],
)
async def test_a_fix_that_silences_its_stack_is_confirmed_while_its_service_logs(
    db_with_migrations: DatabasePool, logging: str | None, first: str, eighth_day: str
) -> None:
    """The reviews' c3 and S2: the case's line came from orders (ten episodes in ten hours, so a window of about three
    hours). After the fix no line matches: the tick four hours on is quiet. Orders logging on: it claims its time, and
    the case is healed once its window has passed in it. Nothing logging (orders or its shipper stopped), or only
    postgres: nothing claims orders' time, the case waits and is inconclusive at eight days."""
    db = db_with_migrations
    now = datetime.now(UTC).replace(microsecond=0)
    deploy = now - timedelta(hours=4)
    case_id = await _deployed_case(db, deploy)
    loki = _Loki()
    for minute in range(0, 250, 4) if logging else ():
        loki.log(now - timedelta(minutes=minute, seconds=20), "INFO checkpoint or export done", service=logging)
    out = await _reading(db, loki).run_once()
    assert out["action"] == "skipped_quiet", out

    await _sweep(db, now + timedelta(minutes=1)).run_once()
    assert await _verdict(db, case_id) == first, f"{logging or 'nothing'} logging after the fix"
    await _sweep(db, deploy + timedelta(days=8)).run_once()
    assert await _verdict(db, case_id) == eighth_day


async def test_one_line_then_nothing_is_not_a_live_stack(db_with_migrations: DatabasePool) -> None:
    """The review's L1: the app logs one startup line a minute after the deploy and dies. A line vouches for its
    bucket at most, under the case's fifteen-minute window."""
    db = db_with_migrations
    now = datetime.now(UTC).replace(microsecond=0)
    deploy = now - timedelta(minutes=55)
    case_id = await _deployed_case(db, deploy)
    loki = _Loki()
    loki.log(deploy + timedelta(minutes=1), "INFO Started OrdersApplication in 4.2 seconds")
    await _reading(db, loki).run_once()
    await _sweep(db, now + timedelta(minutes=1)).run_once()
    assert await _verdict(db, case_id) == "pending", "one line and a dead app read healed"
    [(start, stop)] = (await _live(db))["orders"]
    assert stop - start <= timedelta(minutes=5), f"one line vouched for {stop - start}"


async def test_quiet_ticks_reading_a_grown_window_claim_no_more_around_one_line(
    db_with_migrations: DatabasePool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The review's L2: quiet ticks do not move the window on, so each reads it again from the last analysed end,
    on a grid of its own. Four hourly ticks around one line a minute after the deploy claim at most a bucket on
    either side of it, and the case (about one line an hour, a window of about three hours) is not healed."""
    db = db_with_migrations
    deploy = datetime(2026, 12, 1, 12, 0, 17, tzinfo=UTC)
    case_id = await _deployed_case(db, deploy, per_hour=1)
    loki = _Loki()
    loki.log(deploy + timedelta(minutes=1), "INFO Started OrdersApplication")
    clock = _clock(monkeypatch, deploy)
    svc = _reading(db, loki)
    for hours in (1, 2, 3, 4):
        clock["at"] = deploy + timedelta(hours=hours, minutes=-5 + 7 * hours)
        assert (await svc.run_once())["action"] == "skipped_quiet"
    await _sweep(db, deploy + timedelta(hours=4, minutes=30)).run_once()
    assert await _verdict(db, case_id) == "pending", "four quiet ticks around one line read healed"
    line = deploy + timedelta(minutes=1)
    for start, stop in (await _live(db))["orders"]:
        assert line - timedelta(minutes=5) <= start and stop <= line + timedelta(minutes=5), (
            f"a span {start}..{stop} reaches past a bucket from the one line at {line}"
        )


async def test_a_case_whose_lines_came_from_two_services_needs_both_seen_logging(
    db_with_migrations: DatabasePool,
) -> None:
    """The line came from orders and worker. Worker dead, orders logging: worker's silence is not observed."""
    db = db_with_migrations
    now = datetime.now(UTC).replace(microsecond=0)
    deploy = now - timedelta(minutes=40)
    case_id = await _deployed_case(db, deploy, services=("orders", "worker"))
    loki = _Loki()
    for minute in range(0, 60, 4):
        loki.log(now - timedelta(minutes=minute, seconds=20))
    await _reading(db, loki).run_once()
    await _sweep(db, now + timedelta(minutes=1)).run_once()
    assert await _verdict(db, case_id) == "pending", "one service's logging vouched for the other's silence"


async def test_a_case_whose_services_are_unknown_counts_no_live_time(db_with_migrations: DatabasePool) -> None:
    """A signature that names no service cannot say whose silence the live time is."""
    db = db_with_migrations
    now = datetime.now(UTC).replace(microsecond=0)
    deploy = now - timedelta(minutes=40)
    case_id = await _deployed_case(db, deploy, services=())
    loki = _Loki()
    for minute in range(0, 60, 4):
        loki.log(now - timedelta(minutes=minute, seconds=20))
    await _reading(db, loki).run_once()
    assert (await _live(db)).get("orders"), "the stack's live time was not claimed"
    await _sweep(db, now + timedelta(minutes=1)).run_once()
    assert await _verdict(db, case_id) == "pending", "live time counted for a case that names no service"


async def test_a_case_whose_watcher_stopped_is_inconclusive_not_healed(db_with_migrations: DatabasePool) -> None:
    """Nothing recorded after the deploy for eight days: on main the silence reads healed at the first sweep."""
    db = db_with_migrations
    deploy = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
    case_id = await _deployed_case(db, deploy)

    await _sweep(db, deploy + timedelta(days=7)).run_once()
    waiting = await _service(db).get(case_id)
    assert waiting is not None and waiting["healed_verdict"] == "pending", waiting and waiting["healed_verdict"]

    await _sweep(db, deploy + timedelta(days=8)).run_once()
    case = await _service(db).get(case_id)
    assert case is not None and case["healed_verdict"] == "inconclusive", (
        f"a case whose window the watcher never recorded was judged {case and case['healed_verdict']!r}"
    )


# ---- what a quiet window saw ---------------------------------------------------------------------------------


async def test_a_sighting_in_a_quiet_window_after_the_fix_is_not_weighed_away(
    db_with_migrations: DatabasePool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The review's q1a: the case's line (24 an hour) fires once, ten minutes after the deploy; orders goes on logging.
    Every tick reads that one line, too few to write, until the look-back floor passes it and the windows around it
    are claimed as live. The tick kept the sighting: the case is not healed, at any hour."""
    db = db_with_migrations
    deploy = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
    case_id = await _deployed_case(db, deploy)
    loki = _Loki()
    at = deploy - timedelta(hours=1)
    while at < deploy + timedelta(hours=9):
        loki.log(at)
        at += timedelta(minutes=2)
    loki.log(deploy + timedelta(minutes=10), LINE)
    clock = _clock(monkeypatch, deploy)
    svc = _reading(db, loki, watcher_min_log_lines=5)
    for hour in range(1, 9):
        clock["at"] = deploy + timedelta(hours=hour, minutes=-5)
        assert (await svc.run_once())["action"] == "skipped_quiet"
        await _sweep(db, clock["at"] + timedelta(minutes=1)).run_once()
    verdicts = await _verdicts(db, case_id)
    assert verdicts and "healed" not in verdicts and verdicts[0] == "not_healed", (
        f"a line fired after the fix, in quiet windows only, and the case read {verdicts}"
    )
    assert (await _live(db)).get("orders"), (
        "the windows around the sighting claimed no live time: the test measured nothing"
    )


async def test_a_fault_the_fix_did_not_change_is_not_healed_on_quiet_windows(
    db_with_migrations: DatabasePool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The review's q1c, every row from real ticks: for three days before the deploy another service's error fills
    every window, so each is recorded, and the case's line (orders) fires every eight hours in it. The deploy fixes
    the other error only; the case's line goes on every eight hours, in quiet windows. Never healed."""
    db = db_with_migrations
    deploy = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
    loki = _Loki()
    at = deploy - timedelta(days=3, hours=1)
    while at < deploy + timedelta(days=3, hours=1):
        loki.log(at)
        if at < deploy and int((at - deploy).total_seconds()) % 360 == 0:
            loki.log(at, "ERROR c.e.billing.InvoiceRetry : retry budget exhausted", service="billing")
        at += timedelta(minutes=2)
    for k in [*range(-9, 0), *range(1, 10)]:
        loki.log(deploy + timedelta(hours=8 * k, minutes=20), LINE)
    template = normalize_line(LINE)
    service = _service(db)
    case = await service.open_case(
        repo=REPO,
        origin="watcher",
        title="Order export fails",
        signature=template,
        signature_id=signature_id(template),
        signature_source="evidence",
        tracker=TrackerRef("linear", "ENG-1", "https://linear.test/ENG-1"),
        at=deploy - timedelta(days=3),
    )
    case_id = str(case["id"])
    clock = _clock(monkeypatch, deploy - timedelta(days=3))
    svc, _, _ = build_watcher(
        db, repo=REPO, deliverables=[QUIET] * 200, watcher_logql=ERRORS, watcher_min_log_lines=5, max_open=50
    )
    svc._fetch_log_entries = WatcherService._fetch_log_entries.__get__(svc)  # type: ignore[method-assign]
    svc._http = loki.client()
    for hour in range(-71, 1):
        clock["at"] = deploy + timedelta(hours=hour, minutes=-5)
        await svc.run_once()
    row = await LogSignaturesRepository(db).get(signature_id(template), repo=REPO)
    assert row is not None and row.occurrence_count >= 8, f"the history before the fix was not recorded: {row}"
    await service.record_merge(case_id, merge_sha="m-1", resolution_path=ResolutionPath.EMBRY0, at=deploy - HOUR)
    await service.record_deploy(case_id, sha="d-1", marker_at=deploy)
    for hour in range(1, 73):
        clock["at"] = deploy + timedelta(hours=hour, minutes=-5)
        await svc.run_once()
        await _sweep(db, clock["at"] + timedelta(minutes=1)).run_once()
    verdicts = await _verdicts(db, case_id)
    assert verdicts and "healed" not in verdicts and verdicts[0] == "not_healed", (
        f"a fault firing every eight hours as before the fix read {verdicts}"
    )


async def test_an_unrelated_line_in_a_quiet_window_does_not_hold_back_a_case(
    db_with_migrations: DatabasePool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Another fault's line, five minutes after the deploy, keeps the stack's windows quiet until the look-back
    passes it. It is not the case's: once the windows are empty, orders' live time counts, and the case is healed."""
    db = db_with_migrations
    await _sightings_kept(db)
    deploy = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
    case_id = await _deployed_case(db, deploy)
    loki = _Loki()
    at = deploy - HOUR
    while at < deploy + timedelta(hours=9):
        loki.log(at)
        at += timedelta(minutes=2)
    loki.log(
        deploy + timedelta(minutes=5), "ERROR c.e.billing.InvoiceRetry : retry budget exhausted", service="billing"
    )
    clock = _clock(monkeypatch, deploy)
    svc = _reading(db, loki, watcher_min_log_lines=5)
    for hour in range(1, 9):
        clock["at"] = deploy + timedelta(hours=hour, minutes=-5)
        await svc.run_once()
        await _sweep(db, clock["at"] + timedelta(minutes=1)).run_once()
    verdicts = await _verdicts(db, case_id)
    assert verdicts == ["healed"], f"another fault's quiet line held back a case it is not: {verdicts}"
    templates = [row["template"] for row in await db.fetch("SELECT DISTINCT template FROM watcher_quiet_sightings")]
    assert len(templates) == 1 and "billing" in templates[0], f"the quiet line was not kept as a sighting: {templates}"


@pytest.mark.changes_schema
async def test_a_tick_whose_extra_rows_cannot_be_written_still_leaves_its_row(
    db_with_migrations: DatabasePool,
) -> None:
    """#347, the review's t3: the live time and the sightings are written after the run row, each on its own. A
    database that refuses them (here: the tables are missing) costs them, never the row."""
    db = db_with_migrations
    await db.execute("DROP TABLE watcher_live_spans")
    await db.execute("DROP TABLE IF EXISTS watcher_quiet_sightings")
    now = datetime.now(UTC)
    loki = _Loki()
    for minute in range(0, 60, 2):
        loki.log(now - timedelta(minutes=minute, seconds=20))

    async def tick() -> dict[str, Any]:
        try:
            return await _reading(db, loki).run_once()
        except Exception as exc:  # noqa: BLE001 - the row is what matters
            pytest.fail(f"a tick whose live time or sightings could not be written lost its row: {exc!r}")

    out = await tick()
    assert out["action"] == "skipped_quiet", out
    loki.log(now - timedelta(minutes=30), LINE)
    out = await tick()
    assert out["action"] == "skipped_quiet" and out.get("log_lines") == 1, out
    assert len(await _rows(db)) == 2, "a tick whose live time or sightings could not be written lost its row"


async def test_a_run_given_a_service_the_database_refuses_keeps_its_row(db_with_migrations: DatabasePool) -> None:
    """The review's t2: a NUL byte in a service name makes the live time unwritable, not the run."""
    at = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
    runs = WatcherRunsRepository(db_with_migrations)
    try:
        await runs.create(
            window_start=at - HOUR,
            window_end=at,
            action="skipped_quiet",
            repo=REPO,
            live_spans={"or\x00ders": (at - HOUR, at), "worker": (at - HOUR, at)},
        )
    except Exception as exc:  # noqa: BLE001 - the row is what matters
        pytest.fail(f"a refused live span cost the run its row: {exc!r}")
    assert len(await _rows(db_with_migrations)) == 1, "a refused live span cost the run its row"


async def test_live_time_and_sightings_past_what_a_case_can_use_are_forgotten(
    db_with_migrations: DatabasePool,
) -> None:
    """A tick drops its own stack's live time and quiet sightings older than ``KEPT_FOR``; another stack's are its
    own to drop."""
    KEPT_FOR = _kept_for()  # noqa: N806 - the constant, read through a guard
    db = db_with_migrations
    await _sightings_kept(db)
    now = datetime.now(UTC).replace(microsecond=0)
    runs = WatcherRunsRepository(db)
    from embry0.storage.repositories import watcher_runs

    quiet = getattr(watcher_runs, "QuietSighting", None)
    assert quiet is not None, "a quiet window's sightings have nowhere to be kept"
    for repo in (REPO, "other/repo"):
        for age in (KEPT_FOR + HOUR, KEPT_FOR - HOUR):
            await runs.create(
                window_start=now - age - HOUR,
                window_end=now - age,
                action="skipped_quiet",
                repo=repo,
                live_spans={"orders": (now - age - HOUR, now - age)},
                quiet_sightings=[quiet("sig1", "a line", now - age)],
            )
    loki = _Loki()
    await _reading(db, loki).run_once()
    kept = await db.fetch("SELECT repo, live_to FROM watcher_live_spans ORDER BY repo, live_to")
    assert [(r["repo"], now - r["live_to"]) for r in kept] == [
        ("other/repo", KEPT_FOR + HOUR),
        ("other/repo", KEPT_FOR - HOUR),
        (REPO, KEPT_FOR - HOUR),
    ], kept
    seen = await db.fetch("SELECT repo, seen_at FROM watcher_quiet_sightings ORDER BY repo, seen_at")
    assert [(r["repo"], now - r["seen_at"]) for r in seen] == [
        ("other/repo", KEPT_FOR + HOUR),
        ("other/repo", KEPT_FOR - HOUR),
        (REPO, KEPT_FOR - HOUR),
    ], seen


async def test_a_quiet_window_s_line_from_before_the_deploy_is_not_the_fix_failing(
    db_with_migrations: DatabasePool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The first window after the deploy starts before it: the case's last line, two minutes before the deploy, is
    in it, alone. A sighting at its own time, before the deploy, is not the case firing since; orders logging, the
    case is healed."""
    db = db_with_migrations
    await _sightings_kept(db)
    deploy = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
    case_id = await _deployed_case(db, deploy)
    loki = _Loki()
    at = deploy - HOUR
    while at < deploy + timedelta(hours=9):
        loki.log(at)
        at += timedelta(minutes=2)
    loki.log(deploy - timedelta(minutes=2), LINE)
    clock = _clock(monkeypatch, deploy)
    svc = _reading(db, loki, watcher_min_log_lines=5)
    for hour in range(1, 9):
        clock["at"] = deploy + timedelta(hours=hour, minutes=-5)
        await svc.run_once()
        await _sweep(db, clock["at"] + timedelta(minutes=1)).run_once()
    [seen] = await db.fetch("SELECT DISTINCT seen_at FROM watcher_quiet_sightings")
    assert seen["seen_at"] == deploy - timedelta(minutes=2), f"the sighting was not kept at its line's time: {seen}"
    assert await _verdicts(db, case_id) == ["healed"], "a line from before the deploy read as the fix failing"


async def test_a_quiet_line_whose_time_cannot_be_read_counts_as_late_as_it_can_be(
    db_with_migrations: DatabasePool,
) -> None:
    """A sighting with no readable time is taken at the window's end: after the deploy, the case is not healed."""
    from embry0.services.log_signatures import LogEntry

    db = db_with_migrations
    now = datetime.now(UTC).replace(microsecond=0)
    case_id = await _deployed_case(db, now - timedelta(minutes=50))
    loki = _Loki()
    for minute in range(0, 60, 2):
        loki.log(now - timedelta(minutes=minute, seconds=20))
    svc = _reading(db, loki)
    svc._fetch_log_entries = AsyncMock(  # type: ignore[method-assign]
        return_value=[LogEntry(line=LINE, timestamp=None, service="orders")]
    )
    out = await svc.run_once()
    assert out["action"] == "skipped_quiet", out
    await _sweep(db, now + timedelta(minutes=1)).run_once()
    assert await _verdicts(db, case_id) == ["not_healed"], "a sighting with no readable time was weighed away"


async def test_a_stack_s_quiet_sightings_are_read_once_each_at_their_latest(db_with_migrations: DatabasePool) -> None:
    from embry0.storage.repositories import watcher_runs

    quiet = getattr(watcher_runs, "QuietSighting", None)
    assert quiet is not None, "a quiet window's sightings have nowhere to be kept"
    db = db_with_migrations
    runs = WatcherRunsRepository(db)
    at = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
    for minutes, repo in ((10, REPO), (40, REPO), (50, "other/repo"), (-30, REPO), (80, REPO)):
        await runs.create(
            window_start=at - HOUR,
            window_end=at,
            action="skipped_quiet",
            repo=repo,
            quiet_sightings=[quiet("sig1", "a line", at + timedelta(minutes=minutes))],
        )
    recorded = await runs.recorded_spans(repo=REPO, since=at, until=at + HOUR)
    assert recorded.sightings == [quiet("sig1", "a line", at + timedelta(minutes=40))], recorded.sightings


# ---- lines a tick fetched and could not keep ------------------------------------------------------------------

BAD_GLYPH = "ERROR c.e.billing.Pdf : bad glyph \x00 in name"


def _q1a(deploy: datetime, *extra: tuple[datetime, str, str]) -> _Loki:
    """The review's q1a: orders logs every two minutes; the case's line fires once, ten minutes after the deploy."""
    loki = _Loki()
    at = deploy - HOUR
    while at < deploy + timedelta(hours=9):
        loki.log(at)
        at += timedelta(minutes=2)
    loki.log(deploy + timedelta(minutes=10), LINE)
    for when, line, service in extra:
        loki.log(when, line, service=service)
    return loki


async def _hourly(
    db: DatabasePool, svc: WatcherService, clock: dict[str, datetime], deploy: datetime, case_id: str
) -> list[str]:
    for hour in range(1, 9):
        clock["at"] = deploy + timedelta(hours=hour, minutes=-5)
        await svc.run_once()
        await _sweep(db, clock["at"] + timedelta(minutes=1)).run_once()
    return await _verdicts(db, case_id)


async def test_a_nul_byte_in_another_line_of_a_quiet_window_costs_no_sighting(
    db_with_migrations: DatabasePool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The review's e1: billing logs a line with a NUL byte in the case's quiet window. The database refuses NUL;
    every template is stored with it read as U+FFFD, so the case's sighting is kept with the billing one."""
    db = db_with_migrations
    deploy = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
    case_id = await _deployed_case(db, deploy)
    loki = _q1a(deploy, (deploy + timedelta(minutes=12), BAD_GLYPH, "billing"))
    verdicts = await _hourly(
        db, _reading(db, loki, watcher_min_log_lines=5), _clock(monkeypatch, deploy), deploy, case_id
    )
    assert verdicts and verdicts[0] == "not_healed" and "healed" not in verdicts, (
        f"a NUL byte in a neighbour's line lost the case's quiet sighting: {verdicts}"
    )
    templates = [r["template"] for r in await db.fetch("SELECT DISTINCT template FROM watcher_quiet_sightings")]
    assert any("bad glyph � in name" in t for t in templates), f"the NUL line's sighting was not kept: {templates}"


@pytest.mark.changes_schema
async def test_a_case_whose_quiet_sighting_could_not_be_written_counts_no_observed_time(
    db_with_migrations: DatabasePool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The review's e2: every sighting write is refused, reads still work. The run is written flagged and stays so:
    the case's line may be among the lines lost, so the empty windows after it count for nothing. Pending, never
    healed."""
    db = db_with_migrations
    await _sightings_kept(db)
    await db.execute("ALTER TABLE watcher_quiet_sightings ADD CONSTRAINT refuse_all CHECK (false) NOT VALID")
    deploy = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
    case_id = await _deployed_case(db, deploy)
    verdicts = await _hourly(
        db, _reading(db, _q1a(deploy), watcher_min_log_lines=5), _clock(monkeypatch, deploy), deploy, case_id
    )
    assert verdicts == [], f"a sighting the database refused, then empty windows, read {verdicts}"
    assert (await _live(db)).get("orders"), "the windows after the line claimed no live time: the test measured nothing"
    flagged = await db.fetchval("SELECT count(*) FROM watcher_runs WHERE lines_unrecorded")
    assert flagged >= 1, "no run says it could not keep its lines"


async def test_a_nul_byte_in_a_full_window_costs_the_case_s_line_nothing(
    db_with_migrations: DatabasePool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The review's e3, the memory's path: a window after the deploy holds four billing lines with a NUL byte and
    the case's line, enough to be written. Every cluster is written, the case's line among them: not healed."""
    db = db_with_migrations
    deploy = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
    case_id = await _deployed_case(db, deploy)
    loki = _q1a(deploy, *((deploy + timedelta(minutes=12 + k), BAD_GLYPH, "billing") for k in range(4)))
    svc, _, _ = build_watcher(
        db, repo=REPO, deliverables=[QUIET] * 50, watcher_logql=ERRORS, watcher_min_log_lines=5, max_open=50
    )
    svc._fetch_log_entries = WatcherService._fetch_log_entries.__get__(svc)  # type: ignore[method-assign]
    svc._http = loki.client()
    verdicts = await _hourly(db, svc, _clock(monkeypatch, deploy), deploy, case_id)
    row = await LogSignaturesRepository(db).get(signature_id(normalize_line(LINE)), repo=REPO)
    assert row is not None and row.last_seen_at == deploy + timedelta(minutes=10), (
        f"the case's line was not written beside the NUL line: {row}"
    )
    assert verdicts and verdicts[0] == "not_healed" and "healed" not in verdicts, verdicts


async def test_a_full_window_whose_lines_could_not_be_written_holds_its_cases_back(
    db_with_migrations: DatabasePool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The memory's write fails for a window after the deploy that holds the case's line; the window moves on and
    the empty windows after it claim live time. The run is flagged, and the case counts no observed time."""
    db = db_with_migrations
    deploy = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
    case_id = await _deployed_case(db, deploy)
    loki = _q1a(
        deploy, *((deploy + timedelta(minutes=12 + k), "ERROR c.e.billing.Pdf : retry", "billing") for k in range(4))
    )
    svc, _, _ = build_watcher(
        db, repo=REPO, deliverables=[QUIET] * 50, watcher_logql=ERRORS, watcher_min_log_lines=5, max_open=50
    )
    svc._fetch_log_entries = WatcherService._fetch_log_entries.__get__(svc)  # type: ignore[method-assign]
    svc._http = loki.client()
    real = svc._signatures.record_window  # type: ignore[union-attr]
    failing = {"once": True}

    async def record_window(clusters: Any, **kwargs: Any) -> int:
        if failing.pop("once", False):
            raise RuntimeError("disk full")
        return await real(clusters, **kwargs)

    svc._signatures.record_window = record_window  # type: ignore[union-attr]
    verdicts = await _hourly(db, svc, _clock(monkeypatch, deploy), deploy, case_id)
    assert verdicts == [], f"a window whose lines could not be written, then empty windows, read {verdicts}"
    assert (await _live(db)).get("orders"), "the windows after it claimed no live time: the test measured nothing"


async def test_a_quiet_window_whose_lines_could_not_be_clustered_holds_its_cases_back(
    db_with_migrations: DatabasePool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Clustering fails on a quiet window holding the case's line: no sighting to keep, so the run is flagged."""
    from embry0.services import watcher as watcher_module

    db = db_with_migrations
    deploy = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
    await _deployed_case(db, deploy)
    real = watcher_module.cluster_entries
    failing = {"once": True}

    def cluster_entries(*args: Any, **kwargs: Any) -> Any:
        if failing.pop("once", False):
            raise RuntimeError("clustering broke")
        return real(*args, **kwargs)

    monkeypatch.setattr(watcher_module, "cluster_entries", cluster_entries)
    await _flag_kept(db)
    clock = _clock(monkeypatch, deploy)
    svc = _reading(db, _q1a(deploy), watcher_min_log_lines=5)
    clock["at"] = deploy + timedelta(minutes=55)
    assert (await svc.run_once())["action"] == "skipped_quiet"
    assert await db.fetchval("SELECT count(*) FROM watcher_runs WHERE lines_unrecorded") == 1, (
        "a quiet window whose lines could not be clustered did not say so"
    )


async def test_a_quiet_window_holding_the_case_s_line_before_and_after_the_deploy_keeps_the_later(
    db_with_migrations: DatabasePool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The review's q2: the case's line three minutes before the deploy and ten after, in one quiet window. Kept at
    the later one: not healed."""
    db = db_with_migrations
    deploy = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
    case_id = await _deployed_case(db, deploy)
    loki = _q1a(deploy, (deploy - timedelta(minutes=3), LINE, "orders"))
    verdicts = await _hourly(
        db, _reading(db, loki, watcher_min_log_lines=5), _clock(monkeypatch, deploy), deploy, case_id
    )
    assert verdicts and verdicts[0] == "not_healed" and "healed" not in verdicts, verdicts


@pytest.mark.changes_schema
async def test_a_run_is_flagged_until_its_sightings_commit(db_with_migrations: DatabasePool) -> None:
    from embry0.storage.repositories import watcher_runs

    quiet = getattr(watcher_runs, "QuietSighting", None)
    assert quiet is not None, "a quiet window's sightings have nowhere to be kept"
    db = db_with_migrations
    columns = {
        r["column_name"]
        for r in await db.fetch("SELECT column_name FROM information_schema.columns WHERE table_name = 'watcher_runs'")
    }
    assert "lines_unrecorded" in columns, "a run cannot say it fetched lines it could not keep"
    runs = WatcherRunsRepository(db)
    at = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
    kept = await runs.create(
        window_start=at - HOUR,
        window_end=at,
        action="skipped_quiet",
        repo=REPO,
        quiet_sightings=[quiet("sig1", "a line", at - timedelta(minutes=5))],
    )
    given = await runs.create(
        window_start=at - HOUR,
        window_end=at + timedelta(minutes=1),
        action="skipped_quiet",
        repo=REPO,
        quiet_sightings=[quiet("sig1", "a line", at - timedelta(minutes=5))],
        lines_unrecorded=True,
    )
    duplicate = await runs.create(
        window_start=at - HOUR,
        window_end=at + timedelta(minutes=2),
        action="skipped_quiet",
        repo="other/repo",
        quiet_sightings=[quiet("sig1", "a line", at - timedelta(minutes=5)), quiet("sig1", "a line", at)],
    )
    flags = {r["id"]: r["lines_unrecorded"] for r in await db.fetch("SELECT id, lines_unrecorded FROM watcher_runs")}
    assert flags == {kept: False, given: True, duplicate: False}, flags
    await db.execute("ALTER TABLE watcher_quiet_sightings ADD CONSTRAINT refuse_all CHECK (false) NOT VALID")
    refused = await runs.create(
        window_start=at - HOUR,
        window_end=at + timedelta(minutes=3),
        action="skipped_quiet",
        repo=REPO,
        quiet_sightings=[quiet("sig2", "another line", at - timedelta(minutes=5))],
    )
    await db.execute("ALTER TABLE watcher_quiet_sightings DROP CONSTRAINT refuse_all")
    await runs.create(
        window_start=at - HOUR,
        window_end=at + timedelta(minutes=10),
        action="error",
        repo="other/repo",
        lines_unrecorded=True,
    )
    assert await db.fetchval("SELECT lines_unrecorded FROM watcher_runs WHERE id = $1", refused), (
        "a run whose sightings were refused does not say so"
    )
    recorded = await runs.recorded_spans(repo=REPO, since=at - HOUR, until=at + HOUR)
    assert recorded.unrecorded_until == at + timedelta(minutes=3), recorded.unrecorded_until
    assert (
        await runs.recorded_spans(repo=REPO, since=at + timedelta(minutes=3), until=at + HOUR)
    ).unrecorded_until is None


async def test_the_stores_take_text_the_database_refuses_as_u_fffd(db_with_migrations: DatabasePool) -> None:
    """Whatever made them, a template, sample or service name with a NUL byte is stored, not refused with the lines
    beside it."""
    from embry0.storage.repositories import watcher_runs

    quiet = getattr(watcher_runs, "QuietSighting", None)
    assert quiet is not None, "a quiet window's sightings have nowhere to be kept"
    db = db_with_migrations
    at = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
    raw = "bad glyph \x00 in name"
    try:
        await LogSignaturesRepository(db).record_window(
            [
                LogCluster(
                    signature_id="sig-nul",
                    template=raw,
                    count=1,
                    first_seen=at,
                    last_seen=at,
                    samples=[raw],
                    services=["bill\x00ing"],
                )
            ],
            repo=REPO,
            observed_at=at,
        )
    except Exception as exc:  # noqa: BLE001 - the refusal is the failure
        pytest.fail(f"the memory refused a line with a NUL byte, and every line written with it: {exc!r}")
    row = await LogSignaturesRepository(db).get("sig-nul", repo=REPO)
    assert row is not None and row.template == "bad glyph � in name", row
    assert row.sample_lines == ["bad glyph � in name"] and row.services == ["bill�ing"], row
    run = await WatcherRunsRepository(db).create(
        window_start=at - HOUR,
        window_end=at,
        action="skipped_quiet",
        repo=REPO,
        quiet_sightings=[quiet("sig-nul", raw, at)],
    )
    stored = await db.fetchval("SELECT template FROM watcher_quiet_sightings WHERE run_id = $1", run)
    assert stored == "bad glyph � in name", f"a sighting's template with a NUL byte was not stored: {stored!r}"


async def test_a_later_tick_that_kept_its_sightings_does_not_clear_an_earlier_one_s_flag(
    db_with_migrations: DatabasePool,
) -> None:
    """The fifth review's f9: run A (an hour after the deploy) could not keep the case's sighting; run B (an hour
    later) kept another line's. B clears its own flag, never A's, and orders' live time after them counts for
    nothing."""
    from embry0.storage.repositories import watcher_runs

    quiet = getattr(watcher_runs, "QuietSighting", None)
    assert quiet is not None, "a quiet window's sightings have nowhere to be kept"
    db = db_with_migrations
    await _flag_kept(db)
    deploy = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
    case_id = await _deployed_case(db, deploy)
    runs = WatcherRunsRepository(db)
    real = runs._insert_many
    refuse = {"sightings": True}

    async def insert_many(statement: str, rows: list[tuple[Any, ...]]) -> None:
        if refuse["sightings"] and "watcher_quiet_sightings" in statement:
            raise RuntimeError("refused")
        await real(statement, rows)

    runs._insert_many = insert_many  # type: ignore[method-assign]
    case_line = normalize_line(LINE)
    await runs.create(
        window_start=deploy - timedelta(minutes=5),
        window_end=deploy + HOUR,
        action="skipped_quiet",
        repo=REPO,
        quiet_sightings=[quiet(signature_id(case_line), case_line, deploy + timedelta(minutes=10))],
    )
    refuse["sightings"] = False
    billing = normalize_line("ERROR c.e.billing.InvoiceRetry : retry budget exhausted")
    await runs.create(
        window_start=deploy - timedelta(minutes=5),
        window_end=deploy + 2 * HOUR,
        action="skipped_quiet",
        repo=REPO,
        quiet_sightings=[quiet(signature_id(billing), billing, deploy + timedelta(minutes=70))],
    )
    at = deploy + 2 * HOUR
    while at < deploy + timedelta(hours=9):
        await runs.create(
            window_start=at,
            window_end=at + HOUR,
            action="skipped_quiet",
            repo=REPO,
            live_spans={"orders": (at, at + HOUR)},
        )
        at += HOUR
    flags = [
        r["lines_unrecorded"] for r in await db.fetch("SELECT lines_unrecorded FROM watcher_runs ORDER BY window_end")
    ]
    await _sweep(db, deploy + timedelta(hours=9)).run_once()
    assert await _verdicts(db, case_id) == [], f"a later tick cleared an earlier tick's flag: {flags}"


@pytest.mark.parametrize("service", ["ord\x00ers", "ord\ud800ers"], ids=["nul", "lone-surrogate"])
async def test_a_service_name_the_database_refuses_still_claims_its_live_time(
    db_with_migrations: DatabasePool, monkeypatch: pytest.MonkeyPatch, service: str
) -> None:
    """The fifth review's f7d: the fix worked, and the case's service label holds a character the database refuses.
    The memory keeps the service, and the live time its name, both read as U+FFFD: they meet, and the case heals."""
    db = db_with_migrations
    deploy = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
    case_id = await _deployed_case(db, deploy, services=(service,))
    loki = _Loki()
    at = deploy - HOUR
    while at < deploy + timedelta(hours=9):
        loki.log(at, service=service)
        at += timedelta(minutes=2)
    verdicts = await _hourly(
        db, _reading(db, loki, watcher_min_log_lines=5), _clock(monkeypatch, deploy), deploy, case_id
    )
    live = {ascii(name): len(spans) for name, spans in (await _live(db)).items()}
    assert verdicts == ["healed"], (
        f"a service named {ascii(service)} claimed no live time it could use: {verdicts}, {live}"
    )


async def test_a_nul_byte_in_an_analysed_window_does_not_stop_its_analysis(
    db_with_migrations: DatabasePool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The fifth review's x1 and x2: a window full enough to analyse holds a line with a NUL byte. The analysis
    job's task carries the window's lines, and the jobs table refuses NUL: every tick of the window errored, and it
    was never analysed. The task is stored with it read as U+FFFD."""
    from embry0.storage.repositories.jobs import JobsRepository

    db = db_with_migrations
    start = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
    loki = _Loki()
    for k in range(5):
        line = BAD_GLYPH if k == 0 else f"ERROR c.e.billing.Pdf : retry {k}"
        loki.log(start + timedelta(minutes=10 + k), line, service="billing")
    svc, _, jobs = build_watcher(
        db, repo=REPO, deliverables=[QUIET] * 5, watcher_logql=ERRORS, watcher_min_log_lines=5, max_open=50
    )
    svc._fetch_log_entries = WatcherService._fetch_log_entries.__get__(svc)  # type: ignore[method-assign]
    svc._http = loki.client()
    scripted = jobs.create
    tasks: list[str] = []

    async def create(**kwargs: Any) -> str:
        tasks.append(kwargs["task"])
        await JobsRepository(db).create(repo=None, task=kwargs["task"], context={"type": "none"})
        return await scripted(**kwargs)

    jobs.create = create  # type: ignore[method-assign]
    clock = _clock(monkeypatch, start + timedelta(minutes=55))
    out = await svc.run_once()
    assert out["action"] == "no_issue", f"the window's analysis did not run: {out['action']} {ascii(out.get('detail'))}"
    assert tasks and "bad glyph � in name" in tasks[0], "the analysis read another task than the window's"
    del clock
