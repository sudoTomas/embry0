"""Repository for ``alert_events`` (#898).

Persists every Alertmanager alert event (firing or resolved, mapped or unmapped)
before any healing-case promotion check so transient noise never pollutes
``healing_cases`` while maintaining a full audit trail for warning repeat counts.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Mapping
from datetime import datetime
from typing import Any

from embry0.storage.database import DatabasePool


def _row_to_dict(row: Any) -> dict[str, Any]:
    labels = row["labels"]
    annotations = row["annotations"]
    return {
        "id": str(row["id"]),
        "fingerprint": str(row["fingerprint"]),
        "alertname": str(row["alertname"]),
        "status": str(row["status"]),
        "severity": row["severity"],
        "repo": row["repo"],
        "labels": json.loads(labels) if isinstance(labels, str) else dict(labels or {}),
        "annotations": json.loads(annotations) if isinstance(annotations, str) else dict(annotations or {}),
        "starts_at": row["starts_at"],
        "ends_at": row["ends_at"],
        "healing_case_id": row["healing_case_id"],
        "created_at": row["created_at"],
    }


class AlertEventsRepository:
    """Ledger of raw Alertmanager events prior to healing-case promotion."""

    def __init__(self, db: DatabasePool) -> None:
        self._db = db

    async def record(
        self,
        *,
        fingerprint: str,
        alertname: str,
        status: str,
        severity: str | None = None,
        repo: str | None = None,
        labels: Mapping[str, Any] | None = None,
        annotations: Mapping[str, Any] | None = None,
        starts_at: datetime | None = None,
        ends_at: datetime | None = None,
        healing_case_id: str | None = None,
    ) -> dict[str, Any]:
        norm_status = status.strip().lower()
        if norm_status not in ("firing", "resolved"):
            raise ValueError(f"invalid alert status: {status!r}")
        event_id = f"ae-{uuid.uuid4().hex[:12]}"
        clean_repo = (repo or "").strip() or None
        row = await self._db.fetchrow(
            """
            INSERT INTO alert_events (
                id, fingerprint, alertname, status, severity, repo,
                labels, annotations, starts_at, ends_at, healing_case_id
            )
            VALUES ($1, $2, $3, $4, $5, $6, $7::jsonb, $8::jsonb, $9, $10, $11)
            RETURNING id, fingerprint, alertname, status, severity, repo,
                      labels, annotations, starts_at, ends_at, healing_case_id, created_at
            """,
            event_id,
            fingerprint[:200],
            alertname[:200],
            norm_status,
            (severity or "").strip().lower() or None,
            clean_repo,
            json.dumps(dict(labels or {}), default=str),
            json.dumps(dict(annotations or {}), default=str),
            starts_at,
            ends_at,
            healing_case_id,
        )
        assert row is not None
        return _row_to_dict(row)

    async def count_recent_firings(self, fingerprint: str, *, since: datetime) -> int:
        val = await self._db.fetchval(
            """
            SELECT COUNT(*)
              FROM alert_events
             WHERE fingerprint = $1
               AND status = 'firing'
               AND created_at >= $2
            """,
            fingerprint[:200],
            since,
        )
        return int(val or 0)

    async def link_case(self, event_id: str, healing_case_id: str) -> None:
        await self._db.execute(
            "UPDATE alert_events SET healing_case_id = $2 WHERE id = $1",
            event_id,
            healing_case_id,
        )

    async def list_recent(
        self,
        *,
        repo: str | None = None,
        status: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if repo is not None:
            params.append(repo)
            clauses.append(f"lower(repo) = lower(${len(params)})")
        if status is not None:
            params.append(status.strip().lower())
            clauses.append(f"status = ${len(params)}")
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(max(1, min(int(limit), 500)))
        rows = await self._db.fetch(
            f"""
            SELECT id, fingerprint, alertname, status, severity, repo,
                   labels, annotations, starts_at, ends_at, healing_case_id, created_at
              FROM alert_events
              {where}
             ORDER BY created_at DESC, id DESC
             LIMIT ${len(params)}
            """,
            *params,
        )
        return [_row_to_dict(r) for r in rows]
