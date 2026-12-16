"""The context audit on a schedule (ADR 0020): only due repositories start, never two at once, never past the cap."""

from __future__ import annotations

import asyncio
import hashlib
from collections.abc import Collection
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastapi import HTTPException
from structlog.testing import capture_logs

from embry0.services import context_audit
from embry0.services.budget_policy import BudgetView
from embry0.services.context_audit import (
    ACTOR,
    AGED,
    CHANGED,
    CURRENT,
    FIRST,
    FORCED,
    GATED,
    LIMIT,
    LIVE,
    NO_FILES,
    OFF,
    REFUSED,
    TEMPLATE,
    UNREAD,
    Attempt,
    ContextAuditLoop,
    ForgeReadError,
    RepoContext,
    audit_task,
    due_reason,
    fingerprint,
    read_blobs,
    read_head,
    report_counts,
    start_context_audit_job,
)
from embry0.services.organizations import MOVED_SETTINGS, Organization
from embry0.settings.sections import CATALOG
from embry0.settings.store import build_snapshot

T0 = datetime(2026, 10, 20, 12, 0, tzinfo=UTC)
#: When a fake forge's commits landed unless a test dates one: long before any test's clock, so a change read from
#: the forge has settled (context_audit.settle_minutes) unless the test is about settling.
LONG_AGO = "2026-01-01T00:00:00Z"
FP = "f" * 64
HEAD = "1" * 40
#: Who the proposals route dispatches a finding's fix job as (#222).
FIX_BY = "embry0:proposals"


def built_in_rules() -> Any:
    """The built-in instruction-file rules, imported when a test asks, so a tree without them still collects."""
    from embry0.services.instruction_files import DEFAULT_RULES

    return DEFAULT_RULES


class Clock:
    def __init__(self, now: datetime) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now


class Resp:
    def __init__(self, status_code: int, body: Any = None) -> None:
        self.status_code = status_code
        self._body = body

    def json(self) -> Any:
        if self._body is None:
            raise ValueError("no body")
        return self._body


class FakeForge:
    """GitHub's commit listing and tree API, as far as the audit reads them."""

    def __init__(self) -> None:
        self.repos: dict[str, tuple[str | None, dict[str, str]]] = {}
        #: Each repository's head commit's committer date, as GitHub's commit listing sends it.
        self.committed: dict[str, str | None] = {}
        self.calls: list[str] = []
        # True: every read gives the event loop a turn, as a real request does.
        self.yields = False
        self.in_flight = 0
        self.most_in_flight = 0

    def put(self, repo: str, head: str | None, files: dict[str, str], *, committed: str | None = LONG_AGO) -> None:
        """A repository whose default branch is at ``head``, a commit that landed at ``committed`` (None: the forge
        sends no date); None for one with no commit."""
        self.repos[repo] = (head, dict(files))
        self.committed[repo] = committed

    async def get(self, path: str, **kwargs: Any) -> Resp:
        self.calls.append(path)
        if self.yields:
            self.in_flight += 1
            self.most_in_flight = max(self.most_in_flight, self.in_flight)
            await asyncio.sleep(0)
            self.in_flight -= 1
        parts = path.split("/")
        repo = f"{parts[2]}/{parts[3]}"
        if repo not in self.repos:
            return Resp(404, {"message": "Not Found"})
        head, files = self.repos[repo]
        if head is None:
            return Resp(409, {"message": "Git Repository is empty."})
        if parts[4] == "commits":
            assert kwargs == {"params": {"per_page": 1}}, kwargs
            dated = self.committed[repo]
            commit = {"tree": {"sha": f"tree-{head}"}, **({"committer": {"date": dated}} if dated else {})}
            return Resp(200, [{"sha": head, "commit": commit}])
        assert parts[4:6] == ["git", "trees"] and parts[6] == f"tree-{head}", path
        assert kwargs == {"params": {"recursive": "1"}}, kwargs
        entries = [{"path": p, "type": "blob", "sha": s} for p, s in files.items()]
        return Resp(
            200, {"sha": f"tree-{head}", "truncated": False, "tree": [*entries, {"path": "src", "type": "tree"}]}
        )


class FakeOrgs:
    def __init__(self, *orgs: Organization) -> None:
        self.orgs = list(orgs)

    async def list_all(self, *, include_removed: bool = False) -> list[Organization]:
        return [o for o in self.orgs if include_removed or o.status != "removed"]


class FakeRegistry:
    def __init__(self, *rows: dict[str, Any]) -> None:
        self.rows = list(rows)

    async def list_all(self, include_inactive: bool = False) -> list[dict[str, Any]]:
        return sorted((r for r in self.rows if include_inactive or r["active"]), key=lambda r: r["repo"])


_LIVE = {"pending", "running", "awaiting_input", "paused"}


class FakeJobs:
    """The jobs table in memory: ``create`` as the repository takes it, ``newest_per_repo`` as it answers."""

    def __init__(self, clock: Clock) -> None:
        self.clock = clock
        self.rows: list[dict[str, Any]] = []
        # True: a create gives the event loop a turn before the row exists, as an INSERT does.
        self.yields = False
        self.summary_reads: list[list[str]] = []

    def add(self, repo: str, status: str, created: datetime, finished: datetime | None = None, **config: Any) -> None:
        self.rows.append(
            {
                "job_id": f"job-{len(self.rows) + 1}",
                "repo": repo,
                "status": status,
                "created_at": created,
                "finished_at": finished,
                "pipeline_template": TEMPLATE,
                "pipeline_config": config,
                "dispatched_by": None,
            }
        )

    async def create(self, **kw: Any) -> str:
        if self.yields:
            await asyncio.sleep(0)
        self.add(kw["repo"], "pending", self.clock(), **kw["pipeline_config"])
        self.rows[-1].update(dispatched_by=kw["dispatched_by"], task=kw["task"], created_with=kw)
        return str(self.rows[-1]["job_id"])

    async def newest_per_repo(
        self,
        repos: Collection[str],
        *,
        pipeline_template: str,
        dispatched_by: str | None = None,
        exclude_dispatched_by: Collection[str] = (),
        leader_agent: str | None = None,
    ) -> dict[str, dict[str, Any]]:
        out: dict[str, dict[str, Any]] = {}
        for repo in repos:
            mine = [
                r
                for r in self.rows
                if r["repo"] == repo
                and (
                    r["pipeline_template"] == pipeline_template
                    or (dispatched_by and r["dispatched_by"] == dispatched_by)
                    or (leader_agent and r.get("leader_agent") == leader_agent)
                )
                and (r["dispatched_by"] or "") not in exclude_dispatched_by
            ]
            if mine:
                newest = max(mine, key=lambda r: r["created_at"])
                out[repo] = {**newest, "live": any(r["status"] in _LIVE for r in mine)}
        return out

    async def recent_per_repo(
        self,
        repos: Collection[str],
        *,
        limit: int,
        pipeline_template: str,
        dispatched_by: str | None = None,
        exclude_dispatched_by: Collection[str] = (),
        leader_agent: str | None = None,
    ) -> dict[str, list[dict[str, Any]]]:
        self.recent_reads = [*getattr(self, "recent_reads", []), sorted(repos)]
        self.recent_excluded = [*getattr(self, "recent_excluded", []), sorted(exclude_dispatched_by)]
        out: dict[str, list[dict[str, Any]]] = {}
        for repo in repos:
            mine = [
                r
                for r in self.rows
                if r["repo"] == repo
                and (
                    r["pipeline_template"] == pipeline_template
                    or (dispatched_by and r["dispatched_by"] == dispatched_by)
                    or (leader_agent and r.get("leader_agent") == leader_agent)
                )
                and (r["dispatched_by"] or "") not in exclude_dispatched_by
            ]
            if mine:
                out[repo] = sorted(mine, key=lambda r: r["created_at"], reverse=True)[:limit]
        return out

    def finish(self, repo: str, status: str, when: datetime, report: str | None = None) -> None:
        row = next(r for r in reversed(self.rows) if r["repo"] == repo)
        row.update(status=status, finished_at=when, result_summary=report)

    def deliver(self, repo: str, status: str) -> None:
        """Merge sync's write once the newest job's pull request merged or closed: its finish time stays."""
        row = next(r for r in reversed(self.rows) if r["repo"] == repo)
        assert row["status"] == "completed", row["status"]
        row.update(status=status)

    async def result_summaries(self, job_ids: Collection[str]) -> dict[str, str | None]:
        self.summary_reads.append(sorted(job_ids))
        return {r["job_id"]: r.get("result_summary") for r in self.rows if r["job_id"] in job_ids}


class FakeExecutor:
    def __init__(self) -> None:
        self.submitted: list[tuple[str, dict[str, Any]]] = []

    def submit_job(self, job_id: str, **kw: Any) -> None:
        self.submitted.append((job_id, kw))


class FakeTemplates:
    def __init__(self, *names: str) -> None:
        self.names = list(names)

    async def list_all(self) -> list[dict[str, Any]]:
        return [{"id": f"pt-{i}", "name": name} for i, name in enumerate(self.names)]


@dataclass(frozen=True)
class Refusal:
    """The budget gate's answer as the loop reads it: a DispatchDecision that refused."""

    limit: str
    message: str


async def _deployment_budget(organizations: Any = ()) -> BudgetView:
    """The budget section with nothing written: every cap at its default. An organization's moved settings are
    read from its row, as production's policy reads them until its layer imported them."""
    return BudgetView(build_snapshot(CATALOG, [], token=(), log=False), moved=MOVED_SETTINGS)


def org(
    owner: str = "acme", days: Any = 7, *, forge: str = "github", status: str = "active", **settings: Any
) -> Organization:
    if days is not None:
        settings["context_audit_days"] = days
    return Organization(owner=owner, forge=forge, settings=settings, status=status)


def reg(repo: str, *, active: bool = True, forge: str = "github") -> dict[str, Any]:
    return {"repo": repo, "forge": forge, "active": active}


class World:
    """The loop over the fakes, its jobs started through the real start path."""

    def __init__(
        self,
        *orgs: Organization,
        repos: tuple[dict[str, Any], ...] = (),
        cap: int = 3,
        budget: float = 2.0,
        layers: dict[str, dict[str, Any]] | None = None,
        imported: frozenset[str] = frozenset(),
        templates: tuple[str, ...] = (TEMPLATE,),
        credential_error: Exception | None = None,
        rate_limit: int | None = None,
        settle_minutes: int = 0,
    ) -> None:
        self.clock = Clock(T0)
        self.settle_minutes = settle_minutes
        self.forge = FakeForge()
        self.jobs = FakeJobs(self.clock)
        self.executor = FakeExecutor()
        self.templates = FakeTemplates(*templates)
        self.attempts: list[str] = []
        self.credential_error = credential_error
        # The gate's per-actor hourly limit, counted over the job rows as the
        # real gate counts them; None lets every start through.
        self.rate_limit = rate_limit
        self.gate_asks = 0

        async def ask_gate() -> Refusal | None:
            self.gate_asks += 1
            if self.rate_limit is None:
                return None
            since = self.clock() - timedelta(hours=1)
            dispatched = sum(1 for r in self.jobs.rows if r["dispatched_by"] == ACTOR and r["created_at"] >= since)
            if dispatched < self.rate_limit:
                return None
            return Refusal(
                "rate_limit", f"{dispatched} job(s) dispatched in the last hour against a limit of {self.rate_limit}"
            )

        async def client_for(organization: Organization) -> FakeForge:
            if self.credential_error is not None:
                raise self.credential_error
            return self.forge

        async def start_job(context: RepoContext, budget_usd: float, open_pr: bool, **extra: Any) -> str:
            self.attempts.append(context.repo)
            return await start_context_audit_job(
                context,
                jobs=self.jobs,
                executor=self.executor,
                templates=self.templates,
                budget_usd=budget_usd,
                open_pr=open_pr,
                **extra,
            )

        # The settings document's budget section: the deployment's caps, and
        # each organization's layer over them, read as the loop reads them
        # (BudgetPolicy.view). An organization in `imported` had its moved
        # settings copied into its layer; any other still reads its own.
        self.cap, self.budget = cap, budget
        self.layers = dict(layers or {})
        self.imported = set(imported)
        # The budget's moved settings (#171) only: the context audit's own (#170) stay on the organization row
        # here, read as production reads them until a layer imported them, so `days` keeps its meaning.
        moved_paths = [f"{m.section}.{m.key}" for m in MOVED_SETTINGS if m.section == "budget"]

        async def budget_reader(organizations: Any = ()) -> BudgetView:
            deployment = {"context_audit_max_jobs_per_tick": self.cap, "context_audit_job_usd": self.budget}
            # A test not about settling reads a change as due at the next wake (context_audit.settle_minutes 0); the
            # settle's own tests ask for their wait.
            audit = {"settle_minutes": self.settle_minutes}
            data = {"budget": deployment, "context_audit": audit}
            rows = [{"scope": "deployment", "data": data, "generation": 1, "updated_at": None}]
            for owner in sorted(set(self.layers) | self.imported):
                ledger = moved_paths if owner in self.imported else []
                values = self.layers.get(owner, {})
                rows.append(
                    {
                        "scope": f"organization:{owner}",
                        "data": {"budget": values} if values else {},
                        "generation": 1,
                        "updated_at": None,
                        "bootstrapped_keys": ledger,
                    }
                )
            return BudgetView(build_snapshot(CATALOG, rows, token=(), log=False), moved=MOVED_SETTINGS)

        self.loop = ContextAuditLoop(
            organizations=FakeOrgs(*orgs),
            registry=FakeRegistry(*repos),
            jobs=self.jobs,
            client_for=client_for,
            start_job=start_job,
            ask_gate=ask_gate,
            budget=budget_reader,
            clock=self.clock,
        )

    def fp(self, repo: str) -> str:
        _head, files = self.forge.repos[repo]
        return fingerprint({p: s for p, s in files.items() if p.endswith(".md")})


# ---- the fingerprint ----


def test_the_fingerprint_is_sha256_over_sorted_path_tab_blob_lines() -> None:
    blobs = {"docs/AGENTS.md": "b2" * 20, "CLAUDE.md": "a1" * 20}
    expected = hashlib.sha256(f"CLAUDE.md\t{'a1' * 20}\ndocs/AGENTS.md\t{'b2' * 20}".encode()).hexdigest()
    assert fingerprint(blobs) == expected == "398e38729769e55fc47bcf3d7abafe7ad9930e9b4905facd4075c14904031058"
    assert fingerprint(dict(reversed(list(blobs.items())))) == expected, (
        "the order the forge lists files in is not read"
    )


@pytest.mark.parametrize(
    "changed",
    [
        {"docs/AGENTS.md": "b2" * 20, "CLAUDE.md": "c3" * 20},  # an edit
        {"docs/AGENTS.md": "b2" * 20, "AGENTS.md": "a1" * 20},  # a rename, same content
        {"docs/AGENTS.md": "b2" * 20},  # a removal
        {"docs/AGENTS.md": "b2" * 20, "CLAUDE.md": "a1" * 20, "HANDOFF.md": "d4" * 20},  # an addition
    ],
)
def test_the_fingerprint_changes_with_any_instruction_file(changed: dict[str, str]) -> None:
    assert fingerprint(changed) != fingerprint({"docs/AGENTS.md": "b2" * 20, "CLAUDE.md": "a1" * 20})


# ---- the due rule ----


def ctx(fp: str = FP, head: str = HEAD) -> RepoContext:
    return RepoContext(repo="acme/web", head_sha=head, files=("CLAUDE.md",), fingerprint=fp, rules=built_in_rules())


def done(days_ago: float, *, fp: str | None = FP, head: str | None = HEAD) -> Attempt:
    when = T0 - timedelta(days=days_ago)
    return Attempt(started_at=when - timedelta(minutes=10), finished_at=when, fingerprint=fp, head_sha=head)


def tried(days_ago: float, *, fp: str | None = FP, head: str | None = HEAD) -> Attempt:
    """An attempt that did not finish its work: no finish time counts. Not marked failed, it reads as a start
    refused before a job existed; a failed job's wait after a change is test_context_audit_failure_hold's."""
    return Attempt(started_at=T0 - timedelta(days=days_ago), fingerprint=fp, head_sha=head)


@pytest.mark.parametrize(
    ("newest", "current", "days", "live", "reason"),
    [
        (None, {}, 7, False, FIRST),
        (done(1), {"fp": "e" * 64}, 7, False, CHANGED),
        (done(1), {}, 7, False, CURRENT),
        (done(8), {"head": "2" * 40}, 7, False, AGED),
        (done(8), {}, 7, False, CURRENT),  # old, but nothing moved
        (done(6.9), {"head": "2" * 40}, 7, False, CURRENT),  # moved, but not old enough
        (done(7), {"head": "2" * 40}, 7, False, AGED),  # exactly the interval
        # A failed newest job is an attempt: anchored on its start, as rediscovery's refusals are.
        (tried(1), {}, 7, False, CURRENT),
        (tried(1), {"head": "2" * 40}, 7, False, CURRENT),
        (tried(7), {"head": "2" * 40}, 7, False, AGED),
        (tried(1), {"fp": "e" * 64}, 7, False, CHANGED),
        # A job a person started records no fingerprint: only its age is read.
        (done(1, fp=None, head=None), {}, 7, False, CURRENT),
        (done(8, fp=None, head=None), {}, 7, False, AGED),
        # Never due while one is pending, running, awaiting input or paused, whatever else holds.
        (None, {}, 7, True, LIVE),
        (done(30), {"fp": "e" * 64, "head": "2" * 40}, 7, True, LIVE),
        # The setting off says off before anything else.
        (None, {}, None, False, OFF),
        (done(30), {"fp": "e" * 64}, None, True, OFF),
    ],
)
# Each case names the reading it is read against by its fingerprint and head (ctx), built when the test runs.
def test_due_reason(newest: Attempt | None, current: dict[str, str], days: int | None, live: bool, reason: str) -> None:
    assert (
        due_reason(newest, ctx(**current), days=days, failure_retry_hours=6.0, settle_minutes=60, now=T0, live=live)
        == reason
    )


@pytest.mark.parametrize(
    ("newest", "current", "days", "live", "reason"),
    [
        # The setting off is not a reason by hand, and no interval applies then.
        (None, {}, None, False, FIRST),
        (done(1), {"fp": "e" * 64}, None, False, CHANGED),
        (done(400), {"head": "2" * 40}, None, False, CURRENT),
        (tried(400), {"head": "2" * 40}, None, False, CURRENT),
        (done(30), {"fp": "e" * 64}, None, True, LIVE),
        # The setting on, its interval holds by hand as on the schedule.
        (done(8), {"head": "2" * 40}, 7, False, AGED),
        (done(1), {}, 7, False, CURRENT),
    ],
)
def test_due_reason_by_hand(
    newest: Attempt | None, current: dict[str, str], days: int | None, live: bool, reason: str
) -> None:
    assert (
        due_reason(
            newest,
            ctx(**current),
            days=days,
            failure_retry_hours=6.0,
            settle_minutes=60,
            now=T0,
            live=live,
            by_hand=True,
        )
        == reason
    )


def test_an_attempt_reads_the_job_row_it_came_from() -> None:
    row = {
        "status": "completed",
        "created_at": (T0 - timedelta(hours=1)).replace(tzinfo=None),
        "finished_at": T0.isoformat(),
        "pipeline_config": {"context_fingerprint": FP, "head_sha": HEAD, "max_budget_usd": 2.0},
    }
    assert Attempt.from_job(row) == Attempt(T0 - timedelta(hours=1), T0, FP, HEAD)
    failed = {**row, "status": "failed", "error_code": "ERR_UPSTREAM_HTTP"}
    assert Attempt.from_job(failed) == Attempt(
        T0 - timedelta(hours=1), None, FP, HEAD, failed=True, error_code="ERR_UPSTREAM_HTTP"
    ), "only a completion finishes"
    bare = {"status": "running", "created_at": T0, "pipeline_config": None}
    assert Attempt.from_job(bare) == Attempt(T0)
    assert Attempt.from_job({"status": "pending"}) is None


@pytest.mark.parametrize("status", ["pr_merged", "pr_closed"])
def test_an_audit_whose_pull_request_merged_or_closed_finished_when_it_completed(status: str) -> None:
    """Merge sync moves a completed audit on as its pull request merges or closes (#217); it still did its work."""
    row = {
        "status": status,
        "created_at": T0 - timedelta(hours=1),
        "finished_at": T0,
        "pipeline_config": {"context_fingerprint": FP, "head_sha": HEAD},
    }
    assert Attempt.from_job(row) == Attempt(T0 - timedelta(hours=1), T0, FP, HEAD), (
        f"a {status} audit is aged from when it finished, not from when it started"
    )


# ---- reading the forge ----


@pytest.mark.asyncio
async def test_read_head_and_read_blobs_read_the_default_branch() -> None:
    forge = FakeForge()
    forge.put("acme/web", HEAD, {"CLAUDE.md": "a" * 40, "src/app.py": "b" * 40})
    head = await read_head(forge, "acme/web")
    assert head == (HEAD, f"tree-{HEAD}")
    assert await read_blobs(forge, "acme/web", head[1]) == {"CLAUDE.md": "a" * 40, "src/app.py": "b" * 40}


class Scripted:
    def __init__(self, *answers: Resp) -> None:
        self.answers = list(answers)

    async def get(self, path: str, **kwargs: Any) -> Resp:
        return self.answers.pop(0)


@pytest.mark.asyncio
async def test_an_empty_repository_has_no_head_and_a_refusal_is_an_error() -> None:
    assert await read_head(Scripted(Resp(409, {"message": "Git Repository is empty."})), "acme/new") is None
    assert await read_head(Scripted(Resp(200, [])), "acme/new") is None
    with pytest.raises(ForgeReadError, match="answered 404"):
        await read_head(Scripted(Resp(404, {"message": "Not Found"})), "acme/gone")
    with pytest.raises(ForgeReadError, match="no sha or tree"):
        await read_head(Scripted(Resp(200, [{"sha": HEAD}])), "acme/odd")


@pytest.mark.asyncio
async def test_a_truncated_tree_is_refused_rather_than_fingerprinted_in_part() -> None:
    truncated = Resp(200, {"tree": [{"path": "CLAUDE.md", "type": "blob", "sha": "a" * 40}], "truncated": True})
    with pytest.raises(ForgeReadError, match="larger than one read"):
        await read_blobs(Scripted(truncated), "acme/huge", "t")
    with pytest.raises(ForgeReadError, match="answered 403"):
        await read_blobs(Scripted(Resp(403, {"message": "rate limited"})), "acme/web", "t")


# ---- the loop ----


@pytest.mark.asyncio
async def test_a_tick_starts_jobs_for_due_repositories_only() -> None:
    world = World(
        org("acme"),
        org("off", days=None),
        org("paused", status="paused"),
        org("text", days="7"),  # what POST /orgs could have stored unvalidated: not a schedule
        repos=(
            reg("acme/fresh"),
            reg("acme/never"),
            reg("acme/edited"),
            reg("acme/running"),
            reg("acme/plain"),
            reg("acme/empty"),
            reg("acme/retired", active=False),
            reg("off/web"),
            reg("paused/web"),
            reg("text/web"),
        ),
    )
    for repo in ("acme/fresh", "acme/never", "acme/edited", "acme/running", "acme/retired"):
        world.forge.put(repo, HEAD, {"CLAUDE.md": "a" * 40, ".claude/skills/x/SKILL.md": "c" * 40})
    world.forge.put("acme/plain", HEAD, {"README.md": "a" * 40, "src/app.py": "b" * 40})  # no instruction file
    world.forge.put("acme/empty", None, {})  # no commit yet
    for repo in ("off/web", "paused/web", "text/web"):
        world.forge.put(repo, HEAD, {"CLAUDE.md": "a" * 40})
    world.jobs.add(
        "acme/fresh",
        "completed",
        T0 - timedelta(days=1),
        T0 - timedelta(days=1),
        context_fingerprint=world.fp("acme/fresh"),
        head_sha=HEAD,
    )
    world.jobs.add(
        "acme/edited",
        "completed",
        T0 - timedelta(days=1),
        T0 - timedelta(days=1),
        context_fingerprint="0" * 64,
        head_sha=HEAD,
    )
    world.jobs.add("acme/running", "running", T0 - timedelta(days=30), context_fingerprint="0" * 64, head_sha="0" * 40)

    assert await world.loop.tick() == ["acme/edited", "acme/never"]
    assert world.attempts == ["acme/edited", "acme/never"]
    assert "/repos/acme/empty/commits" in world.forge.calls
    assert not any(call.startswith("/repos/acme/empty/git") for call in world.forge.calls)
    assert not any(
        c.startswith(("/repos/off/", "/repos/paused/", "/repos/text/", "/repos/acme/retired"))
        for c in world.forge.calls
    )
    job_id, submitted = world.executor.submitted[-1]
    assert submitted["repo"] == "acme/never" and submitted["kind"] == "context_audit"
    assert "- .claude/skills/x/SKILL.md" in submitted["body"] and "- CLAUDE.md" in submitted["body"]


@pytest.mark.asyncio
async def test_the_cap_holds_per_owner_per_tick_and_the_rest_wait_for_the_next() -> None:
    repos = tuple(reg(f"acme/r{i}") for i in range(5)) + (reg("beta/web"),)
    world = World(org("acme"), org("beta"), repos=repos, cap=3)
    for row in repos:
        world.forge.put(row["repo"], HEAD, {"AGENTS.md": "a" * 40})
    assert await world.loop.tick() == ["acme/r0", "acme/r1", "acme/r2", "beta/web"], (
        "one owner reaching its cap does not hold back another"
    )
    world.clock.now = T0 + timedelta(minutes=15)
    assert await world.loop.tick() == ["acme/r3", "acme/r4"], "the started ones are live, the rest go"
    world.clock.now = T0 + timedelta(minutes=30)
    assert await world.loop.tick() == []


@pytest.mark.asyncio
async def test_an_owners_own_caps_take_the_place_of_the_deployments() -> None:
    """An organization's layer of the budget section sets its own caps (#171). Its old keys in
    organizations.settings are read until its layer imported them, and then no more."""
    repos = (
        reg("acme/a"),
        reg("acme/b"),
        reg("beta/a"),
        reg("beta/b"),
        reg("quiet/a"),
        reg("moved/a"),
        reg("waiting/a"),
        reg("waiting/b"),
    )
    world = World(
        org("acme"),
        org("beta"),
        org("quiet"),
        org("moved", context_audit_max_jobs_per_tick=0, context_audit_budget_usd=9.0),
        org("waiting", context_audit_max_jobs_per_tick=1, context_audit_budget_usd=0.5),
        repos=repos,
        cap=2,
        budget=2.0,
        layers={
            "acme": {"context_audit_max_jobs_per_tick": 1, "context_audit_job_usd": 7.5},
            "quiet": {"context_audit_max_jobs_per_tick": 0},
        },
        imported=frozenset({"moved"}),
    )
    for row in repos:
        world.forge.put(row["repo"], HEAD, {"CLAUDE.md": "a" * 40})
    assert await world.loop.tick() == ["acme/a", "beta/a", "beta/b", "moved/a", "waiting/a"], (
        "an organization whose layer imported its settings no longer reads its old 0; one not imported yet "
        "still reads its old 1"
    )
    assert not any(c.startswith("/repos/quiet/") for c in world.forge.calls), "an owner capped at 0 is not read"
    budgets = {row["repo"]: row["created_with"]["pipeline_config"]["max_budget_usd"] for row in world.jobs.rows}
    assert budgets == {"acme/a": 7.5, "beta/a": 2.0, "beta/b": 2.0, "moved/a": 2.0, "waiting/a": 0.5}
    world.clock.now = T0 + timedelta(minutes=15)
    assert await world.loop.tick() == ["acme/b", "waiting/b"], "past an owner's cap is the next tick"


@pytest.mark.asyncio
async def test_a_run_by_hand_reads_an_organizations_own_caps_until_its_layer_imported_them() -> None:
    """POST /orgs/{owner}/context-audit/run starts through ContextAuditLoop.run, which reads the caps with
    caps(org): an organization whose layer has not imported its settings reads them there too, as the tick
    does (#171)."""
    repos = (reg("waiting/a"), reg("waiting/b"))
    waiting = org("waiting", context_audit_max_jobs_per_tick=1, context_audit_budget_usd=0.5)
    world = World(waiting, repos=repos, cap=3, budget=2.0)
    for row in repos:
        world.forge.put(row["repo"], HEAD, {"CLAUDE.md": "a" * 40})
    result = await world.loop.run(waiting)
    assert ([s.repo for s in result.started], result.limit, result.budget_usd) == (["waiting/a"], 1, 0.5), (
        "a run by hand reads the organization's own 1 job and $0.50 until its layer imported them, not the "
        "deployment's 3 and $2"
    )
    assert {row["created_with"]["pipeline_config"]["max_budget_usd"] for row in world.jobs.rows} == {0.5}


@pytest.mark.asyncio
async def test_a_cap_changed_in_the_document_holds_from_the_next_tick() -> None:
    """The caps are read at the top of every tick: a change needs no restart."""
    repos = tuple(reg(f"acme/r{i}") for i in range(3))
    world = World(org("acme"), repos=repos, cap=1, budget=2.0)
    for row in repos:
        world.forge.put(row["repo"], HEAD, {"AGENTS.md": "a" * 40})
    assert await world.loop.tick() == ["acme/r0"]
    world.layers["acme"] = {"context_audit_max_jobs_per_tick": 2, "context_audit_job_usd": 3.25}
    world.clock.now = T0 + timedelta(minutes=15)
    assert await world.loop.tick() == ["acme/r1", "acme/r2"]
    budgets = {row["repo"]: row["created_with"]["pipeline_config"]["max_budget_usd"] for row in world.jobs.rows}
    assert budgets == {"acme/r0": 2.0, "acme/r1": 3.25, "acme/r2": 3.25}


@pytest.mark.asyncio
async def test_a_cap_of_zero_starts_nothing_and_reads_nothing() -> None:
    world = World(org("acme"), repos=(reg("acme/web"),), cap=0)
    world.forge.put("acme/web", HEAD, {"CLAUDE.md": "a" * 40})
    assert await world.loop.tick() == []
    assert world.forge.calls == []


@pytest.mark.asyncio
async def test_a_repository_is_never_audited_twice_at_once_and_waits_its_interval() -> None:
    world = World(org("acme", days=7), repos=(reg("acme/web"),))
    world.forge.put("acme/web", HEAD, {"CLAUDE.md": "a" * 40})
    assert await world.loop.tick() == ["acme/web"]
    world.clock.now = T0 + timedelta(minutes=15)
    assert await world.loop.tick() == [], "a job in progress is never joined by a second"
    world.jobs.finish("acme/web", "completed", T0 + timedelta(hours=1))
    world.forge.put("acme/web", "2" * 40, {"CLAUDE.md": "a" * 40, "src/app.py": "b" * 40})
    world.clock.now = T0 + timedelta(days=7, minutes=59)
    assert await world.loop.tick() == [], "the code moved, but the audit is not an interval old"
    world.clock.now = T0 + timedelta(days=7, hours=1)
    assert await world.loop.tick() == ["acme/web"], "an interval after it finished, with the branch moved"


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["pr_merged", "pr_closed"])
async def test_an_audit_whose_pull_request_merged_waits_its_interval_from_when_it_finished(status: str) -> None:
    """#217: the next audit is due a full interval after the merged (or closed) one finished, not after it started."""
    world = World(org("acme", days=7), repos=(reg("acme/web"),))
    world.forge.put("acme/web", HEAD, {"CLAUDE.md": "a" * 40})
    assert await world.loop.tick() == ["acme/web"]
    world.jobs.finish("acme/web", "completed", T0 + timedelta(hours=1), "Stale: 2\nFiles: 1\n")
    world.clock.now = T0 + timedelta(days=1)
    world.jobs.deliver("acme/web", status)
    world.forge.put("acme/web", "2" * 40, {"CLAUDE.md": "a" * 40, "src/app.py": "b" * 40})
    world.clock.now = T0 + timedelta(days=7, minutes=30)
    assert await world.loop.tick() == [], (
        f"the {status} audit finished an hour after it started: it is not an interval old yet"
    )
    world.clock.now = T0 + timedelta(days=7, hours=1)
    assert await world.loop.tick() == ["acme/web"], "an interval after it finished, with the branch moved"


@pytest.mark.asyncio
async def test_an_edited_instruction_file_is_due_at_once() -> None:
    world = World(org("acme", days=30), repos=(reg("acme/web"),))
    world.forge.put("acme/web", HEAD, {"CLAUDE.md": "a" * 40})
    assert await world.loop.tick() == ["acme/web"]
    world.jobs.finish("acme/web", "completed", T0 + timedelta(minutes=20))
    world.clock.now = T0 + timedelta(hours=1)
    world.forge.put("acme/web", "2" * 40, {"CLAUDE.md": "a" * 40, "src/app.py": "b" * 40})
    assert await world.loop.tick() == [], "a commit that touched no instruction file changes nothing"
    world.forge.put("acme/web", "3" * 40, {"CLAUDE.md": "e" * 40, "src/app.py": "b" * 40})
    assert await world.loop.tick() == ["acme/web"]
    created = world.jobs.rows[-1]["created_with"]
    assert created["pipeline_config"]["head_sha"] == "3" * 40


@pytest.mark.asyncio
async def test_a_failed_audit_waits_a_full_interval_from_its_start() -> None:
    world = World(org("acme", days=7), repos=(reg("acme/web"),))
    world.forge.put("acme/web", HEAD, {"CLAUDE.md": "a" * 40})
    assert await world.loop.tick() == ["acme/web"]
    world.jobs.finish("acme/web", "failed", T0 + timedelta(minutes=2))
    world.forge.put("acme/web", "2" * 40, {"CLAUDE.md": "a" * 40, "src/app.py": "b" * 40})
    for minutes in (15, 30, 45, 60 * 24):
        world.clock.now = T0 + timedelta(minutes=minutes)
        assert await world.loop.tick() == [], "no retry storm"
    world.clock.now = T0 + timedelta(days=7)
    assert await world.loop.tick() == ["acme/web"]


@pytest.mark.asyncio
async def test_a_missing_template_refuses_the_start_cleanly_and_once_per_interval() -> None:
    """The other half of the feature, the template, may not be there yet: the
    start is refused before any job row exists, the loop goes on with the
    next repository, and the refusal is remembered as an attempt."""
    world = World(org("acme", days=7), repos=(reg("acme/a"), reg("acme/b")), templates=("analysis-default",))
    for repo in ("acme/a", "acme/b"):
        world.forge.put(repo, HEAD, {"CLAUDE.md": "a" * 40})
    for minutes in (0, 15, 30):
        world.clock.now = T0 + timedelta(minutes=minutes)
        assert await world.loop.tick() == []
    assert world.attempts == ["acme/a", "acme/b"], "one attempt each, not one per tick"
    assert world.jobs.rows == [] and world.executor.submitted == [], "a refused start leaves no job"
    survey = await world.loop.survey(org("acme", days=7))
    assert [(s.context.repo, s.reason, s.refused_at) for s in survey.repos] == [
        ("acme/a", CURRENT, T0),
        ("acme/b", CURRENT, T0),
    ]
    world.templates.names.append(TEMPLATE)  # the template ships
    world.clock.now = T0 + timedelta(hours=1)
    world.forge.put("acme/b", "2" * 40, {"CLAUDE.md": "e" * 40})
    assert await world.loop.tick() == ["acme/b"], "a change to the files is due at once, refusal or not"
    world.clock.now = T0 + timedelta(days=7)
    world.forge.put("acme/a", "2" * 40, {"CLAUDE.md": "a" * 40})
    assert await world.loop.tick() == ["acme/a"], "and the rest one interval after the refusal"


@pytest.mark.asyncio
async def test_the_gate_is_asked_before_each_start_and_its_refusal_ends_the_tick_with_no_attempt() -> None:
    """The actor's hourly rate limit (5 on a default deployment) is below what
    a tick may start. A start past it must not become a failed job that
    anchors its repository: then a repository whose files never change would
    never get its first audit. The gate is asked first, its refusal writes
    nothing, and the repositories the tick did not reach stay due."""
    names = [f"acme/r{i}" for i in range(5)]
    world = World(org("acme", days=7), repos=tuple(reg(n) for n in names), cap=5, rate_limit=2)
    for name in names:
        world.forge.put(name, HEAD, {"CLAUDE.md": "a" * 40})
    with capture_logs() as logs:
        assert await world.loop.tick() == names[:2], "the gate let two through"
    assert world.attempts == names[:2], "no start past the refusal reaches the job store"
    assert len(world.jobs.rows) == 2, "a refused start writes no job row"
    assert world.gate_asks == 3, "one ask per start, and the tick stops at the refusal"
    refusals = [e for e in logs if e["event"] == "context_audit_gate_refused"]
    assert [(e["repo"], e["limit"]) for e in refusals] == [("acme/r2", "rate_limit")], logs
    survey = await world.loop.survey(org("acme", days=7))
    left = [(s.context.repo, s.reason, s.refused_at) for s in survey.repos if s.context.repo in names[2:]]
    assert left == [(n, FIRST, None) for n in names[2:]], "a gate refusal is no attempt"

    world.clock.now = T0 + timedelta(minutes=61)  # the hour the limit counts has passed
    assert await world.loop.tick() == names[2:4], "the next tick starts where the last one stopped"


@pytest.mark.asyncio
async def test_a_gate_refusal_ends_the_tick_for_every_owner() -> None:
    """The gate's limits are the deployment's, not one owner's: once it
    refuses, asking again for the next owner would only be refused again."""
    world = World(org("acme"), org("zeta"), repos=(reg("acme/web"), reg("zeta/api")), rate_limit=0)
    world.forge.put("acme/web", HEAD, {"CLAUDE.md": "a" * 40})
    world.forge.put("zeta/api", HEAD, {"CLAUDE.md": "b" * 40})
    assert await world.loop.tick() == []
    assert world.attempts == [] and world.jobs.rows == [], "nothing is written while the gate refuses"
    assert world.gate_asks == 1
    assert not any("/zeta/" in call for call in world.forge.calls), "the next owner is not even read"


@pytest.mark.asyncio
async def test_one_owner_or_repository_failing_does_not_stop_the_others() -> None:
    world = World(
        org("acme"),
        org("lab", forge="gitlab"),
        org("zeta"),
        repos=(reg("acme/gone"), reg("acme/web"), reg("lab/web", forge="gitlab"), reg("zeta/web")),
    )
    world.forge.put("acme/web", HEAD, {"CLAUDE.md": "a" * 40})
    world.forge.put("zeta/web", HEAD, {"CLAUDE.md": "a" * 40})
    assert await world.loop.tick() == ["acme/web", "zeta/web"], "acme/gone answers 404, the GitLab owner is skipped"
    assert not any(c.startswith("/repos/lab/") for c in world.forge.calls)
    survey = await world.loop.survey(org("acme"))
    assert survey.unread == (("acme/gone", "reading the newest commit answered 404"),)


@pytest.mark.asyncio
async def test_an_owner_whose_credential_cannot_be_resolved_is_skipped() -> None:
    world = World(
        org("acme"),
        repos=(reg("acme/web"),),
        credential_error=HTTPException(status_code=422, detail="no github credential for acme"),
    )
    world.forge.put("acme/web", HEAD, {"CLAUDE.md": "a" * 40})
    assert await world.loop.tick() == []
    world.credential_error = None  # a person bound a working credential
    assert await world.loop.tick() == ["acme/web"]


@pytest.mark.asyncio
async def test_a_standing_problem_is_one_log_line_not_one_per_tick() -> None:
    world = World(
        org("acme"),
        repos=(reg("acme/gone"), reg("acme/web")),
        credential_error=HTTPException(status_code=422, detail="no github credential for acme"),
    )
    world.forge.put("acme/web", HEAD, {"CLAUDE.md": "a" * 40})
    with capture_logs() as logs:
        for _ in range(3):
            await world.loop.tick()
        world.credential_error = HTTPException(status_code=422, detail="credential cred-1 is disabled")
        await world.loop.tick()
        world.credential_error = None
        for _ in range(3):
            await world.loop.tick()
        world.forge.put("acme/gone", None, {})  # it answers again, with no commit
        await world.loop.tick()
        del world.forge.repos["acme/gone"]
        await world.loop.tick()
    owner = [e["detail"] for e in logs if e["event"] == "context_audit_owner_skipped"]
    assert owner == ["no github credential for acme", "credential cred-1 is disabled"]
    unread = [e["repo"] for e in logs if e["event"] == "context_audit_repo_unread"]
    assert unread == ["acme/gone", "acme/gone"], "logged once, and again after it recovered and failed anew"


@pytest.mark.asyncio
async def test_a_head_that_did_not_move_is_not_read_again() -> None:
    world = World(org("acme"), repos=(reg("acme/web"),))
    world.forge.put("acme/web", HEAD, {"CLAUDE.md": "a" * 40})
    await world.loop.tick()
    world.clock.now = T0 + timedelta(minutes=15)
    await world.loop.tick()
    assert world.forge.calls == [
        "/repos/acme/web/commits",
        f"/repos/acme/web/git/trees/tree-{HEAD}",
        "/repos/acme/web/commits",
    ]


@pytest.mark.asyncio
async def test_the_survey_says_per_repository_what_the_read_endpoint_shows() -> None:
    world = World(org("acme", days=None), repos=(reg("acme/web"), reg("acme/plain")))
    world.forge.put("acme/web", HEAD, {"CLAUDE.md": "a" * 40, "docs/HANDOFF.md": "b" * 40})
    world.forge.put("acme/plain", HEAD, {"README.md": "a" * 40})
    world.jobs.add(
        "acme/web", "completed", T0 - timedelta(days=2), T0 - timedelta(days=2), context_fingerprint="0" * 64
    )
    survey = (await world.loop.survey(org("acme", days=None))).to_dict()
    assert survey == {
        "owner": "acme",
        "context_audit_days": None,
        "read_at": T0.isoformat(),
        "template": TEMPLATE,
        "repos": [
            {
                "repo": "acme/web",
                "files": 2,
                "fingerprint": fingerprint({"CLAUDE.md": "a" * 40, "docs/HANDOFF.md": "b" * 40}),
                "head_sha": HEAD,
                "newest_job": {
                    "job_id": "job-1",
                    "status": "completed",
                    "created_at": (T0 - timedelta(days=2)).isoformat(),
                    "finished_at": (T0 - timedelta(days=2)).isoformat(),
                    "total_cost_usd": None,
                    "error_code": None,
                    "pr_url": None,
                    "stale": None,
                    "files_read": None,
                },
                "refused_at": None,
                "due": False,
                "reason": OFF,
                "days": None,
                "held_until": None,
                "settles_at": None,
            }
        ],
        "unread": [],
        "deferred": [],
    }
    with pytest.raises(context_audit.UnsupportedForge):
        await world.loop.survey(org("lab", forge="gitlab"))


def test_report_counts_reads_the_two_lines_the_report_starts_with() -> None:
    report = "I'll audit the steering files first.\n\nStale: 16\nFiles: 6\n\n## Findings\n| a | b |\n"
    assert report_counts(report) == (16, 6)
    assert report_counts("Stale: 0\nFiles: 0\n") == (0, 0)
    assert report_counts("Stale: 2\n## Findings\nStale: 9\n") == (2, None), "the first line of its form counts"
    # A report cut short loses its start: the counts are unknown, not zero.
    assert report_counts("@@ -1,2 +1,2 @@\n-old\n+new\n") == (None, None)
    assert report_counts("the Stale: 4 in prose\nFiles: 1 of 2") == (None, None), "only a line of its own"
    assert report_counts(None) == (None, None) and report_counts("") == (None, None)


@pytest.mark.asyncio
async def test_a_survey_without_refresh_serves_the_last_reading_with_the_jobs_as_they_are_now() -> None:
    """The read endpoint's answer must not take a forge read per repository
    (seconds per dozen): the schedule's last reading is served, the jobs are
    read fresh, and read_at says how old the reading is."""
    world = World(org("acme", days=7), repos=(reg("acme/web"), reg("acme/api")))
    world.forge.put("acme/web", HEAD, {"CLAUDE.md": "a" * 40})
    world.forge.put("acme/api", HEAD, {"AGENTS.md": "b" * 40})
    assert await world.loop.tick() == ["acme/api", "acme/web"]
    reads = len(world.forge.calls)

    world.clock.now = T0 + timedelta(minutes=10)
    world.jobs.finish("acme/web", "completed", world.clock.now, "Stale: 4\nFiles: 1\n")
    world.forge.put("acme/web", "2" * 40, {"CLAUDE.md": "c" * 40})  # pushed since: not seen without refresh
    cached = await world.loop.survey(org("acme", days=7), refresh=False, reports=True)
    assert len(world.forge.calls) == reads, "no forge read"
    assert cached.read_at == T0
    web = next(s for s in cached.repos if s.context.repo == "acme/web")
    assert web.context.head_sha == HEAD and web.reason == CURRENT, "the reading is the last one"
    assert web.report == (4, 1), "the job finished since, and its report's counts are read"
    assert web.to_dict()["newest_job"]["stale"] == 4 and web.to_dict()["newest_job"]["files_read"] == 1
    api = next(s for s in cached.repos if s.context.repo == "acme/api")
    assert api.reason == LIVE and api.report is None, "a job still running has no report"
    assert world.jobs.summary_reads == [["job-2"]], "only completed newest jobs' reports are read"

    world.loop._registry.rows.append(reg("acme/new"))
    world.forge.put("acme/new", HEAD, {"CLAUDE.md": "d" * 40})
    mixed = await world.loop.survey(org("acme", days=7), refresh=False)
    assert [c for c in world.forge.calls[reads:] if "/acme/new/" not in c] == [], "only the unread one is read"
    assert {s.context.repo for s in mixed.repos} == {"acme/api", "acme/new", "acme/web"}

    fresh = await world.loop.survey(org("acme", days=7))
    assert fresh.read_at == world.clock.now
    assert next(s for s in fresh.repos if s.context.repo == "acme/web").reason == CHANGED


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["pr_merged", "pr_closed"])
async def test_a_survey_keeps_the_counts_of_an_audit_whose_pull_request_merged(status: str) -> None:
    """#217: once the newest audit's pull request merges or closes, its row still shows what that audit counted."""
    world = World(org("acme", days=7), repos=(reg("acme/web"),))
    world.forge.put("acme/web", HEAD, {"CLAUDE.md": "a" * 40})
    assert await world.loop.tick() == ["acme/web"]
    world.jobs.finish("acme/web", "completed", T0 + timedelta(minutes=10), "Stale: 4\nFiles: 2\n")
    world.jobs.deliver("acme/web", status)
    survey = await world.loop.survey(org("acme", days=7), refresh=False, reports=True)
    newest = survey.repos[0].to_dict()["newest_job"]
    assert newest["status"] == status
    assert (newest["stale"], newest["files_read"]) == (4, 2), (
        f"a {status} audit's row shows its counts, not {(newest['stale'], newest['files_read'])}"
    )
    assert world.jobs.summary_reads == [["job-1"]], "its report is read"


@pytest.mark.asyncio
async def test_the_forge_is_read_a_handful_of_repositories_at_a_time_in_registry_order() -> None:
    names = [f"acme/r{i:02}" for i in range(20)]
    world = World(org("acme", days=7), repos=tuple(reg(n) for n in names))
    world.forge.yields = True
    for name in names:
        world.forge.put(name, HEAD, {"CLAUDE.md": "a" * 40} if name != "acme/r07" else {"README.md": "a" * 40})
    del world.forge.repos["acme/r11"]  # the forge answers 404 for this one
    survey = await world.loop.survey(org("acme", days=7))
    from embry0.settings.sections.context_audit import CONTEXT_AUDIT

    assert 1 < world.forge.most_in_flight <= CONTEXT_AUDIT.defaults().read_concurrency, world.forge.most_in_flight
    assert [s.context.repo for s in survey.repos] == [n for n in names if n not in ("acme/r07", "acme/r11")]
    assert [repo for repo, _detail in survey.unread] == ["acme/r11"]


@pytest.mark.asyncio
async def test_an_organization_that_turned_pull_requests_on_gets_them_on_every_start() -> None:
    """ADR 0022: the schedule's starts and a start by hand both carry the
    owner's choice into the job, where the output step reads it."""
    world = World(
        org("acme", days=7, context_audit_open_prs=True), org("zeta", days=7), repos=(reg("acme/web"), reg("zeta/api"))
    )
    world.forge.put("acme/web", HEAD, {"CLAUDE.md": "a" * 40})
    world.forge.put("zeta/api", HEAD, {"CLAUDE.md": "b" * 40})
    assert await world.loop.tick() == ["acme/web", "zeta/api"]
    chosen = {row["repo"]: row["pipeline_config"]["open_pr"] for row in world.jobs.rows}
    assert chosen == {"acme/web": True, "zeta/api": False}, "each organization's own choice; off unless turned on"
    world.forge.put("acme/web", "2" * 40, {"CLAUDE.md": "c" * 40})
    world.jobs.finish("acme/web", "completed", T0)
    run = await world.loop.run(org("acme", days=7, context_audit_open_prs=True), repo="acme/web")
    assert [s.repo for s in run.started] == ["acme/web"] and world.jobs.rows[-1]["pipeline_config"]["open_pr"] is True


# ---- starting a job ----


@pytest.mark.asyncio
async def test_a_job_starts_on_the_template_with_a_hard_budget_and_its_reading(monkeypatch: pytest.MonkeyPatch) -> None:
    audits: list[tuple[str, str, dict[str, Any]]] = []

    async def record(_db: Any, action: str, **kw: Any) -> None:
        audits.append((action, kw["actor"], kw["details"]))

    monkeypatch.setattr(context_audit, "emit_audit", record)
    jobs, executor = FakeJobs(Clock(T0)), FakeExecutor()
    context = RepoContext(
        repo="acme/web", head_sha=HEAD, files=("AGENTS.md", "CLAUDE.md"), fingerprint=FP, rules=built_in_rules()
    )
    job_id = await start_context_audit_job(
        context, jobs=jobs, executor=executor, templates=FakeTemplates(TEMPLATE), budget_usd=1.5
    )
    created = jobs.rows[0]["created_with"]
    assert created["repo"] == "acme/web" and created["pipeline_template"] == TEMPLATE == "context-audit"
    assert created["context"] == {"type": "git", "repo": "acme/web"}
    assert created["dispatched_by"] == ACTOR == "embry0:context-audit"
    assert created["pipeline_config"] == {
        "max_budget_usd": 1.5,
        "budget_overrun_mode": "hard",
        "context_fingerprint": FP,
        "head_sha": HEAD,
        "actor": ACTOR,
        "open_pr": False,
    }
    assert audits == [("job_created", ACTOR, {"job_id": job_id, "repo": "acme/web", "pipeline_template": TEMPLATE})]
    assert executor.submitted == [
        (
            job_id,
            {
                "repo": "acme/web",
                "title": created["task"].splitlines()[0],
                "body": created["task"],
                "kind": "context_audit",
            },
        )
    ]


@pytest.mark.asyncio
async def test_a_finding_s_fix_job_carries_its_task_and_never_anchors_the_schedule(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#222: a fix an owner asked for names its one claim, and it is no audit. Once it completes,
    the audit before it is still the due rule's anchor and the survey's newest job, so the fix
    job's fingerprint, which names the proposal and no files, never makes the repository due."""

    async def record(_db: Any, action: str, **kw: Any) -> None:
        return None

    monkeypatch.setattr(context_audit, "emit_audit", record)
    world = World(org("acme", days=7), repos=(reg("acme/web"),))
    world.forge.put("acme/web", HEAD, {"CLAUDE.md": "a" * 40})
    assert await world.loop.tick() == ["acme/web"]
    world.jobs.finish("acme/web", "completed", T0 + timedelta(hours=1), "Stale: 2\nFiles: 1\n")
    audit = world.jobs.rows[-1]["job_id"]

    # A day later an owner accepts one of its findings: the proposals route's start.
    world.clock.now = T0 + timedelta(days=1)
    await start_context_audit_job(
        RepoContext("acme/web", HEAD, ("CLAUDE.md",), f"{FIX_BY}:finding:0000000000000001", rules=built_in_rules()),
        jobs=world.jobs,
        executor=world.executor,
        templates=world.templates,
        budget_usd=1.0,
        open_pr=True,
        task="Fix one outdated claim",
        dispatched_by=FIX_BY,
    )
    created = world.jobs.rows[-1]["created_with"]
    assert created["task"].startswith("Fix one outdated claim\n\n## How to run this audit\n"), (
        "its task, then the command"
    )
    assert created["dispatched_by"] == FIX_BY
    assert created["pipeline_config"]["actor"] == FIX_BY and created["pipeline_config"]["open_pr"] is True
    world.jobs.finish("acme/web", "completed", T0 + timedelta(days=1, minutes=10), "Stale: 1\nFiles: 1\n")

    world.clock.now = T0 + timedelta(days=2)
    state = (await world.loop.survey(org("acme", days=7), refresh=False)).repos[0]
    newest = (state.newest_job or {}).get("job_id")
    assert newest == audit, f"the completed fix job {newest} is the anchor, not the audit {audit}"
    assert state.reason == CURRENT, f"a completed fix job makes the repository {state.reason}"
    assert await world.loop.tick() == [], "a completed fix job makes the repository due early"


@pytest.mark.asyncio
async def test_a_running_fix_job_holds_a_due_repository_and_never_becomes_its_anchor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#222: while a finding's fix job runs, no audit starts beside it to open a pull request on the
    same files; once it completes, the repository is aged from the audit before it, not from the fix."""

    async def record(_db: Any, action: str, **kw: Any) -> None:
        return None

    monkeypatch.setattr(context_audit, "emit_audit", record)
    world = World(org("acme", days=7), repos=(reg("acme/web"),))
    world.forge.put("acme/web", HEAD, {"CLAUDE.md": "a" * 40})
    assert await world.loop.tick() == ["acme/web"]
    world.jobs.finish("acme/web", "completed", T0 + timedelta(hours=1), "Stale: 2\nFiles: 1\n")
    audit = world.jobs.rows[-1]["job_id"]
    # Eight days on the audit is an interval old and the branch moved: the repository is due.
    world.clock.now = T0 + timedelta(days=8)
    world.forge.put("acme/web", "2" * 40, {"CLAUDE.md": "a" * 40, "src/app.py": "b" * 40})
    await start_context_audit_job(
        RepoContext("acme/web", "2" * 40, ("CLAUDE.md",), f"{FIX_BY}:finding:0000000000000001", rules=built_in_rules()),
        jobs=world.jobs,
        executor=world.executor,
        templates=world.templates,
        budget_usd=1.0,
        open_pr=True,
        task="Fix one outdated claim",
        dispatched_by=FIX_BY,
    )

    state = (await world.loop.survey(org("acme", days=7))).repos[0]
    assert state.reason == LIVE, f"a running fix job leaves the repository {state.reason}, so an audit starts beside it"
    assert (state.newest_job or {}).get("job_id") == audit, "a running fix job is not the newest audit"
    assert await world.loop.tick() == [], "an audit started beside a running fix job"
    run = await world.loop.run(org("acme", days=7), repo="acme/web", force=True)
    assert run.started == () and [(s.repo, s.reason) for s in run.skipped] == [("acme/web", LIVE)], (
        "a start by hand, forced or not, never joins a running fix job"
    )

    world.jobs.finish("acme/web", "completed", T0 + timedelta(days=8, minutes=10), "Stale: 1\nFiles: 1\n")
    state = (await world.loop.survey(org("acme", days=7), refresh=False)).repos[0]
    newest = (state.newest_job or {}).get("job_id")
    assert (newest, state.reason) == (audit, AGED), (
        f"once the fix job completed the repository reads {(newest, state.reason)}, not the audit {audit} aged"
    )
    assert await world.loop.tick() == ["acme/web"]


@pytest.mark.asyncio
@pytest.mark.requires_postgres
async def test_the_jobs_table_s_read_never_anchors_on_a_fix_job_and_a_running_one_holds(
    db_with_migrations: Any,
) -> None:
    """#222 over the real query: a fix job newer than the audit, finished or still running, is never
    the repository's newest audit; while it runs it holds the repository, as any context-audit job does."""
    from embry0.storage.repositories.jobs import JobsRepository

    db = db_with_migrations
    jobs = JobsRepository(db)
    forge = FakeForge()
    files = {"CLAUDE.md": "a" * 40}
    audits: dict[str, str] = {}

    async def job(repo: str, by: str, status: str, hours_ago: int, fp: str) -> str:
        job_id = await jobs.create(
            repo=repo,
            task="t",
            pipeline_template=TEMPLATE,
            pipeline_config={"context_fingerprint": fp, "head_sha": HEAD},
            dispatched_by=by,
        )
        await db.execute(
            "UPDATE jobs SET status = $2, created_at = NOW() - make_interval(hours => $3),"
            " finished_at = CASE WHEN $2 = 'running' THEN NULL ELSE NOW() - make_interval(hours => $3) END"
            " WHERE job_id = $1",
            job_id,
            status,
            hours_ago,
        )
        return job_id

    for repo, fix_status in (("acme/fixed", "completed"), ("acme/fixing", "running")):
        forge.put(repo, HEAD, files)
        audits[repo] = await job(repo, ACTOR, "completed", 48, fingerprint(files))
        await job(repo, FIX_BY, fix_status, 24, f"{FIX_BY}:finding:0000000000000001")
    # A fix job is running where no audit finished yet (one started by hand, say, then deleted).
    forge.put("acme/fix-only", HEAD, files)
    await job("acme/fix-only", FIX_BY, "running", 1, f"{FIX_BY}:finding:0000000000000002")

    attempts: list[str] = []

    async def start_job(context: RepoContext, budget_usd: float, open_pr: bool) -> str:
        attempts.append(context.repo)
        return f"job-{len(attempts)}"

    async def client_for(_org: Organization) -> FakeForge:
        return forge

    async def ask_gate() -> None:
        return None

    loop = ContextAuditLoop(
        organizations=FakeOrgs(org("acme", days=7)),
        registry=FakeRegistry(reg("acme/fixed"), reg("acme/fixing"), reg("acme/fix-only")),
        jobs=jobs,
        client_for=client_for,
        start_job=start_job,
        ask_gate=ask_gate,
        budget=_deployment_budget,
    )
    survey = await loop.survey(org("acme", days=7))
    read = {s.context.repo: ((s.newest_job or {}).get("job_id"), s.reason) for s in survey.repos}
    expected = {
        "acme/fixed": (audits["acme/fixed"], CURRENT),
        "acme/fixing": (audits["acme/fixing"], LIVE),
        "acme/fix-only": (None, LIVE),
    }
    assert read == expected, (
        f"a fix job is read as the newest audit, or a running one does not hold its repository: {read}"
    )
    assert await loop.tick() == [] and attempts == [], f"a fix job made {attempts} due"


@pytest.mark.asyncio
async def test_a_run_by_hand_carries_the_model_and_key_chosen_for_it(monkeypatch: pytest.MonkeyPatch) -> None:
    """Run with (spec 2026-10-25): the choice rides on the job's pipeline_config, beside the audit's own keys."""
    from embry0.services.run_with import RunWith, pins_of

    async def record(_db: Any, action: str, **kw: Any) -> None:
        return None

    monkeypatch.setattr(context_audit, "emit_audit", record)
    jobs = FakeJobs(Clock(T0))
    chosen = RunWith(model="claude-sonnet-5", credential_id="cred-1", provider="anthropic", credential_label="k")
    await start_context_audit_job(
        ctx(), jobs=jobs, executor=FakeExecutor(), templates=FakeTemplates(TEMPLATE), budget_usd=1.0, run_with=chosen
    )
    config = jobs.rows[0]["created_with"]["pipeline_config"]
    assert config["agent_models_override"] == {"*": "claude-sonnet-5"} and pins_of(config) == {"anthropic": "cred-1"}
    assert config["budget_overrun_mode"] == "hard", "the audit's own keys stay"


@pytest.mark.asyncio
async def test_a_scheduled_audit_prefers_the_local_model_and_a_person_s_choice_wins(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """CONTEXT_AUDIT_LOCAL_MODEL: a preference the job carries, never a pin over Run with."""
    from embry0.services.run_with import RunWith

    async def record(_db: Any, action: str, **kw: Any) -> None:
        return None

    monkeypatch.setattr(context_audit, "emit_audit", record)
    jobs = FakeJobs(Clock(T0))
    local = "custom/qwen3-27b"
    await start_context_audit_job(
        ctx(),
        jobs=jobs,
        executor=FakeExecutor(),
        templates=FakeTemplates(TEMPLATE),
        budget_usd=1.0,
        local_first_model=local,
    )
    config = jobs.rows[0]["created_with"]["pipeline_config"]
    assert config["local_first_model"] == local and "agent_models_override" not in config
    assert config["budget_overrun_mode"] == "hard", "the audit's own keys stay"

    chosen = RunWith(model="claude-sonnet-5", credential_id="cred-1", provider="anthropic", credential_label="k")
    await start_context_audit_job(
        ctx(),
        jobs=jobs,
        executor=FakeExecutor(),
        templates=FakeTemplates(TEMPLATE),
        budget_usd=1.0,
        run_with=chosen,
        local_first_model=local,
    )
    config = jobs.rows[1]["created_with"]["pipeline_config"]
    assert "local_first_model" not in config and config["agent_models_override"] == {"*": "claude-sonnet-5"}

    await start_context_audit_job(
        ctx(),
        jobs=jobs,
        executor=FakeExecutor(),
        templates=FakeTemplates(TEMPLATE),
        budget_usd=1.0,
        local_first_model="",
    )
    assert "local_first_model" not in jobs.rows[2]["created_with"]["pipeline_config"]


@pytest.mark.asyncio
async def test_no_job_row_is_written_without_the_template_or_an_executor() -> None:
    jobs = FakeJobs(Clock(T0))
    with pytest.raises(LookupError, match="no pipeline template named 'context-audit'"):
        await start_context_audit_job(
            ctx(), jobs=jobs, executor=FakeExecutor(), templates=FakeTemplates(), budget_usd=2.0
        )
    with pytest.raises(LookupError):
        await start_context_audit_job(ctx(), jobs=jobs, executor=FakeExecutor(), templates=None, budget_usd=2.0)
    with pytest.raises(RuntimeError, match="executor not initialized"):
        await start_context_audit_job(
            ctx(), jobs=jobs, executor=None, templates=FakeTemplates(TEMPLATE), budget_usd=2.0
        )
    assert jobs.rows == []


def test_the_task_names_the_commit_and_every_file_up_to_the_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    # The command follows the files (test_context_audit_command.py).
    command = "\n\n## How to run this audit\n"
    task = audit_task(RepoContext("acme/web", HEAD, ("CLAUDE.md", "docs/AGENTS.md"), FP, rules=built_in_rules()))
    assert "acme/web" in task.splitlines()[0]
    assert HEAD in task
    assert "Instruction files (2):\n- CLAUDE.md\n- docs/AGENTS.md" + command in task, "the files, then the command"
    monkeypatch.setattr(context_audit, "TASK_FILE_LIMIT", 2)
    long = audit_task(
        RepoContext("acme/web", HEAD, ("a/CLAUDE.md", "b/CLAUDE.md", "c/CLAUDE.md"), FP, rules=built_in_rules())
    )
    assert "Instruction files (3):\n- a/CLAUDE.md\n- b/CLAUDE.md\n- and 1 more" + command in long, "past the limit too"


# ---- a start by hand ----


@pytest.mark.asyncio
async def test_a_run_starts_the_due_repositories_with_the_schedule_off_and_says_what_it_passed_over() -> None:
    repos = (reg("acme/busy"), reg("acme/edited"), reg("acme/new"), reg("acme/old"), reg("acme/plain"))
    world = World(org("acme", days=None), repos=repos)
    for repo in ("acme/busy", "acme/edited", "acme/new"):
        world.forge.put(repo, HEAD, {"CLAUDE.md": "a" * 40})
    world.forge.put("acme/old", "2" * 40, {"CLAUDE.md": "a" * 40})  # moved since its audit a year ago
    world.forge.put("acme/plain", HEAD, {"README.md": "a" * 40})
    year = T0 - timedelta(days=365)
    world.jobs.add("acme/busy", "running", T0 - timedelta(hours=1), context_fingerprint="0" * 64, head_sha=HEAD)
    world.jobs.add("acme/edited", "completed", year, year, context_fingerprint="0" * 64, head_sha=HEAD)
    world.jobs.add("acme/old", "completed", year, year, context_fingerprint=world.fp("acme/old"), head_sha=HEAD)

    result = await world.loop.run(org("acme", days=None))

    assert [(s.repo, s.reason) for s in result.started] == [("acme/edited", CHANGED), ("acme/new", FIRST)]
    assert [(s.repo, s.reason) for s in result.skipped] == [("acme/busy", LIVE), ("acme/old", CURRENT)], (
        "with the setting off no interval applies, and a live audit is never joined"
    )
    assert (result.days, result.repo, result.force, result.limit, result.budget_usd) == (None, None, False, 3, 2.0)
    started = {row["repo"]: row for row in world.jobs.rows if row["status"] == "pending"}
    assert sorted(started) == ["acme/edited", "acme/new"]
    for repo, row in started.items():
        assert row["dispatched_by"] == ACTOR, "a start by hand is the schedule's own start"
        assert row["created_with"]["pipeline_config"]["context_fingerprint"] == world.fp(repo)
        assert row["created_with"]["pipeline_config"]["head_sha"] == HEAD


@pytest.mark.asyncio
async def test_a_run_starts_at_most_its_limit_else_the_owners_cap() -> None:
    repos = tuple(reg(f"acme/r{i}") for i in range(4))
    acme = org("acme")
    world = World(
        acme, repos=repos, cap=3, layers={"acme": {"context_audit_max_jobs_per_tick": 2, "context_audit_job_usd": 4.0}}
    )
    for row in repos:
        world.forge.put(row["repo"], HEAD, {"AGENTS.md": "a" * 40})

    first = await world.loop.run(acme)
    assert [s.repo for s in first.started] == ["acme/r0", "acme/r1"] and first.limit == 2, "the owner's own cap"
    assert [(s.repo, s.reason) for s in first.skipped] == [("acme/r2", LIMIT), ("acme/r3", LIMIT)]
    assert first.budget_usd == 4.0
    assert {row["created_with"]["pipeline_config"]["max_budget_usd"] for row in world.jobs.rows} == {4.0}

    second = await world.loop.run(acme, limit=1)
    assert [s.repo for s in second.started] == ["acme/r2"] and second.limit == 1
    assert [(s.repo, s.reason) for s in second.skipped] == [
        ("acme/r0", LIVE),
        ("acme/r1", LIVE),
        ("acme/r3", LIMIT),
    ]

    world.layers["acme"] = {"context_audit_max_jobs_per_tick": 0}
    none = await world.loop.run(acme)
    assert none.started == () and none.limit == 0
    assert [(s.repo, s.reason) for s in none.skipped] == [
        ("acme/r0", LIVE),
        ("acme/r1", LIVE),
        ("acme/r2", LIVE),
        ("acme/r3", LIMIT),
    ], "a live audit is reported live, not as past the limit"


@pytest.mark.asyncio
async def test_a_run_for_one_repository_starts_it_when_due_or_forced_and_never_while_live() -> None:
    acme = org("acme")
    world = World(acme, repos=(reg("acme/api"), reg("acme/web")))
    for repo in ("acme/api", "acme/web"):
        world.forge.put(repo, HEAD, {"CLAUDE.md": "a" * 40})

    first = await world.loop.run(acme, repo="Acme/Web")
    assert [(s.repo, s.reason) for s in first.started] == [("acme/web", FIRST)]
    assert (first.repo, first.limit) == ("acme/web", None)
    assert [row["repo"] for row in world.jobs.rows] == ["acme/web"], "only the repository named"
    assert not any(c.startswith("/repos/acme/api/") for c in world.forge.calls), "nor read the others"

    joined = await world.loop.run(acme, repo="acme/web", force=True)
    assert joined.started == ()
    assert [(s.repo, s.reason) for s in joined.skipped] == [("acme/web", LIVE)], "force never joins a live audit"

    world.jobs.finish("acme/web", "completed", T0 + timedelta(minutes=5))
    current = await world.loop.run(acme, repo="acme/web")
    assert current.started == () and [(s.repo, s.reason) for s in current.skipped] == [("acme/web", CURRENT)]
    forced = await world.loop.run(acme, repo="acme/web", force=True)
    assert [(s.repo, s.reason) for s in forced.started] == [("acme/web", FORCED)]
    assert len(world.jobs.rows) == 2


@pytest.mark.asyncio
async def test_a_job_started_by_hand_is_the_schedules_anchor() -> None:
    world = World(org("acme", days=7), repos=(reg("acme/web"),))
    world.forge.put("acme/web", HEAD, {"CLAUDE.md": "a" * 40})
    assert [s.repo for s in (await world.loop.run(org("acme", days=7), repo="acme/web")).started] == ["acme/web"]
    world.jobs.finish("acme/web", "completed", T0 + timedelta(minutes=20))
    world.clock.now = T0 + timedelta(hours=1)
    assert await world.loop.tick() == [], "the schedule does not repeat the audit a person started"
    world.forge.put("acme/web", "2" * 40, {"CLAUDE.md": "e" * 40})
    assert await world.loop.tick() == ["acme/web"], "and starts the next when the files change"


@pytest.mark.asyncio
async def test_a_run_says_why_a_named_repository_did_not_start() -> None:
    repos = (reg("acme/gone"), reg("acme/plain"), reg("acme/web"))
    world = World(org("acme"), repos=repos, templates=("analysis-default",))
    world.forge.put("acme/plain", HEAD, {"README.md": "a" * 40})
    world.forge.put("acme/web", HEAD, {"CLAUDE.md": "a" * 40})

    gone = await world.loop.run(org("acme"), repo="acme/gone")
    plain = await world.loop.run(org("acme"), repo="acme/plain")
    web = await world.loop.run(org("acme"), repo="acme/web")

    assert [(s.repo, s.reason, s.detail) for s in gone.skipped] == [
        ("acme/gone", UNREAD, "reading the newest commit answered 404")
    ]
    assert [(s.repo, s.reason, s.detail) for s in plain.skipped] == [("acme/plain", NO_FILES, None)]
    assert [(s.repo, s.reason, s.detail) for s in web.skipped] == [
        ("acme/web", REFUSED, "no pipeline template named 'context-audit'")
    ]
    assert world.jobs.rows == []
    survey = await world.loop.survey(org("acme"))
    assert [(s.context.repo, s.reason, s.refused_at) for s in survey.repos] == [("acme/web", CURRENT, T0)], (
        "a refused start by hand is an attempt the schedule waits on, as its own are"
    )


@pytest.mark.asyncio
async def test_a_run_refuses_a_repository_it_does_not_hold_and_force_without_one() -> None:
    world = World(org("acme"), repos=(reg("acme/web"), reg("acme/old", active=False), reg("beta/web")))
    world.forge.put("acme/web", HEAD, {"CLAUDE.md": "a" * 40})
    for repo in ("acme/nope", "acme/old", "beta/web"):
        with pytest.raises(context_audit.UnknownRepository, match="is not an active registered repository of acme"):
            await world.loop.run(org("acme"), repo=repo)
    with pytest.raises(context_audit.InvalidRun, match="name it with repo"):
        await world.loop.run(org("acme"), force=True)
    with pytest.raises(context_audit.UnsupportedForge):
        await world.loop.run(org("lab", forge="gitlab"))
    assert world.jobs.rows == [] and world.forge.calls == []


@pytest.mark.asyncio
async def test_starts_that_all_found_a_repository_due_start_one_job_between_them() -> None:
    """The tick and two people at once: each survey finds the repository due before any job
    exists, so only a last look at the jobs, under one lock through the start, keeps it to one."""
    acme = org("acme")
    world = World(acme, repos=(reg("acme/web"),))
    world.forge.put("acme/web", HEAD, {"CLAUDE.md": "a" * 40})
    world.forge.yields = world.jobs.yields = True

    by_repo, ticked, by_owner = await asyncio.gather(
        world.loop.run(acme, repo="acme/web"), world.loop.tick(), world.loop.run(acme)
    )

    assert len(world.jobs.rows) == 1, f"{len(world.jobs.rows)} jobs for one due repository"
    assert len(by_repo.started) + len(ticked) + len(by_owner.started) == 1
    assert [s.reason for s in (*by_repo.skipped, *by_owner.skipped)] == [LIVE] * (
        len(by_repo.skipped) + len(by_owner.skipped)
    )


@pytest.mark.asyncio
async def test_a_run_reports_the_gate_refusal_and_every_repository_after_it_as_gated() -> None:
    """A start by hand meets the same gate: what it could not start says so,
    with the gate's reason, and none of it counts as an attempt."""
    names = [f"acme/r{i}" for i in range(4)]
    world = World(org("acme", days=None), repos=tuple(reg(n) for n in names), rate_limit=1)
    for name in names:
        world.forge.put(name, HEAD, {"CLAUDE.md": "a" * 40})
    result = await world.loop.run(org("acme", days=None), limit=10)
    assert [s.repo for s in result.started] == names[:1]
    gated = [s for s in result.skipped if s.reason == GATED]
    assert [s.repo for s in gated] == names[1:], result.skipped
    assert all("against a limit of 1" in (s.detail or "") for s in gated), gated
    assert world.attempts == names[:1] and world.gate_asks == 2, "after the refusal the run asks no more"
    survey = await world.loop.survey(org("acme", days=None))
    assert {s.context.repo: s.reason for s in survey.repos}["acme/r1"] == OFF
    rerun = await world.loop.run(org("acme", days=None), repo="acme/r1")
    assert [s.reason for s in rerun.skipped] == [GATED], "still within the hour: gated again, not current"


async def test_a_tree_s_instruction_files_are_chosen_off_the_event_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    """A tree may list a hundred thousand paths, each matched against every glob: never on the loop."""
    import threading

    from embry0.services import instruction_files

    world = World(org("acme"), repos=(reg("acme/web"),))
    world.forge.put("acme/web", HEAD, {"CLAUDE.md": "a" * 40})
    threads: list[int] = []
    choose = instruction_files.FileRules.select

    def select(self: Any, paths: Any) -> list[str]:
        threads.append(threading.get_ident())
        return choose(self, paths)

    monkeypatch.setattr(instruction_files.FileRules, "select", select)
    assert await world.loop.tick() == ["acme/web"]
    assert threads and threading.get_ident() not in threads, "the instruction files were chosen on the event loop"
