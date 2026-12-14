---
created: 2026-12-11
type: plan
status: proposed
summary: Phase 4 — Knowledge and tools. Finish skill injection, add the MCP client and tool loop (tools/list + tools/call), serve RAG via MCP (ragatool /mcp), then resource authorization, source attribution and tool-execution auditing.
---

# Phase 4 — Knowledge and tools (implementation plan)

Goal: give agents real capabilities — tools and retrieval — without moving the
kernel: agents stay declarative cards, resources stay registered centrally, and
every tool call is authorized and traced.

Source of truth: [`../architecture.md`](../architecture.md) §6 (registries),
§7 (MCP/RAG), §11 (security/approval), §12 (events), §15 (roadmap). Decisions:
D-13 (identity), D-14 (SSE/event split), D-16 (streaming), D-25 (RAG via MCP),
D-28 (two-layer authorization), D-32 (Phase 4 before 3-B/3-C). Predecessor:
[`phase-2-registries.md`](phase-2-registries.md) (registry metadata + typed
resources, done).

## Status: why Phase 4 is next

- Phase 2 already loads MCP and Skill registries and resolves references
  (`ResourceBundle`), but there are **no live clients**.
- **Skills are loaded but not applied:** `GenericAgent` uses `bundle.prompt`
  only; `bundle.skills` never reaches the model.
- **MCP is metadata only:** no `mcp` dependency, no discovery, no `tools/call`.
- Phase 4 does not depend on 3-B/3-C (D-32); 3-C depends on this phase.

## Verified prerequisites

- **Model tool calling works:** `llama3.2-3b-cpp` via LiteLLM returns OpenAI
  `tool_calls` with `finish_reason: tool_calls`.
- **Real MCP servers (2026-12-11):**
  - **ragatool (RAG over HTTP):** in-cluster
    `http://ragatool-backend.ragatool.svc.cluster.local:8002/mcp`
    (8002 = streamable-http, 8001 = SSE, 8000 = REST). The LAN ingress
    `https://ragatool.lan.otakeessen.com/mcp` is **not reachable from Brass
    pods**. Auth is a ragatool API token (`ragt_...`) as
    `Authorization: Bearer`.
  - **pullini (artifact wiki):** a **local stdio MCP connector**, not a remote
    endpoint. Run the `pullini-mcp` package with
    `PULLINI_URL=https://wiki.otakeessen.com` and `PULLINI_TOKEN=<PAT>`; the PAT
    (`pln_...`) is created at `https://wiki.otakeessen.com/settings/tokens/`.
    Browsers hit the host through Cloudflare Access; the connector calls the REST
    API with the PAT, so no `/mcp` endpoint exists on the host. In-cluster, call
    the service directly (`http://pullini.pullini.svc.cluster.local`) with
    `Host: wiki.otakeessen.com` + `X-Forwarded-Proto: https` (Django
    `ALLOWED_HOSTS` / SSL redirect). The current connector has no extra-header
    option, so either add one to `pullini-mcp` or front it with a header-rewriting
    proxy.
- **Secrets (local SOPS):** the `brass-mcp` Secret in namespace `brass`
  (`infra/clusters/talos/apps/secrets/brass-mcp.sops.yaml`, gitignored, applied
  out of band). Keys: `RAGATOOL_MCP_TOKEN`, `PULLINI_MCP_TOKEN` (mapped to the
  connector's `PULLINI_TOKEN`). Never store values in `mcp.yaml`.
- **Embeddings/classifier infra is live** (not required here but available).

Open items: create/verify the correct tokens (`ragt_` for ragatool, `pln_` for
pullini); install `pullini-mcp` in the image vs. `uvx`; confirm discovery on
ragatool 8002 and the pullini stdio tool surface.

## Milestones

### 4.1 — Skill loading, on demand (implemented 2026-12-13)

- The system prompt carries only a compact `## Skills` catalog (id + one-line
  description), appended after the prompt-provider text; bodies are **not**
  injected eagerly.
- The agent calls a local `brass__load_skill` tool (schema `id` enum of the
  agent's skills) to pull a body into context on demand; the body arrives through
  the existing tool loop as a tool result.
- Local skill and MCP tools share one loop: `_has_tools` includes skills, both
  kinds get namespaced schemas, and skill-only agents still run the loop.
- Bodies are capped at 4k chars, a second load of the same skill returns
  "already loaded" (no duplicate context), and `skill_loaded`/`skill_load_failed`
  events are emitted.
- Eager injection was replaced by this progressive-disclosure design because the
  local model has a 4K context window (D-33).
- Tradeoff: skill-bearing agents always run one tool-enabled completion (skill
  schema + loop) even when no skill is needed; accepted to keep always-on prompt
  cost small on the 4K model.
- Test: catalog present and body absent; `load_skill` returns the body to the
  model; unknown id is an error; second load is idempotent; MCP + skill coexist;
  oversized body truncated; the streaming path loads skills too.

### 4.2 — MCP client + discovery (implemented 2026-12-11)

- `mcp` SDK `>=2,<3`; clients for streamable-http, SSE and stdio.
- `app/services/mcp.py`: token resolution, `McpTool`, tool discovery with a 30s
  timeout and SDK/transport failures normalised to `McpError`.
- stdio: spawn `command`/`args`, pass declared `env`, inject the token under
  `auth.env_name`; `pullini-mcp` is an optional `pullini` extra installed in the
  image.
- Remote: `Authorization: Bearer <token_env>`.
- Registry validation: remote needs `endpoint` and rejects `command`; stdio needs
  `command` and rejects `endpoint`; stdio with `token_env` needs `env_name`.
- Discovery script `scripts/mcp_discover.py` (copied into the image); keep both
  servers `enabled: false` until live discovery passes.
- Tests: fake stdio server end-to-end, `_to_tools` schema mapping, SSE dispatch,
  timeout and error wrapping.

### 4.3 — Tool loop (implemented 2026-12-11)

- Discovered tools are namespaced `server__tool`, sanitized to OpenAI's
  `[A-Za-z0-9_-]{1,64}` and de-duplicated, then sent as `tools` with
  `tool_choice="auto"`.
- `tools/call` results (or errors) are fed back to the model, bounded by
  `execution.max_iterations`. At the cap, one final no-tools call synthesizes an
  answer from the last tool result (`status: max_iterations`).
- Results are capped at 20k chars; non-text blocks become placeholders; MCP
  `is_error` results are prefixed `ERROR:`.
- Unknown tools and bad arguments (including dict-typed arguments) are returned
  to the model and emit `tool_execution_failed`.
- Tool discovery is cached per process; a broken server is skipped, not fatal.
- `tool_execution_started/completed/failed` lifecycle events go to logs/Langfuse.
- Streaming: the final answer streams token-by-token as it is generated; tool-call
  turns are buffered and executed, and nothing is emitted before the first
  successful upstream call (preserves the 502-before-first-frame behaviour). A
  stop frame and usage follow the final answer.
- The system prompt gets a dynamic `## Tools` section (servers + namespaced tool
  names) so the model knows it can call them.
- `general_assistant` and `infrastructure_expert` both reference `ragatool` +
  `pullini`. Both servers are enabled after in-cluster discovery.

### 4.4 — RAG via MCP + attribution (implemented 2026-12-14)

- Attach ragatool (RAG) and pullini (artifacts) to the relevant agents via
  `resources.mcp` (D-25; no separate RAG registry).
- Start read-only: ragatool exposes `query_collection`/`get_chunks_by_id`/wiki
  tools (no `search`/`fetch` names; verified against ragatool `tools.py`);
  pullini `list_artifacts`/`get_artifact`/`get_page`.
- Source attribution: `app/services/citations.py` normalizes ragatool
  (`query_collection`/`get_chunks_by_id`/wiki) and pullini
  (`get_artifact`/`list_artifacts`/`get_page`/`list_pages`) results into
  `Citation` records; the MCP result carries them without truncating before
  parsing.
- Tool results reach the model with a compact `[Sources]` block (`[S1] …`),
  the system prompt asks for inline `[S1]` citations, and the final answer gets
  a deterministic `Sources:` footer.
- `GenericAgent` dedupes/numbers citations (`agent.citations`), returns them in
  the result (non-stream and stream via runtime), the graph stores them in
  `OrchestrationState.citations`, Langfuse request/agent metadata carries them,
  and the non-stream response exposes them under `brass.citations` (SSE stays
  the pure OpenAI envelope per D-14).
- Context safety: per-result citations are capped at 10 and total run citations
  at 12; the footer is best-effort on streaming timeout and omitted/without
  leading blanks for empty answers.

### 4.5 — Authorization + auditing (implemented 2026-12-14)

- Request auth (`app/security/auth.py`): `BRASS_AUTH_ENABLED` validates a shared
  bearer (`BRASS_API_TOKEN`) or per-client tokens (`BRASS_API_TOKENS` =
  `client_id:token,...`); `BRASS_FORWARDED_IDENTITY_CLIENTS` lists the token
  client ids (e.g. `openwebui`) allowed to assert `X-OpenWebUI-User-*` into a
  `UserContext` — other tokens cannot spoof identity. Tokens/clients configured
  while auth is disabled fail startup, and startup logs a warning when auth is
  disabled. `/health` stays public; `/v1/*` requires a bearer and returns
  OpenAI-style `401`/`403` before SSE starts.
- Authorization (`app/security/policy.py`, `config/security.yaml`, D-28):
  allow-list policy with glob patterns for agents and `server:tool`; rules layer
  `authenticated → service → role → user` with allow-list overrides (`[]`
  denies) and accumulated deny overrides; default deny. The shipped policy allows
  only the current read/write tool surface and marks `*delete*` tools for
  approval. Routing only considers authorized agents; explicit unauthorized
  agents return `403`; tool discovery hides unauthorized tools and execution
  re-checks before invoking MCP, including the local `brass:load_skill` tool.
- Conversation safety: checkpoint/Langfuse thread keys are actor-scoped
  (`actor:conversation_id`) and `UserContext` travels in graph config, not in
  checkpointed state.
- Auditing (`app/services/audit.py`): one structured `brass.audit` record per
  tool-call attempt (actor, auth method, request/conversation, server, tool,
  `args_digest`, outcome, latency, error type/reason); raw arguments, tokens,
  raw MCP exceptions, and unbounded model/approver text are never logged
  (identifiers/reasons are sanitized and truncated). Auth failures and agent
  authorization denials are audited too.
- Approval seam (`app/security/approval.py`): policy `approval_required` tools
  are denied by default; an injectable `Approver` can allow them (seam for the
  later 3-C `approval` node), and the approval policy is evaluated even when
  auth enforcement is disabled. Homelab secret/ingress/network-policy wiring
  (including stripping client-supplied identity headers at ingress) and image
  bump remain the deployment step.

### 4.6 — Verification

- Unit: skill injection, MCP discovery/failure, tool-loop iteration cap, authz
  deny/allow, audit fields.
- Integration: mock MCP server end-to-end; ragatool once auth is available.
- Keep: `uv run pytest -q && uv run ruff check . && uv run mypy app`.

## Acceptance — definition of done

- [x] Skill bodies reach the model on demand for cards that reference them.
- [x] Agents can discover tools from an enabled MCP server and call them.
- [x] The tool loop respects `max_iterations`, timeouts, and the SSE envelope,
      streaming the final answer token-by-token.
- [x] ragatool is reachable via MCP and RAG results carry source attribution.
- [x] Tool calls are authorized and audited (no secret leakage).
- [x] Lint, types, tests green.

## Risks & mitigations

- **No real server / auth** → resolved: ragatool/pullini verified in-cluster;
  tokens come from the `brass-mcp` Secret.
- **Tool-calling reliability** → model supports tools, but validate multi-step
  loops and cap iterations; degrade to plain chat on tool errors.
- **Buffered tool turns** → model deliberation before a tool call delays the first
  content frame; a long loop could approach proxy timeouts. Tool-call turns stay
  buffered (no raw tool payloads on the SSE channel); the final answer streams
  token-by-token.
- **Session per call** → each `tools/call` opens a new MCP session (stdio spawns
  `pullini-mcp` per call). Acceptable for MVP; persistent sessions later.
- **Startup is fail-closed** → disabling a server referenced by an agent card
  prevents startup. Edit the card or keep the server declared.
- **First-request discovery** → discovery is cached per process; the first tool
  request pays the discovery + stdio spawn.
- **Streaming status** → `max_iterations` is not surfaced in the streaming status
  (the runtime hardcodes `ok`); logs still show it.
- **Tool-call streaming** → buffer tool-call turns and their deltas; stream only
  assistant content tokens; never leak raw tool payloads to the SSE client (D-14).
- **Tool-turn preamble** → content the model emits before calling a tool has
  already reached the SSE client (only tool payloads are withheld). The prompt
  asks for no narration; buffering would trade away token-by-token final answers.
- **Skill-loading cost** → skill-bearing agents always make one tool-enabled
  completion (skill schema + loop) even when no skill is needed; accepted for
  progressive disclosure, revisit with preload/selection if latency shows.
- **Security** → least-privilege tool sets per agent, authz before execution,
  argument/result redaction in logs.
- **Scope creep into 3-C** → no multi-agent workflow composition here; keep the
  graph single-agent with an internal tool loop.
