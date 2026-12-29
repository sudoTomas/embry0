from typing import Any

import pytest

from embry0.storage.database import DatabasePool
from embry0.storage.repositories.jobs import JobsRepository, StatusTransitionConflict
from embry0.storage.schemas import JobStatus

pytestmark = pytest.mark.requires_postgres


@pytest.fixture
async def jobs_repo(db_with_migrations: DatabasePool) -> JobsRepository:
    return JobsRepository(db_with_migrations)


@pytest.mark.asyncio
async def test_create_and_get_job(jobs_repo: JobsRepository):
    job_id = await jobs_repo.create(repo="owner/repo", task="Fix the bug")
    assert job_id.startswith("job-")

    job = await jobs_repo.get(job_id)
    assert job is not None
    assert job["repo"] == "owner/repo"
    assert job["task"] == "Fix the bug"
    assert job["status"] == "pending"
    assert job["total_cost_usd"] == 0.0


@pytest.mark.asyncio
async def test_list_jobs_with_filter(jobs_repo: JobsRepository):
    await jobs_repo.create(repo="a/b", task="Task 1")
    await jobs_repo.create(repo="a/b", task="Task 2")
    await jobs_repo.create(repo="c/d", task="Task 3")

    rows, total = await jobs_repo.list_all(repo="a/b")
    assert total >= 2
    assert len(rows) >= 2


@pytest.mark.asyncio
async def test_update_job(jobs_repo: JobsRepository):
    job_id = await jobs_repo.create(repo="a/b", task="Task")
    await jobs_repo.update(job_id, status=JobStatus.RUNNING)

    job = await jobs_repo.get(job_id)
    assert job is not None
    assert job["status"] == "running"


@pytest.mark.asyncio
async def test_current_stage_defaults_null_and_is_updatable(jobs_repo: JobsRepository):
    """Migration 35: current_stage starts NULL (legacy-row shape) and accepts
    plain updates without a status transition."""
    job_id = await jobs_repo.create(repo="a/b", task="Task")

    job = await jobs_repo.get(job_id)
    assert job is not None
    assert job["current_stage"] is None

    await jobs_repo.update(job_id, current_stage="triage_complete")
    job = await jobs_repo.get(job_id)
    assert job is not None
    assert job["current_stage"] == "triage_complete"


@pytest.mark.asyncio
async def test_increment_cost(jobs_repo: JobsRepository):
    job_id = await jobs_repo.create(repo="a/b", task="Task")
    await jobs_repo.increment_cost(job_id, 1.50)
    await jobs_repo.increment_cost(job_id, 0.75)

    job = await jobs_repo.get(job_id)
    assert job is not None
    assert abs(job["total_cost_usd"] - 2.25) < 0.001


@pytest.mark.asyncio
async def test_get_nonexistent_job(jobs_repo: JobsRepository):
    job = await jobs_repo.get("job-doesnotexist")
    assert job is None


@pytest.mark.asyncio
async def test_update_same_status_logs_debug_no_op(jobs_repo: JobsRepository, capsys):
    """update() with same status logs a debug-level 'no-op' marker for observability.

    Uses capsys (not caplog) because this project's structlog writes to stdout
    via PrintLoggerFactory. See Plan A Task 2 for the same pattern.
    """
    job_id = await jobs_repo.create(repo="o/r", task="t")
    await jobs_repo.update(job_id, status=JobStatus.RUNNING)

    # Drain any output from the first update
    capsys.readouterr()

    # Same status — should be a no-op and emit the debug marker
    await jobs_repo.update(job_id, status=JobStatus.RUNNING)

    captured = capsys.readouterr()
    assert "job_status_update_noop" in captured.out, (
        f"Expected 'job_status_update_noop' log on stdout. Got: {captured.out!r}"
    )


@pytest.mark.asyncio
async def test_append_log_event_returns_monotonic_seq(jobs_repo):
    """append_log_event returns the inserted row's id. Successive inserts are
    monotonically increasing — the id is the event_seq the WS client will use
    as a cursor."""
    job_id = await jobs_repo.create(repo="o/r", task="t")
    seq1 = await jobs_repo.append_log_event(job_id, {"type": "progress", "n": 1})
    seq2 = await jobs_repo.append_log_event(job_id, {"type": "progress", "n": 2})
    seq3 = await jobs_repo.append_log_event(job_id, {"type": "progress", "n": 3})

    assert isinstance(seq1, int) and seq1 > 0
    assert seq2 > seq1
    assert seq3 > seq2


def test_status_transition_conflict_is_runtime_error():
    """StatusTransitionConflict must subclass RuntimeError (spec §4.6)."""
    exc = StatusTransitionConflict("test message")
    assert isinstance(exc, RuntimeError)
    assert "test message" in str(exc)


@pytest.mark.asyncio
async def test_cas_valid_transition_succeeds(jobs_repo: JobsRepository):
    """A valid status transition applies correctly via the CAS path."""
    job_id = await jobs_repo.create(repo="test/repo", task="cas test")
    await jobs_repo.update(job_id, status="running")
    result = await jobs_repo.get(job_id)
    assert result is not None
    assert result["status"] == "running"

    await jobs_repo.update(job_id, status="completed")
    result = await jobs_repo.get(job_id)
    assert result is not None
    assert result["status"] == "completed"


@pytest.mark.asyncio
async def test_get_log_events_filters_by_since_seq(jobs_repo):
    """get_log_events(..., since_seq=N) returns only rows with id > N.

    Enables the WS replay cursor — client reconnects with its last-seen seq
    and only gets newer events."""
    job_id = await jobs_repo.create(repo="o/r", task="t")
    seq1 = await jobs_repo.append_log_event(job_id, {"type": "progress", "n": 1})
    seq2 = await jobs_repo.append_log_event(job_id, {"type": "progress", "n": 2})
    seq3 = await jobs_repo.append_log_event(job_id, {"type": "progress", "n": 3})

    all_events = await jobs_repo.get_log_events(job_id)
    assert len(all_events) == 3

    # since_seq=seq1 — return only events after the first (seq2 and seq3)
    after_first = await jobs_repo.get_log_events(job_id, since_seq=seq1)
    assert len(after_first) == 2
    returned_ids = {e["id"] for e in after_first}
    assert returned_ids == {seq2, seq3}

    # since_seq=seq3 — return nothing (nothing newer)
    after_last = await jobs_repo.get_log_events(job_id, since_seq=seq3)
    assert after_last == []


@pytest.mark.asyncio
async def test_create_derives_git_context_from_repo(jobs_repo):
    job_id = await jobs_repo.create(repo="owner/repo", task="Fix the bug")
    job = await jobs_repo.get(job_id)
    assert job["repo"] == "owner/repo"
    assert job["context"] == {"type": "git", "repo": "owner/repo"}


@pytest.mark.asyncio
async def test_create_repo_less_job_with_context(jobs_repo):
    job_id = await jobs_repo.create(task="Research the market", context={"type": "none"})
    job = await jobs_repo.get(job_id)
    assert job["repo"] is None
    assert job["context"] == {"type": "none"}


@pytest.mark.asyncio
async def test_create_derives_none_context_when_repo_and_context_omitted(jobs_repo):
    job_id = await jobs_repo.create(task="Research the market")
    job = await jobs_repo.get(job_id)
    assert job["repo"] is None
    assert job["context"] == {"type": "none"}


# ---- RAV-1271: terminal statuses always stamp finished_at -------------------


@pytest.mark.asyncio
async def test_terminal_status_without_finished_at_gets_stamped(jobs_repo: JobsRepository):
    """Structural invariant: a bare update(status="completed") — the exact
    write the corrupt qa_ask_user path produced — must stamp finished_at."""
    job_id = await jobs_repo.create(repo="a/b", task="Task")
    await jobs_repo.update(job_id, status=JobStatus.RUNNING)

    await jobs_repo.update(job_id, status=JobStatus.COMPLETED)

    job = await jobs_repo.get(job_id)
    assert job is not None
    assert job["status"] == "completed"
    assert job["finished_at"] is not None


@pytest.mark.asyncio
async def test_terminal_status_keeps_caller_supplied_finished_at(jobs_repo: JobsRepository):
    """An explicit finished_at wins over the invariant stamp."""
    from datetime import UTC, datetime

    explicit = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
    job_id = await jobs_repo.create(repo="a/b", task="Task")
    await jobs_repo.update(job_id, status=JobStatus.RUNNING)

    await jobs_repo.update(job_id, status=JobStatus.FAILED, finished_at=explicit)

    job = await jobs_repo.get(job_id)
    assert job is not None
    assert job["finished_at"] == explicit


@pytest.mark.asyncio
async def test_post_terminal_transition_does_not_move_finished_at(jobs_repo: JobsRepository):
    """completed → pr_merged must keep the original finished_at."""
    job_id = await jobs_repo.create(repo="a/b", task="Task")
    await jobs_repo.update(job_id, status=JobStatus.RUNNING)
    await jobs_repo.update(job_id, status=JobStatus.COMPLETED)

    first = (await jobs_repo.get(job_id))["finished_at"]
    assert first is not None

    await jobs_repo.update(job_id, status=JobStatus.PR_MERGED)
    assert (await jobs_repo.get(job_id))["finished_at"] == first


@pytest.mark.asyncio
async def test_cas_transition_to_terminal_stamps_finished_at(jobs_repo: JobsRepository):
    """cas_transition_on_conn to a terminal status stamps finished_at too."""
    job_id = await jobs_repo.create(repo="a/b", task="Task")
    await jobs_repo.update(job_id, status=JobStatus.RUNNING)

    async with jobs_repo._db.transaction() as conn:
        ok = await jobs_repo.cas_transition_on_conn(conn, job_id, JobStatus.FAILED, {JobStatus.RUNNING})
    assert ok is True

    job = await jobs_repo.get(job_id)
    assert job is not None
    assert job["status"] == "failed"
    assert job["finished_at"] is not None


@pytest.mark.asyncio
async def test_fail_orphaned_stamps_finished_at_on_every_row_it_fails(jobs_repo: JobsRepository):
    """#345: the boot-time sweep is raw SQL and must keep the invariant
    itself. Without finished_at an orphaned job has no duration, so the
    job-duration histogram never observed it."""
    queued = await jobs_repo.create(repo="a/b", task="queued")
    running = await jobs_repo.create(repo="a/b", task="running")
    await jobs_repo.update(running, status=JobStatus.RUNNING)

    await jobs_repo.fail_orphaned("ERR_ORPHANED", "restarted", never_started_message="never started")

    for job_id in (queued, running):
        job = await jobs_repo.get(job_id)
        assert job is not None and job["status"] == "failed"
        assert job["finished_at"] is not None, f"fail_orphaned left finished_at NULL on a {job['task']} job"


@pytest.mark.asyncio
@pytest.mark.changes_schema
async def test_paused_job_expiry_without_a_jobs_repo_stamps_finished_at(jobs_repo: JobsRepository):
    """#345: the reaper's raw-SQL expiry fallback is the other write path
    that sets a terminal status outside update()."""
    from unittest.mock import AsyncMock, MagicMock

    from embry0.execution.image_manager import ContainerReaper

    db = jobs_repo._db
    job_id = await jobs_repo.create(repo="a/b", task="paused")
    await jobs_repo.update(job_id, status=JobStatus.RUNNING)
    await jobs_repo.update(job_id, status=JobStatus.PAUSED)
    # Age it past the TTL; the trigger would overwrite a plain updated_at write.
    await db.execute("ALTER TABLE jobs DISABLE TRIGGER trg_jobs_updated_at")
    await db.execute("UPDATE jobs SET updated_at = NOW() - INTERVAL '3 hours' WHERE job_id = $1", job_id)
    await db.execute("ALTER TABLE jobs ENABLE TRIGGER trg_jobs_updated_at")
    runtime = MagicMock()
    runtime.client.run_cmd = AsyncMock()
    reaper = ContainerReaper(runtime, db=db, paused_ttl_hours=1, jobs_repo=None, sandbox_manager=AsyncMock())

    await reaper._expire_paused_jobs()

    job = await jobs_repo.get(job_id)
    assert job is not None and job["status"] == "expired"
    assert job["finished_at"] is not None, "the expiry fallback left finished_at NULL on an expired job"


def test_every_raw_terminal_job_write_stamps_finished_at():
    """#345: a terminal status must always carry finished_at, whichever
    path writes it. update() and cas_transition_on_conn() add it
    structurally; any SQL that writes a terminal job status literally has to
    name finished_at in the same statement. A new raw writer that forgets it
    fails here, not in a dashboard weeks later."""
    import re
    from pathlib import Path

    import embry0

    terminal = "|".join(
        sorted(
            s.value
            for s in (JobStatus.COMPLETED, JobStatus.PARTIAL, JobStatus.FAILED, JobStatus.CANCELLED, JobStatus.EXPIRED)
        )
    )
    # UPDATE jobs ... SET ... status = '<terminal>' ... up to the WHERE.
    statement = re.compile(
        r"UPDATE\s+jobs\b(?P<body>(?:(?!WHERE).)*?\bstatus\s*=\s*'(?:" + terminal + r")'(?:(?!WHERE).)*)WHERE",
        re.IGNORECASE | re.DOTALL,
    )
    root = Path(embry0.__file__).parent
    offenders: list[str] = []
    seen = 0
    for path in root.rglob("*.py"):
        if "migrations" in path.parts:
            continue  # history: what a migration wrote is fixed, and 88 backfills it
        # Join adjacent string literals so a statement split across lines reads whole.
        text = re.sub(r"\"\s*\n\s*\"", "", path.read_text())
        for match in statement.finditer(text):
            seen += 1
            if "finished_at" not in match.group("body"):
                offenders.append(f"{path.relative_to(root)}: {' '.join(match.group(0).split())[:160]}")
    assert seen >= 2, f"the scan found only {seen} raw terminal writes; it is no longer measuring anything"
    assert not offenders, "raw SQL sets a terminal job status without finished_at:\n" + "\n".join(offenders)


@pytest.mark.asyncio
async def test_fetch_statuses_returns_only_known_jobs(jobs_repo: JobsRepository):
    """#274: the volume reaper maps owning job ids to statuses; an id with no
    row must be absent (not defaulted) so it reads as an unknown owner."""
    running = await jobs_repo.create(repo="a/b", task="t1")
    await jobs_repo.update(running, status="running")
    pending = await jobs_repo.create(repo="a/b", task="t2")

    statuses = await jobs_repo.fetch_statuses([running, pending, "job-doesnotexist"])

    assert statuses == {running: "running", pending: "pending"}


@pytest.mark.asyncio
async def test_fetch_statuses_empty_input(jobs_repo: JobsRepository):
    assert await jobs_repo.fetch_statuses([]) == {}


@pytest.mark.asyncio
async def test_fail_orphaned_says_a_queued_job_never_started(jobs_repo: JobsRepository):
    """#583: a job can now wait in `pending` for a run slot. A restart fails
    it with the other orphans, and its message must not claim it was running."""
    queued = await jobs_repo.create(repo="owner/repo", task="queued")
    running = await jobs_repo.create(repo="owner/repo", task="running")
    await jobs_repo.update(running, status="running")

    ids = await jobs_repo.fail_orphaned(
        "ERR_ORPHANED", "Orchestrator restarted", never_started_message="Restarted before the job started"
    )

    assert set(ids) == {queued, running}
    queued_row, running_row = await jobs_repo.get(queued), await jobs_repo.get(running)
    assert queued_row is not None and running_row is not None
    assert queued_row["error_message"] == "Restarted before the job started", (
        f"a job that never left pending got {queued_row['error_message']!r}"
    )
    assert running_row["error_message"] == "Orchestrator restarted"
    assert {queued_row["error_code"], running_row["error_code"]} == {"ERR_ORPHANED"}


# ---- #348, #588: only a writer that never marked the job running may fail it from pending ----


@pytest.mark.asyncio
@pytest.mark.parametrize("error_code", ["ERR_BUDGET_REFUSED", "ERR_STORAGE", "ERR_UNKNOWN", None])
async def test_a_failure_before_start_may_fail_a_pending_job(jobs_repo: JobsRepository, error_code: str | None):
    """Whatever its code: the writer says the job never started."""
    job_id = await jobs_repo.create(repo="a/b", task="t")
    fields = {"error_code": error_code} if error_code else {}

    await jobs_repo.update(job_id, status=JobStatus.FAILED, error_message="refused", before_start=True, **fields)

    job = await jobs_repo.get(job_id)
    assert job is not None
    assert (job["status"], job["started_at"], job["error_code"]) == ("failed", None, error_code)
    assert job["finished_at"] is not None


@pytest.mark.asyncio
@pytest.mark.parametrize("error_code", [None, "ERR_BUDGET_REFUSED", "ERR_STORAGE", "ERR_UNKNOWN"])
async def test_no_other_write_may_skip_running(jobs_repo: JobsRepository, error_code: str | None):
    """A code does not open the way: a write that does not say the job never started is still an invalid
    transition, the refusal's and a storage failure's codes included."""
    job_id = await jobs_repo.create(repo="a/b", task="t")
    fields = {"error_code": error_code} if error_code else {}

    with pytest.raises(ValueError, match="pending -> failed"):
        await jobs_repo.update(job_id, status=JobStatus.FAILED, **fields)

    assert (await jobs_repo.get(job_id))["status"] == "pending"


@pytest.mark.asyncio
async def test_before_start_opens_only_pending_to_failed(jobs_repo: JobsRepository):
    job_id = await jobs_repo.create(repo="a/b", task="t")

    with pytest.raises(ValueError, match="pending -> completed"):
        await jobs_repo.update(job_id, status=JobStatus.COMPLETED, before_start=True)

    assert (await jobs_repo.get(job_id))["status"] == "pending"


@pytest.mark.asyncio
@pytest.mark.parametrize("ended", ["cancelled", "completed"])
async def test_before_start_never_fails_a_job_that_left_pending(jobs_repo: JobsRepository, ended: str):
    """A job cancelled (or ended) meanwhile is not the writer's to fail: the flag opens failed only from pending."""
    job_id = await jobs_repo.create(repo="a/b", task="t")
    if ended == "completed":
        await jobs_repo.update(job_id, status=JobStatus.RUNNING)
    await jobs_repo.update(job_id, status=ended, error_message="stopped by a person")

    with pytest.raises(ValueError, match=f"{ended} -> failed"):
        await jobs_repo.update(job_id, status=JobStatus.FAILED, error_code="ERR_UNKNOWN", before_start=True)

    assert (await jobs_repo.get(job_id))["status"] == ended


@pytest.mark.asyncio
async def test_an_expected_status_keeps_another_writers_failure(jobs_repo: JobsRepository):
    """#600: a write that names the statuses it may replace leaves a job in any other one as it is, the same-status
    ``failed -> failed`` included."""
    from embry0.storage.repositories.jobs import FAILABLE_JOB_STATUSES, StatusTransitionConflict

    job_id = await jobs_repo.create(repo="a/b", task="t")
    await jobs_repo.update(job_id, status=JobStatus.RUNNING)
    await jobs_repo.update(job_id, status=JobStatus.FAILED, error_code="ERR_ORPHANED", error_message="first")

    with pytest.raises(StatusTransitionConflict, match="is failed"):
        await jobs_repo.update(
            job_id,
            status=JobStatus.FAILED,
            error_code="ERR_UNKNOWN",
            error_message="second",
            expected_status=FAILABLE_JOB_STATUSES,
        )

    job = await jobs_repo.get(job_id)
    assert (job["error_code"], job["error_message"]) == ("ERR_ORPHANED", "first")

    other = await jobs_repo.create(repo="a/b", task="t")
    await jobs_repo.update(other, status=JobStatus.RUNNING)
    await jobs_repo.update(
        other, status=JobStatus.FAILED, error_code="ERR_UNKNOWN", expected_status=FAILABLE_JOB_STATUSES
    )
    assert (await jobs_repo.get(other))["status"] == "failed", "a status it expects is replaced"


@pytest.mark.asyncio
async def test_an_expected_status_needs_a_status_write(jobs_repo: JobsRepository):
    job_id = await jobs_repo.create(repo="a/b", task="t")

    with pytest.raises(ValueError, match="expected_status"):
        await jobs_repo.update(job_id, error_message="x", expected_status={JobStatus.PENDING})

    assert (await jobs_repo.get(job_id))["error_message"] is None


class _StatusMovesAfterTheCheck:
    """A pool on which another writer moves the job's status right after ``update`` checks it."""

    def __init__(self, db, job_id: str, then: str) -> None:
        self._db, self._job_id, self._then = db, job_id, then

    async def fetchrow(self, query: str, *args):
        row = await self._db.fetchrow(query, *args)
        if query.startswith("SELECT status FROM jobs"):
            await self._db.execute("UPDATE jobs SET status = $2 WHERE job_id = $1", self._job_id, self._then)
        return row

    def __getattr__(self, name: str):
        return getattr(self._db, name)


@pytest.mark.asyncio
async def test_a_same_status_write_naming_its_statuses_is_a_compare_and_swap(jobs_repo: JobsRepository):
    """#600: the job's status cannot change between the check and the write, a same-status write's included."""
    from embry0.storage.repositories.jobs import StatusTransitionConflict

    job_id = await jobs_repo.create(repo="a/b", task="t")
    await jobs_repo.update(job_id, status=JobStatus.RUNNING)
    racing = JobsRepository(_StatusMovesAfterTheCheck(jobs_repo._db, job_id, "paused"))

    with pytest.raises(StatusTransitionConflict, match="concurrent writer"):
        await racing.update(
            job_id, status=JobStatus.RUNNING, error_message="written over", expected_status={JobStatus.RUNNING}
        )

    job = await jobs_repo.get(job_id)
    assert (job["status"], job["error_message"]) == ("paused", None), f"written in between: {dict(job)}"


def test_the_transition_table_itself_still_forbids_pending_to_failed():
    """The refusal is an exception beside the table, not an entry in it:
    readers of VALID_JOB_TRANSITIONS (cas_transition_on_conn, delivery
    writes) must keep seeing pending -> failed as illegal."""
    from embry0.storage.repositories.jobs import VALID_JOB_TRANSITIONS

    assert JobStatus.FAILED not in VALID_JOB_TRANSITIONS[JobStatus.PENDING]


# ---- #474: skipped is a terminal status of a job that ran ------------------


@pytest.mark.asyncio
async def test_a_running_job_can_end_skipped_and_gets_a_finish_time(jobs_repo: JobsRepository):
    job_id = await jobs_repo.create(repo="a/b", task="t")
    await jobs_repo.update(job_id, status=JobStatus.RUNNING)

    await jobs_repo.update(job_id, status=JobStatus.SKIPPED, result_summary="Skipped: …")

    job = await jobs_repo.get(job_id)
    assert job is not None and job["status"] == "skipped"
    assert job["finished_at"] is not None, "skipped is terminal and must stamp finished_at"
    assert job["delivery_state"] == "none"


@pytest.mark.asyncio
@pytest.mark.parametrize("then", [JobStatus.COMPLETED, JobStatus.FAILED, JobStatus.RUNNING, JobStatus.PR_MERGED])
async def test_skipped_is_terminal(jobs_repo: JobsRepository, then: JobStatus):
    job_id = await jobs_repo.create(repo="a/b", task="t")
    await jobs_repo.update(job_id, status=JobStatus.RUNNING)
    await jobs_repo.update(job_id, status=JobStatus.SKIPPED)

    with pytest.raises(ValueError, match="skipped ->"):
        await jobs_repo.update(job_id, status=then)


# ---- ADR 0020: the newest job per repository, for the context audit schedule ----


@pytest.mark.asyncio
async def test_newest_per_repo_answers_the_newest_job_of_each_repository_and_whether_one_is_live(
    jobs_repo: JobsRepository,
):
    db = jobs_repo._db
    actor = "embry0:context-audit"

    async def job(repo: str, hours_ago: int, status: JobStatus | None = None, **kw: object) -> str:
        job_id = await jobs_repo.create(repo=repo, task="t", dispatched_by=kw.pop("by", None), **kw)
        await db.execute(
            "UPDATE jobs SET created_at = NOW() - make_interval(hours => $2) WHERE job_id = $1", job_id, hours_ago
        )
        if status is not None:
            await jobs_repo.update(job_id, status=JobStatus.RUNNING)
            if status != JobStatus.RUNNING:
                await jobs_repo.update(job_id, status=status)
        return job_id

    fp = {"context_fingerprint": "f" * 64, "head_sha": "1" * 40}
    old_web = await job("acme/web", 48, JobStatus.COMPLETED, pipeline_template="context-audit")
    new_web = await job("acme/web", 2, JobStatus.FAILED, pipeline_template="context-audit", pipeline_config=fp)
    await job("acme/web", 1, JobStatus.COMPLETED, pipeline_template="analysis-default")  # another template
    held = await job("acme/api", 30, JobStatus.RUNNING, pipeline_template="context-audit")
    newer_api = await job("acme/api", 3, JobStatus.COMPLETED, pipeline_template="context-audit")
    # plan_route rewrote the template column; the schedule's own actor still finds it.
    rerouted = await job("acme/ops", 5, None, pipeline_template="code-default", by=actor)
    await job("acme/other", 1, JobStatus.COMPLETED, pipeline_template="context-audit")  # not asked about

    newest = await jobs_repo.newest_per_repo(
        ["acme/web", "acme/api", "acme/ops", "acme/none"], pipeline_template="context-audit", dispatched_by=actor
    )
    assert set(newest) == {"acme/web", "acme/api", "acme/ops"}, "a repository with no such job is absent"
    web, api, ops = newest["acme/web"], newest["acme/api"], newest["acme/ops"]
    assert web["job_id"] == new_web != old_web and web["status"] == "failed"
    assert web["pipeline_config"] == fp and web["live"] is False
    assert "task" not in web, "the task text is not read"
    assert api["job_id"] == newer_api != held
    assert api["live"] is True, "an older job still running holds the repository, not only the newest"
    assert ops["job_id"] == rerouted and ops["live"] is True, "pending is live"
    assert await jobs_repo.newest_per_repo([], pipeline_template="context-audit") == {}
    without_actor = await jobs_repo.newest_per_repo(["acme/ops"], pipeline_template="context-audit")
    assert without_actor == {}


@pytest.mark.asyncio
async def test_newest_per_repo_leaves_out_a_job_the_budget_gate_refused(jobs_repo: JobsRepository):
    """A refused job did no work, so it anchors nothing: before this, every
    start past the actor's hourly limit became the repository's newest
    attempt, and a repository whose files never changed waited an interval
    for a first audit that never ran."""
    db = jobs_repo._db

    async def job(repo: str, hours_ago: int, status: str, error_code: str | None = None, overrun: float = 0) -> str:
        job_id = await jobs_repo.create(repo=repo, task="t", pipeline_template="context-audit")
        await db.execute(
            "UPDATE jobs SET created_at = NOW() - make_interval(hours => $2), status = $3,"
            " error_code = $4, budget_overrun_usd = $5 WHERE job_id = $1",
            job_id,
            hours_ago,
            status,
            error_code,
            overrun,
        )
        return job_id

    audited = await job("acme/web", 48, "completed")
    await job("acme/web", 1, "failed", "ERR_BUDGET_REFUSED")
    await job("acme/api", 1, "failed", "ERR_BUDGET_REFUSED")
    # Written before the gate had its own code: an overrun with no spend and no trace.
    await job("acme/old", 1, "failed", "ERR_BUDGET_OVERRUN")
    stopped = await job("acme/ops", 1, "failed", "ERR_BUDGET_OVERRUN", overrun=0.4)

    newest = await jobs_repo.newest_per_repo(
        ["acme/web", "acme/api", "acme/old", "acme/ops"], pipeline_template="context-audit"
    )
    assert newest["acme/web"]["job_id"] == audited, "the refused job is not the newest attempt"
    assert "acme/api" not in newest, "a repository whose only job was refused has no attempt"
    assert "acme/old" not in newest, "a refusal recorded before ERR_BUDGET_REFUSED is one too"
    assert newest["acme/ops"]["job_id"] == stopped, "a job hard-stopped in its run did work and counts"
    assert newest["acme/ops"]["error_code"] == "ERR_BUDGET_OVERRUN", "the read endpoint says why it failed"
    assert "total_cost_usd" in newest["acme/ops"]


@pytest.mark.asyncio
async def test_recent_per_repo_answers_each_repository_s_newest_audits_newest_first(jobs_repo: JobsRepository):
    """#818: the context audit counts its failures in a row from these, matched and filtered as newest_per_repo."""
    if not hasattr(jobs_repo, "recent_per_repo"):
        pytest.fail("JobsRepository has no recent_per_repo: the schedule cannot count failures in a row")
    db = jobs_repo._db

    async def job(repo: str, hours_ago: int, status: str, **kw: Any) -> str:
        error_code = kw.pop("error_code", None)
        job_id = await jobs_repo.create(repo=repo, task="t", **kw)
        await db.execute(
            "UPDATE jobs SET created_at = NOW() - make_interval(hours => $2), status = $3, error_code = $4"
            " WHERE job_id = $1",
            job_id,
            hours_ago,
            status,
            error_code,
        )
        return job_id

    audit = {"pipeline_template": "context-audit"}
    oldest = await job("acme/web", 40, "completed", **audit)
    forced = await job(
        "acme/web", 30, "failed", pipeline_config={"forced": True}, error_code="ERR_UPSTREAM_HTTP", **audit
    )
    middle = await job("acme/web", 20, "failed", error_code="ERR_UPSTREAM_HTTP", **audit)
    await job("acme/web", 15, "failed", error_code="ERR_BUDGET_REFUSED", **audit)  # refused at the gate: no work
    await job("acme/web", 12, "completed", pipeline_template="analysis-default")  # another template
    await job("acme/web", 11, "failed", dispatched_by="embry0:proposals", **audit)  # a finding's fix job
    newest = await job("acme/web", 10, "failed", error_code="ERR_AGENT_PROCESS_FAILED", **audit)
    other = await job("acme/api", 5, "failed", **audit)
    # Matched as newest_per_repo matches: plan_route rewrote the template, but the schedule dispatched it; or the
    # context auditor led a copy of the template under another name.
    rerouted = await job(
        "acme/ops", 8, "failed", pipeline_template="code-default", dispatched_by="embry0:context-audit"
    )
    copied = await job("acme/ops", 6, "failed", pipeline_template="audit-copy")
    await db.execute("UPDATE jobs SET leader_agent = 'context-auditor' WHERE job_id = $1", copied)
    await job("acme/ops", 4, "failed", pipeline_template="code-default")  # neither: another job of the repository

    recent = await jobs_repo.recent_per_repo(
        ["acme/web", "acme/api", "acme/ops", "acme/none"],
        limit=3,
        pipeline_template="context-audit",
        dispatched_by="embry0:context-audit",
        leader_agent="context-auditor",
        exclude_dispatched_by=("embry0:proposals",),
    )
    assert [r["job_id"] for r in recent["acme/ops"]] == [copied, rerouted], (
        "a job the schedule dispatched, and one the context auditor led, count whatever their template; another "
        "job of the repository does not"
    )
    assert set(recent) == {"acme/web", "acme/api", "acme/ops"}, "a repository with no such job is absent"
    web = recent["acme/web"]
    assert [r["job_id"] for r in web] == [newest, middle, forced], (
        "newest first, at most the limit, without the gate's refusal, another template or the excluded actor"
    )
    assert oldest not in [r["job_id"] for r in web], "past the limit"
    assert (web[0]["status"], web[0]["error_code"]) == ("failed", "ERR_AGENT_PROCESS_FAILED")
    assert web[2]["pipeline_config"] == {"forced": True}, "the forced mark is read back"
    assert [r["job_id"] for r in recent["acme/api"]] == [other]
    assert await jobs_repo.recent_per_repo([], limit=3, pipeline_template="context-audit") == {}


@pytest.mark.asyncio
async def test_result_summaries_answers_each_jobs_report(jobs_repo: JobsRepository):
    done = await jobs_repo.create(repo="acme/web", task="t", pipeline_template="context-audit")
    await jobs_repo._db.execute(
        "UPDATE jobs SET result_summary = $2, total_cost_usd = 1.5 WHERE job_id = $1", done, "Stale: 2\nFiles: 1\n"
    )
    pending = await jobs_repo.create(repo="acme/api", task="t", pipeline_template="context-audit")
    summaries = await jobs_repo.result_summaries([done, pending, "job-missing"])
    assert summaries == {done: "Stale: 2\nFiles: 1\n", pending: None}, "a job that does not exist is absent"
    assert await jobs_repo.result_summaries([]) == {}
    newest = await jobs_repo.newest_per_repo(["acme/web"], pipeline_template="context-audit")
    assert newest["acme/web"]["total_cost_usd"] == 1.5
    await jobs_repo._db.execute(
        "UPDATE jobs SET pr_url = $2 WHERE job_id = $1", done, "https://github.com/acme/web/pull/3"
    )
    newest = await jobs_repo.newest_per_repo(["acme/web"], pipeline_template="context-audit")
    assert newest["acme/web"]["pr_url"] == "https://github.com/acme/web/pull/3", (
        "the read endpoint links the audit's PR"
    )


@pytest.mark.asyncio
async def test_a_run_s_events_of_given_types_are_read_in_the_order_kept(db_with_migrations):
    """#694: what an interrupted run's sandbox reported is read back from its own events."""
    from embry0.storage.repositories.jobs import JobsRepository

    repo = JobsRepository(db_with_migrations)
    job_id = await repo.create(repo="a/b", task="t")
    kept = [
        {"type": "turn_usage", "run_id": "run-1", "cost_usd": 0.1},
        {"type": "text", "run_id": "run-1", "text": "hi"},
        {"type": "turn_usage", "run_id": "run-2", "cost_usd": 9.0},
        {"type": "cost_update", "run_id": "run-1", "cost_usd": 0.3},
        {"type": "turn_usage", "run_id": "run-1", "cost_usd": 0.2},
    ]
    for event in kept:
        await repo.append_log_event(job_id, event)
    await db_with_migrations.execute(
        "INSERT INTO job_logs (job_id, stream, text, run_id, event_type) VALUES ($1, 'pipeline', 'not json', 'run-1', 'turn_usage')",
        job_id,
    )
    long_result = {"type": "tool_result", "run_id": "run-1", "parent_tool_use_id": "task-1", "content": "x" * 50_000}
    await repo.append_log_event(job_id, long_result)
    await db_with_migrations.execute(
        "INSERT INTO job_logs (job_id, stream, text, run_id, event_type) VALUES ($1, 'pipeline', '{broken', 'run-1', 'tool_result')",
        job_id,
    )
    results = await repo.run_events("run-1", ("tool_result",))
    assert results == [
        {"type": "tool_result", "parent_tool_use_id": "task-1"},
        {"type": "tool_result", "parent_tool_use_id": None},
    ], "a tool_result was read whole, or a broken one failed the read"

    class _Spy:
        """The pool, keeping the rows the database sent back."""

        def __init__(self) -> None:
            self.rows: list[Any] = []

        def __getattr__(self, name: str) -> Any:
            return getattr(db_with_migrations, name)

        async def fetch(self, sql: str, *args: Any) -> Any:
            rows = await db_with_migrations.fetch(sql, *args)
            self.rows.extend(rows)
            return rows

    spy = _Spy()
    await JobsRepository(spy).run_events("run-1", ("tool_result",))  # type: ignore[arg-type]
    sent = [r["text"] for r in spy.rows if r["event_type"] == "tool_result"]
    assert sent == [None, None], "the database sent a tool_result's whole text"
    got = await repo.run_events("run-1", ("turn_usage", "cost_update"))
    assert [(e["type"], e["cost_usd"]) for e in got] == [("turn_usage", 0.1), ("cost_update", 0.3), ("turn_usage", 0.2)]
    assert await repo.run_events("run-9", ("turn_usage",)) == []


@pytest.mark.asyncio
async def test_what_a_tool_answered_is_read_back_from_the_job_s_events(jobs_repo: JobsRepository):
    """#975: paired by the call's id within its run, so no other output is taken for the tool's."""
    from embry0.execution import events

    job_id, other = [await jobs_repo.create(repo="a/b", task="t") for _ in range(2)]

    async def answer(tool: str, content: str, *, job: str = job_id, run: str = "run-1", error: bool = False) -> None:
        base = {"run_id": run, "node": "agent", "agent": "analysis", "tool_id": "t1"}
        await jobs_repo.append_log_event(job, events.tool_call(tool_name=tool, summary="", tool_input={}, **base))
        await jobs_repo.append_log_event(job, events.tool_result(content=content, is_error=error, **base))

    await answer("logs", "first")
    # The same call id, in another run and by another tool.
    await answer("Bash", "not the tool's", run="run-2")
    await answer("logs", "failed", run="run-3", error=True)
    await answer("not-logs", "a tool with a longer name", run="run-5")
    await answer("logs", "x" * (events.TOOL_RESULT_CAP + 1), run="run-4")
    await answer("logs", "another job's", job=other)
    await jobs_repo._db.execute(
        "INSERT INTO job_logs (job_id, stream, text, event_type) VALUES ($1, 'pipeline', 'no json', 'tool_result')",
        job_id,
    )
    # What jsonb refuses costs none of the others.
    for number, content in enumerate(("nul \x00 inside", "half a pair \ud800")):
        await answer("logs", content, run=f"run-odd-{number}")
    first, second, *odd = await jobs_repo.tool_results(job_id, "logs")
    assert first == ("first", False)
    assert [cut for _, cut in odd] == [False, False]
    assert await jobs_repo.tool_results(job_id, "logs", limit=1) == [first], "the oldest, no more than asked for"
    assert second[1] is True and set(second[0][:100]) == {"x"}
