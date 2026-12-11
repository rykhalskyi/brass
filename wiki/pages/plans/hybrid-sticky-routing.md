---
created: 2026-12-07
type: plan
status: implemented
summary: Phase-split routing plan — Phase A (rules + in-memory embedding nearest-card + simple stickiness) shipped 2026-12-11; Phase B (pgvector, Kev/Laya classifier, drift/hysteresis) moved to the post-Phase-4 deferred track (D-32).
---

# Hybrid sticky routing (M5 implementation plan)

Goal: replace the walking-skeleton router
(`explicit → keyword → priority fallback`) with just enough semantic routing to
stay correct as agents grow, **without** committing to the full hybrid ladder
before it earns its keep.

The plan is split into two phases (D-20):

- **Phase A — now (minimal, extensible).** Rules → in-memory embedding
  nearest-card → fallback, with simple stickiness and a routing eval harness.
  No pgvector, no classifier, no drift/hysteresis/TTL.
- **Phase B — deferred (eval-gated, D-32).** Scheduled in the post-Phase-4 track
  ([`phase-4-5-routing-hardening-workflows.md`](phase-4-5-routing-hardening-workflows.md)).
  Swap the index to pgvector, add a
  Kev/Laya classifier (D-19), and turn on drift/hysteresis/TTL/sampling with
  calibrated knobs (D-22).

Phase A defines the interfaces Phase B fills in, so B is additive: implement two
protocols, extend one method body, tune config — no API/state/graph churn.

Supersedes the earlier single-shot M5 plan: **D-20** (two-phase routing), **D-21**
(complexity gate deferred), **D-22** (start with `SIM_THRESHOLD`/`K` only). The
classifier tier, when built, uses Kev/Laya via `/v1/systemone` (**D-19**).
Background: [agent interface & single-agent workflow](../research/agent-interface-and-single-agent-workflow.md),
[workflow abstraction](../research/workflow-abstraction.md), [architecture](../architecture.md)
§8; decisions D-10, D-17, D-18, D-19, D-20, D-21, D-22.

## Why two phases

There are currently two agents (`general_assistant` fallback +
`infrastructure_expert`). For a near-binary choice, keyword + fallback already
does most of the work; the embedder adds robustness for phrasing that lacks
keywords. The pgvector index, LLM classifier, centroid drift, hysteresis, TTL and
five-knob calibration only pay off once there are many confusable specialists
(and multi-agent workflows). Building them now is speculative; the eval harness
tells us when Phase B is warranted.

---

# Phase A — minimal now

## Scope (in)

- `RoutingSettings` subset (`enabled`, `embedding_model`, `embedding_dim`,
  `sim_threshold`, `k`) with `ROUTING_*` env prefix.
- `Embeddings` service over LiteLLM `/v1/embeddings` (`embedding-default`).
- In-memory card index built from agent cards at startup.
- `Router` with `RoutingDecision`, implementing Tier 0 (explicit → keyword) and
  Tier 1 (in-memory embedding nearest-card), plus fallback.
- Simple stickiness persisted in the checkpointer.
- Routing eval harness + unit tests.

## Scope (out — Phase B)

- pgvector `routing_embeddings` / HNSW.
- LLM / Kev-Laya classifier tier.
- Centroid, drift gate, hysteresis (`MARGIN`), `TTL_TURNS`, periodic sampling.
- Knob calibration beyond `SIM_THRESHOLD`.

## Prerequisites

- [llama.cpp embedding deployment](llamacpp-embedding-deployment.md) live and the
  LiteLLM alias `embedding-default` verified (1024-dim). If unavailable, Phase A
  degrades to keyword + fallback and stays up.
- M1–M4/M6/M7 already implemented (`app/` tree).

## Design summary

- **Tier 0** — explicit `explicit_agent_id` always wins; keywords over the
  **latest user turn** (not the whole transcript) produce a candidate.
- **Tier 1** — embed the latest user turn, cosine against the in-memory card
  index, accept the top hit when `similarity ≥ SIM_THRESHOLD`.
- **Fallback** — highest-priority card.
- **Sticky (simple)** — persist `agent_id`; keep it unless an explicit id, a
  keyword hit, or a clearly-better embedding match overrides.
- **Degradation** — embedder or index unavailable → Tier 0 + fallback.

## Seams that make Phase B additive

| Seam | Phase A | Phase B fills in |
|---|---|---|
| `EmbeddingIndex` protocol (`build`/`upsert`/`top_k`) | in-memory impl | pgvector impl |
| `Classifier` protocol (`classify → confidence`) | absent (`None`) | Kev/Laya impl |
| `Router.route(...)` signature | accepts `sticky`/`prior_confidence`/`turns`/`centroid`/`last_status` (ignored) | uses them |
| `RoutingDecision(tier, reason, switched)` | used | same |
| `RoutingSettings` namespace | subset | add `ABS_MIN`/`MARGIN`/`TTL_TURNS`/sampling |

## Step A1 — Routing settings

File: `app/config.py`.

```python
class RoutingSettings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_prefix="ROUTING_", extra="ignore")

    enabled: bool = False  # rollout gate; flip on once the embedder is verified
    embedding_model: str = "embedding-default"
    embedding_dim: int = 1024
    document_prefix: str = ""  # bge-m3 needs none
    query_prefix: str = ""

    k: int = 3  # candidates to consider (top-1 accepted)
    sim_threshold: float = 0.35  # Tier-1 accept / fallthrough
```

Add `routing: RoutingSettings = Field(default_factory=RoutingSettings)` to
`Settings`. Phase B adds the remaining knobs (D-22).

Acceptance: `ROUTING_SIM_THRESHOLD=0.5 uv run python -c "from app.config import get_settings; print(get_settings().routing.sim_threshold)"` prints `0.5`.

## Step A2 — Embeddings service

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
- Batch document inputs (e.g. 32); one query call per turn is the latency budget.
- Validate `len(vector) == settings.embedding_dim`; raise
  `EmbeddingDimensionError` otherwise (fail fast on a wrong alias/model).
- Reused unchanged in Phase B.

Acceptance: unit test with a mocked `AsyncOpenAI` asserts model, prefixes and
dimension validation.

## Step A3 — In-memory card index

New file: `app/orchestration/index.py`.

```python
class EmbeddingIndex(Protocol):
    async def build(self, items: Mapping[str, Sequence[str]]) -> None: ...
    async def top_k(self, embedding: Sequence[float], k: int) -> list[tuple[str, float]]: ...


@dataclass(frozen=True)
class VectorHit:
    workflow_id: str
    similarity: float


class InMemoryIndex:
    # cosine against card embeddings; workflow_id == f"agent:{card.id}" (D-10)
    ...
```

- `activation_text(card)` = name + activation description + keywords + intents.
- Built once at startup from `registry.all()` (already enabled-only).
- No DB. Phase B swaps in a `VectorStore` implementing the same protocol.
- `workflow_id` is `agent:<card.id>` so a hit maps back to a card.

## Step A4 — Tiered router

Rewrite `app/orchestration/router.py`. Keep a pure `select_rules(...)` for Tier 0
and tests.

```python
@dataclass(frozen=True)
class RoutingDecision:
    agent_id: str | None
    confidence: float
    reason: str  # explicit | keyword | vector | sticky | fallback
    tier: int  # 0..1 (Phase B adds 2..3)
    switched: bool


class Router:
    def __init__(
        self,
        registry: AgentRegistry,
        embeddings: Embeddings | None,
        index: EmbeddingIndex | None,
        settings: RoutingSettings,
    ) -> None: ...

    async def route(
        self,
        messages: list[dict[str, Any]],
        *,
        explicit: str | None,
        sticky: str | None,
        prior_confidence: float | None = None,  # Phase B
        turns_since_route: int = 0,  # Phase B
        centroid: list[float] | None = None,  # Phase B
        last_status: str | None = None,  # Phase B
    ) -> tuple[RoutingDecision, dict[str, Any]]: ...
```

Flow:

1. Explicit id in registry → `tier=0`, reason `explicit`, switch.
2. Keyword hit on the latest user turn → candidate; switch if no sticky or the
   candidate differs (keyword is a strong trigger in Phase A). No embedding.
3. If embeddings/index available: embed the latest user turn, `top_k`; accept the
   best hit when `similarity ≥ sim_threshold` and it differs from sticky.
4. If nothing chose → keep sticky if any, else highest-priority fallback.

Accepted `prior_confidence`/`turns`/`centroid`/`last_status` are ignored in
Phase A but kept in the signature so Phase B is additive.

Acceptance: `Router` with `embeddings=index=None` reproduces the current Tier-0
behaviour; all branch tests pass.

## Step A5 — State + graph wiring

Files: `app/orchestration/state.py`, `app/orchestration/graph.py`,
`app/api/chat.py`, `app/main.py`.

- Add `explicit_agent_id: str | None` to `OrchestratorState` (replaces the client
  `agent_id` seam; D-18). Do **not** add centroid/turns yet.
- `build_graph(..., router: Router | None = None)`; `route_node` calls
  `router.route(...)` when present, else the legacy `select_agent`.
- `app/api/chat.py`: send `"explicit_agent_id": explicit`, not `"agent_id"`.
- Lifespan: when `settings.routing.enabled`, build `Embeddings` + `InMemoryIndex`,
  build it, and construct the `Router`; any failure logs and falls back to
  `router=None` (Tier 0). See Phase B lifespan sketch in git history.

Acceptance: service starts with routing disabled, with routing enabled but
embedder down (Tier 0), and with routing enabled + embedder up; a second call on
the same `thread_id` keeps the sticky agent.

## Step A6 — Eval harness

- `tests/eval/routing_cases.yaml` — ~30 labelled prompts (`infrastructure_expert`
  / `general_assistant` / ambiguous), including confusable pairs (Docker vs
  Kubernetes vs general Linux) and multi-turn follow-ups.
- `scripts/routing_eval.py` — builds the registry + index against the live
  embedding alias (port-forward in dev), runs `Router.route` per case, prints a
  confusion matrix / accuracy and per-tier mismatches.
- Record the result; this is the trigger for Phase B.

Acceptance: infra prompts route to `infrastructure_expert` without the embedder
when keywords match; keyword-less infra phrasing reaches Tier 1; follow-ups stay
sticky; accuracy logged.

## Step A7 — Tests

- `tests/test_routing_config.py` — env prefix + defaults.
- `tests/test_embeddings.py` — mocked client; prefixes; dimension validation.
- `tests/test_router.py` — explicit; keyword on latest turn only; vector hit above
  threshold; vector miss → sticky/fallback; degraded (`None, None`) == Tier 0.
- `tests/test_graph.py` — `explicit_agent_id` seam; two-turn stickiness;
  `router=None` regression.

Commands: `uv run pytest -q && uv run ruff check . && uv run ruff format --check . && uv run mypy app`.

## Acceptance (Phase A definition of done)

- [x] Tier 0 explicit/keyword routing unchanged for existing tests.
- [x] Keyword scoring uses the latest user turn (no transcript-wide false hits).
- [x] In-memory Tier 1 selects a specialist above `SIM_THRESHOLD`.
- [x] Sticky agent persists across turns; explicit/keyword/vector can override.
- [x] Embedding outage → Tier-0 fallback, service stays up.
- [x] Routing eval run and accuracy logged (Phase B trigger).
  - 2026-12-09, live `embedding-default`: **23/26 (88%)**, tier0=15/tier1=11 (baseline 19/26).
    `SIM_THRESHOLD=0.35` best; 0.40→81%, 0.45→73%. Residual misses are card-activation
    quality, not thresholdable.
  - 2026-12-11, Ticket 1 enlarged set (70 cases, 67 scored, 15 holdout, 6 multi-turn,
    6 collision): **61/67 (91%)** with live embeddings — train 52/52, holdout 9/15;
    Tier-0-only 57/67. Original residuals fixed; holdout misses are semantic infra
    coverage and vector-over-sticky flapping (Phase B trigger).
- [x] Lint, types and tests green.

---

# Phase B — later, eval-gated

Build only when the Phase A eval shows misroutes that Tier 0/1 cannot fix, or
when the agent count grows enough that confusable specialists appear.

## Scope (in)

- **pgvector index.** Implement `VectorStore` against `routing_embeddings`
  (`workflow_id`, `embedding vector(<dim>)`, HNSW `vector_cosine_ops`) behind the
  same `EmbeddingIndex` protocol. `setup()` idempotent at startup; `top_k` uses
  `1 - (embedding <=> $1)`. Direct `-rw` CNPG service (not PgBouncer).
- **Classifier tier (D-19).** New `app/services/classifier.py` calling Kev/Laya
  via direct llama.cpp `POST /v1/systemone` with a `choice` question whose
  criteria are the candidate agents; map `answers.<id>.{choice,confidence}` to a
  `Classification`. Validate the id against candidates; timeout/parse → `None`.
  LiteLLM chat classifier remains a fallback implementation behind the same
  protocol.
- **Sticky machinery.** Centroid, drift gate, hysteresis (`MARGIN`), `TTL_TURNS`,
  periodic sampling in `gate_fires`/`beats`; persist `centroid` and
  `turns_since_route` in the checkpointer.
- **Knobs + calibration.** Add `abs_min`, `margin`, `ttl_turns`, `sample_every`,
  `classifier_model` to `RoutingSettings` (D-22); calibrate from the eval and
  record measured values here.

## Acceptance (Phase B definition of done)

- [ ] pgvector Tier 1 replaces in-memory with no caller changes.
- [ ] Kev/Laya classifier resolves the ambiguous tail; failures degrade to sticky/
      fallback.
- [ ] Drift/TTL/low-confidence/last-status trigger re-evaluation; hysteresis
      prevents flapping.
- [ ] Knobs calibrated from the eval; values recorded.
- [ ] Lint, types and tests green.

## Risks & mitigations

- **Dimension mismatch** (alias points at a different model) → validate at
  `Embeddings` and fail closed to Tier 0.
- **Checkpointer overwrite** → the `explicit_agent_id` seam prevents the client
  from resetting `agent_id`.
- **pgvector HNSW availability** → CNPG ships pgvector 0.8.1; fall back to
  sequential scan if the index cannot be created.
- **Classifier latency/cost** → runs only when the gate fires; timeout → stay
  sticky; prefer Kev/Laya over a chat model (D-19).
- **Registry reload** → out of scope; when added, rebuild the index and swap the
  `Router`'s registry (avoid closing over the registry at graph build time).
