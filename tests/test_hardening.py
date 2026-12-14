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
from app.services.sandbox import SandboxConfig, SandboxError, SandboxManager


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
    for tool in ("exec", "write_file", "apply_patch"):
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
    budget = max(1000, (600 - 100 - 100) * 4) - len(
        json.dumps(agent._tool_schemas(bindings))
    )
    estimated = sum(
        len(json.dumps(message, default=str, ensure_ascii=False)) + 4
        for message in fitted
    )
    assert estimated <= budget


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
