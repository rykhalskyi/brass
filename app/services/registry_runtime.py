"""YAML seeding and validated runtime loading for the core registry store."""

from __future__ import annotations

import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from ..agents.factory import AgentFactory
from ..agents.registry import AgentCard, AgentRegistry
from ..config import Settings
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
from ..registries.skill_registry import Skill, SkillRegistry
from ..security.approval import Approver
from ..security.policy import Authorizer
from .sandbox import SandboxConfig, SandboxManager, SandboxProfile

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class CoreRegistrySnapshot:
    agents: AgentRegistry
    mcp_registry: McpRegistry
    skill_registry: SkillRegistry
    sandbox_config: SandboxConfig
    workflows: WorkflowRegistry


class LiveAgentRegistry(AgentRegistry):
    def __init__(self, provider: Callable[[], AgentRegistry]) -> None:
        self._provider = provider

    def get(self, agent_id: str) -> AgentCard | None:
        return self._provider().get(agent_id)

    def all(self) -> list[AgentCard]:
        return self._provider().all()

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


def collect_yaml_records(settings: Settings) -> list[RegistryRecord]:
    records: list[RegistryRecord] = []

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
                source="yaml_seed",
                updated_by="system:seed",
            )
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
                source="yaml_seed",
                updated_by="system:seed",
            )
        )

    agent_registry = AgentRegistry.load(settings.agents_dir, include_disabled=True)
    for agent_card in agent_registry.all():
        records.append(
            RegistryRecord(
                kind=RegistryKind.AGENT,
                id=agent_card.id,
                spec=agent_card.model_dump(mode="json"),
                enabled=agent_card.enabled,
                source="yaml_seed",
                updated_by="system:seed",
            )
        )

    workflow_paths = sorted(Path(settings.workflows_dir).glob("*.yaml"))
    for path in workflow_paths:
        data = yaml.safe_load(path.read_text()) or {}
        workflow_card = WorkflowCard.model_validate(data)
        records.append(
            RegistryRecord(
                kind=RegistryKind.WORKFLOW,
                id=workflow_card.id,
                spec=workflow_card.model_dump(mode="json"),
                enabled=workflow_card.enabled,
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

    return _unique_records(records)


def build_core_snapshot(
    records: Sequence[RegistryRecord],
    *,
    base_sandbox_config: SandboxConfig,
    factory: AgentFactory | None = None,
    authorizer: Authorizer | None = None,
    approver: Approver | None = None,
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

    profiles = {
        record.id: SandboxProfile.model_validate(record.spec)
        for record in by_kind[RegistryKind.SANDBOX_PROFILE]
        if record.enabled
    }
    sandbox_data = base_sandbox_config.model_dump()
    sandbox_data["profiles"] = {
        name: profile.model_dump() for name, profile in profiles.items()
    }
    sandbox_config = SandboxConfig.model_validate(sandbox_data)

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
    )

    return CoreRegistrySnapshot(
        agents=agent_registry,
        mcp_registry=mcp_registry,
        skill_registry=skill_registry,
        sandbox_config=sandbox_config,
        workflows=workflow_registry,
    )


async def seed_registry_store_from_yaml(
    store: RegistryStore,
    settings: Settings,
    *,
    seed_key: str = "yaml_initial",
) -> SeedResult:
    if await store.has_seed(seed_key):
        return SeedResult(ran=False, inserted=0, skipped=0)
    records = collect_yaml_records(settings)
    base_sandbox_config = SandboxConfig.load(settings.sandbox_config_file)
    build_core_snapshot(records, base_sandbox_config=base_sandbox_config)
    return await store.seed_once(seed_key, records)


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
    ) -> None:
        self._store = store
        self._base_sandbox_config = base_sandbox_config
        self._factory = factory
        self._authorizer = authorizer
        self._approver = approver
        self._workflow_manager = workflow_manager
        self._sandbox_manager = sandbox_manager
        self._snapshot: CoreRegistrySnapshot | None = None
        self.last_error: Exception | None = None
        self.on_reload: Callable[[CoreRegistrySnapshot], None] | None = None
        self.agents = LiveAgentRegistry(lambda: self.current.agents)
        self.mcp_registry = LiveMcpRegistry(lambda: self.current.mcp_registry)
        self.skill_registry = LiveSkillRegistry(lambda: self.current.skill_registry)

    @property
    def current(self) -> CoreRegistrySnapshot:
        if self._snapshot is None:
            raise RuntimeError("registry manager has not been loaded")
        return self._snapshot

    async def _load_snapshot(self) -> CoreRegistrySnapshot:
        records: list[RegistryRecord] = []
        for kind in RegistryKind:
            records.extend(await self._store.list_records(kind, include_disabled=True))
        return build_core_snapshot(
            records,
            base_sandbox_config=self._base_sandbox_config,
            factory=self._factory,
            authorizer=self._authorizer,
            approver=self._approver,
        )

    def _install(self, snapshot: CoreRegistrySnapshot) -> None:
        previous_sandbox_config = (
            self._sandbox_manager.config if self._sandbox_manager is not None else None
        )
        try:
            if self._sandbox_manager is not None:
                self._sandbox_manager.config = snapshot.sandbox_config
            if self._workflow_manager is not None:
                self._workflow_manager.install(
                    snapshot.workflows,
                    agents=snapshot.agents,
                    mcp_registry=snapshot.mcp_registry,
                    skill_registry=snapshot.skill_registry,
                    sandbox_config=snapshot.sandbox_config,
                    notify=False,
                )
        except Exception:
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
