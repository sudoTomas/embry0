"""The card sender (spec 2026-12-10, section 12): the outbox of question cards, and what becomes of each one.

Whoever asks a question builds its card and queues it (:meth:`CardSender.enqueue`),
in the transaction that changes the question's subject when there is one, so
a crash leaves a queued card, never a question without one. Each tick of the
sender then reads the ``question_cards`` section and, while ``enabled`` is
true, claims the cards that are due and, one at a time, so two sends never
go to one conversation at once:

- a card past its expiry is ``expired``, unsent, and one whose stored card
  this release does not read is ``failed``;
- with ``dry_run`` on, a card is stored ``dry_run`` and logged by its id,
  kind, subject and counts, and nothing is sent;
- a card whose person has no conversation with the bot yet, whose channel is
  not set up here, or whose named approvers none of whom can be reached yet,
  waits, and is looked at again 10 minutes later; when its channel is set up
  and has an installer, the person is first made reachable if they can be
  (the Teams app is installed for them, at most once a day), outside a dry run;
- a card whose person removed the app, or whose chat removed the bot, is
  ``undeliverable``, and so is one whose person or chat is gone;
- otherwise it is sent through its channel: ``sent``, with the platform's
  id of the message.

A send is recorded before the channel is called (``attempt_id``), and is
given 30 seconds. One the channel refuses for now (:class:`RetryLater`), or
that fails or times out, is tried again after exponential backoff with
jitter, from 10 seconds up to 10 minutes, or after the wait the platform
named; an hour of failures fails the card. A card the platform finds too
large is sent once more without its images and with a shorter body. A card
whose handling fails before any send counts as a failed attempt, so it ends
too. After a send that worked, the write of its outcome is tried 3 times; if
none lands, the sender keeps the message's id and its conversation, logs
them, and writes them at the start of each tick until one does, before the
stale recovery looks at the card. A card a sender claimed and left for 10
minutes (it stopped, and with it what it kept) is failed if its send was
under way, since the send may have reached the chat, and otherwise goes back
in the queue as a failed attempt.

While ``enabled`` is false a tick sends nothing, and queued cards wait.
"""

from __future__ import annotations

import asyncio
import random
import secrets
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Final, Protocol

import asyncpg
import structlog
from pydantic import ValidationError

from embry0.interactive.builders import BuiltCard
from embry0.interactive.card import Card
from embry0.interactive.channel import Address, ChannelError, Delivery, InteractiveChannel, TooLarge, Undeliverable
from embry0.settings.layers import PerRepository
from embry0.settings.sections.question_cards import QuestionCardsSettings

logger = structlog.get_logger(__name__)

#: How often the sender looks for due cards when nothing wakes it.
POLL_SECONDS: Final = 5.0
#: The most cards one tick claims.
BATCH: Final = 50
#: A card claimed this long ago and never finished was claimed by a sender that stopped.
SENDING_LEASE: Final = timedelta(minutes=10)
#: How long a card that cannot be sent yet (no conversation, no channel, no approver reachable) waits before it is
#: looked at again.
WAIT_RECHECK: Final = timedelta(minutes=10)
#: How long a run of failed attempts lasts before the card fails.
FAIL_AFTER: Final = timedelta(hours=1)
#: The first retry's delay, doubled for each attempt after it up to :data:`RETRY_MAX`, before jitter.
RETRY_BASE: Final = timedelta(seconds=10)
RETRY_MAX: Final = timedelta(minutes=10)
#: How long one send may take before it is abandoned and tried again.
SEND_TIMEOUT: Final = timedelta(seconds=30)
#: How many times the outcome of a send that worked is written before the sender gives up on it.
OUTCOME_WRITE_TRIES: Final = 3
#: The pause between those writes.
OUTCOME_WRITE_PAUSE: Final = timedelta(seconds=1)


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
    async def recover_stale(self, *, before: datetime, now: datetime, fail_before: datetime) -> dict[str, int]: ...
    async def begin_attempt(self, card_id: str, *, attempt_id: str, now: datetime) -> bool: ...
    async def sent(self, card_id: str, *, conversation_ref: str, activity_id: str, now: datetime) -> bool: ...
    async def dry_run(self, card_id: str, *, conversation_ref: str | None, now: datetime) -> None: ...
    async def failed_attempt(self, card_id: str, *, error: str, retry_at: datetime, now: datetime) -> None: ...
    async def wait(self, card_id: str, *, why: str, until: datetime, now: datetime) -> None: ...
    async def end_unsent(self, card_id: str, *, state: str, error: str | None, now: datetime) -> None: ...


class _Conversations(Protocol):
    async def get(self, conversation_ref: str) -> dict[str, Any] | None: ...
    async def personal(self, person_id: str, *, channel: str) -> dict[str, Any] | None: ...
    async def platform_users(self, person_ids: Sequence[str], *, channel: str) -> dict[str, str]: ...
    async def mark_gone(self, conversation_ref: str, *, state: str, now: datetime) -> None: ...


class _Outcome(Protocol):
    status: str
    reason: str


class _Installer(Protocol):
    async def ensure(self, person_id: str) -> _Outcome: ...


@dataclass(frozen=True)
class _Where:
    """Where a card goes, or why it cannot go yet (``final``: it never will)."""

    address: Address | None
    why: str = ""
    final: bool = False


async def _pause(delay: float) -> None:
    await asyncio.sleep(delay)


@dataclass
class CardSender:
    #: The ``question_cards`` section of the current snapshot, read at the top of every tick and every enqueue:
    #: ``scoped_reader(store, QUESTION_CARDS)`` in production.
    settings: Callable[[], Awaitable[PerRepository[QuestionCardsSettings]]]
    cards: _Cards
    conversations: _Conversations
    #: The interactive channels set up here, by name. A card whose channel is not among them waits.
    channels: Mapping[str, InteractiveChannel] = field(default_factory=dict)
    #: By channel: what sees that a person can be reached there (installing the app for them in Teams), asked for a
    #: card's person who has no active conversation yet.
    installers: Mapping[str, _Installer] = field(default_factory=dict)
    clock: Callable[[], datetime] = field(default=lambda: datetime.now(UTC))
    #: A number in [0, 1) for each retry's jitter.
    jitter: Callable[[], float] = field(default=random.random)
    #: How the sender waits between writes of an outcome.
    sleep: Callable[[float], Awaitable[None]] = field(default=_pause)
    #: How long one send may take: :data:`SEND_TIMEOUT`.
    send_timeout: timedelta = SEND_TIMEOUT
    _enabled: bool | None = field(default=None, init=False, repr=False)
    _wake: asyncio.Event = field(default_factory=asyncio.Event, init=False, repr=False)
    #: By card: a send that worked whose outcome no write has recorded yet, as (conversation_ref, message id).
    _unrecorded: dict[str, tuple[str, str]] = field(default_factory=dict, init=False, repr=False)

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
        first channel; the card's id, or None when its subject's live card goes there already.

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
        await self._record_late()
        now = self.clock()
        stale = await self.cards.recover_stale(before=now - SENDING_LEASE, now=now, fail_before=now - FAIL_AFTER)
        if any(stale.values()):
            logger.warning("question_cards_recovered", reason="claimed by a sender that stopped", **stale)
        for row in await self.cards.claim(now=now, limit=BATCH):
            try:
                outcome = await self._one(row, section)
            except Exception as exc:  # noqa: BLE001 - one card's failure is a failed attempt; the others go on
                logger.warning("question_card_handling_failed", card_id=row.get("id"), exc_info=True)
                outcome = await self._failed_handling(row, exc)
            done[outcome] = done.get(outcome, 0) + 1
        return done

    async def _failed_handling(self, row: Mapping[str, Any], exc: Exception) -> str:
        """A card whose handling raised is a failed attempt, so it ends after an hour of them; when even that cannot
        be written, it stays claimed and the stale recovery counts it."""
        try:
            return await self._retry(row, exc)
        except Exception:  # noqa: BLE001 - the recovery of stale claims takes it from here
            logger.warning("question_card_attempt_unrecorded", card_id=row.get("id"), exc_info=True)
            return "error"

    async def _one(self, row: Mapping[str, Any], section: QuestionCardsSettings) -> str:
        card_id = str(row["id"])
        now = self.clock()
        expires_at = row.get("expires_at")
        if isinstance(expires_at, datetime) and expires_at <= now:
            await self.cards.end_unsent(card_id, state="expired", error=None, now=now)
            return "expired"
        try:
            card = Card.model_validate(row["card"])
        except ValidationError:
            # A stored card this release does not read can never be sent: say so once, rather than every tick.
            await self.cards.end_unsent(card_id, state="failed", error="the stored card does not read", now=now)
            logger.warning("question_card_unreadable", card_id=card_id)
            return "failed"
        # A dry run sends nothing, and installs nothing either.
        where = await self._where(row, install=not section.dry_run)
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
                reachable=where.address is not None,
                options=len(card.options),
                items=len(card.items),
                facts=len(card.facts),
                images=len(card.images),
                links=len(card.links),
            )
            return "dry_run"
        if where.address is None:
            if where.final:
                await self.cards.end_unsent(card_id, state="undeliverable", error=where.why, now=now)
                return "undeliverable"
            await self.cards.wait(card_id, why=where.why, until=now + WAIT_RECHECK, now=now)
            return "waiting"
        channel = self.channels.get(str(row["channel"]))
        if channel is None:
            why = f"no {row['channel']} channel is set up"
            await self.cards.wait(card_id, why=why, until=now + WAIT_RECHECK, now=now)
            return "waiting"
        return await self._send(row, card, where.address, channel)

    async def _send_once(self, channel: InteractiveChannel, card: Card, address: Address, card_id: str) -> Delivery:
        """One attempt, recorded before the channel is called and given ``send_timeout``."""
        attempt_id = f"{card_id}.{secrets.token_hex(6)}"
        if not await self.cards.begin_attempt(card_id, attempt_id=attempt_id, now=self.clock()):
            raise RuntimeError("the card is not being sent any more")
        try:
            return await asyncio.wait_for(
                channel.send(card, address, card_id=card_id, attempt_id=attempt_id),
                timeout=self.send_timeout.total_seconds(),
            )
        except TimeoutError:
            seconds = self.send_timeout.total_seconds()
            raise TimeoutError(f"the send took longer than {seconds:g} seconds") from None

    async def _send(self, row: Mapping[str, Any], card: Card, address: Address, channel: InteractiveChannel) -> str:
        card_id = str(row["id"])
        try:
            try:
                delivery = await self._send_once(channel, card, address, card_id)
            except TooLarge:
                logger.info("question_card_too_large", card_id=card_id, channel=channel.name)
                try:
                    delivery = await self._send_once(channel, card.shrunk(), address, card_id)
                except TooLarge as again:
                    await self.cards.end_unsent(card_id, state="failed", error=again.reason, now=self.clock())
                    logger.warning("question_card_failed", card_id=card_id, reason=again.reason)
                    return "failed"
        except Undeliverable as exc:
            now = self.clock()
            gone = "uninstalled_by_user" if address.kind == "personal" else "removed"
            await self.conversations.mark_gone(address.conversation_ref, state=gone, now=now)
            await self.cards.end_unsent(card_id, state="undeliverable", error=exc.reason, now=now)
            logger.info("question_card_undeliverable", card_id=card_id, conversation_ref=address.conversation_ref)
            return "undeliverable"
        except Exception as exc:  # noqa: BLE001 - any other failure is a send to try again
            return await self._retry(row, exc)
        return await self._record_sent(card_id, address, delivery)

    async def _record_sent(self, card_id: str, address: Address, delivery: Delivery) -> str:
        """Write a send that worked. A write that fails is tried again; when none lands, the sender keeps the
        message's id and conversation and writes them at its next tick (:meth:`_record_late`), so the card keeps the
        message it is edited by. Only a sender that stops before then leaves the attempt with no outcome, which the
        stale recovery fails rather than sending the card again."""
        for attempt in range(1, OUTCOME_WRITE_TRIES + 1):
            try:
                await self.cards.sent(
                    card_id,
                    conversation_ref=address.conversation_ref,
                    activity_id=delivery.message_id,
                    now=self.clock(),
                )
            except Exception:  # noqa: BLE001 - tried again, then kept for the next tick
                logger.warning("question_card_outcome_write_failed", card_id=card_id, attempt=attempt, exc_info=True)
                if attempt < OUTCOME_WRITE_TRIES:
                    await self.sleep(OUTCOME_WRITE_PAUSE.total_seconds())
                continue
            logger.info("question_card_sent", card_id=card_id, channel=address.channel)
            return "sent"
        self._unrecorded[card_id] = (address.conversation_ref, delivery.message_id)
        logger.error(
            "question_card_outcome_unrecorded",
            card_id=card_id,
            conversation_ref=address.conversation_ref,
            activity_id=delivery.message_id,
            reason="sent, but its outcome never wrote; written again at the next tick",
        )
        return "unrecorded"

    async def _record_late(self) -> None:
        """Write each kept outcome of a send that worked, before the stale recovery could fail its card."""
        for card_id, (conversation_ref, activity_id) in list(self._unrecorded.items()):
            try:
                recorded = await self.cards.sent(
                    card_id, conversation_ref=conversation_ref, activity_id=activity_id, now=self.clock()
                )
            except Exception:  # noqa: BLE001 - kept for the next tick
                logger.warning("question_card_outcome_write_failed", card_id=card_id, exc_info=True)
                continue
            del self._unrecorded[card_id]
            if recorded:
                logger.info("question_card_outcome_recorded_late", card_id=card_id)
            else:
                # Another sender's recovery, or its subject, ended the card first: the message is in the chat anyway.
                logger.warning(
                    "question_card_outcome_too_late",
                    card_id=card_id,
                    conversation_ref=conversation_ref,
                    activity_id=activity_id,
                    reason="the card had already ended, but its message reached the chat",
                )

    async def _retry(self, row: Mapping[str, Any], exc: Exception) -> str:
        card_id = str(row["id"])
        now = self.clock()
        reason = exc.reason if isinstance(exc, ChannelError) else (str(exc) or type(exc).__name__)
        if not isinstance(exc, ChannelError):
            reason = f"{type(exc).__name__}: {reason}" if str(exc) else reason
        since = row.get("failing_since")
        started = since if isinstance(since, datetime) else now
        if now - started >= FAIL_AFTER:
            await self.cards.end_unsent(card_id, state="failed", error=reason, now=now)
            logger.warning("question_card_failed", card_id=card_id, reason=reason)
            return "failed"
        await self.cards.failed_attempt(card_id, error=reason, retry_at=now + self._delay(row, exc), now=now)
        return "retried"

    def _delay(self, row: Mapping[str, Any], exc: Exception) -> timedelta:
        """The wait before the next try: what the platform named, else exponential backoff with jitter."""
        named = getattr(exc, "retry_after", None)
        if isinstance(named, int | float) and not isinstance(named, bool) and named >= 0:
            # Compared as seconds first: a wait of many digits, or infinity, makes no timedelta.
            return FAIL_AFTER if named >= FAIL_AFTER.total_seconds() else timedelta(seconds=float(named))
        attempts = int(row.get("attempts") or 0)
        ceiling: timedelta = min(RETRY_BASE * (2 ** min(attempts, 16)), RETRY_MAX)
        return ceiling * (0.5 + float(self.jitter()) / 2)

    async def _install(self, channel: str, person_id: str, found: Mapping[str, Any] | None) -> Mapping[str, Any] | None:
        """Ask the channel's installer to make ``person_id`` reachable; their conversation as it now stands. A failure
        of the installer leaves the card waiting, as it was."""
        try:
            outcome = await self.installers[channel].ensure(person_id)
        except Exception as exc:  # noqa: BLE001 - an installer's failure must not stop the tick
            logger.warning("question_card_install_failed", channel=channel, error=type(exc).__name__)
            return found
        logger.info("question_card_install", channel=channel, status=outcome.status, reason=outcome.reason)
        return await self.conversations.personal(person_id, channel=channel)

    async def _where(self, row: Mapping[str, Any], *, install: bool = False) -> _Where:
        """The address a card goes to, or why it cannot go there yet. With ``install``, a card's person not reachable
        yet is made reachable when the card's channel is set up here and has an installer."""
        channel = str(row["channel"])
        found: Mapping[str, Any] | None
        if row.get("conversation_ref"):
            found = await self.conversations.get(str(row["conversation_ref"]))
            if found is None:
                return _Where(None, "its chat is gone", final=True)
        elif row.get("recipient_person_id"):
            person_id = str(row["recipient_person_id"])
            found = await self.conversations.personal(person_id, channel=channel)
            reachable = found is not None and found["state"] != "installing"
            if install and not reachable and channel in self.installers and channel in self.channels:
                found = await self._install(channel, person_id, found)
            if found is None:
                return _Where(None, f"the person has no {channel} conversation with the bot yet")
        else:
            # Its person or its chat was deleted: the key it was queued under says which.
            gone = "chat" if str(row.get("recipient_key") or "").startswith("chat:") else "person"
            return _Where(None, f"its {gone} is gone", final=True)
        state = str(found["state"])
        if state in ("removed", "uninstalled_by_user"):
            return _Where(None, f"the conversation is {state.replace('_', ' ')}", final=True)
        if state != "active" or not found.get("conversation_id"):
            return _Where(None, f"the conversation is {state.replace('_', ' ')}")
        approvers = [str(p) for p in row.get("approvers") or ()]
        users: dict[str, str] = {}
        if found["kind"] == "group" and approvers:
            users = await self.conversations.platform_users(approvers, channel=channel)
            if not users:
                # Shown with no approver's view, the card's buttons would be everyone's in the chat: it waits.
                logger.warning("question_card_no_approver_reachable", card_id=row.get("id"), approvers=len(approvers))
                return _Where(None, f"none of its {len(approvers)} approvers can be reached in {channel} yet")
            if len(users) < len(approvers):
                logger.info(
                    "question_card_approvers_unreachable",
                    card_id=row.get("id"),
                    approvers=len(approvers),
                    reachable=len(users),
                )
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
