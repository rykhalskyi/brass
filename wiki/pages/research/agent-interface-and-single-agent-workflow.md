---
created: 2026-11-27
type: research
status: proposed
summary: Derived agent interface, single-agent orchestrator graph, hybrid sticky routing, and open decisions.
---

# Agent Interface & Single-Agent Orchestration

Findings from analyzing the architecture baseline (see
[`../../../docs/brass-section.md`](../../../docs/brass-section.md), now with §4.3 and
§8.1 integrated). The document's load-bearing contracts were underspecified; this
page pins the two that the MVP depends on, and lists what remains undecided.

## Agent interface (derived)

Every agent — config- or code-authored — implements one protocol so the runtime,
router and factory treat them uniformly.

```python
class AgentContext(BaseModel):
    request_id: str
    conversation_id: str
    messages: list[Message]
    user: UserContext            # identity + permissions
    state: dict                  # shared LangGraph state
    resources: ResourceBundle    # authorized: llm, rag, mcp, prompts

class AgentResult(BaseModel):
    agent_id: str
    output: str
    structured: dict | None
    citations: list[Citation]
    tool_calls: list[ToolCall]
    usage: Usage
    status: Literal["ok", "needs_clarification", "out_of_scope", "failed"]

class Agent(Protocol):
    id: str
    async def run(self, ctx: AgentContext) -> AgentResult: ...
    async def astream(self, ctx: AgentContext) -> AsyncIterator[Event]: ...
```

Implementation kinds, resolved by the card — never by hardcoded id:

- `kind: generic` → `GenericAgent(card)` (config-driven loop).
- `kind: python` → `entrypoint: pkg.mod:Class` implementing the protocol.
- `kind: container` → remote `endpoint` exposing the same contract.

The kernel knows the fixed set of *kinds* (extension mechanism) but not any specific
agent. The router reads each card's `activation` block, so adding a card makes the
agent routable with no code change.

## Single-agent orchestrator (MVP)

```
START → load_conversation → route → resolve_dependencies → run_agent → respond → END
```

- `load_conversation` — sticky agent, centroid, summary from PostgreSQL.
- `route` — hybrid gate; may keep or switch the sticky agent.
- `resolve_dependencies` — card → Langfuse prompt, LiteLLM alias, authorized MCP/RAG.
- `run_agent` — factory instantiates by `card.kind`; emits §12 events.
- `respond` — format + SSE to Open WebUI.

State is future-proofed for multi-agent: `agent_results` is an additive list, so
adding workflows later does not migrate the schema. Graph compiled once with
`checkpointer=pg_checkpointer`.

## Hybrid sticky routing

Classifier runs **only** on: cold start, hard override (explicit selection), or when a
cheap gate fires (topic drift vs. centroid, TTL expired, low initial confidence,
`out_of_scope`/`failed`, periodic sampling). Switching requires hysteresis
(`new.confidence > current + MARGIN` and `> ABS_MIN`).

Tier ladder: **rules → embedding similarity over cards (pgvector) → LLM classifier →
general assistant / clarify.** One embedding call can serve both agent matching and
the drift gate.

## Open technical decisions

Recorded as needing a call before/within Phase 1 (mirrors §18 of the doc):

1. Authentication mechanism (OIDC / forwarded Open WebUI identity / API keys).
2. SSE event envelope (id, type, data, ordering).
3. Routing knob values (`MARGIN`, `TTL_TURNS`, `SIM_THRESHOLD`, `ABS_MIN`, `K`).
4. Streaming ownership (agent yields events vs. runtime emits around `run`).
5. Tool-loop ownership (inside agent vs. graph nodes).
6. `ResourceBundle` client method signatures (RAG/MCP/LiteLLM).
7. Status/error taxonomy.

1–3 block implementation; 4–7 have workable defaults and can be refined.

## Recommended next step

Scaffold `app/` with the graph skeleton above and a single `generic` agent card, so
routing, dependencies and streaming are exercised end-to-end before adding agents.
