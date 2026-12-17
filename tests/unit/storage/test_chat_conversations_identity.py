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
OID_2 = "00000000-aaaa-bbbb-cccc-000000000002"
OID_3 = "00000000-aaaa-bbbb-cccc-000000000003"
DAY = timedelta(days=1)
QUARTER = timedelta(minutes=15)


def _repo(db: DatabasePool) -> ChatConversationsRepository:
    repo = ChatConversationsRepository(db)
    for name in ("claim_install", "note_install_problem", "attach", "unlinked", "unlinked_matching", "unreachable"):
        assert hasattr(repo, name), f"ChatConversationsRepository.{name} is how person installs are kept (step 3a)"
    assert "person_id" in inspect.signature(repo.record_personal).parameters, (
        "record_personal takes the person identity mapping found, so an install fills that person's waiting row"
    )
    assert "account_role" in inspect.signature(repo.record_personal).parameters, (
        "record_personal keeps the account's directory role, as only a member's email links it (step 3a)"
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


async def _install(
    repo: ChatConversationsRepository, conversation_id: str = "a:1Pat", *, holds: bool = True, **over: Any
) -> dict:
    """An install event's record_personal. With a person, ``holds``: they hold the account's teams identity, as
    identity mapping leaves them when it finds them (an identity someone else holds stays theirs)."""
    fields: dict[str, Any] = {
        "channel": "teams",
        "service_url": URL,
        "tenant_id": TENANT,
        "platform_user_id": "29:1Pat",
        "entra_object_id": PAT_OID,
        "now": NOW,
        "account_role": "user",
    }
    fields.update(over)
    if holds and fields.get("person_id") and fields["entra_object_id"]:
        await repo._db.execute(  # noqa: SLF001 - the identity identity mapping gives them
            "INSERT INTO person_identities (person_id, kind, value) VALUES ($1, 'teams', $2) ON CONFLICT DO NOTHING",
            fields["person_id"],
            fields["entra_object_id"],
        )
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
    lee = await _install(repo, "a:1Lee", person_id="per-lee", entra_object_id=OID_2)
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
    by_mail = await _install(repo, "a:1Two", entra_object_id=OID_2, account_email="Dee@Example.com")
    found = await repo.unlinked_matching(channel="teams", entra_object_ids=[], email="dee@example.com")
    assert found is not None and found["id"] == by_mail["id"]
    await _install(repo, "a:1Three", entra_object_id=OID_3, account_email="dee@example.com")
    assert await repo.unlinked_matching(channel="teams", entra_object_ids=[], email="dee@example.com") is None, (
        "two accounts with one email: neither is the person's"
    )


async def test_an_admin_links_an_account_and_the_waiting_row_goes(db_with_migrations: DatabasePool) -> None:
    repo = _repo(db_with_migrations)
    await _people(db_with_migrations, "pat")
    account = await _install(repo)
    await repo.claim_install("per-pat", channel="teams", now=NOW, every=DAY, retry_every=QUARTER)
    linked = await repo.attach(account["id"], "per-pat", now=NOW + QUARTER, actor="admin", via="teams-link")
    assert linked is not None and linked["person_id"] == "per-pat"
    assert [(r["id"], r["person_id"]) for r in await _personal_rows(db_with_migrations)] == [(account["id"], "per-pat")]
    assert await repo.unlinked(channel="teams") == []


async def test_an_account_is_not_linked_to_someone_with_an_active_conversation(
    db_with_migrations: DatabasePool,
) -> None:
    repo = _repo(db_with_migrations)
    await _people(db_with_migrations, "pat")
    theirs = await _install(repo, "a:1Theirs", person_id="per-pat")
    other = await _install(repo, "a:1Other", entra_object_id=OID_2)
    assert await repo.attach(other["id"], "per-pat", now=NOW, actor="admin", via="teams-link") is None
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


# ---- hardening: what an install may change, and every change audited ----


async def _audits(db: DatabasePool) -> list[tuple[str, str, dict[str, Any]]]:
    import json

    rows = await db.fetch(
        "SELECT action, actor, details FROM audit_log WHERE action LIKE 'chat_conversation.%' ORDER BY id"
    )
    return [
        (r["action"], r["actor"], r["details"] if isinstance(r["details"], dict) else json.loads(r["details"]))
        for r in rows
    ]


async def test_an_install_that_could_not_be_checked_keeps_a_placeholder_no_one_is_linked_to(
    db_with_migrations: DatabasePool,
) -> None:
    repo = _repo(db_with_migrations)
    await _people(db_with_migrations, "pat")
    placeholder = await _install(repo, "a:1Unchecked", entra_object_id="", platform_user_id="", person_id="per-pat")
    assert (placeholder["person_id"], placeholder["entra_object_id"], placeholder["state"]) == (None, None, "active")
    assert await repo.unlinked(channel="teams") == [], "a placeholder is not an account an admin could link"
    assert await repo.attach(placeholder["id"], "per-pat", now=NOW, actor="admin", via="teams-link") is None
    linked = await _install(repo, "a:1Linked", person_id="per-pat")
    again = await _install(repo, "a:1Linked", entra_object_id="", platform_user_id="", now=NOW + DAY)
    assert again == linked, "an install that could not be checked leaves a stored conversation as it is"


async def test_a_checked_install_naming_another_account_than_the_conversation_holds_changes_nothing(
    db_with_migrations: DatabasePool,
) -> None:
    repo = _repo(db_with_migrations)
    await _people(db_with_migrations, "pat", "lee")
    theirs = await _install(repo, person_id="per-pat")
    other = await _install(repo, entra_object_id=OID_2, person_id="per-lee", now=NOW + DAY)
    assert other == theirs, "the conversation keeps its account and its person"
    assert await repo.personal("per-lee", channel="teams") is None


async def test_another_account_does_not_take_a_person_s_conversation(db_with_migrations: DatabasePool) -> None:
    """A second account mapped to someone (an admin gave them two teams identities) does not replace their chat."""
    repo = _repo(db_with_migrations)
    await _people(db_with_migrations, "pat")
    theirs = await _install(repo, "a:1Theirs", person_id="per-pat")
    other = await _install(repo, "a:1Other", entra_object_id=OID_2, person_id="per-pat", now=NOW + DAY)
    assert other["person_id"] is None, "another account's conversation is listed for an admin, not theirs"
    kept = await repo.personal("per-pat", channel="teams")
    assert kept is not None and (kept["id"], kept["state"]) == (theirs["id"], "active")


async def test_two_events_for_one_install_at_once_record_it_once(db_with_migrations: DatabasePool) -> None:
    """Teams sends an installationUpdate and a conversationUpdate for one install: both may arrive together."""
    import asyncio

    repo = _repo(db_with_migrations)
    names = [f"p{n}" for n in range(10)]
    await _people(db_with_migrations, *names)
    for n, name in enumerate(names):
        oid = f"00000000-0000-0000-0001-{n:012d}"
        both = await asyncio.gather(
            *(_install(repo, f"a:1{name}", entra_object_id=oid, person_id=f"per-{name}") for _ in range(2)),
            return_exceptions=True,
        )
        assert not [b for b in both if isinstance(b, BaseException)], f"an install recorded twice at once: {both}"
        row = await repo.personal(f"per-{name}", channel="teams")
        assert row is not None and row["conversation_id"] == f"a:1{name}", "and it is the person's"
    assert len(await _personal_rows(db_with_migrations)) == 10


async def test_every_link_unlinking_and_dropped_row_is_audited(db_with_migrations: DatabasePool) -> None:
    repo = _repo(db_with_migrations)
    await _people(db_with_migrations, "pat", "lee")
    waiting = await repo.claim_install("per-pat", channel="teams", now=NOW, every=DAY, retry_every=QUARTER)
    assert waiting is not None
    own = await _install(repo, "a:1Own")  # a row of its own, unlinked
    await _install(repo, "a:1Own", person_id="per-pat", now=NOW + QUARTER)  # the waiting row goes
    newer = await _install(repo, "a:1Newer", person_id="per-pat", now=NOW + DAY)  # replaces a:1Own
    lees = await _install(repo, "a:1Lee", entra_object_id=OID_2)
    await repo.attach(lees["id"], "per-lee", now=NOW + DAY, actor="admin@example.com", via="teams-link")
    await repo.unlink_account(
        "per-lee", OID_2, channel="teams", now=NOW + DAY, actor="admin@example.com", reason="identity_removed"
    )
    assert await _audits(db_with_migrations) == [
        (
            "chat_conversation.dropped",
            "system",
            {"conversation_ref": waiting["id"], "person_id": "per-pat", "reason": "installed"},
        ),
        (
            "chat_conversation.linked",
            "system",
            {"conversation_ref": own["id"], "person_id": "per-pat", "via": "teams-install"},
        ),
        (
            "chat_conversation.unlinked",
            "system",
            {"conversation_ref": own["id"], "person_id": "per-pat", "reason": "replaced"},
        ),
        (
            "chat_conversation.linked",
            "system",
            {"conversation_ref": newer["id"], "person_id": "per-pat", "via": "teams-install"},
        ),
        (
            "chat_conversation.linked",
            "admin@example.com",
            {"conversation_ref": lees["id"], "person_id": "per-lee", "via": "teams-link"},
        ),
        (
            "chat_conversation.unlinked",
            "admin@example.com",
            {"conversation_ref": lees["id"], "person_id": "per-lee", "reason": "identity_removed"},
        ),
    ]
    lee_after = await repo.get(lees["id"])
    assert lee_after is not None and (lee_after["person_id"], lee_after["state"]) == (None, "active"), (
        "an unlinked account stays, for an admin to link again"
    )


async def test_attach_takes_only_an_unlinked_account(db_with_migrations: DatabasePool) -> None:
    repo = _repo(db_with_migrations)
    await _people(db_with_migrations, "pat", "lee")
    pats = await _install(repo, person_id="per-pat")
    assert await repo.attach(pats["id"], "per-lee", now=NOW, actor="admin", via="teams-link") is None, (
        "a conversation linked to someone is never linked to someone else"
    )
    assert (await repo.get(pats["id"]))["person_id"] == "per-pat"


async def test_an_account_found_by_its_object_id_is_an_unlinked_one(db_with_migrations: DatabasePool) -> None:
    repo = _repo(db_with_migrations)
    await _people(db_with_migrations, "pat")
    await _install(repo, person_id="per-pat")
    assert await repo.unlinked_matching(channel="teams", entra_object_ids=[PAT_OID], email="") is None, (
        "an account linked to someone is not found for anyone else"
    )


@pytest.mark.parametrize(
    "case",
    ["uninstalled", "a-guest-s", "linked"],
)
async def test_an_account_found_by_email_is_an_active_unlinked_member_s(
    db_with_migrations: DatabasePool, case: str
) -> None:
    repo = _repo(db_with_migrations)
    await _people(db_with_migrations, "lee")
    row = await _install(
        repo,
        account_email="dee@example.com",
        account_role="guest" if case == "a-guest-s" else "user",
        person_id="per-lee" if case == "linked" else None,
    )
    if case == "uninstalled":
        await repo.mark_gone(row["id"], state="uninstalled_by_user", now=NOW)
    assert await repo.unlinked_matching(channel="teams", entra_object_ids=[], email="dee@example.com") is None


async def test_unlinking_an_account_leaves_the_person_s_other_conversations(db_with_migrations: DatabasePool) -> None:
    repo = _repo(db_with_migrations)
    await _people(db_with_migrations, "pat")
    await _install(repo, person_id="per-pat")
    assert (
        await repo.unlink_account("per-pat", OID_2, channel="teams", now=NOW, actor="admin", reason="identity_removed")
        == 0
    )
    assert (await repo.personal("per-pat", channel="teams")) is not None


GROUP = "19:b8577894a63548969c5c92bb9c80c5e1@thread.v2"


async def test_a_thread_is_never_stored_as_a_personal_chat(db_with_migrations: DatabasePool) -> None:
    repo = _repo(db_with_migrations)
    await _people(db_with_migrations, "pat")
    theirs = await _install(repo, "a:1Pat", person_id="per-pat")
    for object_id in (PAT_OID, ""):  # a checked install, and one that could not be checked
        assert (
            await repo.record_personal(
                GROUP,
                channel="teams",
                service_url=URL,
                tenant_id=TENANT,
                platform_user_id="29:1Pat" if object_id else "",
                entra_object_id=object_id,
                now=NOW + DAY,
                person_id="per-pat" if object_id else None,
            )
            is None
        ), "a group chat, a meeting chat or a channel is never anyone's own chat"
    assert await repo.by_conversation(GROUP, channel="teams") is None
    kept = await repo.personal("per-pat", channel="teams")
    assert kept is not None and (kept["id"], kept["state"]) == (theirs["id"], "active"), "and nothing is replaced"
    group = await repo.record_group(GROUP, channel="teams", service_url=URL, tenant_id=TENANT, now=NOW)
    assert group is not None and group["kind"] == "group", "the chat's own event stores it as a group"


async def test_a_group_event_never_takes_a_personal_chat_s_placeholder(db_with_migrations: DatabasePool) -> None:
    """An install that could not be checked leaves a placeholder of a personal chat; a group event naming that chat
    changes nothing, and the person's next checked install fills it in."""
    repo = _repo(db_with_migrations)
    await _people(db_with_migrations, "pat")
    placeholder = await _install(repo, "a:1Pat", entra_object_id="", platform_user_id="")
    assert await repo.record_group("a:1Pat", channel="teams", service_url=URL, tenant_id=TENANT, now=NOW) is None
    filled = await _install(repo, "a:1Pat", person_id="per-pat", now=NOW + DAY)
    assert (filled["id"], filled["kind"], filled["person_id"]) == (placeholder["id"], "personal", "per-pat")


async def test_an_account_in_a_chat_no_personal_one_is_listed_and_never_matched(
    db_with_migrations: DatabasePool,
) -> None:
    """A checked account whose chat is not its personal chat by its id keeps its email and name, no object id."""
    repo = _repo(db_with_migrations)
    other = f"19:{PAT_OID}_{OID_2}@unq.gbl.spaces"
    shown = await _install(repo, other, entra_object_id="", platform_user_id="", account_email="dee@example.com")
    assert (shown["entra_object_id"], shown["account_email"], shown["person_id"]) == (None, "dee@example.com", None)
    listed = await repo.unlinked(channel="teams")
    assert [r["id"] for r in listed] == [shown["id"]], "listed for an admin to see"
    assert await repo.unlinked_matching(channel="teams", entra_object_ids=[PAT_OID], email="dee@example.com") is None
    await _people(db_with_migrations, "dee")
    assert await repo.attach(shown["id"], "per-dee", now=NOW, actor="admin", via="teams-link") is None


async def test_attach_refuses_a_thread_s_id_whatever_its_row_says(db_with_migrations: DatabasePool) -> None:
    """A row an earlier release stored for a thread's id is never linked."""
    repo = _repo(db_with_migrations)
    await _people(db_with_migrations, "pat")
    await db_with_migrations.execute(
        "INSERT INTO chat_conversations (id, channel, kind, conversation_id, entra_object_id, state, account_role,"
        " created_at, updated_at) VALUES ('chat-0000000000ff', 'teams', 'personal', $1, $2, 'active', 'user', $3, $3)",
        GROUP,
        PAT_OID,
        NOW,
    )
    assert await repo.attach("chat-0000000000ff", "per-pat", now=NOW, actor="admin", via="teams-link") is None


async def test_a_person_identity_mapping_found_is_linked_only_while_they_hold_the_identity(
    db_with_migrations: DatabasePool,
) -> None:
    """Their identity was taken from them, or they were disabled, between identity mapping and the link."""
    repo = _repo(db_with_migrations)
    await _people(db_with_migrations, "pat", "lee")
    await db_with_migrations.execute(
        "INSERT INTO person_identities (person_id, kind, value) VALUES ('per-lee', 'teams', $1)", OID_2
    )
    await db_with_migrations.execute("UPDATE people SET disabled = true WHERE id = 'per-lee'")
    taken = await _install(repo, "a:1Pat", person_id="per-pat", holds=False)
    assert taken["person_id"] is None, "Pat does not hold the account's identity"
    disabled = await _install(repo, "a:1Lee", entra_object_id=OID_2, person_id="per-lee")
    assert disabled["person_id"] is None, "Lee is disabled"
    await db_with_migrations.execute(
        "INSERT INTO person_identities (person_id, kind, value) VALUES ('per-pat', 'teams', $1)", PAT_OID.upper()
    )
    again = await _install(repo, "a:1Pat", person_id="per-pat", now=NOW + DAY)
    assert again["person_id"] == "per-pat", "held, whatever its case, they are linked"


async def test_an_admin_s_decision_keeps_an_account_from_a_person_by_email(db_with_migrations: DatabasePool) -> None:
    repo = _repo(db_with_migrations)
    await _people(db_with_migrations, "pat", "lee")
    account = await _install(repo, "a:1X", account_email="pat@example.com")
    found = await repo.unlinked_matching(
        channel="teams", entra_object_ids=[], email="pat@example.com", person_id="per-pat"
    )
    assert found is not None and found["id"] == account["id"]
    await repo.decline("per-pat", PAT_OID.upper(), channel="teams", actor="admin", now=NOW)
    assert await repo.declined("per-pat", PAT_OID, channel="teams")
    assert not await repo.declined("per-lee", PAT_OID, channel="teams")
    assert (
        await repo.unlinked_matching(channel="teams", entra_object_ids=[], email="pat@example.com", person_id="per-pat")
        is None
    ), "never theirs again by email"
    by_id = await repo.unlinked_matching(channel="teams", entra_object_ids=[PAT_OID], email="", person_id="per-pat")
    assert by_id is not None, "giving them the identity again still finds it"
    other = await repo.unlinked_matching(
        channel="teams", entra_object_ids=[], email="pat@example.com", person_id="per-lee"
    )
    assert other is not None, "the decision is about that person only"


async def test_a_person_never_unlinks_someone_else_s_chat(db_with_migrations: DatabasePool) -> None:
    repo = _repo(db_with_migrations)
    await _people(db_with_migrations, "pat", "lee")
    lees = await _install(repo, "a:1Lee", person_id="per-lee")
    assert (
        await repo.unlink_account(
            "per-pat", PAT_OID, channel="teams", now=NOW, actor="admin", reason="identity_removed"
        )
        == 0
    )
    kept = await repo.personal("per-lee", channel="teams")
    assert kept is not None and kept["id"] == lees["id"], "Lee's chat, of the same account, stays theirs"
