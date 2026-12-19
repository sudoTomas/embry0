"""The commit status a verification run posts (spec 2026-12-10, D4, D17, sections 6, 7.6, 10 and 11).

The engine posts ``pending`` when the run is dispatched and its end when it
ends, under the section's ``status_context`` and only then, once per state
(``status_posted`` says what it owes after a restart), linking the run's page
or the job's. A refused post is kept on the row and counted, and the run goes
on. A superseded run's head gets ``error`` naming the newer head.
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any
from unittest.mock import patch

import pytest
from structlog.testing import capture_logs

from embry0.storage.database import DatabasePool
from embry0.workflows.verification_runs.backend import Exited, NoVerdict, Running
from embry0.workflows.verification_runs.engine import Ending, _kept_request
from embry0.workflows.verification_runs.fake import FakeBackend
from embry0.workflows.verification_runs.statuses import ForgeStatusPoster, StatusPost, state_of
from tests.unit.workflows.verification_runs.test_engine import (
    HEAD,
    OTHER_HEAD,
    START,
    _engine,
    _job,
    _left_stopping,
    _live,
    _recorded_never,
    _request,
    _rows,
    _settings,
    _tick,
)

pg = pytest.mark.requires_postgres


@dataclass
class Poster:
    """A forge that takes every status, or refuses them with ``refuse``, and records each."""

    refuse: int | None = None
    posts: list[dict[str, Any]] = field(default_factory=list)

    async def post(self, **kwargs: Any) -> StatusPost:
        self.posts.append(kwargs)
        if self.refuse is not None:
            return StatusPost(kwargs["state"], ok=False, http_status=self.refuse, detail="the forge refused it")
        return StatusPost(kwargs["state"], ok=True, http_status=201, detail="posted")


async def _until(condition: Any, what: str, seconds: float = 10) -> None:
    """Wait for ``condition`` (an async callable) to hold, failing the test with ``what`` after ``seconds``: a wait
    that never ends would hang the run under the very regression it guards."""

    async def poll() -> None:
        while not await condition():
            await asyncio.sleep(0.005)

    try:
        await asyncio.wait_for(poll(), seconds)
    except TimeoutError:
        pytest.fail(f"timed out waiting for {what}")


async def _status_of(engine: Any, run_id: str, status: str) -> bool:
    return ((await engine.repo.get(run_id)) or {}).get("status") == status


async def _posted_on(poster: Poster, sha: str) -> bool:
    return any(p["sha"] == sha for p in poster.posts)


def _with_poster(db: DatabasePool, backend: FakeBackend, poster: Poster) -> Any:
    engine, clock, counted = _engine(db, backend)
    engine.statuses = poster
    engine.job_page = lambda job_id: f"https://embry0.example/jobs/{job_id}"
    counted.posts = []  # type: ignore[attr-defined]
    counted.verification_status_posted = lambda **kw: counted.posts.append(kw)  # type: ignore[attr-defined]
    return engine, clock, counted


@pg
async def test_a_run_posts_pending_then_its_end_under_the_context(db_with_migrations: DatabasePool) -> None:
    await _job(db_with_migrations)
    poster = Poster()
    backend = FakeBackend()
    backend.script(Running(), Exited(1, output_tail="--- FAIL: TestPool (0.1s)\n"))
    engine, _clock, counted = _with_poster(db_with_migrations, backend, poster)
    await engine.run(_request(status_context="ci/gate"), round=0, attempt=1)
    assert [p["state"] for p in poster.posts] == ["pending", "failure"], poster.posts
    assert {p["context"] for p in poster.posts} == {"ci/gate"}, "the context the repository's setting names (D17)"
    assert all(p["sha"] == HEAD and p["repo"] == "acme/backend" for p in poster.posts)
    assert "TestPool" in poster.posts[-1]["description"], poster.posts[-1]
    assert poster.posts[0]["target_url"].startswith("https://fake.invalid/runs/"), "a run's own page is the link"
    (row,) = await _rows(db_with_migrations)
    assert row["status_posted"] == "failure" and row["report"]["status_post"]["ok"] is True, row
    assert counted.posts == [{"forge": "github", "result": "posted"}] * 2


@pg
async def test_no_context_posts_nothing(db_with_migrations: DatabasePool) -> None:
    await _job(db_with_migrations)
    poster = Poster()
    engine, _clock, _counted = _with_poster(db_with_migrations, FakeBackend(), poster)
    await engine.run(_request(status_context=""), round=0, attempt=1)
    assert poster.posts == [], "an empty status_context posts none"


@pg
async def test_a_refused_post_is_kept_and_counted_and_the_run_goes_on(db_with_migrations: DatabasePool) -> None:
    await _job(db_with_migrations)
    poster = Poster(refuse=403)
    engine, _clock, counted = _with_poster(db_with_migrations, FakeBackend(), poster)
    verdict = await engine.run(_request(status_context="ci/gate"), round=0, attempt=1)
    assert verdict.status == "passed", "a status the forge refuses never changes the run's verdict"
    (row,) = await _rows(db_with_migrations)
    assert row["status_posted"] is None, "nothing was posted, so nothing is owed as posted"
    assert row["report"]["status_post"]["ok"] is False and row["report"]["status_post"]["http_status"] == 403
    assert counted.posts[-1] == {"forge": "github", "result": "refused"}


@pg
async def test_a_run_with_no_page_of_its_own_links_the_job(db_with_migrations: DatabasePool) -> None:
    await _job(db_with_migrations)
    poster = Poster()
    engine, _clock, _counted = _with_poster(db_with_migrations, FakeBackend(), poster)
    await engine.no_verdict(
        _request(status_context="ci/gate"), round=0, attempt=1, reason="head_moved", detail="the branch moved"
    )
    assert poster.posts[-1]["state"] == "error" and poster.posts[-1]["target_url"].endswith("/jobs/job-1"), poster.posts
    assert "head_moved" in poster.posts[-1]["description"]


@pg
async def test_a_superseded_run_s_head_says_which_head_superseded_it(db_with_migrations: DatabasePool) -> None:
    db = db_with_migrations
    await _job(db, "job-1")
    await _job(db, "job-2")
    poster = Poster()
    backend = FakeBackend()
    older = _request("job-1", status_context="ci/gate")
    engine, _clock, _counted = _with_poster(db, backend, poster)
    backend.script(*([Running()] * 50), Exited(0), run_id=older.run_id)
    await engine._insert(older, round=0, attempt=1, queued_at=START, deadline=START + timedelta(hours=2))
    await engine.repo.note(
        older.run_id,
        {
            "request": {
                "repo": older.repo,
                "forge": "github",
                "settings": _settings(status_context="ci/gate").model_dump(mode="json"),
            }
        },
    )
    handle = await backend.start(older)
    await engine.repo.dispatched(older.run_id, external_id=handle.external_id, external_url=handle.external_url)
    await engine.run(_request("job-2", head=OTHER_HEAD, status_context="ci/gate"), round=0, attempt=1)
    await engine.settle()  # the older run's stop goes on in the background, and posts its end when it ends
    on_older = [p for p in poster.posts if p["sha"] == HEAD]
    assert on_older and on_older[-1]["state"] == "error", poster.posts
    assert on_older[-1]["description"] == f"superseded by {OTHER_HEAD[:12]}", on_older[-1]


@pg
async def test_a_waiter_that_reattaches_posts_only_what_it_still_owes(db_with_migrations: DatabasePool) -> None:
    await _job(db_with_migrations)
    poster = Poster()
    backend = FakeBackend()
    request = _request(status_context="ci/gate")
    engine, _clock, _counted = _with_poster(db_with_migrations, backend, poster)
    await engine._insert(request, round=0, attempt=1, queued_at=START, deadline=START + timedelta(hours=2))
    await engine.repo.note(request.run_id, {"request": {"repo": request.repo, "forge": "github"}})
    handle = await backend.start(request)
    await engine.repo.dispatched(request.run_id, external_id=handle.external_id, external_url=handle.external_url)
    await engine.repo.status_posted(request.run_id, "pending")
    await engine.run(_request(status_context="ci/gate"), round=0, attempt=1)
    assert [p["state"] for p in poster.posts] == ["success"], (
        "pending was posted before the restart; only the end is owed"
    )


@pg
async def test_a_post_made_at_once_with_the_run_s_end_never_lands_after_it(db_with_migrations: DatabasePool) -> None:
    """Run A's pending post is slow at the forge when job B's start supersedes A and A's stop records its end. The
    stop's post waits for A's, then reads A's row, so the head's last status is A's end: never a pending that
    landed after it. No run's status lock outlives its posts."""
    db = db_with_migrations
    await _job(db, "job-1")
    await _job(db, "job-2")
    released, holding = asyncio.Event(), asyncio.Event()

    @dataclass
    class SlowFirst(Poster):
        async def post(self, **kwargs: Any) -> StatusPost:
            if kwargs["sha"] == HEAD and kwargs["state"] == "pending" and not holding.is_set():
                holding.set()
                await released.wait()  # A's pending post, slow at the forge
            return await super().post(**kwargs)

    poster = SlowFirst()
    backend = FakeBackend()
    engine, _clock, _counted = _with_poster(db, backend, poster)
    engine.sleep = _tick
    a = _request("job-1", status_context="ci/gate")
    b = _request("job-2", head=OTHER_HEAD, status_context="ci/gate")
    backend.script(*([Running()] * 50000), Exited(0), run_id=a.run_id)
    backend.script(Running(), Exited(0), run_id=b.run_id)
    a_task = asyncio.create_task(engine.run(a, round=0, attempt=1))
    await asyncio.wait_for(holding.wait(), 10)
    await asyncio.wait_for(engine.run(b, round=0, attempt=1), 10)
    # A's stop has recorded its end, and its post waits for A's pending one.
    await _until(lambda: _status_of(engine, a.run_id, "superseded"), "A's stop to record its end")
    released.set()
    await asyncio.wait_for(a_task, 10)
    await asyncio.wait_for(engine.settle(), 10)
    on_a = [p["state"] for p in poster.posts if p["sha"] == HEAD]
    assert on_a == ["pending", "error"], f"A's head shows {on_a[-1:]} last, its run superseded: {on_a}"
    assert engine._status_locks == {}, f"status locks left behind: {list(engine._status_locks)}"


@pg
async def test_a_run_found_ended_after_a_restart_posts_the_end_it_still_owes(db_with_migrations: DatabasePool) -> None:
    """A restart came between a run's end and its post: the job's replay of the attempt finds the run ended and
    posts its end, once."""
    await _job(db_with_migrations)
    poster = Poster()
    backend = FakeBackend()
    request = _request(status_context="ci/gate")
    engine, _clock, _counted = _with_poster(db_with_migrations, backend, poster)
    await engine._insert(request, round=0, attempt=1, queued_at=START, deadline=START + timedelta(hours=2))
    handle = await backend.start(request)
    await engine.repo.dispatched(request.run_id, external_id=handle.external_id, external_url=handle.external_url)
    await engine.repo.status_posted(request.run_id, "pending")
    assert await engine.repo.finish(request.run_id, status="passed", exit_code=0, finished_at=START)
    first = await engine.run(_request(status_context="ci/gate"), round=0, attempt=1)
    again = await engine.run(_request(status_context="ci/gate"), round=0, attempt=1)
    assert (first.status, again.status) == ("passed", "passed")
    assert [p["state"] for p in poster.posts] == ["success"], f"the end it owed, once: {poster.posts}"


@pg
async def test_a_refused_start_posts_its_end_and_leaves_the_run_it_gave_back_pending(
    db_with_migrations: DatabasePool,
) -> None:
    """Job B's start supersedes job A's live run and is refused: B's head gets ``error`` with the reason, and A, given
    back, keeps its ``pending`` until its own end."""
    db = db_with_migrations
    await _job(db, "job-1")
    await _job(db, "job-2")
    poster = Poster()
    backend = FakeBackend()
    engine, _clock, _counted = _with_poster(db, backend, poster)
    engine.sleep = _tick
    a = _request("job-1", status_context="ci/gate")
    b = _request("job-2", head=OTHER_HEAD, status_context="ci/gate")
    backend.script(*([Running()] * 50000), Exited(0), run_id=a.run_id)
    real_start = backend.start

    async def start(request: Any) -> Any:
        if request.run_id == b.run_id:
            return NoVerdict("backend_down", "the backend refused the start")
        return await real_start(request)

    backend.start = start  # type: ignore[method-assign]
    a_task = asyncio.create_task(engine.run(a, round=0, attempt=1))
    await _live(engine, a)
    await _until(lambda: _posted_on(poster, HEAD), "A's pending post")
    verdict = await asyncio.wait_for(engine.run(b, round=0, attempt=1), 10)
    await asyncio.wait_for(engine.settle(), 10)
    a_waiting = not a_task.done()
    a_task.cancel()
    await asyncio.gather(a_task, return_exceptions=True)
    on_b = [(p["state"], p["description"]) for p in poster.posts if p["sha"] == OTHER_HEAD]
    on_a = [p["state"] for p in poster.posts if p["sha"] == HEAD]
    assert verdict.status == "error" and a_waiting
    assert on_b == [("error", "the verification run gave no verdict (backend_down)")], on_b
    assert on_a == ["pending"], f"A was given back and still runs, yet its head got {on_a}"


@pg
@pytest.mark.parametrize("ends", ["no_verdict", "cancelled"])
async def test_a_run_that_ended_before_its_backend_was_asked_posts_its_end(
    db_with_migrations: DatabasePool, ends: str
) -> None:
    """A run recorded with no verdict before any backend was asked (the head moved), or a start cancelled before its
    backend was asked: its head gets ``error`` saying so, as any run's end."""
    await _job(db_with_migrations)
    poster = Poster()
    backend = FakeBackend()
    engine, _clock, _counted = _with_poster(db_with_migrations, backend, poster)
    engine.sleep = _tick
    request = _request(status_context="ci/gate")
    if ends == "no_verdict":
        await engine.no_verdict(request, round=0, attempt=1, reason="head_moved", detail="the branch moved on")
        want = "the verification run gave no verdict (head_moved)"
    else:
        recording = _recorded_never(engine, request, fails=False)
        task = asyncio.create_task(engine.run(request, round=0, attempt=1))
        await recording.wait()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await asyncio.wait_for(engine.settle(), 10)
        want = "the verification run was cancelled"
    assert [(p["state"], p["description"]) for p in poster.posts] == [("error", want)], poster.posts


@pg
async def test_a_post_that_cannot_be_recorded_never_fails_the_run(db_with_migrations: DatabasePool) -> None:
    """The forge took the status, but embry0 could not write that down: the run still gives its verdict, and the
    next post (here its end) is made as owed."""
    await _job(db_with_migrations)
    poster = Poster()
    backend = FakeBackend()
    engine, _clock, _counted = _with_poster(db_with_migrations, backend, poster)
    backend.script(Running(), Exited(0))

    async def status_posted(run_id: str, state: str) -> None:
        raise ConnectionError("the database went away")

    engine.repo.status_posted = status_posted  # type: ignore[method-assign]
    verdict = await asyncio.wait_for(engine.run(_request(status_context="ci/gate"), round=0, attempt=1), 10)
    assert verdict.status == "passed", verdict
    assert [p["state"] for p in poster.posts] == ["pending", "success"], poster.posts


@pg
async def test_an_older_run_s_late_end_never_shows_over_the_head_s_newest_run(db_with_migrations: DatabasePool) -> None:
    """Attempt 1's backend stops answering: at its queue time it is recorded backend_down, and its stop goes on in
    the background until the run's deadline. The job's attempt 2, on the same head, passes meanwhile. When attempt
    1's stop gives up, its end is kept on its row, never posted over attempt 2's success."""
    await _job(db_with_migrations)
    poster = Poster()
    backend = FakeBackend()
    engine, clock, _counted = _with_poster(db_with_migrations, backend, poster)
    engine.sleep = _tick
    first = _request(status_context="ci/gate")
    real_poll, real_find, real_cancel = backend.poll, backend.find, backend.cancel

    async def poll(request: Any, handle: Any) -> Any:
        if handle.run_id == first.run_id:
            raise ConnectionError("the backend does not answer")
        return await real_poll(request, handle)

    async def find(request: Any) -> Any:
        if request.run_id == first.run_id:
            raise ConnectionError("the backend does not answer")
        return await real_find(request)

    async def cancel(request: Any, handle: Any) -> bool:
        if handle.run_id == first.run_id:
            raise ConnectionError("the backend does not answer")
        return await real_cancel(request, handle)

    backend.poll, backend.find, backend.cancel = poll, find, cancel  # type: ignore[method-assign]
    task = asyncio.create_task(engine.run(first, round=0, attempt=1))
    await _until(lambda: _posted_on(poster, HEAD), "attempt 1's pending post")
    clock.at = START + timedelta(minutes=31)  # past its queue time, every poll having raised
    v1 = await asyncio.wait_for(task, 20)
    v2 = await asyncio.wait_for(engine.run(_request(status_context="ci/gate"), round=0, attempt=2), 20)
    clock.at = START + timedelta(hours=3)  # attempt 1's deadline passes: its stop gives up and records its end
    await asyncio.wait_for(engine.settle(), 20)
    rows = {row["attempt"]: row["status"] for row in await _rows(db_with_migrations)}
    assert ((v1.status, v1.reason), v2.status, rows) == (("error", "backend_down"), "passed", {1: "error", 2: "passed"})
    states = [p["state"] for p in poster.posts]
    assert states == ["pending", "pending", "success"], f"the head shows {states[-1]} last, attempt 2 passed: {states}"


@pg
async def test_the_posts_of_a_head_s_runs_land_in_the_order_they_were_made(db_with_migrations: DatabasePool) -> None:
    """Attempt 1 fails, and its end's post is slow at the forge when the job's attempt 2, on the same head, is
    dispatched: attempt 2's pending waits for it, so the head never shows attempt 1's end after attempt 2's
    pending."""
    await _job(db_with_migrations)
    released, holding = asyncio.Event(), asyncio.Event()

    @dataclass
    class SlowEnd(Poster):
        async def post(self, **kwargs: Any) -> StatusPost:
            if kwargs["state"] == "failure" and not holding.is_set():
                holding.set()
                await released.wait()  # attempt 1's end, slow at the forge
            return await super().post(**kwargs)

    poster = SlowEnd()
    backend = FakeBackend()
    engine, _clock, _counted = _with_poster(db_with_migrations, backend, poster)
    engine.sleep = _tick
    first = _request(status_context="ci/gate")
    backend.script(Running(), Exited(1), run_id=first.run_id)
    t1 = asyncio.create_task(engine.run(first, round=0, attempt=1))
    await asyncio.wait_for(holding.wait(), 10)
    second = _request(status_context="ci/gate")  # made after the first, as a next attempt is: a newer run id
    backend.script(Running(), Exited(0), run_id=second.run_id)
    t2 = asyncio.create_task(engine.run(second, round=0, attempt=2))
    await asyncio.wait_for(_live(engine, second), 10)
    await asyncio.sleep(0.05)  # attempt 2's pending is ready to post now
    released.set()
    v1, v2 = await asyncio.wait_for(asyncio.gather(t1, t2), 20)
    states = [p["state"] for p in poster.posts]
    assert (v1.status, v2.status) == ("failed", "passed")
    assert states == ["pending", "failure", "pending", "success"], f"the head's posts landed out of order: {states}"


@dataclass
class _Failing(Poster):
    """Takes ``pending``; answers ``code`` to every end, ``times`` times (always, for None), then takes it."""

    code: int = 502
    times: int | None = 1

    async def post(self, **kwargs: Any) -> StatusPost:
        self.posts.append(kwargs)
        ends = [p for p in self.posts if p["state"] != "pending"]
        if kwargs["state"] != "pending" and (self.times is None or len(ends) <= self.times):
            return StatusPost(kwargs["state"], ok=False, http_status=self.code, detail=f"HTTP {self.code}")
        return StatusPost(kwargs["state"], ok=True, http_status=201, detail="posted")


async def _reconcile(engine: Any) -> None:
    """A reconcile's pass, and its owed posts, which go on in the background: waited for."""
    await engine.reconcile()
    await engine.settle()


async def _passed_with_its_end_owed(db: DatabasePool, poster: Poster) -> tuple[Any, Any, Any]:
    await _job(db)
    backend = FakeBackend()
    engine, clock, _counted = _with_poster(db, backend, poster)
    backend.script(Running(), Exited(0))
    request = _request(status_context="ci/gate")
    verdict = await asyncio.wait_for(engine.run(request, round=0, attempt=1), 10)
    assert verdict.status == "passed", verdict
    return engine, clock, request


@pg
async def test_an_end_whose_post_failed_is_posted_again_by_the_reconcile(db_with_migrations: DatabasePool) -> None:
    """The run passes and the forge answers 502 to its end's post: the head would show pending for good. The
    reconcile's pass posts it again once the backoff since that try has passed, and then owes nothing more."""
    poster = _Failing()
    engine, clock, request = await _passed_with_its_end_owed(db_with_migrations, poster)
    (row,) = await _rows(db_with_migrations)
    assert row["status_posted"] == "pending", row["status_posted"]
    clock.at += timedelta(minutes=5)
    await _reconcile(engine)
    assert [p["state"] for p in poster.posts] == ["pending", "success"], "posted again before its backoff"
    clock.at += timedelta(minutes=6)
    await _reconcile(engine)
    await _reconcile(engine)
    (row,) = await _rows(db_with_migrations)
    assert [p["state"] for p in poster.posts] == ["pending", "success", "success"], poster.posts
    assert row["status_posted"] == "success", row["status_posted"]


@pg
@pytest.mark.parametrize(("code", "tries"), [(502, 6), (403, 1)])
async def test_an_owed_post_backs_off_and_gives_up(db_with_migrations: DatabasePool, code: int, tries: int) -> None:
    """A post that keeps failing is tried again on a backoff that doubles, at most six tries in all; one the forge
    refused (the credential may not post) is not made again: the readiness check says why."""
    poster = _Failing(code=code, times=None)
    engine, clock, _request_ = await _passed_with_its_end_owed(db_with_migrations, poster)
    for _ in range(40):
        clock.at += timedelta(hours=1)
        await _reconcile(engine)
    ends = [p for p in poster.posts if p["state"] == "success"]
    assert len(ends) == tries, f"HTTP {code}: {len(ends)} tries"


@pg
async def test_an_older_run_of_a_head_owes_no_post(db_with_migrations: DatabasePool) -> None:
    """An older run's end whose post failed owes nothing once a newer run of its head exists: the head shows the
    newer run's state."""
    poster = _Failing()
    engine, clock, _request_ = await _passed_with_its_end_owed(db_with_migrations, poster)
    newer = _request(status_context="ci/gate")
    await engine._insert(newer, round=0, attempt=2, queued_at=START, deadline=START + timedelta(hours=2))
    await engine.repo.note(newer.run_id, {"request": _kept_request(newer)})
    clock.at += timedelta(hours=1)
    await _reconcile(engine)
    assert [p["state"] for p in poster.posts] == ["pending", "success"], poster.posts


@pg
async def test_an_owed_post_waits_twice_as_long_after_each_try(db_with_migrations: DatabasePool) -> None:
    """The backoff doubles: ten minutes after the end's failed post, then twenty after that try."""
    poster = _Failing(times=None)
    engine, clock, _request_ = await _passed_with_its_end_owed(db_with_migrations, poster)

    def ends() -> int:
        return len([p for p in poster.posts if p["state"] == "success"])

    clock.at += timedelta(minutes=11)
    await _reconcile(engine)
    clock.at += timedelta(minutes=19)
    await _reconcile(engine)
    before_twenty = ends()
    clock.at += timedelta(minutes=2)
    await _reconcile(engine)
    assert (before_twenty, ends()) == (2, 3), f"{before_twenty} ends 19 minutes after the try, then {ends()}"


@pg
async def test_an_end_posted_again_by_a_replay_counts_as_a_try(db_with_migrations: DatabasePool) -> None:
    """The end's post failed, and the job's replay of the attempt (a restart) posts it again: that post is a try of
    the six too, so the reconcile's re-posts never add up past them."""
    poster = _Failing(times=None)
    engine, _clock, _request_ = await _passed_with_its_end_owed(db_with_migrations, poster)
    await engine.run(_request(status_context="ci/gate"), round=0, attempt=1)
    (row,) = await _rows(db_with_migrations)
    report = row["report"] if isinstance(row["report"], dict) else json.loads(row["report"])
    ends = [p["state"] for p in poster.posts if p["state"] != "pending"]
    assert (ends, report["status_post"]["tries"]) == (["success", "success"], 2), (ends, report["status_post"])


@pg
async def test_an_owed_post_whose_try_cannot_be_counted_is_not_made(db_with_migrations: DatabasePool) -> None:
    """The tries are counted on the row before each post: when that record cannot be written, the post is not made,
    so a forge that keeps failing is never posted to more than the tries allow, whatever the database does."""
    poster = _Failing(times=None)
    engine, clock, _request_ = await _passed_with_its_end_owed(db_with_migrations, poster)
    note = engine.repo.note

    async def unwritable(run_id: str, values: Any) -> Any:
        if "status_post" in dict(values):
            raise RuntimeError("the report cannot be written")
        return await note(run_id, values)

    engine.repo.note = unwritable  # type: ignore[method-assign]
    for _ in range(30 * 6):  # thirty hours of reconciles, every ten minutes
        clock.at += timedelta(minutes=10)
        await _reconcile(engine)
    ends = [p for p in poster.posts if p["state"] == "success"]
    assert len(ends) == 1, f"{len(ends)} posts of one end while its tries could not be counted"


@pg
async def test_a_slow_forge_never_holds_the_reconcile_s_stops(db_with_migrations: DatabasePool) -> None:
    """The owed posts go on in the background, one pass at a time: a forge that takes minutes to answer (its
    client's retries) never holds the reconcile, whose next pass stops an ended job's run meanwhile. It starts no
    second pass of posts while the first is going, so an outage never piles up passes, one per reconcile, each
    waiting on the same heads."""
    poster = _Failing(times=None)
    engine, clock, _request_ = await _passed_with_its_end_owed(db_with_migrations, poster)
    second = _request(status_context="ci/gate", head="c" * 40)  # a second owed end, on a head of its own
    engine.backends["github_workflow"].script(Running(), Exited(0), run_id=second.run_id)  # type: ignore[attr-defined]
    await asyncio.wait_for(engine.run(second, round=0, attempt=1), 10)
    released, calls, passes = asyncio.Event(), [0], [0]
    post_owed = engine._post_owed

    async def counted_pass() -> int:
        passes[0] += 1
        return await post_owed()

    engine._post_owed = counted_pass  # type: ignore[method-assign]

    class Slow(Poster):
        async def post(self, **kwargs: Any) -> StatusPost:
            calls[0] += 1
            await released.wait()
            return StatusPost(kwargs["state"], ok=True, http_status=201, detail="posted")

    engine.statuses = Slow()
    clock.at += timedelta(minutes=11)
    try:
        await asyncio.wait_for(engine.reconcile(), 2)
        await _job(db_with_migrations, "job-2", "completed")
        ended_job_s = _request(job_id="job-2", head=OTHER_HEAD)
        await engine._insert(ended_job_s, round=0, attempt=1, queued_at=START, deadline=START + timedelta(hours=2))
        taken = await asyncio.wait_for(engine.reconcile(), 2)
        await asyncio.sleep(0.2)  # time for a second pass to reach the forge, if one started
        held = (calls[0], passes[0])
    except TimeoutError:
        pytest.fail("the reconcile waited for the forge")
    finally:
        released.set()
    await engine.settle()
    stopped = ((await engine.repo.get(ended_job_s.run_id)) or {}).get("status")
    assert (taken, stopped) == (1, "cancelled"), (taken, stopped)
    assert held == (1, 1), f"{held[0]} posts, {held[1]} passes started while the forge held the first post"
    assert calls[0] == 2, f"{calls[0]} posts for two owed ends"


@pg
async def test_an_end_owed_under_an_older_context_is_posted_again(db_with_migrations: DatabasePool) -> None:
    """A run's end post under ``ci/a`` failed, and a newer run of the head runs under ``ci/b`` (the section changed,
    or a run again read a new one): ``ci/a`` still gets its end, since only a newer run under the same context says
    what the head shows there, and a status a branch protection requires would otherwise stay pending."""
    await _job(db_with_migrations)
    poster = _Failing()
    backend = FakeBackend()
    engine, clock, _counted = _with_poster(db_with_migrations, backend, poster)
    backend.script(Running(), Exited(1))
    await asyncio.wait_for(engine.run(_request(status_context="ci/a"), round=0, attempt=1), 10)
    newer = _request(status_context="ci/b")
    backend.script(Running(), Exited(0), run_id=newer.run_id)
    await asyncio.wait_for(engine.run(newer, round=0, attempt=2), 10)
    clock.at += timedelta(minutes=11)
    await _reconcile(engine)
    by_context: dict[str, list[str]] = {}
    for post in poster.posts:
        by_context.setdefault(post["context"], []).append(post["state"])
    assert by_context == {"ci/a": ["pending", "failure", "failure"], "ci/b": ["pending", "success"]}, by_context


class _Raises(Poster):
    """Takes ``pending``; every end's post raises (a forge client that gave up): nothing is recorded after it."""

    async def post(self, **kwargs: Any) -> StatusPost:
        self.posts.append(kwargs)
        if kwargs["state"] != "pending":
            raise RuntimeError("the forge could not be reached")
        return StatusPost(kwargs["state"], ok=True, http_status=201, detail="posted")


@pg
async def test_the_count_before_each_try_alone_bounds_the_tries(db_with_migrations: DatabasePool) -> None:
    """A forge whose every end post raises leaves no record after a post: only the count written before each try
    says how many there were. Thirty hours of reconciles make the end's own post and six tries, no more."""
    poster = _Raises()
    await _job(db_with_migrations)
    backend = FakeBackend()
    engine, clock, _counted = _with_poster(db_with_migrations, backend, poster)
    backend.script(Running(), Exited(0))
    await asyncio.wait_for(engine.run(_request(status_context="ci/gate"), round=0, attempt=1), 10)
    for _ in range(30 * 6):
        clock.at += timedelta(minutes=10)
        await _reconcile(engine)
    ends = [p for p in poster.posts if p["state"] == "success"]
    assert len(ends) == 7, f"{len(ends)} posts of one end: its own, then six counted tries"


@pg
async def test_an_owed_try_never_overwrites_a_post_the_forge_took(db_with_migrations: DatabasePool) -> None:
    """The owed pass reads its rows once, then takes them one at a time, for as long as the forge takes. Another post
    of the same end lands meanwhile (a replay of the attempt) and the forge takes it: the pass reads the row again
    under the head's lock when its turn comes, finds the end posted, and neither counts a try nor posts."""
    poster = _Failing(times=1)
    engine, clock, request = await _passed_with_its_end_owed(db_with_migrations, poster)
    read = engine.repo.owed_status_posts

    async def then_a_replay_posts(*a: Any, **kw: Any) -> Any:
        rows = await read(*a, **kw)
        await engine._post_status(request, request.run_id)  # the replay's post, taken
        return rows

    engine.repo.owed_status_posts = then_a_replay_posts  # type: ignore[method-assign]
    clock.at += timedelta(minutes=11)
    await _reconcile(engine)
    (row,) = await _rows(db_with_migrations)
    report = row["report"] if isinstance(row["report"], dict) else json.loads(row["report"])
    record = report["status_post"]
    ends = [p["state"] for p in poster.posts if p["state"] != "pending"]
    assert (row["status_posted"], record.get("ok"), ends) == ("success", True, ["success", "success"]), (
        f"the forge took the end, and the row says {record}; posts {ends}"
    )


@pg
async def test_an_owed_end_never_lands_over_a_run_that_starts_during_the_pass(db_with_migrations: DatabasePool) -> None:
    """The pass reads its rows, then a newer run of the head starts and posts ``pending``. When the pass's turn comes it
    reads the head's newest run again under the lock: the older run's owed end is not posted over the newer run."""
    poster = _Failing(times=1)
    engine, clock, _first = await _passed_with_its_end_owed(db_with_migrations, poster)
    read, second, mark = engine.repo.owed_status_posts, _request(status_context="ci/gate"), []

    async def then_a_newer_run_starts(*a: Any, **kw: Any) -> Any:
        rows = await read(*a, **kw)
        if not mark:
            mark.append(len(poster.posts))
            await engine._insert(second, round=0, attempt=2, queued_at=clock.at, deadline=clock.at + timedelta(hours=2))
            await engine.repo.note(second.run_id, {"request": _kept_request(second)})
            await engine.repo.dispatched(second.run_id, external_id="77", external_url="https://fake.invalid/runs/77")
            await engine._post_status(second, second.run_id)
        return rows

    engine.repo.owed_status_posts = then_a_newer_run_starts  # type: ignore[method-assign]
    clock.at += timedelta(minutes=11)
    await _reconcile(engine)
    after = [p["state"] for p in poster.posts[mark[0] :]]
    assert after == ["pending"], f"the older run's owed end posted over the newer run's pending: {after}"


@pg
async def test_an_owed_try_waits_out_the_backoff_of_a_try_made_during_the_pass(
    db_with_migrations: DatabasePool,
) -> None:
    """The pass reads its rows; a replay then posts the same end, and the forge fails it again: a second try, just
    now. When the pass's turn comes, the row read again says the next try is twenty minutes off: no try now, and the
    replay's count stands."""
    poster = _Failing(times=None)
    engine, clock, request = await _passed_with_its_end_owed(db_with_migrations, poster)
    read = engine.repo.owed_status_posts

    async def then_a_replay_posts(*a: Any, **kw: Any) -> Any:
        rows = await read(*a, **kw)
        await engine._post_status(request, request.run_id)  # the replay's post: failed again
        return rows

    engine.repo.owed_status_posts = then_a_replay_posts  # type: ignore[method-assign]
    clock.at += timedelta(minutes=11)
    await _reconcile(engine)
    (row,) = await _rows(db_with_migrations)
    report = row["report"] if isinstance(row["report"], dict) else json.loads(row["report"])
    ends = [p["state"] for p in poster.posts if p["state"] != "pending"]
    tries = report["status_post"]["tries"]
    assert (ends, tries) == (["success", "success"], 2), f"posts {ends}, tries recorded {tries}"


@pg
async def test_each_owed_try_is_stamped_with_its_own_time(db_with_migrations: DatabasePool) -> None:
    """A pass of two owed ends whose first post takes half an hour (the client's retries) and raises: the second
    run's try is counted at the time it is made, not the pass's start, so its backoff runs from its own try."""
    await _job(db_with_migrations)
    poster = _Failing(times=None)
    backend = FakeBackend()
    engine, clock, _counted = _with_poster(db_with_migrations, backend, poster)
    requests = [_request(status_context="ci/gate", head=head) for head in (HEAD, OTHER_HEAD)]
    for request in requests:
        backend.script(Running(), Exited(0), run_id=request.run_id)
        await asyncio.wait_for(engine.run(request, round=0, attempt=1), 10)

    class SlowThenRaises(Poster):
        async def post(self, **kwargs: Any) -> StatusPost:
            self.posts.append(kwargs)
            clock.at += timedelta(minutes=30)
            raise RuntimeError("the forge could not be reached")

    engine.statuses = SlowThenRaises()
    clock.at += timedelta(minutes=11)
    started = clock.at
    await _reconcile(engine)
    second = (await engine.repo.get(requests[1].run_id)) or {}
    report = second["report"] if isinstance(second["report"], dict) else json.loads(second["report"])
    at = datetime.fromisoformat(report["status_post"]["at"])
    assert at == started + timedelta(minutes=30), f"the second try is stamped {at}, the pass began {started}"


@pg
async def test_an_end_owed_beside_a_newer_run_that_never_wrote_its_request_is_posted(
    db_with_migrations: DatabasePool,
) -> None:
    """Run 1's end post under ``ci/a`` failed. Run 2 of the head reads a section naming ``ci/b``, and its request's
    write fails: it ends ``engine_error`` with no request. A run with no request counts as the newest under every
    context only while it is queued, so ``ci/a`` still gets its end."""
    await _job(db_with_migrations)
    poster = _Failing(times=1)
    backend = FakeBackend()
    engine, clock, _counted = _with_poster(db_with_migrations, backend, poster)
    backend.script(Running(), Exited(1))
    await asyncio.wait_for(engine.run(_request(status_context="ci/a"), round=0, attempt=1), 10)
    newer, note = _request(status_context="ci/b"), engine.repo.note

    async def request_unwritable(run_id: str, values: Any) -> Any:
        if run_id == newer.run_id and "request" in dict(values):
            raise RuntimeError("the database blinked")
        return await note(run_id, values)

    engine.repo.note = request_unwritable  # type: ignore[method-assign]
    try:
        await asyncio.wait_for(engine.run(newer, round=0, attempt=2), 10)
    except RuntimeError:
        pass
    engine.repo.note = note  # type: ignore[method-assign]
    await engine.settle()
    clock.at += timedelta(minutes=11)
    await _reconcile(engine)
    by_context: dict[str, list[str]] = {}
    for post in poster.posts:
        by_context.setdefault(post["context"], []).append(post["state"])
    assert by_context.get("ci/a") == ["pending", "failure", "failure"], by_context


@pg
async def test_a_readable_stopping_row_past_its_deadline_is_still_stopped_and_posted(
    db_with_migrations: DatabasePool,
) -> None:
    """A stopping row whose request this release reads is still stopped at its backend (one more cancel) and its end
    posted, past its deadline too: only a row whose request cannot be read is ended without its stop."""
    await _job(db_with_migrations)
    poster = Poster()
    backend = FakeBackend()
    engine, clock, _counted = _with_poster(db_with_migrations, backend, poster)
    request = _request(status_context="ci/gate")
    cancelled = Ending("cancelled", None, "its job was cancelled")
    await _left_stopping(engine, backend, request, cancelled, deadline=timedelta(hours=1))
    clock.at = START + timedelta(hours=1, seconds=1)
    await engine.reconcile()
    await engine.settle()
    row = await engine.repo.get(request.run_id) or {}
    states = [p["state"] for p in poster.posts]
    assert (row.get("status"), request.run_id in backend.cancelled, states) == ("cancelled", True, ["error"]), (
        f"a readable stopping row past its deadline: {row.get('status')}, cancelled at its backend"
        f" {request.run_id in backend.cancelled}, posts {states}"
    )


@pg
async def test_an_owed_post_that_cannot_be_made_is_noted_once(db_with_migrations: DatabasePool) -> None:
    """A run whose kept request this release cannot read ended with its end not posted (here, a stop the reconcile
    ended past its deadline): the owed pass lists it for a day, and no post can be made without the validated
    request. It is noted once, at info, and skipped quietly on every later pass, not warned about with a traceback
    every ten minutes."""
    await _job(db_with_migrations)
    poster = Poster()
    backend = FakeBackend()
    engine, clock, _counted = _with_poster(db_with_migrations, backend, poster)
    request = _request(status_context="ci/gate")
    await _left_stopping(engine, backend, request, Ending("cancelled"), deadline=timedelta(hours=1))
    await engine.repo.status_posted(request.run_id, "pending")
    refused = {"command": "x", "timeout_minutes": 9999, "status_context": "ci/gate"}  # its context still on the row
    await engine.repo.note(
        request.run_id, {"request": {"repo": "acme/backend", "forge": "github", "settings": refused}}
    )
    clock.at = START + timedelta(hours=1, seconds=1)
    with capture_logs() as logs:
        for _ in range(7):  # the first ends the row, its end owed; its stop's read warns once
            await _reconcile(engine)
            clock.at += timedelta(minutes=10)
    events = [e["event"] for e in logs if e.get("run_id") == request.run_id]
    warned = events.count("verification_run_request_unreadable")
    noted = events.count("verification_status_post_unreadable")
    abandoned = [e for e in logs if e["event"] == "verification_status_posts_unretried"]
    assert (warned, noted, poster.posts) == (1, 1, []), (
        f"seven passes: {warned} warnings (the stop's own read included), {noted} notes, posts {poster.posts}"
    )
    assert abandoned == [], f"a pass stopped at the row it cannot post, leaving the rest unposted: {abandoned}"


@pytest.mark.parametrize(
    ("status", "state"),
    [
        ("passed", "success"),
        ("failed", "failure"),
        ("timed_out", "failure"),
        ("error", "error"),
        ("running", "pending"),
    ],
)
def test_each_status_posts_the_state_that_says_it(status: str, state: str) -> None:
    assert state_of(status) == state


# --- the production poster ------------------------------------------------------------------------------------------


class _Response:
    def __init__(self, status_code: int, headers: dict[str, str] | None = None) -> None:
        self.status_code = status_code
        self.headers = headers or {}


class _Client:
    def __init__(self, status_code: int) -> None:
        self.status_code = status_code
        self.calls: list[tuple[str, str, dict[str, Any]]] = []
        #: The answer to give instead of a bare status, when a test needs its headers.
        self.response: Any = None

    async def post(self, path: str, **kwargs: Any) -> Any:
        self.calls.append(("POST", path, kwargs))
        return self.response or _Response(self.status_code)

    async def request(self, method: str, path: str, **kwargs: Any) -> Any:
        self.calls.append((method, path, kwargs))
        return self.response or _Response(self.status_code)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("code", "ok", "refused"),
    [(201, True, False), (401, False, True), (403, False, True), (404, False, True), (500, False, False)],
)
async def test_github_statuses_are_posted_with_the_repository_s_forge_credential(
    code: int, ok: bool, refused: bool
) -> None:
    client = _Client(code)
    access = type("Access", (), {"github_token": "", "config": None, "credential_resolver": object()})()
    with patch("embry0.execution.github_client.GitHubClient", return_value=client) as made:
        post = await ForgeStatusPoster(access).post(
            repo="acme/backend",
            forge="github",
            sha=HEAD,
            state="failure",
            context="ci/gate",
            description="x" * 400,
            target_url="https://run",
        )
    assert made.call_args.kwargs["credential_resolver"] is access.credential_resolver, "the repository's credential"
    method, path, kwargs = client.calls[0]
    assert (method, path) == ("POST", f"/repos/acme/backend/statuses/{HEAD}")
    assert kwargs["json"]["state"] == "failure" and kwargs["json"]["context"] == "ci/gate"
    assert len(kwargs["json"]["description"]) <= 140, "GitHub keeps 140 characters of a description"
    assert (post.ok, post.refused) == (ok, refused), post
    if refused:
        assert "Commit statuses: write" in post.detail


@pytest.mark.asyncio
async def test_gitlab_statuses_use_its_own_states_and_path() -> None:
    client = _Client(201)
    access = type("Access", (), {"github_token": "", "config": object(), "credential_resolver": object()})()
    with patch("embry0.execution.gitlab_client.make_gitlab_client", return_value=client):
        post = await ForgeStatusPoster(access).post(
            repo="group/app", forge="gitlab", sha=HEAD, state="error", context="ci/gate", description="d", target_url=""
        )
    method, path, kwargs = client.calls[0]
    assert (method, path) == ("POST", f"/projects/group%2Fapp/statuses/{HEAD}"), path
    assert kwargs["json"] == {"state": "failed", "name": "ci/gate", "description": "d"}, kwargs["json"]
    assert post.ok


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "headers",
    [{"x-ratelimit-remaining": "0"}, {"retry-after": "60"}, {"x-ratelimit-remaining": "0", "retry-after": "60"}],
)
async def test_a_rate_limited_403_is_a_failed_post_not_a_refused_credential(headers: dict[str, str]) -> None:
    """GitHub answers a rate limit with 403 and a rate-limit signal, a status that otherwise means the credential
    may not post: the post failed, to make again, and nothing says the credential lacks a permission."""
    import httpx

    client = _Client(403)
    client.response = httpx.Response(403, headers=headers, json={"message": "API rate limit exceeded"})
    access = type("Access", (), {"github_token": "", "config": None, "credential_resolver": object()})()
    with patch("embry0.execution.github_client.GitHubClient", return_value=client):
        post = await ForgeStatusPoster(access).post(
            repo="acme/backend",
            forge="github",
            sha=HEAD,
            state="pending",
            context="ci/gate",
            description="d",
            target_url="",
        )
    assert (post.ok, post.refused, getattr(post, "rate_limited", None)) == (False, False, True), post
    assert "Commit statuses" not in post.detail and "rate limit" in post.detail, post.detail
    assert post.as_record(context="ci/gate")["refused"] is False
