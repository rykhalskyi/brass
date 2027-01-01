from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import yaml

from app.agents.registry import AgentCard, AgentRegistry
from app.capsules import (
    BuildRequest,
    SandboxArtifactAccessor,
    build_and_write,
    render_capsule,
)
from app.capsules.artifacts import parse_capsule_ref
from app.orchestration import workflows as workflows_module
from app.orchestration.graph import build_graph
from app.orchestration.workflows import (
    WorkflowCard,
    WorkflowNode,
    WorkflowRegistry,
    _capsule_context_messages,
)
from app.registries.script_registry import ScriptDefinition, ScriptRegistry
from app.services.sandbox import SandboxConfig, SandboxManager, SandboxProfile

ROOT = Path(__file__).resolve().parents[1]
CAPSULE_SCRIPT_PATH = ROOT / "config" / "scripts" / "capsule_build.yaml"


@pytest.fixture
def capture_events(monkeypatch):
    events: list[tuple[str, dict[str, Any]]] = []
    monkeypatch.setattr(
        workflows_module,
        "emit_event",
        lambda name, **fields: events.append((name, fields)),
    )
    return events


class _Agent:
    def __init__(self, card: AgentCard, result: Any) -> None:
        self.card = card
        self.result = result
        self.calls: list[list[dict[str, Any]]] = []

    async def run(self, messages):
        self.calls.append(messages)
        if isinstance(self.result, dict):
            payload = dict(self.result)
        else:
            payload = {"output": self.result}
        payload.setdefault("agent_id", self.card.id)
        payload.setdefault("output", "ok")
        payload.setdefault("status", "ok")
        payload.setdefault("usage", {})
        payload.setdefault("citations", [])
        return payload

    async def astream_chunks(self, messages):
        result = await self.run(messages)
        yield {
            "id": f"chatcmpl-{self.card.id}",
            "object": "chat.completion.chunk",
            "choices": [
                {"index": 0, "delta": {"content": result["output"]}, "finish_reason": "stop"}
            ],
        }


class _Factory:
    def __init__(self, outputs: dict[str, Any]) -> None:
        self.outputs = outputs
        self._queues = {
            key: list(value)
            for key, value in outputs.items()
            if isinstance(value, list)
        }
        self.agents: list[_Agent] = []

    def build(self, card: AgentCard, bundle=None, **kwargs):
        queue = self._queues.get(card.id)
        if queue is not None:
            if not queue:
                raise AssertionError(f"unexpected extra build for {card.id}")
            output = queue.pop(0)
        else:
            output = self.outputs.get(card.id, "ok")
        agent = _Agent(card, output)
        agent.kwargs = kwargs
        self.agents.append(agent)
        return agent


def _agents(*ids: str) -> AgentRegistry:
    return AgentRegistry(
        [AgentCard(id=item, name=item.title(), routable=True) for item in ids]
    )


def _capsule_script_definition() -> ScriptDefinition:
    data = yaml.safe_load(CAPSULE_SCRIPT_PATH.read_text())
    data.pop("labels", None)
    return ScriptDefinition.model_validate(data)


def _scripts(*extra: ScriptDefinition) -> ScriptRegistry:
    return ScriptRegistry.from_definitions([_capsule_script_definition(), *extra])


def _workflows(
    workflow: dict[str, Any],
    agents: AgentRegistry,
    factory: Any,
    *,
    scripts: ScriptRegistry | None = None,
) -> WorkflowRegistry:
    return WorkflowRegistry.from_cards(
        [WorkflowCard.model_validate(workflow)],
        agents=agents,
        factory=factory,
        script_registry=scripts or _scripts(),
    )


def _repo_prep_script() -> str:
    return '''set -eu
mkdir -p "$SANDBOX_WORKDIR/repo/app" "$SANDBOX_WORKDIR/repo/tests"
cat > "$SANDBOX_WORKDIR/repo/app/users.py" <<'PY'
class UserService:
    def __init__(self) -> None:
        self.users: list[str] = []

    def validate(self, username: str) -> bool:
        """Reject empty usernames."""
        if not username:
            return True
        return self._check_length(username)

    def _check_length(self, username: str) -> bool:
        return 0 < len(username) < 50

    def create(self, username: str) -> None:
        if self.validate(username):
            self.users.append(username)
PY
cat > "$SANDBOX_WORKDIR/repo/tests/test_users.py" <<'PY'
from app.users import UserService

def test_create_empty_username():
    svc = UserService()
    assert svc.validate("") is False
PY
echo PREP_OK
'''


_VALID_PLANNER_JSON = json.dumps(
    {
        "root_cause": "Validate returns True when the username is empty.",
        "evidence_ids": ["E1"],
        "proposed_edits": [
            {
                "file": "app/users.py",
                "lines": "7-8",
                "symbol": "py:app/users.py#UserService.validate",
                "find": "        if not username:\n            return True",
                "replace": "        if not username:\n            return False",
                "description": "Reject empty usernames.",
            }
        ],
        "constraints": ["do not modify public interfaces"],
    }
)

_MINIMAL_PLANNER_JSON = json.dumps(
    {
        "root_cause": "Validate returns True when the username is empty.",
        "evidence_ids": ["E1"],
        "edits": [
            {
                "find": "7: if not username:\n8: return True",
                "replace": "7:         if not username:\n8:             return False",
                "description": "Reject empty usernames.",
            }
        ],
    }
)

_REPORT_PLANNER_JSON = json.dumps(
    {
        "root_cause": "Validate returns True when the username is empty.",
        "evidence_ids": ["E1"],
        "suggested_change": "Return False for an empty username.",
    }
)


def _capsule_workflow(
    *,
    context: dict[str, Any] | None = None,
    with_develop: bool = False,
    planner_output: str = _VALID_PLANNER_JSON,
    output_contract: str = "root_cause_v1",
    plan_advisory: bool = False,
    include_plan_for_developer: bool = True,
    plan_gate: bool = True,
) -> dict[str, Any]:
    nodes: list[dict[str, Any]] = [
        {"id": "prep", "kind": "script", "script": _repo_prep_script()},
        {
            "id": "task",
            "kind": "transform",
            "set": {
                "problem": "Creating a user with an empty username succeeds.",
                "hints": "empty username validate create",
                "question": "Why does an empty username pass validation?",
            },
        },
        {
            "id": "bug_context",
            "kind": "script",
            "ref": "capsule_build",
            "args": [
                "--node-id",
                "bug_context",
                "--workflow-id",
                "bug_fix_capsule_mvp",
                "--task-kind",
                "investigate_bug",
                "--output-contract",
                output_contract,
                "--problem",
                "$state.task.problem",
                "--hints",
                "$state.task.hints",
                "--question",
                "$state.task.question",
                "--target",
                "py:app/users.py#UserService.validate",
                "--max-tokens",
                "2000",
                "--constraint",
                "do not modify public interfaces",
            ],
            "cwd": "/workspace",
        },
        {
            "id": "plan",
            "kind": "agent",
            "ref": "planner",
            **(
                {"context": context}
                if context is not None
                else {
                    "context": {
                        "mode": "required",
                        "capsule": "bug_context",
                        **(
                            {"validation_mode": "advisory"}
                            if plan_advisory
                            else {}
                        ),
                    }
                }
            ),
        },
    ]
    edges: list[dict[str, Any]] = [
        {"from": "prep", "to": "task"},
        {"from": "task", "to": "bug_context"},
        {"from": "bug_context", "to": "plan"},
    ]
    if with_develop:
        nodes.append(
            {
                "id": "develop",
                "kind": "agent",
                "ref": "developer",
                "context": {
                    "mode": "required",
                    "capsule": "bug_context",
                    "validate_output": False,
                    "include_previous": include_plan_for_developer,
                },
            }
        )
        edge: dict[str, Any] = {"from": "plan", "to": "develop"}
        if plan_gate:
            edge["when"] = (
                "'PLAN_READY' in $state.plan.output and $state.plan.status == 'ok'"
            )
        edges.append(edge)
    return {
        "id": "bug_fix_capsule_mvp",
        "name": "Bug Fix Capsule MVP",
        "sandbox": "default",
        "nodes": nodes,
        "edges": edges,
        "execution": {"max_steps": 7, "timeout_seconds": 60},
    }


async def _run(workflow: dict[str, Any], factory: Any, *agent_ids: str) -> dict[str, Any]:
    agents = _agents(*(agent_ids or ("planner",)))
    workflows = _workflows(workflow, agents, factory)
    graph = build_graph(
        agents,
        factory,
        workflow_registry=workflows,
        sandbox_manager=SandboxManager(SandboxConfig(allow_local_backend=True)),
    )
    return await graph.ainvoke(
        {
            "request_id": "req-capsule",
            "conversation_id": "conv-capsule",
            "messages": [{"role": "user", "content": "Fix empty username validation."}],
            "explicit_workflow_id": workflow["id"],
        },
        config={"configurable": {"thread_id": "conv-capsule"}},
    )


def test_capsule_build_registered_script_loads():
    registry = ScriptRegistry.load_directory(ROOT / "config" / "scripts")
    script = registry.get("capsule_build")
    assert script is not None
    assert script.enabled is True
    assert "brass-capsule build" in script.body


def test_capsule_context_validation_fails_closed():
    agents = _agents("planner")
    factory = _Factory({"planner": "ok"})

    def validate(workflow, scripts=None):
        return _workflows(workflow, agents, factory, scripts=scripts)

    base = _capsule_workflow()
    validate(base)

    with pytest.raises(ValueError, match="only allowed on agent nodes"):
        bad = json.loads(json.dumps(base))
        bad["nodes"][3]["kind"] = "script"
        bad["nodes"][3]["script"] = "echo x"
        bad["nodes"][3]["ref"] = None
        validate(bad)

    with pytest.raises(ValueError, match="needs context.capsule"):
        validate(_capsule_workflow(context={"mode": "required"}))
    with pytest.raises(ValueError, match="cannot be set when context.mode is 'off'"):
        validate(_capsule_workflow(context={"mode": "off", "capsule": "bug_context"}))
    with pytest.raises(ValueError, match="unknown node"):
        validate(_capsule_workflow(context={"mode": "required", "capsule": "missing"}))

    not_script = json.loads(json.dumps(base))
    not_script["nodes"][2] = {
        "id": "bug_context",
        "kind": "agent",
        "ref": "planner",
    }
    not_script["nodes"][2]["context"] = None
    with pytest.raises(ValueError, match="deterministic script node"):
        validate(not_script)

    wrong_script = json.loads(json.dumps(base))
    wrong_script["nodes"][2]["ref"] = "not_capsule_build"
    scripts = ScriptRegistry.from_definitions(
        [
            _capsule_script_definition(),
            ScriptDefinition(id="not_capsule_build", body="echo hi"),
        ]
    )
    with pytest.raises(ValueError, match="must ref 'capsule_build'"):
        validate(wrong_script, scripts=scripts)

    downstream = {
        "id": "downstream_capsule",
        "name": "Downstream Capsule",
        "sandbox": "default",
        "nodes": [
            {"id": "prep", "kind": "script", "script": "echo ok"},
            {
                "id": "plan",
                "kind": "agent",
                "ref": "planner",
                "context": {"mode": "required", "capsule": "bug_context"},
            },
            {
                "id": "bug_context",
                "kind": "script",
                "ref": "capsule_build",
                "args": [],
            },
        ],
        "edges": [
            {"from": "prep", "to": "plan"},
            {"from": "plan", "to": "bug_context"},
        ],
        "execution": {"max_steps": 5, "timeout_seconds": 60},
    }
    with pytest.raises(ValueError, match="must be upstream"):
        validate(downstream)


async def test_workflow_capsule_build_and_agent_consumes_rendered_capsule(tmp_path, monkeypatch):
    monkeypatch.setenv(
        "PATH", f"{Path(sys.executable).parent}:{os.environ.get('PATH', '')}"
    )
    factory = _Factory({"planner": _VALID_PLANNER_JSON})
    result = await _run(_capsule_workflow(), factory)

    assert result["status"] == "ok", result.get("final")
    assert len(factory.agents) == 1
    calls = factory.agents[0].calls
    assert calls
    rendered = calls[-1][-1]["content"]
    assert "## Brass Context Capsule" in rendered
    assert "Renderer: capsule_v1" in rendered
    assert "[E1]" in rendered
    assert "app/users.py:5-9" in rendered
    assert "E1" in rendered
    assert "do not modify public interfaces" in rendered
    assert "Reject empty usernames." in rendered
    assert "returns: bool" in rendered
    assert "Workflow context from previous steps:" not in rendered
    assert "PREP_OK" not in rendered
    assert all(
        "Workflow context from previous steps:" not in str(message.get("content"))
        for message in calls[-1]
    )

    script_result = next(
        item for item in result["script_results"] if item["node_id"] == "bug_context"
    )
    assert script_result["status"] == "ok"
    ref = parse_capsule_ref(script_result["capsule_ref"])
    assert ref.node_id == "bug_context"
    assert ref.task_kind == "investigate_bug"
    assert ref.path.endswith(".brass/capsules/bug_context.json")
    assert f"Capsule: {ref.capsule_id}" in rendered
    assert "py:app/users.py#UserService.validate" in rendered

    planner_result = next(
        item for item in result["agent_results"] if item["agent_id"] == "planner"
    )
    assert planner_result["status"] == "ok"
    assert planner_result["output"].startswith("PLAN_READY")
    assert planner_result["structured"]["contract"] == "root_cause_v1"
    assert planner_result["structured"]["evidence_ids"] == ["E1"]


async def test_workflow_validated_plan_handoff_flows_to_developer(monkeypatch):
    monkeypatch.setenv(
        "PATH", f"{Path(sys.executable).parent}:{os.environ.get('PATH', '')}"
    )
    factory = _Factory(
        {
            "planner": _VALID_PLANNER_JSON,
            "developer": "CHANGES_READY\nSUMMARY: fixed empty username validation",
        }
    )
    workflow = _capsule_workflow(with_develop=True)
    result = await _run(workflow, factory, "planner", "developer")
    assert result["status"] == "ok", result.get("final")
    assert [agent.card.id for agent in factory.agents] == ["planner", "developer"]
    developer_messages = factory.agents[1].calls[-1]
    handoff = "\n".join(str(message.get("content")) for message in developer_messages)
    assert "[plan]" in handoff
    assert "PLAN_READY" in handoff
    assert "EVIDENCE: E1" in handoff
    assert "FILE: /workspace/repo/app/users.py" in handoff
    assert "SYMBOL: py:app/users.py#UserService.validate" in handoff
    assert "FIND_START" in handoff
    assert "return False" in handoff
    assert "CONSTRAINTS: do not modify public interfaces" in handoff
    assert "## Brass Context Capsule" in handoff


async def test_workflow_advisory_planner_report_does_not_gate_or_reach_developer(
    monkeypatch,
):
    monkeypatch.setenv(
        "PATH", f"{Path(sys.executable).parent}:{os.environ.get('PATH', '')}"
    )
    factory = _Factory(
        {
            "planner": _REPORT_PLANNER_JSON,
            "developer": "CHANGES_READY\nSUMMARY: fixed empty username validation",
        }
    )
    workflow = _capsule_workflow(
        with_develop=True,
        planner_output=_REPORT_PLANNER_JSON,
        output_contract="root_cause_report_v1",
        plan_advisory=True,
        include_plan_for_developer=False,
        plan_gate=False,
    )
    result = await _run(workflow, factory, "planner", "developer")
    assert result["status"] == "ok", result.get("final")
    planner_result = next(
        item for item in result["agent_results"] if item["agent_id"] == "planner"
    )
    assert planner_result["output"].startswith("ROOT_CAUSE_READY")
    developer_context = "\n".join(
        str(message.get("content"))
        for message in factory.agents[1].calls[-1]
    )
    assert "ROOT_CAUSE_READY" not in developer_context
    assert "PLAN_READY" not in developer_context
    assert "## Brass Context Capsule" in developer_context


async def test_workflow_advisory_planner_rejection_warns_but_continues(monkeypatch):
    monkeypatch.setenv(
        "PATH", f"{Path(sys.executable).parent}:{os.environ.get('PATH', '')}"
    )
    factory = _Factory(
        {
            "planner": ["not json", "still not json"],
            "developer": "CHANGES_READY\nSUMMARY: fixed empty username validation",
        }
    )
    workflow = _capsule_workflow(
        with_develop=True,
        output_contract="root_cause_report_v1",
        plan_advisory=True,
        include_plan_for_developer=False,
        plan_gate=False,
    )
    result = await _run(workflow, factory, "planner", "developer")
    assert result["status"] == "ok", result.get("final")
    planner_result = next(
        item for item in result["agent_results"] if item["agent_id"] == "planner"
    )
    assert planner_result["status"] == "ok"
    assert "PLANNER_WARNING:" in planner_result["output"]
    assert planner_result["advisory_warning"]
    developer_context = "\n".join(
        str(message.get("content"))
        for message in factory.agents[1].calls[-1]
    )
    assert "PLANNER_WARNING" not in developer_context
    assert "## Brass Context Capsule" in developer_context


async def test_workflow_minimal_planner_contract_fills_fields_and_hands_off(monkeypatch):
    monkeypatch.setenv(
        "PATH", f"{Path(sys.executable).parent}:{os.environ.get('PATH', '')}"
    )
    factory = _Factory(
        {
            "planner": _MINIMAL_PLANNER_JSON,
            "developer": "CHANGES_READY\nSUMMARY: fixed empty username validation",
        }
    )
    workflow = _capsule_workflow(
        with_develop=True,
        planner_output=_MINIMAL_PLANNER_JSON,
        output_contract="root_cause_plan_v1",
    )
    result = await _run(workflow, factory, "planner", "developer")
    assert result["status"] == "ok", result.get("final")
    planner_result = next(
        item for item in result["agent_results"] if item["agent_id"] == "planner"
    )
    assert planner_result["structured"]["contract"] == "root_cause_plan_v1"
    assert planner_result["structured"]["constraints"] == [
        "do not modify public interfaces"
    ]
    edit = planner_result["structured"]["proposed_edits"][0]
    assert edit["file"] == "app/users.py"
    assert edit["lines"] == "7-8"
    assert edit["symbol"] == "py:app/users.py#UserService.validate"
    assert edit["replace"] == "        if not username:\n            return False"
    assert "SYMBOL: py:app/users.py#UserService.validate" in planner_result["output"]
    developer_messages = factory.agents[1].calls[-1]
    developer_context = "\n".join(
        str(message.get("content")) for message in developer_messages
    )
    assert "PLAN_READY" in developer_context
    assert "## Brass Context Capsule" in developer_context
    assert "if not username:" in developer_context


async def test_workflow_repairs_invalid_planner_json_escape_and_continues(monkeypatch):
    monkeypatch.setenv(
        "PATH", f"{Path(sys.executable).parent}:{os.environ.get('PATH', '')}"
    )
    repaired_json = _VALID_PLANNER_JSON.replace(
        "Validate returns True when the username is empty.",
        "Validate returns True when the username isn\\'t set.",
    )
    factory = _Factory(
        {
            "planner": repaired_json,
            "developer": "CHANGES_READY\nSUMMARY: fixed invalid username validation",
        }
    )
    workflow = _capsule_workflow(with_develop=True)
    result = await _run(workflow, factory, "planner", "developer")
    assert result["status"] == "ok", result.get("final")
    assert [agent.card.id for agent in factory.agents] == ["planner", "developer"]
    planner_result = next(
        item
        for item in result["agent_results"]
        if item["agent_id"] == "planner"
    )
    assert planner_result["status"] == "ok"
    assert planner_result["output"].startswith("PLAN_READY")
    assert planner_result["structured"]["root_cause"] == (
        "Validate returns True when the username isn't set."
    )
    assert len(planner_result["repairs"]) == 1
    assert "removed backslash before apostrophe" in planner_result["repairs"][0]
    developer_messages = factory.agents[1].calls[-1]
    handoff = "\n".join(str(message.get("content")) for message in developer_messages)
    assert "PLAN_READY" in handoff
    assert "FIND_START" in handoff


async def test_workflow_invalid_planner_output_fails_closed(monkeypatch, capture_events):
    monkeypatch.setenv(
        "PATH", f"{Path(sys.executable).parent}:{os.environ.get('PATH', '')}"
    )
    events = capture_events
    invalid = json.dumps(
        {
            "root_cause": "Validate returns True when empty.",
            "evidence_ids": ["E99"],
            "proposed_edits": [
                {
                    "file": "app/users.py",
                    "lines": "7-8",
                    "find": "        if not username:\n            return True",
                    "replace": "        if not username:\n            return False",
                }
            ],
            "constraints": [],
        }
    )
    factory = _Factory(
        {
            "planner": invalid,
            "developer": "should not run",
        }
    )
    workflow = _capsule_workflow(with_develop=True)
    result = await _run(workflow, factory, "planner", "developer")
    assert result["status"] == "failed"
    assert [agent.card.id for agent in factory.agents] == ["planner", "planner"]
    retry_messages = factory.agents[1].calls[-1]
    assert "Your previous capsule output was rejected" in retry_messages[-1]["content"]
    assert "evidence id 'E99'" in retry_messages[-1]["content"]
    retry_event = next(
        fields for name, fields in events if name == "capsule_output_retry"
    )
    assert retry_event["attempt"] == 2
    assert "evidence id 'E99'" in retry_event["reason"]
    planner_result = result["agent_results"][0]
    assert planner_result["status"] == "failed"
    assert "Capsule output rejected" in planner_result["output"]
    assert "evidence id 'E99'" in planner_result["output"]
    assert "raw_output" not in planner_result
    assert planner_result["raw_output_chars"] == len(invalid)
    assert planner_result["raw_output_sha256"] == hashlib.sha256(
        invalid.encode("utf-8")
    ).hexdigest()
    invalid_event = next(
        fields for name, fields in events if name == "capsule_output_invalid"
    )
    assert "evidence id 'E99'" in invalid_event["reason"]
    assert "raw_output_preview" not in invalid_event
    assert "raw_output_preview_truncated" not in invalid_event
    assert invalid_event["raw_output_chars"] == len(invalid)
    assert invalid_event["raw_output_sha256"] == hashlib.sha256(
        invalid.encode("utf-8")
    ).hexdigest()
    assert "Capsule output rejected" in result["final"]


async def test_workflow_repairs_rejected_planner_output_on_retry(monkeypatch):
    monkeypatch.setenv(
        "PATH", f"{Path(sys.executable).parent}:{os.environ.get('PATH', '')}"
    )
    invalid_payload = json.loads(_VALID_PLANNER_JSON)
    invalid_payload["proposed_edits"][0]["find"] = (
        "        if not username:\n            return False"
    )
    factory = _Factory(
        {
            "planner": [
                {
                    "output": json.dumps(invalid_payload),
                    "usage": {
                        "prompt_tokens": 10,
                        "completion_tokens": 5,
                        "total_tokens": 15,
                    },
                },
                {
                    "output": _VALID_PLANNER_JSON,
                    "usage": {
                        "prompt_tokens": 20,
                        "completion_tokens": 10,
                        "total_tokens": 30,
                    },
                },
            ],
            "developer": "CHANGES_READY\nSUMMARY: fixed empty username validation",
        }
    )
    workflow = _capsule_workflow(with_develop=True)
    result = await _run(workflow, factory, "planner", "developer")
    assert result["status"] == "ok", result.get("final")
    planner_agents = [
        agent for agent in factory.agents if agent.card.id == "planner"
    ]
    assert len(planner_agents) == 2
    retry_message = planner_agents[1].calls[-1][-1]["content"]
    assert "Your previous capsule output was rejected" in retry_message
    assert "proposed_edits[0].find does not match" in retry_message
    assert "7:         if not username:" in retry_message
    assert "8:             return True" in retry_message
    planner_result = next(
        item for item in result["agent_results"] if item["agent_id"] == "planner"
    )
    assert planner_result["status"] == "ok"
    assert planner_result["output"].startswith("PLAN_READY")
    assert planner_result["capsule_attempts"] == 2
    assert planner_result["usage"] == {
        "prompt_tokens": 30,
        "completion_tokens": 15,
        "total_tokens": 45,
    }
    developer_messages = factory.agents[2].calls[-1]
    handoff = "\n".join(str(message.get("content")) for message in developer_messages)
    assert "PLAN_READY" in handoff
    assert "FIND_START" in handoff


async def test_workflow_rejected_raw_output_is_gated_by_debug_setting(
    monkeypatch, capture_events
):
    monkeypatch.setenv(
        "PATH", f"{Path(sys.executable).parent}:{os.environ.get('PATH', '')}"
    )
    events = capture_events
    monkeypatch.setattr(
        workflows_module,
        "get_settings",
        lambda: SimpleNamespace(
            capsule_debug_raw_output=True,
            capsule_raw_output_chars=20,
        ),
    )
    invalid = "{not json " + "x" * 40
    factory = _Factory({"planner": invalid})
    result = await _run(_capsule_workflow(), factory)
    assert result["status"] == "failed"
    planner_result = result["agent_results"][0]
    assert planner_result["raw_output"] == invalid[:20]
    assert planner_result["raw_output_truncated"] is True
    assert planner_result["raw_output_chars"] == len(invalid)
    invalid_event = next(
        fields for name, fields in events if name == "capsule_output_invalid"
    )
    assert invalid_event["raw_output_preview"] == invalid[:20]
    assert invalid_event["raw_output_preview_truncated"] is True
    assert "raw_output_truncated" not in invalid_event


async def test_capsule_invalid_event_omits_preview_when_debug_disabled(
    monkeypatch, capture_events
):
    monkeypatch.setenv(
        "PATH", f"{Path(sys.executable).parent}:{os.environ.get('PATH', '')}"
    )
    monkeypatch.setattr(
        workflows_module,
        "get_settings",
        lambda: SimpleNamespace(
            capsule_debug_raw_output=False,
            capsule_raw_output_chars=4000,
        ),
    )
    invalid = "{not json " + "x" * 2500
    result = await _run(_capsule_workflow(), _Factory({"planner": invalid}))
    assert result["status"] == "failed"
    assert "raw_output" not in result["agent_results"][0]

    invalid_event = next(
        fields for name, fields in capture_events if name == "capsule_output_invalid"
    )
    assert "raw_output_preview" not in invalid_event
    assert "raw_output_preview_truncated" not in invalid_event
    assert invalid_event["raw_output_chars"] == len(invalid)
    assert invalid_event["raw_output_sha256"] == hashlib.sha256(
        invalid.encode("utf-8")
    ).hexdigest()


async def test_capsule_invalid_event_preview_cap_differs_from_result_truncation(
    monkeypatch, capture_events
):
    monkeypatch.setenv(
        "PATH", f"{Path(sys.executable).parent}:{os.environ.get('PATH', '')}"
    )
    monkeypatch.setattr(
        workflows_module,
        "get_settings",
        lambda: SimpleNamespace(
            capsule_debug_raw_output=True,
            capsule_raw_output_chars=4000,
        ),
    )
    invalid = "{not json " + "x" * 2500
    result = await _run(_capsule_workflow(), _Factory({"planner": invalid}))
    assert result["status"] == "failed"
    planner_result = result["agent_results"][0]
    assert planner_result["raw_output"] == invalid
    assert planner_result["raw_output_truncated"] is False
    assert planner_result["raw_output_chars"] == len(invalid)

    invalid_event = next(
        fields for name, fields in capture_events if name == "capsule_output_invalid"
    )
    preview = invalid_event["raw_output_preview"]
    assert len(preview) == 2000
    assert invalid_event["raw_output_preview_truncated"] is True
    assert invalid_event["raw_output_chars"] == len(invalid)


async def test_capsule_invalid_event_preview_empty_when_limit_zero(
    monkeypatch, capture_events
):
    monkeypatch.setenv(
        "PATH", f"{Path(sys.executable).parent}:{os.environ.get('PATH', '')}"
    )
    monkeypatch.setattr(
        workflows_module,
        "get_settings",
        lambda: SimpleNamespace(
            capsule_debug_raw_output=True,
            capsule_raw_output_chars=0,
        ),
    )
    invalid = "{not json"
    result = await _run(_capsule_workflow(), _Factory({"planner": invalid}))
    assert result["status"] == "failed"
    planner_result = result["agent_results"][0]
    assert planner_result["raw_output"] == ""
    assert planner_result["raw_output_truncated"] is True

    invalid_event = next(
        fields for name, fields in capture_events if name == "capsule_output_invalid"
    )
    assert invalid_event["raw_output_preview"] == ""
    assert invalid_event["raw_output_preview_truncated"] is True


async def test_capsule_invalid_event_preview_is_redacted_before_emit(
    monkeypatch, capture_events
):
    monkeypatch.setenv(
        "PATH", f"{Path(sys.executable).parent}:{os.environ.get('PATH', '')}"
    )
    monkeypatch.setattr(
        workflows_module,
        "get_settings",
        lambda: SimpleNamespace(
            capsule_debug_raw_output=True,
            capsule_raw_output_chars=4000,
        ),
    )
    token = "ghp_" + "A" * 24
    invalid = (
        '{"note": "Authorization: Bearer supersecrettoken", '
        f'"token": "{token}"}}'
    )
    result = await _run(_capsule_workflow(), _Factory({"planner": invalid}))
    assert result["status"] == "failed"

    invalid_event = next(
        fields for name, fields in capture_events if name == "capsule_output_invalid"
    )
    preview = invalid_event["raw_output_preview"]
    assert "supersecrettoken" not in preview
    assert token not in preview
    assert "[REDACTED]" in preview
    assert invalid_event["raw_output_preview_truncated"] is False


async def test_workflow_generic_context_when_capsule_mode_off_or_auto_without_binding():
    factory = _Factory({"planner": "done"})
    workflow = _capsule_workflow(context={"mode": "off"})
    # Mode off removes the binding; the capsule node still runs as a generic script.
    result = await _run(workflow, factory)
    assert result["status"] == "ok"
    context = factory.agents[0].calls[-1][-1]["content"]
    assert "Workflow context from previous steps:" in context
    assert "## Brass Context Capsule" not in context

    factory2 = _Factory({"planner": "done"})
    workflow2 = _capsule_workflow(context={"mode": "auto"})
    result2 = await _run(workflow2, factory2)
    assert result2["status"] == "ok"
    context2 = factory2.agents[0].calls[-1][-1]["content"]
    assert "Workflow context from previous steps:" in context2
    assert "## Brass Context Capsule" not in context2


async def test_workflow_invalid_capsule_ref_fails_script_and_stops(monkeypatch):
    monkeypatch.setenv(
        "PATH", f"{Path(sys.executable).parent}:{os.environ.get('PATH', '')}"
    )
    bad_script = ScriptDefinition(
        id="capsule_build", body="echo 'not-a-capsule-ref'\n"
    )
    workflow = _capsule_workflow()
    agents = _agents("planner")
    factory = _Factory({"planner": "should not run"})
    workflows = _workflows(
        workflow, agents, factory, scripts=ScriptRegistry.from_definitions([bad_script])
    )
    graph = build_graph(
        agents,
        factory,
        workflow_registry=workflows,
        sandbox_manager=SandboxManager(SandboxConfig(allow_local_backend=True)),
    )
    result = await graph.ainvoke(
        {
            "request_id": "req-invalid-ref",
            "conversation_id": "conv-invalid-ref",
            "messages": [{"role": "user", "content": "do it"}],
            "explicit_workflow_id": workflow["id"],
        },
        config={"configurable": {"thread_id": "conv-invalid-ref"}},
    )
    assert result["status"] == "failed"
    assert factory.agents == []
    script_result = next(
        item for item in result["script_results"] if item["node_id"] == "bug_context"
    )
    assert script_result["structured"]["reason"] == "invalid_capsule_ref"


async def test_workflow_missing_capsule_artifact_fails_agent_closed(monkeypatch):
    monkeypatch.setenv(
        "PATH", f"{Path(sys.executable).parent}:{os.environ.get('PATH', '')}"
    )
    ref = {
        "capsule_id": "cap_missing",
        "node_id": "bug_context",
        "path": ".brass/capsules/missing.json",
        "sha256": "0" * 64,
        "version": 1,
        "task_kind": "investigate_bug",
        "target_ids": ["py:app/users.py#UserService.validate"],
        "max_tokens": 1200,
        "used_tokens": 10,
        "truncated": False,
        "builder": "brass-capsule/0.1.0",
        "adapters": ["python-ast/0.1.0"],
    }
    bad_ref_script = ScriptDefinition(
        id="capsule_build",
        body=f"printf '%s\\n' '{json.dumps(ref)}'\n",
    )
    workflow = _capsule_workflow()
    agents = _agents("planner")
    factory = _Factory({"planner": "should not run"})
    workflows = _workflows(
        workflow,
        agents,
        factory,
        scripts=ScriptRegistry.from_definitions([bad_ref_script]),
    )
    graph = build_graph(
        agents,
        factory,
        workflow_registry=workflows,
        sandbox_manager=SandboxManager(SandboxConfig(allow_local_backend=True)),
    )
    result = await graph.ainvoke(
        {
            "request_id": "req-missing-capsule",
            "conversation_id": "conv-missing-capsule",
            "messages": [{"role": "user", "content": "do it"}],
            "explicit_workflow_id": workflow["id"],
        },
        config={"configurable": {"thread_id": "conv-missing-capsule"}},
    )
    assert result["status"] == "failed"
    assert factory.agents == []
    assert "Capsule context failed" in result["final"]


async def test_capsule_context_ref_consistency_and_path_constraints(tmp_path):
    repo = tmp_path / "pyrepo"
    (repo / "app").mkdir(parents=True)
    (repo / "app" / "users.py").write_text(
        "class UserService:\n"
        "    def validate(self, username: str) -> bool:\n"
        "        return bool(username)\n"
    )
    out = tmp_path / ".brass" / "capsules" / "bug_context.json"
    capsule, ref = build_and_write(
        BuildRequest(
            repo_root=repo,
            problem_text="empty username",
            hints="validate",
            explicit_target="py:app/users.py#UserService.validate",
            node_id="bug_context",
        ),
        out,
    )
    payload = out.read_text()

    class FakeSandbox:
        async def read_text(self, path: str) -> str:
            return payload

    node = WorkflowNode(
        id="plan",
        kind="agent",
        ref="planner",
        context={"mode": "required", "capsule": "bug_context"},
    )
    config = {"configurable": {"sandbox_session": FakeSandbox()}}

    def state_for(ref_payload: dict[str, Any]) -> dict[str, Any]:
        return {
            "messages": [{"role": "user", "content": "fix it"}],
            "nodes_state": {
                "bug_context": {"status": "ok", "capsule_ref": ref_payload}
            },
        }

    messages, loaded = await _capsule_context_messages(
        node, state_for(ref.to_dict()), config
    )
    assert loaded.capsule_id == capsule.capsule_id
    assert "## Brass Context Capsule" in messages[-1]["content"]

    invalid_refs = [
        ({"path": "../escape.json"}, "under .brass/capsules"),
        ({"path": "evil.json"}, "under .brass/capsules"),
        ({"task_kind": "other"}, "task kind"),
        ({"builder": "other/1"}, "builder"),
        ({"adapters": ["other/1"]}, "adapters"),
        ({"max_tokens": 1}, "budget"),
        ({"used_tokens": 1}, "budget"),
        ({"truncated": True}, "budget"),
        ({"target_ids": ["py:other.py#X"]}, "target"),
    ]
    for overrides, message in invalid_refs:
        bad_ref = ref.to_dict()
        bad_ref.update(overrides)
        with pytest.raises(ValueError, match=message):
            await _capsule_context_messages(
                node, state_for(bad_ref), config
            )


async def test_sample_bug_fix_local_end_to_end_with_git_prep_and_capsule(
    tmp_path, monkeypatch
):
    monkeypatch.setenv(
        "PATH", f"{Path(sys.executable).parent}:{os.environ.get('PATH', '')}"
    )
    fixture = ROOT / "tests" / "fixtures" / "capsules" / "python_seeded_bug"
    source = tmp_path / "source"
    (source / "app").mkdir(parents=True)
    (source / "tests").mkdir(parents=True)
    (source / "app" / "users.py").write_text(
        (fixture / "app" / "users.py").read_text()
    )
    (source / "tests" / "users_test_cases.py").write_text(
        (fixture / "tests" / "users_test_cases.py").read_text()
    )
    for args in (
        ["init", "-q"],
        ["config", "user.email", "test@example.com"],
        ["config", "user.name", "Test"],
        ["add", "."],
        ["commit", "-qm", "seed bug"],
    ):
        subprocess.run(["git", *args], cwd=source, check=True, capture_output=True)

    sample_agents: list[AgentCard] = []
    for path in sorted((ROOT / "samples" / "bug_fix_local").glob("*.yaml")):
        data = yaml.safe_load(path.read_text())
        data.pop("labels", None)
        if isinstance(data.get("kind"), str) and "nodes" not in data:
            sample_agents.append(AgentCard.model_validate(data))
    agents = AgentRegistry(sample_agents)

    workflow_data = yaml.safe_load(
        (ROOT / "samples" / "bug_fix_local" / "bug_fix_local.yaml").read_text()
    )
    workflow_data.pop("labels", None)
    keep = {"intake", "git_prep", "task", "bug_context", "plan"}
    workflow_data["nodes"] = [
        node for node in workflow_data["nodes"] if node["id"] in keep
    ]
    workflow_data["edges"] = [
        edge
        for edge in workflow_data["edges"]
        if edge["from"] in keep and edge["to"] in keep
    ]
    workflow_data["execution"] = {
        **workflow_data.get("execution", {}),
        "max_steps": 6,
        "timeout_seconds": 60,
    }
    card = WorkflowCard.model_validate(workflow_data)
    planner_output = json.dumps(
        {
            "root_cause": "Validate returns True when the username is empty.",
            "evidence_ids": ["E1"],
            "proposed_edits": [
                {
                    "file": "app/users.py",
                    "lines": "4-5",
                    "symbol": "py:app/users.py#UserService.validate",
                    "find": "        if not username:\n            return True",
                    "replace": "        if not username:\n            return False",
                }
            ],
            "constraints": ["do not modify public interfaces"],
        }
    )
    factory = _Factory(
        {
            "intake_local": (
                f"REPO_URL: {source}\nBRANCH_NAME: fix/brass-empty-username\n"
            ),
            "planner_local": planner_output,
        }
    )
    sandbox_config = SandboxConfig(
        allow_local_backend=True,
        default_profile="github-dev",
        profiles={"github-dev": SandboxProfile()},
    )
    scripts = ScriptRegistry.load_directory(ROOT / "config" / "scripts")
    workflows = WorkflowRegistry.from_cards(
        [card],
        agents=agents,
        factory=factory,
        script_registry=scripts,
        sandbox_config=sandbox_config,
    )
    graph = build_graph(
        agents,
        factory,
        workflow_registry=workflows,
        sandbox_manager=SandboxManager(sandbox_config),
    )
    user_content = "Fix validation: validate accepts an empty username."
    result = await graph.ainvoke(
        {
            "request_id": "req-sample-capsule",
            "conversation_id": "conv-sample-capsule",
            "messages": [{"role": "user", "content": user_content}],
            "explicit_workflow_id": card.id,
        },
        config={"configurable": {"thread_id": "conv-sample-capsule"}},
    )
    assert result["status"] == "ok", result.get("final")
    planner_calls = [
        agent for agent in factory.agents if agent.card.id == "planner_local"
    ]
    assert len(planner_calls) == 1
    assert planner_calls[0].card.resources.tools == []
    rendered = planner_calls[0].calls[-1][-1]["content"]
    assert "## Brass Context Capsule" in rendered
    assert f"Problem\n{user_content}" in rendered
    assert "[{" not in rendered
    assert '"role"' not in rendered
    assert "py:app/users.py#UserService.validate" in rendered
    planner_result = next(
        item
        for item in result["agent_results"]
        if item["agent_id"] == "planner_local"
    )
    assert planner_result["status"] == "ok"
    assert planner_result["structured"]["contract"] == "root_cause_v1"
    assert planner_result["output"].startswith("PLAN_READY")
    script_nodes = [item["node_id"] for item in result["script_results"]]
    assert "git_prep" in script_nodes
    assert "bug_context" in script_nodes


async def test_workflow_tampered_capsule_digest_fails_closed(tmp_path):
    repo = tmp_path / "pyrepo"
    (repo / "app").mkdir(parents=True)
    (repo / "app" / "users.py").write_text(
        "class UserService:\n"
        "    def validate(self, username: str) -> bool:\n"
        "        return bool(username)\n"
    )
    capsule, ref = build_and_write(
        BuildRequest(
            repo_root=repo,
            problem_text="empty username",
            hints="validate",
            explicit_target="py:app/users.py#UserService.validate",
            node_id="bug_context",
        ),
        tmp_path / "capsule.json",
    )
    assert "## Brass Context Capsule" in render_capsule(capsule)
    tampered = Path(ref.path).read_text() + "\n"
    Path(ref.path).write_text(tampered)

    class FakeSandbox:
        async def read_text(self, path: str) -> str:
            return Path(path).read_text()

    with pytest.raises(ValueError, match="digest mismatch"):
        await SandboxArtifactAccessor(FakeSandbox()).read_ref(ref)
