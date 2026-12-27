import asyncio
import json
import logging
import secrets
from datetime import timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient

from app.agents.generic import GenericAgent
from app.agents.registry import AgentCard, AgentRegistry
from app.agents.resolver import ResourceBundle
from app.api.approvals import resume_record
from app.main import app
from app.orchestration.graph import build_graph
from app.orchestration.workflows import WorkflowCard, WorkflowRegistry
from app.persistence.approvals import (
    ApprovalConflict,
    ApprovalExpired,
    ApprovalNotFound,
    ApprovalRecord,
    new_approval_id,
    utcnow,
)
from app.registries.mcp_registry import McpServer
from app.security.approval import (
    ApprovalPending,
    ApprovalRequest,
    DurableApprover,
    approval_payload,
    format_approval_message,
)
from app.security.context import UserContext
from app.security.policy import AccessRule, Authorizer, SecurityPolicy
from app.services.mcp import McpTool, McpToolResult
from app.services.redaction import sanitize_arguments
from app.services.runs import RunManager
from app.services.sandbox import SandboxConfig, SandboxManager


class FakeApprovalStore:
    def __init__(self) -> None:
        self.records: dict[str, ApprovalRecord] = {}
        self.schema_calls = 0

    async def ensure_schema(self) -> None:
        self.schema_calls += 1

    async def create(self, record: ApprovalRecord) -> ApprovalRecord:
        self.records[record.id] = record
        return record

    async def get(self, approval_id: str) -> ApprovalRecord | None:
        record = self.records.get(approval_id)
        if (
            record is not None
            and record.status in ("pending", "approved", "denied")
            and record.consumed_at is None
            and record.is_expired()
        ):
            record.status = "expired"
        return record

    async def list(
        self,
        *,
        status: str | None = None,
        actor: str | None = None,
        limit: int = 100,
    ) -> list[ApprovalRecord]:
        for record in self.records.values():
            if (
                record.status in ("pending", "approved", "denied")
                and record.consumed_at is None
                and record.is_expired()
            ):
                record.status = "expired"
        records = [
            record
            for record in self.records.values()
            if (status is None or record.status == status)
            and (actor is None or record.actor == actor)
        ]
        records.sort(key=lambda item: item.created_at, reverse=True)
        return records[:limit]

    async def count(
        self,
        *,
        status: str | None = None,
        actor: str | None = None,
    ) -> int:
        return sum(
            1
            for record in self.records.values()
            if (status is None or record.status == status)
            and (actor is None or record.actor == actor)
        )

    async def find_by_signature(
        self,
        *,
        request_id: str | None,
        actor: str,
        agent_id: str,
        server: str,
        tool: str,
        args_digest: str,
        workflow_id: str | None,
        node_id: str | None,
        call_id: str | None = None,
        now=None,
    ) -> ApprovalRecord | None:
        now = now or utcnow()
        for record in self.records.values():
            if (
                record.status in ("pending", "approved", "denied")
                and record.consumed_at is None
                and record.is_expired(now)
            ):
                record.status = "expired"
        matches = [
            record
            for record in self.records.values()
            if record.request_id == request_id
            and record.actor == actor
            and record.agent_id == agent_id
            and record.server == server
            and record.tool == tool
            and record.args_digest == args_digest
            and record.workflow_id == workflow_id
            and record.node_id == node_id
            and record.call_id == call_id
            and record.status in ("pending", "approved", "denied", "cancelled")
            and (record.consumed_at is not None or record.expires_at > now)
        ]
        matches.sort(key=lambda item: item.created_at, reverse=True)
        return matches[0] if matches else None

    async def decide(
        self,
        approval_id: str,
        *,
        status: str,
        decided_by: str,
        reason: str = "",
        now=None,
    ) -> ApprovalRecord:
        now = now or utcnow()
        record = self.records.get(approval_id)
        if record is None:
            raise ApprovalNotFound(approval_id)
        if record.expires_at <= now:
            if record.status == "pending":
                record.status = "expired"
            raise ApprovalExpired(approval_id)
        if record.status in ("expired", "cancelled"):
            raise ApprovalExpired(approval_id)
        if record.status != "pending" or record.consumed_at is not None:
            raise ApprovalConflict(approval_id)
        record.status = status
        record.decided_by = decided_by
        record.decided_at = now
        record.reason = reason
        return record

    async def consume(self, approval_id: str, *, now=None) -> ApprovalRecord | None:
        now = now or utcnow()
        record = self.records.get(approval_id)
        if (
            record is None
            or record.consumed_at is not None
            or record.status not in ("approved", "denied")
            or record.expires_at <= now
        ):
            return None
        record.consumed_at = now
        record.continuation = {}
        return record

    async def update_resume(
        self, approval_id: str, *, status: str, error: str = ""
    ) -> None:
        record = self.records.get(approval_id)
        if record is not None:
            record.resume_status = status
            record.resume_error = error

    async def update_continuation(self, approval_id, continuation):
        record = self.records.get(approval_id)
        if record is not None and record.status == "pending":
            record.continuation = continuation

    async def cancel_for_request(
        self,
        request_id,
        *,
        approval_id=None,
        actor,
        reason="",
        now=None,
    ):
        now = now or utcnow()
        cancelled = []
        for record in self.records.values():
            if (
                record.consumed_at is None
                and record.status in ("pending", "approved", "denied")
                and (
                    (request_id is not None and record.request_id == request_id)
                    or (approval_id is not None and record.id == approval_id)
                )
            ):
                record.status = "cancelled"
                record.decided_by = actor
                record.decided_at = now
                record.reason = reason[:500]
                record.consumed_at = now
                record.continuation = {}
                record.resume_status = "cancelled"
                record.resume_error = reason[:500]
                cancelled.append(record)
        return cancelled


def _record(
    *,
    actor: str = "user:alice",
    status: str = "pending",
    expires_in: int = 600,
    continuation: dict[str, Any] | None = None,
) -> ApprovalRecord:
    now = utcnow()
    return ApprovalRecord(
        id=new_approval_id(),
        request_id="req-1",
        conversation_id="conv-1",
        actor=actor,
        agent_id="general_assistant",
        workflow_id=None,
        node_id=None,
        sandbox_id=None,
        server="sandbox",
        tool="exec",
        args_preview={"cmd": "echo hi", "token": "[redacted]"},
        args_digest="digest",
        status=status,
        created_at=now,
        expires_at=now + timedelta(seconds=expires_in),
        continuation=continuation or {},
        link_token=secrets.token_urlsafe(16),
        csrf_token=secrets.token_urlsafe(16),
    )


def test_sanitize_arguments_redacts_and_truncates():
    preview = sanitize_arguments(
        {
            "cmd": "gh auth status --token ghp_abcdefghijklmnop",
            "api_key": "secret-key",
            "nested": {"password": "pw", "text": "Bearer abcdef"},
            "long": "x" * 400,
        }
    )

    encoded = json.dumps(preview)
    assert "secret-key" not in encoded
    assert "ghp_abcdefghijklmnop" not in encoded
    assert "abcdefghijklmnop" not in encoded
    assert preview["api_key"] == "[redacted]"
    assert preview["nested"]["password"] == "[redacted]"
    assert "truncated" in preview["long"]


@pytest.mark.asyncio
async def test_durable_approver_pauses_then_consumes_single_use_decision():
    store = FakeApprovalStore()
    approver = DurableApprover(store, ttl_seconds=600)
    request = ApprovalRequest(
        actor="user:alice",
        agent_id="general_assistant",
        server="sandbox",
        tool="exec",
        arguments={"cmd": "echo hi", "token": "TOP_SECRET"},
        request_id="req-1",
        conversation_id="conv-1",
        resume={"messages": [{"role": "user", "content": "run"}]},
    )

    with pytest.raises(ApprovalPending) as first:
        await approver.approve(request)
    record = first.value.record
    assert record.status == "pending"
    assert "TOP_SECRET" not in json.dumps(record.args_preview)
    assert record.args_preview["token"] == "[redacted]"

    with pytest.raises(ApprovalPending) as second:
        await approver.approve(request)
    assert second.value.record.id == record.id

    await store.decide(
        record.id, status="approved", decided_by="user:alice", reason="looks fine"
    )
    decision = await approver.approve(request)
    assert decision.allowed is True
    assert decision.reason == "looks fine"
    assert store.records[record.id].consumed_at is not None

    with pytest.raises(ApprovalConflict):
        await approver.approve(request)


def _tool_call(name="ragatool__ping", arguments="{}", call_id="call-1"):
    return SimpleNamespace(
        id=call_id,
        type="function",
        function=SimpleNamespace(name=name, arguments=arguments),
    )


def _response(content=None, tool_calls=None):
    message = SimpleNamespace(content=content, tool_calls=tool_calls)
    return SimpleNamespace(choices=[SimpleNamespace(message=message)], usage=None)


class _Completions:
    def __init__(self, responses):
        self._responses = list(responses)
        self.calls = []

    async def create(self, **kwargs):
        self.calls.append(kwargs)
        return self._responses.pop(0)


class _Client:
    def __init__(self, responses):
        self.chat = SimpleNamespace(completions=_Completions(responses))


@pytest.mark.asyncio
async def test_generic_tool_loop_pauses_and_resumes_after_approval(caplog):
    store = FakeApprovalStore()
    approver = DurableApprover(store)
    policy = SecurityPolicy(
        default="deny",
        authenticated=AccessRule(tools=["ragatool:*"]),
        approval_required=["ragatool:ping"],
    )
    card = AgentCard(id="general_assistant", name="General")
    server = McpServer(
        id="ragatool",
        name="Ragatool",
        transport="streamable-http",
        endpoint="http://ragatool/mcp",
    )
    tool = McpTool(
        name="ping",
        description="Ping",
        input_schema={"type": "object", "properties": {}},
    )
    bundle = ResourceBundle(
        agent_id=card.id,
        prompt="system",
        model="fake-model",
        mcp=[server],
        skills=[],
    )
    client = _Client(
        [
            _response(tool_calls=[_tool_call(arguments='{"token":"TOP_SECRET"}')]),
            _response(tool_calls=[_tool_call(arguments='{"token":"TOP_SECRET"}')]),
            _response(content="done"),
        ]
    )
    agent = GenericAgent(
        card,
        client,
        bundle,
        user=UserContext(user_id="alice", role="user", auth_method="forwarded"),
        authorizer=Authorizer(policy),
        approver=approver,
        request_id="req-1",
        conversation_id="conv-1",
        resume_state={"messages": [{"role": "user", "content": "ping"}]},
    )

    with (
        caplog.at_level(logging.INFO, logger="brass.audit"),
        patch("app.agents.generic.list_tools_cached", AsyncMock(return_value=[tool])),
        patch("app.agents.generic.call_tool", AsyncMock()) as call,
    ):
        with pytest.raises(ApprovalPending) as pending:
            await agent.run([{"role": "user", "content": "ping"}])
        call.assert_not_awaited()

    record = pending.value.record
    assert "TOP_SECRET" not in json.dumps(store.records[record.id].args_preview)
    audit_records = [
        json.loads(record.getMessage().removeprefix("audit "))
        for record in caplog.records
        if record.name == "brass.audit"
    ]
    assert any(item["outcome"] == "approval_required" for item in audit_records)

    await store.decide(record.id, status="approved", decided_by="user:alice")
    with patch("app.agents.generic.list_tools_cached", AsyncMock(return_value=[tool])):
        with patch(
            "app.agents.generic.call_tool",
            AsyncMock(return_value=McpToolResult("ok")),
        ) as call:
            result = await agent.run([{"role": "user", "content": "ping"}])

    assert result["status"] == "ok"
    assert result["output"] == "done"
    call.assert_awaited_once()


@pytest.mark.asyncio
async def test_generic_tool_loop_denial_returns_tool_error_without_executing():
    store = FakeApprovalStore()
    approver = DurableApprover(store)
    policy = SecurityPolicy(
        default="deny",
        authenticated=AccessRule(tools=["ragatool:*"]),
        approval_required=["ragatool:ping"],
    )
    card = AgentCard(id="general_assistant", name="General")
    server = McpServer(
        id="ragatool",
        name="Ragatool",
        transport="streamable-http",
        endpoint="http://ragatool/mcp",
    )
    tool = McpTool(
        name="ping",
        description="Ping",
        input_schema={"type": "object", "properties": {}},
    )
    bundle = ResourceBundle(
        agent_id=card.id,
        prompt="system",
        model="fake-model",
        mcp=[server],
        skills=[],
    )
    client = _Client(
        [
            _response(tool_calls=[_tool_call()]),
            _response(tool_calls=[_tool_call()]),
            _response(content="denied handled"),
        ]
    )
    agent = GenericAgent(
        card,
        client,
        bundle,
        user=UserContext(user_id="alice", role="user", auth_method="forwarded"),
        authorizer=Authorizer(policy),
        approver=approver,
        request_id="req-denial",
        conversation_id="conv-denial",
    )

    with (
        patch("app.agents.generic.list_tools_cached", AsyncMock(return_value=[tool])),
        patch("app.agents.generic.call_tool", AsyncMock()) as call,
    ):
        with pytest.raises(ApprovalPending) as pending:
            await agent.run([{"role": "user", "content": "ping"}])
        call.assert_not_awaited()

        await store.decide(
            pending.value.record.id, status="denied", decided_by="user:alice"
        )
        result = await agent.run([{"role": "user", "content": "ping"}])

    assert result["status"] == "ok"
    assert result["output"] == "denied handled"
    call.assert_not_awaited()
    tool_message = client.chat.completions.calls[-1]["messages"][-1]
    assert "approval denied" in tool_message["content"]


class _ApprovalAgent:
    def __init__(self, card, approver, user, request_id, conversation_id, resume_state):
        self.card = card
        self.approver = approver
        self.user = user
        self.request_id = request_id
        self.conversation_id = conversation_id
        self.resume_state = resume_state

    async def run(self, messages):
        await self.approver.approve(
            ApprovalRequest(
                actor=self.user.actor,
                agent_id=self.card.id,
                server="sandbox",
                tool="exec",
                arguments={"cmd": "echo hi", "token": "TOP_SECRET"},
                request_id=self.request_id,
                conversation_id=self.conversation_id,
                resume=self.resume_state,
            )
        )
        return {
            "agent_id": self.card.id,
            "output": "resumed done",
            "status": "ok",
            "usage": {},
            "citations": [],
        }

    async def astream_chunks(self, messages):
        result = await self.run(messages)
        yield {
            "id": f"chatcmpl-{self.card.id}",
            "object": "chat.completion.chunk",
            "choices": [
                {
                    "index": 0,
                    "delta": {"content": result["output"]},
                    "finish_reason": None,
                }
            ],
        }


class _ApprovalFactory:
    def build(self, card, bundle=None, **kwargs):
        return _ApprovalAgent(
            card,
            kwargs.get("approver"),
            kwargs.get("user") or UserContext(),
            kwargs.get("request_id"),
            kwargs.get("conversation_id"),
            kwargs.get("resume_state"),
        )


@pytest.mark.asyncio
async def test_graph_pauses_on_approval_and_resumes_with_decision():
    store = FakeApprovalStore()
    approver = DurableApprover(store)
    registry = AgentRegistry(
        [AgentCard(id="general_assistant", name="General", routable=True)]
    )
    graph = build_graph(registry, _ApprovalFactory(), approver=approver)
    config = {"configurable": {"thread_id": "conv-1"}}
    state = {
        "request_id": "req-1",
        "conversation_id": "conv-1",
        "messages": [{"role": "user", "content": "run it"}],
    }

    paused = await graph.ainvoke(state, config=config)

    assert paused["status"] == "approval_required"
    assert paused["approval"]["tool"] == "exec"
    assert paused["approval_id"]
    assert "Approval required" in paused["final"]
    pending = store.records[paused["approval_id"]]
    assert pending.continuation["messages"] == [{"role": "user", "content": "run it"}]

    await store.decide(pending.id, status="approved", decided_by="user:alice")
    record = await store.get(pending.id)
    assert record is not None
    resumed = await resume_record(graph, record)

    assert resumed is not None
    assert resumed["status"] == "ok"
    assert resumed["final"] == "resumed done"
    assert store.records[pending.id].consumed_at is not None


@pytest.mark.asyncio
async def test_workflow_approval_node_pauses_and_resumes():
    store = FakeApprovalStore()
    approver = DurableApprover(store)

    class Agent:
        def __init__(self, card):
            self.card = card

        async def run(self, messages):
            return {
                "agent_id": self.card.id,
                "output": f"{self.card.id} ok",
                "status": "ok",
                "usage": {},
                "citations": [],
            }

    class Factory:
        def build(self, card, bundle=None, **kwargs):
            return Agent(card)

    registry = AgentRegistry(
        [
            AgentCard(id="developer", name="Developer"),
            AgentCard(id="reviewer", name="Reviewer"),
        ]
    )
    card = WorkflowCard.model_validate(
        {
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
    )
    workflows = WorkflowRegistry.from_cards(
        [card],
        agents=registry,
        factory=Factory(),
        approver=approver,
    )
    graph = build_graph(
        registry,
        Factory(),
        approver=approver,
        workflow_registry=workflows,
    )
    config = {"configurable": {"thread_id": "wf-1"}}
    state = {
        "request_id": "req-wf",
        "conversation_id": "wf-1",
        "messages": [{"role": "user", "content": "do it"}],
        "explicit_workflow_id": "dev_review",
    }

    paused = await graph.ainvoke(state, config=config)

    assert paused["status"] == "approval_required"
    approval_id = paused["approval_id"]
    assert store.records[approval_id].workflow_id == "dev_review"

    await store.decide(approval_id, status="approved", decided_by="user:alice")
    record = await store.get(approval_id)
    assert record is not None
    resumed = await resume_record(graph, record)

    assert resumed is not None
    assert resumed["status"] == "ok"
    assert "developer ok" in resumed["final"]
    assert "reviewer ok" in resumed["final"]


@pytest.mark.asyncio
async def test_workflow_script_node_pauses_for_approval_and_resumes():
    store = FakeApprovalStore()
    approver = DurableApprover(store)

    class Agent:
        def __init__(self, card):
            self.card = card

        async def run(self, messages):
            return {
                "agent_id": self.card.id,
                "output": f"{self.card.id} ok",
                "status": "ok",
                "usage": {},
                "citations": [],
            }

    class Factory:
        def build(self, card, bundle=None, **kwargs):
            return Agent(card)

    registry = AgentRegistry([AgentCard(id="reviewer", name="Reviewer")])
    authorizer = Authorizer(
        SecurityPolicy(
            default="deny",
            authenticated=AccessRule(agents=["*"], tools=["sandbox:exec"]),
            approval_required=["sandbox:exec"],
        )
    )
    card = WorkflowCard.model_validate(
        {
            "id": "script_wf",
            "sandbox": "default",
            "nodes": [
                {
                    "id": "prep",
                    "kind": "script",
                    "script": "echo SCRIPT_OK",
                },
                {"id": "review", "kind": "agent", "ref": "reviewer"},
            ],
            "edges": [{"from": "prep", "to": "review"}],
            "execution": {"max_steps": 3, "timeout_seconds": 60},
        }
    )
    workflows = WorkflowRegistry.from_cards(
        [card],
        agents=registry,
        factory=Factory(),
        approver=approver,
        authorizer=authorizer,
    )
    manager = SandboxManager(SandboxConfig(allow_local_backend=True))
    graph = build_graph(
        registry,
        Factory(),
        approver=approver,
        authorizer=authorizer,
        workflow_registry=workflows,
        sandbox_manager=manager,
    )
    state = {
        "request_id": "req-script-approval",
        "conversation_id": "wf-script-approval",
        "messages": [{"role": "user", "content": "do it"}],
        "explicit_workflow_id": "script_wf",
    }
    config = {
        "configurable": {
            "thread_id": "wf-script-approval",
            "user": {"user_id": "alice", "auth_method": "forwarded"},
        }
    }

    paused = await graph.ainvoke(state, config=config)
    assert paused["status"] == "approval_required"
    approval_id = paused["approval_id"]
    record = store.records[approval_id]
    assert record.workflow_id == "script_wf"
    assert record.node_id == "prep"
    assert record.server == "sandbox"
    assert record.tool == "exec"
    paused_session = manager.get(record.sandbox_id)
    assert paused_session is not None

    await store.decide(approval_id, status="approved", decided_by="user:alice")
    record = await store.get(approval_id)
    assert record is not None
    resumed = await resume_record(graph, record)

    assert resumed is not None
    assert resumed["status"] == "ok"
    assert "reviewer ok" in resumed["final"]
    assert manager.get(paused_session.id) is None


@pytest.mark.asyncio
async def test_workflow_script_node_denied_approval_is_not_forbidden(caplog):
    store = FakeApprovalStore()
    approver = DurableApprover(store)

    class Factory:
        def build(self, card, bundle=None, **kwargs):
            raise AssertionError("no agent should run")

    registry = AgentRegistry([AgentCard(id="general_assistant", name="General")])
    authorizer = Authorizer(
        SecurityPolicy(
            default="deny",
            authenticated=AccessRule(agents=["*"], tools=["sandbox:exec"]),
            approval_required=["sandbox:exec"],
        )
    )
    card = WorkflowCard.model_validate(
        {
            "id": "script_only",
            "sandbox": "default",
            "nodes": [{"id": "prep", "kind": "script", "script": "echo SCRIPT_OK"}],
            "execution": {"max_steps": 2, "timeout_seconds": 60},
        }
    )
    workflows = WorkflowRegistry.from_cards(
        [card],
        agents=registry,
        factory=Factory(),
        approver=approver,
        authorizer=authorizer,
    )
    manager = SandboxManager(SandboxConfig(allow_local_backend=True))
    graph = build_graph(
        registry,
        Factory(),
        approver=approver,
        authorizer=authorizer,
        workflow_registry=workflows,
        sandbox_manager=manager,
    )
    config = {
        "configurable": {
            "thread_id": "wf-script-denied",
            "user": {"user_id": "alice", "auth_method": "forwarded"},
        }
    }
    paused = await graph.ainvoke(
        {
            "request_id": "req-script-denied-approval",
            "conversation_id": "wf-script-denied",
            "messages": [{"role": "user", "content": "do it"}],
            "explicit_workflow_id": "script_only",
        },
        config=config,
    )
    assert paused["status"] == "approval_required"
    approval_id = paused["approval_id"]
    paused_session_id = store.records[approval_id].sandbox_id
    await store.decide(approval_id, status="denied", decided_by="user:alice")
    record = await store.get(approval_id)
    assert record is not None
    with caplog.at_level(logging.INFO, logger="brass.audit"):
        resumed = await resume_record(graph, record)

    assert resumed is not None
    assert resumed["status"] == "approval_required"
    assert "Approval required" in resumed["final"]
    assert "not authorized" not in resumed["final"].lower()
    records = [
        json.loads(record.getMessage().removeprefix("audit "))
        for record in caplog.records
        if record.name == "brass.audit"
    ]
    assert any(
        record.get("event") == "tool_call"
        and record.get("outcome") == "denied"
        and record.get("workflow_id") == "script_only"
        and record.get("node_id") == "prep"
        for record in records
    )
    assert manager.get(paused_session_id) is None


@pytest.mark.asyncio
async def test_workflow_approval_stream_emits_waiting_status(monkeypatch):
    monkeypatch.setenv("APPROVAL_PUBLIC_URL", "https://brass.test")
    from app.config import get_settings

    get_settings.cache_clear()
    store = FakeApprovalStore()
    approver = DurableApprover(store)

    class Agent:
        def __init__(self, card):
            self.card = card

        async def astream_chunks(self, messages):
            yield {
                "id": f"chatcmpl-{self.card.id}",
                "object": "chat.completion.chunk",
                "choices": [
                    {
                        "index": 0,
                        "delta": {"content": f"{self.card.id} ok"},
                        "finish_reason": "stop",
                    }
                ],
            }

        async def run(self, messages):
            return {
                "agent_id": self.card.id,
                "output": f"{self.card.id} ok",
                "status": "ok",
                "usage": {},
                "citations": [],
            }

    class Factory:
        def build(self, card, bundle=None, **kwargs):
            return Agent(card)

    registry = AgentRegistry([AgentCard(id="developer", name="Developer")])
    card = WorkflowCard.model_validate(
        {
            "id": "dev_review",
            "name": "Developer Review",
            "nodes": [
                {"id": "develop", "kind": "agent", "ref": "developer"},
                {"id": "approve", "kind": "approval", "reason": "needs signoff"},
            ],
            "edges": [{"from": "develop", "to": "approve"}],
        }
    )
    workflows = WorkflowRegistry.from_cards(
        [card],
        agents=registry,
        factory=Factory(),
        approver=approver,
    )
    graph = build_graph(
        registry,
        Factory(),
        approver=approver,
        workflow_registry=workflows,
    )
    chunks = [
        chunk
        async for chunk in graph.astream(
            {
                "request_id": "req-wf-status",
                "conversation_id": "wf-status",
                "stream": True,
                "messages": [{"role": "user", "content": "do it"}],
                "explicit_workflow_id": "dev_review",
            },
            config={"configurable": {"thread_id": "wf-status"}},
            stream_mode="custom",
        )
    ]
    statuses = [
        chunk["brass_status"]
        for chunk in chunks
        if isinstance(chunk, dict) and isinstance(chunk.get("brass_status"), dict)
    ]
    assert [status["description"] for status in statuses] == [
        "Workflow Developer Review started",
        "Agent Developer is working…",
        "Agent Developer finished",
        "Waiting for approval…",
    ]
    assert statuses[-1]["done"] is False
    get_settings.cache_clear()


def _enable_app(monkeypatch, store: FakeApprovalStore):
    monkeypatch.setenv("BRASS_AUTH_ENABLED", "true")
    monkeypatch.setenv("BRASS_API_TOKENS", "openwebui:test-token")
    monkeypatch.setenv("BRASS_FORWARDED_IDENTITY_CLIENTS", "openwebui")
    monkeypatch.setenv("DATABASE_URL", "")
    monkeypatch.setenv("APPROVAL_PUBLIC_URL", "https://brass.test")
    monkeypatch.setattr(
        "app.main.make_approval_store",
        lambda _database_url, **_kwargs: store,
    )
    from app.config import get_settings

    get_settings.cache_clear()


class _RecordingGraph:
    def __init__(self):
        self.calls = []

    async def ainvoke(self, state, config):
        self.calls.append((state, config))
        return {
            "status": "ok",
            "final": "resumed answer",
            "agent_id": "general_assistant",
            "citations": [],
        }


def test_approval_api_actor_binding_double_decision_and_resume(monkeypatch):
    store = FakeApprovalStore()
    _enable_app(monkeypatch, store)
    record = _record(
        actor="user:alice",
        continuation={
            "request_id": "req-1",
            "conversation_id": "conv-1",
            "messages": [{"role": "user", "content": "run"}],
            "user": {
                "user_id": "alice",
                "auth_method": "forwarded",
            },
            "explicit_agent_id": "general_assistant",
        },
    )
    store.records[record.id] = record

    with TestClient(app) as client:
        graph = _RecordingGraph()
        app.state.graph = graph
        headers = {
            "Authorization": "Bearer test-token",
            "X-OpenWebUI-User-Id": "alice",
            "X-OpenWebUI-User-Role": "user",
        }
        pending = client.get("/api/approvals?status=pending", headers=headers)
        assert pending.status_code == 200
        assert [item["id"] for item in pending.json()["approvals"]] == [record.id]

        mismatch = client.post(
            f"/api/approvals/{record.id}/decision",
            headers={
                "Authorization": "Bearer test-token",
                "X-OpenWebUI-User-Id": "bob",
                "X-OpenWebUI-User-Role": "user",
            },
            json={"decision": "approve"},
        )
        assert mismatch.status_code == 403

        decided = client.post(
            f"/api/approvals/{record.id}/decision",
            headers=headers,
            json={"decision": "approve", "reason": "ok"},
        )
        assert decided.status_code == 200
        body = decided.json()
        assert body["approval"]["status"] == "approved"
        assert body["status"] == "ok"
        assert body["final"] == "resumed answer"
        assert graph.calls[0][0]["messages"] == [{"role": "user", "content": "run"}]

        again = client.post(
            f"/api/approvals/{record.id}/decision",
            headers=headers,
            json={"decision": "deny"},
        )
        assert again.status_code == 409


def test_approval_api_expiry_and_fallback_html(monkeypatch):
    store = FakeApprovalStore()
    _enable_app(monkeypatch, store)
    record = _record(
        actor="user:alice",
        continuation={
            "messages": [{"role": "user", "content": "run"}],
            "user": {"user_id": "alice", "auth_method": "forwarded"},
            "explicit_agent_id": "general_assistant",
        },
    )
    store.records[record.id] = record

    with TestClient(app) as client:
        app.state.graph = _RecordingGraph()
        page = client.get(f"/approvals/{record.id}")
        assert page.status_code == 200
        assert "Approve" in page.text
        assert "echo hi" in page.text
        assert record.link_token not in page.text
        assert record.csrf_token not in page.text

        bad = client.post(
            f"/approvals/{record.id}/decision",
            data={
                "token": record.link_token,
                "csrf": "wrong",
                "decision": "approve",
            },
        )
        assert bad.status_code == 403

        decided = client.post(
            f"/approvals/{record.id}/decision",
            data={
                "token": record.link_token,
                "csrf": record.csrf_token,
                "decision": "approve",
                "reason": "via link",
            },
        )
        assert decided.status_code == 200
        assert "Approval approved" in decided.text
        assert "resumed answer" in decided.text
        assert record.status == "approved"

    expired = _record(actor="user:alice", expires_in=-1)
    store.records[expired.id] = expired
    assert expired.is_expired() is True


def test_approval_api_rejects_expired(monkeypatch):
    store = FakeApprovalStore()
    _enable_app(monkeypatch, store)
    record = _record(actor="user:alice", expires_in=-10)
    store.records[record.id] = record

    with TestClient(app) as client:
        app.state.graph = _RecordingGraph()
        response = client.post(
            f"/api/approvals/{record.id}/decision",
            headers={
                "Authorization": "Bearer test-token",
                "X-OpenWebUI-User-Id": "alice",
            },
            json={"decision": "approve"},
        )
    assert response.status_code == 409
    assert response.json() == {"error": "approval expired"}


def test_approval_message_and_payload_modes(monkeypatch):
    from app.config import get_settings

    monkeypatch.setenv("APPROVAL_PUBLIC_URL", "https://brass.test")
    monkeypatch.setenv("APPROVAL_INLINE_BUTTONS", "true")
    monkeypatch.setenv("APPROVAL_FALLBACK_LINK", "true")
    monkeypatch.setenv("APPROVAL_HTML_ENABLED", "true")
    get_settings.cache_clear()
    record = _record()
    settings = get_settings()
    payload = approval_payload(record, settings)
    message = format_approval_message(record, settings)
    assert payload["inline"] is True
    assert payload["form_action"].endswith(f"/approvals/{record.id}/decision")
    assert payload["fallback_url"].startswith(
        f"https://brass.test/approvals/{record.id}#token="
    )
    assert "?token=" not in message
    assert f"#token={record.link_token}&csrf={record.csrf_token}" in message
    assert "Review and approve" in message
    assert "<!-- brass:approval:" in message

    monkeypatch.setenv("APPROVAL_INLINE_BUTTONS", "false")
    monkeypatch.setenv("APPROVAL_FALLBACK_LINK", "false")
    get_settings.cache_clear()
    settings = get_settings()
    payload = approval_payload(record, settings)
    assert "inline" not in payload
    assert payload["fallback_url"] is None
    get_settings.cache_clear()

def test_chat_endpoint_surfaces_approval_metadata(monkeypatch):
    store = FakeApprovalStore()
    _enable_app(monkeypatch, store)
    record = _record(actor="user:alice")

    class ApprovalGraph:
        async def ainvoke(self, state, config):
            from app.config import get_settings

            return {
                "status": "approval_required",
                "final": "Approval required for tool",
                "agent_id": "general_assistant",
                "route": {"agent_id": "general_assistant", "reason": "explicit"},
                "citations": [],
                "approval": approval_payload(record, get_settings()),
                "approval_id": record.id,
                "agent_results": [],
            }

    with TestClient(app) as client:
        app.state.graph = ApprovalGraph()
        response = client.post(
            "/v1/chat/completions",
            headers={
                "Authorization": "Bearer test-token",
                "X-OpenWebUI-User-Id": "alice",
                "X-OpenWebUI-User-Role": "user",
            },
            json={
                "model": "general_assistant",
                "conversation_id": "conv-1",
                "messages": [{"role": "user", "content": "run"}],
            },
        )
    assert response.status_code == 200
    body = response.json()
    assert body["brass"]["status"] == "approval_required"
    assert body["brass"]["approval"]["id"] == record.id
    assert "Approval required" in body["choices"][0]["message"]["content"]


@pytest.mark.asyncio
async def test_multi_tool_approvals_resume_from_cursor_without_replaying():
    store = FakeApprovalStore()
    approver = DurableApprover(store)
    policy = SecurityPolicy(
        default="deny",
        authenticated=AccessRule(tools=["ragatool:*"]),
        approval_required=["ragatool:ping"],
    )
    card = AgentCard(id="general_assistant", name="General")
    server = McpServer(
        id="ragatool",
        name="Ragatool",
        transport="streamable-http",
        endpoint="http://ragatool/mcp",
    )
    tool = McpTool(
        name="ping",
        description="Ping",
        input_schema={"type": "object", "properties": {}},
    )
    bundle = ResourceBundle(
        agent_id=card.id,
        prompt="system",
        model="fake-model",
        mcp=[server],
        skills=[],
    )
    client = _Client(
        [
            _response(tool_calls=[_tool_call(arguments='{"n":1}', call_id="call-1")]),
            _response(tool_calls=[_tool_call(arguments='{"n":2}', call_id="call-2")]),
            _response(content="all done"),
        ]
    )

    def make_agent(resume_state=None):
        return GenericAgent(
            card,
            client,
            bundle,
            user=UserContext(user_id="alice", role="user", auth_method="forwarded"),
            authorizer=Authorizer(policy),
            approver=approver,
            request_id="req-multi",
            conversation_id="conv-multi",
            resume_state=resume_state,
        )

    with (
        patch("app.agents.generic.list_tools_cached", AsyncMock(return_value=[tool])),
        patch(
            "app.agents.generic.call_tool",
            AsyncMock(return_value=McpToolResult("ok")),
        ) as call,
    ):
        with pytest.raises(ApprovalPending) as first:
            await make_agent().run([{"role": "user", "content": "go"}])
        first_record = first.value.record
        assert len(client.chat.completions.calls) == 1
        call.assert_not_awaited()

        await store.decide(first_record.id, status="approved", decided_by="user:alice")
        record1 = await store.get(first_record.id)
        assert record1 is not None
        with pytest.raises(ApprovalPending) as second:
            await make_agent(record1.continuation).run(
                [{"role": "user", "content": "go"}]
            )
        second_record = second.value.record
        assert second_record.id != first_record.id
        assert len(client.chat.completions.calls) == 2
        assert call.await_count == 1
        assert call.await_args_list[0].args[2] == {"n": 1}

        await store.decide(second_record.id, status="approved", decided_by="user:alice")
        record2 = await store.get(second_record.id)
        assert record2 is not None
        result = await make_agent(record2.continuation).run(
            [{"role": "user", "content": "go"}]
        )

    assert result["output"] == "all done"
    assert len(client.chat.completions.calls) == 3
    assert call.await_count == 2
    assert call.await_args_list[1].args[2] == {"n": 2}
    assert len(store.records) == 2


@pytest.mark.asyncio
async def test_durable_approver_conflict_on_concurrent_consume_does_not_reenqueue():
    store = FakeApprovalStore()
    approver = DurableApprover(store)
    request = ApprovalRequest(
        actor="user:alice",
        agent_id="general_assistant",
        server="sandbox",
        tool="exec",
        arguments={"cmd": "echo hi"},
        request_id="req-race",
        conversation_id="conv-race",
        call_id="call-race",
    )
    with pytest.raises(ApprovalPending) as pending:
        await approver.approve(request)
    await store.decide(pending.value.record.id, status="approved", decided_by="user:alice")

    original_consume = store.consume

    async def lose_race(approval_id, *, now=None):
        return None

    store.consume = lose_race  # type: ignore[method-assign]
    try:
        with pytest.raises(ApprovalConflict):
            await approver.approve(request)
    finally:
        store.consume = original_consume  # type: ignore[method-assign]
    assert len(store.records) == 1
    assert store.records[pending.value.record.id].status == "approved"


@pytest.mark.asyncio
async def test_workflow_two_approval_nodes_skip_completed_steps():
    store = FakeApprovalStore()
    approver = DurableApprover(store)
    counts: dict[str, int] = {}

    class Agent:
        def __init__(self, card):
            self.card = card

        async def run(self, messages):
            counts[self.card.id] = counts.get(self.card.id, 0) + 1
            return {
                "agent_id": self.card.id,
                "output": f"{self.card.id} ok",
                "status": "ok",
                "usage": {},
                "citations": [],
            }

    class Factory:
        def build(self, card, bundle=None, **kwargs):
            return Agent(card)

    registry = AgentRegistry(
        [
            AgentCard(id="developer", name="Developer"),
            AgentCard(id="reviewer", name="Reviewer"),
            AgentCard(id="publisher", name="Publisher"),
        ]
    )
    card = WorkflowCard.model_validate(
        {
            "id": "two_gates",
            "nodes": [
                {"id": "develop", "kind": "agent", "ref": "developer"},
                {"id": "approve1", "kind": "approval", "reason": "gate 1"},
                {"id": "review", "kind": "agent", "ref": "reviewer"},
                {"id": "approve2", "kind": "approval", "reason": "gate 2"},
                {"id": "publish", "kind": "agent", "ref": "publisher"},
            ],
            "edges": [
                {"from": "develop", "to": "approve1"},
                {"from": "approve1", "to": "review"},
                {"from": "review", "to": "approve2"},
                {"from": "approve2", "to": "publish"},
            ],
        }
    )
    workflows = WorkflowRegistry.from_cards(
        [card], agents=registry, factory=Factory(), approver=approver
    )
    graph = build_graph(
        registry, Factory(), approver=approver, workflow_registry=workflows
    )
    config = {"configurable": {"thread_id": "wf-two"}}
    state = {
        "request_id": "req-wf-two",
        "conversation_id": "wf-two",
        "messages": [{"role": "user", "content": "ship it"}],
        "explicit_workflow_id": "two_gates",
    }

    paused = await graph.ainvoke(state, config=config)
    assert paused["status"] == "approval_required"
    first_id = paused["approval_id"]
    assert counts == {"developer": 1}

    await store.decide(first_id, status="approved", decided_by="user:alice")
    record1 = await store.get(first_id)
    assert record1 is not None
    paused_again = await resume_record(graph, record1)
    assert paused_again is not None
    assert paused_again["status"] == "approval_required"
    second_id = paused_again["approval_id"]
    assert second_id != first_id
    assert counts == {"developer": 1, "reviewer": 1}

    await store.decide(second_id, status="approved", decided_by="user:alice")
    record2 = await store.get(second_id)
    assert record2 is not None
    assert set(record2.continuation["workflow"]["nodes"]) >= {
        "develop",
        "approve1",
        "review",
    }
    finished = await resume_record(graph, record2)
    assert finished is not None
    assert finished["status"] == "ok"
    assert counts == {"developer": 1, "reviewer": 1, "publisher": 1}


def test_approval_admin_can_decide(monkeypatch):
    store = FakeApprovalStore()
    _enable_app(monkeypatch, store)
    record = _record(actor="user:alice")
    store.records[record.id] = record
    with TestClient(app) as client:
        app.state.graph = _RecordingGraph()
        response = client.post(
            f"/api/approvals/{record.id}/decision",
            headers={
                "Authorization": "Bearer test-token",
                "X-OpenWebUI-User-Id": "admin-user",
                "X-OpenWebUI-User-Role": "admin",
            },
            json={"decision": "approve", "reason": "admin approval"},
        )
    assert response.status_code == 200
    assert record.decided_by == "user:admin-user"


def test_approval_html_escapes_preview_and_sets_headers(monkeypatch):
    store = FakeApprovalStore()
    _enable_app(monkeypatch, store)
    record = _record(actor="user:alice")
    record.args_preview = {
        "cmd": "<script>alert('xss')</script>",
        "html": '<img src=x onerror="alert(1)">',
    }
    store.records[record.id] = record
    with TestClient(app) as client:
        page = client.get(f"/approvals/{record.id}")
    assert page.status_code == 200
    assert "<script>alert('xss')</script>" not in page.text
    assert "&lt;script&gt;alert" in page.text
    assert "<img src=x" not in page.text
    assert page.headers["cache-control"] == "no-store"
    assert page.headers["referrer-policy"] == "no-referrer"


def test_approval_html_rejects_empty_record_tokens(monkeypatch):
    store = FakeApprovalStore()
    _enable_app(monkeypatch, store)
    record = _record(actor="user:alice")
    record.link_token = ""
    record.csrf_token = ""
    store.records[record.id] = record
    with TestClient(app) as client:
        page = client.get(f"/approvals/{record.id}")
        posted = client.post(
            f"/approvals/{record.id}/decision",
            data={"token": "", "csrf": "", "decision": "approve"},
        )
    assert page.status_code == 409
    assert posted.status_code == 403


def test_approval_resume_failure_can_be_retried(monkeypatch):
    store = FakeApprovalStore()
    _enable_app(monkeypatch, store)
    record = _record(
        actor="user:alice",
        continuation={
            "messages": [{"role": "user", "content": "run"}],
            "user": {"user_id": "alice", "auth_method": "forwarded"},
            "explicit_agent_id": "general_assistant",
        },
    )
    store.records[record.id] = record
    headers = {
        "Authorization": "Bearer test-token",
        "X-OpenWebUI-User-Id": "alice",
        "X-OpenWebUI-User-Role": "user",
    }

    class FlakyGraph:
        def __init__(self):
            self.calls = 0

        async def ainvoke(self, state, config):
            self.calls += 1
            if self.calls == 1:
                raise RuntimeError("temporary failure")
            return {
                "status": "ok",
                "final": "recovered answer",
                "agent_id": "general_assistant",
                "citations": [],
            }

    with TestClient(app) as client:
        graph = FlakyGraph()
        app.state.graph = graph
        first = client.post(
            f"/api/approvals/{record.id}/decision",
            headers=headers,
            json={"decision": "approve"},
        )
        assert first.status_code == 200
        assert first.json()["approval"]["resume_status"] == "failed"
        assert first.json()["status"] == "failed"

        second = client.post(
            f"/api/approvals/{record.id}/decision",
            headers=headers,
            json={"decision": "approve"},
        )
        assert second.status_code == 200
        assert second.json()["status"] == "ok"
        assert second.json()["final"] == "recovered answer"
        assert second.json()["approval"]["resume_status"] == "succeeded"
        assert graph.calls == 2

        third = client.post(
            f"/api/approvals/{record.id}/decision",
            headers=headers,
            json={"decision": "approve"},
        )
        assert third.status_code == 409


def test_checkpoints_scrub_approval_markers_and_tokens():
    from app.persistence.checkpoints import _compact_value
    from app.services.redaction import scrub_approval_secrets

    token = "capability-token-123"
    marker = (
        f'<!-- brass:approval:{{"id":"apr_1","token":"{token}","csrf":"csrf-456"}} -->'
    )
    compacted = _compact_value(
        {
            "final": f"Approval required\n{marker}",
            "approval": {"id": "apr_1", "token": token, "csrf": "csrf-456"},
            "url": "https://brass.test/approvals/apr_1?token=secret",
        }
    )
    encoded = json.dumps(compacted)
    assert token not in encoded
    assert "csrf-456" not in encoded
    assert "brass:approval:" not in encoded
    assert "approval" not in compacted
    assert "token=secret" not in encoded
    assert scrub_approval_secrets(marker) == "[approval requested]"


def test_continuation_cipher_encrypts_at_rest():
    from app.services.approval_crypto import ContinuationCipher, ContinuationDecryptError

    cipher = ContinuationCipher("postgresql://brass:secret@db/brass")
    payload = {
        "messages": [{"role": "tool", "content": "TOP_SECRET"}],
        "agent": {"pending_call": {"arguments": '{"token":"TOP_SECRET"}'}},
    }
    encrypted = cipher.encrypt(payload)
    encoded = json.dumps(encrypted)
    assert "__brass_encrypted__" in encrypted
    assert "TOP_SECRET" not in encoded
    assert cipher.decrypt(encrypted) == payload
    # Legacy plaintext rows remain readable.
    assert cipher.decrypt({"legacy": True}) == {"legacy": True}
    wrong = ContinuationCipher("postgresql://brass:secret@db/brass", "other-key")
    with pytest.raises(ContinuationDecryptError):
        wrong.decrypt(encrypted)
    with pytest.raises(ContinuationDecryptError):
        wrong.decrypt({"__brass_encrypted__": "not-a-token"})


@pytest.mark.asyncio
async def test_sandbox_retention_reaps_expired_session_and_get_cancels():
    import asyncio
    from datetime import timedelta
    from pathlib import Path

    from app.services.sandbox import SandboxConfig, SandboxManager

    manager = SandboxManager(SandboxConfig.load(Path("config/sandbox.yaml")))

    class DummySession:
        def __init__(self, session_id):
            self.id = session_id
            self._started = True
            self.stopped = False

        async def stop(self):
            await asyncio.sleep(0)
            self.stopped = True
            self._started = False

    expired = DummySession("expired")
    manager._sessions[expired.id] = expired
    manager.retain_until(expired, utcnow() + timedelta(milliseconds=20))
    await asyncio.sleep(0.08)
    assert expired.stopped is True
    assert manager._sessions.get(expired.id) is None

    reattached = DummySession("reattached")
    manager._sessions[reattached.id] = reattached
    manager.retain_until(reattached, utcnow() + timedelta(seconds=60))
    assert manager.get(reattached.id) is reattached
    task = manager._retention_tasks.get(reattached.id)
    assert task is None
    await asyncio.sleep(0.02)
    assert reattached.stopped is False


@pytest.mark.asyncio
async def test_parallel_branch_approval_skips_completed_sibling_and_reuses_pending():
    from app.agents.registry import AgentRegistry
    from app.orchestration.workflows import WorkflowCard, WorkflowRegistry
    from app.security.approval import ApprovalRequest

    store = FakeApprovalStore()
    approver = DurableApprover(store)
    counts: dict[str, int] = {}
    require_approval = {"developer", "reviewer"}

    class BranchAgent:
        def __init__(self, card, **kwargs):
            self.card = card
            self.kwargs = kwargs

        async def run(self, messages):
            counts[self.card.id] = counts.get(self.card.id, 0) + 1
            approver_arg = self.kwargs.get("approver")
            if self.card.id in require_approval and approver_arg is not None:
                await approver_arg.approve(
                    ApprovalRequest(
                        actor=(self.kwargs.get("user") or UserContext()).actor,
                        agent_id=self.card.id,
                        server="sandbox",
                        tool="exec",
                        arguments={"agent": self.card.id},
                        request_id=self.kwargs.get("request_id"),
                        conversation_id=self.kwargs.get("conversation_id"),
                        workflow_id=self.kwargs.get("workflow_id"),
                        node_id=self.kwargs.get("node_id"),
                        call_id=self.kwargs.get("node_id"),
                        resume=self.kwargs.get("resume_state") or {},
                    )
                )
            return {
                "agent_id": self.card.id,
                "output": f"{self.card.id} ok",
                "status": "ok",
                "usage": {},
                "citations": [],
            }

    class Factory:
        def build(self, card, bundle=None, **kwargs):
            return BranchAgent(card, **kwargs)

    registry = AgentRegistry(
        [
            AgentCard(id="developer", name="Developer"),
            AgentCard(id="reviewer", name="Reviewer"),
        ]
    )
    card = WorkflowCard.model_validate(
        {
            "id": "par_gate",
            "nodes": [
                {
                    "id": "both",
                    "kind": "parallel",
                    "refs": ["developer", "reviewer"],
                    "read_only": True,
                }
            ],
        }
    )
    workflows = WorkflowRegistry.from_cards(
        [card], agents=registry, factory=Factory(), approver=approver
    )
    graph = build_graph(
        registry, Factory(), approver=approver, workflow_registry=workflows
    )
    config = {"configurable": {"thread_id": "wf-par"}}
    state = {
        "request_id": "req-par",
        "conversation_id": "wf-par",
        "messages": [{"role": "user", "content": "go"}],
        "explicit_workflow_id": "par_gate",
    }

    paused = await graph.ainvoke(state, config=config)
    assert paused["status"] == "approval_required"
    first_id = paused["approval_id"]
    assert counts == {"developer": 1, "reviewer": 1}
    pending = [r for r in store.records.values() if r.status == "pending"]
    assert len(pending) == 2

    await store.decide(first_id, status="approved", decided_by="user:alice")
    record1 = await store.get(first_id)
    assert record1 is not None
    again = await resume_record(graph, record1)
    assert again is not None
    assert again["status"] == "approval_required"
    second_id = again["approval_id"]
    assert second_id != first_id
    # Both branches had paused the first time; on this resume one branch
    # completed and its progress was recorded before returning the other pause.
    assert counts == {"developer": 2, "reviewer": 2}
    assert again["approval"]["id"] == second_id

    await store.decide(second_id, status="approved", decided_by="user:alice")
    record2 = await store.get(second_id)
    assert record2 is not None
    finished = await resume_record(graph, record2)
    assert finished is not None
    assert finished["status"] == "ok"
    # The branch completed during the prior resume is skipped; the other runs.
    assert sorted(counts.values()) == [2, 3]


@pytest.mark.asyncio
async def test_resumed_tool_loop_restores_prior_citations():
    from app.services.citations import Citation

    store = FakeApprovalStore()
    approver = DurableApprover(store)
    policy = SecurityPolicy(
        default="deny",
        authenticated=AccessRule(tools=["ragatool:*"]),
        approval_required=["ragatool:delete"],
    )
    card = AgentCard(id="general_assistant", name="General")
    server = McpServer(
        id="ragatool",
        name="Ragatool",
        transport="streamable-http",
        endpoint="http://ragatool/mcp",
    )
    tools = [
        McpTool(
            name="ping",
            description="Ping",
            input_schema={"type": "object", "properties": {}},
        ),
        McpTool(
            name="delete",
            description="Delete",
            input_schema={"type": "object", "properties": {}},
        ),
    ]
    bundle = ResourceBundle(
        agent_id=card.id,
        prompt="system",
        model="fake-model",
        mcp=[server],
        skills=[],
    )
    client = _Client(
        [
            _response(tool_calls=[_tool_call(name="ragatool__ping", call_id="c1")]),
            _response(tool_calls=[_tool_call(name="ragatool__delete", call_id="c2")]),
            _response(content="delete approved"),
        ]
    )

    async def call_side_effect(server, tool_name, arguments):
        if tool_name == "ping":
            return McpToolResult(
                "runbook says...",
                citations=[
                    Citation(
                        server="ragatool",
                        tool="ping",
                        document_id="doc-1",
                        title="Runbook",
                    )
                ],
            )
        return McpToolResult("deleted")

    def make_agent(resume_state=None):
        return GenericAgent(
            card,
            client,
            bundle,
            user=UserContext(user_id="alice", role="user", auth_method="forwarded"),
            authorizer=Authorizer(policy),
            approver=approver,
            request_id="req-cite",
            conversation_id="conv-cite",
            resume_state=resume_state,
        )

    with (
        patch("app.agents.generic.list_tools_cached", AsyncMock(return_value=tools)),
        patch("app.agents.generic.call_tool", AsyncMock(side_effect=call_side_effect)),
    ):
        with pytest.raises(ApprovalPending) as pending:
            await make_agent().run([{"role": "user", "content": "go"}])
        record = pending.value.record
        cursor = record.continuation["agent"]
        assert cursor["citations"][0]["document_id"] == "doc-1"
        await store.decide(record.id, status="approved", decided_by="user:alice")
        record = await store.get(record.id)
        assert record is not None
        result = await make_agent(record.continuation).run(
            [{"role": "user", "content": "go"}]
        )

    assert result["output"].startswith("delete approved")
    assert [item["document_id"] for item in result["citations"]] == ["doc-1"]


@pytest.mark.asyncio
async def test_streaming_approval_conflict_emits_message():
    from app.persistence.approvals import ApprovalConflict

    class ConflictFactory:
        def build(self, card, bundle=None, **kwargs):
            class ConflictAgent:
                async def run(self, messages):
                    raise ApprovalConflict("used")

                async def astream_chunks(self, messages):
                    raise ApprovalConflict("used")
                    yield {}

            return ConflictAgent()

    registry = AgentRegistry(
        [AgentCard(id="general_assistant", name="General", routable=True)]
    )
    graph = build_graph(registry, ConflictFactory())
    chunks = []
    async for chunk in graph.astream(
        {
            "request_id": "req-conflict",
            "conversation_id": "conv-conflict",
            "stream": True,
            "messages": [{"role": "user", "content": "go"}],
        },
        config={"configurable": {"thread_id": "conv-conflict"}},
        stream_mode="custom",
    ):
        chunks.append(chunk)
    content = "".join(
        (chunk.get("choices") or [{}])[0].get("delta", {}).get("content", "")
        for chunk in chunks
        if isinstance(chunk, dict)
    )
    assert "Approval decision was already used" in content
    statuses = [
        chunk["brass_status"]
        for chunk in chunks
        if isinstance(chunk, dict) and isinstance(chunk.get("brass_status"), dict)
    ]
    assert statuses[-1]["description"] == "Agent General failed"
    assert statuses[-1]["done"] is True

def test_approval_decrypt_failure_marks_resume_failed(monkeypatch):
    store = FakeApprovalStore()
    _enable_app(monkeypatch, store)
    record = _record(
        actor="user:alice",
        continuation={
            "messages": [{"role": "user", "content": "run"}],
            "user": {"user_id": "alice", "auth_method": "forwarded"},
            "explicit_agent_id": "general_assistant",
        },
    )
    record.continuation_error = "approval continuation could not be decrypted"
    store.records[record.id] = record
    headers = {
        "Authorization": "Bearer test-token",
        "X-OpenWebUI-User-Id": "alice",
        "X-OpenWebUI-User-Role": "user",
    }

    class FailIfCalledGraph:
        async def ainvoke(self, state, config):
            raise AssertionError("graph must not resume with unreadable continuation")

    with TestClient(app) as client:
        app.state.graph = FailIfCalledGraph()
        response = client.post(
            f"/api/approvals/{record.id}/decision",
            headers=headers,
            json={"decision": "approve"},
        )
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "failed"
    assert body["approval"]["resume_status"] == "failed"
    assert body["final"] == "The approved action could not be resumed."


@pytest.mark.asyncio
async def test_parallel_node_cancels_branch_tasks_on_outer_cancellation():
    from app.agents.registry import AgentRegistry
    from app.orchestration.workflows import WorkflowCard, WorkflowRegistry

    state_flags = {"cancelled": False}

    class SlowAgent:
        def __init__(self, card):
            self.card = card

        async def run(self, messages):
            try:
                await asyncio.sleep(10)
            except asyncio.CancelledError:
                state_flags["cancelled"] = True
                raise
            return {
                "agent_id": self.card.id,
                "output": "slow",
                "status": "ok",
                "usage": {},
                "citations": [],
            }

    class Factory:
        def build(self, card, bundle=None, **kwargs):
            return SlowAgent(card)

    registry = AgentRegistry([AgentCard(id="slow", name="Slow")])
    card = WorkflowCard.model_validate(
        {
            "id": "cancel_par",
            "nodes": [
                {
                    "id": "both",
                    "kind": "parallel",
                    "refs": ["slow"],
                    "read_only": True,
                }
            ],
        }
    )
    workflows = WorkflowRegistry.from_cards(
        [card], agents=registry, factory=Factory()
    )
    graph = build_graph(registry, Factory(), workflow_registry=workflows)
    task = asyncio.create_task(
        graph.ainvoke(
            {
                "request_id": "req-cancel",
                "conversation_id": "conv-cancel",
                "messages": [{"role": "user", "content": "go"}],
                "explicit_workflow_id": "cancel_par",
            },
            config={"configurable": {"thread_id": "conv-cancel"}},
        )
    )
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.sleep(0.05)
    assert state_flags["cancelled"] is True


@pytest.mark.asyncio
async def test_resume_record_tracks_run_in_run_manager():
    from app.services.runs import RunManager

    manager = RunManager()
    record = _record(
        continuation={
            "request_id": "req-1",
            "conversation_id": "conv-1",
            "messages": [{"role": "user", "content": "run"}],
            "user": {"user_id": "alice", "auth_method": "forwarded"},
            "explicit_agent_id": "general_assistant",
        }
    )

    resumed = await resume_record(
        _RecordingGraph(), record, run_manager=manager
    )

    assert resumed is not None
    assert resumed["status"] == "ok"
    run = manager.get("req-1")
    assert run is not None
    assert run.status == "completed"
    assert run.agent_id == "general_assistant"


@pytest.mark.asyncio
async def test_cancel_waiting_approval_prevents_stale_resume():
    store = FakeApprovalStore()
    manager = RunManager(None, store)
    record = _record(
        continuation={
            "request_id": "req-1",
            "conversation_id": "conv-1",
            "messages": [{"role": "user", "content": "run"}],
            "user": {"user_id": "alice", "auth_method": "forwarded"},
            "explicit_agent_id": "general_assistant",
        }
    )
    store.records[record.id] = record
    manager.start("req-1", workflow_id="bug_fix")
    manager.update_sandbox("req-1", "sbx-1")
    manager.finish("req-1", "approval_required", approval_id=record.id)

    outcome = await manager.cancel("req-1", actor="admin:bob")

    assert outcome.cancelled == ["req-1"]
    assert manager.is_cancelled("req-1") is True
    assert record.status == "cancelled"
    assert record.consumed_at is not None
    assert record.resume_status == "cancelled"
    graph = _RecordingGraph()
    resumed = await resume_record(graph, record, run_manager=manager)
    assert resumed is not None
    assert resumed["status"] == "cancelled"
    assert graph.calls == []


@pytest.mark.asyncio
async def test_cancel_during_approval_resume_marks_resume_status_cancelled():
    from starlette.requests import Request

    from app.api.approvals import _resume

    store = FakeApprovalStore()
    record = _record(
        status="approved",
        continuation={
            "request_id": "req-1",
            "conversation_id": "conv-1",
            "messages": [{"role": "user", "content": "run"}],
            "user": {"user_id": "alice", "auth_method": "forwarded"},
            "explicit_agent_id": "general_assistant",
        },
    )
    store.records[record.id] = record
    manager = RunManager(None, store)

    class SlowGraph:
        def __init__(self) -> None:
            self.started = asyncio.Event()

        async def ainvoke(self, state, config):
            self.started.set()
            await asyncio.sleep(10)
            return {"status": "ok", "final": "should not finish"}

    graph_instance = SlowGraph()

    class State:
        approval_store = store
        run_manager = manager
        graph = graph_instance

    class App:
        state = State()

    request = Request(
        {"type": "http", "method": "POST", "path": "/", "headers": [], "app": App()}
    )
    task = asyncio.create_task(_resume(request, record))
    await asyncio.wait_for(graph_instance.started.wait(), timeout=2)

    outcome = await manager.cancel("req-1", actor="admin:bob")
    resumed, resume_status, resume_error = await asyncio.wait_for(task, timeout=3)

    assert outcome.cancelled == ["req-1"]
    assert resumed is not None
    assert resumed["status"] == "cancelled"
    assert resume_status == "cancelled"
    assert resume_error == "run cancelled"
    assert record.status == "cancelled"
    assert record.resume_status == "cancelled"
