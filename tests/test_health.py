from fastapi.testclient import TestClient

from app.agents.registry import AgentCard, AgentRegistry
from app.main import app


def test_health():
    with TestClient(app) as client:
        response = client.get("/health")
    assert response.status_code == 200
    assert response.json()["status"] == "ok"
    assert response.json()["agents"] >= 1


def test_models_lists_gateway_and_agents():
    with TestClient(app) as client:
        response = client.get("/v1/models")
    assert response.status_code == 200
    ids = [m["id"] for m in response.json()["data"]]
    # `brass` is the gateway (router) entry; agents stay routable by model id.
    assert ids[0] == "brass"
    assert "general_assistant" in ids
    assert "infrastructure_expert" in ids


def test_models_hides_non_routable_agents():
    registry = AgentRegistry(
        [
            AgentCard(id="general", name="General", routable=True),
            AgentCard(id="workflow_only", name="Workflow Only"),
        ]
    )
    with TestClient(app) as client:
        client.app.state.registry = registry
        response = client.get("/v1/models")
    assert response.status_code == 200
    ids = [m["id"] for m in response.json()["data"]]
    assert "general" in ids
    assert "workflow_only" not in ids
