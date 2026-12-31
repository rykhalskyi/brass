---
created: 2026-12-06
type: overview
status: in-progress
summary: Consolidated architecture baseline — vision, design, routing, registries, and Phase 1 implementation status.
---

# **Brass Section**

## **A self-hosted multi-agent orchestration platform**

PROJECT VISION · ARCHITECTURE · TECHNICAL DESIGN

**Different specialists. One coordinated intelligence.**

> **Source of truth.** This page consolidates the former `docs/brass-section.md`.
> Where the baseline below and the wiki differ, the wiki decisions in
> [`../decisions.md`](../decisions.md) win (notably D-10…D-16). Current build status
> lives in [`plans/phase-1-core-orchestration.md`](plans/phase-1-core-orchestration.md)
> and the `app/` tree; diagrams live in [`architecture-diagrams.md`](architecture-diagrams.md).

Brass Section is a self-hosted, modular multi-agent orchestration platform designed to sit between a chat interface and an existing local AI infrastructure. It coordinates specialized AI agents, routes requests to the right expertise, provides controlled access to tools and knowledge, and manages complex workflows through a unified orchestration layer.

The goal is not to replace the existing AI stack. It is to make it significantly more capable by adding an intelligent coordination layer on top of it.

# **1. The idea**

Modern local AI stacks provide the essential building blocks:

- An inference engine to run language models.
- A model gateway to expose and manage models.
- A chat interface for user interaction.
- A RAG system to retrieve internal knowledge.
- External tools and APIs to interact with infrastructure and other systems.

However, these components generally operate as separate capabilities. A user asks a question, a model responds, and additional capabilities must be connected and coordinated somehow.

Brass Section introduces a dedicated orchestration layer that brings these capabilities together.

Instead of sending every request directly to one general-purpose LLM, Brass Section:

1. Receives a request from the chat interface.
2. Analyzes the request and identifies its intent.
3. Selects the most appropriate specialist agent or workflow.
4. Provides the selected agent with its configured instructions, model, knowledge sources, and tools.
5. Executes the task, including retrieval and tool calls when necessary.
6. Coordinates multiple agents when a task requires different areas of expertise.
7. Produces a unified response and streams it back to the user.

The user interacts with one assistant experience. Behind it, multiple specialized agents can collaborate through a centrally managed orchestration engine.

**The central principle: agents specialize, resources are shared, and orchestration remains centralized.**

# **2. Architectural overview**

Brass Section is designed as a standalone backend service, initially implemented as a Python application using FastAPI and LangGraph.

It communicates with the existing infrastructure through APIs rather than replacing its components.

USER INTERFACE

**Open WebUI**

Chat, conversation history, user interaction

OpenAI-compatible API / Pipe Function · SSE streaming

ORCHESTRATION LAYER

# **Brass Section**

FastAPI · LangGraph · Python

**Request Router**

Intent analysis and workflow selection

**Agent Runtime**

Agent execution and delegation

**Agent Registry**

Agent definitions and configuration

**Resource Registries**

MCP, RAG and shared resources

**Workflow Engine**

Single- and multi-agent graph execution

**Prompt Integration**

Langfuse prompt management

**LiteLLM**

Model gateway and inference routing

**Custom RAG API (via MCP)**

Knowledge retrieval, exposed to Brass as MCP tools

**MCP Servers**

Tools and external integrations

**Langfuse**

Prompts, versions and tracing

**Existing inference infrastructure**

llama.cpp · Local and other supported models

PostgreSQL provides persistent storage for conversations, checkpoints and configuration. Redis can be added for caching or distributed coordination when needed.

## **2.1 Existing infrastructure**

The initial deployment uses the following components:

| Component        | Responsibility                            |
| ---------------- | ----------------------------------------- |
| Open WebUI       | User-facing chat interface                |
| Brass Section    | Central orchestration and agent runtime   |
| LangGraph        | Agent execution and workflow coordination |
| LiteLLM          | Model gateway and inference API           |
| llama.cpp        | Local LLM inference                       |
| Custom RAG API   | Retrieval backend, accessed via MCP       |
| MCP servers      | External tools and retrieval (RAG)        |
| Langfuse         | Prompt management and execution tracing   |
| PostgreSQL       | Persistent application and workflow state |
| Redis (optional) | Caching and distributed coordination      |

Brass Section becomes the primary backend for Open WebUI. The chat interface no longer needs to communicate directly with LiteLLM.

All model requests, agent decisions, retrieval operations, and tool execution are coordinated by Brass Section.

# **3. Core architectural principles**

### **3.1 Centralized orchestration, decentralized capabilities**

There is one orchestration layer responsible for coordinating execution.

Agents are logical execution components, not independent infrastructure services by default. They run inside the Brass Section runtime and share access to centrally registered resources.

This avoids unnecessary microservices, duplicated integrations, and complex inter-agent communication.

### **3.2 Configuration-driven agents**

Agents should be defined through configuration rather than hardcoded individually into the application.

An agent definition specifies:

- Its implementation kind (`generic` | `python` | `container`).
- Its identity and description.
- Its activation criteria.
- Its Langfuse prompt reference.
- Its LiteLLM model alias.
- Its permitted MCP tools.
- Its accessible retrieval tools (MCP servers).
- Its execution limits and delegation policy.
- Its permitted skills.

This makes it possible to introduce new specialist agents without redesigning the orchestration engine. Every agent requires a card in the Agent Registry (D-04); adding a card makes it available to workflows with no kernel change. Direct routing is opt-in via `routable: true` (D-46); workflow-only agents omit it.

### **3.3 Shared resources, controlled access**

MCP servers (tools and retrieval), skills, and models are registered centrally.

Agents reference resources by logical identifiers instead of maintaining their own integration configurations.

The registry determines what exists. The agent configuration determines what it may use. Authorization determines what the current user is actually allowed to access.

These are separate responsibilities and should remain separate.

### **3.4 Workflows as the routable unit**

Complex tasks are represented as workflows rather than unconstrained agent-to-agent conversations. Workflows are the only routable abstraction: every routable agent card is auto-lifted into a single-node workflow (`agent:<id>`) at registry build time (D-10, D-46), so single-agent is the degenerate case and multi-agent is purely additive. Agents with `routable: false` (the default) remain available as workflow node refs but are never selected directly by the router.

Selection is two-gate (D-11): an explicit/rule trigger, then a complexity-gated semantic match, so a simple question never wins a multi-agent workflow.

LangGraph provides the execution graph, conditional routing, shared state, persistence, and checkpointing needed to coordinate these workflows.

### **3.5 Observable execution**

Every request should be traceable across its execution lifecycle.

Langfuse provides prompt version tracking, LLM generation traces, token usage, latency, and execution observability.

Brass Section should also expose useful operational events without revealing private chain-of-thought or internal reasoning.

# **4. The agent system**

Agents are the specialist execution units of Brass Section.

An agent is not simply a separate LLM. It is a configured capability that combines a role, instructions, a model, resources, and execution constraints.

For example, the platform might contain:

| Agent                 | Area of expertise                         |
| --------------------- | ----------------------------------------- |
| General Assistant     | General questions and fallback            |
| Infrastructure Expert | Kubernetes, Docker, networking, Linux     |
| Developer             | Programming, debugging, architecture      |
| Researcher            | Research, synthesis, document analysis    |
| Knowledge Expert      | Internal documentation and RAG            |
| Security Analyst      | Security reviews and infrastructure risks |

These are examples, not mandatory built-in agents.

An agent may be implemented as a LangGraph node for a simple task or as a subgraph for a more complex workflow.

## **4.1 Agent lifecycle**

The lifecycle of an agent is:

1. **Definition** — agent configuration is stored in the Agent Registry.
2. **Resolution** — the Agent Factory loads its configuration and resolves dependencies.
3. **Initialization** — prompts, models, tools, and permissions are prepared.
4. **Execution** — the Agent Runtime executes the agent within the orchestration graph.
5. **Completion** — the agent returns a structured result to the graph.
6. **Delegation** — if permitted, the workflow can pass work to another agent.

The Agent Factory should resolve and validate dependencies. It should not generate arbitrary executable Python code from agent definitions.

## **4.2 Agent configuration example**

Agent definitions can initially be stored in YAML files.

Example: `agents/infrastructure_expert.yaml`

```

id: infrastructure_expert
name: Infrastructure Expert

description: >
  Specialist in infrastructure, Kubernetes, Docker,
  networking, Linux and deployment architecture.

enabled: true
routable: true

activation:
  description: >
    Activate for infrastructure, deployment,
    containers, networking and Kubernetes tasks.

  keywords:
    - kubernetes
    - docker
    - deployment
    - ingress
    - networking
    - linux

  intent_categories:
    - infrastructure
    - devops

  priority: 80

prompt:
  provider: langfuse
  name: infrastructure-expert
  label: production

model:
  provider: litellm
  name: local-reasoning

resources:
  mcp:
    - kubernetes
    - infrastructure

  skills:
    - k8s-triage

  # RAG is served via MCP (D-25): reference retrieval servers under `mcp`.

execution:
  max_iterations: 5
  timeout_seconds: 120
  allow_delegation: false

```

This configuration is a proposed Brass Section schema, not a built-in LangGraph format.

The important design choice is that the YAML file references prompts, models, and resources. It does not contain prompt text, credentials, or executable code.

## 4.3 Agent Interface

All agents — configuration-driven and developer-authored — implement one shared
interface so the runtime, router and factory treat them uniformly. The interface is
resolved from the agent card (`kind`), never from hardcoded agent names.

```python
class AgentContext(BaseModel):
    request_id: str
    conversation_id: str
    messages: list[Message]
    user: UserContext              # identity + permissions (see §11)
    state: dict                    # shared LangGraph state
    resources: ResourceBundle      # authorized clients: llm, rag, mcp, prompts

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

Three implementation kinds, all resolved by the Agent Registry card:

1. `kind: generic` — a YAML-configured agent executed by `GenericAgent(card)`.
2. `kind: python` — a developer-authored class at `entrypoint: pkg.mod:Class` that
   implements the same protocol.
3. `kind: container` — a remote service exposing the same contract (`endpoint`).

```yaml
# card excerpt for a non-generic agent
id: k8s_expert
kind: python
entrypoint: pkg.agents.k8s_expert:K8sExpert
```

The Agent Factory instantiates implementations from `card.kind`. The kernel may know a
fixed set of *kinds* (this is the extension mechanism), but must never know specific
agent ids. The router reads each card's `activation` block, so a new card becomes
routable without code changes once `routable: true` is set.

> **Phase 1 note.** The implemented `GenericAgent` currently exposes
> `run(messages)` / `astream(messages)` / `astream_chunks(messages)` and returns a
> dict. The `AgentContext` / `AgentResult` protocol above is the target contract to
> converge on before adding `python` / `container` kinds.

# **5. Agent routing and selection**

The Request Router is responsible for determining which agent or workflow should handle an incoming request.

It should use a hybrid routing strategy rather than relying entirely on an LLM classifier.

## **5.1 Routing process**

**Incoming user request**

**Rule-based pre-filter**

Keywords, explicit agent selection, request metadata

**Semantic classification**

LLM-based intent and agent selection

**Routing decision**

Agent, workflow, confidence and required resources

**Single agent**

Direct execution

**Multi-agent**

Coordinated workflow

**Fallback**

General assistant or clarification

## **5.2 Routing principles**

- Explicit user selection takes precedence when the requested agent is available and authorized.
- Selection is two-gate: an explicit/rule trigger first, then a complexity-gated semantic match, so single-agent workflows win by default (D-11).
- Rule-based filtering reduces unnecessary classification work.
- Semantic classification handles ambiguous or complex requests.
- Confidence thresholds determine whether to execute or ask for clarification.
- Cross-domain tasks can invoke multiple agents through a defined workflow.
- A general assistant provides a safe fallback.
- Agents cannot select additional tools or grant themselves permissions.

Routing thresholds are five system-wide configurable knobs — `K` and `SIM_THRESHOLD` for vector matching, plus `ABS_MIN`, `MARGIN`, `TTL_TURNS` for decision policy — calibrated against the routing eval rather than copied (D-15).

A simple infrastructure question should not automatically trigger a multi-agent workflow. Delegation should be used when it provides measurable value.

# **6. The registries**

Registries are a fundamental part of the architecture.

They provide a centralized inventory of agents and shared capabilities. Agents refer to registered resources by their logical identifiers.

The initial implementation can keep all registries as logical modules within the same FastAPI application. They do not need to be separate microservices.

## **6.1 Agent Registry**

The Agent Registry manages:

- Agent definitions.
- Descriptions and activation criteria.
- Enabled/disabled status.
- Prompt references.
- Model aliases.
- Resource assignments.
- Execution policies.

Initially, YAML is a good source of truth. Later, PostgreSQL can store agent definitions and support dynamic management through an administrative interface.

## **6.2 MCP Registry**

The MCP Registry manages external tool providers.

It stores:

- Server identifiers and descriptions.
- Transport type and endpoint.
- Connection status.
- Authentication references.
- Discovered tools.
- Enabled/disabled status.
- Access policies.

Example: `registries/mcp.yaml`

```

servers:
  kubernetes:
    name: Kubernetes MCP
    transport: streamable-http
    endpoint: http://kubernetes-mcp:8000/mcp
    enabled: true

  infrastructure:
    name: Infrastructure MCP
    transport: streamable-http
    endpoint: http://infrastructure-mcp:8000/mcp
    enabled: true

```

An MCP server can expose multiple tools, for example:

- `list_pods`
- `describe_pod`
- `get_deployments`
- `get_node_status`
- `restart_deployment`

Brass Section discovers the available tools and exposes only the tools authorized for the executing agent and user.

Credentials should be stored in a secrets manager or protected environment configuration, never directly in agent YAML.

Retrieval (RAG) is provided by MCP servers exposing search/fetch tools (D-25); there is no separate RAG registry.

## **6.3 RAG (served via MCP) — superseded**

> **D-25:** RAG is served through MCP. There is **no separate RAG Registry**;
> retrieval servers are MCP servers exposing search/fetch tools, and agents
> reference them via `resources.mcp`. The historical RAG-Registry sketch below is
> kept only for context.

The former RAG Registry managed the available knowledge collections.

It maps logical collection names to the actual backend configuration.

Example: `registries/rag.yaml`

```

collections:
  infrastructure_docs:
    name: Infrastructure Documentation
    endpoint: http://rag-api:8000
    collection_id: infrastructure
    enabled: true

  deployment_docs:
    name: Deployment Documentation
    endpoint: http://rag-api:8000
    collection_id: deployments
    enabled: true

  development_docs:
    name: Development Documentation
    endpoint: http://rag-api:8000
    collection_id: development
    enabled: true

```

The RAG API remains a shared service.

Brass Section selects the relevant collections and passes retrieval requests to the API. The API performs retrieval and returns relevant content, metadata, scores, and source references.

Recommended retrieval capabilities include:

- Semantic vector search.
- Hybrid search.
- Metadata filtering.
- Reranking.
- Source attribution and citations.
- Collection-level access control.

The RAG Registry should not duplicate the retrieval implementation. Its purpose is to make knowledge resources discoverable and manageable.

## **6.4 Model Registry**

A separate Model Registry is optional.

LiteLLM already manages model providers and aliases, so Brass Section should generally reference LiteLLM model names directly.

A small internal configuration layer can still define default models for routing, execution, summarization, and fallback.

## **6.5 Skill Registry**

The Skill Registry (D-26) manages instruction skills: YAML metadata in
`registries/skills.yaml` plus a markdown body per skill in `skills/*.md`. Agents
reference skills by logical id via `resources.skills`; the registry validates the
reference and loads the body at build time.

MVP skills are instruction-only (no code or tool-composition). Skills are
loaded on demand (D-33): the system prompt carries a compact catalog (id +
description), and the agent calls the local `brass__load_skill` tool to pull a
body into context only when needed, because the local model has a small (4K)
context window. The registry and resolver expose skills as a list, so future
selection strategies do not need a schema change.

# **7. Langfuse prompt management**

Prompt management should remain separate from agent configuration.

Brass Section uses Langfuse as the central prompt management system.

Langfuse prompt resolution and tracing are part of **Phase 1** (D-12), not deferred. Prompts are resolved as an agent resource with a TTL cache and a local markdown fallback, so a Langfuse outage does not fail requests.

Agent YAML contains only references to prompts, not the actual prompt text.

For example:

```
prompt:
  provider: langfuse
  name: infrastructure-expert
  label: production
```

At runtime:

1. Brass Section resolves the agent configuration.
2. The Prompt Service retrieves the requested prompt from Langfuse.
3. The prompt is compiled with the required variables.
4. The resulting instructions are passed to the agent's LLM execution.
5. Langfuse records the prompt version and relevant execution traces.

Different prompt types can be managed independently:

- Request classification.
- Agent instructions.
- Planning.
- Summarization.
- Delegation.
- Response formatting.

This makes it possible to improve agent behavior without changing application code or rebuilding agent definitions.

> **Phase 1 implementation note.** Tracing currently uses explicit spans around graph nodes and LiteLLM calls rather than the D-12 callback handler. This is a recorded Phase 1 shortcut to revisit before Phase 2 (see `app/services/tracing.py`).

Documentation: [Langfuse Prompt Management](https://langfuse.com/docs/prompts?utm_source=chatgpt.com)

# **8. LangGraph as the orchestration engine**

LangGraph is the recommended execution framework for Brass Section.

It provides an explicit graph-based model for managing agent execution and complex workflows.

The main graph is responsible for the overall request lifecycle.

A simplified execution graph could look like this:

**Receive Request**

Initialize request and conversation state

**Analyze Intent**

Identify intent, context and requirements

**Select Agent / Workflow**

Resolve the routing decision

**Resolve Dependencies**

Load prompts, model and authorized resources

**Single-agent execution**

**Multi-agent workflow**

**Aggregate and validate results**

**Generate final response**

**Stream response to Open WebUI**

The graph should use a shared state object containing relevant execution context, such as:

- Conversation and request identifiers.
- User request and conversation context.
- Routing decision.
- Selected agent.
- Agent execution results.
- Retrieval results and source references.
- Tool execution results.
- Current workflow status.
- Final response.

LangGraph checkpoints can persist workflow state and support resumable execution. PostgreSQL is a suitable persistence backend.

For long-running workflows, approval steps and human-in-the-loop execution can be introduced later.

## **8.1 Single-agent workflow (MVP)**

The first release resolves to exactly one agent-derived workflow per request; no
multi-agent workflows are defined yet. The graph is still explicit and shaped so
multi-agent is additive.

### State schema

```python
class OrchestratorState(TypedDict):
    request_id: str
    conversation_id: str
    messages: list[Message]
    user: UserContext
    route: RoutingDecision | None      # agent_id, confidence, reason
    agent_id: str | None
    agent_results: Annotated[list[AgentResult], add]  # list now, multi-agent later
    citations: list[Citation]
    tool_calls: list[ToolCall]
    status: str
    final: str | None
```

### Graph

```
START → load_conversation → route → resolve_dependencies → run_agent → respond → END
```

- `load_conversation` — load sticky agent, centroid and summary from PostgreSQL.
- `route` — two-gate selection (D-11) over workflows: rules → embeddings → (LLM
  classifier only if ambiguous); may keep the sticky workflow instead of switching.
- `resolve_dependencies` — card → Langfuse prompt, LiteLLM alias, authorized MCP/RAG
  → `ResourceBundle`.
- `run_agent` — Agent Factory instantiates by `card.kind`, runs `run`/`astream`, and
  emits the §12 events. Streaming is a delivery mode of the same lifecycle:
  `run_agent` forwards `agent.astream_chunks` via `get_stream_writer()` and the endpoint
  consumes `graph.astream(stream_mode="custom")`; non-stream stays on `ainvoke` (D-16).
- `respond` — format and stream to Open WebUI over SSE.

The graph is compiled once (`compile(checkpointer=pg_checkpointer)`) and reused; each
request calls `ainvoke`/`astream`.

**Current Phase 1 implementation.** The walking skeleton is
`START → route → run_agent → END`: `route` does explicit selection → keyword rules →
priority fallback, `run_agent` forwards raw OpenAI chunks over SSE, and conversation
state is persisted by the PostgreSQL checkpointer. `load_conversation`,
`resolve_dependencies`, the pgvector/LLM routing tiers, and the `respond` node are
target-state and added incrementally (see the Phase 1 plan).

### Hybrid sticky routing

The classifier does not run every turn. A cheap gate decides whether to re-evaluate:

1. Hard overrides (explicit agent selection, command) — switch, no classifier.
2. No current agent — run classifier.
3. Cheap gate (rules/embedding, no LLM):
   - topic drift vs. conversation centroid below threshold,
   - TTL turns since selection exceeded,
   - original confidence low,
   - last result `out_of_scope` / `failed`,
   - periodic sampling every K turns,
   - otherwise stay sticky.
4. Gate fired — run classifier; switch only on hysteresis
   (`new.confidence > current.confidence + MARGIN` and `> ABS_MIN`).

Routing tier ladder: Tier 0 rules → Tier 1 embedding similarity over workflow specs
(in-memory now, pgvector later) → Tier 2 LLM classifier (ambiguous tail) → Tier 3
general assistant / clarify. One embedding call can serve both matching and the
drift gate. Phase 3-A implements Tier 0/1 with simple stickiness; pgvector, Tier 2
and the drift gate are deferred to the post-Phase-4 track (D-32).

# **9. Runtime architecture and project structure**

Brass Section should start as one deployable application with clear internal boundaries.

There is no need to create a separate Pod for every agent or registry.

A proposed project structure:

```
brass-section/
│
├── app/
│   ├── main.py
│   ├── config.py
│   │
│   ├── api/
│   │   ├── chat.py
│   │   ├── models.py
│   │   └── health.py
│   │
│   ├── orchestration/
│   │   ├── graph.py
│   │   ├── router.py
│   │   ├── state.py
│   │   └── workflows.py
│   │
│   ├── agents/
│   │   ├── registry.py
│   │   ├── factory.py
│   │   ├── runtime.py
│   │   └── definitions/
│   │       ├── general_assistant.yaml
│   │       ├── infrastructure_expert.yaml
│   │       └── developer.yaml
│   │
│   ├── registries/
│   │   ├── mcp_registry.py
│   │   ├── skill_registry.py
│   │   └── model_registry.py
│   │
│   ├── services/
│   │   ├── litellm.py
│   │   ├── langfuse.py
│   │   ├── mcp.py
│   │   └── conversation.py
│   │
│   ├── security/
│   │   ├── authentication.py
│   │   ├── authorization.py
│   │   └── policies.py
│   │
│   └── persistence/
│       ├── database.py
│       └── checkpoints.py
│
├── config/
│   ├── agents/
│   ├── registries/
│   └── workflows/
│
├── tests/
│
├── Dockerfile
├── docker-compose.yml
└── pyproject.toml
```

This structure keeps the application modular without introducing unnecessary service boundaries.

Current Phase 1 layout matches this skeleton for `app/` and `config/agents`, with prompt fallbacks under `config/prompts/`. `workflows.py`, `runtime.py`, the live MCP registry/client, and the security modules are still stubs.

As the platform grows, individual components can be extracted into separate services if scaling, security, or deployment requirements justify it.

# **10. API and Open WebUI integration**

Brass Section should expose an OpenAI-compatible API so that it can serve as a backend for Open WebUI and potentially other clients.

The initial API surface should include:

| Endpoint                    | Purpose                            |
| --------------------------- | ---------------------------------- |
| `GET /health`               | Application health                 |
| `GET /v1/models`            | Routable agents and explicit workflows |
| `POST /v1/chat/completions` | Chat completion and streaming      |
| `GET /api/agents`           | Agent discovery and administration |
| `GET /api/registries`       | Resource registry inspection       |

The chat endpoint should support streaming responses using Server-Sent Events (SSE).

Phase 1 implements `GET /health`, `GET /v1/models` and `POST /v1/chat/completions`; the `/api/*` administration endpoints are planned. See [`specs/admin-control-plane.md`](specs/admin-control-plane.md) for the admin plan (authn/authz → Admin API → brassctl → Web UI).

Open WebUI can then connect to Brass Section as if it were an OpenAI-compatible model provider.

An alternative is to build an Open WebUI Pipe Function that forwards requests to Brass Section. This is a useful shortcut for initial integration, but the standalone OpenAI-compatible API is the cleaner long-term interface, especially if multiple clients will use the orchestrator.

**Conversation ownership:** Open WebUI maintains the user-facing chat experience, while Brass Section should maintain the authoritative orchestration state and any persistent workflow checkpoints. Conversation identifiers must be propagated consistently between the two.

# **11. Security and governance**

Security must be part of the architecture rather than an addition after the agent system is working.

The platform should distinguish three levels:

| Level                 | Responsibility                                  |
| --------------------- | ----------------------------------------------- |
| Resource registration | Does the resource exist and is it enabled?      |
| Agent assignment      | Is this agent configured to use the resource?   |
| User authorization    | Is this user allowed to perform this operation? |

The agent's configuration is not an authorization mechanism by itself.

See [`specs/admin-control-plane.md`](specs/admin-control-plane.md) for the two-layer authorization model (request-time user vs control-plane RBAC).

Recommended controls:

- Authenticate requests entering Brass Section.
- Associate each request with a user and permission context.
- Enforce authorization before tool execution and knowledge retrieval.
- Restrict tools to an explicit allowlist for each agent.
- Keep secrets outside YAML configuration.
- Validate tool inputs and outputs.
- Apply execution timeouts and iteration limits.
- Require approval for sensitive or destructive actions.
- Audit tool execution and administrative changes.
- Do not expose internal chain-of-thought to users.

MCP servers (including retrieval) should also enforce their own access policies. This provides defense in depth.

# **12. Observability and operational visibility**

Brass Section should make its execution lifecycle visible without exposing private internal reasoning.

Useful events include:

```
request_received
request_classified
agent_selected
agent_started
rag_search_started
rag_search_completed
tool_execution_started
tool_execution_completed
agent_completed
workflow_completed
response_generated
```

These lifecycle events are recorded in Langfuse and structured application logs. They
are **not** injected into the SSE stream: the wire format stays the pure OpenAI
`chat.completion.chunk` envelope terminated by `data: [DONE]` so Open WebUI consumes it
unmodified (D-14).

For each execution, the platform should be able to identify:

- Which agent handled the request.
- Which prompt version was used.
- Which model was selected.
- Which retrieval sources/tools were queried.
- Which tools were invoked.
- How long each stage took.
- How many tokens were consumed.
- Whether the workflow completed or failed.

This provides the foundation for debugging, performance optimization, and future usage analytics.

# **13. Deployment and scaling strategy**

The first version should be deployed as a single Docker container or Kubernetes Pod.

**Initial deployment**

**Brass Section**

One application · Multiple logical agents · Shared registries

**PostgreSQL**

Persistent state

**Existing services**

LiteLLM, MCP (tools + RAG), Langfuse

This is sufficient for the initial development and testing phase.

When demand increases, Brass Section can scale horizontally by running multiple application instances behind a load balancer.

That requires shared persistent state, centralized configuration, and appropriate handling of concurrent executions. PostgreSQL-backed checkpoints are particularly important here.

Potential future additions include:

- Redis for caching and coordination.
- Background workers for long-running tasks.
- Dedicated workflow execution workers.
- Separate administrative API.
- Multi-tenant support.
- Dynamic agent management UI.
- Horizontal scaling of the orchestration runtime.

The platform should not prematurely split agents into individual microservices. Logical specialization does not require infrastructure isolation.

# **14. Extensibility and future capabilities**

The architecture is designed to support growth beyond the initial implementation.

### **Agent management interface**

A future administration interface could allow operators to:

- Create and edit agents.
- Assign prompts from Langfuse.
- Select LiteLLM model aliases.
- Assign MCP servers (tools and retrieval) and skills.
- Configure execution policies.
- Enable and disable agents.
- Test and inspect agent behavior.

The interface should edit validated configuration records, not upload arbitrary executable Python code.

Manifests (YAML cards) are the source of truth; `brassctl`, the Admin API and a future UI are surfaces over the same validated registry (D-07). See [`research/agent-registration.md`](research/agent-registration.md) and [`research/brassctl-cli.md`](research/brassctl-cli.md). The ordered admin plan lives in [`specs/admin-control-plane.md`](specs/admin-control-plane.md).

### **Developer extensions**

For capabilities that cannot be expressed through configuration, developers can add custom Python agent implementations, tools, or LangGraph subgraphs.

This creates two extension levels:

1. Configuration-driven agents for common specialization.
2. Developer-authored extensions for complex behavior.

### **Advanced orchestration**

Possible future workflows include:

- Research followed by technical implementation.
- Infrastructure analysis followed by remediation planning.
- Document retrieval followed by expert review.
- Parallel agent analysis followed by result synthesis.
- Human approval before executing sensitive operations.

### **Additional integrations**

The registry model makes it possible to add new MCP servers, skills, and model providers without redesigning existing agents.

# **15. Recommended implementation roadmap**

A phased implementation keeps the initial platform manageable and delivers usable functionality early.

1. **Phase 1 — Core orchestration**
   - Create the FastAPI application.
   - Implement the OpenAI-compatible chat endpoint.
   - Integrate LiteLLM.
   - Implement the LangGraph request lifecycle.
   - Load YAML agent cards and auto-lift routable ones into single-node workflows (D-10, D-46).
   - Resolve Langfuse prompts and emit request traces (D-12).
   - Add PostgreSQL persistence and LangGraph checkpointing.
   - Add one general-purpose agent and one specialist agent.
   - Integrate Open WebUI.
2. **Phase 2 — Registries and agent factory**
   - Implement YAML-based Agent Registry.
   - Implement MCP Registry.
   - Implement Skill Registry.
   - Build the Agent Factory and Runtime.
   - Add configuration validation and dependency resolution.
3. **Phase 3 — Routing foundations (3-A) — done**
   - Add rule-based routing.
   - Add explicit agent selection.
   - Add in-memory embedding Tier 1 with simple stickiness.
   - Add the routing eval harness.
   - LLM intent classification, confidence policy, pgvector and multi-agent
     workflows were split out to the post-Phase-4 deferred track (D-32).
4. **Phase 4 — Knowledge and tools**
   - Finish skill injection (skill bodies reach the prompt).
   - Integrate MCP clients (discovery + tool loop).
   - Integrate RAG via MCP (D-25).
   - Implement resource authorization.
   - Add source attribution and tool execution auditing.
   - Plan: [`plans/phase-4-knowledge-tools.md`](plans/phase-4-knowledge-tools.md).
4.5 **Deferred track — Routing hardening & multi-agent workflows (old 3-B/3-C)**
   - pgvector Tier 1 on CNPG, Kev/Laya classifier, drift/hysteresis/TTL,
     calibration.
   - Multi-agent workflow cards, composition, complexity gate, approval, eval.
   - Opened by evidence after Phase 4 (D-32); plan:
     [`plans/phase-4-5-routing-hardening-workflows.md`](plans/phase-4-5-routing-hardening-workflows.md).
5. **Phase 5 — Production readiness & admin control plane (D-42/D-43)**
   - Add control-plane authentication and authorization (request-time authz already implemented in Phase 4.5).
   - **Prerequisite (A2.1):** implement a PostgreSQL-backed core registry store (agents/workflows/MCP/skills/sandbox profiles, YAML/git seed, validation, atomic reload, routing reindex) so card/config changes no longer require rebuilding the Brass image.
   - **A2.2 (implemented):** extend the store to security/approval policy, local prompts, model aliases, routing settings and sandbox global runtime settings (same validation/versioning/audit/reload semantics).
   - Implement the Admin API and admin track: admin RBAC, authoritative read/write path with validation/auditing, then `brassctl` and Web UI (see [`specs/admin-control-plane.md`](specs/admin-control-plane.md)).
   - Implement structured logging and monitoring.
   - Add remaining execution limits and failure handling.
   - Prepare for horizontal scaling.
6. **Phase 6 — Advanced prompt and history management (D-42)**
   - Evaluation-first plan: [`plans/phase-6-evaluations.md`](plans/phase-6-evaluations.md)
     (D-62) — benchmark `bug_fix_local` and 3B–7B SLMs before tuning prompts/context.
   - Add prompt evals and scoring workflows.
   - Add dataset experiments and regression gates.
   - Implement conversation and execution history and analytics.

# **16. Architectural decisions**

The following decisions form the initial technical direction of the project.

| Area                 | Decision                                          |
| -------------------- | ------------------------------------------------- |
| Project name         | Brass Section                                     |
| Backend              | Python                                            |
| API framework        | FastAPI                                           |
| Orchestration engine | LangGraph                                         |
| Routable unit        | Workflow; enabled `routable: true` agents auto-lift to `agent:<id>` (D-10, D-46) |
| Agent architecture   | Logical agents inside one runtime                 |
| Agent definitions    | YAML initially                                    |
| Agent creation       | Configuration-driven (`generic`), plus `python`/`container` extensions |
| Routing strategy     | Two-gate: rules/explicit → embeddings → LLM classifier |
| MVP scope            | Router + single agent-derived workflow, multi-agent additive |
| Model access         | Existing LiteLLM gateway                          |
| Inference            | Existing llama.cpp infrastructure                 |
| Prompt management    | Langfuse (Phase 1, D-12)                          |
| Tool integrations    | MCP                                               |
| Knowledge retrieval  | MCP servers (RAG via MCP, D-25)                   |
| Resource management  | Centralized registries                            |
| Persistence          | PostgreSQL                                        |
| Caching              | Redis, optional                                   |
| Chat integration     | OpenAI-compatible API                             |
| Request auth         | Open WebUI forwarded identity headers (D-13)      |
| Streaming            | SSE; pure OpenAI chunk envelope + `[DONE]` (D-14) |
| Initial deployment   | Single Docker container / Kubernetes Pod          |
| Future scaling       | Multiple orchestrator instances with shared state |

# **17. Project vision**

# **Brass Section**

## Different specialists. One coordinated intelligence.

Brass Section is the coordination layer for a modular, self-hosted AI ecosystem.

It transforms a collection of models, knowledge sources, and external tools into a unified system of specialized AI capabilities.

Rather than relying on one general-purpose model to handle every task, Brass Section provides a structured environment where specialist agents can be selected, configured, equipped, and coordinated according to the task at hand.

Its architecture separates orchestration from inference, agent definitions from prompts, and resource registration from authorization.

The result is a flexible platform that can grow from a small local multi-agent assistant into a sophisticated AI operations and automation environment — while preserving control over infrastructure, data, models, and execution.

**One interface. One orchestration layer. Many specialized capabilities.**

# **18. Technical decisions and remaining open items**

The original open decisions are reconciled below. Items 1–4 are now recorded in
[`../decisions.md`](../decisions.md); the rest have workable Phase 1 defaults.

| # | Item | Status |
| - | ---- | ------ |
| 1 | Authentication mechanism | **Decided (D-13):** Open WebUI forwarded identity headers (`X-OpenWebUI-User-*`) + shared bearer → `UserContext`, OIDC-ready |
| 2 | SSE event envelope | **Decided (D-14):** pure OpenAI `chat.completion.chunk` frames, `data: [DONE]`; lifecycle events go to logs/Langfuse only |
| 3 | Routing knob values | **Decided (D-15):** `ROUTING_*` settings; defaults K=5, SIM=0.35, ABS_MIN=0.5, MARGIN=0.1, TTL=6, calibrated by eval |
| 4 | Streaming ownership | **Decided (D-16):** streaming is a delivery mode of the same graph lifecycle; agent yields chunks, runtime forwards via `get_stream_writer` |
| 5 | Tool-loop ownership | Default: inside `GenericAgent`; the graph stays single-node in the MVP |
| 6 | `ResourceBundle` signatures | Default: protocol classes; LiteLLM now, RAG/MCP stubs |
| 7 | Status/error taxonomy | Default: reuse `AgentResult.status` + HTTP codes |

> Phase 1 deviation: tracing uses explicit spans around graph nodes and LiteLLM calls
> rather than the D-12 callback handler; recorded as a shortcut to revisit before
> Phase 2 (`app/services/tracing.py`).

## **Reference documentation**

Related wiki pages:

- [`project-overview.md`](project-overview.md) — condensed overview and repo layout.
- [`architecture-diagrams.md`](architecture-diagrams.md) — structural, sequence and routing diagrams.
- [`plans/phase-1-core-orchestration.md`](plans/phase-1-core-orchestration.md) — Phase 1 build plan.
- [`plans/phase-2-registries.md`](plans/phase-2-registries.md) — Phase 2 registries plan (MCP + Skill, RAG via MCP).
- [`research/workflow-abstraction.md`](research/workflow-abstraction.md) — workflow-as-routable (D-10, D-11).
- [`research/agent-interface-and-single-agent-workflow.md`](research/agent-interface-and-single-agent-workflow.md) — agent protocol and single-agent graph.
- [`research/agent-registration.md`](research/agent-registration.md) and [`research/brassctl-cli.md`](research/brassctl-cli.md) — adding and operating agents.
- [`specs/admin-control-plane.md`](specs/admin-control-plane.md) — admin/management plan (authn/authz → Admin API → brassctl → Web UI).
- [`research/langfuse-evals.md`](research/langfuse-evals.md) and [`research/self-tuning-skills.md`](research/self-tuning-skills.md) — testing and tuning.
- [`research/serverless-agents.md`](research/serverless-agents.md) — container agents.

External references:

- [LangGraph — Orchestration and agent workflows](https://docs.langchain.com/oss/python/langgraph/overview?utm_source=chatgpt.com)
- [Langfuse — Prompt management](https://langfuse.com/docs/prompts?utm_source=chatgpt.com)
- [Model Context Protocol — Specification](https://modelcontextprotocol.io/?utm_source=chatgpt.com)
- [LiteLLM — Proxy and model gateway](https://docs.litellm.ai/?utm_source=chatgpt.com)
- [Open WebUI — Documentation](https://docs.openwebui.com/?utm_source=chatgpt.com)

**My recommendation:** Treat this page as the consolidated architectural baseline for Brass Section. Keep the first release deliberately small: FastAPI, LangGraph, LiteLLM integration, YAML registries, Langfuse prompts, one retrieval (MCP) connection, and two or three agents. The architecture already provides a path to the more ambitious platform without requiring that complexity on day one.
