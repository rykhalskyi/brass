---
created: 2026-12-11
type: plan
status: proposed
summary: Phase 4 — Knowledge and tools. Finish skill injection, add the MCP client and tool loop (tools/list + tools/call), serve RAG via MCP (ragatool /mcp), then resource authorization, source attribution and tool-execution auditing.
---

# Phase 4 — Knowledge and tools (implementation plan)

Goal: give agents real capabilities — tools and retrieval — without moving the
kernel: agents stay declarative cards, resources stay registered centrally, and
every tool call is authorized and traced.

Source of truth: [`../architecture.md`](../architecture.md) §6 (registries),
§7 (MCP/RAG), §11 (security/approval), §12 (events), §15 (roadmap). Decisions:
D-13 (identity), D-14 (SSE/event split), D-16 (streaming), D-25 (RAG via MCP),
D-28 (two-layer authorization), D-32 (Phase 4 before 3-B/3-C). Predecessor:
[`phase-2-registries.md`](phase-2-registries.md) (registry metadata + typed
resources, done).

## Status: why Phase 4 is next

- Phase 2 already loads MCP and Skill registries and resolves references
  (`ResourceBundle`), but there are **no live clients**.
- **Skills are loaded but not applied:** `GenericAgent` uses `bundle.prompt`
  only; `bundle.skills` never reaches the model.
- **MCP is metadata only:** no `mcp` dependency, no discovery, no `tools/call`.
- Phase 4 does not depend on 3-B/3-C (D-32); 3-C depends on this phase.

## Verified prerequisites

- **Model tool calling works:** `llama3.2-3b-cpp` via LiteLLM returns OpenAI
  `tool_calls` with `finish_reason: tool_calls`.
- **A real MCP server exists:** `ragatool-backend` answers `/mcp` on ports
  **8001/8002** (401 → auth required). `ragatool-backend` also has a `/health`
  endpoint on 8000.
- **Embeddings/classifier infra is live** (not required here but available).

Open items: which ragatool port is canonical for MCP and how its auth token is
supplied (secret ref; never stored in the registry).

## Milestones

### 4.1 — Skill injection (finish Phase 2's skill work)

- Inject `bundle.skills` bodies into the system prompt with explicit delimiters
  (e.g. a `## Skills` section), preserving prompt-provider text.
- Load-time validation already exists; keep fail-closed on unknown/disabled refs.
- Test: `infrastructure_expert` with `k8s-triage` includes the body; agent without
  skills is unchanged.

### 4.2 — MCP client + discovery

- Add the `mcp` SDK dependency (streamable-http first; SSE/stdio later).
- `app/services/mcp.py`: connect from `McpServer` metadata, list tools, validate
  the server id, timeouts and failure isolation.
- Replace placeholder endpoints in `config/registries/mcp.yaml` with real ones;
  keep `enabled: false` until verified.
- Test against a local mock MCP server (no cluster dependency).

### 4.3 — Tool loop

- Expose discovered tool schemas to the model via LiteLLM chat `tools`.
- Execute `tools/call`, feed results back, loop up to
  `execution.max_iterations` (validated today, not enforced).
- Decide streaming: buffer tool turns, stream the final assistant answer; keep
  the OpenAI chunk envelope + `data: [DONE]` (D-14).
- Emit `tool_execution_*` lifecycle events to logs/Langfuse (D-14).

### 4.4 — RAG via MCP + attribution

- Register ragatool as a real MCP server and attach it to the relevant agents via
  `resources.mcp` (D-25; no separate RAG registry).
- Source attribution: carry document/source ids from search/fetch tool results
  into the response/traces.

### 4.5 — Authorization + auditing

- Request-time end-user authorization for agents/tools/RAG (D-28), building on
  forwarded identity (D-13).
- Audit every tool call: actor, tool, arguments digest, outcome, latency; never
  secrets in logs.
- Approval hook for destructive tools (seam for the later 3-C `approval` node).

### 4.6 — Verification

- Unit: skill injection, MCP discovery/failure, tool-loop iteration cap, authz
  deny/allow, audit fields.
- Integration: mock MCP server end-to-end; ragatool once auth is available.
- Keep: `uv run pytest -q && uv run ruff check . && uv run mypy app`.

## Acceptance — definition of done

- [ ] Skill bodies reach the model for cards that reference them.
- [ ] Agents can discover tools from an enabled MCP server and call them.
- [ ] The tool loop respects `max_iterations`, timeouts, and streaming contract.
- [ ] ragatool is reachable via MCP and RAG results carry source attribution.
- [ ] Tool calls are authorized and audited (no secret leakage).
- [ ] Lint, types, tests green.

## Risks & mitigations

- **No real server / auth** → start with a local mock MCP server; wire ragatool
  when its MCP port + token are confirmed.
- **Tool-calling reliability** → model supports tools, but validate multi-step
  loops and cap iterations; degrade to plain chat on tool errors.
- **Tool-call streaming** → buffer tool turns; never leak raw tool payloads to
  the SSE client (D-14).
- **Security** → least-privilege tool sets per agent, authz before execution,
  argument/result redaction in logs.
- **Scope creep into 3-C** → no multi-agent workflow composition here; keep the
  graph single-agent with an internal tool loop.
