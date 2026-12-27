"""Admin API routes for the durable approvals queue (Phase 5 / A6 Monitor)."""

from __future__ import annotations

from collections.abc import Awaitable
from datetime import datetime
from typing import TYPE_CHECKING, Annotated, Any, Literal, TypeVar

from fastapi import Depends, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from ..persistence.approvals import ApprovalRecord, ApprovalStore
from ..security.admin import AdminPrincipal, AdminRole, require_admin_identity
from .admin_models import (
    AdminApiError,
    AdminConflictError,
    AdminErrorResponse,
    AdminNotFoundError,
    admin_error_response_from_exc,
)
from .approvals import (
    _decide,
    _decision_response,
    _run_is_cancelled,
    retry_failed_resume,
)

if TYPE_CHECKING:
    from .admin import AdminRouter

_T = TypeVar("_T")

_APPROVAL_ERROR_RESPONSES: dict[int | str, dict[str, Any]] = {
    404: {"model": AdminErrorResponse},
    409: {"model": AdminErrorResponse},
    422: {"model": AdminErrorResponse},
    500: {"model": AdminErrorResponse},
    503: {"model": AdminErrorResponse},
}


class ApprovalView(BaseModel):
    id: str
    status: str
    request_id: str | None = None
    conversation_id: str | None = None
    actor: str
    agent_id: str
    workflow_id: str | None = None
    node_id: str | None = None
    call_id: str | None = None
    sandbox_id: str | None = None
    server: str
    tool: str
    preview: dict[str, Any]
    created_at: datetime
    expires_at: datetime
    decided_by: str | None = None
    decided_at: datetime | None = None
    reason: str
    resume_status: str


class AdminApprovalListResponse(BaseModel):
    approvals: list[ApprovalView]
    total: int


class AdminApprovalDecisionRequest(BaseModel):
    decision: Literal["approve", "deny"]
    reason: str | None = Field(default=None, max_length=500)


class AdminApprovalDecisionResponse(BaseModel):
    approval: ApprovalView
    decision: str
    status: str | None = None
    final: str | None = None
    result: dict[str, Any] | None = None


def _approval_store(request: Request) -> ApprovalStore:
    store = getattr(request.app.state, "approval_store", None)
    if store is None:
        raise AdminApiError(
            status_code=503,
            error="approval_store_unavailable",
            detail="approval store is not configured",
        )
    return store


async def _handle(action: Awaitable[_T]) -> _T | JSONResponse:
    try:
        return await action
    except AdminApiError as exc:
        return admin_error_response_from_exc(exc)


async def _get_record(store: ApprovalStore, approval_id: str) -> ApprovalRecord:
    try:
        record = await store.get(approval_id)
    except Exception as exc:
        raise AdminApiError(
            status_code=503,
            error="approval_store_unavailable",
            detail="approval store is unavailable",
        ) from exc
    if record is None:
        raise AdminNotFoundError(f"approval {approval_id!r} not found")
    return record


def _decision_error(code: int, message: str) -> AdminApiError:
    if code == 404:
        return AdminNotFoundError(message)
    if code == 409:
        return AdminConflictError(message)
    return AdminApiError(status_code=code, error="approval_error", detail=message)


def register_admin_approval_routes(router: AdminRouter) -> None:
    """Register read/decide approval routes on the admin router."""
    from .admin import admin_route

    @admin_route(
        router,
        "/admin/approvals",
        methods=["GET"],
        role=AdminRole.VIEWER,
        response_model=AdminApprovalListResponse,
        responses=_APPROVAL_ERROR_RESPONSES,
    )
    async def list_admin_approvals(
        request: Request,
        status: Annotated[str | None, Query()] = "pending",
        limit: Annotated[int, Query(ge=1, le=500)] = 100,
    ) -> AdminApprovalListResponse | JSONResponse:
        async def _run() -> AdminApprovalListResponse:
            store = _approval_store(request)
            status_filter = None if status in (None, "", "all") else status
            try:
                records = await store.list(status=status_filter, limit=limit)
                total = await store.count(status=status_filter)
            except Exception as exc:
                raise AdminApiError(
                    status_code=503,
                    error="approval_store_unavailable",
                    detail="approval store is unavailable",
                ) from exc
            return AdminApprovalListResponse(
                approvals=[
                    ApprovalView.model_validate(record.public_dict())
                    for record in records
                ],
                total=total,
            )

        return await _handle(_run())

    @admin_route(
        router,
        "/admin/approvals/{approval_id}",
        methods=["GET"],
        role=AdminRole.VIEWER,
        response_model=ApprovalView,
        responses=_APPROVAL_ERROR_RESPONSES,
    )
    async def get_admin_approval(
        approval_id: str,
        request: Request,
    ) -> ApprovalView | JSONResponse:
        async def _run() -> ApprovalView:
            record = await _get_record(_approval_store(request), approval_id)
            return ApprovalView.model_validate(record.public_dict())

        return await _handle(_run())

    @admin_route(
        router,
        "/admin/approvals/{approval_id}/decision",
        methods=["POST"],
        role=AdminRole.ADMIN,
        response_model=AdminApprovalDecisionResponse,
        responses=_APPROVAL_ERROR_RESPONSES,
    )
    async def decide_admin_approval(
        approval_id: str,
        body: AdminApprovalDecisionRequest,
        request: Request,
        principal: Annotated[AdminPrincipal, Depends(require_admin_identity)],
    ) -> AdminApprovalDecisionResponse | JSONResponse:
        async def _run() -> AdminApprovalDecisionResponse:
            store = _approval_store(request)
            record = await _get_record(store, approval_id)
            if record.status == "cancelled":
                raise AdminConflictError("approval cancelled")
            if _run_is_cancelled(request, record):
                raise AdminConflictError("run cancelled")
            if record.status == "expired":
                raise AdminConflictError("approval expired")
            if record.status in ("approved", "denied"):
                expected = "approve" if record.status == "approved" else "deny"
                if body.decision != expected:
                    raise AdminConflictError("approval already decided")
                if (
                    record.resume_status == "failed"
                    and record.consumed_at is None
                    and record.continuation
                ):
                    response = await retry_failed_resume(
                        request,
                        record,
                        decision=body.decision,
                        actor=principal.actor,
                        auth_method="admin_bearer",
                    )
                    return AdminApprovalDecisionResponse.model_validate(response)
                if record.consumed_at is not None:
                    raise AdminConflictError("approval decision already used")
                raise AdminConflictError("approval already decided")
            updated, resumed, error = await _decide(
                request,
                record,
                decision=body.decision,
                reason=(body.reason or "").strip(),
                actor=principal.actor,
                auth_method="admin_bearer",
            )
            if error is not None:
                raise _decision_error(error[0], error[1])
            if updated is None:
                raise AdminConflictError("approval could not be decided")
            return AdminApprovalDecisionResponse.model_validate(
                _decision_response(updated, body.decision, resumed)
            )

        return await _handle(_run())
