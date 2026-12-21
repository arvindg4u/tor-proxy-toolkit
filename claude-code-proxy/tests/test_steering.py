"""Mid-turn steering must survive Claude-to-OpenAI conversion.

Regression test for: pressing Esc and typing a redirect mid-turn does not
steer the model. The CLI delivers the steer as a `text` block inside the same
user turn that carries the `tool_result` blocks for the tools it just ran.
Root cause: convert_claude_to_openai() saw a user turn containing any
tool_result, converted ONLY the tool results, and advanced the loop past the
message — silently discarding the accompanying text. The steer never reached
the upstream model, so the turn looked unstoppable. The same drop also ate
<system-reminder> blocks the CLI attaches to that turn.

Fix: after emitting the tool messages, emit the turn's remaining text as its
own user turn. Order matters — the `tool` messages must directly follow the
assistant `tool_calls`, so the text comes after them. This mirrors
_convert_user_message() in request_responses.py, which already did that.

Runs under pytest, and also as a plain script:
    python3 tests/test_steering.py
"""

import json
import os
import sys

os.environ.setdefault("OPENAI_API_KEY", "sk-test-dummy")

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from src.conversion import request_converter  # noqa: E402
from src.conversion.request_converter import convert_claude_to_openai  # noqa: E402
from src.core.model_manager import ModelManager  # noqa: E402
from src.models.claude import ClaudeMessagesRequest  # noqa: E402

STEER = "STOP - use the other approach instead"


class _Config:
    big_model = "test-model"
    middle_model = "test-model"
    small_model = "test-model"


def _convert(messages, *, gate: bool = False):
    request = ClaudeMessagesRequest(
        model="claude-sonnet-5-5",
        max_tokens=1000,
        messages=messages,
    )
    original_base = request_converter.config.openai_base_url
    # Isolate conversion ordering from the OpenCode gate's system-prompt
    # injection unless a test explicitly wants the gate path.
    request_converter.config.openai_base_url = (
        "https://opencode.ai/zen/v1" if gate else "https://api.openai.com/v1"
    )
    try:
        return convert_claude_to_openai(request, ModelManager(_Config))["messages"]
    finally:
        request_converter.config.openai_base_url = original_base


def _tool_turn(extra_blocks):
    return {
        "role": "user",
        "content": [
            {
                "type": "tool_result",
                "tool_use_id": "toolu_1",
                "content": "hi",
            }
        ]
        + extra_blocks,
    }


def _history(extra_blocks):
    return [
        {"role": "user", "content": [{"type": "text", "text": "do the thing"}]},
        {
            "role": "assistant",
            "content": [
                {"type": "text", "text": "working on it"},
                {
                    "type": "tool_use",
                    "id": "toolu_1",
                    "name": "Bash",
                    "input": {"command": "echo hi"},
                },
            ],
        },
        _tool_turn(extra_blocks),
    ]


def test_steer_text_reaches_upstream():
    messages = _convert(_history([{"type": "text", "text": STEER}]))
    assert STEER in json.dumps(messages), "mid-turn steer was dropped"


def test_steer_follows_tool_messages():
    messages = _convert(_history([{"type": "text", "text": STEER}]))
    assert [m["role"] for m in messages] == ["user", "assistant", "tool", "user"]


def test_multiple_steer_blocks_are_joined():
    messages = _convert(
        _history(
            [
                {"type": "text", "text": "[Request interrupted by user]\n"},
                {"type": "text", "text": STEER},
            ]
        )
    )
    tail = messages[-1]
    assert tail["role"] == "user"
    assert "[Request interrupted by user]" in tail["content"]
    assert STEER in tail["content"]


def test_tool_result_only_turn_adds_no_user_message():
    messages = _convert(_history([]))
    assert [m["role"] for m in messages] == ["user", "assistant", "tool"]


def test_steer_survives_gate_system_prompt_injection():
    messages = _convert(_history([{"type": "text", "text": STEER}]), gate=True)
    roles = [m["role"] for m in messages if m["role"] != "system"]
    assert roles == ["user", "assistant", "tool", "user"]
    assert json.dumps(messages).count(STEER) == 1


if __name__ == "__main__":
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for test in tests:
        test()
        print(f"ok  {test.__name__}")
    print(f"\n{len(tests)} passed")
