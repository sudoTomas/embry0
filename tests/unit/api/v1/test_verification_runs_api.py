"""``GET /repos/{repo}/-/verification-runs/readiness`` and the verify credential on the API (spec 2026-12-10).

A repository nobody registered has no readiness. A registered one is off
until its section has a command, and is checked all the same: the
configuration, its verify credential, then the backend, which this release
runs none of, so nothing reads ready until a backend is wired. A verify
credential is shown on the repository's credentials beside the forge one,
and the dry run resolves it; a forge binding never stands in for one.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterator
from typing import Any

import pytest
from httpx import AsyncClient

from embry0.safety.redaction import known_secret_values, register_known_secrets
from embry0.workflows.verification_runs.backend import Check
from embry0.workflows.verification_runs.fake import FakeBackend, fake_backends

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
    body = (await client.get(READINESS)).json()
    assert _checks(body) == [
        ("configuration", True, None),
        ("credential", True, None),
        ("backend", False, "backend_down"),
    ], f"this release runs no backend, so nothing reads ready: {body}"
    assert body["credential"]["label"] == "verify-bot", body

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
