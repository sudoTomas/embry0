"""The Teams pieces as a deployment runs them: each reads the integration configuration and the registry's credential
when it needs them (spec 2026-12-10, section 7). Production cannot work without this wiring, and every piece would
construct happily without it, so it is pinned here."""

from __future__ import annotations

import asyncio
import json
import time
from typing import Any
from urllib.parse import parse_qs

import httpx
import pytest

from tests.unit.interactive.teams import botframework, keys, teams

CATALOG = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
CONFIG = {
    "teams_app_id": botframework.APP_ID,
    "teams_tenant_id": botframework.TENANT,
    "teams_catalog_app_id": CATALOG,
    "bot_public_base_url": "https://bot.example.org",
}


class _Integration:
    async def get(self) -> dict[str, Any]:
        return dict(CONFIG)


class _Credentials:
    def __init__(self, secret: str) -> None:
        self.secret = secret

    async def usable_of_kind(self, kind: str) -> list[dict[str, Any]]:
        assert kind == "bot_app"
        return [{"id": "cred-000000000001", "secret_ciphertext": "enc:" + self.secret}]


class _Secrets:
    async def decrypt(self, ciphertext: str) -> str:
        return ciphertext.removeprefix("enc:")


class _Microsoft:
    """The Bot Framework's metadata and keys, the token endpoint and Graph, recording each request."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        url = str(request.url)
        if url == teams("verifier").OPENID_METADATA_URL:
            return httpx.Response(
                200, json={"jwks_uri": botframework.JWKS_URI, "id_token_signing_alg_values_supported": ["RS256"]}
            )
        if url == botframework.JWKS_URI:
            public = botframework.key("teams-key").as_dict(private=False)
            entry = {"kty": "RSA", "kid": "teams-key", "n": public["n"], "e": public["e"], "endorsements": ["msteams"]}
            return httpx.Response(200, json={"keys": [entry]})
        if url.startswith("https://login.microsoftonline.com/"):
            return httpx.Response(200, json={"access_token": "at-" + keys.client_secret(), "expires_in": 3600})
        if request.method == "GET":
            return httpx.Response(200, json={"value": []})
        return httpx.Response(201)


def _runtime(secret: str) -> tuple[Any, _Microsoft]:
    microsoft = _Microsoft()
    http = httpx.AsyncClient(transport=httpx.MockTransport(microsoft))
    runtime = teams("runtime").build_teams(
        integration=_Integration(),
        credentials=_Credentials(secret),
        secrets=_Secrets(),
        people=None,
        conversations=None,
        http=http,
    )
    return runtime, microsoft


async def test_the_verifier_reads_the_configured_app_and_microsoft_s_keys() -> None:
    runtime, microsoft = _runtime(keys.client_secret())
    token = botframework.token(now=time.time())
    verified = await runtime.verifier.verify(f"Bearer {token}", botframework.activity())
    assert verified.claims["aud"] == botframework.APP_ID
    assert [str(r.url) for r in microsoft.requests] == [teams("verifier").OPENID_METADATA_URL, botframework.JWKS_URI]


async def test_tokens_sign_in_as_the_configured_app_with_the_registry_s_credential() -> None:
    secret = keys.client_secret()
    runtime, microsoft = _runtime(secret)
    await runtime.tokens.token(teams("connector").CONNECTOR_SCOPE)
    (request,) = microsoft.requests
    assert str(request.url) == f"https://login.microsoftonline.com/{botframework.TENANT}/oauth2/v2.0/token"
    form = parse_qs(request.content.decode())
    assert form["client_id"] == [botframework.APP_ID] and form["client_secret"] == [secret]


async def test_graph_installs_the_configured_catalog_app() -> None:
    runtime, microsoft = _runtime(keys.client_secret())
    assert await runtime.graph.install("pat@example.com") == "requested"
    post = microsoft.requests[-1]
    assert post.method == "POST" and json.loads(post.content) == {
        "teamsApp@odata.bind": f"https://graph.microsoft.com/v1.0/appCatalogs/teamsApps/{CATALOG}"
    }
    assert runtime.channel.name == "teams"
    await runtime.aclose()
    assert runtime.http.is_closed


async def test_a_script_opens_it_from_the_orchestrator_s_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """The smoke script's runtime is built as the orchestrator's is: its database, its secrets, its credential."""
    import embry0.storage.database as database

    opened_pools: list[Any] = []

    class _Pool:
        def __init__(self, url: str, **kwargs: Any) -> None:
            self.url = url
            self.closed = False
            opened_pools.append(self)

        async def connect(self) -> None:
            pass

        async def close(self) -> None:
            self.closed = True

    monkeypatch.setattr(database, "DatabasePool", _Pool)
    monkeypatch.setenv("DATABASE_URL", "postgresql://embry0@db.example.org/embry0")
    monkeypatch.setenv("ENVIRONMENT_SECRET_KEY", "k" * 44)
    opened = await teams("runtime").open_from_environment()
    (pool,) = opened_pools
    assert pool.url == "postgresql://embry0@db.example.org/embry0"
    assert opened.conversations._db is pool and opened.integration._db is pool
    assert opened.teams.channel.name == "teams"
    await opened.aclose()
    assert pool.closed and opened.teams.http.is_closed


async def test_the_configuration_is_read_at_most_every_few_seconds() -> None:
    cached = getattr(teams("runtime"), "CachedSettings", None)
    assert cached is not None, "the app id and tenant are read at most every few seconds, not on every request"
    reads: list[int] = []

    class Integration:
        async def get(self) -> dict[str, Any]:
            reads.append(1)
            return dict(CONFIG, teams_app_id=str(len(reads)))

    clock = [1000.0]
    settings = cached(Integration(), clock=lambda: clock[0])
    assert [await settings.get("teams_app_id") for _ in range(50)] == ["1"] * 50
    clock[0] += teams("runtime").SETTINGS_SECONDS - 0.1
    assert await settings.get("teams_app_id") == "1"
    clock[0] += 0.1
    assert await settings.get("teams_app_id") == "2", "a change takes effect within the window"
    assert len(reads) == 2


async def test_many_requests_read_the_configuration_once() -> None:
    reads: list[int] = []

    class Integration:
        async def get(self) -> dict[str, Any]:
            reads.append(1)
            return dict(CONFIG)

    microsoft = _Microsoft()
    runtime = teams("runtime").build_teams(
        integration=Integration(),
        credentials=_Credentials(keys.client_secret()),
        secrets=_Secrets(),
        people=None,
        conversations=None,
        http=httpx.AsyncClient(transport=httpx.MockTransport(microsoft)),
    )
    for _ in range(100):
        await runtime.verifier.verify(f"Bearer {botframework.token(now=time.time())}", botframework.activity())
    assert len(reads) == 1, f"100 verified requests read the configuration {len(reads)} times"


async def test_a_failing_store_serves_the_last_good_read_for_a_while_then_refuses() -> None:
    clock = [1000.0]
    reads: list[bool] = []
    failing = [False]

    class Integration:
        async def get(self) -> dict[str, Any]:
            reads.append(failing[0])
            if failing[0]:
                raise ConnectionError("the database is down")
            return dict(CONFIG)

    settings = teams("runtime").CachedSettings(Integration(), clock=lambda: clock[0])

    async def read() -> str:
        try:
            return await settings.get("teams_app_id")
        except Exception as exc:  # noqa: BLE001 - what the test reads is which exception
            return f"raised {type(exc).__name__}"

    assert await read() == botframework.APP_ID
    failing[0] = True
    clock[0] += 10
    assert [await read() for _ in range(20)] == [botframework.APP_ID] * 20, "the last good read serves"
    assert reads == [False, True], f"a failing store is asked once in a few seconds, not per request: {reads}"
    clock[0] += teams("runtime").SETTINGS_SECONDS
    assert await read() == botframework.APP_ID and reads == [False, True, True]
    clock[0] = 1000.0 + 300
    assert await read() == "raised SettingsUnavailable", "five minutes after the last good read, nothing is served"
    failing[0] = False
    clock[0] += teams("runtime").SETTINGS_SECONDS
    assert await read() == botframework.APP_ID, "the store answering again is read again"


async def test_with_no_good_read_a_failing_store_is_asked_once_per_window() -> None:
    clock = [1000.0]
    reads: list[int] = []

    class Integration:
        async def get(self) -> dict[str, Any]:
            reads.append(1)
            raise ConnectionError("the database is down")

    settings = teams("runtime").CachedSettings(Integration(), clock=lambda: clock[0])
    raised = []
    for _ in range(50):
        try:
            await settings.get("teams_app_id")
        except Exception as exc:  # noqa: BLE001 - what the test reads is which exception
            raised.append(type(exc).__name__)
    assert len(reads) == 1, f"50 requests read a failing store {len(reads)} times, not once"
    assert set(raised) == {"SettingsUnavailable"}, raised


class _Hangs:
    """A store that answers once, then hangs (a pool with no free connection, a database that does not answer) until
    released."""

    def __init__(self) -> None:
        self.reads = 0
        self.hang = False
        self.release = asyncio.Event()

    async def get(self) -> dict[str, Any]:
        self.reads += 1
        if self.hang:
            await self.release.wait()
        return dict(CONFIG)


async def test_a_read_that_hangs_holds_up_no_request_while_a_held_read_serves(monkeypatch: pytest.MonkeyPatch) -> None:
    runtime = teams("runtime")
    monkeypatch.setattr(runtime, "SETTINGS_READ_SECONDS", 0.3, raising=False)
    clock = [1000.0]
    store = _Hangs()
    settings = runtime.CachedSettings(store, clock=lambda: clock[0])
    assert await settings.get("teams_app_id") == botframework.APP_ID
    store.hang = True
    clock[0] += 10  # a read is due; the held one is 10 s old, well within five minutes
    reading = asyncio.ensure_future(settings.get("teams_app_id"))
    await asyncio.sleep(0.01)
    try:
        others = await asyncio.wait_for(asyncio.gather(*(settings.get("teams_app_id") for _ in range(50))), 0.15)
    except TimeoutError:
        others = []
    assert others == [botframework.APP_ID] * 50, "requests arriving during a hanging read are served the held read"
    try:
        first = await asyncio.wait_for(reading, 2.0)
    except TimeoutError:
        first = "still waiting after 2 s"
    assert first == botframework.APP_ID, f"the request that started the read is answered when it times out: {first}"
    assert store.reads == 2, f"one read hung, and no request started another: {store.reads}"
    store.release.set()


async def test_a_read_that_hangs_with_nothing_held_is_given_up(monkeypatch: pytest.MonkeyPatch) -> None:
    runtime = teams("runtime")
    monkeypatch.setattr(runtime, "SETTINGS_READ_SECONDS", 0.3, raising=False)
    store = _Hangs()
    store.hang = True
    settings = runtime.CachedSettings(store, clock=lambda: 1000.0)

    async def outcome() -> str:
        try:
            return await settings.get("teams_app_id")
        except Exception as exc:  # noqa: BLE001 - what the test reads is which exception
            return type(exc).__name__

    try:
        results = await asyncio.wait_for(asyncio.gather(*(outcome() for _ in range(20))), 2.0)
    except TimeoutError:
        results = ["still waiting after 2 s"]
    assert results == ["SettingsUnavailable"] * 20, f"a hanging read with nothing held: {sorted(set(results))}"
    assert store.reads == 1, f"20 requests started {store.reads} reads of a hanging store"
    store.release.set()


class _HangsLikeAsyncpg(_Hangs):
    """A store whose cancellation itself waits for the server, as asyncpg's does: a cancelled query's connection goes
    back to its pool (``Pool.release``, shielded, with no timeout) only once the server acknowledges the cancel."""

    cancelled = 0

    async def get(self) -> dict[str, Any]:
        self.reads += 1
        if self.hang:
            try:
                await self.release.wait()
            except asyncio.CancelledError:
                self.cancelled += 1
                raise
            finally:
                await asyncio.shield(self.release.wait())
        return dict(CONFIG)


async def _within(awaitable: Any, seconds: float) -> Any:
    """What ``awaitable`` gives, the name of what it raises, or that it was still waiting after ``seconds``."""
    try:
        return await asyncio.wait_for(awaitable, seconds)
    except TimeoutError:
        return f"still waiting after {seconds} s"
    except Exception as exc:  # noqa: BLE001 - what the test reads is which exception
        return type(exc).__name__


async def test_a_read_whose_cancellation_waits_on_the_server_holds_up_no_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The request that started a hanging read is answered when it times out, though cancelling the read waits on the
    server; past five minutes requests are refused at once; and no second read starts while that one is unfinished, so
    at most one connection is ever stuck."""
    runtime = teams("runtime")
    monkeypatch.setattr(runtime, "SETTINGS_READ_SECONDS", 0.3, raising=False)
    clock = [1000.0]
    store = _HangsLikeAsyncpg()
    settings = runtime.CachedSettings(store, clock=lambda: clock[0])
    assert await settings.get("teams_app_id") == botframework.APP_ID
    store.hang = True
    clock[0] += 10
    try:
        first = await _within(settings.get("teams_app_id"), 2.0)
        assert first == botframework.APP_ID, f"the request that started the read: {first}"
        clock[0] += 299  # the held read is past five minutes; the stuck one was given up on not quite five ago
        late = await asyncio.gather(*(_within(settings.get("teams_app_id"), 2.0) for _ in range(20)))
        assert late == ["SettingsUnavailable"] * 20, f"past five minutes, while the read is unfinished: {set(late)}"
        assert store.reads == 2, f"a read started while the stuck one was unfinished: {store.reads} reads"
        assert store.cancelled == 1, "the read that timed out is cancelled, not left running"
    finally:
        store.hang = False
        store.release.set()  # a read left hanging would hold up the event loop's teardown
    await asyncio.sleep(0.05)
    assert await settings.get("teams_app_id") == botframework.APP_ID, "once it finishes, the next read runs"
    assert store.reads == 3


async def test_with_nothing_held_requests_wait_for_the_read_in_progress() -> None:
    """A request arriving during a read waits for it when no read is held: it is not refused while the read that
    would serve it is about to finish."""

    class Slow:
        reads = 0

        async def get(self) -> dict[str, Any]:
            Slow.reads += 1
            await asyncio.sleep(0.05)
            return dict(CONFIG)

    settings = teams("runtime").CachedSettings(Slow(), clock=lambda: 1000.0)
    results = await asyncio.gather(*(_within(settings.get("teams_app_id"), 2.0) for _ in range(20)))
    assert results == [botframework.APP_ID] * 20, f"requests during the first read: {sorted(set(results))}"
    assert Slow.reads == 1


async def test_a_cancelled_read_counts_as_failed(monkeypatch: pytest.MonkeyPatch) -> None:
    """A read cancelled with its request is spaced like a failed one: the next request does not read at once."""
    runtime = teams("runtime")
    monkeypatch.setattr(runtime, "SETTINGS_READ_SECONDS", 5.0, raising=False)
    store = _Hangs()
    store.hang = True
    settings = runtime.CachedSettings(store, clock=lambda: 1000.0)
    try:
        for _ in range(5):
            request = asyncio.ensure_future(settings.get("teams_app_id"))
            await asyncio.sleep(0.02)
            request.cancel()
            await asyncio.gather(request, return_exceptions=True)
            await asyncio.sleep(0)
        assert store.reads == 1, f"5 cancelled requests started {store.reads} reads within the failure spacing"
    finally:
        store.release.set()


async def test_a_read_cancelled_with_its_request_is_cancelled_and_holds_back_the_next() -> None:
    """The request that started a read is cancelled: the read is cancelled too, and while its cancellation waits on
    the server no other read starts, however long after."""
    clock = [1000.0]
    store = _HangsLikeAsyncpg()
    store.hang = True
    settings = teams("runtime").CachedSettings(store, clock=lambda: clock[0])
    try:
        request = asyncio.ensure_future(settings.get("teams_app_id"))
        await asyncio.sleep(0.02)
        request.cancel()
        await asyncio.gather(request, return_exceptions=True)
        assert store.cancelled == 1, "the read is cancelled with the request that started it"
        clock[0] += 60  # well past the failure's spacing
        later = await _within(settings.get("teams_app_id"), 1.0)
        assert (later, store.reads) == ("SettingsUnavailable", 1), f"while the cancelled read is unfinished: {later}"
    finally:
        store.release.set()


async def test_a_read_that_never_finishes_holds_back_the_next_for_five_minutes_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A connection that never answers (half-open: its cancellation is never acknowledged) holds back the next read
    for five minutes after it was given up on, not for good: then another read is tried, on another connection."""
    runtime = teams("runtime")
    monkeypatch.setattr(runtime, "SETTINGS_READ_SECONDS", 0.2, raising=False)
    clock = [1000.0]
    store = _HangsLikeAsyncpg()
    settings = runtime.CachedSettings(store, clock=lambda: clock[0])
    assert await settings.get("teams_app_id") == botframework.APP_ID
    store.hang = True
    clock[0] += 10
    try:
        assert await _within(settings.get("teams_app_id"), 2.0) == botframework.APP_ID, "the held read serves"
        given_up = clock[0]
        store.hang = False  # the database is healthy: only that one connection never answers
        clock[0] = given_up + 299.9
        before = await _within(settings.get("teams_app_id"), 2.0)
        assert (before, store.reads) == ("SettingsUnavailable", 2), (
            f"within five minutes of giving up on it, no read starts beside the stuck one: {before}"
        )
        clock[0] = given_up + 300
        after = await _within(settings.get("teams_app_id"), 2.0)
        assert (after, store.reads) == (botframework.APP_ID, 3), (
            f"five minutes after giving up on it, another read is tried and serves: {after}"
        )
    finally:
        store.release.set()


async def test_a_read_given_up_on_leaves_no_error_unretrieved(monkeypatch: pytest.MonkeyPatch) -> None:
    """A read given up on that ends in an error, once its cancellation is answered, has that error taken: asyncio
    would otherwise log "Task exception was never retrieved" when the read is collected."""
    import gc

    runtime = teams("runtime")
    monkeypatch.setattr(runtime, "SETTINGS_READ_SECONDS", 0.05, raising=False)
    release = asyncio.Event()

    class LosesItsConnection:
        async def get(self) -> dict[str, Any]:
            try:
                await release.wait()
            except asyncio.CancelledError:
                raise ConnectionResetError("the connection was lost while the read was cancelled") from None
            return dict(CONFIG)

    loop = asyncio.get_running_loop()
    logged: list[str] = []
    loop.set_exception_handler(lambda _loop, context: logged.append(str(context.get("message", ""))))
    try:
        settings = runtime.CachedSettings(LosesItsConnection(), clock=lambda: 1000.0)
        assert await _within(settings.get("teams_app_id"), 2.0) == "SettingsUnavailable"
        await asyncio.sleep(0.05)  # the read ends, in its error
        del settings
        gc.collect()
        await asyncio.sleep(0)
    finally:
        loop.set_exception_handler(None)
        release.set()
    assert not [m for m in logged if "never retrieved" in m], (
        f"an abandoned read's error was left unretrieved: {logged}"
    )


async def test_the_identity_mapper_looks_the_account_up_with_the_connector_and_links_its_person() -> None:
    """Production builds the mapper with the Connector's member lookup and the people it is given: a press or install
    naming an unknown account is looked up, and linked to the one person with its email."""
    from types import SimpleNamespace

    from embry0.interactive.channel import Address, PlatformIdentity

    linked: list[tuple[str, str, str, str | None]] = []
    person = SimpleNamespace(id="per-0123456789ab", disabled=False, identities=(), email="pat@example.com")

    class People:
        async def by_identity(self, kind: str, value: str) -> Any:
            return None

        async def by_email(self, email: str) -> Any:
            return person if email == "pat@example.com" else None

        async def add_identity_by_email(
            self, person_id: str, kind: str, value: str, *, email: str, actor: str, via: str
        ) -> Any:
            linked.append((person_id, kind, value, via))
            return person

    class Microsoft(_Microsoft):
        def __call__(self, request: httpx.Request) -> httpx.Response:
            if "/members/" in str(request.url):
                self.requests.append(request)
                return httpx.Response(
                    200,
                    json={
                        "id": "29:1Pat",
                        "aadObjectId": "00000000-aaaa-bbbb-cccc-000000000001",
                        "tenantId": botframework.TENANT,
                        "email": "pat@example.com",
                        "name": "Pat",
                        "userRole": "user",
                    },
                )
            return super().__call__(request)

    import inspect

    assert "people" in inspect.signature(teams("runtime").build_teams).parameters, (
        "the Teams runtime is built with the people, for identity mapping (question cards step 3a)"
    )
    microsoft = Microsoft()
    runtime = teams("runtime").build_teams(
        integration=_Integration(),
        credentials=_Credentials(keys.client_secret()),
        secrets=_Secrets(),
        people=People(),
        conversations=None,
        http=httpx.AsyncClient(transport=httpx.MockTransport(microsoft)),
    )
    address = Address(
        conversation_ref="",
        channel="teams",
        kind="personal",
        conversation_id="a:1PersonalChat",
        service_url="https://smba.trafficmanager.net/emea/",
        tenant_id=botframework.TENANT,
    )
    actor = PlatformIdentity(kind="teams", value="00000000-aaaa-bbbb-cccc-000000000001", user_id="29:1Pat")
    who = await runtime.identity.identify(actor, address)
    assert (who.person_id, who.email, who.name) == ("per-0123456789ab", "pat@example.com", "Pat")
    assert linked == [("per-0123456789ab", "teams", actor.value, "teams-install")]
    lookup = [r for r in microsoft.requests if "/members/" in str(r.url)]
    assert len(lookup) == 1 and str(lookup[0].url).endswith("/v3/conversations/a:1PersonalChat/members/29:1Pat")
    assert runtime.installer is not None
    await runtime.aclose()


@pytest.mark.requires_postgres
async def test_the_identity_mapper_checks_the_app_s_own_chats_and_the_declines_as_built(
    db_with_migrations: Any,
) -> None:
    """Built over the real repositories, the mapper reads the configured app id (a chat named by the account's and
    the app's ids is the account's personal chat), and links by email through the people repository, which reads
    the admins' decisions as it writes (an account taken from a person is not linked to them by email again)."""
    from datetime import UTC, datetime

    from embry0.interactive.channel import Address, PlatformIdentity
    from embry0.storage.repositories.chat_conversations import ChatConversationsRepository
    from embry0.storage.repositories.people import PeopleRepository
    from tests.fixtures.chat_declines import decline

    taken, own = "00000000-aaaa-bbbb-cccc-000000000002", "00000000-aaaa-bbbb-cccc-000000000001"

    class Microsoft(_Microsoft):
        def __call__(self, request: httpx.Request) -> httpx.Response:
            url = str(request.url)
            if "/members/" in url:
                user = url.rsplit("/", 1)[-1]
                return httpx.Response(
                    200,
                    json={
                        "id": user,
                        "aadObjectId": taken if user == "29:1Taken" else own,
                        "tenantId": botframework.TENANT,
                        "email": "pat@example.com",
                        "name": "Pat",
                        "userRole": "user",
                    },
                )
            return super().__call__(request)

    people, conversations = PeopleRepository(db_with_migrations), ChatConversationsRepository(db_with_migrations)
    pat = await people.create({"name": "Pat", "email": "pat@example.com"}, actor="admin")
    await decline(db_with_migrations, pat.id, taken, now=datetime.now(UTC))
    runtime = teams("runtime").build_teams(
        integration=_Integration(),
        credentials=_Credentials(keys.client_secret()),
        secrets=_Secrets(),
        people=people,
        conversations=conversations,
        http=httpx.AsyncClient(transport=httpx.MockTransport(Microsoft())),
    )

    def address(conversation_id: str) -> Address:
        return Address(
            conversation_ref="",
            channel="teams",
            kind="personal",
            conversation_id=conversation_id,
            service_url="https://smba.trafficmanager.net/emea/",
            tenant_id=botframework.TENANT,
        )

    declined = await runtime.identity.identify(
        PlatformIdentity(kind="teams", value=taken, user_id="29:1Taken"), address("a:1Taken")
    )
    assert declined.person_id is None, "an account an admin took from Pat was linked to them by email again"
    by_ids = f"19:{own}_{botframework.APP_ID}@unq.gbl.spaces"
    who = await runtime.identity.identify(PlatformIdentity(kind="teams", value=own, user_id="29:1Own"), address(by_ids))
    assert (who.person_id, who.personal) == (pat.id, True), "the account's chat with the configured app is personal"
    assert [(i.kind, i.value) for i in (await people.get(pat.id)).identities] == [("teams", own)]
    await runtime.aclose()
