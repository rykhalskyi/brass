from fastapi import APIRouter, Request

from .. import __version__

router = APIRouter()


@router.get("/health")
async def health(request: Request) -> dict:
    registry = getattr(request.app.state, "registry", None)
    agents = len(registry.all()) if registry else 0
    return {"status": "ok", "version": __version__, "agents": agents}
