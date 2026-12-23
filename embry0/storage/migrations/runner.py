"""Simple forward-only migration runner for PostgreSQL.

Concurrency
-----------
``run_migrations`` runs on every orchestrator startup, so a rolling restart, a
second compose stack pointed at a shared Postgres, or a multi-replica K8s
deployment can have two processes migrating one database at the same moment.
Without serialisation both read the same applied set and replay the same
entries: idempotent DDL survives it, but ``INSERT``-style data migrations, an
``ALTER TABLE ... ADD COLUMN`` without ``IF NOT EXISTS``, and even the ledger's
own ``CREATE TABLE IF NOT EXISTS`` (which races at the pg_type level) fail one
replica at startup (#249).

The pass is therefore wrapped in a **session-level** ``pg_advisory_lock``
acquired on the migrating connection before anything else touches the
database, and released in a ``finally``. A session lock rather than
``pg_advisory_xact_lock`` because the latter would force the whole pass into
one outer transaction, and each migration owning its own transaction is
load-bearing: a failing migration rolls back only itself, leaving every
earlier one committed and recorded in the ledger, so the next startup resumes
where it stopped rather than replaying from scratch. The applied set is read
*after* the lock is held, so the replica that waited sees the winner's work
and finds nothing to do. If a connection dies mid-pass, Postgres frees the
session lock when the backend exits.
"""

import asyncio
import time
from collections.abc import Callable
from typing import Any

import structlog

from embry0.storage.database import DatabasePool
from embry0.storage.migrations._helpers import (
    _CREDENTIAL_PINS_PER_VALUE,
    _CREDENTIAL_TEXT_STORES,
    _M71_BACKFILL_RULES,
    _credential_text_rewrite_sql,
    _m71_rules_sql,
)
from embry0.storage.migrations.versions import ALL_MIGRATIONS

logger = structlog.get_logger(__name__)

# Key for the Postgres advisory lock that serialises run_migrations() across
# processes. The value is ASCII "embry0" (0x65 6D 62 72 79 30) — arbitrary,
# but FIXED: changing it breaks mutual exclusion against replicas still
# running the old value mid-rollout. Advisory-lock keys share one global,
# database-wide namespace, so any future advisory lock in embry0 MUST pick a
# different key and be registered here (grep `pg_advisory` for the roster;
# tests/unit/storage/test_advisory_lock_roster.py checks it is complete).
# The progression packs' writes take a fixed key too, 0x65307061636B, ASCII
# "e0pack" (progression_packs.WRITE_LOCK_KEY). The others hash a text key
# with hashtextextended: `qa_image_tags:<repo>`, `org_needs:<owner>`,
# `standards:<owner>:<kind>`, `org_discovery:<owner>`,
# `credential_bindings:<scope_kind>:<scope_value>`,
# `settings_documents:<scope>`, `asks:hand_out`, `local_model_slots:<server>`
# and `progression_rollup`.
MIGRATIONS_ADVISORY_LOCK_KEY = 0x656D62727930

# Acquisition is usually instantaneous; anything slower means another replica
# is mid-migration and this one is queued behind it. Once the wait crosses
# this threshold a log line is emitted *while still blocked*, so the queued
# replica does not look like a stalled startup from the outside.
LOCK_WAIT_LOG_THRESHOLD_SECONDS = 1.0

# Ordered list of (version, description, sql) migrations (#901: split by version range).
MIGRATIONS: list[tuple[int, str, str]] = ALL_MIGRATIONS

__all__ = [
    "LOCK_WAIT_LOG_THRESHOLD_SECONDS",
    "MIGRATIONS",
    "MIGRATIONS_ADVISORY_LOCK_KEY",
    "_CREDENTIAL_PINS_PER_VALUE",
    "_CREDENTIAL_TEXT_STORES",
    "_M71_BACKFILL_RULES",
    "_credential_text_rewrite_sql",
    "_m71_rules_sql",
    "run_migrations",
]


def _messages_of(version: int) -> Callable[[Any, Any], None]:
    """A log listener that logs each message a migration raises (``RAISE WARNING`` or ``NOTICE``) as
    ``migration_message``: a WARNING at warning level, anything else at info, naming the migration."""

    def log(_connection: Any, message: Any) -> None:
        severity = str(getattr(message, "severity", "") or "")
        emit = logger.warning if severity == "WARNING" else logger.info
        emit("migration_message", version=version, severity=severity, message=str(getattr(message, "message", "")))

    return log


async def run_migrations(db: DatabasePool) -> None:
    """Run all pending migrations, serialised across processes.

    Concurrent callers queue on a session-level advisory lock; see this
    module's docstring for why the lock is session-scoped rather than
    transaction-scoped.
    """
    if db.pool is None:
        raise RuntimeError("Call db.connect() first")

    async with db.pool.acquire() as conn:
        # Lock first — before the ledger table exists. Two concurrent
        # CREATE TABLE IF NOT EXISTS statements race inside pg_type and one
        # of them raises a duplicate-key error, so even that is not safe to
        # run unserialised.
        #
        # The acquisition runs as a task so the threshold can be logged while
        # it is still blocked: a post-hoc duration would only surface once the
        # stall was over, which is exactly when nobody needs it any more.
        started = time.monotonic()
        acquisition = asyncio.ensure_future(conn.execute("SELECT pg_advisory_lock($1)", MIGRATIONS_ADVISORY_LOCK_KEY))
        done, _ = await asyncio.wait({acquisition}, timeout=LOCK_WAIT_LOG_THRESHOLD_SECONDS)
        if not done:
            logger.info("migrations_lock_waiting", lock_key=MIGRATIONS_ADVISORY_LOCK_KEY)
        await acquisition
        waited_seconds = time.monotonic() - started
        logger.info(
            "migrations_lock_acquired",
            lock_key=MIGRATIONS_ADVISORY_LOCK_KEY,
            waited_seconds=round(waited_seconds, 3),
        )

        try:
            # Create migrations tracking table
            await conn.execute("""
                CREATE TABLE IF NOT EXISTS embry0_migrations (
                    version INTEGER PRIMARY KEY,
                    description TEXT NOT NULL,
                    applied_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                )
            """)

            # Read the applied set under the lock, so a runner that queued
            # behind another one sees the winner's work and skips it.
            #
            # Track by set membership, not just the max applied version — a
            # branch-merge can land a migration numbered below the
            # already-applied max, and comparing against MAX() alone would
            # silently skip it forever with no error (see migration 33's
            # renumber-to-top fix).
            applied = {row["version"] for row in await conn.fetch("SELECT version FROM embry0_migrations")}

            for version, description, sql in MIGRATIONS:
                if version in applied:
                    continue
                logger.info("migration_applying", version=version, description=description)
                listener = _messages_of(version)
                conn.add_log_listener(listener)
                try:
                    async with conn.transaction():
                        await conn.execute(sql)
                        await conn.execute(
                            "INSERT INTO embry0_migrations (version, description) VALUES ($1, $2)",
                            version,
                            description,
                        )
                finally:
                    conn.remove_log_listener(listener)
                logger.info("migration_applied", version=version)
        finally:
            await conn.execute("SELECT pg_advisory_unlock($1)", MIGRATIONS_ADVISORY_LOCK_KEY)
