"""``GET /repos/{repo}/-/verification-runs/readiness`` and the verify credential on the API (spec 2026-12-10).

A repository nobody registered has no readiness. A registered one is off
until its section has a command, and is checked all the same: the
configuration, its verify credential, then the backend's own checks (here
github_workflow's, against a mocked GitHub: no test reaches the network). A
verify credential is shown on the repository's credentials beside the forge one,
and the dry run resolves it; a forge binding never stands in for one.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterator
from typing import Any

import httpx
import pytest
from httpx import AsyncClient

from embry0.safety.redaction import known_secret_values, register_known_secrets
from embry0.storage.database import DatabasePool
from embry0.storage.repositories.api_keys import ApiKeysRepository
from embry0.workflows.verification_runs.backend import Check
from embry0.workflows.verification_runs.fake import FakeBackend, fake_backends
from tests.fixtures.repository_writes import call, repository_writes_app

pytestmark = [pytest.mark.requires_postgres]

REPO = "acme/backend"
READINESS = f"/api/v1/repos/{REPO}/-/verification-runs/readiness"
SECTION = "verification_runs:\n  command: bash scripts/gate.sh\n  workflow_repository: acme/verify\n"


@pytest.fixture(autouse=True)
def _restore_scrub_set() -> Iterator[None]:
    """POST /credentials registers its secret process-wide; put the set back for the modules after this one."""
    before = known_secret_values()
    yield
    register_known_secrets(before, reset=True)


@pytest.fixture
async def client(api_client: AsyncClient) -> AsyncIterator[AsyncClient]:
    await api_client.app.state.repos_repo.register(REPO, forge="github")  # type: ignore[attr-defined]
    yield api_client


async def _token(client: AsyncClient, label: str) -> str:
    made = await client.post(
        "/api/v1/credentials",
        json={"kind": "forge_token", "provider": "github", "label": label, "secret": f"ghp_{label}_0123456789abcdef"},
    )
    assert made.status_code == 201, made.text
    return str(made.json()["id"])


async def _bind(client: AsyncClient, bindings: list[dict[str, Any]]) -> None:
    bound = await client.put(f"/api/v1/repos/{REPO}/-/credentials", json={"bindings": bindings})
    assert bound.status_code == 200, bound.text


async def _configure(client: AsyncClient, text: str = SECTION) -> None:
    written = await client.put(
        f"/api/v1/config/settings?repo={REPO}", content=text, headers={"Content-Type": "application/yaml"}
    )
    assert written.status_code == 200, written.text


def _checks(answer: dict[str, Any]) -> list[tuple[str, bool, str | None]]:
    return [(check["name"], check["ok"], check["reason"]) for check in answer["checks"]]


async def test_a_repository_nobody_registered_has_no_readiness(client: AsyncClient) -> None:
    answer = await client.get("/api/v1/repos/acme/unregistered/-/verification-runs/readiness")
    assert answer.status_code == 404, answer.text


async def test_a_repository_that_wrote_nothing_is_off_and_not_configured(client: AsyncClient) -> None:
    answer = await client.get(READINESS)
    assert answer.status_code == 200, answer.text
    body = answer.json()
    assert (body["enabled"], body["ready"], body["backend"]) == (False, False, "github_workflow"), body
    assert _checks(body) == [("configuration", False, "not_configured")], body


async def test_readiness_follows_the_section_the_credential_and_the_backend(client: AsyncClient) -> None:
    await _configure(client)
    body = (await client.get(READINESS)).json()
    assert body["enabled"] is True and body["ready"] is False, body
    assert _checks(body) == [("configuration", True, None), ("credential", False, "no_verify_credential")], body

    forge = await _token(client, "forge-bot")
    await _bind(client, [{"credential_id": forge, "role": "forge"}])
    body = (await client.get(READINESS)).json()
    assert _checks(body)[-1] == ("credential", False, "no_verify_credential"), (
        f"a forge binding never stands in for a verify one: {body}"
    )

    verify = await _token(client, "verify-bot")
    await _bind(client, [{"credential_id": forge, "role": "forge"}, {"credential_id": verify, "role": "verify"}])
    production = client.app.state.verification_backends  # type: ignore[attr-defined]
    client.app.state.verification_backends = {}  # type: ignore[attr-defined]
    body = (await client.get(READINESS)).json()
    assert _checks(body) == [
        ("configuration", True, None),
        ("credential", True, None),
        ("backend", False, "backend_down"),
    ], f"a process that runs no backend of the section's name reads not ready: {body}"
    assert body["credential"]["label"] == "verify-bot", body

    # The production backend, its GitHub mocked: a public verify repository is refused (section 11).
    asked: list[httpx.Request] = []

    def github(request: httpx.Request) -> httpx.Response:
        asked.append(request)
        if request.url.path == "/repos/acme/verify":
            return httpx.Response(200, json={"id": 2, "private": False, "owner": {"login": "acme", "id": 10}})
        return httpx.Response(404, json={"message": "Not Found"})

    backend = production["github_workflow"]
    backend.http = httpx.AsyncClient(transport=httpx.MockTransport(github))
    client.app.state.verification_backends = production  # type: ignore[attr-defined]
    body = (await client.get(READINESS)).json()
    assert _checks(body)[-1] == ("verify_repository", False, "verify_repository_refused"), body
    assert asked and asked[0].headers["Authorization"].endswith("_verify-bot_0123456789abcdef"), (
        "readiness reads the verify repository with the verify credential"
    )

    client.app.state.verification_backends = fake_backends(  # type: ignore[attr-defined]
        FakeBackend(checks=(Check("workflow", True, "verify.yml takes the inputs"),))
    )
    body = (await client.get(READINESS)).json()
    assert body["ready"] is True and _checks(body)[-1] == ("workflow", True, None), body


async def test_the_repository_s_credentials_show_its_verify_credential(client: AsyncClient) -> None:
    before = (await client.get(f"/api/v1/repos/{REPO}/-/credentials")).json()
    assert "verify" not in before["effective"], f"a repository that resolves no verify credential shows none: {before}"
    missing = await client.get("/api/v1/credentials/resolve", params={"repo": REPO, "role": "verify"})
    assert missing.status_code == 404 and "no verify credential" in missing.text, missing.text

    verify = await _token(client, "verify-bot")
    await _bind(client, [{"credential_id": verify, "role": "verify"}])
    after = (await client.get(f"/api/v1/repos/{REPO}/-/credentials")).json()
    assert after["effective"]["verify"]["label"] == "verify-bot", after
    assert after["effective"]["verify"]["trace"] == [f"repo:{REPO} -> verify-bot"], after
    resolved = await client.get("/api/v1/credentials/resolve", params={"repo": REPO, "role": "verify"})
    assert resolved.status_code == 200 and resolved.json()["label"] == "verify-bot", resolved.text
    assert "ghp_" not in resolved.text and "ghp_" not in str(after), "no answer carries the secret"


async def test_an_owner_binds_a_verify_credential_on_its_forge(client: AsyncClient) -> None:
    verify = await _token(client, "acme-verify")
    bound = await client.put(
        "/api/v1/credentials/bindings",
        json={
            "scope_kind": "owner",
            "scope_value": "github:acme",
            "bindings": [{"credential_id": verify, "role": "verify"}],
        },
    )
    assert bound.status_code == 200, bound.text
    wrong = await client.put(
        "/api/v1/credentials/bindings",
        json={
            "scope_kind": "owner",
            "scope_value": "gitlab:acme",
            "bindings": [{"credential_id": verify, "role": "verify"}],
        },
    )
    assert wrong.status_code == 422 and "is for 'github'" in wrong.text, wrong.text
    host = await client.put(
        "/api/v1/credentials/bindings",
        json={
            "scope_kind": "host",
            "scope_value": "github.com",
            "bindings": [{"credential_id": verify, "role": "verify"}],
        },
    )
    assert host.status_code == 422 and "not valid for role 'verify'" in host.text, host.text
    resolved = await client.get("/api/v1/credentials/resolve", params={"repo": REPO, "role": "verify"})
    assert resolved.json()["label"] == "acme-verify", resolved.text


async def test_readiness_reads_the_latest_status_post_from_the_runs(client: AsyncClient) -> None:
    """Spec section 11: with a status context, the forge credential's right to post comes from the latest post,
    kept on the runs' rows, which the route hands the check."""
    from datetime import UTC, datetime

    from embry0.storage.repositories.verification_runs import NewRun
    from embry0.workflows.verification_runs.backend import new_run_id

    await _configure(client, SECTION + "  status_context: ci/gate\n")
    verify = await _token(client, "verify-bot")
    await _bind(client, [{"credential_id": verify, "role": "verify"}])
    client.app.state.verification_backends = fake_backends(FakeBackend())  # type: ignore[attr-defined]
    engine = client.app.state.verification_runs  # type: ignore[attr-defined]
    engine.backends = client.app.state.verification_backends  # type: ignore[attr-defined]
    db = client.app.state.db  # type: ignore[attr-defined]
    await db.execute("INSERT INTO jobs (job_id, repo, task) VALUES ('job-1', $1, 'fix') ON CONFLICT DO NOTHING", REPO)
    run_id = new_run_id()
    now = datetime.now(UTC)
    await engine.repo.insert(
        NewRun(run_id, "job-1", REPO, "b", "0" * 40, "main", None, "github_workflow", "a" * 64, 0, 1, now, now)
    )
    await engine.repo.note(
        run_id,
        {
            "status_post": {
                "state": "pending",
                "ok": False,
                "http_status": 403,
                "detail": "the forge refused it",
                "at": now.isoformat(),
            }
        },
    )
    body = (await client.get(READINESS)).json()
    assert _checks(body)[-1] == ("status", False, None) and body["ready"] is False, body


async def test_the_verify_repository_itself_takes_no_binding(client: AsyncClient) -> None:
    """Section 17: a repository binding registers its repository, and a verify repository is never a job's. Once a
    layer names it as ``workflow_repository``, binding on it is refused under any spelling, and it stays unregistered;
    the verify credential binds at the repository it verifies, or that repository's owner."""
    verify = await _token(client, "verify-bot")
    bindings = {"bindings": [{"credential_id": verify, "role": "verify"}]}
    await _configure(client)
    for spelled in ("acme/verify", "Acme/Verify"):
        refused = await client.put(f"/api/v1/repos/{spelled}/-/credentials", json=bindings)
        assert refused.status_code == 422 and "verify repository" in refused.text, (spelled, refused.text)
    assert await client.app.state.repos_repo.registered_as("acme/verify") is None, "the verify repository registered"  # type: ignore[attr-defined]
    await _bind(client, bindings["bindings"])  # the repository it verifies takes it


async def test_a_verify_repository_registered_before_a_layer_named_it_takes_no_binding(client: AsyncClient) -> None:
    """The binding path's own refusal: a verify repository registered before a layer named it registers nothing when
    bound (its row exists), so the registry's refusal is never asked; the binding is refused all the same."""
    verify = await _token(client, "verify-bot")
    await client.app.state.repos_repo.register("acme/verify", forge="github")  # type: ignore[attr-defined]
    await _configure(client)
    refused = await client.put(
        "/api/v1/repos/acme/verify/-/credentials", json={"bindings": [{"credential_id": verify, "role": "verify"}]}
    )
    assert refused.status_code == 422 and "verify repository" in refused.text, refused.text
    left = await client.app.state.credentials_repo.bindings_for_scope("repo", "acme/verify")  # type: ignore[attr-defined]
    assert left == [], f"the verify repository was bound: {left}"


async def test_a_verify_repository_s_old_bindings_can_be_cleared(client: AsyncClient) -> None:
    """A binding made on the repository before a layer named it as the verify repository is cleared with an empty
    list, which registers nothing; any other list is refused, and says so."""
    verify = await _token(client, "verify-bot")
    bindings = {"bindings": [{"credential_id": verify, "role": "verify"}]}
    old = await client.put("/api/v1/repos/acme/verify/-/credentials", json=bindings)  # before any layer names it
    assert old.status_code == 200, old.text
    repos = client.app.state.repos_repo  # type: ignore[attr-defined]
    await repos.delete("acme/verify")  # the operator removed it from embry0; its binding stays
    await _configure(client)
    refused = await client.put("/api/v1/repos/acme/verify/-/credentials", json=bindings)
    assert refused.status_code == 422 and "an empty list clears" in refused.text, refused.text
    cleared = await client.put("/api/v1/repos/acme/verify/-/credentials", json={"bindings": []})
    assert cleared.status_code == 200 and cleared.json()["bindings"] == [], cleared.text
    left = await client.app.state.credentials_repo.bindings_for_scope("repo", "acme/verify")  # type: ignore[attr-defined]
    assert left == [], f"the verify repository still holds {left}"
    assert await repos.registered_as("acme/verify") is None, "clearing its bindings registered the verify repository"


async def test_a_verify_repository_is_never_registered_through_the_api_or_a_qa_config(client: AsyncClient) -> None:
    """Section 17: a verify repository is never a job's repository. Once a layer names it, nothing that registers it
    is taken: registering it (POST /repos), and every path that stores a QA config for it, which registers it (the
    QA config write, bootstrap, an onboard job, skipping testing). Another repository still is registered."""
    await _configure(client)
    qa = "version: 2\nqa_required: never\nworkspace_provider:\n  type: npm-workspaces-turbo\n"
    for spelled in ("acme/verify", "Acme/Verify"):
        answers = {
            "POST /repos": await client.post("/api/v1/repos", json={"repo": spelled, "forge": "github"}),
            "PUT qa-config": await client.put(f"/api/v1/repos/{spelled}/-/qa-config", content=qa),
            "POST /repos/bootstrap": await client.post("/api/v1/repos/bootstrap", json={"repo": spelled}),
            "POST /jobs onboard": await client.post("/api/v1/jobs", json={"pipeline": "onboard", "repo": spelled}),
            "POST skip-testing": await client.post(f"/api/v1/repos/{spelled}/-/setup/skip-testing"),
        }
        for path, answer in answers.items():
            assert answer.status_code == 422 and "verify repository" in answer.text, (spelled, path, answer.text)
            assert answer.json().get("error_code") == "ERR_REGISTRATION_REFUSED", (spelled, path, answer.text)
    assert await client.app.state.repos_repo.registered_as("acme/verify") is None  # type: ignore[attr-defined]
    other = await client.post("/api/v1/repos", json={"repo": "acme/other", "forge": "github"})
    assert other.status_code == 201, other.text


async def test_a_verify_repository_set_up_before_a_layer_named_it_takes_no_qa_config(client: AsyncClient) -> None:
    """A repository registered, given a QA config and drafted a setup proposal before a layer named it: once named,
    neither undoing a change to its QA config nor applying the proposal stores one (both write through the QA-config
    store, which refuses it), and what it held is left as it was."""
    from embry0.services.bootstrap import render_starter_qa_yaml

    app = client.app  # type: ignore[attr-defined]
    await app.state.repos_repo.register("acme/verify", forge="github")
    first = "version: 2\nqa_required: never\nworkspace_provider:\n  type: npm-workspaces-turbo\n"
    assert (await client.put("/api/v1/repos/acme/verify/-/qa-config", content=first)).status_code == 200
    second = await client.put("/api/v1/repos/acme/verify/-/qa-config", content=first.replace("never", "always"))
    assert second.status_code == 200, second.text
    revision_id = second.json()["revision_id"]
    stored = await app.state.qa_configs_repo.get("acme/verify")
    proposals = app.state.repo_setup_proposals_repo
    proposal_id = await proposals.create("acme/verify", base_updated_at=stored["updated_at"], created_by="x")
    await proposals.finish(proposal_id, status="pending", proposed_yaml=render_starter_qa_yaml("acme/verify"))
    await _configure(client)
    answers = {
        "undo": await client.post(f"/api/v1/repos/acme/verify/-/history/{revision_id}/undo", json={}),
        "apply": await client.post(f"/api/v1/repos/acme/verify/-/setup/proposal/{proposal_id}/apply", json={}),
    }
    for path, answer in answers.items():
        assert answer.status_code == 422 and "verify repository" in answer.text, (path, answer.text)
        assert answer.json().get("error_code") == "ERR_REGISTRATION_REFUSED", (path, answer.text)
    assert (await app.state.qa_configs_repo.get("acme/verify"))["yaml_text"] == stored["yaml_text"]
    assert (await proposals.get(proposal_id))["status"] == "pending", "the refused apply decided the proposal"


CACHE = f"/api/v1/repos/{REPO}/-/verification-runs/cache"


class _Runner:
    """What the route asks of the local runner."""

    def __init__(self, answer: bool | Exception) -> None:
        self.answer, self.asked = answer, []  # type: ignore[var-annotated]

    async def drop_cache(self, repo: str) -> bool:
        self.asked.append(repo)
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


async def _drop(client: AsyncClient, answer: bool | Exception, path: str = CACHE) -> tuple[int, list[str]]:
    runner = _Runner(answer)
    client.app.state.verification_backends = {"local_runner": runner}  # type: ignore[attr-defined]
    return (await client.delete(path)).status_code, runner.asked


async def _removals(client: AsyncClient) -> int:
    db = client.app.state.db  # type: ignore[attr-defined]
    rows = await db.fetch("SELECT 1 FROM audit_log WHERE action = 'verification_runs.cache_removed'")
    return len(rows)


async def test_an_admin_removes_a_repository_s_cache_and_the_audit_log_says_so(client: AsyncClient) -> None:
    assert await _drop(client, True) == (204, [REPO])
    assert await _removals(client) == 1


async def test_a_cache_in_use_or_out_of_reach_is_not_removed(client: AsyncClient) -> None:
    from embry0.workflows.verification_runs.local_runner.docker_api import DockerError

    assert (await _drop(client, False))[0] == 409, "a cache a run is using"
    assert (await _drop(client, DockerError("no daemon")))[0] == 503
    unregistered = "/api/v1/repos/acme/unregistered/-/verification-runs/cache"
    assert await _drop(client, True, unregistered) == (404, []), "a repository nobody registered"
    client.app.state.verification_backends = {}  # type: ignore[attr-defined]
    assert (await client.delete(CACHE)).status_code == 503
    assert await _removals(client) == 0, "a removal that was not made is in the audit log"


async def test_with_no_verify_daemon_the_cache_route_says_so(client: AsyncClient) -> None:
    answer = await client.delete(CACHE)
    assert answer.status_code == 503 and "VERIFY_RUNNER_DOCKER_HOST" in answer.text, answer.text


async def test_an_operate_key_removes_no_cache(
    db_with_migrations: DatabasePool, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with repository_writes_app(db_with_migrations, monkeypatch) as (app, _keys, _ids):
        await app.state.repos_repo.register(REPO, forge="github")
        runner = _Runner(True)
        app.state.verification_backends = {"local_runner": runner}
        _row, operate = await ApiKeysRepository(app.state.db).create(
            name="operator", scope="operate", user_id=None, created_by="tests"
        )
        refused = await call(app, "DELETE", CACHE, operate)
        assert (refused.status_code, runner.asked) == (403, []), refused.text
