import asyncio
import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response

from . import __version__
from .agents.factory import AgentFactory
from .agents.registry import AgentRegistry
from .api import admin, approvals, chat, conversations, health, models
from .api.admin_models import (
    AdminApiError,
    admin_error_response,
    admin_error_response_from_exc,
)
from .config import get_settings
from .logging import install_access_log_filters
from .orchestration.graph import build_graph
from .orchestration.index import InMemoryIndex, index_registry
from .orchestration.router import Router
from .orchestration.workflows import WorkflowRegistryManager
from .persistence.approvals import make_approval_store
from .persistence.checkpoints import make_checkpointer
from .persistence.conversations import InMemoryConversationStore, make_conversation_store
from .persistence.registry import make_registry_store
from .registries.mcp_registry import McpRegistry
from .registries.script_registry import ScriptRegistry
from .registries.skill_registry import SkillRegistry
from .security.admin import AdminAuthorizationError, build_admin_authenticator
from .security.approval import DurableApprover, build_approver
from .security.auth import AuthenticationError, build_authenticator
from .security.policy import Authorizer, SecurityPolicy
from .services.embeddings import Embeddings
from .services.litellm import make_client
from .services.prompts import PromptRegistry
from .services.registry_runtime import (
    RegistryManager,
    seed_registry_store_from_yaml,
)
from .services.runs import RunManager
from .services.sandbox import SandboxConfig, SandboxManager
from .services.tracing import shutdown_tracing

logger = logging.getLogger(__name__)

# Skip access-log lines for /health probe traffic (still answers the probes).
install_access_log_filters()


@asynccontextmanager
async def lifespan(app: FastAPI):
    logging.basicConfig(level=logging.INFO, format="%(levelname)s:     %(message)s")
    logger.info("Brass Section %s starting", __version__)
    settings = get_settings()
    admin_authenticator = build_admin_authenticator(settings)
    app.state.admin_authenticator = admin_authenticator
    if not admin_authenticator.enabled:
        logger.warning(
            "admin authentication is not configured (BRASS_ADMIN_TOKENS unset); "
            "admin endpoints will reject all requests"
        )
    client = make_client()
    factory = AgentFactory(client)
    app.state.authenticator = build_authenticator(settings)
    if not settings.brass_auth_enabled:
        logger.warning(
            "authentication is disabled (BRASS_AUTH_ENABLED=false); "
            "request authorization is bypassed"
        )
    policy = SecurityPolicy.load(settings.security_policy_file)
    authorizer = Authorizer(policy, enforce=settings.brass_auth_enabled)
    app.state.authorizer = authorizer
    approval_store = make_approval_store(
        settings.database_url, encryption_key=settings.approval_encryption_key
    )
    app.state.approval_store = approval_store
    if settings.approval_backend == "webhook":
        approver = build_approver(settings.approval_url, settings.approval_token)
    else:
        if settings.database_url:
            if not settings.approval_encryption_key:
                logger.warning(
                    "APPROVAL_ENCRYPTION_KEY is not set; deriving the approval "
                    "continuation encryption key from DATABASE_URL (set a stable "
                    "key in production)"
                )
            await approval_store.ensure_schema()
        else:
            logger.warning(
                "durable approvals require DATABASE_URL; approval-required tools "
                "will fail closed without a database"
            )
        approver = DurableApprover(
            approval_store, ttl_seconds=settings.approval_ttl_seconds
        )
    app.state.approver = approver
    conversation_store = make_conversation_store(settings.database_url)
    try:
        await conversation_store.ensure_schema()
    except Exception:
        logger.warning(
            "conversation history store unavailable; falling back to in-memory history",
            exc_info=True,
        )
        conversation_store = InMemoryConversationStore()
    app.state.conversation_store = conversation_store

    sandbox_yaml_config = SandboxConfig.load(settings.sandbox_config_file)
    sandbox_overrides = {
        "backend": settings.sandbox_backend,
        "allow_local_backend": settings.sandbox_allow_local_backend,
        "namespace": settings.sandbox_namespace,
        "image": settings.sandbox_image,
        "runner_port": settings.sandbox_runner_port,
        "startup_timeout_seconds": settings.sandbox_startup_timeout_seconds,
    }
    sandbox_base_config = sandbox_yaml_config.with_overrides(
        backend=settings.sandbox_backend,
        allow_local_backend=settings.sandbox_allow_local_backend,
        namespace=settings.sandbox_namespace,
        image=settings.sandbox_image,
        runner_port=settings.sandbox_runner_port,
        startup_timeout_seconds=settings.sandbox_startup_timeout_seconds,
    )
    registry_store = None
    registry_manager = None
    app.state.registry_backend = settings.registry_backend
    app.state.registry_store = None
    app.state.registry_manager = None
    routing_settings = settings.routing
    prompt_registry: PromptRegistry | None = None
    registry: AgentRegistry
    mcp_registry: McpRegistry
    skill_registry: SkillRegistry
    script_registry: ScriptRegistry
    if settings.registry_backend == "postgres":
        if not settings.database_url:
            raise ValueError("REGISTRY_BACKEND=postgres requires DATABASE_URL")
        registry_store = make_registry_store(settings.database_url)
        await registry_store.ensure_schema()
        await seed_registry_store_from_yaml(registry_store, settings)
        sandbox_manager = SandboxManager(sandbox_yaml_config)
        workflow_manager = WorkflowRegistryManager(
            directory=settings.workflows_dir,
            agents=AgentRegistry([]),
            factory=factory,
            authorizer=authorizer,
            approver=approver,
            sandbox_config=sandbox_yaml_config,
        )
        registry_manager = RegistryManager(
            store=registry_store,
            base_sandbox_config=sandbox_yaml_config,
            factory=factory,
            authorizer=authorizer,
            approver=approver,
            workflow_manager=workflow_manager,
            sandbox_manager=sandbox_manager,
            base_security_policy=policy,
            base_prompts=PromptRegistry.load_directory(settings.prompts_dir),
            base_routing_settings=settings.routing,
            sandbox_overrides=sandbox_overrides,
            default_model=settings.default_model,
        )
        await registry_manager.load()
        registry = registry_manager.agents
        mcp_registry = registry_manager.mcp_registry
        skill_registry = registry_manager.skill_registry
        script_registry = registry_manager.script_registry
        routing_settings = registry_manager.routing_settings
        prompt_registry = registry_manager.prompts
        app.state.registry_store = registry_store
        app.state.registry_manager = registry_manager
    else:
        mcp_registry = McpRegistry.load(settings.registries_dir / "mcp.yaml")
        skill_registry = SkillRegistry.load(
            settings.registries_dir / "skills.yaml", settings.config_dir
        )
        script_registry = ScriptRegistry.load_directory(settings.scripts_dir)
        registry = AgentRegistry.load(
            settings.agents_dir,
            mcp_registry=mcp_registry,
            skill_registry=skill_registry,
        )
        sandbox_manager = SandboxManager(sandbox_base_config)
        workflow_manager = WorkflowRegistryManager(
            directory=settings.workflows_dir,
            agents=registry,
            factory=factory,
            mcp_registry=mcp_registry,
            skill_registry=skill_registry,
            authorizer=authorizer,
            approver=approver,
            sandbox_config=sandbox_manager.config,
            script_registry=script_registry,
        )
        workflow_manager.load()

    app.state.registry = registry
    app.state.mcp_registry = mcp_registry
    app.state.skill_registry = skill_registry
    app.state.script_registry = script_registry
    app.state.factory = factory
    app.state.sandbox_manager = sandbox_manager
    app.state.workflow_registry = workflow_manager
    run_manager = RunManager(sandbox_manager, approval_store)
    app.state.run_manager = run_manager

    router: Router | None = None
    embeddings: Embeddings | None = None
    index: InMemoryIndex | None = None
    if routing_settings.enabled:
        try:
            embeddings = Embeddings(client, routing_settings)
            index = InMemoryIndex(embeddings)
            await index_registry(
                registry, embeddings, index, workflows=workflow_manager.current
            )
            router = Router(
                registry,
                embeddings,
                index,
                routing_settings,
                workflows=workflow_manager,
            )
        except Exception:
            embeddings = None
            index = None
            logger.exception("routing index unavailable; falling back to Tier 0")
    if embeddings is not None and index is not None:

        def _reindex() -> None:
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                return
            task = loop.create_task(
                index_registry(
                    registry,
                    embeddings,
                    index,
                    workflows=workflow_manager.current,
                )
            )

            def _log_failure(done) -> None:
                try:
                    done.result()
                except Exception:
                    logger.exception("registry index rebuild failed")

            task.add_done_callback(_log_failure)

        workflow_manager.on_reload = lambda _updated: _reindex()
        if registry_manager is not None:
            registry_manager.on_reload = lambda _snapshot: _reindex()

    async with make_checkpointer() as checkpointer:
        app.state.graph = build_graph(
            registry,
            factory,
            checkpointer,
            router=router,
            mcp_registry=mcp_registry,
            skill_registry=skill_registry,
            authorizer=authorizer,
            approver=approver,
            workflow_registry=workflow_manager,
            sandbox_manager=sandbox_manager,
            prompt_registry=prompt_registry,
        )
        try:
            yield
        finally:
            try:
                await run_manager.cancel_all(actor="system:shutdown")
            finally:
                await sandbox_manager.close_all()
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


@app.exception_handler(AdminAuthorizationError)
async def _admin_authorization_error(_: Request, exc: AdminAuthorizationError) -> JSONResponse:
    return JSONResponse(
        status_code=exc.status_code,
        content={"error": exc.message},
    )


@app.exception_handler(AdminApiError)
async def _admin_api_error(_: Request, exc: AdminApiError) -> JSONResponse:
    return admin_error_response_from_exc(exc)


@app.exception_handler(RequestValidationError)
async def _request_validation_error(
    request: Request, exc: RequestValidationError
) -> Response:
    route = request.scope.get("route")
    route_path = getattr(route, "path", None)
    admin_paths = {getattr(registered, "path", None) for registered in admin.router.routes}
    if route_path in admin_paths:
        detail = "; ".join(
            f"{'.'.join(str(part) for part in error['loc'])}: {error['msg']}"
            for error in exc.errors()
        )
        return admin_error_response(
            422,
            "validation_failed",
            detail=detail or "invalid request",
        )
    return await request_validation_exception_handler(request, exc)


app.include_router(health.router)
app.include_router(models.router)
app.include_router(chat.router)
app.include_router(approvals.router)
app.include_router(conversations.router)
app.include_router(admin.router)
