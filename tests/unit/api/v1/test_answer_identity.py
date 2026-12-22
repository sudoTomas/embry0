"""Whose an address is, to the answer rule (question cards step 3b), on a database.

An address names a user, or a person, or counts as a caller's own, only when the identity provider verified it. A
user whose address is not verified acts as ``user:<id>``: their own jobs stay theirs, and nothing addressed to the
address reaches them. A verified sign-in takes its address from a row holding it unverified. Only the relay's own
credential names another person. A job whose issue is closed takes no answer while it may go on.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient, Response

from embry0.storage.database import DatabasePool
from embry0.storage.repositories.api_keys import ApiKeysRepository
from embry0.storage.repositories.people import PeopleRepository
from embry0.storage.repositories.users import UsersRepository
from tests.fixtures.answer_world import (
    BOSS,
    JOB,
    NOT_THEIR_JOB,
    OWNER,
    PAUSED,
    STARTER,
    STRANGER,
    WATCHED,
    set_merge_approvers,
    waiting_job,
    world,
)
from tests.fixtures.repository_writes import COVERED, MASTER, call, ids, repository_writes_app

pytestmark = pytest.mark.requires_postgres

SECRET = "s" * 40
#: An address a tracker started a job with, that no person or user has.
TRACKER_ACTOR = "tracker-actor@example.com"
#: A person with no sign-in.
PAT = "pat@example.com"
#: A person who has not signed in yet.
VIC = "vic@example.com"
#: What a caller other than the relay's own credential reads when it names someone else (embry0.api.answers).
NAMES_ONLY_ITSELF = (
    "only the relay's own credential may name another person: a signed-in user, or a key bound to a user, answers"
    " as itself"
)
#: What the merge route's relay form answers anyone but the relay's own credential (embry0.api.v1.merge_approvals).
RELAY_FORM_REFUSED = 'the relay\'s form is for the merge key; decide from the dashboard with {"decision"} instead'


async def _key(db: DatabasePool, user_id: str | None, *, scope: str = "operate", name: str = "k") -> str:
    from embry0.api.deps import bust_api_key_cache

    _row, token = await ApiKeysRepository(db).create(name=name, scope=scope, user_id=user_id, created_by="t")
    bust_api_key_cache()
    return token


async def _unverified(db: DatabasePool, address: str, *, sub: str = "sub|claimer", tier: str = "operator") -> Any:
    """A sign-in whose identity provider holds ``address`` but does not vouch for it."""
    return await UsersRepository(db).upsert_login(
        auth0_sub=sub, email=address, name="Claimer", tier=tier, email_verified=False
    )


def _sign_in_works(app: Any) -> None:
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


async def _as(app: Any, db: DatabasePool, sub: str, method: str, url: str, body: Any = None) -> Response:
    """``method url`` from a session cookie for ``sub`` carrying its row's address, verified or not, as a cookie
    minted before the upgrade does: embry0 reads who the session is (its user, and its address only while verified)
    from the row, not from the cookie."""
    from embry0.api.deps import bust_user_gate_cache
    from embry0.api.session import SESSION_COOKIE, SessionData, encode_session

    row = await db.fetchrow("SELECT session_epoch, email, tier FROM users WHERE auth0_sub = $1", sub)
    assert row is not None, f"no users row for {sub}"
    roles = ["embry0-admin"] if row["tier"] == "admin" else ["embry0-operator"]
    cookie = encode_session(
        SECRET,
        SessionData(
            sub=sub,
            email=row["email"],
            name=row["email"] or "x",
            roles=roles,
            tier=row["tier"],
            epoch=row["session_epoch"],
        ),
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


# -- an unverified address names no user and is no one's own ------------------------------------------------------


async def test_an_unverified_address_does_not_start_a_job_an_address_nobody_had_started(
    db_with_migrations: DatabasePool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A tracker started a job with an address no person or user had. A user who later holds that address, not
    verified, is not its starter, nor is the person an admin linked to that user: by key or by session, they neither
    answer nor stop it."""
    db = db_with_migrations
    async with repository_writes_app(db, monkeypatch) as (app, _keys, _values):
        await world(app, db)
        url = await waiting_job(db, "job-tracker", TRACKER_ACTOR)
        claimer = await _unverified(db, TRACKER_ACTOR)
        await PeopleRepository(db).create({"name": "claimer", "user_id": claimer.id}, actor="t")
        key = await _key(db, claimer.id, name="claimer")
        answered = await call(app, "POST", url, key, {"answer": "steered"})
        _sign_in_works(app)
        by_session = await _as(
            app, db, "sub|claimer", "POST", "/api/v1/jobs/job-tracker/inputs/inp-job-tracker-1/answer", {"answer": "y"}
        )
        stopped = await call(app, "POST", "/api/v1/jobs/job-tracker/cancel", key)
    outcomes = (answered.status_code, by_session.status_code, stopped.status_code)
    assert outcomes == (403, 403, 403), (
        f"a user holding {TRACKER_ACTOR!r} unverified was the starter of a job that address started: "
        f"answer by key, by session, cancel: {outcomes}"
    )
    assert answered.json() == {"detail": NOT_THEIR_JOB}, answered.text


async def test_a_user_whose_address_is_not_verified_acts_as_their_user_and_keeps_their_own_jobs(
    db_with_migrations: DatabasePool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """What such a user does is recorded as ``user:<id>``, the job they start included, and a job so started is
    theirs to answer and stop, and nobody else's."""
    db = db_with_migrations
    async with repository_writes_app(db, monkeypatch) as (app, _keys, _values):
        tokens = await world(app, db)
        claimer = await _unverified(db, TRACKER_ACTOR)
        key = await _key(db, claimer.id, name="claimer")
        url = await waiting_job(db, "job-own", f"user:{claimer.id}")
        stranger = await call(app, "POST", url, tokens[STRANGER], {"answer": "x"})
        own = await call(app, "POST", url, key, {"answer": "mine"})
        by = await db.fetchval("SELECT answered_by FROM issue_inputs WHERE id = 'inp-job-own-0'")
        actor = await db.fetchval("SELECT actor FROM audit_log WHERE action = 'job.question.answered'")
    assert stranger.status_code == 403, f"a stranger answered a job a user started: {stranger.text}"
    assert own.status_code == 200, f"the user answering the job they started: {own.status_code} {own.text}"
    assert (by, actor) == (f"user:{claimer.id}", f"user:{claimer.id}"), (
        f"the answer is recorded as {by!r} and audited as {actor!r}, not as the user"
    )


async def test_an_unverified_address_a_person_takes_later_names_that_person_for_no_one(
    db_with_migrations: DatabasePool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A user who signed in with an address nobody held, not verified, keeps it; a person an admin adds with that
    address later is still not theirs: by key or by session, they do not answer the job that person started."""
    db = db_with_migrations
    later = "later@example.com"
    async with repository_writes_app(db, monkeypatch) as (app, _keys, _values):
        await world(app, db)
        claimer = await _unverified(db, later)
        await PeopleRepository(db).create(
            {"name": "later", "email": later}, identities=[("github", "later")], actor="t"
        )
        url = await waiting_job(db, "job-later", "github:later")
        by_key = await call(app, "POST", url, await _key(db, claimer.id, name="claimer"), {"answer": "x"})
        _sign_in_works(app)
        by_session = await _as(app, db, "sub|claimer", "POST", url, {"answer": "y"})
    assert claimer.email == later and not claimer.email_verified, f"the set-up: {claimer}"
    assert (by_key.status_code, by_session.status_code) == (403, 403), (
        f"a user holding {later!r} unverified answered the job of the person given it later: "
        f"{by_key.status_code} {by_key.text} / {by_session.status_code} {by_session.text}"
    )


async def test_an_unverified_address_reads_none_of_the_audit_rows_of_the_person_with_it(
    db_with_migrations: DatabasePool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The audit log shows a caller what they did by their own actor; an unverified address is not one, so a user
    holding a person's address unverified sees none of that person's rows."""
    db = db_with_migrations
    async with repository_writes_app(db, monkeypatch) as (app, _keys, _values):
        await world(app, db)
        await PeopleRepository(db).create({"name": "pat", "email": PAT}, actor="t")
        await waiting_job(db, "job-pat", PAT)
        relayed = await call(
            app,
            "POST",
            "/api/v1/asks/jobs/job-pat/answer",
            MASTER,
            {"person": PAT, "input_id": "inp-job-pat-0", "answer": "the private answer"},
        )
        assert relayed.status_code == 200, f"Pat answers through the relay: {relayed.text}"
        # Pat's address is a person's, so an unverified sign-in claiming it is recorded with no address at all.
        claimer = await _unverified(db, PAT)
        await db.execute("UPDATE users SET email = $1 WHERE id = $2", PAT, claimer.id)  # as a row from before
        key = await _key(db, claimer.id, name="claimer")
        read = await call(app, "GET", "/api/v1/audit?limit=200", key)
    pats = [(e["action"], e["details"]) for e in read.json().get("entries", []) if e.get("actor") == PAT]
    assert read.status_code == 200 and pats == [], f"a user holding Pat's address unverified read Pat's rows: {pats}"


async def test_an_unverified_sign_in_claiming_a_person_s_address_is_recorded_with_none(
    db_with_migrations: DatabasePool,
) -> None:
    """An address a person holds is that person's: a sign-in that does not verify it is not given it, unless the
    person is that user's."""
    db = db_with_migrations
    users, people = UsersRepository(db), PeopleRepository(db)
    await people.create({"name": "pat", "email": PAT}, actor="t")
    claimer = await _unverified(db, PAT)
    assert (claimer.email, claimer.email_verified) == ("", False), f"the sign-in claiming Pat's address: {claimer}"
    own = await users.upsert_login(auth0_sub="sub|ann", email="ann@example.com", name="Ann", tier="operator")
    await people.create({"name": "ann", "email": "ann@example.com", "user_id": own.id}, actor="t")
    again = await users.upsert_login(auth0_sub="sub|ann", email="ann@example.com", name="Ann", tier="operator")
    assert again.email == "ann@example.com", f"a user's own person's address was taken from them: {again}"


# -- a verified sign-in takes its address from an unverified row ----------------------------------------------------


async def test_a_key_minted_on_an_unverified_row_does_not_become_the_person_who_signs_in_with_its_address(
    db_with_migrations: DatabasePool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Someone signs in with Vic's address, not verified, before Vic ever does, and mints a key. Vic's verified
    sign-in is a row of its own and takes the address from theirs; their key never acts as Vic."""
    db = db_with_migrations
    async with repository_writes_app(db, monkeypatch) as (app, _keys, _values):
        await world(app, db)
        await set_merge_approvers(app, VIC)
        url = await waiting_job(db, "job-vic", VIC)
        approval = ids(COVERED)["approval_id"]
        early = await UsersRepository(db).upsert_login(
            auth0_sub="sub|early", email=VIC, name="Early", tier="operator", email_verified=False
        )
        planted = await _key(db, early.id, name="early")
        vic = await UsersRepository(db).upsert_login(
            auth0_sub="sub|vic", email=VIC, name="Vic", tier="operator", email_verified=True
        )
        from embry0.api.deps import bust_api_key_cache

        bust_api_key_cache()
        after_answer = await call(app, "POST", url, planted, {"answer": "steered"})
        after_merge = await call(
            app, "POST", f"/api/v1/merge-approvals/{approval}/decide", planted, {"decision": "reject"}
        )
        stripped = await UsersRepository(db).get(early.id)
        vics_own = await call(
            app, "POST", url.replace("-0/answer", "-1/answer"), await _key(db, vic.id, name="vic"), {"answer": "v"}
        )
    assert vic.id != early.id, "Vic's verified sign-in took over the unverified row"
    assert stripped is not None and (stripped.email, stripped.email_verified) == ("", False), (
        f"the unverified row kept Vic's address: {stripped}"
    )
    assert (after_answer.status_code, after_merge.status_code) == (403, 403), (
        f"the key minted on the unverified row acted as Vic: {after_answer.text} / {after_merge.text}"
    )
    assert vics_own.status_code == 200, f"Vic answering the job her address started: {vics_own.text}"


async def test_a_verified_sign_in_re_binds_only_a_row_whose_address_was_verified(
    db_with_migrations: DatabasePool,
) -> None:
    users = UsersRepository(db_with_migrations)
    kate = await users.upsert_login(
        auth0_sub="sub|kate", email="kate@example.com", name="Kate", tier="admin", email_verified=True
    )
    moved = await users.upsert_login(
        auth0_sub="sub|kate-new", email="kate@example.com", name="Kate", tier="admin", email_verified=True
    )
    assert moved.id == kate.id, "a verified identity migration re-binds a verified row"
    squat = await users.upsert_login(
        auth0_sub="sub|squat", email="lee@example.com", name="Squat", tier="admin", email_verified=False
    )
    lee = await users.upsert_login(
        auth0_sub="sub|lee", email="lee@example.com", name="Lee", tier="operator", email_verified=True
    )
    assert lee.id != squat.id and lee.email == "lee@example.com", f"Lee's sign-in took the unverified row: {lee}"


# -- a job whose issue is closed --------------------------------------------------------------------------------------


async def test_a_job_whose_issue_was_closed_takes_no_answer_and_is_not_ended_by_one(
    db_with_migrations: DatabasePool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A stranger's forge close is kept: the job waits, and its people are told (``job.close_kept``). Its starter's
    answer (on the job's route and the issue's) and skip are then refused with the way out, and do not end the job."""
    from unittest.mock import MagicMock

    from embry0.services.answer_rule import close_gate
    from embry0.trackers.dispatch import end_waits

    db = db_with_migrations
    async with repository_writes_app(db, monkeypatch) as (app, _keys, _values):
        tokens = await world(app, db)
        app.state.webhook_notifier = MagicMock()
        await waiting_job(db, "job-kept", STARTER)
        issue = ids(COVERED)["issue_id"]
        executor = app.state.issue_executor
        await app.state.issues_repo.update(issue, status="closed")
        ended = await end_waits(executor, issue, close_gate(app.state, "github", "stranger-dev"))
        answered = await call(
            app, "POST", "/api/v1/jobs/job-kept/inputs/inp-job-kept-0/answer", tokens[STARTER], {"answer": "go"}
        )
        skipped = await call(app, "POST", "/api/v1/jobs/job-kept/inputs/inp-job-kept-1/skip", tokens[STARTER])
        on_the_issue = await call(
            app, "POST", f"/api/v1/issues/{issue}/inputs/inp-job-kept-0/answer", tokens[STARTER], {"answer": "go"}
        )
        status = await db.fetchval("SELECT status FROM jobs WHERE job_id = 'job-kept'")
        stopped = [c.args[0] for c in executor.cancel_job.await_args_list]
        told = [c.args for c in app.state.webhook_notifier.emit_soon.call_args_list if c.args[0] == "job.close_kept"]
    assert ended == [] and status == "awaiting_input", f"the stranger's close was kept: {ended} {status}"
    for refused in (answered, skipped, on_the_issue):
        assert refused.status_code == 409 and "cannot go on" in refused.json()["detail"], refused.text
        assert "run-again" in refused.json()["detail"], f"the refusal names no way out: {refused.text}"
    assert "job-kept" not in stopped, f"an answer to the kept job ended it: {stopped}"
    assert [t[1]["job_id"] for t in told] and all(t[1]["closed_by"] == "github:stranger-dev" for t in told), told


async def test_closing_an_issue_judges_every_job_of_it_still_going(
    db_with_migrations: DatabasePool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A running job of an issue is stopped by its close too (its answers are refused once the issue is closed), so
    a stranger closes nothing while one runs."""
    db = db_with_migrations
    async with repository_writes_app(db, monkeypatch) as (app, _keys, _values):
        tokens = await world(app, db)
        await db.execute("UPDATE jobs SET status = 'completed' WHERE job_id = ANY($1)", [JOB, PAUSED, WATCHED])
        await waiting_job(db, "job-run", STARTER)
        await db.execute("UPDATE jobs SET status = 'running' WHERE job_id = 'job-run'")
        issue = ids(COVERED)["issue_id"]
        closed = await call(app, "PUT", f"/api/v1/issues/{issue}", tokens[STRANGER], {"status": "closed"})
        status = await db.fetchval("SELECT status FROM issues WHERE id = $1", issue)
    assert closed.status_code == 403 and closed.json() == {"detail": NOT_THEIR_JOB}, (
        f"a stranger closed the issue of a running job: {closed.status_code} {closed.text}"
    )
    assert status != "closed", f"the refused close was written: {status}"


# -- only the relay's own credential names another person -----------------------------------------------------------


async def test_a_key_bound_to_a_user_decides_no_merge_as_someone_it_names(
    db_with_migrations: DatabasePool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The merge route's relay form is the relay's own credential's: a merge-scope or admin-scope key bound to a
    user, and an admin's session, decide only as themselves; a merge key with no user names whom it verified."""
    db = db_with_migrations
    async with repository_writes_app(db, monkeypatch) as (app, _keys, _values):
        await world(app, db)
        await set_merge_approvers(app, BOSS)
        approval = ids(COVERED)["approval_id"]
        app.state.config.merge_approval_chat_id = "chat-1"
        stranger = await UsersRepository(db).get_by_email(STRANGER)
        boss = await UsersRepository(db).get_by_email(BOSS)
        body = {"decision": "reject", "decided_by": BOSS, "chat_id": "chat-1"}
        path = f"/api/v1/merge-approvals/{approval}/decide"
        bound_merge = await call(app, "POST", path, await _key(db, stranger.id, scope="merge", name="m"), body)
        bound_admin = await call(app, "POST", path, await _key(db, boss.id, scope="admin", name="a"), body)
        _sign_in_works(app)
        admin_session = await _as(app, db, f"sub|{BOSS}", "POST", path, {**body, "decided_by": OWNER})
        status = await db.fetchval("SELECT status FROM merge_approvals WHERE id = $1", approval)
        relay = await call(app, "POST", path, await _key(db, None, scope="merge", name="relay"), body)
    for refused in (bound_merge, bound_admin, admin_session):
        assert refused.status_code == 403 and refused.json() == {"detail": RELAY_FORM_REFUSED}, (
            f"a caller other than the relay's credential named who decided: {refused.status_code} {refused.text}"
        )
    assert status == "pending", f"a refused relay form moved the merge to {status}"
    assert relay.status_code == 200, f"the relay's merge key, naming the approver: {relay.text}"


async def test_an_admin_s_own_key_names_no_one_else_on_the_asks_routes(
    db_with_migrations: DatabasePool, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = db_with_migrations
    async with repository_writes_app(db, monkeypatch) as (app, _keys, _values):
        await world(app, db)
        boss = await UsersRepository(db).get_by_email(BOSS)
        relayed = await call(
            app,
            "POST",
            f"/api/v1/asks/jobs/{JOB}/answer",
            await _key(db, boss.id, scope="admin", name="boss-admin"),
            {"person": STARTER, "input_id": f"inp-{JOB}-0", "answer": "not the starter's words"},
        )
        by = await db.fetchval("SELECT answered_by FROM issue_inputs WHERE id = $1", f"inp-{JOB}-0")
    assert relayed.status_code == 403 and relayed.json() == {"detail": NAMES_ONLY_ITSELF}, (
        f"an admin's own key answered as the starter: {relayed.status_code} {relayed.text} (recorded {by!r})"
    )


# -- hand-offs, the relay's person and an email-less session ---------------------------------------------------------


@pytest.mark.parametrize(
    ("claimed", "verified", "person"),
    [
        pytest.param(PAT, False, PAT, id="the-same-address-unverified"),
        pytest.param("Kate@example.com", True, "kate@example.com", id="an-address-that-only-folds"),
    ],
)
async def test_a_hand_off_is_returned_only_by_whose_address_it_is(
    db_with_migrations: DatabasePool, monkeypatch: pytest.MonkeyPatch, claimed: str, verified: bool, person: str
) -> None:
    db = db_with_migrations
    async with repository_writes_app(db, monkeypatch) as (app, _keys, _values):
        await world(app, db)
        await PeopleRepository(db).create({"name": person.split("@")[0], "email": person}, actor="t")
        handoff = await app.state.handoffs_repo.send(
            decision_id=f"done:{ids(COVERED)['job_id']}",
            repo=COVERED,
            title="t",
            from_actor=BOSS,
            to_email=person,
            note="",
            now=datetime.now(UTC),
        )
        claimer = await UsersRepository(db).upsert_login(
            auth0_sub="sub|claimer", email=claimed, name="Claimer", tier="operator", email_verified=verified
        )
        await db.execute("UPDATE users SET email = $1 WHERE id = $2", claimed, claimer.id)  # as a row from before
        returned = await call(
            app, "POST", f"/api/v1/handoffs/{handoff['id']}/return", await _key(db, claimer.id, name="claimer")
        )
        state = await db.fetchval("SELECT state FROM handoffs WHERE id = $1", handoff["id"])
    assert returned.status_code == 403 and state == "open", (
        f"a user holding {claimed!r} returned the hand-off sent to {person!r}: {returned.status_code}, now {state}"
    )


async def test_a_hand_off_to_an_address_that_only_folds_to_the_caller_s_is_not_theirs_to_return(
    db_with_migrations: DatabasePool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A hand-off's address is compared as every address is, on its side too: one that only folds to Kate's past
    ASCII (its K the Kelvin sign) is not listed for her nor hers to return, whatever the hand-off was written with."""
    db = db_with_migrations
    async with repository_writes_app(db, monkeypatch) as (app, _keys, _values):
        await world(app, db)
        handoff = await app.state.handoffs_repo.send(
            decision_id=f"done:{ids(COVERED)['job_id']}",
            repo=COVERED,
            title="t",
            from_actor=BOSS,
            to_email="\u212aate@example.com",
            note="",
            now=datetime.now(UTC),
        )
        kate = await UsersRepository(db).upsert_login(
            auth0_sub="sub|kate", email="kate@example.com", name="Kate", tier="operator", email_verified=True
        )
        key = await _key(db, kate.id, name="kate")
        listed = await call(app, "GET", "/api/v1/handoffs?for=me", key)
        returned = await call(app, "POST", f"/api/v1/handoffs/{handoff['id']}/return", key)
    seen = [h["id"] for h in listed.json().get("handoffs", [])]
    assert handoff["id"] not in seen, f"a hand-off to a folded address is listed for Kate: {seen}"
    assert returned.status_code == 403, f"Kate returned a hand-off to a folded address: {returned.status_code}"


async def test_a_row_holding_a_person_s_address_unverified_does_not_lock_the_person_out_of_the_relay(
    db_with_migrations: DatabasePool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The relay's person is the person its address names, and the user whose verified address it is: a row holding
    it unverified, disabled by an admin, is not theirs."""
    db = db_with_migrations
    async with repository_writes_app(db, monkeypatch) as (app, _keys, _values):
        await world(app, db)
        await PeopleRepository(db).create({"name": "pat", "email": PAT}, actor="t")
        await waiting_job(db, "job-pat", PAT)
        claimer = await _unverified(db, PAT)
        await db.execute("UPDATE users SET email = $1 WHERE id = $2", PAT, claimer.id)  # as a row from before
        await UsersRepository(db).set_disabled(claimer.id, True)
        answered = await call(
            app,
            "POST",
            "/api/v1/asks/jobs/job-pat/answer",
            MASTER,
            {"person": PAT, "input_id": "inp-job-pat-0", "answer": "Pat's own"},
        )
    assert answered.status_code == 200, f"Pat was refused for a disabled row holding her address: {answered.text}"


async def test_an_email_less_session_s_answer_is_recorded_as_its_user(
    db_with_migrations: DatabasePool, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = db_with_migrations
    async with repository_writes_app(db, monkeypatch) as (app, _keys, _values):
        await world(app, db)
        quiet = await UsersRepository(db).upsert_login(auth0_sub="sub|quiet", email="", name="Quiet", tier="admin")
        _sign_in_works(app)
        answered = await _as(
            app, db, "sub|quiet", "POST", f"/api/v1/jobs/{JOB}/inputs/inp-{JOB}-0/answer", {"answer": "x"}
        )
        by = await db.fetchval("SELECT answered_by FROM issue_inputs WHERE id = $1", f"inp-{JOB}-0")
    assert answered.status_code == 200, f"an admin with no email answering: {answered.text}"
    assert by == f"user:{quiet.id}", f"an email-less admin's answer is recorded as {by!r}"


async def test_the_decisions_page_finds_an_email_less_viewer_s_person_by_their_session(
    db_with_migrations: DatabasePool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The decisions page's viewer is whom their session's subject names: one with no email is still their linked
    person."""
    from types import SimpleNamespace

    from starlette.requests import Request

    from embry0.api.v1 import decisions as decisions_api

    db = db_with_migrations
    async with repository_writes_app(db, monkeypatch) as (app, _keys, _values):
        await world(app, db)
        quiet = await UsersRepository(db).upsert_login(auth0_sub="sub|quiet", email="", name="Quiet", tier="operator")
        person = await PeopleRepository(db).create({"name": "quiet", "user_id": quiet.id}, actor="t")
        request = Request({"type": "http", "app": app, "headers": [], "method": "GET", "path": "/"})
        request.state.session = SimpleNamespace(email="", sub="sub|quiet", tier="operator", user_id=quiet.id)
        _directory, people = await decisions_api._me(request, [{"repo": COVERED}])  # noqa: SLF001
    assert [p.id for p in people] == [person.id], f"the decisions page took the viewer for {people}"


async def test_a_session_is_judged_by_its_users_row_not_by_the_address_it_carries(
    db_with_migrations: DatabasePool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Who a session is comes from the users row its subject names, address included: an address the session object
    carries that is not its row's (a cookie from before the row's address changed) names no person."""
    from starlette.requests import Request

    from embry0.api.answers import request_answerer
    from embry0.api.session import SessionData
    from embry0.services.owner_people import email_key

    db = db_with_migrations
    async with repository_writes_app(db, monkeypatch) as (app, _keys, _values):
        await world(app, db)
        kim = await UsersRepository(db).upsert_login(
            auth0_sub="sub|kim", email="kim@example.com", name="Kim", tier="operator", email_verified=True
        )
        request = Request({"type": "http", "app": app, "headers": [], "method": "GET", "path": "/"})
        request.state.session = SessionData(
            sub="sub|kim", email=STARTER, name="Kim", roles=[], tier="operator", epoch=kim.session_epoch
        )
        answerer = await request_answerer(request)
    named = sorted({str(p.email) for p in answerer.people} | answerer.emails())
    assert email_key(STARTER) not in answerer.emails() and named == ["kim@example.com"], (
        f"a session of Kim's row carrying {STARTER!r} was taken for {named}"
    )


async def test_users_are_listed_with_whether_their_address_is_verified(
    db_with_migrations: DatabasePool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An admin reviews the users whose address is not verified, and picks the right one to link a person to."""
    db = db_with_migrations
    async with repository_writes_app(db, monkeypatch) as (app, _keys, _values):
        await world(app, db)
        claimer = await _unverified(db, TRACKER_ACTOR)
        unverified = await call(app, "GET", "/api/v1/users?email_verified=false", MASTER)
        suggested = await call(app, "GET", "/api/v1/people/suggestions", MASTER)
    listed = [(u["id"], u["email_verified"]) for u in unverified.json()["users"]]
    assert listed == [(claimer.id, False)], f"the users whose address is not verified: {listed}"
    flags = {u["email"]: u["email_verified"] for u in suggested.json()["users"]}
    assert (flags.get(TRACKER_ACTOR), flags.get(BOSS)) == (False, True), f"the suggestions' flags: {flags}"


# -- a hand-off to the caller's own person is theirs on every route ----------------------------------------------------


async def _linked_unverified_user(db: DatabasePool) -> tuple[Any, str]:
    """Pat, a person, linked by an admin to Una, a user whose provider does not verify addresses (the upgrade note's
    remedy for such a provider), and Una's operate key."""
    users, people = UsersRepository(db), PeopleRepository(db)
    pat = await people.create({"name": "pat", "email": PAT}, actor="t")
    una = await users.upsert_login(auth0_sub="sub|una", email=PAT, name="Una", tier="operator", email_verified=False)
    await people.update(pat.id, {"user_id": una.id}, actor="admin")
    una = await users.upsert_login(auth0_sub="sub|una", email=PAT, name="Una", tier="operator", email_verified=False)
    return una, await _key(db, una.id, name="una")


async def test_a_hand_off_to_the_caller_s_linked_person_is_listed_waiting_and_theirs_to_return(
    db_with_migrations: DatabasePool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The rule counts a linked person's address as the user's (they decide what was handed to it), so the hand-off
    routes do too: it is listed for them, waits for them on the decisions page, and they may give it back."""
    db = db_with_migrations
    async with repository_writes_app(db, monkeypatch) as (app, _keys, _values):
        await world(app, db)
        _una, key = await _linked_unverified_user(db)
        decision = f"done:{ids(COVERED)['job_id']}"
        handoff = await app.state.handoffs_repo.send(
            decision_id=decision,
            repo=COVERED,
            title="t",
            from_actor=BOSS,
            to_email=PAT,
            note="",
            now=datetime.now(UTC),
        )
        listed = await call(app, "GET", "/api/v1/handoffs?for=me", key)
        mine = await call(app, "GET", "/api/v1/decisions?for=me", key)
        returned = await call(app, "POST", f"/api/v1/handoffs/{handoff['id']}/return", key)
    seen = [h["id"] for h in listed.json().get("handoffs", [])]
    waiting = [d.get("id") for d in mine.json().get("decisions", [])]
    assert handoff["id"] in seen, f"the hand-off to Una's person is not listed for her: {seen}"
    assert decision in waiting, f"the decision handed to Una's person does not wait for her: {waiting}"
    assert returned.status_code == 200, f"Una could not give back what was handed to her person: {returned.text}"


async def test_a_hand_off_list_compares_addresses_as_the_rule_does(
    db_with_migrations: DatabasePool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A verified address that only folds to Kate's past ASCII (its K the Kelvin sign) lists none of her hand-offs."""
    db = db_with_migrations
    async with repository_writes_app(db, monkeypatch) as (app, _keys, _values):
        await world(app, db)
        await PeopleRepository(db).create({"name": "kate", "email": "kate@example.com"}, actor="t")
        handoff = await app.state.handoffs_repo.send(
            decision_id=f"done:{JOB}",
            repo=COVERED,
            title="t",
            from_actor=BOSS,
            to_email="kate@example.com",
            note="for Kate",
            now=datetime.now(UTC),
        )
        kelvin = await UsersRepository(db).upsert_login(
            auth0_sub="sub|kelvin", email="Kate@example.com", name="K", tier="operator", email_verified=True
        )
        listed = await call(app, "GET", "/api/v1/handoffs?for=me", await _key(db, kelvin.id, name="kelvin"))
    seen = [h["id"] for h in listed.json().get("handoffs", [])]
    assert listed.status_code == 200 and handoff["id"] not in seen, (
        f"Kate's hand-off listed for a folded address: {seen}"
    )


# -- the session is its users row's, whatever an old cookie carries ---------------------------------------------------


async def test_an_old_cookie_s_address_is_not_the_session_s_once_its_row_no_longer_verifies_it(
    db_with_migrations: DatabasePool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A cookie minted while its row's address was verified, used after a later sign-in of the same subject left the
    address unverified: what the session does is recorded as its user, not as the address the cookie carries
    (``deps.recorded_session`` takes the row's verified address, and the gate caches only that)."""
    from embry0.api.deps import bust_user_gate_cache
    from embry0.api.session import SESSION_COOKIE, SessionData, encode_session

    db = db_with_migrations
    async with repository_writes_app(db, monkeypatch) as (app, _keys, _values):
        await world(app, db)
        users = UsersRepository(db)
        una = await users.upsert_login(
            auth0_sub="sub|una", email="una@example.com", name="Una", tier="operator", email_verified=True
        )
        _sign_in_works(app)
        cookie = encode_session(
            SECRET,
            SessionData(
                sub="sub|una",
                email="una@example.com",
                user_id=una.id,
                name="Una",
                roles=["embry0-operator"],
                tier="operator",
                epoch=una.session_epoch,
            ),
        )
        una = await users.upsert_login(
            auth0_sub="sub|una", email="una@example.com", name="Una", tier="operator", email_verified=False
        )
        await waiting_job(db, "job-una", f"user:{una.id}")
        bust_user_gate_cache()
        async with AsyncClient(
            transport=ASGITransport(app=app, raise_app_exceptions=False),
            base_url="http://test",
            headers={"X-Requested-With": "XMLHttpRequest"},
            cookies={SESSION_COOKIE: cookie},
        ) as client:
            answered = await client.post("/api/v1/jobs/job-una/inputs/inp-job-una-0/answer", json={"answer": "x"})
        by = await db.fetchval("SELECT answered_by FROM issue_inputs WHERE id = 'inp-job-una-0'")
    assert answered.status_code == 200, f"set-up: Una answers the job she started: {answered.text}"
    assert by == f"user:{una.id}", f"the old cookie's answer is recorded as {by!r}, not as Una's user"


async def test_a_person_with_no_sign_in_is_no_job_s_starter_by_user(
    db_with_migrations: DatabasePool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A person with no sign-in, named by the relay, has no user: a job someone else started is not theirs, since
    the rule compares a starter's user only when the starter has one (two users never match on no user at all)."""
    db = db_with_migrations
    async with repository_writes_app(db, monkeypatch) as (app, _keys, _values):
        await world(app, db)
        await PeopleRepository(db).create({"name": "pat", "email": PAT}, actor="t")
        relayed = await call(
            app,
            "POST",
            f"/api/v1/asks/jobs/{JOB}/answer",
            MASTER,
            {"person": PAT, "input_id": f"inp-{JOB}-0", "answer": "x"},
        )
    assert relayed.status_code == 403 and relayed.json() == {"detail": NOT_THEIR_JOB}, (
        f"a person with no sign-in answered the starter's job: {relayed.status_code} {relayed.text[:160]}"
    )


async def test_auth_me_says_what_the_session_is_recorded_as_and_every_address_that_is_theirs(
    db_with_migrations: DatabasePool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The dashboard reads its own marks by the session's actor, and offers what was handed to any of its addresses:
    Una, whose own address is not verified and to whom an admin linked Pat, is ``user:<id>`` with Pat's address and
    none of her own, from the cookie the sign-in mints now (no address) and from one minted before (hers)."""
    from embry0.api.deps import bust_user_gate_cache
    from embry0.api.session import SESSION_COOKIE, SessionData, encode_session

    db = db_with_migrations
    async with repository_writes_app(db, monkeypatch) as (app, _keys, _values):
        await world(app, db)
        una = await UsersRepository(db).upsert_login(
            auth0_sub="sub|una", email="una@example.com", name="Una", tier="operator", email_verified=False
        )
        await PeopleRepository(db).create({"name": "pat", "email": PAT, "user_id": una.id}, actor="t")
        _sign_in_works(app)
        old_cookie = (await _as(app, db, "sub|una", "GET", "/api/v1/auth/me")).json()
        cookie = encode_session(
            SECRET,
            SessionData(
                sub="sub|una",
                email="",
                user_id=una.id,
                name="Una",
                roles=["embry0-operator"],
                tier="operator",
                epoch=una.session_epoch,
            ),
        )
        bust_user_gate_cache()
        async with AsyncClient(
            transport=ASGITransport(app=app, raise_app_exceptions=False),
            base_url="http://test",
            cookies={SESSION_COOKIE: cookie},
        ) as client:
            fresh = (await client.get("/api/v1/auth/me")).json()
    for minted, body in (("now", fresh), ("before", old_cookie)):
        assert (body.get("email"), body.get("actor"), body.get("addresses")) == ("", f"user:{una.id}", [PAT]), (
            f"/auth/me for a cookie minted {minted}, Una's own address unverified and Pat linked to her: {body}"
        )


@pytest.mark.parametrize("change", ["disabled", "signed-out"])
async def test_a_revoked_cookie_reads_nothing_live_from_auth_me(
    db_with_migrations: DatabasePool, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    """``/auth/me`` reads the users row only while the row still honours the cookie: one every route refuses (its user
    disabled, or signed out since) does not learn the person an admin links to that user afterwards."""
    from embry0.api.deps import bust_user_gate_cache
    from embry0.api.session import SESSION_COOKIE, SessionData, encode_session

    db = db_with_migrations
    async with repository_writes_app(db, monkeypatch) as (app, _keys, _values):
        await world(app, db)
        users = UsersRepository(db)
        una = await users.upsert_login(
            auth0_sub="sub|una", email="una@example.com", name="Una", tier="operator", email_verified=False
        )
        _sign_in_works(app)
        cookie = encode_session(
            SECRET,
            SessionData(
                sub="sub|una",
                email="",
                user_id=una.id,
                name="x",
                roles=["embry0-operator"],
                tier="operator",
                epoch=una.session_epoch,
            ),
        )
        if change == "disabled":
            await users.set_disabled(una.id, True)
        else:
            await users.bump_epoch(una.id)
        await PeopleRepository(db).create({"name": "pat", "email": PAT, "user_id": una.id}, actor="t")
        bust_user_gate_cache()
        async with AsyncClient(
            transport=ASGITransport(app=app, raise_app_exceptions=False),
            base_url="http://test",
            headers={"X-Requested-With": "XMLHttpRequest"},
            cookies={SESSION_COOKIE: cookie},
        ) as client:
            me = await client.get("/api/v1/auth/me")
            gated = await client.get("/api/v1/handoffs?for=me")
    assert gated.status_code in (401, 403), f"set-up: the revoked cookie reaches a route: {gated.status_code}"
    body = me.json() if me.status_code == 200 else {}
    assert PAT not in (body.get("addresses") or []), (
        f"a cookie every route refuses ({change}) read the person linked after it was revoked: {body}"
    )


async def test_a_kept_close_of_a_user_started_job_tells_its_person_and_names_no_account_when_none_closed(
    db_with_migrations: DatabasePool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``job.close_kept`` tells a user-started job's linked person, read over the app's database, and a close that
    names no account sends ``closed_by`` null."""
    from unittest.mock import MagicMock

    from embry0.services.answer_rule import close_gate
    from embry0.trackers.dispatch import end_waits

    db = db_with_migrations
    async with repository_writes_app(db, monkeypatch) as (app, _keys, _values):
        await world(app, db)
        una = await UsersRepository(db).upsert_login(
            auth0_sub="sub|una", email="una@example.com", name="Una", tier="operator", email_verified=False
        )
        await PeopleRepository(db).create({"name": "pat", "email": PAT, "user_id": una.id}, actor="t")
        app.state.webhook_notifier = MagicMock()
        await waiting_job(db, "job-una", f"user:{una.id}")
        issue = ids(COVERED)["issue_id"]
        await app.state.issues_repo.update(issue, status="closed")
        await end_waits(app.state.issue_executor, issue, close_gate(app.state, "github", "stranger-dev"))
        await end_waits(app.state.issue_executor, issue, close_gate(app.state, "github", ""))
        told = [
            c.args[1]
            for c in app.state.webhook_notifier.emit_soon.call_args_list
            if c.args[0] == "job.close_kept" and c.args[1]["job_id"] == "job-una"
        ]
    pairs = [(t["closed_by"], t["started_by"]) for t in told]
    assert pairs == [("github:stranger-dev", PAT), (None, PAT)], f"job.close_kept for Una's job: {pairs}"


async def test_a_user_without_a_verified_address_cancels_the_hand_off_they_sent(
    db_with_migrations: DatabasePool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A hand-off sent by such a user is recorded as from ``user:<id>``, which is theirs to cancel; another's is not."""
    db = db_with_migrations
    async with repository_writes_app(db, monkeypatch) as (app, _keys, _values):
        await world(app, db)
        una = await UsersRepository(db).upsert_login(
            auth0_sub="sub|una", email="una@example.com", name="Una", tier="operator", email_verified=False
        )
        handoff = await app.state.handoffs_repo.send(
            decision_id=f"done:{JOB}",
            repo=COVERED,
            title="t",
            from_actor=f"user:{una.id}",
            to_email=OWNER,
            note="",
            now=datetime.now(UTC),
        )
        other = await app.state.handoffs_repo.send(
            decision_id="offer:x",
            repo=COVERED,
            title="t",
            from_actor=BOSS,
            to_email=OWNER,
            note="",
            now=datetime.now(UTC),
        )
        _sign_in_works(app)
        cancelled = await _as(app, db, "sub|una", "POST", f"/api/v1/handoffs/{handoff['id']}/cancel", {})
        not_hers = await _as(app, db, "sub|una", "POST", f"/api/v1/handoffs/{other['id']}/cancel", {})
    assert (cancelled.status_code, not_hers.status_code) == (200, 403), (
        f"Una cancelling her own hand-off: {cancelled.status_code} {cancelled.text[:160]}; another's: "
        f"{not_hers.status_code}"
    )
