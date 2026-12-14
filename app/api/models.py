import time
from typing import Annotated

from fastapi import APIRouter, Depends, Request

from ..security.auth import require_user
from ..security.context import UserContext

router = APIRouter()

# A single "gateway" model: selecting it runs the router, which selects the
# agent workflow. The agent-backed models are still listed so direct API callers
# can pin one by model id (explicit selection, §5.2). Open WebUI is expected to
# restrict its selector to this gateway id via per-connection `model_ids`.
BRASS_MODEL_ID = "brass"


@router.get("/v1/models")
async def list_models(
    request: Request,
    user: Annotated[UserContext, Depends(require_user)],
) -> dict:
    registry = request.app.state.registry
    cards = registry.all()
    authorizer = getattr(request.app.state, "authorizer", None)
    if authorizer is not None:
        cards = [card for card in cards if authorizer.can_use_agent(user, card.id)]
    model_ids = [BRASS_MODEL_ID, *(card.id for card in cards)] if cards else []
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
