"""Admin API write service (Phase 5 / A4).

Implements the shared validate -> persist -> reload/apply -> audit pipeline for
core registry records and extended configuration records.
"""

from __future__ import annotations

import copy
import logging
import re
from collections.abc import Awaitable, Callable, Sequence
from typing import Any, TypeVar

import psycopg
from pydantic import ValidationError

from ..agents.registry import AgentCard, AgentRegistry
from ..api.admin_models import (
    AdminApiError,
    AdminConflictError,
    AdminInternalError,
    AdminNotFoundError,
    AdminReloadFailedError,
    AdminStoreUnavailableError,
    AdminValidationError,
    RegistryRecordView,
)
from ..config import RoutingSettings
from ..orchestration.workflows import (
    WorkflowCard,
    _validate_graph,
    _validate_refs,
    workflow_agent_ids,
    workflow_sandbox_profile,
)
from ..persistence.registry import (
    RegistryConflict,
    RegistryKind,
    RegistryNotFound,
    RegistryRecord,
    RegistryStore,
    utcnow,
)
from ..registries.mcp_registry import McpRegistry, McpServer
from ..registries.skill_registry import Skill, SkillWrite
from ..security.admin import AdminPrincipal
from ..security.policy import SecurityPolicy
from .audit import audit_admin_action
from .model_aliases import ModelAlias
from .prompts import PromptDefinition
from .registry_read import sanitize_error_text, to_record_view
from .registry_runtime import RegistryManager
from .sandbox import (
    SandboxConfig,
    SandboxProfile,
    parse_sandbox_settings,
    sandbox_global_spec,
)

logger = logging.getLogger(__name__)

_T = TypeVar("_T")

_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_ENABLED_KINDS = frozenset(
    {
        RegistryKind.AGENT,
        RegistryKind.WORKFLOW,
        RegistryKind.MCP,
        RegistryKind.SKILL,
        RegistryKind.PROMPT,
        RegistryKind.MODEL_ALIAS,
    }
)
_TOGGLEABLE_KINDS = _ENABLED_KINDS | {RegistryKind.SANDBOX_PROFILE}
_FIXED_CONFIG_KINDS = frozenset(
    {
        RegistryKind.SECURITY_POLICY,
        RegistryKind.ROUTING_SETTINGS,
        RegistryKind.SANDBOX_SETTINGS,
    }
)
_ID_SPEC_KINDS = frozenset(
    {
        RegistryKind.AGENT,
        RegistryKind.WORKFLOW,
        RegistryKind.MCP,
        RegistryKind.SKILL,
        RegistryKind.PROMPT,
        RegistryKind.MODEL_ALIAS,
    }
)

_STORE_UNAVAILABLE_ERRORS = (
    psycopg.OperationalError,
    psycopg.InterfaceError,
    OSError,
    TimeoutError,
)


def _valid_id(value: Any) -> bool:
    return isinstance(value, str) and _ID_RE.fullmatch(value) is not None


def _resource_name(kind: RegistryKind, record_id: Any) -> str:
    if _valid_id(record_id):
        return f"{kind.value}:{record_id}"
    return kind.value


def _validation_detail(exc: ValidationError) -> str:
    parts: list[str] = []
    for error in exc.errors(
        include_url=False,
        include_context=False,
        include_input=False,
    ):
        location = ".".join(str(part) for part in error.get("loc", ()))
        error_type = str(error.get("type", "validation_error"))
        parts.append(f"{location}: {error_type}" if location else error_type)
        if len(parts) >= 8:
            break
    return "; ".join(parts) or "invalid request body"


def _record_spec_payload(record: RegistryRecord) -> dict[str, Any]:
    payload = copy.deepcopy(record.spec)
    for kind in (
        RegistryKind.AGENT,
        RegistryKind.WORKFLOW,
        RegistryKind.MCP,
        RegistryKind.SKILL,
        RegistryKind.PROMPT,
        RegistryKind.MODEL_ALIAS,
    ):
        if record.kind is kind:
            payload["enabled"] = record.enabled
            break
    return payload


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
            if kind in _FIXED_CONFIG_KINDS:
                raise AdminValidationError("fixed configuration records cannot be created")
            record_id = self._require_payload_id(payload)
            async with store.write_lock():
                candidate = self._index_records(await self._load_records(store))
                if (kind, record_id) in candidate:
                    raise AdminConflictError(f"{kind.value} {record_id!r} already exists")
                spec, enabled_value = self._parse_write_payload(
                    kind,
                    payload,
                    record_id=record_id,
                    creating=True,
                )
                enabled = True if enabled_value is None else bool(enabled_value)
                candidate[(kind, record_id)] = RegistryRecord(
                    kind=kind,
                    id=record_id,
                    spec=spec,
                    enabled=enabled,
                    version=1,
                    source="api",
                    updated_by=principal.actor,
                )
                self._validate_candidate(list(candidate.values()), manager)
                record = await self._store_call(
                    lambda: store.create(
                        RegistryRecord(
                            kind=kind,
                            id=record_id,
                            spec=spec,
                            enabled=enabled,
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
            if kind in _FIXED_CONFIG_KINDS and record_id != "default":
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
                spec, enabled_override = self._parse_write_payload(
                    kind,
                    payload,
                    record_id=record_id,
                    creating=False,
                )
                effective_enabled = (
                    existing.enabled if enabled_override is None else bool(enabled_override)
                )
                if kind in _ENABLED_KINDS:
                    spec["enabled"] = effective_enabled
                candidate[key] = RegistryRecord(
                    kind=kind,
                    id=record_id,
                    spec=spec,
                    enabled=effective_enabled,
                    version=existing.version + 1,
                    source="api",
                    updated_by=principal.actor,
                    created_at=existing.created_at,
                    updated_at=utcnow(),
                )
                self._validate_candidate(list(candidate.values()), manager)
                record = await self._store_call(
                    lambda: store.update(
                        kind,
                        record_id,
                        spec=spec,
                        enabled=enabled_override,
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
            if kind not in _TOGGLEABLE_KINDS:
                raise AdminValidationError("configuration records cannot be enabled or disabled")
            async with store.write_lock():
                candidate = self._index_records(await self._load_records(store))
                key = (kind, record_id)
                existing = candidate.get(key)
                if existing is None:
                    raise AdminNotFoundError("record not found")
                candidate_spec = copy.deepcopy(existing.spec)
                sync_spec_enabled = kind in _ENABLED_KINDS
                if sync_spec_enabled:
                    candidate_spec["enabled"] = enabled
                candidate[key] = RegistryRecord(
                    kind=kind,
                    id=record_id,
                    spec=candidate_spec,
                    enabled=enabled,
                    version=existing.version + 1,
                    source="api",
                    updated_by=principal.actor,
                    created_at=existing.created_at,
                    updated_at=utcnow(),
                )
                self._validate_candidate(list(candidate.values()), manager)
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
            if kind in _FIXED_CONFIG_KINDS:
                raise AdminValidationError("fixed configuration records cannot be deleted")
            async with store.write_lock():
                candidate = self._index_records(await self._load_records(store))
                key = (kind, record_id)
                if key not in candidate:
                    raise AdminNotFoundError("record not found")
                del candidate[key]
                self._validate_candidate(list(candidate.values()), manager)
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
        if not _valid_id(record_id):
            raise AdminValidationError("id must be a valid slug")

    def _require_payload_id(self, payload: dict[str, Any]) -> str:
        if not isinstance(payload, dict):
            raise AdminValidationError("invalid request body")
        record_id = payload.get("id")
        if not isinstance(record_id, str) or _ID_RE.fullmatch(record_id) is None:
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

    def _parse_write_payload(
        self,
        kind: RegistryKind,
        payload: dict[str, Any],
        *,
        record_id: str,
        creating: bool,
    ) -> tuple[dict[str, Any], bool | None]:
        if not isinstance(payload, dict):
            raise AdminValidationError("invalid request body")
        data = copy.deepcopy(payload)
        if kind in _ID_SPEC_KINDS and not creating and "id" not in data:
            data["id"] = record_id
        enabled_provided = "enabled" in payload
        model: Any
        try:
            if kind is RegistryKind.AGENT:
                model = AgentCard.model_validate(data)
                if model.id != record_id:
                    raise AdminValidationError("body id does not match path id")
                spec = model.model_dump(mode="json")
                enabled = model.enabled if enabled_provided or creating else None
            elif kind is RegistryKind.WORKFLOW:
                model = WorkflowCard.model_validate(data)
                if model.id != record_id:
                    raise AdminValidationError("body id does not match path id")
                spec = model.model_dump(mode="json")
                enabled = model.enabled if enabled_provided or creating else None
            elif kind is RegistryKind.MCP:
                model = McpServer.model_validate(data)
                if model.id != record_id:
                    raise AdminValidationError("body id does not match path id")
                try:
                    McpRegistry._validate_server(model, "MCP server")
                except ValueError as exc:
                    raise AdminValidationError("MCP server validation failed") from exc
                spec = model.model_dump(mode="json")
                enabled = model.enabled if enabled_provided or creating else None
            elif kind is RegistryKind.SKILL:
                model = SkillWrite.model_validate(data)
                if model.id != record_id:
                    raise AdminValidationError("body id does not match path id")
                spec = model.to_record_spec()
                enabled = model.enabled if enabled_provided or creating else None
            elif kind is RegistryKind.SANDBOX_PROFILE:
                model = SandboxProfile.model_validate(data)
                spec = model.model_dump(mode="json")
                enabled = True if creating else None
            elif kind is RegistryKind.PROMPT:
                model = PromptDefinition.model_validate(data)
                if model.id != record_id:
                    raise AdminValidationError("body id does not match path id")
                spec = model.model_dump(mode="json")
                enabled = model.enabled if enabled_provided or creating else None
            elif kind is RegistryKind.MODEL_ALIAS:
                model = ModelAlias.model_validate(data)
                if model.id != record_id:
                    raise AdminValidationError("body id does not match path id")
                spec = model.model_dump(mode="json")
                enabled = model.enabled if enabled_provided or creating else None
            elif kind is RegistryKind.SECURITY_POLICY:
                model = SecurityPolicy.model_validate(data)
                spec = model.model_dump(mode="json")
                enabled = None
            elif kind is RegistryKind.ROUTING_SETTINGS:
                model = RoutingSettings.model_validate(data)
                spec = model.model_dump(mode="json")
                enabled = None
            elif kind is RegistryKind.SANDBOX_SETTINGS:
                config = parse_sandbox_settings(data)
                spec = sandbox_global_spec(config)
                enabled = None
            else:
                raise AdminValidationError("unsupported registry kind")
        except ValidationError as exc:
            raise AdminValidationError(_validation_detail(exc)) from exc
        return spec, enabled

    def _validate_candidate(
        self,
        records: Sequence[RegistryRecord],
        manager: RegistryManager,
    ) -> None:
        by_kind: dict[RegistryKind, dict[str, RegistryRecord]] = {
            kind: {} for kind in RegistryKind
        }
        for record in records:
            bucket = by_kind[record.kind]
            if record.id in bucket:
                raise AdminValidationError("duplicate record id")
            bucket[record.id] = record

        try:
            agent_cards = self._parse_agents(by_kind[RegistryKind.AGENT])
            mcp_servers = self._parse_mcp(by_kind[RegistryKind.MCP])
            skills = self._parse_skills(by_kind[RegistryKind.SKILL])
            profiles = self._parse_profiles(by_kind[RegistryKind.SANDBOX_PROFILE])
            self._parse_prompts(by_kind[RegistryKind.PROMPT])
            self._parse_aliases(by_kind[RegistryKind.MODEL_ALIAS])
            self._parse_security_policies(by_kind[RegistryKind.SECURITY_POLICY])
            self._parse_routing_settings(by_kind[RegistryKind.ROUTING_SETTINGS])
            self._parse_sandbox_settings(by_kind[RegistryKind.SANDBOX_SETTINGS])
            self._validate_mcp(mcp_servers)
            self._validate_agents(agent_cards, by_kind, mcp_servers, skills, profiles)
            self._validate_workflows(
                by_kind[RegistryKind.WORKFLOW],
                agent_cards,
                profiles,
                by_kind,
            )
            self._validate_sandbox(by_kind, profiles, manager)
            self._validate_skills(skills)
        except AdminApiError:
            raise
        except ValidationError as exc:
            raise AdminValidationError(_validation_detail(exc)) from exc
        except ValueError as exc:
            raise AdminValidationError("registry validation failed") from exc

        try:
            manager.build_candidate_snapshot(list(records))
        except ValidationError as exc:
            raise AdminValidationError(_validation_detail(exc)) from exc
        except ValueError as exc:
            raise AdminValidationError("registry validation failed") from exc

    @staticmethod
    def _parse_agents(records: dict[str, RegistryRecord]) -> dict[str, AgentCard]:
        cards: dict[str, AgentCard] = {}
        for record_id, record in records.items():
            card = AgentCard.model_validate(_record_spec_payload(record))
            if card.id != record_id:
                raise AdminValidationError("record id mismatch")
            cards[record_id] = card
        return cards

    @staticmethod
    def _parse_mcp(records: dict[str, RegistryRecord]) -> dict[str, McpServer]:
        servers: dict[str, McpServer] = {}
        for record_id, record in records.items():
            server = McpServer.model_validate(_record_spec_payload(record))
            if server.id != record_id:
                raise AdminValidationError("record id mismatch")
            servers[record_id] = server
        return servers

    @staticmethod
    def _parse_skills(records: dict[str, RegistryRecord]) -> dict[str, Skill]:
        skills: dict[str, Skill] = {}
        for record_id, record in records.items():
            skill = Skill.model_validate(_record_spec_payload(record))
            if skill.id != record_id:
                raise AdminValidationError("record id mismatch")
            skills[record_id] = skill
        return skills

    @staticmethod
    def _parse_profiles(
        records: dict[str, RegistryRecord],
    ) -> dict[str, SandboxProfile]:
        return {
            record_id: SandboxProfile.model_validate(record.spec)
            for record_id, record in records.items()
        }

    @staticmethod
    def _parse_prompts(
        records: dict[str, RegistryRecord],
    ) -> dict[str, PromptDefinition]:
        prompts: dict[str, PromptDefinition] = {}
        for record_id, record in records.items():
            prompt = PromptDefinition.model_validate(_record_spec_payload(record))
            if prompt.id != record_id:
                raise AdminValidationError("record id mismatch")
            prompts[record_id] = prompt
        return prompts

    @staticmethod
    def _parse_aliases(records: dict[str, RegistryRecord]) -> dict[str, ModelAlias]:
        aliases: dict[str, ModelAlias] = {}
        for record_id, record in records.items():
            alias = ModelAlias.model_validate(_record_spec_payload(record))
            if alias.id != record_id:
                raise AdminValidationError("record id mismatch")
            aliases[record_id] = alias
        return aliases

    @staticmethod
    def _parse_security_policies(records: dict[str, RegistryRecord]) -> None:
        for record in records.values():
            SecurityPolicy.model_validate(record.spec)

    @staticmethod
    def _parse_routing_settings(records: dict[str, RegistryRecord]) -> None:
        for record in records.values():
            RoutingSettings.model_validate(record.spec)

    @staticmethod
    def _parse_sandbox_settings(records: dict[str, RegistryRecord]) -> None:
        for record in records.values():
            parse_sandbox_settings(record.spec)

    @staticmethod
    def _validate_mcp(servers: dict[str, McpServer]) -> None:
        for server in servers.values():
            try:
                McpRegistry._validate_server(server, "MCP server")
            except ValueError as exc:
                raise AdminValidationError("MCP server validation failed") from exc

    @staticmethod
    def _validate_skills(skills: dict[str, Skill]) -> None:
        for skill in skills.values():
            if not skill.body.strip():
                raise AdminValidationError("skill body must not be empty")

    @staticmethod
    def _validate_agents(
        cards: dict[str, AgentCard],
        by_kind: dict[RegistryKind, dict[str, RegistryRecord]],
        mcp_servers: dict[str, McpServer],
        skills: dict[str, Skill],
        profiles: dict[str, SandboxProfile],
    ) -> None:
        mcp_records = by_kind[RegistryKind.MCP]
        skill_records = by_kind[RegistryKind.SKILL]
        profile_records = by_kind[RegistryKind.SANDBOX_PROFILE]
        for record_id, card in cards.items():
            if card.execution.max_iterations < 1:
                raise AdminValidationError("agent execution limits are invalid")
            if card.execution.timeout_seconds <= 0:
                raise AdminValidationError("agent execution limits are invalid")
            enabled = by_kind[RegistryKind.AGENT][record_id].enabled
            for mcp_id in card.resources.mcp:
                if mcp_id not in mcp_servers:
                    raise AdminValidationError("agent references unknown resource")
                if enabled and not mcp_records[mcp_id].enabled:
                    raise AdminValidationError("enabled agent references disabled resource")
            for skill_id in card.resources.skills:
                if skill_id not in skills:
                    raise AdminValidationError("agent references unknown resource")
                if enabled and not skill_records[skill_id].enabled:
                    raise AdminValidationError("enabled agent references disabled resource")
            if card.resources.sandbox:
                profile_id = card.resources.sandbox
                if profile_id not in profiles:
                    raise AdminValidationError("agent references unknown sandbox profile")
                if enabled and not profile_records[profile_id].enabled:
                    raise AdminValidationError(
                        "enabled agent references disabled sandbox profile"
                    )

    @staticmethod
    def _validate_workflows(
        workflow_records: dict[str, RegistryRecord],
        agent_cards: dict[str, AgentCard],
        profiles: dict[str, SandboxProfile],
        by_kind: dict[RegistryKind, dict[str, RegistryRecord]],
    ) -> None:
        all_agents = AgentRegistry.from_cards(list(agent_cards.values()), include_disabled=True)
        agent_ids = set(agent_cards)
        agent_enabled = {
            record_id: record.enabled
            for record_id, record in by_kind[RegistryKind.AGENT].items()
        }
        profile_enabled = {
            record_id: record.enabled
            for record_id, record in by_kind[RegistryKind.SANDBOX_PROFILE].items()
        }
        for record_id, record in workflow_records.items():
            card = WorkflowCard.model_validate(_record_spec_payload(record))
            if card.id != record_id:
                raise AdminValidationError("record id mismatch")
            if not card.id:
                raise AdminValidationError("workflow validation failed")
            if card.id.startswith("agent:"):
                raise AdminValidationError("workflow validation failed")
            if card.id in agent_ids:
                raise AdminValidationError("workflow id collides with an agent id")
            if card.execution.max_steps < 1 or card.execution.timeout_seconds <= 0:
                raise AdminValidationError("workflow execution limits are invalid")
            try:
                _validate_graph(card)
                _validate_refs(card, all_agents, None)
            except ValueError as exc:
                raise AdminValidationError("workflow validation failed") from exc
            profile_id = workflow_sandbox_profile(card, all_agents)
            if profile_id and profile_id not in profiles:
                raise AdminValidationError("workflow references unknown sandbox profile")
            if record.enabled:
                for agent_id in workflow_agent_ids(card):
                    if agent_id not in agent_ids or not agent_enabled.get(agent_id, False):
                        raise AdminValidationError(
                            "enabled workflow references disabled agent"
                        )
                if profile_id and not profile_enabled.get(profile_id, False):
                    raise AdminValidationError(
                        "enabled workflow references disabled sandbox profile"
                    )

    @staticmethod
    def _validate_sandbox(
        by_kind: dict[RegistryKind, dict[str, RegistryRecord]],
        profiles: dict[str, SandboxProfile],
        manager: RegistryManager,
    ) -> None:
        profile_records = by_kind[RegistryKind.SANDBOX_PROFILE]
        enabled_profiles = {
            profile_id for profile_id, record in profile_records.items() if record.enabled
        }
        if not enabled_profiles:
            raise AdminValidationError("at least one sandbox profile must be enabled")
        settings_records = by_kind[RegistryKind.SANDBOX_SETTINGS]
        effective_settings: SandboxConfig | None = None
        if settings_records:
            enabled_settings = [
                (record_id, parse_sandbox_settings(record.spec))
                for record_id, record in settings_records.items()
                if record.enabled
            ]
            if enabled_settings:
                effective_settings = next(
                    (cfg for record_id, cfg in enabled_settings if record_id == "default"),
                    enabled_settings[0][1],
                )
        if effective_settings is None:
            default_profile = manager.base_sandbox_config.default_profile
            allowed_secrets = set(manager.base_sandbox_config.allowed_secrets)
        else:
            default_profile = effective_settings.default_profile
            allowed_secrets = set(effective_settings.allowed_secrets)
        if default_profile not in enabled_profiles:
            raise AdminValidationError("sandbox default profile must reference an enabled profile")
        for profile in profiles.values():
            for ref in profile.secret_env.values():
                if ref.secret not in allowed_secrets:
                    raise AdminValidationError(
                        "sandbox profile secret references must be allowed"
                    )
