"""The question cards outbox on a real database (spec 2026-12-10, sections 10 and 12).

A card queued in a caller's transaction exists only if that transaction
commits. One live card per subject, person and chat. A claim takes each due
card once, oldest first, even with two senders at once; each outcome writes
only a card that is being sent. A dry run end to end: queued through the
sender, claimed, stored as dry_run with where it would have gone, and the
card reads back as it was built.
"""

from __future__ import annotations

import asyncio
import importlib
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from embry0.settings.layers import resolve
from embry0.settings.sections import CATALOG
from embry0.storage.database import DatabasePool

pytestmark = [pytest.mark.requires_postgres]

NOW = datetime(2026, 12, 10, 9, 0, tzinfo=UTC)


def _module(name: str) -> Any:
    try:
        return importlib.import_module(name)
    except ModuleNotFoundError:
        pytest.fail(f"{name} is part of question cards (spec 2026-12-10)")


def _cards(db: DatabasePool) -> Any:
    return _module("embry0.storage.repositories.question_cards").QuestionCardsRepository(db)


def _conversations(db: DatabasePool) -> Any:
    return _module("embry0.storage.repositories.chat_conversations").ChatConversationsRepository(db)


def _built(subject_id: str = "job-1") -> Any:
    pause = _module("embry0.interactive.builders.pauses").JobPause(
        job_id=subject_id,
        repo="acme/widgets",
        title="Fix the login",
        message="Review failed after 3 attempts",
        reason="max_retries",
        options=("continue_retrying", "abandon"),
    )
    return _module("embry0.interactive.builders").build(pause, dashboard_url="https://dash.example.com")


async def _people(db: DatabasePool) -> None:
    for table in ("chat_conversations", "question_cards"):
        assert await db.fetchval("SELECT to_regclass($1)", table) is not None, (
            f"{table} is a question cards table (migrations 167 and 168)"
        )
    await db.execute("INSERT INTO people (id, name) VALUES ('per-ada', 'Ada'), ('per-bob', 'Bob')")
    await db.execute(
        "INSERT INTO chat_conversations (id, channel, kind, person_id, conversation_id, service_url, platform_user_id, "
        "state) VALUES ('chat-000000000001', 'teams', 'personal', 'per-ada', 'a:ada', 'https://smba.example.test/', "
        "'29:ada', 'active'), ('chat-000000000002', 'teams', 'personal', 'per-bob', NULL, '', NULL, 'installing')"
    )


async def _state(db: DatabasePool, card_id: str) -> dict[str, Any]:
    return dict(await db.fetchrow("SELECT * FROM question_cards WHERE id = $1", card_id))


async def test_a_card_queued_in_a_transaction_exists_only_if_it_commits(db_with_migrations: DatabasePool) -> None:
    db = db_with_migrations
    await _people(db)
    cards = _cards(db)
    with pytest.raises(RuntimeError, match="the subject's change failed"):
        async with db.transaction() as conn:
            assert await cards.queue(_built(), channel="teams", recipient_person_id="per-ada", conn=conn)
            raise RuntimeError("the subject's change failed")
    assert await db.fetchval("SELECT count(*) FROM question_cards") == 0, "no card for a change that rolled back"
    async with db.transaction() as conn:
        card_id = await cards.queue(_built(), channel="teams", recipient_person_id="per-ada", conn=conn)
    row = await _state(db, card_id)
    assert (row["state"], row["subject_kind"], row["subject_id"], row["job_id"], row["repo"]) == (
        "queued",
        "pause",
        "job-1",
        "job-1",
        "acme/widgets",
    )
    assert [o["id"] for o in row["options"]] == ["continue_retrying", "abandon"]
    assert row["options"][1] == {"id": "abandon", "label": "Stop", "action": "resume", "value": "abandon"}
    assert await cards.queue(_built(), channel="teams", recipient_person_id="per-ada") is None, (
        "a live card of the same subject to the same person: none is queued again"
    )
    assert await cards.queue(_built(), channel="teams", recipient_person_id="per-bob"), "another person's card is"
    with pytest.raises(ValueError, match="a person or a chat"):
        await cards.queue(_built("job-2"), channel="teams")


async def test_a_claim_takes_each_due_card_once_oldest_first(db_with_migrations: DatabasePool) -> None:
    db = db_with_migrations
    await _people(db)
    cards = _cards(db)
    ids = [await cards.queue(_built(f"job-{i}"), channel="teams", recipient_person_id="per-ada") for i in range(6)]
    for i, card_id in enumerate(ids):
        await db.execute(
            "UPDATE question_cards SET next_attempt_at = $2 WHERE id = $1", card_id, NOW - timedelta(minutes=10 - i)
        )
    await db.execute("UPDATE question_cards SET next_attempt_at = $2 WHERE id = $1", ids[5], NOW + timedelta(minutes=1))
    first, second = await asyncio.gather(cards.claim(now=NOW, limit=3), cards.claim(now=NOW, limit=3))
    taken = [r["id"] for r in first] + [r["id"] for r in second]
    assert sorted(taken) == sorted(ids[:5]), "two senders at once: each due card is claimed once, none not yet due"
    assert [r["id"] for r in first] == sorted((r["id"] for r in first), key=ids.index), "oldest due first"
    assert {r["state"] for r in first + second} == {"sending"}
    assert await cards.claim(now=NOW, limit=10) == [], "a card being sent is not claimed again"


async def test_each_outcome_writes_only_a_card_being_sent(db_with_migrations: DatabasePool) -> None:
    db = db_with_migrations
    await _people(db)
    cards = _cards(db)
    card_id = await cards.queue(_built(), channel="teams", recipient_person_id="per-ada")
    await cards.sent(card_id, conversation_ref="chat-000000000001", activity_id="m-1", now=NOW)
    assert (await _state(db, card_id))["state"] == "queued", "a card nobody claimed is not marked sent"
    await cards.claim(now=datetime.now(UTC), limit=1)
    await cards.failed_attempt(card_id, error="503", retry_at=NOW + timedelta(seconds=20), now=NOW)
    row = await _state(db, card_id)
    assert (row["state"], row["attempts"], row["failing_since"], row["last_error"]) == ("queued", 1, NOW, "503")
    await cards.claim(now=NOW + timedelta(seconds=20), limit=1)
    await cards.failed_attempt(
        card_id, error="429", retry_at=NOW + timedelta(minutes=1), now=NOW + timedelta(seconds=20)
    )
    assert (await _state(db, card_id))["failing_since"] == NOW, "the run of failures keeps its first time"
    await cards.claim(now=NOW + timedelta(minutes=1), limit=1)
    later = NOW + timedelta(minutes=2)
    await cards.sent(card_id, conversation_ref="chat-000000000001", activity_id="m-1", now=later)
    row = await _state(db, card_id)
    assert (row["state"], row["activity_id"], row["sent_at"], row["failing_since"], row["attempts"]) == (
        "sent",
        "m-1",
        later,
        None,
        3,
    ), "a send that worked clears the run of failures"
    with pytest.raises(ValueError, match="not 'sent'"):
        await cards.end_unsent(card_id, state="sent", error=None, now=NOW, attempted=False)


async def test_a_card_a_stopped_sender_held_goes_back_in_the_queue(db_with_migrations: DatabasePool) -> None:
    db = db_with_migrations
    await _people(db)
    cards = _cards(db)
    card_id = await cards.queue(_built(), channel="teams", recipient_person_id="per-ada")
    await cards.claim(now=datetime.now(UTC), limit=1)
    assert await cards.requeue_stale(before=datetime.now(UTC) - timedelta(minutes=10), now=NOW) == 0
    assert await cards.requeue_stale(before=datetime.now(UTC) + timedelta(seconds=1), now=NOW) == 1
    assert (await _state(db, card_id))["state"] == "queued"


async def test_the_conversations_a_sender_reads_and_marks(db_with_migrations: DatabasePool) -> None:
    db = db_with_migrations
    await _people(db)
    conversations = _conversations(db)
    assert (await conversations.personal("per-ada", channel="teams"))["conversation_id"] == "a:ada"
    assert await conversations.personal("per-nobody", channel="teams") is None
    assert await conversations.platform_users(["per-bob", "per-ada"], channel="teams") == {"per-ada": "29:ada"}, (
        "only an active conversation's platform user"
    )
    await conversations.mark_gone("chat-000000000001", state="uninstalled_by_user", now=NOW)
    row = await conversations.get("chat-000000000001")
    assert (row["state"], row["removed_at"]) == ("uninstalled_by_user", NOW)
    with pytest.raises(ValueError, match="not 'active'"):
        await conversations.mark_gone("chat-000000000001", state="active", now=NOW)


async def test_a_dry_run_end_to_end_stores_the_card_as_built(db_with_migrations: DatabasePool) -> None:
    db = db_with_migrations
    await _people(db)
    section = CATALOG.get("question_cards")
    assert section is not None, "question_cards is a section of the settings document"
    model = resolve(section, {"enabled": True, "dry_run": True}, []).model

    class _Read:
        def deployment(self) -> Any:
            return model

        def repo(self, repo: str | None) -> Any:
            return model

    async def read() -> Any:
        return _Read()

    sender = _module("embry0.interactive.sender").CardSender(
        settings=read, cards=_cards(db), conversations=_conversations(db)
    )
    built = _built()
    ada = await sender.enqueue(built, person_id="per-ada")
    bob = await sender.enqueue(built, person_id="per-bob")
    assert await sender.tick() == {"dry_run": 2}
    for card_id, ref in ((ada, "chat-000000000001"), (bob, None)):
        row = await _state(db, card_id)
        assert (row["state"], row["conversation_ref"], row["activity_id"]) == ("dry_run", ref, None), (
            "stored as dry_run, never sent, with where it would have gone when that is known"
        )
    card = _module("embry0.interactive.card").Card.model_validate((await _state(db, ada))["card"])
    assert card == built.card, "the stored card reads back as it was built"
