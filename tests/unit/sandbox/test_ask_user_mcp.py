"""Tests for the in-sandbox stdio MCP server exposing native ``ask_user`` (#895).

Drives ``handle_message`` and ``run_ask_user`` directly (plus a real stdio
round-trip via ``main`` on StringIO) with zero external dependencies.
"""

from __future__ import annotations

import io
import json

from embry0.agents.executor import _extract_embedded_ask_user_events
from embry0.sandbox import ask_user_mcp


def test_initialize_echoes_requested_version():
    reply = ask_user_mcp.handle_message(
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}}
    )
    assert reply is not None
    assert reply["result"]["protocolVersion"] == "2025-03-26"
    assert reply["result"]["serverInfo"]["name"] == "embry0_hitl"


def test_initialize_defaults_version_when_absent():
    reply = ask_user_mcp.handle_message({"jsonrpc": "2.0", "id": 1, "method": "initialize"})
    assert reply is not None
    assert reply["result"]["protocolVersion"] == ask_user_mcp._PROTOCOL_VERSION


def test_notification_gets_no_reply():
    assert ask_user_mcp.handle_message({"jsonrpc": "2.0", "method": "notifications/initialized"}) is None


def test_ping():
    reply = ask_user_mcp.handle_message({"jsonrpc": "2.0", "id": 7, "method": "ping"})
    assert reply == {"jsonrpc": "2.0", "id": 7, "result": {}}


def test_tools_list_declares_ask_user():
    reply = ask_user_mcp.handle_message({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
    assert reply is not None
    tools = reply["result"]["tools"]
    assert [t["name"] for t in tools] == ["ask_user"]
    schema = tools[0]["inputSchema"]
    assert schema["required"] == ["question"]
    assert set(schema["properties"]) >= {
        "question",
        "context",
        "category",
        "options",
        "default_if_unanswered",
        "blocking",
    }


def test_unknown_method_is_json_rpc_error():
    reply = ask_user_mcp.handle_message({"jsonrpc": "2.0", "id": 3, "method": "resources/list"})
    assert reply is not None
    assert reply["error"]["code"] == -32601


def test_unknown_tool_is_error_result():
    reply = ask_user_mcp.handle_message(
        {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "bash", "arguments": {}}}
    )
    assert reply is not None
    assert reply["result"]["isError"] is True
    assert "unknown tool" in reply["result"]["content"][0]["text"]


def test_blocking_question_emits_recoverable_event_and_halt_directive():
    text, is_error = ask_user_mcp.run_ask_user(
        {
            "question": "Which queue backend should we target?",
            "context": "Redis is already deployed; Postgres LISTEN/NOTIFY avoids a new hop.",
            "category": "design",
            "options": [
                {"label": "Postgres", "recommended": True, "tradeoff": "Zero new infra"},
                {"label": "Redis", "recommended": False, "tradeoff": "Lower tail latency"},
            ],
            "blocking": True,
        }
    )
    assert is_error is False
    assert "stop calling tools" in text.lower()
    events = _extract_embedded_ask_user_events(text)
    assert len(events) == 1
    ev = events[0]
    assert ev["question"] == "Which queue backend should we target?"
    assert ev["category"] == "design"
    assert ev["importance"] == "blocking"
    assert ev["options"] == ["Postgres", "Redis"]
    assert ev["context"] == "Redis is already deployed; Postgres LISTEN/NOTIFY avoids a new hop."
    assert ev["structured_options"] == [
        {"label": "Postgres", "recommended": True, "tradeoff": "Zero new infra"},
        {"label": "Redis", "recommended": False, "tradeoff": "Lower tail latency"},
    ]


def test_plain_string_options_are_accepted():
    text, is_error = ask_user_mcp.run_ask_user(
        {
            "question": "Pick a format?",
            "options": ["JSON", "YAML"],
        }
    )
    assert is_error is False
    events = _extract_embedded_ask_user_events(text)
    assert len(events) == 1
    assert events[0]["options"] == ["JSON", "YAML"]
    assert events[0]["importance"] == "blocking"


def test_non_blocking_requires_default_if_unanswered():
    text, is_error = ask_user_mcp.run_ask_user(
        {
            "question": "Should we keep the legacy alias?",
            "blocking": False,
        }
    )
    assert is_error is True
    assert "default_if_unanswered" in text
    assert _extract_embedded_ask_user_events(text) == []


def test_non_blocking_emits_auto_answerable_with_suggested_answer():
    text, is_error = ask_user_mcp.run_ask_user(
        {
            "question": "Should we keep the legacy alias?",
            "blocking": False,
            "default_if_unanswered": "Keep it for one release",
            "category": "scope",
        }
    )
    assert is_error is False
    assert "proceed" in text.lower()
    events = _extract_embedded_ask_user_events(text)
    assert len(events) == 1
    ev = events[0]
    assert ev["importance"] == "auto_answerable"
    assert ev["suggested_answer"] == "Keep it for one release"
    assert ev["category"] == "scope"


def test_missing_or_blank_question_returns_error():
    for bad in ({}, {"question": "   "}, {"question": 123}):
        text, is_error = ask_user_mcp.run_ask_user(bad)
        assert is_error is True
        assert "question" in text.lower()


def test_unknown_category_falls_back_to_general():
    text, is_error = ask_user_mcp.run_ask_user({"question": "Proceed?", "category": "bogus"})
    assert is_error is False
    events = _extract_embedded_ask_user_events(text)
    assert events[0]["category"] == "general"


def test_options_are_capped_at_five_and_fields_bounded():
    text, is_error = ask_user_mcp.run_ask_user(
        {
            "question": "Q" * 3000,
            "context": "C" * 3000,
            "options": [{"label": f"opt-{i}" + "x" * 200, "tradeoff": "t" * 500} for i in range(8)],
        }
    )
    assert is_error is False
    ev = _extract_embedded_ask_user_events(text)[0]
    assert len(ev["question"]) == ask_user_mcp._MAX_QUESTION_LEN
    assert len(ev["context"]) == ask_user_mcp._MAX_CONTEXT_LEN
    assert len(ev["options"]) == ask_user_mcp._MAX_OPTIONS
    assert len(ev["options"][0]) == ask_user_mcp._MAX_OPTION_LABEL_LEN
    assert len(ev["structured_options"][0]["tradeoff"]) == ask_user_mcp._MAX_OPTION_TRADEOFF_LEN


def test_stdio_main_round_trip(monkeypatch):
    reqs = "\n".join(
        [
            json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize"}),
            json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {"name": "ask_user", "arguments": {"question": "Approve rollout?"}},
                }
            ),
        ]
    )
    out = io.StringIO()
    monkeypatch.setattr(ask_user_mcp.sys, "stdin", io.StringIO(reqs + "\n"))
    monkeypatch.setattr(ask_user_mcp.sys, "stdout", out)
    ask_user_mcp.main()
    replies = [json.loads(line) for line in out.getvalue().strip().splitlines()]
    assert [r["id"] for r in replies] == [1, 2]
    assert replies[1]["result"]["isError"] is False
    events = _extract_embedded_ask_user_events(replies[1]["result"]["content"][0]["text"])
    assert len(events) == 1
    assert events[0]["question"] == "Approve rollout?"


def test_non_dict_params_returns_invalid_params_error():
    for bad_params in ([], "bad", 123):
        reply = ask_user_mcp.handle_message({"jsonrpc": "2.0", "id": 9, "method": "tools/call", "params": bad_params})
        assert reply is not None
        assert reply["error"]["code"] == -32602


def test_recommended_string_false_is_not_coerced_to_true():
    text, is_error = ask_user_mcp.run_ask_user(
        {
            "question": "Pick one?",
            "options": [{"label": "A", "recommended": "false"}, {"label": "B", "recommended": True}],
        }
    )
    assert is_error is False
    ev = _extract_embedded_ask_user_events(text)[0]
    assert ev["structured_options"][0]["recommended"] is False
    assert ev["structured_options"][1]["recommended"] is True
