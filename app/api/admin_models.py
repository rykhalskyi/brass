"""Shared schemas and error envelope for the Admin API (Phase 5 / A3 & A4)."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from fastapi.responses import JSONResponse
from pydantic import BaseModel, field_validator

from ..persistence.registry import RegistryKind
from ..security.admin import AdminRole


def _normalize_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


class AdminErrorResponse(BaseModel):
    error: str
    detail: str | None = None


class RegistryRecordView(BaseModel):
    kind: RegistryKind
    id: str
    spec: dict[str, Any]
    enabled: bool
    labels: dict[str, str] = {}
    version: int
    source: str
    updated_by: str
    created_at: datetime
    updated_at: datetime

    @field_validator("created_at", "updated_at", mode="after")
    @classmethod
    def _ensure_utc(cls, value: datetime) -> datetime:
        return _normalize_utc(value)


class AdminMeResponse(BaseModel):
    id: str
    role: AdminRole
    actor: str


class RegistryHistoryItemView(RegistryRecordView):
    deleted: bool = False


class RegistryHistoryResponse(BaseModel):
    kind: RegistryKind
    items: list[RegistryHistoryItemView]
    total: int


class RegistryValidateResponse(BaseModel):
    valid: bool = True
    kind: RegistryKind
    id: str
    spec: dict[str, Any]
    enabled: bool | None = None
    labels: dict[str, str] | None = None


class RegistryListResponse(BaseModel):
    kind: RegistryKind
    items: list[RegistryRecordView]
    total: int


class AdminAuditResponse(BaseModel):
    items: list[dict[str, Any]]
    total: int


class RegistryKindCount(BaseModel):
    total: int
    enabled: int


class RegistryKindSummary(BaseModel):
    kind: RegistryKind
    total: int
    enabled: int


class RegistrySummaryResponse(BaseModel):
    backend: str
    items: list[RegistryKindSummary]


class AdminStatusResponse(BaseModel):
    status: str
    version: str
    registry_backend: str
    registry_store: bool
    registry_loaded: bool
    last_reload_error: str | None = None
    counts: dict[str, RegistryKindCount] | None = None


class DeletedResponse(BaseModel):
    deleted: bool


class ReloadResponse(BaseModel):
    reloaded: bool


class AdminApiError(Exception):
    """Domain error rendered with the shared Admin API JSON envelope."""

    def __init__(
        self,
        *,
        status_code: int,
        error: str,
        detail: str | None = None,
        extra: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(detail or error)
        self.status_code = status_code
        self.error = error
        self.detail = detail
        self.extra = extra


class AdminNotFoundError(AdminApiError):
    def __init__(self, detail: str) -> None:
        super().__init__(status_code=404, error="not_found", detail=detail)


class AdminValidationError(AdminApiError):
    def __init__(self, detail: str | None = None) -> None:
        super().__init__(
            status_code=422,
            error="validation_failed",
            detail=detail,
        )


class AdminConflictError(AdminApiError):
    def __init__(self, detail: str | None = None) -> None:
        super().__init__(
            status_code=409,
            error="conflict",
            detail=detail,
        )


class AdminPlanChangedError(AdminApiError):
    def __init__(self, detail: str = "plan changed; preview again") -> None:
        super().__init__(
            status_code=409,
            error="plan_changed",
            detail=detail,
        )


class AdminReloadFailedError(AdminApiError):
    def __init__(self, *, persisted: bool, detail: str | None = None) -> None:
        super().__init__(
            status_code=409,
            error="reload_failed",
            detail=detail,
            extra={"persisted": persisted, "applied": False},
        )


class AdminStoreUnavailableError(AdminApiError):
    def __init__(self, detail: str | None = None) -> None:
        super().__init__(
            status_code=503,
            error="registry_store_unavailable",
            detail=detail,
        )


class AdminInternalError(AdminApiError):
    def __init__(self, detail: str = "internal error") -> None:
        super().__init__(status_code=500, error="internal_error", detail=detail)


def admin_error_response(
    status_code: int,
    error: str,
    *,
    detail: str | None = None,
    extra: dict[str, Any] | None = None,
) -> JSONResponse:
    """Build the shared non-2xx Admin API JSON error envelope."""
    payload: dict[str, Any] = {"error": error}
    if detail is not None:
        payload["detail"] = detail
    if extra:
        payload.update(extra)
    return JSONResponse(status_code=status_code, content=payload)


def admin_error_response_from_exc(exc: AdminApiError) -> JSONResponse:
    return admin_error_response(
        exc.status_code,
        exc.error,
        detail=exc.detail,
        extra=exc.extra,
    )
