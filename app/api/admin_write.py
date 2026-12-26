"""Admin API write routes (Phase 5 / A4)."""

from __future__ import annotations

from collections.abc import Awaitable
from typing import TYPE_CHECKING, Annotated, Any, Literal, TypeVar

from fastapi import Depends, Query, Request
from fastapi.responses import JSONResponse

from ..persistence.registry import RegistryKind, RegistryStore
from ..security.admin import AdminPrincipal, AdminRole, require_admin_identity
from ..services.registry_admin import RegistryAdminService
from ..services.registry_runtime import RegistryManager
from .admin_models import (
    AdminApiError,
    AdminErrorResponse,
    DeletedResponse,
    RegistryRecordView,
    RegistryValidateResponse,
    ReloadResponse,
    admin_error_response_from_exc,
)

if TYPE_CHECKING:
    from .admin import AdminRouter

_T = TypeVar("_T")

_WRITE_ERROR_RESPONSES: dict[int | str, dict[str, Any]] = {
    404: {"model": AdminErrorResponse},
    409: {"model": AdminErrorResponse},
    422: {"model": AdminErrorResponse},
    500: {"model": AdminErrorResponse},
    503: {"model": AdminErrorResponse},
}

CORE_WRITE_ROUTES: tuple[tuple[str, RegistryKind], ...] = (
    ("/agents", RegistryKind.AGENT),
    ("/workflows", RegistryKind.WORKFLOW),
    ("/mcp", RegistryKind.MCP),
    ("/skills", RegistryKind.SKILL),
    ("/scripts", RegistryKind.SCRIPT),
    ("/sandbox-profiles", RegistryKind.SANDBOX_PROFILE),
)

ENTITY_WRITE_ROUTES: tuple[tuple[str, RegistryKind], ...] = (
    ("/prompts", RegistryKind.PROMPT),
    ("/model-aliases", RegistryKind.MODEL_ALIAS),
)

FIXED_CONFIG_ROUTES: tuple[tuple[str, RegistryKind], ...] = (
    ("/config/security-policy", RegistryKind.SECURITY_POLICY),
    ("/config/routing-settings", RegistryKind.ROUTING_SETTINGS),
    ("/config/sandbox-settings", RegistryKind.SANDBOX_SETTINGS),
)


def _registry_store(request: Request) -> RegistryStore | None:
    return getattr(request.app.state, "registry_store", None)


def _registry_manager(request: Request) -> RegistryManager | None:
    return getattr(request.app.state, "registry_manager", None)


def _service(request: Request) -> RegistryAdminService:
    return RegistryAdminService(
        store=_registry_store(request),
        manager=_registry_manager(request),
    )


async def _handle_write(action: Awaitable[_T]) -> _T | JSONResponse:
    try:
        return await action
    except AdminApiError as exc:
        return admin_error_response_from_exc(exc)


def _register_entity_routes(
    router: AdminRouter,
    path: str,
    kind: RegistryKind,
) -> None:
    from .admin import admin_route

    async def create_record(
        payload: dict[str, Any],
        request: Request,
        principal: Annotated[AdminPrincipal, Depends(require_admin_identity)],
    ) -> RegistryRecordView | JSONResponse:
        return await _handle_write(
            _service(request).create(
                kind,
                payload,
                principal=principal,
                method=request.method,
                path=request.url.path,
            )
        )

    async def update_record(
        id: str,
        payload: dict[str, Any],
        request: Request,
        principal: Annotated[AdminPrincipal, Depends(require_admin_identity)],
    ) -> RegistryRecordView | JSONResponse:
        return await _handle_write(
            _service(request).update(
                kind,
                id,
                payload,
                principal=principal,
                method=request.method,
                path=request.url.path,
            )
        )

    async def delete_record(
        id: str,
        request: Request,
        principal: Annotated[AdminPrincipal, Depends(require_admin_identity)],
    ) -> DeletedResponse | JSONResponse:
        async def _run() -> DeletedResponse:
            await _service(request).delete(
                kind,
                id,
                principal=principal,
                method=request.method,
                path=request.url.path,
            )
            return DeletedResponse(deleted=True)

        return await _handle_write(_run())

    async def enable_record(
        id: str,
        request: Request,
        principal: Annotated[AdminPrincipal, Depends(require_admin_identity)],
    ) -> RegistryRecordView | JSONResponse:
        return await _handle_write(
            _service(request).set_enabled(
                kind,
                id,
                enabled=True,
                principal=principal,
                method=request.method,
                path=request.url.path,
            )
        )

    async def disable_record(
        id: str,
        request: Request,
        principal: Annotated[AdminPrincipal, Depends(require_admin_identity)],
    ) -> RegistryRecordView | JSONResponse:
        return await _handle_write(
            _service(request).set_enabled(
                kind,
                id,
                enabled=False,
                principal=principal,
                method=request.method,
                path=request.url.path,
            )
        )

    async def validate_record(
        payload: dict[str, Any],
        request: Request,
        principal: Annotated[AdminPrincipal, Depends(require_admin_identity)],
        mode: Annotated[Literal["auto", "create", "update"], Query()] = "auto",
    ) -> RegistryValidateResponse | JSONResponse:
        return await _handle_write(
            _service(request).validate(
                kind,
                payload,
                mode=mode,
                principal=principal,
                method=request.method,
                path=request.url.path,
            )
        )

    create_record.__name__ = f"create_{kind.value}_record"
    update_record.__name__ = f"update_{kind.value}_record"
    delete_record.__name__ = f"delete_{kind.value}_record"
    enable_record.__name__ = f"enable_{kind.value}_record"
    disable_record.__name__ = f"disable_{kind.value}_record"
    validate_record.__name__ = f"validate_{kind.value}_record"

    admin_route(
        router,
        f"{path}/validate",
        methods=["POST"],
        role=AdminRole.ADMIN,
        response_model=RegistryValidateResponse,
        responses=_WRITE_ERROR_RESPONSES,
    )(validate_record)
    admin_route(
        router,
        path,
        methods=["POST"],
        role=AdminRole.ADMIN,
        status_code=201,
        response_model=RegistryRecordView,
        responses=_WRITE_ERROR_RESPONSES,
    )(create_record)
    admin_route(
        router,
        f"{path}/{{id}}",
        methods=["PUT"],
        role=AdminRole.ADMIN,
        response_model=RegistryRecordView,
        responses=_WRITE_ERROR_RESPONSES,
    )(update_record)
    admin_route(
        router,
        f"{path}/{{id}}",
        methods=["DELETE"],
        role=AdminRole.ADMIN,
        response_model=DeletedResponse,
        responses=_WRITE_ERROR_RESPONSES,
    )(delete_record)
    admin_route(
        router,
        f"{path}/{{id}}/enable",
        methods=["POST"],
        role=AdminRole.OPERATOR,
        response_model=RegistryRecordView,
        responses=_WRITE_ERROR_RESPONSES,
    )(enable_record)
    admin_route(
        router,
        f"{path}/{{id}}/disable",
        methods=["POST"],
        role=AdminRole.OPERATOR,
        response_model=RegistryRecordView,
        responses=_WRITE_ERROR_RESPONSES,
    )(disable_record)


def _register_fixed_config_routes(
    router: AdminRouter,
    path: str,
    kind: RegistryKind,
) -> None:
    from .admin import admin_route

    async def update_config(
        payload: dict[str, Any],
        request: Request,
        principal: Annotated[AdminPrincipal, Depends(require_admin_identity)],
    ) -> RegistryRecordView | JSONResponse:
        return await _handle_write(
            _service(request).update(
                kind,
                "default",
                payload,
                principal=principal,
                method=request.method,
                path=request.url.path,
            )
        )

    async def validate_config(
        payload: dict[str, Any],
        request: Request,
        principal: Annotated[AdminPrincipal, Depends(require_admin_identity)],
        mode: Annotated[Literal["auto", "create", "update"], Query()] = "auto",
    ) -> RegistryValidateResponse | JSONResponse:
        return await _handle_write(
            _service(request).validate(
                kind,
                payload,
                mode=mode,
                principal=principal,
                method=request.method,
                path=request.url.path,
            )
        )

    update_config.__name__ = f"update_{kind.value}_config"
    validate_config.__name__ = f"validate_{kind.value}_config"
    admin_route(
        router,
        f"{path}/validate",
        methods=["POST"],
        role=AdminRole.ADMIN,
        response_model=RegistryValidateResponse,
        responses=_WRITE_ERROR_RESPONSES,
    )(validate_config)
    admin_route(
        router,
        path,
        methods=["PUT"],
        role=AdminRole.ADMIN,
        response_model=RegistryRecordView,
        responses=_WRITE_ERROR_RESPONSES,
    )(update_config)


def register_write_routes(router: AdminRouter) -> None:
    """Register all A4 write routes on ``router``."""
    from .admin import admin_route

    for path, kind in CORE_WRITE_ROUTES:
        _register_entity_routes(router, path, kind)
    for path, kind in ENTITY_WRITE_ROUTES:
        _register_entity_routes(router, path, kind)
    for path, kind in FIXED_CONFIG_ROUTES:
        _register_fixed_config_routes(router, path, kind)

    @admin_route(
        router,
        "/registry/reload",
        methods=["POST"],
        role=AdminRole.OPERATOR,
        response_model=ReloadResponse,
        responses=_WRITE_ERROR_RESPONSES,
    )
    async def reload_registry(
        request: Request,
        principal: Annotated[AdminPrincipal, Depends(require_admin_identity)],
    ) -> ReloadResponse | JSONResponse:
        async def _run() -> ReloadResponse:
            await _service(request).reload(
                principal=principal,
                method=request.method,
                path=request.url.path,
            )
            return ReloadResponse(reloaded=True)

        return await _handle_write(_run())
