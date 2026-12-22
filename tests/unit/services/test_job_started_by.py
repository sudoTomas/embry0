"""Whom a job's question or pause goes to: the person who started it, when a person did."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from embry0.services._executor_outcomes import person_who_started
from embry0.services._executor_run import _announce_paused


def test_a_person_started_it_only_when_an_email_did() -> None:
    assert person_who_started({"dispatched_by": "ada@example.com"}) == "ada@example.com"
    assert person_who_started({"dispatched_by": "embry0:master-key"}) is None
    assert person_who_started({"dispatched_by": "octocat"}) is None
    assert person_who_started({"dispatched_by": None}) is None
    assert person_who_started(None) is None


def _executor(**over: Any) -> Any:
    return SimpleNamespace(
        _webhook_notifier=MagicMock(),
        _jobs=SimpleNamespace(
            get=AsyncMock(return_value={"repo": "acme/web", "task": "Do it", "dispatched_by": "ada@example.com"})
        ),
        _issues=SimpleNamespace(get=AsyncMock(return_value={"title": "Fix the thing"})),
        _config=SimpleNamespace(dashboard_public_url="https://e0.example/"),
        **over,
    )


@pytest.mark.asyncio
async def test_a_pause_is_announced_with_who_started_the_job() -> None:
    executor = _executor()
    await _announce_paused(executor, "iss-1", "job-1", "max_retries")
    event, data = executor._webhook_notifier.emit_soon.call_args.args
    assert event == "job.paused"
    assert data == {
        "job_id": "job-1",
        "issue_id": "iss-1",
        "repo": "acme/web",
        "title": "Fix the thing",
        "reason": "max_retries",
        "started_by": "ada@example.com",
        "url": "https://e0.example/jobs/job-1",
    }


@pytest.mark.asyncio
async def test_a_job_with_no_issue_names_its_task_and_no_notifier_is_no_announcement() -> None:
    executor = _executor()
    await _announce_paused(executor, None, "job-1", "max_retries")
    assert executor._webhook_notifier.emit_soon.call_args.args[1]["title"] == "Do it"
    quiet = _executor()
    quiet._webhook_notifier = None
    await _announce_paused(quiet, None, "job-1", "max_retries")


async def _told(db: Any, job: dict[str, Any]) -> Any:
    """Whom ``job.paused`` names as the job's starter, the event built now over ``db``."""
    executor = _executor(_db=db)
    executor._jobs.get = AsyncMock(return_value=job)
    await _announce_paused(executor, "iss-1", "job-1", "max_retries")
    return executor._webhook_notifier.emit_soon.call_args.args[1]["started_by"]


@pytest.mark.requires_postgres
@pytest.mark.asyncio
async def test_a_job_a_user_without_a_verified_address_started_tells_the_person_linked_to_them(
    db_with_migrations: Any,
) -> None:
    """Such a job is recorded as started by ``user:<id>``, which names no address to tell. Its events tell the person
    an admin links to that user, read when each event is built, so the link reaches the jobs already started; a
    disabled person is told nothing."""
    from embry0.storage.repositories.people import PeopleRepository
    from embry0.storage.repositories.users import UsersRepository

    db = db_with_migrations
    users, people = UsersRepository(db), PeopleRepository(db)
    una = await users.upsert_login(
        auth0_sub="sub|una", email="una@example.com", name="Una", tier="operator", email_verified=False
    )
    job = {"repo": "acme/web", "task": "Do it", "dispatched_by": f"user:{una.id}"}
    unlinked = await _told(db, job)
    pat = await people.create({"name": "pat", "email": "pat@example.com"}, actor="t")
    await people.update(pat.id, {"user_id": una.id}, actor="admin")
    linked = await _told(db, job)
    await people.update(pat.id, {"disabled": True}, actor="admin")
    person_disabled = await _told(db, job)
    assert (unlinked, linked, person_disabled) == (None, "pat@example.com", None), (
        f"job.paused told: unlinked {unlinked!r}, once linked {linked!r}, the person disabled {person_disabled!r}"
    )


@pytest.mark.requires_postgres
@pytest.mark.asyncio
async def test_a_user_with_no_person_is_told_at_their_address_once_it_is_verified(db_with_migrations: Any) -> None:
    from embry0.storage.repositories.users import UsersRepository

    db = db_with_migrations
    users = UsersRepository(db)
    vic = await users.upsert_login(
        auth0_sub="sub|vic", email="vic@example.com", name="Vic", tier="operator", email_verified=False
    )
    job = {"repo": "acme/web", "task": "Do it", "dispatched_by": f"user:{vic.id}"}
    before = await _told(db, job)
    await users.upsert_login(
        auth0_sub="sub|vic", email="vic@example.com", name="Vic", tier="operator", email_verified=True
    )
    verified = await _told(db, job)
    await users.set_disabled(vic.id, True)
    disabled = await _told(db, job)
    nobody = await _told(db, {**job, "dispatched_by": "user:usr-nobody"})
    address = await _told(db, {**job, "dispatched_by": "ada@example.com"})
    assert (before, verified, disabled, nobody, address) == (None, "vic@example.com", None, None, "ada@example.com"), (
        f"job.paused told: unverified {before!r}, verified {verified!r}, disabled {disabled!r}, no such user "
        f"{nobody!r}, an address {address!r}"
    )
