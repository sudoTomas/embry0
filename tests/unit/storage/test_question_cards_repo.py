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

import asyncpg
import pytest
import structlog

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
    assert not await cards.begin_attempt(card_id, attempt_id="a-0", now=NOW), "nor is an attempt begun for it"
    await cards.claim(now=datetime.now(UTC), limit=1)
    assert await cards.begin_attempt(card_id, attempt_id="a-1", now=NOW)
    row = await _state(db, card_id)
    assert (row["attempt_id"], row["attempts"]) == ("a-1", 1), "an attempt is recorded, and counted, before the send"
    await cards.failed_attempt(card_id, error="503", retry_at=NOW + timedelta(seconds=20), now=NOW)
    row = await _state(db, card_id)
    assert (row["state"], row["attempts"], row["failing_since"], row["last_error"], row["attempt_id"]) == (
        "queued",
        1,
        NOW,
        "503",
        None,
    ), "a failed send is counted once, when it began"
    await cards.claim(now=NOW + timedelta(seconds=20), limit=1)
    await cards.failed_attempt(
        card_id, error="handling failed", retry_at=NOW + timedelta(minutes=1), now=NOW + timedelta(seconds=20)
    )
    row = await _state(db, card_id)
    assert (row["attempts"], row["failing_since"]) == (2, NOW), (
        "a card whose handling failed before any send is counted too, and the run of failures keeps its first time"
    )
    await cards.claim(now=NOW + timedelta(minutes=1), limit=1)
    await cards.begin_attempt(card_id, attempt_id="a-3", now=NOW)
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
    assert row["attempt_id"] is None, "and its attempt"
    with pytest.raises(ValueError, match="not 'sent'"):
        await cards.end_unsent(card_id, state="sent", error=None, now=NOW)


async def test_a_card_a_stopped_sender_held_is_never_sent_twice(db_with_migrations: DatabasePool) -> None:
    """A sender that stopped before it called the channel leaves a card that goes back in the queue as a failed
    attempt; one that stopped mid-send leaves a card whose send may have landed, which is failed, not sent again."""
    repo_module = _module("embry0.storage.repositories.question_cards")
    db = db_with_migrations
    await _people(db)
    cards = _cards(db)
    before = await cards.queue(_built("job-1"), channel="teams", recipient_person_id="per-ada")
    during = await cards.queue(_built("job-2"), channel="teams", recipient_person_id="per-ada")
    long_failing = await cards.queue(_built("job-3"), channel="teams", recipient_person_id="per-ada")
    await db.execute(
        "UPDATE question_cards SET failing_since = $2 WHERE id = $1", long_failing, NOW - timedelta(hours=2)
    )
    await cards.claim(now=datetime.now(UTC), limit=3)
    await cards.begin_attempt(during, attempt_id="a-1", now=datetime.now(UTC))
    fresh = await cards.recover_stale(
        before=datetime.now(UTC) - timedelta(minutes=10), now=NOW, fail_before=NOW - timedelta(hours=1)
    )
    assert fresh == {"failed": 0, "requeued": 0}, "a claim younger than the lease is left alone"
    done = await cards.recover_stale(
        before=datetime.now(UTC) + timedelta(seconds=1), now=NOW, fail_before=NOW - timedelta(hours=1)
    )
    assert done == {"failed": 2, "requeued": 1}, done
    requeued = await _state(db, before)
    assert (requeued["state"], requeued["attempts"], requeued["failing_since"], requeued["last_error"]) == (
        "queued",
        1,
        NOW,
        repo_module.SENDER_STOPPED,
    ), "stopped before the send: a failed attempt, tried again"
    unknown = await _state(db, during)
    assert (unknown["state"], unknown["last_error"], unknown["attempt_id"]) == (
        "failed",
        repo_module.OUTCOME_UNKNOWN,
        None,
    ), "stopped mid-send: the send may have landed, so it is not sent again"
    assert (await _state(db, long_failing))["state"] == "failed", "an hour of failed attempts fails it"


async def test_the_live_set_is_as_the_repository_says(db_with_migrations: DatabasePool) -> None:
    """Each state a card can be in: a second card of its subject to its recipient is refused exactly while the
    repository's is_live says the first is live."""
    repo_module = _module("embry0.storage.repositories.question_cards")
    db = db_with_migrations
    await _people(db)
    cards = _cards(db)
    wrong: list[str] = []
    for state in repo_module.STATES:
        first = await cards.queue(_built(f"j-{state}"), channel="teams", recipient_person_id="per-ada")
        await db.execute("UPDATE question_cards SET state = $2 WHERE id = $1", first, state)
        second = await cards.queue(_built(f"j-{state}"), channel="teams", recipient_person_id="per-ada")
        if (second is None) != repo_module.is_live(state):
            wrong.append(state)
    assert wrong == [], f"the index and is_live disagree on: {wrong}"


async def test_a_dry_run_card_is_live_as_a_sent_one(db_with_migrations: DatabasePool) -> None:
    """A dry run stores the card in place of sending it; queued again, its subject is not a second card, so a dry
    run counts what a live run would send."""
    db = db_with_migrations
    await _people(db)
    cards = _cards(db)
    first = await cards.queue(_built(), channel="teams", recipient_person_id="per-ada")
    await cards.claim(now=datetime.now(UTC) + timedelta(seconds=1), limit=1)
    await cards.dry_run(first, conversation_ref="chat-000000000001", now=NOW)
    assert (await _state(db, first))["state"] == "dry_run"
    assert await cards.queue(_built(), channel="teams", recipient_person_id="per-ada") is None, (
        "a subject a dry run stored for ada is not queued for her a second time"
    )


async def test_a_personal_chat_is_reached_through_its_person(db_with_migrations: DatabasePool) -> None:
    """A card for ada is keyed person:per-ada; one queued for her personal chat would be keyed chat:<ref>, a second
    key for the same person, so it is refused."""
    db = db_with_migrations
    await _people(db)
    cards = _cards(db)
    with pytest.raises(ValueError, match="reached through its person"):
        await cards.queue(_built(), channel="teams", conversation_ref="chat-000000000001")
    await db.execute(
        "INSERT INTO chat_conversations (id, channel, kind, name, conversation_id, state) "
        "VALUES ('chat-00000000000a', 'teams', 'group', 'room-a', '19:a@thread', 'active')"
    )
    assert await cards.queue(_built(), channel="teams", conversation_ref="chat-00000000000a"), "a group chat is"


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


async def _delivered(cards: Any, card_id: str, conversation_ref: str) -> None:
    """``card_id`` claimed and sent to ``conversation_ref``, as the sender records a send that worked."""
    claimed = [r["id"] for r in await cards.claim(now=datetime.now(UTC) + timedelta(seconds=1), limit=50)]
    assert card_id in claimed, f"{card_id} was due"
    await cards.sent(card_id, conversation_ref=conversation_ref, activity_id="m-1", now=NOW)


async def test_a_sent_card_keeps_its_subject_live_for_its_person(db_with_migrations: DatabasePool) -> None:
    """Sending a card records the conversation it went to; the card stays the one live card of its subject for its
    person, so the same subject queued again is not a second one."""
    db = db_with_migrations
    await _people(db)
    cards = _cards(db)
    first = await cards.queue(_built(), channel="teams", recipient_person_id="per-ada")
    await _delivered(cards, first, "chat-000000000001")
    assert await cards.queue(_built(), channel="teams", recipient_person_id="per-ada") is None, (
        "a card already sent to ada is live: the same subject queued for her again is not a second live card"
    )


async def test_a_reminder_waits_for_its_original_to_leave_the_live_set(db_with_migrations: DatabasePool) -> None:
    db = db_with_migrations
    await _people(db)
    cards = _cards(db)
    first = await cards.queue(_built(), channel="teams", recipient_person_id="per-ada")
    await _delivered(cards, first, "chat-000000000001")
    assert await cards.queue(_built(), channel="teams", recipient_person_id="per-ada", reminder_of=first) is None, (
        "a reminder is queued only once its original has left the live set"
    )
    await db.execute("UPDATE question_cards SET state = 'superseded' WHERE id = $1", first)
    assert await cards.queue(_built(), channel="teams", recipient_person_id="per-ada", reminder_of=first), (
        "once its original is superseded, the reminder is queued"
    )


async def test_deleting_people_or_chats_never_fails_on_their_cards(db_with_migrations: DatabasePool) -> None:
    """Two people, and two chats, each with a live card about one subject: deleting all four rows succeeds, and the
    cards stay."""
    db = db_with_migrations
    await _people(db)
    await db.execute(
        "INSERT INTO chat_conversations (id, channel, kind, name, conversation_id, state) VALUES "
        "('chat-00000000000a', 'teams', 'group', 'room-a', '19:a@thread', 'active'), "
        "('chat-00000000000b', 'teams', 'group', 'room-b', '19:b@thread', 'active')"
    )
    cards = _cards(db)
    for person in ("per-ada", "per-bob"):
        assert await cards.queue(_built(), channel="teams", recipient_person_id=person)
    for chat in ("chat-00000000000a", "chat-00000000000b"):
        assert await cards.queue(_built(), channel="teams", conversation_ref=chat)
    try:
        await db.execute("DELETE FROM people WHERE id IN ('per-ada', 'per-bob')")
        await db.execute("DELETE FROM chat_conversations WHERE id IN ('chat-00000000000a', 'chat-00000000000b')")
    except asyncpg.UniqueViolationError as exc:
        pytest.fail(f"deleting a person or a chat failed on the cards it had: {exc}")
    assert await db.fetchval("SELECT count(*) FROM question_cards WHERE state = 'queued'") == 4, "the cards stay"


async def test_one_notice_per_wait_run(db_with_migrations: DatabasePool) -> None:
    """A job waiting on a busy local model is parked again every 20 minutes or so: its notice is one card for the whole
    run, and a re-park queues nothing new. Once the job leaves the wait its card is superseded, and its next run gets
    one card more."""
    db = db_with_migrations
    await _people(db)
    cards = _cards(db)
    builders = _module("embry0.interactive.builders")
    info = _module("embry0.interactive.builders.info")

    def parked(until: datetime) -> Any:
        return builders.build(
            info.AccountWaitNotice(
                job_id="job-1", repo="acme/widgets", title="Fix", provider="custom", reason="local_busy", until=until
            )
        )

    first = await cards.queue(parked(NOW + timedelta(minutes=20)), channel="teams", recipient_person_id="per-ada")
    await _delivered(cards, first, "chat-000000000001")
    for minutes in (40, 60):
        assert (
            await cards.queue(parked(NOW + timedelta(minutes=minutes)), channel="teams", recipient_person_id="per-ada")
            is None
        ), "a re-park within the run queues nothing new, even once the run's card was sent"
    assert await cards.end_subject("info", "wait:job-1", state="superseded", now=NOW) == [first], (
        "the job left the wait: its run's card is superseded"
    )
    assert await cards.queue(parked(NOW + timedelta(hours=3)), channel="teams", recipient_person_id="per-ada"), (
        "the job's next run gets one card more"
    )
    assert await db.fetchval("SELECT count(*) FROM question_cards WHERE subject_kind = 'info'") == 2


async def test_a_dry_run_card_ends_with_its_subject_so_its_next_occurrence_is_carded(
    db_with_migrations: DatabasePool,
) -> None:
    """A pause's subject is its job. Job J paused during a dry run has a dry-run card, which keeps J's pause from a
    second card (and says so at debug); when J's pause resolves the card is superseded, and J's next pause, after
    the dry run is off, queues a card of its own."""
    db = db_with_migrations
    await _people(db)
    cards = _cards(db)
    first = await cards.queue(_built("job-J"), channel="teams", recipient_person_id="per-ada")
    await cards.claim(now=datetime.now(UTC) + timedelta(seconds=1), limit=1)
    await cards.dry_run(first, conversation_ref="chat-000000000001", now=NOW)
    with structlog.testing.capture_logs() as logs:
        assert await cards.queue(_built("job-J"), channel="teams", recipient_person_id="per-ada") is None
    assert [(e["log_level"], e["card_id"], e["state"]) for e in logs if e["event"] == "question_card_already_live"] == [
        ("debug", first, "dry_run")
    ], "a card not queued because one is live says so, naming the live card"
    assert await cards.end_subject("pause", "job-J", state="superseded", now=NOW) == [first], (
        "J's pause resolved: its dry-run card is superseded as a sent one would be"
    )
    assert (await _state(db, first))["state"] == "superseded"
    assert await cards.queue(_built("job-J"), channel="teams", recipient_person_id="per-ada"), (
        "J's next pause queues a card of its own"
    )


async def test_ending_a_subject_leaves_a_card_being_sent_or_applied(db_with_migrations: DatabasePool) -> None:
    db = db_with_migrations
    await _people(db)
    await db.execute(
        "INSERT INTO chat_conversations (id, channel, kind, name, conversation_id, state) "
        "VALUES ('chat-00000000000a', 'teams', 'group', 'room-a', '19:a@thread', 'active')"
    )
    cards = _cards(db)
    queued = await cards.queue(_built("job-S"), channel="teams", recipient_person_id="per-ada")
    sending = await cards.queue(_built("job-S"), channel="teams", recipient_person_id="per-bob")
    answered = await cards.queue(_built("job-S"), channel="teams", conversation_ref="chat-00000000000a")
    await db.execute("UPDATE question_cards SET state = 'sending' WHERE id = $1", sending)
    await db.execute("UPDATE question_cards SET state = 'answered' WHERE id = $1", answered)
    assert await cards.end_subject("pause", "job-S", state="withdrawn", now=NOW) == [queued]
    assert [(await _state(db, c))["state"] for c in (queued, sending, answered)] == [
        "withdrawn",
        "sending",
        "answered",
    ], "a card being sent is its sender's to finish, and one pressed is its answer's"
    with pytest.raises(ValueError, match="not 'failed'"):
        await cards.end_subject("pause", "job-S", state="failed", now=NOW)
