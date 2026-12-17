"""The people API (#179 pull request 3): read, add, change and remove people, on the real app and Postgres.

Operators and admins read, admins write, and a key with a repository
allowlist reads nobody and writes nothing. A write with problems is one 422
naming each by where it is, never its value; a value someone else holds is a
409; a change guarded by If-Match is refused once the person changed. The
hand-off list moved to /handoffs/people. A user's login route makes no person,
says when a cleared login falls back, and a login is one person's: another
user's login is no person's identity, and another person's identity is no
user's login.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient

from embry0.storage.repositories.api_keys import ApiKeysRepository
from tests.fixtures.repository_writes import COVERED, MASTER, repository_writes_app

pytestmark = pytest.mark.requires_postgres

PEOPLE = "/api/v1/people"


async def _call(app: Any, method: str, url: str, token: str, body: Any = None, **headers: str) -> Any:
    sent = {"Authorization": f"Bearer {token}", "X-Requested-With": "XMLHttpRequest"}
    sent.update({key.replace("_", "-"): value for key, value in headers.items()})
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://test", headers=sent) as client:
        return await client.request(method, url, json=body)


@pytest.fixture
async def people_app(db_with_migrations: Any, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[tuple[Any, Any]]:
    async with repository_writes_app(db_with_migrations, monkeypatch) as (app, keys, _values):
        repo = ApiKeysRepository(app.state.db)
        _row, operator = await repo.create(name="operator", scope="operate", user_id=None, created_by="tests")
        _row, reader = await repo.create(name="reader", scope="read", user_id=None, created_by="tests")
        app.state.test_keys = {"operator": operator, "reader": reader, "limited": keys.limited}
        yield app, keys


async def _user(app: Any, user_id: str, email: str) -> None:
    await app.state.db.execute(
        "INSERT INTO users (id, auth0_sub, email, name, tier) VALUES ($1, $1, $2, '', 'operator')", user_id, email
    )


async def test_an_admin_adds_reads_changes_and_removes_a_person(people_app: tuple[Any, Any]) -> None:
    app, _keys = people_app
    made = await _call(
        app,
        "POST",
        PEOPLE,
        MASTER,
        {
            "name": "Ada",
            "email": "ada@example.com",
            "hours": "9-17",
            "identities": [{"kind": "github", "value": "ada-l"}],
        },
    )
    assert made.status_code == 201, made.text
    ada = made.json()
    assert (ada["name"], ada["hours"], ada["identities"]) == ("Ada", "09-17", [{"kind": "github", "value": "ada-l"}])
    etag = made.headers["etag"]
    listed = (await _call(app, "GET", PEOPLE, app.state.test_keys["operator"])).json()
    assert [p["id"] for p in listed["people"]] == [ada["id"]] and "created_by" not in listed["people"][0]
    one = await _call(app, "GET", f"{PEOPLE}/{ada['id']}", app.state.test_keys["operator"])
    assert one.status_code == 200 and one.headers["etag"] == etag

    changed = await _call(
        app,
        "PATCH",
        f"{PEOPLE}/{ada['id']}",
        MASTER,
        {"timezone": "Europe/London", "identities": [{"kind": "slack", "value": "U024BE7LH"}]},
        if_match=etag,
    )
    assert changed.status_code == 200, changed.text
    assert changed.json()["identities"] == [{"kind": "slack", "value": "U024BE7LH"}], (
        "identities given are the person's"
    )
    stale = await _call(app, "PATCH", f"{PEOPLE}/{ada['id']}", MASTER, {"hours": None}, if_match=etag)
    assert stale.status_code == 409 and "read it again" in stale.json()["detail"], stale.text
    blind = await _call(app, "PATCH", f"{PEOPLE}/{ada['id']}", MASTER, {"identities": []})
    assert blind.status_code == 428 and "If-Match" in blind.json()["detail"], (
        f"a change without the version it read would take the identities given since (#691 review): {blind.text}"
    )
    kept = (await _call(app, "GET", f"{PEOPLE}/{ada['id']}", MASTER)).json()
    assert kept["identities"] == [{"kind": "slack", "value": "U024BE7LH"}], "the refused change changed nothing"

    given = await _call(app, "POST", f"{PEOPLE}/{ada['id']}/identities", MASTER, {"kind": "gitlab", "value": "ada"})
    assert given.status_code == 200 and {"kind": "gitlab", "value": "ada"} in given.json()["identities"]
    taken = await _call(app, "DELETE", f"{PEOPLE}/{ada['id']}/identities/gitlab/ADA", MASTER)
    assert taken.status_code == 200 and {"kind": "gitlab", "value": "ada"} not in taken.json()["identities"]
    assert (await _call(app, "DELETE", f"{PEOPLE}/{ada['id']}", MASTER)).status_code == 200
    assert (await _call(app, "GET", f"{PEOPLE}/{ada['id']}", MASTER)).status_code == 404


async def test_a_write_with_problems_names_every_one_by_where_and_never_its_value(people_app: tuple[Any, Any]) -> None:
    app, _keys = people_app
    body = {
        "email": "not-an-address-zz9",
        "hours": "18-09",
        "weekdays": "someday-zz9",
        "nickname": "Zed",
        "identities": [{"kind": "github", "value": "bad--login-zz9"}, {"kind": "myspace", "value": "zz9"}],
    }
    refused = await _call(app, "POST", PEOPLE, MASTER, body)
    assert refused.status_code == 422, refused.text
    where = sorted(".".join(map(str, item["loc"][1:])) for item in refused.json()["detail"])
    assert where == [
        "email",
        "hours",
        "identities.0.value",
        "identities.1.kind",
        "name",
        "nickname",
        "weekdays",
    ], f"every problem is named, by where it is: {where}"
    assert "zz9" not in refused.text and "Zed" not in refused.text, f"a 422 repeats a value: {refused.text}"
    twice = await _call(
        app,
        "POST",
        PEOPLE,
        MASTER,
        {"name": "Bo", "identities": [{"kind": "github", "value": "bo"}, {"kind": "github", "value": "BO"}]},
    )
    assert twice.status_code == 422 and [i["loc"] for i in twice.json()["detail"]] == [["body", "identities", 1]]


async def test_a_value_someone_else_holds_is_a_409(people_app: tuple[Any, Any]) -> None:
    app, _keys = people_app
    cy = await _call(
        app, "POST", PEOPLE, MASTER, {"name": "Cy", "identities": [{"kind": "github", "value": "cy-login"}]}
    )
    assert cy.status_code == 201, cy.text
    first = await _call(app, "POST", PEOPLE, MASTER, {"name": "Ada", "email": "ada@example.com"})
    assert first.status_code == 201
    for body, field in (
        ({"name": "Ada again", "email": "ADA@example.com"}, "email"),
        ({"name": "Not Cy", "identities": [{"kind": "github", "value": "CY-login"}]}, "identity"),
    ):
        refused = await _call(app, "POST", PEOPLE, MASTER, body)
        assert refused.status_code == 409 and field in refused.json()["detail"], (field, refused.text)
    given = await _call(
        app, "POST", f"{PEOPLE}/{first.json()['id']}/identities", MASTER, {"kind": "github", "value": "cy-login"}
    )
    assert given.status_code == 409, f"another person's login was given to a person not theirs: {given.text}"
    made_theirs = await _call(
        app,
        "PATCH",
        f"{PEOPLE}/{first.json()['id']}",
        MASTER,
        {"identities": [{"kind": "github", "value": "Cy-Login"}]},
        if_match=first.headers["etag"],
    )
    assert made_theirs.status_code == 409 and "identity" in made_theirs.json()["detail"], (
        f"another person's login was made a person's identities: {made_theirs.text}"
    )


async def test_operators_read_admins_write_and_a_limited_key_reads_nobody(people_app: tuple[Any, Any]) -> None:
    app, keys = people_app
    ada = (await _call(app, "POST", PEOPLE, MASTER, {"name": "Ada"})).json()
    operator, reader = app.state.test_keys["operator"], app.state.test_keys["reader"]
    assert (await _call(app, "GET", PEOPLE, operator)).json()["count"] == 1
    assert (await _call(app, "GET", PEOPLE, reader)).status_code == 403, "a read key is no operator"
    assert (await _call(app, "POST", PEOPLE, operator, {"name": "Bo"})).status_code == 403, "operators only read"
    assert (await _call(app, "PATCH", f"{PEOPLE}/{ada['id']}", operator, {"name": "A"})).status_code == 403
    limited = keys.limited
    assert (await _call(app, "GET", PEOPLE, limited)).json() == {"people": [], "count": 0}
    assert (await _call(app, "GET", f"{PEOPLE}/{ada['id']}", limited)).status_code == 404
    assert (await _call(app, "GET", f"{PEOPLE}/suggestions", limited)).json() == {
        "users": [],
        "owners": [],
        "teams": {"unlinked": [], "unreachable": [], "install_link": None},
    }
    assert (await _call(app, "POST", PEOPLE, limited, {"name": "Bo"})).status_code == 403
    assert (await _call(app, "DELETE", f"{PEOPLE}/{ada['id']}", limited)).status_code == 403


async def test_the_hand_off_list_moved_and_people_answers_the_directory(people_app: tuple[Any, Any]) -> None:
    app, _keys = people_app
    await _user(app, "usr-da", "da@example.com")
    handoffs = (await _call(app, "GET", "/api/v1/handoffs/people", MASTER)).json()["people"]
    assert [p["email"] for p in handoffs] == ["da@example.com"], f"who a decision can be sent to: {handoffs}"
    assert (await _call(app, "GET", PEOPLE, MASTER)).json() == {"people": [], "count": 0}, "nobody is a person yet"


async def test_suggestions_list_users_with_no_person_and_owner_logins_nobody_holds(
    people_app: tuple[Any, Any],
) -> None:
    app, _keys = people_app
    await _user(app, "usr-ed", "ed@example.com")
    await app.state.db.execute(
        "INSERT INTO repo_preferences (repo, owners) VALUES ($1, $2) ON CONFLICT (repo) DO UPDATE SET owners = $2",
        COVERED,
        ["owner-one", "Owner-Two"],
    )
    suggested = (await _call(app, "GET", f"{PEOPLE}/suggestions", MASTER)).json()
    assert "usr-ed" in [u["user_id"] for u in suggested["users"]]
    owners = {o["login"]: (o.get("forge"), o["repos"]) for o in suggested["owners"]}
    assert (owners.get("owner-one"), owners.get("owner-two")) == (("github", [COVERED]), ("github", [COVERED])), (
        f"each owner login on its repository's forge, with the repositories naming it: {owners}"
    )
    await _call(
        app,
        "POST",
        PEOPLE,
        MASTER,
        {"name": "Ed", "user_id": "usr-ed", "identities": [{"kind": "github", "value": "OWNER-ONE"}]},
    )
    after = (await _call(app, "GET", f"{PEOPLE}/suggestions", MASTER)).json()
    assert "usr-ed" not in [u["user_id"] for u in after["users"]], "a user who is a person is no suggestion"
    still = [o["login"] for o in after["owners"]]
    assert "owner-one" not in still and "owner-two" in still, f"an owner a person holds is no suggestion: {still}"


async def test_suggestions_read_an_owner_on_its_organization_s_forge(people_app: tuple[Any, Any]) -> None:
    """An owner login is suggested on the forge of its repository's organization, through the deployment's own
    organizations: a GitLab organization's owner is a GitLab login, which a person's GitHub login of the same text
    does not hold and their GitLab login does."""
    app, _keys = people_app
    await app.state.organizations_repo.register(COVERED.split("/")[0], "gitlab", created_by="tests")
    await app.state.db.execute(
        "INSERT INTO repo_preferences (repo, owners) VALUES ($1, $2) ON CONFLICT (repo) DO UPDATE SET owners = $2",
        COVERED,
        ["lab-owner"],
    )
    await _call(app, "POST", PEOPLE, MASTER, {"name": "Hub", "identities": [{"kind": "github", "value": "lab-owner"}]})
    owners = {o["login"]: (o.get("forge"), o["repos"]) for o in (await _suggested(app))["owners"]}
    assert owners.get("lab-owner") == ("gitlab", [COVERED]), (
        f"the owner of a GitLab organization's repository is suggested as a GitLab login: {owners}"
    )
    await _call(app, "POST", PEOPLE, MASTER, {"name": "Lab", "identities": [{"kind": "gitlab", "value": "lab-owner"}]})
    still = [(o.get("forge"), o["login"]) for o in (await _suggested(app))["owners"]]
    assert ("gitlab", "lab-owner") not in still, f"a person's GitLab login holds the GitLab owner: {still}"


async def _suggested(app: Any) -> dict[str, Any]:
    answer = await _call(app, "GET", f"{PEOPLE}/suggestions", MASTER)
    assert answer.status_code == 200, f"the suggestions are read: {answer.status_code} {answer.text}"
    return dict(answer.json())


async def test_an_owner_is_suggested_on_its_forge_and_only_that_forge_s_identity_holds_it(
    people_app: tuple[Any, Any],
) -> None:
    """#181: an owner is a handle. A bare one is on its repository's forge, a named one on its own; a person holds
    it by an identity of that forge only."""
    app, _keys = people_app
    await app.state.repos_repo.register("lab/web", forge="gitlab")
    await app.state.db.execute(
        "INSERT INTO repo_preferences (repo, owners) VALUES ($1, $2) ON CONFLICT (repo) DO UPDATE SET owners = $2",
        "lab/web",
        ["Mira", "github:mira", "gitlab:bob_s"],
    )
    suggested = (await _call(app, "GET", f"{PEOPLE}/suggestions", MASTER)).json()["owners"]
    mine = {(o["forge"], o["login"]): o["repos"] for o in suggested if "lab/web" in o["repos"]}
    assert mine == {("gitlab", "mira"): ["lab/web"], ("github", "mira"): ["lab/web"], ("gitlab", "bob_s"): ["lab/web"]}
    made = await _call(
        app, "POST", PEOPLE, MASTER, {"name": "Mira", "identities": [{"kind": "gitlab", "value": "MIRA"}]}
    )
    assert made.status_code == 201, made.text
    after = (await _call(app, "GET", f"{PEOPLE}/suggestions", MASTER)).json()["owners"]
    left = {(o["forge"], o["login"]) for o in after if "lab/web" in o["repos"]}
    assert left == {("github", "mira"), ("gitlab", "bob_s")}, "a GitLab identity holds the GitLab owner alone"
    # The organization's forge wins over the repository's own registration, as owners resolve (owner_people).
    await app.state.organizations_repo.register("lab2", "gitlab")
    await app.state.db.execute(
        "INSERT INTO repo_preferences (repo, owners) VALUES ($1, $2) ON CONFLICT (repo) DO UPDATE SET owners = $2",
        "lab2/api",
        ["Theo"],
    )
    org = {
        (o["forge"], o["login"]) for o in (await _call(app, "GET", f"{PEOPLE}/suggestions", MASTER)).json()["owners"]
    }
    assert ("gitlab", "theo") in org and ("github", "theo") not in org, org


# ---- Teams accounts and installs (question cards step 3a) ----

OID = "00000000-aaaa-bbbb-cccc-000000000001"


async def _teams_account(app: Any, conversation_id: str, *, email: str, oid: str = OID) -> dict[str, Any]:
    import inspect
    from datetime import UTC, datetime

    repo = getattr(app.state, "chat_conversations_repo", None)
    assert repo is not None and "account_role" in inspect.signature(repo.record_personal).parameters, (
        "the app keeps the Teams accounts with their email, name and role (question cards step 3a)"
    )
    row = await repo.record_personal(
        conversation_id,
        channel="teams",
        service_url="https://smba.trafficmanager.net/emea/",
        tenant_id="11111111-2222-3333-4444-555555555555",
        platform_user_id="29:1Dee",
        entra_object_id=oid,
        now=datetime.now(UTC),
        account_email=email,
        account_name="Dee",
        account_role="user",
    )
    assert row is not None
    return dict(row)


async def test_suggestions_list_teams_accounts_no_person_holds_and_who_is_not_reachable(
    people_app: tuple[Any, Any],
) -> None:
    from datetime import UTC, datetime, timedelta

    app, _keys = people_app
    account = await _teams_account(app, "a:1Dee", email="dee@example.com")
    pat = (await _call(app, "POST", PEOPLE, MASTER, {"name": "Pat", "email": "pat@example.com"})).json()
    repo = app.state.chat_conversations_repo
    waiting = await repo.claim_install(
        pat["id"],
        channel="teams",
        now=datetime.now(UTC) - timedelta(hours=2),
        every=timedelta(days=1),
        retry_every=timedelta(minutes=15),
    )
    assert waiting is not None
    await app.state.integration_repo.update(teams_catalog_app_id="aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee")
    teams = (await _suggested(app)).get("teams")
    assert teams is not None, "the suggestions name the Teams accounts and installs (question cards step 3a)"
    assert [(a["conversation_ref"], a["email"], a["name"], a["entra_object_id"]) for a in teams["unlinked"]] == [
        (account["id"], "dee@example.com", "Dee", OID)
    ]
    assert [(u["person_id"], u["name"], u["problem"]) for u in teams["unreachable"]] == [(pat["id"], "Pat", None)]
    assert teams["install_link"] == "https://teams.microsoft.com/l/app/aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"


async def test_without_a_catalog_id_there_is_no_install_link(people_app: tuple[Any, Any]) -> None:
    app, _keys = people_app
    teams = (await _suggested(app)).get("teams")
    assert teams is not None and teams["install_link"] is None, "no catalog id, no install link"


@pytest.mark.parametrize("by", ["email", "teams-identity"])
async def test_a_person_given_an_account_s_email_or_identity_is_linked_to_it(
    people_app: tuple[Any, Any], by: str
) -> None:
    app, _keys = people_app
    account = await _teams_account(app, "a:1Dee", email="Dee@Example.com")
    body: dict[str, Any] = {"name": "Dee"}
    if by == "email":
        body["email"] = "dee@example.com"
    else:
        body["identities"] = [{"kind": "teams", "value": OID}]
    made = await _call(app, "POST", PEOPLE, MASTER, body)
    assert made.status_code == 201, made.text
    person = made.json()
    linked = await app.state.chat_conversations_repo.personal(person["id"], channel="teams")
    assert linked is not None and linked["id"] == account["id"], "the admin's link takes effect at once"
    assert (await _suggested(app)).get("teams", {}).get("unlinked") == []
    assert {"kind": "teams", "value": OID} in [
        {"kind": i["kind"], "value": i["value"]} for i in person["identities"]
    ], "the person answered has the account's object id as their teams identity"


async def test_an_identity_added_later_links_the_account_too(people_app: tuple[Any, Any]) -> None:
    app, _keys = people_app
    account = await _teams_account(app, "a:1Dee", email="someone-else@example.com")
    person = (await _call(app, "POST", PEOPLE, MASTER, {"name": "Dee"})).json()
    added = await _call(app, "POST", f"{PEOPLE}/{person['id']}/identities", MASTER, {"kind": "teams", "value": OID})
    assert added.status_code == 200, added.text
    linked = await app.state.chat_conversations_repo.personal(person["id"], channel="teams")
    assert linked is not None and linked["id"] == account["id"], "an identity added later links the account too"


async def test_an_email_given_later_links_the_account(people_app: tuple[Any, Any]) -> None:
    app, _keys = people_app
    account = await _teams_account(app, "a:1Dee", email="dee@example.com")
    made = await _call(app, "POST", PEOPLE, MASTER, {"name": "Dee"})
    person = made.json()
    changed = await _call(
        app, "PATCH", f"{PEOPLE}/{person['id']}", MASTER, {"email": "dee@example.com"}, if_match=made.headers["ETag"]
    )
    assert changed.status_code == 200, changed.text
    linked = await app.state.chat_conversations_repo.personal(person["id"], channel="teams")
    assert linked is not None and linked["id"] == account["id"], "an email given later links the account too"
    again = await _call(
        app, "PATCH", f"{PEOPLE}/{person['id']}", MASTER, {"hours": "09-17"}, if_match=changed.headers["ETag"]
    )
    assert again.status_code == 200, f"the version answered is the person as linking left them: {again.text}"


async def test_a_disabled_person_is_not_linked_to_an_account(people_app: tuple[Any, Any]) -> None:
    app, _keys = people_app
    await _teams_account(app, "a:1Dee", email="dee@example.com")
    made = await _call(app, "POST", PEOPLE, MASTER, {"name": "Dee", "email": "dee@example.com", "disabled": True})
    assert made.status_code == 201, made.text
    assert await app.state.chat_conversations_repo.personal(made.json()["id"], channel="teams") is None, (
        "a disabled person gets no cards, and no account is linked to them"
    )


async def _link_audits(app: Any) -> list[tuple[str, str, Any]]:
    import json

    rows = await app.state.db.fetch(
        "SELECT action, actor, details FROM audit_log WHERE action IN "
        "('person.identity.added', 'chat_conversation.linked', 'chat_conversation.unlinked') ORDER BY id"
    )
    return [
        (r["action"], r["actor"], r["details"] if isinstance(r["details"], dict) else json.loads(r["details"]))
        for r in rows
    ]


async def test_a_link_an_admin_s_write_makes_is_audited_as_theirs(people_app: tuple[Any, Any]) -> None:
    app, _keys = people_app
    account = await _teams_account(app, "a:1Dee", email="dee@example.com")
    made = await _call(app, "POST", PEOPLE, MASTER, {"name": "Dee", "email": "dee@example.com"})
    person = made.json()
    audits = await _link_audits(app)
    assert [(action, details.get("via")) for action, _actor, details in audits] == [
        ("chat_conversation.linked", "teams-link"),
        ("person.identity.added", "teams-link"),
    ], f"the link and the identity it gives are both audited as the admin's link: {audits}"
    assert {actor for _action, actor, _details in audits} != {"system"}, "an admin's link is not the system's"
    assert audits[0][2] == {"conversation_ref": account["id"], "person_id": person["id"], "via": "teams-link"}


async def test_taking_a_teams_identity_from_a_person_unlinks_its_account(people_app: tuple[Any, Any]) -> None:
    app, _keys = people_app
    account = await _teams_account(app, "a:1Dee", email="dee@example.com")
    person = (await _call(app, "POST", PEOPLE, MASTER, {"name": "Dee", "email": "dee@example.com"})).json()
    assert (await app.state.chat_conversations_repo.personal(person["id"], channel="teams"))["id"] == account["id"]
    taken = await _call(app, "DELETE", f"{PEOPLE}/{person['id']}/identities/teams/{OID}", MASTER)
    assert taken.status_code == 200, taken.text
    assert await app.state.chat_conversations_repo.personal(person["id"], channel="teams") is None, (
        "a wrong link is undone by taking the identity"
    )
    assert (await _link_audits(app))[-1][0] == "chat_conversation.unlinked"
    listed = (await _suggested(app)).get("teams", {}).get("unlinked", [])
    assert [a["conversation_ref"] for a in listed] == [account["id"]], "the account is listed again, for an admin"


async def test_an_account_that_is_another_person_s_identity_is_not_linked_by_email(
    people_app: tuple[Any, Any],
) -> None:
    from datetime import UTC, datetime

    app, _keys = people_app
    await _teams_account(app, "a:1Dee", email="dee@example.com")
    holder = (await _call(app, "POST", PEOPLE, MASTER, {"name": "Q"})).json()
    await app.state.chat_conversations_repo.record_personal(
        "a:1Q",
        channel="teams",
        service_url="https://smba.trafficmanager.net/emea/",
        tenant_id="11111111-2222-3333-4444-555555555555",
        platform_user_id="29:1Q",
        entra_object_id="00000000-aaaa-bbbb-cccc-0000000000aa",
        now=datetime.now(UTC),
        person_id=holder["id"],
        account_role="user",
    )
    given = await _call(app, "POST", f"{PEOPLE}/{holder['id']}/identities", MASTER, {"kind": "teams", "value": OID})
    assert given.status_code == 200, given.text
    other = (await _call(app, "POST", PEOPLE, MASTER, {"name": "P", "email": "dee@example.com"})).json()
    assert await app.state.chat_conversations_repo.personal(other["id"], channel="teams") is None, (
        "an account that is another person's identity is never linked to someone else"
    )


async def test_an_account_in_a_chat_no_personal_one_is_listed_and_never_linked(people_app: tuple[Any, Any]) -> None:
    """An account that installed the app in a chat that is not its personal chat by its id keeps no object id: it is
    listed, marked, and nothing an admin writes links it."""
    from datetime import UTC, datetime

    app, _keys = people_app
    shown = await app.state.chat_conversations_repo.record_personal(
        f"19:{OID}_00000000-aaaa-bbbb-cccc-000000000002@unq.gbl.spaces",
        channel="teams",
        service_url="https://smba.trafficmanager.net/emea/",
        tenant_id="11111111-2222-3333-4444-555555555555",
        platform_user_id="",
        entra_object_id="",
        now=datetime.now(UTC),
        account_email="dee@example.com",
        account_name="Dee",
        account_role="user",
    )
    assert shown is not None
    listed = (await _suggested(app)).get("teams", {}).get("unlinked", [])
    assert [(a["conversation_ref"], a.get("personal_chat")) for a in listed] == [(shown["id"], False)], (
        "the account is listed, marked as not a personal chat"
    )
    person = (await _call(app, "POST", PEOPLE, MASTER, {"name": "Dee", "email": "dee@example.com"})).json()
    given = await _call(app, "POST", f"{PEOPLE}/{person['id']}/identities", MASTER, {"kind": "teams", "value": OID})
    assert given.status_code == 200, given.text
    assert await app.state.chat_conversations_repo.personal(person["id"], channel="teams") is None, (
        "neither its email nor its object id links it"
    )


async def test_an_account_taken_from_a_person_is_not_linked_to_them_again_by_email(
    people_app: tuple[Any, Any],
) -> None:
    """Taking the identity is the admin's decision that the account is not theirs: no edit, no waiting card and no
    install links it back by email; giving the identity back does."""
    from datetime import UTC, datetime, timedelta

    app, _keys = people_app
    account = await _teams_account(app, "a:1Dee", email="dee@example.com")
    made = await _call(app, "POST", PEOPLE, MASTER, {"name": "Dee", "email": "dee@example.com"})
    person = made.json()
    conversations = app.state.chat_conversations_repo
    assert (await conversations.personal(person["id"], channel="teams"))["id"] == account["id"]
    read = await _call(app, "GET", f"{PEOPLE}/{person['id']}", MASTER)
    taken = await _call(
        app, "PATCH", f"{PEOPLE}/{person['id']}", MASTER, {"identities": []}, if_match=read.headers["ETag"]
    )
    assert taken.status_code == 200, taken.text
    assert taken.json()["identities"] == [], "the identity is not given back in the same write"
    assert await conversations.personal(person["id"], channel="teams") is None, "nor the account linked again"

    class _Graph:
        async def install(self, user: str) -> str:
            return "requested"

    from embry0.interactive.teams.installer import PersonInstaller

    later = datetime.now(UTC) + timedelta(days=2)
    await PersonInstaller(_Graph(), conversations, app.state.people_repo, now=lambda: later).ensure(person["id"])
    assert (await conversations.personal(person["id"], channel="teams") or {}).get("conversation_id") is None, (
        "a waiting card does not link it back by email"
    )
    given = await _call(app, "POST", f"{PEOPLE}/{person['id']}/identities", MASTER, {"kind": "teams", "value": OID})
    assert given.status_code == 200, given.text
    linked = await conversations.personal(person["id"], channel="teams")
    assert linked is not None and linked["id"] == account["id"], "giving the identity back links it"


async def test_deleting_an_identity_keeps_its_account_from_the_person_by_email(people_app: tuple[Any, Any]) -> None:
    app, _keys = people_app
    await _teams_account(app, "a:1Dee", email="dee@example.com")
    person = (await _call(app, "POST", PEOPLE, MASTER, {"name": "Dee", "email": "dee@example.com"})).json()
    removed = await _call(app, "DELETE", f"{PEOPLE}/{person['id']}/identities/teams/{OID}", MASTER)
    assert removed.status_code == 200, removed.text
    read = await _call(app, "GET", f"{PEOPLE}/{person['id']}", MASTER)
    again = await _call(
        app, "PATCH", f"{PEOPLE}/{person['id']}", MASTER, {"hours": "09-17"}, if_match=read.headers["ETag"]
    )
    assert again.status_code == 200, again.text
    assert await app.state.chat_conversations_repo.personal(person["id"], channel="teams") is None, (
        "an edit after the removal does not link it back by email"
    )


async def test_a_person_whose_email_is_not_ascii_is_never_linked_by_email(people_app: tuple[Any, Any]) -> None:
    """The database folds the Kelvin sign to k: such a person is not the ASCII account's."""
    app, _keys = people_app
    await _teams_account(app, "a:1Kate", email="kate@example.com")
    made = await _call(app, "POST", PEOPLE, MASTER, {"name": "K", "email": "\u212aate@example.com"})
    assert made.status_code == 201, f"people are stored as they are given: {made.text}"
    assert await app.state.chat_conversations_repo.personal(made.json()["id"], channel="teams") is None


@pytest.mark.parametrize("taken_by", ["delete", "patch"])
async def test_an_install_right_after_an_identity_is_taken_does_not_link_it_back(
    people_app: tuple[Any, Any], monkeypatch: pytest.MonkeyPatch, taken_by: str
) -> None:
    """The account's install event arrives the moment the removal has committed: the admin's decision is already
    kept, so the account is not linked to the person by their email again, nor installed for by it afterwards."""
    from datetime import UTC, datetime, timedelta

    from embry0.interactive.channel import Address, ChannelEvent, PlatformIdentity
    from embry0.interactive.conversations import record_event
    from embry0.interactive.identity import IdentityMapper
    from embry0.interactive.teams.installer import PersonInstaller
    from embry0.storage.repositories.people import PeopleRepository

    app, _keys = people_app
    people, conversations = app.state.people_repo, app.state.chat_conversations_repo

    async def lookup(address: Address, actor: PlatformIdentity) -> dict[str, Any]:
        return {
            "id": actor.user_id,
            "aadObjectId": OID,
            "email": "pat@example.com",
            "name": "Not Pat",
            "userRole": "user",
            "tenantId": address.tenant_id,
        }

    async def declined(person_id: str, object_id: str) -> bool:
        return bool(await conversations.declined(person_id, object_id, channel="teams"))

    mapper = IdentityMapper(people=people, lookup=lookup, declined=declined)
    now = datetime.now(UTC)

    async def install(at: datetime) -> Any:
        address = Address(
            conversation_ref="",
            channel="teams",
            kind="personal",
            conversation_id="a:1X",
            service_url="https://smba.trafficmanager.net/emea/",
            tenant_id="11111111-2222-3333-4444-555555555555",
        )
        actor = PlatformIdentity(kind="teams", value=OID, user_id="29:1X")
        event = ChannelEvent(kind="installed", address=address, actor=actor, background=True)
        return await record_event(conversations, event, channel="teams", now=at, identify=mapper.identify)

    made = await _call(app, "POST", PEOPLE, MASTER, {"name": "Pat", "email": "pat@example.com"})
    pat = made.json()["id"]
    assert (await install(now))["person_id"] == pat, "the account was linked to Pat by email"
    real_remove, real_update = PeopleRepository.remove_identity, PeopleRepository.update
    raced: list[Any] = []

    async def remove_identity(self: Any, *args: Any, **kwargs: Any) -> Any:
        removed = await real_remove(self, *args, **kwargs)
        raced.append(await install(now + timedelta(minutes=1)))
        return removed

    async def update(self: Any, *args: Any, **kwargs: Any) -> Any:
        changed = await real_update(self, *args, **kwargs)
        raced.append(await install(now + timedelta(minutes=1)))
        return changed

    monkeypatch.setattr(PeopleRepository, "remove_identity", remove_identity)
    monkeypatch.setattr(PeopleRepository, "update", update)
    if taken_by == "delete":
        taken = await _call(app, "DELETE", f"{PEOPLE}/{pat}/identities/teams/{OID}", MASTER)
    else:
        read = await _call(app, "GET", f"{PEOPLE}/{pat}", MASTER)
        taken = await _call(app, "PATCH", f"{PEOPLE}/{pat}", MASTER, {"identities": []}, if_match=read.headers["ETag"])
    assert taken.status_code == 200 and raced, taken.text
    held = [(i.kind, i.value) for i in (await people.get(pat)).identities]
    assert held == [], f"an install right after the removal gave the identity back: {held}"
    graph_asked: list[str] = []

    class Graph:
        async def install(self, user: str) -> str:
            graph_asked.append(user)
            return "requested"

    outcome = await PersonInstaller(Graph(), conversations, people, now=lambda: now + timedelta(hours=2)).ensure(pat)
    assert await conversations.personal(pat, channel="teams") is None, "the account is not Pat's again"
    assert (outcome.status, outcome.reason, graph_asked) == ("refused", "account_declined", [])
    declines = await app.state.db.fetch(
        "SELECT actor, details->>'entra_object_id' AS oid, details->>'person_id' AS person FROM audit_log"
        " WHERE action = 'chat_account.declined'"
    )
    assert [(r["oid"], r["person"]) for r in declines] == [(OID, pat)], "the decision is audited"
    assert declines[0]["actor"] != "system", "as the admin's"
    unreachable = (await _suggested(app))["teams"]["unreachable"]
    assert [(u["person_id"], u["problem"]) for u in unreachable] == [(pat, "account_declined")], (
        "the People page says nothing installs for Pat by email"
    )
