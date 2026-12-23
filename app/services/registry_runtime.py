"""YAML seeding and validated runtime loading for the registry store."""

from __future__ import annotations

import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from ..agents.factory import AgentFactory
from ..agents.registry import AgentCard, AgentRegistry, ModelRef
from ..config import RoutingSettings, Settings
from ..orchestration.workflows import (
    WorkflowCard,
    WorkflowRegistry,
    WorkflowRegistryManager,
)
from ..persistence.registry import (
    RegistryKind,
    RegistryRecord,
    RegistryStore,
    SeedResult,
)
from ..registries.mcp_registry import McpRegistry, McpServer
from ..registries.script_registry import ScriptDefinition, ScriptRegistry
from ..registries.skill_registry import Skill, SkillRegistry
from ..security.approval import Approver
from ..security.policy import Authorizer, SecurityPolicy
from .model_aliases import ModelAlias, ModelAliasRegistry
from .prompts import PromptDefinition, PromptRegistry
from .registry_labels import validate_labels
from .sandbox import SandboxConfig, SandboxManager, SandboxProfile

logger = logging.getLogger(__name__)

YAML_INITIAL_SEED_KEY = "yaml_initial_v4"

_SANDBOX_GLOBAL_FIELDS = (
    "backend",
    "allow_local_backend",
    "manage_network_policy",
    "namespace",
    "runner_port",
    "startup_timeout_seconds",
    "default_profile",
    "allowed_secrets",
)


@dataclass(frozen=True)
class CoreRegistrySnapshot:
    agents: AgentRegistry
    mcp_registry: McpRegistry
    skill_registry: SkillRegistry
    scripts: ScriptRegistry
    sandbox_config: SandboxConfig
    workflows: WorkflowRegistry
    security_policy: SecurityPolicy
    prompts: PromptRegistry
    model_aliases: ModelAliasRegistry
    routing_settings: RoutingSettings


class LiveAgentRegistry(AgentRegistry):
    def __init__(self, provider: Callable[[], AgentRegistry]) -> None:
        self._provider = provider

    def get(self, agent_id: str) -> AgentCard | None:
        return self._provider().get(agent_id)

    def all(self) -> list[AgentCard]:
        return self._provider().all()

    def routable_cards(self) -> list[AgentCard]:
        return self._provider().routable_cards()

    def routable(self) -> list[dict[str, Any]]:
        return self._provider().routable()


class LiveMcpRegistry(McpRegistry):
    def __init__(self, provider: Callable[[], McpRegistry]) -> None:
        self._provider = provider

    def get(self, server_id: str) -> McpServer | None:
        return self._provider().get(server_id)

    def all(self) -> list[McpServer]:
        return self._provider().all()

    def __len__(self) -> int:
        return len(self._provider())


class LiveSkillRegistry(SkillRegistry):
    def __init__(self, provider: Callable[[], SkillRegistry]) -> None:
        self._provider = provider

    def get(self, skill_id: str) -> Skill | None:
        return self._provider().get(skill_id)

    def all(self) -> list[Skill]:
        return self._provider().all()

    def __len__(self) -> int:
        return len(self._provider())


class LiveScriptRegistry(ScriptRegistry):
    def __init__(self, provider: Callable[[], ScriptRegistry]) -> None:
        self._provider = provider

    def get(self, script_id: str) -> ScriptDefinition | None:
        return self._provider().get(script_id)

    def all(self) -> list[ScriptDefinition]:
        return self._provider().all()

    def __len__(self) -> int:
        return len(self._provider())


class LivePromptRegistry(PromptRegistry):
    def __init__(self, provider: Callable[[], PromptRegistry]) -> None:
        self._provider = provider

    def get(self, prompt_id: str) -> PromptDefinition | None:
        return self._provider().get(prompt_id)

    def all(self) -> list[PromptDefinition]:
        return self._provider().all()

    def __len__(self) -> int:
        return len(self._provider())

    def resolve(self, card: AgentCard) -> str | None:
        return self._provider().resolve(card)


def _with_enabled(spec: dict[str, Any], enabled: bool) -> dict[str, Any]:
    data = dict(spec)
    data["enabled"] = enabled
    return data


def _unique_records(records: list[RegistryRecord]) -> list[RegistryRecord]:
    seen: set[tuple[RegistryKind, str]] = set()
    for record in records:
        key = (record.kind, record.id)
        if key in seen:
            raise ValueError(f"duplicate {record.kind.value} id {record.id!r}")
        seen.add(key)
    return records


def _sandbox_global_spec(config: SandboxConfig) -> dict[str, Any]:
    return {field: getattr(config, field) for field in _SANDBOX_GLOBAL_FIELDS}


def _derive_model_aliases(
    agent_cards: Sequence[AgentCard],
    workflow_cards: Sequence[WorkflowCard],
    default_model: str | None,
) -> list[ModelAlias]:
    aliases: dict[str, ModelAlias] = {}

    def add(model: ModelRef, owner: str) -> None:
        alias_id = model.name or default_model
        if not alias_id:
            return
        existing = aliases.get(alias_id)
        aliases[alias_id] = ModelAlias(
            id=alias_id,
            provider=model.provider or (existing.provider if existing else "litellm"),
            description=existing.description if existing else owner,
            enabled=True,
            context_tokens=(
                model.context_tokens
                if model.context_tokens is not None
                else (existing.context_tokens if existing else None)
            ),
            max_output_tokens=(
                model.max_output_tokens
                if model.max_output_tokens is not None
                else (existing.max_output_tokens if existing else None)
            ),
        )

    for agent_card in agent_cards:
        add(agent_card.model, f"agent:{agent_card.id}")
    for workflow_card in workflow_cards:
        add(workflow_card.model, f"workflow:{workflow_card.id}")
    if default_model and default_model not in aliases:
        aliases[default_model] = ModelAlias(
            id=default_model,
            provider="litellm",
            description="default model",
            enabled=True,
        )
    return list(aliases.values())


def _document_labels(data: Any) -> dict[str, str]:
    if not isinstance(data, dict) or "labels" not in data:
        return {}
    try:
        return validate_labels(data.get("labels"))
    except ValueError as exc:
        raise ValueError("invalid labels in YAML config") from exc


def _section_entry_labels(path: Path, section: str) -> dict[str, dict[str, str]]:
    if not path.exists():
        return {}
    data = yaml.safe_load(path.read_text()) or {}
    entries = data.get(section) if isinstance(data, dict) else None
    if not isinstance(entries, dict):
        return {}
    result: dict[str, dict[str, str]] = {}
    for entry_id, fields in entries.items():
        if isinstance(fields, dict) and "labels" in fields:
            try:
                result[str(entry_id)] = validate_labels(fields.get("labels"))
            except ValueError as exc:
                raise ValueError("invalid labels in YAML config") from exc
    return result


def collect_yaml_records(settings: Settings) -> list[RegistryRecord]:
    records: list[RegistryRecord] = []

    mcp_labels = _section_entry_labels(settings.registries_dir / "mcp.yaml", "servers")
    mcp_registry = McpRegistry.load(
        settings.registries_dir / "mcp.yaml", include_disabled=True
    )
    for server in mcp_registry.all():
        records.append(
            RegistryRecord(
                kind=RegistryKind.MCP,
                id=server.id,
                spec=server.model_dump(mode="json"),
                enabled=server.enabled,
                labels=mcp_labels.get(server.id, {}),
                source="yaml_seed",
                updated_by="system:seed",
            )
        )

    skill_labels = _section_entry_labels(
        settings.registries_dir / "skills.yaml", "skills"
    )
    skill_registry = SkillRegistry.load(
        settings.registries_dir / "skills.yaml",
        settings.config_dir,
        include_disabled=True,
    )
    for skill in skill_registry.all():
        records.append(
            RegistryRecord(
                kind=RegistryKind.SKILL,
                id=skill.id,
                spec=skill.model_dump(mode="json"),
                enabled=skill.enabled,
                labels=skill_labels.get(skill.id, {}),
                source="yaml_seed",
                updated_by="system:seed",
            )
        )

    script_labels: dict[str, dict[str, str]] = {}
    if Path(settings.scripts_dir).exists():
        for path in sorted(Path(settings.scripts_dir).glob("*.yaml")):
            data = yaml.safe_load(path.read_text()) or {}
            if isinstance(data, dict) and isinstance(data.get("id"), str):
                script_labels[data["id"]] = _document_labels(data)
    script_registry = ScriptRegistry.load_directory(
        settings.scripts_dir, include_disabled=True
    )
    for script in script_registry.all():
        records.append(
            RegistryRecord(
                kind=RegistryKind.SCRIPT,
                id=script.id,
                spec=script.model_dump(mode="json"),
                enabled=script.enabled,
                labels=script_labels.get(script.id, {}),
                source="yaml_seed",
                updated_by="system:seed",
            )
        )

    agent_labels: dict[str, dict[str, str]] = {}
    if Path(settings.agents_dir).exists():
        for path in sorted(Path(settings.agents_dir).glob("*.yaml")):
            data = yaml.safe_load(path.read_text()) or {}
            if isinstance(data, dict) and isinstance(data.get("id"), str):
                agent_labels[data["id"]] = _document_labels(data)
    agent_registry = AgentRegistry.load(settings.agents_dir, include_disabled=True)
    agent_cards = agent_registry.all()
    for agent_card in agent_cards:
        records.append(
            RegistryRecord(
                kind=RegistryKind.AGENT,
                id=agent_card.id,
                spec=agent_card.model_dump(mode="json"),
                enabled=agent_card.enabled,
                labels=agent_labels.get(agent_card.id, {}),
                source="yaml_seed",
                updated_by="system:seed",
            )
        )

    workflow_paths = sorted(Path(settings.workflows_dir).glob("*.yaml"))
    workflow_cards: list[WorkflowCard] = []
    for path in workflow_paths:
        data = yaml.safe_load(path.read_text()) or {}
        labels = _document_labels(data)
        if isinstance(data, dict) and "labels" in data:
            data = {key: value for key, value in data.items() if key != "labels"}
        workflow_card = WorkflowCard.model_validate(data)
        workflow_cards.append(workflow_card)
        records.append(
            RegistryRecord(
                kind=RegistryKind.WORKFLOW,
                id=workflow_card.id,
                spec=workflow_card.model_dump(mode="json"),
                enabled=workflow_card.enabled,
                labels=labels,
                source="yaml_seed",
                updated_by="system:seed",
            )
        )

    sandbox_config = SandboxConfig.load(settings.sandbox_config_file)
    for name, profile in sandbox_config.profiles.items():
        records.append(
            RegistryRecord(
                kind=RegistryKind.SANDBOX_PROFILE,
                id=name,
                spec=profile.model_dump(mode="json"),
                enabled=True,
                source="yaml_seed",
                updated_by="system:seed",
            )
        )
    records.append(
        RegistryRecord(
            kind=RegistryKind.SANDBOX_SETTINGS,
            id="default",
            spec=_sandbox_global_spec(sandbox_config),
            enabled=True,
            source="yaml_seed",
            updated_by="system:seed",
        )
    )

    security_policy = SecurityPolicy.load(settings.security_policy_file)
    records.append(
        RegistryRecord(
            kind=RegistryKind.SECURITY_POLICY,
            id="default",
            spec=security_policy.model_dump(mode="json"),
            enabled=True,
            source="yaml_seed",
            updated_by="system:seed",
        )
    )

    prompt_path = Path(settings.prompts_dir)
    if prompt_path.exists():
        for file in sorted(prompt_path.glob("*.md")):
            definition = PromptDefinition(
                id=file.stem,
                name=file.stem,
                body=file.read_text(),
            )
            records.append(
                RegistryRecord(
                    kind=RegistryKind.PROMPT,
                    id=definition.id,
                    spec=definition.model_dump(mode="json"),
                    enabled=True,
                    source="yaml_seed",
                    updated_by="system:seed",
                )
            )

    for alias in _derive_model_aliases(
        agent_cards, workflow_cards, settings.default_model
    ):
        records.append(
            RegistryRecord(
                kind=RegistryKind.MODEL_ALIAS,
                id=alias.id,
                spec=alias.model_dump(mode="json"),
                enabled=alias.enabled,
                source="yaml_seed",
                updated_by="system:seed",
            )
        )

    records.append(
        RegistryRecord(
            kind=RegistryKind.ROUTING_SETTINGS,
            id="default",
            spec=settings.routing.model_dump(mode="json"),
            enabled=True,
            source="yaml_seed",
            updated_by="system:seed",
        )
    )

    return _unique_records(records)


def build_core_snapshot(
    records: Sequence[RegistryRecord],
    *,
    base_sandbox_config: SandboxConfig,
    factory: AgentFactory | None = None,
    authorizer: Authorizer | None = None,
    approver: Approver | None = None,
    base_security_policy: SecurityPolicy | None = None,
    base_prompts: PromptRegistry | None = None,
    base_routing_settings: RoutingSettings | None = None,
    sandbox_overrides: dict[str, Any] | None = None,
    default_model: str | None = None,
    require_profile_records: bool = False,
) -> CoreRegistrySnapshot:
    by_kind: dict[RegistryKind, list[RegistryRecord]] = {kind: [] for kind in RegistryKind}
    for record in records:
        by_kind[record.kind].append(record)

    mcp_servers = [
        McpServer.model_validate(_with_enabled(record.spec, record.enabled))
        for record in by_kind[RegistryKind.MCP]
    ]
    mcp_registry = McpRegistry.from_servers(mcp_servers)

    skills = [
        Skill.model_validate(_with_enabled(record.spec, record.enabled))
        for record in by_kind[RegistryKind.SKILL]
    ]
    skill_registry = SkillRegistry.from_skills(skills)

    script_definitions = [
        ScriptDefinition.model_validate(_with_enabled(record.spec, record.enabled))
        for record in by_kind[RegistryKind.SCRIPT]
    ]
    scripts = ScriptRegistry.from_definitions(script_definitions)

    profile_records = by_kind[RegistryKind.SANDBOX_PROFILE]
    if profile_records:
        profiles = {
            record.id: SandboxProfile.model_validate(record.spec)
            for record in profile_records
            if record.enabled
        }
    elif require_profile_records:
        raise ValueError("registry store has no sandbox_profile records")
    else:
        profiles = {
            name: profile.model_copy(deep=True)
            for name, profile in base_sandbox_config.profiles.items()
        }

    sandbox_global_records = [
        record for record in by_kind[RegistryKind.SANDBOX_SETTINGS] if record.enabled
    ]
    if sandbox_global_records:
        global_record = next(
            (record for record in sandbox_global_records if record.id == "default"),
            sandbox_global_records[0],
        )
        sandbox_data = dict(global_record.spec)
        sandbox_data["profiles"] = {
            name: profile.model_dump() for name, profile in profiles.items()
        }
        sandbox_config = SandboxConfig.model_validate(sandbox_data)
    else:
        sandbox_data = base_sandbox_config.model_dump()
        sandbox_data["profiles"] = {
            name: profile.model_dump() for name, profile in profiles.items()
        }
        sandbox_config = SandboxConfig.model_validate(sandbox_data)
    if sandbox_overrides:
        sandbox_config = sandbox_config.with_overrides(
            backend=sandbox_overrides.get("backend"),
            allow_local_backend=sandbox_overrides.get("allow_local_backend"),
            namespace=sandbox_overrides.get("namespace"),
            image=sandbox_overrides.get("image"),
            runner_port=sandbox_overrides.get("runner_port"),
            startup_timeout_seconds=sandbox_overrides.get("startup_timeout_seconds"),
        )

    policy_records = [
        record for record in by_kind[RegistryKind.SECURITY_POLICY] if record.enabled
    ]
    if policy_records:
        policy_record = next(
            (record for record in policy_records if record.id == "default"),
            policy_records[0],
        )
        security_policy = SecurityPolicy.model_validate(policy_record.spec)
    else:
        security_policy = base_security_policy or SecurityPolicy()

    prompt_records = by_kind[RegistryKind.PROMPT]
    if prompt_records:
        prompt_definitions = [
            PromptDefinition.model_validate(_with_enabled(record.spec, record.enabled))
            for record in prompt_records
        ]
        prompts = PromptRegistry.from_definitions(prompt_definitions)
    else:
        prompts = base_prompts or PromptRegistry([])

    routing_records = [
        record for record in by_kind[RegistryKind.ROUTING_SETTINGS] if record.enabled
    ]
    if routing_records:
        routing_record = next(
            (record for record in routing_records if record.id == "default"),
            routing_records[0],
        )
        routing_settings = RoutingSettings.model_validate(routing_record.spec)
    else:
        routing_settings = base_routing_settings or RoutingSettings()

    agents = [
        AgentCard.model_validate(_with_enabled(record.spec, record.enabled))
        for record in by_kind[RegistryKind.AGENT]
    ]
    agent_registry = AgentRegistry.from_cards(
        agents,
        mcp_registry=mcp_registry,
        skill_registry=skill_registry,
    )
    for card in agent_registry.all():
        if card.resources.sandbox and card.resources.sandbox not in sandbox_config.profiles:
            raise ValueError(
                f"agent {card.id!r} references unknown sandbox profile "
                f"{card.resources.sandbox!r}"
            )

    workflows = [
        WorkflowCard.model_validate(_with_enabled(record.spec, record.enabled))
        for record in by_kind[RegistryKind.WORKFLOW]
    ]
    workflow_registry = WorkflowRegistry.from_cards(
        workflows,
        agents=agent_registry,
        factory=factory,
        mcp_registry=mcp_registry,
        skill_registry=skill_registry,
        authorizer=authorizer,
        approver=approver,
        sandbox_config=sandbox_config,
        prompt_registry=prompts,
        script_registry=scripts,
    )

    alias_records = by_kind[RegistryKind.MODEL_ALIAS]
    if alias_records:
        aliases = [
            ModelAlias.model_validate(_with_enabled(record.spec, record.enabled))
            for record in alias_records
        ]
        model_aliases = ModelAliasRegistry.from_aliases(aliases)
    else:
        model_aliases = ModelAliasRegistry.from_aliases(
            _derive_model_aliases(agents, workflows, default_model)
        )

    return CoreRegistrySnapshot(
        agents=agent_registry,
        mcp_registry=mcp_registry,
        skill_registry=skill_registry,
        scripts=scripts,
        sandbox_config=sandbox_config,
        workflows=workflow_registry,
        security_policy=security_policy,
        prompts=prompts,
        model_aliases=model_aliases,
        routing_settings=routing_settings,
    )


async def seed_registry_store_from_yaml(
    store: RegistryStore,
    settings: Settings,
    *,
    seed_key: str = YAML_INITIAL_SEED_KEY,
) -> SeedResult:
    if await store.has_seed(seed_key):
        return SeedResult(ran=False, inserted=0, skipped=0)
    records = collect_yaml_records(settings)
    base_sandbox_config = SandboxConfig.load(settings.sandbox_config_file)
    build_core_snapshot(
        records,
        base_sandbox_config=base_sandbox_config,
        base_security_policy=SecurityPolicy.load(settings.security_policy_file),
        base_prompts=PromptRegistry.load_directory(settings.prompts_dir),
        base_routing_settings=settings.routing,
        default_model=settings.default_model,
    )
    return await store.seed_once(seed_key, records)


def _update_routing_settings(target: RoutingSettings, source: RoutingSettings) -> None:
    target.enabled = source.enabled
    target.embedding_model = source.embedding_model
    target.embedding_dim = source.embedding_dim
    target.document_prefix = source.document_prefix
    target.query_prefix = source.query_prefix
    target.k = source.k
    target.sim_threshold = source.sim_threshold
    target.abs_min = source.abs_min


class RegistryManager:
    def __init__(
        self,
        *,
        store: RegistryStore,
        base_sandbox_config: SandboxConfig,
        factory: AgentFactory | None = None,
        authorizer: Authorizer | None = None,
        approver: Approver | None = None,
        workflow_manager: WorkflowRegistryManager | None = None,
        sandbox_manager: SandboxManager | None = None,
        base_security_policy: SecurityPolicy | None = None,
        base_prompts: PromptRegistry | None = None,
        base_routing_settings: RoutingSettings | None = None,
        sandbox_overrides: dict[str, Any] | None = None,
        default_model: str | None = None,
    ) -> None:
        self._store = store
        self._base_sandbox_config = base_sandbox_config
        self._factory = factory
        self._authorizer = authorizer
        self._approver = approver
        self._workflow_manager = workflow_manager
        self._sandbox_manager = sandbox_manager
        self._base_security_policy = base_security_policy
        self._base_prompts = base_prompts
        self._base_routing_settings = base_routing_settings
        self._sandbox_overrides = sandbox_overrides
        self._default_model = default_model
        self._snapshot: CoreRegistrySnapshot | None = None
        self.last_error: Exception | None = None
        self.on_reload: Callable[[CoreRegistrySnapshot], None] | None = None
        self.routing_settings = (
            base_routing_settings.model_copy(deep=True)
            if base_routing_settings is not None
            else RoutingSettings()
        )
        self.agents = LiveAgentRegistry(lambda: self.current.agents)
        self.mcp_registry = LiveMcpRegistry(lambda: self.current.mcp_registry)
        self.skill_registry = LiveSkillRegistry(lambda: self.current.skill_registry)
        self.script_registry = LiveScriptRegistry(lambda: self.current.scripts)
        self.prompts = LivePromptRegistry(lambda: self.current.prompts)

    @property
    def current(self) -> CoreRegistrySnapshot:
        if self._snapshot is None:
            raise RuntimeError("registry manager has not been loaded")
        return self._snapshot

    @property
    def base_sandbox_config(self) -> SandboxConfig:
        return self._base_sandbox_config

    def build_candidate_snapshot(
        self, records: Sequence[RegistryRecord]
    ) -> CoreRegistrySnapshot:
        return build_core_snapshot(
            records,
            base_sandbox_config=self._base_sandbox_config,
            factory=self._factory,
            authorizer=self._authorizer,
            approver=self._approver,
            base_security_policy=self._base_security_policy,
            base_prompts=self._base_prompts,
            base_routing_settings=self._base_routing_settings,
            sandbox_overrides=self._sandbox_overrides,
            default_model=self._default_model,
            require_profile_records=True,
        )

    async def _load_snapshot(self) -> CoreRegistrySnapshot:
        records: list[RegistryRecord] = []
        for kind in RegistryKind:
            records.extend(await self._store.list_records(kind, include_disabled=True))
        return self.build_candidate_snapshot(records)

    def _install(self, snapshot: CoreRegistrySnapshot) -> None:
        previous_sandbox_config = (
            self._sandbox_manager.config if self._sandbox_manager is not None else None
        )
        previous_policy = self._authorizer.policy if self._authorizer is not None else None
        previous_routing = self.routing_settings.model_copy(deep=True)
        try:
            if self._authorizer is not None:
                self._authorizer.policy = snapshot.security_policy
            _update_routing_settings(self.routing_settings, snapshot.routing_settings)
            if self._sandbox_manager is not None:
                self._sandbox_manager.config = snapshot.sandbox_config
            if self._workflow_manager is not None:
                self._workflow_manager.install(
                    snapshot.workflows,
                    agents=snapshot.agents,
                    mcp_registry=snapshot.mcp_registry,
                    skill_registry=snapshot.skill_registry,
                    sandbox_config=snapshot.sandbox_config,
                    prompt_registry=self.prompts,
                    script_registry=snapshot.scripts,
                    notify=False,
                )
        except Exception:
            if self._authorizer is not None and previous_policy is not None:
                self._authorizer.policy = previous_policy
            _update_routing_settings(self.routing_settings, previous_routing)
            if self._sandbox_manager is not None and previous_sandbox_config is not None:
                self._sandbox_manager.config = previous_sandbox_config
            raise
        self._snapshot = snapshot
        self.last_error = None
        if self.on_reload is not None:
            try:
                self.on_reload(snapshot)
            except Exception:
                logger.exception("registry reload hook failed")

    async def load(self) -> CoreRegistrySnapshot:
        try:
            snapshot = await self._load_snapshot()
            self._install(snapshot)
        except Exception as exc:
            self.last_error = exc
            raise
        return snapshot

    async def reload(self) -> CoreRegistrySnapshot:
        try:
            snapshot = await self._load_snapshot()
            self._install(snapshot)
        except Exception as exc:
            self.last_error = exc
            logger.exception("registry reload failed; keeping last-good registry")
            if self._snapshot is None:
                raise
            return self._snapshot
        return snapshot
