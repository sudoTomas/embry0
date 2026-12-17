"""chat_conversations as identity mapping and person installs write it (question cards, spec 2026-12-10, sections 7.4
and 9): one personal conversation per person, the install embry0 asked for filled in by its install event, the
accounts linked to no person, and the people an install has not reached."""

from __future__ import annotations

import inspect
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from embry0.storage.database import DatabasePool
from embry0.storage.repositories.chat_conversations import ChatConversationsRepository

pytestmark = [pytest.mark.requires_postgres]

NOW = datetime(2026, 12, 15, 9, 0, tzinfo=UTC)
URL = "https://smba.trafficmanager.net/emea/"
TENANT = "11111111-2222-3333-4444-555555555555"
PAT_OID = "00000000-aaaa-bbbb-cccc-000000000001"
DAY = timedelta(days=1)
QUARTER = timedelta(minutes=15)


def _repo(db: DatabasePool) -> ChatConversationsRepository:
    repo = ChatConversationsRepository(db)
    for name in ("claim_install", "note_install_problem", "attach", "unlinked", "unlinked_matching", "unreachable"):
        assert hasattr(repo, name), f"ChatConversationsRepository.{name} is how person installs are kept (step 3a)"
    assert "person_id" in inspect.signature(repo.record_personal).parameters, (
        "record_personal takes the person identity mapping found, so an install fills that person's waiting row"
    )
    return repo


async def _people(db: DatabasePool, *names: str) -> None:
    for name in names:
        await db.execute(
            "INSERT INTO people (id, name, email) VALUES ($1, $2, $3)",
            f"per-{name}",
            name.title(),
            f"{name}@example.com",
        )


async def _install(repo: ChatConversationsRepository, conversation_id: str = "a:1Pat", **over: Any) -> dict:
    fields: dict[str, Any] = {
        "channel": "teams",
        "service_url": URL,
        "tenant_id": TENANT,
        "platform_user_id": "29:1Pat",
        "entra_object_id": PAT_OID,
        "now": NOW,
    }
    fields.update(over)
    row = await repo.record_personal(conversation_id, **fields)
    assert row is not None
    return row


async def _personal_rows(db: DatabasePool) -> list[dict[str, Any]]:
    rows = await db.fetch(
        "SELECT id, person_id, conversation_id, state FROM chat_conversations WHERE kind = 'personal' ORDER BY id"
    )
    return [dict(r) for r in rows]


async def test_the_install_event_fills_the_row_the_install_left(db_with_migrations: DatabasePool) -> None:
    repo = _repo(db_with_migrations)
    await _people(db_with_migrations, "pat")
    waiting = await repo.claim_install("per-pat", channel="teams", now=NOW, every=DAY, retry_every=QUARTER)
    assert waiting is not None and waiting["state"] == "installing" and waiting["conversation_id"] is None
    installed = await _install(
        repo, person_id="per-pat", account_email="pat@example.com", account_name="Pat", now=NOW + QUARTER
    )
    assert installed["id"] == waiting["id"], "the install event fills the waiting row, not a second one"
    assert (installed["state"], installed["conversation_id"], installed["person_id"]) == ("active", "a:1Pat", "per-pat")
    assert (installed["account_email"], installed["account_name"]) == ("pat@example.com", "Pat")
    assert installed["install_attempted_at"] == NOW and installed["installed_at"] == NOW + QUARTER
    assert len(await _personal_rows(db_with_migrations)) == 1


async def test_a_conversation_with_its_own_row_keeps_it_and_the_waiting_row_goes(
    db_with_migrations: DatabasePool,
) -> None:
    repo = _repo(db_with_migrations)
    await _people(db_with_migrations, "pat")
    earlier = await _install(repo)  # installed before anyone was linked to it
    await repo.claim_install("per-pat", channel="teams", now=NOW, every=DAY, retry_every=QUARTER)
    again = await _install(repo, person_id="per-pat", now=NOW + DAY)
    assert again["id"] == earlier["id"] and again["person_id"] == "per-pat"
    rows = await _personal_rows(db_with_migrations)
    assert [(r["id"], r["person_id"]) for r in rows] == [(earlier["id"], "per-pat")], f"one row, theirs: {rows}"


async def test_a_conversation_linked_to_someone_keeps_them(db_with_migrations: DatabasePool) -> None:
    repo = _repo(db_with_migrations)
    await _people(db_with_migrations, "pat", "lee")
    first = await _install(repo, person_id="per-pat")
    lee = await _install(repo, "a:1Lee", person_id="per-lee", entra_object_id="00000000-aaaa-bbbb-cccc-000000000002")
    again = await _install(repo, person_id="per-lee", now=NOW + DAY)
    assert again["id"] == first["id"] and again["person_id"] == "per-pat", "an install never relinks a conversation"
    kept = await repo.personal("per-lee", channel="teams")
    assert kept is not None and (kept["id"], kept["state"]) == (lee["id"], "active"), (
        "the other person's own conversation is left as it was"
    )


async def test_the_newest_conversation_replaces_the_person_s_older_one(db_with_migrations: DatabasePool) -> None:
    repo = _repo(db_with_migrations)
    await _people(db_with_migrations, "pat")
    old = await _install(repo, "a:1Old", person_id="per-pat")
    new = await _install(repo, "a:1New", person_id="per-pat", now=NOW + DAY)
    assert new["id"] != old["id"] and new["person_id"] == "per-pat" and new["state"] == "active"
    kept = await repo.get(old["id"])
    assert kept is not None and (kept["person_id"], kept["state"]) == (None, "removed"), (
        "the older conversation keeps its row, for the cards sent to it, unlinked and removed"
    )
    assert (await repo.personal("per-pat", channel="teams"))["id"] == new["id"]


async def test_an_install_mapped_to_nobody_keeps_the_account_s_email_and_name(db_with_migrations: DatabasePool) -> None:
    repo = _repo(db_with_migrations)
    row = await _install(repo, account_email="dee@example.com", account_name="Dee")
    assert row["person_id"] is None
    listed = await repo.unlinked(channel="teams")
    assert [(r["id"], r["account_email"], r["account_name"], r["entra_object_id"]) for r in listed] == [
        (row["id"], "dee@example.com", "Dee", PAT_OID)
    ]


async def test_an_account_is_found_by_the_person_s_teams_identity_or_one_email(
    db_with_migrations: DatabasePool,
) -> None:
    repo = _repo(db_with_migrations)
    by_id = await _install(repo, "a:1One", entra_object_id=PAT_OID, account_email="other@example.com")
    found = await repo.unlinked_matching(channel="teams", entra_object_ids=[PAT_OID.upper()], email="")
    assert found is not None and found["id"] == by_id["id"], "the object id matches whatever its case"
    by_mail = await _install(repo, "a:1Two", entra_object_id="", account_email="Dee@Example.com")
    found = await repo.unlinked_matching(channel="teams", entra_object_ids=[], email="dee@example.com")
    assert found is not None and found["id"] == by_mail["id"]
    await _install(repo, "a:1Three", entra_object_id="", account_email="dee@example.com")
    assert await repo.unlinked_matching(channel="teams", entra_object_ids=[], email="dee@example.com") is None, (
        "two accounts with one email: neither is the person's"
    )


async def test_an_admin_links_an_account_and_the_waiting_row_goes(db_with_migrations: DatabasePool) -> None:
    repo = _repo(db_with_migrations)
    await _people(db_with_migrations, "pat")
    account = await _install(repo)
    await repo.claim_install("per-pat", channel="teams", now=NOW, every=DAY, retry_every=QUARTER)
    linked = await repo.attach(account["id"], "per-pat", now=NOW + QUARTER)
    assert linked is not None and linked["person_id"] == "per-pat"
    assert [(r["id"], r["person_id"]) for r in await _personal_rows(db_with_migrations)] == [(account["id"], "per-pat")]
    assert await repo.unlinked(channel="teams") == []


async def test_an_account_is_not_linked_to_someone_with_an_active_conversation(
    db_with_migrations: DatabasePool,
) -> None:
    repo = _repo(db_with_migrations)
    await _people(db_with_migrations, "pat")
    theirs = await _install(repo, "a:1Theirs", person_id="per-pat")
    other = await _install(repo, "a:1Other", entra_object_id="00000000-aaaa-bbbb-cccc-000000000002")
    assert await repo.attach(other["id"], "per-pat", now=NOW) is None
    assert (await repo.personal("per-pat", channel="teams"))["id"] == theirs["id"]


async def test_an_install_is_claimed_once_a_day_and_never_for_a_conversation_that_is_gone(
    db_with_migrations: DatabasePool,
) -> None:
    repo = _repo(db_with_migrations)
    await _people(db_with_migrations, "pat", "lee")
    assert await repo.claim_install("per-pat", channel="teams", now=NOW, every=DAY, retry_every=QUARTER)
    later = NOW + DAY - timedelta(seconds=1)
    assert await repo.claim_install("per-pat", channel="teams", now=later, every=DAY, retry_every=QUARTER) is None
    again = await repo.claim_install("per-pat", channel="teams", now=NOW + DAY, every=DAY, retry_every=QUARTER)
    assert again is not None and again["install_attempted_at"] == NOW + DAY
    lee = await _install(repo, "a:1Lee", person_id="per-lee")
    for state in ("active", "uninstalled_by_user", "removed"):
        await db_with_migrations.execute("UPDATE chat_conversations SET state = $2 WHERE id = $1", lee["id"], state)
        claimed = await repo.claim_install(
            "per-lee", channel="teams", now=NOW + 9 * DAY, every=DAY, retry_every=QUARTER
        )
        assert claimed is None, f"an install was claimed for a conversation that is {state}"


async def test_an_unreachable_platform_is_asked_again_sooner(db_with_migrations: DatabasePool) -> None:
    repo = _repo(db_with_migrations)
    await _people(db_with_migrations, "pat")
    row = await repo.claim_install("per-pat", channel="teams", now=NOW, every=DAY, retry_every=QUARTER)
    assert row is not None
    await repo.note_install_problem(row["id"], "unavailable", now=NOW)
    soon = NOW + QUARTER - timedelta(seconds=1)
    assert await repo.claim_install("per-pat", channel="teams", now=soon, every=DAY, retry_every=QUARTER) is None
    again = await repo.claim_install("per-pat", channel="teams", now=NOW + QUARTER, every=DAY, retry_every=QUARTER)
    assert again is not None and again["install_problem"] is None, "asked again after 15 minutes, its problem cleared"
    await repo.note_install_problem(again["id"], "forbidden", now=NOW + QUARTER)
    later = NOW + 2 * QUARTER
    assert await repo.claim_install("per-pat", channel="teams", now=later, every=DAY, retry_every=QUARTER) is None, (
        "a refusal waits the day"
    )


async def test_the_unreachable_are_listed_at_once_when_refused_else_after_the_hour(
    db_with_migrations: DatabasePool,
) -> None:
    repo = _repo(db_with_migrations)
    await _people(db_with_migrations, "pat", "lee", "kim")
    hour = timedelta(hours=1)
    for name in ("pat", "lee", "kim"):
        await repo.claim_install(f"per-{name}", channel="teams", now=NOW, every=DAY, retry_every=QUARTER)
    pat = await repo.personal("per-pat", channel="teams")
    lee = await repo.personal("per-lee", channel="teams")
    assert pat is not None and lee is not None
    await repo.note_install_problem(pat["id"], "forbidden", now=NOW)
    await repo.note_install_problem(lee["id"], "unavailable", now=NOW)
    soon = await repo.unreachable(channel="teams", now=NOW + QUARTER, after=hour)
    assert [(r["person_id"], r["install_problem"], r["name"]) for r in soon] == [("per-pat", "forbidden", "Pat")]
    later = await repo.unreachable(channel="teams", now=NOW + hour, after=hour)
    assert sorted(r["person_id"] for r in later) == ["per-kim", "per-lee", "per-pat"]
    await _install(repo, person_id="per-kim", now=NOW + hour)
    assert "per-kim" not in {
        r["person_id"] for r in await repo.unreachable(channel="teams", now=NOW + hour, after=hour)
    }, "an install that arrived is not listed"


async def test_a_problem_is_not_noted_on_a_row_no_longer_waiting(db_with_migrations: DatabasePool) -> None:
    repo = _repo(db_with_migrations)
    await _people(db_with_migrations, "pat")
    row = await repo.claim_install("per-pat", channel="teams", now=NOW, every=DAY, retry_every=QUARTER)
    assert row is not None
    await _install(repo, person_id="per-pat", now=NOW + QUARTER)
    await repo.note_install_problem(row["id"], "forbidden", now=NOW + QUARTER)
    assert (await repo.get(row["id"]))["install_problem"] is None
