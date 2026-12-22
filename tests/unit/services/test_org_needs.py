"""Needs are derived from facts, and only a person's answer survives a rerun (ADR 0011)."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from typing import Any

import pytest

from embry0.services.org_needs import (
    ACTIONS,
    KINDS,
    Need,
    OrgNeedsService,
    derive_needs,
    narrow_need,
    repos_signature,
)


def _row(repo: str, archived: bool = False, **facts: Any) -> dict[str, Any]:
    return {"owner": "acme", "repo": repo, "run_id": "odr-1", "archived": archived, "facts": facts}


SEEN = {"root_visible": True, "hooks_visible": True}

ROWS = [
    # Fully maintained: nothing needed.
    _row(
        "acme/web",
        **SEEN,
        registered=True,
        active=True,
        qa_config=True,
        watcher_stack=True,
        deploy_marker=True,
        hook_present=True,
        boot_hint="npm run dev",
        env_keys=[],
    ),
    # Unknown to embry0, runnable, hook points elsewhere.
    _row("acme/api", **SEEN, registered=False, hook_present=False, hook_count=1, boot_hint="docker compose up"),
    # Registered, nothing to run, unwatched, env example present, no QA config.
    _row("acme/lib", **SEEN, registered=True, active=True, hook_present=True, boot_hint=None, env_keys=["TOKEN"]),
    # Watched without a deploy marker, hooks not visible to the credential.
    _row(
        "acme/worker",
        root_visible=True,
        hooks_visible=False,
        hook_present=None,
        registered=True,
        qa_config=True,
        watcher_stack=True,
        deploy_marker=False,
        boot_hint="npm run start",
    ),
    _row("acme/old", archived=True, skipped="archived"),
]


def _by_kind(needs: list[Need]) -> dict[str, Need]:
    out = {n.kind: n for n in needs}
    assert len(out) == len(needs), "one need per kind"
    return out


def test_every_need_uses_the_closed_vocabularies() -> None:
    needs = derive_needs("acme", ROWS, summary={"count_gap": {"gap": 2, "explained_by": None, "owner_says": 7}})
    for need in needs:
        assert need.kind in KINDS
        assert need.action["type"] in ACTIONS
        assert isinstance(need.action["params"], dict)
        assert need.title and need.detail
        assert list(need.repos) == sorted(need.repos)


def test_needs_group_repositories_per_kind_with_the_answering_action() -> None:
    needs = _by_kind(derive_needs("acme", ROWS))
    assert needs["not_registered"].repos == ("acme/api",)
    assert needs["not_registered"].action == {"type": "register", "params": {}}
    assert needs["no_webhook"].repos == ("acme/api",) and needs["no_webhook"].action["type"] == "hook"
    assert (
        needs["onboarding_candidate"].repos == ("acme/api",)
        and needs["onboarding_candidate"].action["type"] == "onboard"
    )
    assert needs["no_qa_config"].repos == ("acme/lib",) and needs["no_qa_config"].action["type"] == "setting"
    assert needs["no_log_source"].repos == ("acme/lib",)
    assert needs["env_values_needed"].repos == ("acme/lib",)
    assert needs["env_values_needed"].action["params"]["keys"] == {"acme/lib": ["TOKEN"]}
    assert needs["no_deploy_marker"].repos == ("acme/worker",)
    assert needs["access_limited"].repos == ("acme/worker",)
    assert needs["access_limited"].action == {"type": "credential", "params": {"missing": {"acme/worker": ["hooks"]}}}
    assert "not_watched" not in needs, "acme/lib has nothing to run, so it is a log-source question, not a watch"
    assert "hook_origin_unknown" not in needs and "count_gap" not in needs
    assert not any("acme/old" in n.repos or "acme/web" in n.repos for n in needs.values())


def test_not_watched_is_a_runnable_registered_repo_without_a_stack() -> None:
    rows = [_row("acme/api", **SEEN, registered=True, qa_config=True, hook_present=True, boot_hint="npm run dev")]
    needs = _by_kind(derive_needs("acme", rows))
    assert set(needs) == {"not_watched"}
    assert needs["not_watched"].action["type"] == "watch"
    # The watch action adds a stack that stays off until its LogQL is set and
    # it is enabled; a title that says "Watch" reads as if watching starts.
    assert needs["not_watched"].title == "Add a disabled watcher stack to 1 repository"


def test_unknown_hook_origin_is_one_need_and_never_a_missing_webhook() -> None:
    maintained = {"registered": True, "qa_config": True, "watcher_stack": True, "deploy_marker": True}
    rows = [
        _row("acme/api", **SEEN, **maintained, hook_present=None, hook_count=2, hook_hosts=["hooks.example.net"]),
        _row(
            "acme/web",
            **SEEN,
            **maintained,
            hook_present=None,
            hook_count=1,
            hook_hosts=["ci.example.org", "hooks.example.net"],
        ),
    ]
    needs = _by_kind(derive_needs("acme", rows))
    assert set(needs) == {"hook_origin_unknown"}
    need = needs["hook_origin_unknown"]
    assert need.repos == ("acme/api", "acme/web")
    assert need.action == {
        "type": "setting",
        "params": {
            "setting": "WEBHOOK_PUBLIC_URL",
            "hosts": ["ci.example.org", "hooks.example.net"],
            "hosts_by_repo": {"acme/api": ["hooks.example.net"], "acme/web": ["ci.example.org", "hooks.example.net"]},
        },
    }
    assert "deliver to ci.example.org, hooks.example.net" in need.detail
    assert need.detail.startswith("2 repositories have webhooks, and WEBHOOK_PUBLIC_URL is not set")


def test_a_static_site_is_an_onboarding_candidate() -> None:
    """A UI with nothing to start (an HTML site, a public/index.html) can be
    onboarded: it is served, not booted."""
    rows = [_row("acme/site", **SEEN, registered=True, hook_present=True, frontend=True, boot_hint=None)]
    needs = _by_kind(derive_needs("acme", rows))
    assert needs["onboarding_candidate"].repos == ("acme/site",)
    assert "no_qa_config" not in needs


def test_env_values_needed_lists_only_the_keys_embry0_does_not_hold() -> None:
    base = {**SEEN, "registered": True, "qa_config": True, "watcher_stack": True, "deploy_marker": True}
    rows = [
        _row("acme/api", **base, hook_present=True, env_keys=["DB_URL", "TOKEN"], env_keys_set=["TOKEN"]),
        _row("acme/web", **base, hook_present=True, env_keys=["API_URL"], env_keys_set=["API_URL", "OTHER"]),
    ]
    needs = _by_kind(derive_needs("acme", rows))
    assert set(needs) == {"env_values_needed"}
    assert needs["env_values_needed"].repos == ("acme/api",)
    assert needs["env_values_needed"].action["params"]["keys"] == {"acme/api": ["DB_URL"]}
    assert needs["env_values_needed"].title == "Provide 1 environment value for 1 repository"


def test_count_gap_is_filed_only_when_the_summary_cannot_explain_it() -> None:
    explained = {"count_gap": {"gap": -2, "explained_by": "public only", "owner_says": 2, "listed": 4}}
    assert derive_needs("acme", [], summary=explained) == []
    unexplained = {
        "count_gap": {
            "gap": 3,
            "explained_by": None,
            "owner_says": 7,
            "listed": 4,
            "private": 2,
            "internal": 1,
            "forks": 0,
            "archived": 1,
        }
    }
    (need,) = derive_needs("acme", [], summary=unexplained)
    assert need.kind == "count_gap" and need.repos == ()
    assert need.title == "Account for 3 repositories the counts disagree on"
    assert need.action["type"] == "credential" and need.action["params"]["owner_says"] == 7
    assert "says 7 repositories and the listing returned 4" in need.detail
    larger = {"count_gap": {**unexplained["count_gap"], "gap": -1, "owner_says": 3}}
    (listed_more,) = derive_needs("acme", [], summary=larger)
    assert listed_more.action["type"] == "none" and listed_more.title.startswith("Account for 1 repository ")


def _gone(repo: str, **facts: Any) -> dict[str, Any]:
    """A row an earlier run stamped: the repository is not in the newest listing."""
    return {**_row(repo, **facts), "run_id": "odr-0"}


def test_a_vanished_active_registration_is_proposed_for_deactivation() -> None:
    vanished = [
        _gone("acme/deleted", **SEEN, registered=True, active=True),
        _gone("acme/moved", registered=True, active=True, skipped="archived"),
        _gone("acme/never", **SEEN, registered=False),
        _gone("acme/parked", **SEEN, registered=True, active=False),
    ]
    needs = _by_kind(derive_needs("acme", ROWS, vanished=vanished))
    need = needs["repo_vanished"]
    assert need.repos == ("acme/deleted", "acme/moved"), "only an active registration has anything to deactivate"
    assert need.action == {"type": "deactivate", "params": {}}
    assert need.title == "Deactivate 2 repositories no longer listed"
    assert "Nothing is deactivated until a person says so" in need.detail
    assert not any("acme/never" in n.repos for n in needs.values()), "a vanished row is read by its own rule only"
    assert "repo_vanished" not in _by_kind(derive_needs("acme", ROWS)), "no vanished rows, no need"


def test_signature_is_the_set_of_repositories() -> None:
    assert repos_signature(["acme/B", "acme/a"]) == repos_signature(("acme/a", "acme/b", "acme/a"))
    assert repos_signature(["acme/a"]) != repos_signature(["acme/a", "acme/b"])


# ---- the service over fakes ----


class FakeNeedsRepo:
    """The needs table in memory. ``owner_lock`` stands in for the advisory
    lock with one asyncio lock per owner; ``writes`` counts every write."""

    def __init__(self) -> None:
        self.rows: dict[str, dict[str, Any]] = {}
        self.synced: dict[str, str] = {}
        self.locks: dict[str, asyncio.Lock] = {}
        self.writes = 0

    @asynccontextmanager
    async def owner_lock(self, owner: str, *, timeout: float | None = None) -> AsyncIterator[bool]:
        lock = self.locks.setdefault(owner, asyncio.Lock())
        try:
            await asyncio.wait_for(lock.acquire(), timeout)
        except TimeoutError:
            yield False
            return
        try:
            yield True
        finally:
            lock.release()

    async def synced_run(self, owner: str) -> str | None:
        return self.synced.get(owner)

    async def mark_synced(self, owner: str, run_id: str) -> None:
        self.writes += 1
        self.synced[owner] = run_id

    def _find(self, owner: str, kind: str, signature: str) -> dict[str, Any] | None:
        return next(
            (
                r
                for r in self.rows.values()
                if r["owner"] == owner and r["kind"] == kind and r["signature"] == signature
            ),
            None,
        )

    async def list_for_owner(self, owner: str) -> list[dict[str, Any]]:
        return [r for r in self.rows.values() if r["owner"] == owner]

    async def get(self, need_id: str) -> dict[str, Any] | None:
        return self.rows.get(need_id)

    async def upsert(self, owner: str, need: Need, *, run_id: str | None) -> dict[str, Any]:
        self.writes += 1
        row = self._find(owner, need.kind, need.signature)
        if row is None:
            row = {
                "id": f"need-{len(self.rows) + 1}",
                "owner": owner,
                "kind": need.kind,
                "signature": need.signature,
                "status": "open",
                "case_id": None,
            }
            self.rows[row["id"]] = row
        row.update(
            run_id=run_id, title=need.title, detail=need.detail, repos=list(need.repos), action=dict(need.action)
        )
        return row

    async def settle_missing(self, owner: str, keep_ids: list[str]) -> list[dict[str, Any]]:
        self.writes += 1
        out = []
        for r in self.rows.values():
            if r["owner"] == owner and r["status"] == "open" and r["id"] not in keep_ids:
                r["status"] = "done"
                out.append(r)
        return out

    async def set_status(self, need_id: str, status: str) -> dict[str, Any] | None:
        self.writes += 1
        row = self.rows.get(need_id)
        if row is not None:
            row["status"] = status
        return row

    async def set_case(self, need_id: str, case_id: str | None) -> dict[str, Any] | None:
        self.writes += 1
        row = self.rows.get(need_id)
        if row is not None:
            row["case_id"] = case_id
        return row


class FakeFactsRepo:
    def __init__(self, rows: list[dict[str, Any]], runs: list[dict[str, Any]]) -> None:
        self.rows, self.runs = rows, runs

    async def list_for_owner(self, owner: str, *, include_archived: bool = True) -> list[dict[str, Any]]:
        return [r for r in self.rows if r["owner"] == owner]

    async def list_runs(self, owner: str, *, limit: int = 20) -> list[dict[str, Any]]:
        return [r for r in self.runs if r["owner"] == owner][:limit]

    async def refresh_state(self, repo: str, state: dict[str, Any]) -> None:
        for row in self.rows:
            if row["repo"] == repo:
                row["facts"] = {**row["facts"], **state}


class FakeCases:
    def __init__(self) -> None:
        self.cases: dict[str, dict[str, Any]] = {}
        self.closed: list[tuple[str, str, str]] = []

    async def get(self, case_id: str) -> dict[str, Any] | None:
        return self.cases.get(case_id)

    async def open_case(self, **kw: Any) -> dict[str, Any]:
        case = {"id": f"hc-{len(self.cases) + 1}", "stage": "detected", **kw}
        self.cases[case["id"]] = case
        return case

    async def close(self, case_id: str, *, resolution_path: str, note: str) -> dict[str, Any]:
        self.cases[case_id]["stage"] = "closed"
        self.closed.append((case_id, resolution_path, note))
        return self.cases[case_id]


def _service(rows: list[dict[str, Any]], run_id: str = "odr-1") -> tuple[OrgNeedsService, FakeNeedsRepo, FakeCases]:
    needs, cases = FakeNeedsRepo(), FakeCases()
    facts = FakeFactsRepo(
        [{**r, "run_id": run_id} for r in rows],
        # Newest first, as the repository answers.
        [
            {"id": run_id, "owner": "acme", "status": "done", "summary": {}},
            {"id": "odr-0", "owner": "acme", "status": "error", "summary": {}},
        ],
    )
    return OrgNeedsService(needs, facts, cases), needs, cases


@pytest.mark.asyncio
async def test_sync_files_a_case_per_open_need_and_is_idempotent() -> None:
    # One more unregistered repository, so one need spans two repositories.
    service, needs, cases = _service([*ROWS, _row("acme/extra", **SEEN, registered=False, hook_present=True)])
    first = await service.sync("Acme")
    assert first["owner"] == "acme" and first["run_id"] == "odr-1", "derived from the newest run, finished"
    assert first["counts"] == {"open": len(first["needs"]), "done": 0, "dismissed": 0}
    assert all(n["status"] == "open" and n["case_id"] for n in first["needs"])
    assert len(cases.cases) == len(first["needs"])
    single = next(c for c in cases.cases.values() if c["fingerprint"].startswith("org:acme:no_webhook:"))
    assert single["origin"] == "org" and single["repo"] == "acme/api", (
        "a one-repository need is filed on that repository"
    )
    assert single["title"] == "Add the webhook to 1 repository" and single["note"]
    multi = next(c for c in cases.cases.values() if c["fingerprint"].startswith("org:acme:not_registered:"))
    assert multi["repo"] == "acme", "a need spanning repositories is filed on the owner"
    second = await service.sync("acme")
    assert second == first
    assert len(cases.cases) == len(first["needs"]) and cases.closed == []


@pytest.mark.asyncio
async def test_a_dismissal_survives_rediscovery_and_closes_the_case() -> None:
    service, needs, cases = _service(ROWS)
    listing = await service.sync("acme")
    need = next(n for n in listing["needs"] if n["kind"] == "not_registered")
    dismissed = await service.dismiss("acme", need["id"])
    assert dismissed is not None and dismissed["status"] == "dismissed"
    assert cases.closed == [(need["case_id"], "cancelled", "Dismissed from the needs list")]
    assert await service.dismiss("acme", need["id"]) == dismissed, "a second dismiss changes nothing"
    # Rediscovery: a new run finds the same facts and stamps every row.
    facts = service._facts  # type: ignore[attr-defined]
    facts.rows = [{**r, "run_id": "odr-2"} for r in facts.rows]
    facts.runs.insert(0, {"id": "odr-2", "owner": "acme", "status": "done", "summary": {}})
    again = await service.sync("acme")
    assert again["run_id"] == "odr-2"
    kept = next(n for n in again["needs"] if n["id"] == need["id"])
    assert kept["status"] == "dismissed" and kept["case_id"] == need["case_id"]
    assert again["counts"]["dismissed"] == 1
    assert len(cases.cases) == len(listing["needs"]), "no new case for a dismissed need"
    assert await service.dismiss("other", need["id"]) is None, "a need belongs to its owner"
    assert await service.dismiss("acme", "need-missing") is None


@pytest.mark.asyncio
async def test_a_need_the_run_no_longer_finds_is_done_and_its_case_resolved() -> None:
    service, needs, cases = _service(ROWS)
    listing = await service.sync("acme")
    env = next(n for n in listing["needs"] if n["kind"] == "env_values_needed")
    # The next run: acme/lib's env example is gone.
    service._facts.rows = [  # type: ignore[attr-defined]
        {**r, "facts": {**r["facts"], "env_keys": []}} if r["repo"] == "acme/lib" else r
        for r in service._facts.rows  # type: ignore[attr-defined]
    ]
    second = await service.sync("acme")
    done = next(n for n in second["needs"] if n["id"] == env["id"])
    assert done["status"] == "done"
    assert (env["case_id"], "self_resolved", "Rediscovery no longer finds this need") in cases.closed
    assert second["counts"]["done"] == 1


@pytest.mark.asyncio
async def test_reopen_files_a_new_case_with_the_old_one_as_parent() -> None:
    service, needs, cases = _service(ROWS)
    listing = await service.sync("acme")
    need = next(n for n in listing["needs"] if n["kind"] == "no_webhook")
    await service.dismiss("acme", need["id"])
    reopened = await service.reopen("acme", need["id"])
    assert reopened is not None and reopened["status"] == "open"
    assert reopened["case_id"] != need["case_id"]
    assert cases.cases[reopened["case_id"]]["parent_case_id"] == need["case_id"]
    assert await service.reopen("acme", need["id"]) == reopened, "a second reopen changes nothing"


@pytest.mark.asyncio
async def test_no_finished_run_means_an_empty_list_and_no_cases() -> None:
    needs, cases = FakeNeedsRepo(), FakeCases()
    facts = FakeFactsRepo(ROWS, [{"id": "odr-running", "owner": "acme", "status": "running", "summary": {}}])
    listing = await OrgNeedsService(needs, facts, cases).sync("acme")
    assert listing == {"owner": "acme", "run_id": None, "needs": [], "counts": {"open": 0, "done": 0, "dismissed": 0}}
    assert cases.cases == {}


@pytest.mark.asyncio
async def test_without_a_case_service_needs_still_derive() -> None:
    needs = FakeNeedsRepo()
    facts = FakeFactsRepo(ROWS, [{"id": "odr-1", "owner": "acme", "status": "done", "summary": {}}])
    listing = await OrgNeedsService(needs, facts, None).sync("acme")
    assert listing["counts"]["open"] > 0
    assert all(n["case_id"] is None for n in listing["needs"])


@pytest.mark.asyncio
async def test_while_a_run_is_going_or_after_one_failed_the_needs_stay_as_the_last_finished_run_left_them() -> None:
    service, needs, cases = _service(ROWS)
    before = await service.sync("acme")
    # A new run has rescanned acme/api (now registered) and is still going:
    # the rows mix two runs, so nothing is derived from them.
    facts = service._facts  # type: ignore[attr-defined]
    facts.rows = [{**r, "run_id": "odr-2"} if r["repo"] == "acme/api" else r for r in facts.rows]
    facts.runs.insert(0, {"id": "odr-2", "owner": "acme", "status": "running", "summary": {}})
    during = await service.sync("acme")
    assert during == before, "a run in progress changes nothing"
    facts.runs[0]["status"] = "error"
    assert await service.sync("acme") == before, "nor does a failed one; run_id stays the last finished run"
    assert cases.closed == []


@pytest.mark.asyncio
async def test_a_repository_the_newest_run_did_not_list_needs_nothing() -> None:
    service, needs, cases = _service(ROWS)
    facts = service._facts  # type: ignore[attr-defined]
    # acme/gone was listed by an older run only (deleted or transferred since).
    facts.rows.append({**_row("acme/gone", **SEEN, registered=False, hook_present=False), "run_id": "odr-0"})
    listing = await service.sync("acme")
    assert not any("acme/gone" in n["repos"] for n in listing["needs"])
    # A finished run that listed nothing settles every need, and proposes
    # deactivating the repositories embry0 holds as active registrations and
    # its direct reads confirmed gone (ADR 0016); it deactivates none of them.
    facts.runs.insert(0, {"id": "odr-3", "owner": "acme", "status": "done", "summary": {}})
    for row in facts.rows:
        if row["repo"] in ("acme/lib", "acme/web"):
            row["facts"] = {**row["facts"], "vanished_run": "odr-3"}
    empty = await service.sync("acme")
    assert empty["run_id"] == "odr-3"
    assert [(n["kind"], n["repos"], n["status"]) for n in empty["needs"] if n["status"] == "open"] == [
        ("repo_vanished", ["acme/lib", "acme/web"], "open")
    ]
    assert empty["counts"]["done"] == len(listing["needs"])


@pytest.mark.asyncio
async def test_only_a_departure_the_newest_run_confirmed_is_vanished() -> None:
    """The listing can miss a repository that is still there, so a row the
    newest run did not list is vanished only once that run's direct read
    stamped it (``vanished_run``, note_vanished). A stamp from an earlier
    run is that run's answer, not this one's."""
    service, _needs, _cases = _service(ROWS)
    facts = service._facts  # type: ignore[attr-defined]
    held = {"registered": True, "active": True}
    facts.rows.append({**_row("acme/confirmed", **SEEN, **held, vanished_run="odr-1"), "run_id": "odr-0"})
    facts.rows.append({**_row("acme/stale", **SEEN, **held, vanished_run="odr-0"), "run_id": "odr-0"})
    facts.rows.append({**_row("acme/unchecked", **SEEN, **held), "run_id": "odr-0"})
    listing = await service.sync("acme")
    vanished = [n["repos"] for n in listing["needs"] if n["kind"] == "repo_vanished"]
    assert vanished == [["acme/confirmed"]]


@pytest.mark.asyncio
async def test_a_vanished_repository_once_deactivated_settles_its_need() -> None:
    service, needs, cases = _service(ROWS)
    facts = service._facts  # type: ignore[attr-defined]
    confirmed = {"registered": True, "active": True, "vanished_run": "odr-1"}
    facts.rows.append({**_row("acme/gone", **SEEN, **confirmed), "run_id": "odr-0"})
    # The same repository under another case is in the newest listing: a rename of case, not a departure.
    facts.rows.append({**_row("ACME/Web", **SEEN, **confirmed), "run_id": "odr-0"})
    # A row only the webhook receiver wrote was never listed, so it never vanished.
    facts.rows.append({**_row("acme/joined", **confirmed), "run_id": None})
    first = await service.sync("acme")
    vanished = [n for n in first["needs"] if n["kind"] == "repo_vanished"]
    assert [(n["repos"], n["action"]["type"]) for n in vanished] == [(["acme/gone"], "deactivate")]
    case = cases.cases[vanished[0]["case_id"]]
    assert case["repo"] == "acme/gone" and case["fingerprint"].startswith("org:acme:repo_vanished:")
    # The deactivate action ran, and the next run read the registry again (note_vanished).
    facts.rows[-3]["facts"] = {**facts.rows[-3]["facts"], "active": False, "vanished_run": None}
    facts.rows = [{**r, "run_id": "odr-2"} if r["run_id"] == "odr-1" else r for r in facts.rows]
    facts.runs.insert(0, {"id": "odr-2", "owner": "acme", "status": "done", "summary": {}})
    second = await service.sync("acme")
    settled = next(n for n in second["needs"] if n["id"] == vanished[0]["id"])
    assert settled["status"] == "done"
    assert (vanished[0]["case_id"], "self_resolved", "Rediscovery no longer finds this need") in cases.closed


class FakeRegistry:
    """The registry calls the deactivate action makes, keyed by the stored spelling."""

    def __init__(self, rows: dict[str, dict[str, Any]]) -> None:
        self.rows = rows

    async def registered_as(self, repo: str) -> str | None:
        return next((r for r in self.rows if r.lower() == repo.lower()), None)

    async def get(self, repo: str) -> dict[str, Any] | None:
        return self.rows.get(repo)

    async def set_active(self, repo: str, active: bool) -> dict[str, Any] | None:
        self.rows[repo]["active"] = active
        return self.rows[repo]


@pytest.mark.asyncio
async def test_an_archived_registration_that_vanished_is_settled_by_its_own_action() -> None:
    """A registered, active repository was archived the last time it was
    listed and has been deleted since. repo_vanished proposes it, the need's
    own deactivate action reaches it (the archived skip holds every other
    action off, not this one), and the run after that settles the need."""
    from embry0.api.v1.organizations import note_vanished
    from embry0.services.org_actions import ActionContext, run_action
    from embry0.services.org_discovery import Discovery, RepoFacts

    service, _needs, cases = _service(ROWS)
    facts = service._facts  # type: ignore[attr-defined]
    facts.rows.append(
        {**_row("acme/attic", archived=True, registered=True, active=True, vanished_run="odr-1"), "run_id": "odr-0"}
    )
    first = await service.sync("acme")
    (vanished,) = [n for n in first["needs"] if n["kind"] == "repo_vanished"]
    assert vanished["repos"] == ["acme/attic"] and vanished["action"]["type"] == "deactivate"

    # The need's action, with the facts POST /orgs/{owner}/actions reads.
    registry = FakeRegistry({"acme/attic": {"repo": "acme/attic", "active": True}})
    ctx = ActionContext(
        owner="acme",
        forge="github",
        facts={str(r["repo"]).lower(): r for r in await facts.list_for_owner("acme")},
        registry=registry,
    )
    results = await run_action(ctx, vanished["action"]["type"], vanished["repos"])
    assert [(r.repo, r.outcome) for r in results] == [("acme/attic", "done")]
    assert registry.rows["acme/attic"]["active"] is False

    # The rediscovery that action starts: acme/attic is still not listed,
    # and its registration is read again from the registry.
    async def state(repo: str) -> dict[str, Any]:
        row = registry.rows.get(repo)
        return {"registered": row is not None, "active": bool(row and row["active"])}

    facts.rows = [{**r, "run_id": "odr-2"} if r["run_id"] == "odr-1" else r for r in facts.rows]

    class Forge:
        asked: list[str] = []

        async def get(self, path: str, **_: Any) -> Any:
            self.asked.append(path)

    listed = Discovery(
        [RepoFacts(owner="acme", repo=r["repo"], facts=r["facts"]) for r in facts.rows if r["run_id"] == "odr-2"]
    )
    forge = Forge()
    assert await note_vanished(facts, "acme", "odr-2", listed, state, forge) == {"vanished": 1, "vanished_confirmed": 0}
    assert forge.asked == [], "an inactive registration is not read on the forge"
    facts.runs.insert(0, {"id": "odr-2", "owner": "acme", "status": "done", "summary": {}})
    second = await service.sync("acme")
    settled = next(n for n in second["needs"] if n["id"] == vanished["id"])
    assert settled["status"] == "done"
    assert (vanished["case_id"], "self_resolved", "Rediscovery no longer finds this need") in cases.closed


@pytest.mark.asyncio
async def test_a_repository_only_the_webhook_receiver_recorded_is_not_registered() -> None:
    """ADR 0012: an organization webhook delivery for a repository no run has
    listed leaves a fact row no run stamped. It is not registered as far as
    embry0 knows, and nothing else is known of it."""
    service, needs, cases = _service(ROWS)
    facts = service._facts  # type: ignore[attr-defined]
    bare = {"owner": "acme", "run_id": None, "archived": False}
    facts.rows.append({**bare, "repo": "acme/new", "facts": {"registered": False, "webhook_events": 1}})
    # Registered by the gate (auto_register), never discovered: no need is guessed from facts nobody saw.
    facts.rows.append({**bare, "repo": "acme/joined", "facts": {"registered": True, "active": True}})
    listing = await service.sync("acme")
    by_kind = {n["kind"]: n for n in listing["needs"]}
    assert by_kind["not_registered"]["repos"] == ["acme/api", "acme/new"]
    assert [n["kind"] for n in listing["needs"] if "acme/new" in n["repos"]] == ["not_registered"]
    assert not any("acme/joined" in n["repos"] for n in listing["needs"])
    assert listing["run_id"] == "odr-1"


@pytest.mark.asyncio
async def test_closing_the_case_elsewhere_dismisses_the_need_and_it_stays_dismissed() -> None:
    """Rejecting the case on the Proposals list is the same answer as
    dismissing the need: the next sync keeps it dismissed and files nothing."""
    service, needs, cases = _service(ROWS)
    listing = await service.sync("acme")
    need = next(n for n in listing["needs"] if n["kind"] == "not_registered")
    await cases.close(need["case_id"], resolution_path="cancelled", note="Rejected from the dashboard")
    after = await service.sync("acme")
    answered = next(n for n in after["needs"] if n["id"] == need["id"])
    assert answered["status"] == "dismissed" and answered["case_id"] == need["case_id"]
    assert len(cases.cases) == len(listing["needs"]), "no new case for it"
    again = await service.sync("acme")
    assert again == after


class SlowCases(FakeCases):
    """Yields while opening a case, as a database round trip does."""

    async def open_case(self, **kw: Any) -> dict[str, Any]:
        await asyncio.sleep(0)
        return await super().open_case(**kw)

    async def get(self, case_id: str) -> dict[str, Any] | None:
        await asyncio.sleep(0)
        return await super().get(case_id)


@pytest.mark.asyncio
async def test_concurrent_syncs_file_one_case_per_need() -> None:
    """The sync that follows a run and one a page's read starts can overlap:
    the owner's lock keeps them from both filing a case for one need."""
    needs, cases = FakeNeedsRepo(), SlowCases()
    facts = FakeFactsRepo(ROWS, [{"id": "odr-1", "owner": "acme", "status": "done", "summary": {}}])
    first, second, read = await asyncio.gather(
        OrgNeedsService(needs, facts, cases).sync("acme"),
        OrgNeedsService(needs, facts, cases).sync("acme"),
        OrgNeedsService(needs, facts, cases).read("acme"),
    )
    assert first == second == read, "the read waited for the sync under way, then found nothing to catch up"
    assert len(cases.cases) == len(first["needs"]) == first["counts"]["open"]


# ---- reads: read-only, except a one-time catch-up ----


@pytest.mark.asyncio
async def test_a_read_after_the_run_synced_writes_nothing() -> None:
    service, needs, cases = _service(ROWS)
    synced = await service.sync("acme")
    writes, filed = needs.writes, len(cases.cases)
    assert await service.read("acme") == synced
    assert await service.read("acme") == synced
    assert (needs.writes, len(cases.cases), cases.closed) == (writes, filed, [])


@pytest.mark.asyncio
async def test_a_run_that_finished_unsynced_is_caught_up_once_by_the_first_read() -> None:
    """A run that finished before this code existed (or whose sync failed)
    has no needs on record: the first read syncs it, the second writes
    nothing."""
    service, needs, cases = _service(ROWS)
    first = await service.read("Acme")
    assert first["run_id"] == "odr-1" and first["counts"]["open"] == len(cases.cases) > 0
    writes = needs.writes
    assert await service.read("acme") == first
    assert needs.writes == writes, "the second read of an unchanged run writes nothing"


@pytest.mark.asyncio
async def test_a_read_never_derives_while_a_run_is_going() -> None:
    service, needs, _cases = _service(ROWS)
    facts = service._facts  # type: ignore[attr-defined]
    facts.runs.insert(0, {"id": "odr-2", "owner": "acme", "status": "running", "summary": {}})
    listing = await service.read("acme")
    assert listing["run_id"] is None and listing["needs"] == []
    assert needs.writes == 0


@pytest.mark.asyncio
async def test_a_read_that_cannot_get_the_lock_in_time_answers_with_what_is_stored(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from embry0.services import org_needs

    monkeypatch.setattr(org_needs, "READ_LOCK_WAIT_SECONDS", 0.01)
    service, needs, cases = _service(ROWS)
    async with needs.owner_lock("acme"):
        listing = await service.read("acme")
    assert listing["run_id"] is None and listing["needs"] == []
    assert needs.writes == 0 and cases.cases == {}
    assert (await service.read("acme"))["run_id"] == "odr-1", "the next read catches up"


@pytest.mark.asyncio
async def test_a_case_closed_elsewhere_reads_as_dismissed_without_a_write() -> None:
    service, needs, cases = _service(ROWS)
    listing = await service.sync("acme")
    need = next(n for n in listing["needs"] if n["kind"] == "not_registered")
    await cases.close(need["case_id"], resolution_path="cancelled", note="Rejected from the dashboard")
    writes = needs.writes
    read = await service.read("acme")
    assert next(n for n in read["needs"] if n["id"] == need["id"])["status"] == "dismissed"
    assert read["counts"]["dismissed"] == 1
    assert needs.writes == writes and needs.rows[need["id"]]["status"] == "open", "the read only says so"
    # Reopening it files a new case, though it is still stored as open.
    reopened = await service.reopen("acme", need["id"])
    assert reopened is not None and reopened["status"] == "open" and reopened["case_id"] != need["case_id"]
    assert cases.cases[reopened["case_id"]]["parent_case_id"] == need["case_id"]


def test_a_narrowed_hook_need_names_only_the_hosts_of_the_repositories_it_keeps() -> None:
    """The webhook hosts are gathered from every repository with hooks; a need narrowed to some of them gathers them
    again from those alone, and writes its detail for them. One stored before the hosts were kept per repository
    cannot say whose each host is, so a narrowed copy names none. Unnarrowed, the wording is the derivation's."""
    maintained = {"registered": True, "qa_config": True, "watcher_stack": True, "deploy_marker": True}
    rows = [
        _row("acme/web", **SEEN, **maintained, hook_present=None, hook_count=1, hook_hosts=["web.test"]),
        _row("acme/other", **SEEN, **maintained, hook_present=None, hook_count=1, hook_hosts=["hidden.test"]),
    ]
    need = _by_kind(derive_needs("acme", rows))["hook_origin_unknown"]
    shown = {"id": "need-1", "kind": need.kind, "title": need.title, "detail": need.detail, "repos": list(need.repos)}
    stored = {**shown, "action": need.action, "status": "open", "case_id": None}
    narrowed = narrow_need(stored, lambda repo: repo == "acme/web")
    assert narrowed is not None and "hidden.test" not in str(narrowed), f"no host of acme/other is named: {narrowed}"
    assert narrowed["action"]["params"]["hosts"] == ["web.test"], narrowed["action"]
    assert narrowed["detail"].startswith("1 repository has webhooks") and "deliver to web.test." in narrowed["detail"]
    everything = narrow_need(stored, lambda _repo: True)
    assert everything is not None and (everything["title"], everything["detail"]) == (need.title, need.detail), (
        "narrowed to every repository, the wording is the derivation's"
    )
    old = {
        **stored,
        "action": {"type": "setting", "params": {"setting": "WEBHOOK_PUBLIC_URL", "hosts": ["hidden.test"]}},
    }
    from_before = narrow_need(old, lambda repo: repo == "acme/web")
    assert from_before is not None and from_before["action"]["params"]["hosts"] == [], from_before
    assert "hidden.test" not in str(from_before), from_before


#: The needs drawn from what a repository's root listing holds: something to boot, a UI, a log source.
CONTENT_KINDS = {"onboarding_candidate", "no_qa_config", "not_watched", "no_log_source"}


@pytest.mark.parametrize("root", [False, None], ids=["refused", "outage"])
def test_a_root_listing_not_read_derives_no_content_need(root: bool | None) -> None:
    """#625: discovery draws the boot command, the UI and the manifests from the root listing; when it was not read,
    a refusal or an outage, they are unknown, not absent. The needs list asked to write the QA config by hand and to
    name a log source for a repository whose contents nobody had seen."""
    row = _row(
        "acme/web",
        root_visible=root,
        hooks_visible=True,
        hook_present=True,
        registered=True,
        active=True,
        boot_hint=None,
        frontend=False,
        env_keys=None if root is None else [],
    )
    kinds = {need.kind for need in derive_needs("acme", [row])}
    assert not kinds & CONTENT_KINDS, f"needs drawn from contents nobody read: {sorted(kinds & CONTENT_KINDS)}"
    assert ("access_limited" in kinds) is (root is False), f"a refusal still asks for the contents: {sorted(kinds)}"


def test_a_row_discovery_never_listed_keeps_its_needs() -> None:
    """Only a listing that was refused or met an outage leaves the contents unknown: a row without the fact, one
    discovery never listed (written before the fact existed, or by the webhook receiver), reads as before."""
    row = _row("acme/web", hooks_visible=True, hook_present=True, registered=True, active=True, boot_hint=None)
    kinds = {need.kind for need in derive_needs("acme", [row])}
    assert {"no_qa_config", "no_log_source"} <= kinds, sorted(kinds)


def test_a_root_listing_read_and_empty_still_derives_its_needs() -> None:
    row = _row("acme/web", **SEEN, hook_present=True, registered=True, active=True, boot_hint=None, frontend=False)
    kinds = {need.kind for need in derive_needs("acme", [row])}
    assert {"no_qa_config", "no_log_source"} <= kinds, sorted(kinds)


INERT_FAULTS = [{"id": 7, "active": False, "content_type": "form", "missing_events": ["pull_request"]}]


def _inert(repo: str, hook_present: bool | None, **facts: Any) -> dict[str, Any]:
    """A maintained repository under an organization whose webhook points here and does not deliver."""
    return _row(
        repo,
        **SEEN,
        registered=True,
        active=True,
        qa_config=True,
        watcher_stack=True,
        deploy_marker=True,
        boot_hint="npm run dev",
        hook_present=hook_present,
        org_hook="inert",
        **{"org_hook_faults": INERT_FAULTS, **facts},
    )


def test_an_inert_organization_hook_is_one_need_in_place_of_a_hook_per_repository() -> None:
    """#596: the hook action skips a repository while the organization's hook is inert, since a repository hook added
    then would double every event once that hook is fixed. So the needs list asks once for that hook to be fixed on
    GitHub, saying what is wrong with it, rather than for a hook on each repository."""
    rows = [_inert("acme/web", False), _inert("acme/api", False), _inert("acme/lib", True)]
    by = _by_kind(derive_needs("acme", rows))
    assert "no_webhook" not in by, f"the needs list still asks for a hook per repository: {sorted(by)}"
    need = by.get("org_hook_inert")
    assert need is not None, f"no need asks for the organization webhook to be fixed: {sorted(by)}"
    assert need.repos == ("acme/api", "acme/web"), f"it covers the repositories waiting on it: {need.repos}"
    assert need.action == {"type": "none", "params": {"hooks": INERT_FAULTS}}, need.action
    assert need.title == "Fix the organization webhook on GitHub", need.title
    for words in ("hook 7", "switched off", "pull_request", "application/json", "2 repositories"):
        assert words in need.detail, f"{words!r} is not in: {need.detail}"


def test_an_inert_organization_hook_read_before_its_faults_were_recorded_still_says_what_to_check() -> None:
    """A run stored before discovery recorded what is wrong with the hook has ``org_hook`` alone: the need still
    names the three things to check."""
    by = _by_kind(derive_needs("acme", [_inert("acme/web", False, org_hook_faults=None)]))
    need = by.get("org_hook_inert")
    assert need is not None and "no_webhook" not in by, sorted(by)
    for words in ("switched off", "issue_comment", "JSON"):
        assert words in need.detail, f"{words!r} is not in: {need.detail}"


def test_an_inert_organization_hook_no_repository_waits_on_is_no_need() -> None:
    """Every repository has a hook of its own that delivers: nothing waits on the organization's, and fixing it would
    make GitHub send each event two times, so the needs list does not ask for it."""
    kinds = {need.kind for need in derive_needs("acme", [_inert("acme/web", True), _inert("acme/lib", True)])}
    assert not kinds & {"org_hook_inert", "no_webhook"}, kinds


def test_an_inert_organization_hook_need_narrows_to_a_readers_repositories() -> None:
    need = _by_kind(derive_needs("acme", [_inert("acme/web", False), _inert("acme/api", False)]))["org_hook_inert"]
    stored = {"kind": need.kind, "repos": list(need.repos), "action": need.action, "title": "", "detail": ""}
    narrowed = narrow_need(stored, lambda repo: repo == "acme/web")
    assert narrowed is not None and narrowed["repos"] == ["acme/web"], narrowed
    assert "1 repository" in narrowed["detail"] and "hook 7" in narrowed["detail"], narrowed["detail"]


#: The needs never drawn for a verify repository: those whose action is refused on it (registering, onboarding, its QA
#: config, watching), and those that only serve a job's repository.
NOT_FOR_VERIFY = (
    "not_registered",
    "onboarding_candidate",
    "no_qa_config",
    "not_watched",
    "no_webhook",
    "no_log_source",
    "no_deploy_marker",
    "env_values_needed",
    "access_limited",
)


def test_the_needs_left_out_for_a_verify_repository_are_those_that_cannot_help_it() -> None:
    from embry0.services.org_needs import NOT_FOR_A_VERIFY_REPOSITORY

    assert NOT_FOR_A_VERIFY_REPOSITORY == frozenset(NOT_FOR_VERIFY)


def _verify_rows() -> list[dict[str, Any]]:
    """Five verify repositories and five ordinary ones, between them drawing every need a verify repository gets
    none of: unregistered with no webhook, registered and runnable, registered with nothing to run and an env value
    missing, one watched with no deploy marker, and one whose root the credential may not read."""
    kinds: dict[str, dict[str, Any]] = {
        "": {"registered": False, "hook_present": False, "boot_hint": "npm run dev"},
        "-reg": {"registered": True, "active": False, "hook_present": True, "boot_hint": "npm run dev"},
        "-static": {"registered": True, "active": False, "hook_present": True, "env_keys": ["A"], "env_keys_set": []},
        "-watched": {
            "registered": True,
            "active": False,
            "hook_present": True,
            "qa_config": True,
            "watcher_stack": True,
            "deploy_marker": False,
        },
        "-limited": {"registered": False, "hook_present": True, "root_visible": False},
    }
    return [
        _row(f"acme/{name}{suffix}", **{**SEEN, **facts})
        for name in ("verify", "app")
        for suffix, facts in kinds.items()
    ]


def test_no_need_that_cannot_help_a_verify_repository_is_drawn_for_one() -> None:
    """Spec 2026-12-10, section 17: registering, onboarding, a QA config and watching are refused on a verify
    repository, and a webhook, logs, a deploy marker or environment values only serve a job's repository, which it
    never is: no such need names one. Another repository's needs are unchanged."""
    rows = _verify_rows()
    verify = {str(r["repo"]) for r in rows if str(r["repo"]).startswith("acme/verify")} | {"acme/verify-delivered"}
    plain = {n.kind: set(n.repos) for n in derive_needs("acme", rows, delivered=["acme/verify-delivered"])}
    for kind in NOT_FOR_VERIFY:
        assert plain.get(kind, set()) & verify, f"{kind} names no verify repository without the predicate: {plain}"
    needs = {
        n.kind: set(n.repos)
        for n in derive_needs(
            "acme",
            rows,
            delivered=["acme/verify-delivered"],
            verify_repository=lambda repo: repo.startswith("acme/verify"),
        )
    }
    for kind in NOT_FOR_VERIFY:
        assert not needs.get(kind, set()) & verify, (kind, needs)
        assert needs[kind] == plain[kind] - verify, (kind, needs, plain)
    assert "verify_repository_registered" not in needs, "no verify repository here holds an active registration"


def test_a_verify_repository_s_active_registration_is_proposed_for_deactivation() -> None:
    """One registered before a layer named it: every run on it is refused while its registration is active, and the
    deactivate action switches it off. An inactive one, and an ordinary one, are proposed nothing of the kind."""
    rows = [
        _row("acme/verify", **SEEN, registered=True, active=True, hook_present=True),
        _row("acme/verify-off", **SEEN, registered=True, active=False, hook_present=True),
        _row("acme/app", **SEEN, registered=True, active=True, hook_present=True),
    ]
    needs = {n.kind: n for n in derive_needs("acme", rows, verify_repository=lambda r: r.startswith("acme/verify"))}
    need = needs.get("verify_repository_registered")
    assert need is not None and need.repos == ("acme/verify",), needs
    assert need.action == {"type": "deactivate", "params": {}}, need.action
    assert need.title == "Deactivate 1 verify repository", need.title
    assert "verify_repository_registered" not in {n.kind for n in derive_needs("acme", rows)}


def test_an_archived_verify_repository_s_registration_is_not_proposed_for_deactivation() -> None:
    """An archived repository takes no new work and draws no need from its facts; its registration is not proposed for
    deactivation either, as a repository gone from the forge's listing is (repo_vanished)."""
    rows = [_row("acme/verify", archived=True, **SEEN, registered=True, active=True, hook_present=True)]
    needs = {n.kind for n in derive_needs("acme", rows, verify_repository=lambda r: r == "acme/verify")}
    assert "verify_repository_registered" not in needs, needs


@pytest.mark.asyncio
async def test_sync_reads_the_verify_repositories_from_the_settings() -> None:
    from tests.unit.api.v1.test_webhooks_verification_runs import FakeSettings

    needs, cases = FakeNeedsRepo(), FakeCases()
    facts = FakeFactsRepo(
        [{**r, "run_id": "odr-1"} for r in (_row("acme/verify", **SEEN, registered=False, hook_present=True),)],
        [{"id": "odr-1", "owner": "acme", "status": "done", "summary": {}}],
    )
    listing = await OrgNeedsService(needs, facts, cases, settings=FakeSettings("Acme/Verify")).sync("acme")
    assert listing["needs"] == [], f"a need for the verify repository: {listing['needs']}"
    listing = await OrgNeedsService(FakeNeedsRepo(), facts, FakeCases()).sync("acme")
    assert [n["kind"] for n in listing["needs"]] == ["not_registered"], "without the settings it is an ordinary one"


@pytest.fixture
def renamed_verify() -> Iterator[None]:
    """An operator declared that acme/old-verify is now acme/verify (REPO_RENAMES)."""
    from embry0.storage import repo_renames

    repo_renames.configure_repo_renames('{"acme/old-verify": "acme/verify"}')
    try:
        yield
    finally:
        repo_renames.configure_repo_renames("")


@pytest.mark.asyncio
@pytest.mark.usefixtures("renamed_verify")
@pytest.mark.parametrize(("named", "listed"), [("acme/verify", "acme/old-verify"), ("acme/old-verify", "acme/verify")])
async def test_sync_knows_the_verify_repository_under_any_rename_spelling(named: str, listed: str) -> None:
    """The settings name one spelling and discovery lists the other: the same repository, drawn no need."""
    from tests.unit.api.v1.test_webhooks_verification_runs import FakeSettings

    facts = FakeFactsRepo(
        [{**_row(listed, **SEEN, registered=False, hook_present=False), "run_id": "odr-1"}],
        [{"id": "odr-1", "owner": "acme", "status": "done", "summary": {}}],
    )
    listing = await OrgNeedsService(FakeNeedsRepo(), facts, FakeCases(), settings=FakeSettings(named)).sync("acme")
    assert listing["needs"] == [], f"{listed}, a spelling of {named}, was drawn a need: {listing['needs']}"
    plain = await OrgNeedsService(FakeNeedsRepo(), facts, FakeCases()).sync("acme")
    assert plain["needs"], "without the settings it draws its needs"
