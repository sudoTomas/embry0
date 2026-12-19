"""The verification_runs repository (spec 2026-12-10, section 10): one end per run, the gauges' reads, retention."""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import random
import time
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from embry0.storage.database import DatabasePool
from embry0.storage.repositories.verification_runs import NewRun, VerificationRunsRepository
from embry0.workflows.verification_runs.backend import new_run_id

pytestmark = [pytest.mark.requires_postgres]

HEAD = "0123456789abcdef0123456789abcdef01234567"
NOW = datetime.now(UTC)
_LAST_MS = [0]


def _later_id() -> str:
    """A run id newer than every id made before it: ids sort by their millisecond, and at random within one, so a
    test whose rows' order is the subject never leaves it to the clock."""
    _LAST_MS[0] = max(_LAST_MS[0] + 1, int(time.time() * 1000))
    return new_run_id(now_ms=_LAST_MS[0])


async def _run(
    db: DatabasePool,
    *,
    job_id: str = "job-1",
    branch: str = "feature",
    deadline: datetime | None = None,
    run_id: str | None = None,
) -> str:
    await db.execute(
        "INSERT INTO jobs (job_id, repo, task, status) VALUES ($1, 'acme/backend', 'fix', 'running') "
        "ON CONFLICT (job_id) DO NOTHING",
        job_id,
    )
    run_id = run_id or new_run_id()
    await VerificationRunsRepository(db).insert(
        NewRun(
            id=run_id,
            job_id=job_id,
            repo="Acme/Backend",
            branch=branch,
            head_sha=HEAD,
            base_branch="main",
            pr_number=None,
            backend="github_workflow",
            command_digest="a" * 64,
            round=0,
            attempt=1,
            queued_at=NOW,
            deadline_at=deadline or NOW + timedelta(hours=1),
        )
    )
    return run_id


async def test_a_run_ends_once_and_the_second_writer_learns_it_lost(db_with_migrations: DatabasePool) -> None:
    repo = VerificationRunsRepository(db_with_migrations)
    run_id = await _run(db_with_migrations)
    assert (await repo.get(run_id) or {})["repo"] == "acme/backend", "the repository is stored lowercased"
    assert await repo.finish(run_id, status="superseded", finished_at=NOW) is True
    assert await repo.finish(run_id, status="passed", exit_code=0, finished_at=NOW) is False, "an ended run stays ended"
    assert (await repo.get(run_id) or {})["status"] == "superseded"


async def test_the_gauges_reads_count_active_and_overdue_runs(db_with_migrations: DatabasePool) -> None:
    repo = VerificationRunsRepository(db_with_migrations)
    now = datetime.now(UTC)  # the overdue read compares with the database's clock now, not with the import's NOW
    late = await _run(db_with_migrations, branch="late", deadline=now - timedelta(minutes=30))
    await _run(db_with_migrations, branch="soon", deadline=now + timedelta(minutes=30))
    await repo.dispatched(late, external_id="1", external_url="")
    await repo.started(late, started_at=NOW)
    assert await repo.active_counts() == {("github_workflow", "running"): 1, ("github_workflow", "queued"): 1}
    assert await repo.overdue_counts(grace_seconds=900) == {"github_workflow": 1}, "past its deadline plus 15 minutes"
    assert await repo.overdue_counts(grace_seconds=3600) == {}, "within the grace, not overdue"


async def test_retention_blanks_the_code_of_ended_runs_of_ended_jobs_only(db_with_migrations: DatabasePool) -> None:
    db = db_with_migrations
    repo = VerificationRunsRepository(db)
    old = await _run(db, job_id="job-1", branch="a")
    live = await _run(db, job_id="job-2", branch="b")
    for run_id in (old, live):
        await repo.finish(
            run_id,
            status="failed",
            exit_code=1,
            finished_at=NOW - timedelta(days=40),
            output_tail="def secret_code(): ...",
            failing_tests=["t"],
            report={"out_files": [{"path": "x", "excerpt": "y"}]},
        )
    await db.execute("UPDATE jobs SET status = 'completed' WHERE job_id = 'job-1'")
    cutoff = NOW - timedelta(days=30)
    assert await repo.blank_code(ended_before=cutoff, ended_jobs=["completed"], dry_run=True) == 1
    assert (await repo.get(old) or {})["output_tail"], "a dry run writes nothing"
    assert await repo.blank_code(ended_before=cutoff, ended_jobs=["completed"]) == 1
    blanked, kept = await repo.get(old) or {}, await repo.get(live) or {}
    assert (blanked["output_tail"], blanked["failing_tests"], blanked["report"]) == ("", [], {}), blanked
    assert blanked["status"] == "failed", "the run's verdict stays; only its code goes"
    assert kept["output_tail"], "a run of a job still running keeps its output"
    assert await repo.blank_code(ended_before=cutoff, ended_jobs=["completed"]) == 0, "idempotent"


async def test_a_refused_start_gives_back_each_branch_nobody_took_and_ends_itself(
    db_with_migrations: DatabasePool,
) -> None:
    """``end_unstarted``: the refused start ends ``error`` and each run it asked to stop is active again with the
    status it had, except one whose branch another run took meanwhile, which stays stopping. That one's conflict is
    rolled back alone: the transaction goes on, the others are restored and the refused run ends."""
    repo = VerificationRunsRepository(db_with_migrations)
    stop = {"status": "superseded", "reason": None, "detail": ""}
    taken = await _run(db_with_migrations, job_id="job-A", branch="feature")
    await repo.dispatched(taken, external_id="ext-a", external_url="")
    assert await repo.stopping(taken, stop)
    free = await _run(db_with_migrations, job_id="job-A2", branch="other")
    assert await repo.stopping(free, stop)
    holder = await _run(db_with_migrations, job_id="job-C", branch="feature")  # took the first branch meanwhile
    refused = await _run(db_with_migrations, job_id="job-B", branch="elsewhere")
    try:
        restored = await repo.end_unstarted(
            refused, reason="backend_down", finished_at=NOW, report={}, restore=[taken, free]
        )
    except Exception as exc:  # noqa: BLE001 - the assertion says what went wrong
        raise AssertionError(f"giving back a branch another run took raised {type(exc).__name__}: {exc}") from exc
    assert restored == [free], restored
    rows = {r: (await repo.get(r) or {}).get("status") for r in (taken, free, holder, refused)}
    assert rows == {taken: "stopping", free: "queued", holder: "queued", refused: "error"}, rows


async def test_a_refused_start_never_gives_back_a_run_past_its_deadline(db_with_migrations: DatabasePool) -> None:
    """A run past its deadline when the start that asked it to stop is refused stays stopping, for the caller to
    stop: its waiter has returned at its deadline, so a run given back would be live with nobody waiting on it."""
    repo = VerificationRunsRepository(db_with_migrations)
    stop = {"status": "superseded", "reason": None, "detail": ""}
    late = await _run(db_with_migrations, job_id="job-A", branch="late", deadline=NOW - timedelta(seconds=1))
    await repo.dispatched(late, external_id="ext-a", external_url="")
    assert await repo.stopping(late, stop)
    timely = await _run(db_with_migrations, job_id="job-A2", branch="timely", deadline=NOW + timedelta(minutes=5))
    assert await repo.stopping(timely, stop)
    refused = await _run(db_with_migrations, job_id="job-B", branch="elsewhere")
    restored = await repo.end_unstarted(
        refused, reason="backend_down", finished_at=NOW, report={}, restore=[late, timely]
    )
    assert restored == [timely], f"a run past its deadline was given back: {restored}"
    assert (await repo.get(late) or {}).get("status") == "stopping", "it stays stopping, for the caller to stop"


async def test_the_runs_a_start_asked_to_stop_are_its_own_only(db_with_migrations: DatabasePool) -> None:
    """``stopping_for``: the runs whose stopping write this run made (``report.stopping.by``). Never one another
    writer asked to stop first, though the supersede's note names this run (its stopping write lost); nor one another
    start superseded; nor one of its that has ended."""
    db = db_with_migrations
    repo = VerificationRunsRepository(db)
    stop = {"status": "superseded", "reason": None, "detail": ""}
    mine = await _run(db, job_id="job-A", branch="feature")
    await repo.note(mine, {"superseded_by": "vr_mine"})
    assert await repo.stopping(mine, {**stop, "by": "vr_mine"})
    lost = await _run(db, job_id="job-B", branch="lost")
    await repo.note(lost, {"superseded_by": "vr_mine"})
    assert await repo.stopping(lost, {"status": "cancelled", "reason": None, "detail": "its job was cancelled"})
    assert not await repo.stopping(lost, {**stop, "by": "vr_mine"})  # the supersede's stopping write lost
    other = await _run(db, job_id="job-C", branch="other")
    await repo.note(other, {"superseded_by": "vr_other"})
    assert await repo.stopping(other, {**stop, "by": "vr_other"})
    ended = await _run(db, job_id="job-D", branch="third")
    assert await repo.stopping(ended, {**stop, "by": "vr_mine"})
    assert await repo.finish(ended, status="superseded", finished_at=NOW, from_statuses=("stopping",))
    found = [r["id"] for r in await repo.stopping_for("vr_mine")]
    assert found == [mine], f"stopping_for found {found}; only {mine} is stopping because vr_mine asked it to"


async def _stopping_run(db: DatabasePool, branch: str) -> str:
    run_id = await _run(db, job_id="job-A", branch=branch)
    assert await VerificationRunsRepository(db).stopping(run_id, {"status": "superseded", "reason": None})
    return run_id


async def test_give_backs_over_the_same_runs_in_any_order_never_deadlock(db_with_migrations: DatabasePool) -> None:
    """Two give-backs at once whose lists hold the same runs in opposite orders take every lock they need first, in
    one order, so one waits for the other and neither deadlocks. Locked one by one in each list's order, the first
    locks one run and the second the other, then each waits for the run the other holds."""
    import asyncpg

    db = db_with_migrations
    repo = VerificationRunsRepository(db)
    deadlocks = 0
    for n in range(10):
        first, second = await _run(db, branch=f"first-{n}"), await _run(db, branch=f"second-{n}")
        p, q = await _stopping_run(db, f"p-{n}"), await _stopping_run(db, f"q-{n}")

        async def give_back(run_id: str, restore: list[str]) -> None:
            await repo.end_unstarted(run_id, reason="backend_down", finished_at=NOW, report={}, restore=restore)

        outcomes = await asyncio.gather(give_back(first, [p, q]), give_back(second, [q, p]), return_exceptions=True)
        deadlocks += sum(isinstance(o, asyncpg.DeadlockDetectedError) for o in outcomes)
        assert not [
            o for o in outcomes if isinstance(o, Exception) and not isinstance(o, asyncpg.DeadlockDetectedError)
        ]
    assert deadlocks == 0, f"{deadlocks} of 10 pairs of give-backs deadlocked"


async def test_a_job_s_runs_are_marked_in_the_give_back_s_lock_order(db_with_migrations: DatabasePool) -> None:
    """``abandon_job`` marks a job's stopping runs in one statement, so it locks several rows: it locks them in id
    order, as a give-back does, so the two never wait on each other. Here the job's runs are found in the reverse
    order (the later id written first); locked in the order they are found, the mark takes the later one first,
    and a give-back holding the earlier one and waiting for the later one deadlocks with it."""
    import asyncpg

    db = db_with_migrations
    repo = VerificationRunsRepository(db)
    earlier, later = sorted([new_run_id(), new_run_id()])
    for run_id, branch in ((later, "later"), (earlier, "earlier")):  # the later id is written first
        await _run(db, job_id="job-A", branch=branch, run_id=run_id)
    for run_id in (later, earlier):
        assert await repo.stopping(run_id, {"status": "superseded", "reason": None})
    async with db.transaction() as holder:
        await holder.execute("SELECT 1 FROM verification_runs WHERE id = $1 FOR UPDATE", later)
        mark = asyncio.create_task(repo.abandon_job("job-A"))
        await asyncio.sleep(0.3)  # the mark is waiting for the later run now
        try:
            async with db.transaction() as probe:
                await probe.execute("SELECT 1 FROM verification_runs WHERE id = $1 FOR UPDATE NOWAIT", earlier)
            earlier_held = False
        except asyncpg.LockNotAvailableError:
            earlier_held = True
    await asyncio.wait_for(mark, 10)
    marked = [
        ((await repo.get(r)) or {}).get("report", {}).get("stopping", {}).get("abandoned") for r in (earlier, later)
    ]
    assert earlier_held, "the mark waited for the later run before it locked the earlier one: not in id order"
    assert marked == [True, True], marked


async def test_a_job_s_runs_are_all_locked_before_any_is_marked(db_with_migrations: DatabasePool) -> None:
    """The mark takes ``FOR UPDATE`` on every run it marks, in id order, before it writes any. While it waits for the
    later run, the earlier one carries that lock, which refuses even ``FOR KEY SHARE``. An UPDATE that locks each
    run only as it writes it holds at most ``FOR NO KEY UPDATE`` on a run it already wrote, which ``FOR KEY SHARE``
    passes, so this holds whatever order the plan visits the runs in."""
    import asyncpg

    db = db_with_migrations
    repo = VerificationRunsRepository(db)
    earlier, later = sorted([new_run_id(), new_run_id()])
    for run_id, branch in ((earlier, "earlier"), (later, "later")):
        await _run(db, job_id="job-A", branch=branch, run_id=run_id)
        assert await repo.stopping(run_id, {"status": "superseded", "reason": None})
    async with db.transaction() as holder:
        await holder.execute("SELECT 1 FROM verification_runs WHERE id = $1 FOR UPDATE", later)
        mark = asyncio.create_task(repo.abandon_job("job-A"))
        await asyncio.sleep(0.3)  # the mark is waiting for the later run now
        try:
            async with db.transaction() as probe:
                await probe.execute("SELECT 1 FROM verification_runs WHERE id = $1 FOR KEY SHARE NOWAIT", earlier)
            locked_for_update = False
        except asyncpg.LockNotAvailableError:
            locked_for_update = True
    await asyncio.wait_for(mark, 10)
    assert locked_for_update, "waiting for the later run, the mark held no FOR UPDATE lock on the earlier one"


@pytest.mark.parametrize("refused", ["earlier", "later"])
async def test_a_give_back_locks_its_runs_in_id_order(db_with_migrations: DatabasePool, refused: str) -> None:
    """A give-back locks every run it writes before it writes any, in id order: the order a job's cancel marks its
    stopping runs in, so the two never wait on each other. While it waits for one run (held here by another
    transaction), it holds every run with an earlier id and none with a later one, its own run included."""
    import asyncpg

    db = db_with_migrations
    repo = VerificationRunsRepository(db)
    earlier, later = sorted([new_run_id(), new_run_id()])
    run_id, given_back = (earlier, later) if refused == "earlier" else (later, earlier)
    await _run(db, job_id="job-A", branch="refused", run_id=run_id)
    await _run(db, job_id="job-A", branch="given-back", run_id=given_back)
    assert await repo.stopping(given_back, {"status": "superseded", "reason": None, "by": run_id})
    async with db.transaction() as holder:
        await holder.execute("SELECT 1 FROM verification_runs WHERE id = $1 FOR UPDATE", given_back)
        give_back = asyncio.create_task(
            repo.end_unstarted(run_id, reason="backend_down", finished_at=NOW, report={}, restore=[given_back])
        )
        await asyncio.sleep(0.3)  # the give-back is waiting for the run held above now
        try:
            async with db.transaction() as probe:
                await probe.execute("SELECT 1 FROM verification_runs WHERE id = $1 FOR UPDATE NOWAIT", run_id)
            held = False
        except asyncpg.LockNotAvailableError:
            held = True
    assert await asyncio.wait_for(give_back, 10) == [given_back]
    assert held == (refused == "earlier"), (
        f"waiting for the {'later' if refused == 'earlier' else 'earlier'} run, the give-back "
        f"{'held' if held else 'had not locked'} its own {refused} one: not in id order"
    )


@pytest.mark.parametrize("seed", range(3))
async def test_every_writer_at_once_never_deadlocks(db_with_migrations: DatabasePool, seed: int) -> None:
    """Chains of runs on a few branches (each stopping for the next, the newest active), then every writer the
    engine has, all at once on their own connections and in a random order: give-backs of each run of a chain
    (refused, cancelled, failed), a waiter's mark, a job cancel's mark, stopping, ending from active and from
    stopping, dispatched, started, notes. None of them deadlocks."""
    import asyncpg

    db = db_with_migrations
    rnd = random.Random(seed)
    repo = VerificationRunsRepository(db)
    jobs = [f"job-{i}" for i in range(6)]
    ops: list[Any] = []
    for branch in range(4):
        chain: list[str] = []
        for _k in range(rnd.randint(2, 5)):
            run_id = new_run_id()
            if chain:  # the branch's active run is asked to stop for the newer one, as a supersede asks it
                assert await repo.stopping(chain[-1], {"status": "superseded", "reason": None, "by": run_id})
            chain.append(await _run(db, job_id=rnd.choice(jobs), branch=f"b{branch}", run_id=run_id))
        for i, run_id in enumerate(chain):
            restore = [] if i == 0 else rnd.choice([[chain[i - 1]], rnd.sample(chain[:i], k=i)])
            status, reason = rnd.choice([("error", "backend_down"), ("cancelled", None), ("error", "engine_error")])
            ops.append(
                lambda r=run_id, rs=restore, st=status, re=reason: repo.end_unstarted(
                    r, reason=re, status=st, finished_at=NOW, report={}, restore=rs
                )
            )
            ops.append(lambda r=run_id: repo.abandon(r))
            ops.append(lambda r=run_id: repo.stopping(r, {"status": "cancelled", "reason": None, "detail": "job"}))
            ops.append(
                lambda r=run_id: repo.finish(r, status="superseded", finished_at=NOW, from_statuses=("stopping",))
            )
            ops.append(lambda r=run_id: repo.finish(r, status="passed", exit_code=0, finished_at=NOW))
            ops.append(lambda r=run_id: repo.dispatched(r, external_id=f"ext-{r}", external_url=""))
            ops.append(lambda r=run_id: repo.started(r, started_at=NOW))
            ops.append(lambda r=run_id: repo.note(r, {"seen": True}))
    ops.extend(lambda j=job: repo.abandon_job(j) for job in jobs)
    rnd.shuffle(ops)

    async def go(op: Any) -> BaseException | None:
        await asyncio.sleep(rnd.random() * 0.002)
        try:
            await op()
        except asyncpg.UniqueViolationError:
            return None  # a give-back onto a branch another give-back took: refused, as it should be
        except Exception as exc:  # noqa: BLE001 - every other error is counted
            return exc
        return None

    errors = [e for e in await asyncio.gather(*(go(op) for op in ops)) if e is not None]
    assert errors == [], f"{len(ops)} writes at once raised {[type(e).__name__ for e in errors]}"


async def test_the_latest_status_post_read_is_the_latest_answer_about_the_credential(
    db_with_migrations: DatabasePool,
) -> None:
    """A post the forge took or refused says whether the credential may post; one that failed otherwise (a 5xx, a
    rate limit, no answer) does not, so the read goes past it to the latest answer that does."""
    db = db_with_migrations
    repo = VerificationRunsRepository(db)
    older, newer = await _run(db, branch="older"), await _run(db, branch="newer")
    refused = {"state": "pending", "ok": False, "refused": True, "http_status": 403, "at": "2026-12-18T10:00:00+00:00"}
    transient = {
        "state": "success",
        "ok": False,
        "refused": False,
        "http_status": 502,
        "at": "2026-12-18T11:00:00+00:00",
    }
    await repo.note(older, {"status_post": refused})
    await repo.note(newer, {"status_post": transient})
    assert (await repo.latest_status_post(["acme/backend"]) or {}).get("http_status") == 403
    taken = {"state": "success", "ok": True, "refused": False, "http_status": 201, "at": "2026-12-18T12:00:00+00:00"}
    await repo.note(newer, {"status_post": taken})
    assert (await repo.latest_status_post(["acme/backend"]) or {}).get("http_status") == 201


async def test_the_owed_status_posts_are_those_of_each_head_s_newest_run(db_with_migrations: DatabasePool) -> None:
    """An ended run under a status context whose end the forge has not taken owes a post, if it is its head's newest
    run under that context and ended since ``since``: an older run of its head owes nothing while a newer one posts
    under its context or is queued with no request written yet (just inserted), and neither does a run with no status
    context, one posted already, or one that ended too long ago. An older run whose context no newer run of the head
    posts under still owes its end there, as does one whose newer run ended without its request ever written."""
    db = db_with_migrations
    repo = VerificationRunsRepository(db)
    kept = {"repo": "acme/backend", "forge": "github", "settings": {"status_context": "ci/gate"}}

    async def ended(branch: str, *, context: bool = True, posted: str | None = None, at: datetime = NOW) -> str:
        run_id = await _run(db, branch=branch, run_id=_later_id())
        head = hashlib.sha1(branch.encode()).hexdigest()  # a head of its own
        await db.execute("UPDATE verification_runs SET head_sha = $2 WHERE id = $1", run_id, head)
        await repo.note(run_id, {"request": kept if context else {**kept, "settings": {}}})
        assert await repo.finish(run_id, status="passed", exit_code=0, finished_at=at)
        if posted:
            await repo.status_posted(run_id, posted)
        return run_id

    owes = await ended("owes")
    await ended("posted", posted="success")
    await ended("no-context", context=False)
    await ended("too-old", at=NOW - timedelta(days=2))

    async def newer(of: str, branch: str, settings: dict[str, Any] | None, *, ended: bool = False) -> None:
        """A newer run of ``of``'s head, under ``settings`` (None: its request not written), queued or ``ended``."""
        run_id = await _run(db, branch=branch, run_id=_later_id())
        await db.execute(
            "UPDATE verification_runs SET head_sha = (SELECT head_sha FROM verification_runs WHERE id = $1) "
            "WHERE id = $2",
            of,
            run_id,
        )
        if settings is not None:
            await repo.note(run_id, {"request": {**kept, "settings": settings}})
        if ended:
            assert await repo.finish(run_id, status="error", reason="engine_error", finished_at=NOW)

    older = await ended("feature-head")  # an older run of a head, and a newer one under its context
    await newer(older, "feature-head-again", {"status_context": "ci/gate"})
    unwritten = await ended("unwritten")  # a newer one whose request is not written yet
    await newer(unwritten, "unwritten-again", None)
    old_context = await ended("old-context")  # a newer one under another context
    await newer(old_context, "old-context-again", {"status_context": "ci/other"})
    never_written = await ended("never-written")  # a newer one that ended with no request written
    await newer(never_written, "never-written-again", None, ended=True)
    owed = getattr(repo, "owed_status_posts", None)
    assert owed is not None, "the runs' table says of no run that its end's post is owed"
    found = [r["id"] for r in await owed(["passed"], since=NOW - timedelta(days=1))]
    assert found == [owes, old_context, never_written], f"owed: {found}; older {older}, unwritten {unwritten}"


async def test_the_newest_run_of_a_head_under_a_context(db_with_migrations: DatabasePool) -> None:
    """The run that says what a head shows under a status context: the newest whose section names it, or that is
    queued with its request not written yet (its context not known); without a context, the head's newest run. A run
    that ended without its request ever written says nothing under any context."""
    db = db_with_migrations
    repo = VerificationRunsRepository(db)
    runs = []
    for branch in ("under-a", "under-b", "unwritten", "never-written"):
        run_id = await _run(db, branch=branch, run_id=_later_id())
        await db.execute("UPDATE verification_runs SET head_sha = $2 WHERE id = $1", run_id, "c" * 40)
        runs.append(run_id)
    under_a, under_b, unwritten, never_written = runs
    for run_id, context in ((under_a, "ci/a"), (under_b, "ci/b")):
        await repo.note(run_id, {"request": {"repo": "acme/backend", "settings": {"status_context": context}}})
    assert await repo.finish(never_written, status="error", reason="engine_error", finished_at=NOW)

    if "context" not in inspect.signature(repo.latest_for_head).parameters:
        pytest.fail("the runs' table reads no head's newest run under a status context")

    async def newest(context: str | None) -> str:
        row = await repo.latest_for_head(["acme/backend"], "c" * 40, context=context)
        return str((row or {}).get("id"))

    before = (await newest("ci/a"), await newest(None))
    await repo.note(unwritten, {"request": {"repo": "acme/backend", "settings": {"status_context": "ci/b"}}})
    after = (await newest("ci/a"), await newest("ci/b"))
    assert before == (unwritten, never_written), (
        f"not a run just inserted under every context, nor the newest of all without one: {before}"
    )
    assert after == (under_a, unwritten), f"not the newest under its own context: {after}"


@pytest.mark.parametrize("end", ["error", "cancelled", "superseded"])
async def test_a_run_that_ended_with_no_request_counts_under_no_context(
    db_with_migrations: DatabasePool, end: str
) -> None:
    """A run with no request counts as the newest under every context only while it is queued, whatever it ended in:
    the reconcile ends an ended job's request-less run ``cancelled``, a supersede ends one ``superseded``, and a
    start whose request's write failed ends ``error``. None of them hides an older run's owed end."""
    db = db_with_migrations
    repo = VerificationRunsRepository(db)
    under_a = await _run(db, branch="under-a", run_id=_later_id())
    await repo.note(
        under_a, {"request": {"repo": "acme/backend", "forge": "github", "settings": {"status_context": "ci/a"}}}
    )
    assert await repo.finish(under_a, status="passed", finished_at=NOW)
    ended = await _run(db, branch="ended", run_id=_later_id())
    assert await repo.finish(ended, status=end, reason="engine_error" if end == "error" else None, finished_at=NOW)
    newest = await repo.latest_for_head(["acme/backend"], HEAD, context="ci/a")
    owed = [r["id"] for r in await repo.owed_status_posts(["passed"], since=NOW - timedelta(days=1))]
    assert ((newest or {}).get("id"), owed) == (under_a, [under_a]), f"a request-less {end} run hides run {under_a}"
