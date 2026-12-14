import json
import logging
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi.testclient import TestClient

from app.config import get_settings
from app.main import app


def _completion_response(content: str) -> SimpleNamespace:
    return SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content=content))],
        usage=None,
    )


def _fake_client(create):
    client = MagicMock()
    client.chat.completions.create = AsyncMock(side_effect=create)
    client.close = AsyncMock()
    return client


def _enable_auth(
    monkeypatch,
    *,
    token: str = "test-token",
    policy_file: Path | None = None,
    tokens: str | None = None,
    forwarded_clients: str | None = None,
):
    monkeypatch.setenv("BRASS_AUTH_ENABLED", "true")
    if tokens is not None:
        monkeypatch.setenv("BRASS_API_TOKENS", tokens)
    else:
        monkeypatch.setenv("BRASS_API_TOKEN", token)
    if forwarded_clients is not None:
        monkeypatch.setenv("BRASS_FORWARDED_IDENTITY_CLIENTS", forwarded_clients)
    if policy_file is not None:
        monkeypatch.setenv("SECURITY_POLICY_FILE", str(policy_file))
    get_settings.cache_clear()


def _write_policy(path: Path, body: str) -> Path:
    path.write_text(body)
    return path


def test_health_is_public_when_auth_enabled(monkeypatch):
    _enable_auth(monkeypatch)

    with TestClient(app) as client:
        response = client.get("/health")

    assert response.status_code == 200


def test_chat_and_models_require_valid_bearer(monkeypatch):
    _enable_auth(monkeypatch)

    async def create(**kwargs):
        return _completion_response("authorized reply")

    with (
        patch("app.main.make_client", return_value=_fake_client(create)),
        patch("app.agents.generic.resolve_prompt", return_value="test prompt"),
    ):
        with TestClient(app) as client:
            missing = client.post(
                "/v1/chat/completions",
                json={"messages": [{"role": "user", "content": "hi"}]},
            )
            invalid = client.post(
                "/v1/chat/completions",
                headers={"Authorization": "Bearer wrong"},
                json={"messages": [{"role": "user", "content": "hi"}]},
            )
            models_missing = client.get("/v1/models")
            models_invalid = client.get(
                "/v1/models", headers={"Authorization": "Bearer wrong"}
            )
            ok = client.post(
                "/v1/chat/completions",
                headers={"Authorization": "Bearer test-token"},
                json={"messages": [{"role": "user", "content": "hi"}]},
            )
            models_ok = client.get(
                "/v1/models", headers={"Authorization": "Bearer test-token"}
            )

    assert missing.status_code == 401
    assert missing.json() == {"error": "missing bearer token"}
    assert invalid.status_code == 401
    assert invalid.json() == {"error": "invalid bearer token"}
    assert models_missing.status_code == 401
    assert models_invalid.status_code == 401
    assert ok.status_code == 200
    assert ok.json()["choices"][0]["message"]["content"] == "authorized reply"
    assert models_ok.status_code == 200


def test_stream_requires_auth_before_starting(monkeypatch):
    _enable_auth(monkeypatch)

    with TestClient(app) as client:
        response = client.post(
            "/v1/chat/completions",
            json={
                "messages": [{"role": "user", "content": "hi"}],
                "stream": True,
            },
        )

    assert response.status_code == 401
    assert not response.headers["content-type"].startswith("text/event-stream")


def test_explicit_forbidden_agent_and_models_are_filtered(monkeypatch, tmp_path):
    policy_file = _write_policy(
        tmp_path / "security.yaml",
        """
default: deny
authenticated:
  agents: ["general_assistant"]
  tools: ["*"]
""",
    )
    _enable_auth(monkeypatch, policy_file=policy_file)

    async def create(**kwargs):
        return _completion_response("ok")

    with (
        patch("app.main.make_client", return_value=_fake_client(create)),
        patch("app.agents.generic.resolve_prompt", return_value="test prompt"),
    ):
        with TestClient(app) as client:
            forbidden = client.post(
                "/v1/chat/completions",
                headers={"Authorization": "Bearer test-token"},
                json={
                    "model": "infrastructure_expert",
                    "messages": [{"role": "user", "content": "hi"}],
                },
            )
            allowed = client.post(
                "/v1/chat/completions",
                headers={"Authorization": "Bearer test-token"},
                json={
                    "model": "general_assistant",
                    "messages": [{"role": "user", "content": "hi"}],
                },
            )
            filtered = client.get(
                "/v1/models", headers={"Authorization": "Bearer test-token"}
            )

    assert forbidden.status_code == 403
    assert forbidden.json() == {"error": "forbidden"}
    assert allowed.status_code == 200
    assert [m["id"] for m in filtered.json()["data"]] == [
        "brass",
        "general_assistant",
    ]


def test_no_authorized_agents_returns_403(monkeypatch, tmp_path):
    policy_file = _write_policy(
        tmp_path / "security.yaml",
        """
default: deny
authenticated:
  agents: []
  tools: ["*"]
""",
    )
    _enable_auth(monkeypatch, policy_file=policy_file)

    with TestClient(app) as client:
        response = client.post(
            "/v1/chat/completions",
            headers={"Authorization": "Bearer test-token"},
            json={"messages": [{"role": "user", "content": "hi"}]},
        )
        models = client.get("/v1/models", headers={"Authorization": "Bearer test-token"})

    assert response.status_code == 403
    assert response.json() == {"error": "no authorized agents"}
    assert models.json()["data"] == []


def test_trusted_forwarded_headers_are_accepted(monkeypatch):
    _enable_auth(
        monkeypatch,
        tokens="openwebui:test-token",
        forwarded_clients="openwebui",
    )

    async def create(**kwargs):
        return _completion_response("ok")

    with (
        patch("app.main.make_client", return_value=_fake_client(create)),
        patch("app.agents.generic.resolve_prompt", return_value="test prompt"),
    ):
        with TestClient(app) as client:
            response = client.post(
                "/v1/chat/completions",
                headers={
                    "Authorization": "Bearer test-token",
                    "X-OpenWebUI-User-Id": "alice",
                    "X-OpenWebUI-User-Role": "user",
                },
                json={"messages": [{"role": "user", "content": "hi"}]},
            )

    assert response.status_code == 200


def test_auth_failure_is_audited_without_token(caplog, monkeypatch):
    _enable_auth(monkeypatch)

    with caplog.at_level(logging.INFO, logger="brass.audit"):
        with TestClient(app) as client:
            response = client.post(
                "/v1/chat/completions",
                headers={"Authorization": "Bearer TOP_SECRET"},
                json={"messages": [{"role": "user", "content": "hi"}]},
            )

    assert response.status_code == 401
    messages = [
        record.getMessage()
        for record in caplog.records
        if record.name == "brass.audit"
    ]
    [message] = messages
    assert "TOP_SECRET" not in message
    payload = json.loads(message.removeprefix("audit "))
    assert payload["event"] == "auth_failure"
    assert payload["outcome"] == "denied"
    assert payload["path"] == "/v1/chat/completions"


def test_thread_id_is_scoped_by_actor_and_identity_comes_from_config(monkeypatch):
    _enable_auth(
        monkeypatch,
        tokens="openwebui:test-token",
        forwarded_clients="openwebui",
    )
    captured: list[tuple[dict, dict]] = []

    class RecordingGraph:
        async def ainvoke(self, state, config):
            captured.append((state, config))
            return {
                "agent_id": "general_assistant",
                "final": "ok",
                "status": "ok",
                "route": {"agent_id": "general_assistant"},
                "agent_results": [{}],
                "citations": [],
            }

    with TestClient(app) as client:
        app.state.graph = RecordingGraph()
        for user_id in ("alice", "bob"):
            response = client.post(
                "/v1/chat/completions",
                headers={
                    "Authorization": "Bearer test-token",
                    "X-OpenWebUI-User-Id": user_id,
                },
                json={
                    "conversation_id": "shared-conv",
                    "messages": [{"role": "user", "content": "hi"}],
                },
            )
            assert response.status_code == 200

    first_state, first_config = captured[0]
    second_state, second_config = captured[1]
    assert "user" not in first_state
    assert "user" not in second_state
    assert first_config["configurable"]["user"]["user_id"] == "alice"
    assert second_config["configurable"]["user"]["user_id"] == "bob"
    assert (
        first_config["configurable"]["thread_id"]
        != second_config["configurable"]["thread_id"]
    )


def test_stream_graph_forbidden_returns_403_before_sse(monkeypatch):
    _enable_auth(monkeypatch)

    class ForbiddenGraph:
        async def astream(self, state, config, stream_mode):
            if False:
                yield {}

        async def aget_state(self, config):
            return SimpleNamespace(
                values={
                    "status": "forbidden",
                    "agent_id": None,
                    "route": {"agent_id": None, "reason": "forbidden"},
                    "citations": [],
                }
            )

    with TestClient(app) as client:
        app.state.graph = ForbiddenGraph()
        response = client.post(
            "/v1/chat/completions",
            headers={"Authorization": "Bearer test-token"},
            json={
                "messages": [{"role": "user", "content": "hi"}],
                "stream": True,
            },
        )

    assert response.status_code == 403
    assert response.json() == {"error": "forbidden"}
    assert not response.headers["content-type"].startswith("text/event-stream")
