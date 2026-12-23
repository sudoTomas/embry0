"""Background distillation service and fail-open prompt loader for Decision Memory (#897).

Turns human feedback (proposal decline reasons, PR send-back notes, job rating
notes, and durable ask_user answers) into concise repo-scoped rules via one
metered, budget-gated chat-completions call through :class:`BackgroundCalls`
(``background_models.decision_memory``), with zero sandbox provisioning and
strict fail-open behavior so user-facing actions and agent runs never block or
fail if distillation or memory loading errors.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any

import httpx
import structlog

from embry0.services.background_models import BackgroundCallRefused, ModelLookup
from embry0.services.decision_memory import (
    DistillationVerdict,
    MemoryScope,
    MemorySourceKind,
    build_distillation_prompt,
    parse_distillation_response,
    render_decision_memory_block,
)

logger = structlog.get_logger(__name__)

_FEATURE = "decision_memory"
_DISTILL_SYSTEM = (
    "You distill reusable repository engineering rules from human review and triage feedback. "
    "Output only a single valid JSON object matching the requested schema."
)
_MAX_CONCURRENT_TASKS = 8


def _is_bulk_aged_out(feedback_text: str) -> bool:
    """Exclude bulk age-out cleanups ('Aged out: ...') so they never waste LLM spend or pollute memory."""
    return feedback_text.strip().lower().startswith("aged out:")


class DecisionMemoryDistiller:
    """Lightweight, bounded background distiller backed by ``BackgroundCalls``."""

    def __init__(
        self,
        *,
        memories: Any,
        calls: Any,
        model_reader: Callable[[], Awaitable[ModelLookup]],
        client: httpx.AsyncClient | None = None,
        max_concurrent: int = _MAX_CONCURRENT_TASKS,
    ) -> None:
        self._memories = memories
        self._calls = calls
        self._model_reader = model_reader
        self._owns_client = client is None
        self._client = client or httpx.AsyncClient()
        self._max_concurrent = max(1, int(max_concurrent))
        self._tasks: set[asyncio.Task[Any]] = set()

    def schedule(
        self,
        *,
        repo: str,
        source_kind: MemorySourceKind,
        source_id: str,
        feedback_text: str,
        context_summary: str,
        actor: str | None = None,
    ) -> bool:
        """Enqueue background distillation if feedback is substantive and capacity allows.

        Returns True when scheduled, False when skipped (blank/aged-out feedback or queue full).
        Never raises.
        """
        if not repo or not feedback_text or not feedback_text.strip() or _is_bulk_aged_out(feedback_text):
            return False
        if len(self._tasks) >= self._max_concurrent:
            logger.info("decision_memory_distill_saturated", repo=repo, in_flight=len(self._tasks))
            return False
        try:
            task = asyncio.create_task(
                self.distill_once(
                    repo=repo,
                    source_kind=source_kind,
                    source_id=source_id,
                    feedback_text=feedback_text,
                    context_summary=context_summary,
                    actor=actor,
                ),
                name=f"decision-memory-distill-{source_kind}",
            )
        except RuntimeError:
            return False
        self._tasks.add(task)
        task.add_done_callback(self._on_task_done)
        return True

    def _on_task_done(self, task: asyncio.Task[Any]) -> None:
        self._tasks.discard(task)
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            logger.warning("decision_memory_distill_task_error", error=str(exc), exc_info=exc)

    async def distill_once(
        self,
        *,
        repo: str,
        source_kind: MemorySourceKind,
        source_id: str,
        feedback_text: str,
        context_summary: str,
        actor: str | None = None,
    ) -> dict[str, Any] | None:
        """Run one single-call structured distillation pass, persisting add/reinforce results."""
        if not repo or not feedback_text or not feedback_text.strip() or _is_bulk_aged_out(feedback_text):
            return None
        try:
            lookup = await self._model_reader()
            model = lookup(repo)
            if not model:
                return None
            endpoint = await self._calls.endpoint(_FEATURE, model, repo)
            if endpoint is None:
                return None
            existing = await self._memories.list_rules_for_prompt(repo, scope=None)
            prompt = build_distillation_prompt(
                repo=repo,
                source_kind=source_kind,
                feedback_text=feedback_text,
                context_summary=context_summary,
                existing_rules=existing,
            )
            raw = await self._calls.ask(
                _FEATURE,
                endpoint,
                self._client,
                repo=repo,
                system=_DISTILL_SYSTEM,
                user=prompt,
                schema=DistillationVerdict.model_json_schema(),
                name="decision_memory_distillation",
                max_tokens=400,
            )
        except BackgroundCallRefused as exc:
            logger.info("decision_memory_distill_refused", repo=repo, reason=str(exc))
            return None
        except Exception:  # noqa: BLE001 - distillation is strictly best-effort
            logger.warning("decision_memory_distill_failed", repo=repo, source_kind=source_kind, exc_info=True)
            return None

        try:
            verdict = parse_distillation_response(raw, existing_rule_ids=frozenset(str(r.id) for r in existing))
        except Exception:  # noqa: BLE001 - malformed output or mock object must never escape
            logger.warning("decision_memory_parse_failed", repo=repo, source_kind=source_kind, exc_info=True)
            return None
        if verdict is None or verdict.action == "skip":
            return None
        try:
            if verdict.action == "reinforce" and verdict.reinforce_rule_id:
                row = await self._memories.reinforce(verdict.reinforce_rule_id, repo=repo)
                if row is not None:
                    logger.info(
                        "decision_memory_reinforced",
                        repo=repo,
                        memory_id=row["id"],
                        confirmed_count=row.get("confirmed_count"),
                        source_kind=source_kind,
                    )
                    return {"action": "reinforce", "memory": row}
                return None
            if verdict.action == "add" and verdict.rule:
                row = await self._memories.create(
                    repo=repo,
                    rule=verdict.rule,
                    scope=verdict.scope,
                    area=verdict.area,
                    source_kind=source_kind,
                    source_id=source_id,
                    created_by=actor,
                )
                logger.info(
                    "decision_memory_added",
                    repo=repo,
                    memory_id=row["id"],
                    scope=row.get("scope"),
                    source_kind=source_kind,
                )
                return {"action": "add", "memory": row}
        except Exception:  # noqa: BLE001 - persistence error must never surface to caller
            logger.warning("decision_memory_persist_failed", repo=repo, source_kind=source_kind, exc_info=True)
        return None

    async def close(self) -> None:
        tasks = list(self._tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._tasks.clear()
        if self._owns_client:
            await self._client.aclose()


async def load_decision_memory_block(
    memories_or_db: Any,
    repo: str,
    *,
    scope: MemoryScope,
    area: str | None = None,
) -> str:
    """Fail-open loader that renders matching decision memory rules and records ``last_applied_at``.

    Accepts either a :class:`DecisionMemoriesRepository` (duck-typed via
    ``list_rules_for_prompt``), a :class:`DatabasePool` (wrapping it on demand),
    or ``None``. Never raises so agent runs are never blocked by memory storage.
    """
    if memories_or_db is None or not repo:
        return ""
    store = memories_or_db
    if not hasattr(store, "list_rules_for_prompt"):
        from embry0.storage.repositories.decision_memories import DecisionMemoriesRepository

        store = DecisionMemoriesRepository(memories_or_db)
    try:
        rules = await store.list_rules_for_prompt(repo, scope=scope)
        block, applied_ids = render_decision_memory_block(rules, scope=scope, area=area)
    except Exception:  # noqa: BLE001 - fail open into agent prompts
        logger.warning("decision_memory_load_failed", repo=repo, scope=scope, exc_info=True)
        return ""
    if applied_ids and hasattr(store, "touch_applied"):
        try:
            await store.touch_applied(applied_ids)
        except Exception:  # noqa: BLE001 - best-effort telemetry stamp
            logger.warning("decision_memory_touch_failed", repo=repo, count=len(applied_ids), exc_info=True)
    return block
