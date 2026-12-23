"""Repository for ``deploy_events`` (#898).

Records idempotent deploy events from CI/API markers, GitHub/GitLab deployment
webhooks, and legacy Loki deploy markers so healing cases anchor immediately
and deterministic post-deploy verification can run independently of watcher ticks.
"""

from __future__ import annotations

import json
import re
import uuid
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any, Final, Literal

from embry0.storage.database import DatabasePool

DeploySource = Literal["github_deployment", "gitlab_deployment", "api_marker", "loki_marker"]
DeployVerificationStatus = Literal["pending", "passed", "regressed", "skipped"]

VALID_SOURCES: Final[frozenset[str]] = frozenset(
    {"github_deployment", "gitlab_deployment", "api_marker", "loki_marker"}
)
VALID_VERIFICATION_STATUSES: Final[frozenset[str]] = frozenset({"pending", "passed", "regressed", "skipped"})
_SHA_RE: Final = re.compile(r"^[0-9a-f]{7,40}$")


def _row_to_dict(row: Any) -> dict[str, Any]:
    summary = row["verification_summary"]
    if isinstance(summary, str):
        summary = json.loads(summary)
    return {
        "id": str(row["id"]),
        "repo": str(row["repo"]),
        "environment": str(row["environment"]),
        "sha": str(row["sha"]),
        "services": list(row["services"] or ()),
        "source": str(row["source"]),
        "external_id": row["external_id"],
        "deployed_at": row["deployed_at"],
        "deployed_by": row["deployed_by"],
        "verification_status": str(row["verification_status"]),
        "verification_summary": summary,
        "created_at": row["created_at"],
    }


class DeployEventsRepository:
    """Idempotent storage for first-class deploy events."""

    def __init__(self, db: DatabasePool) -> None:
        self._db = db

    async def record(
        self,
        *,
        repo: str,
        sha: str,
        environment: str = "production",
        services: Sequence[str] = (),
        source: DeploySource = "api_marker",
        external_id: str | None = None,
        deployed_at: datetime | None = None,
        deployed_by: str | None = None,
        verification_status: DeployVerificationStatus = "pending",
    ) -> tuple[dict[str, Any], bool]:
        """Insert a deploy event idempotently on ``(repo, environment, sha, source)``.

        Returns ``(row, created)`` where ``created`` is ``True`` on initial insert
        and ``False`` when an identical event was already recorded.
        """
        norm_repo = repo.strip().lower()
        if not norm_repo:
            raise ValueError("repo must not be empty")
        norm_sha = sha.strip().lower()
        if _SHA_RE.fullmatch(norm_sha) is None:
            raise ValueError(f"sha must be 7-40 lowercase hex chars, got {sha!r}")
        norm_env = (environment or "production").strip().lower() or "production"
        if source not in VALID_SOURCES:
            raise ValueError(f"invalid deploy source: {source!r}")
        if verification_status not in VALID_VERIFICATION_STATUSES:
            raise ValueError(f"invalid verification_status: {verification_status!r}")
        clean_services = [s.strip() for s in services if isinstance(s, str) and s.strip()][:50]
        ts = deployed_at if deployed_at is not None else datetime.now(UTC)
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=UTC)
        deploy_id = f"dep-{uuid.uuid4().hex[:12]}"
        actor = deployed_by.strip() if isinstance(deployed_by, str) and deployed_by.strip() else None

        inserted = await self._db.fetchrow(
            """
            INSERT INTO deploy_events (
                id, repo, environment, sha, services, source,
                external_id, deployed_at, deployed_by, verification_status
            )
            VALUES ($1, $2, $3, $4, $5::text[], $6, $7, $8, $9, $10)
            ON CONFLICT (repo, environment, sha, source) DO NOTHING
            RETURNING id, repo, environment, sha, services, source, external_id,
                      deployed_at, deployed_by, verification_status, verification_summary, created_at
            """,
            deploy_id,
            norm_repo,
            norm_env[:64],
            norm_sha,
            clean_services,
            source,
            (external_id or "").strip()[:200] or None,
            ts,
            actor,
            verification_status,
        )
        if inserted is not None:
            return _row_to_dict(inserted), True

        existing = await self._db.fetchrow(
            """
            SELECT id, repo, environment, sha, services, source, external_id,
                   deployed_at, deployed_by, verification_status, verification_summary, created_at
              FROM deploy_events
             WHERE repo = $1 AND environment = $2 AND sha = $3 AND source = $4
            """,
            norm_repo,
            norm_env[:64],
            norm_sha,
            source,
        )
        assert existing is not None
        return _row_to_dict(existing), False

    async def latest_for_repo(self, repo: str, *, environment: str | None = None) -> dict[str, Any] | None:
        if environment is None:
            row = await self._db.fetchrow(
                """
                SELECT id, repo, environment, sha, services, source, external_id,
                       deployed_at, deployed_by, verification_status, verification_summary, created_at
                  FROM deploy_events
                 WHERE lower(repo) = lower($1)
                 ORDER BY deployed_at DESC, created_at DESC, id DESC
                 LIMIT 1
                """,
                repo,
            )
        else:
            row = await self._db.fetchrow(
                """
                SELECT id, repo, environment, sha, services, source, external_id,
                       deployed_at, deployed_by, verification_status, verification_summary, created_at
                  FROM deploy_events
                 WHERE lower(repo) = lower($1) AND lower(environment) = lower($2)
                 ORDER BY deployed_at DESC, created_at DESC, id DESC
                 LIMIT 1
                """,
                repo,
                environment,
            )
        return _row_to_dict(row) if row is not None else None

    async def list_for_repo(
        self,
        repo: str,
        *,
        environment: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        capped = max(1, min(int(limit), 200))
        if environment is None:
            rows = await self._db.fetch(
                """
                SELECT id, repo, environment, sha, services, source, external_id,
                       deployed_at, deployed_by, verification_status, verification_summary, created_at
                  FROM deploy_events
                 WHERE lower(repo) = lower($1)
                 ORDER BY deployed_at DESC, created_at DESC, id DESC
                 LIMIT $2
                """,
                repo,
                capped,
            )
        else:
            rows = await self._db.fetch(
                """
                SELECT id, repo, environment, sha, services, source, external_id,
                       deployed_at, deployed_by, verification_status, verification_summary, created_at
                  FROM deploy_events
                 WHERE lower(repo) = lower($1) AND lower(environment) = lower($2)
                 ORDER BY deployed_at DESC, created_at DESC, id DESC
                 LIMIT $3
                """,
                repo,
                environment,
                capped,
            )
        return [_row_to_dict(r) for r in rows]

    async def list_pending_verification(
        self,
        *,
        ready_before: datetime,
        environment: str = "production",
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        rows = await self._db.fetch(
            """
            SELECT id, repo, environment, sha, services, source, external_id,
                   deployed_at, deployed_by, verification_status, verification_summary, created_at
              FROM deploy_events
             WHERE verification_status = 'pending'
               AND lower(environment) = lower($1)
               AND deployed_at <= $2
             ORDER BY deployed_at ASC, id ASC
             LIMIT $3
            """,
            environment,
            ready_before,
            max(1, min(int(limit), 200)),
        )
        return [_row_to_dict(r) for r in rows]

    async def record_verification(
        self,
        deploy_id: str,
        *,
        status: Literal["passed", "regressed", "skipped"],
        summary: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        if status not in ("passed", "regressed", "skipped"):
            raise ValueError(f"invalid terminal verification status: {status!r}")
        row = await self._db.fetchrow(
            """
            UPDATE deploy_events
               SET verification_status = $2,
                   verification_summary = $3::jsonb
             WHERE id = $1
            RETURNING id, repo, environment, sha, services, source, external_id,
                      deployed_at, deployed_by, verification_status, verification_summary, created_at
            """,
            deploy_id,
            status,
            json.dumps(summary, default=str) if summary is not None else None,
        )
        return _row_to_dict(row) if row is not None else None
