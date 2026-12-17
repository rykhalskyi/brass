import os
import uuid

import pytest

from app.persistence.registry import (
    PostgresRegistryStore,
    RegistryConflict,
    RegistryKind,
    RegistryNotFound,
    RegistryRecord,
)
from app.services.registry_runtime import RegistryManager
from app.services.sandbox import SandboxConfig

TEST_DATABASE_URL = os.getenv("TEST_DATABASE_URL")

pytestmark = pytest.mark.skipif(
    not TEST_DATABASE_URL, reason="set TEST_DATABASE_URL to run PostgreSQL tests"
)


async def test_postgres_registry_store_schema_crud_versions_and_delete():
    store = PostgresRegistryStore(TEST_DATABASE_URL)
    await store.ensure_schema()
    await store.ensure_schema()

    suffix = uuid.uuid4().hex
    agent_id = f"test-agent-{suffix}"
    record = RegistryRecord(
        kind=RegistryKind.AGENT,
        id=agent_id,
        spec={"id": agent_id, "name": "Test Agent", "enabled": True},
        source="test",
        updated_by="tester",
    )
    try:
        created = await store.create(record)
        assert created.version == 1
        with pytest.raises(RegistryConflict):
            await store.create(record)

        fetched = await store.get(RegistryKind.AGENT, agent_id)
        assert fetched is not None
        assert fetched.spec["name"] == "Test Agent"
        listed = await store.list_records(RegistryKind.AGENT)
        assert any(item.id == agent_id for item in listed)
        assert await store.count(RegistryKind.AGENT) >= 1

        updated = await store.update(
            RegistryKind.AGENT,
            agent_id,
            spec={"id": agent_id, "name": "Updated Agent", "enabled": True},
            enabled=False,
            source="api",
            updated_by="admin:alice",
        )
        assert updated.version == 2
        assert updated.enabled is False
        assert updated.updated_by == "admin:alice"

        enabled = await store.set_enabled(
            RegistryKind.AGENT,
            agent_id,
            enabled=True,
            source="api",
            updated_by="admin:alice",
        )
        assert enabled.version == 3
        assert enabled.enabled is True

        history = await store.history(RegistryKind.AGENT, agent_id)
        assert [item.version for item in history] == [1, 2, 3]
        assert history[-1].spec["name"] == "Updated Agent"

        assert await store.delete(RegistryKind.AGENT, agent_id) is True
        assert await store.delete(RegistryKind.AGENT, agent_id) is False
        assert await store.get(RegistryKind.AGENT, agent_id) is None
        assert len(await store.history(RegistryKind.AGENT, agent_id)) == 3

        with pytest.raises(RegistryNotFound):
            await store.update(RegistryKind.AGENT, agent_id, spec={})
    finally:
        await store.delete(RegistryKind.AGENT, agent_id)


async def test_postgres_registry_store_seed_once_and_idempotent_seed():
    store = PostgresRegistryStore(TEST_DATABASE_URL)
    await store.ensure_schema()

    suffix = uuid.uuid4().hex
    agent_id = f"test-seed-agent-{suffix}"
    skill_id = f"test-seed-skill-{suffix}"
    policy_id = f"test-seed-policy-{suffix}"
    seed_key = f"test-seed-{suffix}"
    records = [
        RegistryRecord(
            kind=RegistryKind.AGENT,
            id=agent_id,
            spec={"id": agent_id, "name": "Seed Agent"},
            source="yaml_seed",
            updated_by="system:seed",
        ),
        RegistryRecord(
            kind=RegistryKind.SKILL,
            id=skill_id,
            spec={
                "id": skill_id,
                "name": "Seed Skill",
                "file": "skills/seed.md",
                "body": "Body",
            },
            source="yaml_seed",
            updated_by="system:seed",
        ),
        RegistryRecord(
            kind=RegistryKind.SECURITY_POLICY,
            id=policy_id,
            spec={"default": "deny", "approval_required": []},
            source="yaml_seed",
            updated_by="system:seed",
        ),
    ]
    try:
        first = await store.seed_once(seed_key, records)
        assert first.ran is True
        assert first.inserted == 3
        assert first.skipped == 0

        second = await store.seed_once(seed_key, records)
        assert second.ran is False
        assert second.inserted == 0
        assert second.skipped == 0

        edited = await store.update(
            RegistryKind.AGENT,
            agent_id,
            spec={"id": agent_id, "name": "Edited Agent"},
            source="api",
            updated_by="admin:alice",
        )
        assert edited.version == 2

        explicit = await store.seed(records)
        assert explicit.ran is True
        assert explicit.inserted == 0
        assert explicit.skipped == 3

        fetched = await store.get(RegistryKind.AGENT, agent_id)
        assert fetched is not None
        assert fetched.spec["name"] == "Edited Agent"
        skill = await store.get(RegistryKind.SKILL, skill_id)
        assert skill is not None
        assert skill.spec["body"] == "Body"
        policy = await store.get(RegistryKind.SECURITY_POLICY, policy_id)
        assert policy is not None
        assert policy.spec["default"] == "deny"
    finally:
        await store.delete(RegistryKind.AGENT, agent_id)
        await store.delete(RegistryKind.SKILL, skill_id)
        await store.delete(RegistryKind.SECURITY_POLICY, policy_id)


async def test_postgres_registry_store_seed_once_restart_and_manager_load():
    store = PostgresRegistryStore(TEST_DATABASE_URL)
    await store.ensure_schema()
    suffix = uuid.uuid4().hex
    agent_id = f"test-restart-agent-{suffix}"
    seed_key = f"test-restart-seed-{suffix}"
    records = [
        RegistryRecord(
            kind=RegistryKind.AGENT,
            id=agent_id,
            spec={"id": agent_id, "name": "Restart Agent", "description": "v1"},
            source="yaml_seed",
            updated_by="system:seed",
        )
    ]
    try:
        first = await store.seed_once(seed_key, records)
        assert first.ran is True
        assert first.inserted == 1

        updated_spec = {"id": agent_id, "name": "Restart Agent", "description": "v2"}
        await store.update(
            RegistryKind.AGENT,
            agent_id,
            spec=updated_spec,
            source="api",
            updated_by="admin:alice",
        )

        restarted = PostgresRegistryStore(TEST_DATABASE_URL)
        second = await restarted.seed_once(seed_key, records)
        assert second.ran is False
        manager = RegistryManager(
            store=restarted,
            base_sandbox_config=SandboxConfig(),
        )
        snapshot = await manager.load()
        assert snapshot.agents.get(agent_id).description == "v2"
        fetched = await restarted.get(RegistryKind.AGENT, agent_id)
        assert fetched is not None
        assert fetched.spec["description"] == "v2"
    finally:
        await store.delete(RegistryKind.AGENT, agent_id)
