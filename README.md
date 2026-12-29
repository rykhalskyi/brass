<p align="center">
  <img src="web/public/logo.svg" alt="Brass Section logo" width="140">
</p>

<h1 align="center">Brass Section</h1>

<p align="center"><strong>Different specialists. One coordinated intelligence.</strong></p>

A self-hosted, modular **multi-agent orchestration platform**. Brass Section sits
between a chat interface (Open WebUI) and an existing local AI stack, routing each
request to the most suitable specialist agent or workflow, binding the right
prompts, models, tools and knowledge, and streaming one unified response back.

**Version:** 0.5.10

> **Note:** Brass Section is under active development. Configuration-driven
> agents, workflows, MCP tools, durable approvals, the admin control plane and
> the Config/Monitor/Chat Web UI are implemented.

## Project Overview

Modern local AI stacks already provide the building blocks: inference,
model routing, retrieval, tool servers and a chat UI. Brass Section adds the
coordination layer that brings them together.

Instead of sending every request to one general-purpose model, Brass Section:

1. Receives a request over its OpenAI-compatible API.
2. Analyzes the request and selects an agent or workflow through hybrid routing
   (keywords, embeddings and fallback rules).
3. Resolves that agent's prompt, model alias, MCP servers, skills and sandbox.
4. Runs the agent or workflow, including bounded tool loops, approvals and
   sandboxed code execution where configured.
5. Coordinates multiple agents for multi-step workflows.
6. Streams a unified response back to the chat client.

The central principle: **agents specialize, resources are shared, and
orchestration remains centralized.**

## Key Features

- **OpenAI-compatible API:** `POST /v1/chat/completions` (JSON and SSE) and
  `GET /v1/models`, consumable by Open WebUI or direct clients.
- **Configuration-driven agents:** YAML agent cards define activation rules,
  prompts, models, resources and execution limits.
- **Workflows:** Multi-step LangGraph workflows with agent, branch, parallel,
  approval, transform and script nodes.
- **Resource registries:** MCP servers, skills, scripts, prompts, model aliases,
  sandbox profiles, routing/sandbox settings and security policy.
- **MCP tool loop:** MCP server discovery, per-agent tool allowlists, tool-call
  auditing and human approval gates for sensitive tools.
- **Durable approvals:** PostgreSQL-backed approval records with inline chat
  buttons or a hosted fallback page.
- **Sandboxed execution:** Local, Docker and Kubernetes sandbox profiles with
  output/file/patch limits.
- **Context capsules:** Structured, language-aware context compression for code
  and workflow tasks.
- **Hybrid routing:** Rule pre-filter, embedding similarity (pgvector), LLM
  fallback and sticky per-conversation selection.
- **Langfuse integration:** Prompt resolution with local fallback, tracing and
  run-level trace links.
- **PostgreSQL registry store:** Versioned, audited configuration with seed from
  YAML and live reload; YAML mode remains available for development.
- **Admin control plane:** Role-based admin API (`viewer`, `operator`, `admin`),
  `brassctl` CLI, run cancellation, audit feed, approvals queue and Web UI.
- **Brass Section Web UI:** Angular console served by the `brass-web` BFF with
  local cookie sessions, CSRF protection and server-side token injection.
  Config Console (forms, YAML, versions/rollback, dependency views), Monitor
  (runs, approvals, health/audit) and Chat (user-scoped conversation history,
  streaming SSE, picker, inline approvals, trace links) are available.

## Architecture at a Glance

```text
Open WebUI / direct clients
        │  OpenAI-compatible API + SSE
        ▼
┌─────────────────────────────────────────────┐
│              Brass Section                  │
│  Router · Agent Runtime · Workflow Engine   │
│  Registries · Approvals · Sandbox Manager   │
│  Admin API · brassctl · brass-web BFF/UI    │
└─────────────────────────────────────────────┘
        │
        ├── LiteLLM ──► llama.cpp / local models
        ├── MCP servers (tools + RAG)
        ├── Langfuse (prompts + tracing)
        └── PostgreSQL (+ pgvector)
```

## Getting Started (Local Deployment)

You need Docker with Compose (or run the components directly with `uv` and
Node.js; see Development below).

### Build and Run with Docker Compose

1. Copy the example environment file and adjust values as needed:

   ```bash
   cp .env.example .env
   ```

2. Build and start PostgreSQL, Brass, and the Web UI:

   ```bash
   docker compose up -d --build
   ```

3. Open the services:

   - **Web UI:** <http://localhost:8080>
   - **Brass API:** <http://localhost:8000>
   - **Health:** <http://localhost:8000/health>

Local development accounts live in `config/web/accounts.local.yaml`:

- `admin` / `admin` (`admin` role)
- `operator` / `operator` (`operator` role)
- `user` / `user` (`user` role, chat-only)

The BFF injects the matching Brass admin token server-side for admin roles and
the chat token plus trusted identity for chat-only users, strips browser
credentials and enforces CSRF on state-changing requests. Sessions are held in
memory, so run `brass-web` as a single replica.

### Run Locally Without Docker

```bash
uv sync
uv run uvicorn app.main:app --reload      # Brass API on :8000
```

For the Web UI, see [web/README.md](web/README.md) or run the Docker Compose
stack above.

## Configuration

Configuration defaults live in `config/` and can be overridden with environment
variables from `.env`. See `.env.example` for the full reference.

Key areas:

- `config/agents/` — agent cards.
- `config/workflows/` — workflow definitions.
- `config/scripts/`, `config/skills/`, `config/prompts/` — reusable resources.
- `config/registries/mcp.yaml` — MCP server declarations.
- `config/security.yaml` — request authorization and approval-required tools.
- `config/sandbox.yaml` — sandbox profiles and limits.
- `config/web/` — local Web UI accounts.

Important environment settings:

- `DATABASE_URL` — PostgreSQL connection string (checkpoints, approvals,
  registry store in PostgreSQL mode).
- `REGISTRY_BACKEND` — `yaml` or `postgres`.
- `LITELLM_BASE_URL`, `LITELLM_API_KEY` — model gateway.
- `LANGFUSE_BASE_URL`, `LANGFUSE_PUBLIC_KEY`, `LANGFUSE_SECRET_KEY` — prompts and
  tracing (optional; local fallbacks are used when unavailable).
- `BRASS_API_TOKENS`, `BRASS_AUTH_ENABLED`,
  `BRASS_FORWARDED_IDENTITY_CLIENTS` — request auth and Open WebUI identity.
- `BRASS_ADMIN_TOKENS` — admin control-plane tokens (`principal:role:token`).
- `ROUTING_ENABLED`, `ROUTING_EMBEDDING_MODEL`, `ROUTING_EMBEDDING_DIM` —
  hybrid routing via LiteLLM embeddings.
- `BRASS_WEB_*` — `brass-web` BFF backend URL, accounts file, admin tokens,
  chat token and cookie security.

## Connecting Clients

### Open WebUI

Point Open WebUI at Brass instead of LiteLLM:

```dotenv
OPENAI_API_BASE_URL=http://brass:8000/v1
OPENAI_API_KEY=<brass-api-token>
```

The `/v1/models` endpoint exposes the `brass` routing gateway plus routable
agent/workflow units. Install
[`integrations/openwebui/brass_conversation_id.py`](integrations/openwebui/brass_conversation_id.py)
to propagate Open WebUI conversation IDs for sticky routing and trace grouping.

### Direct API

```bash
# Non-streaming chat
curl -s http://localhost:8000/v1/chat/completions \
  -H "Authorization: Bearer <token>" \
  -H 'Content-Type: application/json' \
  -d '{"model":"brass","messages":[{"role":"user","content":"hi"}]}'

# Streaming chat
curl -N -s http://localhost:8000/v1/chat/completions \
  -H "Authorization: Bearer <token>" \
  -H 'Content-Type: application/json' \
  -d '{"model":"brass","stream":true,"messages":[{"role":"user","content":"hi"}]}'

# Visible models
curl -s http://localhost:8000/v1/models \
  -H "Authorization: Bearer <token>"
```

`model: "brass"` runs the router; pinning an agent or workflow ID selects it
explicitly when the client is authorized.

### MCP Servers

MCP servers are declared in `config/registries/mcp.yaml`. Discover tools from a
running Brass instance:

```bash
uv run python scripts/mcp_discover.py ragatool pullini
```

## Admin CLI and API

- **`brassctl`** (alias `brass`) operates on the Admin API: inspect registries,
  validate/apply config, manage lifecycle and reload registry state.
- **Admin API** lives under `/api/*` and requires an admin bearer token; roles
  are `viewer`, `operator` and `admin`.
- **Monitor endpoints** include `/api/runs`, `/api/approvals` (end-user flow) and
  `/api/admin/approvals` (admin queue), plus `/api/audit`.
- OpenAPI schema: `uv run python scripts/export_openapi.py web/openapi.json`.

## Development

```bash
uv sync                                  # install Python dependencies
uv run pytest                            # run backend tests
uv run ruff check .                      # lint
uv run ruff format .                     # format
uv run mypy app                          # type-check
```

Web UI:

```bash
cd web
npm ci
npm run build                            # production bundle
npm test -- --watch=false                # unit tests
npm run generate:api                     # regenerate typed client from openapi.json
```

Wiki and project knowledge base:

```bash
npm run wiki index                       # regenerate wiki/index.md
npm run wiki log <action> "<message>"    # append to wiki/log.md
npm run wiki decision "<decision>"       # append a decision
npm run wiki lint                        # validate wiki links/frontmatter
```

## Repository Layout

```text
brass/
├── app/              # FastAPI app, orchestration, agents, registries, security, persistence
├── bff/              # brass-web BFF: static SPA, cookie sessions, token injection, SSE proxy
├── web/              # Angular Config/Monitor/Chat console + typed OpenAPI client
├── config/           # agents, workflows, prompts, skills, scripts, registries, sandbox, security
├── integrations/     # Open WebUI filter/add-ins
├── scripts/          # brass-capsule, OpenAPI export, MCP discovery, routing eval, wiki tooling
├── tests/            # pytest suite (unit, API, BFF, PostgreSQL integration)
├── wiki/             # project knowledge base: architecture, plans, decisions, research
├── docker-compose.yml
├── Dockerfile
├── Dockerfile.web
└── pyproject.toml
```

## Documentation

- Architecture: [`wiki/pages/architecture.md`](wiki/pages/architecture.md)
- Project overview: [`wiki/pages/project-overview.md`](wiki/pages/project-overview.md)
- Build and deploy guide: [`wiki/pages/build-deploy.md`](wiki/pages/build-deploy.md)
- Web UI plan: [`wiki/pages/plans/brass-section-web-ui.md`](wiki/pages/plans/brass-section-web-ui.md)
- Full project wiki: [`wiki/index.md`](wiki/index.md)

## License

MIT License. See [LICENSE](LICENSE).
