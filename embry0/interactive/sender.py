"""The card sender (spec 2026-12-10, section 12): the outbox of question cards, and what becomes of each one.

Whoever asks a question builds its card and queues it (:meth:`CardSender.enqueue`),
in the transaction that changes the question's subject when there is one, so
a crash leaves a queued card, never a question without one. Each tick of the
sender then reads the ``question_cards`` section and, while ``enabled`` is
true, claims the cards that are due and, one at a time, so two sends never
go to one conversation at once:

- a card past its expiry is ``expired``, unsent, and one whose stored card
  this release does not read is ``failed``;
- with ``dry_run`` on, a card is stored ``dry_run`` and logged, and nothing is sent;
- a card whose person has no conversation with the bot yet, or whose channel
  is not set up here, waits, and is looked at again later;
- a card whose person removed the app, or whose chat removed the bot, is
  ``undeliverable``, and so is one whose person or chat is gone;
- otherwise it is sent through its channel: ``sent``, with the platform's
  id of the message. A channel that is busy or failing (:class:`RetryLater`,
  or any error it did not name) is tried again later, after exponential
  backoff with jitter or the wait the platform named, and an hour of failed
  sends fails the card. A card the platform finds too large is sent once
  more without its images and with a shorter body.

While ``enabled`` is false a tick sends nothing, and queued cards wait.
"""

from __future__ import annotations

import asyncio
import random
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Final, Protocol

import asyncpg
import structlog
from pydantic import ValidationError

from embry0.interactive.builders import BuiltCard
from embry0.interactive.card import Card
from embry0.interactive.channel import Address, ChannelError, InteractiveChannel, TooLarge, Undeliverable
from embry0.settings.layers import PerRepository
from embry0.settings.sections.question_cards import QuestionCardsSettings

logger = structlog.get_logger(__name__)

#: How often the sender looks for due cards when nothing wakes it.
POLL_SECONDS: Final = 5.0
#: The most cards one tick claims.
BATCH: Final = 50
#: A card claimed this long ago and never finished was claimed by a sender that stopped: it goes back in the queue.
SENDING_LEASE: Final = timedelta(minutes=10)
#: How long a card that cannot be sent yet (no conversation, no channel) waits before it is looked at again.
WAIT_RECHECK: Final = timedelta(minutes=10)
#: How long a run of failed sends lasts before the card fails.
FAIL_AFTER: Final = timedelta(hours=1)
#: The first retry's delay, doubled for each attempt after it up to :data:`RETRY_MAX`, before jitter.
RETRY_BASE: Final = timedelta(seconds=10)
RETRY_MAX: Final = timedelta(minutes=10)


class _Cards(Protocol):
    async def queue(
        self,
        built: BuiltCard,
        *,
        channel: str,
        recipient_person_id: str | None = ...,
        conversation_ref: str | None = ...,
        approvers: Sequence[str] = ...,
        reminder_of: str | None = ...,
        conn: asyncpg.Connection | None = ...,
    ) -> str | None: ...
    async def claim(self, *, now: datetime, limit: int) -> list[dict[str, Any]]: ...
    async def requeue_stale(self, *, before: datetime, now: datetime) -> int: ...
    async def sent(self, card_id: str, *, conversation_ref: str, activity_id: str, now: datetime) -> None: ...
    async def dry_run(self, card_id: str, *, conversation_ref: str | None, now: datetime) -> None: ...
    async def failed_attempt(self, card_id: str, *, error: str, retry_at: datetime, now: datetime) -> None: ...
    async def wait(self, card_id: str, *, why: str, until: datetime, now: datetime) -> None: ...
    async def end_unsent(
        self, card_id: str, *, state: str, error: str | None, now: datetime, attempted: bool
    ) -> None: ...


class _Conversations(Protocol):
    async def get(self, conversation_ref: str) -> dict[str, Any] | None: ...
    async def personal(self, person_id: str, *, channel: str) -> dict[str, Any] | None: ...
    async def platform_users(self, person_ids: Sequence[str], *, channel: str) -> dict[str, str]: ...
    async def mark_gone(self, conversation_ref: str, *, state: str, now: datetime) -> None: ...


@dataclass(frozen=True)
class _Where:
    """Where a card goes, or why it cannot go yet (``final``: it never will)."""

    address: Address | None
    why: str = ""
    final: bool = False


@dataclass
class CardSender:
    #: The ``question_cards`` section of the current snapshot, read at the top of every tick and every enqueue:
    #: ``scoped_reader(store, QUESTION_CARDS)`` in production.
    settings: Callable[[], Awaitable[PerRepository[QuestionCardsSettings]]]
    cards: _Cards
    conversations: _Conversations
    #: The interactive channels set up here, by name. A card whose channel is not among them waits.
    channels: Mapping[str, InteractiveChannel] = field(default_factory=dict)
    clock: Callable[[], datetime] = field(default=lambda: datetime.now(UTC))
    #: A number in [0, 1) for each retry's jitter.
    jitter: Callable[[], float] = field(default=random.random)
    _enabled: bool | None = field(default=None, init=False, repr=False)
    _wake: asyncio.Event = field(default_factory=asyncio.Event, init=False, repr=False)

    async def enqueue(
        self,
        built: BuiltCard,
        *,
        person_id: str | None = None,
        conversation_ref: str | None = None,
        approvers: Sequence[str] = (),
        reminder_of: str | None = None,
        conn: asyncpg.Connection | None = None,
    ) -> str | None:
        """Queue ``built`` for one person (``person_id``) or one chat (``conversation_ref``), on the deployment's
        first channel; the card's id, or None when a live card of the same subject goes there already.

        ``conn`` writes it in the caller's transaction. ``approvers`` are the people a group card shows its
        buttons to (at most 60).
        """
        if (person_id is None) == (conversation_ref is None):
            raise ValueError("a card goes to one person or to one chat")
        channel = (await self.settings()).deployment().channels[0]
        card_id = await self.cards.queue(
            built,
            channel=channel,
            recipient_person_id=person_id,
            conversation_ref=conversation_ref,
            approvers=approvers,
            reminder_of=reminder_of,
            conn=conn,
        )
        if card_id is not None:
            logger.info(
                "question_card_queued",
                card_id=card_id,
                subject_kind=built.subject_kind,
                subject_id=built.subject_id,
                channel=channel,
            )
            self.wake()
        return card_id

    def wake(self) -> None:
        """Look for due cards now rather than at the next poll."""
        self._wake.set()

    async def tick(self) -> dict[str, int]:
        """One pass: each due card claimed and seen to, while the section's ``enabled`` is true."""
        section = (await self.settings()).deployment()
        if section.enabled != self._enabled:
            logger.info(
                "question_cards_on" if section.enabled else "question_cards_off",
                reason="question_cards.enabled in the settings document",
                dry_run=section.dry_run,
            )
            self._enabled = section.enabled
        done: dict[str, int] = {}
        if not section.enabled:
            return done
        now = self.clock()
        stale = await self.cards.requeue_stale(before=now - SENDING_LEASE, now=now)
        if stale:
            logger.warning("question_cards_requeued", count=stale, reason="claimed by a sender that stopped")
        for row in await self.cards.claim(now=now, limit=BATCH):
            try:
                outcome = await self._one(row, section)
            except Exception:
                # The card stays claimed, and goes back in the queue once its claim is stale; the others go on.
                logger.warning("question_card_send_error", card_id=row.get("id"), exc_info=True)
                outcome = "error"
            done[outcome] = done.get(outcome, 0) + 1
        return done

    async def _one(self, row: Mapping[str, Any], section: QuestionCardsSettings) -> str:
        card_id = str(row["id"])
        now = self.clock()
        expires_at = row.get("expires_at")
        if isinstance(expires_at, datetime) and expires_at <= now:
            await self.cards.end_unsent(card_id, state="expired", error=None, now=now, attempted=False)
            return "expired"
        try:
            card = Card.model_validate(row["card"])
        except ValidationError:
            # A stored card this release does not read can never be sent: say so once, rather than every tick.
            await self.cards.end_unsent(
                card_id, state="failed", error="the stored card does not read", now=now, attempted=False
            )
            logger.warning("question_card_unreadable", card_id=card_id)
            return "failed"
        where = await self._where(row)
        if section.dry_run:
            await self.cards.dry_run(
                card_id, conversation_ref=where.address.conversation_ref if where.address else None, now=now
            )
            logger.info(
                "question_card_dry_run",
                card_id=card_id,
                subject_kind=row["subject_kind"],
                subject_id=row["subject_id"],
                channel=row["channel"],
                person_id=row.get("recipient_person_id"),
                conversation_ref=where.address.conversation_ref if where.address else row.get("conversation_ref"),
                not_reachable=where.why or None,
                card=card.model_dump(mode="json"),
            )
            return "dry_run"
        if where.address is None:
            if where.final:
                await self.cards.end_unsent(card_id, state="undeliverable", error=where.why, now=now, attempted=False)
                return "undeliverable"
            await self.cards.wait(card_id, why=where.why, until=now + WAIT_RECHECK, now=now)
            return "waiting"
        channel = self.channels.get(str(row["channel"]))
        if channel is None:
            why = f"no {row['channel']} channel is set up"
            await self.cards.wait(card_id, why=why, until=now + WAIT_RECHECK, now=now)
            return "waiting"
        return await self._send(row, card, where.address, channel)

    async def _send(self, row: Mapping[str, Any], card: Card, address: Address, channel: InteractiveChannel) -> str:
        card_id = str(row["id"])
        try:
            try:
                delivery = await channel.send(card, address)
            except TooLarge:
                logger.info("question_card_too_large", card_id=card_id, channel=channel.name)
                try:
                    delivery = await channel.send(card.shrunk(), address)
                except TooLarge as again:
                    now = self.clock()
                    await self.cards.end_unsent(card_id, state="failed", error=again.reason, now=now, attempted=True)
                    logger.warning("question_card_failed", card_id=card_id, reason=again.reason)
                    return "failed"
        except Undeliverable as exc:
            now = self.clock()
            gone = "uninstalled_by_user" if address.kind == "personal" else "removed"
            await self.conversations.mark_gone(address.conversation_ref, state=gone, now=now)
            await self.cards.end_unsent(card_id, state="undeliverable", error=exc.reason, now=now, attempted=True)
            logger.info("question_card_undeliverable", card_id=card_id, conversation_ref=address.conversation_ref)
            return "undeliverable"
        except Exception as exc:  # noqa: BLE001 - any other failure is a send to try again
            return await self._retry(row, exc)
        now = self.clock()
        await self.cards.sent(
            card_id, conversation_ref=address.conversation_ref, activity_id=delivery.message_id, now=now
        )
        logger.info("question_card_sent", card_id=card_id, channel=channel.name)
        return "sent"

    async def _retry(self, row: Mapping[str, Any], exc: Exception) -> str:
        card_id = str(row["id"])
        now = self.clock()
        reason = exc.reason if isinstance(exc, ChannelError) else f"{type(exc).__name__} while sending"
        if not isinstance(exc, ChannelError):
            logger.warning("question_card_send_error", card_id=card_id, exc_info=True)
        since = row.get("failing_since")
        started = since if isinstance(since, datetime) else now
        if now - started >= FAIL_AFTER:
            await self.cards.end_unsent(card_id, state="failed", error=reason, now=now, attempted=True)
            logger.warning("question_card_failed", card_id=card_id, reason=reason)
            return "failed"
        await self.cards.failed_attempt(card_id, error=reason, retry_at=now + self._delay(row, exc), now=now)
        return "retried"

    def _delay(self, row: Mapping[str, Any], exc: Exception) -> timedelta:
        """The wait before the next try: what the platform named, else exponential backoff with jitter."""
        named = getattr(exc, "retry_after", None)
        if isinstance(named, int | float) and named >= 0:
            return min(timedelta(seconds=float(named)), FAIL_AFTER)
        attempts = int(row.get("attempts") or 0)
        ceiling: timedelta = min(RETRY_BASE * (2 ** min(attempts, 16)), RETRY_MAX)
        return ceiling * (0.5 + float(self.jitter()) / 2)

    async def _where(self, row: Mapping[str, Any]) -> _Where:
        """The address a card goes to, or why it cannot go there yet."""
        channel = str(row["channel"])
        if row.get("conversation_ref"):
            found = await self.conversations.get(str(row["conversation_ref"]))
            if found is None:
                return _Where(None, "its chat is gone", final=True)
        elif row.get("recipient_person_id"):
            found = await self.conversations.personal(str(row["recipient_person_id"]), channel=channel)
            if found is None:
                return _Where(None, f"the person has no {channel} conversation with the bot yet")
        else:
            return _Where(None, "its person is gone", final=True)
        state = str(found["state"])
        if state in ("removed", "uninstalled_by_user"):
            return _Where(None, f"the conversation is {state.replace('_', ' ')}", final=True)
        if state != "active" or not found.get("conversation_id"):
            return _Where(None, f"the conversation is {state.replace('_', ' ')}")
        approvers = [str(p) for p in row.get("approvers") or ()]
        users: dict[str, str] = {}
        if found["kind"] == "group" and approvers:
            users = await self.conversations.platform_users(approvers, channel=channel)
        return _Where(
            Address(
                conversation_ref=str(found["id"]),
                channel=channel,
                kind=str(found["kind"]),
                conversation_id=str(found["conversation_id"]),
                service_url=str(found.get("service_url") or ""),
                tenant_id=str(found.get("tenant_id") or ""),
                view_users=tuple(users[p] for p in approvers if p in users),
            )
        )

    async def start(self) -> None:  # pragma: no cover - exercised by the app
        while True:
            claimed = 0
            try:
                done = await self.tick()
                claimed = sum(done.values())
                if done:
                    logger.info("question_cards_tick", **done)
            except Exception:
                logger.warning("question_cards_tick_failed", exc_info=True)
            if claimed >= BATCH:
                continue
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=POLL_SECONDS)
            except TimeoutError:
                pass
            self._wake.clear()
