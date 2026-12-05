import json
import logging
import time
import uuid
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel

router = APIRouter()
logger = logging.getLogger(__name__)


class ChatRequest(BaseModel):
    model: str | None = None
    messages: list[dict[str, Any]]
    stream: bool = False
    conversation_id: str | None = None


@router.post("/v1/chat/completions")
async def chat_completions(body: ChatRequest, request: Request):
    registry = request.app.state.registry
    request_id = f"chatcmpl-{uuid.uuid4().hex}"
    conversation_id = (
        body.conversation_id or request.headers.get("X-Conversation-Id") or uuid.uuid4().hex
    )

    # Selecting by model id forces that agent (explicit selection, §5.2).
    explicit = body.model if body.model and registry.get(body.model) else None

    if not registry.all():
        return JSONResponse(status_code=503, content={"error": "no agents registered"})

    state = {
        "request_id": request_id,
        "conversation_id": conversation_id,
        "stream": body.stream,
        "messages": body.messages,
        "agent_id": explicit,
    }
    config = {"configurable": {"thread_id": conversation_id}}

    if body.stream:
        stream = request.app.state.graph.astream(state, config=config, stream_mode="custom")
        try:
            first = await anext(stream)
        except StopAsyncIteration:
            first = None
        except Exception:
            logger.exception("streaming completion failed before first chunk")
            return JSONResponse(status_code=502, content={"error": "upstream failure"})

        async def event_stream():
            try:
                if first is not None:
                    yield f"data: {json.dumps(first)}\n\n"
                async for chunk in stream:
                    yield f"data: {json.dumps(chunk)}\n\n"
            except Exception:
                logger.exception("streaming completion failed")
                yield ": error\n\n"
            yield "data: [DONE]\n\n"

        return StreamingResponse(event_stream(), media_type="text/event-stream")

    result = await request.app.state.graph.ainvoke(state, config=config)

    card = registry.get(result.get("agent_id")) if result.get("agent_id") else None
    if card is None:
        return JSONResponse(status_code=503, content={"error": "no agents registered"})

    agent_result = (result.get("agent_results") or [{}])[-1]
    return {
        "id": request_id,
        "object": "chat.completion",
        "created": int(time.time()),
        "model": card.model.name or card.id,
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": result.get("final") or ""},
                "finish_reason": "stop",
            }
        ],
        "usage": agent_result.get("usage", {}),
        "brass": {"conversation_id": conversation_id, "route": result.get("route")},
    }
