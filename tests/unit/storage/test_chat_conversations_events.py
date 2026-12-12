"""chat_conversations as the Teams events and the installer write it (spec 2026-12-10, section 7.4)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from embry0.storage.database import DatabasePool
from embry0.storage.repositories.chat_conversations import ChatConversationsRepository

pytestmark = [pytest.mark.requires_postgres]

NOW = datetime(2026, 12, 12, 9, 0, tzinfo=UTC)
URL = "https://smba.trafficmanager.net/emea/"
TENANT = "11111111-2222-3333-4444-555555555555"


def _repo(db: DatabasePool) -> ChatConversationsRepository:
    repo = ChatConversationsRepository(db)
    for name in ("record_personal", "record_group", "by_conversation", "note_service_url", "claim_install"):
        assert hasattr(repo, name), f"ChatConversationsRepository.{name} is how the Teams events are stored (step 2)"
    return repo


async def _personal(repo: ChatConversationsRepository, conversation_id: str = "a:1Pat", **over: object) -> dict:
    fields = {
        "channel": "teams",
        "service_url": URL,
        "tenant_id": TENANT,
        "platform_user_id": "29:1Pat",
        "entra_object_id": "00000000-aaaa-bbbb-cccc-000000000001",
        "now": NOW,
    }
    fields.update(over)
    row = await repo.record_personal(conversation_id, **fields)  # type: ignore[arg-type]
    assert row is not None
    return row


async def test_an_install_adds_an_active_personal_conversation(db_with_migrations: DatabasePool) -> None:
    repo = _repo(db_with_migrations)
    row = await _personal(repo)
    assert row["id"].startswith("chat-") and row["kind"] == "personal" and row["state"] == "active"
    assert (row["conversation_id"], row["service_url"], row["tenant_id"]) == ("a:1Pat", URL, TENANT)
    assert (row["platform_user_id"], row["entra_object_id"]) == ("29:1Pat", "00000000-aaaa-bbbb-cccc-000000000001")
    assert row["installed_at"] == NOW and row["person_id"] is None
    assert await repo.by_conversation("a:1Pat", channel="teams") == row


async def test_an_install_after_removal_makes_it_active_again_and_keeps_its_person(
    db_with_migrations: DatabasePool,
) -> None:
    repo = _repo(db_with_migrations)
    await db_with_migrations.execute("INSERT INTO people (id, name) VALUES ('per-0123456789ab', 'Pat')")
    first = await _personal(repo)
    await db_with_migrations.execute(
        "UPDATE chat_conversations SET person_id = 'per-0123456789ab' WHERE id = $1", first["id"]
    )
    await repo.mark_gone(first["id"], state="uninstalled_by_user", now=NOW)
    later = NOW + timedelta(days=2)
    again = await _personal(repo, now=later, platform_user_id="", service_url="https://smba.trafficmanager.net/amer/")
    assert again["id"] == first["id"] and again["state"] == "active" and again["removed_at"] is None
    assert again["person_id"] == "per-0123456789ab", "the person linked to it stays"
    assert again["platform_user_id"] == "29:1Pat", "an id the event did not carry is kept"
    assert again["service_url"] == "https://smba.trafficmanager.net/amer/" and again["installed_at"] == later


async def test_the_bot_added_to_a_group_waits_for_its_name_and_comes_back_by_it(
    db_with_migrations: DatabasePool,
) -> None:
    repo = _repo(db_with_migrations)
    row = await repo.record_group("19:abc@thread.v2", channel="teams", service_url=URL, tenant_id=TENANT, now=NOW)
    assert row is not None and (row["kind"], row["state"], row["name"]) == ("group", "pending_name", None)
    await repo.mark_gone(row["id"], state="removed", now=NOW)
    again = await repo.record_group("19:abc@thread.v2", channel="teams", service_url=URL, tenant_id=TENANT, now=NOW)
    assert again is not None and again["state"] == "pending_name", "unnamed, it waits for its name again"
    await db_with_migrations.execute(
        "UPDATE chat_conversations SET name = 'releases', state = 'active' WHERE id = $1", row["id"]
    )
    await repo.mark_gone(row["id"], state="removed", now=NOW)
    named = await repo.record_group("19:abc@thread.v2", channel="teams", service_url=URL, tenant_id=TENANT, now=NOW)
    assert named is not None and (named["state"], named["name"]) == ("active", "releases")
    active = await repo.record_group("19:abc@thread.v2", channel="teams", service_url=URL, tenant_id=TENANT, now=NOW)
    assert active is not None and active["state"] == "active", "an event for a chat still in it changes nothing"


async def test_an_event_of_the_other_kind_writes_nothing(db_with_migrations: DatabasePool) -> None:
    repo = _repo(db_with_migrations)
    await _personal(repo, "a:1Shared")
    assert await repo.record_group("a:1Shared", channel="teams", service_url=URL, tenant_id=TENANT, now=NOW) is None
    await repo.record_group("19:g@thread.v2", channel="teams", service_url=URL, tenant_id=TENANT, now=NOW)
    assert (
        await repo.record_personal(
            "19:g@thread.v2",
            channel="teams",
            service_url=URL,
            tenant_id=TENANT,
            platform_user_id="29:x",
            entra_object_id="",
            now=NOW,
        )
        is None
    )


async def test_the_service_url_is_kept_current(db_with_migrations: DatabasePool) -> None:
    repo = _repo(db_with_migrations)
    await _personal(repo)
    moved = "https://smba.trafficmanager.net/amer/"
    assert await repo.note_service_url("a:1Pat", channel="teams", service_url=moved, now=NOW) is True
    assert await repo.note_service_url("a:1Pat", channel="teams", service_url=moved, now=NOW) is False
    assert await repo.note_service_url("a:1Unknown", channel="teams", service_url=moved, now=NOW) is False
    stored = await repo.by_conversation("a:1Pat", channel="teams")
    assert stored is not None and stored["service_url"] == moved


async def test_an_install_is_asked_for_once_a_day_and_never_again_once_removed(
    db_with_migrations: DatabasePool,
) -> None:
    repo = _repo(db_with_migrations)
    await db_with_migrations.execute("INSERT INTO people (id, name) VALUES ('per-0123456789ab', 'Pat')")
    day = timedelta(days=1)
    first = await repo.claim_install("per-0123456789ab", channel="teams", now=NOW, every=day)
    assert first is not None and (first["state"], first["install_attempted_at"]) == ("installing", NOW)
    assert first["conversation_id"] is None and first["person_id"] == "per-0123456789ab"
    soon = NOW + day - timedelta(seconds=1)
    assert await repo.claim_install("per-0123456789ab", channel="teams", now=soon, every=day) is None
    again = await repo.claim_install("per-0123456789ab", channel="teams", now=NOW + day, every=day)
    assert again is not None and again["id"] == first["id"] and again["install_attempted_at"] == NOW + day
    await db_with_migrations.execute(
        "UPDATE chat_conversations SET state = 'uninstalled_by_user', conversation_id = 'a:1Pat' WHERE id = $1",
        first["id"],
    )
    later = NOW + 30 * day
    assert await repo.claim_install("per-0123456789ab", channel="teams", now=later, every=day) is None
    await db_with_migrations.execute("UPDATE chat_conversations SET state = 'active' WHERE id = $1", first["id"])
    assert await repo.claim_install("per-0123456789ab", channel="teams", now=later, every=day) is None
