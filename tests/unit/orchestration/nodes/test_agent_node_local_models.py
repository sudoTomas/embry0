"""Local models through run_agent_node: local-first while a slot is free, and the one-at-a-time slot."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from embry0.agents.executor import AgentOutput
from embry0.orchestration.nodes.agent import run_agent_node
from embry0.safety.error_codes import ErrorCode
from embry0.storage.repositories.agent_definitions import BUILTIN_SEED
from tests.fixtures.budget_settings import BudgetStore
from tests.fixtures.provider_catalogue import LOCAL_SERVER, enable_providers

_LOCAL = "custom/qwen"
_ROW = {
    "model_heavy": "claude-opus-5",
    "model_medium": "claude-sonnet-5",
    "model_light": "claude-haiku-4-5",
    "default_model": "",
    "disabled_models": [],
    "fallback_models": [],
}


@pytest.fixture(autouse=True)
def _custom_enabled(monkeypatch):
    enable_providers(monkeypatch, "custom", **LOCAL_SERVER)


class _Db:
    async def fetchrow(self, sql: str, *_args: Any) -> dict[str, Any] | None:
        return _ROW if "provider_config" in sql else None


class _Traces:
    def __init__(self) -> None:
        self.created: list[dict[str, Any]] = []

    async def create(self, **kwargs: Any) -> str:
        self.created.append(kwargs)
        return str(kwargs.get("trace_id"))

    async def finish(self, *_args: Any, **_kwargs: Any) -> None:
        return None


class _Slots:
    """A fake of LocalSlots: ``free`` says whether a slot is free, now and after any wait."""

    def __init__(self, *, free: bool = True) -> None:
        self.free = free
        self.taken: list[dict[str, Any]] = []
        self.released: list[str] = []
        self.waited = False

    async def try_acquire(self, **kwargs: Any) -> str | None:
        if not self.free:
            return None
        self.taken.append(kwargs)
        return f"lease-{len(self.taken)}"

    async def acquire(self, *, wait_seconds: float, on_wait: Any = None, **kwargs: Any) -> str | None:
        if not self.free:
            self.waited = True
            if on_wait is not None:
                on_wait()
            return None
        return await self.try_acquire(**kwargs)

    async def release(self, lease_id: str) -> None:
        self.released.append(lease_id)


async def _run(
    *,
    slots: _Slots,
    state: dict[str, Any] | None = None,
    providers: tuple[str, ...] = ("anthropic", "custom"),
    runner_error: BaseException | None = None,
    configurable: dict[str, Any] | None = None,
) -> tuple[str | None, dict[str, Any], _Traces, list[dict[str, Any]]]:
    captured: dict[str, Any] = {}
    traces = _Traces()
    seen: list[dict[str, Any]] = []

    async def _capture(**kwargs: Any) -> AgentOutput:
        captured["model"] = kwargs["config"]["model"]
        assert "local_first" not in kwargs["config"], "the sandbox is never sent the preference"
        if runner_error is not None:
            raise runner_error
        return AgentOutput(agent_type="analysis", output="done", cost_usd=0.0)

    class _Runner:
        run = staticmethod(_capture)

    update = await run_agent_node(
        state={"sandbox_container_id": "c1", "total_cost_usd": 0.0, "job_id": "job-1", **(state or {})},
        agent_runner=_Runner(),
        agent_type="analysis",
        prompt="read the logs",
        agent_definition=dict(BUILTIN_SEED["analysis"]),
        credentials={"api_key": "", "oauth_token": "oauth-xyz"},
        config={
            "configurable": {
                "db": _Db(),
                # The fake database holds no settings documents: the job's budget is the section's defaults.
                "settings_store": BudgetStore(),
                "traces_repo": traces,
                "job_id": "job-1",
                "llm_providers": providers,
                "local_slots": slots,
                **(configurable or {}),
            }
        },
        on_event=seen.append,
    )
    return captured.get("model"), update, traces, seen


def _progress(seen: list[dict[str, Any]]) -> list[str]:
    return [e["message"] for e in seen if e.get("type") == "progress"]


@pytest.mark.asyncio
async def test_with_a_slot_free_the_local_first_job_runs_on_the_local_model() -> None:
    slots = _Slots()
    model, _, traces, seen = await _run(slots=slots, state={"local_first_model": _LOCAL})
    cloud = BUILTIN_SEED["analysis"]["model"]
    assert model == _LOCAL
    assert traces.created[0]["model"] == _LOCAL, "the trace names the model that ran"
    assert _progress(seen) == [
        f"analysis runs on the local model {_LOCAL} instead of {cloud}: this job prefers it while a slot is free."
    ]
    assert slots.taken[0]["cap"] == 1 and slots.taken[0]["model"] == _LOCAL
    assert slots.released == ["lease-1"], "the slot comes back when the run ends"


@pytest.mark.asyncio
async def test_with_every_slot_taken_it_runs_on_its_own_model_at_once() -> None:
    slots = _Slots(free=False)
    model, _, traces, seen = await _run(slots=slots, state={"local_first_model": _LOCAL})
    cloud = BUILTIN_SEED["analysis"]["model"]
    assert model == cloud
    assert traces.created[0]["model"] == cloud
    assert not slots.waited, "a preference never waits"
    assert _progress(seen) == [f"analysis runs on {cloud}: every slot of the local model {_LOCAL} is taken."]
    assert slots.released == []


@pytest.mark.asyncio
async def test_a_model_the_job_names_is_never_moved_to_the_local_model() -> None:
    slots = _Slots()
    model, *_ = await _run(
        slots=slots, state={"local_first_model": _LOCAL, "agent_models_override": {"*": "claude-opus-5"}}
    )
    assert model == "claude-opus-5"
    assert slots.taken == []


@pytest.mark.asyncio
async def test_no_preference_when_the_sandbox_has_no_route_to_the_local_server() -> None:
    slots = _Slots()
    model, *_ = await _run(slots=slots, state={"local_first_model": _LOCAL}, providers=("anthropic",))
    assert model == BUILTIN_SEED["analysis"]["model"]
    assert slots.taken == []


@pytest.mark.asyncio
async def test_a_run_that_must_use_the_local_model_waits_then_fails_without_running() -> None:
    slots = _Slots(free=False)
    model, update, traces, seen = await _run(slots=slots, state={"agent_models_override": {"*": _LOCAL}})
    assert model is None, "nothing ran"
    assert slots.waited
    assert _progress(seen) == [f"analysis waits for a free slot on the local model {_LOCAL}."]
    entry = update["agent_outputs"][0]
    assert (entry["error_code"], entry["provider"]) == (ErrorCode.LOCAL_MODEL_BUSY.value, "custom")
    assert update["error_code"] == ErrorCode.LOCAL_MODEL_BUSY.value
    assert traces.created == []


@pytest.mark.asyncio
async def test_a_run_that_must_use_the_local_model_takes_a_free_slot() -> None:
    slots = _Slots()
    model, *_ = await _run(slots=slots, state={"agent_models_override": {"*": _LOCAL}})
    assert model == _LOCAL and slots.released == ["lease-1"]


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [RuntimeError("the exec died"), asyncio.CancelledError()])
async def test_the_slot_comes_back_when_the_run_crashes_or_is_cancelled(error: BaseException) -> None:
    slots = _Slots()
    with pytest.raises(type(error)):
        await _run(slots=slots, state={"local_first_model": _LOCAL}, runner_error=error)
    assert slots.released == ["lease-1"]


@pytest.mark.asyncio
async def test_a_cloud_run_never_touches_the_slots() -> None:
    slots = _Slots()
    model, *_ = await _run(slots=slots)
    assert model == BUILTIN_SEED["analysis"]["model"]
    assert slots.taken == [] and slots.released == []


# ---- #174: the slot is the server's the run reaches ----


def _unknown_server() -> Any:
    from embry0.services import local_slots

    name = getattr(local_slots, "UNKNOWN_SERVER", None)
    assert name is not None, "services.local_slots names no server a run can be on"
    return name


class _Sandboxes:
    """The sandbox manager's record of the accounts it put in each container."""

    def __init__(self, held: dict[str, Any]) -> None:
        self.held = held

    def last_llm_credentials(self, container_id: str) -> dict[str, Any]:
        return dict(self.held) if container_id == "c1" else {}


class _Resolver:
    def __init__(self, credential_id: str | None = "cred-resolved", error: Exception | None = None) -> None:
        self.credential_id, self.error = credential_id, error
        self.asked: list[tuple[str, str, str]] = []

    async def resolve_llm(self, repo: str, provider: str, *, job_id: str = "") -> Any:
        self.asked.append((repo, provider, job_id))
        if self.error is not None:
            raise self.error
        from types import SimpleNamespace

        return SimpleNamespace(id=self.credential_id)


def _held(credential_id: str | None) -> dict[str, Any]:
    from types import SimpleNamespace

    return {"anthropic": SimpleNamespace(id="cred-claude"), "custom": SimpleNamespace(id=credential_id)}


@pytest.mark.asyncio
@pytest.mark.parametrize("state", [{"local_first_model": _LOCAL}, {"agent_models_override": {"*": _LOCAL}}])
async def test_a_run_takes_a_slot_of_the_server_its_sandbox_s_credential_names(state: dict[str, Any]) -> None:
    slots, resolver = _Slots(), _Resolver()
    model, *_ = await _run(
        slots=slots,
        state=state,
        configurable={"sandbox_manager": _Sandboxes(_held("cred-box")), "credential_resolver": resolver},
    )
    assert model == _LOCAL
    assert [t.get("server") for t in slots.taken] == ["cred-box"], (
        "a local-first run's slot and a must-use run's are the server the sandbox's custom credential names"
    )
    assert resolver.asked == [], "the sandbox's own record is read first"


@pytest.mark.asyncio
async def test_without_the_sandbox_s_record_the_job_s_credential_names_the_server() -> None:
    slots, resolver = _Slots(), _Resolver()
    await _run(
        slots=slots,
        state={"agent_models_override": {"*": _LOCAL}, "repo": "acme/widgets"},
        configurable={"credential_resolver": resolver},
    )
    assert [t.get("server") for t in slots.taken] == ["cred-resolved"], (
        "a sandbox this process did not create (a resume after a restart) takes its slot on the job's credential"
    )
    assert resolver.asked == [("acme/widgets", "custom", "job-1")], "resolved as the job's run would be"


@pytest.mark.asyncio
async def test_a_still_set_local_llm_upstream_moves_no_run_off_its_credential_s_server() -> None:
    """ADR 0032: the variable that once sent every custom run to one root routes nothing; a run holds a slot of the
    server its credential names."""
    from embry0.config import Embry0Config

    slots = _Slots()
    await _run(
        slots=slots,
        state={"agent_models_override": {"*": _LOCAL}},
        configurable={
            "sandbox_manager": _Sandboxes(_held("cred-box")),
            "embry0_config": Embry0Config.model_construct(local_llm_upstream="http://models.test:8000/v1"),
        },
    )
    assert [t.get("server") for t in slots.taken] == ["cred-box"], (
        "a still-set LOCAL_LLM_UPSTREAM put the run on a server other than its credential's"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("resolver", [None, _Resolver(error=RuntimeError("registry down"))])
async def test_a_server_that_cannot_be_told_shares_one_cap(resolver: _Resolver | None) -> None:
    UNKNOWN_SERVER = _unknown_server()
    slots = _Slots()
    extra = {"credential_resolver": resolver} if resolver is not None else {}
    model, *_ = await _run(slots=slots, state={"agent_models_override": {"*": _LOCAL}}, configurable=extra)
    assert model == _LOCAL and [t.get("server") for t in slots.taken] == [UNKNOWN_SERVER]


@pytest.mark.asyncio
async def test_a_credential_too_deep_to_read_fails_the_run_instead_of_sharing_a_cap() -> None:
    """#527: a stored value too deep to read is never taken for a default, here the shared cap of servers that
    cannot be told."""
    from embry0.storage.database import StoredValueTooDeep

    slots = _Slots()
    with pytest.raises(StoredValueTooDeep):
        await _run(
            slots=slots,
            state={"agent_models_override": {"*": _LOCAL}},
            configurable={"credential_resolver": _Resolver(error=StoredValueTooDeep("credentials"))},
        )
    assert slots.taken == [], "no slot was taken on a server read as unknown"


@pytest.mark.asyncio
async def test_a_cancel_while_the_slot_is_released_closes_the_run_s_trace() -> None:
    """#694: the exec returned, and the cancel comes while the run's slot on the local model is given back. The run's
    trace is closed with its own outcome, not left running. Here, so it runs with this module's own setup of the local
    model; it fails at once, rather than waiting out its timeout, if the run never takes a slot."""
    entered = asyncio.Event()

    class _SlowRelease(_Slots):
        async def release(self, lease_id: str) -> None:
            entered.set()
            await asyncio.sleep(60)

    class _ClosingTraces(_Traces):
        def __init__(self) -> None:
            super().__init__()
            self.closed: list[dict[str, Any]] = []

        async def close_running(self, trace_id: str, **fields: Any) -> bool:
            self.closed.append(fields)
            return True

    traces = _ClosingTraces()
    task = asyncio.create_task(
        _run(slots=_SlowRelease(), state={"local_first_model": _LOCAL}, configurable={"traces_repo": traces})
    )
    try:
        await asyncio.wait_for(entered.wait(), timeout=5)
    except TimeoutError:
        task.cancel()
        pytest.fail(
            f"the run never gave a slot back (did it take one?): {await asyncio.gather(task, return_exceptions=True)}"
        )
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert traces.closed, "a cancel while the slot was given back left the trace running"
    assert traces.closed[0]["metering"]["closed"]["cause"] == "cancelled"
    assert (traces.closed[0]["result"], traces.closed[0]["error_code"]) == ("success", None)


# --- #174: the cap and the wait are the settings document's local_models -------------------------------------


class _LocalModelsStore:
    """A settings store whose deployment document sets ``values`` in local_models."""

    def __init__(self, **values: Any) -> None:
        self.values = values

    async def snapshot(self) -> Any:
        from embry0.settings.sections import CATALOG
        from embry0.settings.store import build_snapshot

        rows = [{"scope": "deployment", "data": {"local_models": self.values}, "generation": 1, "updated_at": None}]
        return build_snapshot(CATALOG, rows, token=(), log=False)


class _WaitingSlots(_Slots):
    def __init__(self, *, free: bool = True) -> None:
        super().__init__(free=free)
        self.wait_seconds: list[float] = []

    async def acquire(self, *, wait_seconds: float, on_wait: Any = None, **kwargs: Any) -> str | None:
        self.wait_seconds.append(wait_seconds)
        return await super().acquire(wait_seconds=wait_seconds, on_wait=on_wait, **kwargs)


@pytest.mark.asyncio
async def test_a_run_takes_its_slot_under_the_cap_and_wait_of_the_settings_document() -> None:
    slots = _WaitingSlots()
    store = _LocalModelsStore(max_runs=3, slot_wait_seconds=42)
    model, *_ = await _run(
        slots=slots, state={"agent_models_override": {"*": _LOCAL}}, configurable={"settings_store": store}
    )
    assert model == _LOCAL
    assert [t.get("cap") for t in slots.taken] == [3], f"the cap is local_models.max_runs: {slots.taken}"
    assert slots.wait_seconds == [42.0], f"the wait is local_models.slot_wait_seconds: {slots.wait_seconds}"


@pytest.mark.asyncio
async def test_a_run_that_waited_its_while_names_the_setting_that_sizes_the_server() -> None:
    slots = _WaitingSlots(free=False)
    store = _LocalModelsStore(slot_wait_seconds=7)
    _model, update, *_ = await _run(
        slots=slots, state={"agent_models_override": {"*": _LOCAL}}, configurable={"settings_store": store}
    )
    message = update["agent_outputs"][0]["error_message"]
    assert "7s" in message and "local_models.max_runs" in message, message


@pytest.mark.asyncio
async def test_without_the_run_s_store_the_section_is_read_over_its_database(monkeypatch) -> None:
    """A graph built without the executor's store (a resumed run from an older executor) reads the document over the
    run's database, never the variables no longer read."""
    from embry0.settings import store as store_module

    built: list[Any] = []

    class _Store(_LocalModelsStore):
        def __init__(self, db: Any) -> None:
            built.append(db)
            super().__init__(max_runs=2, slot_wait_seconds=5)

    monkeypatch.setattr(store_module, "SettingsStore", _Store)
    monkeypatch.setenv("LOCAL_LLM_SLOT_WAIT_SECONDS", "999")
    slots = _WaitingSlots()
    await _run(slots=slots, state={"agent_models_override": {"*": _LOCAL}}, configurable={"settings_store": None})
    assert built and all(isinstance(db, _Db) for db in built), f"the store was not built over the run's db: {built}"
    assert ([t.get("cap") for t in slots.taken], slots.wait_seconds) == ([2], [5.0])


@pytest.mark.asyncio
async def test_local_first_upstream_http_falls_back_to_cloud_and_opens_circuit() -> None:
    """#887: a 502/unreachable local server falls back to the cloud model at once and opens a cooldown."""
    from embry0.services.local_server_health import LocalServerHealth

    slots = _Slots()
    now = [1000.0]
    health = LocalServerHealth(clock=lambda: now[0])
    models_called: list[str] = []
    seen: list[dict[str, Any]] = []
    traces = _Traces()

    async def _run_model(**kwargs: Any) -> AgentOutput:
        m = kwargs["config"]["model"]
        models_called.append(m)
        if m == _LOCAL:
            return AgentOutput(
                agent_type="analysis",
                output="",
                is_error=True,
                error_message="custom answered HTTP 502: server unreachable",
                error_code=ErrorCode.UPSTREAM_HTTP.value,
                cost_usd=0.0,
            )
        return AgentOutput(agent_type="analysis", output="cloud ok", cost_usd=0.05)

    class _Runner:
        run = staticmethod(_run_model)

    cloud = BUILTIN_SEED["analysis"]["model"]
    common_cfg = {
        "db": _Db(),
        "settings_store": BudgetStore(),
        "traces_repo": traces,
        "job_id": "job-1",
        "llm_providers": ("anthropic", "custom"),
        "local_slots": slots,
        "local_server_health": health,
    }

    update = await run_agent_node(
        state={"sandbox_container_id": "c1", "total_cost_usd": 0.0, "job_id": "job-1", "local_first_model": _LOCAL},
        agent_runner=_Runner(),
        agent_type="analysis",
        prompt="read the logs",
        agent_definition=dict(BUILTIN_SEED["analysis"]),
        credentials={"api_key": "", "oauth_token": "oauth-xyz"},
        config={"configurable": common_cfg},
        on_event=seen.append,
    )
    assert models_called == [_LOCAL, cloud], f"expected immediate fallback from local to cloud, got {models_called}"
    assert update["agent_outputs"][-1]["is_error"] is False
    assert update["agent_outputs"][-1]["output"] == "cloud ok"

    # Next job during cooldown skips the dead local server completely without burning a run.
    models_called.clear()
    await run_agent_node(
        state={"sandbox_container_id": "c1", "total_cost_usd": 0.0, "job_id": "job-2", "local_first_model": _LOCAL},
        agent_runner=_Runner(),
        agent_type="analysis",
        prompt="read the logs",
        agent_definition=dict(BUILTIN_SEED["analysis"]),
        credentials={"api_key": "", "oauth_token": "oauth-xyz"},
        config={"configurable": {**common_cfg, "job_id": "job-2"}},
        on_event=seen.append,
    )
    assert models_called == [cloud], f"open circuit must skip dead local server directly, got {models_called}"
