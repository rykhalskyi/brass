"""Shared Admin API payload and candidate validation (Phase 5 / A4 & A5).

Used by the write service and by offline brassctl validation so both apply the
same Pydantic schema and cross-reference rules.
"""

from __future__ import annotations

import copy
from collections.abc import Callable, Sequence
from typing import Any

from pydantic import ValidationError

from ..agents.registry import AgentCard, AgentRegistry
from ..api.admin_models import AdminApiError, AdminValidationError
from ..config import RoutingSettings
from ..orchestration.workflows import (
    WorkflowCard,
    _validate_graph,
    _validate_refs,
    workflow_agent_ids,
    workflow_sandbox_profile,
    workflow_script_ids,
)
from ..persistence.registry import RegistryKind, RegistryRecord, valid_id
from ..registries.mcp_registry import McpRegistry, McpServer
from ..registries.script_registry import ScriptDefinition, ScriptRegistry
from ..registries.skill_registry import Skill, SkillWrite
from ..security.policy import SecurityPolicy
from .model_aliases import ModelAlias
from .prompts import PromptDefinition
from .registry_labels import validate_labels
from .sandbox import (
    SandboxConfig,
    SandboxProfile,
    parse_sandbox_settings,
    sandbox_global_spec,
)

ENABLED_KINDS = frozenset(
    {
        RegistryKind.AGENT,
        RegistryKind.WORKFLOW,
        RegistryKind.MCP,
        RegistryKind.SKILL,
        RegistryKind.SCRIPT,
        RegistryKind.PROMPT,
        RegistryKind.MODEL_ALIAS,
    }
)
TOGGLEABLE_KINDS = ENABLED_KINDS | {RegistryKind.SANDBOX_PROFILE}
FIXED_CONFIG_KINDS = frozenset(
    {
        RegistryKind.SECURITY_POLICY,
        RegistryKind.ROUTING_SETTINGS,
        RegistryKind.SANDBOX_SETTINGS,
    }
)
ID_SPEC_KINDS = frozenset(
    {
        RegistryKind.AGENT,
        RegistryKind.WORKFLOW,
        RegistryKind.MCP,
        RegistryKind.SKILL,
        RegistryKind.SCRIPT,
        RegistryKind.PROMPT,
        RegistryKind.MODEL_ALIAS,
    }
)


def validation_detail(exc: ValidationError) -> str:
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


def record_spec_payload(record: RegistryRecord) -> dict[str, Any]:
    payload = copy.deepcopy(record.spec)
    if record.kind in ID_SPEC_KINDS:
        payload["enabled"] = record.enabled
    return payload


def parse_write_payload(
    kind: RegistryKind,
    payload: dict[str, Any],
    *,
    record_id: str,
    creating: bool,
) -> tuple[dict[str, Any], bool | None, dict[str, str] | None]:
    if not isinstance(payload, dict):
        raise AdminValidationError("invalid request body")
    data = copy.deepcopy(payload)
    labels_provided = "labels" in data
    raw_labels = data.pop("labels", None)
    labels: dict[str, str] | None = None
    if labels_provided:
        if kind in FIXED_CONFIG_KINDS:
            raise AdminValidationError("labels are not supported for configuration records")
        try:
            labels = validate_labels(raw_labels)
        except ValueError as exc:
            raise AdminValidationError(str(exc)) from exc
    if kind in ID_SPEC_KINDS and not creating and "id" not in data:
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
        elif kind is RegistryKind.SCRIPT:
            model = ScriptDefinition.model_validate(data)
            if model.id != record_id:
                raise AdminValidationError("body id does not match path id")
            spec = model.model_dump(mode="json")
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
        raise AdminValidationError(validation_detail(exc)) from exc
    return spec, enabled, labels


def validate_payload_local(
    kind: RegistryKind,
    payload: dict[str, Any],
    *,
    record_id: str,
) -> tuple[dict[str, Any], bool | None, dict[str, str] | None]:
    if not isinstance(payload, dict):
        raise AdminValidationError("invalid request body")
    if not valid_id(record_id):
        raise AdminValidationError("id must be a valid slug")
    spec, enabled, labels = parse_write_payload(
        kind,
        payload,
        record_id=record_id,
        creating=True,
    )
    if kind is RegistryKind.AGENT:
        agent_card = AgentCard.model_validate(spec)
        if (
            agent_card.execution.max_iterations < 1
            or agent_card.execution.timeout_seconds <= 0
        ):
            raise AdminValidationError("agent execution limits are invalid")
    if kind is RegistryKind.WORKFLOW:
        workflow_card = WorkflowCard.model_validate(spec)
        if not workflow_card.id or workflow_card.id.startswith("agent:"):
            raise AdminValidationError("workflow validation failed")
        if (
            workflow_card.execution.max_steps < 1
            or workflow_card.execution.timeout_seconds <= 0
        ):
            raise AdminValidationError("workflow execution limits are invalid")
        try:
            _validate_graph(workflow_card)
        except ValueError as exc:
            raise AdminValidationError("workflow validation failed") from exc
    return spec, enabled, labels


def validate_candidate_records(
    records: Sequence[RegistryRecord],
    *,
    base_sandbox_config: SandboxConfig,
    build_snapshot: Callable[[Sequence[RegistryRecord]], object],
) -> None:
    by_kind: dict[RegistryKind, dict[str, RegistryRecord]] = {
        kind: {} for kind in RegistryKind
    }
    for record in records:
        bucket = by_kind[record.kind]
        if record.id in bucket:
            raise AdminValidationError("duplicate record id")
        try:
            validate_labels(record.labels)
        except ValueError as exc:
            raise AdminValidationError("invalid labels") from exc
        bucket[record.id] = record

    try:
        agent_cards = _parse_agents(by_kind[RegistryKind.AGENT])
        mcp_servers = _parse_mcp(by_kind[RegistryKind.MCP])
        skills = _parse_skills(by_kind[RegistryKind.SKILL])
        scripts = _parse_scripts(by_kind[RegistryKind.SCRIPT])
        profiles = _parse_profiles(by_kind[RegistryKind.SANDBOX_PROFILE])
        _parse_prompts(by_kind[RegistryKind.PROMPT])
        _parse_aliases(by_kind[RegistryKind.MODEL_ALIAS])
        _parse_security_policies(by_kind[RegistryKind.SECURITY_POLICY])
        _parse_routing_settings(by_kind[RegistryKind.ROUTING_SETTINGS])
        _parse_sandbox_settings(by_kind[RegistryKind.SANDBOX_SETTINGS])
        _validate_mcp(mcp_servers)
        _validate_agents(agent_cards, by_kind, mcp_servers, skills, profiles)
        _validate_workflows(
            by_kind[RegistryKind.WORKFLOW],
            agent_cards,
            profiles,
            by_kind,
        )
        _validate_sandbox(by_kind, profiles, base_sandbox_config)
        _validate_skills(skills)
        _validate_scripts(scripts)
    except AdminApiError:
        raise
    except ValidationError as exc:
        raise AdminValidationError(validation_detail(exc)) from exc
    except ValueError as exc:
        raise AdminValidationError("registry validation failed") from exc

    try:
        build_snapshot(list(records))
    except ValidationError as exc:
        raise AdminValidationError(validation_detail(exc)) from exc
    except ValueError as exc:
        raise AdminValidationError("registry validation failed") from exc


def _parse_agents(records: dict[str, RegistryRecord]) -> dict[str, AgentCard]:
    cards: dict[str, AgentCard] = {}
    for record_id, record in records.items():
        card = AgentCard.model_validate(record_spec_payload(record))
        if card.id != record_id:
            raise AdminValidationError("record id mismatch")
        cards[record_id] = card
    return cards


def _parse_mcp(records: dict[str, RegistryRecord]) -> dict[str, McpServer]:
    servers: dict[str, McpServer] = {}
    for record_id, record in records.items():
        server = McpServer.model_validate(record_spec_payload(record))
        if server.id != record_id:
            raise AdminValidationError("record id mismatch")
        servers[record_id] = server
    return servers


def _parse_skills(records: dict[str, RegistryRecord]) -> dict[str, Skill]:
    skills: dict[str, Skill] = {}
    for record_id, record in records.items():
        skill = Skill.model_validate(record_spec_payload(record))
        if skill.id != record_id:
            raise AdminValidationError("record id mismatch")
        skills[record_id] = skill
    return skills


def _parse_scripts(records: dict[str, RegistryRecord]) -> dict[str, ScriptDefinition]:
    scripts: dict[str, ScriptDefinition] = {}
    for record_id, record in records.items():
        script = ScriptDefinition.model_validate(record_spec_payload(record))
        if script.id != record_id:
            raise AdminValidationError("record id mismatch")
        scripts[record_id] = script
    return scripts


def _parse_profiles(
    records: dict[str, RegistryRecord],
) -> dict[str, SandboxProfile]:
    return {
        record_id: SandboxProfile.model_validate(record.spec)
        for record_id, record in records.items()
    }


def _parse_prompts(records: dict[str, RegistryRecord]) -> dict[str, PromptDefinition]:
    prompts: dict[str, PromptDefinition] = {}
    for record_id, record in records.items():
        prompt = PromptDefinition.model_validate(record_spec_payload(record))
        if prompt.id != record_id:
            raise AdminValidationError("record id mismatch")
        prompts[record_id] = prompt
    return prompts


def _parse_aliases(records: dict[str, RegistryRecord]) -> dict[str, ModelAlias]:
    aliases: dict[str, ModelAlias] = {}
    for record_id, record in records.items():
        alias = ModelAlias.model_validate(record_spec_payload(record))
        if alias.id != record_id:
            raise AdminValidationError("record id mismatch")
        aliases[record_id] = alias
    return aliases


def _parse_security_policies(records: dict[str, RegistryRecord]) -> None:
    for record in records.values():
        SecurityPolicy.model_validate(record.spec)


def _parse_routing_settings(records: dict[str, RegistryRecord]) -> None:
    for record in records.values():
        RoutingSettings.model_validate(record.spec)


def _parse_sandbox_settings(records: dict[str, RegistryRecord]) -> None:
    for record in records.values():
        parse_sandbox_settings(record.spec)


def _validate_mcp(servers: dict[str, McpServer]) -> None:
    for server in servers.values():
        try:
            McpRegistry._validate_server(server, "MCP server")
        except ValueError as exc:
            raise AdminValidationError("MCP server validation failed") from exc


def _validate_skills(skills: dict[str, Skill]) -> None:
    for skill in skills.values():
        if not skill.body.strip():
            raise AdminValidationError("skill body must not be empty")


def _validate_scripts(scripts: dict[str, ScriptDefinition]) -> None:
    for script in scripts.values():
        if not script.body.strip():
            raise AdminValidationError("script body must not be empty")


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
        tool_patterns = [
            *(card.resources.tools or []),
            *card.execution.tool_selection.always_include,
        ]
        for pattern in tool_patterns:
            server = pattern.split(":", 1)[0]
            if any(char in server for char in "*?["):
                continue
            if server in {"sandbox", "brass"}:
                continue
            if server not in mcp_servers:
                raise AdminValidationError(
                    "agent tool allowlist references unknown MCP server"
                )
            if enabled and not mcp_records[server].enabled:
                raise AdminValidationError(
                    "enabled agent tool allowlist references disabled MCP server"
                )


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
    script_records = by_kind[RegistryKind.SCRIPT]
    script_enabled = {
        record_id: record.enabled for record_id, record in script_records.items()
    }
    all_scripts = ScriptRegistry.from_definitions(
        [
            ScriptDefinition.model_validate(record_spec_payload(record))
            for record in script_records.values()
        ],
        include_disabled=True,
    )
    profile_enabled = {
        record_id: record.enabled
        for record_id, record in by_kind[RegistryKind.SANDBOX_PROFILE].items()
    }
    for record_id, record in workflow_records.items():
        card = WorkflowCard.model_validate(record_spec_payload(record))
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
            _validate_refs(card, all_agents, None, all_scripts)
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
            for script_id in workflow_script_ids(card):
                if script_id not in script_records or not script_enabled.get(
                    script_id, False
                ):
                    raise AdminValidationError(
                        "enabled workflow references disabled script"
                    )
            if profile_id and not profile_enabled.get(profile_id, False):
                raise AdminValidationError(
                    "enabled workflow references disabled sandbox profile"
                )


def _validate_sandbox(
    by_kind: dict[RegistryKind, dict[str, RegistryRecord]],
    profiles: dict[str, SandboxProfile],
    base_sandbox_config: SandboxConfig,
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
        default_profile = base_sandbox_config.default_profile
        allowed_secrets = set(base_sandbox_config.allowed_secrets)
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
