---
created: 2026-12-25
type: plan
status: in-progress
summary: Dynamic tool selection and a search_tools meta-tool — keep all MCP tools registered while sending only an embedding-selected subset (plus lazy expansion) to local model prompts.
---

# Dynamic tool selection + search_tools meta-tool

Target branch: current branch (`feat/capsule-output-logging`).

> **Status (2026-12-25):** code, tests and repo config implemented on this branch.
> Live deployment/prompt apply is pending the new Brass image roll; keep live
> `general_assistant` on the safe toolless config until then.
>
> **Follow-up (2026-12-25):** embedding tool selection was slow on Talos CPU and
> noisy for 3B models, so `general_assistant` now uses deterministic
> `mode: lexical` (no embedding calls), a compact full MCP tool catalog in the
> system prompt for tool-listing requests, and `meta_tool: false`. Embedding and
> hybrid modes remain opt-in.

Related: [`../workflows-and-sandboxes.md`](../workflows-and-sandboxes.md),
[`../architecture.md`](../architecture.md),
[`../specs/admin-control-plane.md`](../specs/admin-control-plane.md),
[`llamacpp-embedding-deployment.md`](llamacpp-embedding-deployment.md).

## Problem

`general_assistant` (and `infrastructure_expert`) have 36 MCP tools from
`ragatool` and `pullini`. With `tool_protocol: native`, llama.cpp's Llama 3.2
Jinja template renders every tool definition into the first user message with
`tojson(indent=4)`:

- 36 tools = **28,714 chars** of pretty-printed JSON; measured prompt =
  **6,025 tokens**
- CPU prefill is ~42–50 tok/s → **~120–165s** before a response; requests hit
  the 120s timeout while prefilling
- 9 tools ≈ ~1,300–1,500 prompt tokens (~30s cold); 6 tools ≈ ~1,000 tokens
- no tools = 100–300 prompt tokens, 4–9s responses
- llama.cpp reuses the prompt KV cache by LCP once a prefix is warm, so the
  cold first request is the worst case

The tools must remain usable, so removing them from the agent is not a fix.
The prompt is only huge because all 36 schemas are sent on every request.

## Goals

- Keep **all** configured/authorized MCP tools available to an agent.
- Send only the tools relevant to the current request to the model
  (embedding top-K selection, optional hybrid lexical boost).
- Add one tiny `brass__search_tools` meta-tool for on-demand discovery/fallback
  that **activates matching tools for the next model turn**.
- Make selection backwards-compatible: default `mode: off` preserves current
  behavior exactly for every agent/workflow.
- Keep auth, tool allowlists, approvals, audit, citations, streaming and
  text_json/native protocols unchanged.
- Make selection observable (events/audit metadata) and testable offline.

## Non-goals

- Changing the MCP servers or their tool schemas.
- Replacing llama.cpp or adding GPU/hardware changes.
- Cross-conversation tool memory or persistent vector store (in-memory cache is
  enough; Phase B pgvector can reuse the service later).
- Automatic prompt-cache warmup (follow-up optimization; can be layered on
  later if cold `top_k` selection is still too slow).

## Configuration shape

Add an opt-in nested config to `Execution` (existing cards default to `off`):

```python
class ToolSelection(BaseModel):
    mode: Literal["off", "embedding", "hybrid"] = "off"
    top_k: int = 6
    min_similarity: float = 0.0
    always_include: list[str] = Field(default_factory=list)  # server:tool globs
    meta_tool: bool = False
    meta_tool_k: int = 8


class Execution(BaseModel):
    ...
    tool_selection: ToolSelection = Field(default_factory=ToolSelection)
```

Example for `general_assistant` after rollout:

```yaml
resources:
  mcp:
    - ragatool
    - pullini
execution:
  max_iterations: 5
  timeout_seconds: 300
  citations: "off"
  tool_protocol: native
  tool_selection:
    mode: hybrid
    top_k: 6
    always_include: []
    meta_tool: true
    meta_tool_k: 8
```

Validation rules:

- `top_k >= 1`, `meta_tool_k >= 1`, `min_similarity` finite.
- `always_include` entries use the same `server:tool` glob syntax/validation as
  `resources.tools` (accept `sandbox:...` and `brass:...`; accept globs).
- `resources.tools` remains the hard authorization/visibility filter; dynamic
  selection only narrows the already-authorized catalog.
- Internal/skill/sandbox bindings stay active (or explicitly `always_include`);
  dynamic ranking primarily applies to MCP bindings. For agents with sandbox
  tools, keep sandbox tools always active so workflows are never broken.

## Design

### 1. `ToolSelector` service (`app/services/tool_selection.py`)

- Reuse `Embeddings` (`bge-m3`, `embedding-default`). Move/share cosine helper
  currently private in `app/orchestration/index.py` (e.g. `services/embeddings.py`
  or a small vector util).
- Tool document text to embed:
  ```
  server: <server_id>
  tool: <tool_name>
  description: <tool.description>
  arguments: <sorted property names / required names>
  ```
  Keep a stable signature key
  (`server:name:sha256(description + compact schema)`) so cached vectors are
  reused and invalidated when MCP discovery changes.
- `ToolSelector.select(query, bindings, top_k, min_similarity)`:
  - build/lazily cache vectors for missing signatures under an `asyncio.Lock`;
    embed in one `embed_documents` batch; cache per selector/process.
  - embed query with one `embed_query`.
  - pure embedding cosine for `mode: embedding`.
  - `hybrid`: cosine + normalized lexical overlap on lowercased query tokens
    against server/name/description tokens (snake_case split); boost server and
    name matches, cap the lexical term so it re-ranks without overriding a very
    strong semantic match.
  - deterministic tie-break by tool name.
  - filter by `min_similarity`, return top `top_k` bindings; union with
    `always_include` matches and always-active internal/sandbox bindings.
- `ToolSelector.search(query, bindings, k)` returns compact hits
  `{name, server, description, score}` using the same scoring, used by the
  meta-tool.
- Failure behavior: if embeddings are unavailable/times out, emit
  `tool_selection_failed` and fail open to the authorized catalog (tools still
  work; prompt may be large). In `hybrid`, lexical-only ranking may be used as
  a fallback before failing open.

### 2. `brass__search_tools` meta-tool

- Name: `brass__search_tools` (internal binding, server id `brass`).
- Tiny schema:
  ```json
  {
    "type": "object",
    "properties": {
      "query": {"type": "string", "description": "What you need to do"},
      "limit": {"type": "integer", "minimum": 1, "maximum": 12}
    },
    "required": ["query"]
  }
  ```
- When `execution.tool_selection.meta_tool: true`, always expose this binding
  alongside the initially selected tools. It is an opt-in internal capability
  (read-only discovery), not an MCP tool; validate/document it like the internal
  skill loader.
- Handler runs `ToolSelector.search` over the full authorized MCP catalog
  (excluding already active tools), returns a compact text list:
  ```
  ragatool__get_single_summary — Retrieves one summary by type from a collection
  pullini__get_page — Fetch one wiki page's source Markdown
  ```
  plus the machine-readable list of tool names to activate.
- Extend `McpToolResult` with an optional `activate_tools: tuple[str, ...] = ()`
  (or a dedicated internal result hook) so the agent loop can add matching
  bindings to the active set after the meta-tool call. The tool result text still
  flows back to the model normally.
- If no matches: return a plain "no matching tools" result; no activation.
- If the user asks "what MCP tools do you have", either keep the compact static
  list in the local prompt (current ~300 tokens) or use the meta-tool list; keep
  the static list for now so that question works without any tool call, and
  ensure the prompt says not to call tools just to list them.

### 3. Integrate with `GenericAgent` (`app/agents/generic.py`)

Current flow computes `bindings = _catalog()`, `schemas = _tool_schemas(bindings)`
once before the loop. Change to per-request active-set management:

1. `all_bindings = await self._catalog()` (authorized + allowlist-filtered, as
   today).
2. Split into:
   - always active: internal/skill bindings, sandbox bindings, bindings matching
     `always_include`,
   - selectable: MCP bindings.
3. If `tool_selection.mode != "off"`:
   - compute query from the last user message (stringified content; fallback to
     last message);
   - select top-K selectable bindings;
   - `active_bindings = always_active ∪ selected` (+ meta binding if enabled);
   - emit `tool_selection` event with candidate/selected names and scores.
4. `by_name` remains the full authorized catalog so approval/resume paths still
   resolve bindings; but only active tools are sent to the model and only active
   tools should normally be accepted (unknown tool path still reports errors).
5. Both `_astream_with_tools` and `_run_with_tools` must:
   - build `schemas` from the **current** active bindings each iteration;
   - refresh the system tool section when the active set changes (store base
     system prompt; replace/rebuild `_tool_system_section(active_bindings)` for
     the system message before each model call, for both `native` and
     `text_json`);
   - after a `brass__search_tools` result, add activated bindings to the active
     set (dedupe) and refresh the system message/schemas for the next turn;
   - keep `[]` active behavior falling back to plain chat when no tools.
6. Preserve prompt/resume cursors: store active tool names in the agent resume
   cursor so approvals/resume continue with the same active set (fall back to
   normal selection if names are missing on reload).
7. Hardening (small, optional but recommended):
   - detect repeated identical `(tool_name, canonical_args)` calls in one run and
     return a tool error instead of looping until `max_iterations`;
   - on llama.cpp `peg-native` parse errors, optionally retry once with a
     single-call reminder instead of returning 502.

### 4. Dependency injection (`factory.py`, `main.py`, `graph.py`)

- Add optional `tool_selector: ToolSelector | None = None` to `AgentFactory`
  and pass it into `GenericAgent`.
- `Embeddings` is currently created in `main.py` after `factory`/registry setup
  (routing gate). Provide a lazy provider/setter (e.g. factory takes
  `tool_selector_provider: Callable[[], ToolSelector | None]` or receives it
  after embeddings init) so both DB and YAML backends get the selector, and
  runtime routing-settings reloads can update it.
- If routing/embeddings is disabled or unavailable, `ToolSelector` is `None`;
  selection with `mode != off` fails open to the full catalog and emits an event.
- Clear tool vector cache alongside MCP tool cache on registry reload
  (`clear_tool_cache` / runtime reload hook) so changed MCP schemas are
  re-embedded.

### 5. Prompt and agent config updates

- Update `config/agents/general_assistant.yaml`:
  - restore `resources.mcp: [ragatool, pullini]`;
  - no broad `resources.tools` allowlist (selection now handles relevance);
  - `execution.tool_selection` as above; `timeout_seconds: 300`.
- Update `config/prompts/general_assistant.md` (local prompt, applied through
  `brassctl prompts apply` after image deploy):
  - remove "You have no tool access";
  - answer general knowledge directly; use Pullini/RAG tools only for stored
    artifacts/wiki/KB;
  - exactly one tool call per response; no semicolon-separated multi-calls;
  - if a needed tool is unavailable, call `brass__search_tools` with a short
    query, wait for activation, then call the tool;
  - keep compact static list for "what tools do you have" and say not to call
    tools just to list them.
- Optionally enable the same selection on `infrastructure_expert` after
  `general_assistant` verification; keep `github_smoke` unchanged.

### 6. Tests

New/updated tests:

- `tests/test_tool_selection.py`:
  - fake deterministic embeddings → top-K ordering, determinism, tie-break;
  - hybrid lexical boost;
  - `min_similarity`, `always_include` globs, internal/sandbox always active;
  - vector cache reuse and invalidation by signature;
  - embedding failure → `tool_selection_failed` + fail-open/lexical fallback.
- `tests/test_generic_tools.py`:
  - with selection enabled, the model request contains only selected tool
    schemas and the system prompt lists only active tool names;
  - `brass__search_tools` result activates tools for the next LLM turn, and a
    non-selected tool isn't callable before activation;
  - meta-tool disabled → not exposed; no MCP tools → plain path unchanged;
  - both native streaming and non-streaming, and `text_json` protocol;
  - `resources.tools` allowlist still filters before selection;
  - repeated identical tool-call guard if implemented.
- `tests/test_registry.py` / `tests/test_admin_write.py` / brassctl validation:
  - nested `execution.tool_selection` defaults, validation errors, JSON
    roundtrip through Admin API and YAML snapshot;
  - `brass__search_tools` allowlist/config validation if applicable.
- Manual/live eval after deploy (record prompt_tokens + wall time from logs):
  - "what is treasure island?" → selects ragatool suite, single call, answer;
  - "save this as an artifact" → selects pullini store/update tools;
  - "create a quiz for wiki page X" → selects pullini quiz/page tools;
  - "tell me what mcp tools do you have, don't call tools" → answers from
    static list / no tool call;
  - general chit-chat → direct answer, no tools;
  - verify `top_k` choices from `tool_selection` event logs.

## Implementation order

1. Add `ToolSelection` config model + validation + tests/serialization.
2. Add `ToolSelector` service + cosine/lexical helpers + unit tests.
3. Wire `tool_selector` through factory/main to `GenericAgent`.
4. Refactor `GenericAgent` active-binding/schema/system-prompt refresh for both
   streaming and non-streaming; add `brass__search_tools` binding and activation.
5. Add lifecycle events/tracing (`tool_selection`, `tool_selection_failed`,
   `tool_search`), cache invalidation, optional repeated-call guard.
6. Add config/prompt/docs updates and tests; run `uv run pytest`, ruff, mypy.
7. Deploy new Brass image (homelab pin first or same workflow as normal; keep
   `general_assistant` at safe `mcp: []`/v11 until the new image is live).
8. Apply prompt record and agent config via `brassctl prompts apply` /
   `brassctl agents apply`; restart/verify pod; run live eval and inspect
   prompt token counts/latency; then optionally enable for
   `infrastructure_expert`.

## Risks and mitigations

| Risk | Mitigation |
|---|---|
| Embedding selection misses the needed tool | Hybrid lexical boost, generous `top_k`, `always_include`, `brass__search_tools` expansion; log selected names and review live prompts |
| Embedding service down/slow | Fail open to full catalog, emit event; optional lexical fallback; embeddings call timeout |
| 3B model loops / calls search repeatedly | Single-call prompt, duplicate-call guard, `max_iterations`, return "already loaded" message |
| Cold prompt still slow (top_k tools) | Hybrid top_k 6 ≈ ~1k tokens (~25–30s cold; cached turns fast); increase timeout to 300; later add prompt-cache warmup or compact schema renderer |
| Meta-tool not followed well by 3B | Keep embedding pre-selection as primary path; meta-tool only fallback; evaluate live |
| Config added before image roll | Apply config only after new image is live; old image ignores unknown field → would use all tools |
| Cache stale after MCP change | Include schema/description hash in vector key; clear caches on registry reload |
| Approval/resume loses active tools | Persist active tool names in resume cursor and restore on resume |
