"""What a channel's install and membership events store (spec 2026-12-10, section 7.4)."""

from __future__ import annotations

import importlib
from datetime import UTC, datetime
from typing import Any

import pytest

from embry0.interactive.channel import Address, ChannelEvent, PlatformIdentity

NOW = datetime(2026, 12, 12, 9, 0, tzinfo=UTC)
PAT = PlatformIdentity(kind="teams", value="00000000-aaaa-bbbb-cccc-000000000001", user_id="29:1PatUser")


def _record() -> Any:
    try:
        return importlib.import_module("embry0.interactive.conversations").record_event
    except ModuleNotFoundError:
        pytest.fail("embry0.interactive.conversations stores the install and membership events (step 2)")


class _Conversations:
    def __init__(self, stored: dict[str, Any] | None = None) -> None:
        self.stored = stored
        self.calls: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []

    async def record_personal(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(("record_personal", args, kwargs))
        return {"id": "chat-0123456789ab", "state": "active", "kind": "personal"}

    async def record_group(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(("record_group", args, kwargs))
        return {"id": "chat-0123456789ac", "state": "pending_name", "kind": "group"}

    async def by_conversation(self, *args: Any, **kwargs: Any) -> dict[str, Any] | None:
        self.calls.append(("by_conversation", args, kwargs))
        return self.stored

    async def mark_gone(self, *args: Any, **kwargs: Any) -> None:
        self.calls.append(("mark_gone", args, kwargs))

    async def get(self, *args: Any, **kwargs: Any) -> dict[str, Any] | None:
        self.calls.append(("get", args, kwargs))
        return self.stored


def _address(kind: str, conversation_id: str = "a:1Personal") -> Address:
    return Address(
        conversation_ref="",
        channel="teams",
        kind=kind,
        conversation_id=conversation_id,
        service_url="https://smba.trafficmanager.net/emea/",
        tenant_id="11111111-2222-3333-4444-555555555555",
    )


@pytest.mark.parametrize("kind", ["installed", "added_to_chat"])
async def test_a_person_s_checked_install_stores_their_conversation_with_their_account(kind: str) -> None:
    Identified = _identified()  # noqa: N806 - the class, found once the step is there

    async def identify(actor: Any, address: Any) -> Any:
        return Identified(
            None,
            "pat@example.com",
            "Pat",
            checked=True,
            object_id="00000000-aaaa-bbbb-cccc-000000000001",
            user_id="29:1PatUser",
            role="user",
        )

    conversations = _Conversations()
    event = ChannelEvent(kind=kind, address=_address("personal"), actor=PAT)
    row = await _record()(conversations, event, channel="teams", now=NOW, identify=identify)
    assert row is not None and row["state"] == "active"
    ((name, args, kwargs),) = conversations.calls
    assert (name, args) == ("record_personal", ("a:1Personal",))
    assert kwargs == {
        "channel": "teams",
        "service_url": "https://smba.trafficmanager.net/emea/",
        "tenant_id": "11111111-2222-3333-4444-555555555555",
        "platform_user_id": "29:1PatUser",
        "entra_object_id": "00000000-aaaa-bbbb-cccc-000000000001",
        "now": NOW,
        "person_id": None,
        "account_email": "pat@example.com",
        "account_name": "Pat",
        "account_role": "user",
    }


@pytest.mark.parametrize("checked", ["no-identity-mapping", "not-checked"])
async def test_an_install_that_could_not_be_checked_stores_no_account(checked: str) -> None:
    """Without the platform's confirmation, nothing the event says of its account is kept: no ids, no person."""
    Identified = _identified()  # noqa: N806 - the class, found once the step is there

    async def identify(actor: Any, address: Any) -> Any:
        return Identified("per-0123456789ab", "pat@example.com", "Pat", checked=False, object_id="x", user_id="y")

    conversations = _Conversations()
    event = ChannelEvent(kind="installed", address=_address("personal"), actor=PAT)
    extra = {} if checked == "no-identity-mapping" else {"identify": identify}
    await _record()(conversations, event, channel="teams", now=NOW, **extra)
    ((_, _, kwargs),) = conversations.calls
    taken = {k: kwargs[k] for k in ("platform_user_id", "entra_object_id", "person_id", "account_email")}
    assert taken == {"platform_user_id": "", "entra_object_id": "", "person_id": None, "account_email": ""}, (
        "an install that could not be checked keeps no account"
    )


@pytest.mark.parametrize("kind", ["installed", "added_to_chat"])
async def test_the_bot_joining_a_group_stores_the_chat(kind: str) -> None:
    conversations = _Conversations()
    event = ChannelEvent(kind=kind, address=_address("group", "19:abc@thread.v2"), actor=PAT)
    await _record()(conversations, event, channel="teams", now=NOW)
    ((name, args, kwargs),) = conversations.calls
    assert (name, args, kwargs["tenant_id"]) == ("record_group", ("19:abc@thread.v2",), _address("group").tenant_id)


@pytest.mark.parametrize(
    ("stored_kind", "gone"), [("personal", "uninstalled_by_user"), ("group", "removed")], ids=["person", "group"]
)
@pytest.mark.parametrize("kind", ["uninstalled", "removed_from_chat"])
async def test_leaving_marks_the_stored_conversation_gone_by_its_own_kind(
    kind: str, stored_kind: str, gone: str
) -> None:
    conversations = _Conversations({"id": "chat-0123456789ab", "kind": stored_kind, "state": "active"})
    await _record()(conversations, ChannelEvent(kind=kind, address=_address("personal")), channel="teams", now=NOW)
    marks = [call for call in conversations.calls if call[0] == "mark_gone"]
    assert marks == [("mark_gone", ("chat-0123456789ab",), {"state": gone, "now": NOW})]


async def test_leaving_a_conversation_embry0_never_stored_writes_nothing() -> None:
    conversations = _Conversations(None)
    row = await _record()(
        conversations, ChannelEvent(kind="uninstalled", address=_address("personal")), channel="teams", now=NOW
    )
    assert row is None and [c[0] for c in conversations.calls] == ["by_conversation"]


async def test_an_event_with_no_conversation_writes_nothing() -> None:
    conversations = _Conversations()
    event = ChannelEvent(kind="installed", address=_address("personal", ""), actor=PAT)
    assert await _record()(conversations, event, channel="teams", now=NOW) is None
    assert conversations.calls == []


def _identified() -> Any:
    import inspect

    assert "identify" in inspect.signature(_record()).parameters, (
        "record_event maps a person's install with identity mapping (question cards step 3a)"
    )
    import dataclasses

    from embry0.interactive.identity import Identified

    if "checked" not in {f.name for f in dataclasses.fields(Identified)}:
        pytest.fail("record_event keeps an account only when the platform confirmed it (step 3a, checked)")
    return Identified


async def test_a_person_s_install_is_theirs_when_identity_mapping_finds_them() -> None:
    Identified = _identified()  # noqa: N806 - the class, found once the step is there

    asked: list[tuple[Any, Any]] = []

    async def identify(actor: Any, address: Any) -> Identified:
        asked.append((actor, address))
        return Identified(
            "per-0123456789ab", "pat@example.com", "Pat", checked=True, object_id=PAT.value, user_id=PAT.user_id
        )

    conversations = _Conversations()
    event = ChannelEvent(kind="installed", address=_address("personal"), actor=PAT)
    await _record()(conversations, event, channel="teams", now=NOW, identify=identify)
    ((_, _, kwargs),) = conversations.calls
    assert (kwargs["person_id"], kwargs["account_email"], kwargs["account_name"]) == (
        "per-0123456789ab",
        "pat@example.com",
        "Pat",
    ), "the install names the person identity mapping found, and what the account was called"
    assert asked == [(PAT, _address("personal"))]


async def test_a_group_s_install_asks_nobody_who_it_is() -> None:
    _identified()
    asked: list[Any] = []

    async def identify(actor: Any, address: Any) -> Any:
        asked.append(actor)
        raise AssertionError("a group chat is nobody's")

    conversations = _Conversations()
    event = ChannelEvent(kind="added_to_chat", address=_address("group", "19:abc@thread.v2"), actor=PAT)
    await _record()(conversations, event, channel="teams", now=NOW, identify=identify)
    assert asked == [] and conversations.calls[0][0] == "record_group"


async def test_a_checked_account_in_a_chat_no_personal_one_keeps_only_its_email_and_name() -> None:
    Identified = _identified()  # noqa: N806 - the class, found once the step is there

    async def identify(actor: Any, address: Any) -> Any:
        return Identified(None, "pat@example.com", "Pat", checked=True, role="user", personal=False)

    conversations = _Conversations()
    event = ChannelEvent(kind="installed", address=_address("personal"), actor=PAT)
    await _record()(conversations, event, channel="teams", now=NOW, identify=identify)
    ((_, _, kwargs),) = conversations.calls
    kept = {k: kwargs[k] for k in ("platform_user_id", "entra_object_id", "person_id", "account_email", "account_name")}
    assert kept == {
        "platform_user_id": "",
        "entra_object_id": "",
        "person_id": None,
        "account_email": "pat@example.com",
        "account_name": "Pat",
    }, "no ids, no person: only what an admin sees"
