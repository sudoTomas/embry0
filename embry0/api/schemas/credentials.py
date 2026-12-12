"""Request/response shapes for /api/v1/credentials (spec 2026-09-29 §3.8)."""

from __future__ import annotations

import re
from datetime import datetime
from typing import Any, Literal
from urllib.parse import urlparse

from pydantic import BaseModel, ConfigDict, Field, ValidationInfo, field_validator, model_validator

from embry0.api.schemas.repo_preferences import validate_git_author_email

_LABEL = r"^[A-Za-z0-9][A-Za-z0-9._-]*$"
#: A provider's name: the provider catalogue's rule for its providers' names (``embry0.agents.catalogue.Name``).
PROVIDER_NAME = r"^[a-z][a-z0-9_-]{0,39}$"
# A tailnet's name as the tailnet API takes it in a path: "-" (the key's own
# tailnet) or an organization name such as "example.com".
_TAILNET = re.compile(r"^(-|[A-Za-z0-9][A-Za-z0-9._@+-]{0,252})$")


def one_line_secret(v: str) -> str:
    v = v.strip()
    if not v:
        raise ValueError("secret must not be blank")
    # A token goes into an HTTP header: whitespace or a control character in it
    # makes httpx refuse the header, and that error quotes the header value.
    if any(c.isspace() or not c.isprintable() for c in v):
        raise ValueError("secret must not contain whitespace or control characters")
    return v


def _pem_or_stripped_secret(v: str) -> str:
    """A secret, or a PEM text: a Teams app's certificate bundle runs over several lines. Which kind takes a PEM text
    is the route's to check, as only it knows the credential's kind."""
    if "-----BEGIN " in v:
        return v.strip()
    return one_line_secret(v)


def app_secret(v: str) -> str:
    """A ``bot_app`` secret as it is stored: a client secret, or the private key and certificate of a PEM bundle and
    nothing else of it. :class:`ValueError` saying what is wrong, never repeating the secret."""
    from embry0.interactive.teams.credential import parse_app_secret

    parsed = parse_app_secret(v)
    if parsed.client_secret is not None:
        return parsed.client_secret
    return f"{(parsed.private_key_pem or '').strip()}\n{(parsed.certificate_pem or '').strip()}\n"


def _custom_base_url(metadata: dict[str, Any]) -> str:
    """The custom provider's API root (``metadata.base_url``), validated and without a trailing slash.

    http is allowed: a model server on the operator's network rarely has a certificate.
    No userinfo, query or fragment — the URL is stored in the clear and injected as is. Not this
    machine or a link-local address (ADR 0032): every other host is the admin's to trust.
    """
    unknown = sorted(set(metadata) - {"base_url"})
    if unknown:
        raise ValueError(f"custom credential metadata takes only 'base_url', got {unknown}")
    raw = metadata.get("base_url")
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError("a custom credential needs metadata.base_url, the root of its OpenAI-compatible API")
    parsed = urlparse(raw.strip())
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError("metadata.base_url must be an http(s) URL with a host, e.g. http://10.0.0.5:11434/v1")
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ValueError("metadata.base_url must not carry credentials, a query or a fragment")
    from embry0.execution.proxy.server_address import refused_server_host

    refused = refused_server_host(parsed.hostname)
    if refused is not None:
        raise ValueError(f"metadata.base_url may not be a model server: {refused}")
    return raw.strip().rstrip("/")


class CredentialCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # ssh_key opens in a later slice; signing_key is embry0's own, never created by hand.
    kind: Literal["forge_token", "llm_oauth", "llm_api_key", "tailnet_api_key", "bot_app"]
    # github, gitlab or tailscale; or, for an llm_* credential, a provider of the provider catalogue (#173), which
    # names the LLM providers: a provider a release or the deployment adds needs no change here.
    provider: str = Field(pattern=PROVIDER_NAME)
    host: str = ""  # "" means the provider's default host
    label: str = Field(min_length=1, max_length=64, pattern=_LABEL)
    secret: str = Field(min_length=1)
    git_author_name: str | None = None
    git_author_email: str | None = None
    # A bot_app secret (provider teams) is the Teams app's client secret, or a PEM bundle of its unencrypted RSA private
    # key and certificate, which runs over several lines.
    # Non-secret settings stored with the secret. tailnet_api_key takes
    # {"tailnet": "<name>"}, "-" (the key's own tailnet) when omitted; a custom
    # LLM provider's key takes {"base_url": "<OpenAI-compatible API root>"}.
    metadata: dict[str, Any] = Field(default_factory=dict)

    @field_validator("secret")
    @classmethod
    def _secret(cls, v: str, info: ValidationInfo) -> str:
        if info.data.get("kind") == "bot_app":
            return app_secret(v)
        return one_line_secret(v)

    @field_validator("git_author_email")
    @classmethod
    def _email(cls, v: str | None) -> str | None:
        return validate_git_author_email(v)

    @model_validator(mode="after")
    def _kind_matches_provider(self) -> CredentialCreate:
        from embry0.agents.providers import provider_named
        from embry0.services.credentials.providers import llm_provider_refusal, llm_providers
        from embry0.storage.repositories.credentials import NOT_LLM_PROVIDERS

        forge = self.provider in ("github", "gitlab")
        enabled = list(llm_providers())
        # A provider of the catalogue in force, enabled or not; the names that are not LLM providers are not in it.
        named = None if self.provider in NOT_LLM_PROVIDERS else provider_named(self.provider)
        # The chat-completions providers (the OpenAI-compatible family) take an API key only.
        family = named is not None and named.runtime == "chat_completions"
        if self.kind == "forge_token" and not forge:
            raise ValueError("forge_token credentials must use provider github or gitlab")
        if self.kind in ("llm_oauth", "llm_api_key"):
            # The kind first: a provider is told to turn it on only for a kind it takes.
            if family and self.kind != "llm_api_key":
                raise ValueError(f"{self.provider} credentials are llm_api_key: the provider takes an API key only")
            if named is not None and self.provider not in enabled:
                raise ValueError(llm_provider_refusal(self.provider))
            if self.provider not in enabled:
                names = ", ".join(enabled[:-1]) + f" or {enabled[-1]}"
                raise ValueError(
                    f"{self.kind} credentials must use a provider of the provider catalogue this deployment "
                    f"enables: {names}"
                )
        if (self.kind == "tailnet_api_key") != (self.provider == "tailscale"):
            raise ValueError("tailnet_api_key credentials use provider tailscale, and tailscale takes no other kind")
        if (self.kind == "bot_app") != (self.provider == "teams"):
            raise ValueError("bot_app credentials use provider teams, and teams takes no other kind")
        if self.kind == "tailnet_api_key":
            unknown = sorted(set(self.metadata) - {"tailnet"})
            if unknown:
                raise ValueError(f"tailnet_api_key metadata takes only 'tailnet', got {unknown}")
            tailnet = self.metadata.get("tailnet", "-")
            if not isinstance(tailnet, str) or not _TAILNET.fullmatch(tailnet):
                raise ValueError("metadata.tailnet must be '-' or a tailnet name of letters, digits and . _ @ + -")
            self.metadata = {"tailnet": tailnet}
        elif self.provider == "custom":
            self.metadata = {"base_url": _custom_base_url(self.metadata)}
        elif self.metadata:
            raise ValueError("metadata is only accepted for tailnet_api_key and custom credentials")
        # The secret is a JSON refresh payload; the single-line rule rejects it.
        # Device-code login and the importer are the only writers.
        if self.provider == "xai" and self.kind == "llm_oauth":
            raise ValueError(
                "xAI llm_oauth accounts are created by device-code login "
                "(POST /credentials/xai/device-login) or `embry0 credentials import-env`"
            )
        return self


class CredentialUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    label: str | None = Field(default=None, min_length=1, max_length=64, pattern=_LABEL)
    git_author_name: str | None = None
    git_author_email: str | None = None
    status: Literal["ok", "disabled"] | None = None

    @field_validator("git_author_name")
    @classmethod
    def _name(cls, v: str | None) -> str | None:
        # Blank clears, as null does (#440); the email validator does the same.
        return (v.strip() or None) if v is not None else None

    @field_validator("git_author_email")
    @classmethod
    def _email(cls, v: str | None) -> str | None:
        return validate_git_author_email(v)


class CredentialRotate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # One line, or a PEM text for a bot_app credential: the route checks it against the credential's kind.
    secret: str = Field(min_length=1)

    @field_validator("secret")
    @classmethod
    def _secret(cls, v: str) -> str:
        return _pem_or_stripped_secret(v)


class BindingInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    credential_id: str = Field(pattern=r"^cred-[0-9a-f]{12}$")
    role: Literal["forge", "llm", "deploy", "tailnet", "verify"]
    pinned: bool = False
    priority: int = 0


class BindingsSet(BaseModel):
    model_config = ConfigDict(extra="forbid")

    bindings: list[BindingInput]


class ScopedBindingsSet(BindingsSet):
    scope_kind: Literal["owner", "host", "global"]
    scope_value: str = ""


class ImportEnvRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    replace: bool = False


class CredentialOut(BaseModel):
    id: str
    kind: str
    provider: str
    host: str
    label: str
    git_author_name: str | None = None
    git_author_email: str | None = None
    masked_preview: str
    verified_login: str | None = None
    status: str
    status_reason: str | None = None
    quarantined_until: datetime | str | None = None
    binding_count: int = 0
    created_at: datetime | str | None = None
    updated_at: datetime | str | None = None
    rotated_at: datetime | str | None = None
    last_used_at: datetime | str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)


class ResolveOut(BaseModel):
    id: str | None
    label: str
    provider: str
    host: str
    source: str
    trace: list[str]


class XaiDeviceLoginStart(BaseModel):
    """Body of ``POST /credentials/xai/device-login``. The client id is not a request field."""

    model_config = ConfigDict(extra="forbid")

    label: str = Field(min_length=1, max_length=64, pattern=_LABEL)


class XaiDeviceLoginStarted(BaseModel):
    login_id: str
    verification_uri_complete: str
    user_code: str
    expires_at: datetime
    interval: int


class XaiDeviceLoginPoll(BaseModel):
    status: Literal["pending", "expired", "done"]
    credential: CredentialOut | None = None
