"""Lifecycle admin routes: dependency teardown, labels and bulk actions."""

from __future__ import annotations

from collections.abc import Awaitable
from typing import TYPE_CHECKING, Annotated, Any, Literal, TypeVar

from fastapi import Depends, Query, Request
from fastapi.responses import JSONResponse

from ..persistence.registry import RegistryKind, RegistryStore
from ..security.admin import AdminPrincipal, AdminRole, require_admin_identity
from ..services.registry_lifecycle import RegistryLifecycleService
from ..services.registry_runtime import RegistryManager
from .admin_models import (
    AdminApiError,
    AdminErrorResponse,
    AdminValidationError,
    admin_error_response_from_exc,
)

if TYPE_CHECKING:
    from .admin import AdminRouter

_T = TypeVar("_T")

_ERROR_RESPONSES: dict[int | str, dict[str, Any]] = {
    404: {"model": AdminErrorResponse},
    409: {"model": AdminErrorResponse},
    422: {"model": AdminErrorResponse},
    500: {"model": AdminErrorResponse},
    503: {"model": AdminErrorResponse},
}

ENTITY_ROUTES: tuple[tuple[str, RegistryKind], ...] = (
    ("/agents", RegistryKind.AGENT),
    ("/workflows", RegistryKind.WORKFLOW),
    ("/mcp", RegistryKind.MCP),
    ("/skills", RegistryKind.SKILL),
    ("/scripts", RegistryKind.SCRIPT),
    ("/sandbox-profiles", RegistryKind.SANDBOX_PROFILE),
    ("/prompts", RegistryKind.PROMPT),
    ("/model-aliases", RegistryKind.MODEL_ALIAS),
)


def _registry_store(request: Request) -> RegistryStore | None:
    return getattr(request.app.state, "registry_store", None)


def _registry_manager(request: Request) -> RegistryManager | None:
    return getattr(request.app.state, "registry_manager", None)


def _service(request: Request) -> RegistryLifecycleService:
    return RegistryLifecycleService(
        store=_registry_store(request),
        manager=_registry_manager(request),
    )


async def _handle(action: Awaitable[_T]) -> _T | JSONResponse:
    try:
        return await action
    except AdminApiError as exc:
        return admin_error_response_from_exc(exc)


def _payload_dict(payload: Any) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise AdminValidationError("invalid request body")
    return payload


def _bool_field(payload: dict[str, Any], key: str, *, default: bool) -> bool:
    value = payload.get(key, default)
    if not isinstance(value, bool):
        raise AdminValidationError(f"{key} must be a boolean")
    return value


def _selector_field(payload: dict[str, Any]) -> Any:
    selector = payload.get("selector")
    if isinstance(selector, str):
        return [selector]
    if isinstance(selector, list):
        return selector
    return None


def _label_changes(payload: dict[str, Any]) -> tuple[Any, Any]:
    set_labels = payload.get("set")
    remove_labels = payload.get("remove") or []
    if not isinstance(remove_labels, list):
        raise AdminValidationError("remove must be a list of label keys")
    return set_labels, remove_labels


def register_lifecycle_routes(router: AdminRouter) -> None:
    from .admin import admin_route

    @admin_route(
        router,
        "/workflows/{id}/dependencies",
        methods=["GET"],
        role=AdminRole.VIEWER,
        responses=_ERROR_RESPONSES,
    )
    async def workflow_dependencies(id: str, request: Request) -> Any:
        return await _handle(_service(request).dependencies(id))

    @admin_route(
        router,
        "/workflows/{id}/teardown-plan",
        methods=["GET"],
        role=AdminRole.VIEWER,
        responses=_ERROR_RESPONSES,
    )
    async def workflow_teardown_plan(
        id: str,
        request: Request,
        mode: Annotated[Literal["disable", "delete"], Query()] = "disable",
    ) -> Any:
        return await _handle(_service(request).teardown_plan(id, mode))

    async def _teardown(
        id: str,
        mode: str,
        payload: dict[str, Any],
        request: Request,
        principal: AdminPrincipal,
    ) -> Any:
        try:
            body = _payload_dict(payload)
            plan_digest = body.get("plan_digest")
            if plan_digest is not None and not isinstance(plan_digest, str):
                raise AdminValidationError("plan_digest must be a string")
            return await _handle(
                _service(request).execute_teardown(
                    id,
                    mode,
                    plan_digest=plan_digest or "",
                    principal=principal,
                    method=request.method,
                    path=request.url.path,
                )
            )
        except AdminApiError as exc:
            return admin_error_response_from_exc(exc)

    @admin_route(
        router,
        "/workflows/{id}/disable-cascade",
        methods=["POST"],
        role=AdminRole.OPERATOR,
        responses=_ERROR_RESPONSES,
    )
    async def workflow_disable_cascade(
        id: str,
        payload: dict[str, Any],
        request: Request,
        principal: Annotated[AdminPrincipal, Depends(require_admin_identity)],
    ) -> Any:
        return await _teardown(id, "disable", payload, request, principal)

    @admin_route(
        router,
        "/workflows/{id}/delete-cascade",
        methods=["POST"],
        role=AdminRole.ADMIN,
        responses=_ERROR_RESPONSES,
    )
    async def workflow_delete_cascade(
        id: str,
        payload: dict[str, Any],
        request: Request,
        principal: Annotated[AdminPrincipal, Depends(require_admin_identity)],
    ) -> Any:
        return await _teardown(id, "delete", payload, request, principal)

    for path, kind in ENTITY_ROUTES:

        def _make_patch(kind_name: str, target_kind: RegistryKind):
            async def patch_labels(
                id: str,
                payload: dict[str, Any],
                request: Request,
                principal: Annotated[AdminPrincipal, Depends(require_admin_identity)],
            ) -> Any:
                try:
                    body = _payload_dict(payload)
                    set_labels, remove_labels = _label_changes(body)
                    return await _handle(
                        _service(request).update_labels(
                            target_kind,
                            id,
                            set_labels=set_labels,
                            remove_labels=remove_labels,
                            principal=principal,
                            method=request.method,
                            path=request.url.path,
                        )
                    )
                except AdminApiError as exc:
                    return admin_error_response_from_exc(exc)

            patch_labels.__name__ = f"patch_{kind_name}_labels"
            return patch_labels

        patch_endpoint = _make_patch(kind.value, kind)
        admin_route(
            router,
            f"{path}/{{id}}/labels",
            methods=["PATCH"],
            role=AdminRole.ADMIN,
            responses=_ERROR_RESPONSES,
        )(patch_endpoint)

        def _make_bulk(kind_name: str, action_name: str, target_kind: RegistryKind):
            async def bulk_endpoint(
                payload: dict[str, Any],
                request: Request,
                principal: Annotated[AdminPrincipal, Depends(require_admin_identity)],
            ) -> Any:
                try:
                    body = _payload_dict(payload)
                    dry_run = _bool_field(body, "dry_run", default=True)
                    plan_digest = body.get("plan_digest")
                    if plan_digest is not None and not isinstance(plan_digest, str):
                        raise AdminValidationError("plan_digest must be a string")
                    set_labels, remove_labels = _label_changes(body)
                    return await _handle(
                        _service(request).bulk_action(
                            target_kind,
                            action_name,
                            selector=_selector_field(body),
                            dry_run=dry_run,
                            plan_digest=plan_digest,
                            set_labels=set_labels if action_name == "labels" else None,
                            remove_labels=(
                                remove_labels if action_name == "labels" else None
                            ),
                            principal=principal,
                            method=request.method,
                            path=request.url.path,
                        )
                    )
                except AdminApiError as exc:
                    return admin_error_response_from_exc(exc)

            bulk_endpoint.__name__ = f"bulk_{kind_name}_{action_name}"
            return bulk_endpoint

        for action_name, role in (
            ("enable", AdminRole.OPERATOR),
            ("disable", AdminRole.OPERATOR),
            ("delete", AdminRole.ADMIN),
            ("labels", AdminRole.ADMIN),
        ):
            endpoint = _make_bulk(kind.value, action_name, kind)
            admin_route(
                router,
                f"{path}/bulk/{action_name}",
                methods=["POST"],
                role=role,
                responses=_ERROR_RESPONSES,
            )(endpoint)
