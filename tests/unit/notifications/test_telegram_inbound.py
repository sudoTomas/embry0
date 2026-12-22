"""Telegram reply-to-message routes the answer to the correct issue_inputs row.

The handler in ``embry0/api/v1/telegram.py`` looks up an input by its
``telegram_message_id`` regardless of which node originally asked the
question — so triage ``needs_info`` and developer/review ``agent_ask_user``
rows go through the same path. Plan B Task 4 locks that behavior with a
regression test for the agent ask-user case (the triage case is exercised
in higher-level integration tests, but we cover it here too for cheap
defense in depth).

These tests drive the FastAPI handler through ``httpx.AsyncClient`` against
an in-memory ASGI app whose ``app.state`` repos are mocks, mirroring
``test_github_inbound.py``.
"""

from __future__ import annotations

import json
from unittest.mock import AsyncMock, MagicMock

import pytest
from httpx import ASGITransport, AsyncClient

from embry0.api.app import create_app
from embry0.config import Embry0Config

WEBHOOK_SECRET = "test-telegram-secret"


def _make_app(*, input_row: dict | None, pending_blocking_after: int = 0, chat_id: int = 999):
    """Build a test app with mocked repos.

    ``input_row`` is what ``inputs_repo.get_by_telegram_message`` returns
    (or None to simulate an unmatched reply). ``pending_blocking_after``
    is the value ``count_pending_blocking`` returns after the answer is
    recorded — 0 means the workflow should resume. ``chat_id`` is the only
    chat the handler accepts replies from (#247), so it must match the
    payload's.
    """
    config = Embry0Config(
        _env_file=None,
        auth_dev_mode=True,
        webhook_dev_mode=True,
        telegram_bot_token="",  # disables outbound edit calls in test
        telegram_chat_id=str(chat_id),
    )
    app = create_app(config)

    inputs_repo = MagicMock()
    inputs_repo.get_by_telegram_message = AsyncMock(return_value=input_row)
    inputs_repo.answer = AsyncMock()
    inputs_repo.count_pending_blocking = AsyncMock(return_value=pending_blocking_after)

    issues_repo = MagicMock()
    issues_repo.get = AsyncMock(return_value={"id": "iss-1", "status": "awaiting_input"})

    executor = MagicMock()
    executor.resume_for_issue = AsyncMock()

    app.state.inputs_repo = inputs_repo
    app.state.issues_repo = issues_repo
    app.state.issue_executor = executor
    app.state.telegram_webhook_secret = WEBHOOK_SECRET
    return app, inputs_repo, executor


def _telegram_reply_payload(
    *,
    replied_message_id: int,
    text: str,
    username: str | None = None,
    chat_id: int = 999,
) -> dict:
    sender: dict = {}
    if username is not None:
        sender["username"] = username
    return {
        "update_id": 1,
        "message": {
            "chat": {"id": chat_id},
            "from": sender,
            "reply_to_message": {"message_id": replied_message_id},
            "text": text,
        },
    }


async def _reply(app, payload: dict):
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        return await client.post(
            "/api/v1/telegram/callback",
            content=json.dumps(payload).encode(),
            headers={"X-Telegram-Bot-Api-Secret-Token": WEBHOOK_SECRET, "Content-Type": "application/json"},
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("asking_node", ["developer", "triage"])
@pytest.mark.parametrize("username", ["user42", None])
async def test_a_telegram_reply_answers_nothing_whichever_question_it_replies_to(
    asking_node: str, username: str | None
) -> None:
    """Every answer is judged by the one answer rule (spec D6), and nothing ties a Telegram sender to a person: a
    reply to a developer's question or a triage one is refused, records nothing and resumes nothing."""
    input_row = {"id": "inp-1", "issue_id": "iss-1", "asking_node": asking_node, "status": "pending"}
    app, inputs_repo, executor = _make_app(input_row=input_row, pending_blocking_after=0)
    r = await _reply(app, _telegram_reply_payload(replied_message_id=555, text="yes please", username=username))
    assert r.status_code == 200, r.text
    body = r.json()
    assert (body.get("status"), body.get("input_id")) == ("refused", "inp-1"), (
        f"a Telegram reply was taken as an answer: {body}"
    )
    assert "names no person" in body.get("reason", ""), body
    inputs_repo.get_by_telegram_message.assert_awaited_once_with(555)
    inputs_repo.answer.assert_not_awaited()
    executor.resume_for_issue.assert_not_awaited()
