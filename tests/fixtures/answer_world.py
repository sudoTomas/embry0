"""The world the answer rule's path tests run in (question cards step 3b): the people, their keys, the jobs and
the merge approval, and the rule's refusals word for word (``embry0.services.answer_rule``), which is what a refused
caller reads. Shared by ``tests/unit/api/v1/test_answer_rule_paths.py`` and ``test_answer_callers.py``."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, MagicMock

from embry0.storage.database import DatabasePool
from embry0.storage.repositories.api_keys import ApiKeysRepository
from embry0.storage.repositories.people import PeopleRepository
from embry0.storage.repositories.users import UsersRepository
from tests.fixtures.repository_writes import COVERED, MASTER, call, ids

#: The rule's refusals, word for word (embry0.services.answer_rule): what a refused caller reads.
NOT_THEIR_JOB = "it is not theirs to answer: the person who started the job, an owner of its repository, or an admin"
NOT_AN_APPROVER = "it is not theirs to decide: one of the repository's named approvers, or an admin"
NOT_THEIR_MERGE = "it is not theirs to decide: an owner of the repository, the person it was handed to, or an admin"
NOBODY = "nobody embry0 knows answered: a key with no user, or a chat that names no person"
DISABLED = "a disabled user or person answers nothing"

JOB, PAUSED, WATCHED, APPROVAL = "job-answer-rule", "job-answer-paused", "job-answer-watched", "mrg-answer-rule"
STARTER, OWNER, STRANGER, BOSS = "starter@example.com", "owner@example.com", "stranger@example.com", "boss@example.com"


async def world(app: Any, db: DatabasePool) -> dict[str, str]:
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
        # Each signs in with an address the identity provider verified, as a provider that verifies does.
        user = await users.upsert_login(
            auth0_sub=f"sub|{email}", email=email, name=email, tier=tier, email_verified=True
        )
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


async def set_merge_approvers(app: Any, *named: str) -> None:
    """The repository's `question_cards.merge_approvers`, set through the settings route as an operator would."""
    done = await call(
        app, "PATCH", f"/api/v1/config/settings/question_cards?repo={COVERED}", MASTER, {"merge_approvers": list(named)}
    )
    assert done.status_code == 200, f"the repository's merge approvers were not set: {done.status_code} {done.text}"


async def waiting_job(db: DatabasePool, job_id: str, by: str, *, area: str | None = None) -> str:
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
