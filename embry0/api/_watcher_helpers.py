"""Watcher policy, signature mask, learned-ids, and credential-registry builders (#901)."""

from __future__ import annotations

from typing import Any

import structlog
from fastapi import FastAPI

from embry0.storage.database import DatabasePool

logger = structlog.get_logger(__name__)


def _watcher_local_first_model(app: FastAPI, repo: str) -> Any:
    """``() -> model``: the model the stack's analyses prefer, '' for none (#164).

    ``background_models.watcher``, else its default, as the stack's
    repository reads them, from the settings document every tick.
    """
    from embry0.services.background_models import background_model

    models = background_model(app.state.settings, "watcher")

    async def read() -> str:
        return (await models())(repo or None)

    return read


async def _audit_refused_signature_masks(app: FastAPI, db: Any, config: Any) -> None:
    """Say, at startup, which stacks' stored signature masks their ticks leave out: an error log line per stack and
    an audit row per stack and set (``services/watcher_stacks.py``)."""
    from embry0.audit.helpers import emit_audit
    from embry0.services.watcher_stacks import audit_refused_signature_masks

    async def write(details: dict[str, Any]) -> None:
        await emit_audit(
            db,
            "watcher_signature_masks_refused",
            actor="embry0:watcher",
            details=details,
            audit_log_path=getattr(config, "audit_log_path", None),
        )

    try:
        await audit_refused_signature_masks(app.state.watcher_stacks_repo, app.state.audit_repo, write)
    except Exception:
        logger.warning("watcher_signature_masks_audit_failed", exc_info=True)


def _watcher_signature_masks(app: FastAPI, repo: str) -> Any:
    """``() -> masks``: the stack's own signature masks as its row holds them now, None when it has no row (#172).

    The watcher reads them every tick, so a PUT applies to the next tick
    without a restart. A stored set that no longer checks reads as none.
    """

    async def read() -> list[dict[str, str]] | None:
        from embry0.services.watcher_stacks import signature_masks_of

        stack = await app.state.watcher_stacks_repo.get(repo)
        return None if stack is None else signature_masks_of(stack)

    return read


def _stack_signature_masks(app: FastAPI) -> Any:
    """``(repo) -> masks``: :func:`_watcher_signature_masks` for any stack, by its repo.

    The confirm-healed sweep judges the cases of every stack, and matches a
    case's template against the lines its watcher recorded: with the masks
    the watcher made them with, or a line they fold reads as silent.
    """

    async def read(repo: str) -> list[dict[str, str]] | None:
        result: list[dict[str, str]] | None = await _watcher_signature_masks(app, repo)()
        return result

    return read


def _stack_decided_ids(app: FastAPI) -> Any:
    """``(repo) -> decisions``: every decision a stack made of its correlation-id tokens (#931), whatever its
    ``learned_ids`` says now.

    The confirm-healed sweep reads with them the other templates a case's
    line had, before or after a decision was applied, turned on or turned off:
    a case opened on the new one would otherwise read its line's history only
    since the move (:func:`_stack_learned_ids` gives them only while the stack
    applies them, to read lines as its watcher makes them).
    """

    async def read(repo: str) -> dict[str, dict[int, str]]:
        decisions: dict[str, dict[int, str]]
        decisions, _ = await app.state.signature_parts_repo.decisions(repo=repo or None)
        return decisions

    return read


def _stack_learned_ids(app: FastAPI) -> Any:
    """``(repo) -> decisions``: what a stack learned of its correlation-id tokens (#832), when it applies them.

    None when the stack's ``learned_ids`` (its own value, else the settings
    document's ``watcher`` section) is not ``on``, or it has no row: the
    confirm-healed sweep then matches a case's templates with the shape rule
    alone, as the stack's watcher makes them.
    """
    from embry0.services.watcher_stacks import usable_settings
    from embry0.settings.sections.watcher import WATCHER

    async def read(repo: str) -> dict[str, dict[int, str]] | None:
        stack = await app.state.watcher_stacks_repo.get(repo)
        if stack is None:
            return None
        mode = (
            usable_settings(stack).get("learned_ids") or (await app.state.settings.snapshot()).get(WATCHER).learned_ids
        )
        if mode != "on":
            return None
        decisions: dict[str, dict[int, str]]
        decisions, _ = await app.state.signature_parts_repo.decisions(repo=repo or None)
        return decisions

    return read


def _watcher_slop_policy(app: FastAPI, repo: str) -> Any:
    """``() -> policy``: the settings document's ``slop_policy`` as the stack's repository reads it now (#169).

    Read for each analysis and each filing, so a change applies to the next
    one without a restart: what the analysis is told of slop, the kinds its
    verdict may name and the heading of a slop finding's ticket.
    """
    from embry0.settings.sections.slop_policy import SLOP_POLICY

    async def read() -> Any:
        return (await app.state.settings.snapshot()).get(SLOP_POLICY, repo=repo or None)

    return read


def _watcher_settings(app: FastAPI) -> Any:
    """``() -> section``: the settings document's ``watcher`` section as the deployment sets it now (#738).

    Read on every tick, so a change applies to the next one without a
    restart: whether a stack's drafts are auto-accepted and the bar they must
    clear, and how long a signature found clean is held. A stack's own values
    of its keys win over it (``StackConfig.section_overrides``).
    """
    from embry0.settings.sections.watcher import WATCHER

    async def read() -> Any:
        return (await app.state.settings.snapshot()).get(WATCHER)

    return read


def _watcher_stack(app: FastAPI, repo: str) -> Any:
    """``() -> stack``: the stack's row as it is stored now, None when it is gone (#746).

    Each watcher reads it before every tick, so a PUT applies to the next tick
    without a restart: its settings, LogQL, tracker and whether it is enabled.
    """

    async def read() -> Any:
        return await app.state.watcher_stacks_repo.get(repo)

    return read


def _watcher_auto_acceptor(app: FastAPI) -> Any:
    """``(repo, bar) -> accepted``: accepts a stack's tracked drafts that clear its bar (spec 2026-10-25).

    Each through the path ``POST /cases/{id}/accept`` takes, as
    ``embry0:auto-accept``, with its own audit row; a draft an owner already
    answered as a proposal is left alone, and the day's count is the jobs that
    actor dispatched for this stack's repository in the last 24 hours (#172):
    each stack's cap is its own.
    """

    async def run(repo: str, bar: Any) -> list[dict[str, str]]:
        import dataclasses
        from datetime import UTC, datetime, timedelta

        from embry0.api.v1.cases import accept_case_as
        from embry0.api.v1.organizations import app_request
        from embry0.audit.helpers import emit_audit
        from embry0.orchestration.dispatch_actors import AUTO_ACCEPT
        from embry0.services.healing.service import LABEL_LOCKS
        from embry0.services.proposals import still_open
        from embry0.services.watcher_auto_accept import NoLongerEligible, auto_accept, why_not
        from embry0.storage.repositories.budget_spend import BudgetSpendRepository

        state = app.state
        now = datetime.now(UTC)
        cases = state.healing_cases_repo
        candidates = await cases.tracked_watcher_drafts(repo=repo)
        if not candidates:
            return []
        accepted_today = await BudgetSpendRepository(state.db).dispatch_count_since(
            AUTO_ACCEPT, now - timedelta(days=1), repo=repo
        )
        proposals = getattr(state, "proposals_repo", None)
        decisions = await proposals.decisions() if proposals is not None else {}
        request = app_request(app)

        async def accept(case_id: str) -> str:
            # Who said yes is embry0's own actor, given as itself: no request body, and no name a request gives.
            # The case as it is now, and held so until its job is started: a later analysis may take its label away.
            async with LABEL_LOCKS.hold(case_id):
                fresh = await cases.get(case_id)
                reason = "the case is gone" if fresh is None else why_not(fresh, bar, now)
                if reason is not None:
                    raise NoLongerEligible(reason)
                result = await accept_case_as(case_id, request, cases, actor=AUTO_ACCEPT)
            job_id = str(result.get("job_id") or "")
            await emit_audit(
                state.db,
                "case_auto_accepted",
                actor=AUTO_ACCEPT,
                details={"case_id": case_id, "repo": repo, "job_id": job_id, "bar": dataclasses.asdict(bar)},
                audit_log_path=getattr(state.config, "audit_log_path", None),
            )
            return job_id

        return await auto_accept(
            candidates=candidates,
            bar=bar,
            accepted_today=accepted_today,
            answered=lambda proposal_id: not still_open(proposal_id, decisions, now),
            accept=accept,
            now=now,
        )

    return run


def _build_credential_registry(app: FastAPI, db: DatabasePool) -> None:
    """Put the credential repository and resolver on app.state. Stores references only: no DB call."""
    from embry0.services.credentials.resolver import CredentialResolver
    from embry0.services.run_with import job_pins_reader
    from embry0.storage.repositories.credentials import CredentialsRepository
    from embry0.storage.repositories.jobs import JobsRepository
    from embry0.storage.repositories.repos import DEFAULT_FORGE, ReposRepository

    app.state.credentials_repo = CredentialsRepository(db)
    app.state.credential_resolver = CredentialResolver(
        app.state.credentials_repo,
        getattr(app.state, "secrets_provider", None),
        app.state.config,
        # The key a person chose for a job serves it (spec 2026-10-25, run with).
        job_pins=job_pins_reader(JobsRepository(db)),
        # A model account bound to an owner serves the owner's repositories on its forge alone.
        repo_forge=ReposRepository(
            db, default_forge=getattr(app.state.config, "default_forge", DEFAULT_FORGE)
        ).forge_or_none,
    )
