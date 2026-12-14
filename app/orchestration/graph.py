"""LangGraph request lifecycle (single-agent MVP, §8.1).

START -> route -> run_agent -> END. Compiled once with an in-memory checkpointer
for local dev; swap to the PostgreSQL checkpointer in M3.
"""

from dataclasses import asdict
from typing import Any

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.checkpoint.memory import MemorySaver
from langgraph.config import get_stream_writer
from langgraph.graph import END, START, StateGraph

from ..agents.factory import AgentFactory
from ..agents.registry import AgentRegistry
from ..agents.resolver import resolve_dependencies
from ..agents.runtime import run_agent
from ..registries.mcp_registry import McpRegistry
from ..registries.skill_registry import SkillRegistry
from ..services.tracing import span
from .router import Router, select_agent
from .state import OrchestratorState


def build_graph(
    registry: AgentRegistry,
    factory: AgentFactory,
    checkpointer: BaseCheckpointSaver | None = None,
    router: Router | None = None,
    mcp_registry: McpRegistry | None = None,
    skill_registry: SkillRegistry | None = None,
):
    async def route_node(state: OrchestratorState) -> dict[str, Any]:
        messages = state.get("messages", [])
        explicit = state.get("explicit_agent_id")
        with span("route", input=messages) as route_span:
            if router is None:
                card, route = select_agent(messages, registry, explicit_agent_id=explicit)
                update: dict[str, Any] = {
                    "route": route,
                    "agent_id": card.id if card else None,
                }
            else:
                routing, extra = await router.route(
                    messages,
                    explicit=explicit,
                    sticky=state.get("agent_id"),
                    prior_confidence=(state.get("route") or {}).get("confidence"),
                    last_status=state.get("status"),
                )
                update = {"route": asdict(routing), "agent_id": routing.agent_id, **extra}
            route_span.update(
                output=update["route"],
                metadata={"agent_id": update.get("agent_id")},
            )
        return update

    async def run_agent_node(state: OrchestratorState) -> dict[str, Any]:
        agent_id = state.get("agent_id")
        card = registry.get(agent_id) if agent_id else None
        span_name = "agent.stream" if state.get("stream") else "agent.run"
        with span(span_name, metadata={"agent_id": agent_id}) as agent_span:
            if card is None:
                agent_span.update(output="No agent available.")
                return {"status": "no_agent", "final": "No agent available.", "citations": []}

            with span("resolve_dependencies", metadata={"agent_id": agent_id}) as resolve_span:
                bundle = resolve_dependencies(card, mcp_registry, skill_registry)
                resolve_span.update(
                    output={
                        "mcp": [server.id for server in bundle.mcp],
                        "skills": [skill.id for skill in bundle.skills],
                    }
                )

            agent = factory.build(card, bundle)
            messages = state.get("messages", [])
            on_chunk = get_stream_writer() if state.get("stream") else None
            result = await run_agent(card, agent, messages, on_chunk=on_chunk)
            citations = result.get("citations") or []
            agent_span.update(
                output=result["output"],
                metadata={"status": result["status"], "citations": citations},
            )
            return {
                "agent_results": [result],
                "final": result["output"],
                "status": result["status"],
                "citations": citations,
            }

    graph = StateGraph(OrchestratorState)
    graph.add_node("route", route_node)
    graph.add_node("run_agent", run_agent_node)
    graph.add_edge(START, "route")
    graph.add_edge("route", "run_agent")
    graph.add_edge("run_agent", END)
    return graph.compile(checkpointer=checkpointer or MemorySaver())
