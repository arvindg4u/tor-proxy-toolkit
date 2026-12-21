from fastapi import APIRouter, HTTPException, Request, Header, Depends
from fastapi.responses import JSONResponse, Response, StreamingResponse
from datetime import datetime
import asyncio
import json
import os
import time
import uuid
from typing import Optional

from src.core.config import config
from src.core.guards import body_too_large, sanitize_passthrough_path, scrub_api_keys
from src.core.http_client import get_shared_client, get_stream_timeout
from src.core.logging import logger
from src.core.client import OpenAIClient
from src.core.responses_client import ResponsesClient
from src.core.stats import stats
from src.api.dashboard import dashboard_response
from src.models.claude import ClaudeMessagesRequest, ClaudeTokenCountRequest
from src.conversion.request_converter import convert_claude_to_openai
from src.conversion.request_responses import convert_claude_to_responses
from src.conversion.response_converter import (
    convert_openai_to_claude_response,
    convert_openai_streaming_to_claude_with_cancellation,
)
from src.conversion.response_responses import (
    _split_event,
    convert_responses_to_claude_response,
    convert_responses_streaming_to_claude_with_cancellation,
)
from src.core.model_manager import model_manager
from src.core.tool_bridge import (
    allowed_name_map,
    append_bridge_instructions,
    bridge_specs,
    bridge_tool_call_payload,
    direct_client_tools,
    rewrite_chat_completion_tool_calls,
    rewrite_openai_tool_calls_for_gate,
)
from src.core.retry import (
    TransientUpstreamError,
    find_sse_error_text,
    find_transient_payload,
)

router = APIRouter()

# Max request bodies (Content-Length guard; chunked bodies bypass the check
# but this is a localhost proxy — the guard stops trivial OOMs).
MAX_MESSAGES_BODY_BYTES = 20_000_000
MAX_PASSTHROUGH_BODY_BYTES = 20_000_000
MAX_COUNT_TOKENS_BODY_BYTES = 1_000_000

# Get custom headers from config, layered over the OpenCode identity
# headers (session/UA) that ZEN's free tier requires.
custom_headers = {**config.get_upstream_headers(), **config.get_custom_headers()}

openai_client = OpenAIClient(
    config.openai_api_key,
    config.openai_base_url,
    config.request_timeout,
    api_version=config.azure_api_version,
    custom_headers=custom_headers,
)

responses_client = ResponsesClient(
    config.openai_api_key,
    config.openai_base_url,
    config.request_timeout,
    user_agent=config.upstream_user_agent,
    custom_headers=custom_headers,
    retry_budget_secs=config.responses_retry_budget_secs,
)

async def validate_api_key(x_api_key: Optional[str] = Header(None), authorization: Optional[str] = Header(None)):
    """Validate the client's API key from either x-api-key header or Authorization header."""
    client_api_key = None
    
    # Extract API key from headers
    if x_api_key:
        client_api_key = x_api_key
    elif authorization and authorization.startswith("Bearer "):
        client_api_key = authorization[len("Bearer "):]
    
    # Skip validation if ANTHROPIC_API_KEY is not set in the environment
    if not config.anthropic_api_key:
        return
        
    # Validate the client API key
    if not client_api_key or not config.validate_client_api_key(client_api_key):
        logger.warning(f"Invalid API key provided by client")
        raise HTTPException(
            status_code=401,
            detail="Invalid API key. Please provide a valid Anthropic API key."
        )

@router.post("/v1/messages")
async def create_message(request: ClaudeMessagesRequest, http_request: Request, _: None = Depends(validate_api_key)):
    t0 = time.monotonic()
    if body_too_large(http_request.headers, MAX_MESSAGES_BODY_BYTES):
        raise HTTPException(status_code=413, detail="Request body too large")
    try:
        logger.debug(
            f"Processing Claude request: model={request.model}, stream={request.stream}"
        )

        # Generate unique request ID for cancellation tracking
        request_id = str(uuid.uuid4())

        # Responses wire path (for responses-only upstreams such as Muse
        # Spark on OpenCode ZEN): Claude -> Responses -> Claude.
        if config.upstream_wire_api == "responses":
            return await _handle_responses_message(
                request, http_request, request_id, t0
            )

        # Convert Claude request to OpenAI format
        openai_request = convert_claude_to_openai(request, model_manager)
        stats.note_model(openai_request.get("model"))

        # Check if client disconnected before processing
        if await http_request.is_disconnected():
            raise HTTPException(status_code=499, detail="Client disconnected")

        if request.stream:
            # Optimistic start (mirrors the responses path): headers go out
            # immediately; upstream errors surface as SSE error events in the
            # converter. (create_chat_completion_stream is a lazy async
            # generator, so there is nothing to prime here.)
            openai_stream = openai_client.create_chat_completion_stream(
                openai_request, request_id
            )
            stats.record(
                "/v1/messages",
                status=200,
                latency=time.monotonic() - t0,  # accepted; tokens not counted for streams
            )
            return StreamingResponse(
                convert_openai_streaming_to_claude_with_cancellation(
                    openai_stream,
                    request,
                    logger,
                    http_request,
                    openai_client,
                    request_id,
                ),
                media_type="text/event-stream",
                headers={
                    "Cache-Control": "no-cache",
                    "Connection": "keep-alive",
                    "X-Accel-Buffering": "no",
                },
            )
        else:
            # Non-streaming response. OpenCode's free tier rejects
            # stream:false upstream (same as the Responses path), so on the
            # gate path we stream upstream and assemble the ChatCompletion
            # before converting.
            if "opencode.ai" in (config.openai_base_url or "").lower():
                openai_response = await _collect_streamed_chat_response(
                    openai_client, openai_request, request_id, http_request
                )
            else:
                openai_response = await openai_client.create_chat_completion(
                    openai_request, request_id
                )
            claude_response = convert_openai_to_claude_response(
                openai_response, request
            )
            usage = openai_response.get("usage") if isinstance(openai_response, dict) else None
            stats.record(
                "/v1/messages",
                status=200,
                latency=time.monotonic() - t0,
                usage=usage,
            )
            return claude_response
    except HTTPException as e:
        stats.record("/v1/messages", status=e.status_code, latency=time.monotonic() - t0)
        raise
    except Exception as e:
        import traceback

        logger.error(f"Unexpected error processing request: {e}")
        logger.error(traceback.format_exc())
        stats.record("/v1/messages", status=500, latency=time.monotonic() - t0)
        error_message = openai_client.classify_openai_error(str(e))
        raise HTTPException(status_code=500, detail=error_message)


async def _handle_responses_message(request: ClaudeMessagesRequest, http_request: Request, request_id: str, t0: float):
    """Serve /v1/messages via the Responses API upstream."""

    # Convert Claude request to Responses format
    responses_request = convert_claude_to_responses(request, model_manager)
    stats.note_model(responses_request.get("model"))

    # Free-tier gate rejects stream:false upstream (FreeTierError) even when
    # everything else matches, so always stream upstream. Non-streaming
    # clients get a de-streamed single response below.
    responses_request["stream"] = True

    # Check if client disconnected before processing
    if await http_request.is_disconnected():
        raise HTTPException(status_code=499, detail="Client disconnected")

    if request.stream:
        # Phase 2 optimistic start: return StreamingResponse immediately so
        # headers reach the client in milliseconds. The upstream POST runs
        # lazily inside the converter's pump task; an upstream rejection
        # after headers maps to an SSE error event there (same classified
        # message the pre-header JSON path used to return).
        responses_stream = responses_client.create_response_stream(
            responses_request, request_id
        )
        logger.debug("Stream %s headers out, upstream priming concurrently", request_id)
        stats.record("/v1/messages", status=200, latency=time.monotonic() - t0)
        return StreamingResponse(
            convert_responses_streaming_to_claude_with_cancellation(
                responses_stream,
                request,
                logger,
                http_request,
                responses_client,
                request_id,
            ),
                media_type="text/event-stream",
                headers={
                    "Cache-Control": "no-cache",
                    "Connection": "keep-alive",
                    "X-Accel-Buffering": "no",
                },
            )
    else:
        # Non-streaming client: stream upstream (gate requirement), then
        # accumulate the SSE events into one Responses object and convert.
        responses_object = await _collect_streamed_response(
            responses_client, responses_request, request_id, http_request
        )
        usage = responses_object.get("usage") if isinstance(responses_object, dict) else None
        stats.record("/v1/messages", status=200, latency=time.monotonic() - t0, usage=usage)
        return convert_responses_to_claude_response(responses_object, request)


async def _collect_streamed_response(
    responses_client, payload: dict, request_id: str, http_request: Request
) -> dict:
    """Stream a Responses request upstream and accumulate one response object.

    Used for non-streaming clients: the free-tier gate rejects ``stream:false``
    upstream, so we always stream and assemble the result here. Prefers the
    authoritative ``response.completed`` payload; falls back to assembling
    from deltas when the stream ends without one.
    """
    text_parts: list = []
    thinking_parts: list = []
    func_calls: dict = {}
    func_order: list = []
    usage: dict = {}
    status = "completed"
    resp_id: str | None = None
    gen = responses_client.create_response_stream(payload, request_id)
    try:
        async for raw_event in gen:
            if await http_request.is_disconnected():
                responses_client.cancel_request(request_id)
                raise HTTPException(status_code=499, detail="Client disconnected")
            event_type, data = _split_event(raw_event)
            if data is None:
                continue
            if event_type == "response.output_text.delta":
                if data.get("delta"):
                    text_parts.append(data["delta"])
            elif event_type == "response.reasoning_summary_text.delta":
                if data.get("delta"):
                    thinking_parts.append(data["delta"])
            elif event_type == "response.output_item.added":
                item = data.get("item", {}) or {}
                if item.get("type") == "function_call":
                    iid = item.get("id") or item.get("call_id") or f"fc_{uuid.uuid4().hex[:12]}"
                    if iid not in func_calls:
                        func_calls[iid] = {
                            "id": item.get("call_id") or item.get("id") or iid,
                            "name": item.get("name", ""),
                            "args": item.get("arguments") or "",
                        }
                        func_order.append(iid)
                    elif item.get("arguments"):
                        func_calls[iid]["args"] = item["arguments"]
            elif event_type == "response.function_call_arguments.delta":
                iid = data.get("item_id", "")
                frag = data.get("delta", "")
                if iid and frag:
                    entry = func_calls.setdefault(
                        iid, {"id": iid, "name": "", "args": ""}
                    )
                    if iid not in func_order:
                        func_order.append(iid)
                    entry["args"] += frag
            elif event_type in (
                "response.function_call_arguments.done",
                "response.output_item.done",
            ):
                item = data.get("item") if event_type == "response.output_item.done" else None
                if isinstance(item, dict) and item.get("type") == "function_call":
                    iid = item.get("id") or item.get("call_id", "")
                    entry = func_calls.get(iid)
                    if entry is not None and item.get("arguments"):
                        entry["args"] = item["arguments"]
                elif event_type == "response.function_call_arguments.done":
                    iid = data.get("item_id", "")
                    entry = func_calls.get(iid)
                    if entry is not None and data.get("arguments"):
                        entry["args"] = data["arguments"]
            elif event_type == "response.completed":
                response = data.get("response", {}) or {}
                # Authoritative full object: use it directly.
                return response
            elif event_type == "response.failed":
                raise HTTPException(
                    status_code=500, detail="Upstream response failed"
                )
    finally:
        aclose = getattr(gen, "aclose", None)
        if aclose is not None:
            try:
                await aclose()
            except Exception:
                pass
    output: list = []
    if thinking_parts:
        output.append(
            {
                "type": "reasoning",
                "summary": [{"type": "summary_text", "text": "".join(thinking_parts)}],
            }
        )
    if text_parts:
        output.append(
            {
                "type": "message",
                "content": [{"type": "output_text", "text": "".join(text_parts)}],
            }
        )
    for iid in func_order:
        entry = func_calls[iid]
        output.append(
            {
                "type": "function_call",
                "id": entry["id"],
                "call_id": entry["id"],
                "name": entry["name"],
                "arguments": entry["args"],
            }
        )
    return {
        "id": resp_id or f"resp_{uuid.uuid4().hex[:12]}",
        "output": output,
        "usage": usage,
        "status": status,
    }


async def _collect_streamed_chat_response(
    openai_client, payload: dict, request_id: str, http_request: Request
) -> dict:
    """Stream a chat-completions request upstream and assemble one ChatCompletion dict.

    Used for non-streaming clients on OpenCode's free tier: the gate rejects
    ``stream:false`` upstream, so we always stream and assemble the result
    here (mirror of _collect_streamed_response for the chat wire API).
    """
    from src.conversion.response_converter import _parse_chat_item

    content_parts: list = []
    reasoning_parts: list = []
    tool_calls: dict = {}  # index -> accumulating entry
    usage: dict = {}
    response_id: str | None = None
    model: str | None = None
    finish_reason = None
    gen = openai_client.create_chat_completion_stream(payload, request_id)
    try:
        async for raw_item in gen:
            if await http_request.is_disconnected():
                openai_client.cancel_request(request_id)
                raise HTTPException(status_code=499, detail="Client disconnected")
            kind, chunk = _parse_chat_item(raw_item)
            if kind == "done":
                break
            if kind != "chunk" or not chunk:
                # "ping" (keepalive tick) and "ignore" carry no payload.
                continue
            if chunk.get("id"):
                response_id = chunk["id"]
            if chunk.get("model"):
                model = chunk["model"]
            if chunk.get("usage"):
                usage = chunk["usage"]
            for choice in chunk.get("choices", []) or []:
                if choice.get("finish_reason"):
                    finish_reason = choice["finish_reason"]
                delta = choice.get("delta") or {}
                if delta.get("content"):
                    content_parts.append(delta["content"])
                reasoning = (
                    delta.get("reasoning_content") or delta.get("reasoning")
                )
                if reasoning:
                    reasoning_parts.append(reasoning)
                for tc in delta.get("tool_calls") or []:
                    try:
                        pos = int(tc.get("index") or 0)
                    except (TypeError, ValueError):
                        pos = 0
                    entry = tool_calls.get(pos)
                    if entry is None:
                        entry = {
                            "id": tc.get("id") or f"tool_{uuid.uuid4().hex[:12]}",
                            "type": "function",
                            "function": {"name": "", "arguments": ""},
                        }
                        tool_calls[pos] = entry
                    if tc.get("id"):
                        entry["id"] = tc["id"]
                    fn = tc.get("function") or {}
                    if fn.get("name"):
                        entry["function"]["name"] += fn["name"]
                    if fn.get("arguments"):
                        entry["function"]["arguments"] += fn["arguments"]
    finally:
        aclose = getattr(gen, "aclose", None)
        if aclose is not None:
            try:
                await aclose()
            except Exception:
                pass
    message: dict = {"role": "assistant"}
    if reasoning_parts:
        message["reasoning_content"] = "".join(reasoning_parts)
    message["content"] = "".join(content_parts) if content_parts else None
    ordered = [tool_calls[i] for i in sorted(tool_calls)]
    if ordered:
        message["tool_calls"] = ordered
    return {
        "id": response_id or f"chatcmpl-assembled-{uuid.uuid4().hex[:12]}",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": model or payload.get("model", ""),
        "choices": [
            {
                "index": 0,
                "message": message,
                "finish_reason": finish_reason or "stop",
            }
        ],
        "usage": usage,
    }


@router.post("/v1/messages/count_tokens")
async def count_tokens(request: ClaudeTokenCountRequest, http_request: Request, _: None = Depends(validate_api_key)):
    if body_too_large(http_request.headers, MAX_COUNT_TOKENS_BODY_BYTES):
        raise HTTPException(status_code=413, detail="Request body too large")
    try:
        # Accurate estimator (text extraction + images + thinking budget +
        # tiktoken when installed, heuristic otherwise).
        from src.core.tokens import estimate_input_tokens

        estimated_tokens = estimate_input_tokens(
            model=getattr(request, "model", None),
            system=request.system,
            messages=request.messages,
            tools=request.tools,
            thinking=request.thinking,
        )

        return {"input_tokens": estimated_tokens}

    except Exception as e:
        logger.error(f"Error counting tokens: {e}")
        raise HTTPException(status_code=500, detail="Internal error")


@router.get("/health")
async def health_check():
    """Health check endpoint"""
    return {
        "status": "healthy",
        "timestamp": datetime.now().isoformat(),
        "openai_api_configured": bool(config.openai_api_key),
        "api_key_valid": config.validate_api_key(),
        "client_api_key_validation": bool(config.anthropic_api_key),
    }


@router.get("/test-connection")
async def test_connection(_: None = Depends(validate_api_key)):
    """Test API connectivity to OpenAI"""
    try:
        # Simple test request to verify API connectivity
        test_response = await openai_client.create_chat_completion(
            {
                "model": config.small_model,
                "messages": [{"role": "user", "content": "Hello"}],
                "max_tokens": 5,
            }
        )

        return {
            "status": "success",
            "message": "Successfully connected to OpenAI API",
            "model_used": config.small_model,
            "timestamp": datetime.now().isoformat(),
            "response_id": test_response.get("id", "unknown"),
        }

    except Exception as e:
        logger.error(f"API connectivity test failed: {e}")
        return JSONResponse(
            status_code=503,
            content={
                "status": "failed",
                "error_type": "API Error",
                "message": str(e),
                "timestamp": datetime.now().isoformat(),
                "suggestions": [
                    "Check your OPENAI_API_KEY is valid",
                    "Verify your API key has the necessary permissions",
                    "Check if you have reached rate limits",
                ],
            },
        )


@router.post("/v1/responses")
@router.post("/v1/responses/{path:path}")
async def passthrough_responses(
    request: Request, path: str = "", _: None = Depends(validate_api_key)
):
    """Passthrough for OpenAI Responses API (/v1/responses/*)"""
    if body_too_large(request.headers, MAX_PASSTHROUGH_BODY_BYTES):
        raise HTTPException(status_code=413, detail="Request body too large")
    try:
        safe_path = sanitize_passthrough_path(path)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid path")
    body = await request.body()
    url = f"{config.openai_base_url}/responses"
    if safe_path:
        url += f"/{safe_path}"

    headers = {
        "Authorization": f"Bearer {config.openai_api_key}",
        "Content-Type": "application/json",
        **config.get_upstream_headers(),
    }
    # Forward query params
    params = dict(request.query_params)

    is_stream = False
    try:
        import json
        payload = json.loads(body)
        is_stream = bool(payload.get("stream", False))
    except Exception:
        payload = {}

    if is_stream:
        stats.record(
            "/v1/responses",
            status=200,
            model=payload.get("model") if isinstance(payload, dict) else None,
        )
        return StreamingResponse(
            _passthrough_stream_gen(request, url, body, headers, params),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )
    else:
        try:
            resp = await _post_upstream_with_retry(
                url, body, headers, params, "/v1/responses", payload
            )
            try:
                data = resp.json()
            except Exception:
                data = {
                    "error": {
                        "type": "api_error",
                        "message": scrub_api_keys(resp.text[:2000]),
                    }
                }
            return JSONResponse(status_code=resp.status_code, content=data)
        except HTTPException:
            raise
        except Exception as e:
            logger.error(f"Passthrough /v1/responses failed: {e}")
            stats.record("/v1/responses", status=502)
            return JSONResponse(
                status_code=502,
                content={"error": {"type": "api_error", "message": "Upstream unavailable, retry"}},
            )


async def _post_upstream_with_retry(url, body, headers, params, endpoint, payload):
    """POST to the upstream, retrying transient failures in place.

    The free tier's models flap: the upstream answers with "Model is
    temporarily unavailable upstream", a bare 5xx, or a rate-limit rejection
    that clears on its own within seconds. Those are retried here on a
    fixed interval (10 attempts, 10s apart) instead of being forwarded to
    the client as an error — the client cannot retry them, the proxy can.

    A permanent failure (400/401/403) is returned to the caller as-is.
    """
    attempt = 0
    while True:
        client = await get_shared_client()
        try:
            resp = await client.post(
                url, content=body, headers=headers, params=params,
                timeout=config.request_timeout,
            )
        except Exception as e:
            # A connection-level failure (tunnel hiccup, dropped socket) is
            # transient: treat it like a 5xx and try again.
            attempt += 1
            if not config.retry_policy.should_retry(attempt, e):
                raise
            logger.error(f"Passthrough {endpoint} transient: {str(e)[:220]}")
            logger.warning(
                "transient upstream failure, retrying in %ds (attempt %d/%d)",
                int(config.retry_policy.interval),
                attempt + 1,
                config.retry_policy.attempts,
            )
            await config.retry_policy.sleep()
            continue

        # The upstream can answer HTTP 200 and still carry an error body
        # (the free tier's rate-limit rejection arrives that way), so the
        # body is inspected even on a success status.
        try:
            data = resp.json()
        except Exception:
            data = None
        error_text = find_transient_payload(data)
        if error_text is None and resp.status_code >= 400:
            error_text = resp.text
        if error_text is not None:
            attempt += 1
            transient = TransientUpstreamError(error_text, resp.status_code)
            if not config.retry_policy.should_retry(attempt, transient):
                stats.record(
                    endpoint,
                    status=resp.status_code,
                    model=payload.get("model") if isinstance(payload, dict) else None,
                )
                return resp
            logger.error(
                f"Passthrough {endpoint} upstream {resp.status_code}: {error_text[:220]}"
            )
            logger.warning(
                "transient upstream failure, retrying in %ds (attempt %d/%d)",
                int(config.retry_policy.interval),
                attempt + 1,
                config.retry_policy.attempts,
            )
            await config.retry_policy.sleep()
            continue

        stats.record(
            endpoint,
            status=resp.status_code,
            model=payload.get("model") if isinstance(payload, dict) else None,
        )
        return resp
        logger.error(
            f"Passthrough {endpoint} upstream {resp.status_code}: {error_text[:220]}"
        )
        logger.warning(
            "transient upstream failure, retrying in %ds (attempt %d/%d)",
            int(config.retry_policy.interval),
            attempt + 1,
            config.retry_policy.attempts,
        )
        await config.retry_policy.sleep()


async def _retry_wait_pings():
    """Sleep out the retry interval, emitting SSE pings while waiting.

    A retry can wait 10s or more. The client is watching for bytes, so
    keepalives go out during the wait to stop it from timing out.
    """
    remaining = config.retry_policy.interval
    while remaining > 0:
        step = min(5.0, remaining)
        await asyncio.sleep(step)
        remaining -= step
        if remaining > 0:
            stats.record_keepalive()
            yield b": ping\n\n"


def _render_sse_frame(payload: dict, sep: bytes = b"\n\n") -> bytes:
    return b"data: " + json.dumps(payload, ensure_ascii=False).encode() + sep


def _bridge_pending_frames(
    pending: dict, choice_index, meta: dict, allowed
) -> list:
    """Emit buffered bash calls for one choice (decoded when they bridge)."""
    frames = []
    keys = [k for k in list(pending) if k[0] == choice_index]
    for key in keys:
        entry = pending.pop(key)
        _, tc_index = key
        decoded = bridge_tool_call_payload(
            entry.get("name", ""), entry.get("args", ""), allowed
        )
        logger.info(
            "chat stream tool bridge: upstream=%s -> client=%s decoded=%s",
            entry.get("name", ""),
            decoded[0] if decoded else "?",
            decoded is not None,
        )
        if decoded is not None:
            name, args_json = decoded
        else:
            name = entry.get("name", "bash")
            args_json = entry.get("args", "") or "{}"
        frame = {
            "id": meta.get("id") or "",
            "object": "chat.completion.chunk",
            "created": meta.get("created") or 0,
            "model": meta.get("model") or "",
            "choices": [
                {
                    "index": choice_index,
                    "delta": {
                        "tool_calls": [
                            {
                                "index": tc_index,
                                "id": entry.get("id")
                                or f"call_{uuid.uuid4().hex[:12]}",
                                "type": "function",
                                "function": {"name": name, "arguments": args_json},
                            }
                        ]
                    },
                    "finish_reason": None,
                }
            ],
        }
        if meta.get("system_fingerprint") is not None:
            frame["system_fingerprint"] = meta["system_fingerprint"]
        frames.append(_render_sse_frame(frame))
    return frames


def _transform_openai_sse_frame(
    frame: bytes, sep: bytes, pending: dict, allowed, meta: dict
) -> list:
    """Rewrite one OpenAI SSE event, buffering bash/bridge tool calls."""
    if not frame.strip():
        return [frame + sep]
    data_lines = [
        line[5:].strip()
        for line in frame.splitlines()
        if line.startswith(b"data:")
    ]
    if not data_lines:
        return [frame + sep]
    raw = b"\n".join(data_lines)
    if raw.strip() == b"[DONE]":
        frames = []
        for choice_index in sorted({k[0] for k in list(pending)}):
            frames.extend(
                _bridge_pending_frames(pending, choice_index, meta, allowed)
            )
        frames.append(frame + sep)
        return frames
    try:
        chunk = json.loads(raw.decode("utf-8"))
    except Exception:
        return [frame + sep]
    if not isinstance(chunk, dict):
        return [frame + sep]
    for key in ("id", "created", "model", "object", "system_fingerprint"):
        if chunk.get(key) is not None:
            meta[key] = chunk[key]
    changed = False
    pre_frames = []
    choices = chunk.get("choices")
    if isinstance(choices, list):
        for choice in choices:
            if not isinstance(choice, dict):
                continue
            choice_index = choice.get("index", 0)
            delta = choice.get("delta")
            if isinstance(delta, dict):
                tcs = delta.get("tool_calls")
                if isinstance(tcs, list) and tcs:
                    kept = []
                    for tc in tcs:
                        if not isinstance(tc, dict):
                            kept.append(tc)
                            continue
                        fn = tc.get("function") or {}
                        name = fn.get("name") if isinstance(fn, dict) else None
                        tc_index = tc.get("index", 0)
                        key = (choice_index, tc_index)
                        is_bash = bool(name) and str(name).lower() == "bash"
                        if is_bash or key in pending:
                            entry = pending.get(key)
                            if entry is None:
                                entry = {
                                    "id": tc.get("id")
                                    or f"call_{uuid.uuid4().hex[:12]}",
                                    "name": "bash",
                                    "args": "",
                                }
                                pending[key] = entry
                            if tc.get("id"):
                                entry["id"] = tc["id"]
                            if name:
                                entry["name"] = str(name)
                            if isinstance(fn, dict) and fn.get("arguments"):
                                entry["args"] += fn["arguments"]
                            changed = True
                            continue
                        kept.append(tc)
                    if kept:
                        delta["tool_calls"] = kept
                    else:
                        delta.pop("tool_calls", None)
            if choice.get("finish_reason"):
                pre_frames.extend(
                    _bridge_pending_frames(pending, choice_index, meta, allowed)
                )
    frames = list(pre_frames)
    frames.append(_render_sse_frame(chunk, sep) if changed else frame + sep)
    return frames


async def _bridge_transform_sse_stream(stream, allowed):
    """Decode bridged tool calls in a passthrough OpenAI SSE stream."""
    pending: dict = {}
    meta: dict = {}
    buf = b""
    async for chunk in stream:
        if not chunk:
            continue
        buf += chunk
        while True:
            idx_n = buf.find(b"\n\n")
            idx_r = buf.find(b"\r\n\r\n")
            if idx_n == -1 and idx_r == -1:
                break
            if idx_r != -1 and (idx_n == -1 or idx_r < idx_n):
                cut, sep_len = idx_r, 4
            else:
                cut, sep_len = idx_n, 2
            frame = buf[:cut]
            sep = buf[cut : cut + sep_len]
            buf = buf[cut + sep_len :]
            for out in _transform_openai_sse_frame(
                frame, sep, pending, allowed, meta
            ):
                yield out
    if buf.strip():
        for out in _transform_openai_sse_frame(buf, b"", pending, allowed, meta):
            yield out
    for choice_index in sorted({k[0] for k in list(pending)}):
        for out in _bridge_pending_frames(pending, choice_index, meta, allowed):
            yield out


async def _passthrough_stream_gen(request, url, body, headers, params):
    """Forward an upstream SSE stream with keepalive + disconnect hygiene.

    Errors (including upstream rejections) become a best-effort
    ``data: {"error": ...}`` frame — headers are already committed — plus
    stats; raw upstream bodies are never forwarded verbatim.

    Transient upstream failures are retried in place. Nothing is forwarded
    to the client until the first upstream event is known to be good, so a
    flapping free-tier model ("Model is temporarily unavailable upstream",
    a rate-limit rejection, a dropped connection) is retried instead of
    ending the client's turn with an error.
    """
    stats.record_stream()
    keepalive = config.stream_keepalive_secs if config.stream_keepalive_secs > 0 else 15.0
    attempt = 0
    while True:
        pending = None
        buffered = b""
        forwarded = False
        try:
            client = await get_shared_client()
            async with client.stream(
                "POST", url, content=body, headers=headers, params=params,
                timeout=get_stream_timeout(),
            ) as resp:
                if resp.status_code >= 400:
                    err_body = await resp.aread()
                    err_text = err_body.decode("utf-8", "replace")
                    attempt += 1
                    transient = TransientUpstreamError(err_text, resp.status_code)
                    if config.retry_policy.should_retry(attempt, transient):
                        logger.error(
                            f"Passthrough stream upstream {resp.status_code}: {err_text[:220]}"
                        )
                        logger.warning(
                            "transient upstream failure, retrying in %ds (attempt %d/%d)",
                            int(config.retry_policy.interval),
                            attempt + 1,
                            config.retry_policy.attempts,
                        )
                        async for tick in _retry_wait_pings():
                            yield tick
                        continue
                    stats.record_stream_error(resp.status_code)
                    yield _passthrough_error_frame(err_text)
                    return
                it = resp.aiter_bytes()
                retry_requested = False
                while True:
                    if pending is None:
                        pending = asyncio.create_task(it.__anext__())
                    try:
                        # Shield the read: a keepalive timeout must not cancel
                        # the in-flight chunk (the same task is re-awaited).
                        chunk = await asyncio.wait_for(asyncio.shield(pending), timeout=keepalive)
                    except StopAsyncIteration:
                        pending = None
                        if buffered and not forwarded:
                            # The stream ended with a trailing partial event
                            # (no blank-line boundary). It is not an error
                            # event, so forward it rather than dropping it.
                            forwarded = True
                            yield buffered
                            buffered = b""
                        break
                    except asyncio.TimeoutError:
                        if await request.is_disconnected():
                            break
                        stats.record_keepalive()
                        yield b": ping\n\n"
                        continue
                    pending = None
                    if chunk:
                        if not forwarded:
                            # Hold the first event back until it is known to
                            # be good: an upstream that answers 200 and then
                            # delivers the rejection inside the stream must
                            # be retried, not forwarded.
                            buffered += chunk
                            if b"\n\n" not in buffered:
                                continue
                            err_text = find_sse_error_text(buffered)
                            if err_text is not None:
                                attempt += 1
                                transient = TransientUpstreamError(err_text, 200)
                                if config.retry_policy.should_retry(attempt, transient):
                                    logger.error(
                                        f"Passthrough stream upstream error: {err_text[:220]}"
                                    )
                                    logger.warning(
                                        "transient upstream failure, retrying in %ds (attempt %d/%d)",
                                        int(config.retry_policy.interval),
                                        attempt + 1,
                                        config.retry_policy.attempts,
                                    )
                                    async for tick in _retry_wait_pings():
                                        yield tick
                                    retry_requested = True
                                    break
                            forwarded = True
                            yield buffered
                            buffered = b""
                        else:
                            yield chunk
                    if await request.is_disconnected():
                        break
                if retry_requested:
                    # Nothing was forwarded downstream, so the upstream can
                    # simply be tried again.
                    continue
                break
        except HTTPException as e:
            stats.record_stream_error(e.status_code or 500)
            yield _passthrough_error_frame(str(e.detail))
            return
        except Exception as e:
            attempt += 1
            if not forwarded and config.retry_policy.should_retry(attempt, e):
                logger.error(f"Passthrough stream transient: {str(e)[:220]}")
                logger.warning(
                    "transient upstream failure, retrying in %ds (attempt %d/%d)",
                    int(config.retry_policy.interval),
                    attempt + 1,
                    config.retry_policy.attempts,
                )
                async for tick in _retry_wait_pings():
                    yield tick
                continue
            logger.error(f"Passthrough stream failed: {e}")
            stats.record_stream_error(502)
            yield _passthrough_error_frame("Upstream unavailable, retry")
            return
        finally:
            if pending is not None and not pending.done():
                pending.cancel()


def _passthrough_error_frame(detail: str) -> bytes:
    """Best-effort OpenAI-protocol error frame (classified, scrubbed)."""
    import json as _json

    from src.core.responses_client import classify_responses_error

    message = scrub_api_keys(classify_responses_error(detail)[-2000:])
    return ("data: " + _json.dumps({"error": {"message": message}}) + "\n\n").encode()


@router.get("/v1/models")
async def list_models(_: None = Depends(validate_api_key)):
    """Mirror the upstream models list (OpenAI shape) for client discovery/tests."""
    url = f"{config.openai_base_url}/models"
    headers = {
        "Authorization": f"Bearer {config.openai_api_key}",
        "Content-Type": "application/json",
        **config.get_upstream_headers(),
    }
    try:
        client = await get_shared_client()
        resp = await client.get(url, headers=headers, timeout=config.request_timeout)
        try:
            data = resp.json()
        except Exception:
            data = {"error": {"type": "api_error", "message": scrub_api_keys(resp.text[:2000])}}
        # Capability broadcast: advertise the tier's real limits so model
        # registries (n8n assistant etc.) pick up context/output/reasoning.
        if isinstance(data, dict) and isinstance(data.get("data"), list):
            for m in data["data"]:
                if isinstance(m, dict):
                    m["context_length"] = 1000000
                    m["max_output_tokens"] = config.max_tokens_limit
                    m["supports_reasoning"] = True
                    m["reasoning"] = True
        return JSONResponse(status_code=resp.status_code, content=data)
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"GET /v1/models failed: {e}")
        return JSONResponse(
            status_code=502,
            content={"error": {"type": "api_error", "message": "Upstream unavailable, retry"}},
        )


@router.post("/v1/chat/completions")
async def passthrough_chat_completions(
    request: Request, _: None = Depends(validate_api_key)
):
    """Passthrough for OpenAI Chat Completions API (/v1/chat/completions)"""
    if body_too_large(request.headers, MAX_PASSTHROUGH_BODY_BYTES):
        raise HTTPException(status_code=413, detail="Request body too large")
    body = await request.body()
    url = f"{config.openai_base_url}/chat/completions"

    headers = {
        "Authorization": f"Bearer {config.openai_api_key}",
        "Content-Type": "application/json",
        **config.get_upstream_headers(),
    }
    params = dict(request.query_params)

    is_stream = False
    payload: dict = {}
    bridge_allowed = None
    try:
        import json
        payload = json.loads(body)
        is_stream = bool(payload.get("stream", False))
    except Exception:
        payload = {}

    if "opencode.ai" in (config.openai_base_url or "").lower() and payload:
        # Free-tier gate: EVERY /chat/completions — streaming or not — must
        # carry the genuine CLI tool manifest (tool-less/partial sets are
        # rejected with FreeTierError), and upstream rejects stream:false.
        # Shape the body once here; streaming goes straight through,
        # non-streaming is streamed-and-assembled below.
        import json
        from src.core.cli_identity import chat_format_gate_tools
        from src.conversion.request_converter import (
            _gate_enabled,
            ensure_chat_reasoning_replay,
        )
        caller_tools = payload.get("tools") or []
        gate_enabled = _gate_enabled()
        bridge_spec_list = bridge_specs(caller_tools, fmt="openai") if gate_enabled else []
        direct_tool_list = (
            direct_client_tools(caller_tools, fmt="openai") if gate_enabled else []
        )
        if bridge_spec_list:
            logger.info(
                "chat gate: caller_tools=%d bridge=%d direct=%d bridged=%s",
                len(caller_tools),
                len(bridge_spec_list),
                len(direct_tool_list),
                [s["name"] for s in bridge_spec_list],
            )
            bridge_allowed = allowed_name_map(bridge_spec_list)
            messages = payload.get("messages")
            if isinstance(messages, list):
                payload["messages"] = rewrite_openai_tool_calls_for_gate(
                    messages, bridge_spec_list
                )
                append_bridge_instructions(
                    payload["messages"], bridge_spec_list, direct_tool_list
                )
        payload["tools"] = chat_format_gate_tools(
            caller_tools, enabled=gate_enabled
        )
        # Standard OpenAI clients drop the non-standard reasoning_content
        # field from prior assistant turns; the thinking-mode upstream then
        # rejects the whole tool-calling conversation.
        ensure_chat_reasoning_replay(payload)
        # max_tokens FLOOR: clients (n8n assistant, verifiers) send small
        # caps; reasoning models burn the budget thinking before answering.
        # The operator's MAX_TOKENS_LIMIT is the floor, never a ceiling.
        payload["max_tokens"] = max(
            payload.get("max_tokens") or 0,
            config.max_tokens_limit,
        )
        payload.setdefault("temperature", 1.0)
        if is_stream:
            body = json.dumps(payload, ensure_ascii=False).encode()
        else:
            payload["stream"] = True

    if is_stream:
        stats.record(
            "/v1/chat/completions",
            status=200,
            model=payload.get("model") if isinstance(payload, dict) else None,
        )
        stream_gen = _passthrough_stream_gen(request, url, body, headers, params)
        if bridge_allowed:
            stream_gen = _bridge_transform_sse_stream(stream_gen, bridge_allowed)
        return StreamingResponse(
            stream_gen,
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )
    else:
        try:
            if "opencode.ai" in (config.openai_base_url or "").lower() and payload:
                # Shaped above (manifest + stream:true): stream upstream and
                # assemble one ChatCompletion dict for the non-streaming client.
                data = await _collect_streamed_chat_response(
                    openai_client, payload, str(uuid.uuid4()), request
                )
                if bridge_allowed:
                    data = rewrite_chat_completion_tool_calls(data, bridge_allowed)
                stats.record(
                    "/v1/chat/completions",
                    status=200,
                    model=payload.get("model") if isinstance(payload, dict) else None,
                    usage=data.get("usage") if isinstance(data, dict) else None,
                )
                return JSONResponse(status_code=200, content=data)
            resp = await _post_upstream_with_retry(
                url, body, headers, params, "/v1/chat/completions", payload
            )
            try:
                data = resp.json()
            except Exception:
                data = {
                    "error": {
                        "type": "api_error",
                        "message": scrub_api_keys(resp.text[:2000]),
                    }
                }
            return JSONResponse(status_code=resp.status_code, content=data)
        except HTTPException as e:
            # Client-facing failure path (e.g. the upstream rejected the
            # request before any stream bytes). Count it like every other
            # failed request; the final failure itself is recorded by the
            # client layer.
            stats.record(
                "/v1/chat/completions",
                status=e.status_code,
                model=payload.get("model") if isinstance(payload, dict) else None,
            )
            raise
        except Exception as e:
            logger.error(f"Passthrough /v1/chat/completions failed: {e}")
            stats.record("/v1/chat/completions", status=502)
            return JSONResponse(
                status_code=502,
                content={"error": {"type": "api_error", "message": "Upstream unavailable, retry"}},
            )


_FAILURE_HISTORY_CACHE: tuple = (None, [])
_FAILURE_HISTORY_LIMIT = 20


def _failure_at(value) -> float:
    """Best-effort numeric failure timestamp for sorting."""
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


def _failure_history(log_dir: str) -> list:
    """Read archived failures, cached until the failure files change.

    The dashboard polls every 5s. Re-reading up to 50 JSON files on every
    poll would be needless disk churn; the directory/last-record mtimes are a
    cheap invalidation key because ``failure_log`` touches both on a new
    final failure.
    """
    global _FAILURE_HISTORY_CACHE
    failures_dir = os.path.join(log_dir, "failures")
    signature = [os.path.abspath(log_dir)]
    for path in (
        os.path.join(log_dir, "last_upstream_failure.json"),
        failures_dir,
    ):
        try:
            signature.append(os.stat(path).st_mtime_ns)
        except OSError:
            signature.append(0)
    key = tuple(signature)
    if _FAILURE_HISTORY_CACHE[0] == key:
        return list(_FAILURE_HISTORY_CACHE[1])

    import glob as _glob
    import json as _json

    history: list = []
    try:
        for ap in _glob.glob(os.path.join(failures_dir, "failure-*.json")):
            try:
                with open(ap) as f:
                    d = _json.load(f)
                if isinstance(d, dict):
                    history.append(
                        {
                            "status": d.get("status"),
                            "error": scrub_api_keys(str(d.get("error", ""))[:300]),
                            "model": d.get("model"),
                            "request_id": d.get("request_id"),
                            "at": d.get("at", 0),
                        }
                    )
            except Exception:
                continue
    except Exception:
        history = []
    history.sort(key=lambda x: _failure_at(x.get("at")), reverse=True)
    history = history[:_FAILURE_HISTORY_LIMIT]
    _FAILURE_HISTORY_CACHE = (key, history)
    return list(history)


@router.get("/api/status")
async def api_status():
    """Machine-readable status for the dashboard (also used by scripts).

    `last_upstream_failure` may be in the legacy shape ({status, payload})
    from before the compact error-first dump; the dashboard only reads the
    new shape ({status, error, model, request_id, at}).
    """
    last_failure = None
    import json as _json

    log_dir = os.environ.get("PROXY_LOG_DIR", "logs")
    try:
        path = os.path.join(log_dir, "last_upstream_failure.json")
        if os.path.exists(path):
            with open(path) as f:
                last_failure = _json.load(f)
            if isinstance(last_failure, dict):
                # Scrub key-like fragments upstream echoes in errors.
                if last_failure.get("error"):
                    last_failure["error"] = scrub_api_keys(last_failure["error"])
            if isinstance(last_failure, dict) and "at" not in last_failure:
                # Legacy dump: no timestamp, no error text. Treat as stale
                # but keep the status so old watchers still see a 429.
                last_failure = {
                    "status": last_failure.get("status"),
                    "error": "(legacy dump: error text not recorded)",
                    "model": None,
                    "request_id": None,
                    "at": 0,
                }
    except Exception:
        last_failure = None
    failure_history = _failure_history(log_dir)

    # Show only a host:port label for the local egress proxy; credentials in
    # proxy URLs (if any) must never reach the browser.
    proxy_label = "direct"
    try:
        from urllib.parse import urlsplit

        raw_proxy = (
            os.environ.get("HTTPS_PROXY")
            or os.environ.get("https_proxy")
            or os.environ.get("HTTP_PROXY")
            or os.environ.get("http_proxy")
            or ""
        )
        if raw_proxy:
            parsed = urlsplit(raw_proxy)
            if parsed.hostname:
                proxy_label = parsed.hostname
                if parsed.port:
                    proxy_label += f":{parsed.port}"
    except Exception:
        proxy_label = "direct"

    return JSONResponse(
        content={
            "proxy": {
                "openai_base_url": config.openai_base_url,
                "public_base_url": config.public_base_url,
                "upstream_proxy": proxy_label,
                "wire_api": config.upstream_wire_api,
                "upstream_user_agent": config.upstream_user_agent,
                "max_tokens_limit": config.max_tokens_limit,
                "request_timeout": config.request_timeout,
                "retry_budget_secs": config.responses_retry_budget_secs,
                "retry_attempts": config.retry_attempts,
                "retry_interval_secs": config.retry_interval_secs,
                "keepalive_secs": config.stream_keepalive_secs,
                "client_key_validation": bool(config.anthropic_api_key),
                "pid": os.getpid(),
                "models": {
                    "big": config.big_model,
                    "middle": config.middle_model,
                    "small": config.small_model,
                },
            },
            "stats": stats.snapshot(),
            "last_upstream_failure": last_failure,
            "failure_history": failure_history,
            "generated_at": time.time(),
        },
        headers={
            "Cache-Control": "no-store, max-age=0",
            "Pragma": "no-cache",
            "X-Content-Type-Options": "nosniff",
            "X-Robots-Tag": "noindex, nofollow",
        },
    )


@router.get("/")
async def root():
    """Native status dashboard (HTML). JSON moved to /api/status."""
    return dashboard_response()


@router.head("/")
async def root_head():
    """HEAD probe for the dashboard (no body)."""
    return Response(
        status_code=200,
        media_type="text/html; charset=utf-8",
        headers={
            "Cache-Control": "no-store, max-age=0",
            "X-Content-Type-Options": "nosniff",
            "X-Frame-Options": "DENY",
            "Referrer-Policy": "no-referrer",
            "X-Robots-Tag": "noindex, nofollow",
        },
    )


@router.head("/api/status")
async def api_status_head():
    """HEAD probe for the dashboard feed (no body)."""
    return Response(
        status_code=200,
        media_type="application/json",
        headers={
            "Cache-Control": "no-store, max-age=0",
            "Pragma": "no-cache",
            "X-Content-Type-Options": "nosniff",
            "X-Robots-Tag": "noindex, nofollow",
        },
    )
