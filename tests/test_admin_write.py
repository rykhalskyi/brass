import copy
import json
import logging
from contextlib import asynccontextmanager
from typing import Any

import psycopg
import pytest
from fastapi.testclient import TestClient
from langgraph.checkpoint.memory import MemorySaver

from app.config import RoutingSettings, get_settings
from app.main import app as brass_app
from app.persistence.registry import RegistryKind, RegistryRecord
from app.registries.skill_registry import Skill
from app.services.sandbox import SandboxConfig, sandbox_global_spec
from tests.test_registry_store import FakeRegistryStore

ADMIN_TOKENS = (
    "alice:viewer:viewer-token,"
    "bob:operator:operator-token,"
    "carol:admin:admin-token"
)


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture(autouse=True)
def _clear_settings_cache():
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def _seed_store() -> FakeRegistryStore:
    store = FakeRegistryStore()
    records = [
        RegistryRecord(
            kind=RegistryKind.MCP,
            id="mcp-a",
            spec={
                "id": "mcp-a",
                "name": "MCP A",
                "transport": "streamable-http",
                "endpoint": "http://mcp-a/mcp",
                "env": {"API_SECRET": "secret-value"},
                "enabled": True,
            },
            enabled=True,
            source="yaml_seed",
            updated_by="system:seed",
        ),
        RegistryRecord(
            kind=RegistryKind.MCP,
            id="mcp-off",
            spec={
                "id": "mcp-off",
                "name": "MCP Off",
                "transport": "streamable-http",
                "endpoint": "http://mcp-off/mcp",
                "enabled": False,
            },
            enabled=False,
            source="yaml_seed",
            updated_by="system:seed",
        ),
        RegistryRecord(
            kind=RegistryKind.SKILL,
            id="skill-1",
            spec=Skill(
                id="skill-1",
                name="Skill 1",
                description="Test skill",
                enabled=True,
                version=1,
                body="Follow the checklist.",
            ).model_dump(mode="json"),
            enabled=True,
            source="yaml_seed",
            updated_by="system:seed",
        ),
        RegistryRecord(
            kind=RegistryKind.SANDBOX_PROFILE,
            id="default",
            spec={"image": "sandbox:test", "workdir": "/workspace"},
            enabled=True,
            source="yaml_seed",
            updated_by="system:seed",
        ),
        RegistryRecord(
            kind=RegistryKind.SANDBOX_PROFILE,
            id="python",
            spec={"image": "sandbox:test-python", "workdir": "/workspace"},
            enabled=True,
            source="yaml_seed",
            updated_by="system:seed",
        ),
        RegistryRecord(
            kind=RegistryKind.AGENT,
            id="agent-a",
            spec={
                "id": "agent-a",
                "name": "Agent A",
                "description": "v1",
                "enabled": True,
                "resources": {
                    "mcp": ["mcp-a"],
                    "skills": ["skill-1"],
                    "sandbox": "default",
                },
            },
            enabled=True,
            source="yaml_seed",
            updated_by="system:seed",
        ),
        RegistryRecord(
            kind=RegistryKind.AGENT,
            id="agent-off",
            spec={
                "id": "agent-off",
                "name": "Agent Off",
                "enabled": False,
                "resources": {"mcp": ["mcp-off"]},
            },
            enabled=False,
            source="yaml_seed",
            updated_by="system:seed",
        ),
        RegistryRecord(
            kind=RegistryKind.WORKFLOW,
            id="wf-1",
            spec={
                "id": "wf-1",
                "kind": "workflow",
                "name": "Workflow 1",
                "enabled": True,
                "nodes": [{"id": "step", "kind": "agent", "ref": "agent-a"}],
                "edges": [{"from": "step", "to": "END"}],
            },
            enabled=True,
            source="yaml_seed",
            updated_by="system:seed",
        ),
        RegistryRecord(
            kind=RegistryKind.WORKFLOW,
            id="wf-off",
            spec={
                "id": "wf-off",
                "kind": "workflow",
                "name": "Workflow Off",
                "enabled": False,
                "nodes": [{"id": "step", "kind": "agent", "ref": "agent-off"}],
                "edges": [{"from": "step", "to": "END"}],
            },
            enabled=False,
            source="yaml_seed",
            updated_by="system:seed",
        ),
        RegistryRecord(
            kind=RegistryKind.SECURITY_POLICY,
            id="default",
            spec={"default": "deny", "approval_required": ["sandbox:exec"]},
            enabled=True,
            source="yaml_seed",
            updated_by="system:seed",
        ),
        RegistryRecord(
            kind=RegistryKind.PROMPT,
            id="prompt-a",
            spec={
                "id": "prompt-a",
                "name": "Prompt A",
                "body": "Be concise.",
                "enabled": True,
                "version": 1,
            },
            enabled=True,
            source="yaml_seed",
            updated_by="system:seed",
        ),
        RegistryRecord(
            kind=RegistryKind.PROMPT,
            id="prompt-off",
            spec={
                "id": "prompt-off",
                "name": "Prompt Off",
                "body": "Off.",
                "enabled": False,
                "version": 1,
            },
            enabled=False,
            source="yaml_seed",
            updated_by="system:seed",
        ),
        RegistryRecord(
            kind=RegistryKind.MODEL_ALIAS,
            id="alias-a",
            spec={
                "id": "alias-a",
                "provider": "litellm",
                "description": "Alias A",
                "enabled": True,
            },
            enabled=True,
            source="yaml_seed",
            updated_by="system:seed",
        ),
        RegistryRecord(
            kind=RegistryKind.ROUTING_SETTINGS,
            id="default",
            spec=RoutingSettings(_env_file=None).model_dump(mode="json"),
            enabled=True,
            source="yaml_seed",
            updated_by="system:seed",
        ),
        RegistryRecord(
            kind=RegistryKind.SANDBOX_SETTINGS,
            id="default",
            spec=sandbox_global_spec(
                SandboxConfig(default_profile="default", allowed_secrets=[])
            ),
            enabled=True,
            source="yaml_seed",
            updated_by="system:seed",
        ),
    ]
    for record in records:
        store.records[(record.kind, record.id)] = record
    return store


def _memory_conversation_store():
    from app.persistence.conversations import InMemoryConversationStore

    return InMemoryConversationStore()


def _configure_postgres_app(monkeypatch, store: FakeRegistryStore) -> None:
    @asynccontextmanager
    async def _memory_checkpointer():
        yield MemorySaver()

    async def _noop_seed(*_args, **_kwargs):
        return None

    monkeypatch.setenv("BRASS_ADMIN_TOKENS", ADMIN_TOKENS)
    monkeypatch.setenv("BRASS_AUTH_ENABLED", "true")
    monkeypatch.setenv("BRASS_API_TOKEN", "request-token")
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
    monkeypatch.setattr("app.main.seed_registry_store_from_yaml", _noop_seed)
    monkeypatch.setattr("app.main.make_checkpointer", _memory_checkpointer)
    get_settings.cache_clear()


def _audit_records(caplog) -> list[dict[str, Any]]:
    return [
        json.loads(record.getMessage().removeprefix("audit "))
        for record in caplog.records
        if record.name == "brass.audit"
    ]


def _agent_payload(agent_id: str, **overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "id": agent_id,
        "name": f"Agent {agent_id}",
        "resources": {"mcp": ["mcp-a"], "skills": ["skill-1"], "sandbox": "default"},
    }
    payload.update(overrides)
    return payload


def _workflow_payload(workflow_id: str, agent_id: str = "agent-a") -> dict[str, Any]:
    return {
        "id": workflow_id,
        "kind": "workflow",
        "name": f"Workflow {workflow_id}",
        "nodes": [{"id": "step", "kind": "agent", "ref": agent_id}],
        "edges": [{"from": "step", "to": "END"}],
    }


def _mcp_payload(mcp_id: str, **overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "id": mcp_id,
        "name": f"MCP {mcp_id}",
        "transport": "streamable-http",
        "endpoint": "http://example.invalid/mcp",
    }
    payload.update(overrides)
    return payload


def _skill_payload(skill_id: str, **overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "id": skill_id,
        "name": f"Skill {skill_id}",
        "body": "Do the thing.",
    }
    payload.update(overrides)
    return payload


def test_write_role_matrix_and_yaml_fail_closed(monkeypatch):
    store = _seed_store()
    _configure_postgres_app(monkeypatch, store)

    with TestClient(brass_app) as client:
        assert client.post("/api/agents", json=_agent_payload("agent-x")).status_code == 401
        assert (
            client.post(
                "/api/agents",
                json=_agent_payload("agent-x"),
                headers=_auth("viewer-token"),
            ).status_code
            == 403
        )
        assert (
            client.put(
                "/api/agents/agent-a",
                json=_agent_payload("agent-a"),
                headers=_auth("operator-token"),
            ).status_code
            == 403
        )
        assert (
            client.delete("/api/agents/agent-a", headers=_auth("operator-token")).status_code
            == 403
        )
        assert (
            client.post("/api/agents/agent-a/enable", headers=_auth("viewer-token")).status_code
            == 403
        )
        assert (
            client.post("/api/registry/reload", headers=_auth("viewer-token")).status_code
            == 403
        )
        assert (
            client.post(
                "/api/agents",
                json=_agent_payload("agent-x"),
                headers=_auth("operator-token"),
            ).status_code
            == 403
        )
        created = client.post(
            "/api/agents",
            json=_agent_payload("agent-x"),
            headers=_auth("admin-token"),
        )
        assert created.status_code == 201, created.text
        assert (
            client.post("/api/agents/agent-x/disable", headers=_auth("operator-token")).status_code
            == 200
        )
        assert (
            client.post("/api/agents/agent-x/enable", headers=_auth("operator-token")).status_code
            == 200
        )
        assert (
            client.post("/api/registry/reload", headers=_auth("operator-token")).status_code
            == 200
        )

    monkeypatch.setenv("REGISTRY_BACKEND", "yaml")
    get_settings.cache_clear()
    with TestClient(brass_app) as client:
        response = client.post(
            "/api/agents",
            json=_agent_payload("agent-y"),
            headers=_auth("admin-token"),
        )
        assert response.status_code == 503
        assert response.json() == {"error": "registry_store_unavailable"}
        response = client.put(
            "/api/config/security-policy",
            json={"default": "allow"},
            headers=_auth("admin-token"),
        )
        assert response.status_code == 503


def test_core_crud_versions_tombstones_and_enabled_semantics(monkeypatch):
    store = _seed_store()
    _configure_postgres_app(monkeypatch, store)

    with TestClient(brass_app) as client:
        operator = _auth("operator-token")
        admin = _auth("admin-token")

        created = client.post("/api/agents", json=_agent_payload("agent-c"), headers=admin)
        assert created.status_code == 201, created.text
        body = created.json()
        assert body["kind"] == "agent"
        assert body["id"] == "agent-c"
        assert body["enabled"] is True
        assert body["version"] == 1
        assert body["source"] == "api"
        assert body["updated_by"] == "admin:carol"
        assert brass_app.state.registry.get("agent-c") is not None

        disabled = client.post("/api/agents/agent-c/disable", headers=operator)
        assert disabled.status_code == 200, disabled.text
        assert disabled.json()["enabled"] is False
        assert disabled.json()["spec"]["enabled"] is False
        assert brass_app.state.registry.get("agent-c") is None
        stored_disabled = store.records[(RegistryKind.AGENT, "agent-c")]
        assert stored_disabled.enabled is False
        assert stored_disabled.spec["enabled"] is False

        updated_spec = _agent_payload("agent-c", description="updated")
        updated_spec.pop("enabled", None)
        updated = client.put("/api/agents/agent-c", json=updated_spec, headers=admin)
        assert updated.status_code == 200, updated.text
        assert updated.json()["enabled"] is False
        assert updated.json()["version"] == 3
        assert updated.json()["spec"]["description"] == "updated"
        stored = store.records[(RegistryKind.AGENT, "agent-c")]
        assert stored.enabled is False
        assert stored.spec["enabled"] is False

        enabled = client.put(
            "/api/agents/agent-c",
            json={**_agent_payload("agent-c", description="updated"), "enabled": True},
            headers=admin,
        )
        assert enabled.status_code == 200
        assert enabled.json()["enabled"] is True

        deleted = client.delete("/api/agents/agent-c", headers=admin)
        assert deleted.status_code == 200
        assert deleted.json() == {"deleted": True}
        assert (RegistryKind.AGENT, "agent-c") not in store.records
        assert brass_app.state.registry.get("agent-c") is None
        import asyncio

        history = asyncio.run(store.history(RegistryKind.AGENT, "agent-c"))
        assert [item.version for item in history] == [1, 2, 3, 4, 5]
        assert history[-1].deleted is True
        assert history[-1].source == "api"
        assert history[-1].updated_by == "admin:carol"

        # MCP CRUD
        mcp = client.post("/api/mcp", json=_mcp_payload("mcp-new"), headers=admin)
        assert mcp.status_code == 201, mcp.text
        assert (
            client.put(
                "/api/mcp/mcp-new",
                json=_mcp_payload("mcp-new", name="MCP New 2"),
                headers=admin,
            ).status_code
            == 200
        )
        assert client.post("/api/mcp/mcp-new/disable", headers=operator).status_code == 200
        assert client.post("/api/mcp/mcp-new/enable", headers=operator).status_code == 200
        assert client.delete("/api/mcp/mcp-new", headers=admin).status_code == 200

        # Skill CRUD
        skill = client.post("/api/skills", json=_skill_payload("skill-new"), headers=admin)
        assert skill.status_code == 201, skill.text
        assert skill.json()["spec"]["body"] == "Do the thing."
        assert (
            client.put(
                "/api/skills/skill-new",
                json=_skill_payload("skill-new", body="Updated body."),
                headers=admin,
            ).status_code
            == 200
        )
        assert client.post("/api/skills/skill-new/disable", headers=operator).status_code == 200
        assert client.post("/api/skills/skill-new/enable", headers=operator).status_code == 200
        assert client.delete("/api/skills/skill-new", headers=admin).status_code == 200

        # Workflow CRUD
        workflow = client.post(
            "/api/workflows", json=_workflow_payload("wf-new"), headers=admin
        )
        assert workflow.status_code == 201, workflow.text
        assert (
            client.put(
                "/api/workflows/wf-new",
                json=_workflow_payload("wf-new"),
                headers=admin,
            ).status_code
            == 200
        )
        assert (
            client.post("/api/workflows/wf-new/disable", headers=operator).status_code == 200
        )
        assert (
            client.post("/api/workflows/wf-new/enable", headers=operator).status_code == 200
        )
        assert client.delete("/api/workflows/wf-new", headers=admin).status_code == 200

        # Sandbox profile CRUD (id is in the create body; not part of stored spec)
        profile = client.post(
            "/api/sandbox-profiles",
            json={"id": "prof-new", "image": "sandbox:new", "workdir": "/workspace"},
            headers=admin,
        )
        assert profile.status_code == 201, profile.text
        assert profile.json()["id"] == "prof-new"
        assert profile.json()["enabled"] is True
        assert "id" not in profile.json()["spec"]
        assert (
            client.put(
                "/api/sandbox-profiles/prof-new",
                json={"image": "sandbox:new2", "workdir": "/workspace"},
                headers=admin,
            ).status_code
            == 200
        )
        assert (
            client.post("/api/sandbox-profiles/prof-new/disable", headers=operator).status_code
            == 200
        )
        assert (
            client.post("/api/sandbox-profiles/prof-new/enable", headers=operator).status_code
            == 200
        )
        assert (
            client.delete("/api/sandbox-profiles/prof-new", headers=admin).status_code == 200
        )

        conflict = client.post("/api/agents", json=_agent_payload("agent-a"), headers=admin)
        assert conflict.status_code == 409
        assert conflict.json()["error"] == "conflict"
        missing = client.put(
            "/api/agents/missing", json=_agent_payload("missing"), headers=admin
        )
        assert missing.status_code == 404
        mismatch = client.put(
            "/api/agents/agent-a",
            json=_agent_payload("other", name="Other"),
            headers=admin,
        )
        assert mismatch.status_code == 422
        assert mismatch.json()["error"] == "validation_failed"


def test_validation_fail_closed_and_audit(monkeypatch, caplog):
    store = _seed_store()
    _configure_postgres_app(monkeypatch, store)

    original_store = copy.deepcopy(store.records)
    with TestClient(brass_app) as client:
        admin = _auth("admin-token")
        assert brass_app.state.registry.get("agent-a") is not None

        caplog.clear()
        with caplog.at_level(logging.INFO, logger="brass.audit"):
            unknown = client.post(
                "/api/agents",
                json=_agent_payload(
                    "agent-bad",
                    resources={"mcp": ["missing-secret-ref"], "skills": ["skill-1"]},
                ),
                headers=admin,
            )
        assert unknown.status_code == 422
        assert unknown.json()["error"] == "validation_failed"
        denied = [
            record
            for record in _audit_records(caplog)
            if record["event"] == "admin_action" and record["outcome"] == "denied"
        ]
        assert denied
        assert denied[-1]["actor"] == "admin:carol"
        assert denied[-1]["role"] == "admin"
        assert denied[-1]["method"] == "POST"
        assert denied[-1]["path"] == "/api/agents"
        assert denied[-1]["resource"] == "agent:agent-bad"
        assert "missing-secret-ref" not in json.dumps(denied)

        invalid_cases = [
            (
                "post",
                "/api/agents",
                _agent_payload(
                    "agent-ref-off",
                    resources={"mcp": ["mcp-off"], "skills": ["skill-1"]},
                ),
            ),
            (
                "put",
                "/api/agents/agent-a",
                _agent_payload(
                    "agent-a",
                    resources={"mcp": ["mcp-a"], "skills": ["skill-1"], "sandbox": "missing"},
                ),
            ),
            (
                "post",
                "/api/workflows",
                {
                    "id": "wf-bad",
                    "kind": "workflow",
                    "nodes": [{"id": "step", "kind": "agent", "ref": "missing-agent"}],
                    "edges": [{"from": "step", "to": "END"}],
                },
            ),
            (
                "post",
                "/api/mcp",
                {
                    "id": "mcp-bad",
                    "name": "Bad MCP",
                    "transport": "stdio",
                },
            ),
            (
                "post",
                "/api/skills",
                _skill_payload("skill-bad", body="   "),
            ),
            (
                "post",
                "/api/sandbox-profiles",
                {"id": "prof-bad", "image": "img", "env": {"BRASS_SANDBOX_TOKEN": "x"}},
            ),
            (
                "post",
                "/api/sandbox-profiles",
                {
                    "id": "prof-secret",
                    "image": "img",
                    "network": True,
                    "secret_env": {"GH_TOKEN": {"secret": "not-allowed", "key": "token"}},
                },
            ),
            (
                "post",
                "/api/workflows",
                {
                    "id": "wf-disabled-ref",
                    "kind": "workflow",
                    "nodes": [{"id": "step", "kind": "agent", "ref": "agent-off"}],
                    "edges": [{"from": "step", "to": "END"}],
                },
            ),
            (
                "post",
                "/api/workflows/wf-off/enable",
                None,
            ),
            (
                "delete",
                "/api/sandbox-profiles/default",
                None,
            ),
            (
                "post",
                "/api/sandbox-profiles/default/disable",
                None,
            ),
            (
                "delete",
                "/api/mcp/mcp-a",
                None,
            ),
            (
                "delete",
                "/api/skills/skill-1",
                None,
            ),
            (
                "delete",
                "/api/agents/agent-a",
                None,
            ),
            (
                "post",
                "/api/mcp/mcp-a/disable",
                None,
            ),
            (
                "post",
                "/api/skills/skill-1/disable",
                None,
            ),
            (
                "post",
                "/api/agents/agent-a/disable",
                None,
            ),
            (
                "put",
                "/api/config/sandbox-settings",
                {"default_profile": "missing"},
            ),
            (
                "put",
                "/api/workflows/wf-off",
                {
                    "id": "wf-off",
                    "kind": "workflow",
                    "nodes": [{"id": "step", "kind": "agent", "ref": "missing"}],
                    "edges": [{"from": "step", "to": "END"}],
                },
            ),
        ]
        for method, path, payload in invalid_cases:
            kwargs = {"headers": admin}
            if payload is not None:
                kwargs["json"] = payload
            response = getattr(client, method)(path, **kwargs)
            assert response.status_code == 422, (method, path, response.text)
            assert response.json()["error"] == "validation_failed"

        assert store.records == original_store
        assert brass_app.state.registry.get("agent-a") is not None
        assert brass_app.state.mcp_registry.get("mcp-a") is not None
        assert brass_app.state.skill_registry.get("skill-1") is not None
        assert "default" in brass_app.state.sandbox_manager.config.profiles

        # Delete a non-referenced profile still works only if at least one enabled remains.
        assert (
            client.delete("/api/sandbox-profiles/python", headers=admin).status_code
            == 200
        )
        # Disabling the only remaining enabled profile fails closed.
        assert (
            client.post("/api/sandbox-profiles/default/disable", headers=admin).status_code
            == 422
        )


def test_reload_failure_contract_and_audit(monkeypatch, caplog):
    store = _seed_store()
    _configure_postgres_app(monkeypatch, store)

    with TestClient(brass_app) as client:
        admin = _auth("admin-token")
        operator = _auth("operator-token")
        manager = brass_app.state.registry_manager
        assert manager is not None

        async def _swallow_reload_failure():
            manager.last_error = RuntimeError(
                "reload failed sk-test-secret-12345 "
                "postgresql://brass:supersecret@db.internal:5432/brass"
            )
            return manager.current

        monkeypatch.setattr(manager, "reload", _swallow_reload_failure)
        caplog.clear()
        with caplog.at_level(logging.INFO, logger="brass.audit"):
            failed = client.post(
                "/api/agents", json=_agent_payload("agent-persisted"), headers=admin
            )
        assert failed.status_code == 409
        payload = failed.json()
        assert payload["error"] == "reload_failed"
        assert payload["persisted"] is True
        assert payload["applied"] is False
        assert "sk-test-secret-12345" not in payload["detail"]
        assert "supersecret" not in payload["detail"]
        assert "\n" not in payload["detail"]
        assert (RegistryKind.AGENT, "agent-persisted") in store.records
        assert brass_app.state.registry.get("agent-persisted") is None
        denied = [
            record
            for record in _audit_records(caplog)
            if record["event"] == "admin_action" and record["outcome"] == "denied"
        ]
        assert denied and denied[-1]["reason"] == "reload_failed_persisted"

        caplog.clear()
        with caplog.at_level(logging.INFO, logger="brass.audit"):
            reload_failed = client.post("/api/registry/reload", headers=operator)
        assert reload_failed.status_code == 409
        assert reload_failed.json()["persisted"] is False
        assert reload_failed.json()["applied"] is False
        denied = [
            record
            for record in _audit_records(caplog)
            if record["event"] == "admin_action" and record["outcome"] == "denied"
        ]
        assert denied and denied[-1]["reason"] == "reload_failed"

        # Restore real reload: persisted record applies cleanly.
        import app.services.registry_runtime as runtime_module

        monkeypatch.setattr(
            manager,
            "reload",
            lambda: runtime_module.RegistryManager.reload(manager),
        )
        reloaded = client.post("/api/registry/reload", headers=operator)
        assert reloaded.status_code == 200, reloaded.text
        assert reloaded.json() == {"reloaded": True}
        assert brass_app.state.registry.get("agent-persisted") is not None


def test_persist_then_reload_raises_without_snapshot(monkeypatch):
    store = _seed_store()
    _configure_postgres_app(monkeypatch, store)

    with TestClient(brass_app) as client:
        manager = brass_app.state.registry_manager
        assert manager is not None

        async def _raise_reload():
            manager.last_error = TimeoutError()
            raise RuntimeError("no snapshot")

        monkeypatch.setattr(manager, "reload", _raise_reload)
        response = client.post(
            "/api/agents",
            json=_agent_payload("agent-raised"),
            headers=_auth("admin-token"),
        )
        assert response.status_code == 409
        assert response.json()["error"] == "reload_failed"
        assert response.json()["persisted"] is True
        assert response.json()["applied"] is False
        assert response.json()["detail"]
        assert (RegistryKind.AGENT, "agent-raised") in store.records


def test_script_registry_endpoints_and_workflow_references(monkeypatch):
    store = _seed_store()
    _configure_postgres_app(monkeypatch, store)

    with TestClient(brass_app) as client:
        admin = _auth("admin-token")
        operator = _auth("operator-token")
        viewer = _auth("viewer-token")

        created = client.post(
            "/api/scripts",
            json={
                "id": "script-new",
                "name": "New Script",
                "body": "echo hello\n",
                "timeout_seconds": 30,
            },
            headers=admin,
        )
        assert created.status_code == 201, created.text
        script_record = brass_app.state.registry_manager.script_registry.get("script-new")
        assert script_record is not None
        assert script_record.body == "echo hello\n"
        listed = client.get("/api/scripts", headers=viewer)
        assert listed.status_code == 200
        assert {item["id"] for item in listed.json()["items"]} >= {"script-new"}

        workflow = client.post(
            "/api/workflows",
            json={
                "id": "wf-script",
                "kind": "workflow",
                "name": "Script Workflow",
                "sandbox": "default",
                "nodes": [
                    {"id": "run", "kind": "script", "ref": "script-new", "args": ["x"]}
                ],
            },
            headers=admin,
        )
        assert workflow.status_code == 201, workflow.text
        assert brass_app.state.workflow_registry.current.get("wf-script") is not None

        updated = client.put(
            "/api/scripts/script-new",
            json={"body": "echo updated\n"},
            headers=admin,
        )
        assert updated.status_code == 200, updated.text
        assert (
            brass_app.state.registry_manager.script_registry.get("script-new").body
            == "echo updated\n"
        )
        blocked = client.post("/api/scripts/script-new/disable", headers=operator)
        assert blocked.status_code == 422
        assert blocked.json()["error"] == "validation_failed"
        assert brass_app.state.registry_manager.script_registry.get("script-new") is not None

        deleted_wf = client.delete("/api/workflows/wf-script", headers=admin)
        assert deleted_wf.status_code == 200
        disabled = client.post("/api/scripts/script-new/disable", headers=operator)
        assert disabled.status_code == 200, disabled.text
        assert brass_app.state.registry_manager.script_registry.get("script-new") is None
        enabled = client.post("/api/scripts/script-new/enable", headers=operator)
        assert enabled.status_code == 200
        deleted = client.delete("/api/scripts/script-new", headers=admin)
        assert deleted.status_code == 200


def test_extended_config_endpoints_and_live_reload(monkeypatch):
    store = _seed_store()
    _configure_postgres_app(monkeypatch, store)

    with TestClient(brass_app) as client:
        admin = _auth("admin-token")
        operator = _auth("operator-token")

        policy = client.put(
            "/api/config/security-policy",
            json={"default": "allow", "approval_required": ["db:tool"]},
            headers=admin,
        )
        assert policy.status_code == 200, policy.text
        assert policy.json()["version"] == 2
        assert policy.json()["spec"]["default"] == "allow"
        assert brass_app.state.authorizer.policy.default == "allow"
        assert brass_app.state.authorizer.requires_approval("db", "tool")

        invalid_policy = client.put(
            "/api/config/security-policy",
            json={"default": "maybe"},
            headers=admin,
        )
        assert invalid_policy.status_code == 422
        assert brass_app.state.authorizer.policy.default == "allow"

        prompt = client.post(
            "/api/prompts",
            json={"id": "prompt-new", "name": "New", "body": "Hello prompt."},
            headers=admin,
        )
        assert prompt.status_code == 201, prompt.text
        assert prompt.json()["updated_by"] == "admin:carol"
        assert brass_app.state.registry_manager.prompts.get("prompt-new").body == "Hello prompt."
        updated_prompt = client.put(
            "/api/prompts/prompt-new",
            json={"body": "Updated prompt."},
            headers=admin,
        )
        assert updated_prompt.status_code == 200, updated_prompt.text
        assert (
            brass_app.state.registry_manager.prompts.get("prompt-new").body
            == "Updated prompt."
        )
        disabled_prompt = client.post("/api/prompts/prompt-new/disable", headers=operator)
        assert disabled_prompt.status_code == 200
        assert disabled_prompt.json()["enabled"] is False
        assert disabled_prompt.json()["spec"]["enabled"] is False
        assert brass_app.state.registry_manager.prompts.get("prompt-new") is None
        assert client.post("/api/prompts/prompt-new/enable", headers=operator).status_code == 200
        assert brass_app.state.registry_manager.prompts.get("prompt-new") is not None
        assert client.delete("/api/prompts/prompt-new", headers=admin).status_code == 200

        alias = client.post(
            "/api/model-aliases",
            json={"id": "alias-new", "provider": "litellm", "description": "New"},
            headers=admin,
        )
        assert alias.status_code == 201, alias.text
        assert brass_app.state.registry_manager.current.model_aliases.get("alias-new")
        updated_alias = client.put(
            "/api/model-aliases/alias-new",
            json={"description": "Updated"},
            headers=admin,
        )
        assert updated_alias.status_code == 200, updated_alias.text
        assert (
            brass_app.state.registry_manager.current.model_aliases.get("alias-new").description
            == "Updated"
        )
        disabled_alias = client.post(
            "/api/model-aliases/alias-new/disable", headers=operator
        )
        assert disabled_alias.status_code == 200
        assert brass_app.state.registry_manager.current.model_aliases.get("alias-new") is None
        enabled_alias = client.post(
            "/api/model-aliases/alias-new/enable", headers=operator
        )
        assert enabled_alias.status_code == 200
        assert client.delete("/api/model-aliases/alias-new", headers=admin).status_code == 200

        routing = client.put(
            "/api/config/routing-settings",
            json={**RoutingSettings(_env_file=None, k=5).model_dump(mode="json"), "k": 9},
            headers=admin,
        )
        assert routing.status_code == 200, routing.text
        assert brass_app.state.registry_manager.routing_settings.k == 9
        invalid_routing = client.put(
            "/api/config/routing-settings",
            json={"enabled": "not-a-bool"},
            headers=admin,
        )
        assert invalid_routing.status_code == 422
        assert brass_app.state.registry_manager.routing_settings.k == 9

        sandbox = client.put(
            "/api/config/sandbox-settings",
            json={
                **sandbox_global_spec(
                    SandboxConfig(default_profile="default", allowed_secrets=[])
                ),
                "namespace": "new-ns",
            },
            headers=admin,
        )
        assert sandbox.status_code == 200, sandbox.text
        assert brass_app.state.sandbox_manager.config.namespace == "new-ns"
        invalid_sandbox = client.put(
            "/api/config/sandbox-settings",
            json={
                **sandbox_global_spec(SandboxConfig()),
                "allowed_secrets": ["Bad Secret Name"],
            },
            headers=admin,
        )
        assert invalid_sandbox.status_code == 422
        assert brass_app.state.sandbox_manager.config.namespace == "new-ns"


def test_sanitization_and_store_error_mapping(monkeypatch, caplog):
    store = _seed_store()
    _configure_postgres_app(monkeypatch, store)

    with TestClient(brass_app) as client:
        admin = _auth("admin-token")

        bad_mcp = client.post(
            "/api/mcp",
            json={
                "id": "mcp-leaky",
                "name": "Leaky",
                "transport": "stdio",
                "endpoint": "https://secret-endpoint.invalid/token=supersecret",
                "env": {"API_TOKEN": "super-secret-env-value"},
            },
            headers=admin,
        )
        assert bad_mcp.status_code == 422
        response_text = bad_mcp.text
        assert "supersecret" not in response_text
        assert "secret-endpoint" not in response_text
        assert "super-secret-env-value" not in response_text
        assert "API_TOKEN" not in response_text

        empty_skill = client.post(
            "/api/skills",
            json={"id": "skill-empty", "name": "Empty", "body": "   "},
            headers=admin,
        )
        assert empty_skill.status_code == 422
        assert empty_skill.json()["error"] == "validation_failed"

        async def _unexpected(*_args, **_kwargs):
            raise RuntimeError("internal-secret-db-details")

        original_update = store.update

        async def _broken_update(*args, **kwargs):
            raise RuntimeError("internal-secret-db-details")

        monkeypatch.setattr(store, "update", _broken_update)
        internal = client.put(
            "/api/agents/agent-a",
            json=_agent_payload("agent-a", description="boom"),
            headers=admin,
        )
        assert internal.status_code == 500
        assert internal.json() == {"error": "internal_error", "detail": "internal error"}
        assert "internal-secret-db-details" not in internal.text
        monkeypatch.setattr(store, "update", original_update)

        async def _unavailable(*_args, **_kwargs):
            raise psycopg.OperationalError("connection refused")

        monkeypatch.setattr(store, "update", _unavailable)
        unavailable = client.put(
            "/api/agents/agent-a",
            json=_agent_payload("agent-a", description="fail"),
            headers=admin,
        )
        assert unavailable.status_code == 503
        assert unavailable.json() == {"error": "registry_store_unavailable"}
        monkeypatch.setattr(store, "update", original_update)

        # Validation failure detail only exposes field path/type, not payload values.
        leaky = client.post(
            "/api/agents",
            json={
                "id": "agent-leaky",
                "name": "Leaky",
                "execution": {"max_iterations": "secret-value"},
                "resources": {"mcp": [], "skills": []},
            },
            headers=admin,
        )
        assert leaky.status_code == 422
        assert "secret-value" not in leaky.text


def test_write_uses_lock_and_reloads_live_without_snapshot_mutation_on_validation(
    monkeypatch,
):
    store = _seed_store()
    _configure_postgres_app(monkeypatch, store)

    with TestClient(brass_app) as client:
        admin = _auth("admin-token")
        manager = brass_app.state.registry_manager
        assert manager is not None
        reloads = []
        original_on_reload = manager.on_reload
        manager.on_reload = reloads.append
        before_entries = store.lock_entries
        created = client.post(
            "/api/agents",
            json=_agent_payload("agent-live"),
            headers=admin,
        )
        assert created.status_code == 201, created.text
        assert store.lock_entries == before_entries + 1
        assert len(reloads) == 1
        assert brass_app.state.registry.get("agent-live") is not None

        # Failed validation never invokes reload or mutates snapshot.
        before_entries = store.lock_entries
        reloads.clear()
        failed = client.post(
            "/api/agents",
            json=_agent_payload(
                "agent-bad-live",
                resources={"mcp": ["missing"], "skills": []},
            ),
            headers=admin,
        )
        assert failed.status_code == 422
        assert len(reloads) == 0
        assert brass_app.state.registry.get("agent-bad-live") is None
        assert store.lock_entries == before_entries + 1
        manager.on_reload = original_on_reload
