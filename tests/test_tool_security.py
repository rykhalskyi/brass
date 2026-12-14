import json
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from app.agents.generic import GenericAgent
from app.agents.registry import AgentCard
from app.agents.resolver import ResourceBundle
from app.registries.mcp_registry import McpServer
from app.security.approval import ApprovalDecision
from app.security.context import UserContext
from app.security.policy import AccessRule, Authorizer, SecurityPolicy
from app.services.audit import arguments_digest
from app.services.mcp import McpTool, McpToolResult


def _server() -> McpServer:
    return McpServer(
        id="ragatool",
        name="Ragatool",
        transport="streamable-http",
        endpoint="http://ragatool/mcp",
    )


def _tool(name: str = "ping") -> McpTool:
    return McpTool(
        name=name,
        description="Ping",
        input_schema={"type": "object", "properties": {}},
    )


def _tool_call(name: str = "ragatool__ping", arguments: str = "{}", call_id: str = "call-1"):
    return SimpleNamespace(
        id=call_id,
        type="function",
        function=SimpleNamespace(name=name, arguments=arguments),
    )


def _response(content=None, tool_calls=None, usage=None):
    message = SimpleNamespace(content=content, tool_calls=tool_calls)
    return SimpleNamespace(choices=[SimpleNamespace(message=message)], usage=usage)


class _Completions:
    def __init__(self, responses):
        self._responses = list(responses)
        self.calls: list[dict] = []

    async def create(self, **kwargs):
        self.calls.append(kwargs)
        return self._responses.pop(0)


class _Client:
    def __init__(self, responses):
        self.chat = SimpleNamespace(completions=_Completions(responses))


def _agent(responses, *, policy=None, approver=None):
    card = AgentCard(id="general_assistant", name="General")
    bundle = ResourceBundle(
        agent_id=card.id,
        prompt="system",
        model="fake-model",
        mcp=[_server()],
        skills=[],
    )
    authorizer = Authorizer(policy) if policy is not None else None
    return GenericAgent(
        card,
        _Client(responses),
        bundle,
        user=UserContext(user_id="alice", role="user", auth_method="forwarded"),
        authorizer=authorizer,
        approver=approver,
        request_id="req-1",
        conversation_id="conv-1",
    )


def _audit_records(caplog):
    return [
        json.loads(record.getMessage().removeprefix("audit "))
        for record in caplog.records
        if record.name == "brass.audit"
    ]


@pytest.mark.asyncio
async def test_unauthorized_tool_hidden_from_catalog_and_blocked_at_execution(caplog):
    policy = SecurityPolicy(
        default="deny",
        authenticated=AccessRule(tools=["ragatool:ping"]),
    )
    agent = _agent(
        [
            _response(content="blocked"),
        ],
        policy=policy,
    )

    with patch(
        "app.agents.generic.list_tools_cached",
        AsyncMock(return_value=[_tool("ping"), _tool("delete")]),
    ):
        bindings = await agent._catalog()

    assert [binding.tool.name for binding in bindings] == ["ping"]

    binding = SimpleNamespace(
        tool=_tool("delete"),
        name="ragatool__delete",
        server=_server(),
        handler=None,
    )
    with (
        caplog.at_level(logging.INFO, logger="brass.audit"),
        patch("app.agents.generic.call_tool", AsyncMock()) as call,
    ):
        message = await agent._execute_tool_call(
            _tool_call(name="ragatool__delete", arguments='{"secret": "TOP_SECRET"}'),
            {"ragatool__delete": binding},
        )

    call.assert_not_awaited()
    assert message["role"] == "tool"
    assert "not authorized" in message["content"]
    records = _audit_records(caplog)
    assert records[-1]["outcome"] == "denied"
    assert records[-1]["actor"] == "user:alice"
    assert records[-1]["args_digest"] == arguments_digest(
        {"secret": "TOP_SECRET"}
    )


@pytest.mark.asyncio
async def test_authorized_tool_call_is_audited_without_secret_arguments(caplog):
    policy = SecurityPolicy(
        default="deny",
        authenticated=AccessRule(tools=["ragatool:*"]),
    )
    agent = _agent(
        [
            _response(
                tool_calls=[
                    _tool_call(arguments='{"query": "TOP_SECRET", "token": "tok"}')
                ]
            ),
            _response(content="done"),
        ],
        policy=policy,
    )

    with (
        caplog.at_level(logging.INFO, logger="brass.audit"),
        patch("app.agents.generic.list_tools_cached", AsyncMock(return_value=[_tool()])),
        patch(
            "app.agents.generic.call_tool",
            AsyncMock(return_value=McpToolResult("42")),
        ) as call,
    ):
        result = await agent.run([{"role": "user", "content": "ping"}])

    assert result["output"] == "done"
    call.assert_awaited_once()
    [record] = _audit_records(caplog)
    assert record["request_id"] == "req-1"
    assert record["conversation_id"] == "conv-1"
    assert record["agent_id"] == "general_assistant"
    assert record["actor"] == "user:alice"
    assert record["server"] == "ragatool"
    assert record["tool"] == "ping"
    assert record["outcome"] == "ok"
    assert record["latency_ms"] >= 0
    assert record["args_digest"] == arguments_digest(
        {"query": "TOP_SECRET", "token": "tok"}
    )

    audit_text = "\n".join(
        r.getMessage() for r in caplog.records if r.name == "brass.audit"
    )
    assert "TOP_SECRET" not in audit_text
    assert "tok" not in audit_text


@pytest.mark.asyncio
async def test_tool_error_is_audited_by_type_without_error_text(caplog):
    policy = SecurityPolicy(
        default="deny",
        authenticated=AccessRule(tools=["ragatool:*"]),
    )
    agent = _agent(
        [
            _response(tool_calls=[_tool_call()]),
            _response(content="failed"),
        ],
        policy=policy,
    )

    with (
        caplog.at_level(logging.INFO, logger="brass.audit"),
        patch("app.agents.generic.list_tools_cached", AsyncMock(return_value=[_tool()])),
        patch(
            "app.agents.generic.call_tool",
            AsyncMock(side_effect=RuntimeError("TOP_SECRET in error")),
        ),
    ):
        await agent.run([{"role": "user", "content": "ping"}])

    [record] = _audit_records(caplog)
    assert record["outcome"] == "error"
    assert record["error_type"] == "RuntimeError"
    assert "TOP_SECRET" not in json.dumps(record)


@pytest.mark.asyncio
async def test_approval_required_tool_is_denied_by_default_and_audited(caplog):
    policy = SecurityPolicy(
        default="deny",
        authenticated=AccessRule(tools=["ragatool:*"]),
        approval_required=["ragatool:ping"],
    )
    agent = _agent(
        [
            _response(tool_calls=[_tool_call()]),
            _response(content="approval needed"),
        ],
        policy=policy,
    )

    with (
        caplog.at_level(logging.INFO, logger="brass.audit"),
        patch("app.agents.generic.list_tools_cached", AsyncMock(return_value=[_tool()])),
        patch("app.agents.generic.call_tool", AsyncMock()) as call,
    ):
        result = await agent.run([{"role": "user", "content": "ping"}])

    call.assert_not_awaited()
    assert result["output"] == "approval needed"
    tool_message = agent._client.chat.completions.calls[1]["messages"][-1]
    assert "approval required" in tool_message["content"]
    [record] = _audit_records(caplog)
    assert record["outcome"] == "approval_required"


@pytest.mark.asyncio
async def test_custom_approver_can_allow_tool(caplog):
    class Approver:
        def __init__(self):
            self.requests = []

        async def approve(self, request):
            self.requests.append(request)
            return ApprovalDecision(allowed=True)

    approver = Approver()
    policy = SecurityPolicy(
        default="deny",
        authenticated=AccessRule(tools=["ragatool:*"]),
        approval_required=["ragatool:ping"],
    )
    agent = _agent(
        [
            _response(tool_calls=[_tool_call()]),
            _response(content="done"),
        ],
        policy=policy,
        approver=approver,
    )

    with (
        caplog.at_level(logging.INFO, logger="brass.audit"),
        patch("app.agents.generic.list_tools_cached", AsyncMock(return_value=[_tool()])),
        patch(
            "app.agents.generic.call_tool",
            AsyncMock(return_value=McpToolResult("42")),
        ) as call,
    ):
        result = await agent.run([{"role": "user", "content": "ping"}])

    assert result["output"] == "done"
    call.assert_awaited_once()
    assert approver.requests[0].actor == "user:alice"
    assert approver.requests[0].server == "ragatool"
    assert approver.requests[0].tool == "ping"
    [record] = _audit_records(caplog)
    assert record["outcome"] == "ok"
