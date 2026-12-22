"""SSO callback id_token validation (#506).

The callback is driven end to end: a stub token endpoint hands back an
RS256 id_token signed with a locally generated key, and a stub JWKS
endpoint serves the public half. Pins accept / reject / key-rotation so a
JOSE library change cannot break SSO login with the suite still green.
"""

from __future__ import annotations

import time
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from joserfc import jwt
from joserfc.jwk import RSAKey

from embry0.api.session import STATE_COOKIE, encode_state
from tests.unit.api.test_sso_auth import SECRET, _app, _config

ISSUER = "https://tenant.example.com/"
CLIENT_ID = "client-id"
NONCE = "nonce-123"
TOKEN_URL = "https://tenant.example.com/oauth/token"
JWKS_URL = "https://tenant.example.com/.well-known/jwks.json"

KEY = RSAKey.generate_key(2048, parameters={"kid": "key-1"}, private=True)
ROTATED = RSAKey.generate_key(2048, parameters={"kid": "key-2"}, private=True)
OTHER = RSAKey.generate_key(2048, parameters={"kid": "key-1"}, private=True)  # same kid, wrong key


def _jwks(*keys: RSAKey) -> dict[str, Any]:
    return {"keys": [k.as_dict(private=False) for k in keys]}


def _id_token(key: RSAKey = KEY, **overrides: Any) -> str:
    now = int(time.time())
    claims = {
        "iss": ISSUER,
        "aud": CLIENT_ID,
        "sub": "auth0|u1",
        "email": "u@example.com",
        "name": "U",
        "nonce": NONCE,
        "iat": now,
        "exp": now + 600,
        "https://example.com/roles": ["embry0-admin"],
    }
    claims.update(overrides)
    return jwt.encode({"alg": "RS256", "kid": key.kid}, claims, key)


class _Idp:
    """The two IdP endpoints the callback calls, served from memory."""

    def __init__(self, id_token: str, jwks: dict[str, Any]) -> None:
        self.id_token = id_token
        self.jwks = jwks
        self.jwks_fetches = 0

    def handler(self, request: httpx.Request) -> httpx.Response:
        if str(request.url) == TOKEN_URL:
            return httpx.Response(200, json={"id_token": self.id_token})
        if str(request.url) == JWKS_URL:
            self.jwks_fetches += 1
            return httpx.Response(200, json=self.jwks)
        return httpx.Response(404)


def _callback(monkeypatch, idp: _Idp, cached_jwks: dict[str, Any] | None = None, users: Any = None) -> httpx.Response:
    import embry0.api.v1.auth_session as auth_session

    real_client = httpx.AsyncClient

    def _client(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
        return real_client(*args, transport=httpx.MockTransport(idp.handler), **kwargs)

    monkeypatch.setattr(auth_session.httpx, "AsyncClient", _client)
    app = _app(_config())
    app.state.oidc_metadata = {"token_endpoint": TOKEN_URL, "jwks_uri": JWKS_URL}
    if cached_jwks is not None:
        app.state.oidc_jwks = cached_jwks
    if users is not None:
        app.state.users_repo = users
    client = TestClient(app)
    client.cookies.set(STATE_COOKIE, encode_state(SECRET, {"state": "st", "nonce": NONCE, "verifier": "v"}))
    return client.get("/api/v1/auth/callback?code=c&state=st", follow_redirects=False)


def test_a_valid_rs256_id_token_logs_in(monkeypatch):
    resp = _callback(monkeypatch, _Idp(_id_token(), _jwks(KEY)))
    assert resp.status_code == 303, f"valid id_token refused: {resp.status_code} {resp.text}"
    assert resp.headers["location"] == "/"
    assert "embry0_session=" in resp.headers.get("set-cookie", "")


@pytest.mark.parametrize(
    "token",
    [
        pytest.param(lambda: _id_token(aud="someone-else"), id="wrong-aud"),
        pytest.param(lambda: _id_token(iss="https://evil.example.com/"), id="wrong-iss"),
        pytest.param(lambda: _id_token(exp=int(time.time()) - 60, iat=int(time.time()) - 660), id="expired"),
        pytest.param(lambda: _id_token(key=OTHER), id="bad-signature"),
        pytest.param(
            lambda: _id_token().rsplit(".", 1)[0] + "." + _id_token(sub="auth0|other").rsplit(".", 1)[1],
            id="tampered-signature",
        ),
    ],
)
def test_an_invalid_id_token_is_refused(monkeypatch, token):
    resp = _callback(monkeypatch, _Idp(token(), _jwks(KEY)))
    assert resp.status_code == 400, f"invalid id_token accepted: {resp.status_code}"
    assert resp.json()["detail"] == "ID token validation failed"
    assert "embry0_session=" not in resp.headers.get("set-cookie", "")


def test_a_rotated_key_is_picked_up_by_one_jwks_refresh(monkeypatch):
    """The cached JWKS lacks the new kid; the refreshed one has it."""
    idp = _Idp(_id_token(key=ROTATED), _jwks(KEY, ROTATED))
    resp = _callback(monkeypatch, idp, cached_jwks=_jwks(KEY))
    assert resp.status_code == 303, f"rotated key refused: {resp.status_code} {resp.text}"
    assert idp.jwks_fetches == 1


def test_a_key_missing_after_refresh_is_refused(monkeypatch):
    idp = _Idp(_id_token(key=ROTATED), _jwks(KEY))
    resp = _callback(monkeypatch, idp, cached_jwks=_jwks(KEY))
    assert resp.status_code == 400
    assert idp.jwks_fetches == 1


def test_a_nonce_mismatch_is_refused(monkeypatch):
    resp = _callback(monkeypatch, _Idp(_id_token(nonce="replayed"), _jwks(KEY)))
    assert resp.status_code == 400
    assert resp.json()["detail"] == "Nonce mismatch"


def test_a_cached_jwks_that_has_the_key_is_not_refetched(monkeypatch):
    idp = _Idp(_id_token(), _jwks(KEY))
    resp = _callback(monkeypatch, idp, cached_jwks=_jwks(KEY))
    assert resp.status_code == 303
    assert idp.jwks_fetches == 0, "the JWKS was fetched although the cached set had the key"


class _Users:
    """The users table as the callback writes it: each sign-in it was handed, and the row it records."""

    def __init__(self, recorded_email: str) -> None:
        self.recorded_email = recorded_email
        self.sign_ins: list[dict[str, Any]] = []

    async def upsert_login(self, **sign_in: Any) -> Any:
        from types import SimpleNamespace

        self.sign_ins.append(sign_in)
        return SimpleNamespace(
            id="usr-signed",
            session_epoch=1,
            disabled=False,
            email=self.recorded_email,
            email_verified=bool(sign_in.get("email_verified")) and bool(self.recorded_email),
        )


@pytest.mark.parametrize(
    ("claims", "verified"),
    [
        pytest.param({"email_verified": True}, True, id="verified"),
        pytest.param({"email_verified": False}, False, id="not-verified"),
        pytest.param({}, False, id="no-claim"),
        pytest.param({"email_verified": "true"}, True, id="the-string-true"),
        pytest.param({"email_verified": " TRUE "}, True, id="the-string-true-in-another-case"),
        pytest.param({"email_verified": "yes"}, False, id="another-string"),
        pytest.param({"email_verified": 1}, False, id="a-number"),
    ],
)
def test_a_sign_in_says_whether_the_provider_verified_its_address(monkeypatch, claims, verified):
    """Only a provider's ``email_verified: true``, or the string ``"true"`` in any case (some providers send it so),
    lets a sign-in be matched to an existing user by its address (UsersRepository.upsert_login); anything else, the
    claim absent included, is not verified."""
    users = _Users("u@example.com")
    resp = _callback(monkeypatch, _Idp(_id_token(**claims), _jwks(KEY)), users=users)
    assert resp.status_code == 303, f"the sign-in was refused: {resp.status_code} {resp.text}"
    assert [s.get("email_verified") for s in users.sign_ins] == [verified], (
        f"the sign-in with {claims} was handed to the users table as {users.sign_ins}"
    )


@pytest.mark.parametrize(
    ("recorded", "claims"),
    [
        pytest.param("", {}, id="recorded-with-none"),
        pytest.param("own@example.com", {"email_verified": True}, id="the-row-keeps-its-own"),
    ],
)
def test_a_session_carries_the_address_embry0_recorded_not_the_one_claimed(monkeypatch, recorded, claims):
    """When another user holds the address a sign-in claims, embry0 does not record it on this sign-in's row (which
    keeps the address it had, or none), and the session carries what the row records: the claimed address does not
    ride the session to act as that user."""
    from embry0.api.session import SESSION_COOKIE, decode_session

    users = _Users(recorded)
    resp = _callback(monkeypatch, _Idp(_id_token(email="kate@example.com", **claims), _jwks(KEY)), users=users)
    assert resp.status_code == 303, resp.text
    cookie = resp.cookies.get(SESSION_COOKIE)
    session = decode_session(SECRET, cookie, max_age=3600) if cookie else None
    assert session is not None and session.email == recorded, (
        f"the session carries {getattr(session, 'email', None)!r}, the row records {recorded!r}"
    )


@pytest.mark.parametrize(
    ("claims", "carried"),
    [
        pytest.param({"email_verified": True}, "kate@example.com", id="verified"),
        pytest.param({"email_verified": False}, "", id="not-verified"),
    ],
)
def test_a_session_carries_its_address_only_when_verified_and_its_user_either_way(monkeypatch, claims, carried):
    """The session names the users row it was recorded on, and its address only when the address is verified: an
    unverified one is no one's, so what the session does is recorded as ``user:<id>``."""
    from embry0.api.session import SESSION_COOKIE, decode_session

    users = _Users("kate@example.com")
    resp = _callback(monkeypatch, _Idp(_id_token(email="kate@example.com", **claims), _jwks(KEY)), users=users)
    assert resp.status_code == 303, resp.text
    cookie = resp.cookies.get(SESSION_COOKIE)
    session = decode_session(SECRET, cookie, max_age=3600) if cookie else None
    assert session is not None and (session.email, getattr(session, "user_id", None)) == (carried, "usr-signed"), (
        f"the session carries {getattr(session, 'email', None)!r} for {getattr(session, 'user_id', None)!r}"
    )


@pytest.mark.parametrize(
    ("claims", "carried"),
    [
        pytest.param({"email_verified": False}, "", id="not-verified"),
        pytest.param({}, "", id="no-claim"),
        pytest.param({"email_verified": True}, "kate@example.com", id="verified"),
    ],
)
def test_with_no_users_repository_a_session_carries_only_a_verified_address(monkeypatch, claims, carried):
    """With no users table to record the sign-in on, the session carries the claimed address only when the identity
    provider verified it: it fails closed, as with one."""
    from embry0.api.session import SESSION_COOKIE, decode_session

    resp = _callback(monkeypatch, _Idp(_id_token(email="kate@example.com", **claims), _jwks(KEY)), users=None)
    assert resp.status_code == 303, resp.text
    session = decode_session(SECRET, resp.cookies.get(SESSION_COOKIE), max_age=3600)
    assert session is not None and session.email == carried, (
        f"with no users repository the session for {claims} carries {session.email!r}"
    )
