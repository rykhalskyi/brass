import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI

from . import __version__
from .agents.factory import AgentFactory
from .agents.registry import AgentRegistry
from .api import chat, health, models
from .config import get_settings
from .logging import install_access_log_filters
from .orchestration.graph import build_graph
from .orchestration.index import InMemoryIndex, index_registry
from .orchestration.router import Router
from .persistence.checkpoints import make_checkpointer
from .services.embeddings import Embeddings
from .services.litellm import make_client
from .services.tracing import shutdown_tracing

logger = logging.getLogger(__name__)

# Skip access-log lines for /health probe traffic (still answers the probes).
install_access_log_filters()


@asynccontextmanager
async def lifespan(app: FastAPI):
    logging.basicConfig(level=logging.INFO, format="%(levelname)s:     %(message)s")
    logger.info("Brass Section %s starting", __version__)
    settings = get_settings()
    registry = AgentRegistry.load(settings.agents_dir)
    client = make_client()
    app.state.registry = registry
    app.state.factory = AgentFactory(client)

    router: Router | None = None
    if settings.routing.enabled:
        try:
            embeddings = Embeddings(client, settings.routing)
            index = InMemoryIndex(embeddings)
            await index_registry(registry, embeddings, index)
            router = Router(registry, embeddings, index, settings.routing)
        except Exception:
            logger.exception("routing index unavailable; falling back to Tier 0")

    async with make_checkpointer() as checkpointer:
        app.state.graph = build_graph(registry, app.state.factory, checkpointer, router=router)
        try:
            yield
        finally:
            await client.close()
            shutdown_tracing()


app = FastAPI(title="Brass Section", version=__version__, lifespan=lifespan)
app.include_router(health.router)
app.include_router(models.router)
app.include_router(chat.router)
