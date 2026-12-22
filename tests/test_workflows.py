import asyncio
import json
import logging
from pathlib import Path
from typing import Any

import pytest

from app.agents.registry import AgentCard, AgentRegistry
from app.config import get_settings
from app.orchestration.expressions import (
    ExpressionError,
    evaluate_condition,
    render_template,
)
from app.orchestration.graph import build_graph
from app.orchestration.router import Router, select_basic
from app.orchestration.workflows import (
    WorkflowCard,
    WorkflowRegistry,
    WorkflowRegistryManager,
    _context_messages,
)
from app.registries.script_registry import ScriptDefinition, ScriptRegistry
from app.security.approval import ApprovalDecision
from app.security.policy import AccessRule, Authorizer, SecurityPolicy


class ScriptedAgent:
    def __init__(self, card: AgentCard, bundle: Any, result: Any) -> None:
        self.card = card
        self.bundle = bundle
        self.result = result
        self.calls: list[list[dict[str, Any]]] = []

    async def run(self, messages):
        self.calls.append(messages)
        if isinstance(self.result, dict):
            result = dict(self.result)
        else:
            result = {"output": self.result}
        result.setdefault("agent_id", self.card.id)
        result.setdefault("output", "ok")
        result.setdefault("status", "ok")
        result.setdefault("usage", {})
        result.setdefault("citations", [])
        return result

    async def astream_chunks(self, messages):
        result = await self.run(messages)
        yield {
            "id": f"chatcmpl-{self.card.id}",
            "object": "chat.completion.chunk",
            "choices": [{
                "index": 0,
                "delta": {"content": result["output"]},
                "finish_reason": "stop",
            }],
        }


class ScriptedFactory:
    def __init__(self, outputs: dict[str, list[Any] | Any]) -> None:
        self.outputs = {
            key: list(value) if isinstance(value, list) else [value]
            for key, value in outputs.items()
        }
        self.agents: list[ScriptedAgent] = []

    def build(self, card: AgentCard, bundle=None, **kwargs):
        queue = self.outputs.get(card.id) or ["ok"]
        result = queue.pop(0) if len(queue) > 1 else queue[0]
        agent = ScriptedAgent(card, bundle, result)
        agent.kwargs = kwargs
        self.agents.append(agent)
        return agent


def _agents(*ids: str) -> AgentRegistry:
    return AgentRegistry(
        [
            AgentCard(id=agent_id, name=agent_id.title(), routable=True)
            for agent_id in ids
        ]
    )


def _workflow_registry(
    workflow: dict[str, Any],
    agents: AgentRegistry,
    factory: Any,
    **kwargs,
) -> WorkflowRegistry:
    return WorkflowRegistry.from_cards(
        [WorkflowCard.model_validate(workflow)],
        agents=agents,
        factory=factory,
        **kwargs,
    )


def _base_workflow() -> dict[str, Any]:
    return {
        "id": "dev_review",
        "kind": "workflow",
        "name": "Developer Review",
        "activation": {
            "description": "Implement and review code",
            "keywords": ["compose"],
            "priority": 50,
        },
        "nodes": [
            {"id": "develop", "kind": "agent", "ref": "developer"},
            {"id": "review", "kind": "agent", "ref": "reviewer"},
        ],
        "edges": [{"from": "develop", "to": "review"}],
        "execution": {"max_steps": 4, "timeout_seconds": 60},
    }


async def _run_graph(registry, factory, workflows):
    graph = build_graph(registry, factory, workflow_registry=workflows)
    return await graph.ainvoke(
        {
            "request_id": "req-wf",
            "conversation_id": "conv-wf",
            "messages": [{"role": "user", "content": "do the task"}],
            "explicit_workflow_id": "dev_review",
        },
        config={"configurable": {"thread_id": "conv-wf"}},
    )


def test_expressions_resolve_paths_and_templates():
    state = {"plan": {"structured": {"risk": "high"}}, "count": 2}
    assert evaluate_condition("$state.plan.risk == 'high'", state)
    assert evaluate_condition("$state.plan.risk != 'low' and $state.count > 1", state)
    assert not evaluate_condition("$state.plan.risk == 'low'", state)
    assert render_template("risk=$state.plan.risk", state) == "risk=high"
    with pytest.raises(ExpressionError):
        evaluate_condition("__import__('os')", state)


@pytest.mark.parametrize(
    "workflow",
    [
        {
            "id": "bad_kind",
            "nodes": [{"id": "a", "kind": "magic"}],
        },
        {
            "id": "bad_ref",
            "nodes": [{"id": "a", "kind": "agent", "ref": "missing"}],
        },
        {
            "id": "cycle",
            "nodes": [
                {"id": "a", "kind": "agent", "ref": "developer"},
                {"id": "b", "kind": "agent", "ref": "reviewer"},
            ],
            "edges": [
                {"from": "a", "to": "b"},
                {"from": "b", "to": "a"},
            ],
        },
        {
            "id": "unreachable",
            "nodes": [
                {"id": "a", "kind": "agent", "ref": "developer"},
                {"id": "b", "kind": "agent", "ref": "reviewer"},
            ],
            "edges": [
                {"from": "START", "to": "a"},
                {"from": "a", "to": "END"},
            ],
        },
        {
            "id": "bad_expr",
            "nodes": [{"id": "a", "kind": "agent", "ref": "developer"}],
            "edges": [{"from": "a", "to": "END", "when": "$state.missing == "}],
        },
    ],
)
def test_workflow_validation_fails_closed(workflow):
    agents = _agents("developer", "reviewer")
    with pytest.raises(ValueError):
        _workflow_registry(workflow, agents, ScriptedFactory({}))


def test_workflow_loader_hashes_and_keeps_last_good(tmp_path):
    workflows_dir = tmp_path / "workflows"
    workflows_dir.mkdir()
    path = workflows_dir / "dev_review.yaml"
    initial = """id: dev_review
kind: workflow
nodes:
  - { id: develop, kind: agent, ref: developer }
  - { id: review, kind: agent, ref: reviewer }
edges:
  - { from: develop, to: review }
"""
    path.write_text(initial)
    agents = _agents("developer", "reviewer")
    manager = WorkflowRegistryManager(
        directory=workflows_dir,
        agents=agents,
        factory=ScriptedFactory({"developer": "dev", "reviewer": "rev"}),
    )
    first = manager.load()
    assert first.get("dev_review") is not None
    version = first.config_version
    assert version

    path.write_text(initial + "execution: { max_steps: 3 }\n")
    second = manager.reload()
    assert manager.last_error is None
    assert second.config_version != version

    path.write_text("id: broken\nnodes:\n  - { id: x, kind: agent, ref: nobody }\n")
    kept = manager.reload()
    assert manager.last_error is not None
    assert kept.config_version == second.config_version
    assert kept.get("broken") is None


async def test_workflow_executes_agents_shares_context_and_aggregates():
    agents = _agents("developer", "reviewer")
    factory = ScriptedFactory({"developer": "implemented patch", "reviewer": "looks good"})
    workflows = _workflow_registry(_base_workflow(), agents, factory)
    result = await _run_graph(agents, factory, workflows)

    assert result["status"] == "ok"
    assert result["workflow_id"] == "dev_review"
    assert result["agent_id"] is None
    assert [item["agent_id"] for item in result["agent_results"]] == [
        "developer",
        "reviewer",
    ]
    assert "implemented patch" in result["final"]
    assert "looks good" in result["final"]
    reviewer_call = factory.agents[1].calls[0]
    assert "implemented patch" in reviewer_call[-1]["content"]


async def test_workflow_streaming_aggregates_into_chunks():
    agents = _agents("developer", "reviewer")
    factory = ScriptedFactory({"developer": "part one", "reviewer": "part two"})
    workflows = _workflow_registry(_base_workflow(), agents, factory)
    graph = build_graph(agents, factory, workflow_registry=workflows)
    chunks = [
        chunk
        async for chunk in graph.astream(
            {
                "request_id": "req-stream",
                "conversation_id": "conv-stream",
                "stream": True,
                "messages": [{"role": "user", "content": "do the task"}],
                "explicit_workflow_id": "dev_review",
            },
            config={"configurable": {"thread_id": "conv-stream"}},
            stream_mode="custom",
        )
    ]
    streamed = "".join(
        (chunk["choices"][0]["delta"] or {}).get("content") or ""
        for chunk in chunks
        if chunk.get("choices")
    )
    assert "part one" in streamed
    assert "part two" in streamed
    statuses = [
        chunk["brass_status"]
        for chunk in chunks
        if isinstance(chunk, dict) and isinstance(chunk.get("brass_status"), dict)
    ]
    assert [status["description"] for status in statuses] == [
        "Workflow Developer Review started",
        "Agent Developer is working…",
        "Agent Developer finished",
        "Agent Reviewer is working…",
        "Agent Reviewer finished",
        "Workflow Developer Review finished",
    ]
    assert statuses[0]["done"] is False
    assert statuses[-1]["done"] is True


async def test_workflow_stream_emits_persistent_progress_messages():
    agents = _agents("developer", "reviewer")
    factory = ScriptedFactory({"developer": "part one", "reviewer": "part two"})
    workflows = _workflow_registry(_base_workflow(), agents, factory)
    graph = build_graph(agents, factory, workflow_registry=workflows)
    chunks = [
        chunk
        async for chunk in graph.astream(
            {
                "request_id": "req-progress",
                "conversation_id": "conv-progress",
                "stream": True,
                "messages": [{"role": "user", "content": "do the task"}],
                "explicit_workflow_id": "dev_review",
            },
            config={"configurable": {"thread_id": "conv-progress"}},
            stream_mode="custom",
        )
    ]
    streamed = "".join(
        (chunk["choices"][0]["delta"] or {}).get("content") or ""
        for chunk in chunks
        if chunk.get("choices")
    )
    assert "> **Workflow Developer Review** started\n" in streamed
    assert "> **Developer** started\n" in streamed
    assert "> **Developer** finished: part one\n" in streamed
    assert "> **Reviewer** finished: part two\n" in streamed
    assert "> **Workflow Developer Review** finished\n\n" in streamed
    assert streamed.rstrip().endswith("part two")


async def test_workflow_stream_progress_messages_can_be_disabled(monkeypatch):
    monkeypatch.setenv("PROGRESS_MESSAGES", "false")
    get_settings.cache_clear()
    try:
        agents = _agents("developer", "reviewer")
        factory = ScriptedFactory({"developer": "part one", "reviewer": "part two"})
        workflows = _workflow_registry(_base_workflow(), agents, factory)
        graph = build_graph(agents, factory, workflow_registry=workflows)
        chunks = [
            chunk
            async for chunk in graph.astream(
                {
                    "request_id": "req-progress-off",
                    "conversation_id": "conv-progress-off",
                    "stream": True,
                    "messages": [{"role": "user", "content": "do the task"}],
                    "explicit_workflow_id": "dev_review",
                },
                config={"configurable": {"thread_id": "conv-progress-off"}},
                stream_mode="custom",
            )
        ]
    finally:
        get_settings.cache_clear()

    streamed = "".join(
        (chunk["choices"][0]["delta"] or {}).get("content") or ""
        for chunk in chunks
        if chunk.get("choices")
    )
    assert "> **Workflow" not in streamed
    assert "part one" in streamed and "part two" in streamed
    statuses = [
        chunk["brass_status"]
        for chunk in chunks
        if isinstance(chunk, dict) and isinstance(chunk.get("brass_status"), dict)
    ]
    assert statuses[0]["description"] == "Workflow Developer Review started"
    assert statuses[-1]["description"] == "Workflow Developer Review finished"


async def test_workflow_stream_reports_tool_progress_from_agent():
    class ProgressAgent(ScriptedAgent):
        def __init__(self, card, bundle, callback):
            super().__init__(card, bundle, "done")
            self.callback = callback

        async def run(self, messages):
            if self.callback is not None:
                self.callback("tool_started", "reading `/workspace/repo/a.py`")
                self.callback("tool_finished", "`sandbox__read_file` done")
            return await super().run(messages)

    class ProgressFactory:
        def build(self, card, bundle=None, **kwargs):
            return ProgressAgent(card, bundle, kwargs.get("progress_callback"))

    agents = _agents("developer")
    workflow = {
        "id": "progress_flow",
        "name": "Progress Flow",
        "nodes": [{"id": "develop", "kind": "agent", "ref": "developer"}],
    }
    factory = ProgressFactory()
    workflows = _workflow_registry(workflow, agents, factory)
    graph = build_graph(agents, factory, workflow_registry=workflows)
    chunks = [
        chunk
        async for chunk in graph.astream(
            {
                "request_id": "req-tool-progress",
                "conversation_id": "conv-tool-progress",
                "stream": True,
                "messages": [{"role": "user", "content": "do the task"}],
                "explicit_workflow_id": "progress_flow",
            },
            config={"configurable": {"thread_id": "conv-tool-progress"}},
            stream_mode="custom",
        )
    ]
    streamed = "".join(
        (chunk["choices"][0]["delta"] or {}).get("content") or ""
        for chunk in chunks
        if chunk.get("choices")
    )
    assert "> **Developer** reading `/workspace/repo/a.py`\n" in streamed
    assert "> **Developer** `sandbox__read_file` done\n" in streamed
    statuses = [
        chunk["brass_status"]["description"]
        for chunk in chunks
        if isinstance(chunk, dict) and isinstance(chunk.get("brass_status"), dict)
    ]
    assert statuses == [
        "Workflow Progress Flow started",
        "Agent Developer is working…",
        "Agent Developer: reading /workspace/repo/a.py",
        "Agent Developer: sandbox__read_file done",
        "Agent Developer finished",
        "Workflow Progress Flow finished",
    ]


async def test_workflow_stream_reports_failed_final_status():
    agents = _agents("developer")
    factory = ScriptedFactory({"developer": {"output": "boom", "status": "failed"}})
    workflow = _base_workflow()
    workflow["nodes"] = [{"id": "develop", "kind": "agent", "ref": "developer"}]
    workflow["edges"] = []
    workflows = _workflow_registry(workflow, agents, factory)
    graph = build_graph(agents, factory, workflow_registry=workflows)
    chunks = [
        chunk
        async for chunk in graph.astream(
            {
                "request_id": "req-failed",
                "conversation_id": "conv-failed",
                "stream": True,
                "messages": [{"role": "user", "content": "do the task"}],
                "explicit_workflow_id": "dev_review",
            },
            config={"configurable": {"thread_id": "conv-failed"}},
            stream_mode="custom",
        )
    ]
    statuses = [
        chunk["brass_status"]
        for chunk in chunks
        if isinstance(chunk, dict) and isinstance(chunk.get("brass_status"), dict)
    ]
    assert statuses[-1]["description"] == "Workflow Developer Review failed"
    assert statuses[-1]["done"] is True


async def test_workflow_stream_reports_timeout_final_status():
    agents = _agents("developer")
    factory = ScriptedFactory({"developer": {"output": "slow", "status": "timeout"}})
    workflow = _base_workflow()
    workflow["nodes"] = [{"id": "develop", "kind": "agent", "ref": "developer"}]
    workflow["edges"] = []
    workflows = _workflow_registry(workflow, agents, factory)
    graph = build_graph(agents, factory, workflow_registry=workflows)
    chunks = [
        chunk
        async for chunk in graph.astream(
            {
                "request_id": "req-timeout-status",
                "conversation_id": "conv-timeout-status",
                "stream": True,
                "messages": [{"role": "user", "content": "do the task"}],
                "explicit_workflow_id": "dev_review",
            },
            config={"configurable": {"thread_id": "conv-timeout-status"}},
            stream_mode="custom",
        )
    ]
    statuses = [
        chunk["brass_status"]
        for chunk in chunks
        if isinstance(chunk, dict) and isinstance(chunk.get("brass_status"), dict)
    ]
    assert statuses[-1]["description"] == "Workflow Developer Review timed out"
    assert statuses[-1]["done"] is True


async def test_workflow_stream_reports_stopped_status_after_denial():
    class DenyApprover:
        async def approve(self, request):
            return ApprovalDecision(allowed=False, reason="denied")

    agents = _agents("developer")
    factory = ScriptedFactory({"developer": "dev"})
    workflow = {
        "id": "dev_review",
        "name": "Developer Review",
        "nodes": [
            {"id": "develop", "kind": "agent", "ref": "developer"},
            {"id": "approve", "kind": "approval", "reason": "needs signoff"},
        ],
        "edges": [{"from": "develop", "to": "approve"}],
    }
    workflows = WorkflowRegistry.from_cards(
        [WorkflowCard.model_validate(workflow)],
        agents=agents,
        factory=factory,
        approver=DenyApprover(),
    )
    graph = build_graph(
        agents,
        factory,
        approver=DenyApprover(),
        workflow_registry=workflows,
    )
    chunks = [
        chunk
        async for chunk in graph.astream(
            {
                "request_id": "req-denied",
                "conversation_id": "conv-denied",
                "stream": True,
                "messages": [{"role": "user", "content": "do the task"}],
                "explicit_workflow_id": "dev_review",
            },
            config={"configurable": {"thread_id": "conv-denied"}},
            stream_mode="custom",
        )
    ]
    statuses = [
        chunk["brass_status"]
        for chunk in chunks
        if isinstance(chunk, dict) and isinstance(chunk.get("brass_status"), dict)
    ]
    assert statuses[-1]["description"] == "Workflow Developer Review stopped"
    assert statuses[-1]["done"] is True


def test_script_node_validation_fails_closed():
    agents = _agents("developer")
    factory = ScriptedFactory({})
    base = {
        "id": "script_wf",
        "sandbox": "default",
        "nodes": [{"id": "run", "kind": "script", "command": "echo hi"}],
    }
    # Script nodes require a resolved sandbox profile.
    no_sandbox = {**base, "sandbox": None}
    with pytest.raises(ValueError, match="sandbox"):
        _workflow_registry(no_sandbox, agents, factory)
    for bad_node in (
        {"id": "run", "kind": "script"},
        {"id": "run", "kind": "script", "script": "echo hi", "command": "echo hi"},
        {"id": "run", "kind": "script", "read_only": True, "script": "echo hi"},
        {"id": "run", "kind": "script", "script": "  ", "command": "echo hi"},
        {"id": "run", "kind": "script", "script": "echo hi", "command": ""},
        {"id": "run", "kind": "script", "command": "echo hi", "timeout_seconds": 0},
        {"id": "run", "kind": "script", "command": "echo hi", "timeout_seconds": 601},
    ):
        workflow = {**base, "nodes": [bad_node]}
        with pytest.raises(ValueError):
            _workflow_registry(workflow, agents, factory)
    with pytest.raises(ValueError):
        _workflow_registry(
            {
                "id": "bad_fields",
                "nodes": [
                    {
                        "id": "develop",
                        "kind": "agent",
                        "ref": "developer",
                        "command": "echo hi",
                    }
                ],
            },
            agents,
            factory,
        )


async def test_workflow_script_node_quotes_args_and_handoffs_output():
    from app.services.sandbox import SandboxConfig, SandboxManager

    agents = _agents("developer")
    factory = ScriptedFactory({"developer": "done"})
    workflow = {
        "id": "script_wf",
        "sandbox": "default",
        "nodes": [
            {
                "id": "value",
                "kind": "transform",
                "set": {"arg": "fix; touch pwned; #"},
            },
            {
                "id": "prep",
                "kind": "script",
                "script": (
                    "set -eu\n"
                    'printf "arg=%s\\n" "$1"\n'
                    "if [ -e pwned ]; then echo INJECTED; exit 9; fi\n"
                    'echo "BRANCH_NAME: safe"\n'
                ),
                "args": ["$state.value.arg"],
                "cwd": "/workspace",
            },
            {"id": "develop", "kind": "agent", "ref": "developer"},
        ],
        "edges": [
            {"from": "value", "to": "prep"},
            {"from": "prep", "to": "develop"},
        ],
        "execution": {"max_steps": 4, "timeout_seconds": 60},
    }
    workflows = _workflow_registry(workflow, agents, factory)
    manager = SandboxManager(SandboxConfig(allow_local_backend=True))
    graph = build_graph(
        agents,
        factory,
        workflow_registry=workflows,
        sandbox_manager=manager,
    )
    result = await graph.ainvoke(
        {
            "request_id": "req-script",
            "conversation_id": "conv-script",
            "messages": [{"role": "user", "content": "do it"}],
            "explicit_workflow_id": "script_wf",
        },
        config={"configurable": {"thread_id": "conv-script"}},
    )
    assert result["status"] == "ok"
    context = factory.agents[0].calls[-1][-1]["content"]
    assert "arg=fix; touch pwned; #" in context
    assert "BRANCH_NAME: safe" in context
    assert "INJECTED" not in context
    assert manager.get(result.get("sandbox_id")) is None


async def test_workflow_script_command_mode_and_failure_stops_downstream():
    from app.services.sandbox import SandboxConfig, SandboxManager

    agents = _agents("developer", "reviewer")
    factory = ScriptedFactory({"developer": "dev", "reviewer": "should not run"})
    workflow = {
        "id": "script_wf",
        "sandbox": "default",
        "nodes": [
            {"id": "prep", "kind": "script", "command": "echo", "args": ["hello world"]},
            {
                "id": "fail",
                "kind": "script",
                "script": "echo 'BLOCKED: nope' >&2; exit 3",
            },
            {"id": "develop", "kind": "agent", "ref": "developer"},
        ],
        "edges": [
            {"from": "prep", "to": "fail"},
            {"from": "fail", "to": "develop"},
        ],
        "execution": {"max_steps": 4, "timeout_seconds": 60},
    }
    workflows = _workflow_registry(workflow, agents, factory)
    manager = SandboxManager(SandboxConfig(allow_local_backend=True))
    graph = build_graph(
        agents,
        factory,
        workflow_registry=workflows,
        sandbox_manager=manager,
    )
    result = await graph.ainvoke(
        {
            "request_id": "req-script-fail",
            "conversation_id": "conv-script-fail",
            "messages": [{"role": "user", "content": "do it"}],
            "explicit_workflow_id": "script_wf",
        },
        config={"configurable": {"thread_id": "conv-script-fail"}},
    )
    assert result["status"] == "failed"
    assert factory.agents == []
    assert "BLOCKED: nope" in result["final"]
    assert "exit_code 3" in result["final"]
    assert [item["node_id"] for item in result["script_results"]] == ["prep", "fail"]
    assert result["script_results"][0]["stdout"].strip() == "hello world"


async def test_workflow_terminal_script_stdout_is_final():
    from app.services.sandbox import SandboxConfig, SandboxManager

    agents = _agents("developer")
    factory = ScriptedFactory({})
    workflow = {
        "id": "script_only",
        "sandbox": "default",
        "nodes": [
            {"id": "run", "kind": "script", "command": "echo", "args": ["hello world"]}
        ],
        "execution": {"max_steps": 2, "timeout_seconds": 60},
    }
    workflows = _workflow_registry(workflow, agents, factory)
    manager = SandboxManager(SandboxConfig(allow_local_backend=True))
    graph = build_graph(
        agents,
        factory,
        workflow_registry=workflows,
        sandbox_manager=manager,
    )
    result = await graph.ainvoke(
        {
            "request_id": "req-script-only",
            "conversation_id": "conv-script-only",
            "messages": [{"role": "user", "content": "do it"}],
            "explicit_workflow_id": "script_only",
        },
        config={"configurable": {"thread_id": "conv-script-only"}},
    )
    assert result["status"] == "ok"
    assert result["final"].strip() == "hello world"
    assert [item["node_id"] for item in result["script_results"]] == ["run"]


async def test_workflow_transform_status_data_does_not_fail_workflow():
    agents = _agents()
    factory = ScriptedFactory({})
    workflow = {
        "id": "data_wf",
        "nodes": [
            {"id": "note", "kind": "transform", "set": {"status": "error"}}
        ],
    }
    workflows = _workflow_registry(workflow, agents, factory)
    graph = build_graph(agents, factory, workflow_registry=workflows)
    result = await graph.ainvoke(
        {
            "request_id": "req-data",
            "conversation_id": "conv-data",
            "messages": [{"role": "user", "content": "do it"}],
            "explicit_workflow_id": "data_wf",
        },
        config={"configurable": {"thread_id": "conv-data"}},
    )
    assert result["status"] == "ok"


async def test_workflow_missing_compiled_script_is_audited(caplog):
    from app.services.sandbox import SandboxConfig, SandboxManager

    agents = _agents("developer")
    factory = ScriptedFactory({})
    scripts = ScriptRegistry.from_definitions(
        [ScriptDefinition(id="gone", body="echo hi")]
    )
    workflow = {
        "id": "script_gone",
        "sandbox": "default",
        "nodes": [{"id": "run", "kind": "script", "ref": "gone"}],
        "execution": {"max_steps": 2, "timeout_seconds": 60},
    }
    workflows = _workflow_registry(
        workflow, agents, factory, script_registry=scripts
    )
    manager = SandboxManager(SandboxConfig(allow_local_backend=True))
    graph = build_graph(
        agents,
        factory,
        workflow_registry=workflows,
        sandbox_manager=manager,
    )
    scripts._scripts.pop("gone")
    with caplog.at_level(logging.INFO, logger="brass.audit"):
        result = await graph.ainvoke(
            {
                "request_id": "req-script-gone",
                "conversation_id": "conv-script-gone",
                "messages": [{"role": "user", "content": "do it"}],
                "explicit_workflow_id": "script_gone",
            },
            config={"configurable": {"thread_id": "conv-script-gone"}},
        )
    assert result["status"] == "failed"
    assert "not available" in result["final"]
    records = [
        json.loads(record.getMessage().removeprefix("audit "))
        for record in caplog.records
        if record.name == "brass.audit"
    ]
    assert any(
        record.get("event") == "tool_call"
        and record.get("outcome") == "error"
        and record.get("workflow_id") == "script_gone"
        and record.get("node_id") == "run"
        and record.get("reason") == "script 'gone' is not available"
        for record in records
    )


async def test_workflow_script_node_authz_denial_is_audited(caplog):
    from app.services.sandbox import SandboxConfig, SandboxManager

    agents = _agents("developer")
    factory = ScriptedFactory({"developer": "done"})
    authorizer = Authorizer(
        SecurityPolicy(
            default="deny",
            authenticated=AccessRule(agents=["*"], tools=["sandbox:read_file"]),
        )
    )
    workflow = {
        "id": "script_wf",
        "sandbox": "default",
        "nodes": [
            {"id": "prep", "kind": "script", "script": "echo nope"},
            {"id": "develop", "kind": "agent", "ref": "developer"},
        ],
        "edges": [{"from": "prep", "to": "develop"}],
        "execution": {"max_steps": 3, "timeout_seconds": 60},
    }
    workflows = _workflow_registry(
        workflow, agents, factory, authorizer=authorizer
    )
    manager = SandboxManager(SandboxConfig(allow_local_backend=True))
    graph = build_graph(
        agents,
        factory,
        workflow_registry=workflows,
        sandbox_manager=manager,
    )
    with caplog.at_level(logging.INFO, logger="brass.audit"):
        result = await graph.ainvoke(
            {
                "request_id": "req-script-denied",
                "conversation_id": "conv-script-denied",
                "messages": [{"role": "user", "content": "do it"}],
                "explicit_workflow_id": "script_wf",
            },
            config={
                "configurable": {
                    "thread_id": "conv-script-denied",
                    "user": {"user_id": "alice", "auth_method": "forwarded"},
                }
            },
        )
    assert result["status"] == "forbidden"
    assert factory.agents == []
    records = [
        json.loads(record.getMessage().removeprefix("audit "))
        for record in caplog.records
        if record.name == "brass.audit"
    ]
    assert any(
        record.get("event") == "authorization_denial"
        and record.get("workflow_id") == "script_wf"
        and record.get("node_id") == "prep"
        for record in records
    )


async def test_workflow_script_ref_executes_registered_script_and_defaults():
    from app.services.sandbox import SandboxConfig, SandboxManager

    agents = _agents("developer")
    factory = ScriptedFactory({"developer": "done"})
    scripts = ScriptRegistry.from_definitions(
        [
            ScriptDefinition(
                id="greet",
                shell="/bin/sh",
                body='printf "script=%s arg=%s\\n" "$0" "$1"\n',
                timeout_seconds=30,
            )
        ]
    )
    workflow = {
        "id": "script_ref_wf",
        "sandbox": "default",
        "nodes": [
            {"id": "greet", "kind": "script", "ref": "greet", "args": ["world"]},
            {"id": "develop", "kind": "agent", "ref": "developer"},
        ],
        "edges": [{"from": "greet", "to": "develop"}],
        "execution": {"max_steps": 3, "timeout_seconds": 60},
    }
    workflows = _workflow_registry(
        workflow, agents, factory, script_registry=scripts
    )
    manager = SandboxManager(SandboxConfig(allow_local_backend=True))
    graph = build_graph(
        agents,
        factory,
        workflow_registry=workflows,
        sandbox_manager=manager,
    )
    result = await graph.ainvoke(
        {
            "request_id": "req-script-ref",
            "conversation_id": "conv-script-ref",
            "messages": [{"role": "user", "content": "do it"}],
            "explicit_workflow_id": "script_ref_wf",
        },
        config={"configurable": {"thread_id": "conv-script-ref"}},
    )
    assert result["status"] == "ok"
    context = factory.agents[0].calls[-1][-1]["content"]
    assert "script=sh arg=world" in context


def test_workflow_script_ref_validation_fails_closed():
    with pytest.raises(ValueError, match="script id must match"):
        ScriptDefinition(id="../bad", body="echo hi")
    agents = _agents("developer")
    factory = ScriptedFactory({})
    workflow = {
        "id": "script_ref_wf",
        "sandbox": "default",
        "nodes": [{"id": "run", "kind": "script", "ref": "missing"}],
    }
    with pytest.raises(ValueError, match="unknown/disabled scripts"):
        _workflow_registry(
            workflow,
            agents,
            factory,
            script_registry=ScriptRegistry.from_definitions([]),
        )
    with pytest.raises(ValueError, match="unknown/disabled scripts"):
        _workflow_registry(workflow, agents, factory)
    disabled = ScriptRegistry.from_definitions(
        [ScriptDefinition(id="disabled_script", enabled=False, body="echo hi")]
    )
    with pytest.raises(ValueError, match="unknown/disabled scripts"):
        _workflow_registry(workflow, agents, factory, script_registry=disabled)
    conflict = {
        "id": "script_conflict",
        "sandbox": "default",
        "nodes": [
            {
                "id": "run",
                "kind": "script",
                "ref": "s",
                "command": "echo hi",
            }
        ],
    }
    with pytest.raises(ValueError, match="exactly one"):
        _workflow_registry(
            conflict,
            agents,
            factory,
            script_registry=ScriptRegistry.from_definitions(
                [ScriptDefinition(id="s", body="echo hi")]
            ),
        )


async def test_workflow_conditional_edges_transform_and_branch():
    agents = _agents("developer", "reviewer", "summarizer")
    factory = ScriptedFactory(
        {
            "developer": {"output": "plan", "structured": {"risk": "high"}},
            "reviewer": "reviewed",
            "summarizer": "summarized",
        }
    )
    workflow = {
        "id": "dev_review",
        "nodes": [
            {"id": "develop", "kind": "agent", "ref": "developer"},
            {"id": "note", "kind": "transform", "template": "risk=$state.develop.risk"},
            {"id": "route", "kind": "branch", "cases": [
                {"when": "$state.develop.risk == 'high'", "to": "review"}
            ], "default": "summarize"},
            {"id": "review", "kind": "agent", "ref": "reviewer"},
            {"id": "summarize", "kind": "agent", "ref": "summarizer"},
        ],
        "edges": [
            {"from": "develop", "to": "note"},
            {"from": "note", "to": "route"},
        ],
    }
    workflows = _workflow_registry(workflow, agents, factory)
    result = await _run_graph(agents, factory, workflows)
    assert result["status"] == "ok"
    assert [item["agent_id"] for item in result["agent_results"]] == [
        "developer",
        "reviewer",
    ]


async def test_workflow_parallel_node():
    agents = _agents("developer", "reviewer")
    factory = ScriptedFactory({"developer": "dev out", "reviewer": "rev out"})
    workflow = {
        "id": "dev_review",
        "nodes": [
            {"id": "both", "kind": "parallel", "refs": ["developer", "reviewer"], "read_only": True}
        ],
    }
    workflows = _workflow_registry(workflow, agents, factory)
    result = await _run_graph(agents, factory, workflows)
    assert result["status"] == "ok"
    assert len(result["agent_results"]) == 2
    assert "dev out" in result["final"] and "rev out" in result["final"]


async def test_workflow_approval_allows_and_denies():
    agents = _agents("developer", "reviewer")

    class Approver:
        def __init__(self, allowed: bool) -> None:
            self.allowed = allowed
            self.requests = []

        async def approve(self, request):
            self.requests.append(request)
            return ApprovalDecision(allowed=self.allowed, reason="checked")

    workflow = {
        "id": "dev_review",
        "nodes": [
            {"id": "develop", "kind": "agent", "ref": "developer"},
            {"id": "approve", "kind": "approval", "when": "$state.develop.risk == 'high'"},
            {"id": "review", "kind": "agent", "ref": "reviewer"},
        ],
        "edges": [
            {"from": "develop", "to": "approve", "when": "$state.develop.risk == 'high'"},
            {"from": "approve", "to": "review"},
        ],
    }
    allow_factory = ScriptedFactory(
        {"developer": {"output": "dev", "structured": {"risk": "high"}}, "reviewer": "ok"}
    )
    allowed_workflow = _workflow_registry(
        workflow, agents, allow_factory, approver=Approver(True)
    )
    result = await _run_graph(agents, allow_factory, allowed_workflow)
    assert result["status"] == "ok"
    assert any(item["agent_id"] == "reviewer" for item in result["agent_results"])

    deny_factory = ScriptedFactory(
        {"developer": {"output": "dev", "structured": {"risk": "high"}}, "reviewer": "ok"}
    )
    denied_workflow = _workflow_registry(
        workflow, agents, deny_factory, approver=Approver(False)
    )
    denied = await _run_graph(agents, deny_factory, denied_workflow)
    assert denied["status"] == "approval_required"
    assert "Approval required" in denied["final"]
    assert [item["agent_id"] for item in denied["agent_results"]] == ["developer"]


async def test_workflow_runs_routable_false_member_agents():
    agents = AgentRegistry(
        [
            AgentCard(id="developer", name="Developer"),
            AgentCard(id="reviewer", name="Reviewer"),
        ]
    )
    factory = ScriptedFactory({"developer": "dev", "reviewer": "rev"})
    workflows = _workflow_registry(_base_workflow(), agents, factory)
    graph = build_graph(agents, factory, workflow_registry=workflows)

    result = await graph.ainvoke(
        {
            "request_id": "req-workflow-only",
            "conversation_id": "conv-workflow-only",
            "messages": [{"role": "user", "content": "run workflow"}],
            "explicit_workflow_id": "dev_review",
        },
        config={"configurable": {"thread_id": "conv-workflow-only"}},
    )

    assert result["status"] == "ok"
    assert [item["agent_id"] for item in result["agent_results"]] == [
        "developer",
        "reviewer",
    ]


async def test_graph_ignores_explicit_routable_false_agent():
    agents = AgentRegistry(
        [
            AgentCard(id="general", name="General", routable=True),
            AgentCard(id="developer", name="Developer"),
        ]
    )
    factory = ScriptedFactory({"general": "general reply", "developer": "dev reply"})
    graph = build_graph(agents, factory)

    result = await graph.ainvoke(
        {
            "request_id": "req-explicit-workflow-only",
            "conversation_id": "conv-explicit-workflow-only",
            "messages": [{"role": "user", "content": "go"}],
            "explicit_agent_id": "developer",
        },
        config={"configurable": {"thread_id": "conv-explicit-workflow-only"}},
    )

    assert result["agent_id"] == "general"
    assert result["route"]["reason"] == "priority_fallback"
    assert result["final"] == "general reply"


def test_select_basic_complexity_gate_keeps_simple_on_agent():
    agents = _agents("developer", "reviewer")
    factory = ScriptedFactory({})
    workflow = {
        "id": "dev_review",
        "activation": {"keywords": ["compose"], "priority": 50},
        "nodes": [{"id": "develop", "kind": "agent", "ref": "developer"}],
    }
    workflows = _workflow_registry(workflow, agents, factory)
    simple = select_basic(
        [{"role": "user", "content": "compose a short poem"}],
        agents,
        workflows,
    )
    assert simple.agent_id == "developer"
    complex_request = select_basic(
        [{"role": "user", "content": "compose a plan and then review it"}],
        agents,
        workflows,
    )
    assert complex_request.workflow_id == "dev_review"
    explicit = select_basic(
        [{"role": "user", "content": "compose a short poem"}],
        agents,
        workflows,
        explicit_workflow_id="dev_review",
    )
    assert explicit.workflow_id == "dev_review"


async def test_router_selects_workflow_for_complex_request_only():
    agents = _agents("developer", "reviewer")
    factory = ScriptedFactory({})
    workflow = {
        "id": "dev_review",
        "activation": {"keywords": ["compose"], "priority": 50},
        "nodes": [{"id": "develop", "kind": "agent", "ref": "developer"}],
    }
    workflows = _workflow_registry(workflow, agents, factory)
    router = Router(agents, None, None, _routing_settings(), workflows=workflows)
    simple, _ = await router.route(
        [{"role": "user", "content": "compose a poem"}], explicit=None, sticky=None
    )
    assert simple.agent_id == "developer"
    complex_request, _ = await router.route(
        [{"role": "user", "content": "compose a plan and then review it"}],
        explicit=None,
        sticky=None,
    )
    assert complex_request.workflow_id == "dev_review"


def _routing_settings():
    from app.config import RoutingSettings

    return RoutingSettings()


async def test_workflow_authz_filters_and_rejects_explicit():
    agents = _agents("developer", "reviewer")
    factory = ScriptedFactory({"developer": "dev", "reviewer": "rev"})
    workflows = _workflow_registry(_base_workflow(), agents, factory)
    authorizer = Authorizer(
        SecurityPolicy(
            default="deny",
            authenticated=AccessRule(agents=["developer"], tools=["*"]),
        )
    )
    graph = build_graph(
        agents,
        factory,
        workflow_registry=workflows,
        authorizer=authorizer,
    )
    denied = await graph.ainvoke(
        {
            "request_id": "req-auth-wf",
            "conversation_id": "conv-auth-wf",
            "messages": [{"role": "user", "content": "do it"}],
            "explicit_workflow_id": "dev_review",
        },
        config={
            "configurable": {
                "thread_id": "conv-auth-wf",
                "user": {"user_id": "alice", "auth_method": "forwarded"},
            }
        },
    )
    assert denied["status"] == "forbidden"


def test_workflow_context_handoff_is_compact_and_structured():
    state = {
        "develop": {
            "output": "x" * 9000,
            "structured": {"changed_files": ["app.py"], "status": "ok"},
        },
        "review": {"output": "looks good"},
    }
    messages = _context_messages([{"role": "user", "content": "task"}], state)
    context = messages[-1]["content"]
    assert "changed_files" in context
    assert len(context) < 7000


def test_workflow_eval_cases_are_valid():
    import yaml

    settings = get_settings()
    agents = AgentRegistry.load(settings.agents_dir)
    workflows = WorkflowRegistry.load(settings.workflows_dir, agents=agents)
    valid = {card.id for card in agents.all()} | {
        card.id for card in workflows.all()
    }
    cases = yaml.safe_load(
        (Path(__file__).resolve().parent / "eval" / "workflow_cases.yaml").read_text()
    )
    assert cases
    for case in cases:
        expected = case["expected"]
        expected_ids = [expected] if isinstance(expected, str) else list(expected)
        assert set(expected_ids) <= valid
        decision = select_basic(
            [{"role": "user", "content": case["prompt"]}],
            agents,
            workflows,
        )
        actual = (
            decision.workflow_id
            if decision.workflow_id and not decision.workflow_id.startswith("agent:")
            else decision.agent_id
        )
        assert actual in expected_ids, case["id"]


def test_registry_load_validates_sandbox_profile_and_parallel(tmp_path):
    from app.services.sandbox import SandboxConfig

    agents = _agents("developer", "reviewer")
    factory = ScriptedFactory({})
    workflow = {
        "id": "dev_review",
        "sandbox": "missing",
        "nodes": [{"id": "develop", "kind": "agent", "ref": "developer"}],
    }
    with pytest.raises(ValueError):
        _workflow_registry(
            workflow,
            agents,
            factory,
            sandbox_config=SandboxConfig(),
        )
    parallel_mutating = {
        "id": "dev_review",
        "sandbox": "default",
        "nodes": [
            {"id": "both", "kind": "parallel", "refs": ["developer", "reviewer"]}
        ],
    }
    with pytest.raises(ValueError):
        _workflow_registry(
            parallel_mutating,
            agents,
            factory,
            sandbox_config=SandboxConfig(),
        )


def test_workflow_validation_rejects_branch_edges_and_start_end():
    agents = _agents("developer", "reviewer")
    factory = ScriptedFactory({})
    branch_edge_workflow = {
        "id": "branch_edges",
        "nodes": [
            {"id": "route", "kind": "branch", "default": "review"},
            {"id": "review", "kind": "agent", "ref": "reviewer"},
        ],
        "edges": [{"from": "route", "to": "review"}],
    }
    with pytest.raises(ValueError):
        _workflow_registry(branch_edge_workflow, agents, factory)
    start_end_workflow = {
        "id": "start_end",
        "nodes": [{"id": "review", "kind": "agent", "ref": "reviewer"}],
        "edges": [{"from": "START", "to": "END"}],
    }
    with pytest.raises(ValueError):
        _workflow_registry(start_end_workflow, agents, factory)


async def test_workflow_branch_default_only_routes():
    agents = _agents("developer", "reviewer")
    factory = ScriptedFactory({"developer": "dev", "reviewer": "reviewed"})
    workflow = {
        "id": "dev_review",
        "nodes": [
            {"id": "develop", "kind": "agent", "ref": "developer"},
            {"id": "route", "kind": "branch", "default": "review"},
            {"id": "review", "kind": "agent", "ref": "reviewer"},
        ],
        "edges": [{"from": "develop", "to": "route"}],
    }
    workflows = _workflow_registry(workflow, agents, factory)
    result = await _run_graph(agents, factory, workflows)
    assert [item["agent_id"] for item in result["agent_results"]] == [
        "developer",
        "reviewer",
    ]


def test_workflow_rejects_implicit_concurrency_in_sandboxed_workflow():
    from app.services.sandbox import SandboxConfig

    agents = _agents("developer", "reviewer", "summarizer")
    factory = ScriptedFactory({})
    multi_root = {
        "id": "multi_root",
        "sandbox": "default",
        "nodes": [
            {"id": "a", "kind": "agent", "ref": "developer"},
            {"id": "b", "kind": "agent", "ref": "reviewer"},
        ],
        "edges": [
            {"from": "START", "to": "a"},
            {"from": "START", "to": "b"},
        ],
    }
    with pytest.raises(ValueError):
        _workflow_registry(
            multi_root, agents, factory, sandbox_config=SandboxConfig(allow_local_backend=True)
        )
    fan_out = {
        "id": "fan_out",
        "sandbox": "default",
        "nodes": [
            {"id": "a", "kind": "agent", "ref": "developer"},
            {"id": "b", "kind": "agent", "ref": "reviewer"},
            {"id": "c", "kind": "agent", "ref": "summarizer"},
        ],
        "edges": [
            {"from": "a", "to": "b"},
            {"from": "a", "to": "c"},
        ],
    }
    with pytest.raises(ValueError):
        _workflow_registry(
            fan_out, agents, factory, sandbox_config=SandboxConfig(allow_local_backend=True)
        )


async def test_checkpoint_state_is_reset_between_turns():
    agents = _agents("developer", "reviewer")
    first = {
        "output": "workflow output",
        "agent_id": "developer",
        "status": "ok",
        "usage": {"prompt_tokens": 99},
        "citations": [
            {
                "id": "S1",
                "server": "ragatool",
                "tool": "query_collection",
                "document_id": "doc-1",
                "title": "doc.md",
            }
        ],
    }
    factory = ScriptedFactory(
        {
            "developer": [
                first,
                {
                    "output": "agent output",
                    "agent_id": "developer",
                    "status": "ok",
                    "usage": {"prompt_tokens": 1},
                    "citations": [],
                },
            ],
            "reviewer": {
                "output": "review",
                "agent_id": "reviewer",
                "status": "ok",
                "usage": {"prompt_tokens": 2},
                "citations": [],
            },
        }
    )
    workflows = _workflow_registry(_base_workflow(), agents, factory)
    graph = build_graph(agents, factory, workflow_registry=workflows)
    config = {"configurable": {"thread_id": "conv-reset"}}
    result = await graph.ainvoke(
        {
            "request_id": "req-1",
            "conversation_id": "conv-reset",
            "messages": [{"role": "user", "content": "run workflow"}],
            "explicit_workflow_id": "dev_review",
        },
        config=config,
    )
    assert len(result["workflow_results"]) == 2
    second = await graph.ainvoke(
        {
            "request_id": "req-2",
            "conversation_id": "conv-reset",
            "messages": [{"role": "user", "content": "say hi"}],
            "explicit_agent_id": "developer",
        },
        config=config,
    )
    assert second["route"]["reason"] == "explicit"
    assert second["workflow_results"] == []
    assert [item["agent_id"] for item in second["agent_results"]] == ["developer"]
    assert second["final"] == "agent output"
    assert second["citations"] == []


async def test_inner_workflow_timeout_is_not_reported_as_workflow_timeout():
    agents = _agents("developer")

    class TimeoutAgent:
        def __init__(self, card, bundle=None):
            self.card = card

        async def run(self, messages):
            raise TimeoutError("upstream timed out")

        async def astream_chunks(self, messages):
            raise TimeoutError("upstream timed out")
            yield {}

    class TimeoutFactory:
        def build(self, card, bundle=None, **kwargs):
            return TimeoutAgent(card, bundle)

    agents = _agents("developer")
    factory = TimeoutFactory()
    workflow = {
        "id": "timeout_workflow",
        "nodes": [{"id": "develop", "kind": "agent", "ref": "developer"}],
        "execution": {"max_steps": 2, "timeout_seconds": 60},
    }
    workflows = _workflow_registry(workflow, agents, factory)
    graph = build_graph(agents, factory, workflow_registry=workflows)
    with pytest.raises(TimeoutError):
        await graph.ainvoke(
            {
                "request_id": "req-timeout",
                "conversation_id": "conv-timeout",
                "messages": [{"role": "user", "content": "do it"}],
                "explicit_workflow_id": "timeout_workflow",
            },
            config={"configurable": {"thread_id": "conv-timeout"}},
        )


async def test_workflow_citation_rewrite_and_single_footer():
    agents = _agents("developer", "reviewer")
    citation_a = {
        "id": "S1",
        "server": "ragatool",
        "tool": "query_collection",
        "document_id": "doc-a",
        "title": "a.md",
        "source": "a.md",
        "url": None,
        "metadata": {},
    }
    citation_b = {**citation_a, "document_id": "doc-b", "title": "b.md", "source": "b.md"}
    factory = ScriptedFactory(
        {
            "developer": {
                "output": "See [S1].\n\nSources:\n- [S1] a.md",
                "citations": [citation_a],
            },
            "reviewer": {
                "output": "Also [S1].\n\nSources:\n- [S1] b.md",
                "citations": [citation_b],
            },
        }
    )
    workflows = _workflow_registry(_base_workflow(), agents, factory)
    result = await _run_graph(agents, factory, workflows)
    final = result["final"]
    assert final.count("Sources:") == 1
    assert "See [S1]." in final
    assert "Also [S2]." in final
    assert [citation["id"] for citation in result["citations"]] == ["S1", "S2"]
    assert "[S1] a.md" in final and "[S2] b.md" in final


async def test_workflow_citations_off_only_when_user_asks():
    agents = AgentRegistry(
        [
            AgentCard(
                id="developer",
                name="Developer",
                execution={"citations": "off"},
            ),
            AgentCard(
                id="reviewer",
                name="Reviewer",
                execution={"citations": "off"},
            ),
        ]
    )
    citation = {
        "id": "S1",
        "server": "ragatool",
        "tool": "query_collection",
        "document_id": "doc-a",
        "title": "a.md",
        "source": "a.md",
        "url": None,
        "metadata": {},
    }
    factory = ScriptedFactory(
        {
            "developer": {"output": "dev", "citations": [citation]},
            "reviewer": {"output": "rev", "citations": [citation]},
        }
    )
    workflows = _workflow_registry(_base_workflow(), agents, factory)
    graph = build_graph(agents, factory, workflow_registry=workflows)

    off = await graph.ainvoke(
        {
            "request_id": "req-off",
            "conversation_id": "conv-off",
            "messages": [{"role": "user", "content": "do the task"}],
            "explicit_workflow_id": "dev_review",
        },
        config={"configurable": {"thread_id": "conv-off"}},
    )
    assert "Sources:" not in off["final"]

    on = await graph.ainvoke(
        {
            "request_id": "req-on",
            "conversation_id": "conv-on",
            "messages": [{"role": "user", "content": "do the task with sources"}],
            "explicit_workflow_id": "dev_review",
        },
        config={"configurable": {"thread_id": "conv-on"}},
    )
    assert "Sources:\n- [S1] a.md" in on["final"]


async def test_workflow_node_authz_denial_is_audited(caplog):
    agents = _agents("developer", "reviewer")
    factory = ScriptedFactory({"developer": "dev", "reviewer": "rev"})
    authorizer = Authorizer(
        SecurityPolicy(
            default="deny",
            authenticated=AccessRule(agents=["developer"], tools=["*"]),
        )
    )
    workflows = _workflow_registry(
        _base_workflow(), agents, factory, authorizer=authorizer
    )
    graph = build_graph(agents, factory, workflow_registry=workflows)
    with caplog.at_level(logging.INFO, logger="brass.audit"):
        result = await graph.ainvoke(
            {
                "request_id": "req-wf",
                "conversation_id": "conv-wf",
                "messages": [{"role": "user", "content": "do the task"}],
                "explicit_workflow_id": "dev_review",
            },
            config={
                "configurable": {
                    "thread_id": "conv-wf",
                    "user": {"user_id": "alice", "auth_method": "forwarded"},
                }
            },
        )
    # The graph above had no outer authorizer, but the registry runner denied the
    # reviewer node and emitted an audited security event.
    assert result["status"] == "forbidden"
    records = [
        json.loads(r.getMessage().removeprefix("audit "))
        for r in caplog.records
        if r.name == "brass.audit"
    ]
    assert any(
        record.get("event") == "authorization_denial"
        and record.get("workflow_id") == "dev_review"
        and record.get("node_id") == "review"
        for record in records
    )


def test_workflow_models_reject_unknown_keys_and_empty_node_ids():
    agents = _agents("developer")
    factory = ScriptedFactory({})
    with pytest.raises(ValueError):
        _workflow_registry(
            {
                "id": "unknown_key",
                "nodes": [{"id": "a", "kind": "agent", "ref": "developer"}],
                "unexpected": True,
            },
            agents,
            factory,
        )
    with pytest.raises(ValueError):
        _workflow_registry(
            {"id": "empty_node", "nodes": [{"id": "  ", "kind": "agent", "ref": "developer"}]},
            agents,
            factory,
        )


def test_expression_resolve_path_does_not_expose_object_attributes():
    assert not evaluate_condition(
        "$state.x.__class__ == 'str'", {"x": "abc"}
    )
    assert evaluate_condition("$state.x == 'abc'", {"x": "abc"})


async def test_workflow_runtime_expression_error_is_contained():
    agents = _agents("developer", "reviewer")
    factory = ScriptedFactory(
        {
            "developer": {"output": "dev", "structured": {"risk": "high"}},
            "reviewer": "reviewed",
        }
    )
    workflow = {
        "id": "dev_review",
        "nodes": [
            {"id": "develop", "kind": "agent", "ref": "developer"},
            {
                "id": "route",
                "kind": "branch",
                "cases": [{"when": "$state.develop.risk > 1", "to": "review"}],
                "default": "END",
            },
            {"id": "review", "kind": "agent", "ref": "reviewer"},
        ],
        "edges": [{"from": "develop", "to": "route"}],
    }
    workflows = _workflow_registry(workflow, agents, factory)
    result = await _run_graph(agents, factory, workflows)
    assert result["status"] == "failed"
    assert "expression failed" in result["final"]


async def test_workflow_stops_after_forbidden_node():
    agents = _agents("developer", "reviewer")
    factory = ScriptedFactory(
        {
            "developer": {
                "output": "no",
                "status": "forbidden",
            },
            "reviewer": "should not run",
        }
    )
    workflows = _workflow_registry(_base_workflow(), agents, factory)
    result = await _run_graph(agents, factory, workflows)
    assert result["status"] == "forbidden"
    assert [agent.card.id for agent in factory.agents] == ["developer"]


async def test_parallel_gather_cancels_siblings_on_failure():
    agents = _agents("developer", "reviewer")
    slow_cancelled = {"value": False}

    class RaisingAgent:
        def __init__(self, card, bundle=None):
            self.card = card

        async def run(self, messages):
            raise RuntimeError("boom")

        async def astream_chunks(self, messages):
            raise RuntimeError("boom")
            yield {}

    class SlowAgent:
        def __init__(self, card, bundle=None):
            self.card = card

        async def run(self, messages):
            try:
                await asyncio.sleep(10)
            except asyncio.CancelledError:
                slow_cancelled["value"] = True
                raise
            return {"output": "late", "agent_id": self.card.id, "status": "ok"}

        async def astream_chunks(self, messages):
            result = await self.run(messages)
            yield result

    class Factory:
        def build(self, card, bundle=None, **kwargs):
            if card.id == "developer":
                return RaisingAgent(card, bundle)
            return SlowAgent(card, bundle)

    workflow = {
        "id": "dev_review",
        "nodes": [
            {
                "id": "both",
                "kind": "parallel",
                "refs": ["developer", "reviewer"],
                "read_only": True,
            }
        ],
    }
    workflows = _workflow_registry(workflow, agents, Factory())
    graph = build_graph(agents, Factory(), workflow_registry=workflows)
    with pytest.raises(RuntimeError):
        await graph.ainvoke(
            {
                "request_id": "req-par",
                "conversation_id": "conv-par",
                "messages": [{"role": "user", "content": "go"}],
                "explicit_workflow_id": "dev_review",
            },
            config={"configurable": {"thread_id": "conv-par"}},
        )
    assert slow_cancelled["value"] is True


async def test_workflow_approval_exception_fails_closed():
    agents = _agents("developer", "reviewer")

    class BrokenApprover:
        async def approve(self, request):
            raise RuntimeError("approver down")

    factory = ScriptedFactory({"developer": "dev", "reviewer": "rev"})
    workflow = {
        "id": "dev_review",
        "nodes": [
            {"id": "develop", "kind": "agent", "ref": "developer"},
            {"id": "approve", "kind": "approval", "reason": "needs signoff"},
            {"id": "review", "kind": "agent", "ref": "reviewer"},
        ],
        "edges": [
            {"from": "develop", "to": "approve"},
            {"from": "approve", "to": "review"},
        ],
    }
    workflows = _workflow_registry(
        workflow, agents, factory, approver=BrokenApprover()
    )
    result = await _run_graph(agents, factory, workflows)
    assert result["status"] == "approval_required"
    assert [agent.card.id for agent in factory.agents] == ["developer"]


async def test_stale_config_checkpoint_is_rejected():
    agents = _agents("developer", "reviewer")
    factory = ScriptedFactory({"developer": "dev", "reviewer": "rev"})
    workflows = _workflow_registry(_base_workflow(), agents, factory)
    workflows.config_version = "v1"
    graph = build_graph(agents, factory, workflow_registry=workflows)
    config = {"configurable": {"thread_id": "conv-stale"}}
    first = await graph.ainvoke(
        {
            "request_id": "req-stale-1",
            "conversation_id": "conv-stale",
            "messages": [{"role": "user", "content": "run"}],
            "explicit_workflow_id": "dev_review",
        },
        config=config,
    )
    assert first["config_version"] == "v1"
    workflows.config_version = "v2"
    second = await graph.ainvoke(
        {
            "request_id": "req-stale-2",
            "conversation_id": "conv-stale",
            "messages": [{"role": "user", "content": "again"}],
        },
        config=config,
    )
    assert second["status"] == "stale_config"
    assert "Configuration changed" in second["final"]


async def test_workflow_stream_has_terminal_and_usage_frames():
    agents = _agents("developer", "reviewer")
    factory = ScriptedFactory(
        {
            "developer": {
                "output": "dev",
                "status": "ok",
                "usage": {"prompt_tokens": 3, "completion_tokens": 2},
            },
            "reviewer": {
                "output": "rev",
                "status": "ok",
                "usage": {"prompt_tokens": 4, "completion_tokens": 1},
            },
        }
    )
    workflows = _workflow_registry(_base_workflow(), agents, factory)
    graph = build_graph(agents, factory, workflow_registry=workflows)
    chunks = [
        chunk
        async for chunk in graph.astream(
            {
                "request_id": "req-stream-wf",
                "conversation_id": "conv-stream-wf",
                "stream": True,
                "messages": [{"role": "user", "content": "run"}],
                "explicit_workflow_id": "dev_review",
            },
            config={"configurable": {"thread_id": "conv-stream-wf"}},
            stream_mode="custom",
        )
    ]
    assert any(
        chunk.get("choices")
        and chunk["choices"][0].get("finish_reason") == "stop"
        for chunk in chunks
    )
    usage = [chunk["usage"] for chunk in chunks if "usage" in chunk]
    assert usage and usage[0]["prompt_tokens"] == 7
    assert usage[0]["completion_tokens"] == 3


async def test_workflow_citation_edge_cases_rewrite_result_ids():
    agents = _agents("developer", "reviewer")
    citation_a = {
        "id": "S1",
        "server": "",
        "tool": "",
        "document_id": "",
        "title": "A",
        "source": "a",
        "url": None,
        "metadata": {},
    }
    citation_b = {**citation_a, "title": "B", "source": "b"}
    factory = ScriptedFactory(
        {
            "developer": {"output": "One [S1].", "citations": [citation_a]},
            "reviewer": {"output": "Two [S1].", "citations": [citation_b]},
        }
    )
    workflows = _workflow_registry(_base_workflow(), agents, factory)
    result = await _run_graph(agents, factory, workflows)
    assert [citation["id"] for citation in result["citations"]] == ["S1", "S2"]
    assert result["workflow_results"][0]["citations"][0]["id"] == "S1"
    assert result["workflow_results"][1]["citations"][0]["id"] == "S2"
    assert "Two [S2]." in result["final"]


@pytest.mark.asyncio
async def test_agent_run_reports_sandbox_id_via_callback():
    from app.services.sandbox import SandboxConfig, SandboxManager

    registry = AgentRegistry(
        [
            AgentCard(
                id="developer",
                name="Developer",
                routable=True,
                resources={"sandbox": "default"},
            )
        ]
    )
    factory = ScriptedFactory({"developer": "ok"})
    sandbox_manager = SandboxManager(SandboxConfig(allow_local_backend=True))
    graph = build_graph(
        registry,
        factory,
        sandbox_manager=sandbox_manager,
    )
    seen: list[str] = []
    result = await graph.ainvoke(
        {
            "request_id": "req-sbx-cb",
            "conversation_id": "conv-sbx-cb",
            "messages": [{"role": "user", "content": "go"}],
            "explicit_agent_id": "developer",
        },
        config={
            "configurable": {
                "thread_id": "conv-sbx-cb",
                "sandbox_callback": seen.append,
            }
        },
    )
    assert result["sandbox_id"]
    assert seen == [result["sandbox_id"]]
    assert sandbox_manager.get(result["sandbox_id"]) is None
