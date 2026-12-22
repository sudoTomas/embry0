"""In-sandbox stdio MCP server exposing structured ``ask_user`` (#895).

Replaces ad-hoc Bash ``python -c`` calls to :mod:`embry0.sandbox.ask_user` with
a typed native tool that every agent runtime (Claude CLI, OpenAI-compatible,
xAI, Gemini) can invoke directly, including agents with no shell tool.

Hand-rolled newline-delimited JSON-RPC 2.0 (the MCP stdio transport) on stdlib
only — the ``mcp`` Python package is deliberately not a sandbox-image
dependency (same pattern as :mod:`embry0.sandbox.context_mcp`). Every request
id always gets a response so the agent can never hang on a dead call.

The tool result embeds the exact ``agent_ask_user`` JSON event envelope so both
:mod:`embry0.agents.executor` (Claude CLI) and :mod:`embry0.agents._tool_loop`
(OpenAI/xAI/custom) recover and emit the event without extra transport plumbing.
When ``blocking`` is true, the tool loop halts immediately after recording the
tool result so the agent burns zero additional turns while waiting for a human.

Registered per-invocation as::

    {"embry0_hitl": {"type": "stdio", "command": "python3", "args": ["-P", "-s", "-m", "embry0.sandbox.ask_user_mcp"]}}
"""

from __future__ import annotations

import json
import sys
from typing import Any

from embry0.execution.events import agent_ask_user

_PROTOCOL_VERSION = "2025-06-18"
_SERVER_INFO = {"name": "embry0_hitl", "version": "1.0.0"}

#: Prefixed tool name exposed by this server (used by _tool_loop to restrict MCP ask_user recovery).
HITL_ASK_USER_TOOL = "mcp__embry0_hitl__ask_user"

_ALLOWED_CATEGORIES = frozenset({"design", "scope", "credentials", "safety", "ops", "general"})
_MAX_QUESTION_LEN = 2000
_MAX_CONTEXT_LEN = 2000
_MAX_DEFAULT_LEN = 500
_MAX_OPTIONS = 5
_MAX_OPTION_LABEL_LEN = 120
_MAX_OPTION_TRADEOFF_LEN = 300

_TOOL_DEF: dict[str, Any] = {
    "name": "ask_user",
    "description": (
        "Ask the human owner a structured question when a product, design, scope, "
        "credentials, safety, or operational decision cannot be inferred from the "
        "repository. Set blocking=true (default) when you cannot safely proceed "
        "without an answer — your turn will pause immediately until answered. "
        "Set blocking=false with a concrete default_if_unanswered when you can "
        "safely proceed under an explicit, reversible assumption."
    ),
    "inputSchema": {
        "type": "object",
        "required": ["question"],
        "properties": {
            "question": {
                "type": "string",
                "maxLength": _MAX_QUESTION_LEN,
                "description": "Concise, specific question for the owner.",
            },
            "context": {
                "type": "string",
                "maxLength": _MAX_CONTEXT_LEN,
                "description": "Short factual context explaining why this decision is needed.",
            },
            "category": {
                "type": "string",
                "enum": ["design", "scope", "credentials", "safety", "ops", "general"],
                "description": "Question category (default: general).",
            },
            "options": {
                "type": "array",
                "maxItems": _MAX_OPTIONS,
                "description": "Up to 5 candidate choices as {label, recommended?, tradeoff?} objects.",
                "items": {
                    "type": "object",
                    "required": ["label"],
                    "properties": {
                        "label": {"type": "string", "maxLength": _MAX_OPTION_LABEL_LEN},
                        "recommended": {"type": "boolean"},
                        "tradeoff": {"type": "string", "maxLength": _MAX_OPTION_TRADEOFF_LEN},
                    },
                },
            },
            "default_if_unanswered": {
                "type": "string",
                "maxLength": _MAX_DEFAULT_LEN,
                "description": "Assumed default answer (required when blocking=false).",
            },
            "blocking": {
                "type": "boolean",
                "default": True,
                "description": "True to pause the run immediately until answered; false to record an assumed default and continue.",
            },
        },
    },
}


def _normalize_options(raw: Any) -> tuple[list[str], list[dict[str, Any]]]:
    """Normalize options into plain string labels plus structured option dicts."""
    if not isinstance(raw, list):
        return [], []
    labels: list[str] = []
    structured: list[dict[str, Any]] = []
    for item in raw:
        if len(labels) >= _MAX_OPTIONS:
            break
        if isinstance(item, str):
            label = item.strip()[:_MAX_OPTION_LABEL_LEN]
            if not label:
                continue
            labels.append(label)
            structured.append({"label": label, "recommended": False, "tradeoff": ""})
        elif isinstance(item, dict):
            raw_label = item.get("label")
            if not isinstance(raw_label, str):
                continue
            label = raw_label.strip()[:_MAX_OPTION_LABEL_LEN]
            if not label:
                continue
            raw_tradeoff = item.get("tradeoff")
            tradeoff = raw_tradeoff.strip()[:_MAX_OPTION_TRADEOFF_LEN] if isinstance(raw_tradeoff, str) else ""
            entry = {
                "label": label,
                "recommended": item.get("recommended") is True,
                "tradeoff": tradeoff,
            }
            labels.append(label)
            structured.append(entry)
    return labels, structured


def run_ask_user(arguments: dict[str, Any]) -> tuple[str, bool]:
    """Validate arguments and build the recoverable ``agent_ask_user`` tool response.

    Returns ``(text, is_error)`` — never raises.
    """
    raw_question = arguments.get("question")
    if not isinstance(raw_question, str) or not raw_question.strip():
        return "ask_user requires a non-empty string `question` argument", True
    question = raw_question.strip()[:_MAX_QUESTION_LEN]

    raw_category = arguments.get("category")
    category = raw_category.strip().lower() if isinstance(raw_category, str) else "general"
    if category not in _ALLOWED_CATEGORIES:
        category = "general"

    raw_blocking = arguments.get("blocking", True)
    blocking = raw_blocking if isinstance(raw_blocking, bool) else True

    raw_default = arguments.get("default_if_unanswered")
    default_answer = raw_default.strip()[:_MAX_DEFAULT_LEN] if isinstance(raw_default, str) else ""
    if not blocking and not default_answer:
        return "ask_user with blocking=false requires a non-empty `default_if_unanswered` argument", True

    labels, structured = _normalize_options(arguments.get("options"))

    raw_context = arguments.get("context")
    context = raw_context.strip()[:_MAX_CONTEXT_LEN] if isinstance(raw_context, str) else ""

    importance = "blocking" if blocking else "auto_answerable"
    event = agent_ask_user(
        question=question,
        category=category,
        options=labels,
        importance=importance,
        suggested_answer=default_answer if not blocking else None,
    )
    if context:
        event["context"] = context
    if structured:
        event["structured_options"] = structured
    if blocking and default_answer:
        event["default_if_unanswered"] = default_answer

    # json.dumps with default separators keeps the exact '{"type": "agent_ask_user"'
    # prefix expected by _extract_embedded_ask_user_events.
    envelope = json.dumps(event)
    if blocking:
        directive = (
            "Question queued for the owner; stop calling tools and end your turn now while waiting for an answer."
        )
    else:
        directive = "Recorded assumed default; proceed without waiting."
    return f"{directive}\n{envelope}", False


def handle_message(msg: dict[str, Any]) -> dict[str, Any] | None:
    """One JSON-RPC message in -> reply dict out (None for notifications)."""
    method = msg.get("method", "")
    msg_id = msg.get("id")

    if msg_id is None:
        return None

    raw_params = msg.get("params")
    if raw_params is not None and not isinstance(raw_params, dict):
        return {
            "jsonrpc": "2.0",
            "id": msg_id,
            "error": {"code": -32602, "message": "invalid params: expected object"},
        }
    params: dict[str, Any] = raw_params or {}

    if method == "initialize":
        requested = params.get("protocolVersion")
        version = requested if isinstance(requested, str) and requested else _PROTOCOL_VERSION
        return {
            "jsonrpc": "2.0",
            "id": msg_id,
            "result": {
                "protocolVersion": version,
                "capabilities": {"tools": {}},
                "serverInfo": dict(_SERVER_INFO),
            },
        }
    if method == "ping":
        return {"jsonrpc": "2.0", "id": msg_id, "result": {}}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": msg_id, "result": {"tools": [_TOOL_DEF]}}
    if method == "tools/call":
        tool_name = params.get("name", "")
        if tool_name != "ask_user":
            text, is_error = f"unknown tool: {tool_name}", True
        else:
            raw_args = params.get("arguments")
            if raw_args is not None and not isinstance(raw_args, dict):
                text, is_error = "ask_user requires an object `arguments` payload", True
            else:
                try:
                    text, is_error = run_ask_user(dict(raw_args or {}))
                except Exception as exc:  # noqa: BLE001 — the agent must always get a reply
                    text, is_error = f"ask_user failed: {type(exc).__name__}: {exc}", True
        return {
            "jsonrpc": "2.0",
            "id": msg_id,
            "result": {"content": [{"type": "text", "text": text}], "isError": is_error},
        }

    return {
        "jsonrpc": "2.0",
        "id": msg_id,
        "error": {"code": -32601, "message": f"method not found: {method}"},
    }


def main() -> None:
    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except (ValueError, RecursionError):
            print(f"ask_user_mcp: unparseable message: {line[:200]!r}", file=sys.stderr, flush=True)
            continue
        if not isinstance(msg, dict):
            continue
        try:
            reply = handle_message(msg)
        except Exception as exc:  # noqa: BLE001 — every request id must get a response
            reply = {
                "jsonrpc": "2.0",
                "id": msg.get("id"),
                "error": {"code": -32603, "message": f"internal error: {type(exc).__name__}: {exc}"},
            }
        if reply is not None:
            sys.stdout.write(json.dumps(reply) + "\n")
            sys.stdout.flush()


if __name__ == "__main__":
    main()
