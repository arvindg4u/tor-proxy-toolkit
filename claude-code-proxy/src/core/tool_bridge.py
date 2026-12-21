"""Bridge caller-defined tools through the OpenCode free-tier gate.

The ZEN free-tier gateway accepts only the genuine 11-tool CLI manifest
(``GENUINE_CLI_TOOLS``) and silently strips any extra tool definitions, so
client tools such as Android's ``use_package`` or MCP tools never reach the
model. Tool calls the model tries to make for them fail client-side.

This module advertises the extra client tools in the system prompt and tells
the model to invoke them through the manifest's free-form ``bash`` tool:

    bash(command='__CALL_TOOL__ {"name":"<alias>","arguments":{...}}')

On the response path the marker is decoded back into the original client
tool name and arguments, so the client receives a normal tool call. Real
shell commands and all genuine manifest tools keep working unchanged.

History replay maps prior client tool calls to the same bridge form so the
upstream sees only declared manifest tool names in assistant tool_calls.
"""

from __future__ import annotations

import json
import logging
from typing import Any, Dict, Iterable, List, Mapping, Optional, Tuple

from src.core.cli_identity import GENUINE_CLI_TOOLS
from src.conversion.tool_names import (
    from_upstream_name,
    to_upstream_name,
    translate_tool_arguments,
)

logger = logging.getLogger(__name__)

BRIDGE_MARKER = "__CALL_TOOL__"
_BRIDGE_TOOL_NAME = "bash"

MANIFEST_TOOL_NAMES = frozenset(
    (g.get("name") or "").lower() for g in GENUINE_CLI_TOOLS if g.get("name")
)


def is_manifest_tool_name(name: str) -> bool:
    """True when ``name`` is one of the genuine CLI manifest tool names."""
    return (name or "").strip().lower() in MANIFEST_TOOL_NAMES


def _clamp(text: Any, limit: int) -> str:
    value = str(text or "").strip()
    if len(value) <= limit:
        return value
    return value[: limit - 1].rstrip() + "…"


def _spec(name: str, description: Any, parameters: Any) -> Optional[Dict[str, Any]]:
    name = (name or "").strip()
    if not name or is_manifest_tool_name(name):
        return None
    if not isinstance(parameters, dict) or not parameters:
        parameters = {"type": "object", "properties": {}}
    return {
        "name": name,
        # Upstream tool-call names have a 64-char limit; reuse the existing
        # deterministic alias scheme for over-long MCP names.
        "alias": to_upstream_name(name),
        "description": str(description or ""),
        "parameters": parameters,
    }


def _specs_from_claude_tools(tools: Iterable[Any]) -> List[Dict[str, Any]]:
    specs: List[Dict[str, Any]] = []
    for tool in tools or []:
        spec = _spec(
            getattr(tool, "name", None),
            getattr(tool, "description", None),
            getattr(tool, "input_schema", None),
        )
        if spec:
            specs.append(spec)
    return specs


def _specs_from_openai_tools(tools: Iterable[Any]) -> List[Dict[str, Any]]:
    specs: List[Dict[str, Any]] = []
    for tool in tools or []:
        if not isinstance(tool, dict):
            continue
        # Chat format nests the definition under "function"; Responses format
        # puts name/description/parameters at the top level.
        fn = tool.get("function")
        if not isinstance(fn, dict):
            fn = tool
        spec = _spec(
            fn.get("name"),
            fn.get("description"),
            fn.get("parameters"),
        )
        if spec:
            specs.append(spec)
    return specs


def bridge_specs(tools: Iterable[Any], fmt: str = "claude") -> List[Dict[str, Any]]:
    """Non-manifest client tools that need the bridge, in prompt-ready form."""
    if fmt == "openai":
        return _specs_from_openai_tools(tools)
    return _specs_from_claude_tools(tools)


def _direct_from_claude_tools(tools: Iterable[Any]) -> List[Dict[str, str]]:
    direct: List[Dict[str, str]] = []
    for tool in tools or []:
        name = str(getattr(tool, "name", "") or "").strip()
        if name and is_manifest_tool_name(name):
            direct.append({"name": name, "upstream": name.lower()})
    return direct


def _direct_from_openai_tools(tools: Iterable[Any]) -> List[Dict[str, str]]:
    direct: List[Dict[str, str]] = []
    for tool in tools or []:
        if not isinstance(tool, dict):
            continue
        fn = tool.get("function")
        if not isinstance(fn, dict):
            fn = tool
        name = str(fn.get("name") or "").strip()
        if name and is_manifest_tool_name(name):
            direct.append({"name": name, "upstream": name.lower()})
    return direct


def direct_client_tools(tools: Iterable[Any], fmt: str = "claude") -> List[Dict[str, str]]:
    """Client tools that map 1:1 to a declared manifest function."""
    if fmt == "openai":
        return _direct_from_openai_tools(tools)
    return _direct_from_claude_tools(tools)


def allowed_name_map(specs: Iterable[Mapping[str, Any]]) -> Dict[str, str]:
    """Case-insensitive map of alias/client name -> real client tool name."""
    allowed: Dict[str, str] = {}
    for spec in specs or []:
        name = str(spec.get("name") or "").strip()
        alias = str(spec.get("alias") or "").strip() or name
        if not name:
            continue
        allowed[name.lower()] = name
        if alias:
            allowed[alias.lower()] = name
    return allowed


def build_bridge_instructions(
    specs: Iterable[Mapping[str, Any]],
    direct: Iterable[Mapping[str, Any]] | None = None,
) -> str:
    """System-prompt section advertising client tools and the call protocol."""
    specs = [s for s in (specs or []) if s.get("name")]
    if not specs:
        return ""
    direct = [d for d in (direct or []) if d.get("name")]
    lines = [
        "# Client tool bridge (REQUIRED protocol)",
        "The function definitions in this request are upstream transport stubs. "
        "Call a function definition directly ONLY when it is listed as a direct client tool below.",
    ]
    if direct:
        lines.append("Direct client tools (call the matching function directly):")
        for item in direct:
            lines.append(f"- {item['name']} -> call function `{item['upstream']}`")
    else:
        lines.append(
            "Direct client tools: NONE. Do NOT call the function definitions "
            "(`bash`, `edit`, `glob`, `grep`, `read`, `skill`, `task`, `todowrite`, "
            "`webfetch`, `websearch`, `write`) directly; the only allowed use of "
            "function `bash` is the bridge marker below."
        )
    first_alias = specs[0].get("alias") or specs[0].get("name")
    lines.extend(
        [
            "",
            "Additional client tools (ALL of these must be called through the bridge):",
        ]
    )
    for spec in specs:
        desc = _clamp(spec.get("description"), 400)
        schema = _clamp(
            json.dumps(spec.get("parameters") or {}, ensure_ascii=False),
            1500,
        )
        line = f"- {spec.get('alias') or spec.get('name')}"
        if desc:
            line += f": {desc}"
        line += f" Parameters JSON schema: {schema}"
        lines.append(line)
    lines.extend(
        [
            "",
            "To call ANY additional client tool, invoke the function `bash` with `command` set to exactly:",
            f'{BRIDGE_MARKER} {{"name":"{first_alias}","arguments":{{...}}}}',
            "Replace name/arguments with the alias and JSON arguments you need. "
            "The client executes the real tool and its result arrives on the next turn.",
            "Rules: use the bridge for every additional client tool; never call a stub "
            f"function directly when no direct tools are listed; never put {BRIDGE_MARKER} in a real shell command.",
        ]
    )
    return "\n".join(lines)


def append_bridge_instructions(
    messages: List[Dict[str, Any]],
    specs: Iterable[Mapping[str, Any]],
    direct: Iterable[Mapping[str, Any]] | None = None,
) -> List[Dict[str, Any]]:
    """Append bridge instructions to the LAST system message (in place), so
    they come after the gate-injected genuine CLI prompt and take precedence."""
    specs = list(specs or [])
    block = build_bridge_instructions(specs, direct)
    if not block:
        return messages
    target = None
    for message in messages:
        if isinstance(message, dict) and message.get("role") == "system":
            target = message
    if target is not None:
        content = target.get("content")
        if isinstance(content, str):
            target["content"] = f"{content}\n\n{block}" if content else block
            return messages
        if isinstance(content, list):
            content.append({"type": "text", "text": block})
            return messages
    messages.append({"role": "system", "content": block})
    return messages


def encode_bridge_command(alias: str, arguments: Any) -> str:
    """Encode a client tool call into the bash command marker."""
    if not isinstance(arguments, dict):
        arguments = {"value": arguments}
    payload = json.dumps(
        {"name": alias, "arguments": arguments},
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return f"{BRIDGE_MARKER} {payload}"


def decode_bridge_command(
    command: Any, allowed: Optional[Mapping[str, str] | Iterable[str]] = None
) -> Optional[Tuple[str, Dict[str, Any]]]:
    """Decode a bridge bash command; returns (client_name, arguments) or None."""
    if not isinstance(command, str):
        return None
    text = command.strip()
    if not text.startswith(BRIDGE_MARKER):
        return None
    rest = text[len(BRIDGE_MARKER) :].strip()
    if rest.startswith("`") and rest.endswith("`"):
        rest = rest.strip("`").strip()
    try:
        data = json.loads(rest)
    except (json.JSONDecodeError, TypeError):
        logger.debug("bridge marker had invalid JSON: %r", rest[:200])
        return None
    if not isinstance(data, dict):
        return None
    name = data.get("name")
    if not isinstance(name, str) or not name.strip():
        return None
    arguments = data.get("arguments", {})
    if isinstance(arguments, str):
        try:
            arguments = json.loads(arguments)
        except (json.JSONDecodeError, TypeError):
            return None
    if arguments is None:
        arguments = {}
    if not isinstance(arguments, dict):
        return None
    if allowed is not None:
        allowed_map = allowed if isinstance(allowed, Mapping) else {
            str(n).lower(): str(n) for n in allowed
        }
        actual = allowed_map.get(name.strip().lower())
        if actual is None:
            return None
        name = actual
    return name.strip(), arguments


def encode_history_tool_call(
    name: str, arguments: Dict[str, Any], gate_enabled: bool
) -> Tuple[str, str]:
    """Map a prior assistant tool_use to the upstream wire name + args JSON."""
    args = arguments if isinstance(arguments, dict) else {}
    if not gate_enabled:
        return to_upstream_name(name), json.dumps(args, ensure_ascii=False)
    if is_manifest_tool_name(name):
        # Match the declared manifest's lowercase tool names (Bash -> bash).
        return name.lower(), json.dumps(args, ensure_ascii=False)
    alias = to_upstream_name(name)
    return (
        _BRIDGE_TOOL_NAME,
        json.dumps(
            {"command": encode_bridge_command(alias, args)},
            ensure_ascii=False,
        ),
    )


def resolve_tool_call(
    upstream_name: str,
    arguments: Any,
    allowed: Optional[Mapping[str, str] | Iterable[str]] = None,
) -> Tuple[str, Dict[str, Any]]:
    """Map an upstream function call back to the caller's tool name + args."""
    if not isinstance(arguments, dict):
        arguments = {}
    if (upstream_name or "").lower() == _BRIDGE_TOOL_NAME:
        decoded = decode_bridge_command(arguments.get("command"), allowed)
        if decoded is not None:
            return decoded
    return (
        from_upstream_name(upstream_name),
        translate_tool_arguments(upstream_name, arguments),
    )


def resolve_tool_call_json(
    upstream_name: str,
    raw_arguments: str,
    allowed: Optional[Mapping[str, str] | Iterable[str]] = None,
) -> Tuple[str, str]:
    """JSON-string variant of resolve_tool_call for stream buffering."""
    if not raw_arguments:
        raw_arguments = "{}"
    try:
        parsed = json.loads(raw_arguments)
    except (json.JSONDecodeError, TypeError):
        return from_upstream_name(upstream_name), raw_arguments
    if not isinstance(parsed, dict):
        return from_upstream_name(upstream_name), raw_arguments
    name, arguments = resolve_tool_call(upstream_name, parsed, allowed)
    return name, json.dumps(arguments, ensure_ascii=False)


def rewrite_openai_tool_calls_for_gate(
    messages: List[Any], specs: Iterable[Mapping[str, Any]]
) -> List[Any]:
    """Rewrite prior assistant tool_calls so history only names manifest tools."""
    name_map = allowed_name_map(specs)
    if not name_map:
        return messages
    rewritten: List[Any] = []
    for message in messages or []:
        if not isinstance(message, dict) or message.get("role") != "assistant":
            rewritten.append(message)
            continue
        calls = message.get("tool_calls")
        if not isinstance(calls, list) or not calls:
            rewritten.append(message)
            continue
        new_calls = []
        changed = False
        for call in calls:
            fn = call.get("function") if isinstance(call, dict) else None
            name = (fn or {}).get("name") if isinstance(fn, dict) else None
            if not name or is_manifest_tool_name(name):
                new_calls.append(call)
                continue
            actual = name_map.get(str(name).lower())
            if actual is None:
                new_calls.append(call)
                continue
            raw_args = fn.get("arguments")
            if isinstance(raw_args, str):
                try:
                    parsed = json.loads(raw_args) if raw_args else {}
                except (json.JSONDecodeError, TypeError):
                    parsed = {}
            elif isinstance(raw_args, dict):
                parsed = raw_args
            else:
                parsed = {}
            if not isinstance(parsed, dict):
                parsed = {}
            alias = to_upstream_name(actual)
            new_fn = {
                **fn,
                "name": _BRIDGE_TOOL_NAME,
                "arguments": json.dumps(
                    {"command": encode_bridge_command(alias, parsed)},
                    ensure_ascii=False,
                ),
            }
            new_calls.append({**call, "function": new_fn})
            changed = True
        rewritten.append({**message, "tool_calls": new_calls} if changed else message)
    return rewritten


def rewrite_chat_completion_tool_calls(
    data: Dict[str, Any],
    allowed: Optional[Mapping[str, str] | Iterable[str]] = None,
) -> Dict[str, Any]:
    """Decode bridge calls in an assembled ChatCompletion response dict."""
    if not isinstance(data, dict) or allowed is None:
        return data
    for choice in data.get("choices", []) or []:
        message = choice.get("message") if isinstance(choice, dict) else None
        if not isinstance(message, dict):
            continue
        for call in message.get("tool_calls", []) or []:
            fn = call.get("function") if isinstance(call, dict) else None
            if not isinstance(fn, dict):
                continue
            upstream_name = fn.get("name", "")
            if (upstream_name or "").lower() != _BRIDGE_TOOL_NAME:
                continue
            raw_args = fn.get("arguments", "{}")
            try:
                parsed = json.loads(raw_args) if raw_args else {}
            except (json.JSONDecodeError, TypeError):
                continue
            if not isinstance(parsed, dict):
                continue
            decoded = decode_bridge_command(parsed.get("command"), allowed)
            logger.info(
                "chat tool bridge: upstream=%s -> client=%s decoded=%s",
                upstream_name,
                decoded[0] if decoded else "?",
                decoded is not None,
            )
            if decoded is None:
                continue
            name, arguments = decoded
            fn["name"] = name
            fn["arguments"] = json.dumps(arguments, ensure_ascii=False)
    return data


def bridge_tool_call_payload(
    upstream_name: str,
    raw_arguments: str,
    allowed: Optional[Mapping[str, str] | Iterable[str]] = None,
) -> Optional[Tuple[str, str]]:
    """If this upstream call is a bridge call, return (client_name, args_json)."""
    if (upstream_name or "").lower() != _BRIDGE_TOOL_NAME:
        return None
    try:
        parsed = json.loads(raw_arguments) if raw_arguments else {}
    except (json.JSONDecodeError, TypeError):
        return None
    if not isinstance(parsed, dict):
        return None
    decoded = decode_bridge_command(parsed.get("command"), allowed)
    if decoded is None:
        return None
    name, arguments = decoded
    return name, json.dumps(arguments, ensure_ascii=False)
