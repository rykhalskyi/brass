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

Required backing services: PostgreSQL (with pgvector), LiteLLM, the custom RAG API,
MCP servers, Langfuse.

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

**Required add-in (must be developed).** Open WebUI sends neither a conversation
id nor user identity, so Brass mints a fresh thread per request. Answers and
routing still work (Open WebUI resends the history), but Langfuse cannot group
traces per conversation or attribute them to a user. Add an Open WebUI **Filter**
(inject `conversation_id` from the chat metadata) or **Pipe** (forward
`conversation_id` and `X-OpenWebUI-User-*`, D-13) before relying on Langfuse
session/user tracing.
