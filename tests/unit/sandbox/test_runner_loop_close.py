"""The runner writes the agent's result even when its event loop fails to close.

Closing the loop starts a thread to shut down its default executor. Under the
sandbox's pids limit that thread may not start, and ``asyncio.run`` then
raised after the agent had finished, so its result never reached stdout.
"""

from __future__ import annotations

import json
from asyncio import base_events

import pytest

from embry0.sandbox.runner import main

_CLOSE_FAILURE = "can't start new thread"


@pytest.fixture
def failing_executor_shutdown(monkeypatch):
    async def cannot_start_thread(self, timeout=None):
        raise RuntimeError(_CLOSE_FAILURE)

    monkeypatch.setattr(base_events.BaseEventLoop, "shutdown_default_executor", cannot_start_thread)


def test_result_is_written_when_the_loop_fails_to_close(monkeypatch, capsys, failing_executor_shutdown) -> None:
    async def fake_run(**_kwargs):
        return {"agent_type": "developer", "is_error": False, "error_message": "", "output": "done"}

    monkeypatch.setattr("embry0.sandbox.runner._read_config", lambda argv=None: ({"prompt": "x"}, None, None))
    monkeypatch.setattr("embry0.sandbox.runner.run_agent", fake_run)

    escaped: BaseException | None = None
    try:
        main()
    except BaseException as exc:  # noqa: BLE001 - SystemExit is the expected way out; anything else is the bug
        escaped = exc
    captured = capsys.readouterr()

    lines = [json.loads(line) for line in captured.out.splitlines() if line.strip()]
    results = [line for line in lines if line.get("type") == "final_result"]
    assert len(results) == 1, f"a finished agent's result was lost when the loop failed to close: {escaped!r}"
    assert results[0]["output"] == "done"
    assert results[0]["is_error"] is False
    assert isinstance(escaped, SystemExit) and escaped.code == 0, (
        f"a successful run whose loop failed to close must exit 0, it ended with {escaped!r}"
    )
    err_lines = captured.err.splitlines()
    assert len(err_lines) == 1 and _CLOSE_FAILURE in err_lines[0], (
        f"the failed close must be reported on one stderr line, got {captured.err!r}"
    )


def test_agent_exception_is_not_replaced_by_the_close_failure(monkeypatch, failing_executor_shutdown) -> None:
    class AgentCrash(Exception):
        pass

    async def fake_run(**_kwargs):
        raise AgentCrash("the agent's own failure")

    monkeypatch.setattr("embry0.sandbox.runner._read_config", lambda argv=None: ({"prompt": "x"}, None, None))
    monkeypatch.setattr("embry0.sandbox.runner.run_agent", fake_run)

    raised: BaseException | None = None
    try:
        main()
    except BaseException as exc:  # noqa: BLE001 - which exception escapes is the assertion
        raised = exc
    assert isinstance(raised, AgentCrash), f"the agent's exception was replaced by {raised!r}"
