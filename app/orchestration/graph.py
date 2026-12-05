"""LangGraph request lifecycle (single-agent MVP, §8.1).

START -> route -> run_agent -> END. Compiled once with an in-memory checkpointer
for local dev; swap to the PostgreSQL checkpointer in M3.
"""

from typing import Any

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.checkpoint.memory import MemorySaver
from langgraph.config import get_stream_writer
from langgraph.graph import END, START, StateGraph

from ..agents.factory import AgentFactory
from ..agents.registry import AgentRegistry
from .router import select_agent
from .state import OrchestratorState


def build_graph(
    registry: AgentRegistry,
    factory: AgentFactory,
    checkpointer: BaseCheckpointSaver | None = None,
):
    async def route_node(state: OrchestratorState) -> dict[str, Any]:
        card, decision = select_agent(
            state.get("messages", []),
            registry,
            explicit_agent_id=state.get("agent_id"),
        )
        return {"route": decision, "agent_id": card.id if card else None}

    async def run_agent_node(state: OrchestratorState) -> dict[str, Any]:
        agent_id = state.get("agent_id")
        card = registry.get(agent_id) if agent_id else None
        if card is None:
            return {"status": "no_agent", "final": "No agent available."}

        agent = factory.build(card)
        messages = state.get("messages", [])
        if state.get("stream"):
            writer = get_stream_writer()
            parts: list[str] = []
            usage: dict[str, Any] = {}
            async for chunk in agent.astream_chunks(messages):
                writer(chunk)
                choices = chunk.get("choices") or []
                content = (choices[0].get("delta") or {}).get("content") if choices else None
                if content:
                    parts.append(content)
                if chunk.get("usage"):
                    usage = chunk["usage"]
            result = {
                "agent_id": card.id,
                "output": "".join(parts),
                "status": "ok",
                "usage": usage,
            }
        else:
            result = await agent.run(messages)
        return {"agent_results": [result], "final": result["output"], "status": result["status"]}

    graph = StateGraph(OrchestratorState)
    graph.add_node("route", route_node)
    graph.add_node("run_agent", run_agent_node)
    graph.add_edge(START, "route")
    graph.add_edge("route", "run_agent")
    graph.add_edge("run_agent", END)
    return graph.compile(checkpointer=checkpointer or MemorySaver())
