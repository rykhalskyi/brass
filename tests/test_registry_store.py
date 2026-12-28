import asyncio
import copy
from collections import defaultdict
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from langgraph.checkpoint.memory import MemorySaver

from app.agents.registry import AgentRegistry
from app.config import Settings, get_settings
from app.main import app as brass_app
from app.orchestration.workflows import WorkflowRegistryManager
from app.persistence.registry import (
    RegistryBatchChange,
    RegistryConflict,
    RegistryKind,
    RegistryNotFound,
    RegistryRecord,
    SeedResult,
    utcnow,
)
from app.security.context import UserContext
from app.security.policy import Authorizer
from app.services.registry_runtime import (
    RegistryManager,
    build_core_snapshot,
    collect_yaml_records,
    seed_registry_store_from_yaml,
)
from app.services.sandbox import SandboxConfig, SandboxManager


class FakeRegistryStore:
    def __init__(self) -> None:
        self.records: dict[tuple[RegistryKind, str], RegistryRecord] = {}
        self._history: dict[tuple[RegistryKind, str], list[RegistryRecord]] = defaultdict(list)
        self._seeds: set[str] = set()
        self._write_lock = asyncio.Lock()
        self.lock_entries = 0

    async def ensure_schema(self) -> None:
        return None

    async def get(self, kind: RegistryKind, record_id: str) -> RegistryRecord | None:
        return self.records.get((kind, record_id))

    async def list_records(
        self, kind: RegistryKind, *, include_disabled: bool = True
    ) -> list[RegistryRecord]:
        records = [r for (k, _), r in self.records.items() if k == kind]
        if not include_disabled:
            records = [r for r in records if r.enabled]
        return sorted(records, key=lambda r: r.id)

    async def count(self, kind: RegistryKind | None = None) -> int:
        if kind is None:
            return len(self.records)
        return sum(1 for k, _ in self.records if k == kind)

    async def create(self, record: RegistryRecord) -> RegistryRecord:
        key = (record.kind, record.id)
        if key in self.records:
            raise RegistryConflict(f"{record.kind.value} {record.id!r} already exists")
        now = utcnow()
        history = self._history.get(key, [])
        next_version = max((item.version for item in history), default=0) + 1
        created = RegistryRecord(
            kind=record.kind,
            id=record.id,
            spec=copy.deepcopy(record.spec),
            enabled=record.enabled,
            labels=copy.deepcopy(record.labels),
            version=next_version,
            source=record.source,
            updated_by=record.updated_by,
            created_at=now,
            updated_at=now,
        )
        self.records[key] = created
        self._history[key].append(created)
        return created

    async def update(
        self,
        kind: RegistryKind,
        record_id: str,
        *,
        spec: dict[str, Any] | None = None,
        enabled: bool | None = None,
        labels: dict[str, str] | None = None,
        source: str = "api",
        updated_by: str = "system",
    ) -> RegistryRecord:
        key = (kind, record_id)
        current = self.records.get(key)
        if current is None:
            raise RegistryNotFound(f"{kind.value} {record_id!r} not found")
        updated = RegistryRecord(
            kind=kind,
            id=record_id,
            spec=copy.deepcopy(spec if spec is not None else current.spec),
            enabled=enabled if enabled is not None else current.enabled,
            labels=copy.deepcopy(labels if labels is not None else current.labels),
            version=current.version + 1,
            source=source,
            updated_by=updated_by,
            created_at=current.created_at,
            updated_at=utcnow(),
        )
        self.records[key] = updated
        self._history[key].append(updated)
        return updated

    async def set_enabled(
        self,
        kind: RegistryKind,
        record_id: str,
        *,
        enabled: bool,
        source: str = "api",
        updated_by: str = "system",
    ) -> RegistryRecord:
        return await self.update(
            kind,
            record_id,
            enabled=enabled,
            source=source,
            updated_by=updated_by,
        )

    async def delete(
        self,
        kind: RegistryKind,
        record_id: str,
        *,
        source: str = "api",
        updated_by: str = "system",
    ) -> bool:
        key = (kind, record_id)
        current = self.records.pop(key, None)
        if current is None:
            return False
        tombstone = RegistryRecord(
            kind=current.kind,
            id=current.id,
            spec=copy.deepcopy(current.spec),
            enabled=current.enabled,
            labels=copy.deepcopy(current.labels),
            version=current.version + 1,
            source=source,
            updated_by=updated_by,
            created_at=current.created_at,
            updated_at=utcnow(),
            deleted=True,
        )
        self._history[key].append(tombstone)
        return True

    async def apply_changes(
        self,
        changes: list[RegistryBatchChange],
        *,
        source: str = "api",
        updated_by: str = "system",
    ) -> list[RegistryRecord]:
        records_backup = copy.deepcopy(self.records)
        history_backup = copy.deepcopy(self._history)
        results: list[RegistryRecord] = []
        try:
            for change in changes:
                key = (change.kind, change.id)
                current = self.records.get(key)
                if current is None:
                    raise RegistryNotFound(
                        f"{change.kind.value} {change.id!r} not found"
                    )
                if change.action == "delete":
                    tombstone = RegistryRecord(
                        kind=current.kind,
                        id=current.id,
                        spec=copy.deepcopy(current.spec),
                        enabled=current.enabled,
                        labels=copy.deepcopy(current.labels),
                        version=current.version + 1,
                        source=source,
                        updated_by=updated_by,
                        created_at=current.created_at,
                        updated_at=utcnow(),
                        deleted=True,
                    )
                    self._history[key].append(tombstone)
                    self.records.pop(key, None)
                    results.append(tombstone)
                else:
                    updated = RegistryRecord(
                        kind=change.kind,
                        id=change.id,
                        spec=copy.deepcopy(
                            change.spec if change.spec is not None else current.spec
                        ),
                        enabled=(
                            change.enabled
                            if change.enabled is not None
                            else current.enabled
                        ),
                        labels=copy.deepcopy(
                            change.labels
                            if change.labels is not None
                            else current.labels
                        ),
                        version=current.version + 1,
                        source=source,
                        updated_by=updated_by,
                        created_at=current.created_at,
                        updated_at=utcnow(),
                    )
                    self.records[key] = updated
                    self._history[key].append(updated)
                    results.append(updated)
        except Exception:
            self.records = records_backup
            self._history = history_backup
            raise
        return results

    @asynccontextmanager
    async def write_lock(self):
        self.lock_entries += 1
        async with self._write_lock:
            yield

    async def history(self, kind: RegistryKind, record_id: str) -> list[RegistryRecord]:
        return list(self._history.get((kind, record_id), []))

    async def has_seed(self, name: str) -> bool:
        return name in self._seeds

    async def seed(self, records: list[RegistryRecord]) -> SeedResult:
        inserted = 0
        skipped = 0
        for record in records:
            if (record.kind, record.id) in self.records:
                skipped += 1
                continue
            await self.create(record)
            inserted += 1
        return SeedResult(ran=True, inserted=inserted, skipped=skipped)

    async def seed_once(self, name: str, records: list[RegistryRecord]) -> SeedResult:
        if name in self._seeds:
            return SeedResult(ran=False, inserted=0, skipped=0)
        result = await self.seed(records)
        self._seeds.add(name)
        return SeedResult(ran=True, inserted=result.inserted, skipped=result.skipped)


def _settings(**overrides) -> Settings:
    return Settings(_env_file=None, **overrides)


@pytest.fixture(autouse=True)
def _clear_settings_cache():
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def _core_records() -> list[RegistryRecord]:
    return [
        RegistryRecord(
            kind=RegistryKind.MCP,
            id="m",
            spec={
                "id": "m",
                "name": "M",
                "transport": "streamable-http",
                "endpoint": "http://m/mcp",
                "enabled": True,
            },
            source="test",
            updated_by="test",
        ),
        RegistryRecord(
            kind=RegistryKind.SKILL,
            id="s",
            spec={
                "id": "s",
                "name": "S",
                "enabled": True,
                "version": 1,
                "file": "skills/s.md",
                "body": "Do X.",
            },
            source="test",
            updated_by="test",
        ),
        RegistryRecord(
            kind=RegistryKind.AGENT,
            id="a",
            spec={
                "id": "a",
                "name": "A",
                "description": "v1",
                "enabled": True,
                "resources": {"mcp": ["m"], "skills": ["s"]},
            },
            source="test",
            updated_by="test",
        ),
        RegistryRecord(
            kind=RegistryKind.WORKFLOW,
            id="w",
            spec={
                "id": "w",
                "kind": "workflow",
                "name": "W",
                "enabled": True,
                "nodes": [{"id": "step", "kind": "agent", "ref": "a"}],
                "edges": [{"from": "step", "to": "END"}],
            },
            source="test",
            updated_by="test",
        ),
        RegistryRecord(
            kind=RegistryKind.SANDBOX_PROFILE,
            id="default",
            spec={"workdir": "/workspace", "image": "sandbox:test"},
            source="test",
            updated_by="test",
        ),
    ]


def test_collect_yaml_records_covers_core_kinds_and_validates():
    settings = get_settings()

    records = collect_yaml_records(settings)

    assert {record.kind for record in records} == set(RegistryKind)
    ids = {(record.kind, record.id) for record in records}
    assert (RegistryKind.AGENT, "general_assistant") in ids
    assert (RegistryKind.WORKFLOW, "infra_remediation") in ids
    assert (RegistryKind.MCP, "ragatool") in ids
    assert (RegistryKind.SKILL, "k8s-triage") in ids
    assert (RegistryKind.SANDBOX_PROFILE, "default") in ids

    snapshot = build_core_snapshot(
        records,
        base_sandbox_config=SandboxConfig.load(settings.sandbox_config_file),
    )
    assert snapshot.agents.get("general_assistant") is not None
    assert snapshot.workflows.get("infra_remediation") is not None
    assert snapshot.mcp_registry.get("ragatool") is not None
    skill = snapshot.skill_registry.get("k8s-triage")
    assert skill is not None and skill.body.strip()
    assert "python-dev" in snapshot.sandbox_config.profiles


def test_build_snapshot_rejects_unknown_agent_resource_and_sandbox_profile():
    with pytest.raises(ValueError, match="unknown/disabled resources"):
        build_core_snapshot(
            [
                RegistryRecord(
                    kind=RegistryKind.AGENT,
                    id="a",
                    spec={
                        "id": "a",
                        "name": "A",
                        "resources": {"skills": ["missing"]},
                    },
                )
            ],
            base_sandbox_config=SandboxConfig(),
        )

    with pytest.raises(ValueError, match="unknown sandbox profile"):
        build_core_snapshot(
            [
                RegistryRecord(
                    kind=RegistryKind.AGENT,
                    id="a",
                    spec={
                        "id": "a",
                        "name": "A",
                        "resources": {"sandbox": "missing"},
                    },
                )
            ],
            base_sandbox_config=SandboxConfig(),
        )


def test_build_snapshot_uses_record_enabled_flag():
    records = [
        RegistryRecord(
            kind=RegistryKind.MCP,
            id="m",
            spec={
                "id": "m",
                "name": "M",
                "transport": "streamable-http",
                "endpoint": "http://m/mcp",
                "enabled": True,
            },
            enabled=False,
        ),
        RegistryRecord(
            kind=RegistryKind.SANDBOX_PROFILE,
            id="default",
            spec={"image": "sandbox:test"},
            enabled=False,
        ),
    ]

    snapshot = build_core_snapshot(records, base_sandbox_config=SandboxConfig())

    assert snapshot.mcp_registry.get("m") is None
    assert "default" not in snapshot.sandbox_config.profiles


async def test_seed_from_yaml_is_once_and_preserves_edits(tmp_path: Path):
    store = FakeRegistryStore()
    settings = get_settings()

    first = await seed_registry_store_from_yaml(store, settings)
    assert first.ran is True
    assert first.inserted > 0

    second = await seed_registry_store_from_yaml(store, settings)
    assert second == SeedResult(ran=False, inserted=0, skipped=0)

    broken = _settings(
        config_dir=tmp_path,
        registries_dir=tmp_path / "registries",
        agents_dir=tmp_path / "agents",
        workflows_dir=tmp_path / "workflows",
        sandbox_config_file=tmp_path / "sandbox.yaml",
    )
    broken.registries_dir.mkdir()
    broken.agents_dir.mkdir()
    broken.workflows_dir.mkdir()
    (broken.registries_dir / "mcp.yaml").write_text(
        "servers:\n  broken:\n    name: Broken\n"
    )
    skipped_after_seed = await seed_registry_store_from_yaml(store, broken)
    assert skipped_after_seed == SeedResult(ran=False, inserted=0, skipped=0)

    original = store.records[(RegistryKind.AGENT, "general_assistant")]
    edited_spec = copy.deepcopy(original.spec)
    edited_spec["description"] = "edited in store"
    await store.update(
        RegistryKind.AGENT,
        "general_assistant",
        spec=edited_spec,
        source="api",
        updated_by="admin:alice",
    )

    await seed_registry_store_from_yaml(store, settings)
    fetched = await store.get(RegistryKind.AGENT, "general_assistant")
    assert fetched is not None
    assert fetched.spec["description"] == "edited in store"
    assert fetched.version == 2

    explicit = await store.seed(collect_yaml_records(settings))
    assert explicit.inserted == 0
    assert explicit.skipped == len(store.records)

    with pytest.raises(RegistryConflict):
        await store.create(original)
    with pytest.raises(RegistryNotFound):
        await store.update(RegistryKind.AGENT, "missing", spec={})


async def test_registry_manager_loads_reloads_and_keeps_last_good(tmp_path: Path):
    store = FakeRegistryStore()
    await store.seed(_core_records())
    base_config = SandboxConfig()
    workflow_manager = WorkflowRegistryManager(
        directory=tmp_path,
        agents=AgentRegistry([]),
        sandbox_config=base_config,
    )
    sandbox_manager = SandboxManager(base_config)
    manager = RegistryManager(
        store=store,
        base_sandbox_config=base_config,
        workflow_manager=workflow_manager,
        sandbox_manager=sandbox_manager,
    )
    snapshot = await manager.load()
    reloads = []
    manager.on_reload = reloads.append

    assert snapshot.agents.get("a") is not None
    assert manager.agents.get("a") is not None
    assert manager.mcp_registry.get("m") is not None
    assert manager.skill_registry.get("s") is not None
    assert workflow_manager.current.get("w") is not None
    assert workflow_manager.current.get_compiled("w") is not None
    assert "default" in sandbox_manager.config.profiles
    assert reloads == []

    agent_spec = copy.deepcopy((await store.get(RegistryKind.AGENT, "a")).spec)
    agent_spec["description"] = "v2"
    await store.update(
        RegistryKind.AGENT,
        "a",
        spec=agent_spec,
        source="api",
        updated_by="admin:alice",
    )
    reloaded = await manager.reload()
    assert manager.last_error is None
    assert reloaded.agents.get("a").description == "v2"
    assert manager.agents.get("a").description == "v2"
    assert len(reloads) == 1

    broken_spec = copy.deepcopy(agent_spec)
    broken_spec["execution"] = {"max_iterations": 0}
    await store.update(
        RegistryKind.AGENT,
        "a",
        spec=broken_spec,
        source="api",
        updated_by="admin:alice",
    )
    kept = await manager.reload()
    assert manager.last_error is not None
    assert kept.agents.get("a").description == "v2"
    assert manager.agents.get("a").description == "v2"
    assert workflow_manager.current.get("w") is not None
    assert len(reloads) == 1

    fixed_spec = copy.deepcopy(agent_spec)
    fixed_spec["description"] = "v3"
    await store.update(
        RegistryKind.AGENT,
        "a",
        spec=fixed_spec,
        source="api",
        updated_by="admin:alice",
    )
    await manager.reload()
    assert manager.last_error is None
    assert manager.agents.get("a").description == "v3"
    assert len(reloads) == 2


def _memory_conversation_store():
    from app.persistence.conversations import InMemoryConversationStore

    return InMemoryConversationStore()


def test_postgres_registry_backend_requires_database_url(monkeypatch):
    monkeypatch.setenv("REGISTRY_BACKEND", "postgres")
    monkeypatch.setenv("DATABASE_URL", "")
    get_settings.cache_clear()

    with pytest.raises(ValueError, match="REGISTRY_BACKEND=postgres requires DATABASE_URL"):
        with TestClient(brass_app):
            pass


def test_lifespan_boots_from_postgres_store_and_persists_restart_edits(monkeypatch):
    store = FakeRegistryStore()

    @asynccontextmanager
    async def _memory_checkpointer():
        yield MemorySaver()

    monkeypatch.setenv("REGISTRY_BACKEND", "postgres")
    monkeypatch.setenv("DATABASE_URL", "postgresql://fake/brass")
    monkeypatch.setenv("APPROVAL_BACKEND", "webhook")
    monkeypatch.setenv("APPROVAL_URL", "")
    monkeypatch.setenv("ROUTING_ENABLED", "false")
    monkeypatch.setattr("app.main.make_registry_store", lambda _url: store)
    monkeypatch.setattr(
        "app.main.make_conversation_store",
        lambda _url: _memory_conversation_store(),
    )
    monkeypatch.setattr("app.main.make_checkpointer", _memory_checkpointer)
    get_settings.cache_clear()
    settings = get_settings()

    with TestClient(brass_app):
        manager = brass_app.state.registry_manager
        assert manager is not None
        assert brass_app.state.registry.get("general_assistant") is not None
        assert "sandbox:exec" in brass_app.state.authorizer.policy.approval_required
        prompt = manager.prompts.get("general_assistant")
        assert prompt is not None
        assert prompt.body == (settings.prompts_dir / "general_assistant.md").read_text()
        assert manager.routing_settings.k == settings.routing.k
        assert "python-dev" in brass_app.state.sandbox_manager.config.profiles

    async def _edit_records():
        agent = store.records[(RegistryKind.AGENT, "general_assistant")]
        edited_spec = copy.deepcopy(agent.spec)
        edited_spec["description"] = "persisted across restart"
        await store.update(
            RegistryKind.AGENT,
            "general_assistant",
            spec=edited_spec,
            source="api",
            updated_by="admin:alice",
        )

        policy = store.records[(RegistryKind.SECURITY_POLICY, "default")]
        policy_spec = copy.deepcopy(policy.spec)
        policy_spec["default"] = "deny"
        policy_spec["approval_required"] = ["custom:approve"]
        await store.update(
            RegistryKind.SECURITY_POLICY,
            "default",
            spec=policy_spec,
            source="api",
            updated_by="admin:alice",
        )

        prompt_record = store.records[(RegistryKind.PROMPT, "general_assistant")]
        prompt_spec = copy.deepcopy(prompt_record.spec)
        prompt_spec["body"] = "persisted prompt"
        await store.update(
            RegistryKind.PROMPT,
            "general_assistant",
            spec=prompt_spec,
            source="api",
            updated_by="admin:alice",
        )

        routing = store.records[(RegistryKind.ROUTING_SETTINGS, "default")]
        routing_spec = copy.deepcopy(routing.spec)
        routing_spec["k"] = 9
        await store.update(
            RegistryKind.ROUTING_SETTINGS,
            "default",
            spec=routing_spec,
            source="api",
            updated_by="admin:alice",
        )

        sandbox = store.records[(RegistryKind.SANDBOX_SETTINGS, "default")]
        sandbox_spec = copy.deepcopy(sandbox.spec)
        sandbox_spec["namespace"] = "persisted-ns"
        await store.update(
            RegistryKind.SANDBOX_SETTINGS,
            "default",
            spec=sandbox_spec,
            source="api",
            updated_by="admin:alice",
        )

    asyncio.run(_edit_records())

    get_settings.cache_clear()
    with TestClient(brass_app):
        card = brass_app.state.registry.get("general_assistant")
        assert card is not None
        assert card.description == "persisted across restart"
        assert brass_app.state.authorizer.policy.approval_required == [
            "custom:approve"
        ]
        loaded_authorizer = Authorizer(brass_app.state.authorizer.policy)
        assert (
            loaded_authorizer.can_use_tool(
                UserContext(service_id="svc"), "srv", "tool"
            )
            is False
        )
        assert brass_app.state.authorizer.requires_approval("custom", "approve")
        manager = brass_app.state.registry_manager
        assert manager is not None
        assert manager.prompts.get("general_assistant").body == "persisted prompt"
        assert manager.routing_settings.k == 9
        assert brass_app.state.sandbox_manager.config.namespace == "persisted-ns"
        fetched = asyncio.run(store.get(RegistryKind.AGENT, "general_assistant"))
        assert fetched is not None
        assert fetched.version == 2


def test_yaml_lifespan_resets_postgres_registry_state(monkeypatch):
    monkeypatch.setenv("REGISTRY_BACKEND", "yaml")
    get_settings.cache_clear()
    brass_app.state.registry_store = object()
    brass_app.state.registry_manager = object()

    with TestClient(brass_app):
        assert brass_app.state.registry_store is None
        assert brass_app.state.registry_manager is None


async def test_registry_manager_load_records_last_error_and_restores_on_install_failure(
    tmp_path: Path, monkeypatch
):
    store = FakeRegistryStore()
    broken_spec = {
        "id": "a",
        "name": "A",
        "enabled": True,
        "execution": {"max_iterations": 0},
    }
    await store.seed(
        [
            RegistryRecord(
                kind=RegistryKind.AGENT,
                id="a",
                spec=broken_spec,
                source="test",
                updated_by="test",
            ),
            RegistryRecord(
                kind=RegistryKind.SANDBOX_PROFILE,
                id="default",
                spec={"image": "sandbox:test"},
                source="test",
                updated_by="test",
            ),
        ]
    )
    manager = RegistryManager(
        store=store,
        base_sandbox_config=SandboxConfig(),
    )
    with pytest.raises(ValueError):
        await manager.load()
    assert manager.last_error is not None

    await store.update(
        RegistryKind.AGENT,
        "a",
        spec={"id": "a", "name": "A", "description": "v1", "enabled": True},
        source="test",
        updated_by="test",
    )
    await manager.load()
    assert manager.last_error is None
    old_snapshot = manager.current

    await store.update(
        RegistryKind.AGENT,
        "a",
        spec={"id": "a", "name": "A", "description": "v2", "enabled": True},
        source="test",
        updated_by="test",
    )
    workflow_manager = WorkflowRegistryManager(
        directory=tmp_path,
        agents=AgentRegistry([]),
        sandbox_config=SandboxConfig(),
    )
    manager._workflow_manager = workflow_manager

    def _raise(*_args, **_kwargs):
        raise RuntimeError("install failed")

    monkeypatch.setattr(workflow_manager, "install", _raise)
    kept = await manager.reload()
    assert isinstance(manager.last_error, RuntimeError)
    assert kept is old_snapshot
    assert manager.current is old_snapshot
    assert manager.agents.get("a").description == "v1"
