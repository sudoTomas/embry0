"""The card sender (spec 2026-12-10, section 12): what becomes of each queued card, with a fake channel.

Nothing is sent while the section's switch is off. In a dry run each card is
stored as dry_run and logged by its id, kind, subject and counts, and no
channel is called. Otherwise a card goes to its person's personal
conversation, or its chat, named by its card's id and the attempt's; one with
nowhere to go yet waits 10 minutes, one whose person removed the app is
undeliverable, and a group card none of whose approvers can be reached waits
rather than show everyone its buttons. A send is recorded before the channel
is called and given 30 seconds; one that fails is tried again after backoff
from 10 seconds up to 10 minutes, or the wait the platform named, and an hour
of failures fails the card. A send that worked is written up to 3 times,
never sent again. A card whose handling fails is a failed attempt too. Every
timing is pinned here as the spec states it, never read from the sender's own
constants.
"""

from __future__ import annotations

import asyncio
import dataclasses
import inspect
import typing
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
import structlog

from embry0.settings.layers import resolve
from embry0.settings.sections import CATALOG
from tests.unit.interactive import core

NOW = datetime(2026, 12, 10, 9, 0, tzinfo=UTC)


class _Reader:
    """The section as a loop reads it: the deployment's values."""

    def __init__(self, **values: Any) -> None:
        section = CATALOG.get("question_cards")
        if section is None:
            pytest.fail("question_cards is a section of the settings document")
        self.model = resolve(section, values, []).model

    def deployment(self) -> Any:
        return self.model

    def repo(self, repo: str | None) -> Any:
        return self.model


@dataclass
class _Cards:
    """The question_cards repository as the sender uses it, in memory, with the same rules for each write."""

    rows: dict[str, dict[str, Any]] = field(default_factory=dict)
    queued: list[dict[str, Any]] = field(default_factory=list)
    recovered: list[dict[str, datetime]] = field(default_factory=list)
    #: How many writes of a send's outcome fail before one lands.
    sent_failures: int = 0
    #: Each write of a send's outcome and each stale recovery, in the order the sender made them.
    calls: list[str] = field(default_factory=list)

    async def queue(self, built: Any, **kw: Any) -> str | None:
        self.queued.append({"built": built, **kw})
        return f"qcard-{len(self.queued):012x}"

    async def claim(self, *, now: datetime, limit: int) -> list[dict[str, Any]]:
        due = [r for r in self.rows.values() if r["state"] == "queued" and r["next_attempt_at"] <= now][:limit]
        for row in due:
            row.update(state="sending", attempt_id=None)
        return [dict(r) for r in due]

    async def recover_stale(self, *, before: datetime, now: datetime, fail_before: datetime) -> dict[str, int]:
        self.calls.append("recover_stale")
        self.recovered.append({"before": before, "fail_before": fail_before})
        return {"failed": 0, "requeued": 0}

    async def begin_attempt(self, card_id: str, *, attempt_id: str, now: datetime) -> bool:
        row = self.rows[card_id]
        if row["state"] != "sending":
            return False
        row.update(attempt_id=attempt_id, attempts=row["attempts"] + 1)
        return True

    async def sent(self, card_id: str, *, conversation_ref: str, activity_id: str, now: datetime) -> bool:
        self.calls.append(f"sent {card_id}")
        if self.sent_failures:
            self.sent_failures -= 1
            raise ConnectionError("the database went away")
        if self.rows[card_id]["state"] != "sending":
            return False
        self.rows[card_id].update(
            state="sent", conversation_ref=conversation_ref, activity_id=activity_id, sent_at=now, attempt_id=None
        )
        return True

    async def dry_run(self, card_id: str, *, conversation_ref: str | None, now: datetime) -> None:
        self.rows[card_id].update(state="dry_run", conversation_ref=conversation_ref, attempt_id=None)

    async def failed_attempt(self, card_id: str, *, error: str, retry_at: datetime, now: datetime) -> None:
        row = self.rows[card_id]
        counted = 1 if row.get("attempt_id") is None else 0
        row.update(state="queued", last_error=error, next_attempt_at=retry_at, attempts=row["attempts"] + counted)
        row.update(attempt_id=None, failing_since=row["failing_since"] or now)

    async def wait(self, card_id: str, *, why: str, until: datetime, now: datetime) -> None:
        self.rows[card_id].update(state="queued", last_error=why, next_attempt_at=until, attempt_id=None)

    async def end_unsent(self, card_id: str, *, state: str, error: str | None, now: datetime) -> None:
        self.rows[card_id].update(state=state, last_error=error or self.rows[card_id]["last_error"], attempt_id=None)


@dataclass
class _Conversations:
    rows: dict[str, dict[str, Any]] = field(default_factory=dict)
    gone: list[tuple[str, str]] = field(default_factory=list)

    async def get(self, conversation_ref: str) -> dict[str, Any] | None:
        return self.rows.get(conversation_ref)

    async def personal(self, person_id: str, *, channel: str) -> dict[str, Any] | None:
        return next((r for r in self.rows.values() if r["kind"] == "personal" and r["person_id"] == person_id), None)

    async def platform_users(self, person_ids: Any, *, channel: str) -> dict[str, str]:
        return {
            r["person_id"]: r["platform_user_id"]
            for r in self.rows.values()
            if r["kind"] == "personal" and r["state"] == "active" and r["person_id"] in set(person_ids)
        }

    async def mark_gone(self, conversation_ref: str, *, state: str, now: datetime) -> None:
        self.gone.append((conversation_ref, state))
        self.rows[conversation_ref]["state"] = state


@dataclass
class _Channel:
    name: str = "teams"
    capabilities: Any = None
    #: What each send does, in turn: an exception to raise, or None to deliver.
    script: list[BaseException | None] = field(default_factory=list)
    #: Each send: the card, where, the card's id and the attempt's.
    sent: list[tuple[Any, Any, str, str]] = field(default_factory=list)
    #: Whether a send never returns.
    hangs: bool = False
    #: The cards' rows, to read each one as it stands when the channel is called.
    cards: Any = None
    #: Each send: the card's attempt id and attempt count as its row held them when the channel was called.
    seen: list[tuple[Any, Any]] = field(default_factory=list)

    async def send(self, card: Any, to: Any, *, card_id: str, attempt_id: str) -> Any:
        if self.cards is not None:
            row = self.cards.rows[card_id]
            self.seen.append((row.get("attempt_id"), row.get("attempts")))
        self.sent.append((card, to, card_id, attempt_id))
        if self.hangs:
            await asyncio.Event().wait()
        outcome = self.script.pop(0) if self.script else None
        if outcome is not None:
            raise outcome
        return core("channel").Delivery(card_id=card_id, address=to, message_id=f"msg-{len(self.sent)}")

    async def update(self, delivery: Any, card: Any, view: str) -> None:
        raise AssertionError("the sender edits nothing")

    def parse_action(self, request: Any) -> Any:
        raise AssertionError("the sender reads no press")


def _card(**kw: Any) -> dict[str, Any]:
    card = core("card").Card(title="A question", body="b" * 3000, **kw)
    return card.model_dump(mode="json")


def _row(card_id: str = "qcard-000000000001", **kw: Any) -> dict[str, Any]:
    chat = kw.get("conversation_ref")
    person = kw.get("recipient_person_id", "per-ada")
    return {
        "id": card_id,
        "recipient_key": f"chat:{chat}" if chat else f"person:{person}",
        "subject_kind": "pause",
        "subject_id": "job-1",
        "recipient_person_id": "per-ada",
        "conversation_ref": None,
        "approvers": [],
        "card": _card(),
        "state": "queued",
        "channel": "teams",
        "attempts": 0,
        "attempt_id": None,
        "next_attempt_at": NOW,
        "failing_since": None,
        "last_error": None,
        "expires_at": None,
        **kw,
    }


def _personal(person: str = "per-ada", state: str = "active", ref: str = "chat-000000000001") -> dict[str, Any]:
    return {
        "id": ref,
        "channel": "teams",
        "kind": "personal",
        "person_id": person,
        "conversation_id": f"a:{person}" if state != "installing" else None,
        "service_url": "https://smba.example.test/emea/",
        "tenant_id": "tenant",
        "platform_user_id": f"29:{person}",
        "state": state,
    }


def _group(ref: str = "chat-00000000000g") -> dict[str, Any]:
    return {**_personal(ref=ref), "kind": "group", "person_id": None, "conversation_id": "19:g@thread"}


@dataclass
class _Rig:
    sender: Any
    cards: _Cards
    conversations: _Conversations
    clock: list[datetime]
    pauses: list[float]


def _rig(
    *rows: dict[str, Any],
    conversations: list[dict[str, Any]] = (),  # type: ignore[assignment]
    channel: Any = None,
    jitter: float = 0.0,
    send_timeout: timedelta | None = None,
    installers: dict[str, Any] | None = None,
    **settings: Any,
) -> _Rig:
    cards = _Cards({r["id"]: r for r in rows})
    convs = _Conversations({c["id"]: c for c in conversations})
    reader = _Reader(**settings)
    clock = [NOW]
    pauses: list[float] = []

    async def read() -> Any:
        return reader

    async def pause(seconds: float) -> None:
        pauses.append(seconds)

    extra: dict[str, Any] = {"send_timeout": send_timeout} if send_timeout is not None else {}
    if installers is not None:
        from dataclasses import fields as _fields

        taken = {f.name for f in _fields(core("sender").CardSender)}
        assert "installers" in taken, "CardSender takes the channels' installers (question cards step 3a)"
        extra["installers"] = installers
    if channel is not None and hasattr(channel, "cards"):
        channel.cards = cards
    sender = core("sender").CardSender(
        settings=read,
        cards=cards,
        conversations=convs,
        channels={"teams": channel} if channel is not None else {},
        clock=lambda: clock[0],
        jitter=lambda: jitter,
        sleep=pause,
        **extra,
    )
    return _Rig(sender, cards, convs, clock, pauses)


# ---- what is sent, and where ----


async def test_nothing_is_claimed_while_the_switch_is_off() -> None:
    channel = _Channel()
    rig = _rig(_row(), conversations=[_personal()], channel=channel)
    assert await rig.sender.tick() == {}, "a tick with the switch off does nothing"
    assert rig.cards.rows["qcard-000000000001"]["state"] == "queued" and channel.sent == [], "the card waits, unsent"
    assert rig.cards.recovered == [], "nor are stale claims looked at"


async def test_a_dry_run_stores_each_card_logs_its_id_kind_subject_and_counts_and_calls_no_channel() -> None:
    channel = _Channel()
    rig = _rig(
        _row(),
        _row("qcard-000000000002", recipient_person_id="per-bob"),
        conversations=[_personal()],
        channel=channel,
        enabled=True,
        dry_run=True,
    )
    with structlog.testing.capture_logs() as logs:
        assert await rig.sender.tick() == {"dry_run": 2}
    assert channel.sent == [], "a dry run sends nothing"
    assert [r["state"] for r in rig.cards.rows.values()] == ["dry_run", "dry_run"]
    assert rig.cards.rows["qcard-000000000001"]["conversation_ref"] == "chat-000000000001", "where it would have gone"
    logged = [e for e in logs if e["event"] == "question_card_dry_run"]
    assert [(e["card_id"], e["reachable"]) for e in logged] == [
        ("qcard-000000000001", True),
        ("qcard-000000000002", False),
    ]
    assert set(logged[0]) == {
        "event",
        "log_level",
        "card_id",
        "subject_kind",
        "subject_id",
        "channel",
        "reachable",
        "options",
        "items",
        "facts",
        "images",
        "links",
    }, "the card's id, kind, subject and counts: never its text, its person or its chat"
    assert logged[0]["options"] == 0 and logged[0]["facts"] == 0


async def test_a_card_goes_to_its_person_s_conversation_named_by_its_card_and_attempt() -> None:
    channel = _Channel()
    rig = _rig(_row(), conversations=[_personal()], channel=channel, enabled=True)
    assert await rig.sender.tick() == {"sent": 1}
    ((card, to, card_id, attempt_id),) = channel.sent
    assert (to.conversation_ref, to.conversation_id, to.kind, to.service_url) == (
        "chat-000000000001",
        "a:per-ada",
        "personal",
        "https://smba.example.test/emea/",
    )
    assert card.title == "A question"
    assert card_id == "qcard-000000000001", "the channel is told the card's id, which its buttons' data carries"
    assert attempt_id.startswith("qcard-000000000001."), "and the attempt's, the same for nothing else"
    row = rig.cards.rows["qcard-000000000001"]
    assert (row["state"], row["activity_id"], row["sent_at"], row["attempts"], row["attempt_id"]) == (
        "sent",
        "msg-1",
        NOW,
        1,
        None,
    ), "the attempt was recorded before the send, and its outcome after"


async def test_an_attempt_is_recorded_before_the_channel_is_called() -> None:
    """A sender that stops between the send and its write must leave the attempt recorded, so the stale recovery
    fails the card rather than sending it again: the channel is called only once the attempt is on the card's row."""
    channel = _Channel()
    rig = _rig(_row(), conversations=[_personal()], channel=channel, enabled=True)
    assert await rig.sender.tick() == {"sent": 1}
    ((_, _, _, attempt_id),) = channel.sent
    assert channel.seen == [(attempt_id, 1)], (
        "when the channel was called, the card's row held this attempt's id, counted: the attempt was recorded first"
    )


async def test_a_group_card_shows_its_reachable_approvers_their_own_view() -> None:
    channel = _Channel()
    row = _row(
        recipient_person_id=None, conversation_ref="chat-00000000000g", approvers=["per-bob", "per-ada", "per-eve"]
    )
    rig = _rig(
        row,
        conversations=[_group(), _personal("per-ada"), _personal("per-bob", ref="chat-000000000002")],
        channel=channel,
        enabled=True,
    )
    await rig.sender.tick()
    assert channel.sent[0][1].view_users == ("29:per-bob", "29:per-ada"), (
        "each approver reachable in Teams, in the card's order; one with no conversation sees the base view"
    )


async def test_a_group_card_whose_approvers_none_can_be_reached_waits() -> None:
    """With no approver's view the card's buttons would be everyone's in the chat: it is held instead."""
    channel = _Channel()
    row = _row(recipient_person_id=None, conversation_ref="chat-00000000000g", approvers=["per-bob", "per-eve"])
    rig = _rig(row, conversations=[_group(), _personal("per-bob", state="installing")], channel=channel, enabled=True)
    with structlog.testing.capture_logs() as logs:
        assert await rig.sender.tick() == {"waiting": 1}
    assert channel.sent == [], "never sent to the chat as a card anyone may answer"
    held = rig.cards.rows["qcard-000000000001"]
    assert (held["state"], held["last_error"]) == ("queued", "none of its 2 approvers can be reached in teams yet")
    assert any(e["event"] == "question_card_no_approver_reachable" for e in logs), "and it is logged"
    anyone = _row(recipient_person_id=None, conversation_ref="chat-00000000000g")
    rig = _rig(anyone, conversations=[_group()], channel=channel, enabled=True)
    assert await rig.sender.tick() == {"sent": 1}, "a group card that names no approver is anyone's, as designed"
    assert channel.sent[0][1].view_users == ()


@pytest.mark.parametrize(
    ("conversations", "channel", "why"),
    [
        ([], _Channel(), "the person has no teams conversation with the bot yet"),
        ([_personal(state="installing")], _Channel(), "the conversation is installing"),
        ([_personal()], None, "no teams channel is set up"),
    ],
    ids=["not-installed", "installing", "no-channel"],
)
async def test_a_card_with_nowhere_to_go_yet_waits_ten_minutes(conversations: list, channel: Any, why: str) -> None:
    rig = _rig(_row(), conversations=conversations, channel=channel, enabled=True)
    assert await rig.sender.tick() == {"waiting": 1}
    row = rig.cards.rows["qcard-000000000001"]
    assert (row["state"], row["last_error"], row["attempts"]) == ("queued", why, 0), "waiting is no failed attempt"
    assert row["next_attempt_at"] == NOW + timedelta(minutes=10), "it is looked at again 10 minutes later"


@pytest.mark.parametrize(
    ("row_kw", "conversations", "why"),
    [
        ({}, [_personal(state="uninstalled_by_user")], "the conversation is uninstalled by user"),
        ({"recipient_person_id": None, "conversation_ref": "chat-gone00000000"}, [], "its chat is gone"),
        ({"recipient_person_id": None, "recipient_key": "chat:chat-00000000000g"}, [], "its chat is gone"),
        ({"recipient_person_id": None, "recipient_key": "person:per-ada"}, [], "its person is gone"),
    ],
    ids=["app-removed", "chat-gone-while-claimed", "chat-deleted", "person-deleted"],
)
async def test_a_card_that_can_never_go_is_undeliverable(row_kw: dict[str, Any], conversations: list, why: str) -> None:
    """A deleted chat or person empties the card's column; the key it was queued under says which was deleted."""
    rig = _rig(_row(**row_kw), conversations=conversations, channel=_Channel(), enabled=True)
    assert await rig.sender.tick() == {"undeliverable": 1}
    row = rig.cards.rows["qcard-000000000001"]
    assert (row["state"], row["last_error"]) == ("undeliverable", why)


async def test_a_card_past_its_expiry_is_never_sent() -> None:
    channel = _Channel()
    rig = _rig(_row(expires_at=NOW - timedelta(seconds=1)), conversations=[_personal()], channel=channel, enabled=True)
    assert await rig.sender.tick() == {"expired": 1}
    assert rig.cards.rows["qcard-000000000001"]["state"] == "expired" and channel.sent == []


async def test_a_person_who_blocked_the_app_gets_no_more_cards() -> None:
    channel = _Channel(script=[core("channel").Undeliverable("MessageWritesBlocked")])
    rig = _rig(_row(), conversations=[_personal()], channel=channel, enabled=True)
    assert await rig.sender.tick() == {"undeliverable": 1}
    assert rig.cards.rows["qcard-000000000001"]["last_error"] == "MessageWritesBlocked"
    assert rig.conversations.gone == [("chat-000000000001", "uninstalled_by_user")], "marked, not retried"


async def test_a_card_too_large_is_sent_once_more_smaller() -> None:
    channel_mod = core("channel")
    image = {"object_key": "qa/final.png", "content_type": "image/png"}
    channel = _Channel(script=[channel_mod.TooLarge("MessageSizeTooBig")])
    rig = _rig(_row(card=_card(images=[image])), conversations=[_personal()], channel=channel, enabled=True)
    assert await rig.sender.tick() == {"sent": 1}
    first, second = (card for card, *_ in channel.sent)
    assert len(first.images) == 1 and second.images == () and len(second.body) < len(first.body)
    again = _Channel(script=[channel_mod.TooLarge("MessageSizeTooBig"), channel_mod.TooLarge("MessageSizeTooBig")])
    rig = _rig(_row(), conversations=[_personal()], channel=again, enabled=True)
    assert await rig.sender.tick() == {"failed": 1}, "once, not again"
    assert len(again.sent) == 2


async def test_a_stored_card_this_release_cannot_read_fails_once() -> None:
    channel = _Channel()
    rig = _rig(_row(card={"title": ""}), conversations=[_personal()], channel=channel, enabled=True)
    assert await rig.sender.tick() == {"failed": 1}, "a card that can never be sent is failed, not claimed every tick"
    assert rig.cards.rows["qcard-000000000001"]["last_error"] == "the stored card does not read"
    assert channel.sent == []


# ---- the timings, as the spec states them ----


@pytest.mark.parametrize(
    ("attempts", "jitter", "seconds"),
    [(0, 0.0, 5), (0, 1.0, 10), (1, 1.0, 20), (5, 1.0, 320), (6, 1.0, 600), (40, 1.0, 600)],
    ids=["first-least", "first-most", "doubled", "fifth", "capped", "far-past-the-cap"],
)
async def test_a_failed_send_backs_off_from_ten_seconds_to_ten_minutes_with_jitter(
    attempts: int, jitter: float, seconds: int
) -> None:
    channel = _Channel(script=[RuntimeError("connection reset")])
    rig = _rig(_row(attempts=attempts), conversations=[_personal()], channel=channel, jitter=jitter, enabled=True)
    assert await rig.sender.tick() == {"retried": 1}
    row = rig.cards.rows["qcard-000000000001"]
    assert row["next_attempt_at"] == NOW + timedelta(seconds=seconds), (
        f"after {attempts} attempts, with jitter {jitter}: {seconds} seconds"
    )
    assert (row["last_error"], row["failing_since"], row["attempts"]) == (
        "RuntimeError: connection reset",
        NOW,
        attempts + 1,
    )


@pytest.mark.parametrize(
    ("named", "seconds"),
    [(30, 30), (7200, 3600), (1e25, 3600), (float("inf"), 3600)],
    ids=["as-named", "at-most-an-hour", "a-wait-of-many-digits", "an-endless-wait"],
)
async def test_the_wait_a_platform_names_is_honoured_up_to_an_hour(named: float, seconds: int) -> None:
    channel = _Channel(script=[core("channel").RetryLater("429 Too Many Requests", retry_after=named)])
    rig = _rig(_row(), conversations=[_personal()], channel=channel, enabled=True)
    assert await rig.sender.tick() == {"retried": 1}
    assert rig.cards.rows["qcard-000000000001"]["next_attempt_at"] == NOW + timedelta(seconds=seconds)


@pytest.mark.parametrize(
    ("failing_for", "outcome"),
    [(timedelta(minutes=59, seconds=59), "retried"), (timedelta(hours=1), "failed")],
    ids=["just-under-an-hour", "an-hour"],
)
async def test_an_hour_of_failures_fails_the_card(failing_for: timedelta, outcome: str) -> None:
    channel = _Channel(script=[core("channel").RetryLater("503")])
    rig = _rig(_row(failing_since=NOW - failing_for), conversations=[_personal()], channel=channel, enabled=True)
    assert await rig.sender.tick() == {outcome: 1}
    assert rig.cards.rows["qcard-000000000001"]["state"] == ("queued" if outcome == "retried" else "failed")


async def test_a_send_is_given_thirty_seconds_and_one_that_hangs_is_tried_again() -> None:
    assert _rig().sender.send_timeout == timedelta(seconds=30), "a send may take 30 seconds"
    channel = _Channel(hangs=True)
    rig = _rig(
        _row(), conversations=[_personal()], channel=channel, send_timeout=timedelta(milliseconds=50), enabled=True
    )
    assert await asyncio.wait_for(rig.sender.tick(), timeout=10) == {"retried": 1}, "a hung send does not stall"
    row = rig.cards.rows["qcard-000000000001"]
    assert (row["state"], row["last_error"]) == ("queued", "TimeoutError: the send took longer than 0.05 seconds")


async def test_a_stale_claim_is_one_ten_minutes_old_and_its_failures_end_after_an_hour() -> None:
    rig = _rig(enabled=True)
    await rig.sender.tick()
    assert rig.cards.recovered == [{"before": NOW - timedelta(minutes=10), "fail_before": NOW - timedelta(hours=1)}]


def test_the_poll_and_the_batch() -> None:
    sender_mod = core("sender")
    assert (sender_mod.POLL_SECONDS, sender_mod.BATCH) == (5.0, 50), "a poll every 5 seconds, 50 cards a tick"


# ---- a send is never made twice, and every failure ends ----


@pytest.mark.parametrize(
    ("failures", "outcome", "pauses"),
    [(2, "sent", [1.0, 1.0]), (3, "unrecorded", [1.0, 1.0])],
    ids=["lands-on-the-third-write", "never-lands"],
)
async def test_the_outcome_of_a_send_that_worked_is_written_up_to_three_times_and_never_sent_again(
    failures: int, outcome: str, pauses: list[float]
) -> None:
    channel = _Channel()
    rig = _rig(_row(), conversations=[_personal()], channel=channel, enabled=True)
    rig.cards.sent_failures = failures
    assert await rig.sender.tick() == {outcome: 1}
    assert len(channel.sent) == 1, "the card was sent once"
    assert rig.pauses == pauses, "a second between writes"
    row = rig.cards.rows["qcard-000000000001"]
    if outcome == "unrecorded":
        assert (row["state"], row["attempt_id"]) == ("sending", channel.sent[0][3]), (
            "left with its attempt recorded, which the stale recovery fails rather than sending it again"
        )


async def test_an_outcome_that_never_wrote_is_logged_then_written_at_the_next_tick() -> None:
    """The delivered message's id and conversation are logged, and kept: the next tick writes them before the stale
    recovery looks, so the card keeps the message it is edited by, and is never sent again."""
    channel = _Channel()
    rig = _rig(_row(), conversations=[_personal()], channel=channel, enabled=True)
    rig.cards.sent_failures = 3
    with structlog.testing.capture_logs() as logs:
        assert await rig.sender.tick() == {"unrecorded": 1}
    (lost,) = [e for e in logs if e["event"] == "question_card_outcome_unrecorded"]
    assert (lost["activity_id"], lost["conversation_ref"]) == ("msg-1", "chat-000000000001"), (
        "the delivered message is named in the log"
    )
    with structlog.testing.capture_logs() as logs:
        assert await rig.sender.tick() == {}, "nothing is claimed again"
    row = rig.cards.rows["qcard-000000000001"]
    assert (row["state"], row["activity_id"], row["conversation_ref"]) == ("sent", "msg-1", "chat-000000000001"), (
        "the next tick wrote the outcome it kept"
    )
    assert any(e["event"] == "question_card_outcome_recorded_late" for e in logs)
    assert len(channel.sent) == 1, "sent once"


async def test_a_kept_outcome_is_written_before_the_stale_recovery_looks() -> None:
    """The recovery fails a card whose send was under way; written after it, a kept outcome would come too late and
    the card would be failed though its message reached the chat."""
    rig = _rig(_row(), conversations=[_personal()], channel=_Channel(), enabled=True)
    rig.cards.sent_failures = 3
    assert await rig.sender.tick() == {"unrecorded": 1}
    rig.cards.calls.clear()
    await rig.sender.tick()
    assert rig.cards.calls[:2] == ["sent qcard-000000000001", "recover_stale"], (
        f"the kept outcome is written first, then the stale recovery looks: {rig.cards.calls}"
    )


async def test_a_late_write_that_finds_its_card_ended_warns_naming_the_delivered_message() -> None:
    """Another sender's recovery, or its subject, ended the card first: its message reached the chat all the same."""
    rig = _rig(_row(), conversations=[_personal()], channel=_Channel(), enabled=True)
    rig.cards.sent_failures = 3
    assert await rig.sender.tick() == {"unrecorded": 1}
    rig.cards.rows["qcard-000000000001"]["state"] = "failed"
    with structlog.testing.capture_logs() as logs:
        await rig.sender.tick()
    late = [e for e in logs if e["event"] == "question_card_outcome_too_late"]
    assert [(e["log_level"], e["conversation_ref"], e["activity_id"]) for e in late] == [
        ("warning", "chat-000000000001", "msg-1")
    ], f"a warning naming the conversation and the message: {logs}"
    assert not any(e["event"] == "question_card_outcome_recorded_late" for e in logs), "it is not said to be recorded"


async def test_a_card_whose_handling_fails_is_a_failed_attempt_that_ends_after_an_hour() -> None:
    class _Broken(_Conversations):
        async def personal(self, person_id: str, *, channel: str) -> dict[str, Any] | None:
            raise ConnectionError("the database went away")

    rig = _rig(
        _row(),
        _row("qcard-000000000002", recipient_person_id=None, conversation_ref="chat-000000000001"),
        channel=_Channel(),
        enabled=True,
    )
    rig.sender.conversations = _Broken({"chat-000000000001": _personal()})
    with structlog.testing.capture_logs() as logs:
        assert await rig.sender.tick() == {"retried": 1, "sent": 1}, "one card's failure leaves the other sent"
    broken = rig.cards.rows["qcard-000000000001"]
    assert (broken["state"], broken["attempts"], broken["failing_since"]) == ("queued", 1, NOW), (
        "a failed attempt: counted, its clock started, tried again"
    )
    assert broken["last_error"] == "ConnectionError: the database went away"
    assert any(e["event"] == "question_card_handling_failed" for e in logs)
    rig.clock[0] = NOW + timedelta(hours=1)
    broken["next_attempt_at"] = rig.clock[0]
    assert await rig.sender.tick() == {"failed": 1}, "an hour of them ends it, rather than cycling for good"


# ---- the queue, and the interface ----


async def test_a_card_is_queued_for_one_person_or_one_chat_on_the_first_channel() -> None:
    builders, card_mod = core("builders"), core("card")
    built = builders.BuiltCard(
        subject_kind="info", subject_id="job-1", card=card_mod.Card(title="Waiting"), meanings={}
    )
    rig = _rig()
    assert await rig.sender.enqueue(built, person_id="per-ada") == "qcard-000000000001"
    assert rig.cards.queued[0]["channel"] == "teams" and rig.cards.queued[0]["recipient_person_id"] == "per-ada"
    for both_or_none in ({"person_id": "per-ada", "conversation_ref": "chat-1"}, {}):
        with pytest.raises(ValueError, match="one person or to one chat"):
            await rig.sender.enqueue(built, **both_or_none)


def test_a_channel_is_told_each_card_s_id_and_answers_a_view_request() -> None:
    """What step 2's Teams adapter needs without changing the interface: the card's id on every send and on every
    delivery (button data, image tokens, edits), and a group chat's request for one person's view."""
    channel_mod = core("channel")
    send = inspect.signature(channel_mod.InteractiveChannel.send).parameters
    assert {name: send[name].kind for name in ("card_id", "attempt_id") if name in send} == {
        "card_id": inspect.Parameter.KEYWORD_ONLY,
        "attempt_id": inspect.Parameter.KEYWORD_ONLY,
    }, "send names the card and the attempt"
    assert "card_id" in {f.name for f in dataclasses.fields(channel_mod.Delivery)}, (
        "a delivery names its card, so an edit does too"
    )
    view = channel_mod.ViewRequest(
        card_id="qcard-000000000001",
        actor=channel_mod.PlatformIdentity(kind="teams", value="oid"),
        delivery=channel_mod.Delivery(card_id="qcard-000000000001", address=None, message_id="m"),
    )
    assert view.card_id == "qcard-000000000001"
    assert "ViewRequest" in str(inspect.signature(channel_mod.InteractiveChannel.parse_action).return_annotation)
    assert isinstance(_Channel(), channel_mod.InteractiveChannel), "the fake channel implements it"


def test_the_interface_holds_what_steps_two_and_three_need() -> None:
    """An inbound request that is none of the three; both of the platform's names for a presser; whether the platform
    waits for a press's answer; and that answer, a view or a refusal."""
    channel_mod, actions = core("channel"), core("actions")
    annotation = str(inspect.signature(channel_mod.InteractiveChannel.parse_action).return_annotation)
    assert "Ignored" in annotation, "a typed message or another member joining is neither a press nor an event"
    assert channel_mod.Ignored(why="a typed message").why == "a typed message"
    who = channel_mod.PlatformIdentity(kind="teams", value="aad-object-id", user_id="29:abc")
    assert (who.value, who.user_id) == ("aad-object-id", "29:abc"), "the identity and the user id in the chat"
    press = channel_mod.Action(
        card_id="qcard-000000000001",
        choice_id="merge",
        actor=who,
        delivery=channel_mod.Delivery(card_id="qcard-000000000001", address=None, message_id="m"),
    )
    assert press.synchronous is True, "a press is answered at once unless it came as the Submit fallback"
    card = core("card").Card(title="Merged")
    replies = (actions.ViewReply(card=card, view="answered"), actions.Refusal(text="you aren't one of the approvers"))
    assert [type(r).__name__ for r in replies] == ["ViewReply", "Refusal"]
    assert set(typing.get_args(actions.PressReply)) == {actions.ViewReply, actions.Refusal}
    assert {"handle", "view_for"} <= set(dir(actions.CardActions))


# ---- installing the app for a card's person (step 3a) ----


class _Broken(Exception):
    """A failure of no particular kind: whatever an installer raises."""


@dataclass
class _Installer:
    """A channel's installer: who it was asked about, and what it does then (``makes``: the conversation it leaves)."""

    conversations: _Conversations | None = None
    makes: dict[str, Any] | None = None
    fails: bool = False
    asked: list[str] = field(default_factory=list)

    async def ensure(self, person_id: str) -> Any:
        self.asked.append(person_id)
        if self.fails:
            raise _Broken("the installer broke")
        if self.makes is not None and self.conversations is not None:
            self.conversations.rows[self.makes["id"]] = dict(self.makes)
        return SimpleNamespace(status="active" if self.makes else "requested", reason="")


async def test_a_card_s_person_with_no_conversation_is_installed_for_and_the_card_goes_once_they_are_reachable() -> (
    None
):
    channel = _Channel()
    installer = _Installer(makes=_personal())
    rig = _rig(_row(), conversations=[], channel=channel, enabled=True, installers={"teams": installer})
    installer.conversations = rig.conversations
    assert await rig.sender.tick() == {"sent": 1}, "an account the installer linked takes the card at once"
    assert installer.asked == ["per-ada"]


@pytest.mark.parametrize("state", ["none", "installing"])
async def test_while_the_install_is_awaited_the_card_waits_and_the_installer_is_asked_each_time(state: str) -> None:
    installer = _Installer()
    conversations = [] if state == "none" else [_personal(state="installing")]
    rig = _rig(_row(), conversations=conversations, channel=_Channel(), enabled=True, installers={"teams": installer})
    assert await rig.sender.tick() == {"waiting": 1}
    assert installer.asked == ["per-ada"], "the installer decides whether to ask the platform again"


async def test_an_installer_that_fails_leaves_the_card_waiting() -> None:
    installer = _Installer(fails=True)
    rig = _rig(_row(), conversations=[], channel=_Channel(), enabled=True, installers={"teams": installer})
    assert await rig.sender.tick() == {"waiting": 1}
    row = rig.cards.rows["qcard-000000000001"]
    assert (row["state"], row["last_error"]) == ("queued", "the person has no teams conversation with the bot yet")


async def test_a_dry_run_installs_nothing() -> None:
    installer = _Installer()
    rig = _rig(
        _row(), conversations=[], channel=_Channel(), enabled=True, dry_run=True, installers={"teams": installer}
    )
    assert await rig.sender.tick() == {"dry_run": 1}
    assert installer.asked == [], "a dry run sends nothing, and installs nothing either"


async def test_nothing_is_installed_for_a_channel_not_set_up_here() -> None:
    installer = _Installer()
    rig = _rig(_row(), conversations=[], channel=None, enabled=True, installers={"teams": installer})
    assert await rig.sender.tick() == {"waiting": 1}
    assert installer.asked == [], "a card that could not be sent installs nothing"


@pytest.mark.parametrize(
    ("row_kw", "conversations"),
    [
        ({}, [_personal()]),
        ({}, [_personal(state="uninstalled_by_user")]),
        ({"recipient_person_id": None, "conversation_ref": "chat-00000000000g"}, [_group()]),
    ],
    ids=["active", "app-removed", "a-chat-s-card"],
)
async def test_the_installer_is_asked_only_for_a_person_not_yet_reachable(
    row_kw: dict[str, Any], conversations: list
) -> None:
    installer = _Installer()
    rig = _rig(
        _row(**row_kw), conversations=conversations, channel=_Channel(), enabled=True, installers={"teams": installer}
    )
    await rig.sender.tick()
    assert installer.asked == []
