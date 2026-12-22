"""The asks API (spec 2026-10-27): the feed a chat sends from, and a button press answered once."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from httpx import ASGITransport, AsyncClient

from embry0.api.app import create_app
from embry0.api.v1 import asks as asks_api
from embry0.api.v1 import decisions as decisions_api
from embry0.api.v1 import proposals as proposals_api
from embry0.config import Embry0Config
from embry0.settings.document import read_sections
from embry0.settings.sections import CATALOG
from embry0.settings.sections.asks import DAYS
from embry0.settings.store import Snapshot
from tests.fixtures.asks import asks_snapshot

HEADERS = {"X-Requested-With": "XMLHttpRequest"}
NOW = datetime.now(UTC)
#: Working hours that hold whenever the test runs: NOW is the real time.
ALWAYS = {"hours": "00-24", "weekdays": "mon-sun"}


class FakeAsks:
    def __init__(self) -> None:
        self.rows: list[dict[str, Any]] = []
        self.codes = {"offer:crack:1": "ABCD", "done:job-1": "WXYZ"}
        #: Each decision's repository as the table would read it back from the row the decision comes from.
        self.repos: dict[str, str] = {}

    async def live(self) -> list[dict[str, Any]]:
        return [dict(r) for r in self.rows if r["state"] in ("queued", "sent", "reminded")]

    async def moved_since(self, since: datetime) -> list[dict[str, Any]]:
        return [
            dict(r)
            for r in self.rows
            if r["created_at"] >= since or (r["state"] == "answered" and r["answered_at"] >= since)
        ]

    async def code(self, decision_id: str) -> str:
        return self.codes[decision_id]

    async def ever_sent(self) -> set[str]:
        return {str(r["recipient"]).lower() for r in self.rows if r.get("sent_at")}

    async def lease_out(self, decide: Any, *, now: datetime, until: datetime) -> dict[str, datetime | None]:
        """As the table leases them (#293): what ``decide`` picks from the live asks, each still what was picked
        and with no lease running, a queued one stamped the first time it is handed out (#295)."""
        picked = dict(decide(await self.live()))
        leased: dict[str, datetime | None] = {}
        for r in self.rows:
            if r["id"] not in picked or (r.get("lease_until") and r["lease_until"] > now):
                continue
            if r["state"] == ("sent" if picked[r["id"]] else "queued"):
                if r["state"] == "queued":
                    r["handed_out_at"] = r.get("handed_out_at") or now
                r["lease_until"] = until
                leased[r["id"]] = r.get("handed_out_at")
        return leased

    async def decision_of(self, code: str) -> str | None:
        return next((d for d, c in self.codes.items() if c == code), None)

    async def close(self, ids: Any, *, state: str, now: datetime) -> int:
        for r in self.rows:
            if r["id"] in set(ids):
                r["state"] = state
        return 1

    async def sent(
        self, ask_id: str, *, message_ref: str, now: datetime, duplicate_within: timedelta
    ) -> dict[str, Any] | None:
        """As the table does: a second report within ``duplicate_within`` of the first, with no reminder handed out
        since, changes nothing but the lease (#293)."""
        for r in self.rows:
            if r["id"] == ask_id and r["state"] in ("queued", "sent"):
                first = r.get("sent_at")
                again = (
                    r["state"] == "sent"
                    and not r.get("lease_until")
                    and isinstance(first, datetime)
                    and now - first < duplicate_within
                )
                if not again:
                    r["reminders"] += 0 if r["state"] == "queued" else 1
                    r["state"] = "sent" if r["state"] == "queued" else "reminded"
                r["message_ref"] = message_ref or r.get("message_ref")
                r.setdefault("sent_at", now)
                r["lease_until"] = None
                return dict(r)
        return None

    async def answered(self, decision_id: str, *, answer: str, by: str, now: datetime) -> list[dict[str, Any]]:
        out = []
        for r in self.rows:
            if r["decision_id"] == decision_id and r["state"] in ("queued", "sent", "reminded"):
                r.update(state="answered", answer=answer, answered_by=by, answered_at=now)
                out.append(dict(r))
        return out

    async def last_answer(self, decision_id: str) -> dict[str, Any] | None:
        done = [r for r in self.rows if r["decision_id"] == decision_id and r["state"] == "answered"]
        return dict(done[-1]) if done else None

    async def recent(self, *, limit: int = 100, repos: Any = None, decision_ids: Any = ()) -> list[dict[str, Any]]:
        """As the table narrows them: by the decision's repository, read back from ``self.repos``, or by id."""
        rows = [dict(r) for r in self.rows]
        if repos is not None:
            named = set(decision_ids)
            rows = [
                {**r, "decision_repo": self.repos.get(r["decision_id"])}
                for r in rows
                if r["decision_id"] in named or str(self.repos.get(r["decision_id"], "")).lower() in set(repos)
            ]
        return rows[:limit]

    async def decision_repos(self, decision_ids: Any) -> dict[str, str]:
        """Each decision's repository as the table reads it back: ``self.repos``, set by a test."""
        return {d: self.repos[d] for d in decision_ids if d in self.repos}

    async def get(self, ask_id: str) -> dict[str, Any] | None:
        return next((dict(r) for r in self.rows if r["id"] == ask_id), None)


def ask(ask_id: str, decision_id: str, recipient: str, **over: Any) -> dict[str, Any]:
    return {
        "id": ask_id,
        "decision_id": decision_id,
        "recipient": recipient,
        "state": "queued",
        "reminders": 0,
        "due_at": NOW - timedelta(minutes=1),
        "created_at": NOW - timedelta(minutes=5),
        "message_ref": None,
        **over,
    }


CRACK = {
    "id": "offer:crack:1",
    "stage": "offered",
    "title": "A crack",
    "repo": "acme/web",
    "owners": ["ada"],
    "actions": ["start", "decline", "later", "send_to"],
    "links": {"proposal": "crack:1"},
    "assigned_to": None,
}
JOB = {
    "id": "done:job-1",
    "stage": "done",
    "title": "A job",
    "repo": "acme/web",
    "owners": ["ada"],
    "actions": ["merge", "send_back", "reject", "run_again", "send_to"],
    "links": {"job": "job-1"},
    "assigned_to": None,
}


class FakeUsers:
    """Users who signed in. Ada, Nora and Cy are people too (:class:`FakePeople`), holding their GitHub logins."""

    # Each signed in with an address the identity provider verified.
    USERS = {
        "ada@example.com": SimpleNamespace(
            id="usr-ada", email="ada@example.com", name="Ada", tier="operator", email_verified=True
        ),
        "nora@example.com": SimpleNamespace(
            id="usr-nora", email="nora@example.com", name="Nora", tier="none", email_verified=True
        ),
        "cy@example.com": SimpleNamespace(
            id="usr-cy", email="cy@example.com", name="Cy", tier="operator", email_verified=True
        ),
        "root@example.com": SimpleNamespace(
            id="usr-root", email="root@example.com", name="Root", tier="admin", email_verified=True
        ),
    }

    async def get_by_email(self, email: str) -> Any:
        return self.USERS.get(email.lower())

    async def get_verified_by_email(self, email: str) -> Any:
        found = self.USERS.get(email.lower())
        return found if found is not None and found.email_verified else None

    async def people(self) -> list[Any]:
        return list(self.USERS.values())

    async def disabled_ids(self) -> set[str]:
        return set()


class FakePeople:
    """The people an admin made (#179): each of :class:`FakeUsers` but Root, linked and holding their GitHub login."""

    def __init__(self) -> None:
        from tests.fixtures.people_directory import person

        self.rows = [
            person(name, email=f"{login}@example.com", user_id=f"usr-{login}", identities=[("github", login)])
            for name, login in (("Ada", "ada"), ("Nora", "nora"), ("Cy", "cy"))
        ]

    async def all(self, *, include_disabled: bool = False) -> list[Any]:
        return [p for p in self.rows if include_disabled or not p.disabled]


class FakeSettings:
    """The settings store as the feed reads it: a snapshot of a document held in memory."""

    def __init__(self, data: dict[str, Any]) -> None:
        self.data = data
        self.reads = 0

    async def snapshot(self) -> Snapshot:
        self.reads += 1
        return Snapshot(generation=self.reads, data=self.data, sections=read_sections(CATALOG, self.data))


class LayeredSettings:
    """The settings store as the feed reads it, with organization layers: owner to its ``asks`` values."""

    def __init__(self, deployment: dict[str, Any], organizations: dict[str, dict[str, Any]]) -> None:
        self.snapshots = asks_snapshot(deployment, organizations)

    async def snapshot(self) -> Snapshot:
        return self.snapshots


class FakeNotifier:
    def __init__(self) -> None:
        self.sent: list[tuple[str, dict[str, Any]]] = []

    def emit_soon(self, event: str, data: dict[str, Any]) -> None:
        self.sent.append((event, data))


@pytest.fixture
def app(monkeypatch: pytest.MonkeyPatch) -> Any:
    app = create_app(
        Embry0Config(
            _env_file=None, auth_dev_mode=True, webhook_dev_mode=True, dashboard_public_url="https://e0.example"
        )
    )
    app.state.db = None
    app.state.asks_repo = FakeAsks()
    app.state.users_repo = FakeUsers()
    app.state.people_repo = FakePeople()
    app.state.webhook_notifier = FakeNotifier()
    app.state.settings = FakeSettings({"asks": {"enabled": True}})
    open_decisions = {"offer:crack:1": dict(CRACK), "done:job-1": dict(JOB)}
    app.state.open_decisions = open_decisions

    async def get_decision(decision_id: str, _request: Any) -> dict[str, Any]:
        if decision_id not in open_decisions:
            raise HTTPException(status_code=404, detail="answered")
        return dict(open_decisions[decision_id])

    started: list[tuple[str, str]] = []
    app.state.started = started

    async def accept(proposal_id: str, body: Any, _request: Any) -> dict[str, Any]:
        started.append((proposal_id, body.by))
        open_decisions.pop(f"offer:{proposal_id}", None)
        return {"proposal_id": proposal_id, "decision": "accept", "by": body.by, "job_id": "job-9"}

    async def open_now(_request: Any) -> list[dict[str, Any]]:
        return [dict(d) for d in open_decisions.values()]

    monkeypatch.setattr(decisions_api, "get_decision", get_decision)
    monkeypatch.setattr(asks_api, "open_decisions", open_now)
    monkeypatch.setattr(proposals_api, "accept_proposal", accept)
    return app


async def call(app: Any, method: str, url: str, **kw: Any) -> Any:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        return await client.request(method, url, headers=HEADERS, **kw)


@pytest.mark.asyncio
async def test_the_feed_gives_each_due_ask_its_card_code_person_and_chat_actions(app: Any) -> None:
    app.state.settings = FakeSettings({"asks": {"enabled": True, **ALWAYS}})
    app.state.asks_repo.rows = [
        ask("a1", "offer:crack:1", "ada@example.com"),
        ask("a2", "done:job-1", "github:bo"),
        ask("a3", "offer:gone:9", "ada@example.com"),
        ask("a4", "offer:crack:1", "cy@example.com", due_at=NOW + timedelta(hours=3)),
    ]
    app.state.asks_repo.codes["offer:gone:9"] = "GONE"
    due = (await call(app, "GET", "/api/v1/asks/due")).json()["asks"]
    assert [a["id"] for a in due] == ["a1", "a2"], "the answered one is left out, the later one waits"
    assert due[0]["code"] == "ABCD" and due[0]["recipient"] == {
        "key": "ada@example.com",
        "email": "ada@example.com",
        "name": "Ada",
        # #179: a person embry0 knows; to a caller with no repository allowlist, their chat handles (none here) and
        # the time zone their ask is timed by.
        "unknown": False,
        "chat": [],
        "timezone": "UTC",
    }
    assert due[0]["actions"] == ["start", "decline", "later", "send_to"]
    assert due[0]["dashboard_url"] == "https://e0.example/decisions?stage=offered"
    assert due[1]["recipient"]["key"] == "github:bo" and due[1]["actions"] == ["send_to"], (
        "no merge without an approval"
    )
    assert app.state.asks_repo.rows[2]["state"] == "queued", (
        "the feed withdraws nothing: a key may not see every decision, and the ask loop sees them all"
    )


@pytest.mark.asyncio
async def test_the_feed_is_empty_while_asks_are_off_even_with_live_asks_stored(app: Any) -> None:
    app.state.asks_repo.rows = [
        ask("a1", "offer:crack:1", "ada@example.com"),
        ask("a2", "done:job-1", "github:bo", state="sent", sent_at=NOW - timedelta(days=2)),
    ]
    app.state.settings = FakeSettings({"asks": {"enabled": False, **ALWAYS}})
    off = await call(app, "GET", "/api/v1/asks/due")
    assert off.status_code == 200, off.text
    assert off.json()["asks"] == [], "asks off means none is handed to a chat to send, queued or due a reminder"
    assert off.json()["enabled"] is False
    assert [r["state"] for r in app.state.asks_repo.rows] == ["queued", "sent"], "they wait, untouched"

    app.state.settings.data = {"asks": {"enabled": True, **ALWAYS}}
    on = (await call(app, "GET", "/api/v1/asks/due")).json()
    assert [a["id"] for a in on["asks"]] == ["a2", "a1"] and on["enabled"] is True, (
        "the same app, turned on in the document: the next request serves them, the reminder first"
    )


@pytest.mark.asyncio
async def test_the_feed_reads_the_document_on_each_request(app: Any) -> None:
    app.state.asks_repo.rows = [
        ask("a1", "offer:crack:1", "ada@example.com", state="sent", sent_at=NOW - timedelta(hours=30))
    ]
    always = {"enabled": True, **ALWAYS}
    app.state.settings = FakeSettings({"asks": {**always, "remind_hours": 48}})
    assert (await call(app, "GET", "/api/v1/asks/due")).json()["asks"] == [], "sent 30 hours ago, reminded after 48"
    assert app.state.settings.reads == 1, "one snapshot per request"
    app.state.settings.data = {"asks": {**always, "remind_hours": 24}}
    due = (await call(app, "GET", "/api/v1/asks/due")).json()["asks"]
    assert [(a["id"], a["reminder"]) for a in due] == [("a1", True)], "remind_hours 24, read on the next request"


@pytest.mark.asyncio
async def test_a_sent_report_moves_the_ask_on_and_a_later_one_counts_as_the_reminder(app: Any) -> None:
    app.state.asks_repo.rows = [ask("a1", "offer:crack:1", "ada@example.com")]
    first = (await call(app, "POST", "/api/v1/asks/a1/sent", json={"message_ref": "msg-1"})).json()
    assert first["state"] == "sent" and first["message_ref"] == "msg-1"
    copy = (await call(app, "POST", "/api/v1/asks/a1/sent", json={})).json()
    assert (copy["state"], copy["reminders"]) == ("sent", 0), "a second poll's copy right after it is not the reminder"
    app.state.asks_repo.rows[0]["sent_at"] -= timedelta(days=1)
    second = (await call(app, "POST", "/api/v1/asks/a1/sent", json={})).json()
    assert second["state"] == "reminded" and second["reminders"] == 1
    assert (await call(app, "POST", "/api/v1/asks/a1/sent", json={})).status_code == 409


@pytest.mark.asyncio
async def test_a_press_answers_once_through_the_dashboard_s_path_and_a_second_press_returns_the_first(app: Any) -> None:
    app.state.asks_repo.rows = [ask("a1", "offer:crack:1", "ada@example.com", state="sent", message_ref="msg-1")]
    first = await call(
        app, "POST", "/api/v1/asks/answer", json={"code": "abcd", "action": "start", "person": "ada@example.com"}
    )
    assert first.status_code == 200, first.text
    assert first.json()["answer"] == "start" and first.json()["result"]["job_id"] == "job-9"
    assert app.state.started == [("crack:1", "ada@example.com")]
    assert first.json()["asks"] == [{"id": "a1", "recipient": "ada@example.com", "message_ref": "msg-1"}]
    assert app.state.webhook_notifier.sent[-1][0] == "ask.answered"
    again = (
        await call(
            app, "POST", "/api/v1/asks/answer", json={"code": "ABCD", "action": "decline", "person": "ada@example.com"}
        )
    ).json()
    assert again == {"already": True, "answer": "start", "by": "ada@example.com", "asks": []}
    assert app.state.started == [("crack:1", "ada@example.com")], "nothing ran twice"


@pytest.mark.asyncio
async def test_only_an_owner_the_hand_off_s_person_or_an_admin_may_answer(app: Any) -> None:
    body = {"code": "ABCD", "action": "start"}
    assert (
        await call(app, "POST", "/api/v1/asks/answer", json={**body, "person": "cy@example.com"})
    ).status_code == 403
    assert (
        await call(app, "POST", "/api/v1/asks/answer", json={**body, "person": "stranger@example.com"})
    ).status_code == 403
    app.state.open_decisions["offer:crack:1"]["assigned_to"] = {"email": "cy@example.com"}
    assert (
        await call(app, "POST", "/api/v1/asks/answer", json={**body, "person": "ada@example.com"})
    ).status_code == 403
    assert (
        await call(app, "POST", "/api/v1/asks/answer", json={**body, "person": "cy@example.com"})
    ).status_code == 200
    assert (
        await call(
            app, "POST", "/api/v1/asks/answer", json={"code": "QQQQ", "action": "start", "person": "x@example.com"}
        )
    ).status_code == 404


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("person", "tier", "disabled", "status"),
    [
        pytest.param("stranger@example.com", "admin", False, 403, id="an-admin-s-row-makes-no-stranger-an-admin"),
        pytest.param("ada@example.com", "operator", True, 200, id="a-disabled-row-turns-no-owner-away"),
    ],
)
async def test_a_row_holding_the_named_address_unverified_lends_it_nothing(
    app: Any, monkeypatch: pytest.MonkeyPatch, person: str, tier: str, disabled: bool, status: int
) -> None:
    """The person the relay names is the user whose verified address it is: a row holding the address unverified is
    not theirs, so its tier makes no stranger an admin, and, disabled, it turns no owner away."""
    held = SimpleNamespace(id="usr-held", email=person, name="Held", tier=tier, email_verified=False, disabled=disabled)
    monkeypatch.setitem(FakeUsers.USERS, person, held)
    answered = await call(
        app, "POST", "/api/v1/asks/answer", json={"code": "ABCD", "action": "start", "person": person}
    )
    assert answered.status_code == status, f"{person} named, a row holding it unverified: {answered.text}"


@pytest.mark.asyncio
async def test_the_feed_says_how_many_wait_how_many_come_at_once_and_who_is_hearing_for_the_first_time(
    app: Any,
) -> None:
    app.state.settings = FakeSettings({"asks": {"enabled": True, "max_open_per_person": 1, **ALWAYS}})
    app.state.asks_repo.rows = [
        ask("a1", "offer:crack:1", "ada@example.com"),
        ask("a2", "done:job-1", "ada@example.com"),
        ask("a3", "offer:crack:1", "cy@example.com", state="sent", sent_at=NOW),
        ask("a4", "done:job-1", "cy@example.com"),
    ]
    assert (await call(app, "GET", "/api/v1/asks/due")).json()["asks"] != []
    app.state.settings = FakeSettings({"asks": {"enabled": True, "max_open_per_person": 2, **ALWAYS}})
    for r in app.state.asks_repo.rows:
        r["lease_until"] = None
    due = {a["id"]: a for a in (await call(app, "GET", "/api/v1/asks/due")).json()["asks"]}
    assert due["a2"]["waiting"] == 2 and due["a2"]["at_once"] == 2, (
        "the count takes in those that wait behind the limit"
    )
    assert due["a2"]["first"] is True, "ada was never sent one"
    assert due["a4"]["first"] is False, "cy was"


@pytest.mark.asyncio
async def test_what_a_chat_is_spared_waits_behind_the_rest(app: Any) -> None:
    app.state.settings = FakeSettings(
        {"asks": {"enabled": True, "include_held": True, "max_open_per_person": 1, **ALWAYS}}
    )
    app.state.open_decisions["offer:crack:1"]["held"] = True
    app.state.asks_repo.rows = [
        ask("a1", "offer:crack:1", "ada@example.com"),
        ask("a2", "done:job-1", "ada@example.com"),
    ]
    due = (await call(app, "GET", "/api/v1/asks/due")).json()["asks"]
    assert [a["id"] for a in due] == ["a2"], "a held decision comes after what is not held, whatever its rank"


@pytest.mark.asyncio
async def test_the_recap_counts_what_waits_what_was_worked_and_what_came_in(app: Any) -> None:
    app.state.settings = FakeSettings({"asks": {"enabled": True, "unowned_group": "triage", **ALWAYS}})
    since = NOW - timedelta(days=1)
    earlier = NOW - timedelta(days=3)
    done = {"state": "answered", "created_at": earlier, "answered_at": NOW - timedelta(hours=1)}
    app.state.asks_repo.rows = [
        ask("a1", "offer:crack:1", "ada@example.com", created_at=earlier),
        ask("a2", "done:job-1", "ada@example.com"),
        ask("a3", "offer:crack:1", "group:triage", created_at=earlier),
        ask("a4", "gone:1", "ADA@example.com", answered_by="ada@example.com", **done),
        ask("a5", "gone:1", "cy@example.com", answered_by="ada@example.com", **done),
        ask("a6", "gone:2", "group:triage", answered_by="cy@example.com", **done),
        ask(
            "a7",
            "gone:3",
            "ada@example.com",
            answered_by="ada@example.com",
            state="answered",
            created_at=earlier,
            answered_at=earlier,
        ),
        ask("a8", "gone:4", "ada@example.com", state="withdrawn"),
        ask("a9", "offer:crack:1", "github:bo"),
    ]
    got = await call(app, "GET", "/api/v1/asks/recap", params={"since": since.isoformat()})
    assert got.status_code == 200, got.text
    numbers = {r["recipient"]["key"]: (r["waiting"], r["worked"], r["new"]) for r in got.json()["recaps"]}
    assert numbers == {
        "ada@example.com": (2, 1, 1),
        "group:triage": (1, 1, 0),
    }, "one decision answered is one worked however many held it, and someone it could not reach is left out"


@pytest.mark.asyncio
async def test_the_feed_says_which_day_it_is_and_whether_it_is_working_hours(app: Any) -> None:
    app.state.settings = FakeSettings({"asks": {"enabled": True, **ALWAYS, "timezone": "UTC"}})
    due = (await call(app, "GET", "/api/v1/asks/due")).json()
    assert due["working"] is True and due["day"] == datetime.now(UTC).date().isoformat()
    app.state.settings = FakeSettings(
        {"asks": {"enabled": True, "hours": "00-24", "weekdays": "mon", "timezone": "UTC"}}
    )
    never_today = (await call(app, "GET", "/api/v1/asks/due")).json()["working"]
    assert never_today is (datetime.now(UTC).weekday() == 0)


@pytest.mark.asyncio
async def test_the_dashboard_link_goes_only_to_those_it_would_let_in(app: Any) -> None:
    app.state.settings = FakeSettings({"asks": {"enabled": True, "unowned_group": "triage", **ALWAYS}})
    app.state.asks_repo.rows = [
        ask("a1", "offer:crack:1", "ada@example.com"),
        ask("a2", "done:job-1", "nora@example.com"),
        ask("a3", "offer:crack:1", "group:triage"),
    ]
    due = (await call(app, "GET", "/api/v1/asks/due")).json()["asks"]
    links = {a["recipient"]["key"]: a["dashboard_url"] for a in due}
    assert links["ada@example.com"] == "https://e0.example/decisions?stage=offered"
    assert links["nora@example.com"] == "", "no role there: it would only refuse them"
    assert links["group:triage"] == "https://e0.example/decisions?stage=offered"


@pytest.mark.asyncio
async def test_a_group_is_asked_by_name_and_anyone_embry0_knows_may_answer_for_it(app: Any) -> None:
    app.state.settings = FakeSettings({"asks": {"enabled": True, "unowned_group": "triage", **ALWAYS}})
    app.state.open_decisions["offer:crack:1"]["owners"] = []
    app.state.asks_repo.rows = [ask("a1", "offer:crack:1", "group:triage"), ask("a2", "done:job-1", "group:triage")]
    due = (await call(app, "GET", "/api/v1/asks/due")).json()["asks"]
    assert due[0]["recipient"] == {
        "key": "group:triage",
        "group": "triage",
        "email": None,
        "name": "triage",
        # A group follows its decision's organization (#179); it has no handle of a person's.
        "unknown": False,
        "chat": [],
        "timezone": "UTC",
    }
    assert due[0]["waiting"] == 2

    body = {"code": "ABCD", "action": "start"}
    assert (
        await call(app, "POST", "/api/v1/asks/answer", json={**body, "person": "stranger@example.com"})
    ).status_code == 403, "someone embry0 does not know is refused all the same"
    answered = await call(app, "POST", "/api/v1/asks/answer", json={**body, "person": "cy@example.com"})
    assert answered.status_code == 200
    assert answered.json()["waiting"] == {"group:triage": 1}, "a chat can say how many are left"


@pytest.mark.asyncio
async def test_a_decision_nobody_owns_is_nobody_s_to_answer_without_a_group(app: Any) -> None:
    app.state.open_decisions["offer:crack:1"]["owners"] = []
    response = await call(
        app, "POST", "/api/v1/asks/answer", json={"code": "ABCD", "action": "start", "person": "cy@example.com"}
    )
    assert response.status_code == 403


@pytest.mark.asyncio
async def test_everything_waiting_on_a_person_lists_what_they_were_sent_first_and_counts_them_all(app: Any) -> None:
    app.state.asks_repo.rows = [
        ask("a1", "offer:crack:1", "ada@example.com"),
        ask("a2", "done:job-1", "ada@example.com", state="sent", sent_at=NOW),
        ask("a3", "offer:crack:1", "cy@example.com"),
        ask("a4", "offer:gone:9", "ada@example.com"),
    ]
    app.state.asks_repo.codes["offer:gone:9"] = "GONE"
    mine = (await call(app, "GET", "/api/v1/asks/of?person=ADA@example.com&limit=1")).json()
    assert mine["person"] == "ada@example.com"
    assert mine["waiting"] == 2, "not cy's, and not one whose decision closed"
    assert mine["repos"] == [{"repo": "acme/web", "count": 2}]
    assert [a["code"] for a in mine["asks"]] == ["WXYZ"], "limit cuts the list, not the count"
    assert mine["asks"][0]["sent"] is True and mine["asks"][0]["title"] == "A job"


@pytest.mark.asyncio
async def test_one_decision_reads_by_its_code(app: Any) -> None:
    found = (await call(app, "GET", "/api/v1/asks/decision/abcd")).json()
    assert found["code"] == "ABCD" and found["decision"]["title"] == "A crack"
    assert found["actions"] == ["start", "decline", "later", "send_to"]
    assert (await call(app, "GET", "/api/v1/asks/decision/QQQQ")).status_code == 404


@pytest.mark.asyncio
async def test_a_start_the_gate_refuses_says_why_and_the_ask_stays_open(
    app: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    app.state.asks_repo.rows = [ask("a1", "offer:crack:1", "ada@example.com", state="sent")]

    async def refused(*args: Any, **kwargs: Any) -> Any:
        raise HTTPException(status_code=429, detail="dispatch refused: dispatch rate limit reached")

    monkeypatch.setattr(proposals_api, "accept_proposal", refused)
    response = await call(
        app, "POST", "/api/v1/asks/answer", json={"code": "ABCD", "action": "start", "person": "ada@example.com"}
    )
    assert response.status_code == 429 and "rate limit" in response.json()["detail"]
    assert app.state.asks_repo.rows[0]["state"] == "sent", "it can be answered again"


class FakeJobs:
    def __init__(self) -> None:
        self.rows = {
            "job-q": {
                "job_id": "job-q",
                "status": "awaiting_input",
                "repo": "acme/web",
                "title": "Q",
                "dispatched_by": "ada@example.com",
            },
            "job-p": {
                "job_id": "job-p",
                "status": "paused",
                "repo": "acme/web",
                "title": "P",
                "dispatched_by": "ADA@example.com",
            },
            "job-s": {
                "job_id": "job-s",
                "status": "paused",
                "repo": "acme/web",
                "title": "S",
                "dispatched_by": "embry0:master-key",
            },
        }

    async def get(self, job_id: str) -> dict[str, Any] | None:
        return self.rows.get(job_id)

    async def started_and_waiting(self, person: str) -> list[dict[str, Any]]:
        return [r for r in self.rows.values() if r["dispatched_by"].lower() == person.lower()]


class FakeInputs:
    def __init__(self) -> None:
        self.rows = {
            "inp-1": {
                "id": "inp-1",
                "job_id": "job-q",
                "issue_id": None,
                "status": "pending",
                "importance": "blocking",
                "question": "Which?",
            },
            "inp-2": {
                "id": "inp-2",
                "job_id": "job-q",
                "issue_id": None,
                "status": "pending",
                "importance": "auto_answerable",
                "question": "Minor",
            },
            "inp-3": {
                "id": "inp-3",
                "job_id": "job-q",
                "issue_id": "iss-1",
                "status": "pending",
                "importance": "blocking",
                "question": "Tracked",
            },
        }

    async def get(self, input_id: str) -> dict[str, Any] | None:
        return self.rows.get(input_id)

    async def list_by_job(self, job_id: str, *, repos: Any = None) -> list[dict[str, Any]]:
        return [r for r in self.rows.values() if r["job_id"] == job_id and r["issue_id"] is None]


@pytest.fixture
def steered(app: Any, monkeypatch: pytest.MonkeyPatch) -> Any:
    from embry0.api.v1 import issues as issues_api
    from embry0.api.v1 import jobs as jobs_api

    app.state.jobs_repo = FakeJobs()
    app.state.inputs_repo = FakeInputs()
    app.state.issues_repo = SimpleNamespace()
    app.state.issue_executor = SimpleNamespace()
    app.state.calls = []

    async def job_answer(
        job_id: str, input_id: str, req: Any, request: Any, jobs: Any, answerer: Any, **how: Any
    ) -> dict[str, Any]:
        assert how == {"via": "chat"}, how
        app.state.calls.append(("job", job_id, input_id, req.answer, answerer.actor))
        return {"id": input_id, "status": "answered"}

    async def issue_answer(
        issue_id: str,
        input_id: str,
        req: Any,
        request: Any,
        issues: Any,
        inputs: Any,
        executor: Any,
        answerer: Any,
        **how: Any,
    ) -> Any:
        assert how == {"via": "chat"}, how
        app.state.calls.append(("issue", issue_id, input_id, req.answer, answerer.actor))
        return SimpleNamespace(model_dump=lambda mode: {"id": input_id, "status": "answered"})

    async def resume(job_id: str, req: Any, request: Any, jobs: Any, answerer: Any, **how: Any) -> dict[str, Any]:
        assert how == {"via": "chat"}, how
        app.state.calls.append(("resume", job_id, req.choice, req.guidance, answerer.actor))
        return {"job_id": job_id, "status": "resuming", "choice": req.choice}

    monkeypatch.setattr(jobs_api, "answer_job_input_as", job_answer)
    monkeypatch.setattr(issues_api, "answer_issue_input_as", issue_answer)

    async def cancel(job_id: str, request: Any, jobs: Any, answerer: Any) -> dict[str, Any]:
        app.state.calls.append(("cancel", job_id, answerer.actor))
        return {"job_id": job_id, "status": "cancelled"}

    monkeypatch.setattr(jobs_api, "resume_job_as", resume)
    monkeypatch.setattr(jobs_api, "cancel_job_as", cancel)
    return app


@pytest.mark.asyncio
async def test_a_person_s_list_has_the_questions_and_pauses_of_the_jobs_they_started(steered: Any) -> None:
    mine = (await call(steered, "GET", "/api/v1/asks/of?person=ada@example.com")).json()
    assert mine["questions"] == [
        {"job_id": "job-q", "repo": "acme/web", "title": "Q", "input_id": "inp-1", "question": "Which?"}
    ]
    assert mine["paused"] == [{"job_id": "job-p", "repo": "acme/web", "title": "P"}]
    group = (await call(steered, "GET", "/api/v1/asks/of?person=group:triage")).json()
    assert group["questions"] == [] and group["paused"] == []


@pytest.mark.asyncio
async def test_whoever_started_a_job_answers_its_question_as_themselves(steered: Any) -> None:
    url = "/api/v1/asks/jobs/job-q/answer"
    done = await call(steered, "POST", url, json={"person": "ada@example.com", "input_id": "inp-1", "answer": "This"})
    assert done.status_code == 200, done.text
    tracked = await call(
        steered, "POST", url, json={"person": "ada@example.com", "input_id": "inp-3", "answer": "That"}
    )
    assert tracked.status_code == 200, tracked.text
    assert steered.state.calls == [
        ("job", "job-q", "inp-1", "This", "ada@example.com"),
        ("issue", "iss-1", "inp-3", "That", "ada@example.com"),
    ]


@pytest.mark.asyncio
async def test_only_whoever_started_a_job_or_an_admin_may_steer_it(steered: Any) -> None:
    answer = {"input_id": "inp-1", "answer": "x"}
    url = "/api/v1/asks/jobs/job-q/answer"
    assert (await call(steered, "POST", url, json={**answer, "person": "cy@example.com"})).status_code == 403
    assert (await call(steered, "POST", url, json={**answer, "person": "stranger@example.com"})).status_code == 403
    assert steered.state.calls == []
    assert (await call(steered, "POST", url, json={**answer, "person": "root@example.com"})).status_code == 200
    gone = await call(
        steered, "POST", "/api/v1/asks/jobs/job-none/answer", json={**answer, "person": "ada@example.com"}
    )
    assert gone.status_code == 404
    other = {"input_id": "inp-9", "answer": "x", "person": "ada@example.com"}
    assert (await call(steered, "POST", url, json=other)).status_code == 404, "that job has no such question"
    started_by_a_key = await call(
        steered, "POST", "/api/v1/asks/jobs/job-s/resume", json={"person": "ada@example.com", "choice": "abandon"}
    )
    assert started_by_a_key.status_code == 403


@pytest.mark.asyncio
async def test_a_chat_stops_a_job_as_the_person_whatever_state_it_is_in(steered: Any) -> None:
    ada = {"person": "ada@example.com"}
    waiting = await call(steered, "POST", "/api/v1/asks/jobs/job-q/stop", json=ada)
    assert waiting.status_code == 200, waiting.text
    paused = await call(steered, "POST", "/api/v1/asks/jobs/job-p/stop", json=ada)
    assert paused.status_code == 200, paused.text
    assert steered.state.calls == [
        ("cancel", "job-q", "ada@example.com"),
        ("resume", "job-p", "abandon", "", "ada@example.com"),
    ]
    steered.state.calls.clear()
    url = "/api/v1/asks/jobs/job-q/stop"
    assert (await call(steered, "POST", url, json={"person": "cy@example.com"})).status_code == 403
    assert (await call(steered, "POST", "/api/v1/asks/jobs/job-s/stop", json=ada)).status_code == 403
    assert steered.state.calls == []
    assert (await call(steered, "POST", url, json={"person": "root@example.com"})).status_code == 200


@pytest.mark.asyncio
async def test_a_job_no_person_started_is_its_organization_s_people_s_while_a_group_takes_its_cards(
    steered: Any,
) -> None:
    """The group is the one the cards of such a job go to (``question_cards.group``), and its people are those who
    own a repository of the job's organization; the asks feed's ``asks.unowned_group`` alone opens nothing."""
    url = "/api/v1/asks/jobs/job-s/stop"
    # Cy owns another repository of the job's organization: one of its people.
    steered.state.proposals_repo = SimpleNamespace(owners=AsyncMock(return_value={"acme/api": ["cy"]}))
    steered.state.settings = FakeSettings({"asks": {"enabled": True, "unowned_group": "triage", **ALWAYS}})
    assert (await call(steered, "POST", url, json={"person": "cy@example.com"})).status_code == 403, (
        "the asks feed's group opened a job no person started"
    )
    steered.state.settings = FakeSettings({"asks": {"enabled": True, **ALWAYS}, "question_cards": {"group": "triage"}})
    assert (await call(steered, "POST", url, json={"person": "nora@example.com"})).status_code == 403, (
        "a person who owns nothing in the job's organization stopped it"
    )
    assert (await call(steered, "POST", url, json={"person": "cy@example.com"})).status_code == 200
    assert (await call(steered, "POST", url, json={"person": "stranger@example.com"})).status_code == 403
    theirs = await call(steered, "POST", "/api/v1/asks/jobs/job-q/stop", json={"person": "cy@example.com"})
    assert theirs.status_code == 403, "a job a person started stays theirs"


@pytest.mark.asyncio
async def test_a_chat_keeps_a_paused_job_going_or_stops_it_and_takes_nothing_as_it_is(steered: Any) -> None:
    url = "/api/v1/asks/jobs/job-p/resume"
    going = await call(
        steered,
        "POST",
        url,
        json={"person": "ada@example.com", "choice": "continue_retrying", "guidance": "Skip the docs"},
    )
    assert going.status_code == 200, going.text
    assert steered.state.calls == [("resume", "job-p", "continue_retrying", "Skip the docs", "ada@example.com")]
    kept = await call(steered, "POST", url, json={"person": "ada@example.com", "choice": "merge_as_is"})
    assert kept.status_code == 422, "that stays on the dashboard"


@pytest.mark.asyncio
async def test_a_press_may_not_name_an_embry0_actor(app: Any) -> None:
    """The person is who the answer is recorded as and who starts the work; an embry0 actor's name is not a person's."""
    resp = await call(
        app, "POST", "/api/v1/asks/answer", json={"code": "ABCD", "action": "start", "person": "embry0:scout"}
    )
    assert resp.status_code == 422, f"a press naming an embry0 actor is refused, got {resp.status_code}: {resp.text}"


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["start", "decline", "later"])
async def test_a_press_by_a_long_address_answers_as_it(app: Any, monkeypatch: pytest.MonkeyPatch, action: str) -> None:
    """A press may name any address a person may have (up to 320 characters); the answer it passes on to the
    dashboard's path takes the same, so a long one is answered as itself, not refused there."""
    person = f"{'a' * 300}@example.com"
    monkeypatch.setitem(
        FakeUsers.USERS,
        person,
        SimpleNamespace(id="usr-long", email=person, name="Long", tier="admin", email_verified=True),
    )
    answered: list[tuple[str, str]] = []

    async def answer(proposal_id: str, body: Any, _request: Any) -> dict[str, Any]:
        answered.append((proposal_id, body.by))
        app.state.open_decisions.pop(f"offer:{proposal_id}", None)
        return {"proposal_id": proposal_id, "by": body.by}

    monkeypatch.setattr(proposals_api, "decline_proposal", answer)
    monkeypatch.setattr(proposals_api, "snooze_proposal", answer)
    pressed = await call(app, "POST", "/api/v1/asks/answer", json={"code": "ABCD", "action": action, "person": person})
    assert pressed.status_code == 200, f"{action} by a {len(person)}-character address: {pressed.status_code}"
    assert (app.state.started + answered) == [("crack:1", person)], f"{action}: {app.state.started + answered}"


#: The game layer on (nothing written) and off (``ui.game: false``): a chat's answers read the same either way.
GAME = {"on": {}, "off": {"ui": {"game": False}}}


@pytest.mark.asyncio
@pytest.mark.parametrize("game", list(GAME))
async def test_a_chat_cannot_take_an_action_the_dashboard_keeps(app: Any, game: str) -> None:
    app.state.settings = FakeSettings({"asks": {"enabled": True}, **GAME[game]})
    resp = await call(
        app, "POST", "/api/v1/asks/answer", json={"code": "WXYZ", "action": "merge", "person": "ada@example.com"}
    )
    assert resp.status_code == 409 and resp.json()["detail"] == "merge is not open on that decision from a chat", (
        f"the game {game}: {resp.text}"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("game", list(GAME))
async def test_a_decision_answered_elsewhere_is_named_without_the_game_s_word(app: Any, game: str) -> None:
    """A chat relays these answers whether the game layer is on or off, so they say decision, never quest."""
    app.state.settings = FakeSettings({"asks": {"enabled": True}, **GAME[game]})
    app.state.open_decisions.pop("offer:crack:1")
    pressed = await call(
        app, "POST", "/api/v1/asks/answer", json={"code": "ABCD", "action": "start", "person": "ada@example.com"}
    )
    read = await call(app, "GET", "/api/v1/asks/decision/ABCD")
    for resp in (pressed, read):
        assert resp.status_code == 409, (
            f"the game {game}: a decision answered elsewhere: {resp.status_code} {resp.text}"
        )
        assert resp.json()["detail"] == "that decision was answered or moved on elsewhere", (
            f"the game {game}: {resp.text}"
        )


def _decide(app: Any, *decisions: tuple[str, str]) -> None:
    """Make ``(decision id, repository)`` the open decisions, in that order (worst first), each with a code."""
    app.state.open_decisions.clear()
    for i, (decision_id, repo) in enumerate(decisions):
        app.state.open_decisions[decision_id] = {**CRACK, "id": decision_id, "repo": repo}
        app.state.asks_repo.codes[decision_id] = f"C{i:03d}"


@pytest.mark.asyncio
async def test_a_person_s_open_asks_count_per_organization(app: Any) -> None:
    """Spec 2026-10-29, section 11: a person asked about two organizations' decisions holds each one's number."""
    _decide(
        app,
        ("offer:acme:1", "acme/web"),
        ("offer:acme:2", "acme/api"),
        ("offer:globex:1", "globex/gizmos"),
        ("offer:none:1", ""),
    )
    app.state.settings = LayeredSettings({"enabled": True, **ALWAYS, "max_open_per_person": 1}, {})
    app.state.asks_repo.rows = [
        ask("held", "offer:acme:1", "ada@example.com", state="sent", sent_at=NOW - timedelta(hours=1)),
        ask("acme", "offer:acme:2", "ada@example.com"),
        ask("globex", "offer:globex:1", "ada@example.com"),
        ask("none", "offer:none:1", "ada@example.com"),
    ]
    due = (await call(app, "GET", "/api/v1/asks/due")).json()["asks"]
    assert [a["id"] for a in due] == ["globex", "none"], (
        "ada holds acme's one unanswered ask, so acme's next waits; globex's, and the one about a decision "
        f"with no repository, each count apart and go out: {[a['id'] for a in due]}"
    )


@pytest.mark.asyncio
async def test_the_feed_holds_each_ask_to_its_organization_s_layer(app: Any) -> None:
    """Reminder hours, the reminder delay and the per-person limit each come from the ask's organization.

    The queued asks are all within their organization's working hours, which
    they need to go out (#276).
    """
    elsewhere = DAYS[(NOW.weekday() + 3) % 7]
    _decide(
        app,
        ("offer:acme:1", "acme/web"),
        ("offer:acme:2", "acme/web"),
        ("offer:globex:1", "globex/gizmos"),
        ("offer:initech:1", "initech/tools"),
        ("offer:none:1", ""),
    )
    app.state.settings = LayeredSettings(
        {"enabled": True, **ALWAYS, "remind_hours": 24, "max_open_per_person": 3},
        {"acme": {"remind_hours": 48, "max_open_per_person": 1}, "globex": {"weekdays": elsewhere}},
    )
    sent = {"state": "sent", "sent_at": NOW - timedelta(hours=30)}
    app.state.asks_repo.rows = [
        ask("remind-acme", "offer:acme:1", "ada@example.com", **sent),
        ask("remind-globex", "offer:globex:1", "ada@example.com", **sent),
        ask("remind-none", "offer:none:1", "ada@example.com", **sent),
        ask("queued-acme", "offer:acme:2", "ada@example.com"),
        ask("queued-initech", "offer:initech:1", "ada@example.com"),
    ]
    due = (await call(app, "GET", "/api/v1/asks/due")).json()["asks"]
    assert [(a["id"], a["reminder"]) for a in due] == [("remind-none", True), ("queued-initech", False)], (
        "sent 30 hours ago: acme reminds after 48 hours, and today is not one of globex's working days, so "
        "only the ask with no repository is reminded, by the deployment's 24 hours; acme's limit of one is "
        "held, and initech, with no layer, counts its own asks against the deployment's three: "
        f"{[(a['id'], a['reminder']) for a in due]}"
    )


class FrozenClock(datetime):
    """``datetime`` whose ``now()`` is :attr:`at`: the feed reads the real clock."""

    at = NOW

    @classmethod
    def now(cls, tz: Any = None) -> Any:
        return cls.at.astimezone(tz) if tz is not None else cls.at


@pytest.mark.asyncio
async def test_a_queued_ask_freed_outside_working_hours_stays_queued_until_the_next_working_time(
    app: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#276: ada answers acme's one ask at night in Tokyo; the ask behind it goes out on the next working morning."""
    monkeypatch.setattr(asks_api, "datetime", FrozenClock)
    _decide(app, ("offer:acme:1", "acme/web"), ("offer:acme:2", "acme/web"))
    app.state.settings = LayeredSettings(
        {"enabled": True, "max_open_per_person": 1}, {"acme": {"timezone": "Asia/Tokyo"}}
    )
    friday_10_jst = datetime(2026, 10, 30, 1, 0, tzinfo=UTC)
    held = ask("held", "offer:acme:1", "ada@example.com", state="sent", sent_at=friday_10_jst, due_at=friday_10_jst)
    behind = ask("behind", "offer:acme:2", "ada@example.com", due_at=friday_10_jst, created_at=friday_10_jst)
    app.state.asks_repo.rows = [held, behind]

    FrozenClock.at = datetime(2026, 10, 30, 7, 0, tzinfo=UTC)  # Friday 16:00 in Tokyo
    due = [a["id"] for a in (await call(app, "GET", "/api/v1/asks/due")).json()["asks"]]
    assert due == [], f"ada holds acme's one ask, so the ask behind it waits: {due}"

    held["state"] = "answered"
    app.state.open_decisions.pop("offer:acme:1")
    FrozenClock.at = datetime(2026, 10, 30, 17, 0, tzinfo=UTC)  # Saturday 02:00 in Tokyo
    due = [a["id"] for a in (await call(app, "GET", "/api/v1/asks/due")).json()["asks"]]
    assert due == [], (
        "ada answered at 02:00 on Saturday in Tokyo, freeing her slot outside acme's working hours: "
        f"the ask behind it was due on Friday but waits for acme's working time: {due}"
    )
    assert behind["state"] == "queued", "it stays queued"

    FrozenClock.at = datetime(2026, 11, 2, 0, 0, tzinfo=UTC)  # Monday 09:00 in Tokyo
    due = [a["id"] for a in (await call(app, "GET", "/api/v1/asks/due")).json()["asks"]]
    assert due == ["behind"], f"it goes out at acme's next working time, 09:00 on Monday in Tokyo: {due}"
