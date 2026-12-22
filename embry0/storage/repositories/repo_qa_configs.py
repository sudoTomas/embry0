"""DB-backed per-repo QA config — the qa.yaml v2 document in Postgres (RAV-1251).

Replaces the Phase-1 file store (``repo-configs/<owner>__<repo>/qa.yaml``) as
the source of truth: one row per repo holding the raw yaml text. Callers
validate the text with ``parse_qa_yaml_v2`` BEFORE upserting — this layer
stores what it is given. Upserts auto-register the repo in the ``repos``
registry so a configured repo always appears in listings. Every write that
changes the text appends a ``repo_config_revisions`` row in the same
transaction (ADR 0019), whichever path it came through.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from typing import Any, Final

import asyncpg
import structlog

from embry0.storage.database import DatabasePool
from embry0.storage.repositories import registrations
from embry0.storage.repositories.repo_config_revisions import RepoConfigRevisionsRepository, RevisionSource
from embry0.storage.repositories.repos import DEFAULT_FORGE, RegistrationGuard, refuse

logger = structlog.get_logger(__name__)

_COLUMNS = "repo, yaml_text, updated_by, created_at, updated_at"

# The updated_by stamps the automatic writers use, and the path each one is.
# Anything else is a person, through the dashboard, the API or MCP.
_SOURCE_BY_WRITER: Final[dict[str, RevisionSource]] = {"bootstrap": "bootstrap", "onboard-pipeline": "onboard"}


class SetupChanged(Exception):
    """The stored test setup is not the one a compare-and-set expected."""


class RepoQAConfigsRepository:
    """CRUD for the ``repo_qa_configs`` table.

    ``refuse`` is asked before every write of a QA config, which registers its repository
    (``repos.RegistrationGuard``): what it refuses raises ``RegistrationRefused`` and writes nothing. Production
    passes one (``tests/unit/api/test_verification_runs_wiring.py``); without it nothing is refused. A write on the
    caller's transaction (:meth:`upsert_recorded_if_unchanged`) is the caller's to ask first (:meth:`check_refused`).
    """

    def __init__(
        self, db: DatabasePool, *, default_forge: str = DEFAULT_FORGE, refuse: RegistrationGuard | None = None
    ) -> None:
        self._db = db
        self._default_forge = default_forge
        self._revisions = RepoConfigRevisionsRepository(db)
        self._refuse = refuse

    async def check_refused(self, repo: str) -> None:
        """Raise ``RegistrationRefused`` when a QA config of ``repo`` is refused (``refuse``). The guard reads the
        settings on a connection of its own, so a caller that writes on its own transaction asks this before it opens
        the transaction: asked inside, it could wait on a pool every such transaction holds."""
        await refuse(self._refuse, repo, "store a QA config")

    async def get(self, repo: str) -> dict[str, Any] | None:
        row = await self._db.fetchrow(f"SELECT {_COLUMNS} FROM repo_qa_configs WHERE repo = $1", repo)
        return dict(row) if row else None

    async def upsert(
        self, repo: str, yaml_text: str, updated_by: str = "", *, check: Callable[[str | None], None] | None = None
    ) -> dict[str, Any]:
        """Store the config; ``upsert_recorded`` without the revision id."""
        return (await self.upsert_recorded(repo, yaml_text, updated_by, check=check))[0]

    async def upsert_recorded(
        self,
        repo: str,
        yaml_text: str,
        updated_by: str = "",
        *,
        source: RevisionSource | None = None,
        reason: str = "",
        check: Callable[[str | None], None] | None = None,
    ) -> tuple[dict[str, Any], int | None]:
        """Store the config, auto-registering the repo (the FK requires a row),
        and record the change. Returns the stored row and the new revision's
        id, or None when the text was unchanged and nothing was recorded.

        ``check``, when given, is called with the stored setup's text (None
        when none is stored) while its row is held, before anything is
        written; whatever it raises rolls the transaction back, so a setup
        saved meanwhile is the one it judged.

        The forge is written EXPLICITLY, never left to the column's
        ``DEFAULT 'github'``: that default is a correct backfill for rows that
        predate #162, but as a live insert it is the same silent guess §3.8
        removed from ``repo_register`` — and a guessed row is worse than none,
        because ``forge_for`` then succeeds and ERR_REPO_UNREGISTERED never
        fires again for that repo. A deployment with no configured default
        refuses instead: register the repo with its forge first.

        ``source`` defaults to the path ``updated_by`` names: ``bootstrap``,
        ``onboard-pipeline`` (onboard), anything else a person.
        """
        await self.check_refused(repo)
        registered: list[str] = []
        async with self._db.transaction() as conn:
            stored = await self._upsert_on(
                conn, repo, yaml_text, updated_by, source=source, reason=reason, check=check, registered=registered
            )
        # Once committed, not inside: a cache read through the registration (a repository's CODEOWNERS, #181)
        # drops what it kept only when the registration can be read.
        for name in registered:
            registrations.written("repo", name)
        return stored

    async def upsert_recorded_if_unchanged(
        self,
        conn: asyncpg.Connection,
        repo: str,
        yaml_text: str,
        *,
        base_updated_at: datetime | None,
        updated_by: str,
        source: RevisionSource,
        reason: str,
        registered: list[str],
    ) -> tuple[dict[str, Any], int | None]:
        """``upsert_recorded`` as a compare-and-set, on the caller's connection
        inside its transaction. It writes only over the setup whose
        ``updated_at`` is ``base_updated_at`` (None: no setup is stored), and
        raises SetupChanged when another one is, so the caller's transaction
        rolls back with nothing written.

        A repository it registers is added to ``registered``: the caller notes
        each (``registrations.written``) once its transaction commits.

        It does not ask ``refuse``: the caller does, with :meth:`check_refused`, before it opens its transaction, as
        ``services.repo_setup.apply_proposal`` does (``tests/unit/storage/test_qa_config_registration_guard.py``)."""
        return await self._upsert_on(
            conn,
            repo,
            yaml_text,
            updated_by,
            source=source,
            reason=reason,
            check_base=True,
            base_updated_at=base_updated_at,
            registered=registered,
        )

    async def _upsert_on(
        self,
        conn: asyncpg.Connection,
        repo: str,
        yaml_text: str,
        updated_by: str,
        *,
        source: RevisionSource | None,
        reason: str,
        check_base: bool = False,
        base_updated_at: datetime | None = None,
        check: Callable[[str | None], None] | None = None,
        registered: list[str],
    ) -> tuple[dict[str, Any], int | None]:
        if not self._default_forge:
            exists = await conn.fetchrow("SELECT 1 FROM repos WHERE repo = $1", repo)
            if not exists:
                raise ValueError(
                    f"repo {repo!r} is not registered and DEFAULT_FORGE is empty — "
                    "register it with its forge first (POST /repos with "
                    '{"repo": "<path>", "forge": "gitlab"} or the MCP repo_register tool), '
                    "then store its QA config."
                )
        else:
            inserted = await conn.fetchrow(
                "INSERT INTO repos (repo, forge) VALUES ($1, $2) ON CONFLICT (repo) DO NOTHING RETURNING repo",
                repo,
                self._default_forge,
            )
            if inserted is not None:
                registered.append(repo)
        stored = await conn.fetchrow(
            "SELECT yaml_text, updated_at FROM repo_qa_configs WHERE repo = $1 FOR UPDATE", repo
        )
        if check_base and (stored["updated_at"] if stored is not None else None) != base_updated_at:
            raise SetupChanged(f"the test setup of {repo} changed")
        if check is not None:
            check(stored["yaml_text"] if stored is not None else None)
        # With no row there was nothing to lock: another writer's first save
        # can still be uncommitted. The insert then waits for it, and a
        # compare-and-set must not replace it ($4 false).
        row = await conn.fetchrow(
            f"""
            INSERT INTO repo_qa_configs (repo, yaml_text, updated_by)
            VALUES ($1, $2, $3)
            ON CONFLICT (repo) DO UPDATE SET
                yaml_text = EXCLUDED.yaml_text,
                updated_by = EXCLUDED.updated_by,
                updated_at = NOW()
            WHERE $4
            RETURNING {_COLUMNS}
            """,
            repo,
            yaml_text,
            updated_by,
            # A checked write judged no setup: one saved meanwhile is not replaced unjudged.
            not ((check_base or check is not None) and stored is None),
        )
        if row is None:
            raise SetupChanged(f"the test setup of {repo} was saved meanwhile")
        old = stored["yaml_text"] if stored is not None else None
        revision_id: int | None = None
        if old != yaml_text:
            revision_id = await self._revisions.append(
                conn,
                repo=repo,
                surface="qa_config",
                before=None if old is None else {"yaml_text": old},
                after={"yaml_text": yaml_text},
                actor=updated_by,
                source=source or _SOURCE_BY_WRITER.get(updated_by, "person"),
                reason=reason,
            )
        return dict(row), revision_id

    async def delete(self, repo: str) -> None:
        await self.delete_recorded(repo)

    async def delete_recorded(
        self, repo: str, *, actor: str = "", source: RevisionSource = "person", reason: str = ""
    ) -> int | None:
        """Remove the config and record it. Returns the revision id, or None
        when there was no config to remove."""
        async with self._db.transaction() as conn:
            old = await conn.fetchval("SELECT yaml_text FROM repo_qa_configs WHERE repo = $1 FOR UPDATE", repo)
            if old is None:
                return None
            await conn.execute("DELETE FROM repo_qa_configs WHERE repo = $1", repo)
            return await self._revisions.append(
                conn,
                repo=repo,
                surface="qa_config",
                before={"yaml_text": old},
                after=None,
                actor=actor,
                source=source,
                reason=reason,
            )

    async def list_repos(self) -> list[str]:
        rows = await self._db.fetch("SELECT repo FROM repo_qa_configs ORDER BY repo")
        return [r["repo"] for r in rows]
