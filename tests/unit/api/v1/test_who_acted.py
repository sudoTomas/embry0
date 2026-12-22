"""Who acted, on the routes whose body names them (``by``, ``accepted_by``, ``closed_by``): only the relay's own
credential names another person, and anyone else acts as themselves, whatever the body says
(:func:`embry0.api.answers.named_actor`, question cards step 3b). The name lands as who answered and as the dispatcher
of the job an answer starts, whom the answer rule takes for that job's starter."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock

import pytest
from httpx import ASGITransport, AsyncClient, Response

from embry0.storage.database import DatabasePool
from embry0.storage.repositories.api_keys import ApiKeysRepository
from embry0.storage.repositories.users import UsersRepository
from tests.fixtures.answer_world import BOSS, OWNER, STRANGER, world
from tests.fixtures.repository_writes import COVERED, MASTER, call, ids, repository_writes_app

pytestmark = pytest.mark.requires_postgres

SECRET = "s" * 40


async def _key(db: DatabasePool, user_id: str | None, *, scope: str, name: str) -> str:
    from embry0.api.deps import bust_api_key_cache

    _row, token = await ApiKeysRepository(db).create(name=name, scope=scope, user_id=user_id, created_by="t")
    bust_api_key_cache()
    return token


async def _una(db: DatabasePool) -> Any:
    """Una, whose identity provider does not verify her address."""
    return await UsersRepository(db).upsert_login(
        auth0_sub="sub|una", email="una@example.com", name="Una", tier="admin", email_verified=False
    )


def _sign_in_works(app: Any) -> None:
    app.state.config = app.state.config.model_copy(
        update={
            "auth0_issuer": "https://t.example.com/",
            "auth0_client_id": "cid",
            "auth0_client_secret": "sec",
            "session_secret": SECRET,
            "sso_public_origin": "https://e.example.com",
            "sso_roles_claim": "https://example.com/roles",
        }
    )


async def _as_session(app: Any, db: DatabasePool, sub: str, method: str, url: str, body: Any = None) -> Response:
    """``method url`` from the session the sign-in callback mints for ``sub``: its address only when verified."""
    from embry0.api.deps import bust_user_gate_cache
    from embry0.api.session import SESSION_COOKIE, SessionData, encode_session

    row = await db.fetchrow(
        "SELECT id, session_epoch, email, email_verified, tier FROM users WHERE auth0_sub = $1", sub
    )
    assert row is not None, f"no users row for {sub}"
    roles = ["embry0-admin"] if row["tier"] == "admin" else ["embry0-operator"]
    cookie = encode_session(
        SECRET,
        SessionData(
            sub=sub,
            email=row["email"] if row["email_verified"] else "",
            user_id=row["id"],
            name="x",
            roles=roles,
            tier=row["tier"],
            epoch=row["session_epoch"],
        ),
    )
    bust_user_gate_cache()
    async with AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://test",
        headers={"X-Requested-With": "XMLHttpRequest"},
        cookies={SESSION_COOKIE: cookie},
    ) as client:
        return await client.request(method, url, json=body)


async def _caller(app: Any, db: DatabasePool, tokens: dict[str, str], caller: str) -> tuple[Any, str]:
    """``(send, recorded)``: a function sending as ``caller``, and whom what it does is recorded as."""
    if caller == "unverified-session":
        una = await _una(db)
        _sign_in_works(app)
        return (lambda m, u, b=None: _as_session(app, db, "sub|una", m, u, b)), f"user:{una.id}"
    if caller == "verified-session":
        _sign_in_works(app)
        return (lambda m, u, b=None: _as_session(app, db, f"sub|{STRANGER}", m, u, b)), STRANGER
    if caller == "user-bound-operate-key":
        return (lambda m, u, b=None: call(app, m, u, tokens[STRANGER], b)), STRANGER
    boss = await UsersRepository(db).get_by_email(BOSS)
    if caller == "user-bound-admin-key":
        token = await _key(db, boss.id, scope="admin", name="boss-admin")
        return (lambda m, u, b=None: call(app, m, u, token, b)), BOSS
    if caller == "userless-operate-key":
        return (lambda m, u, b=None: call(app, m, u, tokens["service"], b)), "key:service"
    if caller == "userless-propose-key":
        token = await _key(db, None, scope="propose", name="assistant")
        return (lambda m, u, b=None: call(app, m, u, token, b)), OWNER
    if caller == "userless-admin-key":
        return (lambda m, u, b=None: call(app, m, u, tokens["service-admin"], b)), OWNER
    assert caller == "master", caller
    return (lambda m, u, b=None: call(app, m, u, MASTER, b)), OWNER


#: Each caller, and whether it is the relay's own credential (it names the person; anyone else is itself).
DECLINERS = [
    "unverified-session",
    "verified-session",
    "user-bound-operate-key",
    "user-bound-admin-key",
    "userless-operate-key",
    "userless-propose-key",
    "userless-admin-key",
    "master",
]


@pytest.mark.parametrize("caller", DECLINERS)
async def test_an_offer_s_answer_names_someone_else_only_from_the_relay_s_credential(
    db_with_migrations: DatabasePool, monkeypatch: pytest.MonkeyPatch, caller: str
) -> None:
    """Every caller names the repository's owner as who declined: only the relay's own credential (the master key,
    or a propose- or admin-scope key with no user) is taken at its word; a session, verified or not, an admin's
    included, and every key bound to a user are recorded as themselves, and another key with no user as itself."""
    db = db_with_migrations
    async with repository_writes_app(db, monkeypatch) as (app, _keys, _values):
        tokens = await world(app, db)
        send, recorded = await _caller(app, db, tokens, caller)
        case = ids(COVERED)["case_id"]
        declined = await send("POST", f"/api/v1/proposals/case:{case}/decline", {"by": OWNER, "reason": "no"})
        stored = (
            await db.fetchval(
                "SELECT decided_by FROM proposal_decisions WHERE proposal_id = $1 ORDER BY created_at DESC LIMIT 1",
                f"case:{case}",
            )
            if declined.status_code == 200
            else None
        )
    assert declined.status_code == 200, f"{caller}: {declined.status_code} {declined.text[:200]}"
    assert (declined.json()["by"], stored) == (recorded, recorded), (
        f"{caller} naming {OWNER}: the decline is recorded as {declined.json()['by']!r} (stored {stored!r}), "
        f"not as {recorded!r}"
    )


@pytest.mark.parametrize(
    ("caller", "relay"),
    [("unverified-session", False), ("user-bound-operate-key", False), ("userless-propose-key", True)],
)
async def test_a_snooze_is_recorded_as_whoever_answered(
    db_with_migrations: DatabasePool, monkeypatch: pytest.MonkeyPatch, caller: str, relay: bool
) -> None:
    """Later, as Decline: each caller naming the repository's owner is recorded as itself, but the relay's own
    credential, which names the person it acts for."""
    from datetime import UTC, datetime, timedelta

    db = db_with_migrations
    async with repository_writes_app(db, monkeypatch) as (app, _keys, _values):
        tokens = await world(app, db)
        send, recorded = await _caller(app, db, tokens, caller)
        case = ids(COVERED)["case_id"]
        until = (datetime.now(UTC) + timedelta(days=2)).isoformat()
        snoozed = await send("POST", f"/api/v1/proposals/case:{case}/snooze", {"by": OWNER, "until": until})
        stored = await db.fetchval(
            "SELECT decided_by FROM proposal_decisions WHERE proposal_id = $1 ORDER BY created_at DESC LIMIT 1",
            f"case:{case}",
        )
    assert (recorded == OWNER) is relay, f"set-up: {caller} is recorded as {recorded!r}"
    assert snoozed.status_code == 200, f"{caller}: {snoozed.status_code} {snoozed.text[:200]}"
    assert (snoozed.json()["by"], stored) == (recorded, recorded), (
        f"{caller} naming {OWNER}: the snooze is recorded as {snoozed.json()['by']!r} (stored {stored!r}), "
        f"not as {recorded!r}"
    )


@pytest.mark.parametrize("by", ["", "dashboard"])
async def test_a_session_without_a_verified_address_answers_an_offer_whatever_the_dashboard_sends(
    db_with_migrations: DatabasePool, monkeypatch: pytest.MonkeyPatch, by: str
) -> None:
    """A user whose address is not verified signs in with no address in the session, so the dashboard has none to
    send as ``by``: it sends none, or "dashboard". Either way the answer is taken, as the user (``user:<id>``)."""
    db = db_with_migrations
    async with repository_writes_app(db, monkeypatch) as (app, _keys, _values):
        await world(app, db)
        una = await _una(db)
        _sign_in_works(app)
        me = await _as_session(app, db, "sub|una", "GET", "/api/v1/auth/me")
        case = ids(COVERED)["case_id"]
        declined = await _as_session(
            app, db, "sub|una", "POST", f"/api/v1/proposals/case:{case}/decline", {"by": by, "reason": "no"}
        )
    assert declined.status_code == 200 and declined.json()["by"] == f"user:{una.id}", (
        f"an unverified user's dashboard sending by={by!r}: {declined.status_code} {declined.text[:200]}"
    )
    assert me.json().get("actor") == f"user:{una.id}", f"/auth/me names the session as {me.json()}"


async def test_the_relay_s_credential_must_say_who_answered(
    db_with_migrations: DatabasePool, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = db_with_migrations
    async with repository_writes_app(db, monkeypatch) as (app, _keys, _values):
        await world(app, db)
        token = await _key(db, None, scope="propose", name="assistant")
        case = ids(COVERED)["case_id"]
        declined = await call(app, "POST", f"/api/v1/proposals/case:{case}/decline", token, {"reason": "no"})
    assert declined.status_code == 422 and "names the person" in declined.text, declined.text


@pytest.mark.parametrize(
    ("caller", "closer"),
    [
        ("user-bound-admin-key", BOSS),
        ("userless-admin-key", OWNER),
        ("master", OWNER),
    ],
)
async def test_who_closed_a_case_is_named_only_by_the_relay_s_credential(
    db_with_migrations: DatabasePool, monkeypatch: pytest.MonkeyPatch, caller: str, closer: str
) -> None:
    db = db_with_migrations
    async with repository_writes_app(db, monkeypatch) as (app, _keys, _values):
        tokens = await world(app, db)
        send, _recorded = await _caller(app, db, tokens, caller)
        case = ids(COVERED)["case_id"]
        closed = await send("POST", f"/api/v1/cases/{case}/close", {"resolution_path": "non_code", "closed_by": OWNER})
    assert closed.status_code == 200, f"{caller}: {closed.status_code} {closed.text[:200]}"
    assert closed.json()["closed_by"] == closer, f"{caller} naming {OWNER}: closed by {closed.json()['closed_by']!r}"


class _OpenDraft:
    """The forge, reading the case's draft as open."""

    async def get_issue(self, repo: str, number: int) -> dict[str, Any]:
        return {"number": number, "title": "A finding", "body": "", "html_url": "u", "state": "open", "labels": []}


@pytest.mark.parametrize(
    ("caller", "starter"),
    [
        ("unverified-session", None),
        ("user-bound-operate-key", STRANGER),
        ("userless-operate-key", "key:service"),
        ("userless-merge-key", OWNER),
    ],
)
async def test_who_accepted_a_finding_is_its_job_s_starter_and_only_the_relay_names_someone(
    db_with_migrations: DatabasePool, monkeypatch: pytest.MonkeyPatch, caller: str, starter: str | None
) -> None:
    """A finding's yes names the job's dispatcher: only the relay's credential (the approval chat's merge key with no
    user) names the person it acts for; anyone else starts it as themselves."""
    db = db_with_migrations
    async with repository_writes_app(db, monkeypatch) as (app, _keys, _values):
        tokens = await world(app, db)
        app.state.github_issues_client = _OpenDraft()
        execute = AsyncMock(return_value="job-accepted")
        monkeypatch.setattr(app.state.issue_executor, "execute", execute)
        if caller == "userless-merge-key":
            token = await _key(db, None, scope="merge", name="approval-chat")
            send, expected = (lambda m, u, b=None: call(app, m, u, token, b)), OWNER
        else:
            send, expected = await _caller(app, db, tokens, caller)
        case = ids(COVERED)["case_id"]
        accepted = await send("POST", f"/api/v1/cases/{case}/accept", {"accepted_by": OWNER})
    expected = starter or expected
    assert accepted.status_code == 202, f"{caller}: {accepted.status_code} {accepted.text[:200]}"
    dispatched = execute.await_args.kwargs.get("dispatched_by")
    assert (accepted.json()["accepted_by"], dispatched) == (expected, expected), (
        f"{caller} naming {OWNER}: accepted as {accepted.json()['accepted_by']!r}, its job dispatched by {dispatched!r}"
    )


@pytest.mark.parametrize(
    "caller", ["unverified-session", "verified-session", "user-bound-operate-key", "userless-propose-key"]
)
async def test_a_finding_on_offer_is_started_as_whoever_answered(
    db_with_migrations: DatabasePool, monkeypatch: pytest.MonkeyPatch, caller: str
) -> None:
    """Start on a finding offered as ``case:<id>``: its job is dispatched by who answered, decided once, a user without
    a verified address included (``user:<id>``, a form no request may give, is passed as who acted, not as a name)."""
    db = db_with_migrations
    async with repository_writes_app(db, monkeypatch) as (app, _keys, _values):
        tokens = await world(app, db)
        app.state.github_issues_client = _OpenDraft()
        execute = AsyncMock(return_value="job-accepted")
        monkeypatch.setattr(app.state.issue_executor, "execute", execute)
        send, expected = await _caller(app, db, tokens, caller)
        case = ids(COVERED)["case_id"]
        accepted = await send("POST", f"/api/v1/proposals/case:{case}/accept", {"by": OWNER})
        dispatched = execute.await_args.kwargs.get("dispatched_by") if execute.await_args else None
        stored = await db.fetchval(
            "SELECT decided_by FROM proposal_decisions WHERE proposal_id = $1 ORDER BY created_at DESC LIMIT 1",
            f"case:{case}",
        )
    assert accepted.status_code == 202, f"{caller}: {accepted.status_code} {accepted.text[:200]}"
    assert (dispatched, stored) == (expected, expected), (
        f"{caller} starting a finding: dispatched by {dispatched!r}, the yes recorded as {stored!r}"
    )


async def test_the_watcher_s_auto_accept_starts_a_finding_as_itself_with_authentication_on(
    db_with_migrations: DatabasePool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """What the watcher's auto-accept calls, with a request no session or key made (``app_request``), outside
    ``AUTH_DEV_MODE``: the finding's job starts as ``embry0:auto-accept``, which it passes as who acted; nothing on the
    path asks who the request is."""
    from embry0.api.v1.cases import accept_case_as
    from embry0.api.v1.organizations import app_request
    from embry0.orchestration.dispatch_actors import AUTO_ACCEPT

    db = db_with_migrations
    async with repository_writes_app(db, monkeypatch) as (app, _keys, _values):
        await world(app, db)
        assert not app.state.config.auth_dev_mode, "set-up: authentication is on"
        app.state.github_issues_client = _OpenDraft()
        execute = AsyncMock(return_value="job-auto")
        monkeypatch.setattr(app.state.issue_executor, "execute", execute)
        case = ids(COVERED)["case_id"]
        result = await accept_case_as(case, app_request(app), app.state.healing_cases_repo, actor=AUTO_ACCEPT)
        dispatched = execute.await_args.kwargs.get("dispatched_by") if execute.await_args else None
    assert (result.get("accepted_by"), result.get("job_id"), dispatched) == (AUTO_ACCEPT, "job-auto", AUTO_ACCEPT), (
        f"the watcher's auto-accept: {result}; its job dispatched by {dispatched!r}"
    )
