"""The answer rule's address comparisons, organizations and key lookups, each pinned where the rule makes it
(question cards step 3b): a job's starting address, a named approver, a hand-off's holder and a named person compared
as every address is (ASCII-only, owner_people.email_key); a paused job counted when an issue is closed; an
organization matched whole, not by its name's start; and a key's user found by its id."""

from __future__ import annotations

import pytest

from embry0.storage.database import DatabasePool
from embry0.storage.repositories.api_keys import ApiKeysRepository
from embry0.storage.repositories.people import PeopleRepository
from embry0.storage.repositories.users import UsersRepository
from tests.fixtures.answer_world import (
    BOSS,
    JOB,
    NOT_AN_APPROVER,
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

KELVIN = "Kate@example.com"  # folds to kate@example.com past ASCII
KATE = "kate@example.com"


async def _key_for(db: DatabasePool, user_id: str | None, scope: str = "operate", name: str = "k") -> str:
    from embry0.api.deps import bust_api_key_cache

    _row, token = await ApiKeysRepository(db).create(name=name, scope=scope, user_id=user_id, created_by="t")
    bust_api_key_cache()
    return token


async def _folded_person_user(db: DatabasePool) -> str:
    """A person whose address only folds to Kate's, signed in (verified) with it; their key."""
    user = await UsersRepository(db).upsert_login(
        auth0_sub="sub|kelvin", email=KELVIN, name="Kelvin", tier="operator", email_verified=True
    )
    await PeopleRepository(db).create({"name": "kelvin", "email": KELVIN, "user_id": user.id}, actor="t")
    return await _key_for(db, user.id, name="kelvin")


async def test_an_issue_whose_only_waiting_job_is_paused_is_closed_only_by_whoever_may_stop_it(
    db_with_migrations: DatabasePool, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = db_with_migrations
    async with repository_writes_app(db, monkeypatch) as (app, _keys, _values):
        tokens = await world(app, db)
        await db.execute("UPDATE jobs SET status = 'completed' WHERE job_id = ANY($1)", [JOB, WATCHED])
        closed = await call(
            app, "PUT", f"/api/v1/issues/{ids(COVERED)['issue_id']}", tokens[STRANGER], {"status": "closed"}
        )
        paused = await db.fetchval("SELECT status FROM jobs WHERE job_id = $1", PAUSED)
    assert closed.status_code == 403 and closed.json() == {"detail": NOT_THEIR_JOB}, (
        f"a stranger closed an issue whose paused job is not theirs to stop: {closed.status_code} (job {paused})"
    )


async def test_a_job_started_by_an_address_that_only_folds_to_the_answerer_s_is_not_theirs(
    db_with_migrations: DatabasePool, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = db_with_migrations
    async with repository_writes_app(db, monkeypatch) as (app, _keys, _values):
        await world(app, db)
        url = await waiting_job(db, "job-folded", KELVIN)
        kate = await UsersRepository(db).upsert_login(
            auth0_sub="sub|kate", email=KATE, name="Kate", tier="operator", email_verified=True
        )
        answered = await call(app, "POST", url, await _key_for(db, kate.id, name="kate"), {"answer": "x"})
    assert answered.status_code == 403, f"Kate answered a job {KELVIN!r} started: {answered.status_code}"


async def test_an_approver_named_by_address_is_not_a_person_whose_address_only_folds_to_it(
    db_with_migrations: DatabasePool, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = db_with_migrations
    async with repository_writes_app(db, monkeypatch) as (app, _keys, _values):
        await world(app, db)
        await set_merge_approvers(app, KATE)
        key = await _folded_person_user(db)
        decided = await call(
            app, "POST", f"/api/v1/merge-approvals/{ids(COVERED)['approval_id']}/decide", key, {"decision": "reject"}
        )
    assert decided.status_code == 403 and decided.json() == {"detail": NOT_AN_APPROVER}, (
        f"a person whose address only folds to the named approver's decided: {decided.status_code} {decided.text}"
    )


async def test_a_hand_off_to_an_address_is_not_held_by_a_person_whose_address_only_folds_to_it(
    db_with_migrations: DatabasePool, monkeypatch: pytest.MonkeyPatch
) -> None:
    from datetime import UTC, datetime

    db = db_with_migrations
    async with repository_writes_app(db, monkeypatch) as (app, _keys, _values):
        await world(app, db)
        await set_merge_approvers(app, BOSS)
        await app.state.handoffs_repo.send(
            decision_id=f"done:{ids(COVERED)['job_id']}",
            repo=COVERED,
            title="t",
            from_actor=BOSS,
            to_email=KATE,
            note="",
            now=datetime.now(UTC),
        )
        key = await _folded_person_user(db)
        decided = await call(
            app, "POST", f"/api/v1/merge-approvals/{ids(COVERED)['approval_id']}/decide", key, {"decision": "reject"}
        )
    assert decided.status_code == 403 and decided.json() == {"detail": NOT_AN_APPROVER}, (
        f"a person whose address only folds to the hand-off's decided the merge: {decided.status_code} {decided.text}"
    )


async def test_a_caller_may_not_name_an_address_that_only_folds_to_their_own(
    db_with_migrations: DatabasePool, monkeypatch: pytest.MonkeyPatch
) -> None:
    from embry0.api.answers import NAMES_ONLY_ITSELF

    db = db_with_migrations
    async with repository_writes_app(db, monkeypatch) as (app, _keys, _values):
        await world(app, db)
        kate = await UsersRepository(db).upsert_login(
            auth0_sub="sub|kate", email=KATE, name="Kate", tier="operator", email_verified=True
        )
        named = await call(
            app,
            "POST",
            f"/api/v1/asks/jobs/{JOB}/answer",
            await _key_for(db, kate.id, name="kate"),
            {"person": KELVIN, "input_id": f"inp-{JOB}-0", "answer": "x"},
        )
    assert named.status_code == 403 and named.json() == {"detail": NAMES_ONLY_ITSELF}, (
        f"Kate's key named {KELVIN!r} as herself: {named.status_code} {named.text}"
    )


async def test_the_group_does_not_reach_another_organization_whose_name_starts_like_the_job_s(
    db_with_migrations: DatabasePool, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = db_with_migrations
    async with repository_writes_app(db, monkeypatch) as (app, _keys, _values):
        tokens = await world(app, db)
        # The stranger owns a repository named like the job's organization's, but of another organization.
        await db.execute(
            "INSERT INTO repo_preferences (repo, owners) VALUES ($1, $2::jsonb)", "acme-other/api", ["stranger-dev"]
        )
        done = await call(app, "PATCH", "/api/v1/config/settings/question_cards", MASTER, {"group": "triage"})
        assert done.status_code == 200, done.text
        answered = await call(
            app, "POST", f"/api/v1/jobs/{WATCHED}/inputs/inp-{WATCHED}-0/answer", tokens[STRANGER], {"answer": "x"}
        )
        owner = await call(
            app, "POST", f"/api/v1/jobs/{WATCHED}/inputs/inp-{WATCHED}-1/answer", tokens[OWNER], {"answer": "x"}
        )
    assert owner.status_code == 200, f"control: an owner answers the watcher's job: {owner.text}"
    assert answered.status_code == 403, f"a person of another organization only answered ({answered.status_code})"


async def test_a_key_bound_to_a_user_with_no_email_acts_as_that_user_s_person(
    db_with_migrations: DatabasePool, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = db_with_migrations
    async with repository_writes_app(db, monkeypatch) as (app, _keys, _values):
        await world(app, db)
        quiet = await UsersRepository(db).upsert_login(auth0_sub="sub|quiet", email="", name="Quiet", tier="operator")
        await PeopleRepository(db).create({"name": "quiet", "user_id": quiet.id}, actor="t")
        url = await waiting_job(db, "job-quiet", STARTER)
        await db.execute("UPDATE jobs SET dispatched_by = 'embry0:watcher' WHERE job_id = 'job-quiet'")
        await db.execute(
            "INSERT INTO repo_preferences (repo, owners) VALUES ($1, $2::jsonb) "
            "ON CONFLICT (repo) DO UPDATE SET owners = EXCLUDED.owners",
            COVERED,
            ["quiet-dev"],
        )
        person = await db.fetchval("SELECT id FROM people WHERE user_id = $1", quiet.id)
        await db.execute(
            "INSERT INTO person_identities (person_id, kind, value) VALUES ($1, 'github', 'quiet-dev')", person
        )
        key = await _key_for(db, quiet.id, name="quiet")
        answered = await call(app, "POST", url, key, {"answer": "x"})
    assert answered.status_code == 200, (
        f"a key bound to a user with no email, whose person owns the repository, was not that person: "
        f"{answered.status_code} {answered.text}"
    )
