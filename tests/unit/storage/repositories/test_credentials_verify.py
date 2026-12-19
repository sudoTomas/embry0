"""The verify credential role (spec 2026-12-10, section 6, migration 165): binding rules and resolution.

A forge token bound with role ``verify``, at a repository or its owner only,
is what embry0 dispatches and reads verification runs with on the verify
repository. It is never guessed: no host, global or environment step serves
one, so a deployment's forge token never acts on a verify repository nobody
bound, and a ``forge`` binding is not a ``verify`` one.
"""

from __future__ import annotations

import pytest
from structlog.testing import capture_logs

from embry0.services.credentials.resolver import CredentialMissingError, CredentialResolver
from embry0.storage.database import DatabasePool
from embry0.storage.repositories.credentials import BindingValidationError, CredentialsRepository

pytestmark = [pytest.mark.requires_postgres]

ENV = {"GITHUB_TOKEN": "env-default-token-value", "GITHUB_TOKEN__ACME": "env-acme-token-value"}


class FakeSecrets:
    async def encrypt(self, plaintext: str) -> str:
        return "enc:" + plaintext

    async def decrypt(self, ciphertext: str) -> str:
        return ciphertext.removeprefix("enc:")


class Config:
    github_token = "config-github-token-value"
    gitlab_token = ""
    gitlab_url = "https://gitlab.example.com"


async def _token(repo: CredentialsRepository, label: str, provider: str = "github") -> str:
    row = await repo.create(
        kind="forge_token",
        provider=provider,
        host="github.com" if provider == "github" else "gitlab.example.com",
        label=label,
        secret_ciphertext=f"enc:secret-of-{label}",
        masked_preview="ghp_****abcd",
        created_by="test",
    )
    return str(row["id"])


def _resolver(repo: CredentialsRepository) -> CredentialResolver:
    return CredentialResolver(repo, FakeSecrets(), Config(), environ=ENV)


async def test_a_forge_token_binds_as_verify_at_a_repository_or_an_owner_only(db_with_migrations: DatabasePool) -> None:
    repo = CredentialsRepository(db_with_migrations)
    token = await _token(repo, "verify-bot")
    for scope_kind, scope_value in (("repo", "acme/backend"), ("owner", "github:acme")):
        bound = await repo.replace_bindings(
            scope_kind, scope_value, [{"credential_id": token, "role": "verify"}], created_by="t"
        )
        assert [(b["role"], b["provider"]) for b in bound] == [("verify", "github")], bound
    for scope_kind, scope_value in (("host", "github.com"), ("global", "")):
        with pytest.raises(BindingValidationError, match="not valid for role 'verify'"):
            await repo.replace_bindings(
                scope_kind, scope_value, [{"credential_id": token, "role": "verify"}], created_by="t"
            )


async def test_only_a_forge_token_of_the_scope_s_forge_takes_the_verify_role(db_with_migrations: DatabasePool) -> None:
    repo = CredentialsRepository(db_with_migrations)
    model = await repo.create(
        kind="llm_api_key",
        provider="anthropic",
        host="api.anthropic.com",
        label="claude",
        secret_ciphertext="enc:x",
        masked_preview="sk-****abcd",
        created_by="test",
    )
    with pytest.raises(BindingValidationError, match="role 'verify' needs"):
        await repo.replace_bindings(
            "repo", "acme/backend", [{"credential_id": model["id"], "role": "verify"}], created_by="t"
        )
    gitlab = await _token(repo, "gl-bot", provider="gitlab")
    with pytest.raises(BindingValidationError, match="owner scope is on forge 'github'"):
        await repo.replace_bindings(
            "owner", "github:acme", [{"credential_id": gitlab, "role": "verify"}], created_by="t"
        )
    with pytest.raises(BindingValidationError, match="repo is on forge 'github'"):
        await repo.replace_bindings(
            "repo", "acme/backend", [{"credential_id": gitlab, "role": "verify"}], created_by="t", repo_forge="github"
        )


async def test_one_token_may_be_a_scope_s_forge_and_verify_credential(db_with_migrations: DatabasePool) -> None:
    repo = CredentialsRepository(db_with_migrations)
    token = await _token(repo, "acme-bot")
    bound = await repo.replace_bindings(
        "owner",
        "github:acme",
        [{"credential_id": token, "role": "forge"}, {"credential_id": token, "role": "verify"}],
        created_by="t",
    )
    assert sorted(b["role"] for b in bound) == ["forge", "verify"], bound


async def test_the_repository_s_verify_binding_wins_then_its_owner_s(db_with_migrations: DatabasePool) -> None:
    repo = CredentialsRepository(db_with_migrations)
    owner, own = await _token(repo, "owner-verify"), await _token(repo, "repo-verify")
    await repo.replace_bindings("owner", "github:acme", [{"credential_id": owner, "role": "verify"}], created_by="t")
    resolver = _resolver(repo)
    found = await resolver.resolve_verify("acme/backend", "github", job_id="job-1")
    assert (found.label, found.secret, found.source) == ("owner-verify", "secret-of-owner-verify", "registry")
    assert found.trace == ("repo:acme/backend -> none", "owner:github:acme -> owner-verify"), found.trace
    await repo.replace_bindings("repo", "acme/backend", [{"credential_id": own, "role": "verify"}], created_by="t")
    assert (await resolver.resolve_verify("Acme/Backend", "github")).label == "repo-verify"
    uses = await repo.uses_for_job("job-1")
    assert [(use["role"], use["credential_label"]) for use in uses] == [("verify", "owner-verify")], uses


async def test_nothing_but_a_verify_binding_serves_a_verify_credential(db_with_migrations: DatabasePool) -> None:
    """The forge credential of the repository, its owner, the host and the global pool, and the environment's
    tokens, all serve a forge resolution; none of them serves a verify one."""
    repo = CredentialsRepository(db_with_migrations)
    for scope_kind, scope_value in (
        ("repo", "acme/backend"),
        ("owner", "github:acme"),
        ("host", "github.com"),
        ("global", ""),
    ):
        token = await _token(repo, f"forge-{scope_kind}")
        await repo.replace_bindings(
            scope_kind, scope_value, [{"credential_id": token, "role": "forge"}], created_by="t"
        )
    resolver = _resolver(repo)
    assert (await resolver.resolve_forge("acme/backend", "github")).label == "forge-repo"
    with capture_logs() as logs, pytest.raises(CredentialMissingError) as missing:
        await resolver.resolve_verify("acme/backend", "github")
    assert missing.value.trace == ("repo:acme/backend -> none", "owner:github:acme -> none"), (
        f"a verify resolution reads the repository's and its owner's verify bindings, nothing else: {missing.value.trace}"
    )
    message = str(missing.value)
    assert message.startswith("no verify credential for 'acme/backend'"), message
    assert message.endswith("; GET /credentials/resolve?repo=acme/backend&role=verify shows why"), message
    assert "forge-" not in message and "GITHUB_TOKEN" not in message, f"the message names no credential: {message}"
    assert [entry.get("role") for entry in logs if entry["event"] == "credential_missing"] == ["verify"], logs


async def test_a_disabled_verify_credential_is_skipped(db_with_migrations: DatabasePool) -> None:
    repo = CredentialsRepository(db_with_migrations)
    own, owner = await _token(repo, "repo-verify"), await _token(repo, "owner-verify")
    await repo.replace_bindings("repo", "acme/backend", [{"credential_id": own, "role": "verify"}], created_by="t")
    await repo.replace_bindings("owner", "github:acme", [{"credential_id": owner, "role": "verify"}], created_by="t")
    await repo.set_status(own, "disabled")
    found = await _resolver(repo).resolve_verify("acme/backend", "github")
    assert found.label == "owner-verify", found
    assert found.trace[0] == "repo:acme/backend -> repo-verify skipped (disabled)", found.trace


class Bare:
    """A deployment with no forge token outside the registry: nothing but a binding can serve a resolution."""

    github_token = ""
    gitlab_token = ""
    gitlab_url = "https://gitlab.example.com"


async def test_a_verify_only_binding_never_serves_a_forge_or_model_resolution(
    db_with_migrations: DatabasePool,
) -> None:
    """The role's boundary the other way: a token bound only with role verify, at the repository and at its owner,
    is never the account a job pushes as nor one it runs a model with. Any lookup that let ``verify`` stand in for
    ``forge`` (a role list in place of one role) would push and open pull requests as the verify token."""
    repo = CredentialsRepository(db_with_migrations)
    token = await _token(repo, "verify-only")
    await repo.replace_bindings("repo", "acme/backend", [{"credential_id": token, "role": "verify"}], created_by="t")
    await repo.replace_bindings("owner", "github:acme", [{"credential_id": token, "role": "verify"}], created_by="t")
    for scope_kind, scope_value in (("repo", "acme/backend"), ("owner", "github:acme")):
        forge = await repo.candidates(scope_kind=scope_kind, scope_value=scope_value, role="forge", provider="github")
        assert forge == [], f"a verify binding at {scope_kind} is a forge candidate: {[r['label'] for r in forge]}"
    resolver = CredentialResolver(repo, FakeSecrets(), Bare(), environ={})
    with pytest.raises(CredentialMissingError) as no_forge:
        await resolver.resolve_forge("acme/backend", "github", job_id="job-1")
    assert "verify-only" not in " ".join(no_forge.value.trace), (
        f"a forge resolution must pass the verify-only token by: {no_forge.value.trace}"
    )
    with pytest.raises(CredentialMissingError) as no_model:
        await resolver.resolve_llm("acme/backend", "anthropic", job_id="job-1")
    assert "verify-only" not in " ".join(no_model.value.trace), no_model.value.trace
    assert await repo.uses_for_job("job-1") == [], "nothing was resolved, so nothing was used"
    assert (await resolver.resolve_verify("acme/backend", "github")).label == "verify-only", "the positive control"


async def test_verify_only_ids_are_the_tokens_every_binding_of_which_is_verify(
    db_with_migrations: DatabasePool,
) -> None:
    """Section 17: discovery leaves these out. A token bound with verify at one scope and forge at another is a forge
    account too, and a token bound nowhere is not verify-only."""
    repo = CredentialsRepository(db_with_migrations)
    only, both, free = [await _token(repo, label) for label in ("verify-only", "verify-and-forge", "unbound")]
    await repo.replace_bindings("repo", "acme/backend", [{"credential_id": only, "role": "verify"}], created_by="t")
    await repo.replace_bindings("owner", "github:acme", [{"credential_id": only, "role": "verify"}], created_by="t")
    await repo.replace_bindings("repo", "acme/web", [{"credential_id": both, "role": "verify"}], created_by="t")
    await repo.replace_bindings("repo", "acme/api", [{"credential_id": both, "role": "forge"}], created_by="t")
    assert await repo.verify_only_ids() == {only}, f"verify-only {only}, verify and forge {both}, unbound {free}"
