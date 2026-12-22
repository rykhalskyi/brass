"""Lifecycle operations: dependency teardown, labels and bulk registry actions."""

from __future__ import annotations

import copy
import hashlib
import json
import logging
from collections.abc import Awaitable, Callable, Sequence
from typing import Any, TypeVar

import psycopg

from ..api.admin_models import (
    AdminApiError,
    AdminConflictError,
    AdminInternalError,
    AdminNotFoundError,
    AdminPlanChangedError,
    AdminReloadFailedError,
    AdminStoreUnavailableError,
    AdminValidationError,
)
from ..persistence.registry import (
    RegistryBatchChange,
    RegistryConflict,
    RegistryKind,
    RegistryNotFound,
    RegistryRecord,
    RegistryStore,
)
from ..security.admin import AdminPrincipal
from .audit import audit_admin_action
from .registry_dependencies import (
    DependencyPlanError,
    DependencyTargetNotFound,
    build_dependency_graph,
    build_teardown_plan,
    dependency_view,
    plan_changes,
)
from .registry_labels import (
    apply_label_mutation,
    parse_label_selector,
    selector_matches,
    validate_label_key,
    validate_labels,
)
from .registry_read import sanitize_error_text, to_record_view
from .registry_runtime import RegistryManager
from .registry_validation import (
    ENABLED_KINDS,
    FIXED_CONFIG_KINDS,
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


def _digest(payload: dict[str, Any]) -> str:
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return "sha256:" + hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _record_with_enabled(record: RegistryRecord, enabled: bool) -> RegistryRecord:
    spec = copy.deepcopy(record.spec)
    if record.kind in ENABLED_KINDS:
        spec["enabled"] = enabled
    return RegistryRecord(
        kind=record.kind,
        id=record.id,
        spec=spec,
        enabled=enabled,
        labels=dict(record.labels),
        version=record.version + 1,
        source="api",
        updated_by=record.updated_by,
        created_at=record.created_at,
        updated_at=record.updated_at,
    )


class RegistryLifecycleService:
    def __init__(
        self,
        *,
        store: RegistryStore | None,
        manager: RegistryManager | None,
    ) -> None:
        self._store = store
        self._manager = manager

    async def dependencies(self, workflow_id: str) -> dict[str, Any]:
        async def _action() -> dict[str, Any]:
            _store, _manager = self._require_runtime()
            records = await self._load_records(_store)
            graph = build_dependency_graph(records)
            try:
                return dependency_view(graph, workflow_id)
            except DependencyTargetNotFound as exc:
                raise AdminNotFoundError(
                    f"workflow {workflow_id!r} not found"
                ) from exc

        return await self._store_operation(_action)

    async def teardown_plan(self, workflow_id: str, mode: str) -> dict[str, Any]:
        async def _action() -> dict[str, Any]:
            store, _manager = self._require_runtime()
            records = await self._load_records(store)
            graph = build_dependency_graph(records)
            try:
                return build_teardown_plan(graph, workflow_id, mode)
            except DependencyTargetNotFound as exc:
                raise AdminNotFoundError(
                    f"workflow {workflow_id!r} not found"
                ) from exc
            except DependencyPlanError as exc:
                raise AdminValidationError(str(exc)) from exc

        return await self._store_operation(_action)

    async def execute_teardown(
        self,
        workflow_id: str,
        mode: str,
        *,
        plan_digest: str,
        principal: AdminPrincipal,
        method: str,
        path: str,
    ) -> dict[str, Any]:
        async def _action() -> dict[str, Any]:
            store, manager = self._require_runtime()
            if not isinstance(plan_digest, str) or not plan_digest:
                raise AdminValidationError("plan_digest is required")
            async with store.write_lock():
                records = await self._load_records(store)
                graph = build_dependency_graph(records)
                try:
                    plan = build_teardown_plan(graph, workflow_id, mode)
                except DependencyTargetNotFound as exc:
                    raise AdminNotFoundError(
                        f"workflow {workflow_id!r} not found"
                    ) from exc
                except DependencyPlanError as exc:
                    raise AdminValidationError(str(exc)) from exc
                if plan["plan_digest"] != plan_digest:
                    raise AdminPlanChangedError()
                changes: list[RegistryBatchChange] = []
                candidate = {
                    (record.kind, record.id): copy.deepcopy(record)
                    for record in records
                }
                for kind, record_id, action in plan_changes(plan):
                    key = (kind, record_id)
                    existing = candidate.get(key)
                    if existing is None:
                        raise AdminPlanChangedError()
                    if action == "delete":
                        changes.append(
                            RegistryBatchChange(
                                kind=kind,
                                id=record_id,
                                action="delete",
                                labels=dict(existing.labels),
                            )
                        )
                        candidate.pop(key)
                    elif action == "disable":
                        updated = _record_with_enabled(existing, False)
                        changes.append(
                            RegistryBatchChange(
                                kind=kind,
                                id=record_id,
                                action="update",
                                spec=updated.spec,
                                enabled=False,
                                labels=dict(existing.labels),
                            )
                        )
                        candidate[key] = updated
                    else:
                        raise AdminValidationError("unsupported teardown action")
                validate_candidate_records(
                    list(candidate.values()),
                    base_sandbox_config=manager.base_sandbox_config,
                    build_snapshot=manager.build_candidate_snapshot,
                )
                if changes:
                    await self._store_call(
                        lambda: store.apply_changes(
                            changes,
                            source="api",
                            updated_by=principal.actor,
                        )
                    )
                    await self._apply_reload(manager, persisted=True)
                result = dict(plan)
                result["applied"] = True
                result["items"] = [
                    {"kind": change.kind.value, "id": change.id, "action": change.action}
                    for change in changes
                ]
                return result

        return await self._audited(
            principal=principal,
            method=method,
            path=path,
            resource=f"workflow:{workflow_id}",
            action=_action,
            details=lambda: {"mode": mode, "workflow_id": workflow_id},
            resource_id=workflow_id,
        )

    async def update_labels(
        self,
        kind: RegistryKind,
        record_id: str,
        *,
        set_labels: Any,
        remove_labels: Sequence[str] | None,
        principal: AdminPrincipal,
        method: str,
        path: str,
    ) -> dict[str, Any]:
        if kind in FIXED_CONFIG_KINDS:
            raise AdminValidationError("labels are not supported for configuration records")

        async def _action() -> dict[str, Any]:
            store, _manager = self._require_runtime()
            async with store.write_lock():
                existing = await self._store_call(lambda: store.get(kind, record_id))
                if existing is None:
                    raise AdminNotFoundError(
                        f"{kind.value} {record_id!r} not found"
                    )
                try:
                    new_labels = apply_label_mutation(
                        existing.labels,
                        set_labels=set_labels,
                        remove_labels=remove_labels,
                    )
                except ValueError as exc:
                    raise AdminValidationError(str(exc)) from exc
                record = await self._store_call(
                    lambda: store.update(
                        kind,
                        record_id,
                        labels=new_labels,
                        source="api",
                        updated_by=principal.actor,
                    )
                )
                return to_record_view(record, role=principal.role).model_dump(mode="json")

        return await self._audited(
            principal=principal,
            method=method,
            path=path,
            resource=f"{kind.value}:{record_id}",
            action=_action,
            details=lambda: {
                "set": sorted(set_labels.keys()) if isinstance(set_labels, dict) else [],
                "remove": list(remove_labels or []),
            },
            resource_id=record_id,
        )

    async def bulk_action(
        self,
        kind: RegistryKind,
        action: str,
        *,
        selector: Sequence[str] | None,
        dry_run: bool,
        plan_digest: str | None,
        set_labels: Any,
        remove_labels: Sequence[str] | None,
        principal: AdminPrincipal,
        method: str,
        path: str,
    ) -> dict[str, Any]:
        if kind in FIXED_CONFIG_KINDS:
            raise AdminValidationError(
                "bulk operations are not supported for configuration records"
            )
        if action not in {"enable", "disable", "delete", "labels"}:
            raise AdminValidationError("unsupported bulk action")
        if isinstance(selector, str):
            selector_terms = [selector]
        else:
            selector_terms = list(selector or [])
        try:
            requirements = parse_label_selector(selector_terms)
        except ValueError as exc:
            raise AdminValidationError(str(exc)) from exc
        if not requirements:
            raise AdminValidationError("selector is required")
        if action == "labels":
            if set_labels is None and not remove_labels:
                raise AdminValidationError("no label changes specified")

        async def _action() -> dict[str, Any]:
            store, manager = self._require_runtime()
            if dry_run:
                records = await self._load_records(store)
                plan, _matched = self._compute_bulk_plan(
                    records,
                    kind,
                    action,
                    selector_terms,
                    set_labels=set_labels,
                    remove_labels=remove_labels,
                )
                return plan
            if not isinstance(plan_digest, str) or not plan_digest:
                raise AdminValidationError("plan_digest is required")
            async with store.write_lock():
                records = await self._load_records(store)
                plan, matched = self._compute_bulk_plan(
                    records,
                    kind,
                    action,
                    selector_terms,
                    set_labels=set_labels,
                    remove_labels=remove_labels,
                )
                if plan["plan_digest"] != plan_digest:
                    raise AdminPlanChangedError()
                if not matched:
                    raise AdminValidationError("selector matched no records")
                changes: list[RegistryBatchChange] = []
                candidate = {
                    (record.kind, record.id): copy.deepcopy(record)
                    for record in records
                }
                if action in {"enable", "disable"}:
                    desired = action == "enable"
                    for record in matched:
                        if record.enabled == desired:
                            continue
                        updated = _record_with_enabled(record, desired)
                        changes.append(
                            RegistryBatchChange(
                                kind=kind,
                                id=record.id,
                                action="update",
                                spec=updated.spec,
                                enabled=desired,
                                labels=dict(record.labels),
                            )
                        )
                        candidate[(record.kind, record.id)] = updated
                elif action == "delete":
                    for record in matched:
                        changes.append(
                            RegistryBatchChange(
                                kind=kind,
                                id=record.id,
                                action="delete",
                                labels=dict(record.labels),
                            )
                        )
                        candidate.pop((record.kind, record.id))
                else:
                    label_changes = plan.get("label_changes") or {}
                    normalized_sets = label_changes.get("set") or {}
                    normalized_removes = label_changes.get("remove") or []
                    for record in matched:
                        try:
                            new_labels = apply_label_mutation(
                                record.labels,
                                set_labels=normalized_sets,
                                remove_labels=normalized_removes,
                            )
                        except ValueError as exc:
                            raise AdminValidationError(str(exc)) from exc
                        if new_labels == record.labels:
                            continue
                        updated = copy.deepcopy(record)
                        updated.labels = new_labels
                        changes.append(
                            RegistryBatchChange(
                                kind=kind,
                                id=record.id,
                                action="update",
                                labels=new_labels,
                            )
                        )
                        candidate[(record.kind, record.id)] = updated
                if action != "labels":
                    validate_candidate_records(
                        list(candidate.values()),
                        base_sandbox_config=manager.base_sandbox_config,
                        build_snapshot=manager.build_candidate_snapshot,
                    )
                if changes:
                    await self._store_call(
                        lambda: store.apply_changes(
                            changes,
                            source="api",
                            updated_by=principal.actor,
                        )
                    )
                    if action != "labels":
                        await self._apply_reload(manager, persisted=True)
                result = dict(plan)
                result["applied"] = True
                result["dry_run"] = False
                result["items"] = [
                    {"kind": change.kind.value, "id": change.id, "action": change.action}
                    for change in changes
                ]
                return result

        return await self._audited(
            principal=principal,
            method=method,
            path=path,
            resource=f"{kind.value}:bulk:{action}",
            action=_action,
            details=lambda: {
                "kind": kind.value,
                "action": action,
                "selector": selector_terms,
                "dry_run": dry_run,
            },
            resource_id=kind.value,
        )

    def _compute_bulk_plan(
        self,
        records: Sequence[RegistryRecord],
        kind: RegistryKind,
        action: str,
        selector_terms: list[str],
        *,
        set_labels: Any,
        remove_labels: Sequence[str] | None,
    ) -> tuple[dict[str, Any], list[RegistryRecord]]:
        requirements = parse_label_selector(selector_terms)
        matched = sorted(
            (
                record
                for record in records
                if record.kind is kind and selector_matches(record.labels, requirements)
            ),
            key=lambda record: record.id,
        )
        graph = build_dependency_graph(records)
        matched_entries: list[dict[str, Any]] = []
        warnings: list[dict[str, Any]] = []
        for record in matched:
            key = (kind, record.id)
            matched_entries.append(
                {
                    "kind": kind.value,
                    "id": record.id,
                    "enabled": record.enabled,
                    "version": record.version,
                    "labels": dict(record.labels),
                }
            )
            referrers = graph.referenced_by.get(key, [])
            if referrers:
                warnings.append(
                    {
                        "kind": kind.value,
                        "id": record.id,
                        "referenced_by": [
                            {
                                "kind": ref[0].value,
                                "id": ref[1],
                                "enabled": graph.records[ref].enabled
                                if ref in graph.records
                                else None,
                            }
                            for ref in referrers
                        ],
                    }
                )
        label_changes: dict[str, Any] | None = None
        if action == "labels":
            normalized_sets: dict[str, str] = {}
            if set_labels is not None:
                try:
                    normalized_sets = validate_labels(set_labels)
                except ValueError as exc:
                    raise AdminValidationError(str(exc)) from exc
            remove_terms: list[str] = []
            try:
                remove_terms = [
                    validate_label_key(key) for key in (remove_labels or [])
                ]
            except ValueError as exc:
                raise AdminValidationError(str(exc)) from exc
            label_changes = {"set": normalized_sets, "remove": remove_terms}
        plan: dict[str, Any] = {
            "kind": kind.value,
            "action": action,
            "selector": selector_terms,
            "matched": matched_entries,
            "count": len(matched_entries),
            "warnings": warnings,
            "label_changes": label_changes,
            "dry_run": True,
            "applied": False,
        }
        plan["plan_digest"] = _digest(plan)
        return plan, matched

    async def _load_records(self, store: RegistryStore) -> list[RegistryRecord]:
        records: list[RegistryRecord] = []
        for kind in RegistryKind:

            async def _list(target_kind: RegistryKind = kind) -> list[RegistryRecord]:
                return await store.list_records(target_kind, include_disabled=True)

            records.extend(await self._store_call(_list))
        return records

    def _require_runtime(self) -> tuple[RegistryStore, RegistryManager]:
        if self._store is None or self._manager is None:
            raise AdminStoreUnavailableError()
        return self._store, self._manager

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
                "registry store unavailable during lifecycle operation: %s",
                type(exc).__name__,
            )
            raise AdminStoreUnavailableError() from exc
        except Exception as exc:
            logger.exception("unexpected registry store error during lifecycle operation")
            raise AdminInternalError() from exc

    async def _store_operation(self, action: Callable[[], Awaitable[_T]]) -> _T:
        try:
            return await action()
        except AdminApiError:
            raise
        except _STORE_UNAVAILABLE_ERRORS as exc:
            logger.warning(
                "registry store unavailable during dependency read: %s",
                type(exc).__name__,
            )
            raise AdminStoreUnavailableError() from exc
        except Exception as exc:
            logger.exception("unexpected registry store error during dependency read")
            raise AdminInternalError() from exc

    async def _apply_reload(
        self, manager: RegistryManager, *, persisted: bool
    ) -> None:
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

    async def _audited(
        self,
        *,
        principal: AdminPrincipal,
        method: str,
        path: str,
        resource: str,
        action: Callable[[], Awaitable[_T]],
        details: Callable[[], dict[str, Any]],
        resource_id: str,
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
                "registry store unavailable during lifecycle write: %s",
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
            logger.exception("unexpected lifecycle write error")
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
        audit_details = details()
        if isinstance(result, dict):
            if isinstance(result.get("count"), int):
                audit_details["count"] = result["count"]
            items = result.get("items")
            if isinstance(items, list):
                audit_details["items"] = [
                    f"{item.get('kind')}:{item.get('id')}"
                    for item in items
                    if isinstance(item, dict)
                ]
        audit_admin_action(
            outcome="allowed",
            actor=principal.actor,
            role=principal.role.value,
            resource=resource,
            path=path,
            method=method,
            details=audit_details,
        )
        return result

    @staticmethod
    def _audit_reason(exc: AdminApiError) -> str:
        if exc.error == "reload_failed":
            persisted = bool(exc.extra and exc.extra.get("persisted"))
            return "reload_failed_persisted" if persisted else "reload_failed"
        return exc.error
