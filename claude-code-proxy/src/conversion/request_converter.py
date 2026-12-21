import json
from typing import Dict, Any, List
from venv import logger
import logging

from src.core.constants import Constants
from src.models.claude import ClaudeMessagesRequest, ClaudeMessage
from src.conversion.tool_names import to_upstream_name
from src.core.cli_identity import (
    chat_format_gate_tools,
    ensure_gate_env_in_messages,
)
from src.core.tool_bridge import (
    append_bridge_instructions,
    bridge_specs,
    direct_client_tools,
    encode_history_tool_call,
    is_manifest_tool_name,
)
from src.core.config import config

logger = logging.getLogger(__name__)


def _gate_enabled() -> bool:
    """True when the upstream is OpenCode: its free tier rejects chat turns
    that don't declare the genuine CLI tool manifest (FreeTierError)."""
    base = (config.openai_base_url or "").lower()
    return "opencode.ai" in base


def ensure_chat_reasoning_replay(payload: Dict[str, Any]) -> None:
    """Replay a placeholder for missing assistant ``reasoning_content``.

    DeepSeek thinking mode requires every prior assistant turn to carry
    ``reasoning_content`` when the request has tools. Standard OpenAI clients
    (and many SDKs) drop that non-standard field when building the next
    request, then the upstream rejects the whole conversation with
    ``The `reasoning_content` in the thinking mode must be passed back``.
    An explicit empty string satisfies the validator; when the client did
    preserve the real reasoning text it is left untouched.
    """
    if not payload.get("tools"):
        return
    messages = payload.get("messages")
    if not isinstance(messages, list):
        return
    for message in messages:
        if not isinstance(message, dict):
            continue
        if message.get("role") != Constants.ROLE_ASSISTANT:
            continue
        if message.get("reasoning_content") is None:
            message["reasoning_content"] = ""


def convert_claude_to_openai(
    claude_request: ClaudeMessagesRequest, model_manager
) -> Dict[str, Any]:
    """Convert Claude API request format to OpenAI format."""

    # Map model
    openai_model = model_manager.map_claude_model_to_openai(claude_request.model)
    gate_enabled = _gate_enabled()
    thinking_enabled = bool(
        claude_request.thinking and claude_request.thinking.type == "enabled"
    )
    # A replay can contain thinking blocks even when the current turn omits
    # the thinking config. Keep the reasoning chain in that case too; the
    # upstream ignores the extra field outside thinking mode, but needs it
    # when a tool-calling thinking session is continued.
    history_has_thinking = any(
        isinstance(msg.content, list)
        and any(
            getattr(block, "type", None) == Constants.CONTENT_THINKING
            for block in msg.content
        )
        for msg in claude_request.messages
        if msg.role == Constants.ROLE_ASSISTANT
    )
    # The OpenCode gate adds the CLI tool manifest to every request and its
    # DeepSeek models think by default, even when the client omits the Claude
    # thinking config. Their validator requires replayed reasoning on assistant
    # turns once tools are present, so cover the gate path too.
    include_reasoning = thinking_enabled or history_has_thinking or gate_enabled

    # Convert messages
    openai_messages = []

    # Add system message if present
    if claude_request.system:
        system_text = ""
        if isinstance(claude_request.system, str):
            system_text = claude_request.system
        elif isinstance(claude_request.system, list):
            text_parts = []
            for block in claude_request.system:
                if hasattr(block, "type") and block.type == Constants.CONTENT_TEXT:
                    text_parts.append(block.text)
                elif (
                    isinstance(block, dict)
                    and block.get("type") == Constants.CONTENT_TEXT
                ):
                    text_parts.append(block.get("text", ""))
            system_text = "\n\n".join(text_parts)

        if system_text.strip():
            openai_messages.append(
                {"role": Constants.ROLE_SYSTEM, "content": system_text.strip()}
            )

    # Process Claude messages
    i = 0
    while i < len(claude_request.messages):
        msg = claude_request.messages[i]

        if msg.role == Constants.ROLE_SYSTEM:
            # Convert mid-conversation system messages to user messages
            # (upstream only accepts user/assistant roles)
            system_text = ""
            if isinstance(msg.content, str):
                system_text = msg.content
            elif isinstance(msg.content, list):
                text_parts = []
                for block in msg.content:
                    if hasattr(block, "type") and block.type == Constants.CONTENT_TEXT:
                        text_parts.append(block.text)
                    elif isinstance(block, dict) and block.get("type") == Constants.CONTENT_TEXT:
                        text_parts.append(block.get("text", ""))
                system_text = "\n\n".join(text_parts)
            if system_text.strip():
                openai_messages.append(
                    {"role": Constants.ROLE_USER, "content": f"[System instruction]: {system_text.strip()}"}
                )
        elif msg.role == Constants.ROLE_USER:
            openai_message = convert_claude_user_message(msg)
            openai_messages.append(openai_message)
        elif msg.role == Constants.ROLE_ASSISTANT:
            openai_message = convert_claude_assistant_message(
                msg,
                include_reasoning=include_reasoning,
                gate_enabled=gate_enabled,
            )
            openai_messages.append(openai_message)

            # Check if next message contains tool results
            if i + 1 < len(claude_request.messages):
                next_msg = claude_request.messages[i + 1]
                if (
                    next_msg.role == Constants.ROLE_USER
                    and isinstance(next_msg.content, list)
                    and any(
                        block.type == Constants.CONTENT_TOOL_RESULT
                        for block in next_msg.content
                        if hasattr(block, "type")
                    )
                ):
                    # Process tool results
                    i += 1  # Skip to tool result message
                    tool_results = convert_claude_tool_results(next_msg)
                    openai_messages.extend(tool_results)
                    # Mid-turn steer: a tool_result turn can also carry text
                    # blocks (the CLI sends "[Request interrupted by user]"
                    # plus the new instruction typed while tools ran). Emit
                    # them as a user turn AFTER the tool messages so every
                    # assistant tool_call stays paired with its result, but
                    # the steer instruction still reaches the model.
                    steer = convert_claude_user_message(next_msg)
                    steer_content = steer.get("content")
                    if isinstance(steer_content, str):
                        has_steer = bool(steer_content.strip())
                    else:
                        has_steer = bool(steer_content)
                    if has_steer:
                        openai_messages.append(steer)

        i += 1

    # Free-tier gate: the system prompt must carry a populated <env> block
    # (genuine CLI shape); without it the gateway answers 429.
    bridge_spec_list = bridge_specs(claude_request.tools, fmt="claude") if gate_enabled else []
    direct_tool_list = (
        direct_client_tools(claude_request.tools, fmt="claude") if gate_enabled else []
    )
    if gate_enabled:
        ensure_gate_env_in_messages(openai_messages)
        # The gateway strips caller tool definitions beyond the manifest, so
        # advertise them via the bash bridge prompt instead (appended last so
        # it overrides the injected genuine CLI prompt's tool steering).
        append_bridge_instructions(
            openai_messages, bridge_spec_list, direct_tool_list
        )

    # Build OpenAI request
    openai_request = {
        "model": openai_model,
        "messages": openai_messages,
        "max_tokens": min(
            max(claude_request.max_tokens, config.min_tokens_limit),
            config.max_tokens_limit,
        ),
        "temperature": claude_request.temperature,
        "stream": claude_request.stream,
    }
    logger.debug(
        f"Converted Claude request to OpenAI format: {json.dumps(openai_request, indent=2, ensure_ascii=False)}"
    )
    # Add optional parameters
    if claude_request.stop_sequences:
        openai_request["stop"] = claude_request.stop_sequences
    if claude_request.top_p is not None:
        openai_request["top_p"] = claude_request.top_p

    # Map Claude thinking config to DeepSeek reasoning effort
    if claude_request.thinking and claude_request.thinking.type == "enabled":
        budget = claude_request.thinking.budget_tokens or 0
        if budget >= 8192:
            openai_request["reasoning_effort"] = "max"
        else:
            openai_request["reasoning_effort"] = "high"
        openai_request["extra_body"] = {"thinking": {"type": "enabled"}}

    # Convert tools
    openai_tools: List[Dict[str, Any]] = []
    if claude_request.tools:
        for tool in claude_request.tools:
            if tool.name and tool.name.strip():
                openai_tools.append(
                    {
                        "type": Constants.TOOL_FUNCTION,
                        Constants.TOOL_FUNCTION: {
                            # Upstream rejects `name` > 64 chars: alias it
                            # and map back on the response path.
                            "name": to_upstream_name(tool.name),
                            "description": tool.description or "",
                            "parameters": tool.input_schema,
                        },
                    }
                )
    if openai_tools or gate_enabled:
        # Free-tier gate (OpenCode free models): EVERY /chat/completions
        # request must declare the exact genuine CLI tool manifest (names
        # and schemas) — tool-less turns and foreign/partial tool sets are
        # rejected. Caller tools are dropped on the gate path (advertised via
        # the bash bridge prompt above); the response path translates
        # manifest arguments and decodes bridge calls back to the caller.
        openai_request["tools"] = chat_format_gate_tools(
            openai_tools, enabled=gate_enabled
        )

    # Convert tool choice
    if claude_request.tool_choice:
        choice_type = claude_request.tool_choice.get("type")
        if choice_type == "auto":
            openai_request["tool_choice"] = "auto"
        elif choice_type == "any":
            openai_request["tool_choice"] = "auto"
        elif choice_type == "tool" and "name" in claude_request.tool_choice:
            chosen_name = claude_request.tool_choice["name"]
            if gate_enabled:
                # Named choices must reference the declared manifest; bridged
                # caller tools cannot be forced directly, so fall back to auto.
                if is_manifest_tool_name(chosen_name):
                    openai_request["tool_choice"] = {
                        "type": Constants.TOOL_FUNCTION,
                        Constants.TOOL_FUNCTION: {"name": chosen_name.lower()},
                    }
                else:
                    openai_request["tool_choice"] = "auto"
            else:
                openai_request["tool_choice"] = {
                    "type": Constants.TOOL_FUNCTION,
                    Constants.TOOL_FUNCTION: {
                        "name": to_upstream_name(chosen_name)
                    },
                }
        else:
            openai_request["tool_choice"] = "auto"

    return openai_request


def convert_claude_user_message(msg: ClaudeMessage) -> Dict[str, Any]:
    """Convert Claude user message to OpenAI format."""
    if msg.content is None:
        return {"role": Constants.ROLE_USER, "content": ""}
    
    if isinstance(msg.content, str):
        return {"role": Constants.ROLE_USER, "content": msg.content}

    # Handle multimodal content
    openai_content = []
    for block in msg.content:
        if block.type == Constants.CONTENT_TEXT:
            openai_content.append({"type": "text", "text": block.text})
        elif block.type == Constants.CONTENT_IMAGE:
            # Convert Claude image format to OpenAI format
            if (
                isinstance(block.source, dict)
                and block.source.get("type") == "base64"
                and "media_type" in block.source
                and "data" in block.source
            ):
                openai_content.append(
                    {
                        "type": "image_url",
                        "image_url": {
                            "url": f"data:{block.source['media_type']};base64,{block.source['data']}"
                        },
                    }
                )

    # tool_result blocks are ignored here: they are emitted as role=tool
    # messages by convert_claude_tool_results, and callers that pass a
    # mixed tool_result+text turn (mid-turn steer) get only the remaining
    # user content back.
    if openai_content and all(part["type"] == "text" for part in openai_content):
        return {
            "role": Constants.ROLE_USER,
            "content": "\n".join(part["text"] for part in openai_content),
        }
    elif not openai_content:
        # Nothing convertible (e.g. a message carrying only deferred-tool
        # tool_reference/tool_addition blocks). Emit an empty user turn
        # rather than an empty content list, which some upstreams reject.
        return {"role": Constants.ROLE_USER, "content": ""}
    else:
        return {"role": Constants.ROLE_USER, "content": openai_content}


def convert_claude_assistant_message(
    msg: ClaudeMessage,
    include_reasoning: bool = False,
    gate_enabled: bool = False,
) -> Dict[str, Any]:
    """Convert Claude assistant message to OpenAI format.

    DeepSeek thinking mode requires the previous turn's ``reasoning_content``
    to be replayed whenever the request carries tools. Claude Code echoes the
    proxy-emitted thinking block in history, so map it back to the upstream
    field. Assistant turns without a thinking block get an explicit empty
    ``reasoning_content`` (the strict upstream rejects a missing field once a
    tool-calling thinking session is in progress).
    """
    text_parts = []
    tool_calls = []
    reasoning_parts = []

    def _finish(message: Dict[str, Any]) -> Dict[str, Any]:
        if include_reasoning:
            message["reasoning_content"] = "\n".join(reasoning_parts)
        return message

    if msg.content is None:
        return _finish({"role": Constants.ROLE_ASSISTANT, "content": None})

    if isinstance(msg.content, str):
        return _finish({"role": Constants.ROLE_ASSISTANT, "content": msg.content})

    for block in msg.content:
        block_type = getattr(block, "type", None)
        if block_type == Constants.CONTENT_TEXT:
            text_parts.append(block.text)
        elif block_type == Constants.CONTENT_TOOL_USE:
            # History replay: prior client-hard tool calls must be replayed
            # through the bridge so the upstream sees only manifest tools.
            upstream_name, arguments_json = encode_history_tool_call(
                block.name, block.input, gate_enabled
            )
            tool_calls.append(
                {
                    "id": block.id,
                    "type": Constants.TOOL_FUNCTION,
                    Constants.TOOL_FUNCTION: {
                        "name": upstream_name,
                        "arguments": arguments_json,
                    },
                }
            )
        elif block_type == Constants.CONTENT_THINKING and include_reasoning:
            reasoning = getattr(block, "thinking", "") or ""
            if reasoning:
                reasoning_parts.append(str(reasoning))

    openai_message = {"role": Constants.ROLE_ASSISTANT}

    # Set content
    if text_parts:
        openai_message["content"] = "".join(text_parts)
    else:
        openai_message["content"] = None

    # Set tool calls
    if tool_calls:
        openai_message["tool_calls"] = tool_calls

    return _finish(openai_message)


def convert_claude_tool_results(msg: ClaudeMessage) -> List[Dict[str, Any]]:
    """Convert Claude tool results to OpenAI format."""
    tool_messages = []

    if isinstance(msg.content, list):
        for block in msg.content:
            if block.type == Constants.CONTENT_TOOL_RESULT:
                content = parse_tool_result_content(block.content)
                tool_messages.append(
                    {
                        "role": Constants.ROLE_TOOL,
                        "tool_call_id": block.tool_use_id,
                        "content": content,
                    }
                )

    return tool_messages


def parse_tool_result_content(content):
    """Parse and normalize tool result content into a string format."""
    if content is None:
        return "No content provided"

    if isinstance(content, str):
        return content

    if isinstance(content, list):
        result_parts = []
        for item in content:
            if isinstance(item, dict) and item.get("type") in (
                Constants.CONTENT_TOOL_REFERENCE,
                Constants.CONTENT_TOOL_ADDITION,
            ):
                # Deferred-tool discovery marker, not payload for the model.
                continue
            if isinstance(item, dict) and item.get("type") == Constants.CONTENT_TEXT:
                result_parts.append(item.get("text", ""))
            elif isinstance(item, str):
                result_parts.append(item)
            elif isinstance(item, dict):
                if "text" in item:
                    result_parts.append(item.get("text", ""))
                else:
                    try:
                        result_parts.append(json.dumps(item, ensure_ascii=False))
                    except:
                        result_parts.append(str(item))
        return "\n".join(result_parts).strip()

    if isinstance(content, dict):
        if content.get("type") in (
            Constants.CONTENT_TOOL_REFERENCE,
            Constants.CONTENT_TOOL_ADDITION,
        ):
            return ""
        if content.get("type") == Constants.CONTENT_TEXT:
            return content.get("text", "")
        try:
            return json.dumps(content, ensure_ascii=False)
        except:
            return str(content)

    try:
        return str(content)
    except:
        return "Unparseable content"
