"""Repository for ``repo_decision_memories`` (#897).

Stores durable, human-editable, repo-scoped rules distilled from human feedback
(declined proposals, PR send-backs, job rating notes, durable ask_user answers,
and direct operator entries). All repo lookups are case-insensitive on
``lower(repo)`` so registry casing never hides or splits memories.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from typing import Any, cast

from embry0.services.decision_memory import (
    VALID_SCOPES,
    VALID_SOURCE_KINDS,
    DecisionMemoryRule,
    MemoryScope,
    MemorySourceKind,
    MemoryStatus,
    normalize_area,
    normalize_rule_text,
)
from embry0.storage.database import DatabasePool

_UNSET: Any = object()
_VALID_STATUSES: frozenset[str] = frozenset({"active", "superseded", "dismissed"})


def _row_to_dict(row: Any) -> dict[str, Any]:
    return {
        "id": str(row["id"]),
        "repo": str(row["repo"]),
        "area": row["area"],
        "scope": str(row["scope"]),
        "rule": str(row["rule"]),
        "source_kind": str(row["source_kind"]),
        "source_id": str(row["source_id"]),
        "created_by": row["created_by"],
        "confirmed_count": int(row["confirmed_count"]),
        "status": str(row["status"]),
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "last_applied_at": row["last_applied_at"],
    }


def _row_to_rule(row: Any) -> DecisionMemoryRule:
    return DecisionMemoryRule(
        id=str(row["id"]),
        repo=str(row["repo"]),
        scope=cast(MemoryScope, str(row["scope"])),
        rule=str(row["rule"]),
        source_kind=cast(MemorySourceKind, str(row["source_kind"])),
        source_id=str(row["source_id"]),
        area=row["area"],
        confirmed_count=int(row["confirmed_count"]),
        status=cast(MemoryStatus, str(row["status"])),
        created_at=row["created_at"],
    )


class DecisionMemoriesRepository:
    """CRUD and prompt-read repository for ``repo_decision_memories``."""

    def __init__(self, db: DatabasePool) -> None:
        self._db = db

    async def list_for_repo(
        self,
        repo: str,
        *,
        status: MemoryStatus | None = "active",
        scope: MemoryScope | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        """List memories for ``repo`` ordered by confirmations and recency."""
        clauses = ["lower(repo) = lower($1)"]
        params: list[Any] = [repo]
        if status is not None:
            if status not in _VALID_STATUSES:
                raise ValueError(f"invalid memory status: {status!r}")
            params.append(status)
            clauses.append(f"status = ${len(params)}")
        if scope is not None:
            if scope not in VALID_SCOPES:
                raise ValueError(f"invalid memory scope: {scope!r}")
            params.append(scope)
            clauses.append(f"scope = ${len(params)}")
        capped = max(1, min(int(limit), 500))
        params.append(capped)
        rows = await self._db.fetch(
            f"""
            SELECT id, repo, area, scope, rule, source_kind, source_id,
                   created_by, confirmed_count, status, created_at, updated_at, last_applied_at
              FROM repo_decision_memories
             WHERE {" AND ".join(clauses)}
             ORDER BY (status = 'active') DESC, confirmed_count DESC, created_at DESC, id ASC
             LIMIT ${len(params)}
            """,
            *params,
        )
        return [_row_to_dict(r) for r in rows]

    async def list_rules_for_prompt(
        self,
        repo: str,
        *,
        scope: MemoryScope | None = None,
        limit: int = 100,
    ) -> list[DecisionMemoryRule]:
        """Fetch active rules for prompt injection or distillation deduplication."""
        capped = max(1, min(int(limit), 200))
        if scope is None:
            rows = await self._db.fetch(
                """
                SELECT id, repo, area, scope, rule, source_kind, source_id,
                       confirmed_count, status, created_at
                  FROM repo_decision_memories
                 WHERE lower(repo) = lower($1)
                   AND status = 'active'
                 ORDER BY confirmed_count DESC, created_at DESC, id ASC
                 LIMIT $2
                """,
                repo,
                capped,
            )
        else:
            if scope not in VALID_SCOPES:
                raise ValueError(f"invalid memory scope: {scope!r}")
            rows = await self._db.fetch(
                """
                SELECT id, repo, area, scope, rule, source_kind, source_id,
                       confirmed_count, status, created_at
                  FROM repo_decision_memories
                 WHERE lower(repo) = lower($1)
                   AND status = 'active'
                   AND scope IN ($2, 'all')
                 ORDER BY confirmed_count DESC, created_at DESC, id ASC
                 LIMIT $3
                """,
                repo,
                scope,
                capped,
            )
        return [_row_to_rule(r) for r in rows]

    async def get(self, memory_id: str, *, repo: str | None = None) -> dict[str, Any] | None:
        if repo is None:
            row = await self._db.fetchrow(
                """
                SELECT id, repo, area, scope, rule, source_kind, source_id,
                       created_by, confirmed_count, status, created_at, updated_at, last_applied_at
                  FROM repo_decision_memories
                 WHERE id = $1
                """,
                memory_id,
            )
        else:
            row = await self._db.fetchrow(
                """
                SELECT id, repo, area, scope, rule, source_kind, source_id,
                       created_by, confirmed_count, status, created_at, updated_at, last_applied_at
                  FROM repo_decision_memories
                 WHERE id = $1 AND lower(repo) = lower($2)
                """,
                memory_id,
                repo,
            )
        return _row_to_dict(row) if row is not None else None

    async def create(
        self,
        *,
        repo: str,
        rule: str,
        scope: MemoryScope = "all",
        area: str | None = None,
        source_kind: MemorySourceKind = "operator",
        source_id: str = "",
        created_by: str | None = None,
        memory_id: str | None = None,
    ) -> dict[str, Any]:
        cleaned_rule = normalize_rule_text(rule)
        if not cleaned_rule:
            raise ValueError("decision memory rule must not be empty")
        if scope not in VALID_SCOPES:
            raise ValueError(f"invalid memory scope: {scope!r}")
        if source_kind not in VALID_SOURCE_KINDS:
            raise ValueError(f"invalid memory source_kind: {source_kind!r}")
        cleaned_area = normalize_area(area)
        mid = memory_id or f"mem-{uuid.uuid4().hex[:12]}"
        actor = created_by.strip() if isinstance(created_by, str) and created_by.strip() else None
        row = await self._db.fetchrow(
            """
            INSERT INTO repo_decision_memories (
                id, repo, area, scope, rule, source_kind, source_id, created_by
            )
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8)
            RETURNING id, repo, area, scope, rule, source_kind, source_id,
                      created_by, confirmed_count, status, created_at, updated_at, last_applied_at
            """,
            mid,
            repo,
            cleaned_area,
            scope,
            cleaned_rule,
            source_kind,
            (source_id or "")[:200],
            actor,
        )
        assert row is not None
        return _row_to_dict(row)

    async def update(
        self,
        memory_id: str,
        *,
        repo: str,
        rule: str = _UNSET,
        scope: MemoryScope = _UNSET,
        area: str | None = _UNSET,
        status: MemoryStatus = _UNSET,
    ) -> dict[str, Any] | None:
        sets: list[str] = []
        params: list[Any] = [memory_id, repo]
        if rule is not _UNSET:
            cleaned = normalize_rule_text(rule)
            if not cleaned:
                raise ValueError("decision memory rule must not be empty")
            params.append(cleaned)
            sets.append(f"rule = ${len(params)}")
        if scope is not _UNSET:
            if scope not in VALID_SCOPES:
                raise ValueError(f"invalid memory scope: {scope!r}")
            params.append(scope)
            sets.append(f"scope = ${len(params)}")
        if area is not _UNSET:
            params.append(normalize_area(area))
            sets.append(f"area = ${len(params)}")
        if status is not _UNSET:
            if status not in _VALID_STATUSES:
                raise ValueError(f"invalid memory status: {status!r}")
            params.append(status)
            sets.append(f"status = ${len(params)}")
        if not sets:
            return await self.get(memory_id, repo=repo)
        sets.append("updated_at = NOW()")
        row = await self._db.fetchrow(
            f"""
            UPDATE repo_decision_memories
               SET {", ".join(sets)}
             WHERE id = $1 AND lower(repo) = lower($2)
            RETURNING id, repo, area, scope, rule, source_kind, source_id,
                      created_by, confirmed_count, status, created_at, updated_at, last_applied_at
            """,
            *params,
        )
        return _row_to_dict(row) if row is not None else None

    async def reinforce(self, memory_id: str, *, repo: str) -> dict[str, Any] | None:
        row = await self._db.fetchrow(
            """
            UPDATE repo_decision_memories
               SET confirmed_count = confirmed_count + 1,
                   updated_at = NOW()
             WHERE id = $1 AND lower(repo) = lower($2) AND status = 'active'
            RETURNING id, repo, area, scope, rule, source_kind, source_id,
                      created_by, confirmed_count, status, created_at, updated_at, last_applied_at
            """,
            memory_id,
            repo,
        )
        return _row_to_dict(row) if row is not None else None

    async def dismiss(self, memory_id: str, *, repo: str) -> dict[str, Any] | None:
        return await self.update(memory_id, repo=repo, status="dismissed")

    async def delete(self, memory_id: str, *, repo: str) -> bool:
        row = await self._db.fetchrow(
            "DELETE FROM repo_decision_memories WHERE id = $1 AND lower(repo) = lower($2) RETURNING id",
            memory_id,
            repo,
        )
        return row is not None

    async def touch_applied(self, memory_ids: Sequence[str]) -> None:
        ids = [mid for mid in memory_ids if isinstance(mid, str) and mid]
        if not ids:
            return
        await self._db.execute(
            "UPDATE repo_decision_memories SET last_applied_at = NOW() WHERE id = ANY($1::text[])",
            ids,
        )
