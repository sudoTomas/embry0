"""Knowledge maps API (spec 2026-10-27): upload, read, marks that keep a weed lead, and sending parts to agents."""

from __future__ import annotations

import gzip
import json
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from embry0.api.deps import Principal
from embry0.api.session import SessionData
from embry0.api.v1 import knowledge_maps as maps_api
from embry0.api.v1 import proposals as proposals_api
from embry0.services.knowledge_maps import FORMAT, source_key
from embry0.services.leads import lead_id
from embry0.services.proposals import Decision
from tests.fixtures.proposal_answers import ProposalAnswers

HEADERS = {"X-Requested-With": "XMLHttpRequest"}
PROBE = "script:probe.mjs"
PROBE_LEAD = lead_id("weed", "acme/shop", source_key("shop", PROBE))


def _doc(nodes: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    return {
        "format": FORMAT,
        "slug": "shop",
        "title": "Shop",
        "repo": "acme/shop",
        "generated_at": "2026-10-27T15:00:00Z",
        "nodes": nodes
        if nodes is not None
        else [
            {"id": PROBE, "kind": "script", "label": "probe.mjs", "path": "scripts/probe.mjs", "x": 1, "y": 2},
            {"id": "script:util.mjs", "kind": "script", "label": "util.mjs", "path": "scripts/util.mjs"},
            {"id": "table:orders", "kind": "table", "label": "orders"},
        ],
        "edges": [],
        "details": {PROBE: {"narrative": {"does": "Prints one row."}}},
    }


class FakeMaps:
    """The repository's contract, in memory: a map is named by its owner and its slug (migration 133)."""

    def __init__(self) -> None:
        self.maps: dict[tuple[str | None, str], dict[str, Any]] = {}
        self.marks_: dict[tuple[str | None, str, str, str], dict[str, Any]] = {}
        self.sends: list[dict[str, Any]] = []
        self.jobs: dict[str, dict[str, Any]] = {}

    async def put(self, **row: Any) -> None:
        self.maps[(row["owner"], row["slug"])] = {**row, "graph_text": json.dumps(row["graph"])}

    async def summaries(self) -> list[dict[str, Any]]:
        return [
            {
                "slug": m["slug"],
                "owner": m["owner"],
                "title": m["title"],
                "repo": m["repo"],
                "uploaded_at": m["now"],
                "node_count": len(m["graph"]["nodes"]),
                "edge_count": 0,
            }
            for m in self.maps.values()
        ]

    async def owners(self, slug: str) -> list[str | None]:
        return sorted((o for o, s in self.maps if s == slug), key=lambda o: (o is None, o or ""))

    async def meta(self, slug: str, *, owner: str | None) -> dict[str, Any] | None:
        m = self.maps.get((owner, slug))
        return {"slug": slug, "owner": owner, "repo": m["repo"], "title": m["title"]} if m else None

    async def graph_text(self, slug: str, *, owner: str | None) -> tuple[str, datetime] | None:
        m = self.maps.get((owner, slug))
        return (m["graph_text"], m["now"]) if m else None

    async def detail(self, slug: str, node_id: str, *, owner: str | None) -> dict[str, Any] | None:
        return self.maps[(owner, slug)]["details"].get(node_id)

    async def delete(self, slug: str, *, owner: str | None) -> bool:
        return self.maps.pop((owner, slug), None) is not None

    async def set_mark(
        self, slug: str, node_id: str, by: str, verdict: str, note: str, *, owner: str | None, now: datetime
    ) -> None:
        self.marks_[(owner, slug, node_id, by)] = {
            "node_id": node_id,
            "marked_by": by,
            "verdict": verdict,
            "note": note,
            "marked_at": now,
        }

    async def clear_mark(self, slug: str, node_id: str, by: str, *, owner: str | None) -> None:
        self.marks_.pop((owner, slug, node_id, by), None)

    async def marks(self, slug: str, node_id: str | None = None, *, owner: str | None) -> list[dict[str, Any]]:
        return [m for (o, s, n, _), m in self.marks_.items() if (o, s) == (owner, slug) and node_id in (None, n)]

    async def add_send(self, **row: Any) -> int:
        self.sends.append(row)
        return len(self.sends)

    async def work(
        self, slug: str, node_id: str | None = None, *, owner: str | None, repos: list[str] | None = None
    ) -> list[dict[str, Any]]:
        newest: dict[str, dict[str, Any]] = {}
        for s in self.sends:
            if (s["owner"], s["slug"]) == (owner, slug) and node_id in (None, s["node_id"]):
                newest[s["node_id"]] = {**s, "job_status": self.jobs.get(s["job_id"] or "", {}).get("status")}
        return list(newest.values())


class FakeLeads:
    def __init__(self) -> None:
        self.rows: dict[str, dict[str, Any]] = {}

    async def upsert(self, leads: list[Any], *, now: datetime, areas: Any = None) -> None:
        for lead in leads:
            self.rows[lead.id] = {
                "id": lead.id,
                "kind": lead.kind,
                "repo": lead.repo,
                "source_key": lead.source_key,
                "title": lead.title,
                "summary": lead.summary,
                "details": lead.details,
                "url": lead.url,
                "severity": lead.severity,
                "effort": lead.effort,
                "action": lead.action,
                "area": None,
                "data": {**dict(lead.data), "paths": list(lead.paths), "labels": []},
                "state": "open",
                "first_seen": now,
                "last_seen": now,
            }

    async def close(self, lid: str, *, now: datetime) -> bool:
        row = self.rows.get(lid)
        if row is None or row["state"] != "open":
            return False
        row["state"] = "gone"
        return True

    async def get(self, lid: str) -> dict[str, Any] | None:
        return self.rows.get(lid)

    async def open_by_source_prefix(self, kind: str, prefix: str) -> list[dict[str, Any]]:
        return [
            r
            for r in self.rows.values()
            if r["kind"] == kind and r["state"] == "open" and r["source_key"].startswith(prefix)
        ]


class FakeProposals(ProposalAnswers):
    def __init__(self) -> None:
        super().__init__(lambda: datetime.now(UTC))


@pytest.fixture
def app(monkeypatch: pytest.MonkeyPatch) -> FastAPI:
    app = FastAPI()
    app.include_router(maps_api.router, prefix="/api/v1")
    st = app.state
    st.knowledge_maps_repo = FakeMaps()
    st.leads_repo = FakeLeads()
    st.proposals_repo = FakeProposals()
    # AUTH_DEV_MODE: the router alone, with no auth dependency, runs as the full-access caller it lets in.
    st.config = SimpleNamespace(
        audit_log_path=None, dashboard_public_url="https://embry0.example.com", auth_dev_mode=True
    )
    st.db = None
    st.issues_repo = MagicMock()
    st.issues_repo.create = AsyncMock(return_value="iss-new")
    st.issues_repo.update = AsyncMock()
    st.issue_executor = MagicMock()
    st.issue_executor.execute = AsyncMock(return_value="job-issue")
    st.issue_executor.dispatch_refusal = AsyncMock(return_value=None)
    st.jobs_repo = MagicMock()
    st.jobs_repo.create = AsyncMock(return_value="job-analysis")
    st.settings = _Settings(deployment={"maps": {"enabled": True}})

    async def no_audit(*args: Any, **kwargs: Any) -> None:
        return None

    monkeypatch.setattr(proposals_api, "emit_audit", no_audit)
    return app


async def _client(app: FastAPI) -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


async def _upload(client: AsyncClient, doc: dict[str, Any] | None = None) -> Any:
    body = gzip.compress(json.dumps(doc or _doc()).encode())
    return await client.put(
        "/api/v1/maps/shop",
        content=body,
        headers={**HEADERS, "Content-Encoding": "gzip", "Content-Type": "application/json"},
    )


async def test_an_upload_is_stored_and_served_as_it_is_with_an_etag(app: FastAPI) -> None:
    async with await _client(app) as client:
        put = await _upload(client)
        got = await client.get("/api/v1/maps/shop")
        again = await client.get("/api/v1/maps/shop", headers={"If-None-Match": got.headers["etag"]})
        listed = (await client.get("/api/v1/maps")).json()
        bad = await client.put("/api/v1/maps/shop", content=json.dumps({"format": "x"}), headers=HEADERS)
        garbled = await client.put(
            "/api/v1/maps/shop", content=b"not gzip", headers={**HEADERS, "Content-Encoding": "gzip"}
        )
        missing = await client.get("/api/v1/maps/nope")
    assert put.status_code == 200 and put.json() == {
        "slug": "shop",
        "owner": "acme",
        "nodes": 3,
        "edges": 0,
        "leads": 0,
        "leads_closed": 0,
    }
    assert [n["id"] for n in got.json()["nodes"]] == [PROBE, "script:util.mjs", "table:orders"]
    assert again.status_code == 304
    assert listed["maps"][0]["slug"] == "shop" and listed["maps"][0]["nodes"] == 3
    assert bad.status_code == 422 and "format must be" in bad.json()["detail"]
    assert garbled.status_code == 400 and missing.status_code == 404


async def test_the_viewer_reads_groups_and_areas_and_both_names_is_a_422(app: FastAPI) -> None:
    """#180: the viewer's payload serves the rings as groups (areas, their old name, was served one release more);
    an upload that gives both names is refused, since one would be dropped unseen."""
    rings = [{"id": "ops", "label": "Ops"}]
    async with await _client(app) as client:
        put = await _upload(client, {**_doc([{"id": PROBE, "group": "ops"}]), "groups": rings})
        got = (await client.get("/api/v1/maps/shop")).json()
        both = await _upload(client, {**_doc(), "groups": rings, "areas": rings})
    assert put.status_code == 200, put.text
    assert [g["id"] for g in got.get("groups") or []] == ["ops"], f"the viewer is not served groups: {list(got)}"
    assert "areas" not in got, "areas was served one release more, and no longer"
    assert [(n.get("group"), "area" in n) for n in got["nodes"]] == [("ops", False)], f"a part's group: {got['nodes']}"
    assert both.status_code == 422 and "groups and areas are one list" in both.json()["detail"], both.text


@pytest.mark.parametrize("kind", ["deep", "huge"])
async def test_a_map_python_cannot_decode_is_a_400(app: FastAPI, kind: str) -> None:
    """A body nested past the decoder's recursion limit, or holding an integer
    past the digit limit, gets the same 400 as any body that is not JSON."""
    from tests.fixtures.unreadable_json import handled, unreadable_object

    async with await _client(app) as client:
        with handled("PUT /maps/{slug}"):
            put = await client.put("/api/v1/maps/shop", content=unreadable_object(kind, _doc()), headers=HEADERS)
    assert put.status_code == 400 and put.json()["detail"] == "the body is not JSON"


def _nested(levels: int) -> Any:
    value: Any = "leaf"
    for _ in range(levels):
        value = {"a": value}
    return value


async def test_a_map_nested_deeper_than_its_parts_can_be_served_is_refused(app: FastAPI) -> None:
    """A part is read back through a response model, which stops at 255 levels:
    a map whose part details nest 300 levels used to be stored, and every read
    of that part answered 500. It is refused, naming why; 190 levels is kept and read."""
    deep = {**_doc(), "details": {PROBE: _nested(300)}}
    deepest_kept = {**_doc(), "details": {PROBE: _nested(190)}}
    async with await _client(app) as client:
        refused = await client.put("/api/v1/maps/shop", content=json.dumps(deep), headers=HEADERS)
        kept = await client.put("/api/v1/maps/shop", content=json.dumps(deepest_kept), headers=HEADERS)
        part = await client.get(f"/api/v1/maps/shop/parts/{PROBE}")
    assert refused.status_code == 422, refused.text[:300]
    assert "nests deeper than 200 levels" in refused.json()["detail"]
    assert kept.status_code == 200, kept.text[:300]
    assert part.status_code == 200 and part.json()["detail"] == _nested(190)


async def test_a_slug_that_ends_in_a_newline_names_no_map(app: FastAPI) -> None:
    """#232: ``/maps/shop%0A`` passed the slug check, as Python's ``$`` matches before a final newline."""
    doc = {k: v for k, v in _doc().items() if k != "slug"}
    async with await _client(app) as client:
        put = await client.put("/api/v1/maps/shop%0A", content=json.dumps(doc), headers=HEADERS)
        marks = await client.get("/api/v1/maps/shop%0A/marks")
    stored = sorted(slug for _, slug in app.state.knowledge_maps_repo.maps)
    assert put.status_code == 404, f"an upload to a slug ending in a newline must be refused: {put.status_code}"
    assert stored == [], f"no map may be stored under a slug ending in a newline: {stored!r}"
    assert marks.status_code == 404, f"a slug ending in a newline must name no map: {marks.status_code}"


async def test_a_bloat_mark_keeps_a_weed_lead_open_and_taking_it_back_closes_it(app: FastAPI) -> None:
    async with await _client(app) as client:
        await _upload(client)
        marked = (
            await client.post(
                "/api/v1/maps/shop/marks",
                json={"node_id": PROBE, "verdict": "bloat", "note": "dead", "by": "ann"},
                headers=HEADERS,
            )
        ).json()
        lead = dict(app.state.leads_repo.rows[PROBE_LEAD])
        counts = (await client.get("/api/v1/maps/shop/marks", params={"by": "ann"})).json()
        kept = (
            await client.post(
                "/api/v1/maps/shop/marks", json={"node_id": PROBE, "verdict": "keep", "by": "ann"}, headers=HEADERS
            )
        ).json()
        no_repo = (
            await client.post(
                "/api/v1/maps/shop/marks",
                json={"node_id": "table:orders", "verdict": "bloat", "by": "ann"},
                headers=HEADERS,
            )
        ).json()
        unknown = await client.post(
            "/api/v1/maps/shop/marks", json={"node_id": "nope", "verdict": "bloat", "by": "ann"}, headers=HEADERS
        )
    assert marked["lead_id"] == PROBE_LEAD and marked["marks"][0]["verdict"] == "bloat"
    assert (lead["kind"], lead["title"], lead["data"]["source"]) == ("weed", "Remove probe.mjs", "map")
    assert lead["url"] == "https://embry0.example.com/maps/shop?owner=acme&part=script%3Aprobe.mjs"
    assert counts["marks"][PROBE] == {"bloat": 1, "keep": 0, "unsure": 0, "mine": "bloat"}
    assert kept["lead_id"] is None and app.state.leads_repo.rows[PROBE_LEAD]["state"] == "gone"
    assert no_repo["lead_id"] is None, "a part in no repository has no lead"
    assert unknown.status_code == 404


async def test_a_part_that_left_the_map_closes_its_lead_on_the_next_upload(app: FastAPI) -> None:
    async with await _client(app) as client:
        await _upload(client)
        await client.post(
            "/api/v1/maps/shop/marks", json={"node_id": PROBE, "verdict": "bloat", "by": "ann"}, headers=HEADERS
        )
        still = (await _upload(client)).json()
        removed = (
            await _upload(
                client, _doc(nodes=[{"id": "script:util.mjs", "label": "util.mjs", "path": "scripts/util.mjs"}])
            )
        ).json()
    assert still["leads"] == 1 and still["leads_closed"] == 0
    assert removed["leads_closed"] == 1 and app.state.leads_repo.rows[PROBE_LEAD]["state"] == "gone"


async def test_sending_a_removal_records_the_bloat_mark_accepts_the_lead_and_starts_it(app: FastAPI) -> None:
    async with await _client(app) as client:
        await _upload(client)
        response = await client.post(
            "/api/v1/maps/shop/send",
            json={"node_ids": [PROBE], "kind": "remove", "by": "ann", "note": "dead probe"},
            headers=HEADERS,
        )
        work = (await client.get("/api/v1/maps/shop/work")).json()["work"]
        part = (await client.get(f"/api/v1/maps/shop/parts/{PROBE}")).json()
    assert response.status_code == 202, response.text
    assert response.json()["results"] == [
        {"node_id": PROBE, "kind": "remove", "lead_id": PROBE_LEAD, "job_id": "job-issue", "error": None}
    ]
    assert app.state.knowledge_maps_repo.marks_[("acme", "shop", PROBE, "ann")]["verdict"] == "bloat"
    created = app.state.issues_repo.create.await_args.kwargs
    assert created["labels"] == ["embry0-lead", "lead:weed"] and created["repo"] == "acme/shop"
    assert created["body"].startswith("Remove probe.mjs from acme/shop.") and "do not re-assess" in created["body"]
    assert app.state.proposals_repo.recorded[0]["decision"] == "accept"
    assert app.state.proposals_repo.recorded[0]["decided_by"] == "ann"
    assert work[PROBE]["kind"] == "remove" and work[PROBE]["job_url"] == "https://embry0.example.com/jobs/job-issue"
    assert part["lead"] == {"id": PROBE_LEAD, "state": "open"} and part["work"]["job_id"] == "job-issue"
    assert part["detail"] == {"narrative": {"does": "Prints one row."}} and part["repo"] == "acme/shop"


async def test_a_removal_sent_again_after_its_proposal_was_answered_still_starts(app: FastAPI) -> None:
    async with await _client(app) as client:
        await _upload(client)
        body = {"node_ids": [PROBE], "kind": "remove", "by": "ann"}
        await client.post("/api/v1/maps/shop/send", json=body, headers=HEADERS)
        second = (await client.post("/api/v1/maps/shop/send", json=body, headers=HEADERS)).json()
    assert second["sent"] == 1 and len(app.state.proposals_repo.recorded) == 1, "the yes is recorded once"


async def test_without_a_kind_each_part_goes_for_what_its_senders_mark_says(app: FastAPI) -> None:
    async with await _client(app) as client:
        await _upload(client)
        await client.post(
            "/api/v1/maps/shop/marks", json={"node_id": PROBE, "verdict": "bloat", "by": "ann"}, headers=HEADERS
        )
        result = (
            await client.post(
                "/api/v1/maps/shop/send",
                json={"node_ids": [PROBE, "script:util.mjs", "table:orders", "nope"], "by": "ann"},
                headers=HEADERS,
            )
        ).json()
    by_part = {r["node_id"]: r for r in result["results"]}
    assert by_part[PROBE]["kind"] == "remove" and by_part[PROBE]["job_id"] == "job-issue"
    assert by_part["script:util.mjs"]["kind"] == "analysis" and by_part["script:util.mjs"]["job_id"] == "job-analysis"
    job = app.state.jobs_repo.create.await_args.kwargs
    assert (
        job["pipeline_template"] == "analysis-default" and job["dispatched_by"] == "ann" and job["repo"] == "acme/shop"
    )
    assert "read-only" in job["task"] and "ann sent it from a knowledge map." in job["task"]
    assert app.state.issue_executor.submit_job.call_args.kwargs["kind"] == "map"
    assert (
        "no repository" in by_part["table:orders"]["error"] and by_part["nope"]["error"] == "no such part on this map"
    )
    assert (result["sent"], result["failed"]) == (2, 2)
    sends = app.state.knowledge_maps_repo.sends
    assert {s["node_id"] for s in sends} == {PROBE, "script:util.mjs"}, (
        "a part with no repository or no such part is not recorded"
    )


async def test_a_mark_or_a_send_may_not_name_an_embry0_actor(app: FastAPI) -> None:
    async with await _client(app) as client:
        await _upload(client)
        mark = await client.post(
            "/api/v1/maps/shop/marks",
            json={"node_id": PROBE, "verdict": "bloat", "by": "embry0:scout"},
            headers=HEADERS,
        )
        send = await client.post(
            "/api/v1/maps/shop/send",
            json={"node_ids": ["script:util.mjs"], "kind": "analysis", "by": "embry0:scout"},
            headers=HEADERS,
        )
    assert (mark.status_code, send.status_code) == (422, 422), (
        f"a mark or a send naming an embry0 actor is refused: {mark.status_code} {send.status_code}"
    )
    assert app.state.knowledge_maps_repo.marks_ == {}, "no mark is stored under an embry0 actor's name"
    app.state.jobs_repo.create.assert_not_awaited()


#: Who calls, as the auth gate leaves them on the request, and whom the mark and the job are recorded as.
CALLERS = {
    "unverified-session": (
        SessionData(sub="sub|una", email="", name="Una", roles=[], tier="admin", user_id="usr-una"),
        None,
        "user:usr-una",
    ),
    "key-bound-to-a-user": (
        None,
        Principal(kind="key", tier="admin", key_name="bo-admin", email="bo@example.com", user_id="usr-bo"),
        "bo@example.com",
    ),
    "a-key-with-no-user": (None, Principal(kind="key", tier="admin", key_name="scanner"), "ann"),
    "an-operate-key-with-no-user": (None, Principal(kind="key", tier="operator", key_name="cron"), "key:cron"),
    "the-master-key": (None, Principal(kind="master", tier="admin"), "ann"),
}


@pytest.mark.parametrize("caller", list(CALLERS))
async def test_a_mark_and_a_send_name_someone_else_only_from_the_relay_s_credential(app: FastAPI, caller: str) -> None:
    """Every caller names ann: the mark's author, the analysis job's dispatcher and the dispatch limit's actor are
    ann only for the relay's own credential (the master key, or an admin-scope key with no user); a session, an
    admin's whose address is not verified included, and a key bound to a user act as themselves, and another key with
    no user as itself. 'Mine' is the caller's own mark."""
    session, principal, expected = CALLERS[caller]
    acting = {"now": False}

    @app.middleware("http")
    async def authenticated(request: Any, call_next: Any) -> Any:
        if acting["now"]:
            request.state.session = session
            request.state.principal = principal
        return await call_next(request)

    async with await _client(app) as client:
        await _upload(client)
        acting["now"] = True
        marked = await client.post(
            "/api/v1/maps/shop/marks", json={"node_id": PROBE, "verdict": "keep", "by": "ann"}, headers=HEADERS
        )
        mine = (await client.get("/api/v1/maps/shop/marks", params={"by": "ann"})).json()["marks"][PROBE]["mine"]
        sent = await client.post(
            "/api/v1/maps/shop/send",
            json={"node_ids": ["script:util.mjs"], "kind": "analysis", "by": "ann"},
            headers=HEADERS,
        )
    assert marked.status_code == 200 and sent.status_code == 202, f"{marked.text} {sent.text}"
    authors = [key[3] for key in app.state.knowledge_maps_repo.marks_]
    dispatched = app.state.jobs_repo.create.await_args.kwargs["dispatched_by"]
    limited = app.state.issue_executor.dispatch_refusal.await_args.kwargs["actor"]
    assert (authors, dispatched, limited, mine) == ([expected], expected, expected, "keep"), (
        f"{caller} naming ann: marked by {authors}, analysis dispatched by {dispatched!r}, limited as {limited!r}, "
        f"mine {mine!r}"
    )


def _acting(app: FastAPI, caller: str) -> dict[str, bool]:
    """``caller`` on every request once the returned switch is on (the map is uploaded before it)."""
    session, principal, _expected = CALLERS[caller]
    acting = {"now": False}

    @app.middleware("http")
    async def authenticated(request: Any, call_next: Any) -> Any:
        if acting["now"]:
            request.state.session = session
            request.state.principal = principal
        return await call_next(request)

    return acting


@pytest.mark.parametrize("together", [False, True])
@pytest.mark.parametrize("caller", ["unverified-session", "an-operate-key-with-no-user", "the-master-key"])
async def test_a_removal_records_the_lead_s_yes_as_whoever_sent_it(app: FastAPI, caller: str, together: bool) -> None:
    """Removing a part whose lead is on offer records the lead's yes as who sent it, a user without a verified address
    included (``user:<id>``, a form no request may give, is passed as who acted, not as a name), naming its job."""
    acting = _acting(app, caller)
    async with await _client(app) as client:
        await _upload(client)
        acting["now"] = True
        sent = await client.post(
            "/api/v1/maps/shop/send",
            json={"node_ids": [PROBE], "kind": "remove", "by": "ann", "together": together},
            headers=HEADERS,
        )
    recorded = [(r["decided_by"], r.get("job_id")) for r in app.state.proposals_repo.recorded]
    assert sent.status_code == 202 and sent.json()["results"][0]["error"] is None, f"{caller}: {sent.text[:240]}"
    assert recorded == [(CALLERS[caller][2], "job-issue")], f"{caller}: the lead's yes recorded as {recorded}"


@pytest.mark.parametrize("together", [False, True])
async def test_a_removal_whose_start_fails_leaves_its_lead_on_offer(app: FastAPI, together: bool) -> None:
    """The lead's yes is recorded before its job starts and taken back when the start fails: the part answers with
    why, and the lead is still on offer. Alone, the budget gate refuses the lead's start; together, the one job's
    dispatch fails (``dispatch_open_issue`` answers its error, and the issue stays open)."""
    from embry0.services.proposals import still_open

    if together:
        app.state.issue_executor.execute = AsyncMock(side_effect=RuntimeError("the executor refused"))
    else:
        app.state.issue_executor.dispatch_refusal = AsyncMock(
            return_value=SimpleNamespace(public_message="the daily budget is spent")
        )
    async with await _client(app) as client:
        await _upload(client)
        sent = await client.post(
            "/api/v1/maps/shop/send",
            json={"node_ids": [PROBE], "kind": "remove", "by": "ann", "together": together},
            headers=HEADERS,
        )
    result = sent.json()["results"][0] if sent.status_code == 202 else {}
    assert sent.status_code == 202 and result.get("error") and result.get("job_id") is None, sent.text[:300]
    assert still_open(PROBE_LEAD, app.state.proposals_repo.answers, datetime.now(UTC)), (
        f"a removal whose start failed left the lead answered: {app.state.proposals_repo.recorded}"
    )


async def test_a_removal_whose_yes_cannot_be_recorded_starts_nothing(app: FastAPI) -> None:
    """The yes goes first: when it cannot be recorded, the lead's job is not started, so no lead runs while still on
    offer."""

    async def unrecorded(**row: Any) -> int:
        raise RuntimeError("the database went away")

    app.state.proposals_repo.record = unrecorded
    async with await _client(app) as client:
        await _upload(client)
        try:
            await client.post(
                "/api/v1/maps/shop/send", json={"node_ids": [PROBE], "kind": "remove", "by": "ann"}, headers=HEADERS
            )
        except RuntimeError:
            pass
    assert app.state.issues_repo.create.await_count == 0, "a lead's job started though its yes was not recorded"


async def test_a_session_sends_no_by_and_the_relay_must_say_who(app: FastAPI) -> None:
    session, principal = CALLERS["unverified-session"][0], CALLERS["a-key-with-no-user"][1]
    who = {"caller": session}

    @app.middleware("http")
    async def authenticated(request: Any, call_next: Any) -> Any:
        request.state.session = who["caller"] if who["caller"] is session else None
        request.state.principal = who["caller"] if who["caller"] is principal else None
        return await call_next(request)

    async with await _client(app) as client:
        who["caller"] = None
        await _upload(client)
        who["caller"] = session
        by_session = await client.post(
            "/api/v1/maps/shop/marks", json={"node_id": PROBE, "verdict": "keep"}, headers=HEADERS
        )
        who["caller"] = principal
        by_relay = await client.post(
            "/api/v1/maps/shop/marks", json={"node_id": PROBE, "verdict": "bloat"}, headers=HEADERS
        )
    assert by_session.status_code == 200, f"the dashboard need not say who marks: {by_session.text}"
    assert by_relay.status_code == 422 and "names the person" in by_relay.text, by_relay.text


async def test_a_fix_opens_an_issue_labelled_for_the_map_and_runs_it(app: FastAPI) -> None:
    async with await _client(app) as client:
        await _upload(client)
        result = (
            await client.post(
                "/api/v1/maps/shop/send",
                json={"node_ids": ["script:util.mjs"], "kind": "fix", "by": "ann"},
                headers=HEADERS,
            )
        ).json()
    assert result["results"][0]["job_id"] == "job-issue"
    created = app.state.issues_repo.create.await_args.kwargs
    assert created["title"] == "Fix util.mjs" and created["labels"] == ["embry0-map", "map:shop"]
    assert created["created_by"] == "map-send" and created["body"].startswith(
        "Fix what the evidence below shows about util.mjs"
    )


async def test_a_refused_dispatch_is_recorded_with_its_reason(app: FastAPI) -> None:
    app.state.issue_executor.dispatch_refusal = AsyncMock(
        return_value=SimpleNamespace(public_message="the daily budget is spent")
    )
    async with await _client(app) as client:
        await _upload(client)
        result = (
            await client.post(
                "/api/v1/maps/shop/send",
                json={"node_ids": ["script:util.mjs"], "kind": "analysis", "by": "ann"},
                headers=HEADERS,
            )
        ).json()
    assert result["results"][0]["error"] == "the daily budget is spent"
    assert app.state.knowledge_maps_repo.sends[0]["error"] == "the daily budget is spent"


async def test_a_whole_system_keeps_its_mark_on_the_map_and_is_never_sent_for_removal(app: FastAPI) -> None:
    system = {"id": "sys:billing", "kind": "system", "label": "billing", "repo": "acme/billing"}
    system_lead = lead_id("weed", "acme/billing", source_key("shop", "sys:billing"))
    async with await _client(app) as client:
        await _upload(client, _doc(nodes=[*_doc()["nodes"], system]))
        # a lead opened for it before the rule closes at the next mark
        app.state.leads_repo.rows[system_lead] = {
            "id": system_lead,
            "kind": "weed",
            "state": "open",
            "source_key": source_key("shop", "sys:billing"),
        }
        marked = (
            await client.post(
                "/api/v1/maps/shop/marks",
                json={"node_id": "sys:billing", "verdict": "bloat", "by": "ann"},
                headers=HEADERS,
            )
        ).json()
        removal = (
            await client.post(
                "/api/v1/maps/shop/send",
                json={"node_ids": ["sys:billing"], "kind": "remove", "by": "ann"},
                headers=HEADERS,
            )
        ).json()
        default = (
            await client.post(
                "/api/v1/maps/shop/send", json={"node_ids": ["sys:billing"], "by": "ann"}, headers=HEADERS
            )
        ).json()
        part = (await client.get("/api/v1/maps/shop/parts/sys:billing")).json()
    assert marked["lead_id"] is None and app.state.leads_repo.rows[system_lead]["state"] == "gone"
    assert "not a file in one" in removal["results"][0]["error"] and removal["results"][0]["job_id"] is None
    assert default["results"][0]["kind"] == "analysis" and default["results"][0]["job_id"] == "job-analysis"
    assert part["removable"] is False and part["repo"] == "acme/billing"


TABLE = {"id": "table:old_backup", "kind": "table", "label": "old_backup", "removal": "Drop it in a new migration."}


async def test_together_sends_one_job_per_repository_and_kind_and_accepts_every_lead(app: FastAPI) -> None:
    system = {"id": "sys:billing", "kind": "system", "label": "billing", "repo": "acme/billing"}
    async with await _client(app) as client:
        await _upload(client, _doc(nodes=[*_doc()["nodes"], TABLE, system]))
        await client.post(
            "/api/v1/maps/shop/marks",
            json={"node_id": "script:util.mjs", "verdict": "keep", "by": "ann"},
            headers=HEADERS,
        )
        removal = (
            await client.post(
                "/api/v1/maps/shop/send",
                json={
                    "node_ids": [PROBE, "table:old_backup", "sys:billing"],
                    "kind": "remove",
                    "together": True,
                    "by": "ann",
                    "note": "old",
                },
                headers=HEADERS,
            )
        ).json()
    assert removal["jobs"] == [
        {"repo": "acme/shop", "kind": "remove", "parts": 2, "job_id": "job-issue", "error": None}
    ]
    by_part = {r["node_id"]: r for r in removal["results"]}
    assert by_part[PROBE]["job_id"] == by_part["table:old_backup"]["job_id"] == "job-issue"
    assert by_part[PROBE]["lead_id"] and by_part["table:old_backup"]["lead_id"]
    assert "not a code change" in by_part["sys:billing"]["error"]
    app.state.issues_repo.create.assert_awaited_once()
    created = app.state.issues_repo.create.await_args.kwargs
    assert created["title"] == "Remove 2 parts of the Shop map"
    assert created["labels"] == ["embry0-map", "map:shop", "embry0-lead", "lead:weed"]
    assert created["body"].startswith("Remove these 2 parts from acme/shop, in one pull request.")
    assert "removed by: Drop it in a new migration." in created["body"]
    accepted = [r for r in app.state.proposals_repo.recorded if r["decision"] == "accept"]
    assert {r["job_id"] for r in accepted} == {"job-issue"} and len(accepted) == 2
    marks = app.state.knowledge_maps_repo.marks_
    assert marks[("acme", "shop", "table:old_backup", "ann")]["verdict"] == "bloat", (
        "the sender's bloat mark is recorded"
    )
    sends = app.state.knowledge_maps_repo.sends
    assert sorted(s["node_id"] for s in sends) == sorted([PROBE, "table:old_backup", "sys:billing"])
    assert {s["job_id"] for s in sends if s["node_id"] != "sys:billing"} == {"job-issue"}


async def test_together_without_a_kind_groups_each_part_by_what_its_mark_says(app: FastAPI) -> None:
    async with await _client(app) as client:
        await _upload(client, _doc(nodes=[*_doc()["nodes"], TABLE]))
        for node_id in (PROBE, "table:old_backup"):
            await client.post(
                "/api/v1/maps/shop/marks", json={"node_id": node_id, "verdict": "bloat", "by": "ann"}, headers=HEADERS
            )
        result = (
            await client.post(
                "/api/v1/maps/shop/send",
                json={"node_ids": [PROBE, "table:old_backup", "script:util.mjs"], "together": True, "by": "ann"},
                headers=HEADERS,
            )
        ).json()
    assert sorted((j["kind"], j["parts"]) for j in result["jobs"]) == [("analysis", 1), ("remove", 2)]
    assert result["sent"] == 3 and result["failed"] == 0
    analysis = app.state.jobs_repo.create.await_args.kwargs
    assert analysis["pipeline_template"] == "analysis-default" and analysis["task"].startswith(
        "Investigate these 1 parts"
    )


async def test_a_refused_batch_marks_every_part_of_it_with_the_reason(app: FastAPI) -> None:
    app.state.issue_executor.dispatch_refusal = AsyncMock(
        return_value=SimpleNamespace(public_message="the daily budget is spent")
    )
    async with await _client(app) as client:
        await _upload(client)
        result = (
            await client.post(
                "/api/v1/maps/shop/send",
                json={"node_ids": [PROBE, "script:util.mjs"], "kind": "analysis", "together": True, "by": "ann"},
                headers=HEADERS,
            )
        ).json()
    assert result["jobs"][0]["error"] == "the daily budget is spent"
    assert [r["error"] for r in result["results"]] == ["the daily budget is spent"] * 2


class _Settings:
    """The settings store as its readers use it: ``snapshot()`` of the documents of each scope given."""

    def __init__(self, **documents: dict[str, Any]) -> None:
        self.documents = documents

    async def snapshot(self) -> Any:
        from embry0.settings.sections import CATALOG
        from embry0.settings.store import build_snapshot

        rows = [
            {"scope": scope, "data": data, "generation": 1, "updated_at": None}
            for scope, data in {"deployment": {}, **self.documents}.items()
        ]
        return build_snapshot(CATALOG, rows, log=False)


async def test_a_maps_issues_and_analyses_follow_its_repositorys_settings_and_carry_no_trigger_label(
    app: FastAPI,
) -> None:
    """#180: maps.labels and maps.analysis_template as the map's repository reads them, leads.labels on a removal,
    and a label that is a trigger label now (it became one after it was written) left off."""
    app.state.settings = _Settings(
        **{
            "deployment": {"maps": {"enabled": True}},
            "organization:acme": {"leads": {"labels": ["team-lead", "later"]}},
            "repository:acme/shop": {"maps": {"labels": ["team-map"], "analysis_template": "deep-look"}},
        }
    )
    app.state.integration_repo = SimpleNamespace(get_trigger_labels=AsyncMock(return_value=["embry0", "Later"]))
    created: dict[str, list[str]] = {}
    async with await _client(app) as client:
        await _upload(client, _doc(nodes=[*_doc()["nodes"], TABLE]))
        for kind, body in (
            ("fix", {"node_ids": ["script:util.mjs"], "kind": "fix"}),
            ("remove", {"node_ids": [PROBE], "kind": "remove"}),
            ("together", {"node_ids": [PROBE, "table:old_backup"], "kind": "remove", "together": True}),
            ("analysis", {"node_ids": ["script:util.mjs"], "kind": "analysis"}),
        ):
            sent = await client.post("/api/v1/maps/shop/send", json={**body, "by": "ann"}, headers=HEADERS)
            assert sent.status_code == 202, sent.text
            created[kind] = app.state.issues_repo.create.await_args.kwargs["labels"]
    assert created["fix"] == ["team-map", "map:shop"], f"a fix's issue: {created['fix']}"
    assert created["remove"] == ["team-lead", "lead:weed"], f"a removal accepts the part's lead: {created['remove']}"
    assert created["together"] == ["team-map", "map:shop", "team-lead", "lead:weed"], created["together"]
    assert app.state.jobs_repo.create.await_args.kwargs["pipeline_template"] == "deep-look", (
        "a part sent for analysis runs the template its repository's settings name"
    )


class _Orgs:
    """The organizations, ``acme`` in the status given (#721)."""

    def __init__(self, status: str) -> None:
        self.status = status

    async def get(self, owner: str) -> Any:
        return SimpleNamespace(owner=owner, status=self.status)


REFUSED = "the organization acme was removed: no job starts on its repositories until it is made active again"


async def _send(app: FastAPI, kind: str, together: bool) -> Any:
    async with await _client(app) as client:
        await _upload(client, _doc(nodes=[*_doc()["nodes"], TABLE]))
        return await client.post(
            "/api/v1/maps/shop/send",
            json={"node_ids": [PROBE, "table:old_backup"], "kind": kind, "together": together, "by": "ann"},
            headers=HEADERS,
        )


@pytest.mark.parametrize("together", [False, True])
@pytest.mark.parametrize("kind", ["fix", "analysis", "remove"])
async def test_a_removed_organization_s_parts_say_why_and_write_nothing(
    app: FastAPI, kind: str, together: bool
) -> None:
    """A part of a removed organization's repository starts nothing and writes nothing of its own (no mark, no lead,
    no issue); each says why, as a part that cannot go does, and its send is recorded with the reason (#721)."""
    app.state.organizations_repo = _Orgs("removed")
    sent = await _send(app, kind, together)
    assert sent.status_code == 202, sent.text
    by_part = {r["node_id"]: r for r in sent.json()["results"]}
    assert [(r["error"], r["job_id"]) for r in by_part.values()] == [(REFUSED, None)] * 2, sent.text
    app.state.issues_repo.create.assert_not_awaited()
    app.state.jobs_repo.create.assert_not_awaited()
    app.state.issue_executor.execute.assert_not_awaited()
    assert app.state.knowledge_maps_repo.marks_ == {}, "no bloat mark was written"
    assert app.state.leads_repo.rows == {}, "no lead was written"
    assert [s["error"] for s in app.state.knowledge_maps_repo.sends] == [REFUSED] * 2


@pytest.mark.parametrize("together", [False, True])
async def test_a_paused_organization_s_parts_still_go(app: FastAPI, together: bool) -> None:
    app.state.organizations_repo = _Orgs("paused")
    sent = await _send(app, "fix", together)
    assert [r["error"] for r in sent.json()["results"]] == [None, None], sent.text
    app.state.issues_repo.create.assert_awaited()


@pytest.mark.parametrize("together", [False, True])
async def test_a_part_the_job_store_refuses_says_why_and_the_send_goes_on(app: FastAPI, together: bool) -> None:
    """Removed after the send looked: the job store refuses the job, and the parts, not the whole send, say why."""
    from embry0.storage.repositories.jobs import OrganizationRemoved

    app.state.jobs_repo.create = AsyncMock(side_effect=OrganizationRemoved("acme"))
    sent = await _send(app, "analysis", together)
    assert sent.status_code == 202, sent.text
    assert [(r["error"], r["job_id"]) for r in sent.json()["results"]] == [(REFUSED, None)] * 2, sent.text
    assert [s["error"] for s in app.state.knowledge_maps_repo.sends] == [REFUSED] * 2


# -- a removal's lead yes on the real proposals table -----------------------------------------------------------------


def _removal(together: bool, by: str = "ann") -> dict[str, Any]:
    return {"node_ids": [PROBE], "kind": "remove", "by": by, "together": together}


def _record_answers(monkeypatch: pytest.MonkeyPatch) -> tuple[list[Any], list[Any]]:
    """The ``proposal.answered`` audit rows and the hand-off settles a lead's yes writes."""
    from embry0.services import handoffs

    audits: list[Any] = []
    settled: list[Any] = []

    async def audit(db: Any, action: str, **kw: Any) -> None:
        audits.append((action, kw.get("details", {}).get("by"), kw.get("details", {}).get("job_id")))

    async def settle(state: Any, decision_id: str, outcome: str, actor: str) -> None:
        settled.append((decision_id, outcome, actor))

    monkeypatch.setattr(proposals_api, "emit_audit", audit)
    monkeypatch.setattr(handoffs, "settle", settle)
    return audits, settled


async def _answers(db: Any, proposal_id: str) -> list[tuple[str, str, str | None]]:
    rows = await db.fetch(
        "SELECT decision, decided_by, job_id FROM proposal_decisions WHERE proposal_id = $1 ORDER BY id", proposal_id
    )
    return [(r["decision"], r["decided_by"], r["job_id"]) for r in rows]


@pytest.mark.requires_postgres
@pytest.mark.parametrize("together", [False, True])
async def test_a_removal_records_one_yes_naming_its_job_with_its_audit_and_hand_off_on_the_real_table(
    app: FastAPI, db_with_migrations: Any, monkeypatch: pytest.MonkeyPatch, together: bool
) -> None:
    """The yes held before the start is the one row, and names the job once it starts; then, and only then, its
    ``proposal.answered`` audit row is written and its hand-off settled."""
    from embry0.storage.repositories.proposals import ProposalsRepository

    audits, settled = _record_answers(monkeypatch)
    app.state.proposals_repo = ProposalsRepository(db_with_migrations)
    async with await _client(app) as client:
        await _upload(client)
        sent = await client.post("/api/v1/maps/shop/send", json=_removal(together), headers=HEADERS)
    rows = await _answers(db_with_migrations, PROBE_LEAD)
    assert sent.status_code == 202 and sent.json()["results"][0]["job_id"] == "job-issue", sent.text[:300]
    assert rows == [("accept", "ann", "job-issue")], f"(together={together}) the lead's answers: {rows}"
    assert audits == [("proposal.answered", "ann", "job-issue")] and len(settled) == 1, (
        f"(together={together}) audit {audits}; hand-off settles {settled}"
    )


@pytest.mark.requires_postgres
@pytest.mark.parametrize("together", [False, True])
async def test_a_removal_whose_start_fails_leaves_no_yes_audit_or_hand_off_on_the_real_table(
    app: FastAPI, db_with_migrations: Any, monkeypatch: pytest.MonkeyPatch, together: bool
) -> None:
    from embry0.storage.repositories.proposals import ProposalsRepository

    audits, settled = _record_answers(monkeypatch)
    app.state.proposals_repo = ProposalsRepository(db_with_migrations)
    # Alone: the budget gate refuses the lead's start (429). Together: the one job's dispatch fails.
    app.state.issue_executor.dispatch_refusal = AsyncMock(return_value=SimpleNamespace(public_message="spent"))
    app.state.issue_executor.execute = AsyncMock(side_effect=RuntimeError("the executor refused"))
    async with await _client(app) as client:
        await _upload(client)
        sent = await client.post("/api/v1/maps/shop/send", json=_removal(together), headers=HEADERS)
    rows = await _answers(db_with_migrations, PROBE_LEAD)
    result = sent.json()["results"][0] if sent.status_code == 202 else {}
    assert sent.status_code == 202 and result.get("error") and result.get("job_id") is None, sent.text[:300]
    assert (rows, audits, settled) == ([], [], []), (
        f"(together={together}) after a failed start: answers {rows}, audit {audits}, settles {settled}"
    )


@pytest.mark.requires_postgres
@pytest.mark.parametrize("together", [False, True])
async def test_a_failed_removal_racing_one_that_starts_leaves_the_lead_answered(
    app: FastAPI, db_with_migrations: Any, monkeypatch: pytest.MonkeyPatch, together: bool
) -> None:
    """Ann removes a part; while her start runs, Bob removes the same part. Bob's removal finds Ann's yes still held
    (it names no job yet), so it holds its own too; Ann's start then fails and takes back only hers: the lead stays
    answered, by Bob's yes naming Bob's job, and is never on offer while his job runs."""
    import asyncio

    from embry0.services.proposals import still_open
    from embry0.storage.repositories.proposals import ProposalsRepository

    _record_answers(monkeypatch)
    app.state.proposals_repo = ProposalsRepository(db_with_migrations)
    ann_in, bob_done = asyncio.Event(), asyncio.Event()

    async def execute(issue_id: str, dispatched_by: str | None = None, **kw: Any) -> str:
        if dispatched_by == "ann":
            ann_in.set()
            await asyncio.wait_for(bob_done.wait(), timeout=5.0)
            raise RuntimeError("ann's start fails")
        return "job-bob"

    app.state.issue_executor.execute = AsyncMock(side_effect=execute)
    async with await _client(app) as client:
        await _upload(client)
        ann = asyncio.create_task(
            client.post("/api/v1/maps/shop/send", json=_removal(together, "ann"), headers=HEADERS)
        )
        await asyncio.wait_for(ann_in.wait(), timeout=5.0)
        bob = await client.post("/api/v1/maps/shop/send", json=_removal(together, "bob"), headers=HEADERS)
        bob_done.set()
        ann_sent = await ann
    decisions = await app.state.proposals_repo.decisions()
    newest = decisions.get(PROBE_LEAD)
    rows = await _answers(db_with_migrations, PROBE_LEAD)
    assert bob.json()["results"][0]["job_id"] == "job-bob" and ann_sent.json()["results"][0]["error"], (
        f"set-up: bob {bob.text[:200]}; ann {ann_sent.text[:200]}"
    )
    assert not still_open(PROBE_LEAD, decisions, datetime.now(UTC)) and newest.decision == "accept", (
        f"(together={together}) Bob's job-bob runs while the lead is on offer again: newest answer {newest}; "
        f"its answers {rows}"
    )
    assert rows == [("accept", "bob", "job-bob")], f"(together={together}) the lead's answers: {rows}"


@pytest.mark.requires_postgres
async def test_a_batch_whose_second_yes_cannot_be_held_starts_nothing_and_keeps_no_yes(
    app: FastAPI, db_with_migrations: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from embry0.storage.repositories.proposals import ProposalsRepository

    audits, settled = _record_answers(monkeypatch)
    repo = ProposalsRepository(db_with_migrations)
    calls: list[int] = []
    real_record = repo.record

    async def record(**kw: Any) -> int:
        calls.append(1)
        if len(calls) == 2:
            raise RuntimeError("the database went away")
        return await real_record(**kw)

    repo.record = record  # type: ignore[method-assign]
    app.state.proposals_repo = repo
    util = "script:util.mjs"
    util_lead = lead_id("weed", "acme/shop", source_key("shop", util))
    async with await _client(app) as client:
        await _upload(client)
        try:
            await client.post(
                "/api/v1/maps/shop/send",
                json={"node_ids": [PROBE, util], "kind": "remove", "by": "ann", "together": True},
                headers=HEADERS,
            )
        except RuntimeError:  # the ASGI transport raises what the app did not answer
            pass
    rows = await _answers(db_with_migrations, PROBE_LEAD) + await _answers(db_with_migrations, util_lead)
    created = app.state.issues_repo.create.await_count
    assert (len(calls), rows, created, audits, settled) == (2, [], 0, [], []), (
        f"holds tried {len(calls)}; answers left {rows}; issues created {created}; audit {audits}; settles {settled}"
    )


@pytest.mark.requires_postgres
async def test_a_removal_cancelled_mid_start_takes_its_yes_back(
    app: FastAPI, db_with_migrations: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The request's task is cancelled while the lead's start waits (a server stopping, a task group torn down): the
    yes is still taken back, its withdraw shielded from the cancel that stops every other await of the request."""
    import asyncio

    import anyio

    from embry0.storage.repositories.proposals import ProposalsRepository

    _record_answers(monkeypatch)
    app.state.proposals_repo = ProposalsRepository(db_with_migrations)
    entered = asyncio.Event()

    async def slow_create(**kw: Any) -> str:
        entered.set()
        await asyncio.sleep(30)
        return "iss-new"

    app.state.issues_repo.create = AsyncMock(side_effect=slow_create)
    async with await _client(app) as client:
        await _upload(client)

        async def send() -> None:
            await client.post("/api/v1/maps/shop/send", json=_removal(False), headers=HEADERS)

        async with anyio.create_task_group() as tg:
            tg.start_soon(send)
            await entered.wait()
            tg.cancel_scope.cancel()
    rows = await _answers(db_with_migrations, PROBE_LEAD)
    assert rows == [], f"a removal cancelled mid-start left the lead's answers {rows} (no job started)"


@pytest.mark.parametrize("together", [False, True])
async def test_a_removal_the_job_store_refuses_leaves_its_lead_on_offer(app: FastAPI, together: bool) -> None:
    """The start fails with what is not an HTTP refusal (the job store's ``OrganizationRemoved``, re-raised by the
    dispatch): the part says why and its yes is taken back."""
    from embry0.services.proposals import still_open
    from embry0.storage.repositories.jobs import OrganizationRemoved

    app.state.issue_executor.execute = AsyncMock(side_effect=OrganizationRemoved("acme"))
    async with await _client(app) as client:
        await _upload(client)
        sent = await client.post("/api/v1/maps/shop/send", json=_removal(together), headers=HEADERS)
    result = sent.json()["results"][0] if sent.status_code == 202 else {}
    assert sent.status_code == 202 and result.get("error") and result.get("job_id") is None, sent.text[:300]
    assert still_open(PROBE_LEAD, app.state.proposals_repo.answers, datetime.now(UTC)), (
        f"(together={together}) a start the job store refused left the lead answered: "
        f"{app.state.proposals_repo.recorded}"
    )


async def test_a_batch_removal_of_a_declined_lead_records_no_yes(app: FastAPI) -> None:
    """A lead no longer on offer (declined) is started by a batch removal, as by a single one, but no yes is recorded
    for it."""
    app.state.proposals_repo.answers[PROBE_LEAD] = Decision(PROBE_LEAD, "decline", "bob", datetime.now(UTC))
    async with await _client(app) as client:
        await _upload(client)
        sent = await client.post("/api/v1/maps/shop/send", json=_removal(True), headers=HEADERS)
    assert sent.status_code == 202 and sent.json()["results"][0]["job_id"] == "job-issue", sent.text[:300]
    assert app.state.proposals_repo.recorded == [], (
        f"a batch recorded a yes for a declined lead: {app.state.proposals_repo.recorded}"
    )


async def test_a_yes_that_cannot_be_taken_back_leaves_the_start_s_own_refusal(app: FastAPI) -> None:
    """The withdraw itself failing is logged; the part still answers with its start's own refusal."""
    app.state.issue_executor.dispatch_refusal = AsyncMock(
        return_value=SimpleNamespace(public_message="the daily budget is spent")
    )

    async def broken(decision_id: int) -> None:
        raise RuntimeError("the database went away")

    app.state.proposals_repo.withdraw = broken
    async with await _client(app) as client:
        await _upload(client)
        try:
            sent = await client.post("/api/v1/maps/shop/send", json=_removal(False), headers=HEADERS)
            outcome: Any = (sent.status_code, sent.json()["results"][0]["error"])
        except RuntimeError as exc:  # the ASGI transport raises what the app did not answer
            outcome = (500, str(exc))
    assert outcome == (202, "the daily budget is spent"), f"a failed withdraw answered {outcome}"


async def test_maps_routes_answer_404_when_maps_enabled_is_false(app: FastAPI) -> None:
    """Knowledge maps are opt-in: default / maps.enabled=false returns 404 with MAPS_OFF (#900)."""
    from embry0.api.v1.ui import MAPS_OFF

    app.state.settings = _Settings()
    async with await _client(app) as client:
        listed = await client.get("/api/v1/maps")
        uploaded = await _upload(client)
    assert listed.status_code == 404 and listed.json()["detail"] == MAPS_OFF
    assert uploaded.status_code == 404 and uploaded.json()["detail"] == MAPS_OFF
