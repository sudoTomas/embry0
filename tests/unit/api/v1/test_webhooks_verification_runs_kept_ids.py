"""The GitHub receiver and kept verify repository ids, on the real table (spec 2026-12-10, section 17).

The receiver knows a verify repository by the name a settings layer gives now, and by the GitHub id kept for such a
name, so a renamed verify repository's deliveries are still its own: no ``ci`` case, no auto-registration. An id kept
for a name no layer gives any more is an ordinary repository's again.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Any

import pytest

from embry0.storage.database import DatabasePool
from embry0.storage.repositories.verification_runs import VerificationRunsRepository
from embry0.workflows.verification_runs.backend import new_run_id
from tests.fixtures.webhooks import github_workflow_run
from tests.unit.api.v1.test_webhooks_verification_runs import (
    FakeFactsRepo,
    FakeOrgsRepo,
    FakeReposRepo,
    _app,
    _post,
    _verify_run,
)

pytestmark = [pytest.mark.requires_postgres]


@dataclass
class Engine:
    """The receiver's view of the engine, over the real repository."""

    repo: VerificationRunsRepository
    woken: list[str] = field(default_factory=list)

    def wake(self, run_id: str) -> bool:
        self.woken.append(run_id)
        return True


def _from(payload: dict[str, Any], github_id: int | None) -> dict[str, Any]:
    if github_id is None:
        payload["repository"].pop("id", None)
    else:
        payload["repository"]["id"] = github_id
    return payload


async def _receiver(db: DatabasePool, *, auto: bool = False) -> tuple[Any, Any]:
    """acme/verify's id 2 kept, the settings naming acme/verify."""
    table = VerificationRunsRepository(db)
    await table.keep_verify_repository("acme/verify", 2)
    app, cases, _engine = _app(verify="acme/verify", engine=Engine(table))  # type: ignore[arg-type]
    if auto:
        app.state.repos_repo, app.state.organizations_repo = FakeReposRepo(), FakeOrgsRepo()
        app.state.org_repos_repo, app.state.db = FakeFactsRepo(), None
    return app, cases


async def test_a_renamed_verify_repository_s_failing_verdict_opens_no_case(db_with_migrations: DatabasePool) -> None:
    app, cases = await _receiver(db_with_migrations)
    resp = await _post(app, _from(_verify_run(new_run_id(), repo="acme/verify-old"), 2))
    assert cases.opened == [], f"a verdict of the renamed verify repository opened a case: {resp.json()}"
    await _post(app, _from(github_workflow_run(repo="acme/backend"), 1))
    assert [c["repo"] for c in cases.opened] == ["acme/backend"], cases.opened


async def test_a_renamed_verify_repository_is_never_registered(db_with_migrations: DatabasePool) -> None:
    app, _cases = await _receiver(db_with_migrations, auto=True)
    await _post(app, _from(github_workflow_run(repo="acme/verify-old", conclusion="success"), 2))
    await _post(app, _from(github_workflow_run(repo="acme/backend", conclusion="success"), 1))
    assert list(app.state.repos_repo.rows) == ["acme/backend"], app.state.repos_repo.rows


async def test_a_delivery_with_no_repository_id_is_known_by_its_name(db_with_migrations: DatabasePool) -> None:
    app, cases = await _receiver(db_with_migrations)
    await _post(app, _from(_verify_run(new_run_id(), repo="acme/verify"), None))
    assert cases.opened == [], cases.opened


async def test_an_id_kept_for_a_name_no_setting_gives_any_more(db_with_migrations: DatabasePool) -> None:
    """S-e: acme/infra (id 5) was once named workflow_repository and passed a dispatch's check, so its id was kept;
    the setting was then corrected. acme/infra is an ordinary repository again: its failing CI opens its case, and
    auto_register registers it."""
    app, cases = await _receiver(db_with_migrations, auto=True)
    await VerificationRunsRepository(db_with_migrations).keep_verify_repository("acme/infra", 5)
    failing = await _post(app, _from(github_workflow_run(repo="acme/infra"), 5))
    assert "acme/infra" in [c["repo"] for c in cases.opened], f"its own CI failure opened no case: {failing.json()}"
    assert "acme/infra" in app.state.repos_repo.rows, "it was not registered under auto_register"


@pytest.fixture
def renamed_before() -> Iterator[None]:
    """An operator declared that acme/old-verify is now acme/verify (REPO_RENAMES)."""
    from embry0.storage import repo_renames

    repo_renames.configure_repo_renames('{"acme/old-verify": "acme/verify"}')
    try:
        yield
    finally:
        repo_renames.configure_repo_renames("")


@pytest.mark.usefixtures("renamed_before")
async def test_an_id_kept_under_a_rename_spelling_of_the_name_given_now(db_with_migrations: DatabasePool) -> None:
    """The id was kept while the setting gave acme/old-verify. GitHub renamed it to acme/verify, the operator declared
    the pair and moved the setting there, and it was renamed again (acme/verify-3) before a dispatch kept the id under
    acme/verify. A verdict of a run dispatched before arrives as acme/verify-3: the id kept under a spelling of the
    name given now is the verify repository's, so it opens no case and registers nothing."""
    table = VerificationRunsRepository(db_with_migrations)
    await table.keep_verify_repository("acme/old-verify", 2)
    app, cases, _engine = _app(verify="acme/verify", engine=Engine(table))  # type: ignore[arg-type]
    app.state.repos_repo, app.state.organizations_repo = FakeReposRepo(), FakeOrgsRepo()
    app.state.org_repos_repo, app.state.db = FakeFactsRepo(), None
    resp = await _post(app, _from(_verify_run(new_run_id(), repo="acme/verify-3"), 2))
    assert cases.opened == [], (
        f"an id kept under acme/old-verify, a spelling of acme/verify, opened a case: {resp.json()}"
    )
    assert app.state.repos_repo.rows == {}, app.state.repos_repo.rows


async def test_a_repository_webhook_s_delivery_is_the_verify_repository_s_by_its_kept_id(
    db_with_migrations: DatabasePool,
) -> None:
    """A webhook on the verify repository itself (one the hook action adds, or a user's repository, which has no
    organization webhook) delivers with no organization in the payload. Its deliveries are the verify repository's by
    the kept id, renamed or not: a workflow_run wakes the run's waiter and opens no case, and an issue registers
    nothing."""
    run_id = new_run_id()
    app, cases = await _receiver(db_with_migrations, auto=True)
    payload = _from(_verify_run(run_id, repo="acme/verify-old"), 2)
    payload.pop("organization", None)
    payload["repository"]["owner"] = {"login": "acme", "type": "User"}
    resp = await _post(app, payload)
    assert app.state.verification_runs.woken == [run_id], f"the waiter was not woken: {resp.json()}"
    assert cases.opened == [], f"a verdict from the verify repository's own webhook opened a case: {resp.json()}"
    issue = {
        "action": "opened",
        "issue": {"number": 7, "title": "x", "body": "", "labels": [], "user": {"login": "someone"}},
        "repository": {"full_name": "acme/verify-old", "id": 2, "owner": {"login": "acme", "type": "User"}},
        "sender": {"login": "someone"},
    }
    app.state.github_sync = None  # issue intake is not what is tested: the organization gate runs before it
    await _post(app, issue, event="issues")
    assert app.state.repos_repo.rows == {}, (
        f"a delivery from the verify repository registered it: {app.state.repos_repo.rows}"
    )
    issue["repository"] = {"full_name": "acme/backend", "id": 1, "owner": {"login": "acme", "type": "User"}}
    await _post(app, issue, event="issues")
    assert list(app.state.repos_repo.rows) == ["acme/backend"], "the same delivery from a target registers it"
