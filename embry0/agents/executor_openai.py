"""OpenAICompatibleExecutor — agents on any OpenAI-compatible chat-completions API.

Runs the shared tool loop (:func:`embry0.agents._tool_loop.run_tool_loop`) over
``POST <root>/chat/completions`` for every catalog provider whose ``runtime`` is
``chat_completions`` (``embry0/agents/providers.py``): OpenAI, OpenRouter, Gemini's
compatible endpoint, Groq, DeepSeek, and a custom base URL (Ollama, vLLM, LM Studio).
Tool calling is the API's ``tools``/``tool_calls``: each call is gated by
``gate_tool_call`` and run in the sandbox like the CLI's tools, its result sent back
as a ``tool`` message.

No provider's key is in the sandbox (ADR 0033): every provider is reached
through the llm-proxy, and the run authenticates to it with the sandbox's
bearer file. A hosted provider's record says so (``via_proxy``) and carries its
path at the proxy as its API root; the custom provider's root is the proxy's,
from the sandbox env (``EMBRY0_LLM_CUSTOM_BASE_URL`` with
``EMBRY0_LLM_CUSTOM_VIA_PROXY``). A record without either reads its key from
the sandbox env, which no current sandbox holds: such a run fails before any
request, saying so. httpx only: no provider SDK is baked into the sandbox
image.

A custom model's context window (the operator's setting, else
what the server's ``/models`` reports) bounds every request: old tool output is
elided to fit it, and a conversation that still does not fit fails with
``ERR_CONTEXT_WINDOW_EXCEEDED`` (``embry0.agents.context_fit``).
"""

from __future__ import annotations

import asyncio
import json
import os
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import httpx

from embry0.agents._tool_loop import (
    ToolCall,
    ToolResult,
    Turn,
    Usage,
    error_output,
    mcp_client_from_config,
    price_run,
    run_tool_loop,
)
from embry0.agents.catalogue import DEFAULT_OUTPUT_LIMIT, EXECUTOR_FIELDS
from embry0.agents.context_fit import (
    DEFAULT_TOKENS_PER_CHAR,
    ContextWindowExceeded,
    answer_room,
    calibrated_ratio,
    estimate_tokens,
    fit_messages,
    request_chars,
    window_from_models,
)
from embry0.agents.invocation import AgentInvocation
from embry0.agents.mcp_client import McpStdioClient, summarize_content
from embry0.agents.providers import provider_named, upstream_model
from embry0.agents.xai_tools import execute_tool
from embry0.execution.agent_runner import AgentOutput
from embry0.safety.error_codes import ErrorCode, classify_agent_error
from embry0.sandbox.local_llm_token import LOCAL_LLM_PROXY_FLAG, read_local_llm_proxy_token

if TYPE_CHECKING:
    from langchain_core.runnables.config import RunnableConfig

# No read timeout of its own: a long completion is bounded by the run's timeout_seconds.
_REQUEST_TIMEOUT = httpx.Timeout(None, connect=15.0)
# What the provider SDKs retry: rate limits, conflicts and server errors.
_RETRY_STATUSES = frozenset({408, 409, 429, 500, 502, 503, 504})
_MAX_RETRIES = 2
_RETRY_BASE_SECONDS = 1.0
_ERROR_BODY_CHARS = 500


class ProviderHTTPError(RuntimeError):
    """The provider answered with an error status, or with an error in place of a completion."""

    def __init__(self, provider: str, status: int, detail: str) -> None:
        super().__init__(f"{provider} answered HTTP {status}: {detail}")
        self.status = status

    @property
    def error_code(self) -> ErrorCode:
        """The code a run that failed this way carries; classify_failure reads it too."""
        status = getattr(self, "status", 0)
        if status == 429:
            return ErrorCode.PROVIDER_RATE_LIMITED
        if status in (401, 403):
            return ErrorCode.AUTH_REJECTED
        return classify_agent_error(str(self)) or ErrorCode.UPSTREAM_HTTP


def _make_client(base_url: str, api_key: str) -> httpx.AsyncClient:
    """The HTTP client for one run. A module-level seam tests may replace."""
    return httpx.AsyncClient(
        base_url=base_url.rstrip("/") + "/",
        headers={"Authorization": f"Bearer {api_key}"},
        timeout=_REQUEST_TIMEOUT,
    )


def _make_mcp_client(server_name: str, server_cfg: Any) -> McpStdioClient:
    """Build (not start) the stdio client for one ``mcp_servers`` entry. A seam tests may replace."""
    return mcp_client_from_config(server_name, server_cfg)


def _error_detail(resp: httpx.Response) -> str:
    """The provider's own error text, cut short. A request header is never part of it."""
    try:
        body = resp.json()
    except ValueError:
        return resp.text[:_ERROR_BODY_CHARS]
    error = body.get("error") if isinstance(body, dict) else None
    if isinstance(error, dict) and error.get("message"):
        return str(error["message"])[:_ERROR_BODY_CHARS]
    return json.dumps(body)[:_ERROR_BODY_CHARS]


def _content_text(content: Any) -> str:
    """A message ``content`` as text: a string, or the text parts of a part list."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(str(p.get("text", "")) for p in content if isinstance(p, dict))
    return ""


def _tool_call(raw: Any, index: int) -> tuple[ToolCall, dict[str, Any]]:
    """The loop's view of one ``tool_calls`` entry, and the entry as it is sent back."""
    entry = dict(raw) if isinstance(raw, dict) else {}
    raw_function = entry.get("function")
    function: dict[str, Any] = raw_function if isinstance(raw_function, dict) else {}
    # A server that leaves the id out still needs one to pair the result with its call.
    call_id = str(entry.get("id") or f"call_{index}")
    entry["id"] = call_id
    name = str(function.get("name", ""))
    arguments = function.get("arguments")
    if isinstance(arguments, dict):
        return ToolCall(call_id, name, arguments), entry
    try:
        parsed = json.loads(arguments) if isinstance(arguments, str) and arguments.strip() else {}
    except (ValueError, RecursionError) as exc:  # see embry0.json_text
        return ToolCall(call_id, name, {}, input_error=f"tool call arguments are not valid JSON ({exc})"), entry
    if not isinstance(parsed, dict):
        return ToolCall(call_id, name, {}, input_error="tool call arguments must be a JSON object"), entry
    return ToolCall(call_id, name, parsed), entry


#: Floor and attempt cap for shrinking max_tokens after HTTP 402 budget_exceeded (#893).
_MIN_BUDGET_RETRY_OUTPUT_TOKENS = 512
_MAX_BUDGET_SHRINK_RETRIES = 4


def _shrunk_output_tokens(current: int) -> int | None:
    """Next smaller output-token limit to try after a budget_exceeded refusal, or None if already at floor."""
    if current <= _MIN_BUDGET_RETRY_OUTPUT_TOKENS:
        return None
    return max(_MIN_BUDGET_RETRY_OUTPUT_TOKENS, current // 4)


class _ChatCompletionsWire:
    """OpenAI chat completions with function tools."""

    def __init__(
        self,
        client: httpx.AsyncClient,
        *,
        provider: str,
        model: str,
        extras: dict[str, Any] | None = None,
        window: int | None = None,
        output_limit: tuple[str, int] | None = None,
    ) -> None:
        self._client = client
        self._provider = provider
        self._model = model
        # A model's extra fields never replace the executor's own: the catalogue refuses them, and they are dropped
        # here too, whatever reaches the wire.
        self._extras = {key: value for key, value in (extras or {}).items() if key not in EXECUTOR_FIELDS}
        # The model's context window when known; each request is fitted to it.
        self._window = window
        # The output limit every call names (_output_limit), as (field, tokens); None to name none. Within a known
        # window, each call names no more than the room its request leaves (answer_room).
        self._output_limit = output_limit
        self._tokens_per_char = DEFAULT_TOKENS_PER_CHAR
        # Whether the server has counted a request yet, so the estimate is calibrated.
        self._calibrated = False

    def tool_defs(self, defs: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return [
            {
                "type": "function",
                "function": {
                    "name": d["name"],
                    "description": d.get("description", ""),
                    "parameters": d.get("input_schema") or {"type": "object", "properties": {}},
                },
            }
            for d in defs
        ]

    async def _post(self, body: dict[str, Any]) -> dict[str, Any]:
        attempt = 0
        while True:
            try:
                resp = await self._client.post("chat/completions", json=body)
            except httpx.TransportError:
                if attempt >= _MAX_RETRIES:
                    raise
            else:
                if resp.status_code < 400:
                    data = resp.json()
                    if not isinstance(data, dict):
                        raise ProviderHTTPError(self._provider, resp.status_code, "response is not a JSON object")
                    return data
                if resp.status_code not in _RETRY_STATUSES or attempt >= _MAX_RETRIES:
                    raise ProviderHTTPError(self._provider, resp.status_code, _error_detail(resp))
            attempt += 1
            await asyncio.sleep(_RETRY_BASE_SECONDS * attempt)

    async def turn(self, *, system: str, tools: list[dict[str, Any]], messages: list[dict[str, Any]]) -> Turn:
        if self._window:
            messages = fit_messages(
                system=system,
                tools=tools,
                messages=messages,
                window=self._window,
                model=self._model,
                tokens_per_char=self._tokens_per_char,
            )
        body: dict[str, Any] = {
            **self._extras,
            "model": self._model,
            "messages": [{"role": "system", "content": system}, *messages],
        }
        if tools:
            body["tools"] = tools
        # Whether the request names a limit within a known window: a server's refusal of it as too long may then be a
        # refusal of the limit alone, and the request goes again naming none.
        room_bound = False
        if self._output_limit is not None:
            field_name, tokens = self._output_limit
            room = None
            if self._window:
                estimate = estimate_tokens(system, tools, messages, self._tokens_per_char)
                room = answer_room(self._window, estimate, calibrated=self._calibrated)
            if not self._window or room is not None:
                room_bound = room is not None
                body[field_name] = min(tokens, room) if room is not None else tokens
        # Resolve the effective output-limit field and current ceiling so 402 budget_exceeded
        # shrink-and-retry works even when the limit came from request_extras, was omitted by
        # answer_room, or was removed after a 400 context-window retry (#893).
        if self._output_limit is not None:
            limit_field = self._output_limit[0]
        elif "max_completion_tokens" in body:
            limit_field = "max_completion_tokens"
        elif "max_tokens" in body:
            limit_field = "max_tokens"
        else:
            limit_field = _OUTPUT_LIMIT_FIELDS.get(self._provider, "max_tokens")
        current_limit = (
            int(body[limit_field])
            if isinstance(body.get(limit_field), int)
            else (self._output_limit[1] if self._output_limit is not None else DEFAULT_OUTPUT_LIMIT)
        )
        budget_retries = 0
        while True:
            try:
                data = await self._post(body)
                break
            except ProviderHTTPError as exc:
                if room_bound and exc.status == 400 and exc.error_code is ErrorCode.CONTEXT_WINDOW_EXCEEDED:
                    # The request was nearer the window's end than estimated: named no limit, the server answers in the
                    # room the request truly leaves, so naming one never fails a request that naming none would not.
                    room_bound = False
                    body.pop(limit_field, None)
                    continue
                if (
                    exc.status == 402
                    and exc.error_code is ErrorCode.BUDGET_CALL_REFUSED
                    and budget_retries < _MAX_BUDGET_SHRINK_RETRIES
                ):
                    smaller = _shrunk_output_tokens(current_limit)
                    if smaller is not None:
                        room_bound = False
                        current_limit = smaller
                        body[limit_field] = smaller
                        budget_retries += 1
                        continue
                raise
        # Some gateways answer 200 with an error object instead of a completion.
        if isinstance(data.get("error"), dict):
            raise ProviderHTTPError(self._provider, 200, str(data["error"].get("message") or data["error"]))
        choices = data.get("choices")
        if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
            raise ProviderHTTPError(self._provider, 200, "response carries no choices")
        raw_message = choices[0].get("message")
        message: dict[str, Any] = raw_message if isinstance(raw_message, dict) else {}

        raw_usage = data.get("usage")
        usage: Usage | None = None
        if isinstance(raw_usage, dict):
            prompt_tokens = int(raw_usage.get("prompt_tokens") or 0)
            if self._window:
                self._tokens_per_char = calibrated_ratio(
                    prompt_tokens, request_chars(system, tools, messages), self._tokens_per_char
                )
                self._calibrated = self._calibrated or prompt_tokens > 0
            details = raw_usage.get("prompt_tokens_details")
            cached = int((details.get("cached_tokens") if isinstance(details, dict) else 0) or 0)
            # prompt_tokens counts the cached ones; the loop prices cached input apart.
            usage = Usage(
                input_tokens=max(prompt_tokens - cached, 0),
                output_tokens=int(raw_usage.get("completion_tokens") or 0),
                cache_read_tokens=cached,
            )

        parts: list[tuple[str, str]] = []
        for key in ("reasoning_content", "reasoning"):
            reasoning = message.get(key)
            if isinstance(reasoning, str) and reasoning:
                parts.append(("thinking", reasoning))
        text = _content_text(message.get("content"))
        if text:
            parts.append(("text", text))

        tool_calls: list[ToolCall] = []
        sent_back: list[dict[str, Any]] = []
        for index, raw in enumerate(message.get("tool_calls") or []):
            call, entry = _tool_call(raw, index)
            tool_calls.append(call)
            sent_back.append(entry)

        # The assistant message goes back as the provider wrote it (its reasoning field
        # included, which some providers require on the next turn), minus null fields.
        assistant: dict[str, Any] = {k: v for k, v in message.items() if v is not None}
        assistant["role"] = "assistant"
        if sent_back:
            assistant["tool_calls"] = sent_back
        elif "content" not in assistant:
            assistant["content"] = ""
        return Turn(
            parts=parts,
            tool_calls=tool_calls,
            # Not finish_reason: several servers report "stop" on a turn that calls tools.
            wants_tools=bool(tool_calls),
            usage=usage,
            assistant_message=assistant,
            # "length": the answer stopped at its output limit (or the context's end), a tool call in it maybe half-way.
            cut_short=choices[0].get("finish_reason") == "length",
        )

    def tool_result_messages(self, results: list[ToolResult]) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for r in results:
            text = r.content if isinstance(r.content, str) else summarize_content(r.content or "")
            # The API has no error flag on a tool message; the model reads it from the text.
            if r.is_error:
                text = f"Error: {text}"
            out.append({"role": "tool", "tool_call_id": r.tool_id, "content": text})
        return out

    def failure(self, exc: BaseException) -> tuple[str | None, str]:
        if isinstance(exc, ContextWindowExceeded):
            return ErrorCode.CONTEXT_WINDOW_EXCEEDED.value, str(exc)
        if isinstance(exc, ProviderHTTPError):
            return exc.error_code.value, str(exc)
        if isinstance(exc, httpx.TransportError):
            message = f"{self._provider} unreachable: {type(exc).__name__}: {exc}"
            return ErrorCode.UPSTREAM_HTTP.value, message
        message = str(exc)
        classified = classify_agent_error(message)
        return (classified.value if classified else None), message

    async def close(self) -> None:
        await self._client.aclose()


def _flag(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in ("1", "true", "yes")


async def _context_window(base_url: str, api_key: str, model: str, configured: int | None = None) -> int | None:
    """The context window of ``model`` on the operator's server: the catalogue's (``configured``, the run's
    provider record), else its server's ``/models``.

    None when neither says: the run is then not fitted, and a request the
    server refuses as too long still fails with ERR_CONTEXT_WINDOW_EXCEEDED.
    """
    if configured is not None and configured > 0:
        return configured
    client = _make_client(base_url, api_key)
    try:
        resp = await client.get("models", timeout=10.0)
        if resp.status_code >= 400:
            return None
        return window_from_models(resp.json(), model)
    except (httpx.HTTPError, ValueError):
        return None
    finally:
        await client.aclose()


@dataclass(frozen=True)
class _Target:
    """The provider a run calls, from its record (#173 PR 3) or, from an orchestrator that predates records, the
    sandbox's own table."""

    name: str
    api_root: str
    base_url_env: str
    key_env: str
    upstream_model: str
    request_extras: dict[str, Any]
    context_window: int | None = None
    #: Reached through the llm-proxy at ``api_root``, with the sandbox's bearer (ADR 0033).
    via_proxy: bool = False
    #: The catalogue's ``max_output_tokens`` for the model; None: :data:`DEFAULT_OUTPUT_LIMIT`.
    max_output_tokens: int | None = None
    #: The run is held to a budget at a metering proxy (the record says so).
    budgeted: bool = False

    @property
    def endpoint(self) -> str:
        """The API root this run calls: the operator's for the custom provider, else the provider's own."""
        if self.base_url_env:
            return os.environ.get(self.base_url_env, "").strip()
        return self.api_root


def _target(invocation: AgentInvocation) -> _Target | str:
    """What the run calls, or why it cannot be called."""
    record = invocation.provider_record
    if record is not None:
        if record.runtime != "chat_completions":
            return f"{record.name!r} is not an OpenAI-compatible chat-completions provider"
        return _Target(
            record.name,
            record.api_root,
            record.base_url_env,
            record.key_env,
            record.upstream_model or invocation.model,
            dict(record.request_extras),
            record.context_window,
            record.via_proxy,
            record.max_output_tokens,
            record.budgeted,
        )
    provider = provider_named(invocation.provider)
    if provider is None or provider.runtime != "chat_completions":
        return f"{invocation.provider!r} is not an OpenAI-compatible chat-completions provider"
    return _Target(
        provider.name,
        provider.openai_base_url,
        provider.sandbox_base_url_env,
        provider.sandbox_key_env,
        upstream_model(provider, invocation.model),
        dict(provider.request_extras.get(invocation.model, {})),
        max_output_tokens=provider.output_limits.get(invocation.model),
    )


#: The body field each provider reads an output limit from, where it is not ``max_tokens``: OpenAI's reasoning
#: models refuse ``max_tokens``.
_OUTPUT_LIMIT_FIELDS = {"openai": "max_completion_tokens"}


def _output_limit(provider: _Target, *, budgeted: bool) -> tuple[str, int] | None:
    """The output limit every call of the run names, as (body field, tokens): the model's ``max_output_tokens``,
    else :data:`DEFAULT_OUTPUT_LIMIT`, so a metering proxy holds the call to it rather than to the 128,000 a call
    naming none is taken to produce. None when the model's ``request_extras`` name a limit of their own, and for a
    model on the operator's own server whose entry names none in a run not held to a budget: its server's own default
    stands (vLLM's is the room the request leaves). Where the window is known the wire names no more than the room
    each request leaves, and none when that is less than the fit's reserve (``answer_room``)."""
    if "max_tokens" in provider.request_extras or "max_completion_tokens" in provider.request_extras:
        return None
    limit = provider.max_output_tokens
    if limit is None:
        if provider.name == "custom" and not budgeted:
            return None
        limit = DEFAULT_OUTPUT_LIMIT
    return _OUTPUT_LIMIT_FIELDS.get(provider.name, "max_tokens"), limit


class OpenAICompatibleExecutor:
    """Chat-completions executor for the OpenAI-compatible providers. Implements AgentExecutor."""

    async def run(
        self,
        invocation: AgentInvocation,
        config: RunnableConfig | dict[str, Any] | None = None,
        *,
        resume_session_id: str | None = None,  # noqa: ARG002 — no CLI session on this path
        resume_messages: list[dict[str, Any]] | None = None,
    ) -> AgentOutput:
        provider = _target(invocation)
        if isinstance(provider, str):
            return error_output(invocation.agent_type, provider)
        base_url = provider.endpoint
        if not base_url:
            return error_output(
                invocation.agent_type,
                f"no base URL for provider {provider.name!r}: {provider.base_url_env} is not set in the sandbox",
            )
        via_proxy = provider.via_proxy or (provider.name == "custom" and _flag(LOCAL_LLM_PROXY_FLAG))
        if via_proxy:
            api_key = read_local_llm_proxy_token()
            if not api_key:
                return error_output(
                    invocation.agent_type,
                    f"model {invocation.model!r} runs through the llm-proxy, and this sandbox holds no "
                    "bearer for it (the orchestrator writes it at create; dispatch the job again)",
                )
        else:
            api_key = os.environ.get(provider.key_env, "").strip()
        if not api_key:
            return error_output(
                invocation.agent_type,
                f"model {invocation.model!r} needs a {provider.name} credential: {provider.key_env} "
                "is not set in the sandbox (the registry or the orchestrator env injects it at create)",
            )
        model = provider.upstream_model
        extras = provider.request_extras
        window = (
            await _context_window(base_url, api_key, model, provider.context_window)
            if provider.name == "custom"
            else None
        )
        return await run_tool_loop(
            invocation,
            config,
            make_wire=lambda: _ChatCompletionsWire(
                _make_client(base_url, api_key),
                provider=provider.name,
                model=model,
                extras=extras,
                window=window,
                output_limit=_output_limit(provider, budgeted=provider.budgeted),
            ),
            execute_builtin=execute_tool,
            make_mcp_client=_make_mcp_client,
            compute_cost=price_run,
            resume_messages=resume_messages,
            unpriced_log_event="openai_compatible_cost_unpriced_model",
        )
