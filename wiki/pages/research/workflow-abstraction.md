---
created: 2026-12-01
type: research
status: proposed
summary: Workflow as the single routable abstraction (routable agents auto-lifted into single-node workflows), two-gate selection, and Langfuse prompts/tracing from Phase 1.
---

# Workflow as the Routable Abstraction

Design follow-up to
[`agent-interface-and-single-agent-workflow.md`](agent-interface-and-single-agent-workflow.md)
and the Phase 1 roadmap in
[`../architecture.md`](../architecture.md) (§8.1, §15).
Resolves the "agents vs. workflows at routing time" ambiguity by making workflows the
only routable unit, with agents lifted into single-node workflows automatically.

> **Update (D-46):** direct routing is opt-in via `routable: true` on the agent card.
> Only enabled routable agents auto-lift into `agent:<id>`; workflow-only agents remain
> usable as workflow `ref:` targets but are never selected directly.

## Decisions

- **D-10** — Workflow is the only routable abstraction; every enabled routable agent card
  is auto-lifted into a single-node workflow at registry build time (refined by D-46).
- **D-11** — Selection is two-gate: rule/explicit trigger, then complexity-gated semantic
  match, so single-agent workflows win by default.
- **D-12** — Langfuse prompts and tracing are part of Phase 1: prompts resolved as an
  agent resource, tracing via a callback, never a graph node.

## Auto-lift rule (a view, not stored config)

Lift agents when the registry is built; do not persist generated files.

```python
def lift(card: AgentCard) -> WorkflowSpec:
    return WorkflowSpec(
        id=f"agent:{card.id}",               # namespaced: never collides with explicit workflows
        source="auto",
        activation=card.activation,           # same matching signal as explicit workflows
        input=RunInput, output=AgentResult,   # typed boundary
        nodes=[Node(id="run", kind="agent", ref=card.id)],
        edges=[START -> "run" -> END],
        execution=card.execution,             # reuses max_iterations / timeout
    )

routable = [lift(c) for c in agents] + explicit_workflows
```

- **Router matches `workflow` specs only.** Sticky state maps an agent id to
  `agent:<id>`, so single-agent behavior is unchanged.
- **Collision policy:** explicit workflows use bare ids; lifted ones live under `agent:`.
- **Reload:** rebuild the lift whenever an agent card changes, then atomically swap the
  compiled registry (same path as workflow reload).
- **Boundary:** the lift wraps only `run_agent`; `resolve_dependencies` and `respond` stay
  in the outer orchestrator graph so streaming and I/O have one code path.

## Workflow card (closed node set)

```yaml
id: infra_remediation
kind: workflow
activation: { description: ..., keywords: [...], intent_categories: [...], priority: 90 }
input: { ... }        # typed boundary
output: { ... }
nodes:                # closed vocabulary: agent | branch | parallel | approval | transform
  - { id: analyze, kind: agent, ref: infrastructure_expert }
  - { id: plan, kind: agent, ref: developer }
  - { id: approve, kind: approval, when: "$state.plan.risk == 'high'" }
edges:
  - { from: analyze, to: plan }
  - { from: plan, to: approve, when: "$state.plan.risk == 'high'" }
  - { from: plan, to: summarize, when: "$state.plan.risk != 'high'" }
  - { from: approve, to: summarize }
  - { from: summarize, to: END }
execution: { max_steps: 8, timeout_seconds: 300 }
```

Keep the vocabulary closed so the config stays an adapter to LangGraph, not a competing
DSL (see [`../architecture.md`](../architecture.md) §4.1 on never
generating executable code from definitions). Complex behaviour goes to a `kind: python`
node/plugin.

## Two-gate selection

```
hard override ──────────► explicit workflow (no classifier)
task-shape gate (cheap) ─► simple: match AGENT-derived workflows
                        └► multi:  match explicit multi-agent workflows
fallback ───────────────► general assistant / clarify
```

Precedence is a ladder, not a cross-type score: `explicit > rule trigger > semantic match >
general`. Multi-agent workflows need `confidence > ABS_MIN` and a complexity signal, so a
simple question never wins a multi-agent workflow.

## Langfuse prompts (provisioning)

- Agent cards declare `prompt: { provider: langfuse, name, label }` (see
  [`../architecture.md`](../architecture.md) §4.2).
- `resolve_dependencies` calls `get_prompt(name, label)`, pins the returned **version** into
  state/context, and hands the compiled prompt to the agent via `ResourceBundle.prompts`.
- Cache with a TTL and fall back to a local markdown copy if Langfuse is down; record which
  source was used. Langfuse failure must not fail the request.
- Auto-lift inherits prompts for free; workflow-level prompts (e.g. a synthesizer) are
  declared on the workflow card and resolved the same way.

## Langfuse tracing (a callback, not a node)

- One Langfuse `CallbackHandler` per request, passed via `config={"callbacks": [...]}` to
  `ainvoke`/`astream`. LangChain callbacks propagate into subgraphs, so the lifted agent and
  every workflow node trace without per-node code.
- Span model: trace = request (`request_id`); span = workflow run (`workflow_id`,
  `config_version`); child span = agent node; generation = LLM call (with prompt version).
  Non-LangChain calls (LiteLLM/MCP/RAG) get manual spans.
- Root metadata: `request_id`, `conversation_id`, `workflow_id`, `agent_id`,
  `config_version`, prompt version, routing confidence/reason.
- Keep SSE events separate from tracing — same data, different audience.

## External config and apply

- Source: `config/workflows/` mounted (Docker volume / ConfigMap) or a GitOps repo; same
  layout in dev and prod.
- Apply: load → validate (schema, refs exist, graph acyclic/reachable, resources
  registered) → compile into `{workflow_id: CompiledGraph}` → atomic swap → fail closed and
  keep last-good on error. Trigger by file-watch or `POST /admin/workflows/reload`.
- Store a `config_version` (hash) on each run/checkpoint; refuse to resume a checkpoint
  across a changed state schema.

## Consequences

- Removes the agent-vs-workflow routing seam; one registry, one `RoutingDecision`, one
  factory.
- Single-agent is the degenerate workflow, so multi-agent is purely additive.
- Langfuse moves into **Phase 1** (was Phase 5): keep it thin — `get_prompt`, a callback
  factory, caching, local fallback. Defer evals, scoring, dashboards.
- New failure mode: Langfuse unavailable → mitigated by cache + local fallback.

## Next actions

1. Scaffold `app/` with the outer graph and the auto-lift in the registry.
2. Add `services/langfuse.py` (prompt client + tracer factory) before the first agent.
3. Pin the workflow YAML schema and the `config_version`/checkpoint rule as tickets.
