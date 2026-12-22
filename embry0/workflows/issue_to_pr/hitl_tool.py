"""Native ``ask_user`` MCP tool as an invocation-scoped grant (#895).

``mcp__embry0_hitl__ask_user`` is served by an in-sandbox stdlib stdio MCP
server that ships in every sandbox image (``embry0/sandbox/ask_user_mcp.py``).
Like :mod:`embry0.workflows.issue_to_pr.log_tool`, it runs under ``python3 -P -s``
so it imports only from the image's ``/app`` and system site-packages and is
safe to grant to agents that have no shell tool.
"""

from __future__ import annotations

from typing import Any

HITL_MCP_SERVER: dict[str, dict[str, Any]] = {
    "embry0_hitl": {
        "type": "stdio",
        "command": "python3",
        "args": ["-P", "-s", "-m", "embry0.sandbox.ask_user_mcp"],
    }
}
HITL_ASK_USER_TOOL = "mcp__embry0_hitl__ask_user"


def grant_ask_user_tool(definition: dict[str, Any]) -> dict[str, Any]:
    """Return a copy of ``definition`` with ``mcp__embry0_hitl__ask_user`` registered.

    Appends to the definition's tool list without mutating the stored row.
    """
    merged = dict(definition)
    tools = list(merged.get("tools") or [])
    if HITL_ASK_USER_TOOL not in tools:
        tools.append(HITL_ASK_USER_TOOL)
    merged["tools"] = tools
    merged["mcp_servers"] = {**(merged.get("mcp_servers") or {}), **HITL_MCP_SERVER}
    return merged
