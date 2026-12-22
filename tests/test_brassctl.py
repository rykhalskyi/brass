import io
import json
import stat
from pathlib import Path
from typing import Any

import httpx
from fastapi.testclient import TestClient

from app.brassctl import commands as commands_mod
from app.brassctl import config as config_mod
from app.brassctl.cli import main
from app.brassctl.client import BrassClient
from app.main import app as brass_app
from app.security.policy import SecurityPolicy
from tests.test_admin_write import _configure_postgres_app, _seed_store

REPO_CONFIG_DIR = Path(__file__).resolve().parent.parent / "config"


def _write(path: Path, text: str) -> Path:
    path.write_text(text, encoding="utf-8")
    return path


def _record(
    kind: str,
    record_id: str,
    *,
    enabled: bool = True,
    version: int = 1,
    spec: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "kind": kind,
        "id": record_id,
        "spec": spec
        if spec is not None
        else {"id": record_id, "name": record_id, "enabled": enabled},
        "enabled": enabled,
        "version": version,
        "source": "api",
        "updated_by": "admin:carol",
        "created_at": "2026-12-18T00:00:00Z",
        "updated_at": "2026-12-18T00:00:00Z",
    }


def _set_clean_env(monkeypatch, tmp_path: Path) -> Path:
    config_path = tmp_path / "brassctl" / "config.toml"
    monkeypatch.setenv("BRASSCTL_CONFIG", str(config_path))
    monkeypatch.delenv("BRASS_API_URL", raising=False)
    monkeypatch.delenv("BRASS_ADMIN_TOKEN", raising=False)
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    return config_path


def test_offline_validation_local_and_config_dir(tmp_path, monkeypatch, capsys):
    _set_clean_env(monkeypatch, tmp_path)

    agent_good = _write(
        tmp_path / "agent.yaml",
        """
id: cli-test-agent
kind: generic
name: CLI Test Agent
enabled: true
resources:
  mcp: [ragatool]
  skills: [k8s-triage]
  sandbox: default
""",
    )
    assert (
        main(
            ["agents", "validate", "-f", str(agent_good), "--config-dir", str(REPO_CONFIG_DIR)]
        )
        == 0
    )
    assert "valid: agent cli-test-agent" in capsys.readouterr().out

    assert main(["agents", "validate", "-f", str(agent_good), "--output", "json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload == {"valid": True, "items": [{"kind": "agent", "id": "cli-test-agent"}]}

    agent_bad = _write(
        tmp_path / "agent-bad.yaml",
        """
id: cli-test-bad
name: Bad Agent
resources:
  mcp: [missing-secret-ref]
""",
    )
    assert (
        main(
            ["agents", "validate", "-f", str(agent_bad), "--config-dir", str(REPO_CONFIG_DIR)]
        )
        == 1
    )
    err = capsys.readouterr().err
    assert "validation_failed" in err
    assert "missing-secret-ref" not in err

    workflow_bad = _write(
        tmp_path / "wf-bad.yaml",
        """
id: cli-wf-bad
kind: workflow
nodes:
  - id: step
    kind: agent
    ref: a
  - id: step
    kind: agent
    ref: b
edges:
  - from: step
    to: END
""",
    )
    assert main(["workflows", "validate", "-f", str(workflow_bad)]) == 1
    assert "workflow validation failed" in capsys.readouterr().err

    skill_bad = _write(
        tmp_path / "skill-bad.yaml",
        """
id: cli-skill-bad
name: Bad skill
body: "   "
""",
    )
    assert main(["skills", "validate", "-f", str(skill_bad)]) == 1
    assert "validation_failed" in capsys.readouterr().err

    mcp_bad = _write(
        tmp_path / "mcp-bad.yaml",
        """
id: cli-mcp-bad
name: Bad MCP
transport: stdio
""",
    )
    assert main(["mcp", "validate", "-f", str(mcp_bad)]) == 1
    assert "MCP server validation failed" in capsys.readouterr().err

    invalid_id = _write(
        tmp_path / "agent-id.yaml",
        """
id: "bad id"
name: Bad id
""",
    )
    assert main(["agents", "validate", "-f", str(invalid_id)]) == 1
    assert "id must be a valid slug" in capsys.readouterr().err


def test_offline_validation_accepts_record_view_wrapper(tmp_path, monkeypatch, capsys):
    _set_clean_env(monkeypatch, tmp_path)
    policy_record = _record(
        "security_policy",
        "default",
        spec=SecurityPolicy(default="allow", approval_required=[]).model_dump(mode="json"),
    )
    path = _write(tmp_path / "policy.json", json.dumps(policy_record))
    assert main(["config", "security-policy", "validate", "-f", str(path)]) == 0
    assert "valid: security_policy default" in capsys.readouterr().out


def test_config_credentials_permissions_and_precedence(tmp_path, monkeypatch, capsys):
    config_path = _set_clean_env(monkeypatch, tmp_path)
    monkeypatch.setattr(config_mod, "keyring_lookup", lambda _endpoint: None)
    monkeypatch.setattr(config_mod, "keyring_store", lambda _endpoint, _token: False)
    monkeypatch.setattr(config_mod, "keyring_delete", lambda _endpoint: False)

    assert main(["config", "set-endpoint", "http://localhost:8000/"]) == 0
    assert config_path.exists()
    assert stat.S_IMODE(config_path.stat().st_mode) == 0o600
    assert "api_url" in config_path.read_text()

    monkeypatch.setattr("sys.stdin", io.StringIO("file-token\n"))
    assert main(["config", "login", "--token-stdin"]) == 0
    out = capsys.readouterr().out
    assert "token source: file" in out
    assert "file-token" not in out
    assert "token = \"file-token\"" in config_path.read_text()
    assert stat.S_IMODE(config_path.stat().st_mode) == 0o600

    assert main(["config", "show", "--output", "json"]) == 0
    shown = json.loads(capsys.readouterr().out)
    assert shown["endpoint"] == "http://localhost:8000"
    assert shown["token_source"] == "file"
    assert "file-token" not in json.dumps(shown)

    endpoint = config_mod.resolve_endpoint(None)
    token, source = config_mod.resolve_token(endpoint)
    assert (token, source) == ("file-token", "file")

    monkeypatch.setenv("BRASS_ADMIN_TOKEN", "env-token")
    token, source = config_mod.resolve_token(endpoint)
    assert (token, source) == ("env-token", "env")

    monkeypatch.setenv("MY_TOKEN", "explicit-env-token")
    token, source = config_mod.resolve_token(endpoint, "MY_TOKEN")
    assert (token, source) == ("explicit-env-token", "env")
    try:
        config_mod.resolve_token(endpoint, "MISSING_TOKEN")
    except config_mod.ConfigError:
        pass
    else:
        raise AssertionError("missing token env should fail")
    monkeypatch.delenv("BRASS_ADMIN_TOKEN")
    monkeypatch.delenv("MY_TOKEN")

    # Keyring takes precedence over config-file token and removes the file token.
    monkeypatch.setattr(config_mod, "keyring_lookup", lambda _endpoint: "keyring-token")
    monkeypatch.setattr(config_mod, "keyring_store", lambda _endpoint, _token: True)
    monkeypatch.setattr(config_mod, "keyring_delete", lambda _endpoint: True)
    assert config_mod.resolve_token(endpoint) == ("keyring-token", "keyring")
    monkeypatch.setattr("sys.stdin", io.StringIO("new-keyring-token\n"))
    assert main(["config", "login", "--token-stdin"]) == 0
    assert "token source: keyring" in capsys.readouterr().out
    assert "token" not in config_mod.load_config()

    assert main(["config", "logout", "--output", "json"]) == 0
    logout_payload = json.loads(capsys.readouterr().out)
    assert logout_payload["removed"] is True


def _use_mock_client(monkeypatch, handler) -> list[httpx.Request]:
    requests: list[httpx.Request] = []

    def _wrapped(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return handler(request)

    transport = httpx.MockTransport(_wrapped)

    def _fake_client(_args: Any) -> BrassClient:
        return BrassClient("http://test", "token", transport=transport)

    monkeypatch.setattr(commands_mod, "_client", _fake_client)
    return requests


def test_client_list_apply_upsert_and_core_commands(tmp_path, monkeypatch, capsys):
    _set_clean_env(monkeypatch, tmp_path)
    new_record = _record("agent", "cli-agent", version=1)
    updated_record = _record("agent", "agent-a", version=3, enabled=False)

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "GET" and path == "/api/agents":
            return httpx.Response(200, json={"kind": "agent", "items": [new_record], "total": 1})
        if request.method == "GET" and path == "/api/agents/cli-agent":
            return httpx.Response(404, json={"error": "not_found", "detail": "record not found"})
        if request.method == "POST" and path == "/api/agents":
            return httpx.Response(201, json=new_record)
        if request.method == "GET" and path == "/api/agents/agent-a":
            return httpx.Response(200, json=updated_record)
        if request.method == "PUT" and path == "/api/agents/agent-a":
            return httpx.Response(200, json=updated_record)
        if request.method == "POST" and path == "/api/agents/agent-a/enable":
            return httpx.Response(200, json={**updated_record, "enabled": True})
        if request.method == "POST" and path == "/api/agents/agent-a/disable":
            return httpx.Response(200, json={**updated_record, "enabled": False})
        if request.method == "DELETE" and path == "/api/agents/agent-a":
            return httpx.Response(200, json={"deleted": True})
        return httpx.Response(404, json={"error": "not_found", "detail": path})

    requests = _use_mock_client(monkeypatch, handler)

    assert main(["agents", "list", "--enabled", "false", "--output", "json"]) == 0
    listed = json.loads(capsys.readouterr().out)
    assert listed["total"] == 1
    assert requests[-1].url.params.get("enabled") == "false"

    agent_file = _write(
        tmp_path / "agent.yaml",
        """
id: cli-agent
name: CLI Agent
resources:
  mcp: []
  skills: []
""",
    )
    assert main(["agents", "apply", "-f", str(agent_file), "--output", "json"]) == 0
    applied = json.loads(capsys.readouterr().out)
    assert applied["id"] == "cli-agent"
    assert [request.method for request in requests[-2:]] == ["GET", "POST"]
    body = json.loads(requests[-1].content)
    assert body["id"] == "cli-agent"
    assert body["name"] == "CLI Agent"

    existing_file = _write(
        tmp_path / "agent-update.yaml",
        """
id: agent-a
name: Agent A updated
resources:
  mcp: []
  skills: []
""",
    )
    assert main(["agents", "apply", "-f", str(existing_file), "--output", "json"]) == 0
    assert json.loads(capsys.readouterr().out)["version"] == 3
    assert [request.method for request in requests[-2:]] == ["GET", "PUT"]
    assert requests[-1].url.path == "/api/agents/agent-a"

    assert main(["agents", "get", "agent-a", "--output", "json"]) == 0
    assert json.loads(capsys.readouterr().out)["id"] == "agent-a"

    assert main(["agents", "enable", "agent-a", "--output", "json"]) == 0
    assert json.loads(capsys.readouterr().out)["enabled"] is True
    assert main(["agents", "disable", "agent-a", "--output", "json"]) == 0
    assert json.loads(capsys.readouterr().out)["enabled"] is False

    monkeypatch.setattr("sys.stdin", io.StringIO(""))
    assert main(["agents", "delete", "agent-a"]) == 1
    assert "without --yes" in capsys.readouterr().err
    assert main(["agents", "delete", "agent-a", "--yes", "--output", "json"]) == 0
    assert json.loads(capsys.readouterr().out) == {"deleted": True}
    assert requests[-1].method == "DELETE"


def test_offline_script_validation_and_workflow_reference(tmp_path, monkeypatch, capsys):
    _set_clean_env(monkeypatch, tmp_path)
    script_good = _write(
        tmp_path / "script.yaml",
        """
id: cli-test-script
name: CLI Test Script
body: |
  echo hello "$1"
""",
    )
    assert (
        main(
            [
                "scripts",
                "validate",
                "-f",
                str(script_good),
                "--config-dir",
                str(REPO_CONFIG_DIR),
            ]
        )
        == 0
    )
    assert "valid: script cli-test-script" in capsys.readouterr().out

    script_bad = _write(
        tmp_path / "script-bad.yaml",
        "id: cli-test-bad\nname: Bad\nbody: '   '\n",
    )
    assert main(["scripts", "validate", "-f", str(script_bad)]) == 1
    assert "validation_failed" in capsys.readouterr().err

    workflow_bad_ref = _write(
        tmp_path / "wf-script-bad.yaml",
        """
id: cli-wf-script-bad
kind: workflow
sandbox: default
nodes:
  - id: run
    kind: script
    ref: missing-script
""",
    )
    assert (
        main(
            [
                "workflows",
                "validate",
                "-f",
                str(workflow_bad_ref),
                "--config-dir",
                str(REPO_CONFIG_DIR),
            ]
        )
        == 1
    )
    assert "validation_failed" in capsys.readouterr().err


def test_client_extended_operational_commands(tmp_path, monkeypatch, capsys):
    _set_clean_env(monkeypatch, tmp_path)
    status_payload = {
        "status": "ok",
        "version": "0.4.5",
        "registry_backend": "postgres",
        "registry_store": True,
        "registry_loaded": True,
        "last_reload_error": None,
        "counts": {"agent": {"total": 1, "enabled": 1}},
    }
    policy = _record(
        "security_policy",
        "default",
        spec={"default": "allow", "approval_required": []},
    )

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "GET" and path == "/api/status":
            return httpx.Response(200, json=status_payload)
        if request.method == "POST" and path == "/api/registry/reload":
            return httpx.Response(200, json={"reloaded": True})
        if request.method == "GET" and path == "/api/registries":
            return httpx.Response(
                200,
                json={
                    "backend": "postgres",
                    "items": [{"kind": "agent", "total": 1, "enabled": 1}],
                },
            )
        if request.method == "GET" and path == "/api/registries/security_policy":
            return httpx.Response(
                200,
                json={"kind": "security_policy", "items": [policy], "total": 1},
            )
        if request.method == "PUT" and path == "/api/config/security-policy":
            return httpx.Response(200, json={**policy, "version": 2})
        if request.method == "GET" and path == "/api/prompts":
            return httpx.Response(200, json={"kind": "prompt", "items": [], "total": 0})
        return httpx.Response(404, json={"error": "not_found", "detail": path})

    _use_mock_client(monkeypatch, handler)
    assert main(["status", "--output", "json"]) == 0
    assert json.loads(capsys.readouterr().out)["version"] == "0.4.5"
    assert main(["reload", "--output", "json"]) == 0
    assert json.loads(capsys.readouterr().out) == {"reloaded": True}
    assert main(["registry", "list", "--output", "json"]) == 0
    assert json.loads(capsys.readouterr().out)["backend"] == "postgres"
    assert main(["config", "security-policy", "get", "--output", "json"]) == 0
    assert json.loads(capsys.readouterr().out)["id"] == "default"
    assert main(["prompts", "list", "--output", "json"]) == 0
    assert json.loads(capsys.readouterr().out)["total"] == 0

    # apply config accepts a raw spec or record-view wrapper; sends spec to API.
    wrapped = _write(tmp_path / "policy.json", json.dumps(policy))
    assert (
        main(["config", "security-policy", "apply", "-f", str(wrapped), "--output", "json"])
        == 0
    )
    applied = json.loads(capsys.readouterr().out)
    assert applied["version"] == 2


def test_client_error_mapping_and_json_envelopes(tmp_path, monkeypatch, capsys):
    _set_clean_env(monkeypatch, tmp_path)
    response_queue: list[httpx.Response] = []

    def handler(_request: httpx.Request) -> httpx.Response:
        return response_queue.pop(0)

    _use_mock_client(monkeypatch, handler)

    cases = [
        (
            httpx.Response(401, json={"error": "invalid admin bearer token"}),
            2,
            "invalid admin bearer token",
        ),
        (
            httpx.Response(403, json={"error": "insufficient admin role"}),
            2,
            "insufficient admin role",
        ),
        (
            httpx.Response(422, json={"error": "validation_failed", "detail": "bad"}),
            1,
            "validation_failed",
        ),
        (
            httpx.Response(
                409,
                json={
                    "error": "reload_failed",
                    "detail": "reload failed",
                    "persisted": False,
                    "applied": False,
                },
            ),
            1,
            "reload_failed",
        ),
        (
            httpx.Response(503, json={"error": "registry_store_unavailable"}),
            3,
            "registry_store_unavailable",
        ),
        (
            httpx.Response(500, json={"error": "internal_error", "detail": "internal error"}),
            3,
            "internal error",
        ),
    ]
    for response, expected_code, expected_text in cases:
        response_queue.append(response)
        code = main(["status", "--output", "json"])
        assert code == expected_code
        captured = capsys.readouterr()
        assert captured.out == ""
        assert expected_text in captured.err
        if response.status_code == 409:
            payload = json.loads(captured.err)
            assert payload["persisted"] is False
            assert payload["applied"] is False

    def _raise_transport(_request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused")

    monkeypatch.setattr(commands_mod, "_client", lambda _args: BrassClient(
        "http://test", "token", transport=httpx.MockTransport(_raise_transport)
    ))
    assert main(["status", "--output", "json"]) == 3
    captured = capsys.readouterr()
    assert captured.out == ""
    assert json.loads(captured.err)["error"] == "transport_error"


def test_usage_errors_exit_one(capsys):
    assert main(["agents", "list", "--bogus"]) == 1
    assert "error:" in capsys.readouterr().err


def test_apply_sandbox_profile_sends_id_in_create_body(tmp_path, monkeypatch, capsys):
    _set_clean_env(monkeypatch, tmp_path)
    profile_payload = {"id": "cli-prof", "image": "sandbox:test", "workdir": "/workspace"}
    profile_record = _record("sandbox_profile", "cli-prof", spec={"image": "sandbox:test"})

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path == "/api/sandbox-profiles/cli-prof":
            return httpx.Response(404, json={"error": "not_found", "detail": "record not found"})
        if request.method == "POST" and request.url.path == "/api/sandbox-profiles":
            return httpx.Response(201, json=profile_record)
        return httpx.Response(404, json={"error": "not_found", "detail": request.url.path})

    requests = _use_mock_client(monkeypatch, handler)
    path = _write(tmp_path / "profile.yaml", json.dumps(profile_payload))
    assert main(["sandbox-profiles", "apply", "-f", str(path), "--output", "json"]) == 0
    assert json.loads(capsys.readouterr().out)["id"] == "cli-prof"
    body = json.loads(requests[-1].content)
    assert body["id"] == "cli-prof"


def test_config_show_cli_endpoint_and_token_env(tmp_path, monkeypatch, capsys):
    _set_clean_env(monkeypatch, tmp_path)
    monkeypatch.setattr(config_mod, "keyring_lookup", lambda _endpoint: None)
    monkeypatch.setenv("MY_TOKEN", "token-value")
    assert (
        main(
            [
                "--endpoint",
                "https://cli.example",
                "--token-env",
                "MY_TOKEN",
                "config",
                "show",
                "--output",
                "json",
            ]
        )
        == 0
    )
    payload = json.loads(capsys.readouterr().out)
    assert payload["endpoint"] == "https://cli.example"
    assert payload["endpoint_source"] == "cli"
    assert payload["token_source"] == "env"
    assert "token-value" not in json.dumps(payload)


def test_invalid_ids_are_rejected_before_http_requests(tmp_path, monkeypatch, capsys):
    _set_clean_env(monkeypatch, tmp_path)

    def handler(_request: httpx.Request) -> httpx.Response:
        raise AssertionError("HTTP request should not be sent for invalid ids")

    requests = _use_mock_client(monkeypatch, handler)
    for action in ("get", "enable", "disable", "delete"):
        argv = ["agents", action, "../other"]
        if action == "delete":
            argv.append("--yes")
        code = main(argv)
        assert code == 1
        assert "id must be a valid slug" in capsys.readouterr().err
    assert requests == []

    client = BrassClient(
        "http://test",
        "token",
        transport=httpx.MockTransport(handler),
    )
    try:
        for call in (
            lambda: client.get_record("/api/agents", "../other"),
            lambda: client.delete_record("/api/agents", "../other"),
        ):
            try:
                call()
            except ValueError:
                pass
            else:
                raise AssertionError("client should reject invalid record ids")
    finally:
        client.close()


def test_wrapper_kind_mismatch_and_snapshot_error_detail(tmp_path, monkeypatch, capsys):
    _set_clean_env(monkeypatch, tmp_path)
    prompt_record = _record(
        "prompt",
        "p1",
        spec={"id": "p1", "name": "P", "body": "hello", "enabled": True},
    )
    wrapped = _write(tmp_path / "prompt.json", json.dumps(prompt_record))
    assert main(["agents", "apply", "-f", str(wrapped)]) == 1
    assert "record kind does not match requested kind" in capsys.readouterr().err

    config_dir = tmp_path / "config"
    (config_dir / "agents").mkdir(parents=True)
    (config_dir / "workflows").mkdir()
    (config_dir / "registries").mkdir()
    (config_dir / "prompts").mkdir()
    (config_dir / "registries" / "mcp.yaml").write_text("servers: [unclosed")
    agent = _write(
        config_dir / "agents" / "a.yaml",
        "id: a\nname: A\nenabled: true\n",
    )
    assert main(["agents", "validate", "-f", str(agent), "--config-dir", str(config_dir)]) == 1
    err = capsys.readouterr().err
    assert "could not load config snapshot:" in err
    assert err.strip() != "error: validation_failed: could not load config snapshot"


def test_brassctl_prompts_and_model_aliases_against_real_app(
    tmp_path, monkeypatch, capsys
):
    _set_clean_env(monkeypatch, tmp_path)
    store = _seed_store()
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

    with TestClient(brass_app) as test_client:
        transport = _TestClientTransport(test_client)
        monkeypatch.setattr(
            commands_mod,
            "_client",
            lambda _args: BrassClient(
                "http://test",
                "admin-token",
                transport=transport,
            ),
        )
        assert main(["prompts", "list", "--output", "json"]) == 0
        prompts = json.loads(capsys.readouterr().out)
        assert {item["id"] for item in prompts["items"]} == {"prompt-a", "prompt-off"}

        assert main(["prompts", "get", "prompt-a", "--output", "json"]) == 0
        assert json.loads(capsys.readouterr().out)["id"] == "prompt-a"

        prompt_file = _write(
            tmp_path / "prompt.yaml",
            """
id: prompt-a
name: Prompt A
body: Updated prompt.
enabled: true
""",
        )
        assert main(["prompts", "apply", "-f", str(prompt_file), "--output", "json"]) == 0
        updated_prompt = json.loads(capsys.readouterr().out)
        assert updated_prompt["version"] == 2
        assert updated_prompt["spec"]["body"] == "Updated prompt."

        assert main(["model-aliases", "list", "--output", "json"]) == 0
        aliases = json.loads(capsys.readouterr().out)
        assert any(item["id"] == "alias-a" for item in aliases["items"])
        assert main(["model-aliases", "get", "alias-a", "--output", "json"]) == 0
        assert json.loads(capsys.readouterr().out)["id"] == "alias-a"

        alias_file = _write(
            tmp_path / "alias.yaml",
            """
id: alias-a
provider: litellm
description: Updated alias
enabled: true
""",
        )
        assert (
            main(["model-aliases", "apply", "-f", str(alias_file), "--output", "json"])
            == 0
        )
        updated_alias = json.loads(capsys.readouterr().out)
        assert updated_alias["version"] == 2
        assert updated_alias["spec"]["description"] == "Updated alias"


def test_client_runs_list_cancel_and_cancel_all(tmp_path, monkeypatch, capsys):
    _set_clean_env(monkeypatch, tmp_path)
    run = {
        "request_id": "req-1",
        "conversation_id": "conv-1",
        "workflow_id": "bug_fix",
        "agent_id": "developer",
        "actor": "user:alice",
        "status": "running",
        "sandbox_id": "sbx-1",
        "approval_id": None,
        "cancel_requested": False,
        "started_at": "2026-12-19T00:00:00Z",
        "updated_at": "2026-12-19T00:00:00Z",
    }
    cancel_payload = {"cancelled": 1, "request_ids": ["req-1"], "skipped": []}

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "GET" and path == "/api/runs":
            return httpx.Response(200, json={"items": [run], "total": 1})
        if request.method == "POST" and path == "/api/runs/req-1/cancel":
            return httpx.Response(200, json=cancel_payload)
        if request.method == "POST" and path == "/api/runs/cancel-all":
            return httpx.Response(200, json=cancel_payload)
        return httpx.Response(404, json={"error": "not_found", "detail": path})

    requests = _use_mock_client(monkeypatch, handler)

    assert (
        main(
            [
                "runs",
                "list",
                "--status",
                "active",
                "--workflow-id",
                "bug_fix",
                "--conversation-id",
                "conv-1",
                "--output",
                "json",
            ]
        )
        == 0
    )
    listed = json.loads(capsys.readouterr().out)
    assert listed["total"] == 1
    assert requests[-1].url.params.get("status") == "active"
    assert requests[-1].url.params.get("workflow_id") == "bug_fix"
    assert requests[-1].url.params.get("conversation_id") == "conv-1"

    assert main(["runs", "list"]) == 0
    table = capsys.readouterr().out
    assert "req-1" in table and "bug_fix" in table and "sbx-1" in table
    assert "conv-1" in table and "approval_id" in table

    assert main(["runs", "cancel", "req-1", "--output", "json"]) == 0
    assert json.loads(capsys.readouterr().out) == cancel_payload
    monkeypatch.setattr("sys.stdin", io.StringIO(""))
    assert main(["runs", "cancel-all"]) == 1
    assert "without --yes" in capsys.readouterr().err
    assert main(["runs", "cancel-all", "--yes", "--output", "json"]) == 0
    assert json.loads(capsys.readouterr().out) == cancel_payload
