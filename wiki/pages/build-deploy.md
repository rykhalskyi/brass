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
docker compose up -d                 # postgres + brass + brass-web (local console)
docker build -t brass-section .      # Brass image
docker build -f Dockerfile.web -t brass-web .  # SPA + BFF image
```

### Local Web Console (Phase 5 / A6)

`docker compose up --build -d` starts PostgreSQL, Brass on `:8000` and the
`brass-web` SPA/BFF on `http://localhost:8080`. Local development accounts live
in `config/web/accounts.local.yaml`:

- `admin` / `admin` (`admin` role)
- `operator` / `operator` (`operator` role)
- `user` / `user` (`user` role, chat-only; no admin token required)

The BFF injects the matching Brass admin token server-side for admin roles and
the chat token plus trusted identity headers for chat-only users, strips browser
cookies/authorization headers, enforces CSRF on state-changing requests and
passes SSE through unbuffered. Chat uses `/v1/chat/completions`,
`/api/conversations*`, `/api/chat/models` and `/api/approvals*`; admin routes
return `403 admin_required` for chat-only accounts. Sessions are held in memory,
so run `brass-web` as a single replica; scaling out needs shared session storage. In the cluster,
mount the accounts file from a Kubernetes Secret and keep Brass behind a
NetworkPolicy; set `BRASS_WEB_COOKIE_SECURE=true` behind LAN TLS.

```
uv run python -m bff.passwords <password>   # hash an account password
cd web && npm ci && npm run build           # build Angular SPA
cd web && npm test                          # Angular unit tests
uv run pytest tests/test_web_bff.py         # BFF tests
uv run python scripts/export_openapi.py web/openapi.json
cd web && npm run generate:api              # typed OpenAPI client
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
`general_assistant` and `infrastructure_expert` both reference ragatool +
pullini. Agents with tools get a `## Tools` section in the system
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

## Direct API and other clients (request auth)

Brass request auth was added in Phase 4.5 (D-13/D-28; see
[phase-4-knowledge-tools](plans/phase-4-knowledge-tools.md)). `/v1/chat/completions`
(JSON and SSE) and `/v1/models` require `Authorization: Bearer <token>`; `/health`
stays public. For SSE, auth is checked on the initial POST before any stream frame.

### Tokens in the homelab

Tokens are `client_id:token` entries in the `brass-secrets` Secret, injected as
`BRASS_API_TOKENS`. Use a **separate token per client** and keep `openwebui` as
the only forwarded-identity client:

```yaml
# infra/clusters/talos/apps/secrets/brass-secrets.sops.yaml (local SOPS, not in git)
BRASS_API_TOKENS: "openwebui:<OWUI_TOKEN>,cli:<CLI_TOKEN>"
```

```yaml
# infra/clusters/talos/apps/brass/configmap.yaml
BRASS_AUTH_ENABLED: "true"
BRASS_FORWARDED_IDENTITY_CLIENTS: "openwebui"   # only OWUI may assert X-OpenWebUI-User-*
```

The Open WebUI connection sends the token part as its OpenAI connection key
(`openwebui-secrets` → `openai-api-keys: "sk-litellm;<OWUI_TOKEN>"`; index 0 is
LiteLLM, index 1 is Brass). Do not reuse `sk-litellm` as a Brass token.
Tokens/clients configured while `BRASS_AUTH_ENABLED=false` fail startup (and a
warning is logged when auth is disabled).

## Core registry store (Phase 5 / A2.1)

`REGISTRY_BACKEND` selects the registry/config source: `yaml` (default;
image-baked files under `config/` plus env) or `postgres` (agents, workflows,
MCP servers, skills, sandbox profiles, security/approval policy, local prompts,
model aliases, routing settings and sandbox global settings in PostgreSQL; rows
are seeded once from current YAML/env and versioned/audited). `postgres`
requires `DATABASE_URL`; YAML mode stays available for local dev/tests. See
[admin-registry-store](plans/admin-registry-store.md) and
[admin-extended-config-store](plans/admin-extended-config-store.md).

### Calling Brass from a direct client

```bash
# non-stream
curl -s https://brass.lan.otakeessen.com/v1/chat/completions \
  -H "Authorization: Bearer <CLI_TOKEN>" \
  -H 'Content-Type: application/json' \
  -d '{"model":"brass","messages":[{"role":"user","content":"hi"}]}'

# SSE: same headers on the POST
curl -N -s https://brass.lan.otakeessen.com/v1/chat/completions \
  -H "Authorization: Bearer <CLI_TOKEN>" \
  -H 'Content-Type: application/json' \
  -d '{"model":"brass","stream":true,"messages":[{"role":"user","content":"hi"}]}'

# models visible to this client
curl -s https://brass.lan.otakeessen.com/v1/models \
  -H "Authorization: Bearer <CLI_TOKEN>"
```

`model: "brass"` runs the router; pinning an agent id forces that agent
(explicit selection) if the client is authorized for it.

### Scope a direct client's permissions

Policy lives in `config/security.yaml` (allow-list, default deny). Rules layer
`authenticated → service → role → user`: a later rule's allow-list overrides
earlier ones (`[]` explicitly denies), and deny lists accumulate. The client id
from the token entry (`cli`) is the service subject:

```yaml
services:
  cli:
    agents: ["general_assistant"]
    tools:
      - "ragatool:*"
      - "pullini:get_page"
      - "pullini:list_pages"
```

`approval_required` patterns (shipped policy marks `pullini:*delete*` and
`ragatool:*delete*`) still deny by default. Direct calls are audited as
`service:cli` in the `brass.audit` log (never raw arguments/tokens).

### User identity from external clients

A bearer-only client is a **service principal**, not a user: it cannot assert
`X-OpenWebUI-User-*` unless its client id is added to
`BRASS_FORWARDED_IDENTITY_CLIENTS`. To get per-user authorization from an
external client:

1. **Trusted gateway (works with current code):** the client authenticates to a
   gateway (OIDC/JWT); the gateway validates the user, injects
   `X-OpenWebUI-User-*`, and calls Brass with a dedicated trusted token client
   id (e.g. `gateway`) listed in `BRASS_FORWARDED_IDENTITY_CLIENTS`. The client
   never holds the Brass token.
2. **JWT/OIDC in Brass (future enhancement):** Brass validates user JWTs
   directly and builds `UserContext` from claims.

Harden the direct path by stripping client-supplied `X-OpenWebUI-*` headers at
the LAN ingress (Traefik middleware) and adding a Cilium network policy that
limits Brass ingress to Open WebUI pods / Traefik. Never reuse the `openwebui`
token in a direct client, or that client could claim a user identity.

## Control-plane admin auth (Phase 5 / A1)

Admin/CLI control-plane credentials are separate from request API tokens and
from Open WebUI forwarded user headers. Configure them in a Secret as
`BRASS_ADMIN_TOKENS="principal_id:role:token,..."` with role `viewer`,
`operator`, or `admin` (hierarchical). Leave unset/empty to fail closed: admin
routes reject all requests. Repeat the same `principal_id`/`role` with a second
token to rotate without downtime. See
[admin-control-plane-rbac](plans/admin-control-plane-rbac.md).

## Admin API read endpoints (Phase 5 / A3)

All read endpoints require at least the `viewer` admin role
(`Authorization: Bearer <admin-token>`) and read directly from the PostgreSQL
registry store (`REGISTRY_BACKEND=postgres`, returning `503`
`{"error":"registry_store_unavailable"}` in `yaml` mode except for status):

- `GET /api/agents`, `GET /api/agents/{id}`
- `GET /api/workflows`, `GET /api/workflows/{id}`
- `GET /api/mcp`, `GET /api/mcp/{id}`
- `GET /api/skills`, `GET /api/skills/{id}`
- `GET /api/sandbox-profiles`, `GET /api/sandbox-profiles/{id}`
- `GET /api/prompts`, `GET /api/prompts/{id}`,
  `GET /api/model-aliases`, `GET /api/model-aliases/{id}`
- `GET /api/registries` — per-kind `total` / `enabled` counts across all
  `RegistryKind` values
- `GET /api/registries/{kind}` — stored records for any core or extended
  `RegistryKind` (404 on unknown kind)
- `GET /api/status` — service version, `registry_backend`, store/load status,
  sanitized `last_reload_error`, and per-kind `counts` (works in both `postgres`
  and `yaml` modes)

List endpoints include disabled records by default and accept `?enabled=true|false`.
For `mcp` and `sandbox_profile`, `env` map values are redacted to `"***"` for
`viewer` and `operator` callers while `admin` callers receive the stored map.
See [admin-api-read](plans/admin-api-read.md).

## Admin API write endpoints (Phase 5 / A4)

All write endpoints are JSON-only (no multipart/file/code upload, no YAML or
direct DB writes) and require the PostgreSQL registry store
(`REGISTRY_BACKEND=postgres`); in `yaml` mode or when the store is unavailable
they return `503` `{"error":"registry_store_unavailable"}`.

Roles (`Authorization: Bearer <admin-token>`):

- `admin` — create/edit/delete records and edit fixed config records.
- `operator` — `enable`/`disable` toggles and `POST /api/registry/reload`.
- `viewer` — read-only (A3 endpoints).

Core entity endpoints (list/detail reads are documented above):

- `POST /api/agents`, `PUT|DELETE /api/agents/{id}`,
  `POST /api/agents/{id}/enable|disable`
- `POST /api/workflows`, `PUT|DELETE /api/workflows/{id}`,
  `POST /api/workflows/{id}/enable|disable`
- `POST /api/mcp`, `PUT|DELETE /api/mcp/{id}`,
  `POST /api/mcp/{id}/enable|disable`
- `POST /api/skills`, `PUT|DELETE /api/skills/{id}`,
  `POST /api/skills/{id}/enable|disable`
- `POST /api/sandbox-profiles`, `PUT|DELETE /api/sandbox-profiles/{id}`,
  `POST /api/sandbox-profiles/{id}/enable|disable`
- `POST /api/registry/reload`

Extended config endpoints:

- `PUT /api/config/security-policy`
- `POST|PUT|DELETE /api/prompts`, `/api/prompts/{id}`,
  `POST /api/prompts/{id}/enable|disable`
- `POST|PUT|DELETE /api/model-aliases`, `/api/model-aliases/{id}`,
  `POST /api/model-aliases/{id}/enable|disable`
- `PUT /api/config/routing-settings`
- `PUT /api/config/sandbox-settings`

Conventions:

- Requests use the entity JSON spec shape. Create requires `id`; update takes
  `id` from the path and rejects a mismatched body `id` (`422`). Prompts and
  model aliases follow the same CRUD/toggle rules; fixed-id config records
  (`security_policy`, `routing_settings`, `sandbox_settings`, id `default`) are
  edited in place and cannot be created/deleted.
- The record `enabled` column is authoritative. Create defaults to `true` when
  `enabled` is omitted; PUT preserves the existing column when `enabled` is
  omitted and updates it only when explicitly supplied; enable/disable changes
  only the column. Sandbox profiles have no `enabled` field and are toggled via
  the record endpoints.
- Skill API writes use inline `body` (non-empty) and optional metadata `file`;
  no files are read from disk or uploaded.
- Responses: `201` for created records, `200` for updates/toggles/delete
  (`{"deleted": true}`) and reload (`{"reloaded": true}`). Records use the A3
  `RegistryRecordView` schema (role-aware `env` redaction below `admin`).

Validation and apply contract:

- Every write is validated against the full candidate record set (including
  disabled records): schema, cross-references, workflow graph/expressions, MCP
  transport rules, sandbox profile defaults/allowed secrets, and delete
  protection for referenced records and the default/last enabled profile.
  Validation failures return `422` `{"error":"validation_failed"}` with safe
  field-path/type details, change neither store nor live snapshot, and emit a
  denied `admin_action` audit event.
- Writes hold a cross-process PostgreSQL advisory write lock across validate →
  persist → reload. Create/update/toggle/delete are versioned and attributed to
  `admin:<principal_id>`; deletes write a tombstone history row.
- If persistence succeeds but live reload fails (detected via exceptions or
  `RegistryManager.last_error`), the API returns `409`
  `{"error":"reload_failed","detail":"...","persisted":true,"applied":false}`
  and keeps the last-good live snapshot. The persisted record remains
  authoritative for the next successful reload. `/api/registry/reload` also
  returns `409` on failure with `persisted: false`.
- Other error codes: `404` `not_found`, `409` `conflict`, `422`
  `validation_failed`, `503` `registry_store_unavailable`, `500`
  `internal_error` (generic); auth/RBAC keep the 401/403 shapes. `admin_action`
  audit events record actor/role/resource/method/path and a sanitized reason,
  never request bodies, tokens or secrets.

## brassctl CLI (Phase 5 / A5)

`brassctl` (and the `brass` alias) is a thin Python console script over the
Admin API with offline Pydantic/reference validation. Install the repo (and
optional OS keyring support):

```bash
uv sync --extra brassctl
uv run brassctl --help
```

Configure endpoint + credentials once:

```bash
brassctl config set-endpoint https://brass.lan.otakeessen.com
brassctl config login                # stores token in OS keyring / Secret Service
brassctl config show                 # prints endpoint + token source (redacted)
```

Credential resolution order: `BRASS_ADMIN_TOKEN` (or `--token-env NAME`) >
OS keyring (`keyring` package or `secret-tool`) > `0600` config-file fallback
at `$XDG_CONFIG_HOME/brassctl/config.toml` (or `~/.config/brassctl/config.toml`).
Tokens are never accepted as value flags or printed. For CI:

```bash
export BRASS_API_URL="https://brass.lan.otakeessen.com"
export BRASS_ADMIN_TOKEN="<operator-or-admin-token>"
brassctl status --output json
```

Common operations:

```bash
# reads (viewer)
brassctl agents list --output json
brassctl agents get general_assistant
brassctl registry list

# offline validation / upsert (admin)
brassctl agents validate -f my-agent.yaml --config-dir ./config
brassctl agents apply -f my-agent.yaml
brassctl prompts apply -f prompt.yaml
brassctl config security-policy get --output json > policy.json
brassctl config security-policy apply -f policy.json

# toggles/reload (operator), delete (admin)
brassctl agents disable my-agent
brassctl reload
brassctl agents delete my-agent --yes
```

Global flags: `--output table|json`, `--endpoint URL`, `--token-env NAME`,
`--insecure` (opt-in TLS verification off), `--timeout SECONDS`, `--version`.
Exit codes: `0` success; `1` input/offline validation or API domain failure
(`400`/`404`/`409`/`422`, including `409 reload_failed` flags); `2` auth/RBAC
(`401`/`403`); `3` transport/server failure (`503`/`5xx`/connection). Offline
`validate --config-dir DIR` checks cross-references/default-profile rules
against the YAML config snapshot without contacting a server; the API always
re-validates and remains the only writer. See
[brassctl](brassctl.md) for examples.
