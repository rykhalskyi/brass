import time
from typing import Annotated

from fastapi import APIRouter, Depends, Request

from ..orchestration.workflows import resolve_workflow_registry, workflow_agent_ids
from ..security.auth import require_user
from ..security.context import UserContext

router = APIRouter()

# A single "gateway" model: selecting it runs the router, which selects the
# agent workflow. Routable agent-backed models and explicit workflows are still
# listed so direct API callers can pin one by model id (explicit selection, §5.2).
# Workflow-only agents are omitted. Open WebUI is expected to restrict its
# selector to this gateway id via per-connection `model_ids`.
BRASS_MODEL_ID = "brass"


@router.get("/v1/models")
async def list_models(
    request: Request,
    user: Annotated[UserContext, Depends(require_user)],
) -> dict:
    registry = request.app.state.registry
    cards = registry.routable_cards()
    authorizer = getattr(request.app.state, "authorizer", None)
    if authorizer is not None:
        cards = [card for card in cards if authorizer.can_use_agent(user, card.id)]
    workflows = resolve_workflow_registry(
        getattr(request.app.state, "workflow_registry", None)
    )
    workflow_cards = []
    if workflows is not None:
        for workflow in workflows.all():
            if authorizer is not None and not all(
                authorizer.can_use_agent(user, agent_id)
                for agent_id in workflow_agent_ids(workflow)
            ):
                continue
            workflow_cards.append(workflow)
    model_ids = (
        [BRASS_MODEL_ID, *(card.id for card in cards), *(w.id for w in workflow_cards)]
        if cards or workflow_cards
        else []
    )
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
