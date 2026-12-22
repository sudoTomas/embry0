"""Native ``ask_user`` MCP tool as an invocation-scoped grant (#895).

``mcp__embry0_hitl__ask_user`` is served by an in-sandbox stdlib stdio MCP
server that ships in every sandbox image (``embry0/sandbox/ask_user_mcp.py``).
Like :mod:`embry0.workflows.issue_to_pr.log_tool`, it runs under ``python3 -P -s``
so it imports only from the image's ``/app`` and system site-packages and is
safe to grant to agents that have no shell tool.
"""

from __future__ import annotations

from typing import Any

from embry0.safety.policy import default_tools_for_agent, parse_tool_list
from embry0.sandbox.ask_user_mcp import HITL_ASK_USER_TOOL

HITL_MCP_SERVER: dict[str, dict[str, Any]] = {
    "embry0_hitl": {
        "type": "stdio",
        "command": "python3",
        "args": ["-P", "-s", "-m", "embry0.sandbox.ask_user_mcp"],
    }
}


def grant_ask_user_tool(definition: dict[str, Any], *, agent_type: str | None = None) -> dict[str, Any]:
    """Return a copy of ``definition`` with ``mcp__embry0_hitl__ask_user`` registered.

    Appends to the definition's tool list without mutating the stored row.
    Preserves default tools when ``definition["tools"]`` is ``None``, handles
    JSON-encoded tool strings safely, and leaves explicit no-tool definitions
    (``[]``, ``"[]"``, empty tuples, or unparseable empty specs) untouched so
    toolless agents never gain an MCP server.
    """
    merged = dict(definition)
    raw_tools = merged.get("tools")
    if raw_tools is None:
        resolved_type = agent_type or str(merged.get("agent_type") or merged.get("name") or "")
        tools = list(default_tools_for_agent(resolved_type)) if resolved_type else []
    else:
        parsed = parse_tool_list(raw_tools)
        tools = list(parsed) if parsed is not None else []
        if not tools:
            return merged
    if HITL_ASK_USER_TOOL not in tools:
        tools.append(HITL_ASK_USER_TOOL)
    merged["tools"] = tools
    merged["mcp_servers"] = {**(merged.get("mcp_servers") or {}), **HITL_MCP_SERVER}
    return merged
