"""The Bot Connector service's messaging endpoint (spec 2026-12-10, section 7.2).

``POST /api/v1/teams/messages`` takes every activity Teams sends the bot.
No API key or session reaches it: each request is authenticated by the Bot
Framework's JWT (:mod:`embry0.interactive.teams.verifier`), and one that
breaks a rule is answered with its status and the rule's reason, nothing
else. A deployment with no Teams app configured refuses every request (403),
so the route is off until the operator sets Teams up.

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

#: What a person who presses a card's button sees until card actions arrive.
NOT_YET: Final = "embry0 cannot take answers from Teams yet. Answer this on the dashboard."


@router.post("/teams/messages", response_model=None)
async def teams_messages(request: Request) -> Response:
    teams = getattr(request.app.state, "teams", None)
    if teams is None:
        return JSONResponse({"error": "teams_unavailable"}, status_code=503)
    try:
        activity: Any = json.loads(await request.body())
    except ValueError:
        return JSONResponse({"error": "invalid_json"}, status_code=400)
    if not isinstance(activity, dict):
        return JSONResponse({"error": "invalid_activity"}, status_code=400)
    try:
        verified = await teams.verifier.verify(request.headers.get("authorization"), activity)
    except Refused as refused:
        logger.warning("teams_request_refused", reason=refused.reason, status=refused.status)
        return JSONResponse({"error": refused.reason}, status_code=refused.status)

    now = datetime.now(UTC)
    conversations = request.app.state.chat_conversations_repo
    conversation_id = str((activity.get("conversation") or {}).get("id") or "")
    await conversations.note_service_url(
        conversation_id, channel="teams", service_url=str(activity.get("serviceUrl") or ""), now=now
    )
    parsed = teams.channel.parse_action(verified)
    invoke = activity.get("type") == "invoke"
    if isinstance(parsed, ChannelEvent):
        await record_event(conversations, parsed, channel="teams", now=now)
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
