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

#: A PEM block: its label and its whole text.
_PEM_BLOCK: Final = re.compile(r"-----BEGIN ([A-Z ]+)-----.*?-----END \1-----", re.S)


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
    client secret nor a PEM bundle of an unencrypted RSA private key and its own certificate."""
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

    blocks = {match.group(1): match.group(0) for match in _PEM_BLOCK.finditer(text)}
    if "ENCRYPTED PRIVATE KEY" in blocks:
        raise ValueError("the private key is encrypted: export it without a passphrase")
    key_pem = blocks.get("PRIVATE KEY") or blocks.get("RSA PRIVATE KEY")
    cert_pem = blocks.get("CERTIFICATE")
    if key_pem is None or cert_pem is None:
        raise ValueError("a certificate secret is a PEM bundle of a private key and its certificate")
    try:
        key = serialization.load_pem_private_key(key_pem.encode(), password=None)
    except (TypeError, ValueError):
        raise ValueError("the private key does not read: it must be an unencrypted PEM key") from None
    try:
        certificate = x509.load_pem_x509_certificate(cert_pem.encode())
    except ValueError:
        raise ValueError("the certificate does not read") from None
    if not isinstance(key, rsa.RSAPrivateKey):
        raise ValueError("the private key must be an RSA key: the client assertion is signed with RS256")
    public = certificate.public_key()
    if not isinstance(public, rsa.RSAPublicKey) or public.public_numbers() != key.public_key().public_numbers():
        raise ValueError("the certificate is not the private key's")
    return AppSecret(private_key_pem=key_pem, certificate_pem=cert_pem)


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
