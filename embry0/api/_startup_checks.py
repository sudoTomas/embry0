"""Startup configuration, secret, and image-pin guards extracted from ``embry0.api.app`` (#901)."""

from __future__ import annotations

import secrets
from collections.abc import Mapping
from typing import TYPE_CHECKING

import structlog

from embry0.config import Embry0Config
from embry0.config_redaction import mask_url_credentials

if TYPE_CHECKING:
    from embry0.storage.encryption import FernetSecretsProvider

logger = structlog.get_logger(__name__)


def _check_postgres_password(config: Embry0Config) -> None:
    """Refuse to start in production with the well-known default Postgres password."""
    from urllib.parse import urlparse

    url = urlparse(config.database_url)
    if url.password == "embry0" and not config.auth_dev_mode:
        # #324: no psql command here. The role and database are
        # deployment-specific (POSTGRES_USER / POSTGRES_DB), and a second copy
        # of the STEPS is how the first one went stale. The one procedure is
        # in docs/ops/backup-restore.md (#529 moved it out of CLAUDE.md), and
        # it reads both names from the container env. The
        # password constraint is repeated rather than referenced: an operator
        # who reads only this message must not pick a password that breaks the
        # URL, and unlike the steps it cannot drift - compose either
        # interpolates the value or it does not.
        raise RuntimeError(
            "Refusing to start: POSTGRES_PASSWORD is the insecure default 'embry0'.\n"
            "Rotate it with the procedure in the repo's docs/ops/backup-restore.md, section "
            "'Upgrading POSTGRES_PASSWORD on a live deploy' - it changes the role's password "
            "inside Postgres (role and database come from POSTGRES_USER / POSTGRES_DB, never typed), "
            "then the env files.\n"
            "The value the compose stack reads is POSTGRES_PASSWORD in infra/.env: compose splices it "
            "into the orchestrator's DATABASE_URL and hands it to the backup container. Keep "
            "POSTGRES_PASSWORD in the root .env equal to it.\n"
            "The password must be URL-safe and compose-safe: any of @ / : # % ? breaks the URL and "
            "$ is interpolated by compose. Use only A-Z a-z 0-9 _ - ; generate one with:\n"
            "  python -c 'import secrets; print(secrets.token_urlsafe(32))'"
        )


def _check_api_key(config: Embry0Config) -> None:
    """Refuse to start with an empty API_KEY unless AUTH_DEV_MODE is on (#518).

    AUTH_DEV_MODE is the one switch that turns API authentication off; with
    it an empty key is allowed, and warned about. Without it an empty key is
    refused whatever else is set: WEBHOOK_DEV_MODE skips webhook signature
    checks and nothing more, so the smee.io recipe needs an API_KEY like any
    other deployment. The auth dependencies fail closed on an empty key as
    well; this check makes the misconfiguration a clear startup error.

    Args:
        config: Application configuration to check.

    Raises:
        RuntimeError: If api_key is empty and auth_dev_mode is False.
    """
    if config.api_key:
        return
    if config.auth_dev_mode:
        logger.warning(
            "api_key_empty_in_dev_mode",
            msg="AUTH_DEV_MODE active and API_KEY unset — API authentication is off for this process. Never expose it beyond localhost.",
        )
        return
    webhook_note = (
        " WEBHOOK_DEV_MODE does not change that: it skips webhook signature checks only."
        if config.webhook_dev_mode
        else ""
    )
    raise RuntimeError(
        "API_KEY must be set: an empty API_KEY is accepted only with AUTH_DEV_MODE=true, "
        "which turns API authentication off for a local-only instance."
        + webhook_note
        + " Generate a key with `python -c 'import secrets; print(secrets.token_urlsafe(32))'` "
        "and add it to .env."
    )


#: Env names that carry a public-ingress tunnel token. docs/webhooks.md puts it
#: in the repo-root .env, the orchestrator's env_file. Read off the environment
#: rather than declared as config: the orchestrator never uses the token, it
#: only needs to know that one is configured. A token kept only in infra/.env,
#: for compose interpolation, is not visible to this process.
_TUNNEL_TOKEN_ENV: tuple[str, ...] = ("CLOUDFLARED_TUNNEL_TOKEN", "TUNNEL_TOKEN")


def _check_dev_mode_exposure(config: Embry0Config, environ: Mapping[str, str]) -> None:
    """Refuse a dev-mode flag on a deployment with a public origin (#518).

    SSO (AUTH0_* or SSO_PUBLIC_ORIGIN) or a tunnel token means the instance is
    reachable from the internet. There AUTH_DEV_MODE opens the whole API to
    anyone, and WEBHOOK_DEV_MODE accepts unsigned deliveries on every webhook
    route that has no secret, each of which can dispatch a job. The refusal
    names the settings involved, never their values.

    Args:
        config: Application configuration to check.
        environ: The process environment, where a tunnel token would be set.

    Raises:
        RuntimeError: If a dev-mode flag is set while a public origin is configured.
    """
    flags = [
        name
        for name, enabled in (("AUTH_DEV_MODE", config.auth_dev_mode), ("WEBHOOK_DEV_MODE", config.webhook_dev_mode))
        if enabled
    ]
    if not flags:
        return
    public = [
        name
        for name, value in (
            ("AUTH0_ISSUER", config.auth0_issuer),
            ("AUTH0_CLIENT_ID", config.auth0_client_id),
            ("AUTH0_CLIENT_SECRET", config.auth0_client_secret),
            ("SSO_PUBLIC_ORIGIN", config.sso_public_origin),
        )
        if value
    ]
    public += [name for name in _TUNNEL_TOKEN_ENV if environ.get(name, "").strip()]
    if not public:
        return
    raise RuntimeError(
        f"Refusing to start: {' and '.join(flags)} is set on a deployment with a public origin "
        f"({', '.join(public)} set). The dev-mode flags are for a local instance only: unset them, "
        "or, for local development, unset the SSO and tunnel settings. See docs/webhooks.md."
    )


def _resolve_proxy_admin_token(config: Embry0Config) -> None:
    """Resolve PROXY_ADMIN_TOKEN. Generates in any dev-mode if missing; refuses in prod.

    Auto-generation is triggered by either auth_dev_mode or webhook_dev_mode so
    that the smee.io developer workflow (WEBHOOK_DEV_MODE=true AUTH_DEV_MODE=false)
    does not fail to boot when PROXY_ADMIN_TOKEN is unset.

    Args:
        config: Application configuration to resolve the token for.

    Raises:
        RuntimeError: If both dev-mode flags are False and proxy_admin_token is not set.
    """
    if config.proxy_admin_token:
        return
    if config.auth_dev_mode or config.webhook_dev_mode:
        config.proxy_admin_token = secrets.token_urlsafe(32)
        logger.warning(
            "proxy_admin_token_generated_for_dev",
            msg="dev mode active and PROXY_ADMIN_TOKEN unset — generated a random one for this process. Set PROXY_ADMIN_TOKEN in .env to make it stable across restarts.",
        )
        return
    raise RuntimeError(
        "PROXY_ADMIN_TOKEN must be set in production. Generate one with "
        "`python -c 'import secrets; print(secrets.token_urlsafe(32))'` "
        "and add it to .env."
    )


def _resolve_secrets_provider(config: Embry0Config) -> FernetSecretsProvider:
    """Resolve and validate ENVIRONMENT_SECRET_KEY, returning a FernetSecretsProvider.

    In production (auth_dev_mode=False):
      - Raises RuntimeError if the key is empty.
      - Raises RuntimeError if the key equals the hardcoded example default.

    In dev mode (auth_dev_mode=True):
      - If the key is missing or default-valued, generates a process-local
        ephemeral key and logs CRITICAL (secrets encrypted this run cannot be
        decrypted after restart).
      - Otherwise uses the configured key.

    This mirrors the _resolve_proxy_admin_token pattern.
    """
    from cryptography.fernet import Fernet

    from embry0.storage.encryption import INSECURE_EXAMPLE_SECRET_KEY as _INSECURE_DEFAULT
    from embry0.storage.encryption import FernetSecretsProvider

    key = config.environment_secret_key

    if not key or key == _INSECURE_DEFAULT:
        if config.auth_dev_mode:
            ephemeral = Fernet.generate_key().decode()
            logger.critical(
                "fernet_ephemeral_key_generated",
                msg=(
                    "auth_dev_mode active and ENVIRONMENT_SECRET_KEY is missing or default — "
                    "generated a random ephemeral key for this process. "
                    "Env-var secrets will NOT survive a restart. "
                    "Set ENVIRONMENT_SECRET_KEY in .env for persistent encryption."
                ),
            )
            return FernetSecretsProvider(secret_key=ephemeral)
        raise RuntimeError(
            "ENVIRONMENT_SECRET_KEY must be set to a strong random value in production. "
            'Generate one with: python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())" '
            "and add it to .env. "
            + (
                "The current value is the insecure example default — rotate it immediately."
                if key == _INSECURE_DEFAULT
                else "The key is currently empty."
            )
        )

    return FernetSecretsProvider(secret_key=key, old_secret_keys=config.environment_secret_keys_old_list)


def _check_sso_config(config: Embry0Config) -> None:
    """Validate the Auth0 SSO block (RAV-1069): all-or-nothing.

    A partially-set SSO config is always a mistake (e.g. a forgotten
    SESSION_SECRET would silently disable SSO while the operator believes
    it's live), so any partial set refuses startup. Fully unset = SSO off,
    valid deployment (LAN API-key only).
    """
    fields = {
        "AUTH0_ISSUER": config.auth0_issuer,
        "AUTH0_CLIENT_ID": config.auth0_client_id,
        "AUTH0_CLIENT_SECRET": config.auth0_client_secret,
        "SESSION_SECRET": config.session_secret,
        "SSO_PUBLIC_ORIGIN": config.sso_public_origin,
        # #393: no default any more — it named one deployment's domain. It has
        # to be here rather than merely documented: a missing claim is not an
        # outage, it is every user authenticating successfully with zero roles
        # and being refused by default-deny, with nothing in the logs to say
        # the claim was the reason.
        "SSO_ROLES_CLAIM": config.sso_roles_claim,
    }
    set_fields = [k for k, v in fields.items() if v]
    if not set_fields:
        logger.info("sso_configured", enabled=False)
        return
    missing = [k for k, v in fields.items() if not v]
    if missing:
        raise RuntimeError(
            f"Partial SSO configuration: {sorted(set_fields)} set but {sorted(missing)} missing — set all or none."
        )
    if len(config.session_secret) < 32:
        raise RuntimeError("SESSION_SECRET must be at least 32 characters (it signs the SSO session cookie).")
    if not config.auth0_issuer.startswith("https://"):
        raise RuntimeError("AUTH0_ISSUER must be an https:// URL.")
    logger.info(
        "sso_configured",
        enabled=True,
        issuer=mask_url_credentials(config.auth0_issuer),
        origin=mask_url_credentials(config.sso_public_origin),
        roles_claim=config.sso_roles_claim,
    )


def _load_gitlab_ca_pem(config: Embry0Config) -> str:
    """PEM text for ``GITLAB_CA_BUNDLE``, or "" when none is configured.

    Read once at startup (spec 1A §3.2) and fanned out to the three clients
    that need it. Raises :class:`~embry0.execution.tls.CABundleError` — an
    unreadable bundle refuses the boot, because the alternative is an
    orchestrator that looks healthy and fails every GitLab clone with a TLS
    handshake error naming nothing.
    """
    from embry0.execution.tls import load_ca_pem

    pem = load_ca_pem(config.gitlab_ca_bundle)
    if pem:
        logger.info("gitlab_ca_bundle_loaded", path=config.gitlab_ca_bundle, bytes=len(pem))
    return pem


def _required_image_pins() -> set[str]:
    """The images that must run by digest: the proxy, which holds the forge and
    admin tokens, and every builtin sandbox image, which runs an agent's job.
    init-push-images pushes exactly these (tests/unit/infra pins the two lists)."""
    from embry0.execution.proxy.manager import _BASE_IMAGE as proxy_image
    from embry0.storage.seeds.sandbox_profiles_builtin import BUILTIN_SANDBOX_PROFILES

    return {proxy_image} | {fields["base_image"] for fields in BUILTIN_SANDBOX_PROFILES.values()}


def _configure_image_registry(config: Embry0Config, environ: Mapping[str, str]) -> None:
    """Log in to the image registry and install the image pins, or refuse to start (#523).

    Runs before anything resolves an image name: ProxyManager qualifies its
    image in its constructor. Each half is off when its setting is empty; the
    compose stack sets both.
    """
    from embry0.execution.image_registry import ImagePinError, install_image_pins, load_image_pins
    from embry0.execution.registry_auth import (
        RegistryAuthError,
        docker_config_dir,
        read_registry_credential,
        registry_host,
        write_docker_login,
    )

    if (config.registry_auth_dir or config.image_pins_file) and not config.image_registry:
        raise RuntimeError(
            "Refusing to start: REGISTRY_AUTH_DIR or IMAGE_PINS_FILE is set but IMAGE_REGISTRY is empty, "
            "so there is no registry to log in to or pin images in. Set IMAGE_REGISTRY in the root .env "
            "(registry:5000 for the compose stack)."
        )

    if config.registry_auth_dir:
        host = registry_host(config.image_registry)
        try:
            username, password = read_registry_credential(config.registry_auth_dir)
            path = write_docker_login(docker_config_dir(environ), host, username, password)
        except RegistryAuthError as exc:
            raise RuntimeError(
                f"Refusing to start: {exc}. The registry refuses anonymous pulls, so every sandbox and "
                "proxy launch would fail. The registry-auth-init compose service writes this login: "
                "check `docker compose logs registry-auth-init`."
            ) from exc
        logger.info("registry_login_configured", registry=host, docker_config=str(path))

    if config.image_pins_file:
        try:
            pins = load_image_pins(config.image_pins_file)
        except ImagePinError as exc:
            raise RuntimeError(
                f"Refusing to start: {exc}. init-push-images records the pins as it pushes the images: "
                "check `docker compose logs init-push-images`, then recreate it and the orchestrator."
            ) from exc
        missing = sorted(_required_image_pins() - pins.keys())
        if missing:
            raise RuntimeError(
                f"Refusing to start: {config.image_pins_file} has no pin for {', '.join(missing)}, "
                "which would then run by tag. init-push-images pins every image it pushes: build the "
                "missing images (`docker compose --profile images build`), then recreate "
                "init-push-images and the orchestrator."
            )
        install_image_pins(config.image_registry, pins)
        logger.info("image_pins_installed", registry=config.image_registry, images=sorted(pins))
    elif config.image_registry:
        logger.warning(
            "image_pins_not_configured",
            registry=config.image_registry,
            msg=(
                "IMAGE_PINS_FILE is unset: embry0 images run by tag, so anything that can push to "
                "the registry can replace the image a proxy or sandbox runs."
            ),
        )


def _warn_and_audit_dev_mode(flag_name: str, audit_log_path: object) -> None:
    """Emit a CRITICAL log and an audit event for an active dev-mode bypass flag."""
    from pathlib import Path

    logger.critical(
        f"{flag_name.lower()}_enabled",
        msg=f"{flag_name}=true bypasses security checks. NEVER use in production.",
    )
    try:
        from embry0.audit.logger import emit_audit_event

        path = audit_log_path if isinstance(audit_log_path, Path | str) else None
        emit_audit_event(
            "dev_mode_enabled",
            actor="system",
            details={"flag": flag_name},
            audit_log_path=path,
        )
    except Exception:
        logger.warning("dev_mode_audit_emit_failed", flag=flag_name, exc_info=True)


def _warn_unknown_env_vars(environ: Mapping[str, str]) -> None:
    """Warn about env vars that look like a misspelled config field (#248)
    and about anything under an embry0 prefix that is not a field at all
    (Spec 1A §3.8).

    Embry0Config ignores unknown env vars by design, so a typo is otherwise
    invisible until it surfaces as a downstream symptom. Advisory only —
    never fails startup.
    """
    try:
        from embry0.config import unknown_prefixed_env_keys
        from embry0.config_lint import declared_env_names, find_unknown_env_vars

        for finding in find_unknown_env_vars(environ, declared_env_names(Embry0Config)):
            logger.warning("unknown_env_var", name=finding.name, did_you_mean=finding.did_you_mean)

        unknown = unknown_prefixed_env_keys(environ)
        if unknown:
            logger.warning(
                "unknown_env_keys",
                keys=unknown,
                msg="set under an embry0 prefix but not a config field — ignored, check for a typo",
            )
    except Exception:
        logger.warning("unknown_env_var_scan_failed", exc_info=True)
