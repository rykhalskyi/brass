import copy
import json
import logging
from contextlib import asynccontextmanager
from datetime import datetime

import psycopg
from fastapi.testclient import TestClient
from langgraph.checkpoint.memory import MemorySaver

from app import __version__
from app.config import get_settings
from app.main import app as brass_app
from app.persistence.registry import RegistryKind, RegistryRecord
from app.services.registry_runtime import RegistryManager
from app.services.sandbox import SandboxConfig
from tests.test_registry_store import FakeRegistryStore

ADMIN_TOKENS = (
    "alice:viewer:viewer-token,"
    "bob:operator:operator-token,"
    "carol:admin:admin-token"
)


def _auth_header(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _seed_store() -> FakeRegistryStore:
    store = FakeRegistryStore()
    naive_ts = datetime(2026, 12, 17, 12, 0, 0)
    records = [
        RegistryRecord(
            kind=RegistryKind.MCP,
            id="mcp-b",
            spec={
                "id": "mcp-b",
                "name": "MCP B",
                "transport": "stdio",
                "command": "pullini-mcp",
                "env": {"API_SECRET": "super-secret-value", "LOG_LEVEL": "info"},
                "auth": {
                    "secret_ref": "brass-mcp",
                    "token_env": "PULLINI_MCP_TOKEN",
                    "env_name": "PULLINI_TOKEN",
                },
                "enabled": True,
            },
            enabled=True,
            version=2,
            source="api",
            updated_by="admin:carol",
            created_at=naive_ts,
            updated_at=naive_ts,
        ),
        RegistryRecord(
            kind=RegistryKind.MCP,
            id="mcp-a",
            spec={
                "id": "mcp-a",
                "name": "MCP A",
                "transport": "streamable-http",
                "endpoint": "http://mcp-a/mcp",
                "env": {},
                "enabled": False,
            },
            enabled=False,
            version=1,
            source="yaml_seed",
            updated_by="system:seed",
        ),
        RegistryRecord(
            kind=RegistryKind.SKILL,
            id="skill-1",
            spec={
                "id": "skill-1",
                "name": "Skill 1",
                "enabled": True,
                "version": 1,
                "file": "skills/skill-1.md",
                "body": "Follow the checklist.",
            },
            enabled=True,
            source="yaml_seed",
            updated_by="system:seed",
        ),
        RegistryRecord(
            kind=RegistryKind.SANDBOX_PROFILE,
            id="default",
            spec={
                "image": "ghcr.io/rykhalskyi/brass-sandbox:0.2.3",
                "workdir": "/workspace",
                "network": True,
                "env": {"GIT_AUTHOR_NAME": "bot", "INLINE_TOKEN": "tok-123"},
                "secret_env": {
                    "GH_TOKEN": {"secret": "brass-sandbox-github", "key": "developer-token"}
                },
            },
            enabled=True,
            source="yaml_seed",
            updated_by="system:seed",
        ),
        RegistryRecord(
            kind=RegistryKind.SANDBOX_PROFILE,
            id="disabled-prof",
            spec={"image": "sandbox:disabled", "workdir": "/workspace"},
            enabled=False,
            source="api",
            updated_by="admin:carol",
        ),
        RegistryRecord(
            kind=RegistryKind.AGENT,
            id="agent-z",
            spec={
                "id": "agent-z",
                "name": "Agent Z",
                "enabled": True,
                "resources": {"mcp": ["mcp-b"], "skills": ["skill-1"], "sandbox": "default"},
            },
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
                "enabled": False,
                "resources": {"mcp": [], "skills": []},
            },
            enabled=False,
            source="api",
            updated_by="admin:carol",
        ),
        RegistryRecord(
            kind=RegistryKind.WORKFLOW,
            id="wf-1",
            spec={
                "id": "wf-1",
                "kind": "workflow",
                "name": "Workflow 1",
                "enabled": True,
                "nodes": [{"id": "step", "kind": "agent", "ref": "agent-z"}],
                "edges": [{"from": "step", "to": "END"}],
            },
            enabled=True,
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
            id="agent-z",
            spec={"id": "agent-z", "name": "agent-z", "body": "Be concise.", "enabled": True},
            enabled=True,
            source="yaml_seed",
            updated_by="system:seed",
        ),
        RegistryRecord(
            kind=RegistryKind.MODEL_ALIAS,
            id="llama3.2-3b-cpp",
            spec={"id": "llama3.2-3b-cpp", "provider": "litellm", "enabled": True},
            enabled=True,
            source="yaml_seed",
            updated_by="system:seed",
        ),
        RegistryRecord(
            kind=RegistryKind.ROUTING_SETTINGS,
            id="default",
            spec={"enabled": False, "k": 3},
            enabled=True,
            source="yaml_seed",
            updated_by="system:seed",
        ),
        RegistryRecord(
            kind=RegistryKind.SANDBOX_SETTINGS,
            id="default",
            spec={
                "backend": "local",
                "default_profile": "default",
                "allowed_secrets": ["brass-sandbox-github"],
            },
            enabled=True,
            source="yaml_seed",
            updated_by="system:seed",
        ),
    ]
    for record in records:
        store.records[(record.kind, record.id)] = record
    return store


def _configure_postgres_app(monkeypatch, store: FakeRegistryStore) -> None:
    @asynccontextmanager
    async def _memory_checkpointer():
        yield MemorySaver()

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
    monkeypatch.setattr(
        "app.main.seed_registry_store_from_yaml",
        lambda _store, _settings: _noop_seed(),
    )
    monkeypatch.setattr("app.main.make_checkpointer", _memory_checkpointer)
    get_settings.cache_clear()


def _memory_conversation_store():
    from app.persistence.conversations import InMemoryConversationStore

    return InMemoryConversationStore()


async def _noop_seed():
    return None


def test_admin_read_auth_and_no_success_audit(monkeypatch, caplog):
    store = _seed_store()
    _configure_postgres_app(monkeypatch, store)

    with TestClient(brass_app) as client:
        assert client.get("/api/agents").status_code == 401
        assert client.get("/api/agents", headers=_auth_header("wrong-token")).status_code == 401
        assert (
            client.get(
                "/api/agents",
                headers={
                    **_auth_header("request-token"),
                    "X-OpenWebUI-User-Id": "admin-1",
                    "X-OpenWebUI-User-Role": "admin",
                },
            ).status_code
            == 401
        )
        assert (
            client.get(
                "/api/status",
                headers={
                    "X-OpenWebUI-User-Id": "admin-1",
                    "X-OpenWebUI-User-Role": "admin",
                },
            ).status_code
            == 401
        )

        with caplog.at_level(logging.INFO, logger="brass.audit"):
            caplog.clear()
            for token in ("viewer-token", "operator-token", "admin-token"):
                for path in (
                    "/api/agents",
                    "/api/workflows",
                    "/api/mcp",
                    "/api/skills",
                    "/api/sandbox-profiles",
                    "/api/registries",
                    "/api/status",
                ):
                    response = client.get(path, headers=_auth_header(token))
                    assert response.status_code == 200, (path, response.text)

            audit_records = [
                json.loads(r.getMessage().removeprefix("audit "))
                for r in caplog.records
                if r.name == "brass.audit"
            ]
            assert not any(rec["event"] == "admin_action" for rec in audit_records)

            caplog.clear()
            denied = client.get("/api/agents", headers=_auth_header("wrong-token"))
            assert denied.status_code == 401
            assert denied.json() == {"error": "invalid admin bearer token"}
            denied_records = [
                json.loads(r.getMessage().removeprefix("audit "))
                for r in caplog.records
                if r.name == "brass.audit"
            ]
            assert any(
                rec["event"] == "admin_auth" and rec["outcome"] == "denied"
                for rec in denied_records
            )


def test_admin_read_unset_tokens_fails_closed(monkeypatch):
    monkeypatch.setenv("BRASS_ADMIN_TOKENS", "")
    monkeypatch.setenv("REGISTRY_BACKEND", "yaml")
    get_settings.cache_clear()

    with TestClient(brass_app) as client:
        response = client.get("/api/status", headers=_auth_header("viewer-token"))
        assert response.status_code == 401
        assert response.json() == {"error": "unauthorized"}


def test_core_kind_list_detail_filters_and_metadata(monkeypatch):
    store = _seed_store()
    _configure_postgres_app(monkeypatch, store)

    with TestClient(brass_app) as client:
        agents_all = client.get("/api/agents", headers=_auth_header("viewer-token"))
        assert agents_all.status_code == 200
        body = agents_all.json()
        assert body["kind"] == "agent"
        assert body["total"] == 2
        assert [item["id"] for item in body["items"]] == ["agent-a", "agent-z"]
        assert body["items"][0]["enabled"] is False
        assert body["items"][0]["source"] == "api"
        assert body["items"][0]["updated_by"] == "admin:carol"
        assert body["items"][0]["created_at"].endswith("Z")
        assert body["items"][0]["updated_at"].endswith("Z")

        enabled_only = client.get(
            "/api/agents?enabled=true", headers=_auth_header("viewer-token")
        )
        assert enabled_only.status_code == 200
        assert [item["id"] for item in enabled_only.json()["items"]] == ["agent-z"]
        assert enabled_only.json()["total"] == 1

        disabled_only = client.get(
            "/api/agents?enabled=false", headers=_auth_header("viewer-token")
        )
        assert disabled_only.status_code == 200
        assert [item["id"] for item in disabled_only.json()["items"]] == ["agent-a"]

        invalid_filter = client.get(
            "/api/agents?enabled=maybe", headers=_auth_header("viewer-token")
        )
        assert invalid_filter.status_code == 422
        invalid_payload = invalid_filter.json()
        assert invalid_payload["error"] == "validation_failed"
        assert "query.enabled" in invalid_payload["detail"]

        for path, item_id, expected_kind in (
            ("/api/agents", "agent-a", "agent"),
            ("/api/workflows", "wf-1", "workflow"),
            ("/api/mcp", "mcp-a", "mcp"),
            ("/api/skills", "skill-1", "skill"),
            ("/api/sandbox-profiles", "disabled-prof", "sandbox_profile"),
        ):
            detail = client.get(f"{path}/{item_id}", headers=_auth_header("viewer-token"))
            assert detail.status_code == 200
            payload = detail.json()
            assert payload["kind"] == expected_kind
            assert payload["id"] == item_id
            assert "version" in payload
            assert "enabled" in payload

        missing = client.get("/api/agents/missing-id", headers=_auth_header("viewer-token"))
        assert missing.status_code == 404
        assert missing.json() == {"error": "not_found", "detail": "agent 'missing-id' not found"}


def test_role_aware_env_redaction_and_refs(monkeypatch):
    store = _seed_store()
    _configure_postgres_app(monkeypatch, store)
    original_mcp_env = copy.deepcopy(store.records[(RegistryKind.MCP, "mcp-b")].spec["env"])

    with TestClient(brass_app) as client:
        for role_token in ("viewer-token", "operator-token"):
            mcp_detail = client.get("/api/mcp/mcp-b", headers=_auth_header(role_token))
            assert mcp_detail.status_code == 200
            mcp_spec = mcp_detail.json()["spec"]
            assert mcp_spec["env"] == {"API_SECRET": "***", "LOG_LEVEL": "***"}
            assert mcp_spec["auth"] == {
                "secret_ref": "brass-mcp",
                "token_env": "PULLINI_MCP_TOKEN",
                "env_name": "PULLINI_TOKEN",
            }
            assert mcp_detail.json()["created_at"] == "2026-12-17T12:00:00Z"

            profile_detail = client.get(
                "/api/sandbox-profiles/default", headers=_auth_header(role_token)
            )
            assert profile_detail.status_code == 200
            prof_spec = profile_detail.json()["spec"]
            assert prof_spec["env"] == {"GIT_AUTHOR_NAME": "***", "INLINE_TOKEN": "***"}
            assert prof_spec["secret_env"] == {
                "GH_TOKEN": {"secret": "brass-sandbox-github", "key": "developer-token"}
            }
            assert "enabled" not in prof_spec
            assert profile_detail.json()["enabled"] is True

        admin_mcp = client.get("/api/mcp/mcp-b", headers=_auth_header("admin-token"))
        assert admin_mcp.status_code == 200
        assert admin_mcp.json()["spec"]["env"] == original_mcp_env

        admin_profile = client.get(
            "/api/sandbox-profiles/default", headers=_auth_header("admin-token")
        )
        assert admin_profile.status_code == 200
        assert admin_profile.json()["spec"]["env"] == {
            "GIT_AUTHOR_NAME": "bot",
            "INLINE_TOKEN": "tok-123",
        }

        assert store.records[(RegistryKind.MCP, "mcp-b")].spec["env"] == original_mcp_env


def test_registries_summary_and_kind_inspection(monkeypatch):
    store = _seed_store()
    _configure_postgres_app(monkeypatch, store)

    with TestClient(brass_app) as client:
        summary = client.get("/api/registries", headers=_auth_header("viewer-token"))
        assert summary.status_code == 200
        payload = summary.json()
        assert payload["backend"] == "postgres"
        by_kind = {item["kind"]: item for item in payload["items"]}
        assert set(by_kind) == {kind.value for kind in RegistryKind}
        assert by_kind["agent"] == {"kind": "agent", "total": 2, "enabled": 1}
        assert by_kind["mcp"] == {"kind": "mcp", "total": 2, "enabled": 1}
        assert by_kind["sandbox_profile"] == {
            "kind": "sandbox_profile",
            "total": 2,
            "enabled": 1,
        }
        assert by_kind["security_policy"] == {
            "kind": "security_policy",
            "total": 1,
            "enabled": 1,
        }

        policy = client.get(
            "/api/registries/security_policy", headers=_auth_header("viewer-token")
        )
        assert policy.status_code == 200
        assert policy.json()["kind"] == "security_policy"
        assert policy.json()["items"][0]["enabled"] is True
        assert "enabled" not in policy.json()["items"][0]["spec"]

        mcp_via_reg = client.get(
            "/api/registries/mcp?enabled=true", headers=_auth_header("viewer-token")
        )
        assert mcp_via_reg.status_code == 200
        assert [item["id"] for item in mcp_via_reg.json()["items"]] == ["mcp-b"]
        assert mcp_via_reg.json()["items"][0]["spec"]["env"] == {
            "API_SECRET": "***",
            "LOG_LEVEL": "***",
        }

        unknown_kind = client.get(
            "/api/registries/does_not_exist", headers=_auth_header("viewer-token")
        )
        assert unknown_kind.status_code == 404
        assert unknown_kind.json() == {
            "error": "not_found",
            "detail": "registry kind 'does_not_exist' not found",
        }


def test_status_postgres_loaded_unloaded_and_sanitized_error(monkeypatch):
    store = _seed_store()
    _configure_postgres_app(monkeypatch, store)

    with TestClient(brass_app) as client:
        healthy = client.get("/api/status", headers=_auth_header("viewer-token"))
        assert healthy.status_code == 200
        data = healthy.json()
        assert data["status"] == "ok"
        assert data["version"] == __version__
        assert data["registry_backend"] == "postgres"
        assert data["registry_store"] is True
        assert data["registry_loaded"] is True
        assert data["last_reload_error"] is None
        assert data["counts"]["agent"] == {"total": 2, "enabled": 1}
        assert set(data["counts"]) == {kind.value for kind in RegistryKind}

        unloaded_manager = RegistryManager(
            store=store,
            base_sandbox_config=SandboxConfig(),
        )
        unloaded_manager.last_error = RuntimeError(
            "reload failed\nwith secret sk-test-secret-12345 "
            "and dsn postgresql://brass:supersecret@db.internal:5432/brass"
        )
        brass_app.state.registry_manager = unloaded_manager

        degraded = client.get("/api/status", headers=_auth_header("viewer-token"))
        assert degraded.status_code == 200
        degraded_data = degraded.json()
        assert degraded_data["status"] == "degraded"
        assert degraded_data["registry_store"] is True
        assert degraded_data["registry_loaded"] is False
        assert "sk-test-secret-12345" not in degraded_data["last_reload_error"]
        assert "supersecret" not in degraded_data["last_reload_error"]
        assert (
            "postgresql://[redacted]@db.internal:5432/brass"
            in degraded_data["last_reload_error"]
        )
        assert "\n" not in degraded_data["last_reload_error"]
        assert "[redacted]" in degraded_data["last_reload_error"]

        unloaded_manager.last_error = TimeoutError()
        empty_err = client.get("/api/status", headers=_auth_header("viewer-token"))
        assert empty_err.status_code == 200
        assert empty_err.json()["status"] == "degraded"
        assert empty_err.json()["last_reload_error"] == "TimeoutError"


def test_yaml_mode_status_and_fail_closed_store_reads(monkeypatch):
    monkeypatch.setenv("BRASS_ADMIN_TOKENS", ADMIN_TOKENS)
    monkeypatch.setenv("REGISTRY_BACKEND", "yaml")
    monkeypatch.setenv("ROUTING_ENABLED", "false")
    get_settings.cache_clear()

    with TestClient(brass_app) as client:
        status_resp = client.get("/api/status", headers=_auth_header("viewer-token"))
        assert status_resp.status_code == 200
        assert status_resp.json() == {
            "status": "ok",
            "version": __version__,
            "registry_backend": "yaml",
            "registry_store": False,
            "registry_loaded": True,
            "last_reload_error": None,
            "counts": None,
        }

        for path in (
            "/api/agents",
            "/api/agents/general_assistant",
            "/api/workflows",
            "/api/workflows/infra_remediation",
            "/api/mcp",
            "/api/mcp/ragatool",
            "/api/skills",
            "/api/skills/k8s-triage",
            "/api/sandbox-profiles",
            "/api/sandbox-profiles/default",
            "/api/registries",
            "/api/registries/agent",
        ):
            resp = client.get(path, headers=_auth_header("viewer-token"))
            assert resp.status_code == 503, (path, resp.text)
            assert resp.json() == {"error": "registry_store_unavailable"}

        brass_app.state.registry = None
        unloaded_status = client.get("/api/status", headers=_auth_header("viewer-token"))
        assert unloaded_status.status_code == 200
        assert unloaded_status.json()["status"] == "degraded"
        assert unloaded_status.json()["registry_loaded"] is False


def test_store_connection_failure_maps_to_503_and_degraded_status(monkeypatch):
    store = _seed_store()
    _configure_postgres_app(monkeypatch, store)

    with TestClient(brass_app) as client:

        async def _boom(*_args, **_kwargs):
            raise psycopg.OperationalError("connection refused")

        monkeypatch.setattr(store, "list_records", _boom)
        monkeypatch.setattr(store, "get", _boom)

        agents_resp = client.get("/api/agents", headers=_auth_header("viewer-token"))
        assert agents_resp.status_code == 503
        assert agents_resp.json() == {"error": "registry_store_unavailable"}

        detail_resp = client.get("/api/agents/agent-z", headers=_auth_header("viewer-token"))
        assert detail_resp.status_code == 503
        assert detail_resp.json() == {"error": "registry_store_unavailable"}

        status_resp = client.get("/api/status", headers=_auth_header("viewer-token"))
        assert status_resp.status_code == 200
        assert status_resp.json()["status"] == "degraded"
        assert status_resp.json()["counts"] is None
        assert status_resp.json()["last_reload_error"] == "registry store unavailable"


def test_unexpected_store_failure_maps_to_500_without_leaking_details(monkeypatch):
    store = _seed_store()
    _configure_postgres_app(monkeypatch, store)

    with TestClient(brass_app) as client:

        async def _unexpected(*_args, **_kwargs):
            raise RuntimeError("internal-secret-db-details")

        monkeypatch.setattr(store, "list_records", _unexpected)

        agents_resp = client.get("/api/agents", headers=_auth_header("viewer-token"))
        assert agents_resp.status_code == 500
        assert agents_resp.json() == {"error": "internal_error", "detail": "internal error"}

        status_resp = client.get("/api/status", headers=_auth_header("viewer-token"))
        assert status_resp.status_code == 500
        assert status_resp.json() == {"error": "internal_error", "detail": "internal error"}
