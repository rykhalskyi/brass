---
created: 2026-12-01
type: plan
status: proposed
summary: Concrete build plan for Phase 1 (MVP) — scaffold, deploy, first generic agent, testing.
---

# Phase 1 — Core Orchestration (Implementation Plan)

Goal: Open WebUI → Brass Section → one agent → streamed answer, end to end, traced in
Langfuse and persisted in PostgreSQL.

Source of truth: [`../architecture.md`](../architecture.md) (§8.1 graph,
§9 layout, §10 API, §15 roadmap). Research: [`../research/agent-interface-and-single-agent-workflow.md`](../research/agent-interface-and-single-agent-workflow.md),
[`../research/workflow-abstraction.md`](../research/workflow-abstraction.md).

Detailed plans for the two current blockers: [llama.cpp embedding deployment](llamacpp-embedding-deployment.md)
(M0 prerequisite) and [hybrid sticky routing](hybrid-sticky-routing.md) (M5).

## Scope

In:
- FastAPI app with OpenAI-compatible `POST /v1/chat/completions` (+ SSE) and health/models.
- LangGraph single-agent graph: `load_conversation → route → resolve_dependencies → run_agent → respond`.
- YAML agent registry + auto-lift to `agent:<id>` workflows (D-10).
- Hybrid routing: rules → pgvector similarity → LLM classifier → general fallback.
- `GenericAgent` (config-driven) executed by the factory.
- Langfuse prompt resolution + tracing callback (D-12), with local fallback.
- PostgreSQL persistence + LangGraph checkpointer.

Out (later phases): MCP/RAG registries wired live, `kind: python`/`container` agents,
multi-agent workflows, authz policy engine, admin API, horizontal scaling.

## Pin before coding (blockers, §18)

| # | Decision | Working default if not settled |
|---|----------|-------------------------------|
| 1 | Auth mechanism (OIDC / forwarded Open WebUI identity / API key) | **Decided (D-13):** forwarded `X-OpenWebUI-User-*` + shared bearer → `UserContext`; `ENABLE_FORWARD_USER_INFO_HEADERS=true`, lockdown via `CiliumNetworkPolicy` |
| 2 | SSE event envelope | **Decided (D-14):** pure OpenAI `chat.completion.chunk` frames, `data: [DONE]` terminator; §12 lifecycle events go to logs/Langfuse only |
| 3 | Routing knobs `MARGIN, TTL_TURNS, SIM_THRESHOLD, ABS_MIN, K` | **Decided (D-15):** system-wide config in `app/config.py` (`ROUTING_*` env), defaults K=5, SIM=0.35, ABS_MIN=0.5, MARGIN=0.1, TTL=6; calibrated by eval, not copied |
| 4 | Streaming ownership | Runtime emits events around `agent.astream`; agent yields chunks only |
| 5 | Tool-loop ownership | Inside `GenericAgent` (graph stays single-node in MVP) |
| 6 | `ResourceBundle` signatures | Protocol classes; LiteLLM now, RAG/MCP stubs |
| 7 | Status/error taxonomy | Reuse `AgentResult.status` + HTTP codes |

Record 1–3 as `D-nn` decisions before scaffolding; 4–7 can be code defaults.

## Milestones

### M0 — Preconditions (infra, no app code)
- Enable `pgvector` on a dedicated `brass` CNPG `Cluster` (Image Volume Extension,
  PG major must match operand). See Deploy.
- Confirm LiteLLM alias + embedding alias resolve (see `GET /v1/models` on LiteLLM).
- Create Langfuse project; note public/secret key + host. Create the first prompt.

Acceptance: `SELECT * FROM pg_available_extensions WHERE name='vector';` returns the row;
LiteLLM answers a chat + an embeddings call; Langfuse prompt fetch works with `uv run` script.

### M1 — Scaffold
- `pyproject.toml` (uv), `ruff`, `mypy`, `pytest`, `Dockerfile`, `docker-compose.yml`.
- `app/main.py`, `app/config.py` (pydantic-settings), packages per §9.
- `GET /health` returns `{status, version, deps}`.

Acceptance: `uv run uvicorn app.main:app` serves `/health`; `uv run ruff check .` and
`uv run mypy app` clean.

### M2 — API surface
- `api/chat.py`: parse OpenAI request → `OrchestratorState`; stream SSE.
- `api/models.py`: `GET /v1/models` lists routable units as models.
- `api/health.py`.

Acceptance: `curl` non-stream completion returns a valid OpenAI-shaped response; streaming
returns SSE frames with the envelope from decision #2.

### M3 — Orchestration graph
- `orchestration/state.py`: `OrchestratorState` (§8.1 — `agent_results` is `Annotated[list, add]`).
- `orchestration/graph.py`: nodes above; `compile(checkpointer=pg_checkpointer)` once.
  `run_agent_node` forwards `agent.astream_chunks` via `get_stream_writer()` when
  `state.stream`, so streaming is a transport mode of the same lifecycle (D-16).
- `persistence/checkpoints.py`: `AsyncPostgresSaver` (psycopg) wired to the CNPG DSN.

Acceptance: a request traverses all nodes (log/event per node); a second call resumes
the same `conversation_id` state; graph compiled exactly once (no per-request compile).

### M4 — Registry + auto-lift
- `agents/registry.py`: load `config/agents/*.yaml`, validate (schema, unique ids, refs exist).
- Registry build calls `lift(card)` → `WorkflowSpec(id="agent:<id>")` (D-10); output
  `routable[]`. No generated files persisted.
- Reload path rebuilds lifts and atomically swaps the compiled registry.

Acceptance: adding a YAML card makes a new routable unit with no code change; invalid
card fails closed and keeps last-good registry.

### M5 — Routing (hybrid sticky)
- `orchestration/router.py`: Tier 0 rules (keywords/`intent_categories`/explicit id) →
  Tier 1 pgvector (`<=>` over `routing_embeddings`) → Tier 2 LLM classifier →
  Tier 3 general/clarify.
- Embed card `activation` at registry build; upsert `(workflow_id, embedding)`.
- Sticky logic + cheap drift gate (topic drift vs. conversation centroid, TTL, low conf,
  last `out_of_scope`/`failed`, periodic sampling); switch only on hysteresis.

Acceptance: infra-keyword prompt routes to infra agent without LLM classify; ambiguous
prompt falls to classifier; follow-up stays sticky; drift forces re-route.

**Routing knobs (D-15)** — global config, `RoutingSettings` in `app/config.py`
(`ROUTING_` env prefix), overridable via env/ConfigMap; never per-card.

| Knob | Role | Tier / mechanism | Default |
|------|------|------------------|---------|
| `K` | candidates returned by pgvector | Tier 1 (vector) | 5 |
| `SIM_THRESHOLD` | min cosine similarity to trust a match (also drift gate) | Tier 1 (vector) | 0.35 |
| `ABS_MIN` | min classifier confidence to act | Tier 2 (LLM) | 0.5 |
| `MARGIN` | hysteresis: how much a new match must beat the current | switch policy (any) | 0.1 |
| `TTL_TURNS` | turns before forcing re-evaluation | sticky policy (any) | 6 |

`K`/`SIM_THRESHOLD` are vector-specific; `ABS_MIN`/`MARGIN`/`TTL_TURNS` are
mechanism-agnostic. Values are **calibrated** against the routing eval (below), not copied.

### M6 — Agent runtime + first agent
- `agents/factory.py`: instantiate by `card.kind` (only `generic` in MVP).
- `agents/runtime.py`: run `run`/`astream`, emit §12 events, enforce `max_iterations`/timeout.
- `agents/generic.py`: compile prompt + messages → LiteLLM chat; return `AgentResult`.
- `services/litellm.py`: async client (stream + non-stream), alias from `card.model.name`.

Acceptance: a single `generic` agent answers end to end; result carries usage + status.

### M7 — Langfuse prompts + tracing (D-12)
- `services/langfuse.py`: `get_prompt(name,label)` (cache + TTL + local markdown fallback,
  record source), pin returned version into state; callback factory.
- Pass `config={"callbacks":[handler]}` to `ainvoke`/`astream`; manual spans around
  LiteLLM when outside LangChain tracing. SSE stays separate from traces.

Acceptance: trace appears per request with prompt version, model, routing reason/confidence;
killing Langfuse still serves requests via cached/local prompt.

### M8 — Streaming + Open WebUI integration
- Point Open WebUI at Brass (see Deploy) and validate streaming/multi-turn.
- **Open WebUI add-in (installed).** The **Brass Conversation ID** Filter
  ([`integrations/openwebui/brass_conversation_id.py`](../../../integrations/openwebui/brass_conversation_id.py))
  injects a stable `conversation_id` from the chat metadata; user identity is
  forwarded separately with `ENABLE_FORWARD_USER_INFO_HEADERS=true`
  (`X-OpenWebUI-User-*`, D-13). Without it Brass still answers, but Langfuse
  traces are per-request with no session/user grouping.

Acceptance: Open WebUI conversation works, streams tokens, preserves conversation
across turns; Langfuse shows one session per conversation with the user id.

### M9 — Deploy
See Deploy section. Acceptance: Flux reconciles `apps/brass`, pod Ready, `/health` green
via ingress, Open WebUI uses Brass as the model provider.

## Deploy

### Local (dev)
```bash
uv sync
docker compose up -d          # postgres(+pgvector), litellm, langfuse (or use LAN)
uv run uvicorn app.main:app --reload
```
`.env` (names are a proposal — pin in decision; keep out of git):
```
DATABASE_URL=postgresql://brass:***@localhost:5432/brass
LITELLM_BASE_URL=http://localhost:4000
LITELLM_API_KEY=sk-litellm
LANGFUSE_HOST=https://langfuse...
LANGFUSE_PUBLIC_KEY=pk-...
LANGFUSE_SECRET_KEY=sk-...
```

### Cluster (homelab, Flux)
Mirror an own-service app (`apps/pullini`, `apps/n8n`), not a Helm chart:
```
apps/brass/
  namespace.yaml
  kustomization.yaml
  deployment.yaml        # image, env from Secret, readiness /health
  service.yaml           # :8000
  ingress-lan.yaml       # + middleware, LAN only for MVP
  db-cluster.yaml        # CNPG Cluster `brass` with pgvector
  scheduled-backup.yaml  # daily base backup to MinIO like the others
apps/secrets/brass-secrets.sops.yaml   # DATABASE_URL creds (SOPS, applied out-of-band)
```
Add `- brass` to `apps/kustomization.yaml`. pgvector on the new cluster:
```yaml
spec:
  imageName: ghcr.io/cloudnative-pg/postgresql:18.4-system-trixie@sha256:...
  postgresql:
    extensions:
      - name: vector
        image: { reference: ghcr.io/cloudnative-pg/pgvector:18-trixie }
  managed:
    extensions:
      - vector
```
Repoint Open WebUI: `OPENAI_API_BASE_URL=http://brass.brass.svc.cluster.local:8000/v1`
(was `litellm:4000/v1`); keep `OPENAI_API_KEY` per decision #1.

## Add the first agent

1. **Prompt** (Langfuse → name `general-assistant`, label `production`, with `{{question}}`
   etc. vars). Keep a local markdown copy for fallback.
2. **Card** `config/agents/general_assistant.yaml` (schema §4.2):
   ```yaml
   id: general_assistant
   kind: generic
   name: General Assistant
   description: General questions and fallback.
   enabled: true
   activation:
     description: General chat, unclear or out-of-domain requests.
     keywords: []
     intent_categories: [general]
     priority: 10
   prompt: { provider: langfuse, name: general-assistant, label: production }
   model: { provider: litellm, name: local-reasoning }
   resources: { mcp: [], rag: [] }
   execution: { max_iterations: 5, timeout_seconds: 120, allow_delegation: false }
   ```
3. **Reload registry** → auto-lift to `agent:general_assistant` → embed `activation` into
   `routing_embeddings`. Verify with `GET /api/agents` and a similarity query.
4. **Route test**: a vague prompt should land on `general_assistant` (Tier 3 fallback) and
   stream a response.

Second agent (to prove routing): add `infrastructure_expert.yaml` similar to the §4.2
example with `keywords: [kubernetes, docker, ...]`; verify keyword routing and that the
classifier separates ambiguous cases.

## Test

- **Unit** (`pytest`): router tier precedence + hysteresis; `lift()` id/collision;
  card schema validation; prompt cache/fallback; SSE envelope shape.
- **Integration**: graph `ainvoke` with fake agent + in-memory saver → state transitions;
  pgvector upsert + top-k query against a throwaway schema; LiteLLM mocked.
- **E2E (local)**: `docker compose` + real LiteLLM → `curl /v1/chat/completions`
  (stream + non-stream); assert trace in Langfuse; restart Langfuse → still answers.
- **Open WebUI smoke**: create a chat, confirm model appears from `/v1/models`, multi-turn
  keeps conversation, tokens stream.
- **Routing eval**: small labelled prompt set (infra vs. general vs. ambiguous) → assert
  expected agent; record accuracy; tune `SIM_THRESHOLD`/`ABS_MIN`.
- **Deploy smoke**: `flux reconcile` → pod Ready; `/health` via ingress; rollback by git.

```bash
uv run pytest -q
uv run ruff check . && uv run ruff format --check .
uv run mypy app
```

## Definition of done
- [ ] Open WebUI answers through Brass, streaming, multi-turn.
- [ ] One `generic` agent defined only by YAML + Langfuse prompt.
- [ ] Routing is rules→pgvector→classifier→fallback with sticky drift gate.
- [ ] Langfuse trace per request with prompt version; outage tolerated.
- [ ] Checkpoints + conversation state persist in PostgreSQL; resume works.
- [ ] Deployed via Flux in `apps/brass`; lint/types/tests green.

## Risks
- pgvector not in operand image → must use Image Volume Extension (PG major match).
- PgBouncer transaction pooling breaks the checkpointer → session pool/direct `-rw`.
- Knob defaults untuned → accuracy noise; mitigate with the routing eval early.
- Auth deferred → rework of `UserContext`; pin decision #1 before wiring authz.
