import json
import time
import uuid
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel

from ..orchestration.router import select_agent

router = APIRouter()


class ChatRequest(BaseModel):
    model: str | None = None
    messages: list[dict[str, Any]]
    stream: bool = False
    conversation_id: str | None = None


@router.post("/v1/chat/completions")
async def chat_completions(body: ChatRequest, request: Request):
    registry = request.app.state.registry
    factory = request.app.state.factory
    request_id = f"chatcmpl-{uuid.uuid4().hex}"
    conversation_id = (
        body.conversation_id or request.headers.get("X-Conversation-Id") or uuid.uuid4().hex
    )

    # Selecting by model id forces that agent (explicit selection, §5.2).
    explicit = body.model if body.model and registry.get(body.model) else None

    if body.stream:
        card, _ = select_agent(body.messages, registry, explicit_agent_id=explicit)
        if card is None:
            return JSONResponse(status_code=503, content={"error": "no agents registered"})

        agent = factory.build(card)

        async def event_stream():
            async for chunk in agent.astream_chunks(body.messages):
                yield f"data: {json.dumps(chunk)}\n\n"
            yield "data: [DONE]\n\n"

        return StreamingResponse(event_stream(), media_type="text/event-stream")

    if not registry.all():
        return JSONResponse(status_code=503, content={"error": "no agents registered"})

    state = {
        "request_id": request_id,
        "conversation_id": conversation_id,
        "messages": body.messages,
        "agent_id": explicit,
    }
    result = await request.app.state.graph.ainvoke(
        state, config={"configurable": {"thread_id": conversation_id}}
    )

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
