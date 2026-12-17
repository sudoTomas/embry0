"""The Bot Connector service's messaging endpoint (spec 2026-12-10, section 7.2).

``POST /api/v1/teams/messages`` takes every activity Teams sends the bot.
No API key or session reaches it: each request is authenticated by the Bot
Framework's JWT (:mod:`embry0.interactive.teams.verifier`), and one that
breaks a rule is answered with its status and the rule's reason, nothing
else. A deployment with no Teams app configured refuses every request (403),
so the route is off until the operator sets Teams up.

**The order of the checks** keeps a request that the Bot Framework did not
sign cheap: its declared size (at most :data:`MAX_ACTIVITY_BYTES`, 413), then
the token (rules 1 to 5, which need neither the body nor the database: the
configuration is read at most every few seconds), and only then the body is
read and parsed, and the activity's rules checked.

**Refusals are limited here** (:class:`RefusalLimits`). Behind a tunnel every
request seems to come from one address, so the limit cannot tell Microsoft
from anyone else by where a request comes from. It counts refused requests
by address, keeping at most :data:`REFUSALS_PER_MINUTE` a minute; a 5xx (the
keys could not be read) is not counted. Once a minute's worth is counted, any
request that would be refused is answered 429 instead: a token the Bot
Framework signed for this app and tenant passes every check, so a verified
delivery is never limited.
Refusals are logged at most once a minute per reason, with how many were
not.

What a verified activity does:

- an install or membership event stores its conversation
  (:mod:`embry0.interactive.conversations`);
- a press or an approver's view request is answered with a message saying
  cards cannot be answered from Teams yet: card actions come with step 3, and
  until then nothing sends a card;
- anything else is acknowledged and dropped.

Every verified activity also keeps the conversation's stored ``serviceUrl``
current, as Microsoft asks.
"""

from __future__ import annotations

import json
import time
from collections import deque
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any, Final

import structlog
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response

from embry0.interactive.channel import Action, ChannelEvent, ViewRequest
from embry0.interactive.conversations import record_event
from embry0.interactive.teams.renderer import invoke_message
from embry0.interactive.teams.verifier import Refused

logger = structlog.get_logger(__name__)
router = APIRouter()

#: The largest activity read: far more than Teams sends, and less than the webhook routes take.
MAX_ACTIVITY_BYTES: Final = 1024 * 1024
#: What a person who presses a card's button sees until card actions arrive.
NOT_YET: Final = "embry0 cannot take answers from Teams yet. Answer this on the dashboard."
#: Refused requests counted per address per minute, unless the deployment sets its own (WEBHOOK_RATE_LIMIT_PER_MINUTE).
REFUSALS_PER_MINUTE: Final = 120
#: The most addresses the limits keep at once; past it, the ones idle longest are dropped.
MAX_SOURCES: Final = 4096
#: How often each refusal reason is logged, at most.
LOG_EVERY_SECONDS: Final = 60.0


class RefusalLimits:
    """Refused requests per address in a sliding minute: a bounded count, so neither one address nor many can grow
    it. ``full`` once ``per_minute`` refusals fell within the last minute."""

    def __init__(self, per_minute: int = REFUSALS_PER_MINUTE, *, clock: Callable[[], float] = time.monotonic) -> None:
        self.per_minute = max(1, per_minute)
        self._clock = clock
        self._hits: dict[str, deque[float]] = {}

    def _recent(self, source: str) -> deque[float] | None:
        hits = self._hits.get(source)
        if hits is not None:
            cutoff = self._clock() - 60.0
            while hits and hits[0] <= cutoff:
                hits.popleft()
        return hits

    def full(self, source: str) -> bool:
        hits = self._recent(source)
        return hits is not None and len(hits) >= self.per_minute

    def record(self, source: str) -> None:
        hits = self._recent(source)
        if hits is None:
            if len(self._hits) >= MAX_SOURCES:
                self._drop_idle()
            hits = self._hits[source] = deque(maxlen=self.per_minute)
        hits.append(self._clock())

    def stored(self) -> int:
        """How many refusals are kept, over every address."""
        return sum(len(hits) for hits in self._hits.values())

    def _drop_idle(self) -> None:
        """Drop the addresses with no refusal in the last minute, then, if still at the bound, those idle longest."""
        for source in [s for s in self._hits if not self._recent(s)]:
            del self._hits[source]
        if len(self._hits) >= MAX_SOURCES:
            idle = sorted(self._hits, key=lambda s: self._hits[s][-1])
            for source in idle[: len(self._hits) - MAX_SOURCES + 1]:
                del self._hits[source]


class RefusalLog:
    """``teams_request_refused`` at most once every :data:`LOG_EVERY_SECONDS` per reason and status, with how many
    refusals of that reason and status went unlogged since. A request refused while the limit is reached logs its own
    reason with status 429, so a cause such as another tenant still shows during a flood."""

    def __init__(self, *, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._logged: dict[str, float] = {}
        self._unlogged: dict[str, int] = {}

    def refused(self, reason: str, status: int) -> None:
        key = f"{reason}:{status}"
        now = self._clock()
        last = self._logged.get(key)
        if last is not None and now - last < LOG_EVERY_SECONDS:
            self._unlogged[key] = self._unlogged.get(key, 0) + 1
            return
        self._logged[key] = now
        logger.warning("teams_request_refused", reason=reason, status=status, unlogged=self._unlogged.pop(key, 0))


def _guards(request: Request) -> tuple[RefusalLimits, RefusalLog]:
    state = request.app.state
    guards = getattr(state, "teams_guards", None)
    if guards is None:
        config = getattr(state, "config", None)
        per_minute = getattr(config, "webhook_rate_limit_per_minute", REFUSALS_PER_MINUTE)
        guards = state.teams_guards = (RefusalLimits(per_minute), RefusalLog())
    return guards


@router.post("/teams/messages", response_model=None)
async def teams_messages(request: Request) -> Response:
    teams = getattr(request.app.state, "teams", None)
    if teams is None:
        return JSONResponse({"error": "teams_unavailable"}, status_code=503)
    limits, log = _guards(request)
    source = request.client.host if request.client else "unknown"
    authorization = request.headers.get("authorization")
    full = limits.full(source)

    def refuse(status: int, reason: str) -> JSONResponse:
        if status < 500:
            limits.record(source)
        if full:
            log.refused(reason, 429)
            return JSONResponse({"error": "rate_limited"}, status_code=429, headers={"Retry-After": "60"})
        log.refused(reason, status)
        return JSONResponse({"error": reason}, status_code=status)

    # The body-size middleware refused a request without a Content-Length (411) before this.
    declared = request.headers.get("content-length", "")
    if not declared.isdecimal() or int(declared) > MAX_ACTIVITY_BYTES:
        return refuse(413, "too_large")
    try:
        authenticated = await teams.verifier.authenticate(authorization)
    except Refused as refused:
        return refuse(refused.status, refused.reason)
    body = await request.body()
    try:
        # The body may arrive long after the token was checked: its configuration and time rules are checked again,
        # so a request is never taken on a configuration older than the cache serves, or with a token now expired.
        authenticated = await teams.verifier.recheck(authenticated)
    except Refused as refused:
        return refuse(refused.status, refused.reason)
    try:
        activity: Any = json.loads(body)
    except (ValueError, RecursionError):
        # RecursionError: a body nested deeper than the parser's stack, as webhook_ingress.parse_webhook_body reads it.
        return refuse(400, "invalid_json")
    if not isinstance(activity, dict):
        return refuse(400, "invalid_activity")
    try:
        verified = teams.verifier.check_activity(authenticated, activity)
    except Refused as refused:
        return refuse(refused.status, refused.reason)

    now = datetime.now(UTC)
    conversations = request.app.state.chat_conversations_repo
    conversation_id = str((activity.get("conversation") or {}).get("id") or "")
    await conversations.note_service_url(
        conversation_id, channel="teams", service_url=str(activity.get("serviceUrl") or ""), now=now
    )
    parsed = teams.channel.parse_action(verified)
    invoke = activity.get("type") == "invoke"
    if isinstance(parsed, ChannelEvent):
        await record_event(conversations, parsed, channel="teams", now=now, identify=teams.identity.identify)
        return Response(status_code=200)
    if isinstance(parsed, Action | ViewRequest):
        logger.info(
            "teams_card_action_not_taken",
            card_id=parsed.card_id,
            view=isinstance(parsed, ViewRequest),
            synchronous=invoke,
        )
        return JSONResponse(invoke_message(NOT_YET)) if invoke else Response(status_code=200)
    logger.debug("teams_activity_ignored", why=parsed.why)
    return Response(status_code=200)
