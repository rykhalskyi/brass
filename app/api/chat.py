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
        body.conversation_id
        or request.headers.get("X-Conversation-Id")
        or uuid.uuid4().hex
    )

    # Selecting by model id forces that agent (explicit selection, §5.2).
    explicit = body.model if body.model and registry.get(body.model) else None
    card, decision = select_agent(body.messages, registry, explicit_agent_id=explicit)
    if card is None:
        return JSONResponse(status_code=503, content={"error": "no agents registered"})

    agent = factory.build(card)

    if body.stream:

        async def event_stream():
            async for chunk in agent.astream_chunks(body.messages):
                yield f"data: {json.dumps(chunk)}\n\n"
            yield "data: [DONE]\n\n"

        return StreamingResponse(event_stream(), media_type="text/event-stream")

    result = await agent.run(body.messages)
    return {
        "id": request_id,
        "object": "chat.completion",
        "created": int(time.time()),
        "model": card.model.name or card.id,
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": result["output"]},
                "finish_reason": "stop",
            }
        ],
        "usage": result.get("usage", {}),
        "brass": {"conversation_id": conversation_id, "route": decision},
    }
