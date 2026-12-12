"""The Teams bot's app credential (spec 2026-12-10, D5 and sections 6 and 7.3).

The operator registers one single-tenant Entra app. Its app id and tenant are
integration configuration; its secret is a ``bot_app`` credential of the
registry, provider ``teams``, one usable per deployment. The secret is
either the app's client secret, one line, or, as the documentation prefers,
a certificate: a PEM bundle of an unencrypted RSA private key and the
certificate whose public key it is, which signs a client assertion
(:mod:`embry0.interactive.teams.connector`). The credential is read again on
every token the client asks for, so a rotation needs no restart.

No message here ever repeats a secret.
"""

from __future__ import annotations

import base64
import hashlib
import re
from dataclasses import dataclass
from typing import Any, Final

#: The largest secret read, checked before anything parses it: a key and a certificate chain fit well within it.
MAX_SECRET_BYTES: Final = 16 * 1024
#: A PEM boundary line: BEGIN or END, and its label.
_PEM_LINE: Final = re.compile(r"-----(BEGIN|END) ([A-Z0-9 ]{1,40})-----")


def _pem_blocks(text: str) -> list[tuple[str, str]]:
    """Each PEM block of ``text`` with its label, in order, read line by line in one pass. A block left open, or
    closed under another label, is dropped."""
    blocks: list[tuple[str, str]] = []
    label: str | None = None
    lines: list[str] = []
    for line in text.splitlines():
        boundary = _PEM_LINE.fullmatch(line.strip())
        if boundary is not None and boundary.group(1) == "BEGIN":
            label, lines = boundary.group(2), [line.strip()]
        elif boundary is not None and label is not None:
            if boundary.group(2) == label:
                blocks.append((label, "\n".join([*lines, line.strip()]) + "\n"))
            label, lines = None, []
        elif label is not None:
            lines.append(line.strip())
    return blocks


class BotNotConfigured(Exception):
    """The Teams bot cannot sign in: its app id, its tenant or its one ``bot_app`` credential is missing."""


@dataclass(frozen=True, repr=False)
class AppSecret:
    """What the app signs in with: a client secret, or a private key and its certificate. Never repeated by repr."""

    client_secret: str | None = None
    private_key_pem: str | None = None
    certificate_pem: str | None = None

    def __repr__(self) -> str:
        return "AppSecret(certificate)" if self.certificate_pem else "AppSecret(client secret)"

    @property
    def certificate_thumbprint(self) -> str:
        """The certificate's SHA-256 thumbprint, base64url, as a client assertion's ``x5t#S256`` header names it."""
        from cryptography import x509
        from cryptography.hazmat.primitives.serialization import Encoding

        if not self.certificate_pem:
            raise ValueError("a client secret has no certificate")
        der = x509.load_pem_x509_certificate(self.certificate_pem.encode()).public_bytes(Encoding.DER)
        return base64.urlsafe_b64encode(hashlib.sha256(der).digest()).rstrip(b"=").decode()


def parse_app_secret(secret: str) -> AppSecret:
    """``secret`` as the app signs in with it; :class:`ValueError`, never repeating it, when it is neither a one-line
    client secret nor a PEM bundle of an unencrypted RSA private key and its own certificate. A bundle may carry the
    certificate's chain too: the certificate kept is the one whose public key is the private key's. Anything larger
    than :data:`MAX_SECRET_BYTES` is refused before it is read."""
    if len(secret.encode("utf-8", "surrogatepass")) > MAX_SECRET_BYTES:
        raise ValueError(f"the secret is larger than {MAX_SECRET_BYTES // 1024} KiB")
    text = secret.strip()
    if not text:
        raise ValueError("the secret is blank")
    if "-----BEGIN " not in text:
        if any(c.isspace() or not c.isprintable() for c in text):
            raise ValueError("a client secret is one line, with no blank or control character")
        return AppSecret(client_secret=text)
    from cryptography import x509
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    blocks = _pem_blocks(text)
    labels = [label for label, _ in blocks]
    if "ENCRYPTED PRIVATE KEY" in labels:
        raise ValueError("the private key is encrypted: export it without a passphrase")
    keys = [pem for label, pem in blocks if label in ("PRIVATE KEY", "RSA PRIVATE KEY")]
    certificates = [pem for label, pem in blocks if label == "CERTIFICATE"]
    if len(keys) > 1:
        raise ValueError("a certificate secret holds one private key")
    if not keys or not certificates:
        raise ValueError("a certificate secret is a PEM bundle of a private key and its certificate")
    try:
        key = serialization.load_pem_private_key(keys[0].encode(), password=None)
    except (TypeError, ValueError):
        raise ValueError("the private key does not read: it must be an unencrypted PEM key") from None
    if not isinstance(key, rsa.RSAPrivateKey):
        raise ValueError("the private key must be an RSA key: the client assertion is signed with PS256")
    numbers = key.public_key().public_numbers()
    for cert_pem in certificates:
        try:
            public = x509.load_pem_x509_certificate(cert_pem.encode()).public_key()
        except ValueError:
            raise ValueError("a certificate does not read") from None
        if isinstance(public, rsa.RSAPublicKey) and public.public_numbers() == numbers:
            return AppSecret(private_key_pem=keys[0], certificate_pem=cert_pem)
    raise ValueError("no certificate in the bundle is the private key's")


@dataclass(frozen=True)
class BotCredential:
    """The app id, which is the bot's id, the tenant it serves, and what it signs in with."""

    app_id: str
    tenant_id: str
    secret: AppSecret


async def resolve_bot_credential(*, integration: Any, credentials: Any, secrets: Any) -> BotCredential:
    """The bot's credential as it stands now: the integration configuration's ids and the one usable ``bot_app``
    credential, decrypted; :class:`BotNotConfigured` saying what is missing."""
    config = await integration.get()
    app_id = str(config.get("teams_app_id") or "")
    tenant_id = str(config.get("teams_tenant_id") or "")
    if not app_id or not tenant_id:
        raise BotNotConfigured("the Teams app id and tenant are not configured")
    usable = await credentials.usable_of_kind("bot_app")
    if not usable:
        raise BotNotConfigured("no usable bot_app credential: create one with provider teams")
    if len(usable) > 1:
        raise BotNotConfigured("several bot_app credentials are usable: disable all but one")
    secret = parse_app_secret(await secrets.decrypt(usable[0]["secret_ciphertext"]))
    return BotCredential(app_id=app_id, tenant_id=tenant_id, secret=secret)
