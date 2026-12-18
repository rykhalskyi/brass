import asyncio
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

        assert (
            await store.delete(
                RegistryKind.AGENT,
                agent_id,
                source="api",
                updated_by="admin:carol",
            )
            is True
        )
        assert await store.delete(RegistryKind.AGENT, agent_id) is False
        assert await store.get(RegistryKind.AGENT, agent_id) is None
        history = await store.history(RegistryKind.AGENT, agent_id)
        assert [item.version for item in history] == [1, 2, 3, 4]
        assert history[-1].deleted is True
        assert history[-1].source == "api"
        assert history[-1].updated_by == "admin:carol"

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
    profile_id = f"test-restart-profile-{suffix}"
    seed_key = f"test-restart-seed-{suffix}"
    records = [
        RegistryRecord(
            kind=RegistryKind.AGENT,
            id=agent_id,
            spec={"id": agent_id, "name": "Restart Agent", "description": "v1"},
            source="yaml_seed",
            updated_by="system:seed",
        ),
        RegistryRecord(
            kind=RegistryKind.SANDBOX_PROFILE,
            id=profile_id,
            spec={"image": "sandbox:test"},
            source="yaml_seed",
            updated_by="system:seed",
        ),
    ]
    try:
        first = await store.seed_once(seed_key, records)
        assert first.ran is True
        assert first.inserted == 2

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
        await store.delete(RegistryKind.SANDBOX_PROFILE, profile_id)


async def test_postgres_registry_store_reseed_after_delete_continues_history():
    store = PostgresRegistryStore(TEST_DATABASE_URL)
    await store.ensure_schema()
    suffix = uuid.uuid4().hex
    agent_id = f"test-reseed-agent-{suffix}"
    record = RegistryRecord(
        kind=RegistryKind.AGENT,
        id=agent_id,
        spec={"id": agent_id, "name": "Reseed Agent", "enabled": True},
        source="yaml_seed",
        updated_by="system:seed",
    )
    try:
        seeded = await store.seed([record])
        assert seeded.inserted == 1
        created = await store.get(RegistryKind.AGENT, agent_id)
        assert created is not None
        assert created.version == 1

        assert await store.delete(
            RegistryKind.AGENT,
            agent_id,
            source="api",
            updated_by="admin:alice",
        )
        reseeded = await store.seed([record])
        assert reseeded.inserted == 1
        recreated = await store.get(RegistryKind.AGENT, agent_id)
        assert recreated is not None
        assert recreated.version == 3

        updated = await store.update(
            RegistryKind.AGENT,
            agent_id,
            spec={"id": agent_id, "name": "Reseed Agent v2", "enabled": True},
            source="api",
            updated_by="admin:alice",
        )
        assert updated.version == 4
        history = await store.history(RegistryKind.AGENT, agent_id)
        assert [item.version for item in history] == [1, 2, 3, 4]
        assert [item.deleted for item in history] == [False, True, False, False]
        assert history[-1].spec["name"] == "Reseed Agent v2"
    finally:
        await store.delete(RegistryKind.AGENT, agent_id)


async def test_postgres_registry_store_write_lock_serializes_and_unlocks_on_error():
    store = PostgresRegistryStore(TEST_DATABASE_URL)
    other = PostgresRegistryStore(TEST_DATABASE_URL)
    await store.ensure_schema()

    first_entered = asyncio.Event()
    release_first = asyncio.Event()
    order: list[str] = []

    async def first() -> None:
        async with store.write_lock():
            order.append("first-in")
            first_entered.set()
            await release_first.wait()
            order.append("first-out")

    async def second() -> None:
        async with other.write_lock():
            order.append("second-in")

    first_task = asyncio.create_task(first())
    second_task: asyncio.Task[None] | None = None
    try:
        await asyncio.wait_for(first_entered.wait(), timeout=5)
        second_task = asyncio.create_task(second())
        await asyncio.sleep(0.1)
        assert order == ["first-in"]
        assert not second_task.done()
        release_first.set()
        await asyncio.wait_for(asyncio.gather(first_task, second_task), timeout=10)
        assert order == ["first-in", "first-out", "second-in"]
    finally:
        release_first.set()
        for task in (first_task, second_task):
            if task is not None and not task.done():
                task.cancel()

    class _Boom(RuntimeError):
        pass

    async def failing_lock() -> None:
        async with store.write_lock():
            raise _Boom("boom")

    with pytest.raises(_Boom):
        await failing_lock()

    async def reacquire() -> bool:
        async with store.write_lock():
            return True

    assert await asyncio.wait_for(reacquire(), timeout=5) is True
