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
from unittest.mock import AsyncMock, MagicMock

import pytest

from embry0.storage.database import DatabasePool
from embry0.storage.repositories.api_keys import ApiKeysRepository
from embry0.storage.repositories.people import PeopleRepository
from embry0.storage.repositories.users import UsersRepository
from tests.fixtures.repository_writes import COVERED, MASTER, call, ids, repository_writes_app

pytestmark = pytest.mark.requires_postgres

#: The rule's refusals, word for word (embry0.services.answer_rule): what a refused caller reads.
NOT_THEIR_JOB = "it is not theirs to answer: the person who started the job, an owner of its repository, or an admin"
NOT_AN_APPROVER = "it is not theirs to decide: one of the repository's named approvers, or an admin"
NOT_THEIR_MERGE = "it is not theirs to decide: an owner of the repository, the person it was handed to, or an admin"
NOBODY = "nobody embry0 knows answered: a key with no user, or a chat that names no person"
DISABLED = "a disabled user or person answers nothing"

JOB, PAUSED, WATCHED, APPROVAL = "job-answer-rule", "job-answer-paused", "job-answer-watched", "mrg-answer-rule"
STARTER, OWNER, STRANGER, BOSS = "starter@example.com", "owner@example.com", "stranger@example.com", "boss@example.com"


async def _world(app: Any, db: DatabasePool) -> dict[str, str]:
    """The people and their keys: the starter, an owner (holding the repository's owner login, ``ada``), a stranger
    and an admin, each with an operate key bound to their user; a key with no user; the waiting, paused and
    watcher-started jobs, and a pending merge approval."""
    users, people, keys = UsersRepository(db), PeopleRepository(db), ApiKeysRepository(db)
    tokens: dict[str, str] = {}
    for email, tier, identities in (
        (STARTER, "operator", ()),
        (OWNER, "operator", (("github", "ada"),)),
        (STRANGER, "operator", (("github", "stranger-dev"),)),
        (BOSS, "admin", ()),
    ):
        user = await users.upsert_login(auth0_sub=f"sub|{email}", email=email, name=email, tier=tier)
        if email != BOSS:
            await people.create(
                {"name": email.split("@")[0], "email": email, "user_id": user.id}, identities=identities, actor="t"
            )
        _row, tokens[email] = await keys.create(name=email, scope="operate", user_id=user.id, created_by="t")
    _row, tokens["service"] = await keys.create(name="service", scope="operate", user_id=None, created_by="t")
    _row, tokens["service-admin"] = await keys.create(name="service-admin", scope="admin", user_id=None, created_by="t")
    tokens["master"] = MASTER
    issue = ids(COVERED)["issue_id"]
    for job_id, status, by in (
        (JOB, "awaiting_input", STARTER),
        (PAUSED, "paused", STARTER),
        (WATCHED, "awaiting_input", "embry0:watcher"),
    ):
        await db.execute(
            "INSERT INTO jobs (job_id, repo, task, status, pipeline_template, created_at, dispatched_by, issue_id) "
            "VALUES ($1, $2, 'fix it', $3, 'full-magnum-opus', now(), $4, $5)",
            job_id,
            COVERED,
            status,
            by,
            issue,
        )
    for n in range(4):  # one each for an answer; a fourth keeps a question pending, so nothing resumes here
        for job_id in (JOB, WATCHED):
            await db.execute(
                "INSERT INTO issue_inputs (id, issue_id, job_id, question, importance, status) "
                "VALUES ($1, $2, $3, 'Which?', 'blocking', 'pending')",
                f"inp-{job_id}-{n}",
                issue,
                job_id,
            )
    await db.execute(
        "INSERT INTO merge_approvals (id, repo, pr_number, pr_url, head_sha, job_id, status) "
        "VALUES ($1, $2, 9077, 'https://github.com/acme/web/pull/9077', $3, $4, 'pending')",
        APPROVAL,
        COVERED,
        "a" * 40,
        JOB,
    )
    from embry0.api.deps import bust_api_key_cache

    bust_api_key_cache()
    # The repository takes merge approvals: what is decided here is who may decide one.
    app.state.config.merge_approval_repos = COVERED
    executor = app.state.issue_executor
    executor.schedule_resume = MagicMock()
    executor.cancel_job = AsyncMock()
    return tokens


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
        tokens = await _world(app, db_with_migrations)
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
        tokens = await _world(app, db_with_migrations)
        issue = ids(COVERED)["issue_id"]
        refused = await call(
            app, "POST", f"/api/v1/issues/{issue}/inputs/inp-{JOB}-0/answer", tokens[STRANGER], {"answer": "x"}
        )
        taken = await call(
            app, "POST", f"/api/v1/issues/{issue}/inputs/inp-{JOB}-1/answer", tokens[OWNER], {"answer": "x"}
        )
    assert refused.status_code == 403 and refused.json() == {"detail": NOT_THEIR_JOB}, (
        f"a stranger answering on the issue's route was not refused by the rule: {refused.status_code} {refused.text}"
    )
    assert taken.status_code == 200, f"an owner answering on the issue's route: {taken.text}"


async def test_a_job_s_question_is_skipped_by_the_same_rule_and_only_while_pending(
    db_with_migrations: DatabasePool, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with repository_writes_app(db_with_migrations, monkeypatch) as (app, _keys, _values):
        tokens = await _world(app, db_with_migrations)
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
        tokens = await _world(app, db_with_migrations)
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
    [(OWNER, 200, None), (BOSS, 200, None), (STRANGER, 403, NOT_THEIR_JOB), ("nobody@example.com", 403, NOBODY)],
)
async def test_the_chat_relay_answers_for_the_person_it_names_by_the_same_rule(
    db_with_migrations: DatabasePool, monkeypatch: pytest.MonkeyPatch, person: str, status: int, detail: str | None
) -> None:
    async with repository_writes_app(db_with_migrations, monkeypatch) as (app, _keys, _values):
        await _world(app, db_with_migrations)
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


@pytest.mark.parametrize(("group", "status"), [("triage", 200), (None, 403)])
async def test_a_job_no_person_started_is_anyone_s_embry0_knows_while_a_group_answers_for_it(
    db_with_migrations: DatabasePool, monkeypatch: pytest.MonkeyPatch, group: str | None, status: int
) -> None:
    async with repository_writes_app(db_with_migrations, monkeypatch) as (app, _keys, _values):
        tokens = await _world(app, db_with_migrations)
        if group is not None:
            set_group = await call(app, "PATCH", "/api/v1/config/settings/asks", MASTER, {"unowned_group": group})
            assert set_group.status_code == 200, set_group.text
        answered = await call(
            app, "POST", f"/api/v1/jobs/{WATCHED}/inputs/inp-{WATCHED}-0/answer", tokens[STRANGER], {"answer": "x"}
        )
        nobody = await call(
            app, "POST", f"/api/v1/jobs/{WATCHED}/inputs/inp-{WATCHED}-1/answer", tokens["service"], {"answer": "x"}
        )
    assert answered.status_code == status, f"the watcher's job, group {group}: {answered.status_code} {answered.text}"
    assert nobody.status_code == 403 and nobody.json() == {"detail": NOBODY}, "a key with no user is no one known"


async def test_a_disabled_starter_answers_nothing(
    db_with_migrations: DatabasePool, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with repository_writes_app(db_with_migrations, monkeypatch) as (app, _keys, _values):
        tokens = await _world(app, db_with_migrations)
        await db_with_migrations.execute("UPDATE people SET disabled = true WHERE email = $1", STARTER)
        answered = await call(
            app, "POST", f"/api/v1/jobs/{JOB}/inputs/inp-{JOB}-0/answer", tokens[STARTER], {"answer": "x"}
        )
    assert answered.status_code == 403 and answered.json() == {"detail": DISABLED}, (
        f"a disabled starter answered, or was refused for another reason: {answered.text}"
    )


# -- a merge ----------------------------------------------------------------------------------------------------------


async def _approvers(app: Any, *named: str) -> None:
    done = await call(
        app, "PATCH", f"/api/v1/config/settings/question_cards?repo={COVERED}", MASTER, {"merge_approvers": list(named)}
    )
    assert done.status_code == 200, f"the repository's merge approvers were not set: {done.status_code} {done.text}"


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
        tokens = await _world(app, db_with_migrations)
        if approvers == ("by-id",):
            stranger = await db_with_migrations.fetchval("SELECT id FROM people WHERE email = $1", STRANGER)
            await _approvers(app, stranger)
        elif approvers:
            await _approvers(app, *approvers)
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
        tokens = await _world(app, db_with_migrations)
        await _approvers(app, BOSS)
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
    rule as well, so the two paths agree: with named approvers, an owner who is none of them decides nothing."""
    from fastapi import HTTPException
    from starlette.requests import Request

    from embry0.api.v1 import asks as asks_api

    async with repository_writes_app(db_with_migrations, monkeypatch) as (app, _keys, _values):
        await _world(app, db_with_migrations)
        await _approvers(app, STRANGER)
        request = Request({"type": "http", "app": app, "headers": [], "method": "POST", "path": "/"})
        decision = {"id": f"done:{JOB}", "repo": COVERED, "links": {"merge_approval": APPROVAL}}
        body = asks_api.AnswerBody(code="ABCD", action="merge", person=OWNER)
        with pytest.raises(HTTPException) as refused:
            await asks_api._do(request, decision, body)  # noqa: SLF001
        now = await db_with_migrations.fetchval("SELECT status FROM merge_approvals WHERE id = $1", APPROVAL)
    assert (refused.value.status_code, refused.value.detail) == (403, NOT_AN_APPROVER), (
        f"the asks path decided for an owner the approvers leave out: {refused.value.detail}"
    )
    assert now == "pending", f"the refused decision moved the approval to {now}"


async def test_a_merge_approval_is_acknowledged_by_the_merge_rule_and_its_next_reminder_spared(
    db_with_migrations: DatabasePool, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with repository_writes_app(db_with_migrations, monkeypatch) as (app, _keys, _values):
        tokens = await _world(app, db_with_migrations)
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


async def _job(db: DatabasePool, job_id: str, by: str, *, area: str | None = None) -> str:
    """A waiting job of the repository started by ``by`` (in ``area`` when given), with one question."""
    issue = ids(COVERED)["issue_id"]
    await db.execute(
        "INSERT INTO jobs (job_id, repo, task, status, pipeline_template, created_at, dispatched_by, issue_id, area) "
        "VALUES ($1, $2, 'fix it', 'awaiting_input', 'full-magnum-opus', now(), $3, $4, $5)",
        job_id,
        COVERED,
        by,
        issue,
        area,
    )
    for n in range(2):
        await db.execute(
            "INSERT INTO issue_inputs (id, issue_id, job_id, question, importance, status) "
            "VALUES ($1, $2, $3, 'Which?', 'blocking', 'pending')",
            f"inp-{job_id}-{n}",
            issue,
            job_id,
        )
    return f"/api/v1/jobs/{job_id}/inputs/inp-{job_id}-0/answer"


async def test_the_starter_is_found_by_their_address_or_by_the_forge_login_they_hold(
    db_with_migrations: DatabasePool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A user with no person who started a job is its starter by their address; a forge login started one is the
    person holding that login's."""
    async with repository_writes_app(db_with_migrations, monkeypatch) as (app, _keys, _values):
        tokens = await _world(app, db_with_migrations)
        user = await UsersRepository(db_with_migrations).upsert_login(
            auth0_sub="sub|solo", email="solo@example.com", name="Solo", tier="operator"
        )
        _row, solo = await ApiKeysRepository(db_with_migrations).create(
            name="solo", scope="operate", user_id=user.id, created_by="t"
        )
        from embry0.api.deps import bust_api_key_cache

        bust_api_key_cache()
        by_address = await call(
            app, "POST", await _job(db_with_migrations, "job-solo", "solo@example.com"), solo, {"answer": "x"}
        )
        by_login = await call(
            app,
            "POST",
            await _job(db_with_migrations, "job-forge", "github:stranger-dev"),
            tokens[STRANGER],
            {"answer": "x"},
        )
        bare_login = await call(
            app, "POST", await _job(db_with_migrations, "job-bare", "stranger-dev"), tokens[STRANGER], {"answer": "x"}
        )
        other_address = await call(
            app, "POST", await _job(db_with_migrations, "job-other", "other@example.com"), solo, {"answer": "x"}
        )
        other_login = await call(
            app,
            "POST",
            await _job(db_with_migrations, "job-other-forge", "github:someone-else"),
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
        await _world(app, db)
        await db.execute("UPDATE people SET email = 'stranger.person@example.com' WHERE email = $1", STRANGER)
        await _job(db, "job-user-address", STRANGER)
        await _job(db, "job-their-address", STARTER)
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
        tokens = await _world(app, db_with_migrations)
        areas = {"areas": [{"name": "api", "paths": ["api/**"], "owners": ["stranger-dev"]}]}
        put = await call(app, "PUT", f"/api/v1/repos/{COVERED}/-/areas", MASTER, areas)
        assert put.status_code in (200, 201), put.text
        path = await _job(db_with_migrations, "job-area", "embry0:scout", area="api")
        stranger = await call(app, "POST", path, tokens[STRANGER], {"answer": "x"})
        owner = await call(app, "POST", path.replace("-0/answer", "-1/answer"), tokens[OWNER], {"answer": "x"})
    assert stranger.status_code == 200, f"an owner of the job's area: {stranger.text}"
    assert owner.status_code == 403, f"an owner of the repository, not of the area: {owner.text}"


async def test_a_group_never_opens_a_job_a_person_started_to_anyone_else(
    db_with_migrations: DatabasePool, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with repository_writes_app(db_with_migrations, monkeypatch) as (app, _keys, _values):
        tokens = await _world(app, db_with_migrations)
        set_group = await call(app, "PATCH", "/api/v1/config/settings/asks", MASTER, {"unowned_group": "triage"})
        assert set_group.status_code == 200, set_group.text
        theirs = await call(
            app, "POST", f"/api/v1/jobs/{JOB}/inputs/inp-{JOB}-0/answer", tokens[STRANGER], {"answer": "x"}
        )
        by_address = await call(
            app,
            "POST",
            await _job(db_with_migrations, "job-addr", "someone@example.com"),
            tokens[STRANGER],
            {"answer": "x"},
        )
    assert theirs.status_code == 403, f"the group opened the starter's job to a stranger: {theirs.text}"
    assert by_address.status_code == 403, f"the group opened a job an address started to a stranger: {by_address.text}"


@pytest.mark.parametrize(("login", "detail"), [("ada", None), ("stranger-dev", NOT_THEIR_JOB), ("nobody-dev", NOBODY)])
async def test_a_forge_commenter_is_the_person_holding_their_login(
    db_with_migrations: DatabasePool, monkeypatch: pytest.MonkeyPatch, login: str, detail: str | None
) -> None:
    """The forge path judges the person holding the comment author's login: an owner's answers, a stranger's and
    a login nobody holds do not."""
    try:
        from embry0.services.answer_rule import forge_answerer, job_refusal
    except ImportError:
        pytest.fail("a forge commenter is judged by nothing: there is no answer rule")

    async with repository_writes_app(db_with_migrations, monkeypatch) as (app, _keys, _values):
        await _world(app, db_with_migrations)
        answerer = await forge_answerer(app.state, COVERED, "github", login)
        job = await app.state.jobs_repo.get(JOB)
        refusal = await job_refusal(app.state, answerer, job)
    assert answerer.actor == f"github:{login}"
    assert refusal == detail, f"github:{login}: {refusal}"
