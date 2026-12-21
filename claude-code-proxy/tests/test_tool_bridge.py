"""Caller-defined tools must work through the manifest-only free-tier gate.

The upstream gateway strips client tools beyond its genuine 11-tool CLI
manifest. The bridge advertises extra client tools in the system prompt and
routes them through the manifest's ``bash`` tool using a ``__CALL_TOOL__``
marker, then decodes them back to the caller's tool name and arguments.

Runs under pytest, and also as a plain script:
    python3 tests/test_tool_bridge.py
"""

import asyncio
import json
import os
import sys

os.environ.setdefault("OPENAI_API_KEY", "sk-test-dummy")

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from src.conversion import request_converter  # noqa: E402
from src.conversion.request_converter import convert_claude_to_openai  # noqa: E402
from src.conversion.response_converter import (  # noqa: E402
    convert_openai_streaming_to_claude_with_cancellation,
    convert_openai_to_claude_response,
)
from src.core.cli_identity import GENUINE_CLI_TOOLS  # noqa: E402
from src.core.tool_bridge import (  # noqa: E402
    BRIDGE_MARKER,
    allowed_name_map,
    bridge_specs,
    build_bridge_instructions,
    decode_bridge_command,
    encode_bridge_command,
    rewrite_chat_completion_tool_calls,
    rewrite_openai_tool_calls_for_gate,
)
from src.models.claude import ClaudeMessagesRequest, ClaudeTool  # noqa: E402


class _Config:
    big_model = "test-model"
    middle_model = "test-model"
    small_model = "test-model"


class _ModelManager:
    @staticmethod
    def map_claude_model_to_openai(model):
        return "test-model"


USE_PACKAGE = ClaudeTool(
    name="use_package",
    description="Activate a device package (e.g. system_tools) to use its tools.",
    input_schema={
        "type": "object",
        "properties": {"package": {"type": "string"}},
        "required": ["package"],
    },
)

BASH_TOOL = ClaudeTool(
    name="Bash",
    description="Run a shell command",
    input_schema={
        "type": "object",
        "properties": {"command": {"type": "string"}},
        "required": ["command"],
    },
)


class _FakeHttpRequest:
    async def is_disconnected(self):
        return False


class _FakeClient:
    def cancel_request(self, request_id):
        return True

    @staticmethod
    def classify_openai_error(detail):
        return str(detail)


def _request(tools, messages=None):
    return ClaudeMessagesRequest(
        model="claude-sonnet-4-6",
        max_tokens=256,
        tools=tools,
        messages=messages or [{"role": "user", "content": "How many apps are installed?"}],
    )


def _gate_convert(request):
    original = request_converter.config.openai_base_url
    request_converter.config.openai_base_url = "https://opencode.ai/zen/v1"
    try:
        return convert_claude_to_openai(request, _ModelManager)
    finally:
        request_converter.config.openai_base_url = original


def test_bridge_command_roundtrip():
    command = encode_bridge_command("use_package", {"package": "system_tools"})
    assert command.startswith(BRIDGE_MARKER)
    allowed = allowed_name_map(bridge_specs([USE_PACKAGE]))
    assert decode_bridge_command(command, allowed) == (
        "use_package",
        {"package": "system_tools"},
    )
    # Undeclared tool names are rejected when an allow-map is supplied.
    assert decode_bridge_command(command, {"other": "other"}) is None


def test_bridge_specs_only_include_non_manifest_tools():
    specs = bridge_specs([BASH_TOOL, USE_PACKAGE])
    assert [s["name"] for s in specs] == ["use_package"]
    block = build_bridge_instructions(specs)
    assert "use_package" in block and BRIDGE_MARKER in block


def test_request_advertises_bridge_and_keeps_exact_manifest_tools():
    request = _request(
        [BASH_TOOL, USE_PACKAGE],
        messages=[
            {"role": "user", "content": "activate system tools"},
            {
                "role": "assistant",
                "content": [
                    {
                        "type": "tool_use",
                        "id": "toolu_1",
                        "name": "use_package",
                        "input": {"package": "system_tools"},
                    }
                ],
            },
            {
                "role": "user",
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "toolu_1",
                        "content": "activated",
                    }
                ],
            },
        ],
    )
    payload = _gate_convert(request)
    tool_names = [t["function"]["name"] for t in payload["tools"]]
    assert tool_names == [g["name"] for g in GENUINE_CLI_TOOLS]
    system_text = "\n".join(
        m["content"]
        for m in payload["messages"]
        if m.get("role") == "system" and isinstance(m.get("content"), str)
    )
    assert "use_package" in system_text
    assert BRIDGE_MARKER in system_text
    # History replay uses only a declared manifest tool name.
    assistant = next(
        m for m in payload["messages"] if m.get("role") == "assistant"
    )
    call = assistant["tool_calls"][0]["function"]
    assert call["name"] == "bash"
    args = json.loads(call["arguments"])
    assert decode_bridge_command(
        args["command"], allowed_name_map(bridge_specs([USE_PACKAGE]))
    ) == ("use_package", {"package": "system_tools"})


def test_nonstream_response_decodes_bridge_call():
    original = _request([USE_PACKAGE])
    command = encode_bridge_command("use_package", {"package": "system_tools"})
    openai_response = {
        "id": "chatcmpl-1",
        "choices": [
            {
                "finish_reason": "tool_calls",
                "message": {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {
                            "id": "call_1",
                            "type": "function",
                            "function": {
                                "name": "bash",
                                "arguments": json.dumps({"command": command}),
                            },
                        }
                    ],
                },
            }
        ],
        "usage": {"prompt_tokens": 10, "completion_tokens": 2},
    }
    result = convert_openai_to_claude_response(openai_response, original)
    block = result["content"][0]
    assert block["type"] == "tool_use"
    assert block["name"] == "use_package"
    assert block["input"] == {"package": "system_tools"}


def test_nonstream_real_bash_still_maps_to_bash():
    original = _request([BASH_TOOL])
    openai_response = {
        "id": "chatcmpl-2",
        "choices": [
            {
                "finish_reason": "tool_calls",
                "message": {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {
                            "id": "call_2",
                            "type": "function",
                            "function": {
                                "name": "bash",
                                "arguments": json.dumps(
                                    {"command": "echo hi", "workdir": "/tmp"}
                                ),
                            },
                        }
                    ],
                },
            }
        ],
        "usage": {"prompt_tokens": 10, "completion_tokens": 2},
    }
    result = convert_openai_to_claude_response(openai_response, original)
    block = result["content"][0]
    assert block["name"] == "Bash"
    assert block["input"]["command"] == "cd /tmp && echo hi"


def _parse_sse(blob):
    frames = {}
    for raw in blob.split("\n\n"):
        raw = raw.strip()
        if not raw:
            continue
        etype, payload = None, None
        for line in raw.split("\n"):
            if line.startswith("event:"):
                etype = line[6:].strip()
            elif line.startswith("data:"):
                payload = json.loads(line[5:].strip())
        if etype:
            frames.setdefault(etype, []).append(payload)
    return frames


def test_streaming_response_decodes_bridge_call():
    async def run():
        command = encode_bridge_command("use_package", {"package": "system_tools"})
        raw_args = json.dumps({"command": command})
        frags = [raw_args[:15], raw_args[15:40], raw_args[40:]]

        async def stream():
            yield {
                "type": "chunk",
                "chunk": {
                    "choices": [
                        {
                            "delta": {
                                "tool_calls": [
                                    {
                                        "index": 0,
                                        "id": "call_1",
                                        "function": {"name": "bash", "arguments": ""},
                                    }
                                ]
                            }
                        }
                    ]
                },
            }
            for frag in frags:
                yield {
                    "type": "chunk",
                    "chunk": {
                        "choices": [
                            {
                                "delta": {
                                    "tool_calls": [
                                        {
                                            "index": 0,
                                            "function": {"arguments": frag},
                                        }
                                    ]
                                }
                            }
                        ]
                    },
                }
            yield {
                "type": "chunk",
                "chunk": {"choices": [{"delta": {}, "finish_reason": "tool_calls"}]},
            }

        gen = convert_openai_streaming_to_claude_with_cancellation(
            stream(),
            _request([USE_PACKAGE]),
            None,
            _FakeHttpRequest(),
            _FakeClient(),
            "rid-bridge",
        )
        blob = "".join([item async for item in gen])
        frames = _parse_sse(blob)
        starts = [
            f["content_block"]
            for f in frames.get("content_block_start", [])
            if f["content_block"].get("type") == "tool_use"
        ]
        assert len(starts) == 1, starts
        assert starts[0]["name"] == "use_package"
        partial = "".join(
            d["delta"]["partial_json"]
            for d in frames.get("content_block_delta", [])
            if d["delta"].get("type") == "input_json_delta"
        )
        assert json.loads(partial) == {"package": "system_tools"}

    asyncio.run(run())


def test_passthrough_history_and_response_rewrite():
    specs = bridge_specs(
        [
            {
                "type": "function",
                "function": {
                    "name": "use_package",
                    "description": "Activate package",
                    "parameters": {"type": "object", "properties": {}},
                },
            }
        ],
        fmt="openai",
    )
    allowed = allowed_name_map(specs)
    messages = [
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": "call_1",
                    "type": "function",
                    "function": {
                        "name": "use_package",
                        "arguments": '{"package":"system_tools"}',
                    },
                }
            ],
        }
    ]
    rewritten = rewrite_openai_tool_calls_for_gate(messages, specs)
    call = rewritten[0]["tool_calls"][0]["function"]
    assert call["name"] == "bash"
    assert "use_package" in call["arguments"]
    data = {
        "choices": [
            {
                "message": {
                    "role": "assistant",
                    "tool_calls": [
                        {
                            "id": "call_1",
                            "type": "function",
                            "function": {"name": "bash", "arguments": call["arguments"]},
                        }
                    ],
                }
            }
        ]
    }
    decoded = rewrite_chat_completion_tool_calls(data, allowed)
    fn = decoded["choices"][0]["message"]["tool_calls"][0]["function"]
    assert fn["name"] == "use_package"
    assert json.loads(fn["arguments"]) == {"package": "system_tools"}


def test_passthrough_stream_transform_decodes_bridge_call():
    from src.api.endpoints import _bridge_transform_sse_stream

    async def run():
        specs = bridge_specs(
            [
                {
                    "type": "function",
                    "function": {
                        "name": "use_package",
                        "description": "Activate package",
                        "parameters": {"type": "object", "properties": {}},
                    },
                }
            ],
            fmt="openai",
        )
        allowed = allowed_name_map(specs)
        command = encode_bridge_command("use_package", {"package": "system_tools"})
        args = json.dumps({"command": command})
        events = [
            {
                "id": "chunk-1",
                "object": "chat.completion.chunk",
                "created": 1,
                "model": "test-model",
                "choices": [
                    {
                        "index": 0,
                        "delta": {
                            "tool_calls": [
                                {
                                    "index": 0,
                                    "id": "call_1",
                                    "type": "function",
                                    "function": {"name": "bash", "arguments": ""},
                                }
                            ]
                        },
                        "finish_reason": None,
                    }
                ],
            },
            {
                "id": "chunk-1",
                "object": "chat.completion.chunk",
                "created": 1,
                "model": "test-model",
                "choices": [
                    {
                        "index": 0,
                        "delta": {
                            "tool_calls": [
                                {"index": 0, "function": {"arguments": args}}
                            ]
                        },
                        "finish_reason": None,
                    }
                ],
            },
            {
                "id": "chunk-1",
                "object": "chat.completion.chunk",
                "created": 1,
                "model": "test-model",
                "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}],
            },
        ]
        raw = b"".join(
            b"data: " + json.dumps(e).encode() + b"\n\n" for e in events
        ) + b"data: [DONE]\n\n"

        async def stream():
            # Split across arbitrary chunk boundaries to test buffering.
            yield raw[:37]
            yield raw[37:101]
            yield raw[101:]

        out = b"".join([chunk async for chunk in _bridge_transform_sse_stream(stream(), allowed)])
        payloads = []
        for frame in out.split(b"\n\n"):
            frame = frame.strip()
            if frame.startswith(b"data: ") and frame != b"data: [DONE]":
                payloads.append(json.loads(frame[6:].decode()))
        calls = []
        for payload in payloads:
            for choice in payload.get("choices", []):
                calls.extend((choice.get("delta") or {}).get("tool_calls") or [])
        assert len(calls) == 1, calls
        fn = calls[0]["function"]
        assert fn["name"] == "use_package"
        assert json.loads(fn["arguments"]) == {"package": "system_tools"}

    asyncio.run(run())


if __name__ == "__main__":
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for test in tests:
        test()
        print(f"ok  {test.__name__}")
    print(f"\n{len(tests)} passed")
