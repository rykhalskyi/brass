"""Admin API read routes (Phase 5 / A3)."""

from __future__ import annotations

from collections.abc import Awaitable
from typing import TYPE_CHECKING, Annotated, Any, TypeVar

from fastapi import Depends, Query, Request
from fastapi.responses import JSONResponse

from ..config import get_settings
from ..persistence.registry import RegistryKind, RegistryStore
from ..security.admin import AdminPrincipal, AdminRole, require_admin_identity
from ..services.audit import recent_audit_events
from ..services.registry_read import (
    get_admin_status,
    get_registry_history,
    get_registry_record,
    list_registry_records,
    parse_registry_kind,
    summarize_registries,
)
from ..services.registry_runtime import RegistryManager
from .admin_models import (
    AdminApiError,
    AdminAuditResponse,
    AdminErrorResponse,
    AdminMeResponse,
    AdminStatusResponse,
    RegistryHistoryResponse,
    RegistryListResponse,
    RegistryRecordView,
    RegistrySummaryResponse,
    admin_error_response_from_exc,
)

if TYPE_CHECKING:
    from .admin import AdminRouter

_T = TypeVar("_T")
_STORE_ERROR_RESPONSES: dict[int | str, dict[str, Any]] = {
    500: {"model": AdminErrorResponse},
    503: {"model": AdminErrorResponse},
}
_DETAIL_ERROR_RESPONSES: dict[int | str, dict[str, Any]] = {
    404: {"model": AdminErrorResponse},
    **_STORE_ERROR_RESPONSES,
}
_STATUS_ERROR_RESPONSES: dict[int | str, dict[str, Any]] = {
    500: {"model": AdminErrorResponse},
}

CORE_KIND_ROUTES: tuple[tuple[str, RegistryKind], ...] = (
    ("/agents", RegistryKind.AGENT),
    ("/workflows", RegistryKind.WORKFLOW),
    ("/mcp", RegistryKind.MCP),
    ("/skills", RegistryKind.SKILL),
    ("/scripts", RegistryKind.SCRIPT),
    ("/sandbox-profiles", RegistryKind.SANDBOX_PROFILE),
)
EXTENDED_ENTITY_ROUTES: tuple[tuple[str, RegistryKind], ...] = (
    ("/prompts", RegistryKind.PROMPT),
    ("/model-aliases", RegistryKind.MODEL_ALIAS),
)


def _registry_store(request: Request) -> RegistryStore | None:
    return getattr(request.app.state, "registry_store", None)


def _registry_manager(request: Request) -> RegistryManager | None:
    return getattr(request.app.state, "registry_manager", None)


def _resolve_registry_backend(request: Request, store: RegistryStore | None) -> str:
    configured = getattr(request.app.state, "registry_backend", None)
    if store is not None:
        if isinstance(configured, str) and configured and configured != "yaml":
            return configured
        return "postgres"
    if isinstance(configured, str) and configured:
        return configured
    return get_settings().registry_backend


async def _handle_read(action: Awaitable[_T]) -> _T | JSONResponse:
    try:
        return await action
    except AdminApiError as exc:
        return admin_error_response_from_exc(exc)


def _register_kind_read_routes(router: AdminRouter, path: str, kind: RegistryKind) -> None:
    from .admin import admin_route

    async def list_kind_records(
        request: Request,
        principal: Annotated[AdminPrincipal, Depends(require_admin_identity)],
        enabled: Annotated[bool | None, Query()] = None,
        label: Annotated[list[str] | None, Query()] = None,
    ) -> RegistryListResponse | JSONResponse:
        return await _handle_read(
            list_registry_records(
                _registry_store(request),
                kind,
                principal=principal,
                enabled=enabled,
                labels=label,
            )
        )

    async def get_kind_record(
        id: str,
        request: Request,
        principal: Annotated[AdminPrincipal, Depends(require_admin_identity)],
    ) -> RegistryRecordView | JSONResponse:
        return await _handle_read(
            get_registry_record(
                _registry_store(request),
                kind,
                id,
                principal=principal,
            )
        )

    async def get_kind_history(
        id: str,
        request: Request,
        principal: Annotated[AdminPrincipal, Depends(require_admin_identity)],
    ) -> RegistryHistoryResponse | JSONResponse:
        return await _handle_read(
            get_registry_history(
                _registry_store(request),
                kind,
                id,
                principal=principal,
            )
        )

    list_kind_records.__name__ = f"list_{kind.value}_records"
    get_kind_record.__name__ = f"get_{kind.value}_record"
    get_kind_history.__name__ = f"get_{kind.value}_history"

    admin_route(
        router,
        path,
        methods=["GET"],
        role=AdminRole.VIEWER,
        response_model=RegistryListResponse,
        responses=_STORE_ERROR_RESPONSES,
    )(list_kind_records)
    admin_route(
        router,
        f"{path}/{{id}}",
        methods=["GET"],
        role=AdminRole.VIEWER,
        response_model=RegistryRecordView,
        responses=_DETAIL_ERROR_RESPONSES,
    )(get_kind_record)
    admin_route(
        router,
        f"{path}/{{id}}/history",
        methods=["GET"],
        role=AdminRole.VIEWER,
        response_model=RegistryHistoryResponse,
        responses=_DETAIL_ERROR_RESPONSES,
    )(get_kind_history)


def register_read_routes(router: AdminRouter) -> None:
    """Register all A3 read-only inspection routes on ``router``."""
    from .admin import admin_route

    for path, kind in (*CORE_KIND_ROUTES, *EXTENDED_ENTITY_ROUTES):
        _register_kind_read_routes(router, path, kind)

    @admin_route(
        router,
        "/me",
        methods=["GET"],
        role=AdminRole.VIEWER,
        response_model=AdminMeResponse,
    )
    async def admin_me(
        principal: Annotated[AdminPrincipal, Depends(require_admin_identity)],
    ) -> AdminMeResponse:
        return AdminMeResponse(
            id=principal.id,
            role=principal.role,
            actor=principal.actor,
        )

    @admin_route(
        router,
        "/registries",
        methods=["GET"],
        role=AdminRole.VIEWER,
        response_model=RegistrySummaryResponse,
        responses=_STORE_ERROR_RESPONSES,
    )
    async def list_registries(request: Request) -> Any:
        store = _registry_store(request)
        backend = _resolve_registry_backend(request, store)
        return await _handle_read(summarize_registries(store, backend=backend))

    @admin_route(
        router,
        "/registries/{kind}",
        methods=["GET"],
        role=AdminRole.VIEWER,
        response_model=RegistryListResponse,
        responses=_DETAIL_ERROR_RESPONSES,
    )
    async def list_registry_by_kind(
        kind: str,
        request: Request,
        principal: Annotated[AdminPrincipal, Depends(require_admin_identity)],
        enabled: Annotated[bool | None, Query()] = None,
        label: Annotated[list[str] | None, Query()] = None,
    ) -> Any:
        async def _run() -> RegistryListResponse:
            registry_kind = parse_registry_kind(kind)
            return await list_registry_records(
                _registry_store(request),
                registry_kind,
                principal=principal,
                enabled=enabled,
                labels=label,
            )

        return await _handle_read(_run())

    @admin_route(
        router,
        "/audit",
        methods=["GET"],
        role=AdminRole.VIEWER,
        response_model=AdminAuditResponse,
    )
    async def list_audit_events(
        limit: Annotated[int, Query(ge=1, le=500)] = 100,
        event: Annotated[str | None, Query(max_length=128)] = None,
    ) -> AdminAuditResponse:
        items, total = recent_audit_events(limit=limit, event=event)
        return AdminAuditResponse(items=items, total=total)

    @admin_route(
        router,
        "/status",
        methods=["GET"],
        role=AdminRole.VIEWER,
        response_model=AdminStatusResponse,
        responses=_STATUS_ERROR_RESPONSES,
    )
    async def admin_status(request: Request) -> AdminStatusResponse | JSONResponse:
        store = _registry_store(request)
        manager = _registry_manager(request)
        live_registry_present = getattr(request.app.state, "registry", None) is not None
        backend = _resolve_registry_backend(request, store)
        return await _handle_read(
            get_admin_status(
                store=store,
                manager=manager,
                live_registry_present=live_registry_present,
                registry_backend=backend,
            )
        )
