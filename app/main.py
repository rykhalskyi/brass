import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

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
from .registries.mcp_registry import McpRegistry
from .registries.skill_registry import SkillRegistry
from .security.auth import AuthenticationError, build_authenticator
from .security.policy import Authorizer, SecurityPolicy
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
    mcp_registry = McpRegistry.load(settings.registries_dir / "mcp.yaml")
    skill_registry = SkillRegistry.load(
        settings.registries_dir / "skills.yaml", settings.config_dir
    )
    registry = AgentRegistry.load(
        settings.agents_dir,
        mcp_registry=mcp_registry,
        skill_registry=skill_registry,
    )
    client = make_client()
    app.state.registry = registry
    app.state.mcp_registry = mcp_registry
    app.state.skill_registry = skill_registry
    app.state.factory = AgentFactory(client)
    app.state.authenticator = build_authenticator(settings)
    if not settings.brass_auth_enabled:
        logger.warning(
            "authentication is disabled (BRASS_AUTH_ENABLED=false); "
            "request authorization is bypassed"
        )
    policy = SecurityPolicy.load(settings.security_policy_file)
    authorizer = Authorizer(policy, enforce=settings.brass_auth_enabled)
    app.state.authorizer = authorizer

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
        app.state.graph = build_graph(
            registry,
            app.state.factory,
            checkpointer,
            router=router,
            mcp_registry=mcp_registry,
            skill_registry=skill_registry,
            authorizer=authorizer,
        )
        try:
            yield
        finally:
            await client.close()
            shutdown_tracing()


app = FastAPI(title="Brass Section", version=__version__, lifespan=lifespan)


@app.exception_handler(AuthenticationError)
async def _authentication_error(_: Request, exc: AuthenticationError) -> JSONResponse:
    return JSONResponse(
        status_code=exc.status_code,
        content={"error": exc.message},
        headers=exc.headers,
    )


app.include_router(health.router)
app.include_router(models.router)
app.include_router(chat.router)
