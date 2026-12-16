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


def _case(**over: Any) -> dict[str, Any]:
    deployed = NOW - timedelta(minutes=20)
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
    """24 lines an hour over ten hours, the last five minutes before the deploy: a 15-minute window."""
    last = NOW - timedelta(minutes=25)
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
    """#841's reproduction: the last recorded window ended five minutes before the deploy, the sweep runs twenty
    minutes after it. On main the case is healed."""
    deployed = NOW - timedelta(minutes=20)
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
    deployed = NOW - timedelta(minutes=20)
    sweep, service, _ = _sweep([_case()], [(deployed - timedelta(hours=1), NOW - timedelta(minutes=2))])
    tally = await sweep.run_once()
    assert tally["healed"] == 1, f"18 recorded minutes of a 15-minute window, silent, was not judged: {tally}"
    assert service.evidence[0]["observed_s"] == 18 * 60, service.evidence[0]
    assert service.evidence[0]["elapsed_s"] == 20 * 60


@pytest.mark.asyncio
async def test_a_stack_whose_recorded_time_cannot_be_read_waits() -> None:
    sweep, service, _ = _sweep([_case()], RuntimeError("database away"))
    tally = await sweep.run_once()
    assert tally["too_early"] == 1 and not service.verdicts, f"judged without its recorded time: {tally}"


@pytest.mark.asyncio
async def test_recorded_time_is_read_once_per_stack_from_its_earliest_deploy() -> None:
    first = _case(id="hc-1", deployed_at=NOW - timedelta(hours=3), deploy_marker_at=NOW - timedelta(hours=3))
    second = _case(id="hc-2")
    no_signature = _case(id="hc-3", signature_id=None, repo="other/repo")
    sweep, _, asked = _sweep([first, second, no_signature], [(NOW - timedelta(hours=4), NOW)])
    await sweep.run_once()
    assert asked == [{"repo": "owner/repo", "since": NOW - timedelta(hours=3), "until": NOW}], (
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


@pytest.mark.parametrize(
    ("answer", "lines"),
    [
        (httpx.Response(200, json={"data": {"result": [{"metric": {}, "value": [0, "17"]}]}}), 17),
        (httpx.Response(200, json={"data": {"result": []}}), 0),
        (httpx.Response(500, text="boom"), None),
        (httpx.Response(200, text="not json"), None),
    ],
)
async def test_lines_logged_is_a_count_or_none_never_a_made_up_zero(answer: httpx.Response, lines: int | None) -> None:
    live = _liveness()
    asked: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        asked.append(request)
        return answer

    client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
    got = await live.lines_logged("http://loki.test", '{app="a"}', NOW - timedelta(minutes=30), NOW, http_client=client)
    assert got == lines
    [request] = asked
    assert request.url.path == "/loki/api/v1/query"
    assert request.url.params["query"] == 'sum(count_over_time({app="a"}[1800s]))'
    assert request.url.params["time"] == str(int(NOW.timestamp() * 1e9))


async def test_lines_logged_gives_up_after_its_timeout() -> None:
    live = _liveness()
    seen: list[Any] = []

    def respond(request: httpx.Request) -> httpx.Response:
        seen.append(request.extensions.get("timeout"))
        raise httpx.ReadTimeout("slow", request=request)

    client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
    assert await live.lines_logged("http://loki.test", '{app="a"}', NOW - HOUR, NOW, http_client=client) is None
    assert seen and all(value == live.LIVENESS_TIMEOUT_SECONDS for value in seen[0].values()), seen
