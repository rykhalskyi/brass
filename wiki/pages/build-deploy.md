---
created: 2026-11-27
type: build-deploy
status: in-progress
summary: Build, test, lint, run and deploy commands for the scaffolded application.
---

# Build & Deploy

## Wiki

```
npm run wiki index      # regenerate wiki/index.md
npm run wiki log <action> "<description>"
npm run wiki decision "<decision> — because <reason>"
npm run wiki lint
```

## Application

```
uv sync                              # install deps (pyproject.toml)
uv run uvicorn app.main:app --reload # run locally
uv run pytest                        # tests
uv run ruff check .                  # lint
uv run ruff format .                 # format
uv run mypy app                      # types
```

## Services

Required backing services: PostgreSQL (with pgvector), LiteLLM, MCP servers (tools
and RAG), Langfuse.

```
docker compose up -d                 # local stack
docker build -t brass-section .      # image
```

Initial deployment: one container / Kubernetes Pod. Scale later by running multiple
orchestrator instances behind a load balancer with shared PostgreSQL state.

## Routing / embeddings

The hybrid router (M5, see
[plans/hybrid-sticky-routing](plans/hybrid-sticky-routing.md)) embeds each user
turn and matches it against the agent-card vector index. The embedding backend
is **not** a Brass process — it is a dedicated llama.cpp server in the homelab
Talos cluster.

- **Where it runs:** `llamacpp-embed`, namespace `llamacpp`, on `node-three` of the
  Talos cluster. Manifests (homelab repo):
  `infra/clusters/talos/apps/llamacpp/embed-{pvc,deployment,service}.yaml`;
  operational doc: homelab `docs/wiki/pages/llamacpp-talos.md`.
- **Model:** `ggml-org/bge-m3-Q8_0-GGUF` — bge-m3 GGUF Q8_0, **1024-dim**, CLS
  pooling, no query/document prefixes. Dedicated because the chat router runs
  `--models-max 1` and pooling is per-process (D-17).
- **Alias:** LiteLLM exposes it as **`embedding-default`**, backed by
  `http://llamacpp-embed.llamacpp.svc.cluster.local:8080/v1`.
- **Brass env** (Deployment / `brass-secrets`):

  ```
  ROUTING_ENABLED=true
  ROUTING_EMBEDDING_MODEL=embedding-default
  ROUTING_EMBEDDING_DIM=1024
  ```

- **How to use it** — plain OpenAI `POST /v1/embeddings` through LiteLLM:

  ```bash
  curl -s http://litellm.litellm.svc.cluster.local:4000/v1/embeddings \
    -H 'Authorization: Bearer sk-litellm' \
    -H 'Content-Type: application/json' \
    -d '{"model":"embedding-default","input":["kubernetes cluster troubleshooting"]}' \
    | jq '.data[0].embedding | length'   # 1024
  ```

  From the LAN, the same alias is on the LiteLLM ingress:

  ```bash
  curl -s https://llm.lan.otakeessen.com/v1/embeddings \
    -H 'Authorization: Bearer sk-litellm' \
    -H 'Content-Type: application/json' \
    -d '{"model":"embedding-default","input":["kubernetes cluster troubleshooting"]}' \
    | jq '.data[0].embedding | length'   # 1024
  ```

### Decision models (experiments — not used by Brass)

The same cluster also runs **Laya** (421M) and **Kev-4B** decision models via
llama.cpp's `POST /v1/systemone`. Brass does not use them. They do **not**
generate text, are **not** OpenAI-compatible, and LiteLLM does **not** proxy that
path — call the Services directly:

```bash
kubectl -n llamacpp run --rm curl -- -s \
  http://llamacpp-laya:8080/v1/systemone \
  -H 'Content-Type: application/json' \
  -d '{
    "state": "I was charged twice for order #4471 and want a refund.",
    "questions": {
      "intent": {"type": "choice", "instructions": "What does the customer want?",
                 "criteria": {"refund": "wants money back", "track": "wants order status", "other": null}},
      "urgent": {"type": "noul", "instructions": "Does this need a human within the hour?"}
    }
  }' | jq .answers
```

Swap `llamacpp-laya` for `llamacpp-kev` to compare the 421M encoder with the 4B
model. Answers come back as `answers.<id>.{choice|noul|score, probabilities,
confidence}`. For ad-hoc use from a laptop, `kubectl -n llamacpp port-forward
svc/llamacpp-laya 8080:8080` then curl `http://localhost:8080/v1/systemone`.
Full install and usage reference: homelab `docs/wiki/pages/llamacpp-talos.md`.

## MCP servers

Declared in `config/registries/mcp.yaml`:

- **ragatool** — in-cluster streamable-http
  `http://ragatool-backend.ragatool.svc.cluster.local:8002/mcp` (8002 = MCP
  HTTP, 8001 = SSE, 8000 = REST). Token: `RAGATOOL_MCP_TOKEN` (`ragt_...`).
- **pullini** — local `pullini-mcp` stdio connector (optional `pullini` extra,
  installed in the image) over the Pullini REST API. Token:
  `PULLINI_MCP_TOKEN` (`pln_...`), injected into the child as `PULLINI_TOKEN`.

Tokens live in the local SOPS Secret `brass-mcp` (namespace `brass`; homelab
`apps/secrets/brass-mcp.sops.yaml`, never committed) and reach the app via the
Deployment's `envFrom.secretRef.name: brass-mcp`.

Discover tools from inside the cluster (the image sets `PYTHONPATH=/app`):

```bash
python scripts/mcp_discover.py ragatool pullini
```

Locally: `uv run --extra pullini python scripts/mcp_discover.py ragatool pullini`.

Both servers are enabled after in-cluster discovery passed (2026-12-11).
`general_assistant` references ragatool + pullini; `infrastructure_expert`
references ragatool. Agents with tools get a `## Tools` section in the system
prompt and run the bounded tool loop.

## Open WebUI integration

Open WebUI is the frontend. Point it at Brass instead of LiteLLM:

```
OPENAI_API_BASE_URL=http://brass.brass.svc.cluster.local:8000/v1
OPENAI_API_KEY=sk-litellm
```

`/v1/models` lists a single **`brass` gateway** model plus the agent-backed
units. Selecting `brass` runs the router (automatic workflow/agent selection);
selecting an agent id pins that agent (explicit selection). To keep the Open
WebUI selector to one entry, restrict the Brass connection to the gateway via
`OPENAI_API_CONFIGS` (per-connection `model_ids`), e.g. `{"1": {"model_ids":
["brass"]}}` for the second (Brass) connection (D-24).

**Conversation id add-in (installed).** Open WebUI sends no conversation id by
default, so Brass would mint a fresh thread per request. The **Brass Conversation
ID** Open WebUI Filter
([`integrations/openwebui/brass_conversation_id.py`](../../integrations/openwebui/brass_conversation_id.py))
injects `conversation_id` from the chat metadata into the request body, which
Brass reads alongside the `X-Conversation-Id` header (`app/api/chat.py`). User
identity is forwarded separately with `ENABLE_FORWARD_USER_INFO_HEADERS=true`
(`X-OpenWebUI-User-*`, D-13). With the filter installed, Langfuse groups traces
per conversation and attributes them to the user; without it Brass still answers,
but traces are per-request with no session/user grouping.
