# **Brass Section**

## **A self-hosted multi-agent orchestration platform**

PROJECT VISION · ARCHITECTURE · TECHNICAL DESIGN

**Different specialists. One coordinated intelligence.**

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

Intent analysis and agent selection

**Agent Runtime**

Agent execution and delegation

**Agent Registry**

Agent definitions and configuration

**Resource Registries**

MCP, RAG and shared resources

**Workflow Engine**

Multi-step graph execution

**Prompt Integration**

Langfuse prompt management

**LiteLLM**

Model gateway and inference routing

**Custom RAG API**

Knowledge retrieval and search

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
| Custom RAG API   | Document retrieval and knowledge access   |
| MCP servers      | External tools and integrations           |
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

- Its identity and description.
- Its activation criteria.
- Its Langfuse prompt reference.
- Its LiteLLM model alias.
- Its permitted MCP tools.
- Its accessible RAG collections.
- Its execution limits and delegation policy.
- Its permitted skills.

This makes it possible to introduce new specialist agents without redesigning the orchestration engine.

### **3.3 Shared resources, controlled access**

MCP servers, RAG collections, skill library, and models are registered centrally.

Agents reference resources by logical identifiers instead of maintaining their own integration configurations.

The registry determines what exists. The agent configuration determines what it may use. Authorization determines what the current user is actually allowed to access.

These are separate responsibilities and should remain separate.

### **3.4 Explicit workflows**

Complex tasks should be represented as workflows rather than relying on unconstrained agent-to-agent conversations.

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

  rag:
    - infrastructure_docs
    - deployment_docs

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
routable without code changes.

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
- Rule-based filtering reduces unnecessary classification work.
- Semantic classification handles ambiguous or complex requests.
- Confidence thresholds determine whether to execute or ask for clarification.
- Cross-domain tasks can invoke multiple agents through a defined workflow.
- A general assistant provides a safe fallback.
- Agents cannot select additional tools or grant themselves permissions.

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

## **6.3 RAG Registry**

The RAG Registry manages the available knowledge collections.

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

# **7. Langfuse prompt management**

Prompt management should remain separate from agent configuration.

Brass Section uses Langfuse as the central prompt management system.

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

The first release routes to exactly one agent per request; no inter-agent workflows
are defined yet. The graph is still explicit and shaped so multi-agent is additive.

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
- `route` — hybrid gate: rules → embeddings → (LLM classifier only if ambiguous);
  may keep the sticky agent instead of switching.
- `resolve_dependencies` — card → Langfuse prompt, LiteLLM alias, authorized MCP/RAG
  → `ResourceBundle`.
- `run_agent` — Agent Factory instantiates by `card.kind`, runs `run`/`astream`, and
  emits the §12 events.
- `respond` — format and stream to Open WebUI over SSE.

The graph is compiled once (`compile(checkpointer=pg_checkpointer)`) and reused; each
request calls `ainvoke`/`astream`.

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

Routing tier ladder: Tier 0 rules → Tier 1 embedding similarity over agent cards
(pgvector) → Tier 2 LLM classifier (ambiguous tail) → Tier 3 general assistant /
clarify. One embedding call can serve both agent matching and the drift gate.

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
│   │   ├── rag_registry.py
│   │   └── model_registry.py
│   │
│   ├── services/
│   │   ├── litellm.py
│   │   ├── langfuse.py
│   │   ├── rag.py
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

As the platform grows, individual components can be extracted into separate services if scaling, security, or deployment requirements justify it.

# **10. API and Open WebUI integration**

Brass Section should expose an OpenAI-compatible API so that it can serve as a backend for Open WebUI and potentially other clients.

The initial API surface should include:

| Endpoint                    | Purpose                            |
| --------------------------- | ---------------------------------- |
| `GET /health`               | Application health                 |
| `GET /v1/models`            | Available agent-backed models      |
| `POST /v1/chat/completions` | Chat completion and streaming      |
| `GET /api/agents`           | Agent discovery and administration |
| `GET /api/registries`       | Resource registry inspection       |

The chat endpoint should support streaming responses using Server-Sent Events (SSE).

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

MCP servers and the RAG API should also enforce their own access policies. This provides defense in depth.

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

These events can be streamed to Open WebUI where supported, and recorded through Langfuse or structured application logs.

For each execution, the platform should be able to identify:

- Which agent handled the request.
- Which prompt version was used.
- Which model was selected.
- Which RAG collections were queried.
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

LiteLLM, RAG, MCP, Langfuse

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
- Assign MCP servers and RAG collections.
- Configure execution policies.
- Enable and disable agents.
- Test and inspect agent behavior.

The interface should edit validated configuration records, not upload arbitrary executable Python code.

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

The registry model makes it possible to add new MCP servers, RAG collections, and model providers without redesigning existing agents.

# **15. Recommended implementation roadmap**

A phased implementation keeps the initial platform manageable and delivers usable functionality early.

1. **Phase 1 — Core orchestration**
   - Create the FastAPI application.
   - Implement the OpenAI-compatible chat endpoint.
   - Integrate LiteLLM.
   - Implement the LangGraph request lifecycle.
   - Add one general-purpose agent and one specialist agent.
   - Integrate Open WebUI.
2. **Phase 2 — Registries and agent factory**
   - Implement YAML-based Agent Registry.
   - Implement MCP Registry.
   - Implement RAG Registry.
   - Build the Agent Factory and Runtime.
   - Add configuration validation and dependency resolution.
3. **Phase 3 — Intelligent routing**
   - Add rule-based routing.
   - Add LLM-based intent classification.
   - Implement confidence thresholds and fallback.
   - Support multi-agent workflows.
   - Add explicit agent selection.
4. **Phase 4 — Knowledge and tools**
   - Integrate the custom RAG API.
   - Integrate MCP clients.
   - Implement resource authorization.
   - Add source attribution and tool execution auditing.
5. **Phase 5 — Prompt management and persistence**
   - Integrate Langfuse prompt retrieval.
   - Add prompt version tracking and tracing.
   - Add PostgreSQL persistence.
   - Enable LangGraph checkpointing.
   - Implement conversation and execution history.
6. **Phase 6 — Production readiness**
   - Add authentication and authorization.
   - Implement structured logging and monitoring.
   - Add execution limits and failure handling.
   - Add administrative management capabilities.
   - Prepare for horizontal scaling.

# **16. Architectural decisions**

The following decisions form the initial technical direction of the project.

| Area                 | Decision                                          |
| -------------------- | ------------------------------------------------- |
| Project name         | Brass Section                                     |
| Backend              | Python                                            |
| API framework        | FastAPI                                           |
| Orchestration engine | LangGraph                                         |
| Agent architecture   | Logical agents inside one runtime                 |
| Agent definitions    | YAML initially                                    |
| Agent creation       | Configuration-driven, with developer extensions   |
| Routing strategy     | Hybrid: rules → embeddings → LLM classifier       |
| MVP scope            | Router + single agent, multi-agent additive       |
| Model access         | Existing LiteLLM gateway                          |
| Inference            | Existing llama.cpp infrastructure                 |
| Prompt management    | Langfuse                                          |
| Tool integrations    | MCP                                               |
| Knowledge retrieval  | Shared custom RAG API                             |
| Resource management  | Centralized registries                            |
| Persistence          | PostgreSQL                                        |
| Caching              | Redis, optional                                   |
| Chat integration     | OpenAI-compatible API                             |
| Streaming            | SSE                                               |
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

# **18. Open technical decisions**

The following are not settled by this baseline and must be decided during Phase 1:

| # | Decision | Blocks |
| - | -------- | ------ |
| 1 | Authentication mechanism (OIDC / forwarded Open WebUI identity / API keys) | `UserContext`, authorization |
| 2 | SSE event envelope (id, type, data, ordering) | streaming, Open WebUI integration |
| 3 | Routing knob values (`MARGIN`, `TTL_TURNS`, `SIM_THRESHOLD`, `ABS_MIN`, `K`) | router behavior |
| 4 | Streaming ownership (agent yields events vs. runtime emits around `run`) | `astream` contract |
| 5 | Tool-loop ownership (inside agent vs. graph nodes) | agent runtime design |
| 6 | ResourceBundle client method signatures (RAG/MCP/LiteLLM) | service layer |
| 7 | Status/error taxonomy | agent results, observability |

Decisions 1–3 block implementation; 4–7 have workable defaults and can be refined as
the code evolves.

## **Reference documentation**

- [LangGraph — Orchestration and agent workflows](https://docs.langchain.com/oss/python/langgraph/overview?utm_source=chatgpt.com)
- [Langfuse — Prompt management](https://langfuse.com/docs/prompts?utm_source=chatgpt.com)
- [Model Context Protocol — Specification](https://modelcontextprotocol.io/?utm_source=chatgpt.com)
- [LiteLLM — Proxy and model gateway](https://docs.litellm.ai/?utm_source=chatgpt.com)
- [Open WebUI — Documentation](https://docs.openwebui.com/?utm_source=chatgpt.com)

**My recommendation:** Treat this document as the architectural baseline for Brass Section. Keep the first release deliberately small: FastAPI, LangGraph, LiteLLM integration, YAML registries, Langfuse prompts, one RAG connection, and two or three agents. The architecture already provides a path to the more ambitious platform without requiring that complexity on day one.
