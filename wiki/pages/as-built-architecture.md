---
created: 2026-12-13
type: overview
status: implemented
summary: As-built architecture — what the code actually wires today, distinct from the target design in architecture-diagrams.md.
---

# As-built architecture (current implementation)

What the running system actually wires, verified against `app/`, `config/` and
`.env.example` on 2026-12-13. The target/aspirational design lives in
[`architecture.md`](architecture.md) and [`architecture-diagrams.md`](architecture-diagrams.md);
this page is the honest "today" view used for the external presentation
([`plans/brass-presentation.md`](plans/brass-presentation.md)).

## What is actually wired

- **Entry:** FastAPI `app.main`, OpenAI-compatible `POST /v1/chat/completions`
  (SSE or JSON) and `GET /v1/models` (`brass` gateway + authorized routable agent
  and workflow ids).
- **Router (Phase A):** explicit model id → keyword (latest user turn) →
  in-memory embedding nearest-card → sticky → priority fallback. Only agents with
  `routable: true` are auto-lifted, indexed, or selectable; `routable: false`
  (default) agents remain usable as workflow node refs (D-46). The LLM
  classifier and pgvector are **not** built (D-20).
- **Graph:** LangGraph `route → (run_agent | run_workflow → aggregate) → END`;
  workflow cards in `config/workflows/*.yaml` compile to subgraphs with closed nodes
  (`agent | branch | parallel | approval | transform`), complexity-gated selection and
  shared ephemeral sandbox sessions for code tools. Sandboxed workflows stop on
  failed/forbidden/timeout nodes and reject implicit fan-out mutation. Stale
  checkpoint `config_version` values are rejected.
- **Sandbox:** `config/sandbox.yaml`; local backend is disabled unless
  `allow_local_backend=true` (dev/tests only). Docker runs hardened containers with
  CPU/memory/PID limits, dropped capabilities, read-only root and matching UID;
  Kubernetes creates one Pod plus an egress-deny NetworkPolicy and talks to the
  stdlib HTTP runner over the pod network. Destructive sandbox tools require
  approval; an optional webhook approver is wired via `APPROVAL_URL`.
- **Factory/runtime:** `kind: generic` only; `python`/`container` raise.
- **Resources:** resolver binds prompt (Langfuse → file fallback), model, MCP
  servers and skills; MCP tools + `brass__load_skill` run in a bounded loop.
- **Models:** LiteLLM → llama.cpp chat (`llama3.2-3b-cpp`) and llama.cpp
  embeddings (`bge-m3`, 1024-d, alias `embedding-default`) (D-17).
- **MCP:** `ragatool` (streamable-http, retrieval) and `pullini` (stdio, wiki).
- **Checkpoints:** PostgreSQL (CNPG) when `DATABASE_URL` is set, else
  `MemorySaver`.
- **Observability:** Langfuse prompt versions + explicit tracing (not a callback).

## Structural diagram (as-built)

```mermaid
flowchart TB
    U["User"] --> OW["Open WebUI<br/>conversation_id filter"]
    OW -->|"OpenAI-compatible API · SSE"| API["Brass API · FastAPI"]

    subgraph BRASS["Brass Section — one container"]
        API --> R["Router<br/>explicit → keyword → embedding → sticky → fallback"]
        R --> AR["Agent Registry<br/>config/agents/*.yaml"]
        R --> IDX[("In-memory card index<br/>Phase A")]
        R --> G["LangGraph<br/>route → run_agent / run_workflow → aggregate"]
        G --> RES["Resolver<br/>prompt · mcp · skills"]
        G --> FAC["Agent Factory / Runtime<br/>kind: generic"]
        RES --> SR["Skill Registry<br/>markdown bodies"]
        RES --> MR["MCP Registry<br/>ragatool · pullini"]
        G --> CP[("PostgreSQL checkpoints<br/>optional · MemorySaver fallback")]
        G --> SBX["Sandbox<br/>local (dev gate) · Docker hardened · K8s Pod + runner"]
        SBX --> APR["Approval seam<br/>optional webhook approver"]
    end

    LLM["LiteLLM gateway"]
    R -.->|"embedding-default"| LLM
    FAC -->|"chat · llama3.2-3b-cpp"| LLM
    LLM --> CHAT["llama.cpp — chat model"]
    LLM --> EMB["llama.cpp — bge-m3<br/>1024-d embeddings"]
    FAC --> RAG["ragatool MCP<br/>streamable-http · retrieval"]
    FAC --> PUL["pullini MCP<br/>stdio · wiki"]
    RES --> LF["Langfuse<br/>prompt versions"]
    G --> LF
```

## Routing flow (as-built)

```mermaid
flowchart TD
    M["Incoming message"] --> E{"Explicit agent<br/>via model id?"}
    E -->|yes| SEL["Use that agent"]
    E -->|no| K{"Keyword hit on<br/>latest user turn?"}
    K -->|yes| SEL
    K -->|no| V{"Embedding nearest card<br/>≥ SIM_THRESHOLD?"}
    V -->|yes| SEL
    V -->|no| S{"Sticky agent<br/>in checkpoint?"}
    S -->|yes| KEEP["Keep sticky agent"]
    S -->|no| FB["Priority fallback"]
    SEL --> RUN["run_agent"]
    KEEP --> RUN
    FB --> RUN
```

The embedding tier only runs when `ROUTING_ENABLED=true`; otherwise the legacy
`select_agent` path is explicit → keyword → priority fallback.

## Not built yet

- LLM classifier, pgvector, drift/hysteresis/TTL (Phase B, D-20/D-30).
- `python`/`container` agent kinds (v1 keeps the agent loop in Brass with sandbox tools).
- Authentication/authorization are implemented but off by default
  (`BRASS_AUTH_ENABLED=false`); homelab still needs the token secret, trusted
  ingress/network policy and image bump (D-13/D-28).

## Known deviations

- Tracing is explicit instrumentation (`app/services/tracing.py`), not the
  callback D-12 describes; the module notes this as a Phase-1 shortcut.
- Agent auto-lift returns metadata only; there is no compiled workflow object.

## How to verify

Read `app/main.py`, `app/orchestration/graph.py`,
`app/orchestration/router.py`, `app/orchestration/index.py`,
`app/agents/factory.py`, `app/services/mcp.py`, `app/services/tracing.py`,
`config/agents/*.yaml`, `config/registries/mcp.yaml`, and `.env.example`.
