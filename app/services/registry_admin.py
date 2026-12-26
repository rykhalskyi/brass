"""Admin API write service (Phase 5 / A4).

Implements the shared validate -> persist -> reload/apply -> audit pipeline for
core registry records and extended configuration records.
"""

from __future__ import annotations

import copy
import logging
from collections.abc import Awaitable, Callable, Sequence
from typing import Any, TypeVar

import psycopg

from ..api.admin_models import (
    AdminApiError,
    AdminConflictError,
    AdminInternalError,
    AdminNotFoundError,
    AdminReloadFailedError,
    AdminStoreUnavailableError,
    AdminValidationError,
    RegistryRecordView,
    RegistryValidateResponse,
)
from ..persistence.registry import (
    RegistryConflict,
    RegistryKind,
    RegistryNotFound,
    RegistryRecord,
    RegistryStore,
    utcnow,
)
from ..security.admin import AdminPrincipal
from .audit import audit_admin_action
from .registry_read import sanitize_error_text, to_record_view
from .registry_runtime import RegistryManager
from .registry_validation import (
    ENABLED_KINDS,
    FIXED_CONFIG_KINDS,
    TOGGLEABLE_KINDS,
    parse_write_payload,
    valid_id,
    validate_candidate_records,
)

logger = logging.getLogger(__name__)

_T = TypeVar("_T")

_STORE_UNAVAILABLE_ERRORS = (
    psycopg.OperationalError,
    psycopg.InterfaceError,
    OSError,
    TimeoutError,
)


def _resource_name(kind: RegistryKind, record_id: Any) -> str:
    if valid_id(record_id):
        return f"{kind.value}:{record_id}"
    return kind.value


class RegistryAdminService:
    def __init__(
        self,
        *,
        store: RegistryStore | None,
        manager: RegistryManager | None,
    ) -> None:
        self._store = store
        self._manager = manager

    async def create(
        self,
        kind: RegistryKind,
        payload: dict[str, Any],
        *,
        principal: AdminPrincipal,
        method: str,
        path: str,
    ) -> RegistryRecordView:
        raw_id = payload.get("id") if isinstance(payload, dict) else None
        resource = _resource_name(kind, raw_id)

        async def _action() -> RegistryRecordView:
            store, manager = self._require_runtime()
            if kind in FIXED_CONFIG_KINDS:
                raise AdminValidationError("fixed configuration records cannot be created")
            record_id = self._require_payload_id(payload)
            async with store.write_lock():
                candidate = self._index_records(await self._load_records(store))
                if (kind, record_id) in candidate:
                    raise AdminConflictError(f"{kind.value} {record_id!r} already exists")
                spec, enabled_value, labels_value = parse_write_payload(
                    kind,
                    payload,
                    record_id=record_id,
                    creating=True,
                )
                enabled = True if enabled_value is None else bool(enabled_value)
                labels = {} if labels_value is None else labels_value
                candidate[(kind, record_id)] = RegistryRecord(
                    kind=kind,
                    id=record_id,
                    spec=spec,
                    enabled=enabled,
                    labels=labels,
                    version=1,
                    source="api",
                    updated_by=principal.actor,
                )
                validate_candidate_records(
                    list(candidate.values()),
                    base_sandbox_config=manager.base_sandbox_config,
                    build_snapshot=manager.build_candidate_snapshot,
                )
                record = await self._store_call(
                    lambda: store.create(
                        RegistryRecord(
                            kind=kind,
                            id=record_id,
                            spec=spec,
                            enabled=enabled,
                            labels=labels,
                            source="api",
                            updated_by=principal.actor,
                        )
                    )
                )
                await self._apply_reload(manager, persisted=True)
                return to_record_view(record, role=principal.role)

        return await self._audited(
            principal=principal,
            method=method,
            path=path,
            resource=resource,
            action=_action,
        )

    async def update(
        self,
        kind: RegistryKind,
        record_id: str,
        payload: dict[str, Any],
        *,
        principal: AdminPrincipal,
        method: str,
        path: str,
    ) -> RegistryRecordView:
        resource = _resource_name(kind, record_id)

        async def _action() -> RegistryRecordView:
            store, manager = self._require_runtime()
            self._require_id(record_id)
            if kind in FIXED_CONFIG_KINDS and record_id != "default":
                raise AdminNotFoundError("record not found")
            if not isinstance(payload, dict):
                raise AdminValidationError("invalid request body")
            if "id" in payload and payload["id"] != record_id:
                raise AdminValidationError("body id does not match path id")
            async with store.write_lock():
                candidate = self._index_records(await self._load_records(store))
                key = (kind, record_id)
                existing = candidate.get(key)
                if existing is None:
                    raise AdminNotFoundError("record not found")
                spec, enabled_override, labels_override = parse_write_payload(
                    kind,
                    payload,
                    record_id=record_id,
                    creating=False,
                )
                effective_enabled = (
                    existing.enabled if enabled_override is None else bool(enabled_override)
                )
                effective_labels = existing.labels if labels_override is None else labels_override
                if kind in ENABLED_KINDS:
                    spec["enabled"] = effective_enabled
                candidate[key] = RegistryRecord(
                    kind=kind,
                    id=record_id,
                    spec=spec,
                    enabled=effective_enabled,
                    labels=effective_labels,
                    version=existing.version + 1,
                    source="api",
                    updated_by=principal.actor,
                    created_at=existing.created_at,
                    updated_at=utcnow(),
                )
                validate_candidate_records(
                    list(candidate.values()),
                    base_sandbox_config=manager.base_sandbox_config,
                    build_snapshot=manager.build_candidate_snapshot,
                )
                record = await self._store_call(
                    lambda: store.update(
                        kind,
                        record_id,
                        spec=spec,
                        enabled=enabled_override,
                        labels=effective_labels,
                        source="api",
                        updated_by=principal.actor,
                    )
                )
                await self._apply_reload(manager, persisted=True)
                return to_record_view(record, role=principal.role)

        return await self._audited(
            principal=principal,
            method=method,
            path=path,
            resource=resource,
            action=_action,
        )

    async def validate(
        self,
        kind: RegistryKind,
        payload: dict[str, Any],
        *,
        mode: str = "auto",
        principal: AdminPrincipal,
        method: str,
        path: str,
    ) -> RegistryValidateResponse:
        """Dry-run write validation against the current candidate store snapshot."""
        if not isinstance(payload, dict):
            raise AdminValidationError("invalid request body")
        raw_id = payload.get("id")
        if kind in FIXED_CONFIG_KINDS:
            if raw_id not in (None, "default"):
                raise AdminValidationError("body id does not match path id")
            record_id = "default"
        else:
            if not isinstance(raw_id, str) or not valid_id(raw_id):
                raise AdminValidationError("id must be a valid slug")
            record_id = raw_id
        resource = _resource_name(kind, record_id)

        if mode not in {"auto", "create", "update"}:
            raise AdminValidationError("mode must be auto, create or update")

        async def _action() -> RegistryValidateResponse:
            store, manager = self._require_runtime()
            async with store.write_lock():
                candidate = self._index_records(await self._load_records(store))
                key = (kind, record_id)
                existing = candidate.get(key)
                if mode == "create":
                    if kind in FIXED_CONFIG_KINDS:
                        raise AdminValidationError("fixed configuration records cannot be created")
                    if existing is not None:
                        raise AdminConflictError(f"{kind.value} {record_id!r} already exists")
                elif mode == "update" and existing is None:
                    raise AdminNotFoundError("record not found")
                creating = existing is None
                spec, enabled_override, labels_override = parse_write_payload(
                    kind,
                    payload,
                    record_id=record_id,
                    creating=creating,
                )
                if kind in ENABLED_KINDS:
                    if enabled_override is None:
                        effective_enabled = existing.enabled if existing is not None else True
                    else:
                        effective_enabled = bool(enabled_override)
                    spec["enabled"] = effective_enabled
                else:
                    effective_enabled = (
                        existing.enabled
                        if existing is not None and enabled_override is None
                        else (True if enabled_override is None else bool(enabled_override))
                    )
                if labels_override is None:
                    effective_labels = dict(existing.labels) if existing is not None else {}
                else:
                    effective_labels = labels_override
                candidate[key] = RegistryRecord(
                    kind=kind,
                    id=record_id,
                    spec=spec,
                    enabled=effective_enabled,
                    labels=effective_labels,
                    version=(existing.version + 1) if existing is not None else 1,
                    source="api",
                    updated_by=principal.actor,
                    created_at=existing.created_at if existing is not None else utcnow(),
                    updated_at=utcnow(),
                )
                validate_candidate_records(
                    list(candidate.values()),
                    base_sandbox_config=manager.base_sandbox_config,
                    build_snapshot=manager.build_candidate_snapshot,
                )
                return RegistryValidateResponse(
                    valid=True,
                    kind=kind,
                    id=record_id,
                    spec=spec,
                    enabled=effective_enabled,
                    labels=None if kind in FIXED_CONFIG_KINDS else effective_labels,
                )

        return await self._audited(
            principal=principal,
            method=method,
            path=path,
            resource=resource,
            action=_action,
        )

    async def set_enabled(
        self,
        kind: RegistryKind,
        record_id: str,
        *,
        enabled: bool,
        principal: AdminPrincipal,
        method: str,
        path: str,
    ) -> RegistryRecordView:
        resource = _resource_name(kind, record_id)

        async def _action() -> RegistryRecordView:
            store, manager = self._require_runtime()
            self._require_id(record_id)
            if kind not in TOGGLEABLE_KINDS:
                raise AdminValidationError("configuration records cannot be enabled or disabled")
            async with store.write_lock():
                candidate = self._index_records(await self._load_records(store))
                key = (kind, record_id)
                existing = candidate.get(key)
                if existing is None:
                    raise AdminNotFoundError("record not found")
                candidate_spec = copy.deepcopy(existing.spec)
                sync_spec_enabled = kind in ENABLED_KINDS
                if sync_spec_enabled:
                    candidate_spec["enabled"] = enabled
                candidate[key] = RegistryRecord(
                    kind=kind,
                    id=record_id,
                    spec=candidate_spec,
                    enabled=enabled,
                    labels=existing.labels,
                    version=existing.version + 1,
                    source="api",
                    updated_by=principal.actor,
                    created_at=existing.created_at,
                    updated_at=utcnow(),
                )
                validate_candidate_records(
                    list(candidate.values()),
                    base_sandbox_config=manager.base_sandbox_config,
                    build_snapshot=manager.build_candidate_snapshot,
                )
                if sync_spec_enabled:
                    record = await self._store_call(
                        lambda: store.update(
                            kind,
                            record_id,
                            spec=candidate_spec,
                            enabled=enabled,
                            source="api",
                            updated_by=principal.actor,
                        )
                    )
                else:
                    record = await self._store_call(
                        lambda: store.set_enabled(
                            kind,
                            record_id,
                            enabled=enabled,
                            source="api",
                            updated_by=principal.actor,
                        )
                    )
                await self._apply_reload(manager, persisted=True)
                return to_record_view(record, role=principal.role)

        return await self._audited(
            principal=principal,
            method=method,
            path=path,
            resource=resource,
            action=_action,
        )

    async def delete(
        self,
        kind: RegistryKind,
        record_id: str,
        *,
        principal: AdminPrincipal,
        method: str,
        path: str,
    ) -> None:
        resource = _resource_name(kind, record_id)

        async def _action() -> None:
            store, manager = self._require_runtime()
            self._require_id(record_id)
            if kind in FIXED_CONFIG_KINDS:
                raise AdminValidationError("fixed configuration records cannot be deleted")
            async with store.write_lock():
                candidate = self._index_records(await self._load_records(store))
                key = (kind, record_id)
                if key not in candidate:
                    raise AdminNotFoundError("record not found")
                del candidate[key]
                validate_candidate_records(
                    list(candidate.values()),
                    base_sandbox_config=manager.base_sandbox_config,
                    build_snapshot=manager.build_candidate_snapshot,
                )
                deleted = await self._store_call(
                    lambda: store.delete(
                        kind,
                        record_id,
                        source="api",
                        updated_by=principal.actor,
                    )
                )
                if not deleted:
                    raise AdminNotFoundError("record not found")
                await self._apply_reload(manager, persisted=True)

        await self._audited(
            principal=principal,
            method=method,
            path=path,
            resource=resource,
            action=_action,
        )

    async def reload(
        self,
        *,
        principal: AdminPrincipal,
        method: str,
        path: str,
    ) -> None:
        async def _action() -> None:
            store, manager = self._require_runtime()
            async with store.write_lock():
                await self._apply_reload(manager, persisted=False)

        await self._audited(
            principal=principal,
            method=method,
            path=path,
            resource="registry:reload",
            action=_action,
        )

    def _require_runtime(self) -> tuple[RegistryStore, RegistryManager]:
        if self._store is None or self._manager is None:
            raise AdminStoreUnavailableError()
        return self._store, self._manager

    def _require_id(self, record_id: str) -> None:
        if not valid_id(record_id):
            raise AdminValidationError("id must be a valid slug")

    def _require_payload_id(self, payload: dict[str, Any]) -> str:
        if not isinstance(payload, dict):
            raise AdminValidationError("invalid request body")
        record_id = payload.get("id")
        if not isinstance(record_id, str) or not valid_id(record_id):
            raise AdminValidationError("id must be a valid slug")
        return record_id

    async def _audited(
        self,
        *,
        principal: AdminPrincipal,
        method: str,
        path: str,
        resource: str,
        action: Callable[[], Awaitable[_T]],
    ) -> _T:
        try:
            result = await action()
        except AdminApiError as exc:
            audit_admin_action(
                outcome="denied",
                actor=principal.actor,
                role=principal.role.value,
                resource=resource,
                reason=self._audit_reason(exc),
                path=path,
                method=method,
            )
            raise
        except _STORE_UNAVAILABLE_ERRORS as exc:
            logger.warning(
                "registry store unavailable during admin write: %s",
                type(exc).__name__,
            )
            audit_admin_action(
                outcome="denied",
                actor=principal.actor,
                role=principal.role.value,
                resource=resource,
                reason="registry_store_unavailable",
                path=path,
                method=method,
            )
            raise AdminStoreUnavailableError() from exc
        except Exception as exc:
            logger.exception("unexpected admin write error")
            audit_admin_action(
                outcome="denied",
                actor=principal.actor,
                role=principal.role.value,
                resource=resource,
                reason="internal_error",
                path=path,
                method=method,
            )
            raise AdminInternalError() from exc
        audit_admin_action(
            outcome="allowed",
            actor=principal.actor,
            role=principal.role.value,
            resource=resource,
            path=path,
            method=method,
        )
        return result

    @staticmethod
    def _audit_reason(exc: AdminApiError) -> str:
        if exc.error == "reload_failed":
            persisted = bool(exc.extra and exc.extra.get("persisted"))
            return "reload_failed_persisted" if persisted else "reload_failed"
        return exc.error

    async def _store_call(self, operation: Callable[[], Awaitable[_T]]) -> _T:
        try:
            return await operation()
        except AdminApiError:
            raise
        except RegistryNotFound as exc:
            raise AdminNotFoundError("record not found") from exc
        except RegistryConflict as exc:
            raise AdminConflictError("record already exists") from exc
        except _STORE_UNAVAILABLE_ERRORS as exc:
            logger.warning(
                "registry store unavailable during admin write: %s",
                type(exc).__name__,
            )
            raise AdminStoreUnavailableError() from exc
        except Exception as exc:
            logger.exception("unexpected registry store error during admin write")
            raise AdminInternalError() from exc

    async def _load_records(self, store: RegistryStore) -> list[RegistryRecord]:
        records: list[RegistryRecord] = []
        for kind in RegistryKind:

            async def _list(target_kind: RegistryKind = kind) -> list[RegistryRecord]:
                return await store.list_records(target_kind, include_disabled=True)

            records.extend(await self._store_call(_list))
        return records

    @staticmethod
    def _index_records(
        records: Sequence[RegistryRecord],
    ) -> dict[tuple[RegistryKind, str], RegistryRecord]:
        return {(record.kind, record.id): record for record in records}

    async def _apply_reload(self, manager: RegistryManager, *, persisted: bool) -> None:
        error: Exception | None = None
        try:
            await manager.reload()
        except Exception as exc:
            error = exc
        if error is None:
            error = manager.last_error
        if error is not None:
            detail = sanitize_error_text(error) or type(error).__name__
            raise AdminReloadFailedError(persisted=persisted, detail=detail)
