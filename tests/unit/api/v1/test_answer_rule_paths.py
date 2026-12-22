"""Every answer path under the one answer rule (question cards step 3b, spec D6 and section 15), on a database.

An agent's question, a pause and its skip are the job's starter's, an owner's of its repository or an admin's; a job
no person started is anyone's embry0 knows while such decisions go to a group. A merge is the repository's named
approvers' when it names any, else an owner's; an admin's, and its hand-off's person's, either way. Each path is
tried with someone the rule lets answer and someone it refuses: an API key bound to a person, a key with no user,
the chat relay naming a person, the merge route, the asks path's merge and the merge acknowledgement.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest

from embry0.storage.database import DatabasePool
from embry0.storage.repositories.api_keys import ApiKeysRepository
from embry0.storage.repositories.people import PeopleRepository
from embry0.storage.repositories.users import UsersRepository
from tests.fixtures.answer_world import (
    APPROVAL,
    BOSS,
    DISABLED,
    JOB,
    NOBODY,
    NOT_AN_APPROVER,
    NOT_THEIR_JOB,
    NOT_THEIR_MERGE,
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

# The names the review's probes borrow from this module, kept as they were.
_world, _approvers, _job = world, set_merge_approvers, waiting_job

pytestmark = pytest.mark.requires_postgres

# -- an agent's question, on the job's route ------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("who", "status", "detail"),
    [
        (STARTER, 200, None),
        (OWNER, 200, None),
        (BOSS, 200, None),
        (STRANGER, 403, NOT_THEIR_JOB),
        ("service", 403, NOBODY),
        ("service-admin", 200, None),
        ("master", 200, None),
    ],
)
async def test_a_job_s_question_is_answered_by_its_starter_an_owner_or_an_admin(
    db_with_migrations: DatabasePool, monkeypatch: pytest.MonkeyPatch, who: str, status: int, detail: str | None
) -> None:
    async with repository_writes_app(db_with_migrations, monkeypatch) as (app, _keys, _values):
        tokens = await world(app, db_with_migrations)
        answered = await call(
            app, "POST", f"/api/v1/jobs/{JOB}/inputs/inp-{JOB}-0/answer", tokens[who], {"answer": "this one"}
        )
        audits = await db_with_migrations.fetch(
            "SELECT actor, details->>'via' AS via FROM audit_log WHERE action = 'job.question.answered'"
        )
        recorded = await db_with_migrations.fetchval("SELECT status FROM issue_inputs WHERE id = $1", f"inp-{JOB}-0")
    assert answered.status_code == status, f"{who} answering the starter's job: {answered.status_code} {answered.text}"
    if detail is None:
        assert [a["via"] for a in audits] == ["api"], f"the answer's audit row: {audits}"
        if "@" in who:
            assert [a["actor"] for a in audits] == [who], "the answer is audited as the person behind the key"
    else:
        assert answered.json() == {"detail": detail}, f"{who} was refused for another reason: {answered.text}"
        assert recorded == "pending" and audits == [], f"{who}'s refused answer wrote something"


async def test_a_job_s_question_is_answered_on_its_issue_s_route_by_the_same_rule(
    db_with_migrations: DatabasePool, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with repository_writes_app(db_with_migrations, monkeypatch) as (app, _keys, _values):
        tokens = await world(app, db_with_migrations)
        issue = ids(COVERED)["issue_id"]
        refused = await call(
            app, "POST", f"/api/v1/issues/{issue}/inputs/inp-{JOB}-0/answer", tokens[STRANGER], {"answer": "x"}
        )
        taken = await call(
            app, "POST", f"/api/v1/issues/{issue}/inputs/inp-{JOB}-1/answer", tokens[OWNER], {"answer": "x"}
        )
        started = await call(
            app, "POST", f"/api/v1/issues/{issue}/inputs/inp-{JOB}-2/answer", tokens[STARTER], {"answer": "x"}
        )
    assert refused.status_code == 403 and refused.json() == {"detail": NOT_THEIR_JOB}, (
        f"a stranger answering on the issue's route was not refused by the rule: {refused.status_code} {refused.text}"
    )
    assert taken.status_code == 200, f"an owner answering on the issue's route: {taken.text}"
    assert started.status_code == 200, (
        f"the question's job's starter answering on its issue's route, judged by the job: {started.text}"
    )


async def test_a_job_s_question_is_skipped_by_the_same_rule_and_only_while_pending(
    db_with_migrations: DatabasePool, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with repository_writes_app(db_with_migrations, monkeypatch) as (app, _keys, _values):
        tokens = await world(app, db_with_migrations)
        path = f"/api/v1/jobs/{JOB}/inputs/inp-{JOB}-0/skip"
        refused = await call(app, "POST", path, tokens[STRANGER])
        skipped = await call(app, "POST", path, tokens[STARTER])
        again = await call(app, "POST", path, tokens[STARTER])
        audits = await db_with_migrations.fetchval(
            "SELECT count(*) FROM audit_log WHERE action = 'job.question.skipped'"
        )
    assert refused.status_code == 403 and refused.json() == {"detail": NOT_THEIR_JOB}, (
        f"a stranger's skip was not refused by the rule: {refused.status_code} {refused.text}"
    )
    assert skipped.status_code == 200 and skipped.json()["status"] == "skipped", f"the starter's skip: {skipped.text}"
    assert again.status_code == 409, f"a question skipped already is skipped again: {again.text}"
    assert audits == 1


# -- a pause --------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(("who", "status"), [(OWNER, 200), (STRANGER, 403), ("service", 403)])
async def test_a_pause_is_answered_by_the_same_rule(
    db_with_migrations: DatabasePool, monkeypatch: pytest.MonkeyPatch, who: str, status: int
) -> None:
    async with repository_writes_app(db_with_migrations, monkeypatch) as (app, _keys, _values):
        tokens = await world(app, db_with_migrations)
        resumed = await call(app, "POST", f"/api/v1/jobs/{PAUSED}/resume", tokens[who], {"choice": "abandon"})
        audits = await db_with_migrations.fetch(
            "SELECT details->>'choice' AS choice FROM audit_log WHERE action = 'job.pause.answered'"
        )
        now = await db_with_migrations.fetchval("SELECT status FROM jobs WHERE job_id = $1", PAUSED)
    assert resumed.status_code == status, f"{who} answering the pause: {resumed.status_code} {resumed.text}"
    if status == 200:
        assert [a["choice"] for a in audits] == ["abandon"], f"the pause's answer is audited with its choice: {audits}"
    else:
        assert now == "paused" and audits == [], f"{who}'s refused answer moved the pause: {now} {audits}"


# -- the chat relay -------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("person", "status", "detail"),
    [
        (STARTER, 200, None),
        (OWNER, 200, None),
        (BOSS, 200, None),
        (STRANGER, 403, NOT_THEIR_JOB),
        ("nobody@example.com", 403, NOBODY),
    ],
)
async def test_the_chat_relay_answers_for_the_person_it_names_by_the_same_rule(
    db_with_migrations: DatabasePool, monkeypatch: pytest.MonkeyPatch, person: str, status: int, detail: str | None
) -> None:
    async with repository_writes_app(db_with_migrations, monkeypatch) as (app, _keys, _values):
        await world(app, db_with_migrations)
        body = {"person": person, "input_id": f"inp-{JOB}-0", "answer": "this one"}
        answered = await call(app, "POST", f"/api/v1/asks/jobs/{JOB}/answer", MASTER, body)
        resumed = await call(
            app, "POST", f"/api/v1/asks/jobs/{PAUSED}/resume", MASTER, {"person": person, "choice": "abandon"}
        )
        via = await db_with_migrations.fetchval(
            "SELECT details->>'via' FROM audit_log WHERE action = 'job.question.answered'"
        )
    assert answered.status_code == status, f"the relay for {person}: {answered.status_code} {answered.text}"
    assert resumed.status_code == status, f"the relay's resume for {person}: {resumed.status_code} {resumed.text}"
    if detail is not None:
        assert answered.json() == {"detail": detail} and resumed.json() == {"detail": detail}, (
            f"the relay for {person} was refused for another reason: {answered.text} {resumed.text}"
        )
    else:
        assert via == "chat", "an answer from the relay is audited as the chat's"


async def _owner_of(db: DatabasePool, repo: str, login: str) -> None:
    """``login`` named an owner of ``repo`` by its ``owners`` preference."""
    await db.execute(
        "INSERT INTO repo_preferences (repo, owners) VALUES ($1, $2::jsonb) "
        "ON CONFLICT (repo) DO UPDATE SET owners = EXCLUDED.owners",
        repo,
        [login],
    )


async def _cards_group(app: Any, name: str, *, owner: str | None = None) -> None:
    """``question_cards.group``, for the deployment or (``owner``) an organization."""
    url = "/api/v1/config/settings/question_cards" + (f"?owner={owner}" if owner else "")
    done = await call(app, "PATCH", url, MASTER, {"group": name})
    assert done.status_code == 200, f"the cards' group was not set: {done.status_code} {done.text}"


@pytest.mark.parametrize(
    ("where", "status"),
    [("deployment", 200), ("organization", 200), ("another organization", 403), ("asks only", 403), (None, 403)],
)
async def test_a_job_no_person_started_is_any_enabled_person_s_while_a_group_takes_its_cards(
    db_with_migrations: DatabasePool, monkeypatch: pytest.MonkeyPatch, where: str | None, status: int
) -> None:
    """The watcher's job is any person's of its organization (the stranger owns another of its repositories) while
    the organization sends such cards to a group: the cards' group (``question_cards.group``) for the deployment or
    that organization, not another organization's, and not the asks feed's ``asks.unowned_group``. A key with no
    user is no one, group or not."""
    async with repository_writes_app(db_with_migrations, monkeypatch) as (app, _keys, _values):
        tokens = await world(app, db_with_migrations)
        await _owner_of(db_with_migrations, "acme/api", "stranger-dev")  # a person of the job's organization
        if where == "deployment":
            await _cards_group(app, "triage")
        elif where == "organization":
            await _cards_group(app, "triage", owner=COVERED.split("/")[0])
        elif where == "another organization":
            await _cards_group(app, "triage", owner="globex")
        elif where == "asks only":
            done = await call(app, "PATCH", "/api/v1/config/settings/asks", MASTER, {"unowned_group": "triage"})
            assert done.status_code == 200, done.text
        answered = await call(
            app, "POST", f"/api/v1/jobs/{WATCHED}/inputs/inp-{WATCHED}-0/answer", tokens[STRANGER], {"answer": "x"}
        )
        nobody = await call(
            app, "POST", f"/api/v1/jobs/{WATCHED}/inputs/inp-{WATCHED}-1/answer", tokens["service"], {"answer": "x"}
        )
    assert answered.status_code == status, f"the watcher's job, group {where}: {answered.status_code} {answered.text}"
    assert nobody.status_code == 403 and nobody.json() == {"detail": NOBODY}, "a key with no user is no one known"


@pytest.mark.parametrize(
    ("owns", "status"),
    [
        ("a repository of the organization", 200),
        ("an area of a repository of the organization", 200),
        ("only a repository of another organization", 403),
        ("only an area of another organization's repository", 403),
        ("nothing", 403),
    ],
)
async def test_the_group_is_the_people_who_own_a_repository_of_the_job_s_organization(
    db_with_migrations: DatabasePool, monkeypatch: pytest.MonkeyPatch, owns: str, status: int
) -> None:
    """A person is one of the job's organization's when they own one of its repositories, by its ``owners``
    preference or one of its areas: only they, besides the job's own owners and an admin, answer its job with no
    named starter while a group takes such cards. An enabled person who owns nothing there is not one."""
    db = db_with_migrations
    async with repository_writes_app(db, monkeypatch) as (app, _keys, _values):
        tokens = await world(app, db)
        if owns == "a repository of the organization":
            await _owner_of(db, "acme/api", "stranger-dev")
        elif owns == "an area of a repository of the organization":
            await app.state.repos_repo.register("acme/api")
            areas = {"areas": [{"name": "core", "paths": ["core/**"], "owners": ["stranger-dev"]}]}
            put = await call(app, "PUT", "/api/v1/repos/acme/api/-/areas", MASTER, areas)
            assert put.status_code in (200, 201), put.text
        elif owns == "only a repository of another organization":
            await _owner_of(db, "globex/thing", "stranger-dev")
        elif owns == "only an area of another organization's repository":
            await app.state.repos_repo.register("globex/thing")
            areas = {"areas": [{"name": "core", "paths": ["core/**"], "owners": ["stranger-dev"]}]}
            put = await call(app, "PUT", "/api/v1/repos/globex/thing/-/areas", MASTER, areas)
            assert put.status_code in (200, 201), put.text
        await _cards_group(app, "triage")
        answered = await call(
            app, "POST", f"/api/v1/jobs/{WATCHED}/inputs/inp-{WATCHED}-0/answer", tokens[STRANGER], {"answer": "x"}
        )
        admin = await call(
            app, "POST", f"/api/v1/jobs/{WATCHED}/inputs/inp-{WATCHED}-1/answer", tokens[BOSS], {"answer": "y"}
        )
    assert answered.status_code == status, (
        f"a person who owns {owns} answering the watcher's job: {answered.status_code} {answered.text}"
    )
    if status == 403:
        assert answered.json() == {"detail": NOT_THEIR_JOB}, f"refused for another reason: {answered.text}"
    assert admin.status_code == 200, f"an admin answering the watcher's job: {admin.status_code} {admin.text}"


async def test_a_user_with_no_person_is_none_of_the_group(
    db_with_migrations: DatabasePool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Signed in but no person: not one of the group that may answer a job no person started, whichever group is
    set."""
    db = db_with_migrations
    async with repository_writes_app(db, monkeypatch) as (app, _keys, _values):
        await world(app, db)
        await _cards_group(app, "triage")
        done = await call(app, "PATCH", "/api/v1/config/settings/asks", MASTER, {"unowned_group": "triage"})
        assert done.status_code == 200, done.text
        user = await UsersRepository(db).upsert_login(
            auth0_sub="sub|bare", email="bare@example.com", name="Bare", tier="operator", email_verified=True
        )
        _row, bare = await ApiKeysRepository(db).create(name="bare", scope="operate", user_id=user.id, created_by="t")
        from embry0.api.deps import bust_api_key_cache

        bust_api_key_cache()
        answered = await call(
            app, "POST", f"/api/v1/jobs/{WATCHED}/inputs/inp-{WATCHED}-0/answer", bare, {"answer": "x"}
        )
    assert answered.status_code == 403 and answered.json() == {"detail": NOT_THEIR_JOB}, (
        f"a user with no person answered the watcher's job as one of the group: {answered.status_code} {answered.text}"
    )


@pytest.mark.parametrize(
    ("by", "unnamed"),
    [
        ("github:nobody-holds-this", True),
        ("nobody-holds-this", True),
        ("ghost@example.com", True),
        ("bare@example.com", False),
        (STARTER, False),
    ],
)
async def test_a_starter_embry0_cannot_name_leaves_the_job_to_the_group(
    db_with_migrations: DatabasePool, monkeypatch: pytest.MonkeyPatch, by: str, unnamed: bool
) -> None:
    """A job a forge login no person holds started, or an address no person or user has, is one with no named
    starter, as the watcher's is: the group's while there is one. An address a user signed in with names that user,
    person or not, and the job stays theirs."""
    db = db_with_migrations
    async with repository_writes_app(db, monkeypatch) as (app, _keys, _values):
        tokens = await world(app, db)
        await _owner_of(db, "acme/api", "stranger-dev")  # a person of the job's organization
        await UsersRepository(db).upsert_login(
            auth0_sub="sub|bare", email="bare@example.com", name="Bare", tier="operator", email_verified=True
        )
        path = await waiting_job(db, "job-unnamed", by)
        without = await call(app, "POST", path, tokens[STRANGER], {"answer": "x"})
        await _cards_group(app, "triage")
        with_group = await call(app, "POST", path.replace("-0/answer", "-1/answer"), tokens[STRANGER], {"answer": "y"})
    assert without.status_code == 403, f"a job {by} started, with no group: {without.text}"
    expected = 200 if unnamed else 403
    assert with_group.status_code == expected, (
        f"a job {by} started is {'one with no named starter' if unnamed else 'its starter s'}: "
        f"{with_group.status_code} {with_group.text}"
    )


async def test_a_disabled_starter_answers_nothing(
    db_with_migrations: DatabasePool, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with repository_writes_app(db_with_migrations, monkeypatch) as (app, _keys, _values):
        tokens = await world(app, db_with_migrations)
        await db_with_migrations.execute("UPDATE people SET disabled = true WHERE email = $1", STARTER)
        answered = await call(
            app, "POST", f"/api/v1/jobs/{JOB}/inputs/inp-{JOB}-0/answer", tokens[STARTER], {"answer": "x"}
        )
    assert answered.status_code == 403 and answered.json() == {"detail": DISABLED}, (
        f"a disabled starter answered, or was refused for another reason: {answered.text}"
    )


# -- stopping a job --------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("who", "status", "detail"),
    [
        (STARTER, 200, None),
        (OWNER, 200, None),
        (BOSS, 200, None),
        (STRANGER, 403, NOT_THEIR_JOB),
        ("service", 403, NOBODY),
    ],
)
async def test_a_job_is_stopped_by_its_starter_an_owner_or_an_admin(
    db_with_migrations: DatabasePool, monkeypatch: pytest.MonkeyPatch, who: str, status: int, detail: str | None
) -> None:
    """Cancel (the dashboard's, and the MCP ``job_cancel`` tool's) is the job rule's, as answering is: a waiting job
    and a paused one alike."""
    async with repository_writes_app(db_with_migrations, monkeypatch) as (app, _keys, _values):
        tokens = await world(app, db_with_migrations)
        waiting = await call(app, "POST", f"/api/v1/jobs/{JOB}/cancel", tokens[who])
        paused = await call(app, "POST", f"/api/v1/jobs/{PAUSED}/cancel", tokens[who])
        cancelled = [c.args[0] for c in app.state.issue_executor.cancel_job.await_args_list]
    assert (waiting.status_code, paused.status_code) == (status, status), (
        f"{who} stopping the starter's jobs: {waiting.status_code} {waiting.text}, {paused.status_code} {paused.text}"
    )
    if detail is None:
        assert cancelled == [JOB, PAUSED], f"{who}'s cancels stopped {cancelled}"
    else:
        assert waiting.json() == paused.json() == {"detail": detail}, f"{who} was refused for another reason"
        assert cancelled == [], f"{who}'s refused cancel stopped {cancelled}"


async def test_an_issue_is_deleted_only_by_whoever_may_stop_every_job_it_stops(
    db_with_migrations: DatabasePool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Deleting an issue stops its active jobs, so each must be the caller's to stop, checked before anything is
    written: the starter may stop their own jobs but not the watcher's job on the same issue, and so deletes
    nothing; an owner of the repository deletes it."""
    db = db_with_migrations
    async with repository_writes_app(db, monkeypatch) as (app, _keys, _values):
        tokens = await world(app, db)
        issue = ids(COVERED)["issue_id"]
        refused = await call(app, "DELETE", f"/api/v1/issues/{issue}", tokens[STARTER])
        untouched = (
            await db.fetchval("SELECT status FROM issues WHERE id = $1", issue),
            [c.args[0] for c in app.state.issue_executor.cancel_job.await_args_list],
        )
        deleted = await call(app, "DELETE", f"/api/v1/issues/{issue}", tokens[OWNER])
        stopped = {c.args[0] for c in app.state.issue_executor.cancel_job.await_args_list}
    assert refused.status_code == 403 and refused.json() == {"detail": NOT_THEIR_JOB}, (
        f"a starter deleted an issue with a job that is not theirs to stop: {refused.status_code} {refused.text}"
    )
    assert untouched[0] != "cancelled" and untouched[1] == [], f"the refused delete changed something: {untouched}"
    assert deleted.status_code == 204, f"an owner deleting the issue: {deleted.status_code} {deleted.text}"
    assert {JOB, PAUSED, WATCHED} <= stopped, f"the owner's delete stopped {stopped}"


async def test_an_issue_is_closed_only_by_whoever_may_stop_its_waiting_jobs(
    db_with_migrations: DatabasePool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Closing an issue ends its waiting and paused jobs, so each must be the caller's to stop, checked before
    anything is written, and the waits end there: a stranger closes nothing, an owner closes it and stops them."""
    db = db_with_migrations
    async with repository_writes_app(db, monkeypatch) as (app, _keys, _values):
        tokens = await world(app, db)
        issue = ids(COVERED)["issue_id"]
        before = await db.fetchval("SELECT status FROM issues WHERE id = $1", issue)
        refused = await call(app, "PUT", f"/api/v1/issues/{issue}", tokens[STRANGER], {"status": "closed"})
        kept = await db.fetchval("SELECT status FROM issues WHERE id = $1", issue)
        closed = await call(app, "PUT", f"/api/v1/issues/{issue}", tokens[OWNER], {"status": "closed"})
        now = await db.fetchval("SELECT status FROM issues WHERE id = $1", issue)
        stopped = {c.args[0] for c in app.state.issue_executor.cancel_job.await_args_list}
    assert refused.status_code == 403 and refused.json() == {"detail": NOT_THEIR_JOB}, (
        f"a stranger closed an issue whose waiting jobs are not theirs to stop: {refused.status_code} {refused.text}"
    )
    assert kept == before, f"the refused close moved the issue from {before} to {kept}"
    assert closed.status_code == 200 and now == "closed", f"an owner closing the issue: {closed.text} ({now})"
    assert stopped == {JOB, PAUSED, WATCHED}, f"closing the issue stopped {stopped}, not its waiting jobs"


@pytest.mark.parametrize(
    ("login", "ends"), [("ada", True), ("stranger-dev", False), ("nobody-dev", False), ("", False)]
)
async def test_a_forge_close_ends_a_wait_only_for_the_job_s_people(
    db_with_migrations: DatabasePool, monkeypatch: pytest.MonkeyPatch, login: str, ends: bool
) -> None:
    """An issue closed on the forge stops a waiting job only when the account that closed it is the job's starter,
    an owner or an admin, judged on the person holding that login (``close_gate``)."""
    try:
        from embry0.services.answer_rule import close_gate
    except ImportError:
        pytest.fail("a forge close is judged by nothing: there is no close gate")

    async with repository_writes_app(db_with_migrations, monkeypatch) as (app, _keys, _values):
        await world(app, db_with_migrations)
        job = await app.state.jobs_repo.get(JOB)
        may_end = await close_gate(app.state, "github", login)(job)
    assert may_end is ends, f"a close by github:{login!r} {'kept' if ends else 'ended'} the starter's wait"


# -- a merge ----------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("approvers", "who", "status", "detail"),
    [
        ((), OWNER, 200, None),
        ((), STRANGER, 403, NOT_THEIR_MERGE),
        ((), "service", 403, NOBODY),
        ((STRANGER,), STRANGER, 200, None),
        ((STRANGER,), OWNER, 403, NOT_AN_APPROVER),
        ((STRANGER,), BOSS, 200, None),
        (("by-id",), STRANGER, 200, None),
    ],
)
async def test_a_merge_is_decided_by_its_named_approvers_else_an_owner_and_by_an_admin(
    db_with_migrations: DatabasePool,
    monkeypatch: pytest.MonkeyPatch,
    approvers: tuple[str, ...],
    who: str,
    status: int,
    detail: str | None,
) -> None:
    async with repository_writes_app(db_with_migrations, monkeypatch) as (app, _keys, _values):
        tokens = await world(app, db_with_migrations)
        if approvers == ("by-id",):
            stranger = await db_with_migrations.fetchval("SELECT id FROM people WHERE email = $1", STRANGER)
            await set_merge_approvers(app, stranger)
        elif approvers:
            await set_merge_approvers(app, *approvers)
        decided = await call(
            app, "POST", f"/api/v1/merge-approvals/{APPROVAL}/decide", tokens[who], {"decision": "reject"}
        )
        now = await db_with_migrations.fetchval("SELECT status FROM merge_approvals WHERE id = $1", APPROVAL)
    assert decided.status_code == status, f"{who}, approvers {approvers}: {decided.status_code} {decided.text}"
    if detail is not None:
        assert decided.json() == {"detail": detail} and now == "pending", (
            f"{who} was refused for another reason, or the approval moved ({now}): {decided.text}"
        )
    else:
        assert now == "rejected"


async def test_the_person_a_merge_is_handed_to_decides_it_whoever_the_approvers_are(
    db_with_migrations: DatabasePool, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with repository_writes_app(db_with_migrations, monkeypatch) as (app, _keys, _values):
        tokens = await world(app, db_with_migrations)
        await set_merge_approvers(app, BOSS)
        await db_with_migrations.execute(
            "INSERT INTO handoffs (id, decision_id, from_actor, to_email, state) "
            "VALUES ('hof-answer', $1, 'boss@example.com', $2, 'open')",
            f"done:{JOB}",
            STRANGER,
        )
        await db_with_migrations.execute("UPDATE people SET disabled = true WHERE email = $1", STRANGER)
        disabled = await call(
            app, "POST", f"/api/v1/merge-approvals/{APPROVAL}/decide", tokens[STRANGER], {"decision": "reject"}
        )
        await db_with_migrations.execute("UPDATE people SET disabled = false WHERE email = $1", STRANGER)
        decided = await call(
            app, "POST", f"/api/v1/merge-approvals/{APPROVAL}/decide", tokens[STRANGER], {"decision": "reject"}
        )
    assert disabled.status_code == 403 and disabled.json() == {"detail": DISABLED}, (
        f"the hand-off's person decided while disabled: {disabled.status_code} {disabled.text}"
    )
    assert decided.status_code == 200, f"the hand-off's person deciding: {decided.status_code} {decided.text}"


async def test_the_asks_path_decides_a_merge_by_the_merge_rule_too(
    db_with_migrations: DatabasePool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The asks path lets an owner answer a decision (``_may_decide``); a merge it carries is decided by the merge
    rule as well, so the two paths agree: with named approvers, an owner who is none of them decides nothing, even
    named by the relay's own credential."""
    db = db_with_migrations
    async with repository_writes_app(db, monkeypatch) as (app, _keys, _values):
        await world(app, db)
        await set_merge_approvers(app, STRANGER)
        approval, job = ids(COVERED)["approval_id"], ids(COVERED)["job_id"]
        await db.execute("INSERT INTO decision_codes (decision_id, code) VALUES ($1, 'ASKS3B')", f"done:{job}")
        # The fixture hands this decision to someone; with that closed, the asks rule leaves it to its owners.
        await db.execute("UPDATE handoffs SET state = 'returned' WHERE decision_id = $1", f"done:{job}")
        refused = await call(
            app, "POST", "/api/v1/asks/answer", MASTER, {"code": "ASKS3B", "action": "merge", "person": OWNER}
        )
        now = await db.fetchval("SELECT status FROM merge_approvals WHERE id = $1", approval)
    assert refused.status_code == 403 and refused.json() == {"detail": NOT_AN_APPROVER}, (
        f"the asks path decided for an owner the approvers leave out: {refused.status_code} {refused.text}"
    )
    assert now == "pending", f"the refused decision moved the approval to {now}"


async def test_a_merge_approval_is_acknowledged_by_the_merge_rule_and_its_next_reminder_spared(
    db_with_migrations: DatabasePool, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with repository_writes_app(db_with_migrations, monkeypatch) as (app, _keys, _values):
        tokens = await world(app, db_with_migrations)
        await db_with_migrations.execute(
            "INSERT INTO asks (id, decision_id, recipient, state, due_at, sent_at, reminders) "
            "VALUES ('ask-answer', $1, $2, 'sent', $3, $3, 0)",
            f"done:{JOB}",
            OWNER,
            datetime.now(UTC),
        )
        path = f"/api/v1/merge-approvals/{APPROVAL}/acknowledge"
        refused = await call(app, "POST", path, tokens[STRANGER])
        seen = await call(app, "POST", path, tokens[OWNER])
        reminders = await db_with_migrations.fetchval("SELECT reminders FROM asks WHERE id = 'ask-answer'")
        audit = await db_with_migrations.fetchrow(
            "SELECT actor, details->>'reminders_spared' AS spared FROM audit_log WHERE action = 'merge.acknowledged'"
        )
        status = await db_with_migrations.fetchval("SELECT status FROM merge_approvals WHERE id = $1", APPROVAL)
        await db_with_migrations.execute("UPDATE merge_approvals SET status = 'rejected' WHERE id = $1", APPROVAL)
        late = await call(app, "POST", path, tokens[OWNER])
    assert refused.status_code == 403 and refused.json() == {"detail": NOT_THEIR_MERGE}, (
        f"a stranger's acknowledgement was not refused by the merge rule: {refused.status_code} {refused.text}"
    )
    assert seen.status_code == 200 and seen.json()["acknowledged_by"] == OWNER, f"the owner's: {seen.text}"
    assert status == "pending", "an acknowledgement decides nothing"
    assert reminders == 1, "the ask's next reminder is spared"
    assert audit is not None and (audit["actor"], audit["spared"]) == (OWNER, "1"), (
        f"the acknowledgement's audit row: {audit}"
    )
    assert late.status_code == 409, f"a decided approval is acknowledged: {late.text}"


def test_the_refusals_read_as_the_rule_words_them() -> None:
    try:
        from embry0.services import answer_rule
    except ImportError:
        pytest.fail("no refusal is worded: there is no answer rule")

    assert (
        answer_rule.NOT_THEIR_JOB,
        answer_rule.NOT_AN_APPROVER,
        answer_rule.NOT_THEIR_MERGE,
        answer_rule.NOBODY,
        answer_rule.DISABLED,
    ) == (
        NOT_THEIR_JOB,
        NOT_AN_APPROVER,
        NOT_THEIR_MERGE,
        NOBODY,
        DISABLED,
    ), "a refused caller reads other words than these"


async def test_the_starter_is_found_by_their_address_or_by_the_forge_login_they_hold(
    db_with_migrations: DatabasePool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A user with no person who started a job is its starter by their address; a forge login started one is the
    person holding that login's."""
    async with repository_writes_app(db_with_migrations, monkeypatch) as (app, _keys, _values):
        tokens = await world(app, db_with_migrations)
        user = await UsersRepository(db_with_migrations).upsert_login(
            auth0_sub="sub|solo", email="solo@example.com", name="Solo", tier="operator", email_verified=True
        )
        _row, solo = await ApiKeysRepository(db_with_migrations).create(
            name="solo", scope="operate", user_id=user.id, created_by="t"
        )
        from embry0.api.deps import bust_api_key_cache

        bust_api_key_cache()
        by_address = await call(
            app, "POST", await waiting_job(db_with_migrations, "job-solo", "solo@example.com"), solo, {"answer": "x"}
        )
        by_login = await call(
            app,
            "POST",
            await waiting_job(db_with_migrations, "job-forge", "github:stranger-dev"),
            tokens[STRANGER],
            {"answer": "x"},
        )
        bare_login = await call(
            app,
            "POST",
            await waiting_job(db_with_migrations, "job-bare", "stranger-dev"),
            tokens[STRANGER],
            {"answer": "x"},
        )
        other_address = await call(
            app, "POST", await waiting_job(db_with_migrations, "job-other", "other@example.com"), solo, {"answer": "x"}
        )
        other_login = await call(
            app,
            "POST",
            await waiting_job(db_with_migrations, "job-other-forge", "github:someone-else"),
            tokens[STRANGER],
            {"answer": "x"},
        )
    assert by_address.status_code == 200, f"the starter with no person, by address: {by_address.text}"
    assert by_login.status_code == 200, f"the person holding the login that started it: {by_login.text}"
    assert bare_login.status_code == 200, f"a bare login, on the repository's forge: {bare_login.text}"
    assert other_address.status_code == 403 and NOT_THEIR_JOB in other_address.text, (
        f"a user answered a job another address started: {other_address.status_code} {other_address.text}"
    )
    assert other_login.status_code == 403 and NOT_THEIR_JOB in other_login.text, (
        f"a person answered a job another forge login started: {other_login.status_code} {other_login.text}"
    )


async def test_a_job_started_by_a_user_s_address_is_their_person_s_wherever_they_answer(
    db_with_migrations: DatabasePool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The address a job was started by names the user signed in with it, and so the person standing for that user:
    they answer it from a forge comment too, though their person's own address is another. Someone else's address
    names someone else."""
    try:
        from embry0.services.answer_rule import forge_answerer, job_refusal
    except ImportError:
        pytest.fail("the starter is found by nothing: there is no answer rule")

    db = db_with_migrations
    async with repository_writes_app(db, monkeypatch) as (app, _keys, _values):
        await world(app, db)
        await db.execute("UPDATE people SET email = 'stranger.person@example.com' WHERE email = $1", STRANGER)
        await waiting_job(db, "job-user-address", STRANGER)
        await waiting_job(db, "job-their-address", STARTER)
        commenter = await forge_answerer(app.state, COVERED, "github", "stranger-dev")
        theirs = await job_refusal(app.state, commenter, await app.state.jobs_repo.get("job-user-address"))
        others = await job_refusal(app.state, commenter, await app.state.jobs_repo.get("job-their-address"))
    assert commenter.emails() == {"stranger.person@example.com"}, commenter
    assert theirs is None, f"the person standing for the user whose address started the job was refused: {theirs}"
    assert others == NOT_THEIR_JOB, f"a job another user's address started: {others}"


async def test_a_job_in_an_area_is_owned_by_its_area_s_owners(
    db_with_migrations: DatabasePool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The area's owners own its work; the repository's own owners do not, there."""
    async with repository_writes_app(db_with_migrations, monkeypatch) as (app, _keys, _values):
        tokens = await world(app, db_with_migrations)
        areas = {"areas": [{"name": "api", "paths": ["api/**"], "owners": ["stranger-dev"]}]}
        put = await call(app, "PUT", f"/api/v1/repos/{COVERED}/-/areas", MASTER, areas)
        assert put.status_code in (200, 201), put.text
        path = await waiting_job(db_with_migrations, "job-area", "embry0:scout", area="api")
        stranger = await call(app, "POST", path, tokens[STRANGER], {"answer": "x"})
        owner = await call(app, "POST", path.replace("-0/answer", "-1/answer"), tokens[OWNER], {"answer": "x"})
    assert stranger.status_code == 200, f"an owner of the job's area: {stranger.text}"
    assert owner.status_code == 403, f"an owner of the repository, not of the area: {owner.text}"


async def test_a_merge_of_a_job_in_an_area_is_decided_by_its_area_s_owners(
    db_with_migrations: DatabasePool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The merge rule reads the merge's job: one in an area is its area's owners' to decide, not the repository's
    own owners'."""
    db = db_with_migrations
    async with repository_writes_app(db, monkeypatch) as (app, _keys, _values):
        tokens = await world(app, db)
        areas = {"areas": [{"name": "api", "paths": ["api/**"], "owners": ["stranger-dev"]}]}
        put = await call(app, "PUT", f"/api/v1/repos/{COVERED}/-/areas", MASTER, areas)
        assert put.status_code in (200, 201), put.text
        await waiting_job(db, "job-area-merge", "embry0:scout", area="api")
        await db.execute(
            "INSERT INTO merge_approvals (id, repo, pr_number, pr_url, head_sha, job_id, status) "
            "VALUES ('mrg-area', $1, 9078, 'https://github.com/acme/web/pull/9078', $2, 'job-area-merge', 'pending')",
            COVERED,
            "b" * 40,
        )
        path = "/api/v1/merge-approvals/mrg-area/decide"
        owner = await call(app, "POST", path, tokens[OWNER], {"decision": "reject"})
        stranger = await call(app, "POST", path, tokens[STRANGER], {"decision": "reject"})
    assert owner.status_code == 403 and owner.json() == {"detail": NOT_THEIR_MERGE}, (
        f"an owner of the repository, not of the merge's area, decided it: {owner.status_code} {owner.text}"
    )
    assert stranger.status_code == 200, f"an owner of the merge's area: {stranger.status_code} {stranger.text}"


async def test_a_group_never_opens_a_job_a_person_started_to_anyone_else(
    db_with_migrations: DatabasePool, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with repository_writes_app(db_with_migrations, monkeypatch) as (app, _keys, _values):
        tokens = await world(app, db_with_migrations)
        await _owner_of(db_with_migrations, "acme/api", "stranger-dev")  # a person of the job's organization
        await _cards_group(app, "triage")
        theirs = await call(
            app, "POST", f"/api/v1/jobs/{JOB}/inputs/inp-{JOB}-0/answer", tokens[STRANGER], {"answer": "x"}
        )
        stopped = await call(app, "POST", f"/api/v1/jobs/{JOB}/cancel", tokens[STRANGER])
    assert theirs.status_code == 403, f"the group opened the starter's job to a stranger: {theirs.text}"
    assert stopped.status_code == 403, f"the group let a stranger stop the starter's job: {stopped.text}"


@pytest.mark.parametrize(
    ("login", "detail"),
    [("ada", None), ("boss-dev", None), ("stranger-dev", NOT_THEIR_JOB), ("nobody-dev", NOBODY)],
)
async def test_a_forge_commenter_is_the_person_holding_their_login(
    db_with_migrations: DatabasePool, monkeypatch: pytest.MonkeyPatch, login: str, detail: str | None
) -> None:
    """The forge path judges the person holding the comment author's login: an owner's answers, and so does an
    admin's (their person's user is an admin) though they neither started the job nor own its repository; a
    stranger's and a login nobody holds do not."""
    try:
        from embry0.services.answer_rule import forge_answerer, job_refusal
    except ImportError:
        pytest.fail("a forge commenter is judged by nothing: there is no answer rule")

    async with repository_writes_app(db_with_migrations, monkeypatch) as (app, _keys, _values):
        await world(app, db_with_migrations)
        boss = await UsersRepository(db_with_migrations).get_by_email(BOSS)
        assert boss is not None and boss.tier == "admin"
        await PeopleRepository(db_with_migrations).create(
            {"name": "boss", "email": BOSS, "user_id": boss.id}, identities=(("github", "boss-dev"),), actor="t"
        )
        answerer = await forge_answerer(app.state, COVERED, "github", login)
        job = await app.state.jobs_repo.get(JOB)
        refusal = await job_refusal(app.state, answerer, job)
    assert answerer.actor == f"github:{login}"
    assert refusal == detail, f"github:{login}: {refusal}"
