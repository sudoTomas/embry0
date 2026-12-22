"""Who a caller is to the answer rule, and whom they may name (question cards step 3b), on a database.

A signed-in user is the user their session's subject names, with or without an email. A key bound to a user is that
user's person, an admin-scope one an admin whatever its user's tier. Only the relay's own credential (a propose-scope
key with no user, the master key or an admin-scope key) names another person on the routes that take one; everyone
else answers there as themselves. A finished job's decision carries its merge, so only someone who may decide that
merge hands it on.
"""

from __future__ import annotations

from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient, Response

from embry0.storage.database import DatabasePool
from embry0.storage.repositories.api_keys import ApiKeysRepository
from embry0.storage.repositories.users import UsersRepository
from tests.fixtures.answer_world import (
    APPROVAL,
    BOSS,
    JOB,
    NOBODY,
    NOT_AN_APPROVER,
    NOT_THEIR_JOB,
    OWNER,
    PAUSED,
    STARTER,
    STRANGER,
    set_merge_approvers,
    world,
)
from tests.fixtures.repository_writes import COVERED, MASTER, call, ids, repository_writes_app

pytestmark = pytest.mark.requires_postgres

#: A caller other than the relay's own credential naming someone else, word for word (embry0.api.answers).
NAMES_ONLY_ITSELF = (
    "only the relay's own credential may name another person: a signed-in user, or a key bound to a user, answers"
    " as itself"
)
SECRET = "s" * 40


def _sign_in_works(app: Any) -> None:
    """Single sign-on configured, so a session cookie authenticates."""
    app.state.config = app.state.config.model_copy(
        update={
            "auth0_issuer": "https://t.example.com/",
            "auth0_client_id": "cid",
            "auth0_client_secret": "sec",
            "session_secret": SECRET,
            "sso_public_origin": "https://e.example.com",
            "sso_roles_claim": "https://example.com/roles",
        }
    )
    assert app.state.config.sso_enabled


async def _as_session(
    app: Any, db: DatabasePool, sub: str, email: str, method: str, url: str, body: Any = None
) -> Response:
    """``method url`` from a signed-in operator whose session names ``sub`` and carries ``email``."""
    from embry0.api.deps import bust_user_gate_cache
    from embry0.api.session import SESSION_COOKIE, SessionData, encode_session

    epoch = await db.fetchval("SELECT session_epoch FROM users WHERE auth0_sub = $1", sub)
    assert epoch is not None, f"no users row for {sub}"
    cookie = encode_session(
        SECRET,
        SessionData(sub=sub, email=email, name=email or "x", roles=["embry0-operator"], tier="operator", epoch=epoch),
    )
    bust_user_gate_cache()
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(
        transport=transport,
        base_url="http://test",
        headers={"X-Requested-With": "XMLHttpRequest"},
        cookies={SESSION_COOKIE: cookie},
    ) as client:
        return await client.request(method, url, json=body)


async def _key(db: DatabasePool, name: str, scope: str, user_email: str | None) -> str:
    """A key of ``scope``, bound to the user with ``user_email``, or to no user."""
    from embry0.api.deps import bust_api_key_cache

    user = await UsersRepository(db).get_by_email(user_email) if user_email else None
    _row, token = await ApiKeysRepository(db).create(
        name=name, scope=scope, user_id=user.id if user else None, created_by="t"
    )
    bust_api_key_cache()
    return token


async def _status(db: DatabasePool, input_id: str) -> str:
    return str(await db.fetchval("SELECT status FROM issue_inputs WHERE id = $1", input_id))


# -- naming a person on the relay's routes --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("caller", "person", "status", "detail"),
    [
        # The relay's own credential names the person it verified, who is judged by the rule.
        ("propose", STARTER, 200, None),
        ("service-admin", STARTER, 200, None),
        ("master", STARTER, 200, None),
        ("propose", STRANGER, 403, NOT_THEIR_JOB),
        # Anyone else names only themselves.
        (STARTER, STARTER, 200, None),
        (STRANGER, BOSS, 403, NAMES_ONLY_ITSELF),
        (STRANGER, STARTER, 403, NAMES_ONLY_ITSELF),
        ("propose-bound", STARTER, 403, NAMES_ONLY_ITSELF),
        ("service", STARTER, 403, NAMES_ONLY_ITSELF),
    ],
)
async def test_only_the_relay_s_own_credential_names_another_person_on_the_job_routes(
    db_with_migrations: DatabasePool,
    monkeypatch: pytest.MonkeyPatch,
    caller: str,
    person: str,
    status: int,
    detail: str,
) -> None:
    """The relay's job routes (answer, resume, stop) take the person who answers. A propose-scope key with no user,
    an admin-scope key and the master key name the person they verified; a key bound to a user (of any other scope)
    and a key with no user of another scope name only themselves, and naming anyone else answers nothing."""
    db = db_with_migrations
    async with repository_writes_app(db, monkeypatch) as (app, _keys, _values):
        tokens = await world(app, db)
        tokens["propose"] = await _key(db, "relay", "propose", None)
        tokens["propose-bound"] = await _key(db, "relay-bound", "propose", STRANGER)
        token = tokens.get(caller, MASTER)
        answered = await call(
            app,
            "POST",
            f"/api/v1/asks/jobs/{JOB}/answer",
            token,
            {"person": person, "input_id": f"inp-{JOB}-1", "answer": "this one"},
        )
        resumed = await call(
            app, "POST", f"/api/v1/asks/jobs/{PAUSED}/resume", token, {"person": person, "choice": "abandon"}
        )
        stopped = await call(app, "POST", f"/api/v1/asks/jobs/{JOB}/stop", token, {"person": person})
        audit = await db.fetchrow(
            "SELECT actor, details->>'via' AS via FROM audit_log WHERE action = 'job.question.answered'"
        )
        question = await _status(db, f"inp-{JOB}-1")
        pause = await db.fetchval("SELECT status FROM jobs WHERE job_id = $1", PAUSED)
        cancels = app.state.issue_executor.cancel_job.await_count
    outcomes = (answered.status_code, resumed.status_code, stopped.status_code)
    assert outcomes == (status, status, status), (
        f"{caller} naming {person}: answer {answered.text}, resume {resumed.text}, stop {stopped.text}"
    )
    if detail is not None:
        assert {answered.json()["detail"], resumed.json()["detail"], stopped.json()["detail"]} == {detail}, (
            f"{caller} naming {person} was refused for another reason: {answered.text}"
        )
        assert (question, pause, cancels, audit) == ("pending", "paused", 0, None), (
            f"{caller} naming {person} changed something: {question}, {pause}, {cancels} cancels, {audit}"
        )
    else:
        assert question == "answered" and audit is not None, f"{caller} naming {person}: {question} {audit}"
        relayed = caller in ("propose", "service-admin", "master")
        assert (audit["actor"], audit["via"]) == (person, "chat" if relayed else "api"), (
            f"{caller} naming {person} is audited as {dict(audit)}"
        )


async def test_a_signed_in_user_names_only_themselves_on_the_relay_s_routes(
    db_with_migrations: DatabasePool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A session answers through the relay's routes only as its own user: naming an admin, or anyone else, is
    refused on the job routes and on a pressed ask alike."""
    db = db_with_migrations
    async with repository_writes_app(db, monkeypatch) as (app, _keys, _values):
        await world(app, db)
        _sign_in_works(app)
        named_admin = await _as_session(
            app,
            db,
            f"sub|{STRANGER}",
            STRANGER,
            "POST",
            f"/api/v1/asks/jobs/{JOB}/answer",
            {"person": BOSS, "input_id": f"inp-{JOB}-1", "answer": "steered"},
        )
        own = await _as_session(
            app,
            db,
            f"sub|{STARTER}",
            STARTER,
            "POST",
            f"/api/v1/asks/jobs/{JOB}/answer",
            {"person": STARTER, "input_id": f"inp-{JOB}-2", "answer": "mine"},
        )
        approval, job = ids(COVERED)["approval_id"], ids(COVERED)["job_id"]
        await db.execute("INSERT INTO decision_codes (decision_id, code) VALUES ($1, 'NAMED1')", f"done:{job}")
        pressed = await _as_session(
            app,
            db,
            f"sub|{STRANGER}",
            STRANGER,
            "POST",
            "/api/v1/asks/answer",
            {"code": "NAMED1", "action": "merge", "person": BOSS},
        )
        steered = await _status(db, f"inp-{JOB}-1")
        merge = await db.fetchval("SELECT status FROM merge_approvals WHERE id = $1", approval)
        via = await db.fetchval("SELECT details->>'via' FROM audit_log WHERE action = 'job.question.answered'")
    assert named_admin.status_code == 403 and named_admin.json() == {"detail": NAMES_ONLY_ITSELF}, (
        f"a signed-in user answered as an admin through the relay's route: {named_admin.status_code} "
        f"{named_admin.text}; the question is {steered}"
    )
    assert steered == "pending", f"the refused answer was recorded: {steered}"
    assert own.status_code == 200 and via == "dashboard", f"the starter answering as themselves: {own.text} ({via})"
    assert pressed.status_code == 403 and pressed.json() == {"detail": NAMES_ONLY_ITSELF}, (
        f"a signed-in user decided a merge on a pressed ask by naming an admin: {pressed.status_code} {pressed.text}"
    )
    assert merge == "pending", f"the refused press moved the merge to {merge}"


async def test_a_caller_naming_themselves_keeps_their_own_standing(
    db_with_migrations: DatabasePool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A caller other than the relay may name any address of their own, their person's included, and is then judged
    as themselves: the admin's key, naming the admin's person by its own address, answers a job the admin neither
    started nor owns, audited as the key's user."""
    from embry0.storage.repositories.people import PeopleRepository

    db = db_with_migrations
    async with repository_writes_app(db, monkeypatch) as (app, _keys, _values):
        tokens = await world(app, db)
        boss = await UsersRepository(db).get_by_email(BOSS)
        assert boss is not None
        await PeopleRepository(db).create(
            {"name": "boss", "email": "boss.person@example.com", "user_id": boss.id}, actor="t"
        )
        answered = await call(
            app,
            "POST",
            f"/api/v1/asks/jobs/{JOB}/answer",
            tokens[BOSS],
            {"person": "boss.person@example.com", "input_id": f"inp-{JOB}-1", "answer": "mine to give"},
        )
        actor = await db.fetchval("SELECT actor FROM audit_log WHERE action = 'job.question.answered'")
    assert answered.status_code == 200, (
        f"the admin naming their own person was judged as that address alone, not as themselves: {answered.text}"
    )
    assert actor == BOSS, f"the answer is audited as the caller, the key's user: {actor}"


def _asks_request() -> Any:
    from types import SimpleNamespace

    from starlette.requests import Request

    app = SimpleNamespace(state=SimpleNamespace(users_repo=None))
    return Request({"type": "http", "app": app, "headers": [], "method": "POST", "path": "/"})


async def test_a_decision_handed_to_an_address_is_not_one_that_only_folds_to_it() -> None:
    """The asks rule lets the person a decision is handed to answer it: by their address compared as every other
    address is, so one that only case folding past ASCII makes theirs is not."""
    from embry0.api.v1.asks import _may_decide

    decision = {"id": "offered:p-1", "repo": "acme/web", "assigned_to": {"email": "kate@example.com"}}
    assert await _may_decide(_asks_request(), decision, "KATE@example.com"), "the holder, in another ASCII case"
    assert not await _may_decide(_asks_request(), decision, "\u212aate@example.com"), (
        "an address that only folds to the holder's answered the decision handed to them"
    )


async def test_a_key_with_no_user_names_no_one_on_a_pressed_ask(
    db_with_migrations: DatabasePool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An operate key with no user is not the relay's: naming an admin on a pressed ask decides nothing."""
    db = db_with_migrations
    async with repository_writes_app(db, monkeypatch) as (app, _keys, _values):
        tokens = await world(app, db)
        await set_merge_approvers(app, BOSS)
        approval, job = ids(COVERED)["approval_id"], ids(COVERED)["job_id"]
        await db.execute("INSERT INTO decision_codes (decision_id, code) VALUES ($1, 'NAMED2')", f"done:{job}")
        pressed = await call(
            app, "POST", "/api/v1/asks/answer", tokens["service"], {"code": "NAMED2", "action": "merge", "person": BOSS}
        )
        row = await db.fetchrow("SELECT status, decided_by FROM merge_approvals WHERE id = $1", approval)
    assert pressed.status_code == 403 and pressed.json() == {"detail": NAMES_ONLY_ITSELF}, (
        f"a key with no user decided a merge by naming an admin: {pressed.status_code} {pressed.text}"
    )
    assert (row["status"], row["decided_by"]) == ("pending", None), f"the refused press moved the merge: {dict(row)}"


# -- who a caller is ------------------------------------------------------------------------------------------------


async def test_a_session_with_no_email_is_judged_as_its_user(
    db_with_migrations: DatabasePool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A signed-in operator whose ID token carried no email is their users row, found by the session's subject: no
    one's starter, no owner and no admin, so they answer nothing of the starter's and decide no merge."""
    db = db_with_migrations
    async with repository_writes_app(db, monkeypatch) as (app, _keys, _values):
        await world(app, db)
        await UsersRepository(db).upsert_login(auth0_sub="sub|noemail", email="", name="No Email", tier="operator")
        await set_merge_approvers(app, BOSS)
        _sign_in_works(app)
        answered = await _as_session(
            app, db, "sub|noemail", "", "POST", f"/api/v1/jobs/{JOB}/inputs/inp-{JOB}-0/answer", {"answer": "x"}
        )
        decided = await _as_session(
            app, db, "sub|noemail", "", "POST", f"/api/v1/merge-approvals/{APPROVAL}/decide", {"decision": "reject"}
        )
        question = await _status(db, f"inp-{JOB}-0")
        merge = await db.fetchval("SELECT status FROM merge_approvals WHERE id = $1", APPROVAL)
    assert answered.status_code == 403 and answered.json() == {"detail": NOT_THEIR_JOB}, (
        f"a session with no email answered the starter's job: {answered.status_code} {answered.text}"
    )
    assert decided.status_code == 403 and decided.json() == {"detail": NOT_AN_APPROVER}, (
        f"a session with no email decided a merge only {BOSS} may: {decided.status_code} {decided.text}"
    )
    assert (question, merge) == ("pending", "pending"), f"a refused session changed something: {question}, {merge}"


async def test_a_session_is_the_user_its_subject_names_whatever_address_it_carries(
    db_with_migrations: DatabasePool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The users row is found by the session's subject, not its email: a cookie carrying the starter's address for
    the stranger's subject (an address that moved since it was minted) is the stranger's."""
    db = db_with_migrations
    async with repository_writes_app(db, monkeypatch) as (app, _keys, _values):
        await world(app, db)
        _sign_in_works(app)
        stale = await _as_session(
            app,
            db,
            f"sub|{STRANGER}",
            STARTER,
            "POST",
            f"/api/v1/jobs/{JOB}/inputs/inp-{JOB}-0/answer",
            {"answer": "x"},
        )
        theirs = await _as_session(
            app, db, f"sub|{STARTER}", STARTER, "POST", f"/api/v1/jobs/{JOB}/inputs/inp-{JOB}-1/answer", {"answer": "y"}
        )
    assert stale.status_code == 403 and stale.json() == {"detail": NOT_THEIR_JOB}, (
        f"a session was judged by the address it carries, not its subject: {stale.status_code} {stale.text}"
    )
    assert theirs.status_code == 200, f"the starter's own session: {theirs.status_code} {theirs.text}"


async def test_an_admin_scope_key_bound_to_an_operator_is_an_admin(
    db_with_migrations: DatabasePool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An admin-scope key is an admin whatever its user's tier: bound to the stranger, an operator, it answers the
    starter's job and decides a merge whose approvers leave the stranger out."""
    db = db_with_migrations
    async with repository_writes_app(db, monkeypatch) as (app, _keys, _values):
        await world(app, db)
        await set_merge_approvers(app, BOSS)
        token = await _key(db, "stranger-admin", "admin", STRANGER)
        answered = await call(app, "POST", f"/api/v1/jobs/{JOB}/inputs/inp-{JOB}-0/answer", token, {"answer": "x"})
        decided = await call(app, "POST", f"/api/v1/merge-approvals/{APPROVAL}/decide", token, {"decision": "reject"})
        actor = await db.fetchval("SELECT actor FROM audit_log WHERE action = 'job.question.answered'")
    assert answered.status_code == 200, f"an admin-scope key bound to an operator answered as no admin: {answered.text}"
    assert decided.status_code == 200, f"an admin-scope key bound to an operator decided as no admin: {decided.text}"
    assert actor == STRANGER, f"the answer is audited as the key's user: {actor}"


def _bare_request(*, dev_mode: bool) -> Any:
    from types import SimpleNamespace

    from starlette.requests import Request

    app = SimpleNamespace(state=SimpleNamespace(config=SimpleNamespace(auth_dev_mode=dev_mode), users_repo=None))
    return Request({"type": "http", "app": app, "headers": [], "method": "POST", "path": "/"})


async def test_a_request_with_no_identity_is_an_admin_only_while_authentication_is_off() -> None:
    """No session and no key reaches a route only under AUTH_DEV_MODE, where it is an admin and the relay; a request
    that reached one any other way (a route that lost its authentication) is refused, not taken as an admin."""
    from fastapi import HTTPException

    from embry0.api.answers import request_answerer

    with pytest.raises(HTTPException) as refused:
        await request_answerer(_bare_request(dev_mode=False))
        pytest.fail("a request with no identity was judged as someone")
    assert refused.value.status_code == 401, refused.value.detail
    try:
        from embry0.api.answers import relay_credential
    except ImportError:
        pytest.fail("nothing says who the relay is")
    with pytest.raises(HTTPException):
        relay_credential(_bare_request(dev_mode=False))
        pytest.fail("a request with no identity was the relay")
    dev = await request_answerer(_bare_request(dev_mode=True))
    assert dev.admin, f"with authentication off, a request with no identity is an admin: {dev}"
    assert relay_credential(_bare_request(dev_mode=True)), "with authentication off, it is the relay too"


# -- handing a merge on ---------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("sender", "to", "status", "detail"),
    [
        ("service", STRANGER, 403, NOBODY),
        (STRANGER, OWNER, 403, NOT_AN_APPROVER),
        (OWNER, STRANGER, 403, NOT_AN_APPROVER),
        (BOSS, STRANGER, 201, None),
    ],
)
async def test_a_finished_job_s_decision_is_handed_on_only_by_whoever_may_decide_its_merge(
    db_with_migrations: DatabasePool,
    monkeypatch: pytest.MonkeyPatch,
    sender: str,
    to: str,
    status: int,
    detail: str | None,
) -> None:
    """Send to on a finished job's decision makes its recipient a decider of its merge, so it is judged by the merge
    rule: with the repository's approvers naming only the admin, a key with no user, a stranger and an owner hand it
    to no one, and the admin hands it on."""
    db = db_with_migrations
    async with repository_writes_app(db, monkeypatch) as (app, _keys, _values):
        tokens = await world(app, db)
        await set_merge_approvers(app, BOSS)
        approval, job = ids(COVERED)["approval_id"], ids(COVERED)["job_id"]
        sent = await call(app, "POST", f"/api/v1/decisions/done:{job}/send-to", tokens[sender], {"to": to})
        holder = await db.fetchval(
            "SELECT to_email FROM handoffs WHERE decision_id = $1 AND state = 'open'", f"done:{job}"
        )
        merge = await db.fetchval("SELECT status FROM merge_approvals WHERE id = $1", approval)
    assert sent.status_code == status, f"{sender} sending the merge to {to}: {sent.status_code} {sent.text}"
    if detail is not None:
        assert sent.json() == {"detail": detail}, f"{sender} was refused for another reason: {sent.text}"
        assert holder != to, f"{sender}'s refused hand-off was opened to {holder}"
    else:
        assert holder == to, f"the admin's hand-off is held by {holder}"
    assert merge == "pending", f"handing it on moved the merge to {merge}"


async def test_a_chat_s_send_to_of_a_finished_job_is_judged_by_the_merge_rule_too(
    db_with_migrations: DatabasePool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A chat's Send to passes the asks rule for an owner of the repository, and is still refused when the merge's
    approvers leave that owner out."""
    db = db_with_migrations
    async with repository_writes_app(db, monkeypatch) as (app, _keys, _values):
        await world(app, db)
        await set_merge_approvers(app, BOSS)
        job = ids(COVERED)["job_id"]
        await db.execute("INSERT INTO decision_codes (decision_id, code) VALUES ($1, 'SENDTO')", f"done:{job}")
        # The fixture hands this decision to someone; with that closed, the asks rule leaves it to its owners.
        await db.execute("UPDATE handoffs SET state = 'returned' WHERE decision_id = $1", f"done:{job}")
        pressed = await call(
            app,
            "POST",
            "/api/v1/asks/answer",
            MASTER,
            {"code": "SENDTO", "action": "send_to", "person": OWNER, "to": STRANGER},
        )
        holder = await db.fetchval(
            "SELECT to_email FROM handoffs WHERE decision_id = $1 AND state = 'open'", f"done:{job}"
        )
    assert pressed.status_code == 403 and pressed.json() == {"detail": NOT_AN_APPROVER}, (
        f"an owner the approvers leave out handed the merge on from a chat: {pressed.status_code} {pressed.text}"
    )
    assert holder is None, f"the refused hand-off was opened to {holder}"


# -- hand-off addresses ---------------------------------------------------------------------------------------------

#: "Kate@example.com" with U+212A KELVIN SIGN for its K, which lower() folds to "k".
KELVIN_KATE = "Kate@example.com"


async def test_a_hand_off_s_address_names_only_its_own_person(
    db_with_migrations: DatabasePool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Whom a decision can be sent to is keyed by address as every other address is: an address that only folds to
    a person's names no one, and a user whose own address is not ASCII is none of the people listed."""
    from embry0.storage.repositories.people import PeopleRepository

    db = db_with_migrations
    async with repository_writes_app(db, monkeypatch) as (app, _keys, _values):
        tokens = await world(app, db)
        await PeopleRepository(db).create({"name": "Kate", "email": "kate@example.com"}, actor="t")
        await UsersRepository(db).upsert_login(
            # verified: an address that only folds to Kate's is still not hers
            auth0_sub="sub|folded",
            email=KELVIN_KATE,
            name="Folded",
            tier="operator",
            email_verified=True,
        )
        job = ids(COVERED)["job_id"]
        folded = await call(app, "POST", f"/api/v1/decisions/done:{job}/send-to", tokens[BOSS], {"to": KELVIN_KATE})
        listed = await call(app, "GET", "/api/v1/handoffs/people", tokens[BOSS])
        sent = await call(
            app, "POST", f"/api/v1/decisions/done:{job}/send-to", tokens[BOSS], {"to": "KATE@example.com"}
        )
    assert folded.status_code == 422, (
        f"a hand-off to {KELVIN_KATE!r} reached someone: {folded.status_code} {folded.text}"
    )
    kates = [p for p in listed.json()["people"] if p["email"].lower() == "kate@example.com"]
    assert [(p["name"], p["email"]) for p in kates] == [("Kate", "kate@example.com")], (
        f"the people a decision can be sent to confuse Kate with {KELVIN_KATE!r}: {kates}"
    )
    assert sent.status_code == 201 and sent.json()["to_email"] == "kate@example.com", sent.text


async def test_a_person_whose_address_only_folds_to_a_user_s_is_not_that_user(
    db_with_migrations: DatabasePool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A person whose stored address is not ASCII is none of the people a decision can be sent to, and takes over
    no user's entry there: Kate, who signs in with no person, is listed as herself."""
    from embry0.storage.repositories.people import PeopleRepository

    db = db_with_migrations
    async with repository_writes_app(db, monkeypatch) as (app, _keys, _values):
        tokens = await world(app, db)
        await UsersRepository(db).upsert_login(
            auth0_sub="sub|kate", email="kate@example.com", name="Kate", tier="operator", email_verified=True
        )
        await PeopleRepository(db).create({"name": "Folded", "email": KELVIN_KATE}, actor="t")
        listed = await call(app, "GET", "/api/v1/handoffs/people", tokens[BOSS])
    kates = [(p["name"], p["email"]) for p in listed.json()["people"] if p["email"].lower() == "kate@example.com"]
    assert kates == [("Kate", "kate@example.com")], f"a person with {KELVIN_KATE!r} took Kate's entry: {kates}"


def test_a_hand_off_held_by_an_address_that_only_folds_is_shown_as_no_one_s() -> None:
    """A decision's ``assigned_to`` keeps an address that is not ASCII as written, matching no one's: the asks rule
    reads it to decide who may answer."""
    from embry0.services.handoffs import assignee

    people = {"kate@example.com": {"name": "Kate"}}
    held = assignee({"id": "ho-1", "to_email": KELVIN_KATE}, people)
    assert (held["email"], held["name"]) == (KELVIN_KATE, KELVIN_KATE), f"a folded hand-off reads as Kate's: {held}"
    theirs = assignee({"id": "ho-2", "to_email": "Kate@Example.com"}, people)
    assert (theirs["email"], theirs["name"]) == ("kate@example.com", "Kate"), theirs


# -- a verified address names a person ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("verified", "status"), [pytest.param(False, 403, id="not-verified"), pytest.param(True, 200, id="verified")]
)
async def test_a_sign_in_names_the_person_with_its_address_only_when_the_address_is_verified(
    db_with_migrations: DatabasePool, monkeypatch: pytest.MonkeyPatch, verified: bool, status: int
) -> None:
    """Ann is a person with no sign-in. A sign-in claiming her address becomes a user with that address (no other
    user holds it); it is Ann, and answers what is hers, only when the identity provider verified the address. Not
    verified, it is its own user with no person: neither Ann's forge-started job nor one her address started is
    its to answer."""
    from embry0.api.deps import bust_api_key_cache
    from embry0.storage.repositories.people import PeopleRepository
    from tests.fixtures.answer_world import waiting_job

    db = db_with_migrations
    async with repository_writes_app(db, monkeypatch) as (app, _keys, _values):
        await world(app, db)
        await PeopleRepository(db).create(
            {"name": "Ann", "email": "ann@example.com"}, identities=(("github", "ann-dev"),), actor="t"
        )
        claimer = await UsersRepository(db).upsert_login(
            auth0_sub="sub|claimer", email="ann@example.com", name="Claimer", tier="operator", email_verified=verified
        )
        # Ann's address is a person's: a sign-in that does not verify it is recorded with no address at all.
        recorded = "ann@example.com" if verified else ""
        assert claimer.email == recorded, f"the claimer's row records {claimer.email!r}"
        _row, token = await ApiKeysRepository(db).create(
            name="claimer", scope="operate", user_id=claimer.id, created_by="t"
        )
        bust_api_key_cache()
        by_login = await waiting_job(db, "job-ann-login", "github:ann-dev")
        by_address = await waiting_job(db, "job-ann-address", "ann@example.com")
        login_answer = await call(app, "POST", by_login, token, {"answer": "x"})
        address_answer = await call(app, "POST", by_address, token, {"answer": "y"})
        _sign_in_works(app)
        signed_in = await _as_session(
            app,
            db,
            "sub|claimer",
            "ann@example.com",
            "POST",
            by_login.replace("-0/answer", "-1/answer"),
            {"answer": "z"},
        )
        relayed = await call(
            app,
            "POST",
            "/api/v1/asks/jobs/job-ann-address/answer",
            MASTER,
            {"person": "ann@example.com", "input_id": "inp-job-ann-address-1", "answer": "Ann, through the relay"},
        )
    outcomes = (login_answer.status_code, address_answer.status_code, signed_in.status_code)
    assert outcomes == (status, status, status), (
        f"a sign-in claiming Ann's address, verified {verified}, by key and by session: {outcomes} "
        f"{login_answer.text} / {address_answer.text} / {signed_in.text}"
    )
    if status == 403:
        assert login_answer.json() == address_answer.json() == {"detail": NOT_THEIR_JOB}, login_answer.text
    # The relay vouches for the address it names: Ann, who has no sign-in, answers her own job through it.
    assert relayed.status_code == 200, f"Ann answering through the relay: {relayed.status_code} {relayed.text}"


async def test_an_unverified_sign_in_is_not_the_person_with_its_address_on_the_decisions_page(
    db_with_migrations: DatabasePool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The decisions page's own-person lookup (whose decisions are the viewer's) follows the same rule."""
    from types import SimpleNamespace

    from starlette.requests import Request

    from embry0.api.v1 import decisions as decisions_api
    from embry0.storage.repositories.people import PeopleRepository

    db = db_with_migrations
    async with repository_writes_app(db, monkeypatch) as (app, _keys, _values):
        await world(app, db)
        ann = await PeopleRepository(db).create({"name": "Ann", "email": "ann@example.com"}, actor="t")
        seen = {}
        for verified in (False, True):
            sub = f"sub|claimer-{verified}"
            await db.execute("DELETE FROM users WHERE email = 'ann@example.com'")
            await UsersRepository(db).upsert_login(
                auth0_sub=sub, email="ann@example.com", name="Claimer", tier="operator", email_verified=verified
            )
            request = Request({"type": "http", "app": app, "headers": [], "method": "GET", "path": "/"})
            request.state.session = SimpleNamespace(email="ann@example.com", sub=sub, tier="operator")
            _directory, people = await decisions_api._me(request, [{"repo": COVERED}])  # noqa: SLF001
            seen[verified] = [p.id for p in people]
    assert seen == {False: [], True: [ann.id]}, f"whom the decisions page takes the viewer for: {seen}"
