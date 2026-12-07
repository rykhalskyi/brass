---
created: 2026-12-07
type: plan
status: proposed
summary: Implement Phase-1 hybrid sticky routing — routing knobs, LiteLLM embeddings, pgvector card index, tiered router, LLM classifier and checkpointed stickiness.
---

# Hybrid sticky routing (M5 implementation plan)

Goal: replace the walking-skeleton router
(`explicit → keyword → priority fallback`) with the designed ladder
**rules → pgvector similarity → LLM classifier → fallback**, plus per-conversation
stickiness with a cheap drift gate and hysteresis.

This is milestone **M5** of [the Phase-1 plan](phase-1-core-orchestration.md).
Background: [agent interface & single-agent workflow](../research/agent-interface-and-single-agent-workflow.md),
[workflow abstraction](../research/workflow-abstraction.md), [architecture](../architecture.md)
§8; decisions D-03, D-10, D-11, D-15, D-16, D-17, D-18.

## Scope

In:
- `RoutingSettings` (`ROUTING_*`, D-15) with defaults K=5, SIM=0.35, ABS_MIN=0.5,
  MARGIN=0.1, TTL=6, plus embedding/classifier aliases.
- Embeddings service over LiteLLM (`/v1/embeddings`, `embedding-default`).
- pgvector `routing_embeddings` index built from agent cards at startup.
- LLM classifier for the ambiguous tail.
- Tiered `Router` with a sticky gate + hysteresis.
- Sticky/centroid state persisted by the existing LangGraph checkpointer
  (no separate conversation table in Phase 1; D-18).
- Unit + integration tests and a routing eval harness for calibration.

Out (later): registry hot-reload, `resolve_dependencies`/`respond` nodes,
multi-agent workflows, pgvector HNSW tuning, Langfuse dataset experiments.

## Prerequisites

- [llama.cpp embedding deployment](llamacpp-embedding-deployment.md) live and the
  LiteLLM alias `embedding-default` verified (1024-dim).
- pgvector enabled in the `brass` database (already in
  `apps/brass/database.yaml`; `CREATE EXTENSION vector`).
- M1–M4/M6/M7 already implemented (`app/` tree). The Brass Deployment itself
  (M9) is needed for E2E but not for unit tests.

## Design summary

- **Tier 0** — explicit `explicit_agent_id` always wins; keywords / intent
  categories produce a candidate.
- **Tier 1** — one embedding of the latest user turn → pgvector top-K; accept the
  best when `similarity ≥ SIM_THRESHOLD` and it beats the sticky agent by `MARGIN`
  with `confidence ≥ ABS_MIN`.
- **Tier 2** — LLM classifier over candidates, only when the cheap gate fired and
  Tier 1 was not confident.
- **Tier 3** — highest-priority fallback (or keep sticky).
- **Sticky gate** — re-evaluate only on cold start, hard override, drift, TTL,
  low prior confidence, last `out_of_scope`/`failed`, or periodic sampling;
  otherwise stay.
- **State** — `agent_id`, `route`, `centroid`, `turns_since_route` live in
  `OrchestratorState` and are checkpointed. A new `explicit_agent_id` input field
  prevents the client from clobbering the sticky `agent_id`.
- **Degradation** — if embeddings/pgvector are unavailable, fall back to today's
  Tier-0 behaviour; the service stays up.

## Step 1 — Routing settings

File: `app/config.py`.

```python
class RoutingSettings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_prefix="ROUTING_", extra="ignore")

    enabled: bool = False              # rollout gate; flip on after the embed step
    embedding_model: str = "embedding-default"
    embedding_dim: int = 1024
    classifier_model: str | None = None    # None -> Settings.default_model
    document_prefix: str = ""          # bge-m3 needs none; nomic/e5 need these
    query_prefix: str = ""

    k: int = 5                         # Tier 1 candidates
    sim_threshold: float = 0.35        # Tier 1 accept + drift gate
    abs_min: float = 0.5               # Tier 2 accept
    margin: float = 0.1                # hysteresis vs. sticky
    ttl_turns: int = 6                 # force re-evaluation
    sample_every: int = 6              # periodic classifier sampling (0 = off)
```

Add `routing: RoutingSettings = Field(default_factory=RoutingSettings)` to
`Settings`. Defaults are placeholders; calibrate in Step 11 and record the
calibrated values (D-15 says defaults are not copied).

Acceptance: `ROUTING_K=7 uv run python -c "from app.config import get_settings; print(get_settings().routing.k)"` prints `7`; test fixture clears the settings cache as today.

## Step 2 — Embeddings service

New file: `app/services/embeddings.py`.

```python
class EmbeddingDimensionError(RuntimeError): ...

class Embeddings:
    def __init__(self, client: AsyncOpenAI, settings: RoutingSettings) -> None: ...
    async def embed_documents(self, texts: Sequence[str]) -> list[list[float]]: ...
    async def embed_query(self, text: str) -> list[float]: ...
```

- Wrap `client.embeddings.create(model=settings.embedding_model, input=...)`.
- Apply `document_prefix` / `query_prefix` per call (empty for bge-m3).
- Batch document inputs (e.g. 32 at a time); one query call per turn is the
  latency budget.
- Validate `len(vector) == settings.embedding_dim`; raise
  `EmbeddingDimensionError` otherwise (fail fast on a wrong alias/model).
- Trace with a `generation` span (`model`, input length); never log vectors.

Acceptance: unit test with a mocked `AsyncOpenAI` asserts model, prefixes and
dimension validation.

## Step 3 — pgvector card index

New file: `app/persistence/vector_store.py`.

```python
@dataclass(frozen=True)
class VectorHit:
    workflow_id: str
    similarity: float

class VectorStore:
    @classmethod
    async def connect(cls, dsn: str, dim: int) -> "VectorStore": ...
    async def setup(self) -> None: ...
    async def upsert(self, items: Mapping[str, Sequence[float]]) -> None: ...
    async def top_k(self, embedding: Sequence[float], k: int) -> list[VectorHit]: ...
    async def prune(self, keep: Collection[str]) -> None: ...
    async def close(self) -> None: ...
```

DDL (dimension interpolated from `embedding_dim`):

```sql
CREATE EXTENSION IF NOT EXISTS vector;
CREATE TABLE IF NOT EXISTS routing_embeddings (
  workflow_id text PRIMARY KEY,
  embedding   vector(1024) NOT NULL,
  updated_at  timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS routing_embeddings_hnsw
  ON routing_embeddings USING hnsw (embedding vector_cosine_ops);
```

`top_k`:

```sql
SELECT workflow_id, 1 - (embedding <=> $1) AS similarity
FROM routing_embeddings
ORDER BY embedding <=> $1
LIMIT $2;
```

- Use `psycopg` (`AsyncConnection`/pool) on `Settings.database_url`, separate
  from the checkpointer pool (the CNPG direct `-rw` service; not PgBouncer).
- `setup()` is idempotent and called once at startup.
- `workflow_id` is `agent:<card.id>` (D-10 auto-lift), so the router can map a
  hit back to a card.
- No DSN / connection failure → caller gets `None` and disables Tier 1 (service
  stays up).

Acceptance: integration test (skipped unless `DATABASE_URL` is set) creates a
throwaway table/schema, upserts vectors, asserts ordering and cosine math.

## Step 4 — Build the index from cards

New file: `app/orchestration/index.py`.

```python
def activation_text(card: AgentCard) -> str:
    return "\n".join([
        card.name,
        card.activation.description,
        "keywords: " + ", ".join(card.activation.keywords),
        "intents: " + ", ".join(card.activation.intent_categories),
    ])

async def index_registry(
    registry: AgentRegistry,
    embeddings: Embeddings,
    store: VectorStore,
    settings: RoutingSettings,
) -> None:
    ...  # embed all activation_text -> upsert f"agent:{card.id}" -> prune
```

- Index only enabled cards (`registry.all()` already filters enabled).
- Upsert then `prune` so removed/disabled cards stop matching.
- Called in the lifespan after `store.setup()`; the reload path (future) calls
  the same function.

Acceptance: after startup, `SELECT count(*) FROM routing_embeddings` equals the
number of enabled cards; a top-k query for an infra phrase returns
`agent:infrastructure_expert` above `agent:general_assistant`.

## Step 5 — LLM classifier

New file: `app/services/classifier.py`.

```python
class Classification(BaseModel):
    agent_id: str
    confidence: float
    reason: str = ""

class Classifier:
    def __init__(self, client: AsyncOpenAI, model: str, timeout: float = 20.0) -> None: ...
    async def classify(
        self,
        messages: list[dict[str, Any]],
        candidates: list[AgentCard],
    ) -> Classification | None: ...
```

- System prompt: "You route a user request to exactly one specialist. Choose only
  from the provided agents. Return JSON `{agent_id, confidence, reason}`;
  confidence is 0–1. If none fit, use the fallback id with low confidence."
- Include each candidate's `id`, `name`, `description`, `keywords`,
  `intent_categories`; pass the recent user turns (not the whole transcript).
- Request `response_format={"type": "json_object"}` where supported; otherwise
  parse the first `{...}` block defensively.
- Validate that `agent_id` is in the candidate set; clamp `confidence` to [0,1].
- Any timeout/parse/invalid-id → return `None` (caller keeps sticky/fallback).
- Trace as a `generation` span.

Acceptance: mocked client returns valid/invalid JSON; invalid ids are rejected;
exceptions return `None` without raising.

## Step 6 — Tiered router

Rewrite `app/orchestration/router.py`. Keep a pure `select_rules(...)` for Tier 0
and tests.

```python
@dataclass(frozen=True)
class RoutingDecision:
    agent_id: str | None
    confidence: float
    reason: str          # explicit | keyword | vector | classifier | sticky | fallback
    tier: int            # 0..3
    switched: bool

class Router:
    def __init__(
        self,
        registry: AgentRegistry,
        embeddings: Embeddings | None,
        store: VectorStore | None,
        classifier: Classifier | None,
        settings: RoutingSettings,
    ) -> None: ...

    async def route(
        self,
        messages: list[dict[str, Any]],
        *,
        explicit: str | None,
        sticky: str | None,
        prior_confidence: float | None,
        turns_since_route: int,
        centroid: list[float] | None,
        last_status: str | None,
    ) -> tuple[RoutingDecision, dict[str, Any]]:
        ...  # returns (decision, {"centroid": ..., "turns_since_route": ...})
```

Helpers (pure, unit-testable):

```python
def gate_fires(*, sticky, turns_since_route, prior_confidence,
               last_status, drift_similarity, settings) -> tuple[bool, str]:
    if sticky is None:                          return True, "cold_start"
    if last_status in {"out_of_scope", "failed"}: return True, "last_status"
    if turns_since_route >= settings.ttl_turns: return True, "ttl"
    if prior_confidence is not None and prior_confidence < settings.abs_min:
        return True, "low_confidence"
    if drift_similarity is not None and drift_similarity < settings.sim_threshold:
        return True, "drift"
    if settings.sample_every and turns_since_route and turns_since_route % settings.sample_every == 0:
        return True, "sample"
    return False, "sticky"

def beats(candidate_id, candidate_conf, sticky_id, sticky_conf, settings) -> bool:
    if candidate_id == sticky_id: return True
    base = sticky_conf if sticky_id else 0.0
    return candidate_conf >= settings.abs_min and candidate_conf > base + settings.margin
```

Flow:

1. Explicit id in registry → `tier=0`, reason `explicit`, switch, no embedding.
2. Tier 0 rules (keyword / intent): if no sticky, select it. If sticky exists,
   treat as a candidate and require `beats(...)`; otherwise stay sticky.
3. Compute one query embedding. If `centroid` exists, `drift_similarity =
   cosine(query, centroid)`.
4. `should, why = gate_fires(...)`.
5. If not sticky and no rule hit → gate is effectively cold start → continue.
6. If `should`:
   - Tier 1: `top_k`; map `agent:<id>` → card; best hit accepted when
     `similarity ≥ sim_threshold` and `beats(...)`.
   - Tier 2: if Tier 1 was not accepted, call the classifier with the top-K ids
     plus the sticky id (if any); accept when `beats(...)`.
   - Tier 3: if still no candidate, choose the highest-priority card
     (`confidence=0.1`, reason `fallback`). If sticky exists and nothing beat it,
     keep sticky (reason `sticky`, `switched=False`).
7. If not `should`: keep sticky (`tier` from the prior reason is not required;
   use `reason="sticky"`, `switched=False`).

Centroid update (returned as a state update):

```python
def update_centroid(old, query, alpha=0.3):
    if old is None: return normalize(query)
    return normalize([(1 - alpha) * a + alpha * b for a, b in zip(old, query)])
```

`turns_since_route` resets to `0` on any switch, otherwise `+1`.

Acceptance: all branch tests below pass; `Router` with
`embeddings=store=classifier=None` reproduces the current Tier-0 behaviour.

## Step 7 — State + graph wiring

Files: `app/orchestration/state.py`, `app/orchestration/graph.py`.

Add to `OrchestratorState`:

```python
explicit_agent_id: str | None
centroid: list[float] | None
turns_since_route: int
```

`build_graph(registry, factory, checkpointer=None, router: Router | None = None)`.
Keep the graph shape `START → route → run_agent → END`.

`route_node`:

```python
async def route_node(state):
    messages = state.get("messages", [])
    if router is None:                       # legacy path (tests, degraded mode)
        card, decision = select_agent(
            messages, registry, explicit_agent_id=state.get("explicit_agent_id")
        )
        return {"route": decision, "agent_id": card.id if card else None}
    decision, update = await router.route(
        messages,
        explicit=state.get("explicit_agent_id"),
        sticky=state.get("agent_id"),
        prior_confidence=(state.get("route") or {}).get("confidence"),
        turns_since_route=state.get("turns_since_route", 0),
        centroid=state.get("centroid"),
        last_status=state.get("status"),
    )
    return {"route": asdict(decision), "agent_id": decision.agent_id, **update}
```

`run_agent_node` stays as-is (it already writes `status`, which the next turn's
gate reads from the checkpoint).

Note: `load_conversation` from §8 is satisfied by the checkpointer for Phase 1 —
sticky agent, `route` confidence, centroid and `turns_since_route` are loaded
from the thread state. A dedicated conversation table is deferred until
summaries/analytics are needed (D-18).

Acceptance: a second call on the same `thread_id` sees the prior `agent_id` and
`centroid` and can stay sticky.

## Step 8 — API input seam

File: `app/api/chat.py`.

- Replace `"agent_id": explicit` in the graph input with
  `"explicit_agent_id": explicit`.
- Do **not** send `agent_id` from the client: the resolver owns it, and sending
  `None` would overwrite the checkpointed sticky agent.
- Keep `conversation_id` → `thread_id` mapping unchanged.

Acceptance: explicit `model` still forces an agent; an ordinary follow-up keeps
the prior `agent_id` in checkpoint state.

## Step 9 — Lifespan wiring

File: `app/main.py`.

```python
async with make_checkpointer() as checkpointer:
    store = None
    router = None
    embeddings = None
    if settings.routing.enabled and settings.database_url:
        try:
            store = await VectorStore.connect(settings.database_url, settings.routing.embedding_dim)
            await store.setup()
            embeddings = Embeddings(client, settings.routing)
            await index_registry(registry, embeddings, store, settings.routing)
            classifier = Classifier(
                client,
                settings.routing.classifier_model or settings.default_model,
            )
            router = Router(registry, embeddings, store, classifier, settings.routing)
        except Exception:
            logger.exception("routing index unavailable; falling back to Tier 0")
            store, embeddings, router = None, None, None
    app.state.graph = build_graph(registry, app.state.factory, checkpointer, router=router)
    try:
        yield
    finally:
        if store:
            await store.close()
        await client.close()
        shutdown_tracing()
```

Acceptance: service starts with routing disabled, with routing enabled but no
DB, and with routing enabled + DB; only the last installs a `Router`.

## Step 10 — Tests

Unit (`pytest`, no external services):

- `tests/test_routing_config.py` — env prefix + defaults.
- `tests/test_embeddings.py` — mocked client; prefixes; dimension validation;
  `EmbeddingDimensionError`.
- `tests/test_classifier.py` — valid JSON, fenced JSON, invalid id, exception →
  `None`.
- `tests/test_router.py` — table-driven:
  - explicit → tier 0;
  - keyword, no sticky → selected;
  - vector hit above threshold → switch (tier 1);
  - vector hit below `SIM_THRESHOLD` + gate not fired → sticky;
  - drift (`similarity < SIM_THRESHOLD`) → classifier path;
  - TTL / low confidence / `failed` / sampling → gate fires;
  - hysteresis: candidate beats sticky by less than `MARGIN` → stay;
  - classifier `None` → stay sticky / fallback;
  - fully degraded (`Router(..., None, None, None)`) == current behaviour.
- `tests/test_graph.py` — update explicit test to `explicit_agent_id`; add a
  two-turn test asserting stickiness and `turns_since_route`, and a `router=None`
  regression test.

Integration (skip unless `DATABASE_URL` set, `pytest.mark.integration`):

- `tests/test_vector_store.py` — throwaway schema/table; upsert, `top_k`
  ordering, `prune`, cosine sanity.

Commands:

```bash
uv run pytest -q
uv run ruff check . && uv run ruff format --check .
uv run mypy app
```

## Step 11 — Routing eval + calibration

- Add `tests/eval/routing_cases.yaml`: ~30 labelled prompts
  (`infra` / `general` / `ambiguous`) including **confusable pairs** (e.g. Docker
  vs. Kubernetes vs. general Linux) and multi-turn follow-ups.
- Add `scripts/routing_eval.py`: builds the registry + index against the live
  embedding alias (port-forward in dev), runs `Router.route` per case, prints a
  confusion matrix and accuracy, and lists mismatches per tier.
- Calibrate `SIM_THRESHOLD`, `ABS_MIN`, `MARGIN` (and `K`) from the matrix; update
  the `RoutingSettings` defaults and record the measured values in this page's
  outcome. Do not tune per-card (D-15).

Acceptance: keyword infra prompts route to `infrastructure_expert` without the
classifier; ambiguous prompts reach the classifier; follow-ups stay sticky;
topic drift re-routes; accuracy logged.

## Acceptance (M5 definition of done)

- [ ] Tier 0 explicit/keyword routing unchanged for existing tests.
- [ ] Tier 1 pgvector match selects specialists; `SIM_THRESHOLD` respected.
- [ ] Tier 2 classifier handles ambiguous prompts; failures degrade to sticky/
      fallback.
- [ ] Sticky selection persists across turns; drift/TTL/low-confidence/last-status
      trigger re-evaluation; hysteresis prevents flapping.
- [ ] Embedding outage → Tier-0 fallback, service stays up.
- [ ] Routing eval run and knobs calibrated.
- [ ] Lint, types and tests green.

## Risks & mitigations

- **Dimension mismatch** (alias points at a different model) → validate at
  `Embeddings` and fail closed to Tier 0.
- **Duplicate state sources** → keep routing metadata only in the checkpoint;
  no conversation table in Phase 1 (D-18).
- **Checkpointer overwrite** → the `explicit_agent_id` seam (Step 8) prevents the
  client from resetting `agent_id`.
- **pgvector HNSW availability** → CNPG ships pgvector 0.8.1 (supports HNSW);
  fall back to sequential scan if the index cannot be created.
- **Classifier latency/cost** → only runs when the gate fires; timeout → stay
  sticky.
- **Registry reload** → out of scope; when added, rebuild the index and swap the
  `Router`'s registry (avoid closing over the registry at graph build time).
