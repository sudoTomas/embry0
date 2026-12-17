"""Which of a stack's services logged, and when: what a window with no matching line means (#841).

The watcher fetches the lines its LogQL matches. A window that matches none
is read two ways: the stack logged, and nothing it logged was a fault; or
nothing reached Loki, because a service or its log shipper stopped.
Confirm-healed may count only the first as silence, and only for the service
whose silence it is: another service that went on logging says nothing about
the case's own.

So before a tick claims such a window, it asks Loki one question: for each
service (:data:`SERVICE_LABEL`), in which five-minute buckets of the window
did it log any line at all, whatever the line said
(:func:`services_logged`). A service's claim is the newest run of
consecutive buckets that each hold one of its lines. A service that died
after its last line is claimed for less than a bucket past it, and a single
line can vouch for no more than a bucket on either side of it: under the
shortest window confirm-healed waits (15 minutes), however often the window
is read again.

The count leaves out the watcher's own events and the log-query route's
lines (:mod:`embry0.services.watcher_recursion`), as every watcher query does:
on the stack that watches embry0, the last tick's own lines would otherwise
make the stack read alive.

Loki is the parser of record (:mod:`embry0.services.logql_check`): this module
only cuts the stream selector off the front of a query, and never builds one
from parts.
"""

from __future__ import annotations

import asyncio
import math
from collections.abc import Iterable
from datetime import UTC, datetime, timedelta

import httpx
import structlog

from embry0.services.watcher_recursion import LOGQL_LOG_QUERY_EXCLUSION, LOGQL_OWN_EVENTS_EXCLUSION

logger = structlog.get_logger(__name__)

#: How long the one count may take, all of it: a quiet tick waits for it, so it is bounded.
LIVENESS_TIMEOUT_SECONDS = 10.0
#: The width of a bucket. A line vouches for at most this long on either side of it, and twice this is still below
#: the shortest window confirm-healed waits (``confirm.MIN_WINDOW``, 15 minutes).
LIVENESS_STEP = timedelta(minutes=5)
#: The stream label a line's service is read from, as the watcher's fetch reads it for a signature's ``services``.
SERVICE_LABEL = "container_name"
#: The service of a line whose stream has no :data:`SERVICE_LABEL`.
UNKNOWN_SERVICE = "?"
#: At most this many services' claims per tick, the first by name: a stack that names more claims nothing for
#: the rest, whose cases then wait.
MAX_LIVE_SERVICES = 64
#: At most this many buckets, the newest: a day of five-minute buckets, past the longest look-back a tick reads.
MAX_BUCKETS = 288

Span = tuple[datetime, datetime]


def stream_selector(logql: str) -> str | None:
    """The stream selector a LogQL query starts with (``{compose_project="x", level!="debug"}``), or None.

    A label value may hold any character, braces included, inside a
    double-quoted string (with backslash escapes) or a backquoted one (raw), so
    the end of the selector is the first ``}`` outside them. A query that does
    not start with a selector, or never closes it, has none.
    """
    text = (logql or "").lstrip()
    if not text.startswith("{"):
        return None
    quote: str | None = None
    escaped = False
    for index, char in enumerate(text):
        if quote == '"':
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                quote = None
        elif quote == "`":
            if char == "`":
                quote = None
        elif char in ('"', "`"):
            quote = char
        elif char == "}":
            return text[: index + 1]
    return None


def bucket_ends(start: datetime, end: datetime, step: timedelta = LIVENESS_STEP) -> list[datetime]:
    """The ends of the buckets that fit whole between ``start`` and ``end``, newest first, at most
    :data:`MAX_BUCKETS`.

    Each end is a whole multiple of ``step`` since the epoch, so a Loki that
    aligns a query's steps to its step width answers at these same times.
    """
    width = int(step.total_seconds())
    at = math.floor(end.timestamp()) // width * width
    ends: list[datetime] = []
    while at - width >= start.timestamp() and len(ends) < MAX_BUCKETS:
        ends.append(datetime.fromtimestamp(at, UTC))
        at -= width
    return ends


def newest_run(live: Iterable[datetime], ends: list[datetime], step: timedelta = LIVENESS_STEP) -> Span | None:
    """The newest run of consecutive buckets of ``ends`` (newest first) that are all in ``live``, as a span."""
    held = set(live)
    first = next((index for index, end in enumerate(ends) if end in held), None)
    if first is None:
        return None
    last = first
    while last + 1 < len(ends) and ends[last + 1] in held:
        last += 1
    return ends[last] - step, ends[first]


def count_query(selector: str, step: timedelta = LIVENESS_STEP) -> str:
    """Lines per service and bucket, over every line the selector names but the watcher's own and the log-query
    route's."""
    lines = f"{selector} {LOGQL_OWN_EVENTS_EXCLUSION} {LOGQL_LOG_QUERY_EXCLUSION}"
    return f"sum by ({SERVICE_LABEL}) (count_over_time({lines} [{int(step.total_seconds())}s]))"


async def services_logged(
    loki_url: str,
    selector: str,
    start: datetime,
    end: datetime,
    *,
    http_client: httpx.AsyncClient | None = None,
) -> dict[str, Span] | None:
    """For each service the selector names, the newest run of buckets between ``start`` and ``end`` in each of which
    it logged a line; None when Loki cannot say.

    One range query (:func:`count_query`), stepped at the ends of the
    buckets that fit whole in the span (:func:`bucket_ends`), so the count
    covers exactly the time it may vouch for and no more. A point Loki
    answers at another time is not read. Anything but a clean answer
    (refused, slow past :data:`LIVENESS_TIMEOUT_SECONDS`, an error status, a
    shape or a value it cannot read) is None, never "nothing logged": the
    caller claims nothing either way.
    """
    ends = bucket_ends(start, end)
    if not ends:
        return {}
    width = int(LIVENESS_STEP.total_seconds())
    params = {
        "query": count_query(selector),
        "start": str(int(ends[-1].timestamp()) * 10**9),
        "end": str(int(ends[0].timestamp()) * 10**9),
        "step": str(width),
    }
    client = http_client or httpx.AsyncClient(timeout=LIVENESS_TIMEOUT_SECONDS)
    try:
        resp = await asyncio.wait_for(
            client.get(
                f"{loki_url.rstrip('/')}/loki/api/v1/query_range", params=params, timeout=LIVENESS_TIMEOUT_SECONDS
            ),
            LIVENESS_TIMEOUT_SECONDS,
        )
        if resp.status_code != 200:
            raise ValueError(f"Loki answered {resp.status_code}")
        live = _live_buckets(resp.json(), {int(at.timestamp()) * 1000: at for at in ends})
    except Exception:  # noqa: BLE001 - no answer is "cannot say", never "nothing logged"
        logger.warning("watcher_liveness_unanswered", exc_info=True)
        return None
    finally:
        if http_client is None:
            await client.aclose()
    claims: dict[str, Span] = {}
    for service in sorted(live)[:MAX_LIVE_SERVICES]:
        run = newest_run(live[service], ends)
        if run is not None:
            claims[service] = run
    if len(live) > MAX_LIVE_SERVICES:
        logger.warning("watcher_liveness_services_capped", services=len(live), kept=MAX_LIVE_SERVICES)
    return claims


def _live_buckets(body: object, grid: dict[int, datetime]) -> dict[str, set[datetime]]:
    """Each service's buckets with at least one line, from a ``query_range`` answer. Raises on any answer that is not
    a successful matrix."""
    if not isinstance(body, dict) or body.get("status") != "success":
        raise ValueError("not a successful answer")
    data = body.get("data")
    if not isinstance(data, dict) or data.get("resultType") != "matrix" or not isinstance(data.get("result"), list):
        raise ValueError("not a matrix")
    live: dict[str, set[datetime]] = {}
    for series in data["result"]:
        metric, values = series["metric"], series["values"]
        if not isinstance(metric, dict) or not isinstance(values, list):
            raise ValueError("not a series")
        service = str(metric.get(SERVICE_LABEL) or UNKNOWN_SERVICE)
        for at, value in values:
            count = float(value)
            bucket = grid.get(round(float(at) * 1000))
            if bucket is not None and math.isfinite(count) and count > 0:
                live.setdefault(service, set()).add(bucket)
    return live
