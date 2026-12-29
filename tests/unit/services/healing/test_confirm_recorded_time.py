"""Confirm-healed counts a case's silence only over time the watcher recorded (#841).

The sweep read a case's silence from the signature memory, but measured it
from the deploy to its own clock. The memory is only as fresh as the last
window a tick recorded, an hour behind at most with the default interval, and
has gaps: a window clamped to the look-back, the part of a window Loki cut at
the line cap. So a case whose line fired in time no tick had recorded yet read
as healed, and the verdict stood when the next tick recorded the line.

Pure arithmetic and a sweep on fakes; the database half is
``test_confirm_recorded_time_db.py``.
"""

from __future__ import annotations

import inspect
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from embry0.services.healing import confirm, confirm_sweep
from embry0.services.healing.confirm import MAX_WINDOW, Readiness, judge, plan_verification
from embry0.services.healing.confirm_sweep import ConfirmHealedSweep
from embry0.services.healing.lifecycle import Verdict
from embry0.storage.repositories.log_signatures import SignatureRow

NOW = datetime(2026, 1, 15, 12, 0, tzinfo=UTC)
HOUR = timedelta(hours=1)


def _observed_plan(**kwargs: Any) -> Any:
    assert "observed" in inspect.signature(plan_verification).parameters, (
        "plan_verification cannot be told how much of the time since the deploy the watcher recorded: "
        "a window is measured in clock time, so a silence nobody looked at counts"
    )
    return plan_verification(**kwargs)


def _unobserved_after() -> timedelta:
    after = getattr(confirm, "UNOBSERVED_AFTER", None)
    assert isinstance(after, timedelta), "there is no bound on how long a case waits for its window to be recorded"
    return after


def _recorded_within() -> Any:
    measure = getattr(confirm_sweep, "recorded_within", None)
    assert measure is not None, "the sweep has no way to measure the time a stack's watcher recorded"
    return measure


# ---- the plan --------------------------------------------------------------


def test_a_window_the_watcher_has_not_recorded_is_not_complete() -> None:
    """24 an hour gives a 15-minute window. Twenty minutes after the deploy, with nothing recorded since it, the
    case is too early: on main it is ready, and its silence reads as healed."""
    plan = _observed_plan(
        deployed_at=NOW - timedelta(minutes=20), now=NOW, prior_rate_per_hour=24.0, observed=timedelta(0)
    )
    assert plan.readiness is Readiness.TOO_EARLY, (
        f"a 15-minute window with no recorded minute since the deploy was {plan.readiness.value}"
    )


def test_a_window_is_complete_once_that_much_recorded_time_has_passed() -> None:
    plan = _observed_plan(
        deployed_at=NOW - timedelta(minutes=50), now=NOW, prior_rate_per_hour=24.0, observed=timedelta(minutes=15)
    )
    assert plan.readiness is Readiness.READY, f"15 recorded minutes of a 15-minute window read {plan.readiness}"


def test_recorded_time_never_counts_past_the_clock() -> None:
    plan = _observed_plan(
        deployed_at=NOW - timedelta(minutes=10), now=NOW, prior_rate_per_hour=24.0, observed=timedelta(hours=3)
    )
    assert plan.observed == timedelta(minutes=10), f"recorded time past the deploy's age was counted: {plan.observed}"
    assert plan.readiness is Readiness.TOO_EARLY


def test_a_case_not_observed_for_its_window_is_inconclusive_once_it_has_waited_long_enough() -> None:
    """A stack whose watcher stopped must not hold its cases pending for good, nor have them read healed."""
    after = _unobserved_after()
    assert after > MAX_WINDOW, f"{after} leaves the longest window no room for a late tick"
    waited = _observed_plan(deployed_at=NOW - after, now=NOW, prior_rate_per_hour=None, observed=timedelta(days=3))
    assert waited.readiness.value == "unobserved", f"{after} after the deploy with 3 of 7 days recorded: {waited}"
    verdict = judge(
        signature_id="sig1",
        repo="owner/repo",
        seen_since_deploy=False,
        occurrences_after_at_least=0,
        prior_rate_per_hour=None,
        plan=waited,
        deployed_at=NOW - after,
    )
    assert verdict.verdict is Verdict.INCONCLUSIVE, f"a window never recorded was judged {verdict.verdict.value}"
    assert verdict.evidence["observed_s"] == int(timedelta(days=3).total_seconds())
    sooner = _observed_plan(
        deployed_at=NOW - after + timedelta(seconds=1), now=NOW, prior_rate_per_hour=None, observed=timedelta(days=3)
    )
    assert sooner.readiness is Readiness.TOO_EARLY, "a case was given up on before it had waited its time"


def test_a_sighting_is_not_healed_however_little_was_recorded() -> None:
    plan = _observed_plan(
        deployed_at=NOW - _unobserved_after(), now=NOW, prior_rate_per_hour=None, observed=timedelta(0)
    )
    verdict = judge(
        signature_id="sig1",
        repo="owner/repo",
        seen_since_deploy=True,
        occurrences_after_at_least=2,
        prior_rate_per_hour=None,
        plan=plan,
    )
    assert verdict.verdict is Verdict.NOT_HEALED, f"a sighting since the deploy was judged {verdict.verdict.value}"


# ---- measuring recorded spans ----------------------------------------------


def test_recorded_spans_count_once_however_they_overlap_and_only_inside_the_bounds() -> None:
    measure = _recorded_within()
    hour = timedelta(hours=1)
    spans = [
        (NOW - 5 * hour, NOW - 3 * hour),  # starts before the bounds
        (NOW - 3.5 * hour, NOW - 2 * hour),  # overlaps the first
        (NOW - 1 * hour, NOW + 1 * hour),  # runs past the bounds
    ]
    assert measure(spans, NOW - 4 * hour, NOW) == 3 * hour, "overlaps or time outside the bounds were counted"
    assert measure([], NOW - hour, NOW) == timedelta(0)
    assert measure(spans, NOW - 2 * hour, NOW - hour) == timedelta(0), "a gap was counted as recorded"


# ---- the sweep -------------------------------------------------------------


#: Four hours ago: past the window of the line below on the clock (about three hours, one episode an hour), so
#: whether the case is judged turns on how much of that time the watcher recorded.
DEPLOYED = NOW - timedelta(hours=4)


def _case(**over: Any) -> dict[str, Any]:
    deployed = DEPLOYED
    base = {
        "id": "hc-1",
        "repo": "owner/repo",
        "title": "Order export fails",
        "signature_id": "sig1",
        "signature": "template",
        "tracker": "linear",
        "tracker_key": "ENG-7",
        "stage": "deployed",
        "merge_sha": "abc123",
        "merged_at": deployed - timedelta(hours=1),
        "deployed_at": deployed,
        "deploy_marker_at": deployed,
        "deploy_sha": "def456",
        "healed_verdict": "pending",
    }
    base.update(over)
    return base


def _row() -> SignatureRow:
    """24 lines an hour in each of ten hourly ticks, the last five minutes before the deploy: ten episodes in ten
    hours, a window of about three hours."""
    last = DEPLOYED - timedelta(minutes=5)
    return SignatureRow(
        signature_id="sig1",
        repo="owner/repo",
        template="template",
        first_seen_at=last - timedelta(hours=10),
        last_seen_at=last,
        occurrence_count=240,
        ticks_seen=10,
        last_window_count=24,
        services=["backend"],
        sample_lines=["a line"],
    )


class _Service:
    def __init__(self) -> None:
        self.verdicts: list[Any] = []
        self.evidence: list[dict[str, Any]] = []

    async def record_verdict(self, case_id: str, verdict: Any, *, evidence: Any, event_key: Any = None) -> None:
        self.verdicts.append(verdict)
        self.evidence.append(evidence)


def _sweep(cases: list[dict[str, Any]], spans: Any) -> tuple[ConfirmHealedSweep, _Service, list[dict[str, Any]]]:
    assert "recorded_spans" in inspect.signature(ConfirmHealedSweep).parameters, (
        "the sweep cannot be told which time the watcher recorded: it reads every minute since a deploy as observed"
    )
    asked: list[dict[str, Any]] = []

    async def read(**kwargs: Any) -> Any:
        asked.append(kwargs)
        if isinstance(spans, Exception):
            raise spans
        return spans

    async def _get(*_a: Any, **_k: Any) -> SignatureRow:
        return _row()

    async def _cases(*_a: Any, **_k: Any) -> list[dict[str, Any]]:
        return cases

    async def _none(*_a: Any, **_k: Any) -> list[dict[str, Any]]:
        return []

    service = _Service()
    sweep = ConfirmHealedSweep(
        cases_repo=SimpleNamespace(awaiting_verdict=_cases, not_healed_awaiting_retry=_none),
        cases_service=service,
        signatures_repo=SimpleNamespace(get=_get),
        config=SimpleNamespace(watcher_repo="owner/repo"),
        clock=lambda: NOW,
        recorded_spans=read,
    )
    return sweep, service, asked


@pytest.mark.asyncio
async def test_a_case_whose_window_the_watcher_has_not_recorded_is_not_judged_healed() -> None:
    """#841's reproduction: the last recorded window ended five minutes before the deploy, and the sweep runs past
    the case's window on the clock. On main the case is healed."""
    deployed = DEPLOYED
    sweep, service, asked = _sweep(
        [_case()], [(deployed - timedelta(hours=1, minutes=5), deployed - timedelta(minutes=5))]
    )
    tally = await sweep.run_once()
    assert tally["healed"] == 0 and tally["too_early"] == 1, (
        f"a case with no recorded minute since its deploy was judged: {tally}"
    )
    assert asked == [{"repo": "owner/repo", "since": deployed, "until": NOW}], f"read the wrong time: {asked}"


@pytest.mark.asyncio
async def test_a_case_whose_window_the_watcher_recorded_is_judged_and_says_how_much_was_recorded() -> None:
    deployed = DEPLOYED
    sweep, service, _ = _sweep([_case()], [(deployed - timedelta(hours=1), NOW - timedelta(minutes=2))])
    tally = await sweep.run_once()
    assert tally["healed"] == 1, f"3 h 58 min recorded of a window of about 3 h, silent, was not judged: {tally}"
    assert service.evidence[0]["observed_s"] == (4 * 60 - 2) * 60, service.evidence[0]
    assert service.evidence[0]["elapsed_s"] == 4 * 3600


@pytest.mark.asyncio
async def test_a_stack_whose_recorded_time_cannot_be_read_waits() -> None:
    sweep, service, _ = _sweep([_case()], RuntimeError("database away"))
    tally = await sweep.run_once()
    assert tally["too_early"] == 1 and not service.verdicts, f"judged without its recorded time: {tally}"


@pytest.mark.asyncio
async def test_recorded_time_is_read_once_per_stack_from_its_earliest_deploy() -> None:
    first = _case(id="hc-1", deployed_at=NOW - timedelta(hours=5), deploy_marker_at=NOW - timedelta(hours=5))
    second = _case(id="hc-2")
    no_signature = _case(id="hc-3", signature_id=None, repo="other/repo")
    sweep, _, asked = _sweep([first, second, no_signature], [(NOW - timedelta(hours=4), NOW)])
    await sweep.run_once()
    assert asked == [{"repo": "owner/repo", "since": NOW - timedelta(hours=5), "until": NOW}], (
        f"recorded time read per case, from a later deploy, or for a case with no signature: {asked}"
    )


# ---- never healed where clock time would not be ---------------------------


def test_counting_recorded_time_never_reads_healed_where_clock_time_would_not() -> None:
    """Over generated cases: a rate (or none), a deploy's age, a share of it recorded, a sighting or none, settled or
    not. Wherever the verdict with recorded time is healed, the verdict with clock time (main) is healed too: the
    change can only make a case wait, or end inconclusive."""
    import random

    rng = random.Random(841)
    healed_both = 0
    for _ in range(20_000):
        rate = rng.choice([None, rng.uniform(0.001, 0.02), rng.uniform(0.02, 2.0), rng.uniform(2.0, 5000.0)])
        elapsed = timedelta(seconds=rng.uniform(0, 10 * 86400))
        observed = elapsed * rng.choice([0.0, rng.random(), 1.0, 1.5])
        seen = rng.random() < 0.2
        settled = rng.random() < 0.8
        deployed = NOW - elapsed

        def verdict(plan: Any) -> str:
            if plan.readiness is Readiness.TOO_EARLY and not seen:
                return "too_early"
            return judge(
                signature_id="sig1",
                repo="owner/repo",
                seen_since_deploy=seen,
                occurrences_after_at_least=1 if seen else 0,
                prior_rate_per_hour=rate,
                plan=plan,
                settled=settled,
            ).verdict.value

        clock = verdict(plan_verification(deployed_at=deployed, now=NOW, prior_rate_per_hour=rate))
        recorded = verdict(_observed_plan(deployed_at=deployed, now=NOW, prior_rate_per_hour=rate, observed=observed))
        if recorded == "healed":
            assert clock == "healed", (
                f"healed on recorded time where clock time says {clock}: {rate=} {elapsed=} {observed=}"
            )
            healed_both += 1
        if clock == "not_healed":
            assert recorded == "not_healed", f"a sighting read {recorded}: {rate=} {elapsed=} {observed=}"
    assert healed_both > 1000, f"the generator reached healed only {healed_both} times: it measured nothing"


# ---- is the stack logging at all ---------------------------------------------


def _liveness() -> Any:
    try:
        from embry0.services import log_liveness
    except ImportError:
        pytest.fail("nothing asks Loki whether a stack logged at all: an empty window cannot be told from a dead one")
    return log_liveness


@pytest.mark.parametrize(
    ("logql", "selector"),
    [
        ('{compose_project="x"} |~ "(?i)error"', '{compose_project="x"}'),
        ('  {app="a", level!="debug"} | json', '{app="a", level!="debug"}'),
        ('{msg="a } inside"} |= "x"', '{msg="a } inside"}'),
        ('{msg="a \\" quote }"} |= "x"', '{msg="a \\" quote }"}'),
        ("{path=`C:\\} raw`} | logfmt", "{path=`C:\\} raw`}"),
        ('rate({app="a"}[5m])', None),
        ('{app="a"', None),
        ("", None),
    ],
)
def test_the_stream_selector_is_the_query_s_leading_braces(logql: str, selector: str | None) -> None:
    assert _liveness().stream_selector(logql) == selector


def _bucketed() -> Any:
    live = _liveness()
    assert hasattr(live, "services_logged"), (
        "the liveness count is one total over the window: one line claims all of it"
    )
    return live


def _scoped() -> Any:
    assert hasattr(confirm_sweep, "observed_spans"), "any service's logging counts as every case's silence"
    return confirm_sweep


def _matrix(*series: tuple[dict[str, str], list[tuple[datetime, str]]]) -> httpx.Response:
    result = [
        {"metric": metric, "values": [[at.timestamp(), value] for at, value in values]} for metric, values in series
    ]
    return httpx.Response(200, json={"status": "success", "data": {"resultType": "matrix", "result": result}})


def test_buckets_fit_whole_in_the_span_and_end_on_whole_steps() -> None:
    """A Loki that aligns a query's steps to its step width answers at the same times; no bucket reaches outside
    the span it may vouch for."""
    live = _bucketed()
    start, end = NOW - timedelta(minutes=58, seconds=30), NOW - timedelta(minutes=2, seconds=13)
    ends = live.bucket_ends(start, end)
    assert ends[0] == NOW - timedelta(minutes=5), f"the newest bucket does not end on the last whole step: {ends[0]}"
    assert ends[-1] - live.LIVENESS_STEP >= start, f"the oldest bucket starts before the span: {ends[-1]}"
    assert ends == sorted(ends, reverse=True) and len(ends) == 10, ends
    assert all(int(at.timestamp()) % 300 == 0 for at in ends), ends
    assert live.bucket_ends(NOW - timedelta(minutes=4), NOW) == [], "a span shorter than a bucket has a bucket"
    assert len(live.bucket_ends(NOW - timedelta(days=3), NOW)) == live.MAX_BUCKETS, "the buckets are not bounded"


def test_a_claim_is_the_newest_run_of_buckets_that_each_hold_a_line() -> None:
    live = _bucketed()
    ends = [NOW - k * 5 * timedelta(minutes=1) for k in range(8)]  # newest first
    assert live.newest_run({ends[2], ends[3], ends[5], ends[6], ends[7]}, ends) == (
        ends[3] - live.LIVENESS_STEP,
        ends[2],
    )
    assert live.newest_run({ends[0]}, ends) == (ends[0] - live.LIVENESS_STEP, ends[0])
    assert live.newest_run(set(), ends) is None


def test_the_count_leaves_out_the_watcher_s_own_lines_and_counts_per_service() -> None:
    from embry0.services.watcher_recursion import LOGQL_LOG_QUERY_EXCLUSION, LOGQL_OWN_EVENTS_EXCLUSION

    query = _bucketed().count_query('{compose_project="x"}')
    assert query == (
        f'sum by (container_name) (count_over_time({{compose_project="x"}} {LOGQL_OWN_EVENTS_EXCLUSION} '
        f"{LOGQL_LOG_QUERY_EXCLUSION} [300s]))"
    ), query


async def test_each_service_claims_the_newest_run_of_buckets_it_logged_in() -> None:
    live = _bucketed()
    start, end = NOW - HOUR, NOW
    ends = live.bucket_ends(start, end)
    asked: list[httpx.Request] = []
    answer = _matrix(
        ({"container_name": "orders"}, [(at, "3") for at in ends[:4]] + [(ends[6], "1")]),
        ({"container_name": "postgres"}, [(ends[1], "2"), (ends[2], "0"), (ends[3], "NaN")]),
        ({}, [(ends[0], "1"), (ends[0] - timedelta(seconds=30), "9")]),
        ({"container_name": "off-grid"}, [(ends[2] + timedelta(seconds=90), "4")]),  # a point off the grid is not read
        ({"container_name": "not-a-count"}, [(ends[0], "NaN"), (ends[1], "+Inf"), (ends[2], "-1")]),
    )

    def respond(request: httpx.Request) -> httpx.Response:
        asked.append(request)
        return answer

    client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
    claims = await live.services_logged("http://loki.test/", '{compose_project="x"}', start, end, http_client=client)
    assert claims == {
        "orders": (ends[3] - live.LIVENESS_STEP, ends[0]),
        "postgres": (ends[1] - live.LIVENESS_STEP, ends[1]),
        "?": (ends[0] - live.LIVENESS_STEP, ends[0]),
    }, claims
    [request] = asked
    assert request.url.path == "/loki/api/v1/query_range", request.url
    params = request.url.params
    assert params["query"] == live.count_query('{compose_project="x"}'), params
    assert (params["start"], params["end"], params["step"]) == (
        str(int(ends[-1].timestamp()) * 10**9),
        str(int(ends[0].timestamp()) * 10**9),
        "300",
    ), params


@pytest.mark.parametrize(
    "answer",
    [
        httpx.Response(500, text="boom"),
        httpx.Response(206, json={"status": "success", "data": {"resultType": "matrix", "result": []}}),
        httpx.Response(200, text="not json"),
        httpx.Response(
            200,
            json={
                "status": "error",
                "error": "too many outstanding requests",
                "data": {"resultType": "matrix", "result": [{"metric": {}, "values": [[NOW.timestamp() - 300, "5"]]}]},
            },
        ),
        httpx.Response(200, json={"status": "success", "data": {"resultType": "vector", "result": []}}),
        httpx.Response(200, json={"status": "success", "data": {"resultType": "matrix", "result": [{"values": []}]}}),
        httpx.Response(200, json=[1, 2]),
    ],
    ids=["500", "206", "not-json", "status-error", "vector", "no-metric", "array"],
)
async def test_an_answer_loki_cannot_stand_behind_is_none_never_nothing_logged(answer: httpx.Response) -> None:
    live = _bucketed()
    client = httpx.AsyncClient(transport=httpx.MockTransport(lambda _request: answer))
    assert await live.services_logged("http://loki.test", '{app="a"}', NOW - HOUR, NOW, http_client=client) is None


async def test_no_line_anywhere_is_no_claim() -> None:
    live = _bucketed()
    client = httpx.AsyncClient(transport=httpx.MockTransport(lambda _request: _matrix()))
    assert await live.services_logged("http://loki.test", '{app="a"}', NOW - HOUR, NOW, http_client=client) == {}


async def test_the_count_gives_up_after_its_timeout_however_slowly_loki_answers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The client's timeout applies to each phase of a request; a Loki that trickles its answer could pass each.
    The whole call is bounded."""
    import asyncio

    live = _bucketed()
    monkeypatch.setattr(live, "LIVENESS_TIMEOUT_SECONDS", 0.05)
    seen: list[Any] = []

    async def respond(request: httpx.Request) -> httpx.Response:
        seen.append(request.extensions.get("timeout"))
        await asyncio.sleep(5)
        return _matrix()

    client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
    started = asyncio.get_running_loop().time()
    assert await live.services_logged("http://loki.test", '{app="a"}', NOW - HOUR, NOW, http_client=client) is None
    assert asyncio.get_running_loop().time() - started < 2, "the count waited past its timeout"
    assert seen and all(value == 0.05 for value in seen[0].values()), seen


# ---- whose silence the live time is ------------------------------------------------


def _recorded_time(windows: list[Any], live: dict[str, list[Any]]) -> Any:
    from embry0.storage.repositories import watcher_runs

    recorded = getattr(watcher_runs, "RecordedTime", None)
    assert recorded is not None, "recorded time cannot tell a window's lines from a service seen logging"
    return recorded(windows=windows, live=live)


def test_live_time_counts_only_where_every_service_of_the_case_was_seen_logging() -> None:
    a, b, c, d = (NOW - k * HOUR for k in (4, 3, 2, 1))
    recorded = _recorded_time([(a, b)], {"orders": [(b, d)], "worker": [(c, NOW)], "postgres": [(a, NOW)]})
    spans = _scoped().observed_spans
    assert sorted(spans(recorded, ["orders"])) == [(a, b), (b, d)]
    assert sorted(spans(recorded, ["orders", "worker"])) == [(a, b), (c, d)], "one service's logging vouched for both"
    assert spans(recorded, None) == [(a, b)], "a case whose services are unknown counted another service's logging"
    assert spans(recorded, ["gone"]) == [(a, b)], "a service never seen logging was counted"


def test_a_case_s_services_are_unknown_when_a_list_may_have_dropped_some() -> None:
    from embry0.storage.repositories.log_signatures import MAX_STORED_SERVICES

    services = _scoped().case_services
    assert services([SimpleNamespace(services=["b", "a"]), SimpleNamespace(services=["a", "c"])]) == ["a", "b", "c"]
    assert services([SimpleNamespace(services=[])]) is None
    assert services([]) is None
    full = [f"s{n}" for n in range(MAX_STORED_SERVICES)]
    assert services([SimpleNamespace(services=["a"]), SimpleNamespace(services=full)]) is None


@pytest.mark.asyncio
async def test_the_sweep_counts_live_time_for_the_services_the_case_s_lines_came_from() -> None:
    """The case's line came from ``backend``. Postgres logging all along says nothing about it; backend logging does."""
    case = _case()  # deployed four hours ago; the line's window is about three
    sibling = _recorded_time([], {"postgres": [(DEPLOYED, NOW)]})
    sweep, service, _ = _sweep([case], sibling)
    await sweep.run_once()
    assert service.verdicts == [], f"another service's logging vouched for the case's: {service.verdicts}"
    own = _recorded_time([], {"backend": [(DEPLOYED, NOW)]})
    sweep, service, _ = _sweep([case], own)
    await sweep.run_once()
    assert service.verdicts == [Verdict.HEALED], service.verdicts


@pytest.mark.asyncio
async def test_a_moved_case_needs_the_services_of_its_earlier_signature_seen_logging_too() -> None:
    """The case moved from sig0 (worker's line) to sig1 (orders'). Orders logging alone does not observe worker."""
    case = _case(rekeyed_from=["sig0"])
    rows = {"sig1": _row(), "sig0": replace(_row(), signature_id="sig0", services=["worker"])}
    for live, want in (
        ({"backend": [(DEPLOYED, NOW)]}, []),
        ({"backend": [(DEPLOYED, NOW)], "worker": [(DEPLOYED, NOW)]}, [Verdict.HEALED]),
    ):
        sweep, service, _ = _sweep([case], _recorded_time([], live))

        async def _get(signature_id: str, **_k: Any) -> SignatureRow:
            return rows[signature_id]

        sweep._signatures = SimpleNamespace(get=_get)
        await sweep.run_once()
        assert service.verdicts == want, f"live time of {sorted(live)}: {service.verdicts}"


async def test_a_tick_claims_at_most_its_cap_of_services_the_first_by_name() -> None:
    live = _bucketed()
    ends = live.bucket_ends(NOW - HOUR, NOW)
    names = [f"svc-{n:03d}" for n in range(live.MAX_LIVE_SERVICES + 6)]
    answer = _matrix(*(({"container_name": name}, [(ends[0], "1")]) for name in reversed(names)))
    client = httpx.AsyncClient(transport=httpx.MockTransport(lambda _request: answer))
    claims = await live.services_logged("http://loki.test", '{app="a"}', NOW - HOUR, NOW, http_client=client)
    assert sorted(claims) == names[: live.MAX_LIVE_SERVICES], sorted(claims)[-3:]


# ---- what quiet windows saw ------------------------------------------------------------------------------


def _sighting(signature_id: str, template: str, seen: datetime) -> Any:
    from embry0.storage.repositories import watcher_runs

    sighting = getattr(watcher_runs, "QuietSighting", None)
    assert sighting is not None, "a quiet window's sightings are never kept: its lines are lost unwritten"
    return sighting(signature_id, template, seen)


def _with_sightings(live: dict[str, list[Any]], sightings: list[Any]) -> Any:
    recorded = _recorded_time([], live)
    assert hasattr(recorded, "sightings"), "recorded time carries no quiet window's sightings"
    recorded.sightings = sightings
    return recorded


async def _judged(case: dict[str, Any], recorded: Any, lines: list[Any] | None = None) -> list[Any]:
    sweep, service, _ = _sweep([case], recorded)

    async def _like(**_k: Any) -> list[Any]:
        return list(lines or [])

    async def _samples(*_a: Any, **_k: Any) -> dict[str, list[str]]:
        return {"sig1": ["template"]}  # the case's line, as its row keeps it (#835)

    async def _similar(*_a: Any, **_k: Any) -> dict[str, Any]:
        return {}

    sweep._signatures = SimpleNamespace(
        get=sweep._signatures.get, lines_like=_like, samples_of=_samples, similar_lines=_similar
    )
    await sweep.run_once()
    return service.verdicts


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("signature_id", "template", "minutes_after_deploy", "want"),
    [
        ("sig1", "template", 5, [Verdict.NOT_HEALED]),
        ("sig0", "the template it had before the move", 5, [Verdict.NOT_HEALED]),
        ("sig-other", "template", 5, [Verdict.NOT_HEALED]),
        ("sig-other", "an unrelated fault entirely", 5, [Verdict.HEALED]),
        ("sig1", "template", -5, [Verdict.HEALED]),
    ],
    ids=["own-id", "earlier-id", "template-fits", "unrelated", "before-the-deploy"],
)
async def test_a_quiet_window_s_sighting_of_the_case_since_its_deploy_is_not_healed(
    signature_id: str, template: str, minutes_after_deploy: int, want: list[Any]
) -> None:
    """The review's Q1: a line in a quiet window is never written to the memory. A sighting the tick kept, under the
    case's id, one it had before a move, or a line its template fits, is the case firing; another fault's is not,
    nor one before the deploy. Its service logged throughout."""
    case = _case(rekeyed_from=["sig0"], origin="watcher", signature_source="evidence")
    deployed = case["deployed_at"]
    live = {"backend": [(deployed - HOUR, NOW)]}
    seen = deployed + timedelta(minutes=minutes_after_deploy)
    verdicts = await _judged(case, _with_sightings(live, [_sighting(signature_id, template, seen)]))
    assert verdicts == want, f"a quiet sighting {signature_id!r} ({template!r}) gave {verdicts}"


@pytest.mark.asyncio
async def test_a_case_deployed_before_what_is_kept_counts_no_observed_time() -> None:
    """Quiet sightings and live time are kept for KEPT_FOR; a case judged later than that may have lost one of its
    sightings, so it counts no time: inconclusive, never healed. The stack is read from KEPT_FOR back only."""
    kept = getattr(confirm, "KEPT_FOR", None)
    assert kept is not None, "nothing bounds how long what a tick saw outside the memory is kept"
    old = NOW - kept - HOUR
    case = _case(deployed_at=old, deploy_marker_at=old)
    stale = _row()
    stale = replace(stale, last_seen_at=old - timedelta(minutes=5), first_seen_at=old - timedelta(hours=10))
    sweep, service, asked = _sweep([case], _recorded_time([(old, NOW)], {"backend": [(old, NOW)]}))

    async def _get(*_a: Any, **_k: Any) -> SignatureRow:
        return stale

    sweep._signatures = SimpleNamespace(get=_get)
    await sweep.run_once()
    assert service.verdicts == [Verdict.INCONCLUSIVE], f"a case past what is kept read {service.verdicts}"
    assert asked == [{"repo": "owner/repo", "since": NOW - kept, "until": NOW}], asked


def test_the_intersection_of_two_services_live_time_is_exactly_the_time_in_both() -> None:
    """One pass over the merged lists, against the time measured minute by minute."""
    import random

    rng = random.Random(841)
    for _ in range(300):
        sides = []
        for _side in range(2):
            spans = []
            for _span in range(rng.randint(0, 12)):
                start = rng.randint(0, 600)
                spans.append((NOW + timedelta(minutes=start), NOW + timedelta(minutes=start + rng.randint(1, 90))))
            sides.append(spans)
        got = _scoped()._intersected(*sides)
        minutes = {m for m in range(0, 700) for s, e in sides[0] if s <= NOW + timedelta(minutes=m) < e} & {
            m for m in range(0, 700) for s, e in sides[1] if s <= NOW + timedelta(minutes=m) < e
        }
        covered = {m for m in range(0, 700) for s, e in got if s <= NOW + timedelta(minutes=m) < e}
        assert covered == minutes, (sides, got)
        assert got == sorted(got) and all(a[1] <= b[0] for a, b in zip(got, got[1:], strict=False)), got


@pytest.mark.parametrize(
    ("line", "stored"),
    [
        ("bad glyph \x00 in name", "bad glyph \ufffd in name"),
        ("half a pair \ud83d here", "half a pair \ufffd here"),
        ("a whole pair \U0001f600 stays", "a whole pair \U0001f600 stays"),
    ],
    ids=["nul", "lone-surrogate", "emoji"],
)
def test_a_template_holds_nothing_the_database_refuses(line: str, stored: str) -> None:
    """The review's e1 and e3: a NUL (or a lone surrogate) in a line failed its signature's write, and every line
    written with it. A template reads each as U+FFFD."""
    from embry0.services import log_signatures

    storable = getattr(log_signatures, "storable", None)
    assert storable is not None, "nothing reads what the database refuses out of a line before it is stored"
    # Compared as ascii(): a lone surrogate in a failing assertion's report crashes an xdist worker, which pytest
    # then reports without the test's message.
    assert ascii(storable(line)) == ascii(stored), f"{ascii(line)} was stored as {ascii(storable(line))}"
    template = log_signatures.normalize_line(f"ERROR {line}")
    assert not any(c == "\x00" or "\ud800" <= c <= "\udfff" for c in template), (
        f"a template kept what the database refuses: {ascii(template)}"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(("minutes_after_deploy", "want"), [(5, []), (-5, [Verdict.HEALED])], ids=["after", "before"])
async def test_a_case_deployed_before_a_tick_that_lost_lines_counts_no_observed_time(
    minutes_after_deploy: int, want: list[Any]
) -> None:
    """The review's e1 to e3, at the sweep: a tick whose window ended after the deploy could not keep lines it
    fetched, so the case's may be among them; its service's live time counts for nothing. One whose window ended
    before the deploy says nothing about it."""
    case = _case()
    recorded = _recorded_time([], {"backend": [(case["deployed_at"] - HOUR, NOW)]})
    assert hasattr(recorded, "unrecorded_until"), "recorded time cannot say that a tick lost lines"
    recorded.unrecorded_until = case["deployed_at"] + timedelta(minutes=minutes_after_deploy)
    sweep, service, _ = _sweep([case], recorded)
    await sweep.run_once()
    assert service.verdicts == want, (
        f"a tick that lost lines {minutes_after_deploy} min after the deploy: {service.verdicts}"
    )
