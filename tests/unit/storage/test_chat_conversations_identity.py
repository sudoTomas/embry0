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
from tests.fixtures.chat_declines import decline, declined, unlink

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


async def test_an_account_s_email_is_compared_as_every_address_is(db_with_migrations: DatabasePool) -> None:
    """Without case only while both are ASCII: an account whose email only folds to a person's past ASCII (its K the
    Kelvin sign, which Postgres lowers to "k") is not that person's, and neither is any account for an address that
    is not ASCII."""
    repo = _repo(db_with_migrations)
    await _install(repo, "a:1Kelvin", entra_object_id=OID_2, account_email="\u212aate@example.com")
    assert await repo.unlinked_matching(channel="teams", entra_object_ids=[], email="kate@example.com") is None, (
        "an account whose email only folds to Kate's past ASCII was taken for hers"
    )
    await _install(repo, "a:1Kate", entra_object_id=OID_3, account_email="kate@example.com")
    assert await repo.unlinked_matching(channel="teams", entra_object_ids=[], email="\u212aate@example.com") is None, (
        "a person's address that only folds to an account's past ASCII took that account"
    )


async def test_an_admin_links_an_account_and_the_waiting_row_goes(db_with_migrations: DatabasePool) -> None:
    repo = _repo(db_with_migrations)
    await _people(db_with_migrations, "pat")
    account = await _install(repo, account_email="pat@example.com")
    await repo.claim_install("per-pat", channel="teams", now=NOW, every=DAY, retry_every=QUARTER)
    linked = await repo.attach(account["id"], "per-pat", now=NOW + QUARTER, actor="admin", via="teams-link", held=False)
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
    assert await repo.attach(other["id"], "per-pat", now=NOW, actor="admin", via="teams-link", held=False) is None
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
    assert await repo.attach(placeholder["id"], "per-pat", now=NOW, actor="admin", via="teams-link", held=False) is None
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
    lees = await _install(repo, "a:1Lee", entra_object_id=OID_2, account_email="lee@example.com")
    await repo.attach(lees["id"], "per-lee", now=NOW + DAY, actor="admin@example.com", via="teams-link", held=False)
    await unlink(db_with_migrations, "per-lee", OID_2, now=NOW + DAY, actor="admin@example.com")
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
    assert await repo.attach(pats["id"], "per-lee", now=NOW, actor="admin", via="teams-link", held=False) is None, (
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
    assert await unlink(db_with_migrations, "per-pat", OID_2, now=NOW) == 0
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
    assert await repo.attach(shown["id"], "per-dee", now=NOW, actor="admin", via="teams-link", held=False) is None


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
    assert (
        await repo.attach("chat-0000000000ff", "per-pat", now=NOW, actor="admin", via="teams-link", held=False) is None
    )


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
    await decline(db_with_migrations, "per-pat", PAT_OID.upper(), now=NOW)
    assert await declined(db_with_migrations, "per-pat", PAT_OID)
    assert await declined(db_with_migrations, "per-pat", PAT_OID.upper()), "an object id is the same in any case"
    assert not await declined(db_with_migrations, "per-lee", PAT_OID)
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
    assert await unlink(db_with_migrations, "per-pat", PAT_OID, now=NOW) == 0
    kept = await repo.personal("per-lee", channel="teams")
    assert kept is not None and kept["id"] == lees["id"], "Lee's chat, of the same account, stays theirs"


APP_ID = "0f0e0d0c-0000-1111-2222-333344445555"


@pytest.mark.parametrize("chat", ["a:1Pat", f"19:{PAT_OID}_{APP_ID}@unq.gbl.spaces"], ids=["a", "unq"])
async def test_a_group_is_stored_only_by_a_thread_id(db_with_migrations: DatabasePool, chat: str) -> None:
    """An event calling a personal chat's id a group, before anything stored it, stores nothing: the person's own
    install still makes it theirs."""
    repo = _repo(db_with_migrations)
    await _people(db_with_migrations, "pat")
    assert await repo.record_group(chat, channel="teams", service_url=URL, tenant_id=TENANT, now=NOW) is None, (
        "a personal chat's id is never stored as a group"
    )
    assert await db_with_migrations.fetchval("SELECT count(*) FROM chat_conversations") == 0
    theirs = await _install(repo, chat, person_id="per-pat", now=NOW + QUARTER)
    assert (theirs["kind"], theirs["person_id"]) == ("personal", "per-pat")
    group = await repo.record_group(GROUP, channel="teams", service_url=URL, tenant_id=TENANT, now=NOW)
    assert group is not None and group["kind"] == "group", "a thread's id is"


async def test_the_identity_checked_is_the_person_s_own(db_with_migrations: DatabasePool) -> None:
    """Identity mapping found Pat, but the account's identity is Lee's by the time it is written."""
    repo = _repo(db_with_migrations)
    await _people(db_with_migrations, "pat", "lee")
    await db_with_migrations.execute(
        "INSERT INTO person_identities (person_id, kind, value) VALUES ('per-lee', 'teams', $1)", PAT_OID
    )
    row = await _install(repo, "a:1Pat", person_id="per-pat", holds=False)
    assert row["person_id"] is None, "another person holding the identity does not make the account Pat's"


async def test_attach_checks_again_what_the_account_was_found_by(db_with_migrations: DatabasePool) -> None:
    """Found by a person's teams identity, it is linked only while they hold it. Found by their email, it is linked
    only with its identity, given in the same transaction, and only while the email is theirs, no admin has taken
    the account from them and they are enabled."""
    repo = _repo(db_with_migrations)
    await _people(db_with_migrations, "pat", "lee", "kim")
    account = await _install(repo, "a:1X", entra_object_id=PAT_OID.upper(), account_email="pat@example.com")
    await decline(db_with_migrations, "per-pat", PAT_OID, now=NOW)
    assert await repo.attach(account["id"], "per-pat", now=NOW, actor="system", via="teams-install", held=False) is (
        None
    ), "an account an admin took from them is not linked by their email"
    assert await repo.attach(account["id"], "per-kim", now=NOW, actor="system", via="teams-install", held=False) is (
        None
    ), "an account whose email is not theirs is not linked by it"
    assert await repo.attach(account["id"], "per-kim", now=NOW, actor="system", via="teams-install", held=True) is (
        None
    ), "an identity they no longer hold does not link it"
    lees = await _install(repo, "a:1L", entra_object_id=OID_2, account_email="Lee@Example.com", account_role="guest")
    assert await repo.attach(lees["id"], "per-lee", now=NOW, actor="system", via="teams-install", held=False) is (
        None
    ), "a guest's email does not link it (the account's role as stored now, whatever it was when it was found)"
    await db_with_migrations.execute("UPDATE chat_conversations SET account_role = 'user' WHERE id = $1", lees["id"])
    await db_with_migrations.execute("UPDATE people SET disabled = true WHERE id = 'per-lee'")
    assert await repo.attach(lees["id"], "per-lee", now=NOW, actor="system", via="teams-install", held=False) is (
        None
    ), "a disabled person is not linked"
    await db_with_migrations.execute("UPDATE people SET disabled = false WHERE id = 'per-lee'")
    linked = await repo.attach(lees["id"], "per-lee", now=NOW, actor="system", via="teams-install", held=False)
    assert linked is not None and linked["person_id"] == "per-lee", "by their email, enabled, it is linked"
    given = await db_with_migrations.fetch("SELECT kind, value FROM person_identities WHERE person_id = 'per-lee'")
    assert [(r["kind"], r["value"]) for r in given] == [("teams", OID_2)], "with its identity, in the same write"
    await db_with_migrations.execute(
        "INSERT INTO person_identities (person_id, kind, value) VALUES ('per-kim', 'teams', $1)", PAT_OID
    )
    linked = await repo.attach(account["id"], "per-kim", now=NOW, actor="system", via="teams-install", held=True)
    assert linked is not None and linked["person_id"] == "per-kim", "held, it is linked"


async def _held_account(db: DatabasePool) -> tuple[Any, ChatConversationsRepository, Any]:
    from embry0.storage.repositories.people import PeopleRepository

    people = PeopleRepository(db)
    person = await people.create({"name": "Pat"}, identities=[("teams", PAT_OID)], actor="admin")
    return people, ChatConversationsRepository(db), person


async def test_an_edit_of_a_person_and_their_install_never_deadlock(
    db_with_migrations: DatabasePool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An edit locks the person, then their identities; an install linking them takes the same order. Here the
    install checks the identity just after the edit locked the person and before it removes the identity."""
    import asyncio

    import asyncpg

    from embry0.storage.repositories import chat_conversations as module
    from embry0.storage.repositories.people import PeopleRepository

    people, repo, pat = await _held_account(db_with_migrations)
    checked, edit_locked = asyncio.Event(), asyncio.Event()
    real_holds, real_replace = module._holds, PeopleRepository._replace_identities  # noqa: SLF001

    async def holds(conn: Any, person_id: str, object_id: str) -> bool:
        await edit_locked.wait()
        held = await real_holds(conn, person_id, object_id)
        checked.set()
        await asyncio.sleep(0.3)  # the edit reaches its removal meanwhile
        return held

    async def replace(conn: Any, *args: Any, **kwargs: Any) -> None:
        edit_locked.set()
        try:  # the check waits for the edit to commit, so it may never get here first
            await asyncio.wait_for(checked.wait(), 3)
        except TimeoutError:
            pass
        await real_replace(conn, *args, **kwargs)

    monkeypatch.setattr(module, "_holds", holds)
    monkeypatch.setattr(PeopleRepository, "_replace_identities", staticmethod(replace))
    results = await asyncio.wait_for(
        asyncio.gather(
            people.update(pat.id, {}, actor="admin", identities=[]),
            repo.record_personal(
                "a:1Pat",
                channel="teams",
                service_url=URL,
                tenant_id=TENANT,
                platform_user_id="29:1Pat",
                entra_object_id=PAT_OID,
                now=NOW,
                person_id=pat.id,
                account_role="user",
            ),
            return_exceptions=True,
        ),
        30,
    )
    deadlocked = [r for r in results if isinstance(r, asyncpg.exceptions.DeadlockDetectedError)]
    assert not deadlocked, f"an edit of a person and their install deadlocked: {deadlocked}"
    assert [type(r).__name__ for r in results if isinstance(r, BaseException)] == []
    row = await repo.by_conversation("a:1Pat", channel="teams")
    assert row is not None and row["person_id"] is None, "the identity was gone when the install was written"


async def test_a_person_disabled_while_their_install_is_written_is_not_linked(
    db_with_migrations: DatabasePool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The install checks the person after the edit disabling them wrote it, before it commits."""
    import asyncio

    from embry0.storage.repositories import chat_conversations as module
    from embry0.storage.repositories.people import PeopleRepository

    people, repo, pat = await _held_account(db_with_migrations)
    checked, edit_written = asyncio.Event(), asyncio.Event()
    real_holds, real_replace = module._holds, PeopleRepository._replace_identities  # noqa: SLF001

    async def holds(conn: Any, person_id: str, object_id: str) -> bool:
        await edit_written.wait()
        held = await real_holds(conn, person_id, object_id)
        checked.set()
        return held

    async def replace(conn: Any, *args: Any, **kwargs: Any) -> None:
        edit_written.set()  # disabled = true is written, not committed
        try:
            await asyncio.wait_for(checked.wait(), 3)
        except TimeoutError:
            pass
        await real_replace(conn, *args, **kwargs)

    monkeypatch.setattr(module, "_holds", holds)
    monkeypatch.setattr(PeopleRepository, "_replace_identities", staticmethod(replace))
    results = await asyncio.wait_for(
        asyncio.gather(
            people.update(pat.id, {"disabled": True}, actor="admin"),
            repo.record_personal(
                "a:1Pat",
                channel="teams",
                service_url=URL,
                tenant_id=TENANT,
                platform_user_id="29:1Pat",
                entra_object_id=PAT_OID,
                now=NOW,
                person_id=pat.id,
                account_role="user",
            ),
            return_exceptions=True,
        ),
        30,
    )
    assert [type(r).__name__ for r in results if isinstance(r, BaseException)] == []
    row = await repo.by_conversation("a:1Pat", channel="teams")
    assert (await people.get(pat.id)).disabled
    assert row is not None and row["person_id"] is None, "a person disabled meanwhile was linked"


@pytest.mark.parametrize("removal", ["edit", "remove"])
async def test_removals_and_installs_racing_never_fail(db_with_migrations: DatabasePool, removal: str) -> None:
    """Many rounds of an admin taking a person's teams identity (an edit, or the identity's own removal) while that
    account's install is written, with no hooks: neither side fails (the two lock the person first, so they never
    deadlock)."""
    import asyncio
    import random

    from embry0.storage.repositories.people import PeopleRepository

    people, repo = PeopleRepository(db_with_migrations), ChatConversationsRepository(db_with_migrations)
    pace = random.Random(847)
    failures: dict[str, int] = {}
    for n in range(150):
        object_id = f"00000000-0000-0000-0002-{n:012d}"
        person = await people.create({"name": f"P{n}"}, identities=[("teams", object_id)], actor="admin")

        async def take(person_id: str = person.id, object_id: str = object_id) -> Any:
            await asyncio.sleep(pace.uniform(0, 0.004))
            if removal == "edit":
                return await people.update(person_id, {}, actor="admin", identities=[])
            return await people.remove_identity(person_id, "teams", object_id, actor="admin")

        async def install(person_id: str = person.id, object_id: str = object_id, n: int = n) -> Any:
            await asyncio.sleep(pace.uniform(0, 0.004))
            return await repo.record_personal(
                f"a:1P{n}",
                channel="teams",
                service_url=URL,
                tenant_id=TENANT,
                platform_user_id=f"29:1P{n}",
                entra_object_id=object_id,
                now=NOW,
                person_id=person_id,
                account_role="user",
            )

        for result in await asyncio.gather(take(), install(), return_exceptions=True):
            if isinstance(result, BaseException):
                failures[type(result).__name__] = failures.get(type(result).__name__, 0) + 1
    assert failures == {}, f"an identity's removal and its install raced into errors in 150 rounds: {failures}"


async def test_someone_an_account_was_taken_from_is_listed_as_unreachable(db_with_migrations: DatabasePool) -> None:
    """Nothing installs for them by email, so the People page says so until they have a teams identity or a chat."""
    repo = _repo(db_with_migrations)
    await _people(db_with_migrations, "pat", "lee", "kim", "dee")
    for name in ("pat", "lee", "kim", "dee"):
        await decline(db_with_migrations, f"per-{name}", PAT_OID, now=NOW)
    await decline(db_with_migrations, "per-pat", OID_2, now=NOW + QUARTER)
    await db_with_migrations.execute(
        "INSERT INTO person_identities (person_id, kind, value) VALUES ('per-lee', 'teams', $1)", OID_3
    )
    await db_with_migrations.execute("UPDATE people SET disabled = true WHERE id = 'per-kim'")
    await _install(repo, "a:1Dee", entra_object_id=OID_3, person_id="per-dee", holds=False)
    await db_with_migrations.execute(
        "UPDATE chat_conversations SET person_id = 'per-dee' WHERE conversation_id = 'a:1Dee'"
    )
    listed = await repo.unreachable(channel="teams", now=NOW + DAY, after=timedelta(hours=1))
    assert [(r["person_id"], r["install_problem"], r["name"], r["install_attempted_at"]) for r in listed] == [
        ("per-pat", "account_declined", "Pat", NOW + QUARTER)
    ], "listed once, when last taken; not with a teams identity, disabled, or with a chat of their own"


async def test_an_identity_being_removed_is_waited_for_even_without_its_person_locked(
    db_with_migrations: DatabasePool,
) -> None:
    """The install locks the identity it checks as well as the person. Every removal in the people repository locks
    the person first, so this lock is what holds should a removal not: here one deletes the identity on a connection
    of its own and commits a moment later, and the install waits for it rather than read the identity still there."""
    import asyncio

    people, repo, pat = await _held_account(db_with_migrations)
    async with db_with_migrations.pool.acquire() as removal:
        transaction = removal.transaction()
        await transaction.start()
        await removal.execute("DELETE FROM person_identities WHERE person_id = $1", pat.id)
        install = asyncio.ensure_future(
            repo.record_personal(
                "a:1Pat",
                channel="teams",
                service_url=URL,
                tenant_id=TENANT,
                platform_user_id="29:1Pat",
                entra_object_id=PAT_OID,
                now=NOW,
                person_id=pat.id,
                account_role="user",
            )
        )
        await asyncio.sleep(0.5)
        await transaction.commit()
        row = await asyncio.wait_for(install, 30)
    assert (await people.get(pat.id)).identities == ()
    assert row is not None and row["person_id"] is None, "the install linked an identity being removed"


async def test_whom_the_installer_refuses_for_a_taken_account_is_listed_once_with_that_reason(
    db_with_migrations: DatabasePool,
) -> None:
    """The list follows the installer's own rule: someone an account was taken from, with no teams identity, is
    listed as account_declined whether or not an install was asked for them before (once, whatever their waiting row
    says); not when their chat is active (they are reached) or gone (they removed the app themselves)."""
    repo = _repo(db_with_migrations)
    await _people(db_with_migrations, "pat", "kim", "dee", "lee")
    hour = timedelta(hours=1)
    for name in ("pat", "kim"):
        await repo.claim_install(f"per-{name}", channel="teams", now=NOW, every=DAY, retry_every=QUARTER)
    kims = await repo.personal("per-kim", channel="teams")
    assert kims is not None
    await repo.note_install_problem(kims["id"], "forbidden", now=NOW)
    dees = await _install(repo, "a:1Dee", entra_object_id=OID_3, person_id="per-dee")
    await repo.mark_gone(dees["id"], state="uninstalled_by_user", now=NOW)
    await db_with_migrations.execute("DELETE FROM person_identities WHERE person_id = 'per-dee'")
    for name in ("pat", "kim", "dee", "lee"):
        await decline(db_with_migrations, f"per-{name}", OID_2, now=NOW + QUARTER)
    listed = await repo.unreachable(channel="teams", now=NOW + DAY, after=hour)
    assert sorted((r["person_id"], r["install_problem"]) for r in listed) == [
        ("per-kim", "account_declined"),
        ("per-lee", "account_declined"),
        ("per-pat", "account_declined"),
    ], "waiting or not, listed once as account_declined; one whose chat is gone is not"


async def test_an_install_is_not_claimed_for_someone_deleted_or_disabled(db_with_migrations: DatabasePool) -> None:
    """The claim locks the person first: one deleted meanwhile, or disabled, gets no waiting row and no error."""
    repo = _repo(db_with_migrations)
    await _people(db_with_migrations, "pat")
    assert await repo.claim_install("per-gone", channel="teams", now=NOW, every=DAY, retry_every=QUARTER) is None
    await db_with_migrations.execute("UPDATE people SET disabled = true WHERE id = 'per-pat'")
    assert await repo.claim_install("per-pat", channel="teams", now=NOW, every=DAY, retry_every=QUARTER) is None
    assert await _personal_rows(db_with_migrations) == []


async def test_a_chat_is_released_only_while_its_person_does_not_hold_its_account(
    db_with_migrations: DatabasePool,
) -> None:
    """The installer's backstop reads the person's identities again under their lock: given back meanwhile (in any
    case), the chat stays theirs; not held, it is unlinked, audited as not held."""
    repo = _repo(db_with_migrations)
    await _people(db_with_migrations, "pat")
    await db_with_migrations.execute(
        "INSERT INTO person_identities (person_id, kind, value) VALUES ('per-pat', 'teams', $1)", PAT_OID.upper()
    )
    row = await _install(repo, person_id="per-pat", holds=False)
    assert row["person_id"] == "per-pat"
    assert await repo.release_unheld("per-pat", channel="teams", now=NOW, actor="system") is False
    assert (await repo.get(row["id"]))["person_id"] == "per-pat", "held, the chat stays theirs"
    await db_with_migrations.execute("DELETE FROM person_identities WHERE person_id = 'per-pat'")
    assert await repo.release_unheld("per-pat", channel="teams", now=NOW, actor="system") is True
    assert (await repo.get(row["id"]))["person_id"] is None
    assert (await _audits(db_with_migrations))[-1] == (
        "chat_conversation.unlinked",
        "system",
        {"conversation_ref": row["id"], "person_id": "per-pat", "reason": "not_held"},
    )


async def test_the_installer_s_repair_sees_an_identity_given_meanwhile(
    db_with_migrations: DatabasePool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The repair holds the person's lock from its read to its write: an identity given to them in between waits for
    it, so a chat is never unlinked as not held while its person holds its account."""
    import asyncio

    from embry0.storage.repositories import chat_conversations as module

    people, repo, pat = await _held_account(db_with_migrations)
    row = await _install(repo, person_id=pat.id, holds=False)
    assert row["person_id"] == pat.id
    await db_with_migrations.execute("DELETE FROM person_identities WHERE person_id = $1", pat.id)  # by hand
    real = module._unlink  # noqa: SLF001
    granted: list[Any] = []

    async def unlink(conn: Any, row: Any, now: Any, **kwargs: Any) -> Any:
        if kwargs.get("reason") == "not_held" and not granted:
            grant = asyncio.ensure_future(people.add_identity(pat.id, "teams", PAT_OID, actor="admin"))
            granted.append(grant)
            await asyncio.wait({grant}, timeout=1.0)  # the identity is given between the repair's read and write
        return await real(conn, row, now, **kwargs)

    monkeypatch.setattr(module, "_unlink", unlink)
    assert await repo.release_unheld(pat.id, channel="teams", now=NOW, actor="system") is True
    assert granted, "the identity was given during the repair"
    await asyncio.wait_for(granted[0], 30)
    order = await db_with_migrations.fetch(
        "SELECT action FROM audit_log WHERE action IN ('chat_conversation.unlinked', 'person.identity.added')"
        " AND details->>'person_id' = $1 ORDER BY id",
        pat.id,
    )
    assert [r["action"] for r in order][-2:] == ["chat_conversation.unlinked", "person.identity.added"], (
        "the chat was unlinked as not held after its account was given to its person"
    )


async def test_the_installer_s_repair_and_a_removal_never_deadlock(
    db_with_migrations: DatabasePool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The repair takes the person before their chat, as the removal does: a removal started as the repair reads
    the chat waits for it, and then unlinks the chat itself."""
    import asyncio

    import asyncpg

    from embry0.storage.repositories import chat_conversations as module

    people, repo, pat = await _held_account(db_with_migrations)
    row = await _install(repo, person_id=pat.id, holds=False)
    assert row["person_id"] == pat.id
    real = module._personal_for_update  # noqa: SLF001
    removals: list[Any] = []

    async def personal_for_update(conn: Any, channel: str, person_id: str) -> Any:
        theirs = await real(conn, channel, person_id)
        if not removals:
            removal = asyncio.ensure_future(people.remove_identity(pat.id, "teams", PAT_OID, actor="admin"))
            removals.append(removal)
            await asyncio.wait({removal}, timeout=1.0)
        return theirs

    monkeypatch.setattr(module, "_personal_for_update", personal_for_update)
    results = await asyncio.gather(
        asyncio.wait_for(repo.release_unheld(pat.id, channel="teams", now=NOW, actor="system"), 30),
        return_exceptions=True,
    )
    monkeypatch.setattr(module, "_personal_for_update", real)
    assert removals, "the removal ran during the repair"
    removed = await asyncio.gather(asyncio.wait_for(removals[0], 30), return_exceptions=True)
    failed = [r for r in [*results, *removed] if isinstance(r, BaseException)]
    assert not [f for f in failed if isinstance(f, asyncpg.exceptions.DeadlockDetectedError)], f"deadlocked: {failed}"
    assert failed == [], failed
    assert results[0] is False, "held when the repair read it: kept"
    assert (await repo.get(row["id"]))["person_id"] is None, "then unlinked by the removal"
