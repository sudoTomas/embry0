"""Whether a stack logged anything at all in a window: what a window with no matching line means.

The watcher fetches the lines its LogQL matches. A window that matches none is
read two ways: the stack logged, and nothing it logged was a fault; or nothing
reached Loki, because the stack or its log shipper stopped. Confirm-healed may
count only the first as silence (#841). So before a tick claims such a window
as observed, it asks Loki for one count of every line the stack's stream
selector names, whatever they say. A count above zero means the pipeline is
alive; zero, or no answer, means it may not be, and the window claims nothing.

Loki is the parser of record (:mod:`embry0.services.logql_check`): this module
only cuts the stream selector off the front of a query, and never builds one
from parts.
"""

from __future__ import annotations

import math
from datetime import datetime

import httpx
import structlog

logger = structlog.get_logger(__name__)

#: How long the one count may take: a quiet tick waits for it, so it is bounded.
LIVENESS_TIMEOUT_SECONDS = 10.0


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


async def lines_logged(
    loki_url: str,
    selector: str,
    start: datetime,
    end: datetime,
    *,
    http_client: httpx.AsyncClient | None = None,
) -> int | None:
    """How many lines the streams ``selector`` names logged from ``start`` to ``end``; None when Loki cannot say.

    One instant query of ``sum(count_over_time(selector[range]))`` at
    ``end``, its range the window rounded up to the second, bounded by
    :data:`LIVENESS_TIMEOUT_SECONDS`. An answer with no series is zero lines.
    Any failure (unreachable, refused, an answer it cannot read) is None,
    never zero: the caller must not read it as silence.
    """
    seconds = max(1, math.ceil((end - start).total_seconds()))
    params = {
        "query": f"sum(count_over_time({selector}[{seconds}s]))",
        "time": str(int(end.timestamp() * 1e9)),
    }
    client = http_client or httpx.AsyncClient(timeout=LIVENESS_TIMEOUT_SECONDS)
    try:
        resp = await client.get(
            f"{loki_url.rstrip('/')}/loki/api/v1/query", params=params, timeout=LIVENESS_TIMEOUT_SECONDS
        )
        resp.raise_for_status()
        result = (resp.json().get("data") or {}).get("result") or []
        if not result:
            return 0
        return sum(int(float(series["value"][1])) for series in result)
    except Exception:  # noqa: BLE001 - no answer is "cannot say", never zero lines
        logger.warning("watcher_liveness_unanswered", exc_info=True)
        return None
    finally:
        if http_client is None:
            await client.aclose()
