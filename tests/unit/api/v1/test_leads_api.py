"""Leads API (spec 2026-10-25): the list, a pass by hand, leads in the proposals feed, and each kind's yes."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from structlog.testing import capture_logs

from embry0.api.deps import Principal
from embry0.api.session import SessionData
from embry0.api.v1 import leads as leads_api
from embry0.api.v1 import proposals as proposals_api
from embry0.execution.pull_requests import PullRequest
from embry0.services.comment_dispatch import CommentDispatchService
from tests.fixtures.leads import MemorySettings
from tests.fixtures.proposal_answers import ProposalAnswers

T0 = datetime(2026, 10, 25, 12, tzinfo=UTC)
HEADERS = {"X-Requested-With": "XMLHttpRequest"}


def _pull_request(head_ref: str = "feat/export", *, from_fork: bool = False) -> PullRequest:
    """The review lead's pull request as the forge reads it now: open, on ``head_ref``, the default branch main."""
    return PullRequest(42, "open", head_ref, "https://github.com/acme/web/pull/42", from_fork, default_branch="main")


def _row(kind: str, lead_id: str, **over: Any) -> dict[str, Any]:
    data = {
        "ci": {"check": "build", "sha": "a" * 40, "branch": "main", "source": "check-run", "paths": [], "labels": []},
        "review": {"number": 42, "head_ref": "feat/export", "threads": [], "paths": ["src/app.py"], "labels": []},
        "ticket": {"tracker": "github", "key": "9", "readiness": 70, "paths": [], "labels": ["bug"]},
    }[kind]
    return {
        "id": lead_id,
        "kind": kind,
        "repo": "acme/web",
        "source_key": "k",
        "title": f"A {kind} lead",
        "summary": f"The {kind} summary",
        "details": "What was seen",
        "url": "https://forge/x",
        "severity": "high",
        "effort": "medium",
        "action": "Start a job",
        "area": "Billing" if kind == "ci" else None,
        "data": dict(data),
        "state": "open",
        "first_seen": T0,
        "last_seen": T0,
        "gone_at": None,
        **over,
    }


class FakeLeads:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows = {r["id"]: r for r in rows}

    async def open_leads(self) -> list[dict[str, Any]]:
        return [r for r in self.rows.values() if r["state"] == "open"]

    async def get(self, lead_id: str) -> dict[str, Any] | None:
        return self.rows.get(lead_id)

    async def list(self, **kw: Any) -> list[dict[str, Any]]:
        return [r for r in self.rows.values() if kw.get("kind") in (None, r["kind"])]


class FakeProposals(ProposalAnswers):
    def __init__(self) -> None:
        super().__init__(lambda: datetime.now(UTC))

    async def cases(self) -> list[Any]:
        return []

    async def issues(self) -> list[Any]:
        return []

    async def audits(self) -> list[Any]:
        return []

    async def owners(self) -> dict[str, list[str]]:
        return {"acme/web": ["octo"]}


@pytest.fixture
def app(monkeypatch: pytest.MonkeyPatch) -> FastAPI:
    app = FastAPI()
    app.include_router(proposals_api.router, prefix="/api/v1")
    app.include_router(leads_api.router, prefix="/api/v1")
    st = app.state
    st.leads_repo = FakeLeads(
        [_row("ci", "ci:1"), _row("review", "review:1"), _row("ticket", "ticket:1"), _row("ci", "ci:2", state="gone")]
    )
    st.proposals_repo = FakeProposals()
    # AUTH_DEV_MODE: the routers alone, with no auth dependency, run as the full-access caller it lets in.
    st.config = SimpleNamespace(audit_log_path=None, auth_dev_mode=True)
    st.db = None
    st.settings = MemorySettings()
    st.issues_repo = MagicMock()
    st.issues_repo.create = AsyncMock(return_value="iss-new")
    st.issues_repo.update = AsyncMock()
    st.issues_repo.get_by_tracker_ref = AsyncMock(return_value=None)
    st.issue_executor = MagicMock()
    st.issue_executor.execute = AsyncMock(return_value="job-issue")
    st.issue_executor.dispatch_refusal = AsyncMock(return_value=None)
    st.jobs_repo = MagicMock()
    st.jobs_repo.create = AsyncMock(return_value="job-review")
    st.jobs_repo.update = AsyncMock()
    st.jobs_repo.find_by_pr_url = AsyncMock(return_value=[])
    # A review lead starts as a tagged comment does: the pull request is read again (here, as the forge answers).
    st.comment_dispatch = CommentDispatchService(
        config=SimpleNamespace(github_token=""),
        jobs_repo=st.jobs_repo,
        agent_sessions_repo=MagicMock(get=AsyncMock(return_value=None)),
        executor=st.issue_executor,
    )
    st.comment_dispatch._fetch_pr = AsyncMock(return_value=_pull_request())
    st.github_issues_client = SimpleNamespace(
        get_issue=AsyncMock(
            return_value={"state": "open", "title": "Export fails", "body": "b", "html_url": "u", "labels": []}
        )
    )

    async def no_audit(*args: Any, **kwargs: Any) -> None:
        return None

    monkeypatch.setattr(proposals_api, "emit_audit", no_audit)
    return app


async def _client(app: FastAPI) -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


async def test_the_list_shows_what_a_view_needs(app: FastAPI) -> None:
    async with await _client(app) as client:
        body = (await client.get("/api/v1/leads", params={"kind": "ci"})).json()
        bad = await client.get("/api/v1/leads", params={"kind": "rumor"})
    first = body["leads"][0]
    assert first["severity"] == "high" and first["effort"] == "medium" and first["area"] == "Billing"
    assert first["first_seen"] == T0.isoformat() and first["source"]["check"] == "build"
    assert bad.status_code == 422


async def test_the_list_takes_the_expired_leads_too(app: FastAPI) -> None:
    """#798: a scout lead nobody answered in time is expired, and a person can still list those."""
    asked: list[dict[str, Any]] = []
    listed = app.state.leads_repo.list

    async def recording(**kw: Any) -> list[dict[str, Any]]:
        asked.append(kw)
        return await listed(**kw)

    app.state.leads_repo.list = recording
    async with await _client(app) as client:
        answer = await client.get("/api/v1/leads", params={"state": "expired"})
    assert answer.status_code == 200, f"state=expired is one of the list's states: {answer.status_code}"
    assert asked and asked[0]["state"] == "expired"


async def test_open_leads_are_asked_like_every_proposal_with_area_and_owners(app: FastAPI) -> None:
    async with await _client(app) as client:
        body = (await client.get("/api/v1/proposals")).json()
        only_ci = (await client.get("/api/v1/proposals", params={"kind": "ci"})).json()
    kinds = sorted(p["kind"] for p in body["proposals"])
    assert kinds == ["ci", "review", "ticket"], "a gone lead is not asked"
    ci = next(p for p in body["proposals"] if p["kind"] == "ci")
    assert ci["area"] == "Billing" and ci["owners"] == ["octo"] and ci["severity"] == "high"
    assert ci["summary"] == "The ci summary" and ci["action"] == "Start a job"
    assert [p["id"] for p in only_ci["proposals"]] == ["ci:1"]


async def test_a_yes_to_a_ci_lead_files_its_task_as_an_issue_and_runs_it(app: FastAPI) -> None:
    async with await _client(app) as client:
        response = await client.post("/api/v1/proposals/ci:1/accept", json={"by": "octo"}, headers=HEADERS)
    assert response.status_code == 202, response.text
    assert response.json()["job_id"] == "job-issue"
    created = app.state.issues_repo.create.await_args.kwargs
    assert created["labels"] == ["embry0-lead", "lead:ci", "area:billing"] and created["repo"] == "acme/web"
    assert created["body"].startswith("Fix the check build failing on main of acme/web.")
    assert "Do not disable, skip or loosen the check." in created["body"]
    app.state.issue_executor.execute.assert_awaited_once()
    assert app.state.proposals_repo.recorded[0]["kind"] == "ci"


async def test_a_yes_to_a_review_lead_follows_up_on_the_pull_request_branch(app: FastAPI) -> None:
    async with await _client(app) as client:
        response = await client.post("/api/v1/proposals/review:1/accept", json={"by": "octo"}, headers=HEADERS)
    assert response.status_code == 202, response.text
    created = app.state.jobs_repo.create.await_args.kwargs
    assert created["pipeline_template"] == "pr-followup" and created["dispatched_by"] == "octo"
    assert created["context"] == {"type": "git", "repo": "acme/web", "ref": "feat/export"}
    app.state.jobs_repo.update.assert_awaited_once_with("job-review", pr_url="https://github.com/acme/web/pull/42")
    assert app.state.issue_executor.submit_job.call_args.kwargs["kind"] == "lead"
    assert app.state.comment_dispatch._fetch_pr.await_args.args == ("acme/web", 42, "github")


#: Who calls, as the auth gate leaves them on the request: a session (the users row's id, and its address only when
#: verified) or a key's principal.
CALLERS = {
    "unverified-session": (
        SessionData(sub="sub|una", email="", name="Una", roles=[], tier="operator", user_id="usr-una"),
        None,
        "user:usr-una",
    ),
    "verified-session": (
        SessionData(sub="sub|ada", email="ada@example.com", name="Ada", roles=[], tier="admin", user_id="usr-ada"),
        None,
        "ada@example.com",
    ),
    "key-bound-to-a-user": (
        None,
        Principal(kind="key", tier="admin", key_name="bo-admin", email="bo@example.com", user_id="usr-bo"),
        "bo@example.com",
    ),
    "the-relay-s-propose-key": (None, Principal(kind="key", tier="propose", key_name="assistant"), "octo"),
    "the-master-key": (None, Principal(kind="master", tier="admin"), "octo"),
}


def _as(app: FastAPI, caller: str) -> None:
    session, principal, _ = CALLERS[caller]

    @app.middleware("http")
    async def authenticated(request: Any, call_next: Any) -> Any:
        request.state.session = session
        request.state.principal = principal
        return await call_next(request)


@pytest.mark.parametrize("caller", list(CALLERS))
async def test_a_lead_s_job_is_started_as_whoever_answered_and_only_the_relay_names_someone(
    app: FastAPI, caller: str
) -> None:
    """The yes names the job's dispatcher, whom the answer rule takes for its starter: only the relay's own
    credential names the person it acts for; a signed-in user, an admin included, and a key bound to a user start it
    as themselves, whatever ``by`` says, and before the job is created."""
    _as(app, caller)
    async with await _client(app) as client:
        response = await client.post("/api/v1/proposals/review:1/accept", json={"by": "octo"}, headers=HEADERS)
    assert response.status_code == 202, response.text
    expected = CALLERS[caller][2]
    started = app.state.jobs_repo.create.await_args.kwargs["dispatched_by"]
    recorded = app.state.proposals_repo.recorded[-1]["decided_by"]
    assert (started, recorded, response.json()["by"]) == (expected, expected, expected), (
        f"{caller} naming octo: the job was started by {started!r} and the answer recorded as {recorded!r}"
    )


@pytest.mark.parametrize("caller", ["unverified-session", "the-relay-s-propose-key"])
async def test_a_session_may_say_no_one_and_the_relay_must_say_who(app: FastAPI, caller: str) -> None:
    """The dashboard need not send ``by``: a session answers as itself. The relay's credential names the person it
    acts for, so one that names no one is refused before anything starts."""
    _as(app, caller)
    async with await _client(app) as client:
        response = await client.post("/api/v1/proposals/ci:1/decline", json={"reason": "no"}, headers=HEADERS)
    if caller == "unverified-session":
        assert response.status_code == 200 and response.json()["by"] == "user:usr-una", response.text
    else:
        assert response.status_code == 422 and "names the person" in response.text, response.text
        assert app.state.proposals_repo.recorded == [], "a refused answer was recorded"


@pytest.mark.parametrize(
    ("read", "reason"),
    [
        (_pull_request("main"), "pr head is default branch"),
        (_pull_request(from_fork=True), "pr from fork"),
        (None, "pr fetch failed"),
    ],
    ids=["head-is-default-branch", "fork", "unread"],
)
async def test_a_review_lead_follows_up_only_where_a_tagged_comment_would(
    app: FastAPI, read: PullRequest | None, reason: str
) -> None:
    """The branch the lead stored is not trusted: the pull request is read again, and one whose head is the default
    branch (a release pull request from main, say), a fork's, or one that cannot be read gets no job."""
    app.state.comment_dispatch._fetch_pr = AsyncMock(return_value=read)
    async with await _client(app) as client:
        response = await client.post("/api/v1/proposals/review:1/accept", json={"by": "octo"}, headers=HEADERS)
    assert (response.status_code, response.json()["detail"]) == (409, f"not followed up: {reason}"), response.text
    app.state.jobs_repo.create.assert_not_awaited()


@pytest.mark.parametrize("name", ["embry0:scout", " Embry0:watcher"])
async def test_an_answer_may_not_name_an_embry0_actor(app: FastAPI, name: str) -> None:
    """``by`` is the job's dispatcher; an embry0 actor's name would be counted as that actor (and skip its limits)."""
    async with await _client(app) as client:
        accept = await client.post("/api/v1/proposals/review:1/accept", json={"by": name}, headers=HEADERS)
        decline = await client.post("/api/v1/proposals/ci:1/decline", json={"by": name}, headers=HEADERS)
    assert (accept.status_code, decline.status_code) == (422, 422), (
        f"an answer naming an embry0 actor is refused: {accept.status_code} {decline.status_code}"
    )
    app.state.jobs_repo.create.assert_not_awaited()
    app.state.issue_executor.dispatch_refusal.assert_not_awaited()
    assert app.state.proposals_repo.recorded == [], "nothing is recorded under an embry0 actor's name"


@pytest.mark.parametrize("proposal", ["ci:1", "ticket:1", "review:1"])
async def test_a_start_the_gate_refuses_creates_nothing_and_records_no_answer(app: FastAPI, proposal: str) -> None:
    app.state.issue_executor.dispatch_refusal = AsyncMock(
        return_value=SimpleNamespace(public_message="dispatch refused: dispatch rate limit reached")
    )
    async with await _client(app) as client:
        response = await client.post(f"/api/v1/proposals/{proposal}/accept", json={"by": "octo"}, headers=HEADERS)
    assert response.status_code == 429 and "rate limit" in response.text
    app.state.issue_executor.dispatch_refusal.assert_awaited_once_with(actor="octo")
    app.state.issues_repo.create.assert_not_awaited()
    app.state.jobs_repo.create.assert_not_awaited()
    assert app.state.proposals_repo.recorded == [], "the lead stays open to answer again"


async def test_a_lead_s_yes_is_held_before_its_start_and_names_its_job_once_it_starts(
    app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Start on a lead records its yes before the job starts, so the lead is never running while still on offer; the
    yes names the job once it starts, and only then is the answer audited and its hand-off settled."""
    from embry0.services import handoffs
    from embry0.services.proposals import still_open

    audits: list[Any] = []
    settled: list[Any] = []
    seen: list[Any] = []

    async def audit(db: Any, action: str, **kw: Any) -> None:
        audits.append((action, kw["details"]["by"], kw["details"]["job_id"]))

    async def settle(state: Any, decision_id: str, outcome: str, actor: str) -> None:
        settled.append((decision_id, outcome, actor))

    async def execute(issue_id: str, **kw: Any) -> str:
        answers = app.state.proposals_repo.answers
        seen.append((still_open("ci:1", answers, datetime.now(UTC)), answers.get("ci:1"), list(audits)))
        return "job-issue"

    monkeypatch.setattr(proposals_api, "emit_audit", audit)
    monkeypatch.setattr(handoffs, "settle", settle)
    app.state.issue_executor.execute = AsyncMock(side_effect=execute)
    async with await _client(app) as client:
        response = await client.post("/api/v1/proposals/ci:1/accept", json={"by": "octo"}, headers=HEADERS)
    assert response.status_code == 202 and response.json()["job_id"] == "job-issue", response.text
    [(on_offer, held, audited)] = seen
    assert not on_offer and (held.decision, held.decided_by, held.job_id) == ("accept", "octo", None), (
        f"when the job started, the lead's answer was {held} (on offer: {on_offer})"
    )
    assert audited == [], "the answer is audited only once its job started"
    recorded = [(r["decision"], r["decided_by"], r["job_id"]) for r in app.state.proposals_repo.recorded]
    assert recorded == [("accept", "octo", "job-issue")], f"the lead's answers: {recorded}"
    assert app.state.proposals_repo.answers["ci:1"].job_id == "job-issue"
    assert audits == [("proposal.answered", "octo", "job-issue")], f"audit rows: {audits}"
    assert settled == [("offer:ci:1", "start", "octo")], f"hand-offs settled: {settled}"


@pytest.mark.parametrize("failure", ["issue-not-written", "dispatch-failed"])
async def test_a_lead_s_start_that_fails_takes_its_yes_back(app: FastAPI, failure: str) -> None:
    """A start that fails after its yes was held, by an HTTP refusal or by anything else, takes the yes back: the
    lead is on offer again, and the start's own error is the answer."""
    from embry0.services.proposals import still_open

    if failure == "issue-not-written":
        app.state.issues_repo.create = AsyncMock(side_effect=RuntimeError("the database went away"))
    else:
        app.state.issue_executor.execute = AsyncMock(side_effect=RuntimeError("the executor refused"))
    async with AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False), base_url="http://test"
    ) as client:
        response = await client.post("/api/v1/proposals/ci:1/accept", json={"by": "octo"}, headers=HEADERS)
    assert response.status_code == (500 if failure == "issue-not-written" else 502), response.text[:200]
    assert app.state.proposals_repo.recorded == [], f"{failure}: {app.state.proposals_repo.recorded}"
    assert still_open("ci:1", app.state.proposals_repo.answers, datetime.now(UTC)), f"{failure}: not on offer"


@pytest.mark.requires_postgres
@pytest.mark.parametrize("refused", [False, True])
async def test_a_lead_s_start_on_the_real_table_records_one_yes_naming_its_job_or_none(
    app: FastAPI, db_with_migrations: Any, refused: bool
) -> None:
    from embry0.storage.repositories.proposals import ProposalsRepository

    app.state.proposals_repo = ProposalsRepository(db_with_migrations)
    if refused:
        app.state.issue_executor.dispatch_refusal = AsyncMock(return_value=SimpleNamespace(public_message="spent"))
    async with await _client(app) as client:
        response = await client.post("/api/v1/proposals/ci:1/accept", json={"by": "octo"}, headers=HEADERS)
    rows = [
        (r["decision"], r["decided_by"], r["job_id"])
        for r in await db_with_migrations.fetch(
            "SELECT decision, decided_by, job_id FROM proposal_decisions WHERE proposal_id = 'ci:1' ORDER BY id"
        )
    ]
    assert response.status_code == (429 if refused else 202), response.text[:200]
    assert rows == ([] if refused else [("accept", "octo", "job-issue")]), f"refused={refused}: {rows}"


# -- a lead's Start on the real proposals table: a start that does not finish -----------------------------------------


def _tolerant(app: FastAPI) -> AsyncClient:
    """A client that answers 500 for what the app raised, as the server does."""
    return AsyncClient(transport=ASGITransport(app=app, raise_app_exceptions=False), base_url="http://test")


async def _answers_of(db: Any, proposal_id: str) -> list[tuple[str, str, str | None]]:
    rows = await db.fetch(
        "SELECT decision, decided_by, job_id FROM proposal_decisions WHERE proposal_id = $1 ORDER BY id", proposal_id
    )
    return [(r["decision"], r["decided_by"], r["job_id"]) for r in rows]


async def _offered(app: FastAPI) -> list[str]:
    async with _tolerant(app) as client:
        listed = await client.get("/api/v1/proposals")
    assert listed.status_code == 200, listed.text[:200]
    return [p["id"] for p in listed.json()["proposals"]]


def _answered_steps(monkeypatch: pytest.MonkeyPatch) -> tuple[list[Any], list[Any]]:
    """The ``proposal.answered`` audit rows and the hand-off settles a lead's yes writes."""
    from embry0.services import handoffs

    audits: list[Any] = []
    settled: list[Any] = []

    async def audit(db: Any, action: str, **kw: Any) -> None:
        audits.append((action, kw["details"]["by"], kw["details"]["job_id"]))

    async def settle(state: Any, decision_id: str, outcome: str, actor: str) -> None:
        settled.append((decision_id, outcome, actor))

    monkeypatch.setattr(proposals_api, "emit_audit", audit)
    monkeypatch.setattr(handoffs, "settle", settle)
    return audits, settled


@pytest.mark.requires_postgres
@pytest.mark.parametrize("where", ["issue-create", "dispatch"])
async def test_a_lead_s_start_cancelled_by_its_own_code_takes_its_yes_back(
    app: FastAPI, db_with_migrations: Any, monkeypatch: pytest.MonkeyPatch, where: str
) -> None:
    """A start that ends in a cancel (``CancelledError``, not an ``Exception``) at the issue's write or its dispatch
    takes its yes back as any failed start does: no answer, audit row or hand-off settle, and the lead on offer."""
    import asyncio

    from embry0.storage.repositories.proposals import ProposalsRepository

    audits, settled = _answered_steps(monkeypatch)
    app.state.proposals_repo = ProposalsRepository(db_with_migrations)
    cancel = AsyncMock(side_effect=asyncio.CancelledError())
    if where == "issue-create":
        app.state.issues_repo.create = cancel
    else:
        app.state.issue_executor.execute = cancel
    try:
        async with _tolerant(app) as client:
            await client.post("/api/v1/proposals/ci:1/accept", json={"by": "octo"}, headers=HEADERS)
    except BaseException:  # noqa: BLE001 - a cancel is not answered by the app
        pass
    rows = await _answers_of(db_with_migrations, "ci:1")
    offered = "ci:1" in await _offered(app)
    assert (rows, audits, settled, offered) == ([], [], [], True), (
        f"a start cancelled at {where}: answers {rows}, audit {audits}, settles {settled}, on offer {offered}"
    )


@pytest.mark.requires_postgres
async def test_a_lead_s_start_whose_request_is_cancelled_mid_start_takes_its_yes_back(
    app: FastAPI, db_with_migrations: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The request's task is cancelled while the start waits (a server stopping, a task group torn down): the yes is
    still taken back, and the lead is on offer."""
    import asyncio

    import anyio

    from embry0.storage.repositories.proposals import ProposalsRepository

    _answered_steps(monkeypatch)
    app.state.proposals_repo = ProposalsRepository(db_with_migrations)
    entered = asyncio.Event()

    async def slow_create(**kw: Any) -> str:
        entered.set()
        await asyncio.sleep(30)
        return "iss-new"

    app.state.issues_repo.create = AsyncMock(side_effect=slow_create)
    async with _tolerant(app) as client:

        async def start() -> None:
            await client.post("/api/v1/proposals/ci:1/accept", json={"by": "octo"}, headers=HEADERS)

        async with anyio.create_task_group() as tg:
            tg.start_soon(start)
            await entered.wait()
            tg.cancel_scope.cancel()
    rows = await _answers_of(db_with_migrations, "ci:1")
    assert rows == [] and "ci:1" in await _offered(app), f"a Start cancelled mid-start left answers {rows}"


@pytest.mark.requires_postgres
async def test_a_lead_s_failed_start_whose_yes_cannot_be_taken_back_puts_it_on_offer_once_past_the_bound(
    app: FastAPI, db_with_migrations: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The database goes away mid-start: the issue cannot be written, and the yes held a moment before cannot be taken
    back either. The yes holds the lead only for ``HELD_YES_FOR``: once that has passed (here, a month), nothing having
    started, the lead is on offer again."""
    from embry0.services.proposals import still_open
    from embry0.storage.repositories.proposals import ProposalsRepository

    _answered_steps(monkeypatch)
    repo = ProposalsRepository(db_with_migrations)
    app.state.proposals_repo = repo
    app.state.issues_repo.create = AsyncMock(side_effect=RuntimeError("the database went away"))

    async def broken(decision_id: int) -> None:
        raise RuntimeError("the database went away")

    repo.withdraw = broken  # type: ignore[method-assign]
    async with _tolerant(app) as client:
        response = await client.post("/api/v1/proposals/ci:1/accept", json={"by": "octo"}, headers=HEADERS)
    rows = await _answers_of(db_with_migrations, "ci:1")
    assert response.status_code == 500, f"set-up: {response.status_code} {response.text[:200]}"
    held_now = "ci:1" not in await _offered(app)
    await db_with_migrations.execute("UPDATE proposal_decisions SET created_at = created_at - interval '30 days'")
    decisions = await repo.decisions()
    now = datetime.now(UTC)
    assert held_now, f"while its start could still be running, the yes holds the lead: {rows}"
    assert "ci:1" in await _offered(app) and still_open("ci:1", decisions, now), (
        f"a Start that started nothing left the lead off offer for good: its answers {rows}; "
        f"on offer a month on: {still_open('ci:1', decisions, now)}"
    )


@pytest.mark.requires_postgres
async def test_a_lead_s_start_whose_job_cannot_be_named_keeps_it_off_offer_and_finishes_nothing(
    app: FastAPI, db_with_migrations: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The job starts but its yes cannot name it: 500, the job runs, and the lead stays held (not asked or started
    again while a start could be running); its audit row and hand-off follow a named job only, so there are none."""
    from embry0.storage.repositories.proposals import ProposalsRepository

    audits, settled = _answered_steps(monkeypatch)
    repo = ProposalsRepository(db_with_migrations)

    async def broken(decision_id: int, job_id: str) -> None:
        raise RuntimeError("the database went away")

    repo.attach_job = broken  # type: ignore[method-assign]
    app.state.proposals_repo = repo
    async with _tolerant(app) as client:
        response = await client.post("/api/v1/proposals/ci:1/accept", json={"by": "octo"}, headers=HEADERS)
    rows = await _answers_of(db_with_migrations, "ci:1")
    assert response.status_code == 500 and app.state.issue_executor.execute.await_count == 1, response.text[:200]
    assert (rows, "ci:1" in await _offered(app), audits, settled) == ([("accept", "octo", None)], False, [], []), (
        f"answers {rows}; audit {audits}; settles {settled}"
    )


@pytest.mark.requires_postgres
async def test_a_lead_s_yes_keeps_the_reason_its_answer_gave(app: FastAPI, db_with_migrations: Any) -> None:
    from embry0.storage.repositories.proposals import ProposalsRepository

    app.state.proposals_repo = ProposalsRepository(db_with_migrations)
    async with await _client(app) as client:
        response = await client.post(
            "/api/v1/proposals/ci:1/accept", json={"by": "octo", "reason": "the build is red"}, headers=HEADERS
        )
    reasons = [
        r["reason"]
        for r in await db_with_migrations.fetch("SELECT reason FROM proposal_decisions WHERE proposal_id = 'ci:1'")
    ]
    assert response.status_code == 202 and reasons == ["the build is red"], f"{response.status_code}; {reasons}"


async def test_a_yes_that_cannot_be_taken_back_is_logged_as_an_error_naming_its_lead(app: FastAPI) -> None:
    app.state.issues_repo.create = AsyncMock(side_effect=RuntimeError("the database went away"))

    async def broken(decision_id: int) -> None:
        raise RuntimeError("the database went away")

    app.state.proposals_repo.withdraw = broken
    with capture_logs() as logs:
        async with _tolerant(app) as client:
            response = await client.post("/api/v1/proposals/ci:1/accept", json={"by": "octo"}, headers=HEADERS)
    logged = [(e["log_level"], e.get("proposal_id")) for e in logs if e["event"] == "lead_yes_not_withdrawn"]
    assert response.status_code == 500 and logged == [("error", "ci:1")], f"{response.status_code}; {logged}"


def _cancelled_or_failing(how: str, entered: Any) -> Any:
    """A step that fails (``RuntimeError``) or never returns (it waits, and the request is cancelled)."""
    import asyncio

    async def step(*args: Any, **kw: Any) -> None:
        if how == "failing":
            raise RuntimeError("the database went away")
        entered.set()
        await asyncio.sleep(30)

    return step


async def _start_and_maybe_cancel(app: FastAPI, how: str, entered: Any) -> None:
    import anyio

    async with _tolerant(app) as client:

        async def start() -> None:
            await client.post("/api/v1/proposals/ci:1/accept", json={"by": "octo"}, headers=HEADERS)

        if how == "failing":
            await start()
            return
        async with anyio.create_task_group() as tg:
            tg.start_soon(start)
            await entered.wait()
            tg.cancel_scope.cancel()


@pytest.mark.parametrize("how", ["failing", "cancelled"])
async def test_a_started_job_whose_yes_cannot_name_it_is_logged_as_an_error_naming_lead_and_job(
    app: FastAPI, how: str
) -> None:
    """The job started but its yes names no job (the lead goes back on offer once ``HELD_YES_FOR`` has passed, while
    the job may still run): logged at error level with the lead and the job, failed or cancelled."""
    import asyncio

    entered = asyncio.Event()
    app.state.proposals_repo.attach_job = _cancelled_or_failing(how, entered)
    with capture_logs() as logs:
        await _start_and_maybe_cancel(app, how, entered)
    logged = [
        (e["log_level"], e.get("proposal_id"), e.get("job_id")) for e in logs if e["event"] == "lead_job_not_named"
    ]
    assert logged == [("error", "ci:1", "job-issue")], f"{how}: {logged}"


@pytest.mark.parametrize("how", ["failing", "cancelled"])
async def test_a_started_job_whose_answer_cannot_be_finished_is_logged_as_an_error_naming_lead_and_job(
    app: FastAPI, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    """The yes names its job but the answer's audit row cannot be written: logged at error level with the lead and the
    job, failed or cancelled."""
    import asyncio

    entered = asyncio.Event()
    monkeypatch.setattr(proposals_api, "emit_audit", _cancelled_or_failing(how, entered))
    with capture_logs() as logs:
        await _start_and_maybe_cancel(app, how, entered)
    logged = [
        (e["log_level"], e.get("proposal_id"), e.get("job_id"))
        for e in logs
        if e["event"] == "lead_answer_not_finished"
    ]
    assert logged == [("error", "ci:1", "job-issue")], f"{how}: {logged}"
    assert app.state.proposals_repo.answers["ci:1"].job_id == "job-issue", "the yes names its job"


async def test_a_yes_to_a_github_ticket_brings_it_in_and_runs_it(app: FastAPI) -> None:
    async with await _client(app) as client:
        response = await client.post("/api/v1/proposals/ticket:1/accept", json={"by": "octo"}, headers=HEADERS)
    assert response.status_code == 202, response.text
    created = app.state.issues_repo.create.await_args.kwargs
    assert created["tracker"] == "github" and created["tracker_key"] == "9" and created["created_by"] == "lead-accept"


async def test_a_yes_to_a_linear_ticket_goes_through_its_label_path(
    app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    app.state.leads_repo.rows["ticket:1"]["data"] = {"tracker": "linear", "key": "ENG-7", "paths": [], "labels": []}
    linear = SimpleNamespace(label_and_dispatch=AsyncMock(return_value={"action": "dispatched", "job_id": "job-lin"}))

    async def current(request: Any) -> Any:
        return linear

    async def context(request: Any, *, actor: str) -> Any:
        return SimpleNamespace(actor=actor, run_with=None)

    monkeypatch.setattr("embry0.api.trigger_context.current_linear_sync", current)
    monkeypatch.setattr("embry0.api.trigger_context.linear_trigger_context", context)
    async with await _client(app) as client:
        response = await client.post("/api/v1/proposals/ticket:1/accept", json={"by": "octo"}, headers=HEADERS)
    assert response.status_code == 202 and response.json()["job_id"] == "job-lin"
    args = linear.label_and_dispatch.await_args
    assert args.args[0] == "ENG-7" and args.kwargs == {"created_by": "lead-accept", "expected_repo": "acme/web"}


async def test_a_pass_by_hand_runs_the_loop_for_one_repository(app: FastAPI) -> None:
    app.state.leads_loop = SimpleNamespace(tick=AsyncMock(return_value={"acme/web": {"ci": {"found": 1}}}))
    async with await _client(app) as client:
        response = await client.post("/api/v1/leads/run", json={"repo": "acme/web", "backlog": True}, headers=HEADERS)
    assert response.json() == {"repos": {"acme/web": {"ci": {"found": 1}}}}
    app.state.leads_loop.tick.assert_awaited_once_with(["acme/web"], backlog=True)


async def test_a_leads_issue_is_labelled_as_its_organization_says_and_never_with_a_trigger_label(
    app: FastAPI,
) -> None:
    """#180: leads.labels as the lead's organization reads it; a label that became a trigger label after it was
    written, and a keyed one that is one, are left off."""
    app.state.settings = MemorySettings(organizations={"acme": {"labels": ["team-lead", "later"]}})
    app.state.integration_repo = SimpleNamespace(get_trigger_labels=AsyncMock(return_value=["LATER", "area:billing"]))
    async with await _client(app) as client:
        response = await client.post("/api/v1/proposals/ci:1/accept", json={"by": "octo"}, headers=HEADERS)
    assert response.status_code == 202, response.text
    labels = app.state.issues_repo.create.await_args.kwargs["labels"]
    assert labels == ["team-lead", "lead:ci"], f"the organization's labels, without a trigger label: {labels}"


def _gitlab_ticket(app: FastAPI, issue: dict[str, Any] | None, monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    """``ticket:1`` is a GitLab issue, 5 of ``acme/web``, of the active GitLab organization ``acme``: read with the
    organization's own client over a faked GitLab. The deployment's GitLab tracker would answer it open, so a read
    that used it would not be told apart. Returns the organizations whose clients were built."""
    from embry0.api.v1 import organizations as organizations_api
    from embry0.services.gitlab_sync import GitLabSyncService
    from tests.unit.services.leads.fakes import fake_gitlab

    app.state.leads_repo.rows["ticket:1"]["data"] = {"tracker": "gitlab", "key": "5", "paths": [], "labels": []}
    answers = {} if issue is None else {"/projects/acme%2Fweb/issues/5": issue}
    deployment = {"/projects/acme%2Fweb/issues/5": {"iid": 5, "state": "opened", "title": "the deployment's"}}
    app.state.gitlab_sync = GitLabSyncService(fake_gitlab(deployment))
    app.state.organizations_repo = SimpleNamespace(
        get=AsyncMock(return_value=SimpleNamespace(owner="acme", forge="gitlab", status="active", credential_id=None))
    )
    built: list[Any] = []

    async def token_for(request: Any, owner: str, forge: str, credential_id: Any, **kwargs: Any) -> tuple[str, str]:
        return "token-of-acme", "env:TEST"

    def client(request: Any, org: Any, token: str) -> Any:
        built.append((org.owner, token))
        return fake_gitlab(answers)

    monkeypatch.setattr(organizations_api, "_token_for", token_for)
    monkeypatch.setattr(organizations_api, "make_pull_request_client", client)
    return built


async def test_a_yes_to_a_gitlab_ticket_brings_it_in_and_runs_it(app: FastAPI, monkeypatch: pytest.MonkeyPatch) -> None:
    built = _gitlab_ticket(
        app,
        {
            "iid": 5,
            "state": "opened",
            "title": "Export fails",
            "description": "b",
            "labels": ["bug"],
            "web_url": "https://gitlab.example.test/acme/web/-/issues/5",
        },
        monkeypatch,
    )
    async with await _client(app) as client:
        response = await client.post("/api/v1/proposals/ticket:1/accept", json={"by": "octo"}, headers=HEADERS)
    assert response.status_code == 202, response.text
    created = app.state.issues_repo.create.await_args.kwargs
    assert (created["tracker"], created["tracker_key"], created["repo"]) == ("gitlab", "5", "acme/web")
    assert created["tracker_url"] == "https://gitlab.example.test/acme/web/-/issues/5"
    assert created["title"] == "Export fails", "read with the organization's client, not the deployment's"
    assert built == [("acme", "token-of-acme")]
    app.state.issue_executor.execute.assert_awaited_once()


@pytest.mark.parametrize(
    ("issue", "status", "detail"),
    [
        ({"iid": 5, "state": "closed", "title": "t"}, 409, "acme/web#5 is closed on GitLab"),
        (None, 502, "GitLab could not serve acme/web#5"),
    ],
    ids=["closed", "unread"],
)
async def test_a_gitlab_ticket_closed_or_unread_now_is_not_started(
    app: FastAPI, issue: dict[str, Any] | None, status: int, detail: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    _gitlab_ticket(app, issue, monkeypatch)
    async with await _client(app) as client:
        response = await client.post("/api/v1/proposals/ticket:1/accept", json={"by": "octo"}, headers=HEADERS)
    assert (response.status_code, response.json()["detail"]) == (status, detail)
    app.state.issues_repo.create.assert_not_awaited()


async def test_the_status_says_why_a_finder_was_skipped_on_the_repositories_the_key_covers(
    app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    skipped = {"skipped": "review reads github repositories; this one is on gitlab"}
    status = {
        "last_pass_at": "2026-10-25T12:00:00+00:00",
        "repos": {
            "acme/web": {"forge": "gitlab", "at": "2026-10-25T12:00:00+00:00", "kinds": {"review": skipped}},
            "other/api": {"forge": "github", "at": "2026-10-25T12:00:00+00:00", "kinds": {}},
        },
    }
    app.state.leads_loop = SimpleNamespace(status=lambda: status)
    monkeypatch.setattr(leads_api, "key_covers", lambda request, repo: repo == "acme/web")
    async with await _client(app) as client:
        response = await client.get("/api/v1/leads/status", headers=HEADERS)
    assert response.status_code == 200, response.text
    assert response.json() == {
        "last_pass_at": status["last_pass_at"],
        "repos": {"acme/web": status["repos"]["acme/web"]},
    }


@pytest.mark.parametrize(
    "org",
    [
        None,
        SimpleNamespace(owner="acme", forge="gitlab", status="inactive", credential_id=None),
        SimpleNamespace(owner="acme", forge="github", status="active", credential_id=None),
    ],
    ids=["missing", "inactive", "on-github"],
)
async def test_a_gitlab_ticket_of_no_active_gitlab_organization_is_not_read(
    app: FastAPI, monkeypatch: pytest.MonkeyPatch, org: Any
) -> None:
    built = _gitlab_ticket(app, {"iid": 5, "state": "opened", "title": "t"}, monkeypatch)
    app.state.organizations_repo.get = AsyncMock(return_value=org)
    async with await _client(app) as client:
        response = await client.post("/api/v1/proposals/ticket:1/accept", json={"by": "octo"}, headers=HEADERS)
    assert (response.status_code, response.json()["detail"]) == (
        409,
        "acme/web has no active GitLab organization to read it with",
    )
    assert built == [] and not app.state.issues_repo.create.await_count


@pytest.mark.asyncio
async def test_a_removed_organization_s_lead_starts_nothing_and_writes_nothing() -> None:
    """#721: refused before the lead's issue, ticket or follow-up is written (a map's weed removal starts its lead here
    too), so the lead stays open as it was; a paused organization's goes on."""
    from types import SimpleNamespace

    from embry0.api.v1.leads import start_lead
    from embry0.storage.repositories.jobs import OrganizationRemoved

    written: list[str] = []

    class Leads:
        async def get(self, lead_id: str) -> dict[str, object]:
            return {"id": lead_id, "state": "open", "kind": "ci", "repo": "gone/web", "title": "a lead"}

    class Organizations:
        def __init__(self, status: str) -> None:
            self.status = status

        async def get(self, owner: str) -> object:
            return SimpleNamespace(owner=owner, forge="github", status=self.status)

    class Executor:
        async def dispatch_refusal(self, actor: str | None = None) -> None:
            written.append("asked the gate")
            raise RuntimeError("stop here: past the refusal")

    state = SimpleNamespace(leads_repo=Leads(), organizations_repo=Organizations("removed"), issue_executor=Executor())
    request = SimpleNamespace(app=SimpleNamespace(state=state))
    with pytest.raises(OrganizationRemoved) as refused:
        await start_lead(request, "lead-1", by="ada@example.com", run_with=None)  # type: ignore[arg-type]
    assert refused.value.owner == "gone" and written == []
    state.organizations_repo = Organizations("paused")
    with pytest.raises(RuntimeError, match="past the refusal"):
        await start_lead(request, "lead-1", by="ada@example.com", run_with=None)  # type: ignore[arg-type]
