"""Deferred-tool (ToolSearch) content blocks must not 422 the proxy.

Regression: after installing MCP plugins, Claude Code turns on deferred tool
loading and injects, into a mid-conversation message, a content array like
``[{"type": "text", ...}, {"type": "tool_addition", ...}, ...]`` (and inline
``{"type": "tool_reference", "tool_name": ...}`` blocks). The request models
did not know those types, so FastAPI rejected the whole /v1/messages call with
``422 Input should be a valid string`` at ``messages[N].content.str`` and the
session could not be resumed.

Runs under pytest when available, and also as a plain script:
    python3 tests/test_deferred_tools.py
(no third-party test deps required).
"""

import json
import os
import sys

os.environ.setdefault("OPENAI_API_KEY", "sk-test-dummy")

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from src.conversion.request_converter import (  # noqa: E402
    convert_claude_to_openai,
    parse_tool_result_content,
)
from src.conversion.request_responses import convert_claude_to_responses  # noqa: E402
from src.models.claude import ClaudeMessagesRequest  # noqa: E402


class StubModelManager:
    @staticmethod
    def map_claude_model_to_openai(model):
        return "test-model"


# The exact shape Claude Code emits once deferred tools load.
TOOL_ADDITION_MSG = {
    "role": "user",
    "content": [
        {
            "type": "text",
            "text": (
                "The following tools just became available and are ready to "
                "use:\nmcp__plugin_parallel_parallel-search__find_verticals"
            ),
        },
        {
            "type": "tool_addition",
            "tool": {
                "type": "tool_reference",
                "name": "mcp__plugin_parallel_parallel-search__find_verticals",
            },
        },
        {
            "type": "tool_addition",
            "tool": {
                "type": "tool_reference",
                "name": "mcp__plugin_parallel_parallel-search__search_vertical",
            },
        },
    ],
}


def _req(messages):
    return ClaudeMessagesRequest.model_validate(
        {"model": "claude-opus-4-8", "max_tokens": 100, "messages": messages}
    )


def test_tool_addition_message_validates():
    """Was 422 ('content.str') before the deferred-tool blocks were modelled."""
    req = _req([TOOL_ADDITION_MSG])  # must not raise
    assert req.messages[0].content[1].type == "tool_addition"


def test_standalone_tool_reference_validates():
    req = _req([{"role": "user", "content": [{"type": "tool_reference", "tool_name": "mcp__x__y"}]}])
    assert req.messages[0].content[0].type == "tool_reference"


def test_midconversation_system_tool_addition_validates():
    req = _req(
        [
            {"role": "user", "content": "hi"},
            {"role": "assistant", "content": "hello"},
            {"role": "system", "content": TOOL_ADDITION_MSG["content"]},
        ]
    )
    assert req.messages[2].role == "system"


def test_unknown_block_type_is_accepted():
    """Catch-all: a future block type must not wallpaper the conversation."""
    req = _req(
        [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "hi"},
                    {"type": "server_tool_use", "id": "srvtoolu_1", "name": "x", "input": {}},
                ],
            }
        ]
    )
    assert req.messages[0].content[1].type == "server_tool_use"


def test_chat_conversion_keeps_text_and_drops_tool_addition():
    req = _req([TOOL_ADDITION_MSG])
    out = convert_claude_to_openai(req, StubModelManager())
    content = out["messages"][0]["content"]
    assert "just became available" in content, out["messages"]
    assert "tool_addition" not in content
    assert "tool_reference" not in content


def test_chat_conversion_of_tool_reference_only_message():
    """A message with only a tool_reference must not emit empty content []."""
    req = _req([{"role": "user", "content": [{"type": "tool_reference", "tool_name": "mcp__x__y"}]}])
    out = convert_claude_to_openai(req, StubModelManager())
    assert out["messages"][0] == {"role": "user", "content": ""}


def test_tool_result_with_tool_reference_is_not_json_dumped():
    req = _req(
        [
            {"role": "user", "content": "search for a tool"},
            {
                "role": "assistant",
                "content": [
                    {"type": "tool_use", "id": "call_1", "name": "ToolSearch", "input": {"query": "tavily"}}
                ],
            },
            {
                "role": "user",
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "call_1",
                        "content": [{"type": "tool_reference", "tool_name": "mcp__tavily__tavily_search"}],
                    }
                ],
            },
        ]
    )
    msgs = convert_claude_to_openai(req, StubModelManager())["messages"]
    tool_msg = next(m for m in msgs if m["role"] == "tool")
    assert tool_msg["tool_call_id"] == "call_1"
    assert "tool_reference" not in tool_msg["content"]
    assert parse_tool_result_content([{"type": "tool_reference", "tool_name": "x"}]) == ""


def test_responses_conversion_does_not_crash_on_deferred_blocks():
    req = _req([TOOL_ADDITION_MSG])
    out = convert_claude_to_responses(req, StubModelManager())
    blob = json.dumps(out)
    assert "tool_addition" not in blob
    assert "just became available" in blob


def _main():
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    failures = 0
    for test in tests:
        try:
            test()
            print(f"PASS {test.__name__}")
        except Exception as exc:  # noqa: BLE001
            failures += 1
            print(f"FAIL {test.__name__}: {exc!r}")
    print(f"\n{len(tests) - failures}/{len(tests)} passed")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(_main())
