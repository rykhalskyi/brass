"""Read-only Admin API inspection service (Phase 5 / A3)."""

from __future__ import annotations

import copy
import logging
import re
from collections.abc import Awaitable, Callable, Sequence
from typing import Any, TypeVar

import psycopg

from .. import __version__
from ..api.admin_models import (
    AdminApiError,
    AdminInternalError,
    AdminNotFoundError,
    AdminStatusResponse,
    AdminStoreUnavailableError,
    AdminValidationError,
    RegistryHistoryItemView,
    RegistryHistoryResponse,
    RegistryKindCount,
    RegistryKindSummary,
    RegistryListResponse,
    RegistryRecordView,
    RegistrySummaryResponse,
)
from ..persistence.registry import RegistryKind, RegistryRecord, RegistryStore
from ..security.admin import AdminPrincipal, AdminRole
from .audit import sanitize_text
from .redaction import _SECRET_VALUE_RE
from .registry_labels import parse_label_selector, selector_matches
from .registry_runtime import RegistryManager

logger = logging.getLogger(__name__)

_T = TypeVar("_T")
_ENV_REDACT_KINDS = frozenset({RegistryKind.MCP, RegistryKind.SANDBOX_PROFILE})
_MAX_STATUS_ERROR_CHARS = 200
_URL_CREDENTIALS_RE = re.compile(r"([a-zA-Z][a-zA-Z0-9+.-]*://)[^/\s@]+@")
_STORE_UNAVAILABLE_ERRORS = (
    psycopg.OperationalError,
    psycopg.InterfaceError,
    OSError,
    TimeoutError,
)


def sanitize_error_text(value: Any, limit: int = _MAX_STATUS_ERROR_CHARS) -> str:
    """Scrub secret-like substrings, URL userinfo, and control characters from error text."""
    scrubbed = _URL_CREDENTIALS_RE.sub(r"\1[redacted]@", str(value))
    scrubbed = _SECRET_VALUE_RE.sub("[redacted]", scrubbed)
    return sanitize_text(scrubbed, limit).strip()


def parse_registry_kind(raw_kind: str) -> RegistryKind:
    """Parse a URL kind string into ``RegistryKind`` or raise 404."""
    try:
        return RegistryKind(raw_kind)
    except ValueError:
        raise AdminNotFoundError(f"registry kind {raw_kind!r} not found") from None


def redact_spec(
    kind: RegistryKind,
    spec: dict[str, Any],
    *,
    role: AdminRole,
) -> dict[str, Any]:
    """Return a deep copy of ``spec`` with secret-capable env maps masked below admin."""
    copied = copy.deepcopy(spec)
    if role != AdminRole.ADMIN and kind in _ENV_REDACT_KINDS:
        env = copied.get("env")
        if isinstance(env, dict):
            copied["env"] = {str(key): "***" for key in env}
    return copied


def to_record_view(
    record: RegistryRecord,
    *,
    role: AdminRole,
) -> RegistryRecordView:
    """Project a stored ``RegistryRecord`` into an API response view."""
    return RegistryRecordView(
        kind=record.kind,
        id=record.id,
        spec=redact_spec(record.kind, record.spec, role=role),
        enabled=record.enabled,
        labels=dict(record.labels),
        version=record.version,
        source=record.source,
        updated_by=record.updated_by,
        created_at=record.created_at,
        updated_at=record.updated_at,
    )


def to_history_item_view(
    record: RegistryRecord,
    *,
    role: AdminRole,
) -> RegistryHistoryItemView:
    """Project a stored version/tombstone into the history response item."""
    return RegistryHistoryItemView(
        **to_record_view(record, role=role).model_dump(),
        deleted=record.deleted,
    )


async def _call_store(operation: Callable[[], Awaitable[_T]]) -> _T:
    try:
        return await operation()
    except AdminApiError:
        raise
    except _STORE_UNAVAILABLE_ERRORS as exc:
        logger.warning("registry store unavailable during admin read: %s", type(exc).__name__)
        raise AdminStoreUnavailableError() from exc
    except Exception as exc:
        logger.exception("unexpected registry store error during admin read")
        raise AdminInternalError() from exc


def _require_store(store: RegistryStore | None) -> RegistryStore:
    if store is None:
        raise AdminStoreUnavailableError()
    return store


async def _collect_kind_counts(store: RegistryStore) -> list[RegistryKindSummary]:
    summaries: list[RegistryKindSummary] = []
    for kind in RegistryKind:

        async def _list_kind(target_kind: RegistryKind = kind) -> list[RegistryRecord]:
            return await store.list_records(target_kind, include_disabled=True)

        records = await _call_store(_list_kind)
        enabled_count = sum(1 for record in records if record.enabled)
        summaries.append(
            RegistryKindSummary(
                kind=kind,
                total=len(records),
                enabled=enabled_count,
            )
        )
    return summaries


async def list_registry_records(
    store: RegistryStore | None,
    kind: RegistryKind,
    *,
    principal: AdminPrincipal,
    enabled: bool | None = None,
    labels: Sequence[str] | None = None,
) -> RegistryListResponse:
    """List stored records for ``kind`` with deterministic id ordering."""
    try:
        selector = parse_label_selector(labels)
    except ValueError as exc:
        raise AdminValidationError(str(exc)) from exc
    active_store = _require_store(store)
    include_disabled = enabled is not True
    records = await _call_store(
        lambda: active_store.list_records(kind, include_disabled=include_disabled)
    )
    if enabled is False:
        records = [record for record in records if not record.enabled]
    elif enabled is True:
        records = [record for record in records if record.enabled]
    if selector:
        records = [record for record in records if selector_matches(record.labels, selector)]
    ordered = sorted(records, key=lambda record: record.id)
    items = [to_record_view(record, role=principal.role) for record in ordered]
    return RegistryListResponse(kind=kind, items=items, total=len(items))


async def get_registry_record(
    store: RegistryStore | None,
    kind: RegistryKind,
    record_id: str,
    *,
    principal: AdminPrincipal,
) -> RegistryRecordView:
    """Fetch a single stored record or raise 404."""
    active_store = _require_store(store)
    record = await _call_store(lambda: active_store.get(kind, record_id))
    if record is None:
        raise AdminNotFoundError(f"{kind.value} {record_id!r} not found")
    return to_record_view(record, role=principal.role)


async def get_registry_history(
    store: RegistryStore | None,
    kind: RegistryKind,
    record_id: str,
    *,
    principal: AdminPrincipal,
) -> RegistryHistoryResponse:
    """Fetch the version history (including tombstones) for a single record."""
    active_store = _require_store(store)
    records = await _call_store(lambda: active_store.history(kind, record_id))
    if not records:
        raise AdminNotFoundError(f"{kind.value} {record_id!r} not found")
    items = [to_history_item_view(record, role=principal.role) for record in records]
    return RegistryHistoryResponse(kind=kind, items=items, total=len(items))


async def summarize_registries(
    store: RegistryStore | None,
    *,
    backend: str = "postgres",
) -> RegistrySummaryResponse:
    """Summarize total and enabled record counts across all ``RegistryKind`` values."""
    active_store = _require_store(store)
    items = await _collect_kind_counts(active_store)
    return RegistrySummaryResponse(backend=backend, items=items)


def _is_manager_loaded(manager: RegistryManager | None) -> bool:
    if manager is None:
        return False
    try:
        _ = manager.current
    except RuntimeError:
        return False
    return True


async def get_admin_status(
    *,
    store: RegistryStore | None,
    manager: RegistryManager | None,
    live_registry_present: bool,
    registry_backend: str,
) -> AdminStatusResponse:
    """Build service/registry health summary for postgres or yaml mode."""
    if store is None:
        loaded = live_registry_present
        return AdminStatusResponse(
            status="ok" if loaded else "degraded",
            version=__version__,
            registry_backend=registry_backend,
            registry_store=False,
            registry_loaded=loaded,
            last_reload_error=None,
            counts=None,
        )

    loaded = _is_manager_loaded(manager)
    raw_error = getattr(manager, "last_error", None) if manager is not None else None
    last_reload_error = (
        (sanitize_error_text(raw_error) or type(raw_error).__name__)
        if raw_error is not None
        else None
    )
    counts: dict[str, RegistryKindCount] | None = None
    store_reachable = True
    try:
        summaries = await _collect_kind_counts(store)
        counts = {
            summary.kind.value: RegistryKindCount(
                total=summary.total,
                enabled=summary.enabled,
            )
            for summary in summaries
        }
    except AdminStoreUnavailableError:
        store_reachable = False
        if last_reload_error is None:
            last_reload_error = "registry store unavailable"

    healthy = store_reachable and loaded and last_reload_error is None
    return AdminStatusResponse(
        status="ok" if healthy else "degraded",
        version=__version__,
        registry_backend=registry_backend,
        registry_store=True,
        registry_loaded=loaded,
        last_reload_error=last_reload_error,
        counts=counts,
    )
