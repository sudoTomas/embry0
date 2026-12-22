"""The GitHub receiver and verification runs (spec 2026-12-10, 7.3, 13 and 17).

A ``workflow_run`` delivery wakes the waiter of the run id its run name carries, and decides nothing: the waiter reads
the run through the API. The receiver opens a ``ci`` case for a workflow failing on a default branch; it opens none
for a run of a verify repository, nor for a run named for a run id embry0 dispatched. A verify repository is never
registered as a job's repository from a delivery, which would also make readiness refuse it (section 17).
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any

import pytest
import structlog
from httpx import ASGITransport, AsyncClient

from embry0.api.app import create_app
from embry0.config import Embry0Config
from embry0.services.organizations import Organization
from embry0.workflows.verification_runs.backend import new_run_id
from tests.fixtures.webhooks import github_workflow_run


class FakeCases:
    def __init__(self) -> None:
        self.opened: list[dict[str, Any]] = []

    async def find_by_fingerprint(self, fingerprint: str, *, origin: Any, repo: str | None = None) -> None:
        return None

    async def open_case(self, **kwargs: Any) -> Any:
        from embry0.services.healing.service import CaseResult, WriteOutcome

        self.opened.append(kwargs)
        return CaseResult({"id": f"hc-{len(self.opened)}"}, WriteOutcome.APPLIED)


@dataclass
class FakeEngine:
    """What the receiver asks of the verification-run engine: wake a waiter, read a run's row, and whether a GitHub id
    is one kept for a verify repository's name. Its repository is the real class's spec, so a renamed method fails
    here as it would in production (the #369 class)."""

    rows: dict[str, dict[str, Any]] = field(default_factory=dict)
    woken: list[str] = field(default_factory=list)
    #: The GitHub id kept for each verify repository's name.
    kept: dict[str, int] = field(default_factory=dict)

    def wake(self, run_id: str) -> bool:
        self.woken.append(run_id)
        return True

    @property
    def repo(self) -> Any:
        from unittest.mock import create_autospec

        from embry0.storage.repositories.verification_runs import VerificationRunsRepository

        async def get(run_id: str) -> dict[str, Any] | None:
            return self.rows.get(run_id)

        async def is_verify_repository_id(github_id: Any, names: Any) -> bool:
            return isinstance(github_id, int) and any(self.kept.get(name) == github_id for name in names)

        repo = create_autospec(VerificationRunsRepository, instance=True)
        repo.get.side_effect = get
        repo.is_verify_repository_id.side_effect = is_verify_repository_id
        return repo


class FakeSettings:
    """A settings store whose snapshot names ``verify`` as a ``workflow_repository`` in a repository's layer."""

    def __init__(self, verify: str = "") -> None:
        self.verify = verify

    async def snapshot(self) -> Any:
        layers = (
            {"repository:acme/backend": {"verification_runs": {"workflow_repository": self.verify}}}
            if self.verify
            else {}
        )
        return SimpleNamespace(data={}, layers=layers)


def _app(*, verify: str = "", engine: FakeEngine | None = None) -> tuple[Any, FakeCases, FakeEngine]:
    @asynccontextmanager
    async def _noop_lifespan(app: Any) -> Any:
        yield

    config = Embry0Config(
        _env_file=None,
        database_url="postgresql://unused",
        auth_dev_mode=True,
        webhook_dev_mode=True,
        github_webhook_secret="",
        watcher_repo="",
    )
    app = create_app(config, lifespan_override=_noop_lifespan)
    app.state.config = config
    app.state.issues_repo = object()
    app.state.issue_executor = object()
    cases, engine = FakeCases(), engine or FakeEngine()
    app.state.healing_cases = cases
    app.state.verification_runs = engine
    app.state.settings = FakeSettings(verify)
    return app, cases, engine


async def _post(app: Any, payload: dict[str, Any], event: str = "workflow_run") -> Any:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        return await client.post(
            "/api/v1/webhook", json=payload, headers={"X-GitHub-Event": event, "X-GitHub-Delivery": "d-1"}
        )


def _verify_run(run_id: str, **over: Any) -> dict[str, Any]:
    """A delivery about a verify workflow's run, named as the example workflow names it."""
    values: dict[str, Any] = {
        "repo": "acme/verify",
        "name": "verify",
        "display_title": f"verify acme/backend@0123abc ({run_id})",
        **over,
    }
    return github_workflow_run(**values)


@pytest.mark.parametrize(
    ("action", "conclusion"), [("requested", None), ("in_progress", None), ("completed", "success")]
)
async def test_a_delivery_wakes_the_waiter_of_the_run_id_its_name_carries(action: str, conclusion: str | None) -> None:
    """7.3: every delivery about the run wakes its waiter, whatever it says; the waiter reads the run itself."""
    app, cases, engine = _app(verify="acme/verify")
    run_id = new_run_id()
    resp = await _post(app, _verify_run(run_id, status=action, conclusion=conclusion))
    assert resp.status_code == 200, resp.text
    assert engine.woken == [run_id], f"the {action} delivery woke {engine.woken}"
    assert cases.opened == []


async def test_a_delivery_naming_no_run_id_wakes_nothing() -> None:
    app, _cases, engine = _app()
    await _post(app, github_workflow_run(conclusion="success"))
    assert engine.woken == []


async def test_a_failing_run_of_a_verify_repository_opens_no_ci_case() -> None:
    """7.3 and 13: a verify workflow failing is a verdict on a target's commit, never a broken default branch: no
    ``ci`` case for any run of a repository a layer names as ``workflow_repository``, its name carrying a run id or
    not (a run someone started by hand)."""
    app, cases, _engine = _app(verify="acme/verify")
    resp = await _post(app, _verify_run(new_run_id()))
    by_hand = await _post(app, github_workflow_run(repo="acme/verify", name="verify"))
    assert cases.opened == [], cases.opened
    assert resp.json().get("reason") == by_hand.json().get("reason") == "verification_run", (
        resp.json(),
        by_hand.json(),
    )


def _row(run_id: str, verify: str = "acme/verify") -> dict[str, Any]:
    """A run's row as the engine keeps it: the request, the verify repository it was dispatched to among it."""
    return {
        "id": run_id,
        "job_id": "job-1",
        "repo": "acme/backend",
        "branch": "embry0/fix",
        "base_branch": "main",
        "head_sha": "0123456789abcdef0123456789abcdef01234567",
        "pr_number": None,
        "report": {
            "request": {
                "repo": "acme/backend",
                "forge": "github",
                "settings": {"command": "bash scripts/gate.sh", "workflow_repository": verify},
            }
        },
    }


async def test_a_failing_run_named_for_a_dispatched_run_id_opens_no_ci_case() -> None:
    """7.3: a run of the verify repository embry0 dispatched a run its name carries to is a verification run's, under
    any of that repository's slugs, though no layer names it now (a layer changed since, or one unread)."""
    run_id = new_run_id()
    app, cases, _engine = _app(engine=FakeEngine(rows={run_id: _row(run_id)}))
    await _post(app, _verify_run(run_id))
    await _post(app, _verify_run(run_id, repo="Acme/Verify"))
    assert cases.opened == [], cases.opened


@pytest.mark.parametrize("verify", ["acme/verify", "acme/other-verify"], ids=["named-by-a-layer", "only-in-the-row"])
async def test_a_target_s_own_ci_quoting_a_run_id_still_opens_its_case(verify: str) -> None:
    """A target's CI run whose title quotes a run id (a fix commit's message: the fix-round guidance names the run)
    is that target's CI: its failure opens a case. A run id excludes a run of its own verify repository only."""
    run_id = new_run_id()
    app, cases, _engine = _app(verify="acme/verify", engine=FakeEngine(rows={run_id: _row(run_id, verify)}))
    resp = await _post(
        app,
        github_workflow_run(
            repo="acme/backend", name="CI", display_title=f"fix: the test verification run {run_id} found"
        ),
    )
    assert len(cases.opened) == 1, f"the target's failing CI opened no case: {resp.json()}"


async def test_a_failing_ci_run_elsewhere_still_opens_its_case() -> None:
    """The exclusion is the verify repository's and embry0's runs only: CI failing on a target's default branch is a
    case, as before, a run id lookalike in another workflow's name included."""
    app, cases, _engine = _app(verify="acme/verify")
    await _post(app, github_workflow_run(repo="acme/backend", display_title=f"CI ({new_run_id()})"))
    assert len(cases.opened) == 1, "a target's failing CI opened no case"


async def test_a_receiver_that_cannot_read_the_settings_keeps_the_ci_case() -> None:
    """Unread, a run is no verification run: the ``ci`` case stands as before, and the failure is logged."""

    class Broken:
        async def snapshot(self) -> Any:
            raise RuntimeError("settings unavailable")

    app, cases, _engine = _app()
    app.state.settings = Broken()
    with structlog.testing.capture_logs() as logs:
        await _post(app, github_workflow_run())
    assert len(cases.opened) == 1
    assert any(e["event"] == "webhook_verification_run_unread" for e in logs), logs


# --- the organization gate: a verify repository is never a job's repository ----------------------------------------


class FakeReposRepo:
    def __init__(self) -> None:
        self.rows: dict[str, dict[str, Any]] = {}

    async def registered_as(self, repo: str) -> str | None:
        return next((r for r in self.rows if r.lower() == repo.lower()), None)

    async def register(self, repo: str, notes: str = "", forge: str = "") -> dict[str, Any]:
        self.rows.setdefault(repo, {"repo": repo})
        return self.rows[repo]


class FakeOrgsRepo:
    async def get(self, owner: str) -> Organization | None:
        return Organization(owner="acme", forge="github", credential_id=None, settings={"auto_register": True})


class FakeFactsRepo:
    def __init__(self) -> None:
        self.notes: list[str] = []

    async def note_webhook_event(self, owner: str, repo: str, **_: Any) -> bool:
        self.notes.append(repo)
        return False


async def test_a_delivery_from_a_verify_repository_never_registers_it() -> None:
    """Section 17: a verify repository is never a job's repository. Under an organization that registers repositories
    from deliveries, the verify workflow's own deliveries would register it, and readiness would then refuse every
    run (section 11); a target's delivery still registers the target."""
    app, _cases, _engine = _app(verify="acme/verify")
    app.state.repos_repo, app.state.organizations_repo = FakeReposRepo(), FakeOrgsRepo()
    app.state.org_repos_repo, app.state.db = FakeFactsRepo(), None
    await _post(app, _verify_run(new_run_id()))
    await _post(app, github_workflow_run(repo="Acme/Verify", name="verify"))
    assert app.state.repos_repo.rows == {} and app.state.org_repos_repo.notes == [], "the verify repository registered"
    await _post(app, github_workflow_run(repo="acme/backend", conclusion="success"))
    assert list(app.state.repos_repo.rows) == ["acme/backend"], app.state.repos_repo.rows


@pytest.fixture
def renamed() -> Iterator[None]:
    """The verify repository renamed: REPO_RENAMES maps its old slug to its new one, as an operator configures it."""
    from embry0.storage import repo_renames

    repo_renames.configure_repo_renames('{"acme/old-verify": "acme/verify"}')
    try:
        yield
    finally:
        repo_renames.configure_repo_renames("")


@pytest.mark.usefixtures("renamed")
@pytest.mark.parametrize(
    ("dispatched_to", "delivered_from"),
    [("acme/old-verify", "acme/verify"), ("acme/verify", "acme/old-verify")],
    ids=["dispatched-before-the-rename", "delivered-under-the-old-name"],
)
async def test_a_dispatched_run_of_the_verify_repository_under_any_rename_spelling_opens_no_case(
    dispatched_to: str, delivered_from: str
) -> None:
    """7.3: the run's verify repository is matched under any of its REPO_RENAMES spellings, not only its letter case."""
    run_id = new_run_id()
    app, cases, _engine = _app(engine=FakeEngine(rows={run_id: _row(run_id, dispatched_to)}))
    resp = await _post(app, _verify_run(run_id, repo=delivered_from))
    assert cases.opened == [], f"a {delivered_from} run dispatched to {dispatched_to} opened a case: {resp.json()}"


@pytest.mark.usefixtures("renamed")
@pytest.mark.parametrize(
    ("named", "delivered_from"),
    [("acme/verify", "acme/old-verify"), ("acme/old-verify", "Acme/Verify")],
    ids=["named-new-delivered-old", "named-old-delivered-new"],
)
async def test_the_verify_repository_is_known_by_name_under_any_rename_spelling(
    named: str, delivered_from: str
) -> None:
    """With no id kept, the name alone: a delivery under another REPO_RENAMES spelling of the name a layer gives is
    the verify repository's. Its failing CI opens no case, and under auto_register it is never registered."""
    app, cases, _engine = _app(verify=named, engine=FakeEngine())
    app.state.repos_repo, app.state.organizations_repo = FakeReposRepo(), FakeOrgsRepo()
    app.state.org_repos_repo, app.state.db = FakeFactsRepo(), None
    resp = await _post(app, github_workflow_run(repo=delivered_from))
    assert cases.opened == [], f"a failing run of {delivered_from}, {named} renamed, opened a case: {resp.json()}"
    assert app.state.repos_repo.rows == {}, f"{delivered_from} was registered: {app.state.repos_repo.rows}"


def _from(payload: dict[str, Any], github_id: int) -> dict[str, Any]:
    payload["repository"]["id"] = github_id
    return payload


async def test_a_failing_run_of_a_renamed_verify_repository_opens_no_ci_case() -> None:
    """S-d: the verify repository renamed (acme/verify, its GitHub id 2 kept, now acme/verify-old) while the settings
    still give the old name: its failing verdicts are still a verify repository's, by the id, and open no case."""
    run_id = new_run_id()
    app, cases, _engine = _app(
        verify="acme/verify", engine=FakeEngine(rows={run_id: _row(run_id)}, kept={"acme/verify": 2})
    )
    resp = await _post(app, _from(_verify_run(run_id, repo="acme/verify-old"), 2))
    assert cases.opened == [], f"a verdict of the renamed verify repository opened a case: {resp.json()}"
    other = await _post(app, _from(github_workflow_run(repo="acme/backend"), 1))
    assert len(cases.opened) == 1, f"a target's failing CI opened no case: {other.json()}"


async def test_a_renamed_verify_repository_is_never_registered_from_a_delivery() -> None:
    """S-d: under an organization that registers repositories from deliveries, a delivery from the renamed verify
    repository registers nothing: it is a verify repository by its kept id, whatever its name now."""
    app, _cases, _engine = _app(verify="acme/verify", engine=FakeEngine(kept={"acme/verify": 2}))
    app.state.repos_repo, app.state.organizations_repo = FakeReposRepo(), FakeOrgsRepo()
    app.state.org_repos_repo, app.state.db = FakeFactsRepo(), None
    await _post(app, _from(github_workflow_run(repo="acme/verify-old", name="verify", conclusion="success"), 2))
    assert app.state.repos_repo.rows == {}, f"the renamed verify repository was registered: {app.state.repos_repo.rows}"
    await _post(app, _from(github_workflow_run(repo="acme/backend", conclusion="success"), 1))
    assert list(app.state.repos_repo.rows) == ["acme/backend"], app.state.repos_repo.rows


async def test_an_id_kept_for_a_name_no_setting_gives_now_is_an_ordinary_repository_s() -> None:
    """S-e: an id kept for a name a setting once gave (a mistyped workflow_repository, corrected; a verify repository
    replaced) is not a verify repository's: its own CI failing opens its case, and auto_register registers it."""
    engine = FakeEngine(kept={"acme/verify": 2, "acme/infra": 5})
    app, cases, _engine = _app(verify="acme/verify", engine=engine)
    app.state.repos_repo, app.state.organizations_repo = FakeReposRepo(), FakeOrgsRepo()
    app.state.org_repos_repo, app.state.db = FakeFactsRepo(), None
    resp = await _post(app, _from(github_workflow_run(repo="acme/infra"), 5))
    assert [c["repo"] for c in cases.opened] == ["acme/infra"], f"its failing CI opened no case: {resp.json()}"
    assert "acme/infra" in app.state.repos_repo.rows, "it was not registered under auto_register"
