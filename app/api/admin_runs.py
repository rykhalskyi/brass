"""Admin API routes for active runs and cancellation (Phase 5 / A5.5)."""

from __future__ import annotations

from collections.abc import Awaitable
from datetime import datetime
from typing import TYPE_CHECKING, Annotated, Any, TypeVar

from fastapi import Depends, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from ..config import get_settings
from ..security.admin import AdminPrincipal, AdminRole, require_admin_identity
from ..services.audit import audit_admin_action
from ..services.runs import (
    ACTIVE_STATUSES,
    TERMINAL_STATUSES,
    RunManager,
    RunRecord,
)
from .admin_models import (
    AdminApiError,
    AdminErrorResponse,
    AdminNotFoundError,
    AdminValidationError,
    admin_error_response_from_exc,
)

if TYPE_CHECKING:
    from .admin import AdminRouter

_T = TypeVar("_T")

_RUN_ERROR_RESPONSES: dict[int | str, dict[str, Any]] = {
    404: {"model": AdminErrorResponse},
    422: {"model": AdminErrorResponse},
    500: {"model": AdminErrorResponse},
    503: {"model": AdminErrorResponse},
}
_ALLOWED_STATUS_FILTERS = {"active", "all"} | set(ACTIVE_STATUSES) | set(TERMINAL_STATUSES)


class RunRecordResponse(BaseModel):
    request_id: str
    conversation_id: str | None = None
    workflow_id: str | None = None
    agent_id: str | None = None
    actor: str | None = None
    status: str
    sandbox_id: str | None = None
    approval_id: str | None = None
    trace_id: str | None = None
    trace_url: str | None = None
    cancel_requested: bool
    started_at: datetime
    updated_at: datetime


class RunListResponse(BaseModel):
    items: list[RunRecordResponse]
    total: int


class CancelSkipped(BaseModel):
    request_id: str
    reason: str


class CancelResponse(BaseModel):
    cancelled: int
    request_ids: list[str]
    skipped: list[CancelSkipped]


def _run_manager(request: Request) -> RunManager:
    manager = getattr(request.app.state, "run_manager", None)
    if manager is None:
        raise AdminApiError(
            status_code=503,
            error="run_manager_unavailable",
            detail="run manager is not configured",
        )
    return manager


def _view(record: RunRecord) -> RunRecordResponse:
    payload = record.public_dict()
    settings = get_settings()
    trace_id = payload.get("trace_id")
    base_url = settings.langfuse_public_url or settings.langfuse_base_url
    if trace_id and base_url:
        payload["trace_url"] = f"{base_url.rstrip('/')}/trace/{trace_id}"
    return RunRecordResponse.model_validate(payload)


async def _handle(action: Awaitable[_T]) -> _T | JSONResponse:
    try:
        return await action
    except AdminApiError as exc:
        return admin_error_response_from_exc(exc)


def register_run_routes(router: AdminRouter) -> None:
    """Register active-run inspection and cancellation routes."""
    from .admin import admin_route

    @admin_route(
        router,
        "/runs",
        methods=["GET"],
        role=AdminRole.VIEWER,
        response_model=RunListResponse,
        responses=_RUN_ERROR_RESPONSES,
    )
    async def list_runs(
        request: Request,
        status: Annotated[str | None, Query()] = "active",
        workflow_id: Annotated[str | None, Query()] = None,
        conversation_id: Annotated[str | None, Query()] = None,
    ) -> RunListResponse | JSONResponse:
        async def _run() -> RunListResponse:
            if status is not None and status not in _ALLOWED_STATUS_FILTERS:
                raise AdminValidationError(f"invalid run status filter: {status!r}")
            manager = _run_manager(request)
            records = manager.list_runs(
                status=status,
                workflow_id=workflow_id,
                conversation_id=conversation_id,
            )
            items = [_view(record) for record in records]
            return RunListResponse(items=items, total=len(items))

        return await _handle(_run())

    @admin_route(
        router,
        "/runs/{request_id}",
        methods=["GET"],
        role=AdminRole.VIEWER,
        response_model=RunRecordResponse,
        responses=_RUN_ERROR_RESPONSES,
    )
    async def get_run(
        request_id: str,
        request: Request,
    ) -> RunRecordResponse | JSONResponse:
        async def _run() -> RunRecordResponse:
            record = _run_manager(request).get(request_id)
            if record is None:
                raise AdminNotFoundError(f"run {request_id!r} not found")
            return _view(record)

        return await _handle(_run())

    @admin_route(
        router,
        "/runs/{request_id}/cancel",
        methods=["POST"],
        role=AdminRole.OPERATOR,
        response_model=CancelResponse,
        responses=_RUN_ERROR_RESPONSES,
    )
    async def cancel_run(
        request_id: str,
        request: Request,
        principal: Annotated[AdminPrincipal, Depends(require_admin_identity)],
    ) -> CancelResponse | JSONResponse:
        async def _run() -> CancelResponse:
            manager = _run_manager(request)
            record = manager.get(request_id)
            if record is None:
                audit_admin_action(
                    outcome="denied",
                    actor=principal.actor,
                    role=principal.role.value,
                    resource=f"run:{request_id}",
                    reason="not_found",
                    path=request.url.path,
                    method=request.method,
                )
                raise AdminNotFoundError(f"run {request_id!r} not found")
            outcome = await manager.cancel(request_id, actor=principal.actor)
            cancelled = bool(outcome.cancelled)
            reason = None
            if not cancelled and outcome.skipped:
                reason = outcome.skipped[0].get("reason")
            audit_admin_action(
                outcome="allowed" if cancelled else "denied",
                actor=principal.actor,
                role=principal.role.value,
                resource=f"run:{request_id}",
                reason=reason,
                path=request.url.path,
                method=request.method,
                details={
                    "request_id": record.request_id,
                    "conversation_id": record.conversation_id,
                    "workflow_id": record.workflow_id,
                    "agent_id": record.agent_id,
                    "sandbox_id": record.sandbox_id,
                    "approval_id": record.approval_id,
                    "cancelled": len(outcome.cancelled),
                    "skipped": len(outcome.skipped),
                    "request_ids": outcome.cancelled,
                },
            )
            return CancelResponse.model_validate(outcome.as_dict())

        return await _handle(_run())

    @admin_route(
        router,
        "/runs/cancel-all",
        methods=["POST"],
        role=AdminRole.OPERATOR,
        response_model=CancelResponse,
        responses=_RUN_ERROR_RESPONSES,
    )
    async def cancel_all_runs(
        request: Request,
        principal: Annotated[AdminPrincipal, Depends(require_admin_identity)],
    ) -> CancelResponse | JSONResponse:
        async def _run() -> CancelResponse:
            manager = _run_manager(request)
            outcome = await manager.cancel_all(actor=principal.actor)
            cancelled = bool(outcome.cancelled)
            audit_admin_action(
                outcome="allowed" if cancelled else "denied",
                actor=principal.actor,
                role=principal.role.value,
                resource="runs",
                reason=None if cancelled else "no_active_runs",
                path=request.url.path,
                method=request.method,
                details={
                    "cancelled": len(outcome.cancelled),
                    "skipped": len(outcome.skipped),
                    "request_ids": outcome.cancelled,
                },
            )
            return CancelResponse.model_validate(outcome.as_dict())

        return await _handle(_run())
