"""The Teams bot's app credential: a client secret or a certificate bundle (spec 2026-12-10, D5 and 7.3)."""

from __future__ import annotations

import base64
from typing import Any

import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec

from tests.unit.interactive.teams import keys, teams

APP_ID = "0f0e0d0c-0000-1111-2222-333344445555"
TENANT = "11111111-2222-3333-4444-555555555555"


def test_a_client_secret_is_one_line() -> None:
    secret = keys.client_secret()
    parsed = teams("credential").parse_app_secret(f"  {secret}\n")
    assert parsed.client_secret == secret and parsed.private_key_pem is None
    with pytest.raises(ValueError, match="one line") as refused:
        teams("credential").parse_app_secret(secret[:20] + " " + secret[20:])
    assert secret[:20] not in str(refused.value)


def test_a_bundle_gives_its_key_and_certificate_in_either_order() -> None:
    key = keys.rsa_key()
    cert = keys.certificate(key)
    for text in (keys.key_pem(key) + keys.cert_pem(cert), keys.cert_pem(cert) + keys.key_pem(key)):
        parsed = teams("credential").parse_app_secret(text)
        assert parsed.client_secret is None
        assert parsed.private_key_pem.strip() == keys.key_pem(key).strip()
        assert parsed.certificate_pem.strip() == keys.cert_pem(cert).strip()


def test_the_thumbprint_is_the_certificate_s_sha256() -> None:
    key = keys.rsa_key()
    cert = keys.certificate(key)
    parsed = teams("credential").parse_app_secret(keys.key_pem(key) + keys.cert_pem(cert))
    expected = base64.urlsafe_b64encode(cert.fingerprint(hashes.SHA256())).rstrip(b"=").decode()
    assert parsed.certificate_thumbprint == expected


@pytest.mark.parametrize(
    ("make", "says"),
    [
        (lambda: keys.key_pem(keys.rsa_key()), "bundle of a private key and its certificate"),
        (lambda: keys.cert_pem(keys.certificate(keys.rsa_key())), "bundle of a private key and its certificate"),
        (
            lambda: (
                keys.key_pem(keys.rsa_key(), passphrase=b"pass-" + b"word")
                + keys.cert_pem(keys.certificate(keys.rsa_key()))
            ),
            "encrypted",
        ),
        (
            lambda: keys.key_pem(keys.rsa_key("other")) + keys.cert_pem(keys.certificate(keys.rsa_key())),
            "no certificate in the bundle is the private key's",
        ),
        (lambda: _ec_bundle(), "must be an RSA key"),
    ],
    ids=["key-alone", "certificate-alone", "encrypted-key", "another-key-s-certificate", "an-ec-key"],
)
def test_a_bundle_that_cannot_sign_is_refused_without_repeating_it(make: Any, says: str) -> None:
    text = make()
    with pytest.raises(ValueError, match=says) as refused:
        teams("credential").parse_app_secret(text)
    body = text.splitlines()[1]
    assert body not in str(refused.value), "the refusal repeated the secret"


def _ec_bundle() -> str:
    key = ec.generate_private_key(ec.SECP256R1())
    return keys.key_pem(key) + keys.cert_pem(keys.certificate(key))


def test_the_secret_s_repr_never_shows_it() -> None:
    secret = keys.client_secret()
    parsed = teams("credential").parse_app_secret(secret)
    assert secret not in repr(parsed) and secret not in str(parsed)
    bundle = teams("credential").parse_app_secret(keys.bundle())
    assert "PRIVATE" not in repr(bundle)


class _Integration:
    def __init__(self, **config: str) -> None:
        self.config = config

    async def get(self) -> dict[str, str]:
        return dict(self.config)


class _Credentials:
    def __init__(self, *ciphertexts: str) -> None:
        self.ciphertexts = ciphertexts
        self.kinds: list[str] = []

    async def usable_of_kind(self, kind: str) -> list[dict[str, str]]:
        self.kinds.append(kind)
        return [{"id": f"cred-{i:012x}", "secret_ciphertext": c} for i, c in enumerate(self.ciphertexts)]


class _Secrets:
    async def decrypt(self, ciphertext: str) -> str:
        return ciphertext.removeprefix("enc:")


async def test_the_credential_is_the_configured_app_s_one_usable_bot_app() -> None:
    secret = keys.client_secret()
    credentials = _Credentials("enc:" + secret)
    resolved = await teams("credential").resolve_bot_credential(
        integration=_Integration(teams_app_id=APP_ID, teams_tenant_id=TENANT),
        credentials=credentials,
        secrets=_Secrets(),
    )
    assert (resolved.app_id, resolved.tenant_id, resolved.secret.client_secret) == (APP_ID, TENANT, secret)
    assert credentials.kinds == ["bot_app"]


@pytest.mark.parametrize(
    ("config", "ciphertexts", "says"),
    [
        ({"teams_app_id": APP_ID}, ("enc:x",), "app id and tenant are not configured"),
        ({"teams_app_id": APP_ID, "teams_tenant_id": TENANT}, (), "no usable bot_app credential"),
        ({"teams_app_id": APP_ID, "teams_tenant_id": TENANT}, ("enc:a", "enc:b"), "several bot_app credentials"),
    ],
    ids=["no-tenant", "no-credential", "two-credentials"],
)
async def test_a_bot_without_one_app_and_one_credential_is_not_configured(
    config: dict[str, str], ciphertexts: tuple[str, ...], says: str
) -> None:
    with pytest.raises(teams("credential").BotNotConfigured, match=says):
        await teams("credential").resolve_bot_credential(
            integration=_Integration(**config), credentials=_Credentials(*ciphertexts), secrets=_Secrets()
        )


def test_a_bundle_with_the_chain_keeps_the_certificate_of_the_key() -> None:
    key = keys.rsa_key()
    leaf = keys.certificate(key, "leaf")
    issuer = keys.certificate(keys.rsa_key("issuer"), "issuer")
    for text in (
        keys.cert_pem(issuer) + keys.key_pem(key) + keys.cert_pem(leaf),
        keys.key_pem(key) + keys.cert_pem(leaf) + keys.cert_pem(issuer),
    ):
        parsed = teams("credential").parse_app_secret(text)
        assert parsed.certificate_pem.strip() == keys.cert_pem(leaf).strip()


def test_a_bundle_of_two_keys_is_refused() -> None:
    text = (
        keys.key_pem(keys.rsa_key())
        + keys.key_pem(keys.rsa_key("other"))
        + keys.cert_pem(keys.certificate(keys.rsa_key()))
    )
    with pytest.raises(ValueError, match="one private key"):
        teams("credential").parse_app_secret(text)


def test_a_secret_larger_than_the_cap_is_refused_before_it_is_read() -> None:
    import time

    cap = teams("credential").MAX_SECRET_BYTES
    assert cap == 16 * 1024
    huge = "-----BEGIN A-----x" * 32_000
    started = time.monotonic()
    with pytest.raises(ValueError, match="larger than 16 KiB"):
        teams("credential").parse_app_secret(huge)
    assert time.monotonic() - started < 0.5


def test_reading_a_bundle_takes_time_in_proportion_to_its_size() -> None:
    """Just under the cap, the input that made the earlier reading slow takes no time."""
    import time

    near = "-----BEGIN A-----x\n" * (teams("credential").MAX_SECRET_BYTES // 20)
    started = time.monotonic()
    with pytest.raises(ValueError):
        teams("credential").parse_app_secret(near)
    assert time.monotonic() - started < 0.5
