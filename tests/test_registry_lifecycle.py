import json
import logging
from typing import Any

import httpx
from fastapi.testclient import TestClient

from app.brassctl import commands as commands_mod
from app.brassctl.cli import main
from app.brassctl.client import BrassClient
from app.main import app as brass_app
from app.persistence.registry import RegistryKind, RegistryRecord
from tests.test_admin_write import (
    _agent_payload,
    _auth,
    _configure_postgres_app,
    _seed_store,
)

ADMIN = _auth("admin-token")
OPERATOR = _auth("operator-token")
VIEWER = _auth("viewer-token")


def _flow_store() -> Any:
    store = _seed_store()
    records = [
        RegistryRecord(
            kind=RegistryKind.SCRIPT,
            id="script-flow",
            spec={
                "id": "script-flow",
                "name": "Flow Script",
                "enabled": True,
                "version": 1,
                "shell": "/bin/sh",
                "body": "echo flow\n",
                "timeout_seconds": 30,
            },
            source="test",
            updated_by="test",
        ),
        RegistryRecord(
            kind=RegistryKind.AGENT,
            id="flow-agent-a",
            spec={
                "id": "flow-agent-a",
                "name": "Flow Agent A",
                "enabled": True,
                "resources": {
                    "mcp": ["mcp-a"],
                    "skills": ["skill-1"],
                    "sandbox": "default",
                },
            },
            source="test",
            updated_by="test",
        ),
        RegistryRecord(
            kind=RegistryKind.PROMPT,
            id="flow-agent-a",
            spec={
                "id": "flow-agent-a",
                "name": "Flow Agent A",
                "body": "You are a flow agent.",
                "enabled": True,
                "version": 1,
            },
            source="test",
            updated_by="test",
        ),
        RegistryRecord(
            kind=RegistryKind.WORKFLOW,
            id="wf-flow",
            spec={
                "id": "wf-flow",
                "kind": "workflow",
                "name": "Flow Workflow",
                "enabled": True,
                "nodes": [
                    {"id": "first", "kind": "agent", "ref": "flow-agent-a"},
                    {"id": "second", "kind": "agent", "ref": "agent-a"},
                    {"id": "run", "kind": "script", "ref": "script-flow"},
                ],
                "edges": [
                    {"from": "first", "to": "second"},
                    {"from": "second", "to": "run"},
                    {"from": "run", "to": "END"},
                ],
            },
            source="test",
            updated_by="test",
        ),
    ]
    for record in records:
        store.records[(record.kind, record.id)] = record
    return store


def _agent_with_labels(agent_id: str, labels: dict[str, str], **overrides: Any) -> dict[str, Any]:
    payload = _agent_payload(agent_id, **overrides)
    payload["labels"] = labels
    return payload


def _workflow_ids(client: TestClient) -> set[str]:
    response = client.get("/api/workflows", headers=VIEWER)
    assert response.status_code == 200
    return {item["id"] for item in response.json()["items"]}


def test_workflow_dependencies_plan_disable_cascade_and_shared_safety(monkeypatch):
    store = _flow_store()
    _configure_postgres_app(monkeypatch, store)

    with TestClient(brass_app) as client:
        deps = client.get("/api/workflows/wf-flow/dependencies", headers=VIEWER)
        assert deps.status_code == 200, deps.text
        node_ids = {
            (node["kind"], node["id"]) for node in deps.json()["nodes"]
        }
        assert ("workflow", "wf-flow") in node_ids
        assert ("agent", "flow-agent-a") in node_ids
        assert ("agent", "agent-a") in node_ids
        assert ("script", "script-flow") in node_ids
        assert ("prompt", "flow-agent-a") in node_ids

        plan_response = client.get(
            "/api/workflows/wf-flow/teardown-plan?mode=disable", headers=VIEWER
        )
        assert plan_response.status_code == 200, plan_response.text
        plan = plan_response.json()
        exclusive = {(item["kind"], item["id"]) for item in plan["exclusive"]}
        shared = {(item["kind"], item["id"]) for item in plan["shared"]}
        protected = {(item["kind"], item["id"]) for item in plan["protected"]}
        assert exclusive == {
            ("agent", "flow-agent-a"),
            ("script", "script-flow"),
            ("prompt", "flow-agent-a"),
        }
        assert ("agent", "agent-a") in shared
        assert ("sandbox_profile", "default") in protected
        assert ("skill", "skill-1") in protected
        assert ("mcp", "mcp-a") in protected
        digest = plan["plan_digest"]
        assert digest.startswith("sha256:")

        assert (
            client.post(
                "/api/workflows/wf-flow/disable-cascade",
                json={"plan_digest": digest},
                headers=VIEWER,
            ).status_code
            == 403
        )
        assert (
            client.post(
                "/api/workflows/wf-flow/delete-cascade",
                json={"plan_digest": digest},
                headers=OPERATOR,
            ).status_code
            == 403
        )

        # A changed record invalidates the preview digest.
        records_before = {key: record.version for key, record in store.records.items()}
        stale = client.post(
            "/api/workflows/wf-flow/disable-cascade",
            json={"plan_digest": "sha256:stale"},
            headers=OPERATOR,
        )
        assert stale.status_code == 409
        assert stale.json()["error"] == "plan_changed"
        assert {key: record.version for key, record in store.records.items()} == records_before

        applied = client.post(
            "/api/workflows/wf-flow/disable-cascade",
            json={"plan_digest": digest},
            headers=OPERATOR,
        )
        assert applied.status_code == 200, applied.text
        body = applied.json()
        assert body["applied"] is True
        items = {(item["kind"], item["id"]) for item in body["items"]}
        assert ("workflow", "wf-flow") in items
        assert ("agent", "flow-agent-a") in items
        assert ("script", "script-flow") in items
        assert ("prompt", "flow-agent-a") in items
        assert store.records[(RegistryKind.WORKFLOW, "wf-flow")].enabled is False
        assert store.records[(RegistryKind.WORKFLOW, "wf-flow")].spec["enabled"] is False
        assert store.records[(RegistryKind.AGENT, "flow-agent-a")].enabled is False
        assert store.records[(RegistryKind.SCRIPT, "script-flow")].enabled is False
        assert store.records[(RegistryKind.PROMPT, "flow-agent-a")].enabled is False
        # Shared and protected records were not changed.
        assert store.records[(RegistryKind.AGENT, "agent-a")].enabled is True
        assert store.records[(RegistryKind.SKILL, "skill-1")].enabled is True
        assert store.records[(RegistryKind.MCP, "mcp-a")].enabled is True
        assert store.records[(RegistryKind.SANDBOX_PROFILE, "default")].enabled is True
        assert brass_app.state.workflow_registry.current.get("wf-flow") is None
        assert brass_app.state.registry.get("flow-agent-a") is None
        assert brass_app.state.registry.get("agent-a") is not None


def test_workflow_delete_cascade_tombstones_exclusive_only(monkeypatch):
    store = _flow_store()
    _configure_postgres_app(monkeypatch, store)

    with TestClient(brass_app) as client:
        plan = client.get(
            "/api/workflows/wf-flow/teardown-plan?mode=delete", headers=VIEWER
        ).json()
        response = client.post(
            "/api/workflows/wf-flow/delete-cascade",
            json={"plan_digest": plan["plan_digest"]},
            headers=ADMIN,
        )
        assert response.status_code == 200, response.text
        for key in (
            (RegistryKind.WORKFLOW, "wf-flow"),
            (RegistryKind.AGENT, "flow-agent-a"),
            (RegistryKind.SCRIPT, "script-flow"),
            (RegistryKind.PROMPT, "flow-agent-a"),
        ):
            assert key not in store.records
        assert (RegistryKind.AGENT, "agent-a") in store.records
        assert (RegistryKind.WORKFLOW, "wf-1") in store.records
        import asyncio

        history = asyncio.run(store.history(RegistryKind.AGENT, "flow-agent-a"))
        assert history[-1].deleted is True
        assert history[-1].updated_by == "admin:carol"
        assert "wf-flow" not in _workflow_ids(client)


def test_workflow_teardown_fail_closed_and_audit(monkeypatch, caplog):
    store = _flow_store()
    _configure_postgres_app(monkeypatch, store)

    with TestClient(brass_app) as client:
        plan = client.get(
            "/api/workflows/wf-flow/teardown-plan?mode=disable", headers=VIEWER
        ).json()
        caplog.clear()
        with caplog.at_level(logging.INFO, logger="brass.audit"):
            response = client.post(
                "/api/workflows/wf-flow/disable-cascade",
                json={"plan_digest": plan["plan_digest"]},
                headers=OPERATOR,
            )
        assert response.status_code == 200
        audits = [
            json.loads(record.getMessage().removeprefix("audit "))
            for record in caplog.records
            if record.name == "brass.audit"
        ]
        allowed = [
            record
            for record in audits
            if record.get("event") == "admin_action"
            and record.get("outcome") == "allowed"
        ]
        assert allowed
        assert allowed[-1]["resource"] == "workflow:wf-flow"
        assert allowed[-1]["mode"] == "disable"
        assert "secret" not in json.dumps(allowed[-1]).lower()

        missing = client.get("/api/workflows/missing/dependencies", headers=VIEWER)
        assert missing.status_code == 404
        bad_mode = client.get(
            "/api/workflows/wf-flow/teardown-plan?mode=purge", headers=VIEWER
        )
        assert bad_mode.status_code == 422


def test_labels_crud_filtering_preserve_and_patch(monkeypatch):
    store = _seed_store()
    _configure_postgres_app(monkeypatch, store)

    with TestClient(brass_app) as client:
        created = client.post(
            "/api/agents",
            json=_agent_with_labels(
                "label-agent",
                {"brass.io/flow": "bug_fix", "env": "dev"},
            ),
            headers=ADMIN,
        )
        assert created.status_code == 201, created.text
        assert created.json()["labels"] == {
            "brass.io/flow": "bug_fix",
            "env": "dev",
        }

        # PUT without labels preserves them; explicit {} clears.
        updated = client.put(
            "/api/agents/label-agent",
            json=_agent_payload("label-agent", description="changed"),
            headers=ADMIN,
        )
        assert updated.status_code == 200
        assert updated.json()["labels"] == {
            "brass.io/flow": "bug_fix",
            "env": "dev",
        }
        cleared = client.put(
            "/api/agents/label-agent",
            json={**_agent_payload("label-agent"), "labels": {}},
            headers=ADMIN,
        )
        assert cleared.status_code == 200
        assert cleared.json()["labels"] == {}

        patched = client.patch(
            "/api/agents/label-agent/labels",
            json={"set": {"env": "prod", "owner": "platform"}, "remove": []},
            headers=ADMIN,
        )
        assert patched.status_code == 200, patched.text
        assert patched.json()["labels"] == {"env": "prod", "owner": "platform"}
        assert patched.json()["version"] == 4
        assert (
            client.patch(
                "/api/agents/label-agent/labels",
                json={"remove": ["owner"]},
                headers=OPERATOR,
            ).status_code
            == 403
        )
        removed = client.patch(
            "/api/agents/label-agent/labels",
            json={"remove": ["owner"]},
            headers=ADMIN,
        )
        assert removed.status_code == 200
        assert removed.json()["labels"] == {"env": "prod"}

        # Add a second agent for selector AND filtering.
        assert (
            client.post(
                "/api/agents",
                json=_agent_with_labels(
                    "label-agent-2",
                    {"brass.io/flow": "bug_fix", "env": "dev"},
                ),
                headers=ADMIN,
            ).status_code
            == 201
        )
        filtered = client.get(
            "/api/agents?label=brass.io/flow=bug_fix&label=env=dev",
            headers=VIEWER,
        )
        assert filtered.status_code == 200
        assert [item["id"] for item in filtered.json()["items"]] == ["label-agent-2"]

        # Invalid labels and selectors fail closed.
        bad_labels = client.post(
            "/api/agents",
            json=_agent_with_labels("label-bad", {"bad key": "x"}),
            headers=ADMIN,
        )
        assert bad_labels.status_code == 422
        assert bad_labels.json()["error"] == "validation_failed"
        bad_selector = client.get("/api/agents?label==x", headers=VIEWER)
        assert bad_selector.status_code == 422


def test_bulk_actions_dry_run_digest_rbac_and_validation(monkeypatch):
    store = _seed_store()
    _configure_postgres_app(monkeypatch, store)

    with TestClient(brass_app) as client:
        for agent_id in ("bulk-a", "bulk-b"):
            assert (
                client.post(
                    "/api/agents",
                    json=_agent_with_labels(
                        agent_id,
                        {"flow": "bulk", "env": "dev"},
                    ),
                    headers=ADMIN,
                ).status_code
                == 201
            )

        # Operator can dry-run and disable/enable; delete/labels need admin.
        dry = client.post(
            "/api/agents/bulk/disable",
            json={"selector": ["flow=bulk"], "dry_run": True},
            headers=OPERATOR,
        )
        assert dry.status_code == 200, dry.text
        plan = dry.json()
        assert plan["count"] == 2
        assert plan["applied"] is False
        assert {item["id"] for item in plan["matched"]} == {"bulk-a", "bulk-b"}
        digest = plan["plan_digest"]

        assert (
            client.post(
                "/api/agents/bulk/delete",
                json={"selector": ["flow=bulk"], "dry_run": True},
                headers=OPERATOR,
            ).status_code
            == 403
        )
        assert (
            client.post(
                "/api/agents/bulk/labels",
                json={
                    "selector": ["flow=bulk"],
                    "set": {"owner": "platform"},
                    "dry_run": True,
                },
                headers=OPERATOR,
            ).status_code
            == 403
        )

        missing_digest = client.post(
            "/api/agents/bulk/disable",
            json={"selector": ["flow=bulk"], "dry_run": False},
            headers=OPERATOR,
        )
        assert missing_digest.status_code == 422
        stale = client.post(
            "/api/agents/bulk/disable",
            json={
                "selector": ["flow=bulk"],
                "dry_run": False,
                "plan_digest": "sha256:stale",
            },
            headers=OPERATOR,
        )
        assert stale.status_code == 409
        assert stale.json()["error"] == "plan_changed"
        assert store.records[(RegistryKind.AGENT, "bulk-a")].enabled is True

        disabled = client.post(
            "/api/agents/bulk/disable",
            json={
                "selector": ["flow=bulk"],
                "dry_run": False,
                "plan_digest": digest,
            },
            headers=OPERATOR,
        )
        assert disabled.status_code == 200, disabled.text
        assert disabled.json()["applied"] is True
        assert store.records[(RegistryKind.AGENT, "bulk-a")].enabled is False
        assert store.records[(RegistryKind.AGENT, "bulk-b")].enabled is False

        enabled_dry = client.post(
            "/api/agents/bulk/enable",
            json={"selector": ["flow=bulk"], "dry_run": True},
            headers=OPERATOR,
        ).json()
        enabled = client.post(
            "/api/agents/bulk/enable",
            json={
                "selector": ["flow=bulk"],
                "dry_run": False,
                "plan_digest": enabled_dry["plan_digest"],
            },
            headers=OPERATOR,
        )
        assert enabled.status_code == 200
        assert store.records[(RegistryKind.AGENT, "bulk-a")].enabled is True

        labels_dry = client.post(
            "/api/agents/bulk/labels",
            json={
                "selector": ["flow=bulk"],
                "set": {"owner": "platform"},
                "remove": ["env"],
                "dry_run": True,
            },
            headers=ADMIN,
        ).json()
        labels_applied = client.post(
            "/api/agents/bulk/labels",
            json={
                "selector": ["flow=bulk"],
                "set": {"owner": "platform"},
                "remove": ["env"],
                "dry_run": False,
                "plan_digest": labels_dry["plan_digest"],
            },
            headers=ADMIN,
        )
        assert labels_applied.status_code == 200, labels_applied.text
        assert store.records[(RegistryKind.AGENT, "bulk-a")].labels == {
            "flow": "bulk",
            "owner": "platform",
        }

        delete_dry = client.post(
            "/api/agents/bulk/delete",
            json={"selector": ["flow=bulk"], "dry_run": True},
            headers=ADMIN,
        ).json()
        # Dry-run includes dependency warnings for records referenced elsewhere.
        assert isinstance(delete_dry["warnings"], list)
        deleted = client.post(
            "/api/agents/bulk/delete",
            json={
                "selector": ["flow=bulk"],
                "dry_run": False,
                "plan_digest": delete_dry["plan_digest"],
            },
            headers=ADMIN,
        )
        assert deleted.status_code == 200, deleted.text
        assert (RegistryKind.AGENT, "bulk-a") not in store.records
        assert (RegistryKind.AGENT, "bulk-b") not in store.records

        # Bulk disabling a referenced agent fails candidate validation closed.
        bad = client.post(
            "/api/agents/bulk/disable",
            json={
                "selector": ["id-does-not-exist"],
                "dry_run": True,
            },
            headers=OPERATOR,
        )
        assert bad.status_code == 200
        assert bad.json()["count"] == 0
        # Give an existing referenced agent a label and try to disable it.
        existing = client.patch(
            "/api/agents/agent-a/labels",
            json={"set": {"flow": "referenced"}},
            headers=ADMIN,
        )
        assert existing.status_code == 200
        refused_dry = client.post(
            "/api/agents/bulk/disable",
            json={"selector": ["flow=referenced"], "dry_run": True},
            headers=OPERATOR,
        ).json()
        assert refused_dry["warnings"]
        refused = client.post(
            "/api/agents/bulk/disable",
            json={
                "selector": ["flow=referenced"],
                "dry_run": False,
                "plan_digest": refused_dry["plan_digest"],
            },
            headers=OPERATOR,
        )
        assert refused.status_code == 422
        assert store.records[(RegistryKind.AGENT, "agent-a")].enabled is True


def test_brassctl_labels_selectors_teardown_and_label_commands(
    monkeypatch, capsys
):
    store = _flow_store()
    _configure_postgres_app(monkeypatch, store)

    class _TestClientTransport(httpx.BaseTransport):
        def __init__(self, test_client: TestClient) -> None:
            self._client = test_client

        def handle_request(self, request: httpx.Request) -> httpx.Response:
            path = request.url.path
            if request.url.query:
                path += "?" + request.url.query.decode()
            headers = {
                key: value
                for key, value in request.headers.items()
                if key.lower() not in {"host", "content-length"}
            }
            response = self._client.request(
                request.method,
                path,
                headers=headers,
                content=request.content,
            )
            return httpx.Response(
                response.status_code,
                headers=response.headers,
                content=response.content,
            )

    # Label a flow agent for CLI selector tests.
    store.records[(RegistryKind.AGENT, "flow-agent-a")].labels = {"flow": "cli"}

    with TestClient(brass_app) as test_client:
        transport = _TestClientTransport(test_client)
        monkeypatch.setattr(
            commands_mod,
            "_client",
            lambda _args: BrassClient(
                "http://test", "admin-token", transport=transport
            ),
        )
        import io

        monkeypatch.setattr("sys.stdin", io.StringIO(""))

        assert main(["workflows", "deps", "wf-flow", "--output", "json"]) == 0
        deps = json.loads(capsys.readouterr().out)
        assert deps["workflow_id"] == "wf-flow"

        assert (
            main(
                [
                    "agents",
                    "list",
                    "-l",
                    "flow=cli",
                    "--output",
                    "json",
                ]
            )
            == 0
        )
        listed = json.loads(capsys.readouterr().out)
        assert [item["id"] for item in listed["items"]] == ["flow-agent-a"]

        assert (
            main(
                [
                    "workflows",
                    "disable",
                    "wf-flow",
                    "--cascade",
                    "--dry-run",
                    "--output",
                    "json",
                ]
            )
            == 0
        )
        plan = json.loads(capsys.readouterr().out)
        assert plan["mode"] == "disable"
        assert plan["plan_digest"].startswith("sha256:")
        assert main(["workflows", "delete", "wf-flow", "--cascade"]) == 1
        assert "without --yes" in capsys.readouterr().err
        assert (
            main(
                [
                    "agents",
                    "label",
                    "flow-agent-a",
                    "--set",
                    "env=dev",
                    "--output",
                    "json",
                ]
            )
            == 0
        )
        labeled = json.loads(capsys.readouterr().out)
        assert labeled["labels"]["env"] == "dev"
        assert (
            main(
                [
                    "agents",
                    "label",
                    "-l",
                    "flow=cli",
                    "--set",
                    "owner=platform",
                    "--dry-run",
                    "--output",
                    "json",
                ]
            )
            == 0
        )
        bulk_plan = json.loads(capsys.readouterr().out)
        assert bulk_plan["action"] == "labels"
        assert bulk_plan["count"] == 1
