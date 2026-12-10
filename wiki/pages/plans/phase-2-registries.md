---
created: 2026-12-09
type: plan
status: proposed
summary: Phase 2 — MCP (tools + RAG) and Skill registries, typed resources, reference validation and dependency resolution; registry-only, live tool/RAG calls deferred to Phase 4.
---

# Phase 2 — Registries and dependency resolution (implementation plan)

Goal: make every resource an agent uses a **first-class, YAML-declared, validated
entity**: MCP servers (which now also provide RAG), skills, prompts and models.
Agents reference them by logical id; the registry validates references and fails
closed. No live MCP/RAG calls yet — that is Phase 4.

Source of truth: [`../architecture.md`](../architecture.md) §6.2 (MCP Registry),
§4.2 (agent card), §9 (layout), §15 (roadmap). Research:
[`../research/agent-registration.md`](../research/agent-registration.md),
[`../research/self-tuning-skills.md`](../research/self-tuning-skills.md).

Supersedes parts of the baseline (see D-25, D-26):
- **RAG is served through MCP.** The separate RAG Registry (§6.3) and the
  roadmap's "Implement RAG Registry" / "Integrate the custom RAG API" are
  replaced by MCP servers exposing retrieval tools. Agent cards drop
  `resources.rag`.
- **A Skill Registry is added** (research-level in `self-tuning-skills`, new as a
  registry): YAML metadata + markdown bodies, agents reference `resources.skills`
  by id. MVP = instruction skills only.

> Architecture §6.3 (superseded RAG), the registry list, and roadmap Phase 2/4 are
> reconciled to this plan (D-25/D-26).

## Status audit (2026-12-09)

| Phase 2 item | Status | Where / gap |
|---|---|---|
| YAML Agent Registry | **Done** | `app/agents/registry.py` (load, `AgentCard` pydantic, enabled filter, duplicate-id check, `_lift` → `routable()`); `tests/test_registry.py` |
| Agent auto-lift (`agent:<id>`) | **Done (view-only)** | `registry.py:_lift` returns a dict, not a compiled workflow |
| Agent Factory | **Done (`generic` only)** | `app/agents/factory.py`; unknown `kind` raises |
| Agent Runtime | **Done** | `app/agents/runtime.py`: `execution.timeout_seconds` enforcement (clean `timeout` status), iteration-limit validation at load, §12 `agent_started`/`agent_completed`/`agent_failed` events (logs + Langfuse); SSE in `app/api/chat.py` |
| Config validation | **Done** | `Resources(mcp, skills)` typed; reference validation fail-closed at `AgentRegistry.load` |
| Dependency resolution (`resolve_dependencies`, `ResourceBundle`) | **Done** | `app/agents/resolver.py`; wired into `run_agent` (`resolve_dependencies` span) |
| MCP Registry | **Done (loader)** | `app/registries/mcp_registry.py`, `config/registries/mcp.yaml`; live client is Phase 4 |
| Skill Registry | **Done (loader)** | `app/registries/skill_registry.py`, `config/registries/skills.yaml`, `config/skills/k8s-triage.md` |
| RAG Registry | **Dropped** | superseded by MCP (D-25) |

## Scope

In:
- `config/registries/mcp.yaml` + `app/registries/mcp_registry.py`.
- `config/registries/skills.yaml` + `config/skills/*.md` + `app/registries/skill_registry.py`.
- Typed agent `resources` (`mcp: [ids]`, `skills: [ids]`; drop `rag`).
- Reference validation at registry load (fail closed) + `resolve_dependencies` producing a resolved `ResourceBundle` (prompt/model/skills/mcp refs; no live clients).
- Runtime hardening: enforce `execution.timeout_seconds` and cap iterations/streaming lifecycle.

Out (Phase 4+):
- Live MCP client / tool discovery / tool execution; RAG retrieval via MCP.
- Code or tool-composition skills; skill tuning/evaluation loop.
- Admin API write path, file watcher, model registry, DB-backed registries (see
  [`../specs/admin-control-plane.md`](../specs/admin-control-plane.md)).

## Design

### MCP Registry — `config/registries/mcp.yaml`

```yaml
servers:
  kubernetes:
    name: Kubernetes MCP
    description: Cluster tooling (pods, deployments, nodes).
    transport: streamable-http   # streamable-http | sse | stdio
    endpoint: http://kubernetes-mcp:8000/mcp
    enabled: true
    auth: { secret_ref: kubernetes-mcp }   # reference only, never inline creds
  knowledge:
    name: Knowledge (RAG over MCP)
    transport: streamable-http
    endpoint: http://rag-mcp:8000/mcp
    enabled: true
```

- Loader mirrors `AgentRegistry`: validate unique ids, required fields, transport
  enum, URL shape; keep enabled-only; expose `all()/get()`.
- `discovered tools` and `connection status` are **runtime** (Phase 4); the
  registry stores declared metadata only.
- No special `rag` type — a retrieval server is just an MCP server whose tools
  are search/fetch.

### Skill Registry — `config/registries/skills.yaml` + `config/skills/*.md`

```yaml
skills:
  k8s-triage:
    name: Kubernetes Triage
    description: Step-by-step pod crash-loop diagnosis.
    enabled: true
    version: 1
    file: skills/k8s-triage.md
```

- `file` is relative to `config/`; loader verifies it exists and is readable.
- MVP kinds = instruction only. `kind`/inputs/outputs/trust/metrics are reserved
  for later (self-tuning research) but not implemented now.
- No execution: a skill is markdown injected into the prompt when selected.

### Agent card changes

- `resources` becomes a typed model: `Resources(mcp: list[str], skills: list[str])`;
  `rag` removed (stale `rag:` keys ignored for one release via `extra="ignore"`).
- At `AgentRegistry.load`, after loading the MCP and Skill registries, verify
  every referenced id exists and is enabled; a missing/disabled reference fails
  the whole load (keep last-good registry at reload time, later).

### Dependency resolution

- `resolve_dependencies(card, prompt_registry, mcp_registry, skill_registry)`
  returns a `ResourceBundle` with the resolved prompt, model alias, MCP server
  descriptors and skill bodies. Clients are still stubs — this only proves the
  references resolve before execution.

## Milestones

- **P2-M1 — Registries package + config. _(done)_** Create `config/registries/`, a shared
  load/validate helper; keep `config/registries/` empty-safe (service starts with
  no MCP/skills).
  *Acceptance:* app boots with empty registries; lint/types/tests green.
- **P2-M2 — MCP Registry. _(done)_** `app/registries/mcp_registry.py` + `mcp.yaml` (example
  servers). Duplicate/invalid entries fail closed.
  *Acceptance:* unit tests for load, enabled-only, duplicate/transport errors.
- **P2-M3 — Skill Registry. _(done)_** `skill_registry.py` + `skills.yaml` + at least one
  `config/skills/*.md`. Missing file → error.
  *Acceptance:* unit tests for load, missing-file failure, enabled filter.
- **P2-M4 — Typed resources + reference validation. _(done)_** `Resources` model; agent
  load resolves `resources.mcp`/`resources.skills`; unknown/disabled → fail.
  *Acceptance:* card referencing unknown MCP/skill fails; valid card resolves.
- **P2-M5 — `resolve_dependencies` + `ResourceBundle`. _(done)_** Protocol/stub bundle;
  wire into the graph's `resolve_dependencies` node (between route and run_agent)
  or into `run_agent` for now.
  *Acceptance:* a request produces a resolved bundle (prompt/model/skills/mcp)
  with no live calls; traced span shows resolved ids.
- **P2-M6 — Runtime hardening. _(done)_** Enforce `execution.timeout_seconds` and cap
  streamed lifecycle; emit basic §12 lifecycle events around the agent run.
  *Acceptance:* timeout aborts with a clean error; events appear in Langfuse.

## Test

- Unit: MCP/skill loaders (valid, duplicate, bad transport, missing file,
  disabled); typed resources parse; reference validation fail-closed;
  `resolve_dependencies` output.
- Integration: graph run with a card referencing a skill/mcp produces a bundle;
  unknown ref → load error.
- Keep: `uv run pytest -q && uv run ruff check . && uv run mypy app`.

## Risks

- Typed `resources` is a schema change → update both existing cards (drop `rag`,
  keep `mcp: []`, `skills: []`) and allow one release of `extra="ignore"`.
- "RAG via MCP" assumes retrieval servers exist / will exist; registry is
  metadata-only so it is not blocked, but Phase 4 must provide one.
- Skill injection semantics (all-allowed vs selected) deferred; keep the resolver
  output a list so selection can be added without schema churn.
- `max_iterations` is validated at load but not enforced yet: `GenericAgent` is
  single-shot, so the cap becomes meaningful only when the tool loop lands.

## Definition of done

- [x] MCP Registry and Skill Registry load/validate YAML and fail closed.
- [x] Agent cards use typed `resources` (mcp/skills); references validated at load.
- [x] `resolve_dependencies` returns a `ResourceBundle` (no live clients).
- [x] Runtime enforces `execution.timeout_seconds` with clean, in-band errors; iteration limit validated at load (cap enforced once the tool loop exists).
- [x] Architecture §6.3/registry list/roadmap reconciled to D-25/D-26.
- [x] Lint, types, tests green.
