from pydantic import BaseModel, ConfigDict, Field
from typing import List, Dict, Any, Optional, Union, Literal

class ClaudeCacheControl(BaseModel):
    """P5: prompt-cache breakpoint. ttl "1h" needs extended-cache-ttl beta."""
    type: Literal["ephemeral"] = "ephemeral"
    ttl: Optional[str] = None

class ClaudeContentBlockText(BaseModel):
    type: Literal["text"]
    text: str
    cache_control: Optional[ClaudeCacheControl] = None

class ClaudeContentBlockImage(BaseModel):
    type: Literal["image"]
    source: Dict[str, Any]
    cache_control: Optional[ClaudeCacheControl] = None

class ClaudeContentBlockToolUse(BaseModel):
    type: Literal["tool_use"]
    id: str
    name: str
    input: Dict[str, Any]
    cache_control: Optional[ClaudeCacheControl] = None

class ClaudeContentBlockToolResult(BaseModel):
    type: Literal["tool_result"]
    tool_use_id: str
    content: Union[str, List[Dict[str, Any]], Dict[str, Any]]
    cache_control: Optional[ClaudeCacheControl] = None

class ClaudeContentBlockThinking(BaseModel):
    """Thinking block echoed back in history (incl. proxy-emitted ones,
    which carry an empty signature). The chat converter replays the text as
    upstream ``reasoning_content`` when the upstream needs reasoning replay."""
    type: Literal["thinking"]
    thinking: str = ""
    signature: Optional[str] = None

class ClaudeContentBlockRedactedThinking(BaseModel):
    type: Literal["redacted_thinking"]
    data: str = ""
    cache_control: Optional[ClaudeCacheControl] = None

class ClaudeContentBlockToolReference(BaseModel):
    """Deferred-tool reference emitted by Claude Code's tool search (ToolSearch).

    Appears inline in a message's content array and inside ``tool_result``
    content once the client discovers a deferred tool. The upstream
    (OpenAI-compatible) model has no deferred loading — the proxy declares
    every tool up front — so these references are ignored by the converters.
    """
    type: Literal["tool_reference"]
    # Top-level block uses ``tool_name``; the nested ``tool_addition`` form
    # uses ``name``. Accept either so both shapes validate.
    tool_name: Optional[str] = None
    name: Optional[str] = None
    cache_control: Optional[ClaudeCacheControl] = None

class ClaudeContentBlockToolAddition(BaseModel):
    """Mid-conversation ``system`` block announcing a newly loaded tool.

    Shape: ``{"type": "tool_addition", "tool": {"type": "tool_reference",
    "name": "..."}}``. Ignored during conversion; the tool is already
    declared in the request's ``tools``.
    """
    type: Literal["tool_addition"]
    tool: Dict[str, Any]
    cache_control: Optional[ClaudeCacheControl] = None

class ClaudeContentBlockUnknown(BaseModel):
    """Catch-all for content block types this bridge does not model yet.

    Claude Code ships new block types faster than the proxy is updated; a
    strict union turns each one into a hard 422 that poisons the whole
    conversation (seen with the deferred-tools ``tool_addition`` blocks).
    Accepting unknown blocks and ignoring them in the converters keeps
    existing sessions resumable. Placed last in the content union so the
    specific block models still win the smart-union match.
    """
    model_config = ConfigDict(extra="allow")
    type: str

class ClaudeSystemContent(BaseModel):
    type: Literal["text"]
    text: str
    cache_control: Optional[ClaudeCacheControl] = None

class ClaudeMessage(BaseModel):
    role: Literal["user", "assistant", "system"]
    content: Union[str, List[Union[ClaudeContentBlockText, ClaudeContentBlockImage, ClaudeContentBlockToolUse, ClaudeContentBlockToolResult, ClaudeContentBlockThinking, ClaudeContentBlockRedactedThinking, ClaudeContentBlockToolReference, ClaudeContentBlockToolAddition, ClaudeContentBlockUnknown]]]

class ClaudeTool(BaseModel):
    name: str
    description: Optional[str] = None
    input_schema: Dict[str, Any]
    cache_control: Optional[ClaudeCacheControl] = None

class ClaudeThinkingConfig(BaseModel):
    type: str = "enabled"
    budget_tokens: Optional[int] = None

class ClaudeMessagesRequest(BaseModel):
    model: str
    max_tokens: int
    messages: List[ClaudeMessage]
    system: Optional[Union[str, List[ClaudeSystemContent]]] = None
    stop_sequences: Optional[List[str]] = None
    stream: Optional[bool] = False
    temperature: Optional[float] = 1.0
    top_p: Optional[float] = None
    top_k: Optional[int] = None
    metadata: Optional[Dict[str, Any]] = None
    tools: Optional[List[ClaudeTool]] = None
    tool_choice: Optional[Dict[str, Any]] = None
    thinking: Optional[ClaudeThinkingConfig] = None

class ClaudeTokenCountRequest(BaseModel):
    model: str
    messages: List[ClaudeMessage]
    system: Optional[Union[str, List[ClaudeSystemContent]]] = None
    tools: Optional[List[ClaudeTool]] = None
    thinking: Optional[ClaudeThinkingConfig] = None
    tool_choice: Optional[Dict[str, Any]] = None
