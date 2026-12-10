"""The card sender (spec 2026-12-10, section 12): what becomes of each queued card, with a fake channel.

Nothing is sent while the section's switch is off. In a dry run each card is
stored as dry_run and logged, and no channel is called. Otherwise a card goes
to its person's personal conversation, or its chat; one with nowhere to go
yet waits, one whose person removed the app is undeliverable, a channel that
is busy is tried again after backoff or the wait it named, an hour of
failures fails the card, and a card too large is sent once more, smaller.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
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
    rows: dict[str, dict[str, Any]] = field(default_factory=dict)
    queued: list[dict[str, Any]] = field(default_factory=list)

    async def queue(self, built: Any, **kw: Any) -> str | None:
        self.queued.append({"built": built, **kw})
        return f"qcard-{len(self.queued):012x}"

    async def claim(self, *, now: datetime, limit: int) -> list[dict[str, Any]]:
        due = [r for r in self.rows.values() if r["state"] == "queued" and r["next_attempt_at"] <= now][:limit]
        for row in due:
            row["state"] = "sending"
        return [dict(r) for r in due]

    async def requeue_stale(self, *, before: datetime, now: datetime) -> int:
        return 0

    async def sent(self, card_id: str, *, conversation_ref: str, activity_id: str, now: datetime) -> None:
        self.rows[card_id].update(state="sent", conversation_ref=conversation_ref, activity_id=activity_id, sent_at=now)

    async def dry_run(self, card_id: str, *, conversation_ref: str | None, now: datetime) -> None:
        self.rows[card_id].update(state="dry_run", conversation_ref=conversation_ref)

    async def failed_attempt(self, card_id: str, *, error: str, retry_at: datetime, now: datetime) -> None:
        row = self.rows[card_id]
        row.update(state="queued", last_error=error, next_attempt_at=retry_at, attempts=row["attempts"] + 1)
        row["failing_since"] = row["failing_since"] or now

    async def wait(self, card_id: str, *, why: str, until: datetime, now: datetime) -> None:
        self.rows[card_id].update(state="queued", last_error=why, next_attempt_at=until)

    async def end_unsent(self, card_id: str, *, state: str, error: str | None, now: datetime, attempted: bool) -> None:
        self.rows[card_id].update(state=state, last_error=error or self.rows[card_id]["last_error"])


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
    sent: list[tuple[Any, Any]] = field(default_factory=list)

    async def send(self, card: Any, to: Any) -> Any:
        self.sent.append((card, to))
        outcome = self.script.pop(0) if self.script else None
        if outcome is not None:
            raise outcome
        return core("channel").Delivery(address=to, message_id=f"msg-{len(self.sent)}")

    async def update(self, delivery: Any, card: Any, view: str) -> None:
        raise AssertionError("the sender edits nothing")

    def parse_action(self, request: Any) -> Any:
        raise AssertionError("the sender reads no press")


def _card(**kw: Any) -> dict[str, Any]:
    card = core("card").Card(title="A question", body="b" * 3000, **kw)
    return card.model_dump(mode="json")


def _row(card_id: str = "qcard-000000000001", **kw: Any) -> dict[str, Any]:
    return {
        "id": card_id,
        "subject_kind": "pause",
        "subject_id": "job-1",
        "recipient_person_id": "per-ada",
        "conversation_ref": None,
        "approvers": [],
        "card": _card(),
        "state": "queued",
        "channel": "teams",
        "attempts": 0,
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


def _sender(
    *rows: dict[str, Any], conversations: list[dict[str, Any]] = (), channel: Any = None, **settings: Any
) -> tuple[Any, _Cards, _Conversations]:
    cards = _Cards({r["id"]: r for r in rows})
    convs = _Conversations({c["id"]: c for c in conversations})
    reader = _Reader(**settings)
    clock = [NOW]

    async def read() -> Any:
        return reader

    sender = core("sender").CardSender(
        settings=read,
        cards=cards,
        conversations=convs,
        channels={"teams": channel} if channel is not None else {},
        clock=lambda: clock[0],
        jitter=lambda: 0.0,
    )
    sender.test_clock = clock
    return sender, cards, convs


async def test_nothing_is_claimed_while_the_switch_is_off() -> None:
    channel = _Channel()
    sender, cards, _ = _sender(_row(), conversations=[_personal()], channel=channel)
    assert await sender.tick() == {}, "a tick with the switch off does nothing"
    assert cards.rows["qcard-000000000001"]["state"] == "queued" and channel.sent == [], "the card waits, unsent"


async def test_a_dry_run_stores_and_logs_each_card_and_calls_no_channel() -> None:
    channel = _Channel()
    sender, cards, _ = _sender(
        _row(),
        _row("qcard-000000000002", recipient_person_id="per-bob"),
        conversations=[_personal()],
        channel=channel,
        enabled=True,
        dry_run=True,
    )
    with structlog.testing.capture_logs() as logs:
        assert await sender.tick() == {"dry_run": 2}
    assert channel.sent == [], "a dry run sends nothing"
    assert [r["state"] for r in cards.rows.values()] == ["dry_run", "dry_run"]
    assert cards.rows["qcard-000000000001"]["conversation_ref"] == "chat-000000000001", "where it would have gone"
    logged = [e for e in logs if e["event"] == "question_card_dry_run"]
    assert [e["card_id"] for e in logged] == ["qcard-000000000001", "qcard-000000000002"]
    assert logged[0]["card"]["title"] == "A question", "the card itself is logged"
    assert logged[1]["not_reachable"] == "the person has no teams conversation with the bot yet"


async def test_a_card_goes_to_its_person_s_conversation_and_records_the_message() -> None:
    channel = _Channel()
    sender, cards, _ = _sender(_row(), conversations=[_personal()], channel=channel, enabled=True)
    assert await sender.tick() == {"sent": 1}
    ((card, to),) = channel.sent
    assert (to.conversation_ref, to.conversation_id, to.kind, to.service_url) == (
        "chat-000000000001",
        "a:per-ada",
        "personal",
        "https://smba.example.test/emea/",
    )
    assert card.title == "A question"
    row = cards.rows["qcard-000000000001"]
    assert (row["state"], row["activity_id"], row["sent_at"]) == ("sent", "msg-1", NOW)


async def test_a_group_card_shows_its_approvers_their_own_view() -> None:
    group = {**_personal(ref="chat-00000000000g"), "kind": "group", "person_id": None, "conversation_id": "19:g@thread"}
    channel = _Channel()
    row = _row(
        recipient_person_id=None, conversation_ref="chat-00000000000g", approvers=["per-bob", "per-ada", "per-eve"]
    )
    sender, _, _ = _sender(
        row,
        conversations=[group, _personal("per-ada"), _personal("per-bob", ref="chat-000000000002")],
        channel=channel,
        enabled=True,
    )
    await sender.tick()
    assert channel.sent[0][1].view_users == ("29:per-bob", "29:per-ada"), (
        "each approver reachable in Teams, in the card's order; one with no conversation sees the base view"
    )


@pytest.mark.parametrize(
    ("conversations", "channel", "why"),
    [
        ([], _Channel(), "the person has no teams conversation with the bot yet"),
        ([_personal(state="installing")], _Channel(), "the conversation is installing"),
        ([_personal()], None, "no teams channel is set up"),
    ],
    ids=["not-installed", "installing", "no-channel"],
)
async def test_a_card_with_nowhere_to_go_yet_waits(conversations: list, channel: Any, why: str) -> None:
    sender, cards, _ = _sender(_row(), conversations=conversations, channel=channel, enabled=True)
    assert await sender.tick() == {"waiting": 1}
    row = cards.rows["qcard-000000000001"]
    assert (row["state"], row["last_error"], row["attempts"]) == ("queued", why, 0), "waiting is no failed attempt"
    assert row["next_attempt_at"] == NOW + core("sender").WAIT_RECHECK


@pytest.mark.parametrize(
    ("row_kw", "conversations"),
    [
        ({}, [_personal(state="uninstalled_by_user")]),
        ({"recipient_person_id": None, "conversation_ref": "chat-gone00000000"}, []),
        ({"recipient_person_id": None}, []),
    ],
    ids=["app-removed", "chat-gone", "person-gone"],
)
async def test_a_card_that_can_never_go_is_undeliverable(row_kw: dict[str, Any], conversations: list) -> None:
    sender, cards, _ = _sender(_row(**row_kw), conversations=conversations, channel=_Channel(), enabled=True)
    assert await sender.tick() == {"undeliverable": 1}
    assert cards.rows["qcard-000000000001"]["state"] == "undeliverable"


async def test_a_card_past_its_expiry_is_never_sent() -> None:
    channel = _Channel()
    sender, cards, _ = _sender(
        _row(expires_at=NOW - timedelta(seconds=1)), conversations=[_personal()], channel=channel, enabled=True
    )
    assert await sender.tick() == {"expired": 1}
    assert cards.rows["qcard-000000000001"]["state"] == "expired" and channel.sent == []


async def test_a_person_who_blocked_the_app_gets_no_more_cards() -> None:
    channel_mod = core("channel")
    channel = _Channel(script=[channel_mod.Undeliverable("MessageWritesBlocked")])
    sender, cards, convs = _sender(_row(), conversations=[_personal()], channel=channel, enabled=True)
    assert await sender.tick() == {"undeliverable": 1}
    assert cards.rows["qcard-000000000001"]["last_error"] == "MessageWritesBlocked"
    assert convs.gone == [("chat-000000000001", "uninstalled_by_user")], "their conversation is marked, not retried"


async def test_a_busy_channel_is_tried_again_after_the_wait_it_names_or_backoff_then_fails_after_an_hour() -> None:
    channel_mod, sender_mod = core("channel"), core("sender")
    channel = _Channel(
        script=[channel_mod.RetryLater("429 Too Many Requests", retry_after=30), RuntimeError("connection reset")]
    )
    sender, cards, _ = _sender(_row(), conversations=[_personal()], channel=channel, enabled=True)
    assert await sender.tick() == {"retried": 1}
    row = cards.rows["qcard-000000000001"]
    assert (row["next_attempt_at"], row["attempts"], row["failing_since"]) == (NOW + timedelta(seconds=30), 1, NOW), (
        "Retry-After is honoured, and the run of failures starts its clock"
    )
    sender.test_clock[0] = NOW + timedelta(seconds=30)
    assert await sender.tick() == {"retried": 1}
    assert row["last_error"] == "RuntimeError while sending", "an error the channel did not name is tried again"
    assert row["next_attempt_at"] == NOW + timedelta(seconds=30) + sender_mod.RETRY_BASE * 2 * 0.5, (
        "exponential backoff, the second attempt's doubled, with jitter"
    )
    channel.script = [channel_mod.RetryLater("503")]
    sender.test_clock[0] = row["next_attempt_at"] = NOW + sender_mod.FAIL_AFTER
    assert await sender.tick() == {"failed": 1}, "an hour of failed sends fails the card"
    assert (row["state"], row["last_error"]) == ("failed", "503")


async def test_a_card_too_large_is_sent_once_more_smaller() -> None:
    channel_mod = core("channel")
    image = {"object_key": "qa/final.png", "content_type": "image/png"}
    channel = _Channel(script=[channel_mod.TooLarge("MessageSizeTooBig")])
    sender, cards, _ = _sender(
        _row(card=_card(images=[image])), conversations=[_personal()], channel=channel, enabled=True
    )
    assert await sender.tick() == {"sent": 1}
    first, second = (card for card, _ in channel.sent)
    assert len(first.images) == 1 and second.images == () and len(second.body) < len(first.body)
    again = _Channel(script=[channel_mod.TooLarge("MessageSizeTooBig"), channel_mod.TooLarge("MessageSizeTooBig")])
    sender, cards, _ = _sender(_row(), conversations=[_personal()], channel=again, enabled=True)
    assert await sender.tick() == {"failed": 1}, "once, not again"
    assert len(again.sent) == 2


async def test_a_card_is_queued_for_one_person_or_one_chat_on_the_first_channel() -> None:
    builders, card_mod = core("builders"), core("card")
    built = builders.BuiltCard(
        subject_kind="info", subject_id="job-1", card=card_mod.Card(title="Waiting"), meanings={}
    )
    sender, cards, _ = _sender()
    assert await sender.enqueue(built, person_id="per-ada") == "qcard-000000000001"
    assert cards.queued[0]["channel"] == "teams" and cards.queued[0]["recipient_person_id"] == "per-ada"
    for both_or_none in ({"person_id": "per-ada", "conversation_ref": "chat-1"}, {}):
        with pytest.raises(ValueError, match="one person or to one chat"):
            await sender.enqueue(built, **both_or_none)


def test_a_channel_is_what_implements_the_interface() -> None:
    assert isinstance(_Channel(), core("channel").InteractiveChannel), "the protocol is what a channel implements"


async def test_a_stored_card_this_release_cannot_read_fails_once() -> None:
    channel = _Channel()
    sender, cards, _ = _sender(_row(card={"title": ""}), conversations=[_personal()], channel=channel, enabled=True)
    assert await sender.tick() == {"failed": 1}, "a card that can never be sent is failed, not claimed every tick"
    assert cards.rows["qcard-000000000001"]["last_error"] == "the stored card does not read"
    assert channel.sent == []


async def test_one_card_s_error_leaves_the_others_sent() -> None:
    class _Broken(_Conversations):
        async def personal(self, person_id: str, *, channel: str) -> dict[str, Any] | None:
            if person_id == "per-bob":
                raise ConnectionError("the database went away")
            return await super().personal(person_id, channel=channel)

    channel = _Channel()
    cards = _Cards({r["id"]: r for r in (_row(recipient_person_id="per-bob"), _row("qcard-000000000002"))})
    sender, _, _ = _sender(channel=channel, enabled=True)
    sender.cards, sender.conversations = cards, _Broken({"chat-000000000001": _personal()})
    with structlog.testing.capture_logs() as logs:
        assert await sender.tick() == {"error": 1, "sent": 1}
    assert cards.rows["qcard-000000000001"]["state"] == "sending", "left claimed: it is queued again once stale"
    assert cards.rows["qcard-000000000002"]["state"] == "sent"
    assert any(e["event"] == "question_card_send_error" and e["card_id"] == "qcard-000000000001" for e in logs)
