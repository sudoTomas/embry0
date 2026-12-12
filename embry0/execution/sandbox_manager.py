"""Sandbox container lifecycle management via DinD.

Handles: create (persistent container), exec (agent runs), destroy (cleanup).
No customer code on the host — sandbox clones repo internally.
"""

from __future__ import annotations

import asyncio
import hashlib
import ipaddress
import re
import socket
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

import structlog

from embry0.cache.volume_ownership import (
    LABEL_INSTANCE,
    LABEL_JOB_ID,
    LABEL_MANAGED,
    LABEL_SCOPE,
    LABEL_SCOPE_KEY,
    volume_labels,
)
from embry0.execution.auth_provider import env_name_refusal, env_override_refusal, shown_env_key
from embry0.execution.docker_client import PKILL_NOTHING_MATCHED, DockerClient, ObjectGone
from embry0.execution.image_registry import qualify_image
from embry0.execution.profile_isolation import profile_isolation_problems
from embry0.execution.runtime import AgentRuntime, DockerRuntime
from embry0.execution.worker_env import compute_worker_env
from embry0.safety.error_codes import ErrorCode
from embry0.safety.redaction import register_known_secrets, unregister_known_secrets
from embry0.services.credentials.resolver import (
    CredentialMissingError,
    CredentialUnavailableError,
    ResolvedCredential,
)
from embry0.skills.store import SkillMount, SkillStore

if TYPE_CHECKING:
    from embry0.execution.proxy.llm_proxy import Upstream
    from embry0.execution.proxy.manager import ProxyManager

logger = structlog.get_logger(__name__)

# The ID `docker run` prints, which create() keys every enrollment by.
_FULL_CONTAINER_ID = re.compile(r"[0-9a-f]{64}")

# A Maven local repository for the JVM dev sandboxes of one repository. The
# wrapper downloads Maven itself on first use; doing that inside a 15-minute
# agent run leaves no time to compile. The volume lives in the sandbox daemon
# and is created, labelled, before the sandbox mounts it. chown (not chown -R)
# so a later sandbox does not walk a populated cache; it runs in a helper
# container, not in the sandbox (AgentRuntime.chown_volume).
_MAVEN_CACHE_MOUNT = "/home/agent/.m2"
#: Maven caches are named per repository: a distinct prefix from the QA
#: volumes, and a hash of the instance id and the repository, so two
#: repositories never share one ~/.m2.
_MAVEN_VOLUME_PREFIX = "embry0-maven-vol-"
_MAVEN_SCOPE = "maven"
#: The ownership labels, every one of which must match before a cache is mounted.
_OWNERSHIP_LABELS = (LABEL_MANAGED, LABEL_INSTANCE, LABEL_SCOPE, LABEL_SCOPE_KEY, LABEL_JOB_ID)


def _profile_wants_maven_cache(profile: dict[str, Any]) -> bool:
    image = str(profile.get("base_image") or "")
    name = str(profile.get("name") or "")
    return name == "dev-jvm-python" or "dev-jvm-python" in image


def maven_volume_name(instance_id: str | None, scope_key: str) -> str:
    """The Maven cache volume name for ``scope_key`` on this deployment.

    ``<prefix><sha256(instance_id + scope_key)>``: the key (a repository, or
    ``job:<job id>`` for a per-job cache) never appears verbatim, so two keys
    never name one volume.
    """
    digest = hashlib.sha256(f"{instance_id or ''}\x00{scope_key}".encode()).hexdigest()
    return f"{_MAVEN_VOLUME_PREFIX}{digest}"


def _label_mismatches(have: dict[str, str], want: dict[str, str]) -> list[str]:
    """The ownership labels on which a volume differs from the cache we would create; empty means ours.

    Every ownership label we would set must be present and equal, and one we
    would not set must be absent, so a volume for another repository, job,
    instance or scope is never mounted.
    """
    return [key for key in _OWNERSHIP_LABELS if have.get(key) != want.get(key)]


class DockerAccessRegistry(Protocol):
    """Who may have the shared Docker daemon (#522). ``ReposRepository`` in production."""

    async def docker_access(self, repo: str) -> bool: ...


def docker_access_refusal(profile_name: str, repo: str | None) -> str:
    """Why a sandbox that asked for Docker did not get it, and what an admin can do."""
    if not repo:
        return (
            f"sandbox profile {profile_name!r} asks for Docker (dind_enabled), and this sandbox "
            "has no repo to hold a Docker access grant. Pick a profile without DinD."
        )
    return (
        f"sandbox profile {profile_name!r} asks for Docker (dind_enabled), and repo {repo!r} "
        "has not been granted Docker access. That grant lets code from the repo control the "
        "shared Docker daemon, including the credential proxies holding your forge tokens, so "
        f'only an admin can give it: PUT /api/v1/repos/{repo}/-/docker-access {{"enabled": true}}, '
        "or the repo page in the dashboard. Otherwise pick a profile without DinD."
    )


class SandboxInitError(RuntimeError):
    """Sandbox container creation or enrollment failed.

    Carries an ErrorCode so the workflow handler can populate jobs.error_code
    consistently.
    """

    def __init__(self, message: str, *, error_code: object) -> None:
        super().__init__(message)
        self.error_code = error_code


class SandboxReenrollError(SandboxInitError):
    """A paused sandbox could not be re-enrolled with the proxies, but it still exists.

    Transient (a proxy restarting, the daemon busy). The resume leaves the job
    paused with its sandbox rather than failing it and destroying the work.
    """


# RFC-1123-ish hostname for profile extra_hosts keys. Kept local rather than
# imported from api.schemas — the execution layer must not depend on the API
# layer (same rule mirrored in SandboxProfileRequest._validate_extra_hosts).
_HOSTNAME_PATTERN = re.compile(
    r"^[A-Za-z0-9]([A-Za-z0-9-]{0,62}[A-Za-z0-9])?(\.[A-Za-z0-9]([A-Za-z0-9-]{0,62}[A-Za-z0-9])?)*$"
)


def _sanitize_docker_name_component(s: str) -> str:
    """Replace characters invalid in Docker container/network names with '-'.

    Docker requires container/network names to match `[a-zA-Z0-9][a-zA-Z0-9_.-]+`.
    Colons and slashes (legal in embry0 job_ids) are replaced with hyphens.
    """
    return s.replace(":", "-").replace("/", "-")


_DEFAULT_PROFILE: dict[str, Any] = {
    "base_image": "embry0-sandbox:latest",
    "memory": "8g",
    "cpus": "4",
    "pids_limit": 512,
    "read_only_root": False,  # Claude CLI needs writable rootfs for Node.js cache
    "cap_drop": ["ALL"],
    "cap_add": [],
    "security_opt": ["no-new-privileges"],
    "default_network": "sandbox-restricted",
    # sandbox-internet attached so the bundled Claude CLI (claude_max OAuth
    # mode) can reach api.anthropic.com — sandbox-restricted has
    # enable_ip_masquerade=false and blocks all egress, which makes the SDK's
    # initial Claude call hang forever (manifested as "agent timed out" with
    # cost=$0 and no tool_call events). Defense-in-depth still holds: cap_drop
    # ALL, no-new-privileges, Ring-3 PreToolUse hook, no static credentials in
    # env (only the per-job OAuth token + git credential proxy bearer).
    "extra_networks": ["sandbox-internet"],
    "extra_hosts": {},
    "container_timeout_seconds": 7200,
}


class SandboxManager:
    """Manages sandbox container lifecycle for job execution."""

    def __init__(
        self,
        docker: DockerClient,
        *,
        proxy_manager: ProxyManager,
        image_registry: str = "",
        github_token: str = "",
        gitlab_token: str = "",
        gitlab_url: str = "",
        gitlab_ca_pem: str = "",
        credential_resolver: Any | None = None,
        docker_access_registry: DockerAccessRegistry | None = None,
        runtime: AgentRuntime | None = None,
        skill_store: SkillStore | None = None,
        skill_sources_repo: Any | None = None,
        local_models: Callable[[], Awaitable[Any]] | None = None,
        budget: Callable[[], Awaitable[Any]] | None = None,
        instance_id: str | None = None,
    ) -> None:
        self._docker = docker
        # This deployment's identity, stamped on the Maven cache volumes (set
        # after startup resolves storage.instance_id). None turns the
        # per-repository caches off: every JVM sandbox gets a per-job cache.
        self.instance_id = instance_id
        self._warned_no_instance = False
        # #268: production passes the runtime chosen at startup, whose client
        # is ``docker``. Absent, the manager wraps ``docker`` itself.
        self._runtime: AgentRuntime = runtime if runtime is not None else DockerRuntime(docker)
        self._proxy_manager = proxy_manager
        self._image_registry = image_registry
        self._github_token = github_token
        self._gitlab_token = gitlab_token
        self._gitlab_url = gitlab_url
        # Spec 1A §3.2: private CA for a self-managed GitLab. Public material —
        # it rides the exec command line — but never logged.
        self._gitlab_ca_pem = gitlab_ca_pem
        # EMB-29: container_ids whose sandbox got DOCKER-USER egress rules,
        # each with the address the rules are keyed on. destroy() clears them
        # by it after removing the container, which then has no address to
        # read, and tells "must clean rules" (warn on failure) from the
        # ordinary no-rules case (quiet best-effort).
        self._egress_enforced: dict[str, str] = {}
        # Spec 2026-09-29 §3.2: the registry picks the forge account. None
        # keeps the pre-registry env path (github_tokens/gitlab_tokens).
        self._credential_resolver = credential_resolver
        self._forge_credentials: dict[str, ResolvedCredential] = {}
        self._llm_credentials: dict[str, dict[str, ResolvedCredential]] = {}
        # #39: the bearers each container was enrolled with, registered as
        # scrub targets until destroy() revokes them. Without the release the
        # process-wide scrub list grows by one value per sandbox, forever.
        self._bearers: dict[str, set[str]] = {}
        # #522: a profile's dind_enabled only asks for the shared daemon; this
        # says which repos an admin let have it. None grants nobody — a
        # manager built without it fails closed, never open.
        self._docker_access_registry = docker_access_registry
        # #554: the isolation chain is one per bridge, shared by every
        # sandbox; rewrites from concurrent creates go one at a time.
        self._isolation_lock = asyncio.Lock()
        # Spec 3.3: the skill sources each sandbox gets, read-only. Either one
        # absent mounts nothing. What create mounted is kept per container id
        # (the id the node holds), so a run reports that, not a newer manifest.
        self._skill_store = skill_store
        self._skill_sources_repo = skill_sources_repo
        self._skill_mounts_by_container: dict[str, list[SkillMount]] = {}
        # The mounts of every create between resolving them and `docker run`
        # returning: the daemon does not list that container yet, so
        # gc_skill_trees must not take its trees for unmounted.
        self._skill_mounts_creating: list[list[SkillMount]] = []
        # The local model's context window, when the operator set one; the
        # chat-completions executor asks the server otherwise.
        # The settings document's local_models: the request cap and timeout a sandbox is enrolled with. None: the
        # section's defaults (a unit test; production passes a reader of the document).
        self._local_models = local_models
        # The settings document's budget: whether the metering proxies refuse the sandbox's calls outside a run
        # (refuse_calls_outside_runs). None: the section's default (a unit test; production passes a reader).
        self._budget = budget

    @property
    def runtime(self) -> AgentRuntime:
        """The container runtime this manager's sandboxes run on."""
        return self._runtime

    async def ensure_isolation(self) -> list[str]:
        """Write the sandbox-to-sandbox isolation chain for the running proxies (#554).

        One chain covers every sandbox on ``sandbox-restricted``: a new
        connection on that bridge passes only when it is addressed to a
        proxy. Called at startup once the proxies are up, before a sandbox
        is handed to a job, and when a paused sandbox is re-enrolled, since
        the proxies' addresses change when they are recreated. Returns the
        allowed proxy addresses; raises ``IsolationError`` when the chain
        cannot be written and verified.
        """
        # A stand-in proxy manager without the list gets an empty one, and
        # ensure() refuses a chain with no proxy: closed, not skipped.
        launched = getattr(self._proxy_manager, "launched_proxies", None)
        proxies = list(launched()) if callable(launched) else []
        async with self._isolation_lock:
            return await self._runtime.ensure_isolation(proxies)

    async def refresh_proxy_policy(self) -> None:
        """Rewrite every rule that names a proxy address, for the proxies running now (#568).

        The proxies are recreated at every orchestrator start (and when one
        is found stopped), and Docker may give them new addresses. Two rule
        sets name those addresses, both shared by every sandbox: the egress
        exceptions on ``sandbox-internet`` and the isolation chain on
        ``sandbox-restricted``. Egress first, so the isolation jump that
        ``ensure_isolation`` moves to the top stays above any sandbox rule
        the egress refresh re-inserts. Raises when either cannot be written.
        """
        internet = getattr(self._proxy_manager, "internet_proxies", None)
        launched = getattr(self._proxy_manager, "launched_proxies", None)
        async with self._isolation_lock:
            await self._runtime.refresh_egress(list(internet()) if callable(internet) else [])
            await self._runtime.ensure_isolation(list(launched()) if callable(launched) else [])

    async def _docker_access_granted(self, profile: dict[str, Any], repo: str | None, job_id: str) -> bool:
        """Whether this sandbox gets the shared Docker daemon (#522).

        The daemon runs every credential proxy and every other job's sandbox,
        so its client certs are root on the Docker host. A profile can only
        ask for them; the repo must hold an admin's grant. A profile that asks
        for a repo without the grant fails the sandbox before anything exists,
        rather than starting one whose `docker compose` breaks mid-run.
        """
        if not profile.get("dind_enabled", False):
            return False
        profile_name = str(profile.get("name") or "(unnamed profile)")
        # #268: a runtime that never hands a sandbox its daemon refuses before
        # any grant is read, so no grant can open it.
        if not self._runtime.sandbox_docker_access:
            logger.warning(
                "sandbox_docker_access_refused_by_runtime",
                job_id=job_id,
                repo=repo,
                profile=profile_name,
                runtime=self._runtime.kind,
            )
            raise SandboxInitError(
                f"sandbox profile {profile_name!r} asks for a Docker daemon (dind_enabled), and the "
                f"{self._runtime.kind!r} sandbox runtime never gives a sandbox one. Use a profile "
                "without dind_enabled (QA: mode: process), or run this deployment with AGENT_RUNTIME=dind.",
                error_code=ErrorCode.INCOHERENT_CONFIG,
            )
        granted = False
        if repo and self._docker_access_registry is not None:
            try:
                # `is True`: only a real grant opens the daemon, never a truthy stand-in.
                granted = (await self._docker_access_registry.docker_access(repo)) is True
            except Exception as exc:  # noqa: BLE001 — an unreadable grant fails closed, with its own cause
                raise SandboxInitError(
                    f"could not read Docker access for repo {repo!r}: {exc}",
                    error_code=ErrorCode.SANDBOX_INIT,
                ) from exc
        if not granted:
            logger.warning(
                "sandbox_docker_access_refused",
                job_id=job_id,
                repo=repo,
                profile=profile_name,
                registry_wired=self._docker_access_registry is not None,
            )
            raise SandboxInitError(
                docker_access_refusal(profile_name, repo),
                error_code=ErrorCode.INCOHERENT_CONFIG,
            )
        return True

    def _refuse_weakened_isolation(self, profile: dict[str, Any], job_id: str) -> None:
        """Refuse a profile whose isolation fields are not the safe defaults (#553).

        Capabilities, ``security_opt``, the image's registry and the extra
        networks are the same class of power as the shared Docker daemon, which
        takes an admin grant (#522). A profile cannot ask for them at all.
        """
        problems = profile_isolation_problems(profile, self._image_registry)
        if not problems:
            return
        profile_name = str(profile.get("name") or "(unnamed profile)")
        logger.warning("sandbox_profile_isolation_refused", job_id=job_id, profile=profile_name, problems=problems)
        raise SandboxInitError(
            f"sandbox profile {profile_name!r} would weaken sandbox isolation: {'; '.join(problems)}",
            error_code=ErrorCode.INCOHERENT_CONFIG,
        )

    def last_forge_credential(self, container_id: str) -> ResolvedCredential | None:
        """The account this container was enrolled as (spec §3.3 reads its author fields)."""
        return self._forge_credentials.get(container_id)

    def last_llm_credentials(self, container_id: str) -> dict[str, ResolvedCredential]:
        """The LLM accounts injected into this container, keyed by provider."""
        return dict(self._llm_credentials.get(container_id, {}))

    async def _resolve_forge_credential(
        self, repo: str | None, forge: str, job_id: str
    ) -> tuple[str, str | None, str | None, ResolvedCredential | None]:
        """(token, git_host, git_username, resolved). Env path when no resolver is wired.

        Raises CredentialUnavailableError when a pinned account is disabled or
        quarantined; the caller turns that into a job failure.
        """
        if self._credential_resolver is None or not repo:
            host, user = self._git_identity(forge)
            return self._resolve_token_for_repo(repo, forge), host, user, None
        try:
            resolved = await self._credential_resolver.resolve_forge(repo, forge, job_id=job_id)
        except CredentialMissingError as exc:
            # No payload: the proxy falls back to whatever it was launched with.
            logger.warning("sandbox_credential_missing", repo=repo, forge=forge, error=str(exc)[:200])
            host, user = self._git_identity(forge)
            return "", host, user, None
        if forge == "gitlab":
            return resolved.secret, resolved.host, "oauth2", resolved
        # GitHub: (None, None) so the proxy applies its own default identity.
        return resolved.secret, None, None, resolved

    def _resolve_token_for_repo(self, repo: str | None, forge: str = "github") -> str:
        if forge == "gitlab":
            from embry0.execution.gitlab_tokens import resolve_for_repo as resolve_gitlab

            return resolve_gitlab(repo, self._gitlab_token)
        from embry0.execution.github_tokens import resolve_for_repo

        return resolve_for_repo(repo, self._github_token)

    def _git_upstream(self, forge: str) -> str:
        """The forge base URL the git-proxy forwards to: the sandbox's own clone origin."""
        from embry0.workspace_init.git import clone_origin

        return clone_origin(forge, self._gitlab_url)

    def _git_identity(self, forge: str) -> tuple[str | None, str | None]:
        """(host, username) to enrol for ``forge``.

        Returns (None, None) for GitHub so the proxy applies its own default —
        keeping every pre-#166 sandbox byte-identical rather than relying on
        this method to reproduce it.
        """
        if forge != "gitlab":
            return None, None
        from urllib.parse import urlparse

        host = urlparse(self._gitlab_url).hostname if self._gitlab_url else None
        return (host or "gitlab.com"), "oauth2"

    @staticmethod
    def _inject_llm_env(
        env: dict[str, str],
        resolved: dict[str, ResolvedCredential],
        *,
        local_proxy_url: str = "",
    ) -> str | None:
        """Apply the injection table. Returns the xAI oauth credential id, if any.

        The custom provider is reached through the llm-proxy at
        ``local_proxy_url`` (ADR 0032): the sandbox gets the proxy as its base
        URL and the flag that it authenticates with its bearer file, and
        neither the credential's key nor its server's address, ever. Every
        other chat-completions provider is reached through the proxy too (ADR
        0033), by the path its run's record names: its key goes to the proxy
        with the sandbox's enrollment (``_provider_servers``), never into the
        env.
        """
        xai_credential_id: str | None = None
        for provider, cred in resolved.items():
            if provider == "anthropic" and cred.kind == "llm_oauth":
                env["CLAUDE_CODE_OAUTH_TOKEN"] = cred.secret
                env.pop("ANTHROPIC_API_KEY", None)
            elif provider == "anthropic" and cred.kind == "llm_api_key":
                env["ANTHROPIC_API_KEY"] = cred.secret
                env.pop("CLAUDE_CODE_OAUTH_TOKEN", None)
            elif provider == "xai" and cred.kind == "llm_api_key":
                env["XAI_API_KEY"] = cred.secret
            elif provider == "xai" and cred.kind == "llm_oauth":
                env.pop("XAI_API_KEY", None)
                xai_credential_id = cred.id or None
            elif provider == "custom" and local_proxy_url:
                # The custom provider's root is the proxy's, under the reserved EMBRY0_LLM_ names the
                # chat-completions executor reads. No other chat-completions provider puts anything in the env.
                from embry0.agents.providers import provider_named
                from embry0.sandbox.local_llm_token import LOCAL_LLM_PROXY_FLAG

                catalog = provider_named(provider)
                if catalog is not None:
                    env[catalog.sandbox_base_url_env] = f"{local_proxy_url.rstrip('/')}/v1"
                    env[LOCAL_LLM_PROXY_FLAG] = "true"
        return xai_credential_id

    def _no_llm_proxy(self, provider: str) -> SandboxInitError:
        """The refusal of a job whose provider is reached through the llm-proxy while it is not running."""
        held = getattr(self._proxy_manager, "llm_proxy_held", "")
        return SandboxInitError(
            f"the {provider} provider is reached through the llm-proxy, which is not running"
            + (f" ({held})" if isinstance(held, str) and held else ""),
            error_code=ErrorCode.SANDBOX_INIT,
        )

    async def _provider_servers(self, resolved: dict[str, ResolvedCredential]) -> dict[str, Upstream]:
        """The server of each chat-completions provider other than custom the job resolved, which the sandbox is
        enrolled with at the llm-proxy (ADR 0033): the credential's id, the provider's API root (the catalogue's), the
        credential's key, and the address the root's host resolves to here, checked, which the proxy connects to
        (``server_address``). Empty when the job resolved none. Each key is scrubbed by its value from then on.

        Raises :class:`SandboxInitError` when one cannot be reached: the proxy is not running, or the provider's root
        resolves to nothing, or to this machine or link-local. No sandbox holds the key, so such a job does not
        start.
        """
        from embry0.agents.providers import proxied_chat_provider
        from embry0.execution.proxy.llm_proxy import Upstream
        from embry0.execution.proxy.server_address import RefusedServer, UnresolvedServer, pin_server

        servers: dict[str, Upstream] = {}
        for provider, cred in sorted(resolved.items()):
            catalog = proxied_chat_provider(provider)
            if catalog is None or cred.kind != "llm_api_key":
                continue
            if not self._llm_proxy_url():
                raise self._no_llm_proxy(provider)
            root = catalog.openai_base_url.strip()
            try:
                # A lookup, off the event loop.
                pinned = await asyncio.to_thread(pin_server, root)
            except (RefusedServer, UnresolvedServer) as exc:
                raise SandboxInitError(
                    f"the {provider} provider's API root is not reached from here: {exc}",
                    error_code=ErrorCode.SANDBOX_INIT,
                ) from exc
            register_known_secrets([cred.secret])
            servers[provider] = Upstream(
                credential_id=cred.id or "", root=root, api_key=cred.secret, address=pinned.address
            )
        return servers

    async def _local_server(self, resolved: dict[str, ResolvedCredential]) -> Upstream | None:
        """The model server a sandbox on the custom provider is enrolled with at the llm-proxy: its
        credential's id, API root and key, and the address its host resolves to here, every one checked, which
        the proxy connects to (ADR 0032, ``server_address``). None when the job resolved no custom credential.

        Raises :class:`SandboxInitError` when it cannot be reached: the proxy is not running, the credential names
        no API root, or its host is, or resolves to, this machine or link-local, or to nothing. No route around the
        proxy exists, so such a job does not start.
        """
        from embry0.execution.proxy.llm_proxy import Upstream

        cred = resolved.get("custom")
        if cred is None:
            return None
        if not self._llm_proxy_url():
            raise self._no_llm_proxy("custom")
        root = str(cred.metadata.get("base_url") or "").strip()
        if not root:
            raise SandboxInitError(
                f"the custom credential '{cred.label}' names no server: its metadata has no base_url",
                error_code=ErrorCode.CREDENTIAL_UNAVAILABLE,
            )
        from embry0.execution.proxy.server_address import RefusedServer, UnresolvedServer, pin_server

        try:
            # A lookup, off the event loop.
            pinned = await asyncio.to_thread(pin_server, root)
        except (RefusedServer, UnresolvedServer) as exc:
            raise SandboxInitError(
                f"the custom credential '{cred.label}' names a server embry0 does not reach: {exc}",
                error_code=ErrorCode.CREDENTIAL_UNAVAILABLE,
            ) from exc
        register_known_secrets([cred.secret])
        return Upstream(credential_id=cred.id or "", root=root, api_key=cred.secret, address=pinned.address)

    async def _refuse_calls_outside_runs(self) -> bool:
        """Whether the metering proxies refuse the sandbox's model calls outside a declared run: the settings
        document's ``budget.refuse_calls_outside_runs``, read now (its default without a reader)."""
        if self._budget is not None:
            return bool((await self._budget()).refuse_calls_outside_runs)
        from embry0.settings.sections.budget import BUDGET

        return BUDGET.model().refuse_calls_outside_runs

    async def _server_kwargs(self, local_server: Any, provider_servers: dict[str, Any] | None = None) -> dict[str, Any]:
        """``local_llm``, ``provider_servers`` and the sandbox's ``limits`` for ``enroll_sandbox`` when the sandbox
        has a server at the llm-proxy; nothing otherwise, so a proxy manager that predates them is called as before.
        The limits are the settings document's ``local_models``, read now (its defaults without a reader), and hold
        at every server the sandbox is enrolled for."""
        if local_server is None and not provider_servers:
            return {}
        from embry0.execution.proxy.llm_proxy import Limits

        if self._local_models is not None:
            section = await self._local_models()
        else:
            from embry0.settings.sections.local_models import LOCAL_MODELS

            section = LOCAL_MODELS.model()
        limits = Limits(
            max_request_bytes=section.max_request_bytes, timeout_seconds=float(section.request_timeout_seconds)
        )
        kwargs: dict[str, Any] = {"limits": limits}
        if local_server is not None:
            kwargs["local_llm"] = local_server
        if provider_servers:
            kwargs["provider_servers"] = dict(provider_servers)
        return kwargs

    async def _install_ca_bundle(self, container_id: str) -> None:
        """Merge the private CA into the container's trust store (spec 1A §3.2).

        The PEM goes base64 on the command line rather than raw on stdin: the
        raw form needs a heredoc whose quoting is a standing footgun, and the
        PEM is public material — the secret-on-argv objection that applies to
        tokens does not apply here. ``embry0-trust-ca`` still reads it on
        stdin, which is where it validates the input.
        """
        import base64
        import shlex

        encoded = base64.b64encode(self._gitlab_ca_pem.encode()).decode()
        script = f"set -euo pipefail; printf %s {shlex.quote(encoded)} | base64 -d | embry0-trust-ca"
        await self._docker.run_cmd(
            self._docker.build_exec_cmd(container_id, ["bash", "-c", script]),
            timeout=30,
        )

    async def _resolve_maven_volume(self, repo: str | None, job_id: str) -> str | None:
        """The Maven cache volume to mount, created and labelled first when missing; None mounts none.

        A repository's JVM sandboxes share its cache, a volume labelled for
        that repository on this deployment. A sandbox with no repository, a
        deployment with no instance id (a shared cache must be provably this
        deployment's), or a repository cache whose labels are not ours gets a
        per-job cache instead, labelled as the job's per-job volume so the
        job's volume cleanup and the reaper remove it with the job. A cache
        that cannot be created, or a per-job one whose labels are not the
        job's, is not mounted at all: the sandbox runs with no cache.
        """
        if repo and self.instance_id:
            name = maven_volume_name(self.instance_id, repo)
            if await self._labelled_volume(name, volume_labels(_MAVEN_SCOPE, repo, instance_id=self.instance_id)):
                return name
        elif repo and not self._warned_no_instance:
            self._warned_no_instance = True
            logger.warning(
                "maven_cache_per_repo_unavailable",
                reason="no_instance_id",
                note="this deployment's instance id is unresolved: each JVM sandbox gets a per-job Maven cache",
            )

        fallback = maven_volume_name(self.instance_id, f"job:{job_id}")
        if await self._labelled_volume(fallback, volume_labels("per-job", job_id, instance_id=self.instance_id)):
            return fallback
        logger.warning("maven_cache_not_mounted", job_id=job_id, name=fallback)
        return None

    async def _labelled_volume(self, name: str, want: dict[str, str]) -> bool:
        """Whether ``name`` may be mounted: it exists with exactly ``want``'s ownership labels, or was just created with them.

        Never lets the daemon create a volume at mount time: a volume is
        created here, labelled, or it is not mounted.
        """
        try:
            if name in await self._runtime.list_volumes(name=name, timeout=10):
                summaries = await self._runtime.inspect_volumes([name], timeout=10)
                labels = next((dict(s.labels) for s in summaries if s.name == name), {})
                mismatched = _label_mismatches(labels, want)
                if mismatched:
                    logger.warning(
                        "maven_cache_label_mismatch",
                        name=name,
                        scope=want.get(LABEL_SCOPE),
                        mismatched=mismatched,
                        action="not mounted",
                    )
                    return False
                return True
            await self._runtime.create_volume(name, labels=want, timeout=10)
            return True
        except Exception as exc:  # noqa: BLE001 — no cache rather than a failed sandbox
            logger.warning("maven_cache_resolve_failed", name=name, error=str(exc)[:300])
            return False

    async def create(
        self,
        job_id: str,
        profile: dict[str, Any] | None = None,
        env: dict[str, str] | None = None,
        volumes: list[tuple[str, str]] | None = None,
        tmpfs_mounts: list[str] | None = None,
        repo: str | None = None,
        forge: str = "github",
        egress_allowlist: list[str] | None = None,
        llm_providers: Iterable[str] = (),
        parent_job_id: str | None = None,
        git_push: bool = False,
        git_push_branches: Sequence[str] = (),
    ) -> tuple[str, str]:
        """Create a persistent sandbox container. Returns (container_id, sandbox_token).

        ``git_push`` lets the sandbox push to ``repo`` through the git-proxy
        (#521). Only a sandbox whose job pushes a branch asks for it; every
        other sandbox can clone and fetch ``repo`` and nothing more. Its pushes
        may create or update only ``git_push_branches`` (#559).

        ``volumes`` is an optional list of ``(volume_name, mount_point)`` pairs.
        Each pair is translated to a ``--mount type=volume,source=<vol>,target=<mp>``
        flag on the underlying ``docker run`` command.  Pass ``None`` (the default)
        to skip volume mounts entirely, preserving backward-compatible behaviour.

        Phase-2 usage: the shared-volume cache layer passes the pre-warmed
        ``node_modules`` volume here so it is available at ``/workspace`` when
        the sandbox starts.

        ``tmpfs_mounts`` overlays an in-memory tmpfs at each listed in-container
        path. Used by the multi-app QA fan-out: when the same shared volume is
        mounted into 14 sibling sub-task sandboxes, ``/workspace/.qa/`` would
        otherwise be the SAME physical directory across all of them and the
        last sub-task to write ``result.json`` would clobber every other
        sub-task's result. Mounting ``/workspace/.qa`` as a per-container
        tmpfs isolates the per-sub-task ephemeral state (job.json, result.json,
        screenshots) without sacrificing the shared read-cache for ``node_modules``
        and the cloned repo tree.
        """
        p = {**_DEFAULT_PROFILE, **(profile or {})}
        name = f"sandbox-{_sanitize_docker_name_component(job_id)}"

        # #553: before anything exists. The API refuses these values on write;
        # this catches a row stored before that check or written around it.
        self._refuse_weakened_isolation(p, job_id)

        # #268: the OCI runtime a profile names, before anything exists.
        oci_refusal = self._runtime.oci_runtime_refusal(str(p.get("runtime") or ""))
        if oci_refusal is not None:
            logger.warning(
                "sandbox_oci_runtime_refused",
                job_id=job_id,
                profile=str(p.get("name") or "(unnamed profile)"),
                runtime=p.get("runtime"),
                sandbox_runtime=self._runtime.kind,
            )
            raise SandboxInitError(oci_refusal, error_code=ErrorCode.INCOHERENT_CONFIG)

        # #522: decided first, so a refused profile allocates nothing.
        dind_enabled = await self._docker_access_granted(p, repo, job_id)

        # Resolve the forge account before anything exists: a pinned account
        # that is disabled or quarantined must fail the job with no container
        # to roll back.
        try:
            resolved_token, git_host, git_username, resolved_cred = await self._resolve_forge_credential(
                repo, forge, job_id
            )
        except CredentialUnavailableError as exc:
            raise SandboxInitError(str(exc), error_code=ErrorCode.CREDENTIAL_UNAVAILABLE) from exc

        # Inject credentials into sandbox env
        env = dict(env) if env else {}
        providers = tuple(llm_providers)
        llm_resolved: dict[str, ResolvedCredential] = {}
        xai_credential_id: str | None = None
        local_proxy_url = self._llm_proxy_url()
        if self._credential_resolver is not None and providers:
            # A pinned account that cannot run fails before any container exists.
            try:
                llm_resolved = dict(
                    await self._credential_resolver.resolve_llm_for_job(
                        repo or "",
                        providers,
                        job_id=job_id,
                        parent_job_id=parent_job_id,
                    )
                )
            except CredentialUnavailableError as exc:
                raise SandboxInitError(str(exc), error_code=ErrorCode.CREDENTIAL_UNAVAILABLE) from exc
            except CredentialMissingError as exc:
                raise SandboxInitError(str(exc), error_code=ErrorCode.CREDENTIAL_MISSING) from exc
            xai_credential_id = self._inject_llm_env(
                env,
                llm_resolved,
                local_proxy_url=local_proxy_url,
            )
        # The servers a sandbox reaches through the llm-proxy, worked out before any container exists: a job whose
        # server cannot be reached fails here. The custom provider's (ADR 0032), and every other chat-completions
        # provider's (ADR 0033).
        local_server = await self._local_server(llm_resolved)
        provider_servers = await self._provider_servers(llm_resolved)

        # Spec 1A §3.2: point every in-sandbox TLS client at the merged CA
        # bundle _install_ca_bundle writes just after the container starts.
        # Must be set here, before build_run_cmd — a container's env cannot be
        # changed afterwards, and the clone may be the very first command.
        # Assignment, not setdefault: these keys are reserved (auth_provider).
        if forge == "gitlab" and self._gitlab_ca_pem:
            from embry0.execution.tls import sandbox_ca_env

            env.update(sandbox_ca_env())

        # Provider API keys arrive only through resolve_llm (above). The
        # orchestrator-env copy used to live here; an undeclared set copies
        # nothing. XAI_DIRECT_EXECUTOR is still an orchestrator switch.
        import os as _os

        # EMB-45: the direct-xAI executor points its Anthropic SDK client at the
        # xai-proxy (which injects the rotating SuperGrok bearer at egress). The URL
        # is stable; the per-sandbox bearer is delivered post-create alongside the
        # git's proxy config. Reserved key — user env can never set it.
        _xai_proxy_url = getattr(self._proxy_manager, "xai_proxy_url", "")
        if _xai_proxy_url:
            env["EMBRY0_XAI_PROXY_URL"] = _xai_proxy_url
            # EMB-46: opt-in fallback switch — routes grok to the CLI-free
            # DirectXaiExecutor instead of the default SDK-over-proxy path.
            # Orchestrator-env driven (XAI_DIRECT_EXECUTOR=true in .env),
            # reserved key at the sandbox boundary.
            if _os.environ.get("XAI_DIRECT_EXECUTOR", "").lower() in ("1", "true", "yes"):
                env["EMBRY0_XAI_DIRECT_EXECUTOR"] = "true"

        # Merge profile-level env_defaults (stored in DB but previously
        # never wired into the env passed to create).  Use setdefault so
        # caller-provided values win — env_defaults are profile baselines.
        # Reserved keys/prefixes are dropped: profiles must not become an
        # unfiltered env-injection path (same defense-in-depth the user
        # env-var path gets in _filter_user_env_for_sandbox). So is a key
        # that is not a variable name, which the API refuses but a row
        # stored before that check, or written around the API, can carry.
        for key, value in (p.get("env_defaults") or {}).items():
            name_refusal = env_name_refusal(key)
            if name_refusal is not None:
                shown, cut = shown_env_key(key)
                logger.warning(
                    "profile_env_default_invalid_name_dropped", key=shown, key_cut_at_equals=cut, reason=name_refusal
                )
                continue
            # The same case-insensitive check the env API applies (auth_provider).
            refusal = env_override_refusal(key, value)
            if refusal is not None:
                logger.warning("profile_env_default_reserved_key_dropped", key=key, reason=refusal)
                continue
            env.setdefault(key, value)

        # Inject worker-cap env vars derived from the container CPU limit.
        # Node.js os.cpus() returns the HOST cpu count (not the container
        # cgroup quota), so build tools that size worker pools from
        # os.cpus().length (Next.js, webpack, jest, …) spawn far more
        # workers than the sandbox's pids/memory limits allow — resulting
        # in EAGAIN on fork/pthread_create.  Cap them to the profile's
        # --cpus value.  setdefault lets user-provided overrides win.
        for key, value in compute_worker_env(p["cpus"]).items():
            env.setdefault(key, value)

        # DinD: when the profile asks AND the repo holds the admin grant
        # (dind_enabled above, #522), bind-mount /certs/client RO into the
        # sandbox and set DOCKER_HOST/TLS env vars so the Docker CLI inside the
        # sandbox can talk to tcp://dind:2376. The sandbox must also be on a
        # network that can reach the DinD daemon — that's what `extra_networks`
        # (typically ["backend"]) is for, and we connect those networks after
        # container create below.
        #
        # NOTE: this is a BIND-MOUNT (leading "/"), not a named volume. We are
        # asking DinD's daemon to spawn a container, and DinD interprets volume
        # sources in ITS OWN namespace. A name like "dind-certs-client" would
        # be interpreted as a DinD-internal volume (which doesn't exist) and
        # silently created empty — the sandbox would then fail TLS handshake.
        # The host's `dind-certs-client` named volume IS mounted into the DinD
        # container at /certs/client by compose, so bind-mounting that path
        # surfaces the real certs to the sandbox.
        extra_volumes: list[str] = []
        # Profile-level host aliases (EMB-28): emitted as --add-host flags so a
        # sandbox on sandbox-internet can reach an externally deployed app by
        # its real vhost name (DinD NAT is by-IP only; Docker DNS cannot
        # resolve host/LAN names from nested sandboxes). Validated here as
        # defense-in-depth — profiles can enter the DB without passing the API
        # schema (seeds, direct SQL). The 'dind' alias is orchestrator-owned
        # and assigned after this merge, so a profile can never override it.
        extra_hosts: dict[str, str] = {}
        for host, ip in (p.get("extra_hosts") or {}).items():
            if host == "dind" or not _HOSTNAME_PATTERN.fullmatch(host):
                logger.warning("profile_extra_host_invalid_name_dropped", host=host)
                continue
            try:
                ipaddress.ip_address(ip)
            except ValueError:
                logger.warning("profile_extra_host_invalid_ip_dropped", host=host, ip=ip)
                continue
            extra_hosts[host] = ip
        if dind_enabled:
            extra_volumes.append("/certs/client:/certs/client:ro")
            env.setdefault("DOCKER_HOST", "tcp://dind:2376")
            env.setdefault("DOCKER_TLS_VERIFY", "1")
            env.setdefault("DOCKER_CERT_PATH", "/certs/client")
            # Sandboxes on sandbox-restricted reach the dind daemon by IP via
            # the bridge gateway (which IS the dind container). Without an
            # /etc/hosts entry the hostname `dind` doesn't resolve from inside
            # DinD-spawned containers; resolution would otherwise require an
            # extra_networks attachment to a network that doesn't exist
            # (dind's own backend membership is host-side only). Phase 1.5.
            extra_hosts["dind"] = self._resolve_dind_gateway_ip()

        # Phase-2 named-volume mounts (shared-volume cache layer C2/C3).
        # Each (volume_name, mount_point) pair is appended as a
        # "volume_name:mount_point" string so build_run_cmd emits -v flags.
        # This is standard Docker syntax for named volumes (no leading "/" on
        # the source side, which distinguishes them from bind-mounts).
        maven_volume: str | None = None
        if _profile_wants_maven_cache(p):
            maven_volume = await self._resolve_maven_volume(repo, job_id)
            if maven_volume is not None:
                extra_volumes.append(f"{maven_volume}:{_MAVEN_CACHE_MOUNT}")
        for vol_name, mount_point in volumes or []:
            extra_volumes.append(f"{vol_name}:{mount_point}")

        # Spec 3.3: every enabled skill source with a tree, read-only. The
        # source is resolved in the sandbox daemon's namespace (SkillStore's
        # daemon_root), like the /certs/client bind above.
        skill_mounts = await self._resolve_skill_mounts()
        for mount in skill_mounts:
            extra_volumes.append(f"{mount.host_path}:{mount.container_path}:ro")

        base_image = p.get("base_image", _DEFAULT_PROFILE["base_image"])
        cmd = self._docker.build_run_cmd(
            image=qualify_image(base_image, self._image_registry),
            name=name,
            network=p.get("default_network", _DEFAULT_PROFILE["default_network"]),
            memory=p.get("memory", _DEFAULT_PROFILE["memory"]),
            cpus=p.get("cpus", _DEFAULT_PROFILE["cpus"]),
            pids_limit=p.get("pids_limit", _DEFAULT_PROFILE["pids_limit"]),
            cap_drop=p.get("cap_drop", _DEFAULT_PROFILE["cap_drop"]),
            cap_add=p.get("cap_add", _DEFAULT_PROFILE["cap_add"]),
            security_opt=p.get("security_opt", _DEFAULT_PROFILE["security_opt"]),
            read_only=p.get("read_only_root", _DEFAULT_PROFILE["read_only_root"]),
            env=env,
            volumes=extra_volumes or None,
            tmpfs_mounts=tmpfs_mounts or None,
            extra_hosts=extra_hosts or None,
            job_id=job_id,
        )
        self._skill_mounts_creating.append(skill_mounts)
        try:
            container_id = await self._docker.run_cmd(cmd)
        finally:
            self._skill_mounts_creating.remove(skill_mounts)

        # The named volume mounts as root. The agent user is who runs mvnw.
        # chown the mount point only — a populated cache must not be walked
        # on every sandbox start. Fail closed: a root-owned cache makes the
        # first Maven write fail halfway through the agent run.
        if maven_volume is not None:
            try:
                # In a one-shot container, not the sandbox (#453): the
                # sandbox drops CAP_CHOWN. The sandbox's own run pulled the image.
                await self._runtime.chown_volume(
                    maven_volume,
                    _MAVEN_CACHE_MOUNT,
                    image=qualify_image(base_image, self._image_registry),
                    owner="agent:agent",
                    timeout=30,
                )
            except (RuntimeError, TimeoutError) as exc:
                logger.error("sandbox_maven_cache_chown_failed", container=name, error=str(exc))
                await self._rollback_rm(name)
                raise SandboxInitError(
                    f"Maven cache is not writable: {exc}",
                    error_code=ErrorCode.SANDBOX_INIT,
                ) from exc

        # Spec 1A §3.2: the env above names a file that does not exist yet.
        # Write it before anything can clone. Fails CLOSED — a sandbox whose
        # GIT_SSL_CAINFO points at a missing file cannot verify ANY host, so
        # letting it proceed trades a clear error for an opaque one.
        if forge == "gitlab" and self._gitlab_ca_pem:
            try:
                await self._install_ca_bundle(container_id)
            except (RuntimeError, TimeoutError) as exc:
                logger.error("sandbox_ca_install_failed_rolling_back", container=name, error=str(exc))
                await self._rollback_rm(name)
                raise SandboxInitError(
                    f"Sandbox CA bundle install failed: {exc}",
                    error_code=ErrorCode.SANDBOX_INIT,
                ) from exc

        # The git-proxy forwards to the forge this sandbox would clone from,
        # and sends the credential only to its enrolled host (#166, #521).
        try:
            sandbox_token = await self._proxy_manager.enroll_sandbox(
                container_id,
                github_token=resolved_token,
                git_host=git_host,
                git_username=git_username,
                forge=forge,
                xai_credential_id=xai_credential_id,
                # #520: scopes the forge API proxies to this job's repository;
                # #521: and the git-proxy, which pushes only with git_push.
                repo=repo,
                git_upstream=self._git_upstream(forge),
                git_push=git_push,
                git_push_branches=git_push_branches,
                job_id=job_id,
                # Only a sandbox on a chat-completions provider gets a bearer the llm-proxy accepts, for its own
                # credentials' servers alone (ADR 0032, ADR 0033).
                **(await self._server_kwargs(local_server, provider_servers)),
                require_run=await self._refuse_calls_outside_runs(),
            )
            # spec 3.6: the bearer matches no pattern on its own, so it is an
            # exact-value scrub target from the moment it exists.
            self._remember_bearer(container_id, sandbox_token)
            if local_server is not None or provider_servers:
                await self._write_local_llm_token(container_id, sandbox_token)
        except (RuntimeError, TimeoutError) as exc:
            logger.error("sandbox_enroll_failed_rolling_back", container=name, error=str(exc))
            # Clean any partial enrollment from earlier proxies before rm.
            # unenroll_sandbox is best-effort and never raises.
            await self._proxy_manager.unenroll_sandbox(container_id)
            await self._rollback_rm(name)
            raise SandboxInitError(
                f"Sandbox enrollment failed: {exc}",
                error_code=ErrorCode.SANDBOX_INIT,
            ) from exc

        # Attach extra networks (typically ["backend"] for DinD daemon access).
        # Done after enrollment so a network failure rolls back the same way as
        # any other create-path failure: we destroy the partially-set-up sandbox.
        extra_networks = list(p.get("extra_networks", []) or [])
        for net in extra_networks:
            try:
                await self.connect_network(container_id, net)
            except RuntimeError as exc:
                logger.error(
                    "sandbox_extra_network_failed_rolling_back",
                    container=name,
                    network=net,
                    error=str(exc),
                )
                await self._proxy_manager.unenroll_sandbox(container_id)
                self._release_bearers(container_id)
                await self._rollback_rm(name)
                raise SandboxInitError(
                    f"Sandbox extra-network attach failed ({net}): {exc}",
                    error_code=ErrorCode.SANDBOX_INIT,
                ) from exc

        # Every sandbox on the NAT-egress network gets the private-range
        # drop. None and [] are an empty exception list — public egress
        # stays open. Fail CLOSED: a rule-install failure destroys the
        # sandbox rather than letting it run unrestricted.
        if "sandbox-internet" in extra_networks:
            # The proxies on both networks stay reachable (#472).
            internet_proxies = getattr(self._proxy_manager, "internet_proxies", None)
            try:
                self._egress_enforced[container_id] = await self._runtime.attach_policy(
                    container_id,
                    # No model server's host: the custom provider goes through the llm-proxy (ADR 0032).
                    allowed_destinations=list(egress_allowlist or []),
                    reachable_containers=list(internet_proxies()) if callable(internet_proxies) else [],
                )
            except Exception as exc:  # noqa: BLE001 — any failure here must fail closed
                logger.error(
                    "sandbox_egress_enforcement_failed_rolling_back",
                    container=name,
                    error=str(exc),
                )
                await self._proxy_manager.unenroll_sandbox(container_id)
                self._release_bearers(container_id)
                await self._rollback_rm(name)
                raise SandboxInitError(
                    f"Sandbox egress enforcement failed: {exc}",
                    error_code=ErrorCode.SANDBOX_INIT,
                ) from exc

        # #554: a sandbox on sandbox-restricted may reach the proxies there
        # and no other sandbox. The chain is shared, so this rewrites it for
        # the proxies running now and puts it ahead of the egress rules just
        # added. Fail CLOSED, as for egress: no chain, no sandbox.
        default_network = p.get("default_network", _DEFAULT_PROFILE["default_network"])
        if "sandbox-restricted" in (default_network, *extra_networks):
            try:
                await self.ensure_isolation()
            except Exception as exc:  # noqa: BLE001 — any failure here must fail closed
                logger.error(
                    "sandbox_isolation_failed_rolling_back",
                    container=name,
                    error=str(exc),
                )
                # destroy(), not a bare rm: this sandbox's egress rules are
                # already installed and must go with it. It never raises.
                await self.destroy(container_id)
                raise SandboxInitError(
                    f"Sandbox isolation failed: {exc}",
                    error_code=ErrorCode.SANDBOX_INIT,
                ) from exc

        # Remembered only once every rollback path is behind us, so a
        # destroyed-on-create container never leaves an entry behind.
        if resolved_cred is not None:
            self._forge_credentials[container_id] = resolved_cred
        if llm_resolved:
            self._llm_credentials[container_id] = llm_resolved
        self._skill_mounts_by_container[container_id] = skill_mounts

        logger.info(
            "sandbox_created",
            job_id=job_id,
            container=name,
            image=p.get("base_image"),
            dind_enabled=dind_enabled,
            extra_networks=extra_networks,
            named_volumes=[(v, m) for v, m in (volumes or [])],
            egress_allowlist=egress_allowlist or [],
        )
        return container_id, sandbox_token

    async def reenroll(
        self,
        container: str,
        *,
        job_id: str,
        repo: str | None,
        forge: str,
        xai_credential_id: str | None,
        context_scope: bool | list[str] | None,
        git_push: bool = False,
        git_push_branches: Sequence[str] = (),
        prefs_repo: Any | None = None,
        custom_credential_id: str | None = None,
        provider_credential_ids: Mapping[str, str] | None = None,
    ) -> None:
        """Give a paused job's existing sandbox its proxy access back, under a fresh bearer (#476).

        The proxies hold enrollments in memory, expire them after 24 h, and are
        recreated on every orchestrator start, so a paused sandbox has usually
        lost its bearer by the time the job resumes. This enrolls the container
        with every proxy as ``create`` did (``git_push`` as at create, and
        ``git_push_branches`` as the job's state names them now), then
        writes the new bearer where the sandbox reads it: the xAI token file,
        git's proxy config (which also replaces the credential helper of a
        sandbox created before #521), and the context-proxy token when the job
        had log access (``context_scope`` is True for a watcher job, the
        granted container list otherwise). The token is minted here and
        written in; nothing stores it. embry0's own root-owned git config is
        written again whole, with the identity resolved again (``prefs_repo``
        and the bound credential, as at init): a sandbox created before that
        file existed gets it here. ``custom_credential_id`` is the custom
        credential the resume resolved for a job on the custom provider (``''``
        for the environment's), None for a job not on it: the sandbox is
        enrolled with the llm-proxy for that credential's server again
        (ADR 0032). ``provider_credential_ids`` are the same, per other
        chat-completions provider of the job: the sandbox is enrolled with each
        one's server again (ADR 0033).

        Raises SandboxInitError(SANDBOX_GONE) when the container is gone or
        stopped (#475), and SandboxReenrollError when it exists but could not
        be enrolled.
        """
        from embry0.execution import sandbox_git
        from embry0.sandbox.context_token import build_context_token_write_cmd
        from embry0.sandbox.git_identity import resolve_git_identity
        from embry0.sandbox.github.git_ops import proxy_route
        from embry0.sandbox.xai_token import build_xai_token_write_cmd

        try:
            running = await self._docker.run_cmd(self._docker.build_inspect_running_cmd(container), timeout=10)
        except RuntimeError as exc:
            raise SandboxInitError(
                f"sandbox {container} no longer exists ({exc}); dispatch the job again",
                error_code=ErrorCode.SANDBOX_GONE,
            ) from exc
        if str(running).strip() != "true":
            raise SandboxInitError(
                f"sandbox {container} is not running; dispatch the job again",
                error_code=ErrorCode.SANDBOX_GONE,
            )

        try:
            forge_token, git_host, git_username, resolved_cred = await self._resolve_forge_credential(
                repo, forge, job_id
            )
        except CredentialUnavailableError as exc:
            raise SandboxInitError(str(exc), error_code=ErrorCode.CREDENTIAL_UNAVAILABLE) from exc

        # #554, #568: the proxies were likely recreated since this sandbox
        # started; the isolation chain and the egress exceptions must allow
        # their addresses now. Transient like the rest.
        try:
            await self.refresh_proxy_policy()
        except Exception as exc:  # noqa: BLE001 — the job stays paused, with its sandbox
            raise SandboxReenrollError(
                f"sandbox {container} could not be re-enrolled: proxy rules not in place: {exc}",
                error_code=ErrorCode.SANDBOX_INIT,
            ) from exc

        # ADR 0032: a sandbox from before may reach the custom provider's server directly, with its key in the env and
        # an egress exception for the server's host. It is not resumed so.
        await self._refuse_a_retired_route(container)

        proxy = self._proxy_manager
        local_server = await self._reenroll_local_server(container, repo, job_id, custom_credential_id)
        provider_servers = await self._reenroll_provider_servers(container, repo, job_id, provider_credential_ids)
        try:
            sandbox_token = await proxy.enroll_sandbox(
                container,
                github_token=forge_token,
                git_host=git_host,
                git_username=git_username,
                forge=forge,
                xai_credential_id=xai_credential_id,
                repo=repo,
                git_upstream=self._git_upstream(forge),
                git_push=git_push,
                git_push_branches=git_push_branches,
                job_id=job_id,
                **(await self._server_kwargs(local_server, provider_servers)),
                require_run=await self._refuse_calls_outside_runs(),
            )
            # spec 3.6: the bearer matches no pattern on its own, so it is an
            # exact-value scrub target from the moment it exists.
            self._remember_bearer(container, sandbox_token)
            if local_server is not None or provider_servers:
                await self._write_local_llm_token(container, sandbox_token)
            if getattr(proxy, "xai_proxy_url", ""):
                await self._docker.run_cmd(
                    self._docker.build_exec_cmd(container, build_xai_token_write_cmd(), interactive=True),
                    timeout=10,
                    stdin_data=sandbox_token.encode(),
                )
            git_proxy_url = getattr(proxy, "git_proxy_url", "")
            route = (
                proxy_route(git_proxy_url, origin=self._git_upstream(forge), repo=repo)
                if git_proxy_url and repo
                else None
            )
            identity = await resolve_git_identity(prefs_repo, repo or "", credential=resolved_cred)
            await sandbox_git.configure(
                self._docker,
                container,
                route=route,
                sandbox_token=sandbox_token,
                identity=identity,
                agent_identity=False,
                job_id=job_id,
            )
        except (RuntimeError, TimeoutError) as exc:
            raise SandboxReenrollError(
                f"sandbox {container} could not be re-enrolled with the proxies: {exc}",
                error_code=ErrorCode.SANDBOX_INIT,
            ) from exc

        if context_scope:
            # Fail-open, as at init: log access is a tool the job can do without.
            try:
                if context_scope is True:
                    await proxy.enroll_context(container, sandbox_token)
                else:
                    await proxy.enroll_context(container, sandbox_token, containers=list(context_scope))
                await self._docker.run_cmd(
                    self._docker.build_exec_cmd(container, build_context_token_write_cmd(), interactive=True),
                    timeout=10,
                    stdin_data=sandbox_token.encode(),
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning("sandbox_reenroll_context_failed", job_id=job_id, container=container, error=str(exc))

        logger.info(
            "sandbox_reenrolled",
            job_id=job_id,
            container=container,
            forge=forge,
            xai_credential_id=xai_credential_id,
            context=bool(context_scope),
        )

    def _llm_proxy_url(self) -> str:
        """The llm-proxy's URL while it runs, else ''."""
        url = getattr(self._proxy_manager, "llm_proxy_url", "")
        return url if isinstance(url, str) else ""

    async def _write_local_llm_token(self, container: str, sandbox_token: str) -> None:
        """Write the llm-proxy bearer where the chat-completions executor reads it."""
        from embry0.sandbox.local_llm_token import build_local_llm_token_write_cmd

        await self._docker.run_cmd(
            self._docker.build_exec_cmd(container, build_local_llm_token_write_cmd(), interactive=True),
            timeout=10,
            stdin_data=sandbox_token.encode(),
        )

    async def _refuse_a_retired_route(self, container: str) -> None:
        """Refuse a resumed sandbox whose env still carries the custom provider's key, or a server's address
        instead of the llm-proxy's (ADR 0032), or another chat-completions provider's key (ADR 0033): an older
        release put them there, and a container's env cannot change. The job is dispatched again rather than run
        with them. Only the variables' names are read.

        That release declared the server's host as an egress exception for exactly such a sandbox (the key went
        into the env whenever the proxy did not stand between), so before refusing, its egress policy is attached
        again with no exception at all: until the failed resume frees the sandbox, it reaches no private address.
        Every other resumed sandbox keeps the policy it has, its own declared targets with it."""
        from embry0.agents.providers import OPENAI_COMPATIBLE, provider_named
        from embry0.sandbox.local_llm_token import LOCAL_LLM_PROXY_FLAG

        custom = provider_named("custom")
        key_env = custom.sandbox_key_env if custom is not None else "EMBRY0_LLM_CUSTOM_API_KEY"
        url_env = custom.sandbox_base_url_env if custom is not None else "EMBRY0_LLM_CUSTOM_BASE_URL"
        # Every chat-completions provider's key variable, from the shipped table: a sandbox holds none of them now.
        provider_keys = {p.sandbox_key_env for p in OPENAI_COMPATIBLE if p.sandbox_key_env and p.name != "custom"}
        try:
            names = set(
                str(await self._docker.run_cmd(self._docker.build_inspect_env_names_cmd(container), timeout=10)).split()
            )
        except (RuntimeError, TimeoutError) as exc:
            raise SandboxReenrollError(
                f"sandbox {container} could not be re-enrolled: its env could not be read: {exc}",
                error_code=ErrorCode.SANDBOX_INIT,
            ) from exc
        if key_env in names or (url_env in names and LOCAL_LLM_PROXY_FLAG not in names):
            await self._close_egress(container)
            raise SandboxInitError(
                f"sandbox {container} was created with the custom provider's key or server address in its env, "
                "which ADR 0032 retired; it is not resumed with them: dispatch the job again",
                error_code=ErrorCode.SANDBOX_ROUTE_RETIRED,
            )
        held = sorted(provider_keys & names)
        if held:
            await self._close_egress(container)
            raise SandboxInitError(
                f"sandbox {container} was created with a model provider's key in its env ({', '.join(held)}), "
                "which ADR 0033 retired; it is not resumed with it: dispatch the job again",
                error_code=ErrorCode.SANDBOX_ROUTE_RETIRED,
            )

    async def _close_egress(self, container: str) -> None:
        """Attach ``container``'s egress policy again with no declared exception, when it is on
        ``sandbox-internet``: public egress and the proxies only. Raises :class:`SandboxReenrollError` when the rules
        cannot be written."""
        try:
            networks = await self._docker.run_cmd(self._docker.build_inspect_networks_cmd(container), timeout=10)
            if "sandbox-internet" not in str(networks).split():
                return
            internet_proxies = getattr(self._proxy_manager, "internet_proxies", None)
            address = await self._runtime.attach_policy(
                container,
                allowed_destinations=[],
                reachable_containers=list(internet_proxies()) if callable(internet_proxies) else [],
            )
        except Exception as exc:  # noqa: BLE001 — the job stays paused, its sandbox still refused at the next try
            raise SandboxReenrollError(
                f"sandbox {container} could not be refused cleanly: its egress rules could not be closed: {exc}",
                error_code=ErrorCode.SANDBOX_INIT,
            ) from exc
        self._egress_enforced[container] = address
        logger.warning("sandbox_retired_route_egress_closed", container=container)

    async def _reenroll_local_server(
        self, container: str, repo: str | None, job_id: str, credential_id: str | None
    ) -> Upstream | None:
        """The server a resumed sandbox on the custom provider is enrolled with again; None for a job not on it.

        The custom credential is resolved for the job again, as the resume's own check just resolved it, so the
        sandbox reaches the server that credential names now. Without a resolver, the credential this process
        created the sandbox with. Raises :class:`SandboxReenrollError` when it cannot be resolved or reached: the
        job stays paused.
        """
        if credential_id is None:
            return None
        resolved: dict[str, ResolvedCredential] = {}
        try:
            if self._credential_resolver is not None:
                resolved = dict(
                    await self._credential_resolver.resolve_llm_for_job(repo or "", ("custom",), job_id=job_id)
                )
            else:
                held = self._llm_credentials.get(container, {}).get("custom")
                resolved = {"custom": held} if held is not None else {}
            if "custom" not in resolved:
                raise SandboxInitError("no custom credential resolves for the job", error_code=ErrorCode.SANDBOX_INIT)
            got = resolved["custom"].id or ""
            if got != credential_id:
                logger.warning(
                    "sandbox_reenroll_custom_credential_changed", container=container, was=credential_id, now=got
                )
            return await self._local_server(resolved)
        except (CredentialUnavailableError, CredentialMissingError, SandboxInitError) as exc:
            raise SandboxReenrollError(
                f"sandbox {container} could not be re-enrolled with its model server: {exc}",
                error_code=ErrorCode.SANDBOX_INIT,
            ) from exc

    async def _reenroll_provider_servers(
        self, container: str, repo: str | None, job_id: str, credential_ids: Mapping[str, str] | None
    ) -> dict[str, Upstream]:
        """The server of each other chat-completions provider a resumed sandbox is enrolled with again; empty for a
        job on none (ADR 0033).

        Each provider's credential is resolved for the job again, as the resume's own check just resolved it, so the
        sandbox reaches it with the credential the job resolves now. Without a resolver, the credentials this process
        created the sandbox with. Raises :class:`SandboxReenrollError` when one cannot be resolved or reached: the job
        stays paused.
        """
        if not credential_ids:
            return {}
        providers = tuple(sorted(credential_ids))
        try:
            if self._credential_resolver is not None:
                resolved = dict(
                    await self._credential_resolver.resolve_llm_for_job(repo or "", providers, job_id=job_id)
                )
            else:
                held = self._llm_credentials.get(container, {})
                resolved = {p: held[p] for p in providers if p in held}
            missing = [p for p in providers if p not in resolved]
            if missing:
                raise SandboxInitError(
                    f"no credential resolves for the job's {', '.join(missing)}", error_code=ErrorCode.SANDBOX_INIT
                )
            for provider in providers:
                got = resolved[provider].id or ""
                if got != credential_ids[provider]:
                    logger.warning(
                        "sandbox_reenroll_provider_credential_changed",
                        container=container,
                        provider=provider,
                        was=credential_ids[provider],
                        now=got,
                    )
            return await self._provider_servers({p: resolved[p] for p in providers})
        except (CredentialUnavailableError, CredentialMissingError, SandboxInitError) as exc:
            raise SandboxReenrollError(
                f"sandbox {container} could not be re-enrolled with its model providers: {exc}",
                error_code=ErrorCode.SANDBOX_INIT,
            ) from exc

    @staticmethod
    def _resolve_dind_gateway_ip() -> str:
        """Resolve the dind container's IP on the host backend network.

        DinD-spawned sandboxes reach the dind daemon at
        ``tcp://dind:2376``, but the hostname ``dind`` only exists in the
        HOST docker DNS (compose backend network), not inside DinD's own DNS.
        The orchestrator IS on backend, so it can resolve the name; we then
        inject the IP into the sandbox via ``--add-host=dind:<ip>``.

        From inside DinD-spawned containers on sandbox-restricted, traffic to
        this IP routes through the sandbox-restricted bridge gateway (which
        is the dind container itself, with eth0 on backend) — so the
        connection succeeds without NAT (dind's eth0 IS the destination
        interface from the dind kernel's perspective).
        """
        try:
            return socket.gethostbyname("dind")
        except OSError as exc:
            raise RuntimeError(
                "Cannot resolve `dind` from the orchestrator. The orchestrator "
                "must be on the compose `backend` network (where the dind "
                "service lives) for dind_enabled sandboxes to function."
            ) from exc

    @staticmethod
    def _read_oauth_token() -> str | None:
        """Resolve the Claude OAuth token used by sandbox-side claude CLI.

        Resolution order (first non-empty wins):
          1. The CLAUDE_CODE_OAUTH_TOKEN env var on the orchestrator. This
             is the documented direct override and works when the host's
             ~/.claude credentials file isn't readable from inside the
             container (e.g. UID-mismatched bind mount).
          2. /home/orchestrator/.claude/.credentials.json — read the
             ``claudeAiOauth.accessToken`` field. This is the path the
             host's claude CLI persists to.

        Returns None if neither source produces a token. Callers (the QA
        agent config layer) raise ERR_MISSING_OAUTH_TOKEN on None.
        """
        import json
        import os

        env_token = (os.environ.get("CLAUDE_CODE_OAUTH_TOKEN") or "").strip()
        if env_token:
            logger.info("claude_oauth_token_loaded", source="env")
            return env_token

        creds_path = "/home/orchestrator/.claude/.credentials.json"
        if not os.path.isfile(creds_path):
            logger.warning("claude_credentials_not_found", path=creds_path)
            return None
        try:
            with open(creds_path) as f:
                creds = json.load(f)
            raw_token = creds.get("claudeAiOauth", {}).get("accessToken")
            token: str | None = str(raw_token) if raw_token else None
            if token:
                logger.info("claude_oauth_token_loaded", source="credentials_file")
            return token
        except Exception as exc:
            logger.warning("claude_credentials_read_failed", error=str(exc))
            return None

    async def _resolve_skill_mounts(self) -> list[SkillMount]:
        if self._skill_store is None or self._skill_sources_repo is None:
            return []
        try:
            rows = await self._skill_sources_repo.list_all()
        except Exception as exc:  # noqa: BLE001 — the store is never a reason a sandbox cannot start
            logger.warning("skill_sources_unavailable_for_mount", error=str(exc))
            return []
        return self._skill_store.mounts(rows)

    async def skill_mounts_for(self, container_id: str) -> list[SkillMount]:
        """What ``create`` mounted into this sandbox.

        After an orchestrator restart the record is gone, so the container's
        mounts are read from the daemon; only when that fails does the
        store's current manifest stand in.
        """
        known = self._skill_mounts_by_container.get(container_id)
        if known is not None:
            return list(known)
        if self._skill_store is None or self._skill_sources_repo is None:
            return []
        try:
            mounted = await self._runtime.container_mounts(container_id)
        except Exception as exc:  # noqa: BLE001 — a report, never a reason the job stops
            logger.warning("skill_mounts_inspect_failed", container=container_id, error=str(exc))
            return await self._resolve_skill_mounts()
        try:
            rows = {str(r["id"]): r for r in await self._skill_sources_repo.list_all()}
        except Exception as exc:  # noqa: BLE001 — the plugin name falls back to the id
            logger.warning("skill_sources_unavailable_for_mount", error=str(exc))
            rows = {}
        prefix = SkillStore.SANDBOX_ROOT + "/"
        mounts: list[SkillMount] = []
        for source, destination in mounted:
            source_id = destination.removeprefix(prefix)
            if not destination.startswith(prefix) or not source_id or "/" in source_id:
                continue
            mounts.append(
                SkillMount(
                    source_id=source_id,
                    plugin_name=str(rows.get(source_id, {}).get("plugin_name") or source_id),
                    host_path=source,
                    container_path=destination,
                )
            )
        self._skill_mounts_by_container[container_id] = mounts
        return list(mounts)

    def _skill_paths_being_created(self) -> set[str]:
        return {m.host_path for mounts in self._skill_mounts_creating for m in mounts}

    async def gc_skill_trees(self) -> list[Path]:
        """Remove the store's stale trees that no container mounts; returns the removed trees.

        A re-sync leaves the previous tree in place (``SkillStore.publish``),
        because a running or paused sandbox may bind-mount it. Called after
        each publish and at startup. When the daemon cannot list its mounts,
        nothing is removed.
        """
        store = self._skill_store
        if store is None:
            return []
        # Before and after the listing: a create whose `docker run` returns
        # while the listing runs is in neither the listing nor the second set.
        protected = self._skill_paths_being_created()
        try:
            protected |= await self._runtime.mounted_sources()
        except Exception as exc:  # noqa: BLE001 — keeping a tree is always safe
            logger.warning("skill_tree_gc_skipped", error=str(exc))
            return []
        protected |= self._skill_paths_being_created()
        removed: list[Path] = []
        for tree in store.all_stale_trees():
            if store.daemon_path(tree) in protected:
                continue
            try:
                await asyncio.to_thread(store.remove_tree, tree)
            except (OSError, ValueError) as exc:
                logger.warning("skill_tree_gc_failed", tree=str(tree), error=str(exc))
                continue
            removed.append(tree)
        return removed

    def _remember_bearer(self, container: str, token: str) -> None:
        register_known_secrets([token])
        self._bearers.setdefault(container, set()).add(token)

    def _release_bearers(self, container: str) -> None:
        """Stop scrubbing the container's bearers: unenrolled, they open nothing."""
        unregister_known_secrets(self._bearers.pop(container, ()))

    async def _rollback_rm(self, name: str) -> None:
        """Remove a sandbox whose creation failed. One already gone is nothing to do (#720); any other failure is
        logged and left to the reaper."""
        try:
            await self._docker.run_cmd(self._docker.build_rm_cmd(name), gone_ok=True)
        except ObjectGone:
            return
        except RuntimeError:
            logger.warning("sandbox_rollback_rm_failed", container=name)

    async def _full_container_id(self, container: str) -> str:
        """The full ID of ``container``, which may be given as a name or a short ID.

        Unresolvable (already removed, or docker not answering): the reference
        as given, since there is then nothing left to look up.
        """
        if _FULL_CONTAINER_ID.fullmatch(container):
            return container
        try:
            out = await self._docker.run_cmd(
                self._docker.build_inspect_id_cmd(container), timeout=10, expected_failure=True
            )
        except (RuntimeError, TimeoutError):
            return container
        full = str(out).strip()
        return full if _FULL_CONTAINER_ID.fullmatch(full) else container

    async def destroy(self, container: str, timeout: int = 10) -> None:
        """Stop and remove a sandbox container: the one teardown path.

        Every caller tears a sandbox down here, the stale-container reaper and
        the paused-job expiry included, so each gets the proxy unenroll, the
        egress-rule removal and the bearer release. ``container`` may be a
        name or a short ID (the reaper has the one ``docker ps`` prints, the
        expiry and the cancel path the name): it is resolved first to the full
        ID that create() enrolled the sandbox and kept its bearers under.
        Never raises for a docker failure, a timeout included.
        """
        container = await self._full_container_id(container)
        # Unenroll first so the proxy stops accepting the bearer; if this races
        # with `docker rm -f` below the worst case is a stale entry that the next
        # enrollment overwrites (sandbox_id == container_id; docker IDs are unique).
        try:
            await self._proxy_manager.unenroll_sandbox(container)
        except Exception:
            logger.warning("sandbox_unenroll_threw", container=container, exc_info=True)

        self._forge_credentials.pop(container, None)
        self._llm_credentials.pop(container, None)
        self._skill_mounts_by_container.pop(container, None)
        self._release_bearers(container)

        # EMB-29: the egress rules are removed after the container, never
        # before: a sandbox that still runs keeps them, so it never runs
        # without them, also when a stop or rm below fails. They are keyed on
        # the address attach_policy returned. A sandbox this process did not
        # attach (one created before a restart) has its address read now,
        # while it may still run: a stopped container has none.
        was_enforced = container in self._egress_enforced
        address = self._egress_enforced.pop(container, None)
        if address is None:
            try:
                address = await self._runtime.policy_address(container)
            except Exception:  # noqa: BLE001 — teardown is best-effort, never blocks destroy
                logger.debug("sandbox_egress_address_unreadable", container=container, exc_info=True)

        # run_cmd raises TimeoutError for a hung command, and TimeoutError is
        # not a RuntimeError: caught here too, so a stop that hangs still
        # reaches the forced rm and destroy never raises for docker.
        # A container already gone (removed by hand, a reaper that came first) is nothing to stop or remove (#720).
        try:
            stop_cmd = self._docker.build_stop_cmd(container, timeout=timeout)
            await self._docker.run_cmd(stop_cmd, gone_ok=True)
        except ObjectGone:
            pass
        except (RuntimeError, TimeoutError):
            logger.warning("sandbox_stop_failed", container=container)

        removed = False
        try:
            rm_cmd = self._docker.build_rm_cmd(container)
            await self._docker.run_cmd(rm_cmd, gone_ok=True)
            removed = True
        except ObjectGone:
            removed = True
        except (RuntimeError, TimeoutError):
            logger.warning("sandbox_rm_failed", container=container)

        if address is not None and not removed:
            # It may still run: its rules stay, and its address with them, for the destroy that removes it.
            self._egress_enforced[container] = address
            logger.warning("sandbox_egress_rules_kept", container=container, reason="container not removed")
        elif address is not None:
            try:
                await self._runtime.detach_policy(container, address=address)
            except Exception:  # noqa: BLE001 — teardown is best-effort, never blocks destroy
                # Orchestrator-restart orphans lose the in-memory marker; a
                # clear failure only matters when rules were known to exist.
                if was_enforced:
                    logger.warning("sandbox_egress_clear_failed", container=container, exc_info=True)
                else:
                    logger.debug("sandbox_egress_clear_skipped", container=container)

        logger.info("sandbox_destroyed", container=container)

    async def stop_agent(self, container: str) -> bool:
        """Kill the agent runner left running in ``container``; True if one was.

        The orchestrator drives an agent through a `docker exec` client, and
        killing that client does not kill the runner inside: an orchestrator
        that stops mid-turn leaves the agent working, and spending, on its own
        (#307). A drain calls this on the jobs it stopped, and a resume after
        a restart calls it before running the agent again, so two never share
        one workspace. pkill exits 1 when nothing matched: False, not an error,
        and logged at debug (a runner that already exited is the usual case).
        """
        try:
            await self._docker.run_cmd(
                self._docker.build_exec_cmd(container, ["pkill", "-f", "embry0.sandbox.runner"]),
                timeout=10,
                quiet_exits=(PKILL_NOTHING_MATCHED,),
            )
        except RuntimeError:
            return False
        logger.info("sandbox_agent_stopped", container=container)
        return True

    async def stop_leftover_processes(self, container: str) -> int:
        """Stop every process earlier steps left running in ``container`` but its init and its keep-alive, before
        the next step starts (#395, ``embry0.execution.sandbox_processes``); how many the clean run stopped.

        A run that ends without a pass finding nothing left (a process that keeps coming back), or that is itself
        stopped, is run again, up to ``ATTEMPTS`` runs. Raises ``LeftoversNotStopped`` when none ends clean: a step
        that may push must not start beside a process that was not stopped (``step_start``).
        """
        from embry0.execution.sandbox_processes import ATTEMPTS, LeftoversNotStopped, leftover_stop_command

        why = "no run of the stop"
        for attempt in range(1, ATTEMPTS + 1):
            try:
                out = await self._docker.run_cmd(
                    self._docker.build_exec_cmd(container, leftover_stop_command()), timeout=30
                )
            except RuntimeError as exc:  # it exited non-zero: not clean, or stopped itself
                why = str(exc)[:200] or "the stop exited non-zero"
                logger.warning("sandbox_leftover_stop_not_clean", container=container, attempt=attempt, error=why)
                continue
            lines = str(out).strip().splitlines()
            stopped = int(lines[-1]) if lines and lines[-1].isdigit() else -1
            if stopped < 0:
                why = "the stop said nothing it could be read by"
                continue
            if stopped:
                logger.info("sandbox_leftover_processes_stopped", container=container, stopped=stopped)
            return stopped
        raise LeftoversNotStopped(container, why)

    async def connect_network(self, container: str, network: str) -> None:
        """Connect sandbox to an additional network."""
        cmd = self._docker.build_network_cmd("connect", network, container)
        await self._docker.run_cmd(cmd)
        logger.info("sandbox_network_connected", container=container, network=network)

    async def disconnect_network(self, container: str, network: str) -> None:
        """Disconnect sandbox from a network. The container or the network already gone is nothing to do (#720)."""
        cmd = self._docker.build_network_cmd("disconnect", network, container)
        try:
            await self._docker.run_cmd(cmd, gone_ok=True)
        except ObjectGone:
            return
        logger.info("sandbox_network_disconnected", container=container, network=network)
