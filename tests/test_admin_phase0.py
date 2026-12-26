import copy
import json
import logging

from fastapi.testclient import TestClient

from app.main import app as brass_app
from tests.test_admin_write import (
    _auth,
    _configure_postgres_app,
    _seed_store,
)


def test_me_returns_principal_and_requires_admin_auth(monkeypatch):
    store = _seed_store()
    _configure_postgres_app(monkeypatch, store)

    with TestClient(brass_app) as client:
        assert client.get("/api/me").status_code == 401
        for token, principal_id, role in (
            ("viewer-token", "alice", "viewer"),
            ("operator-token", "bob", "operator"),
            ("admin-token", "carol", "admin"),
        ):
            response = client.get("/api/me", headers=_auth(token))
            assert response.status_code == 200, response.text
            assert response.json() == {
                "id": principal_id,
                "role": role,
                "actor": f"admin:{principal_id}",
            }


def test_history_exposes_versions_tombstones_and_redaction(monkeypatch):
    store = _seed_store()
    _configure_postgres_app(monkeypatch, store)
    with TestClient(brass_app) as client:
        created = client.post(
            "/api/mcp",
            json={
                "id": "mcp-temp",
                "name": "MCP Temp",
                "transport": "streamable-http",
                "endpoint": "http://mcp-temp/mcp",
                "env": {"API_SECRET": "secret-value"},
                "enabled": True,
            },
            headers=_auth("admin-token"),
        )
        assert created.status_code == 201, created.text
        admin_update = client.put(
            "/api/mcp/mcp-temp",
            json={
                "id": "mcp-temp",
                "name": "MCP Temp v2",
                "transport": "streamable-http",
                "endpoint": "http://mcp-temp/mcp",
                "env": {"API_SECRET": "secret-v2"},
                "enabled": True,
            },
            headers=_auth("admin-token"),
        )
        assert admin_update.status_code == 200, admin_update.text
        deleted = client.delete("/api/mcp/mcp-temp", headers=_auth("admin-token"))
        assert deleted.status_code == 200, deleted.text

        history = client.get("/api/mcp/mcp-temp/history", headers=_auth("viewer-token"))
        assert history.status_code == 200, history.text
        payload = history.json()
        assert payload["kind"] == "mcp"
        assert payload["total"] == 3
        assert [item["version"] for item in payload["items"]] == [1, 2, 3]
        assert [item["deleted"] for item in payload["items"]] == [False, False, True]
        assert all(item["spec"]["env"] == {"API_SECRET": "***"} for item in payload["items"])

        admin_history = client.get("/api/mcp/mcp-temp/history", headers=_auth("admin-token"))
        assert admin_history.status_code == 200
        assert admin_history.json()["items"][1]["spec"]["env"] == {"API_SECRET": "secret-v2"}

        missing = client.get("/api/agents/missing/history", headers=_auth("viewer-token"))
        assert missing.status_code == 404
        assert missing.json() == {
            "error": "not_found",
            "detail": "agent 'missing' not found",
        }
        assert client.get("/api/mcp/mcp-temp/history").status_code == 401


def test_validate_is_dry_run_role_gated_and_audited(monkeypatch, caplog):
    store = _seed_store()
    _configure_postgres_app(monkeypatch, store)
    before_records = copy.deepcopy(store.records)
    before_history = copy.deepcopy(store._history)

    valid_payload = {
        "id": "agent-new",
        "name": "Agent New",
        "resources": {"mcp": ["mcp-a"], "skills": ["skill-1"], "sandbox": "default"},
    }

    with TestClient(brass_app) as client:
        assert client.post("/api/agents/validate", json=valid_payload).status_code == 401
        assert (
            client.post(
                "/api/agents/validate",
                json=valid_payload,
                headers=_auth("viewer-token"),
            ).status_code
            == 403
        )
        assert (
            client.post(
                "/api/agents/validate",
                json=valid_payload,
                headers=_auth("operator-token"),
            ).status_code
            == 403
        )

        with caplog.at_level(logging.INFO, logger="brass.audit"):
            caplog.clear()
            valid = client.post(
                "/api/agents/validate",
                json=valid_payload,
                headers=_auth("admin-token"),
            )
        assert valid.status_code == 200, valid.text
        body = valid.json()
        assert body["valid"] is True
        assert body["kind"] == "agent"
        assert body["id"] == "agent-new"
        assert body["spec"]["id"] == "agent-new"
        assert body["enabled"] is True
        assert body["labels"] == {}

        audit_records = [
            json.loads(record.getMessage().removeprefix("audit "))
            for record in caplog.records
            if record.name == "brass.audit"
        ]
        assert any(
            record["event"] == "admin_action"
            and record["outcome"] == "allowed"
            and record["resource"] == "agent:agent-new"
            for record in audit_records
        )

        invalid = client.post(
            "/api/agents/validate",
            json={**valid_payload, "resources": {"mcp": ["missing-mcp"]}},
            headers=_auth("admin-token"),
        )
        assert invalid.status_code == 422
        assert invalid.json() == {
            "error": "validation_failed",
            "detail": "agent references unknown resource",
        }

        config_valid = client.post(
            "/api/config/routing-settings/validate",
            json={"enabled": False, "k": 5},
            headers=_auth("admin-token"),
        )
        assert config_valid.status_code == 200, config_valid.text
        assert config_valid.json()["id"] == "default"

        config_invalid = client.post(
            "/api/config/routing-settings/validate",
            json={"enabled": False, "k": "not-an-int"},
            headers=_auth("admin-token"),
        )
        assert config_invalid.status_code == 422
        assert config_invalid.json()["error"] == "validation_failed"

    assert store.records == before_records
    assert store._history == before_history


def test_validate_modes_match_create_update_semantics(monkeypatch):
    store = _seed_store()
    _configure_postgres_app(monkeypatch, store)

    valid_payload = {
        "id": "agent-new",
        "name": "Agent New",
        "resources": {"mcp": ["mcp-a"], "skills": ["skill-1"], "sandbox": "default"},
    }
    existing_payload = {
        "id": "agent-a",
        "name": "Agent A",
        "resources": {"mcp": ["mcp-a"], "skills": ["skill-1"], "sandbox": "default"},
    }

    with TestClient(brass_app) as client:
        collision = client.post(
            "/api/agents/validate?mode=create",
            json=existing_payload,
            headers=_auth("admin-token"),
        )
        assert collision.status_code == 409
        assert collision.json()["error"] == "conflict"

        missing_update = client.post(
            "/api/agents/validate?mode=update",
            json=valid_payload,
            headers=_auth("admin-token"),
        )
        assert missing_update.status_code == 404
        assert missing_update.json()["error"] == "not_found"

        existing_update = client.post(
            "/api/agents/validate?mode=update",
            json=existing_payload,
            headers=_auth("admin-token"),
        )
        assert existing_update.status_code == 200

        fixed_create = client.post(
            "/api/config/routing-settings/validate?mode=create",
            json={"enabled": False},
            headers=_auth("admin-token"),
        )
        assert fixed_create.status_code == 422

        before_locks = store.lock_entries
        valid = client.post(
            "/api/agents/validate",
            json=valid_payload,
            headers=_auth("admin-token"),
        )
        assert valid.status_code == 200
        assert store.lock_entries == before_locks + 1
