"""Migration 165 — verification runs: the ``verify`` credential role, and ``verification_runs``.

Spec 2026-12-10, section 6: the table of bindings names the roles a binding
may have; ``verify`` joins them, and a role nobody named is still refused.
Which kind and scopes each role takes is the repository's check
(tests/unit/storage/repositories/test_credentials_verify.py).

Section 10: one row per run of a repository's check on a head a job pushed.
The table holds what the engine needs to keep
honest without trusting its own code: at most one active run per repository
and branch (D11), even against two writers; an error, and only an error,
says why; a finished run has its finish time; passed is exit 0 and failed
any other exit; the repository is stored lowercased, so its case never
makes a second branch; and rows go with their job. The number is
``VERSION`` alone: renumbering the migration changes that line and this
file's name.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime
from typing import Any

import asyncpg
import pytest

from embry0.settings.sections.verification_runs import VerificationRunsSettings
from embry0.storage.database import DatabasePool
from embry0.storage.migrations.runner import MIGRATIONS, run_migrations
from embry0.workflows.verification_runs.backend import (
    ACTIVE_STATUSES,
    ENDED_STATUSES,
    OUTPUT_TAIL_MAX_BYTES,
    new_run_id,
)

#: This migration's number.
VERSION = 165

pytestmark = [pytest.mark.requires_postgres]

HEAD = "0123456789abcdef0123456789abcdef01234567"
#: The statuses of a run that has not ended, and of one that has, written out: what the code's constants and the
#: table's index and checks must each say, read against these rather than against one another.
ACTIVE = ("queued", "dispatched", "running")
ENDED = ("passed", "failed", "error", "timed_out", "superseded", "cancelled")
#: Not ended: the active statuses and, since migration 169, a run stopping.
LIVE = (*ACTIVE, "stopping")
DIGEST = "a" * 64


def test_the_verification_runs_migration_is_listed_once() -> None:
    """The "last entry" assertion passed to tests/unit/storage/test_migration_168.py."""
    assert [v for v, _, _ in MIGRATIONS].count(VERSION) == 1, f"migration {VERSION} must be listed once"


async def _bind(db: DatabasePool, role: str) -> None:
    await db.execute(
        "INSERT INTO credentials (id, kind, provider, host, label, secret_ciphertext, masked_preview, created_by)"
        " VALUES ('cred-000000000001', 'forge_token', 'github', 'github.com', 'bot', 'c', 'm', 't')"
        " ON CONFLICT (id) DO NOTHING"
    )
    await db.execute(
        "INSERT INTO credential_bindings (scope_kind, scope_value, role, provider, credential_id, created_by)"
        " VALUES ('owner', 'github:acme', $1, 'github', 'cred-000000000001', 't')",
        role,
    )


async def test_a_binding_may_have_the_verify_role(db_with_migrations: DatabasePool) -> None:
    await _bind(db_with_migrations, "verify")
    roles = await db_with_migrations.fetch("SELECT role FROM credential_bindings")
    assert [row["role"] for row in roles] == ["verify"]


@pytest.mark.parametrize("role", ["Verify", "verifier", "ci", ""])
async def test_a_role_nobody_named_is_still_refused(db_with_migrations: DatabasePool, role: str) -> None:
    with pytest.raises(asyncpg.CheckViolationError):
        await _bind(db_with_migrations, role)


async def test_an_upgrade_keeps_every_binding_and_takes_the_new_role(db_with_migrations: DatabasePool) -> None:
    db = db_with_migrations
    await _bind(db, "forge")
    await db.execute("DELETE FROM embry0_migrations WHERE version >= $1", VERSION)
    await db.execute("DROP TABLE verification_runs")
    await db.execute("ALTER TABLE credential_bindings DROP CONSTRAINT credential_bindings_role_check")
    await db.execute(
        "ALTER TABLE credential_bindings ADD CONSTRAINT credential_bindings_role_check"
        " CHECK (role IN ('forge', 'llm', 'deploy', 'tailnet'))"
    )
    with pytest.raises(asyncpg.CheckViolationError):
        await db.execute("UPDATE credential_bindings SET role = 'verify'")
    await run_migrations(db)
    await db.execute("UPDATE credential_bindings SET role = 'verify'")
    assert await db.fetchval("SELECT count(*) FROM credential_bindings WHERE role = 'verify'") == 1
    assert await db.fetchval("SELECT to_regclass('verification_runs') IS NOT NULL"), "the upgrade adds the table"


async def _job(db: DatabasePool, job_id: str = "job-1") -> None:
    await db.execute(
        "INSERT INTO jobs (job_id, repo, task) VALUES ($1, 'acme/backend', 'fix') ON CONFLICT (job_id) DO NOTHING",
        job_id,
    )


async def _run(db: DatabasePool, **over: Any) -> str:
    """A run of ``job-1`` on acme/backend's branch ``feature``, queued unless ``over`` says otherwise."""
    await _job(db, str(over.get("job_id", "job-1")))
    values: dict[str, Any] = {
        "id": new_run_id(),
        "job_id": "job-1",
        "repo": "acme/backend",
        "branch": "feature",
        "head_sha": HEAD,
        "base_branch": "main",
        "backend": "github_workflow",
        "command_digest": DIGEST,
        "status": "queued",
    }
    values.update(over)
    columns = ", ".join(values)
    placeholders = ", ".join(f"${n}" for n in range(1, len(values) + 1))
    await db.execute(
        f"INSERT INTO verification_runs ({columns}, deadline_at) VALUES ({placeholders}, now() + interval '2 hours')",
        *values.values(),
    )
    return str(values["id"])


async def test_a_run_id_from_new_run_id_is_one_the_table_takes(db_with_migrations: DatabasePool) -> None:
    run_id = await _run(db_with_migrations)
    row = await db_with_migrations.fetchrow("SELECT * FROM verification_runs WHERE id = $1", run_id)
    assert row is not None and row["status"] == "queued" and row["round"] == 0 and row["attempt"] == 1, row
    assert (row["output_tail"], row["failing_tests"], row["report"]) == ("", [], {}), row


@pytest.mark.parametrize("bad_id", ["vr_" + "A" * 26, "vr_" + "i" * 26, "vr_" + "0" * 25, "run-1"])
async def test_a_run_id_of_another_shape_is_refused(db_with_migrations: DatabasePool, bad_id: str) -> None:
    with pytest.raises(asyncpg.CheckViolationError):
        await _run(db_with_migrations, id=bad_id)


async def test_one_active_run_per_repository_and_branch(db_with_migrations: DatabasePool) -> None:
    """D11: a second active run of a branch is refused, whatever its status among the active ones."""
    db = db_with_migrations
    first = await _run(db)
    for status in ACTIVE:
        with pytest.raises(asyncpg.UniqueViolationError):
            await _run(db, status=status, head_sha="f" * 40)
    await _run(db, branch="other")
    await db.execute("UPDATE verification_runs SET status = 'superseded', finished_at = now() WHERE id = $1", first)
    await _run(db, head_sha="f" * 40)
    assert await db.fetchval("SELECT count(*) FROM verification_runs WHERE branch = 'feature'") == 2


async def test_the_repository_is_stored_lowercased(db_with_migrations: DatabasePool) -> None:
    with pytest.raises(asyncpg.CheckViolationError):
        await _run(db_with_migrations, repo="Acme/Backend")


@pytest.mark.parametrize(
    ("over", "why"),
    [
        ({"status": "error", "finished_at": datetime.now(UTC)}, "an error says why"),
        ({"reason": "head_moved"}, "only an error has a reason"),
        ({"status": "passed", "exit_code": 1, "finished_at": datetime.now(UTC)}, "passed is exit 0"),
        ({"status": "failed", "exit_code": 0, "finished_at": datetime.now(UTC)}, "failed is any other exit"),
        ({"status": "failed", "finished_at": datetime.now(UTC)}, "failed has its exit"),
        ({"status": "running", "exit_code": 256}, "an exit is 0 to 255"),
        ({"status": "unknown"}, "a status the table does not name"),
        ({"backend": "sysbox"}, "a backend the table does not name"),
        ({"reason": "Head Moved", "status": "error", "finished_at": datetime.now(UTC)}, "a reason is a lowercase word"),
        ({"head_sha": HEAD.upper()}, "a head is lowercase hex"),
        ({"command_digest": "abc"}, "a digest is a sha256"),
        ({"pr_number": 0}, "a pull request number is 1 or more"),
        ({"status_posted": "neutral"}, "a status GitHub does not post"),
        ({"output_tail": "x" * 524_289}, "the tail is at most 512 KiB"),
    ],
)
async def test_a_row_the_engine_could_not_mean_is_refused(
    db_with_migrations: DatabasePool, over: dict[str, Any], why: str
) -> None:
    with pytest.raises(asyncpg.CheckViolationError):
        await _run(db_with_migrations, **over)
    assert why


@pytest.mark.parametrize("status", ENDED)
async def test_every_end_is_taken_with_its_finish_time_and_none_without(
    db_with_migrations: DatabasePool, status: str
) -> None:
    over: dict[str, Any] = {"status": status}
    if status == "error":
        over["reason"] = "queue_timeout"
    if status in ("passed", "failed"):
        over["exit_code"] = 0 if status == "passed" else 1
    with pytest.raises(asyncpg.CheckViolationError):
        await _run(db_with_migrations, **over)
    run_id = await _run(db_with_migrations, **over, finished_at=datetime.now(UTC))
    assert await db_with_migrations.fetchval("SELECT status FROM verification_runs WHERE id = $1", run_id) == status


async def test_an_active_run_has_no_finish_time(db_with_migrations: DatabasePool) -> None:
    with pytest.raises(asyncpg.CheckViolationError):
        await _run(db_with_migrations, status="running", finished_at=datetime.now(UTC))


async def test_rows_go_with_their_job(db_with_migrations: DatabasePool) -> None:
    db = db_with_migrations
    await _run(db)
    await db.execute("DELETE FROM jobs WHERE job_id = 'job-1'")
    assert await db.fetchval("SELECT count(*) FROM verification_runs") == 0


async def test_the_indexes_the_spec_names_exist(db_with_migrations: DatabasePool) -> None:
    rows = await db_with_migrations.fetch(
        "SELECT indexname, indexdef FROM pg_indexes WHERE tablename = 'verification_runs'"
    )
    found = {row["indexname"]: row["indexdef"] for row in rows}
    assert {"verification_runs_head", "verification_runs_job", "verification_runs_active"} <= set(found), found
    per_run = found.get("verification_runs_one_row_per_external_run", "")
    assert "UNIQUE" in per_run and "(backend, external_id)" in per_run and "IS NOT NULL" in per_run, per_run
    unique = found.get("verification_runs_one_active_per_branch", "")
    assert "UNIQUE" in unique and "(repo, branch)" in unique and "queued" in unique, unique


def test_the_code_names_the_statuses_the_table_does() -> None:
    assert ACTIVE_STATUSES == ACTIVE, f"the code's active statuses: {ACTIVE_STATUSES}"
    assert ENDED_STATUSES == ENDED, f"the code's ended statuses: {ENDED_STATUSES}"


def _quoted(definition: str) -> set[str]:
    return set(re.findall(r"'([a-z_]+)'::text", definition))


async def test_the_table_s_index_and_checks_name_the_same_statuses(db_with_migrations: DatabasePool) -> None:
    """The one-active-run index holds a run active exactly while it is queued, dispatched or running; the active
    index and the finished-time check hold it until it ends, a run stopping (migration 169) included; and the status
    check takes exactly those and the six ends."""
    db = db_with_migrations
    indexes = {
        row["indexname"]: row["indexdef"]
        for row in await db.fetch("SELECT indexname, indexdef FROM pg_indexes WHERE tablename = 'verification_runs'")
    }
    one = indexes["verification_runs_one_active_per_branch"]
    assert _quoted(one) == set(ACTIVE), f"the branch's one active run is one of {_quoted(one)}"
    live = indexes["verification_runs_active"]
    assert _quoted(live) == set(LIVE), f"verification_runs_active holds a run not ended for {_quoted(live)}"
    checks = {
        row["conname"]: row["def"]
        for row in await db.fetch(
            "SELECT conname, pg_get_constraintdef(oid) AS def FROM pg_constraint "
            "WHERE conrelid = 'verification_runs'::regclass AND contype = 'c'"
        )
    }
    assert _quoted(checks["verification_runs_finished"]) == set(LIVE), checks["verification_runs_finished"]
    assert _quoted(checks["verification_runs_status_check"]) == set(LIVE) | set(ENDED), checks[
        "verification_runs_status_check"
    ]


async def test_one_external_run_is_adopted_by_one_row(db_with_migrations: DatabasePool) -> None:
    """Two rows that found the same workflow run (or container) would both read, cancel and judge it."""
    db = db_with_migrations
    await _run(db, external_id="4242", branch="one")
    with pytest.raises(asyncpg.UniqueViolationError):
        await _run(db, external_id="4242", branch="two")
    await _run(db, external_id="4242", branch="three", backend="local_runner")  # another backend's id space
    for branch in ("four", "five"):
        await _run(db, branch=branch)  # dispatched and not found yet: no id, any number of them
    assert await db.fetchval("SELECT count(*) FROM verification_runs WHERE external_id IS NULL") == 2


async def test_the_tail_cap_is_the_column_s_and_the_section_s(db_with_migrations: DatabasePool) -> None:
    """The largest tail a backend may answer, the column's cap and the section's largest output_tail_kib are one
    number, 512 KiB, each read against it written out rather than against one another."""
    assert OUTPUT_TAIL_MAX_BYTES == 512 * 1024, f"the code's tail cap: {OUTPUT_TAIL_MAX_BYTES}"
    checks = await db_with_migrations.fetch(
        "SELECT pg_get_constraintdef(oid) AS def FROM pg_constraint "
        "WHERE conrelid = 'verification_runs'::regclass AND contype = 'c'"
    )
    caps = [
        int(found.group(1))
        for row in checks
        if (found := re.search(r"octet_length\(output_tail\) <= (\d+)", row["def"])) is not None
    ]
    assert caps == [512 * 1024], f"the column's cap on output_tail: {caps}"
    field = VerificationRunsSettings.model_fields["output_tail_kib"]
    largest = next(getattr(meta, "le") for meta in field.metadata if getattr(meta, "le", None) is not None)
    assert largest * 1024 == 512 * 1024, f"the section's largest output_tail_kib: {largest}"
