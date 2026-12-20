"""Upstream-safe tool name aliasing.

Claude Code (and MCP) tool names routinely exceed the 64-char `name` limit
enforced by OpenAI-compatible upstreams (chat completions `function.name`
and Responses `function.name` both reject longer values with
`invalid_request_error`: "`name` must be at most 64 characters").

This module maps over-long (or charset-invalid) tool names to short,
deterministic upstream aliases on the request path and maps them back to
the original Claude-side names on the response path, so tool_use blocks
keep working end to end.

Alias scheme: `<sanitized-stem>_<8-hex-sha1>` truncated to 64 chars total.
Valid names pass through untouched (no registry entry needed).
"""

import hashlib
import json
import logging
import re
import shlex
import threading

logger = logging.getLogger(__name__)

MAX_TOOL_NAME_LEN = 64
_HASH_LEN = 8
_VALID_NAME = re.compile(r"^[a-zA-Z0-9_-]{1,64}$")
_INVALID_CHARS = re.compile(r"[^a-zA-Z0-9_-]")

_registry: dict = {}
_lock = threading.Lock()

# Canonical Claude-side names for the lowercase builtins in the genuine
# OpenCode CLI manifest (src/core/cli_identity.py GENUINE_CLI_TOOLS).
# The free-tier gate requires that manifest upstream, but when the model
# echoes a manifest name (e.g. `grep`) in a function_call instead of the
# caller's PascalCase tool (e.g. `Grep`), Claude Code rejects it with
# "No such tool available". Normalize on the response path only; the
# request path keeps passing names through untouched.
_CANONICAL_NAMES = {
    "bash": "Bash",
    "read": "Read",
    "edit": "Edit",
    "write": "Write",
    "glob": "Glob",
    "grep": "Grep",
    "todowrite": "TodoWrite",
    "task": "Task",
    "skill": "Skill",
    "webfetch": "WebFetch",
    "websearch": "WebSearch",
}


def to_upstream_name(name: str) -> str:
    """Return an upstream-safe alias for a Claude-side tool name.

    Names already valid for the upstream wire format are returned as-is.
    Anything else gets a deterministic alias, registered for the reverse
    lookup on the response path.
    """
    if not name:
        return name
    if _VALID_NAME.match(name):
        return name
    stem = _INVALID_CHARS.sub("_", name).strip("_") or "tool"
    digest = hashlib.sha1(name.encode("utf-8")).hexdigest()[:_HASH_LEN]
    room = MAX_TOOL_NAME_LEN - _HASH_LEN - 1
    alias = f"{stem[:room]}_{digest}"
    logger.debug("Aliasing over-long tool name %r -> %r", name, alias)
    with _lock:
        existing = _registry.get(alias)
        if existing is not None and existing != name:
            # Practically impossible (sha1 collision on distinct stems that
            # also truncate identically), but never silently misroute a call.
            logger.error(
                "Tool name alias collision: %r and %r both map to %r; "
                "keeping first mapping",
                existing,
                name,
                alias,
            )
            return alias
        _registry[alias] = name
    return alias


def from_upstream_name(name: str) -> str:
    """Map an upstream alias back to the original Claude-side tool name.

    Falls back to the canonical-name map: a lowercase manifest builtin
    echoed by the model (e.g. `grep`) becomes its Claude-side form
    (e.g. `Grep`). Unknown names pass through untouched.
    """
    if not name:
        return name
    with _lock:
        if name in _registry:
            return _registry[name]
    return _CANONICAL_NAMES.get(name, name)


def registered_aliases() -> dict:
    """Snapshot of the alias -> original registry (introspection/tests)."""
    with _lock:
        return dict(_registry)


# The gate requires the exact genuine manifest tool schemas (caller-schema
# overrides are rejected with 429). The manifest's argument names differ
# from Claude Code's native tool schemas for a few builtins, so translate
# on the response path where the manifest name is mapped back.
_ARG_TRANSLATED_TOOLS = frozenset({"bash", "edit", "read", "write", "skill", "grep"})

_EDIT_ARG_MAP = {
    "filePath": "file_path",
    "oldString": "old_string",
    "newString": "new_string",
    "replaceAll": "replace_all",
}


def tool_needs_arg_translation(name: str) -> bool:
    return (name or "").lower() in _ARG_TRANSLATED_TOOLS


def translate_tool_arguments(name: str, arguments):
    """Translate manifest-schema tool arguments to the Claude-side schema."""
    if not isinstance(arguments, dict):
        return arguments
    key = (name or "").lower()
    out = dict(arguments)
    if key in ("read", "write"):
        if "filePath" in out:
            out["file_path"] = out.pop("filePath")
    elif key == "edit":
        for old, new in _EDIT_ARG_MAP.items():
            if old in out:
                out[new] = out.pop(old)
    elif key == "skill":
        if "name" in out:
            out["skill"] = out.pop("name")
    elif key == "grep":
        if "include" in out:
            out["glob"] = out.pop("include")
    elif key == "bash":
        if "workdir" in out:
            workdir = out.pop("workdir")
            command = out.get("command", "")
            if workdir:
                out["command"] = f"cd {shlex.quote(str(workdir))} && {command}"
    return out


def translate_tool_arguments_json(name: str, raw: str) -> str:
    """JSON-string variant of translate_tool_arguments for stream buffering."""
    if not raw or not tool_needs_arg_translation(name):
        return raw
    try:
        parsed = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return raw
    return json.dumps(translate_tool_arguments(name, parsed))
