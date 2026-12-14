---
created: 2026-11-27
type: overview
status: proposed
summary: Mermaid diagrams — structural architecture, request interaction sequence, and hybrid routing flow.
---

# Architecture Diagrams

Visual companion to [`architecture.md`](architecture.md) and
[`project-overview.md`](project-overview.md). Three views: **structure** (what the
parts are), **interaction** (how a request flows), and **routing** (how the agent is
chosen and kept).

> These are the **target** diagrams. For what the code actually wires today, see
> [`as-built-architecture.md`](as-built-architecture.md).

## 1. Structural chart

```mermaid
flowchart TB
    U["User"] --> OW["Open WebUI"]
    OW -->|"OpenAI-compatible API / SSE"| API["Brass Section API"]

    subgraph BRASS["Brass Section (one Pod / container)"]
        API --> ROUTER["Request Router<br/>rules → embeddings → LLM"]
        ROUTER --> REG["Agent Registry<br/>YAML cards"]
        ROUTER --> VEC[("pgvector<br/>card embeddings")]
        ROUTER --> WF["Workflow Engine<br/>LangGraph"]
        WF --> FAC["Agent Factory / Runtime"]
        FAC --> REG
        FAC --> MCPREG["MCP Registry"]
        FAC --> PROMPT["Prompt Integration"]
        FAC --> STATE[("PostgreSQL<br/>state + checkpoints")]
    end

    FAC --> LLM["LiteLLM Gateway"]
    LLM --> CP["llama.cpp / models"]
    FAC --> MCP["MCP Servers (tools + retrieval)"]
    MCP --> RAG["RAG API"]
    PROMPT --> LF["Langfuse<br/>prompts + tracing"]
```

Agents are **logical units inside one runtime**, not separate services. Everything
they use is a registered resource referenced by logical id; authorization is enforced
per request (§3.3, §11).

## 2. Interaction chart

```mermaid
sequenceDiagram
    autonumber
    actor User
    participant OW as Open WebUI
    participant API as Brass API
    participant R as Router
    participant AR as Agent Registry
    participant AF as Agent Factory
    participant LF as Langfuse
    participant LLM as LiteLLM
    participant MCP as MCP Servers
    participant RAG as RAG API
    participant DB as PostgreSQL

    User->>OW: Ask a question
    OW->>API: POST /v1/chat/completions (SSE)
    API->>DB: load conversation (sticky agent, centroid)
    API->>R: route(request, conversation)
    R->>R: rule pre-filter
    R->>AR: list agent cards
    AR-->>R: cards (activation, embeddings)
    alt ambiguous intent
        R->>LLM: classify intent (LLM classifier)
        LLM-->>R: agent + confidence
    end
    R-->>API: RoutingDecision (agent, confidence)
    API->>AF: resolve_dependencies(card, user)
    AF->>LF: fetch prompt (name, label)
    LF-->>AF: prompt + version
    AF->>AR: authorize MCP/RAG for agent + user
    AF-->>API: ResourceBundle
    API->>AF: run agent(ctx)
    AF->>LLM: generate (prompt + model alias)
    LLM-->>AF: tokens / tool call
    AF->>MCP: tool call (authorized)
    MCP-->>AF: tool result
    AF->>RAG: retrieval (authorized collection)
    RAG-->>AF: chunks + citations
    AF-->>API: AgentResult
    API->>DB: persist checkpoint + conversation
    API-->>OW: stream tokens / events (SSE)
    OW-->>User: unified answer
```

## 3. Hybrid sticky routing flow

Supporting detail for the router behavior (§5, §8.1).

```mermaid
flowchart TD
    M["Incoming message"] --> H{"Explicit selection<br/>or command?"}
    H -->|yes| SW["Switch to requested agent"]
    H -->|no| C{"Current agent<br/>set?"}
    C -->|no| CL["Run classifier"]
    C -->|yes| G{"Cheap gate fired?<br/>drift / TTL / low conf /<br/>out_of_scope / sample"}
    G -->|no| STAY["Stay sticky — no classifier"]
    G -->|yes| CL
    CL --> D{"new.confidence > current<br/>+ MARGIN and > ABS_MIN?"}
    D -->|yes| SW
    D -->|no| STAY
    SW --> RUN["Resolve deps → run agent"]
    STAY --> RUN
```

Tier ladder behind the classifier: **rules → embedding similarity over cards
(pgvector) → LLM classifier → general assistant / clarify.** One embedding call can
serve both agent matching and the drift gate.
