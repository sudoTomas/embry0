"""The time a tick records, and confirm-healed reading only that time as observed (#841).

Real repositories on Postgres. A tick that writes its window's lines to the
signature memory says which time that covers (``watcher_runs.recorded_from``,
``recorded_to``), and the sweep counts a case's silence only over it. The pure
half is ``test_confirm_recorded_time.py``.
"""

from __future__ import annotations

import inspect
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
LINE = "ERROR c.e.orders.OrderSync : order export failed: upstream answered 503"
QUIET = "NO_ISSUE\nRATIONALE: known"


def _margin() -> timedelta:
    from embry0.services import watcher

    margin = getattr(watcher, "_RECORDED_MARGIN", None)
    assert isinstance(margin, timedelta) and margin > timedelta(0), (
        "a tick claims its window up to its own clock: a line that reaches Loki late reads as silence"
    )
    return margin


def _loki_counting(lines: int | None) -> httpx.AsyncClient:
    """A Loki that answers the liveness count with ``lines`` (None: it fails), and records each count asked."""

    asked: list[str] = []

    def answer(request: httpx.Request) -> httpx.Response:
        asked.append(request.url.params.get("query", ""))
        if lines is None:
            return httpx.Response(503, text="unavailable")
        result = [{"metric": {}, "value": [0, str(lines)]}] if lines else []
        return httpx.Response(200, json={"data": {"resultType": "vector", "result": result}})

    client = httpx.AsyncClient(transport=httpx.MockTransport(answer))
    client.asked = asked  # type: ignore[attr-defined]
    return client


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

    spans = await _spans_reader(WatcherRunsRepository(db))(repo=REPO, since=at - 5.5 * hour, until=at)
    assert spans == [(at - 5.5 * hour, at - 3 * hour), (at - 2 * hour, at - hour)], spans
    assert await _spans_reader(WatcherRunsRepository(db))(repo=REPO, since=at, until=at) == []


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
async def test_a_window_with_no_matching_line_claims_its_time_when_the_stack_is_alive(
    db_with_migrations: DatabasePool, min_log_lines: int
) -> None:
    """Nothing matched, and Loki counts lines from the stack's streams in the window: the stack logged, none of it a
    fault, so the memory holds the whole window. A quiet tick (below the minimum) and a stack that asks for none
    alike."""
    deliverables = [QUIET] if min_log_lines == 0 else []
    svc, _, _ = build_watcher(
        db_with_migrations, repo=REPO, deliverables=deliverables, watcher_min_log_lines=min_log_lines
    )
    svc._fetch_log_entries = AsyncMock(return_value=[])  # type: ignore[method-assign]
    svc._http = _loki_counting(12)
    await svc.run_once()
    [row] = await _rows(db_with_migrations)
    assert row["recorded_from"] == row["window_start"] and row["recorded_to"] == row["window_end"] - _margin(), (
        f"an empty window of a stack that logged claimed no time: {row}"
    )
    assert svc._http.asked == ['sum(count_over_time({compose_project="x"}[3600s]))'], (
        f"one count of every line the stack's selector names, over the window: {svc._http.asked}"
    )


@pytest.mark.parametrize("min_log_lines", [0, 3])
@pytest.mark.parametrize("count", [0, None], ids=["no-line", "no-answer"])
async def test_a_window_with_no_matching_line_claims_nothing_when_the_pipeline_may_be_down(
    db_with_migrations: DatabasePool, min_log_lines: int, count: int | None
) -> None:
    """Nothing matched, and Loki counts no line at all from the stack, or cannot say: a stopped stack or shipper
    looks the same as a quiet one, so the window claims nothing. On main a stack with no minimum claimed it."""
    deliverables = [QUIET] if min_log_lines == 0 else []
    svc, _, _ = build_watcher(
        db_with_migrations, repo=REPO, deliverables=deliverables, watcher_min_log_lines=min_log_lines
    )
    svc._fetch_log_entries = AsyncMock(return_value=[])  # type: ignore[method-assign]
    svc._http = _loki_counting(count)
    await svc.run_once()
    [row] = await _rows(db_with_migrations)
    assert row["recorded_from"] is None, f"an empty window claimed time with no sign the stack was logging: {row}"


async def test_a_quiet_window_with_a_few_lines_claims_nothing_even_when_alive(db_with_migrations: DatabasePool) -> None:
    """Its lines are not written to the memory until the window fills, so claiming it would read them as silence."""
    svc, _, _ = build_watcher(db_with_migrations, repo=REPO, deliverables=[])
    svc._fetch_log_entries = AsyncMock(return_value=_as_entries([LINE]))  # type: ignore[method-assign]
    svc._http = _loki_counting(500)
    await svc.run_once()
    [row] = await _rows(db_with_migrations)
    assert row["action"] == "skipped_quiet" and row["recorded_from"] is None, (
        f"a quiet window whose line was not recorded claimed its time: {row}"
    )
    assert svc._http.asked == [], (
        f"a window that matched lines asked Loki for a count it does not use: {svc._http.asked}"
    )


@pytest.mark.parametrize("matched", [True, False], ids=["lines", "empty-and-alive"])
async def test_a_window_shorter_than_the_margin_claims_nothing_and_is_no_error(
    db_with_migrations: DatabasePool, matched: bool
) -> None:
    """A tick a minute after the last one (a run started by hand) reads a window shorter than the margin: the part it
    may claim is empty, so it claims nothing. That is a normal tick, not an invalid span to log as an error."""
    now = datetime.now(UTC)
    await _run(db_with_migrations, start=now - timedelta(hours=1), end=now - timedelta(minutes=1), recorded=None)
    svc, _, _ = build_watcher(db_with_migrations, repo=REPO, deliverables=[QUIET] if matched else [])
    entries = _as_entries([LINE] * 4, base=now - timedelta(seconds=30)) if matched else []
    svc._fetch_log_entries = AsyncMock(return_value=entries)  # type: ignore[method-assign]
    svc._http = _loki_counting(12)
    with structlog.testing.capture_logs() as logs:
        await svc.run_once()
    row = max(await _rows(db_with_migrations), key=lambda r: r["window_end"])
    assert row["window_end"] - row["window_start"] < _margin(), (
        f"the tick did not start where the last one ended: {row}"
    )
    assert row["recorded_from"] is None and row["recorded_to"] is None, (
        f"a window shorter than the margin claimed time: {row}"
    )
    invalid = [entry for entry in logs if entry["event"] == "watcher_run_recorded_span_invalid"]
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


async def _record(db: DatabasePool, *, count: int, first: datetime, last: datetime) -> None:
    template = normalize_line(LINE)
    await LogSignaturesRepository(db).record_window(
        [
            LogCluster(
                signature_id=signature_id(template), template=template, count=count, first_seen=first, last_seen=last
            )
        ],
        repo=REPO,
        observed_at=first,
    )


async def _deployed_case(db: DatabasePool, deploy: datetime) -> str:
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
    # Ten hourly ticks of 24 lines before the fix, each recording its window; the last ended five minutes before it.
    for hour in range(10, 0, -1):
        end = deploy - timedelta(hours=hour - 1, minutes=5)
        await _record(db, count=24, first=end - timedelta(minutes=55), last=end)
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
    """#841: swept twenty minutes after the deploy, with the last window ending five minutes before it, the case
    waits; the next tick records the line firing since the deploy, and the case is not healed. On main it is
    healed at the first sweep, and stays healed."""
    db = db_with_migrations
    deploy = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
    case_id = await _deployed_case(db, deploy)

    await _sweep(db, deploy + timedelta(minutes=20)).run_once()
    first = await _service(db).get(case_id)
    assert first is not None and first["healed_verdict"] == "pending", (
        f"judged {first and first['healed_verdict']!r} with no window recorded since the deploy"
    )

    await _record(db, count=22, first=deploy + timedelta(minutes=1), last=deploy + timedelta(minutes=55))
    await _run(
        db,
        start=deploy - timedelta(minutes=5),
        end=deploy + timedelta(minutes=55),
        recorded=(deploy - timedelta(minutes=5), deploy + timedelta(minutes=55)),
    )
    tally = await _sweep(db, deploy + timedelta(minutes=80)).run_once()
    later = await _service(db).get(case_id)
    assert later is not None
    verdicts = [e["detail"]["updates"]["healed_verdict"] for e in later["events"] if e["event"] == "verdict_recorded"]
    assert verdicts == ["not_healed"], f"a line recorded firing since the deploy gave the verdicts {verdicts} ({tally})"


@pytest.mark.parametrize(("count", "first", "eighth_day"), [(40, "healed", "healed"), (0, "pending", "inconclusive")])
async def test_a_fix_that_silences_its_stack_is_confirmed_while_the_stack_is_alive(
    db_with_migrations: DatabasePool, count: int, first: str, eighth_day: str
) -> None:
    """The review's c3: the stack's only error line is the case's (24 an hour). After the fix the stack matches
    nothing: every tick is quiet. Loki counts other lines from it, so those ticks claim their windows, and the case is
    healed once its window has passed in them. Loki counting none (the stack or its shipper stopped) claims nothing:
    the case waits, and is inconclusive at eight days. Before the liveness check both read as the second."""
    db = db_with_migrations
    now = datetime.now(UTC).replace(microsecond=0)
    deploy = now - timedelta(minutes=30)
    case_id = await _deployed_case(db, deploy)
    svc, _, _ = build_watcher(db, repo=REPO, deliverables=[])
    svc._fetch_log_entries = AsyncMock(return_value=[])  # type: ignore[method-assign]
    svc._http = _loki_counting(count)
    out = await svc.run_once()
    assert out["action"] == "skipped_quiet", out

    await _sweep(db, now + timedelta(minutes=1)).run_once()
    case = await _service(db).get(case_id)
    assert case is not None and case["healed_verdict"] == first, (
        f"a silenced stack whose Loki counts {count} lines gave {case and case['healed_verdict']!r} after the fix"
    )
    await _sweep(db, deploy + timedelta(days=8)).run_once()
    case = await _service(db).get(case_id)
    assert case is not None and case["healed_verdict"] == eighth_day, case and case["healed_verdict"]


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
