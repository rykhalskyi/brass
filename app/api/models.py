import time

from fastapi import APIRouter, Request

router = APIRouter()

# A single "gateway" model: selecting it runs the router, which selects the
# agent workflow. The agent-backed models are still listed so direct API callers
# can pin one by model id (explicit selection, §5.2). Open WebUI is expected to
# restrict its selector to this gateway id via per-connection `model_ids`.
BRASS_MODEL_ID = "brass"


@router.get("/v1/models")
async def list_models(request: Request) -> dict:
    registry = request.app.state.registry
    model_ids = [BRASS_MODEL_ID, *(card.id for card in registry.all())]
    return {
        "object": "list",
        "data": [
            {
                "id": model_id,
                "object": "model",
                "created": int(time.time()),
                "owned_by": "brass",
            }
            for model_id in model_ids
        ],
    }
