"""Leads (spec 2026-10-25): what the finders saw, one row per lead, never deleted.

``upsert`` writes what a finder sees on a pass (a lead seen again keeps its
``first_seen`` and comes back open if it had gone); ``mark_gone`` closes the
leads of a repository and kind that a whole read no longer saw. ``expire``
closes the scout's leads nobody answered in time (#798); an expired lead seen
again stays expired, as it was, unless it is seen graded worse, which offers
it again.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from datetime import datetime
from typing import Any

from embry0.services.leads import SEVERITIES, Lead
from embry0.storage.database import DatabasePool, read_jsonb_text

#: The stored severities by rank, least first, as ``embry0.services.leads.SEVERITIES`` orders them.
_RANKED = "ARRAY[" + ", ".join(f"'{severity}'" for severity in SEVERITIES) + "]"
#: An upsert's lead is graded worse than the row it meets.
_WORSE = f"array_position({_RANKED}, EXCLUDED.severity) > array_position({_RANKED}, leads.severity)"
#: The row an upsert meets is expired, and stays so: the lead seen again is graded no worse.
_STAYS_EXPIRED = f"(leads.state = 'expired' AND NOT ({_WORSE}))"
#: What a lead seen again refreshes, unless it stays expired: then it keeps what it said when it expired.
_REFRESHED = ", ".join(
    f"{column} = CASE WHEN {_STAYS_EXPIRED} THEN leads.{column} ELSE EXCLUDED.{column} END"
    for column in ("title", "summary", "details", "url", "severity", "effort", "action", "area", "data")
)

_COLUMNS = (
    "id, kind, repo, source_key, title, summary, details, url, severity, effort, action, area, data, state,"
    " first_seen, last_seen, gone_at"
)


def _row(record: Any) -> dict[str, Any]:
    row = dict(record)
    # The pool decodes JSONB; a pool without the codec hands back its text.
    if isinstance(row.get("data"), str):
        row["data"] = read_jsonb_text(row["data"])  # as the codec reads it, not a second copy (#597)
    return row


class LeadsRepository:
    def __init__(self, db: DatabasePool) -> None:
        self._db = db

    async def upsert(self, leads: Sequence[Lead], *, now: datetime, areas: dict[str, str | None] | None = None) -> None:
        """Write ``leads`` as seen at ``now``; ``areas`` maps a lead id to its area name."""
        for lead in leads:
            data = {**dict(lead.data), "paths": list(lead.paths), "labels": list(lead.labels)}
            await self._db.execute(
                f"""
                INSERT INTO leads (id, kind, repo, source_key, title, summary, details, url, severity, effort,
                                   action, area, data, state, first_seen, last_seen)
                VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, 'open', $14, $14)
                ON CONFLICT (id) DO UPDATE SET
                    -- Seen again, a gone lead is open again. An expired one was offered long enough (#798), unless
                    -- it is found graded worse: then it is offered again, at its new severity, for that severity's
                    -- days from now (offered_at). One that stays expired keeps what it said and its severity, so a
                    -- milder sighting never lowers the bar the next one is measured against; only last_seen moves.
                    {_REFRESHED},
                    last_seen = EXCLUDED.last_seen,
                    state = CASE WHEN {_STAYS_EXPIRED} THEN 'expired' ELSE 'open' END,
                    gone_at = CASE WHEN {_STAYS_EXPIRED} THEN leads.gone_at END,
                    offered_at = CASE WHEN leads.state = 'expired' AND {_WORSE} THEN EXCLUDED.last_seen
                                      ELSE leads.offered_at END
                """,
                lead.id,
                lead.kind,
                lead.repo,
                lead.source_key,
                lead.title[:500],
                lead.summary[:1000],
                lead.details[:8000],
                lead.url,
                lead.severity,
                lead.effort,
                lead.action,
                (areas or {}).get(lead.id),
                data,
                now,
            )

    async def mark_gone(self, repo: str, kind: str, seen: Collection[str], *, now: datetime) -> int:
        """Close the open leads of ``repo`` and ``kind`` not in ``seen``; how many closed."""
        result = await self._db.execute(
            """
            UPDATE leads SET state = 'gone', gone_at = $4
            WHERE repo = $1 AND kind = $2 AND state = 'open' AND NOT (id = ANY($3::text[]))
            """,
            repo,
            kind,
            sorted(seen),
            now,
        )
        try:
            return int(str(result).rsplit(" ", 1)[-1])
        except ValueError:
            return 0

    async def known_ids(self, repo: str, kind: str) -> set[str]:
        """Every lead of ``repo`` and ``kind`` ever stored, open or gone."""
        rows = await self._db.fetch("SELECT id FROM leads WHERE repo = $1 AND kind = $2", repo, kind)
        return {str(r["id"]) for r in rows}

    async def open_sources(self, repo: str, kind: str) -> dict[str, str]:
        """The open leads of ``repo`` and ``kind``: id to what the finder knows it by."""
        rows = await self._db.fetch(
            "SELECT id, source_key FROM leads WHERE repo = $1 AND kind = $2 AND state = 'open'", repo, kind
        )
        return {str(r["id"]): str(r["source_key"]) for r in rows}

    async def new_since(self, repo: str, kind: str, since: datetime) -> int:
        """Leads of ``repo`` and ``kind`` first seen after ``since``: what a daily cap counts."""
        return int(
            await self._db.fetchval(
                "SELECT count(*) FROM leads WHERE repo = $1 AND kind = $2 AND first_seen > $3", repo, kind, since
            )
            or 0
        )

    async def close(self, lead_id: str, *, now: datetime) -> bool:
        """Close one open lead (a knowledge map's weed whose bloat marks were all taken back); whether it was open."""
        result = await self._db.execute(
            "UPDATE leads SET state = 'gone', gone_at = $2 WHERE id = $1 AND state = 'open'", lead_id, now
        )
        return str(result).endswith(" 1")

    async def expire(
        self, *, before: Mapping[str, datetime], now: datetime, templates: Collection[str]
    ) -> list[dict[str, Any]]:
        """Expire, at ``now``, every open lead a scouting job of one of ``templates`` stored that was put on offer
        (first seen, or reopened graded worse: ``offered_at``) before its severity's cutoff in ``before`` (a
        severity it does not name never expires) and that no person answered: no accept, decline or snooze in
        ``proposal_decisions``. An expiry writes no decision there, so what people decided stays apart from what
        nobody answered. The leads expired, ``{id, repo, kind, severity}`` each."""
        severities = sorted(before)
        if not severities:
            return []
        rows = await self._db.fetch(
            """
            UPDATE leads SET state = 'expired', gone_at = $1
            FROM unnest($2::text[], $3::timestamptz[]) AS cutoff(severity, before)
            WHERE leads.state = 'open' AND leads.severity = cutoff.severity
              AND COALESCE(leads.offered_at, leads.first_seen) < cutoff.before
              AND leads.data->>'template' = ANY($4::text[])
              AND NOT EXISTS (SELECT 1 FROM proposal_decisions d WHERE d.proposal_id = leads.id)
            RETURNING leads.id, leads.repo, leads.kind, leads.severity
            """,
            now,
            severities,
            [before[severity] for severity in severities],
            sorted(templates),
        )
        return [dict(r) for r in rows]

    async def open_by_source_prefix(self, kind: str, prefix: str) -> list[dict[str, Any]]:
        """The open leads of ``kind`` whose ``source_key`` starts with ``prefix`` (one knowledge map's weeds)."""
        escaped = prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        rows = await self._db.fetch(
            f"SELECT {_COLUMNS} FROM leads WHERE kind = $1 AND state = 'open' AND source_key LIKE $2 ESCAPE '\\'",
            kind,
            escaped + "%",
        )
        return [_row(r) for r in rows]

    async def open_leads(self) -> list[dict[str, Any]]:
        rows = await self._db.fetch(
            f"SELECT {_COLUMNS} FROM leads WHERE state = 'open' ORDER BY first_seen DESC, id DESC"
        )
        return [_row(r) for r in rows]

    async def get(self, lead_id: str) -> dict[str, Any] | None:
        row = await self._db.fetchrow(f"SELECT {_COLUMNS} FROM leads WHERE id = $1", lead_id)
        return _row(row) if row else None

    async def list(
        self,
        *,
        repo: str | None = None,
        kind: str | None = None,
        state: str | None = "open",
        limit: int = 200,
        repos: Sequence[str] | None = None,
    ) -> list[dict[str, Any]]:
        """The leads, most recently seen first; ``repos`` (lower-cased slugs) narrows them to those repositories."""
        clauses: list[str] = []
        args: list[Any] = []
        for column, value in (("lower(repo)", repo.lower() if repo else None), ("kind", kind), ("state", state)):
            if value is not None:
                args.append(value)
                clauses.append(f"{column} = ${len(args)}")
        if repos is not None:
            args.append(list(repos))
            clauses.append(f"lower(repo) = ANY(${len(args)}::text[])")
        args.append(limit)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        rows = await self._db.fetch(
            f"SELECT {_COLUMNS} FROM leads {where} ORDER BY last_seen DESC, id DESC LIMIT ${len(args)}", *args
        )
        return [_row(r) for r in rows]
