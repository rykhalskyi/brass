import asyncio
import json
import logging
import os
import time
from types import SimpleNamespace

import pytest

from app import sandbox_runner
from app.agents.generic import GenericAgent
from app.agents.registry import AgentCard
from app.agents.resolver import ResourceBundle
from app.config import get_settings
from app.orchestration.expressions import ExpressionError, evaluate_condition, render_template
from app.security.context import UserContext
from app.security.policy import Authorizer, SecurityPolicy
from app.services.audit import audit_security_event, audit_tool_call
from app.services.mcp import McpTool
from app.services.sandbox import (
    DockerSandboxBackend,
    LocalSandboxBackend,
    RawExecResult,
    SandboxConfig,
    SandboxError,
    SandboxManager,
    SandboxProfile,
    SandboxSession,
)


def test_expression_scanner_handles_brackets_literals_and_boundaries():
    state = {"key": "v", "a": [3], "true": 1, "$state.x": "literal"}
    assert evaluate_condition("$state['key'] == 'v'", state)
    assert evaluate_condition("$state.a[0] == 3", state)
    assert evaluate_condition("$state.true == 1", state)
    assert not evaluate_condition("'true' == 'True'", state)
    assert evaluate_condition("'$state.x' == '$state.x'", state)
    assert render_template("value=$state['key']", state) == "value=v"
    assert render_template("$state['key']", state) == "v"
    with pytest.raises(ExpressionError):
        evaluate_condition("$statefoo == 1", state)


@pytest.mark.asyncio
async def test_local_sandbox_is_gated_by_default():
    manager = SandboxManager(SandboxConfig())
    with pytest.raises(SandboxError):
        await manager.open()


@pytest.mark.asyncio
async def test_sandbox_grep_skips_symlinks_and_read_file_confines_them(tmp_path):
    outside = tmp_path / "outside.txt"
    outside.write_text("HOST_SECRET\n")
    outside_dir = tmp_path / "outside_dir"
    outside_dir.mkdir()
    (outside_dir / "secret.txt").write_text("HOST_SECRET\n")
    manager = SandboxManager(SandboxConfig(allow_local_backend=True))
    async with manager.session() as sandbox:
        os.symlink(outside, sandbox.workspace / "link.txt")
        os.symlink(outside_dir, sandbox.workspace / "linkdir")
        assert "HOST_SECRET" not in await sandbox.grep("HOST_SECRET")
        with pytest.raises(SandboxError):
            await sandbox.read_file("link.txt")


@pytest.mark.asyncio
async def test_sandbox_streams_capped_output_and_kills_process_group(tmp_path):
    config = SandboxConfig(
        allow_local_backend=True,
        profiles={
            "default": {
                "timeout_seconds": 5,
                "max_output_chars": 20,
                "max_file_chars": 200,
            }
        },
    )
    manager = SandboxManager(config)
    async with manager.session() as sandbox:
        result = await asyncio.wait_for(sandbox.exec("yes"), timeout=3)
        assert result.truncated is True
        assert len(result.stdout) < 200
        (sandbox.workspace / "big.txt").write_text("x" * 10000)
        rendered = await sandbox.read_file("big.txt")
        assert len(rendered) <= 300


def test_runner_grep_skips_symlinks_and_reads_are_bounded(tmp_path, monkeypatch):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_text("SECRET\n")
    os.symlink(outside, workspace / "link.txt")
    monkeypatch.setenv("SANDBOX_WORKDIR", str(workspace))
    monkeypatch.setenv("BRASS_SANDBOX_TOKEN", "token")
    monkeypatch.setenv("SANDBOX_MAX_OUTPUT_CHARS", "20")
    monkeypatch.setenv("SANDBOX_MAX_FILE_CHARS", "200")
    assert "SECRET" not in sandbox_runner.grep("SECRET", path=".")
    with pytest.raises(sandbox_runner.RunnerError):
        sandbox_runner.read_file("link.txt")
    (workspace / "big.txt").write_text("y" * 10000)
    rendered = sandbox_runner.read_file("big.txt")
    assert len(rendered) <= 300
    result = sandbox_runner.exec_command("yes", timeout_seconds=3)
    assert result["truncated"] is True
    assert len(result["stdout"]) < 200


def test_shipped_security_policy_requires_approval_for_destructive_sandbox_tools():
    policy = SecurityPolicy.load(get_settings().security_policy_file)
    authz = Authorizer(policy)
    for tool in ("exec", "write_file", "edit_file", "apply_patch", "extract_patch"):
        assert authz.requires_approval("sandbox", tool)
    for tool in ("read_file", "list_dir", "grep", "git_status", "git_diff"):
        assert not authz.requires_approval("sandbox", tool)


@pytest.mark.asyncio
async def test_audit_records_carry_sandbox_workflow_and_node_ids(caplog):
    manager = SandboxManager(SandboxConfig(allow_local_backend=True))
    async with manager.session() as sandbox:
        card = AgentCard(id="developer", name="Developer")
        bundle = ResourceBundle(
            agent_id=card.id,
            prompt="system",
            model="fake",
            sandbox=sandbox,
        )
        client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace()))
        agent = GenericAgent(
            card,
            client,
            bundle,
            workflow_id="dev_review",
            node_id="develop",
        )
        with caplog.at_level(logging.INFO, logger="brass.audit"):
            agent._audit(
                binding=None,
                server="sandbox",
                tool="read_file",
                arguments={"path": "a.txt"},
                outcome="ok",
                started=time.perf_counter(),
            )
        record = json.loads(
            [r for r in caplog.records if r.name == "brass.audit"][-1]
            .getMessage()
            .removeprefix("audit ")
        )
        assert record["sandbox_id"] == sandbox.id
        assert record["workflow_id"] == "dev_review"
        assert record["node_id"] == "develop"


def test_audit_helpers_include_optional_context_ids(caplog):
    user = UserContext(user_id="alice", auth_method="forwarded")
    with caplog.at_level(logging.INFO, logger="brass.audit"):
        tool = audit_tool_call(
            request_id="r",
            conversation_id="c",
            agent_id="a",
            user=user,
            server="sandbox",
            tool="exec",
            arguments={},
            outcome="ok",
            latency_ms=1,
            sandbox_id="sbx",
            workflow_id="wf",
            node_id="node",
        )
        event = audit_security_event(
            event="authorization_denial",
            outcome="denied",
            user=user,
            reason="denied",
            sandbox_id="sbx",
            workflow_id="wf",
            node_id="node",
        )
    assert tool["sandbox_id"] == "sbx" and tool["workflow_id"] == "wf"
    assert tool["node_id"] == "node"
    assert event["sandbox_id"] == "sbx" and event["workflow_id"] == "wf"
    assert event["node_id"] == "node"


def _tool_call(name, arguments):
    return SimpleNamespace(
        id="call-1",
        type="function",
        function=SimpleNamespace(name=name, arguments=json.dumps(arguments)),
    )


@pytest.mark.asyncio
async def test_context_budget_counts_tool_call_arguments_and_trims_oldest_first():
    from app.agents.generic import _ToolBinding

    card = AgentCard(
        id="local",
        name="Local",
        model={"name": "small", "context_tokens": 600, "max_output_tokens": 100},
    )
    bundle = ResourceBundle(agent_id="local", prompt="system", model="small")
    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace()))
    agent = GenericAgent(card, client, bundle)
    bindings = [
        _ToolBinding(
            tool=McpTool(name="ping", description="ping", input_schema={}),
            name="ragatool__ping",
        )
    ]
    big_call = {
        "id": "call-1",
        "type": "function",
        "function": {"name": "sandbox__write_file", "arguments": "x" * 8000},
    }
    messages = [
        {"role": "system", "content": "system"},
        {"role": "user", "content": "task"},
        {"role": "assistant", "tool_calls": [big_call]},
        {"role": "tool", "tool_call_id": "call-1", "content": "LATEST"},
    ]
    fitted = agent._fit_context(messages, bindings)
    assert "_truncated" in fitted[2]["tool_calls"][0]["function"]["arguments"]
    assert fitted[-1]["content"] == "LATEST"
    budget = max(1000, (600 - 100 - 100) * 4)
    estimated = sum(
        len(json.dumps(message, default=str, ensure_ascii=False)) + 4
        for message in fitted
    )
    assert estimated <= budget


@pytest.mark.asyncio
async def test_context_budget_preserves_latest_tool_result_over_soft_budget():
    from app.agents.generic import _ToolBinding

    card = AgentCard(
        id="local",
        name="Local",
        model={"name": "small", "context_tokens": 600, "max_output_tokens": 100},
    )
    bundle = ResourceBundle(agent_id="local", prompt="system", model="small")
    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace()))
    agent = GenericAgent(card, client, bundle)
    bindings = [
        _ToolBinding(
            tool=McpTool(
                name="query_collection",
                description="x" * 20_000,
                input_schema={"type": "object", "properties": {}},
            ),
            name="ragatool__query_collection",
        )
    ]
    latest = "evidence " * 1000
    messages = [
        {"role": "system", "content": "system"},
        {"role": "user", "content": "task"},
        {"role": "tool", "tool_call_id": "call-1", "content": latest},
    ]
    fitted = agent._fit_context(messages, bindings)
    assert fitted[-1]["content"] == latest


@pytest.mark.asyncio
async def test_context_budget_truncates_old_message_before_latest_tool_result():
    card = AgentCard(
        id="local",
        name="Local",
        model={"name": "small", "context_tokens": 600, "max_output_tokens": 100},
    )
    bundle = ResourceBundle(agent_id="local", prompt="system", model="small")
    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace()))
    agent = GenericAgent(card, client, bundle)
    messages = [
        {"role": "system", "content": "system"},
        {"role": "user", "content": "task"},
        {"role": "assistant", "content": "A" * 5000},
        {"role": "tool", "tool_call_id": "1", "content": "LATEST"},
    ]
    fitted = agent._fit_context(messages)
    assert "truncated" in fitted[2]["content"]
    assert fitted[-1]["content"] == "LATEST"


@pytest.mark.asyncio
async def test_docker_backend_hardening_flags_and_timeout_wrapper(tmp_path):
    profile = SandboxProfile(cpu_limit="500m", memory_limit="512Mi")
    backend = DockerSandboxBackend("sid", profile)
    calls: list[list[str]] = []

    async def fake_run(args, *, stdin=None, timeout=60.0):
        calls.append(list(args))
        if "exec" in args:
            return RawExecResult(124, "", "")
        return RawExecResult(0, "", "")

    backend._run = fake_run  # type: ignore[method-assign]
    root = tmp_path / "ws"
    root.mkdir(mode=0o700)
    await backend.start("sid", profile, root)
    start_args = calls[0]
    for flag in (
        "--user",
        "--read-only",
        "--cap-drop",
        "--security-opt",
        "--pids-limit",
        "--cpus",
        "--memory",
    ):
        assert flag in start_args
    assert "0.5" in start_args
    assert "512m" in start_args
    backend._started = True
    with pytest.raises(TimeoutError):
        await backend.exec(
            "sleep 5", cwd=None, timeout_seconds=1, env={}, stdin=None
        )
    exec_args = calls[-1]
    assert "timeout" in " ".join(exec_args)


@pytest.mark.asyncio
async def test_sandbox_cancel_during_start_cleans_temp_root(monkeypatch):
    async def cancelled_start(self, session_id, profile, root):
        raise asyncio.CancelledError

    monkeypatch.setattr(LocalSandboxBackend, "start", cancelled_start)
    session = SandboxSession(
        profile_name="default",
        profile=SandboxProfile(),
        backend_name="local",
        allow_local_backend=True,
    )
    with pytest.raises(asyncio.CancelledError):
        await session.start()
    assert session.root is None
    assert not session._started


@pytest.mark.asyncio
async def test_apply_patch_size_limit_and_regex_backtracking_rejected():
    config = SandboxConfig(
        allow_local_backend=True,
        profiles={
            "default": {
                "max_patch_chars": 50,
                "max_output_chars": 200,
            }
        },
    )
    manager = SandboxManager(config)
    async with manager.session() as sandbox:
        with pytest.raises(SandboxError):
            await sandbox.apply_patch("x" * 100)
        with pytest.raises(SandboxError):
            await sandbox.grep("(a+)+$")


def test_runner_patch_limit_and_regex_validation(tmp_path, monkeypatch):
    monkeypatch.setenv("SANDBOX_WORKDIR", str(tmp_path))
    monkeypatch.setenv("BRASS_SANDBOX_TOKEN", "token")
    monkeypatch.setenv("SANDBOX_MAX_PATCH_CHARS", "20")
    with pytest.raises(sandbox_runner.RunnerError):
        sandbox_runner.apply_patch("x" * 100)
    with pytest.raises(sandbox_runner.RunnerError):
        sandbox_runner.grep("(a+)+$")


@pytest.mark.asyncio
async def test_webhook_approver_parses_and_fails_closed():
    import httpx

    from app.security.approval import ApprovalRequest, WebhookApprover

    request = ApprovalRequest(
        actor="user:alice",
        agent_id="a",
        server="sandbox",
        tool="exec",
        arguments={},
    )

    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"allowed": True, "reason": "ok"})

    approver = WebhookApprover(
        "https://approvals.test/approve",
        transport=httpx.MockTransport(handler),
    )
    decision = await approver.approve(request)
    assert decision.allowed is True and decision.reason == "ok"

    async def bad_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"allowed": "yes"})

    bad = WebhookApprover(
        "https://approvals.test/approve",
        transport=httpx.MockTransport(bad_handler),
    )
    decision = await bad.approve(request)
    assert decision.allowed is False
    assert "invalid approval" in decision.reason


def test_chat_config_version_mismatch_returns_409_and_models_include_workflows():
    from unittest.mock import AsyncMock, MagicMock, patch

    from fastapi.testclient import TestClient

    from app.main import app

    client_mock = MagicMock()
    client_mock.chat.completions.create = AsyncMock(
        return_value=SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content="ok"))],
            usage=None,
        )
    )
    client_mock.close = AsyncMock()
    with (
        patch("app.main.make_client", return_value=client_mock),
        patch("app.agents.generic.resolve_prompt", return_value="system"),
    ):
        with TestClient(app) as client:
            first = client.post(
                "/v1/chat/completions",
                json={
                    "conversation_id": "conv-409",
                    "messages": [{"role": "user", "content": "hi"}],
                },
            )
            assert first.status_code == 200
            models = client.get("/v1/models").json()["data"]
            assert any(item["id"] == "infra_remediation" for item in models)
            app.state.workflow_registry.current.config_version = "changed"
            second = client.post(
                "/v1/chat/completions",
                json={
                    "conversation_id": "conv-409",
                    "messages": [{"role": "user", "content": "hi"}],
                },
            )
            assert second.status_code == 409


def test_chat_checkpoint_read_failure_fails_closed():
    from unittest.mock import AsyncMock, MagicMock, patch

    from fastapi.testclient import TestClient

    from app.main import app

    client_mock = MagicMock()
    client_mock.chat.completions.create = AsyncMock()
    client_mock.close = AsyncMock()
    with (
        patch("app.main.make_client", return_value=client_mock),
        patch("app.agents.generic.resolve_prompt", return_value="system"),
    ):
        with TestClient(app) as client:
            original = app.state.graph

            class FailingStateGraph:
                async def aget_state(self, config):
                    raise RuntimeError("checkpoint unavailable")

                async def ainvoke(self, *args, **kwargs):
                    return await original.ainvoke(*args, **kwargs)

                async def astream(self, *args, **kwargs):
                    async for chunk in original.astream(*args, **kwargs):
                        yield chunk

            app.state.graph = FailingStateGraph()
            response = client.post(
                "/v1/chat/completions",
                json={"messages": [{"role": "user", "content": "hi"}]},
            )
            assert response.status_code == 503


async def test_checkpoints_drop_messages_and_compact_long_payloads():
    from langgraph.checkpoint.memory import MemorySaver

    from app.agents.registry import AgentRegistry
    from app.orchestration.graph import build_graph
    from app.persistence.checkpoints import CompactingCheckpointer
    from tests.test_graph import FakeAgent, FakeFactory

    registry = AgentRegistry(
        [AgentCard(id="general_assistant", name="General", routable=True)]
    )

    class CompactingFactory(FakeFactory):
        def build(self, card, bundle=None, **kwargs):
            agent = FakeAgent(card, bundle)
            original_run = agent.run

            async def _run(messages):
                result = await original_run(messages)
                result["structured"] = {"note": "N" * 5000}
                return result

            agent.run = _run  # type: ignore[method-assign]
            return agent

    graph = build_graph(
        registry,
        CompactingFactory(),
        CompactingCheckpointer(MemorySaver()),
    )
    config = {"configurable": {"thread_id": "conv-compact"}}
    result = await graph.ainvoke(
        {
            "request_id": "req-compact",
            "conversation_id": "conv-compact",
            "messages": [{"role": "user", "content": "M" * 5000}],
            "explicit_agent_id": "general_assistant",
        },
        config=config,
    )
    assert result["final"] == "fake reply"
    snapshot = await graph.aget_state(config)
    assert "messages" not in snapshot.values
    stored = snapshot.values["agent_results"][0]["structured"]["note"]
    assert "checkpoint truncated" in stored
    assert len(stored) < 2100


@pytest.mark.asyncio
async def test_grep_direct_file_size_cap_and_long_line_scan_cap(tmp_path):
    manager = SandboxManager(SandboxConfig(allow_local_backend=True))
    async with manager.session() as sandbox:
        (sandbox.workspace / "large.txt").write_text("NEEDLE\n" + "x" * 250_000)
        assert await sandbox.grep("NEEDLE", path="large.txt") == "(no matches)"
        (sandbox.workspace / "huge-line.txt").write_text("y" * (9 * 1024 * 1024))
        rendered = await sandbox.read_file("huge-line.txt")
        assert len(rendered) < 30_000


def test_runner_grep_direct_file_cap_and_named_backref_rejected(tmp_path, monkeypatch):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    (workspace / "large.txt").write_text("NEEDLE\n" + "x" * 250_000)
    monkeypatch.setenv("SANDBOX_WORKDIR", str(workspace))
    monkeypatch.setenv("BRASS_SANDBOX_TOKEN", "token")
    assert sandbox_runner.grep("NEEDLE", path="large.txt") == "(no matches)"
    with pytest.raises(sandbox_runner.RunnerError):
        sandbox_runner.grep(r"(?P<x>a)(?P=x)")


def test_streaming_stale_config_race_returns_409(monkeypatch):
    from unittest.mock import AsyncMock, MagicMock, patch

    from fastapi.testclient import TestClient

    from app.main import app

    client_mock = MagicMock()
    client_mock.chat.completions.create = AsyncMock(
        return_value=SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content="ok"))],
            usage=None,
        )
    )
    client_mock.close = AsyncMock()
    with (
        patch("app.main.make_client", return_value=client_mock),
        patch("app.agents.generic.resolve_prompt", return_value="system"),
    ):
        with TestClient(app) as client:
            first = client.post(
                "/v1/chat/completions",
                json={
                    "conversation_id": "conv-stream-race",
                    "messages": [{"role": "user", "content": "hi"}],
                },
            )
            assert first.status_code == 200
            original_graph = app.state.graph
            original_aget = original_graph.aget_state

            class RacingGraph:
                async def aget_state(self, config):
                    snapshot = await original_aget(config)
                    app.state.workflow_registry.current.config_version = "raced"
                    return snapshot

                async def ainvoke(self, *args, **kwargs):
                    return await original_graph.ainvoke(*args, **kwargs)

                async def astream(self, *args, **kwargs):
                    async for chunk in original_graph.astream(*args, **kwargs):
                        yield chunk

            app.state.graph = RacingGraph()
            response = client.post(
                "/v1/chat/completions",
                json={
                    "conversation_id": "conv-stream-race",
                    "stream": True,
                    "messages": [{"role": "user", "content": "hi"}],
                },
            )
            assert response.status_code == 409
            assert response.json() == {
                "error": "configuration changed; start a new conversation"
            }
