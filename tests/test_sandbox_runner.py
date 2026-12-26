import threading
from http.server import ThreadingHTTPServer
from pathlib import Path

import httpx
import pytest

from app import sandbox_runner
from app.services import kubernetes_sandbox
from app.services.kubernetes_sandbox import (
    KubernetesSandboxSession,
    build_pod_manifest,
)
from app.services.sandbox import (
    SandboxConfig,
    SandboxError,
    SandboxManager,
    SandboxProfile,
)


def _configure(monkeypatch, root: Path):
    monkeypatch.setenv("SANDBOX_WORKDIR", str(root))
    monkeypatch.setenv("BRASS_SANDBOX_TOKEN", "secret-token")
    monkeypatch.setenv("SANDBOX_MAX_OUTPUT_CHARS", "200")
    monkeypatch.setenv("SANDBOX_MAX_FILE_CHARS", "1000")
    monkeypatch.setenv("SANDBOX_MAX_PATCH_CHARS", "2000")
    monkeypatch.setenv("SANDBOX_TIMEOUT_SECONDS", "2")


def test_runner_file_exec_grep_patch_and_confinement(tmp_path, monkeypatch):
    _configure(monkeypatch, tmp_path)
    sandbox_runner.write_file("src/app.py", "print('hi')\n")
    assert "print('hi')" in sandbox_runner.read_file("src/app.py")
    assert sandbox_runner.read_text("src/app.py") == "print('hi')\n"
    assert "src/" in sandbox_runner.list_dir(".")
    assert "print" in sandbox_runner.grep("print", path="src")
    result = sandbox_runner.exec_command("printf hello")
    assert result["exit_code"] == 0 and result["stdout"] == "hello"
    patch = (
        "--- a/src/app.py\n"
        "+++ b/src/app.py\n"
        "@@ -1 +1 @@\n"
        "-print('hi')\n"
        "+print('bye')\n"
    )
    applied = sandbox_runner.apply_patch(patch)
    assert applied["exit_code"] == 0
    assert "print('bye')" in sandbox_runner.read_file("src/app.py")
    with pytest.raises(sandbox_runner.RunnerError):
        sandbox_runner.read_file("../outside.txt")
    with pytest.raises(sandbox_runner.RunnerError):
        sandbox_runner.write_file("/etc/passwd", "no")


def test_runner_timeout_and_git_patch(tmp_path, monkeypatch):
    _configure(monkeypatch, tmp_path)
    timed = sandbox_runner.exec_command("sleep 5", timeout_seconds=1)
    assert timed["timed_out"] is True
    init = sandbox_runner.exec_command(
        "git init -q && git config user.email t@example.com && git config user.name T"
    )
    assert init["exit_code"] == 0
    sandbox_runner.write_file("README.md", "one\n")
    assert sandbox_runner.exec_command("git add -A && git commit -qm init")["exit_code"] == 0
    sandbox_runner.write_file("README.md", "two\n")
    patch = sandbox_runner.extract_patch()
    assert "-one" in patch and "+two" in patch


def test_runner_redacts_configured_secret_env(tmp_path, monkeypatch):
    _configure(monkeypatch, tmp_path)
    token = "ghp_verysecretvalue12345"
    monkeypatch.setenv("GH_TOKEN", token)
    monkeypatch.setenv("SANDBOX_REDACT_ENV", "GH_TOKEN")

    result = sandbox_runner.exec_command('printf "%s" "$GH_TOKEN"')
    assert result["stdout"] == "[redacted]"

    sandbox_runner.write_file("note.txt", f"token={token}\n")
    assert token not in sandbox_runner.read_file("note.txt")
    assert "[redacted]" in sandbox_runner.read_file("note.txt")
    assert token not in sandbox_runner.grep("token", path="note.txt")

    monkeypatch.setenv("SANDBOX_MAX_OUTPUT_CHARS", "10")
    partial = sandbox_runner.exec_command('printf "123456789%s" "$GH_TOKEN"')
    assert "ghp_" not in partial["stdout"]
    assert "ghp_" not in partial["stderr"]

    multiline = "line-one-secret\nline-two-secret"
    monkeypatch.setenv("MULTI_SECRET", multiline)
    monkeypatch.setenv("SANDBOX_REDACT_ENV", "GH_TOKEN,MULTI_SECRET")
    sandbox_runner.write_file("multi.txt", f"before\n{multiline}\nafter\n")
    content = sandbox_runner.read_file("multi.txt")
    assert "line-one-secret" not in content
    assert "line-two-secret" not in content
    assert "[redacted]" in content
    assert sandbox_runner.grep("secret", path="multi.txt") == "(no matches)"

    sandbox_runner.write_file(token, "x")
    assert token not in sandbox_runner.list_dir(".")
    assert token not in sandbox_runner.write_file(token, "x")


def test_runner_http_auth_and_endpoints(tmp_path, monkeypatch):
    _configure(monkeypatch, tmp_path)
    server = ThreadingHTTPServer(("127.0.0.1", 0), sandbox_runner.SandboxRequestHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        with httpx.Client(base_url=base, timeout=5) as client:
            assert client.get("/health").status_code == 401
            headers = {"Authorization": "Bearer secret-token"}
            assert client.get("/health", headers=headers).json() == {"status": "ok"}
            response = client.post(
                "/write_file",
                headers=headers,
                json={"path": "a.txt", "content": "hello"},
            )
            assert response.status_code == 200
            response = client.post(
                "/read_file", headers=headers, json={"path": "a.txt"}
            )
            assert "hello" in response.json()["content"]
            response = client.post(
                "/read_text", headers=headers, json={"path": "a.txt"}
            )
            assert response.json()["content"] == "hello"
            assert client.post(
                "/read_text", json={"path": "a.txt"}
            ).status_code == 401
            assert client.post(
                "/read_text", headers=headers, json={"path": "../escape"}
            ).status_code == 400
            assert client.post(
                "/read_text",
                headers=headers,
                json={"path": "a.txt", "max_chars": 1},
            ).status_code == 400
            response = client.post(
                "/exec", headers=headers, json={"command": "printf ok"}
            )
            assert response.json()["stdout"] == "ok"
            response = client.post(
                "/read_file", headers=headers, json={"path": "../escape"}
            )
            assert response.status_code == 400
    finally:
        server.shutdown()
        server.server_close()


def test_sandbox_config_overrides_and_validation():
    config = SandboxConfig().with_overrides(
        backend="kubernetes",
        namespace="sandboxes",
        image="ghcr.io/example/sandbox@sha256:abc",
        runner_port=9090,
        startup_timeout_seconds=15,
    )
    assert config.backend == "kubernetes"
    assert config.namespace == "sandboxes"
    assert config.runner_port == 9090
    assert config.startup_timeout_seconds == 15
    assert all(
        profile.image == "ghcr.io/example/sandbox@sha256:abc"
        for profile in config.profiles.values()
    )
    with pytest.raises(ValueError):
        SandboxConfig().with_overrides(backend="invalid")


def test_sandbox_secret_env_validation_and_config():
    config = SandboxConfig.load(
        Path(__file__).resolve().parents[1] / "config" / "sandbox.yaml"
    )
    profile = config.profile("github-dev")
    assert profile.network is True
    assert profile.secret_env["GH_TOKEN"].secret == "brass-sandbox-github"
    assert profile.secret_env["GH_TOKEN"].key == "developer-token"
    assert config.profile("github-review").secret_env["GH_TOKEN"].key == "reviewer-token"

    with pytest.raises(ValueError, match="allowed_secrets"):
        SandboxConfig(
            allowed_secrets=[],
            profiles={
                "p": {
                    "network": True,
                    "secret_env": {"GH_TOKEN": {"secret": "s", "key": "k"}},
                }
            },
        )
    with pytest.raises(ValueError, match="network"):
        SandboxConfig(
            allowed_secrets=["s"],
            profiles={
                "p": {
                    "network": False,
                    "secret_env": {"GH_TOKEN": {"secret": "s", "key": "k"}},
                }
            },
        )
    with pytest.raises(ValueError, match="both env and secret_env"):
        SandboxConfig(
            allowed_secrets=["s"],
            profiles={
                "p": {
                    "network": True,
                    "env": {"GH_TOKEN": "plain"},
                    "secret_env": {"GH_TOKEN": {"secret": "s", "key": "k"}},
                }
            },
        )
    with pytest.raises(ValueError, match="invalid secret env var"):
        SandboxProfile(
            network=True,
            secret_env={"bad-name": {"secret": "s", "key": "k"}},
        )
    with pytest.raises(ValueError, match="reserved"):
        SandboxProfile(
            network=True,
            secret_env={"SANDBOX_FOO": {"secret": "s", "key": "k"}},
        )
    with pytest.raises(ValueError, match="Kubernetes Secret name"):
        SandboxProfile(
            network=True,
            secret_env={"GH_TOKEN": {"secret": "Bad_Name", "key": "k"}},
        )
    for bad_name in ("a..b", "-bad", "bad-", "x" * 64):
        with pytest.raises(ValueError, match="Kubernetes Secret name"):
            SandboxProfile(
                network=True,
                secret_env={"GH_TOKEN": {"secret": bad_name, "key": "k"}},
            )
        with pytest.raises(ValueError, match="allowed secret"):
            SandboxConfig(allowed_secrets=[bad_name])
    with pytest.raises(ValueError, match="reserved env var"):
        SandboxProfile(env={"SANDBOX_REDACT_ENV": "GH_TOKEN"})
    with pytest.raises(ValueError, match="reserved env var"):
        SandboxProfile(env={"BRASS_SANDBOX_TOKEN": "x"})


async def test_sandbox_secret_env_requires_kubernetes_backend():
    config = SandboxConfig(
        backend="local",
        allow_local_backend=True,
        allowed_secrets=["brass-sandbox-github"],
        profiles={
            "github-dev": {
                "network": True,
                "secret_env": {
                    "GH_TOKEN": {"secret": "brass-sandbox-github", "key": "developer-token"}
                },
            }
        },
    )
    with pytest.raises(SandboxError, match="kubernetes"):
        await SandboxManager(config).open("github-dev")


def test_pod_manifest_secret_refs_and_no_secret_values():
    config = SandboxConfig(
        namespace="brass-sandboxes",
        allowed_secrets=["brass-sandbox-github"],
    )
    profile = SandboxProfile(
        network=True,
        secret_env={
            "GH_TOKEN": {"secret": "brass-sandbox-github", "key": "developer-token"},
            "GITHUB_TOKEN": {"secret": "brass-sandbox-github", "key": "developer-token"},
        },
    )
    manifest = build_pod_manifest(
        session_id="secrets", profile=profile, token="tok", config=config
    )
    container = manifest["spec"]["containers"][0]
    env = {item["name"]: item for item in container["env"]}
    assert env["GH_TOKEN"]["valueFrom"]["secretKeyRef"] == {
        "name": "brass-sandbox-github",
        "key": "developer-token",
        "optional": False,
    }
    assert "value" not in env["GH_TOKEN"]
    assert env["SANDBOX_REDACT_ENV"]["value"] == "GH_TOKEN,GITHUB_TOKEN"
    assert "secret-token-value" not in str(manifest)


def test_pod_manifest_security_and_workspace():
    config = SandboxConfig(namespace="brass-sandboxes", runner_port=8080)
    profile = SandboxProfile(
        image="ghcr.io/rykhalskyi/brass-sandbox:sha-x@sha256:y",
        network=True,
        session_timeout_seconds=600,
    )
    manifest = build_pod_manifest(
        session_id="abc123", profile=profile, token="tok", config=config
    )
    assert manifest["metadata"]["name"] == "brass-sbx-abc123"
    assert manifest["metadata"]["namespace"] == "brass-sandboxes"
    assert manifest["metadata"]["labels"]["brass-network"] == "enabled"
    spec = manifest["spec"]
    assert spec["restartPolicy"] == "Never"
    assert spec["activeDeadlineSeconds"] == 600
    assert spec["automountServiceAccountToken"] is False
    container = spec["containers"][0]
    assert container["command"] == ["python", "/sandbox_runner.py"]
    assert container["securityContext"]["readOnlyRootFilesystem"] is True
    assert container["securityContext"]["allowPrivilegeEscalation"] is False
    env = {item["name"]: item["value"] for item in container["env"]}
    assert env["BRASS_SANDBOX_TOKEN"] == "tok"
    assert env["SANDBOX_WORKDIR"] == "/workspace"
    mounts = {item["name"]: item["mountPath"] for item in container["volumeMounts"]}
    assert mounts == {"workspace": "/workspace", "tmp": "/tmp"}


async def test_kubernetes_session_uses_runner_http_and_deletes_pod(tmp_path, monkeypatch):
    (tmp_path / "token").write_text("sa-token")
    (tmp_path / "ca.crt").write_text("dummy-ca")
    monkeypatch.setattr(kubernetes_sandbox, "_SA_DIR", tmp_path)
    monkeypatch.setenv("KUBERNETES_SERVICE_HOST", "10.0.0.1")
    monkeypatch.setenv("KUBERNETES_SERVICE_PORT", "6443")
    calls: dict[str, list] = {"api": [], "runner": [], "deleted": []}

    def api_handler(request: httpx.Request) -> httpx.Response:
        calls["api"].append(
            (request.method, request.url.path, request.headers.get("authorization"))
        )
        if request.method == "POST" and request.url.path.endswith("/pods"):
            return httpx.Response(201, json={"metadata": {"name": "x"}})
        if request.method == "POST" and request.url.path.endswith("/networkpolicies"):
            return httpx.Response(201, json={"metadata": {"name": "np"}})
        if request.method == "GET" and "/pods/" in request.url.path:
            return httpx.Response(
                200,
                json={"status": {"phase": "Running", "podIP": "10.2.0.7"}},
            )
        if request.method == "DELETE":
            calls["deleted"].append(request.url.path)
            return httpx.Response(200, json={})
        return httpx.Response(404, json={})

    token_holder = {"runner_token": None}

    def runner_handler(request: httpx.Request) -> httpx.Response:
        calls["runner"].append((request.method, request.url.path))
        header = request.headers.get("authorization")
        token_holder["runner_token"] = header
        if request.url.path == "/health":
            return httpx.Response(200, json={"status": "ok"})
        if request.url.path == "/exec":
            return httpx.Response(
                200,
                json={
                    "exit_code": 0,
                    "stdout": "ok",
                    "stderr": "",
                    "timed_out": False,
                    "truncated": False,
                    "duration_ms": 1.0,
                },
            )
        if request.url.path == "/read_file":
            return httpx.Response(200, json={"content": "1: hello"})
        if request.url.path == "/write_file":
            return httpx.Response(200, json={"message": "wrote"})
        if request.url.path == "/extract_patch":
            return httpx.Response(200, json={"patch": "diff"})
        return httpx.Response(200, json={"output": "ok", "exit_code": 0})

    config = SandboxConfig(
        backend="kubernetes",
        namespace="brass-sandboxes",
        runner_port=8080,
        startup_timeout_seconds=5,
    )
    session = KubernetesSandboxSession(
        profile_name="default",
        profile=config.profile("default"),
        config=config,
        api_transport=httpx.MockTransport(api_handler),
        runner_transport=httpx.MockTransport(runner_handler),
    )
    await session.start()
    assert session._token in (token_holder["runner_token"] or "")
    result = await session.exec("echo ok")
    assert result.exit_code == 0 and result.stdout == "ok"
    assert "hello" in await session.read_file("a.txt")
    assert await session.write_file("a.txt", "hello") == "wrote"
    assert await session.extract_patch() == "diff"
    assert calls["deleted"] == []
    assert any(
        path.endswith("/networkpolicies") for _, path, _ in calls["api"]
    )
    await session.stop()
    assert calls["deleted"]
    assert any("/networkpolicies/" in path for path in calls["deleted"])
    assert any(call[2] == "Bearer sa-token" for call in calls["api"])
    assert any(
        call[1].startswith("/api/v1/namespaces/brass-sandboxes/pods")
        for call in calls["api"]
    )


def test_kubernetes_api_requires_ca(tmp_path, monkeypatch):
    (tmp_path / "token").write_text("sa-token")
    monkeypatch.setattr(kubernetes_sandbox, "_SA_DIR", tmp_path)
    monkeypatch.setenv("KUBERNETES_SERVICE_HOST", "10.0.0.1")
    with pytest.raises(SandboxError) as exc:
        kubernetes_sandbox.KubernetesApi()
    assert "CA certificate" in str(exc.value)


async def test_kubernetes_start_cancel_cleans_up_pod(tmp_path, monkeypatch):
    (tmp_path / "token").write_text("sa-token")
    (tmp_path / "ca.crt").write_text("dummy-ca")
    monkeypatch.setattr(kubernetes_sandbox, "_SA_DIR", tmp_path)
    monkeypatch.setenv("KUBERNETES_SERVICE_HOST", "10.0.0.1")
    monkeypatch.setenv("KUBERNETES_SERVICE_PORT", "6443")
    deleted: list[str] = []

    def api_handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            return httpx.Response(201, json={})
        if request.method == "DELETE":
            deleted.append(request.url.path)
            return httpx.Response(200, json={})
        return httpx.Response(404, json={})

    config = SandboxConfig(
        backend="kubernetes",
        namespace="brass-sandboxes",
        runner_port=8080,
        startup_timeout_seconds=5,
    )
    session = KubernetesSandboxSession(
        profile_name="default",
        profile=config.profile("default"),
        config=config,
        api_transport=httpx.MockTransport(api_handler),
        runner_transport=httpx.MockTransport(
            lambda request: httpx.Response(200, json={})
        ),
    )

    async def cancel_wait():
        raise __import__("asyncio").CancelledError

    session._wait_for_pod = cancel_wait  # type: ignore[method-assign]
    with pytest.raises(__import__("asyncio").CancelledError):
        await session.start()
    assert deleted


async def test_kubernetes_stop_is_exception_isolated(tmp_path, monkeypatch):
    (tmp_path / "token").write_text("sa-token")
    (tmp_path / "ca.crt").write_text("dummy-ca")
    monkeypatch.setattr(kubernetes_sandbox, "_SA_DIR", tmp_path)
    monkeypatch.setenv("KUBERNETES_SERVICE_HOST", "10.0.0.1")
    monkeypatch.setenv("KUBERNETES_SERVICE_PORT", "6443")
    deleted: list[str] = []

    def api_handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            return httpx.Response(201, json={})
        if request.method == "DELETE":
            deleted.append(request.url.path)
            return httpx.Response(200, json={})
        return httpx.Response(404, json={})

    config = SandboxConfig(
        backend="kubernetes",
        namespace="brass-sandboxes",
        runner_port=8080,
        startup_timeout_seconds=5,
    )
    session = KubernetesSandboxSession(
        profile_name="default",
        profile=config.profile("default"),
        config=config,
        api_transport=httpx.MockTransport(api_handler),
        runner_transport=httpx.MockTransport(
            lambda request: httpx.Response(200, json={})
        ),
    )

    class BrokenHTTP:
        async def aclose(self):
            raise RuntimeError("close failed")

    session._api = kubernetes_sandbox.KubernetesApi(
        transport=httpx.MockTransport(api_handler)
    )
    session._http = BrokenHTTP()  # type: ignore[assignment]
    session._created = True
    session._policy_created = True
    await session.stop()
    assert any(path.endswith("/pods/brass-sbx-" + session.id) for path in deleted)
    assert any("/networkpolicies/" in path for path in deleted)


def test_runner_edit_file_tolerant_and_diagnostics(tmp_path, monkeypatch):
    _configure(monkeypatch, tmp_path)
    monkeypatch.setenv("SANDBOX_MAX_FILE_CHARS", "5000")
    pascal_src = (
        "function CheckSpaceShipCollision: Boolean;\n"
        "begin\n"
        "  for i:=0 to High(invader_projectiles) do\n"
        "    if (invader_projectiles[i].Coord.X >= spaceShip.Coord.X) and \n"
        "       (invader_projectiles[i].Coord.X <= spaceShip.Coord.X + 20) and\n"
        "       (invader_projectiles[i].Coord.Y >= spaceShip.Coord.Y) then\n"
        "         begin\n"
        "           CheckSpaceShipCollision := true;\n"
        "         end;\n"
        "end;\n"
    )
    sandbox_runner.write_file("repo/space-invaders.pas", pascal_src)

    # Trailing space dropped + line numbers accidentally copied + unindented
    result = sandbox_runner.edit_file(
        "repo/space-invaders.pas",
        "3: for i:=0 to High(invader_projectiles) do\n"
        "4: if (invader_projectiles[i].Coord.X >= spaceShip.Coord.X) and\n"
        "5: (invader_projectiles[i].Coord.X <= spaceShip.Coord.X + 20) and\n"
        "6: (invader_projectiles[i].Coord.Y >= spaceShip.Coord.Y) then",
        "3: for i:=0 to High(invader_projectiles) do\n"
        "4: if (invader_projectiles[i].Coord.X >= spaceShip.Coord.X) and\n"
        "5: (invader_projectiles[i].Coord.X <= spaceShip.Coord.X + 20) and\n"
        "6: (invader_projectiles[i].Coord.Y >= spaceShip.Coord.Y - 10) then",
        start_line=3,
        end_line=6,
    )
    assert "Edited repo/space-invaders.pas" in result
    updated = sandbox_runner.read_text("repo/space-invaders.pas")
    assert "  for i:=0 to High(invader_projectiles) do" in updated
    assert "spaceShip.Coord.Y - 10) then" in updated

    # Missing match surfaces current lines for retry
    with pytest.raises(sandbox_runner.RunnerError) as exc_info:
        sandbox_runner.edit_file(
            "repo/space-invaders.pas",
            "does_not_exist",
            "x",
            start_line=3,
            end_line=6,
        )
    assert "Current lines:" in str(exc_info.value)
    assert "CheckSpaceShipCollision" in str(exc_info.value)

    # Ambiguous match asks for line range or more context
    sandbox_runner.write_file("repo/dup.txt", "item = 1\nkeep\nitem = 1\n")
    with pytest.raises(sandbox_runner.RunnerError) as dup_exc:
        sandbox_runner.edit_file("repo/dup.txt", "item = 1", "item = 2")
    assert "matched 2 locations" in str(dup_exc.value)
    sandbox_runner.edit_file(
        "repo/dup.txt", "item = 1", "item = 2", start_line=3, end_line=3
    )
    assert sandbox_runner.read_text("repo/dup.txt") == "item = 1\nkeep\nitem = 2\n"


def test_runner_apply_patch_tolerant_fallback_and_http_edit(tmp_path, monkeypatch):
    _configure(monkeypatch, tmp_path)
    monkeypatch.setenv("SANDBOX_MAX_FILE_CHARS", "5000")
    sandbox_runner.write_file(
        "repo/space-invaders.pas",
        "begin\n"
        "  for i:=0 to High(invader_projectiles) do\n"
        "    if (invader_projectiles[i].Coord.X >= spaceShip.Coord.X) and \n"
        "       (invader_projectiles[i].Coord.X <= spaceShip.Coord.X + 20) and\n"
        "       (invader_projectiles[i].Coord.Y >= spaceShip.Coord.Y) then\n"
        "         begin\n"
        "           CheckSpaceShipCollision := true;\n"
        "         end;\n"
        "end;\n",
    )
    # Patch omits trailing space on line 3 and has 0 trailing context lines
    patch = (
        "--- a/repo/space-invaders.pas\n"
        "+++ b/repo/space-invaders.pas\n"
        "@@ -2,4 +2,4 @@\n"
        "   for i:=0 to High(invader_projectiles) do\n"
        "     if (invader_projectiles[i].Coord.X >= spaceShip.Coord.X) and\n"
        "        (invader_projectiles[i].Coord.X <= spaceShip.Coord.X + 20) and\n"
        "-       (invader_projectiles[i].Coord.Y >= spaceShip.Coord.Y) then\n"
        "+       (invader_projectiles[i].Coord.Y >= spaceShip.Coord.Y - 10) then\n"
    )
    applied = sandbox_runner.apply_patch(patch)
    assert applied["exit_code"] == 0
    assert "spaceShip.Coord.Y - 10) then" in sandbox_runner.read_text(
        "repo/space-invaders.pas"
    )

    bad_patch = (
        "--- a/repo/space-invaders.pas\n"
        "+++ b/repo/space-invaders.pas\n"
        "@@ -2,1 +2,1 @@\n"
        "-missing_line\n"
        "+other_line\n"
    )
    failed = sandbox_runner.apply_patch(bad_patch)
    assert failed["exit_code"] != 0
    assert "Current lines:" in failed["stderr"]

    server = ThreadingHTTPServer(("127.0.0.1", 0), sandbox_runner.SandboxRequestHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        with httpx.Client(base_url=base, timeout=5) as client:
            headers = {"Authorization": "Bearer secret-token"}
            resp = client.post(
                "/edit_file",
                headers=headers,
                json={
                    "path": "repo/space-invaders.pas",
                    "old_text": "CheckSpaceShipCollision := true;",
                    "new_text": "CheckSpaceShipCollision := false;",
                },
            )
            assert resp.status_code == 200
            assert "Edited repo/space-invaders.pas" in resp.json()["message"]
    finally:
        server.shutdown()
        server.server_close()
