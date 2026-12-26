import json
from types import SimpleNamespace

import pytest

from app.agents.generic import GenericAgent, _ToolBinding
from app.agents.registry import AgentCard, AgentRegistry, Execution
from app.agents.resolver import ResourceBundle
from app.orchestration.graph import build_graph
from app.orchestration.workflows import WorkflowCard, WorkflowRegistry
from app.security.context import UserContext
from app.security.policy import AccessRule, Authorizer, SecurityPolicy
from app.services.mcp import McpTool
from app.services.sandbox import (
    SandboxConfig,
    SandboxError,
    SandboxManager,
    call_sandbox_tool,
)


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


def _response(content=None, tool_calls=None):
    message = SimpleNamespace(content=content, tool_calls=tool_calls)
    return SimpleNamespace(choices=[SimpleNamespace(message=message)], usage=None)


def _tool_call(name, arguments):
    return SimpleNamespace(
        id="call-1",
        type="function",
        function=SimpleNamespace(name=name, arguments=json.dumps(arguments)),
    )


def test_context_budget_elides_old_tool_results():
    card = AgentCard(
        id="local",
        name="Local",
        model={"name": "small", "context_tokens": 600, "max_output_tokens": 100},
        execution=Execution(max_iterations=2, citations="off"),
    )
    bundle = ResourceBundle(agent_id="local", prompt="system", model="small")
    client = _Client([])
    agent = GenericAgent(card, client, bundle)
    bindings = [
        _ToolBinding(
            tool=McpTool(name="ping", description="ping", input_schema={}),
            name="ragatool__ping",
        )
    ]
    messages = [
        {"role": "system", "content": "system"},
        {"role": "user", "content": "task"},
        {"role": "tool", "tool_call_id": "1", "content": "A" * 5000},
        {"role": "tool", "tool_call_id": "2", "content": "B" * 50},
    ]
    fitted = agent._fit_context(messages, bindings)
    assert "older tool result elided" in fitted[2]["content"]
    assert fitted[-1]["content"] == "B" * 50


@pytest.mark.asyncio
async def test_local_sandbox_workspace_tools_and_confinement():
    manager = SandboxManager(SandboxConfig(allow_local_backend=True))
    async with manager.session() as sandbox:
        await sandbox.write_file("src/app.py", "print('hi')\n")
        assert "print('hi')" in await sandbox.read_file("src/app.py")
        assert "src/" in await sandbox.list_dir(".")
        assert "print" in await sandbox.grep("print", path="src")
        exec_result = await sandbox.exec("printf hello")
        assert exec_result.exit_code == 0
        assert exec_result.stdout == "hello"
        patch = (
            "--- a/src/app.py\n"
            "+++ b/src/app.py\n"
            "@@ -1 +1 @@\n"
            "-print('hi')\n"
            "+print('bye')\n"
        )
        applied = await sandbox.apply_patch(patch)
        assert applied.exit_code == 0
        assert "print('bye')" in await sandbox.read_file("src/app.py")
        with pytest.raises(SandboxError):
            await sandbox.read_file("../outside.txt")
        with pytest.raises(SandboxError):
            await sandbox.write_file("/etc/passwd", "no")
    assert sandbox.root is None


@pytest.mark.asyncio
async def test_sandbox_exec_timeout_and_output_cap():
    config = SandboxConfig(
        allow_local_backend=True,
        profiles={
            "default": {
                "timeout_seconds": 1,
                "max_output_chars": 10,
            }
        },
    )
    manager = SandboxManager(config)
    async with manager.session() as sandbox:
        timed = await sandbox.exec("sleep 3")
        assert timed.timed_out is True
        assert timed.exit_code == -1
        big = await sandbox.exec("printf 'abcdefghijklmnop'")
        assert big.truncated is True
        assert "truncated" in big.stdout


@pytest.mark.asyncio
async def test_sandbox_extract_patch_with_git_repo():
    manager = SandboxManager(SandboxConfig(allow_local_backend=True))
    async with manager.session() as sandbox:
        init = await sandbox.exec(
            "git init -q && git config user.email test@example.com "
            "&& git config user.name Test"
        )
        assert init.exit_code == 0
        await sandbox.write_file("README.md", "one\n")
        assert (await sandbox.exec("git add -A && git commit -qm init")).exit_code == 0
        await sandbox.write_file("README.md", "two\n")
        patch = await sandbox.extract_patch()
        assert "-one" in patch and "+two" in patch


@pytest.mark.asyncio
async def test_agent_uses_sandbox_tools_in_brass_loop():
    manager = SandboxManager(SandboxConfig(allow_local_backend=True))
    async with manager.session() as sandbox:
        card = AgentCard(
            id="developer",
            name="Developer",
            execution=Execution(max_iterations=3, citations="off"),
        )
        bundle = ResourceBundle(
            agent_id=card.id,
            prompt="system",
            model="fake-model",
            sandbox=sandbox,
        )
        client = _Client(
            [
                _response(
                    tool_calls=[
                        _tool_call(
                            "sandbox__write_file",
                            {"path": "hello.txt", "content": "from model"},
                        )
                    ]
                ),
                _response(content="written"),
            ]
        )
        agent = GenericAgent(card, client, bundle)
        result = await agent.run([{"role": "user", "content": "write hello.txt"}])

        assert result["output"] == "written"
        assert "from model" in await sandbox.read_file("hello.txt")
        first_call = client.chat.completions.calls[0]
        names = [tool["function"]["name"] for tool in first_call["tools"]]
        assert "sandbox__write_file" in names
        assert "sandbox workspace" in first_call["messages"][0]["content"]


@pytest.mark.asyncio
async def test_agent_tool_allowlist_hides_unpermitted_sandbox_tools():
    manager = SandboxManager(SandboxConfig(allow_local_backend=True))
    async with manager.session() as sandbox:
        card = AgentCard(
            id="developer",
            name="Developer",
            resources={"tools": ["sandbox:read_file", "sandbox:apply_patch"]},
            execution=Execution(max_iterations=2, citations="off"),
        )
        bundle = ResourceBundle(
            agent_id=card.id,
            prompt="system",
            model="fake-model",
            sandbox=sandbox,
        )
        client = _Client([_response(content="done")])
        agent = GenericAgent(card, client, bundle)
        await agent.run([{"role": "user", "content": "edit"}])

        first_call = client.chat.completions.calls[0]
        names = [tool["function"]["name"] for tool in first_call["tools"]]
        assert names == ["sandbox__read_file", "sandbox__apply_patch"]
        system_prompt = first_call["messages"][0]["content"]
        assert "sandbox__read_file" in system_prompt
        assert "sandbox__apply_patch" in system_prompt
        assert "sandbox__exec" not in system_prompt
        assert "sandbox__write_file" not in system_prompt


@pytest.mark.asyncio
async def test_agent_tool_allowlist_supports_glob_patterns():
    manager = SandboxManager(SandboxConfig(allow_local_backend=True))
    async with manager.session() as sandbox:
        card = AgentCard(
            id="developer",
            name="Developer",
            resources={"tools": ["sandbox:read_*", "sandbox:*_dir"]},
            execution=Execution(max_iterations=2, citations="off"),
        )
        bundle = ResourceBundle(
            agent_id=card.id,
            prompt="system",
            model="fake-model",
            sandbox=sandbox,
        )
        client = _Client([_response(content="done")])
        agent = GenericAgent(card, client, bundle)
        await agent.run([{"role": "user", "content": "hello"}])

        names = [
            tool["function"]["name"]
            for tool in client.chat.completions.calls[0]["tools"]
        ]
        assert names == ["sandbox__read_file", "sandbox__list_dir"]


@pytest.mark.asyncio
async def test_agent_tool_allowlist_denies_runtime_binding():
    card = AgentCard(
        id="developer",
        name="Developer",
        resources={"tools": ["sandbox:read_file"]},
        execution=Execution(max_iterations=2, citations="off"),
    )
    bundle = ResourceBundle(agent_id=card.id, prompt="system", model="fake-model")
    agent = GenericAgent(card, _Client([]), bundle)
    binding = _ToolBinding(
        tool=McpTool(name="write_file", description="write", input_schema={}),
        name="sandbox__write_file",
        server_id="sandbox",
    )
    message = await agent._execute_tool_call(
        _tool_call("sandbox__write_file", {"path": "x", "content": "y"}),
        {"sandbox__write_file": binding},
    )
    assert "not authorized" in message["content"]


@pytest.mark.asyncio
async def test_agent_tool_allowlist_empty_denies_all_tools():
    manager = SandboxManager(SandboxConfig(allow_local_backend=True))
    async with manager.session() as sandbox:
        card = AgentCard(
            id="developer",
            name="Developer",
            resources={"tools": []},
            execution=Execution(max_iterations=2, citations="off"),
        )
        bundle = ResourceBundle(
            agent_id=card.id,
            prompt="system",
            model="fake-model",
            sandbox=sandbox,
        )
        client = _Client([_response(content="plain answer")])
        agent = GenericAgent(card, client, bundle)
        result = await agent.run([{"role": "user", "content": "hello"}])

        assert result["output"] == "plain answer"
        assert "tools" not in client.chat.completions.calls[0]
        assert "## Tools" not in client.chat.completions.calls[0]["messages"][0]["content"]


@pytest.mark.asyncio
async def test_read_only_sandbox_hides_mutating_tools():
    manager = SandboxManager(SandboxConfig(allow_local_backend=True))
    async with manager.session() as sandbox:
        card = AgentCard(
            id="reviewer",
            name="Reviewer",
            execution=Execution(max_iterations=2, citations="off"),
        )
        bundle = ResourceBundle(
            agent_id=card.id,
            prompt="system",
            model="fake-model",
            sandbox=sandbox,
            sandbox_read_only=True,
        )
        client = _Client([_response(content="reviewed")])
        agent = GenericAgent(card, client, bundle)
        await agent.run([{"role": "user", "content": "review"}])

        names = [
            tool["function"]["name"]
            for tool in client.chat.completions.calls[0]["tools"]
        ]
        assert "sandbox__read_file" in names
        assert "sandbox__write_file" not in names
        assert "sandbox__edit_file" not in names
        assert "sandbox__apply_patch" not in names
        assert "sandbox__exec" not in names


@pytest.mark.asyncio
async def test_sandbox_tool_approval_and_authorization():
    manager = SandboxManager(SandboxConfig(allow_local_backend=True))
    async with manager.session() as sandbox:
        card = AgentCard(
            id="developer",
            name="Developer",
            execution=Execution(max_iterations=2, citations="off"),
        )
        bundle = ResourceBundle(
            agent_id=card.id,
            prompt="system",
            model="fake-model",
            sandbox=sandbox,
        )
        authorizer = Authorizer(
            SecurityPolicy(
                default="deny",
                authenticated=AccessRule(agents=["*"], tools=["sandbox:read_file"]),
                approval_required=["sandbox:write_file"],
            ),
            enforce=True,
        )
        client = _Client([_response(content="done")])
        agent = GenericAgent(
            card,
            client,
            bundle,
            user=UserContext(user_id="alice", auth_method="forwarded"),
            authorizer=authorizer,
        )
        await agent.run([{"role": "user", "content": "write"}])
        names = [
            tool["function"]["name"]
            for tool in client.chat.completions.calls[0]["tools"]
        ]
        assert names == ["sandbox__read_file"]

    async with manager.session() as sandbox:
        card = AgentCard(
            id="developer",
            name="Developer",
            execution=Execution(max_iterations=2, citations="off"),
        )
        bundle = ResourceBundle(
            agent_id=card.id,
            prompt="system",
            model="fake-model",
            sandbox=sandbox,
        )
        approver_policy = Authorizer(
            SecurityPolicy(
                default="deny",
                authenticated=AccessRule(agents=["*"], tools=["sandbox:*"]),
                approval_required=["sandbox:write_file"],
            ),
            enforce=True,
        )
        client = _Client(
            [
                _response(
                    tool_calls=[
                        _tool_call(
                            "sandbox__write_file",
                            {"path": "blocked.txt", "content": "no"},
                        )
                    ]
                ),
                _response(content="denied"),
            ]
        )
        agent = GenericAgent(
            card,
            client,
            bundle,
            user=UserContext(user_id="alice", auth_method="forwarded"),
            authorizer=approver_policy,
        )
        await agent.run([{"role": "user", "content": "write"}])
        assert not (sandbox.workspace / "blocked.txt").exists()
        assert "approval required" in client.chat.completions.calls[1]["messages"][-1]["content"]


@pytest.mark.asyncio
async def test_workflow_shares_one_sandbox_between_agents():
    manager = SandboxManager(SandboxConfig(allow_local_backend=True))

    class WritingAgent:
        def __init__(self, card, bundle):
            self.card = card
            self.bundle = bundle

        async def run(self, messages):
            await self.bundle.sandbox.write_file("work.txt", "developer output")
            return {
                "agent_id": self.card.id,
                "output": f"wrote:{self.bundle.sandbox.id}",
                "status": "ok",
                "usage": {},
                "citations": [],
            }

        async def astream_chunks(self, messages):
            result = await self.run(messages)
            yield {
                "id": "chatcmpl-x",
                "object": "chat.completion.chunk",
                "choices": [
                    {
                        "index": 0,
                        "delta": {"content": result["output"]},
                        "finish_reason": "stop",
                    }
                ],
            }

    class ReadingAgent(WritingAgent):
        async def run(self, messages):
            text = await self.bundle.sandbox.read_file("work.txt")
            return {
                "agent_id": self.card.id,
                "output": f"read:{text}:{self.bundle.sandbox.id}",
                "status": "ok",
                "usage": {},
                "citations": [],
            }

    class Factory:
        def __init__(self):
            self.agents = []

        def build(self, card, bundle=None, **kwargs):
            agent = (
                WritingAgent(card, bundle)
                if card.id == "developer"
                else ReadingAgent(card, bundle)
            )
            self.agents.append(agent)
            return agent

    agents = AgentRegistry(
        [
            AgentCard(id="developer", name="Developer"),
            AgentCard(id="reviewer", name="Reviewer"),
        ]
    )
    factory = Factory()
    workflow = WorkflowCard.model_validate(
        {
            "id": "dev_review",
            "sandbox": "default",
            "nodes": [
                {"id": "develop", "kind": "agent", "ref": "developer"},
                {"id": "review", "kind": "agent", "ref": "reviewer"},
            ],
            "edges": [{"from": "develop", "to": "review"}],
        }
    )
    workflows = WorkflowRegistry.from_cards(
        [workflow],
        agents=agents,
        factory=factory,
        sandbox_config=manager.config,
    )
    graph = build_graph(
        agents,
        factory,
        workflow_registry=workflows,
        sandbox_manager=manager,
    )
    result = await graph.ainvoke(
        {
            "request_id": "req-sbx",
            "conversation_id": "conv-sbx",
            "messages": [{"role": "user", "content": "do it"}],
            "explicit_workflow_id": "dev_review",
        },
        config={"configurable": {"thread_id": "conv-sbx"}},
    )
    assert result["status"] == "ok"
    assert "developer output" in result["final"]
    first = factory.agents[0].bundle.sandbox
    second = factory.agents[1].bundle.sandbox
    assert first.id == second.id
    assert result["sandbox_id"] == first.id
    assert first.root is None


@pytest.mark.asyncio
async def test_local_sandbox_edit_file_and_tolerant_apply_patch():
    manager = SandboxManager(SandboxConfig(allow_local_backend=True))
    async with manager.session() as sandbox:
        await sandbox.write_file(
            "repo/app.py",
            "def f(x): \n"
            "    return x + 1\n"
            "def g(x):\n"
            "    return x + 2\n",
        )
        res = await call_sandbox_tool(
            sandbox,
            "edit_file",
            {
                "path": "/workspace/repo/app.py",
                "old_text": "return x + 1",
                "new_text": "return x + 10",
                "start_line": 2,
                "end_line": 2,
            },
        )
        assert not res.is_error
        assert "Edited repo/app.py" in res.text

        patch = (
            "--- a/repo/app.py\n"
            "+++ b/repo/app.py\n"
            "@@ -1,2 +1,2 @@\n"
            " def f(x):\n"
            "-    return x + 10\n"
            "+    return x + 20\n"
        )
        applied = await sandbox.apply_patch(patch)
        assert applied.exit_code == 0
        assert "return x + 20" in await sandbox.read_file("repo/app.py")
