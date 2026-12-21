"""Orchestrator-side agent runner — bridges LangGraph and sandbox.

Handles: docker exec into sandbox, stdout stream parsing, event
forwarding to LangGraph, and AgentOutput construction.
"""

from __future__ import annotations

import asyncio
import hmac
import json
import secrets
from collections import deque
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final

import structlog

from embry0.agents.claude_cli_session import canonical_session_path_for
from embry0.agents.session import MAX_RESUME_BLOB_BYTES
from embry0.execution.docker_client import PKILL_NOTHING_MATCHED, DockerClient, ExecStdinTimeoutError
from embry0.execution.events import AGENT_RUN_TYPES, ORCHESTRATOR_STAMPED, parse_event
from embry0.safety.error_codes import ErrorCode, classify_agent_error
from embry0.safety.redaction import redact_secrets, redacted_log_field, redacted_stderr_tail, secret_env_values
from embry0.sandbox.local_llm_token import LLM_PROXY_URL

if TYPE_CHECKING:
    # SandboxManager is only used as an __init__ type annotation. Importing
    # it eagerly would pull in embry0.execution.image_registry and the
    # whole image-build chain, which is not needed inside the sandbox where
    # this module is loaded only for the AgentOutput dataclass.
    from embry0.agents.invocation import SkillMountSpec
    from embry0.agents.session import AgentSession
    from embry0.execution.sandbox_manager import SandboxManager

logger = structlog.get_logger(__name__)


# Sandbox-side cwd for agent processes. Pinned to /workspace via the
# DockerClient `-w` flag — used by canonical_session_path_for to
# compute the CLI's session-file location inside the sandbox.
SANDBOX_PROJECT_CWD = "/workspace"
# The sandbox runner's command line. It runs in /workspace, where the job's
# repository is checked out, as the agent user, so two places code the job
# ran can write would otherwise load first:
# - the working directory, which ``python -m`` puts first on sys.path, ahead
#   of the image's /app: a checkout holding its own embry0/ package would run
#   in place of the runner and its tool checks. -P (Python 3.11 and later;
#   every embry0 image has 3.12) leaves it off;
# - the agent's user site-packages (~/.local/lib/python3.12/site-packages),
#   whose .pth files and usercustomize.py Python runs at start-up, and which a
#   `pip install --user` writes. -s leaves it off.
# Its interpreter is a copy of the image's python that the agent user may run
# but not read (infra/Dockerfile.sandbox). The kernel starts a program its user
# cannot read as a process no other process of that user can open, from its
# first instruction: none of them can write on the runner's stdout, read its
# stdin or its memory (spec 2026-11-23, an agent run's own result).
RUNNER_INTERPRETER: Final = "/usr/local/bin/embry0-runner-python"
RUNNER_COMMAND: tuple[str, ...] = (RUNNER_INTERPRETER, "-P", "-s", "-m", "embry0.sandbox.runner")
#: What ``docker exec`` exits with when the program it is to start does not exist in the container: 126 from
#: Docker 27 (the stack's DinD daemon), 127 from Docker 29. Either way the daemon writes why as the exec's one
#: stdout line, ``OCI runtime exec failed: …`` ending in CRLF, and nothing on stderr: an exec whose start fails
#: has its error written onto the attached output stream.
_EXEC_COULD_NOT_START: Final = frozenset({126, 127})
#: How the daemon begins that line.
_OCI_EXEC_FAILED: Final = "OCI runtime exec failed"
#: The part of it that names the runner's interpreter as the program that does not exist.
_INTERPRETER_NOT_FOUND: Final = f"stat {RUNNER_INTERPRETER}: no such file or directory"
#: The longest first stdout line an exec's facts keep: the daemon's line is about 200 characters.
_FIRST_LINE_CHARS: Final = 1000
SANDBOX_HOME = Path("/home/agent")
#: The longest event type a dropped line's log names, cut there: the type is what a sandbox wrote.
_DROPPED_TYPE_CHARS = 64
#: How many distinct dropped types one run's log names; the rest are counted together under ``<other>``.
_DROPPED_TYPES_NAMED = 16


def agent_run_event(event: dict[str, Any]) -> dict[str, Any] | None:
    """``event`` as a job's events take it from an agent run's stdout, or None when it is not one an agent run
    writes.

    The runner's stdout carries whatever its process and the code the job runs as the same user write to it, so
    a line naming a type of the orchestrator's own (``interrupt``, ``node_completed``, a QA or review result)
    is no agent run's event: only :data:`~embry0.execution.events.AGENT_RUN_TYPES` are taken. The fields only
    the orchestrator stamps (``job_id``, ``event_seq``, ``prev_seq``) are taken off, so a line cannot pass for
    another job's event or another place in this one's.
    """
    if event.get("type") not in AGENT_RUN_TYPES:
        return None
    return {key: value for key, value in event.items() if key not in ORCHESTRATOR_STAMPED}


def _refused_result(final_result: dict[str, Any] | None, results: int, nonce: str) -> str | None:
    """Why a run's result is not its runner's own, or None to take it: more than one final result (whichever
    is the runner's, the other is not), or one that does not carry the run's nonce. Every run is marked: an
    image whose runner cannot carry the mark is refused before it runs (:data:`STALE_IMAGE_LACKS`)."""
    if results > 1:
        return f"its output held {results} final results, where its runner writes one"
    if final_result is not None:
        carried = final_result.get("nonce")
        if not isinstance(carried, str) or not hmac.compare_digest(carried.encode(), nonce.encode()):
            return "its final result does not carry this run's mark"
    return None


def _dropped_type(event: dict[str, Any]) -> str:
    """A dropped line's type as its log names it: text cut short, or the kind of value it was."""
    kind = event.get("type")
    return kind[:_DROPPED_TYPE_CHARS] if isinstance(kind, str) else f"<{type(kind).__name__}>"


@dataclass
class AgentOutput:
    """Result of an agent execution inside the sandbox."""

    agent_type: str
    is_error: bool = False
    error_message: str = ""
    output: str = ""
    cost_usd: float = 0.0
    duration_ms: int = 0
    tools_called: dict[str, int] = field(default_factory=dict)
    # Safety-policy denials this run, keyed by reason. Empty for runs that
    # never tripped a rule; a non-empty counter is usually the explanation
    # for a turn-cap death.
    policy_denials: dict[str, int] = field(default_factory=dict)
    # EMB-35: per-run token usage from ResultMessage.usage. 0 when the run
    # errored before a result message or on legacy wire payloads.
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_creation_tokens: int = 0
    # Post-run conversation state (populated by the runner so Plan C Task 6
    # can persist via AgentSessionsRepository). All optional — omitted by
    # legacy code paths and by error returns.
    #
    # api_key mode: ``messages`` carries the full conversation history
    #   ([{role, content}, ...]) accumulated by SdkAgentExecutor.
    # claude_max (oauth) mode: ``session_id`` carries the CLI session UUID;
    #   ``session_blob_path`` is the in-sandbox path to the session JSONL
    #   file (for serialization through the runner's stdout final_result),
    #   and ``session_blob`` carries the actual bytes after the orchestrator
    #   has read them out of the sandbox (as the agent, via sandbox_files)
    #   before it is destroyed. ``session_blob`` is what gets persisted to the
    #   ``agent_sessions`` table; ``session_blob_path`` is an in-sandbox
    #   pointer that is meaningless once the container is gone.
    messages: list[dict[str, Any]] | None = None
    session_id: str | None = None
    session_blob_path: str | None = None
    session_blob: bytes | None = None
    # A specific ErrorCode value when the runner itself knows why the run
    # failed (#304: stale image, stalled exec). None ⇒ the workflow decides.
    error_code: str | None = None
    # #466: when the provider says the account's usage window resets, for an
    # ERR_PROVIDER_QUOTA_EXHAUSTED run only. Aware UTC. CredentialHealth
    # quarantines the account until then instead of for a fixed interval.
    provider_resets_at: datetime | None = None
    # #281: the last few KiB of the runner's stderr, REDACTED, on an errored
    # run only. It is the one place an agent CLI crash ("Command failed with
    # exit code 1 — check stderr") explains itself. Stored on the trace row
    # for the dashboard / job_get; never posted to a tracker.
    stderr_tail: str = ""


# Cap on stderr held in memory while a run is in flight; only the tail is
# ever used, and a chatty MCP server can write for hours.
_STDERR_BUFFER_MAX_BYTES = 256 * 1024


def aware_datetime(value: Any) -> datetime | None:
    """An ISO-8601 timestamp with an offset as a datetime, else None.

    Reads ``provider_resets_at`` off the runner's final_result (and off state,
    where it rides as a string). A runner image older than #466 sends no such
    key; a naive or malformed value is dropped rather than guessed at.
    """
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str) and value:
        try:
            parsed = datetime.fromisoformat(value)
        except ValueError:
            return None
    else:
        return None
    return parsed if parsed.utcoffset() is not None else None


def _diagnose(output: AgentOutput, stderr_text: str) -> AgentOutput:
    """Give an errored run its code and its stderr tail. One exit point for
    every way a run ends, so no failure path can forget either."""
    if not output.is_error:
        return output
    if not output.error_code:
        code = classify_agent_error(output.error_message)
        output.error_code = code.value if code else None
    output.stderr_tail = redacted_stderr_tail(stderr_text)
    return output


# #354: stderr that says the runner died in Python before the agent started.
# A bad interpreter invocation or a missing / inconsistent baked module (a
# partial image refresh: new agent_runner.py beside an old embry0/safety/)
# fails here, before the runner's own error handling can report anything.
_START_CRASH_MARKERS = ("Traceback (most recent call last)", "ImportError", "ModuleNotFoundError", "No module named")


def _is_start_crash(exit_code: int | None, stdout_lines: int, stderr: str) -> bool:
    """The sandbox could not start the agent: a non-zero exit before the
    runner wrote one stdout line (it emits events from its first action),
    with Python's own failure on stderr."""
    return bool(exit_code) and stdout_lines == 0 and any(marker in stderr for marker in _START_CRASH_MARKERS)


# What argparse prints when a runner that predates --config-stdin is handed it.
_STALE_RUNNER_STDERR_MARKER = "arguments are required: --config"
#: How argparse begins its error line naming the arguments a runner does not know, which follow it, space-separated.
_UNRECOGNIZED_ARGUMENTS: Final = "error: unrecognized arguments:"
#: The config key and flag the run's result nonce rides (embry0.sandbox.runner.RESULT_NONCE_KEY).
_RESULT_NONCE_KEY = "result_nonce"
_RESULT_NONCE_FLAG = "--result-nonce"
#: The flag a run is started with when its provider is reached through the llm-proxy (ADR 0033): a runner that
#: predates the route refuses it, before any call, instead of failing at the first one for want of a key.
LLM_PROXY_FLAG: Final = "--llm-proxy"
#: What a sandbox image built before this release lacks, by the outcome its refusal is counted under.
STALE_IMAGE_LACKS: Final[Mapping[str, str]] = {
    "config_stdin_missing": "the runner's config on stdin (--config-stdin)",
    "interpreter_missing": f"the runner's execute-only interpreter ({RUNNER_INTERPRETER})",
    "result_unmarked": f"the runner's result mark ({_RESULT_NONCE_FLAG})",
    "llm_proxy_missing": f"the chat-completions providers' route through the llm-proxy ({LLM_PROXY_FLAG})",
}
#: The chat-completions provider whose root a sandbox reads from its env: its record is not rewritten.
_CUSTOM_PROVIDER = "custom"


def route_through_llm_proxy(config: dict[str, Any]) -> tuple[dict[str, Any], bool]:
    """``config`` with its provider record pointed at the llm-proxy, and whether it was (ADR 0033).

    A chat-completions provider other than custom is reached through the proxy alone: no sandbox holds its key. Its
    record's ``api_root`` becomes the provider's path at the proxy and ``via_proxy`` is set, so the run authenticates
    with the sandbox's bearer file. The custom provider keeps the root its sandbox's env names (the proxy too). Any
    other record, or none, is left as it is."""
    record = config.get("provider_record")
    if not isinstance(record, dict) or record.get("runtime") != "chat_completions":
        return config, False
    name = record.get("name")
    if not isinstance(name, str) or not name or name == _CUSTOM_PROVIDER:
        return config, False
    routed = {**record, "api_root": f"{LLM_PROXY_URL}/p/{name}/v1", "via_proxy": True}
    return {**config, "provider_record": routed}, True


@dataclass
class _RunnerExit:
    """How one runner exec ended. Defaults mean "did not exit on its own"
    (wall-clock kill, stalled stdin), which never qualifies for a retry."""

    exit_code: int | None = None
    stdout_lines: int = 0
    stderr: str = ""
    #: How many stdout lines were events: the runner writes one from its first action.
    events: int = 0
    #: The first stdout line that was not an event, cut at :data:`_FIRST_LINE_CHARS`.
    first_line: str = ""

    def exec_failure(self) -> str | None:
        """What the daemon said when ``docker exec`` could not start the program at all, or None.

        Only an exit of 126 or 127 with nothing but the daemon's one line: not one event, and at most that line on
        stdout (on stderr for a CLI that writes it there). The runner writes an event from its first action, and
        never exits 126 or 127 itself, so nothing it does once started reads as this."""
        if self.exit_code not in _EXEC_COULD_NOT_START or self.events or self.stdout_lines > 1:
            return None
        for said in (self.first_line, self.stderr.strip()):
            if _OCI_EXEC_FAILED in said:
                return said
        return None

    def is_stale_runner_usage_error(self) -> bool:
        """True only for argparse's usage exit BEFORE any agent work: exit
        code 2, not one stdout line (the runner emits events on stdout from
        its first action), and the missing---config usage text on stderr."""
        return self.exit_code == 2 and self.stdout_lines == 0 and _STALE_RUNNER_STDERR_MARKER in self.stderr

    def is_missing_runner_interpreter(self) -> bool:
        """True only for an image without the runner's interpreter: ``docker exec`` could not start any program
        (:meth:`exec_failure`) and the daemon says the interpreter's path does not exist, so nothing ran and the
        image is one built before it."""
        said = self.exec_failure()
        return said is not None and _INTERPRETER_NOT_FOUND in said

    def is_unmarked_runner_usage_error(self) -> bool:
        """True only for argparse refusing ``--result-nonce`` BEFORE any agent work: an image's runner that takes
        its config on stdin but predates the run's result mark. The flag must be one of the arguments argparse's
        error line names as unrecognized: the current runner's usage line lists ``[--result-nonce]`` above any
        error of its own, which is no lack of the mark."""
        return self._refused_flag(_RESULT_NONCE_FLAG)

    def is_unrouted_runner_usage_error(self) -> bool:
        """True only for argparse refusing ``--llm-proxy`` BEFORE any agent work: an image's runner that predates the
        chat-completions providers' route through the llm-proxy, read the same way as the result mark's refusal."""
        return self._refused_flag(LLM_PROXY_FLAG)

    def _refused_flag(self, flag: str) -> bool:
        if self.exit_code != 2 or self.stdout_lines != 0:
            return False
        for line in self.stderr.splitlines():
            _, found, named = line.partition(_UNRECOGNIZED_ARGUMENTS)
            if found and flag in named.split():
                return True
        return False


#: Grace seconds the host adds above the in-sandbox timeout so the sandbox runner
#: can flush its final_result (cost, tokens, session) before docker exec is killed (#891).
_HOST_TIMEOUT_GRACE_SECONDS = 30.0


def _host_timeout_seconds(timeout_seconds: float) -> float:
    """Host wait_for budget: adds a grace margin for real runs (>= 30s) without slowing short tests."""
    if timeout_seconds >= _HOST_TIMEOUT_GRACE_SECONDS:
        return float(timeout_seconds) + _HOST_TIMEOUT_GRACE_SECONDS
    return float(timeout_seconds)


class AgentRunner:
    """Runs agents inside sandbox containers via docker exec."""

    def __init__(
        self,
        sandbox_manager: SandboxManager,
        docker: DockerClient,
        *,
        on_stale_image: Callable[[str], None] | None = None,
        run_meter: Any = None,
    ) -> None:
        self._sandbox = sandbox_manager
        self._docker = docker
        # The orchestrator's meter (embry0.execution.run_meter.RunMeter): run_agent_node declares each run to the
        # metering proxies through it and charges the run from their tallies. Held, never called here, and untyped:
        # this module is baked into the sandbox image, which ships neither the meter nor the metrics.
        self.run_meter = run_meter
        # #285: called with the outcome (a STALE_IMAGE_LACKS key) when an image
        # built before what this release runs agents with is refused. A plain
        # callable, not the metrics facade: this module is baked into the
        # sandbox image, which ships neither embry0.metrics nor
        # prometheus_client.
        self._on_stale_image = on_stale_image or (lambda _outcome: None)

    async def run(
        self,
        container: str,
        config: dict[str, Any],
        network: str | None = None,
        on_event: Callable[[dict[str, Any]], None] | None = None,
        *,
        resume_session: AgentSession | None = None,
    ) -> AgentOutput:
        """Execute an agent inside the sandbox and return the result.

        ``resume_session`` (Plan C Task 5) carries prior conversation state.
        When non-None it is staged into the sandbox through sandbox_files and
        the runner is told via CLI args (``--session-blob`` / ``--session-id``)
        where to find it. ``None`` is the legacy path — no copy, no extra args.
        """
        if network:
            await self._sandbox.connect_network(container, network)

        try:
            extra_args = await self._stage_resume_session(container, resume_session)

            # #304: the config rides stdin, never argv. One argv string is
            # capped at 128 KiB (MAX_ARG_STRLEN); a review prompt carrying a
            # PR diff blew past it and the exec died with "[Errno 7] Argument
            # list too long" after the developer had already pushed. It also
            # keeps prompts out of the host's process table.
            runner = list(RUNNER_COMMAND)
            # ADR 0033: a hosted chat-completions provider is reached through the llm-proxy, the run told so by its
            # record and by a flag an older runner refuses.
            config, routed = route_through_llm_proxy(config)
            # The run's mark: the runner writes it back on its result, and only a result carrying it is this run's
            # (spec 2026-11-23). On stdin with the config, never on argv or in the environment, which other
            # processes of the sandbox's user can read.
            nonce = secrets.token_urlsafe(32)
            marked = json.dumps({**config, _RESULT_NONCE_KEY: nonce}).encode()
            output, exit_facts = await self._exec_runner(
                container,
                [*runner, "--config-stdin", _RESULT_NONCE_FLAG, *([LLM_PROXY_FLAG] if routed else []), *extra_args],
                marked,
                config,
                on_event,
                nonce=nonce,
            )
            # An image built before what this release runs agents with (a prebaked QA or profile image the deploy
            # recipe does not rebuild) is refused: nothing started, and nothing runs on it now.
            if exit_facts.is_missing_runner_interpreter():
                return await self._refuse_stale_image(container, config, "interpreter_missing")
            if exit_facts.is_unmarked_runner_usage_error():
                return await self._refuse_stale_image(container, config, "result_unmarked")
            if routed and exit_facts.is_unrouted_runner_usage_error():
                return await self._refuse_stale_image(container, config, "llm_proxy_missing")
            if exit_facts.is_stale_runner_usage_error():
                # A runner older still, from before its config came on stdin (#304). It once ran again with the
                # config on argv, its result taken unmarked; no image this release accepts can reach that.
                return await self._refuse_stale_image(container, config, "config_stdin_missing")
            return output

        finally:
            if network:
                try:
                    await self._sandbox.disconnect_network(container, network)
                except RuntimeError:
                    logger.warning("network_disconnect_failed", container=container, network=network)

    async def _exec_runner(
        self,
        container: str,
        command: list[str],
        stdin_data: bytes | None,
        config: dict[str, Any],
        on_event: Callable[[dict[str, Any]], None] | None,
        *,
        nonce: str,
    ) -> tuple[AgentOutput, _RunnerExit]:
        """One `docker exec` of the sandbox runner: stream events, return the
        result plus how the process ended (``_RunnerExit`` stays at its
        defaults when the run was killed by the wall-clock timeout)."""
        exit_facts = _RunnerExit()
        try:
            proc = await self._docker.stream_exec(
                container=container,
                command=command,
                workdir="/workspace",
                stdin_data=stdin_data,
                # EMB-37: per-tool-call caps. The Claude CLI child inherits
                # the exec env and imposes these itself — one hung MCP call
                # (observed: 15+ min on a dead host) or runaway Bash command
                # can no longer eat the whole run budget; it errors back to
                # the agent, which can react.
                env={
                    "MCP_TOOL_TIMEOUT": "120000",
                    "BASH_DEFAULT_TIMEOUT_MS": "120000",
                    "BASH_MAX_TIMEOUT_MS": "240000",
                },
            )
        except ExecStdinTimeoutError as exc:
            return (
                AgentOutput(
                    agent_type=config.get("agent_type", "unknown"),
                    is_error=True,
                    error_message=f"sandbox exec stalled before the agent started: {exc}",
                    error_code=ErrorCode.SANDBOX_EXEC_STALLED.value,
                ),
                exit_facts,
            )

        timeout_seconds: float = config.get("timeout_seconds", 300)
        # EMB-37: no-progress backstop. Hung tool calls don't advance
        # turns, so max_turns can't fire and the wall-clock kill (up to
        # 2h) was the only way out. Every stdout line from the runner is
        # a liveness heartbeat; grace must exceed the longest legal
        # silent gap (BASH_MAX 240s + model thinking), hence 360s.
        idle_grace: float = config.get("idle_grace_seconds", 360)
        idle_fired: list[bool] = []

        async def _on_idle() -> None:
            idle_fired.append(True)
            logger.error(
                "agent_runner_idle_watchdog_fired",
                agent_type=config.get("agent_type"),
                container=container,
                idle_grace_seconds=idle_grace,
            )
            try:
                proc.kill()
            except Exception:
                pass
            if not await self._stop_runner_in_sandbox(container):
                logger.warning("agent_runner_idle_pkill_failed", container=container)

        from embry0.workflows.qa.watchdogs import IdleWatchdog  # noqa: PLC0415 — leaf module, no cycle

        watchdog = IdleWatchdog(grace_seconds=idle_grace, on_timeout=_on_idle)

        # Shared with the timeout/cancel paths below, which exit without
        # _read_and_wait ever finishing.
        stderr_chunks: deque[bytes] = deque()
        stderr_task_ref: list[asyncio.Task[None]] = []

        def _stderr_text() -> str:
            return b"".join(stderr_chunks).decode("utf-8", errors="replace")

        async def _read_and_wait() -> AgentOutput:
            final_result: dict[str, Any] | None = None
            results = 0
            event_callback = on_event or (lambda _: None)
            line_count = 0
            events = 0
            first_line = ""
            dropped: dict[str, int] = {}
            buffered = 0

            async def _drain_stderr() -> None:
                nonlocal buffered
                if proc.stderr is None:
                    return
                while True:
                    chunk = await proc.stderr.read(4096)
                    if not chunk:
                        return
                    stderr_chunks.append(chunk)
                    buffered += len(chunk)
                    while buffered > _STDERR_BUFFER_MAX_BYTES and len(stderr_chunks) > 1:
                        buffered -= len(stderr_chunks.popleft())

            stderr_task = asyncio.create_task(_drain_stderr())
            stderr_task_ref.append(stderr_task)

            if proc.stdout is not None:
                async for raw_line in proc.stdout:
                    # Every raw line is liveness — heartbeat before any
                    # parsing so non-event output still counts.
                    watchdog.heartbeat()
                    line = raw_line.decode("utf-8", errors="replace").strip()
                    if not line:
                        continue
                    line_count += 1
                    event = parse_event(line)
                    if event is None:
                        first_line = first_line or line[:_FIRST_LINE_CHARS]
                        continue
                    events += 1
                    if event.get("type") == "final_result":
                        # Counted: a run whose output holds more than one is refused below, whichever is the runner's.
                        results += 1
                        final_result = event
                        continue
                    forwarded = agent_run_event(event)
                    if forwarded is None:
                        kind = _dropped_type(event)
                        if kind not in dropped and len(dropped) >= _DROPPED_TYPES_NAMED:
                            kind = "<other>"
                        dropped[kind] = dropped.get(kind, 0) + 1
                        continue
                    event_callback(forwarded)

            if dropped:
                # The types and how many of each, never a line: what the sandbox wrote is not logged as written.
                logger.warning(
                    "agent_runner_events_dropped",
                    container=container,
                    dropped=sum(dropped.values()),
                    types=dropped,
                )
            await proc.wait()
            await stderr_task

            stderr_text = _stderr_text()
            exit_facts.exit_code = proc.returncode
            exit_facts.stdout_lines = line_count
            exit_facts.stderr = stderr_text
            exit_facts.events = events
            exit_facts.first_line = first_line
            # The daemon's own words when docker exec could not start the program; they arrive on stdout, where
            # no non-event line is otherwise kept, so the failure below says them.
            exec_failed = exit_facts.exec_failure()

            if idle_fired:
                return AgentOutput(
                    agent_type=config.get("agent_type", "unknown"),
                    is_error=True,
                    error_message=(f"agent produced no events for {idle_grace:.0f}s (idle watchdog); run killed"),
                )

            refused = _refused_result(final_result, results, nonce)
            if refused is not None:
                logger.warning(
                    "agent_runner_result_refused",
                    container=container,
                    agent_type=config.get("agent_type"),
                    reason=refused,
                    results=results,
                )
                return AgentOutput(
                    agent_type=config.get("agent_type", "unknown"),
                    is_error=True,
                    error_message=f"the run's result was not taken: {refused}",
                    error_code=ErrorCode.SANDBOX_RESULT_REFUSED.value,
                )
            if final_result is not None and final_result.get("open_at_start") is True:
                # The runner's own report: it was open to other processes of its user until it sealed itself, so
                # the kernel did not start it closed (an interpreter the user can read, or the host's
                # fs.suid_dumpable at 1). Its result still carries the mark; the protection is thinner.
                logger.warning(
                    "sandbox_runner_open_at_start",
                    container=container,
                    agent_type=config.get("agent_type"),
                    hint=f"run it on {RUNNER_INTERPRETER} (execute-only) on a host whose fs.suid_dumpable is not 1",
                )

            logger.info(
                "agent_stdout_captured",
                agent_type=config.get("agent_type"),
                line_count=line_count,
                exit_code=proc.returncode,
            )

            if proc.returncode and proc.returncode != 0:
                # #281: this line ships to Loki — same scrubber as the stored tail.
                # error_message/error_code/result are on the final_result already
                # (stdout), but this event used to log only stderr. The runner
                # exits 1 with an empty stderr for every is_error result, so the
                # next tick had nothing but the exit code.
                secrets = secret_env_values()
                payload = final_result or {}
                logger.error(
                    "agent_runner_subprocess_failed",
                    agent_type=config.get("agent_type"),
                    exit_code=proc.returncode,
                    stderr=redact_secrets(stderr_text[-4000:], secrets),
                    error_message=redacted_log_field(str(payload.get("error_message") or ""), secrets),
                    error_code=payload.get("error_code") or None,
                    result=redacted_log_field(str(payload.get("output") or ""), secrets),
                    diagnostic=redacted_log_field(str(payload.get("diagnostic") or ""), secrets),
                    exec_failed=redact_secrets(exec_failed, secrets) if exec_failed else None,
                )

            if final_result:
                output = AgentOutput(
                    agent_type=final_result.get("agent_type", "unknown"),
                    is_error=final_result.get("is_error", False),
                    error_message=final_result.get("error_message", ""),
                    output=final_result.get("output", ""),
                    cost_usd=final_result.get("cost_usd", 0.0),
                    duration_ms=final_result.get("duration_ms", 0),
                    tools_called=final_result.get("tools_called", {}),
                    policy_denials=final_result.get("policy_denials", {}) or {},
                    input_tokens=int(final_result.get("input_tokens", 0) or 0),
                    output_tokens=int(final_result.get("output_tokens", 0) or 0),
                    cache_read_tokens=int(final_result.get("cache_read_tokens", 0) or 0),
                    cache_creation_tokens=int(final_result.get("cache_creation_tokens", 0) or 0),
                    error_code=final_result.get("error_code") or None,
                    provider_resets_at=aware_datetime(final_result.get("provider_resets_at")),
                    messages=final_result.get("messages"),
                    session_id=final_result.get("session_id"),
                    session_blob_path=final_result.get("session_blob_path"),
                )
                # Plan C closeout: claude_max mode persists the CLI's
                # JSONL session file. The file lives inside the sandbox
                # at ``session_blob_path``; we read the bytes out (as root,
                # refusing a symlink) BEFORE the caller destroys the sandbox.
                # Best-effort — a missing file (race / wrong path) must
                # not fail the agent run; the persist call upstream
                # tolerates ``session_blob is None`` and just won't
                # restore CLI state on the next turn.
                # No is_error gate here (RAV-1260): the executor is the
                # single authority on whether an errored run's session is
                # worth keeping — it only sets session_blob_path when it
                # is (turn-cap deaths, for the decide-now recovery).
                if output.session_id and output.session_blob_path:
                    # Local import: agent_runner is copied into the sandbox image, which
                    # does not carry sandbox_files; this is an orchestrator-only path.
                    from embry0.execution import sandbox_files

                    try:
                        output.session_blob = await sandbox_files.read_regular_file(
                            self._docker,
                            container,
                            output.session_blob_path,
                            limit=MAX_RESUME_BLOB_BYTES,
                        )
                    except Exception as exc:
                        logger.warning(
                            "agent_runner_session_blob_copy_failed",
                            container=container,
                            session_id=output.session_id,
                            session_blob_path=output.session_blob_path,
                            reason=getattr(exc, "reason", None),
                            exc_info=True,
                        )
                return output

            trailing = redact_secrets(stderr_text.strip()[-1500:], secret_env_values())
            if exec_failed is not None:
                return AgentOutput(
                    agent_type=config.get("agent_type", "unknown"),
                    is_error=True,
                    error_message=(
                        f"The sandbox could not start the agent: docker exec exited {proc.returncode} before the "
                        f"runner started; the daemon said: {redact_secrets(exec_failed, secret_env_values())}"
                    ),
                    error_code=ErrorCode.SANDBOX_AGENT_START_FAILED.value,
                )
            if _is_start_crash(proc.returncode, line_count, stderr_text):
                # #354: not "the agent returned nothing" — it never started.
                return AgentOutput(
                    agent_type=config.get("agent_type", "unknown"),
                    is_error=True,
                    error_message=(
                        f"The sandbox could not start the agent: the runner exited {proc.returncode} "
                        f"before its first event; runner stderr: {trailing}"
                    ),
                    error_code=ErrorCode.SANDBOX_AGENT_START_FAILED.value,
                )
            msg = "No final result received from sandbox"
            if trailing:
                msg = f"{msg}; runner stderr: {trailing}"
            return AgentOutput(
                agent_type=config.get("agent_type", "unknown"),
                is_error=True,
                error_message=msg,
                # The diagnosis is already certain here, and it is set
                # explicitly BECAUSE this message embeds the agent's stderr:
                # left to the text classifier, a traceback that merely
                # mentions a turn cap would be read as one.
                error_code=ErrorCode.AGENT_NO_RESULT.value,
            )

        watchdog.start()
        try:
            result = await asyncio.wait_for(_read_and_wait(), timeout=_host_timeout_seconds(timeout_seconds))
        except asyncio.CancelledError:
            try:
                proc.kill()
            except Exception:
                pass
            for t in stderr_task_ref:
                t.cancel()
            try:
                await asyncio.shield(self._stop_runner_in_sandbox(container))
            except Exception:
                pass
            raise
        except TimeoutError:
            for t in stderr_task_ref:
                t.cancel()
            try:
                proc.kill()
            except Exception:
                pass
            # A timed-out job pauses and keeps its sandbox, so a runner left
            # running there would spend unseen and race a resume.
            runner_stopped = await self._stop_runner_in_sandbox(container)
            logger.error(
                "agent_runner_wall_clock_timeout",
                agent_type=config.get("agent_type"),
                container=container,
                timeout_seconds=timeout_seconds,
                runner_stopped=runner_stopped,
            )
            return (
                _diagnose(
                    AgentOutput(
                        agent_type=config.get("agent_type", "unknown"),
                        is_error=True,
                        error_message=f"Agent timed out after {timeout_seconds}s",
                    ),
                    _stderr_text(),
                ),
                exit_facts,
            )
        finally:
            watchdog.stop()

        return _diagnose(result, _stderr_text()), exit_facts

    async def skill_mounts(self, container_id: str) -> list[SkillMountSpec]:
        """The skill sources mounted into this sandbox, as the invocation carries them."""
        return [
            {"source_id": m.source_id, "plugin_name": m.plugin_name, "container_path": m.container_path}
            for m in await self._sandbox.skill_mounts_for(container_id)
        ]

    async def _stop_runner_in_sandbox(self, container: str) -> bool:
        """Best-effort kill of the agent runner inside ``container``.

        ``proc.kill()`` only kills the host-side docker exec client: the
        in-container runner, and its CLI and browser children, keep running
        and spending until the sandbox is destroyed. True when the pkill was
        delivered; it exits 1 when nothing matched, and docker can hang, so
        any failure is False, never an exception.
        """
        try:
            await self._docker.run_cmd(
                self._docker.build_exec_cmd(container, ["pkill", "-f", "embry0.sandbox.runner"]),
                timeout=10,
                quiet_exits=(PKILL_NOTHING_MATCHED,),
            )
        except Exception:
            return False
        return True

    async def _refuse_stale_image(self, container: str, config: dict[str, Any], outcome: str) -> AgentOutput:
        """Refuse a run in an image built before what this release runs agents with, naming the image and what it
        lacks (:data:`STALE_IMAGE_LACKS`), and count it: the image is to be rebuilt. Only before anything ran."""
        image = await self._image_ref(container)
        lacks = STALE_IMAGE_LACKS[outcome]
        logger.error(
            "sandbox_runner_stale_image",
            image=image,
            container=container,
            agent_type=config.get("agent_type"),
            outcome=outcome,
            hint=f"the image lacks {lacks}: no agent ran; rebuild this image",
        )
        self._on_stale_image(outcome)
        return AgentOutput(
            agent_type=config.get("agent_type", "unknown"),
            is_error=True,
            error_message=(
                f"The sandbox image {image!r} was built before what this release runs agents with: it lacks {lacks}. "
                "No agent ran. Rebuild the image (a QA image with `embry0 build-qa-image`, a profile image from the "
                "current base)."
            ),
            error_code=ErrorCode.SANDBOX_IMAGE_STALE.value,
        )

    async def _image_ref(self, container: str) -> str:
        """The image a container was created from, for the stale-image log."""
        try:
            cmd = self._docker.build_inspect_image_cmd(container)
            return (await self._docker.run_cmd(cmd, timeout=10)).strip() or "unknown"
        except Exception:
            return "unknown"

    async def _stage_resume_session(
        self,
        container: str,
        resume_session: AgentSession | None,
    ) -> list[str]:
        """Copy the prior session into ``container`` and return runner CLI args.

        Mode-agnostic precedence (EMB-35 — the CLI's session file works under
        either auth mode):

        1. ``session_id`` + ``session_blob`` (within :data:`MAX_RESUME_BLOB_BYTES`)
           → stage the JSONL bytes for the agent and copy them, as the agent,
           to the CLI's canonical session path; return ``["--session-id", <id>]``,
           so the executor sets ``options.resume`` and the CLI reloads the
           full conversation.
        2. ``messages`` → stage the dumped JSON for the agent and return
           ``["--session-blob", <staged path>]``; the executor reads it as the
           agent and prepends a bounded text-transcript replay.
        3. Neither (or ``resume_session is None``) → ``[]``, fresh run.

        The bytes are staged through ``sandbox_files``: written as root into a
        root-only drop directory the agent cannot plant into, owned by the
        agent. Case 1 then lands the file at the agent-owned session path with
        an agent-level copy, which cannot escalate even if the agent linked it.
        """
        if resume_session is None:
            return []

        # Local import: agent_runner is copied into the sandbox image, which does not
        # carry sandbox_files; staging a resume is orchestrator-only.
        from embry0.execution import sandbox_files

        if resume_session.session_blob and resume_session.session_id:
            if len(resume_session.session_blob) > MAX_RESUME_BLOB_BYTES:
                logger.warning(
                    "resume_skipped_blob_too_large",
                    session_id=resume_session.session_id,
                    agent_type=resume_session.agent_type,
                    blob_bytes=len(resume_session.session_blob),
                    max_bytes=MAX_RESUME_BLOB_BYTES,
                )
            else:
                sandbox_target = canonical_session_path_for(
                    home_dir=SANDBOX_HOME,
                    session_id=resume_session.session_id,
                    project_cwd=SANDBOX_PROJECT_CWD,
                )
                drop_path = await sandbox_files.put_bytes_for_reader(
                    self._docker, container, resume_session.session_blob, name="session.jsonl"
                )
                # Land it at the agent-owned session path as the agent (not root):
                # following a link the agent planted only reaches where it may write.
                place = sandbox_files.place_as_reader_script(drop_path, str(sandbox_target))
                await self._docker.run_cmd(self._docker.build_exec_cmd(container, ["bash", "-c", place]), timeout=10)
                await sandbox_files.discard_drop(self._docker, container, drop_path)
                return ["--session-id", resume_session.session_id]

        if resume_session.messages:
            drop_path = await sandbox_files.put_bytes_for_reader(
                self._docker, container, json.dumps(resume_session.messages).encode(), name="resume-blob.json"
            )
            return ["--session-blob", drop_path]

        return []
