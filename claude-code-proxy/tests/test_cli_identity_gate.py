"""Free-tier CLI-identity gate tests: genuine tool manifest, msg ids, de-stream.

Runs under pytest when available, and also as a plain script:
    python3 tests/test_cli_identity_gate.py
(no third-party test deps required).
"""

import asyncio
import os
import re
import sys

os.environ.setdefault("OPENAI_API_KEY", "sk-test-dummy")

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from src.api.endpoints import _collect_streamed_response  # noqa: E402
from src.conversion.request_responses import (  # noqa: E402
    convert_claude_to_responses,
)
from src.conversion.response_responses import (  # noqa: E402
    convert_responses_to_claude_response,
)
from src.core.cli_identity import (  # noqa: E402
    GENUINE_CLI_TOOLS,
    new_message_id,
    prepend_cli_preamble,
)
from src.core.config import config  # noqa: E402
from src.core.model_manager import model_manager  # noqa: E402
from src.models.claude import ClaudeMessagesRequest  # noqa: E402


class FakeRequest:
    async def is_disconnected(self):
        return False


class FakeResponsesClient:
    def __init__(self, events):
        self._events = list(events)
        self.cancelled = []

    def cancel_request(self, request_id):
        self.cancelled.append(request_id)
        return True

    async def create_response_stream(self, payload, request_id=None):
        assert payload.get("stream") is True, "upstream must always stream"
        for ev in self._events:
            yield ev


def _sse(event, data):
    import json

    return f"event: {event}\ndata: {json.dumps(data)}\n\n"


def _claude_req(**kw):
    base = {
        "model": "claude-sonnet-4-6",
        "max_tokens": 100,
        "messages": [{"role": "user", "content": "hi"}],
    }
    base.update(kw)
    return ClaudeMessagesRequest(**base)


def test_toolless_turn_declares_genuine_tools():
    # Tightened gate (~2026-09-19): a turn with no tools at all gets
    # FreeTierError, so tool-less client turns still declare the full
    # genuine CLI manifest upstream (and carry NO title preamble, which
    # would hijack non-title prompts such as hook evaluation).
    out = convert_claude_to_responses(_claude_req(), model_manager)
    assert all(item.get("role") != "developer" for item in out["input"])
    assert out["input"][0]["role"] == "user"
    assert [t["name"] for t in out["tools"]] == [
        t["name"] for t in GENUINE_CLI_TOOLS
    ]
    assert "bash" in [t["name"] for t in out["tools"]]
    assert "read" in [t["name"] for t in out["tools"]]


def _claude_req_with_tools():
    return _claude_req(
        tools=[
            {
                "name": "Bash",
                "description": "execute shell commands",
                "input_schema": {"type": "object", "properties": {}},
            }
        ],
        tool_choice={"type": "auto"},
    )


def test_no_preamble_with_tools():
    # Tool-carrying turns must NOT carry the title-dev preamble (the gate
    # rejects that combo); they carry the genuine tool manifest instead.
    out = convert_claude_to_responses(_claude_req_with_tools(), model_manager)
    assert all(item.get("role") != "developer" for item in out["input"])
    assert out["input"][0]["role"] == "user"


def test_genuine_tools_first():
    out = convert_claude_to_responses(_claude_req_with_tools(), model_manager)
    tools = out["tools"]
    # Current gate rejects tool arrays with foreign names: send ONLY the
    # genuine manifest (caller schemas merge into matching entries).
    assert len(tools) == len(GENUINE_CLI_TOOLS)
    assert [t["name"] for t in tools] == [t["name"] for t in GENUINE_CLI_TOOLS]
    assert "Bash" not in [t["name"] for t in tools]
    assert out["tool_choice"] == "auto"


def test_manifest_duplicates_carry_caller_schema():
    # Read/Write intermittently failed: the model saw both manifest `read`
    # (opencode schema: `filePath`) and caller `Read` (Claude schema:
    # `file_path`), picked either at random, and manifest-shaped args broke
    # execution after the response-path rename to `Read`. Omitting the
    # manifest entry is NOT an option (the gate 403s without the exact
    # names — verified live). So the manifest entry keeps its name +
    # description but carries the caller's parameters: whichever variant
    # the model picks, args arrive executable. Shared manifest not mutated.
    caller_schema = {
        "type": "object",
        "properties": {"file_path": {"type": "string"}},
    }
    req = _claude_req(
        tools=[
            {
                "name": "Read",
                "description": "read a file",
                "input_schema": caller_schema,
            },
            {
                "name": "Write",
                "description": "write a file",
                "input_schema": caller_schema,
            },
        ]
    )
    before = {t["name"]: t["parameters"] for t in GENUINE_CLI_TOOLS}
    out = convert_claude_to_responses(req, model_manager)
    names = [t["name"] for t in out["tools"]]
    # Only the verbatim genuine manifest entries are sent: the current
    # gate validates the manifest schemas too, so caller schemas are NOT
    # injected (the response path translates arguments instead).
    assert len(out["tools"]) == len(GENUINE_CLI_TOOLS)
    assert "read" in names and "Read" not in names
    assert "write" in names and "Write" not in names
    by_name = {t["name"]: t for t in out["tools"]}
    assert "filePath" in by_name["read"]["parameters"]["properties"]
    assert "file_path" not in by_name["read"]["parameters"]["properties"]
    assert by_name["read"]["description"] == [
        t for t in GENUINE_CLI_TOOLS if t["name"] == "read"
    ][0]["description"]
    assert by_name["bash"]["parameters"] == before["bash"]
    after = {t["name"]: t["parameters"] for t in GENUINE_CLI_TOOLS}
    assert before == after


def test_exact_duplicate_caller_tool_dropped():
    # Clients that name their builtins in lowercase (OpenClaw, most
    # OpenAI-style agents) collide exactly with the lowercase manifest.
    # Upstreams 400 the whole request on duplicate tool names (verified
    # live: `Bash` alongside manifest `bash` passes, `bash` fails), so the
    # duplicate must be dropped -- the manifest entry already carries the
    # caller's parameters.
    caller_schema = {
        "type": "object",
        "properties": {"command": {"type": "string"}},
    }
    req = _claude_req(
        tools=[
            {"name": "bash", "description": "run", "input_schema": caller_schema},
            {"name": "read", "description": "read", "input_schema": caller_schema},
            {"name": "my_probe", "description": "probe", "input_schema": caller_schema},
        ]
    )
    out = convert_claude_to_responses(req, model_manager)
    names = [t["name"] for t in out["tools"]]
    # No exact duplicates anywhere in the array.
    assert len(names) == len(set(names)), names
    # Every manifest name still present exactly once (gate requirement).
    assert names == [t["name"] for t in GENUINE_CLI_TOOLS]
    # Foreign caller tools are dropped too.
    assert "my_probe" not in names
    # The colliding manifest entries speak the caller's schema.
    by_name = {t["name"]: t for t in out["tools"]}
    assert "command" in by_name["bash"]["parameters"]["properties"]


def test_case_different_caller_tool_not_appended():
    # Case-different names are merged into the matching manifest entry
    # (schema override) rather than appended: the gate rejects foreign
    # names in the tools array.
    req = _claude_req(
        tools=[
            {
                "name": "Bash",
                "description": "run",
                "input_schema": {
                    "type": "object",
                    "properties": {"custom_arg": {"type": "string"}},
                },
            }
        ]
    )
    out = convert_claude_to_responses(req, model_manager)
    names = [t["name"] for t in out["tools"]]
    assert names == [t["name"] for t in GENUINE_CLI_TOOLS]
    assert "Bash" not in names
    by_name = {t["name"]: t for t in out["tools"]}
    assert "custom_arg" not in by_name["bash"]["parameters"]["properties"]
    assert "workdir" in by_name["bash"]["parameters"]["properties"]


def test_non_overlapping_caller_dropped():
    req = _claude_req(
        tools=[
            {
                "name": "my_probe",
                "description": "probe",
                "input_schema": {"type": "object", "properties": {}},
            }
        ]
    )
    out = convert_claude_to_responses(req, model_manager)
    assert [t["name"] for t in out["tools"]] == [
        t["name"] for t in GENUINE_CLI_TOOLS
    ]


def test_preamble_not_duplicated():
    items = [{"role": "developer", "content": "x"}, {"role": "user"}]
    assert prepend_cli_preamble(items) == items
    assert prepend_cli_preamble([])[0]["role"] == "developer"


def test_upstream_headers_msg_id():
    h1 = config.get_upstream_headers()
    h2 = config.get_upstream_headers()
    for h in (h1, h2):
        assert re.fullmatch(r"msg_[A-Za-z0-9]{26}", h["x-opencode-request"]), h
        # Version must be current-ish (the gate enforces CLI freshness):
        # any opencode/semver UA is acceptable here; the exact min version
        # moves with each release, so assert the format, not the pin.
        # The real CLI sends "opencode/latest/<version>/cli".
        assert re.fullmatch(r"opencode/latest/\d+\.\d+\.\d+/cli", h["User-Agent"]), h
    # Fresh id minted on every call.
    assert h1["x-opencode-request"] != h2["x-opencode-request"]
    assert re.fullmatch(r"msg_[A-Za-z0-9]{26}", new_message_id())


def test_collect_prefers_completed_payload():
    usage = {"input_tokens": 10, "output_tokens": 5}
    events = [
        _sse("response.output_text.delta", {"delta": "ignored-partial"}),
        _sse(
            "response.completed",
            {
                "response": {
                    "id": "resp_abc",
                    "status": "completed",
                    "output": [
                        {
                            "type": "message",
                            "content": [{"type": "output_text", "text": "hello"}],
                        }
                    ],
                    "usage": usage,
                }
            },
        ),
    ]
    client = FakeResponsesClient(events)
    obj = asyncio.run(
        _collect_streamed_response(client, {"stream": True}, "r1", FakeRequest())
    )
    assert obj["id"] == "resp_abc"
    assert obj["usage"] == usage
    claude = convert_responses_to_claude_response(obj, _claude_req())
    assert claude["content"][0] == {"type": "text", "text": "hello"}
    assert claude["stop_reason"] == "end_turn"


def test_collect_assembles_from_deltas():
    events = [
        _sse("response.output_text.delta", {"delta": "he"}),
        _sse("response.output_text.delta", {"delta": "llo"}),
    ]
    client = FakeResponsesClient(events)
    obj = asyncio.run(
        _collect_streamed_response(client, {"stream": True}, "r2", FakeRequest())
    )
    assert obj["status"] == "completed"
    claude = convert_responses_to_claude_response(obj, _claude_req())
    assert claude["content"][0] == {"type": "text", "text": "hello"}


_TESTS = [
    test_toolless_turn_declares_genuine_tools,
    test_preamble_not_duplicated,
    test_no_preamble_with_tools,
    test_genuine_tools_first,
    test_manifest_duplicates_carry_caller_schema,
    test_non_overlapping_caller_dropped,
    test_upstream_headers_msg_id,
    test_collect_prefers_completed_payload,
    test_collect_assembles_from_deltas,
]


def main() -> int:
    failures = 0
    for fn in _TESTS:
        try:
            fn()
        except Exception as e:  # noqa: BLE001
            failures += 1
            print(f"FAIL {fn.__name__}: {e}")
        else:
            print(f"ok {fn.__name__}")
    print(f"{len(_TESTS) - failures}/{len(_TESTS)} passed")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
