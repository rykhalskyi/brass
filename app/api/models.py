import time

from fastapi import APIRouter, Request

router = APIRouter()


@router.get("/v1/models")
async def list_models(request: Request) -> dict:
    registry = request.app.state.registry
    return {
        "object": "list",
        "data": [
            {
                "id": card.id,
                "object": "model",
                "created": int(time.time()),
                "owned_by": "brass",
            }
            for card in registry.all()
        ],
    }
