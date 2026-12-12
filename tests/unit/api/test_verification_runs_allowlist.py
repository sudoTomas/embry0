"""A repository's verify credential, bound at its owner, is named only to a key that reads the owner as a whole.

On the real app over a real database (:mod:`tests.fixtures.repository_reads`):
``acme/web`` binds no verify credential of its own here, so its verify
credential is its owner's, labelled with ``acme``'s :data:`OWNER_MARK`. The
limited key covers ``acme/web`` and not the rest of ``acme``, so it does not
read the owner's bindings: ``GET /repos/{repo}/-/verification-runs/readiness``
and ``GET /repos/{repo}/-/credentials`` resolve the credential for it and
name it as the deployment's, with no id and no label, as every credential
resolution is shown (``embry0.services.credentials.shown``). A key covering
the owner as a whole, and a key without a list, read it by its label: the
positive control, so a quiet answer is not a credential that never resolved.
"""

from __future__ import annotations

from typing import Any

import pytest

from embry0.api.deps import bust_api_key_cache
from embry0.storage.database import DatabasePool
from embry0.storage.repositories.api_keys import ApiKeysRepository
from tests.fixtures.repository_reads import OWNER_MARK, SIBLING, repository_reads_app
from tests.fixtures.repository_writes import COVERED, MASTER, call

pytestmark = pytest.mark.requires_postgres

#: What a resolution names, to a key that does not read the scope it was resolved at (``credentials.shown``).
DEPLOYMENT_CREDENTIAL = "(the deployment's)"


async def _key(db: DatabasePool, name: str, allowed: list[str]) -> str:
    _row, token = await ApiKeysRepository(db).create(
        name=name, scope="admin", user_id=None, created_by="tests", allowed_repos=allowed
    )
    bust_api_key_cache()
    return token


async def _json(app: Any, url: str, token: str) -> Any:
    response = await call(app, "GET", url, token)
    assert response.status_code == 200, f"GET {url}: {response.status_code} {response.text}"
    return response.json()


async def _unbind_the_repository_s_verify_credential(app: Any) -> None:
    """``acme/web`` keeps its forge and model bindings and loses its own verify one, so its owner's resolves."""
    view = await _json(app, f"/api/v1/repos/{COVERED}/-/credentials", MASTER)
    kept = [{"credential_id": b["credential_id"], "role": b["role"]} for b in view["bindings"] if b["role"] != "verify"]
    assert len(kept) < len(view["bindings"]), "the fixture binds acme/web a verify credential of its own"
    response = await call(app, "PUT", f"/api/v1/repos/{COVERED}/-/credentials", MASTER, {"bindings": kept})
    assert response.status_code == 200, response.text


async def test_the_owner_s_verify_credential_is_named_only_to_a_key_reading_the_owner_as_a_whole(
    db_with_migrations: DatabasePool, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = db_with_migrations
    owner_label = f"{OWNER_MARK['acme']}-verify"
    async with repository_reads_app(db, monkeypatch) as (app, keys, _values):
        await _unbind_the_repository_s_verify_credential(app)
        whole = await _key(db, "whole", [COVERED, SIBLING])
        readers = (("limited", keys.limited), ("whole", whole), ("open", keys.open))
        readiness = {
            name: await _json(app, f"/api/v1/repos/{COVERED}/-/verification-runs/readiness", token)
            for name, token in readers
        }
        credentials = {
            name: (await _json(app, f"/api/v1/repos/{COVERED}/-/credentials", token))["effective"]["verify"]
            for name, token in readers
        }
    for name in ("whole", "open"):
        assert readiness[name]["credential"]["label"] == owner_label, (name, readiness[name])
        assert credentials[name]["label"] == owner_label, (name, credentials[name])
    shown = readiness["limited"]["credential"]
    assert (shown["id"], shown["label"]) == (None, DEPLOYMENT_CREDENTIAL), (
        f"the readiness check names the owner's verify credential to a key that does not read the owner: {shown}"
    )
    assert OWNER_MARK["acme"] not in str(readiness["limited"]), readiness["limited"]
    effective = credentials["limited"]
    assert (effective["id"], effective["label"]) == (None, DEPLOYMENT_CREDENTIAL), (
        f"a repository's credentials name the owner's verify credential to a key that does not read the owner: "
        f"{effective}"
    )
    assert OWNER_MARK["acme"] not in str(effective), effective
