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


#: Every state the leads table lets a lead be in (``leads_state_check``): ``expired`` is #798's. A query naming them all
#: reads with the (state, repo, kind) index; a test holds this to the constraint, so a new state cannot be missed.
LEAD_STATES: tuple[str, ...] = ("open", "gone", "expired")


#: How many repeats of a lead ``data.repeats`` holds whole; ``data.repeated`` counts them all.
REPEATS_KEPT = 5


def _repeats_after(
    data: Mapping[str, Any], records: Sequence[Mapping[str, Any]], now: datetime
) -> tuple[list[Any], dict[str, Any]]:
    """``data.repeats`` and ``data.repeated`` once ``records`` came at ``now``: the last :data:`REPEATS_KEPT` whole,
    and how many repeats in all with when the first and the last came."""
    kept = data.get("repeats")
    previous = list(kept) if isinstance(kept, list) else []
    summary = data.get("repeated")
    summary = summary if isinstance(summary, Mapping) else {}
    at = now.isoformat()
    first = previous[0] if previous and isinstance(previous[0], Mapping) else {}
    recent = [*previous, *({**record, "at": at} for record in records)]
    return recent[-REPEATS_KEPT:], {
        "count": int(summary.get("count") or len(previous)) + len(records),
        "first_at": summary.get("first_at") or first.get("at") or at,
        "last_at": at,
    }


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

    async def add(self, leads: Sequence[Lead], *, now: datetime, areas: dict[str, str | None] | None = None) -> int:
        """Store ``leads`` as first seen at ``now``; a lead whose id is stored already is left exactly as it is, so
        a finding never overwrites what another one stored. How many were stored."""
        added = 0
        for lead in leads:
            data = {**dict(lead.data), "paths": list(lead.paths), "labels": list(lead.labels)}
            result = await self._db.execute(
                """
                INSERT INTO leads (id, kind, repo, source_key, title, summary, details, url, severity, effort,
                                   action, area, data, state, first_seen, last_seen)
                VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, 'open', $14, $14)
                ON CONFLICT (id) DO NOTHING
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
            added += str(result).endswith(" 1")
        return added

    async def seen_again(self, found: Mapping[str, Sequence[Mapping[str, Any]]], *, now: datetime) -> None:
        """Mark each lead of ``found`` seen at ``now`` and keep what found it again (lead id to one record per repeat,
        as the scout writes them), so nothing a run found is lost: the places a record cites join the lead's
        ``data.places``, ``data.repeats`` holds the last :data:`REPEATS_KEPT` records whole, and ``data.repeated``
        counts them all and says when the first and the last came. What the lead says, its state and its answers do
        not change."""
        for lead_id, records in found.items():
            async with self._db.transaction() as conn:
                stored = await conn.fetchval("SELECT data FROM leads WHERE id = $1 FOR UPDATE", lead_id)
                if stored is None:
                    continue
                data = dict(read_jsonb_text(stored) if isinstance(stored, str) else stored)
                if isinstance(data.get("places"), list):
                    places = list(data["places"])
                    for record in records:
                        places += [p for p in record.get("places") or () if p not in places]
                    data["places"] = places
                data["repeats"], data["repeated"] = _repeats_after(data, records, now)
                await conn.execute(
                    "UPDATE leads SET last_seen = GREATEST(last_seen, $2), data = $3 WHERE id = $1", lead_id, now, data
                )

    async def scout_leads(self, repo: str, kind: str, template: str, anchors: Sequence[str]) -> list[dict[str, Any]]:
        """The leads of ``kind`` a ``template`` scouting job stored for ``repo`` that a new finding could repeat:
        any state, answered or not (``decided``: any accept, decline or snooze), whose ``anchor`` is one of
        ``anchors``, and every one stored before anchors were kept, which the scout reads once and writes back
        (:meth:`annotate`). Only what the comparison reads: never the details a person reads.

        The repository is matched in any case, as a lead's id matches it: a run spelling it otherwise must still find
        what an insert would collide with, or its finding would add nothing and record no repeat. It names every state
        the table allows (:data:`LEAD_STATES`), so the (state, lower(repo), kind) index of migration 169 finds them."""
        rows = await self._db.fetch(
            """
            SELECT id, kind, source_key, title, severity, first_seen, area, state,
                   data->>'job_id' AS job_id, data->>'crack' AS crack, data->>'grade' AS grade,
                   data->'places' AS places,
                   CASE WHEN data ? 'places' THEN NULL ELSE data->>'evidence' END AS evidence,
                   data->>'fingerprint' AS fingerprint,
                   CASE WHEN data ? 'fingerprint' THEN NULL ELSE data->>'pull' END AS pull,
                   EXISTS (SELECT 1 FROM proposal_decisions d WHERE d.proposal_id = leads.id) AS decided
            FROM leads
            WHERE state = ANY($1::text[]) AND lower(repo) = lower($2) AND kind = $3 AND data->>'template' = $4
              AND (data->>'anchor' = ANY($5::text[]) OR NOT data ? 'anchor')
            ORDER BY first_seen, id
            """,
            list(LEAD_STATES),
            repo,
            kind,
            template,
            sorted(set(anchors)),
        )
        return [dict(r) for r in rows]

    async def annotate(self, patches: Mapping[str, Mapping[str, Any]]) -> None:
        """Add each patch's keys to its lead's ``data`` (lead id to keys), and change nothing else."""
        for lead_id, patch in patches.items():
            await self._db.execute("UPDATE leads SET data = data || $2::jsonb WHERE id = $1", lead_id, dict(patch))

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

    async def acceptance_counts(
        self,
        repos: Sequence[str],
        *,
        since: datetime,
    ) -> dict[tuple[str, str], tuple[int, int]]:
        """Count trailing ``(accepted, declined)`` decisions per ``(lower(repo), kind)`` since ``since`` (#897).

        Uses only the newest decision per ``proposal_id`` in ``proposal_decisions``,
        counts ``accept`` vs ``decline`` (ignoring ``snooze``), and excludes
        historical bulk age-out cleanups (``reason ILIKE 'aged out:%'``) so
        housekeeping purges never masquerade as human rejections.
        """
        lowered = sorted({r.lower() for r in repos if r})
        if not lowered:
            return {}
        rows = await self._db.fetch(
            """
            WITH latest AS (
                SELECT DISTINCT ON (d.proposal_id)
                       d.proposal_id, d.repo, d.kind, d.decision, d.reason, d.created_at
                FROM proposal_decisions d
                WHERE lower(d.repo) = ANY($1::text[])
                  AND d.created_at >= $2
                ORDER BY d.proposal_id, d.created_at DESC, d.id DESC
            )
            SELECT lower(latest.repo) AS repo,
                   latest.kind,
                   COUNT(*) FILTER (WHERE latest.decision = 'accept')::int AS accepted,
                   COUNT(*) FILTER (WHERE latest.decision = 'decline')::int AS declined
            FROM latest
            WHERE latest.decision IN ('accept', 'decline')
              AND NOT (
                  latest.decision = 'decline'
                  AND btrim(COALESCE(latest.reason, '')) ILIKE 'aged out:%'
              )
            GROUP BY lower(latest.repo), latest.kind
            """,
            lowered,
            since,
        )
        return {(str(r["repo"]), str(r["kind"])): (int(r["accepted"]), int(r["declined"])) for r in rows}

    async def open_scout_lead_counts(self, repos: Sequence[str], *, templates: Collection[str]) -> dict[str, int]:
        """Count unanswered open scout leads per lowercased repository slug (#899).

        Only counts rows with ``state = 'open'`` that have no decision in
        ``proposal_decisions``, so accepting, declining, or snoozing leads
        actually drains the backlog cap.
        """
        lowered = sorted({r.lower() for r in repos if r})
        tmpl = sorted({str(t) for t in templates if t})
        if not lowered or not tmpl:
            return {}
        rows = await self._db.fetch(
            """
            SELECT lower(leads.repo) AS repo, count(*)::int AS open_count
            FROM leads
            WHERE leads.state = 'open'
              AND lower(leads.repo) = ANY($1::text[])
              AND leads.kind IN ('crack', 'weed')
              AND leads.data->>'template' = ANY($2::text[])
              AND NOT EXISTS (SELECT 1 FROM proposal_decisions d WHERE d.proposal_id = leads.id)
            GROUP BY lower(leads.repo)
            """,
            lowered,
            tmpl,
        )
        return {str(r["repo"]): int(r["open_count"]) for r in rows}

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
