---
created: 2026-12-10
type: plan
status: in-progress
summary: Phase 3 — Intelligent routing. Umbrella plan for the whole roadmap phase: 3-A routing foundations (rules + in-memory embedding + stickiness, implemented), 3-B routing hardening (pgvector, Kev/Laya classifier, confidence/drift policy, calibration; eval-gated) and 3-C multi-agent workflows (feature-gated).
---

# Phase 3 — Intelligent Routing (Implementation Plan)

Goal: turn the walking-skeleton selector (`explicit → keyword → priority fallback`)
into a routing layer that stays correct as the agent set grows — cheap rules first,
semantic matching when needed, and multi-agent workflows only when a request
actually warrants them — without building the full hybrid ladder before the eval
justifies it.

Source of truth: [`../architecture.md`](../architecture.md) §5 (routing),
§8.1 (graph + hybrid sticky routing), §15 (roadmap). Decisions:
D-10 (workflow is the only routable unit), D-11/D-21 (two-gate, complexity gate
deferred), D-15/D-22 (routing knobs), D-17 (embeddings), D-18 (sticky state),
D-19 (Kev/Laya classifier), D-20 (Phase A/B split), D-24 (gateway vs. pinned
agent). Research:
[`../research/workflow-abstraction.md`](../research/workflow-abstraction.md),
[`../research/agent-interface-and-single-agent-workflow.md`](../research/agent-interface-and-single-agent-workflow.md).

## Relationship to existing plans

- [`hybrid-sticky-routing.md`](hybrid-sticky-routing.md) is the **detailed routing
  ladder** spec (D-20/D-21/D-22): step-level design for the embedding index, the
  classifier seam, stickiness and the eval harness (its "Phase A/B").
- **This document is the Phase 3 umbrella.** It covers the *whole* roadmap phase
  (including multi-agent workflows, which the routing plan leaves out), groups the
  work into **3-A / 3-B / 3-C**, and records sequencing and definition of done.
  Where the two overlap, `hybrid-sticky-routing.md` wins on implementation detail;
  this doc wins on scope and ordering. Do not duplicate step-level code here.
- Phase 1 M5 built Tier 0; Phase 2 (registries, typed resources, runtime) is done
  and is the substrate 3-B/3-C build on.

Roadmap Phase 3 items and where they land:

| Roadmap item (§15) | Track |
|---|---|
| Rule-based routing | 3-A |
| Explicit agent selection | 3-A (seam + D-24) |
| LLM-based intent classification | 3-B (Kev/Laya, D-19) |
| Confidence thresholds and fallback | 3-B (fallback exists in 3-A) |
| Multi-agent workflows | 3-C |

## Status audit (2026-12-10)

| Phase 3 item | Status | Where / gap |
|---|---|---|
| Tier 0 — explicit + keyword on latest user turn | **Done** | `app/orchestration/router.py` (`select_rules`); `tests/test_router.py` |
| Explicit-selection seam (`explicit_agent_id`) | **Done** | `app/orchestration/state.py`, `app/api/chat.py`; gateway vs. pinned agent is D-24 |
| Tier 1 — in-memory embedding nearest-card | **Implemented** | `app/orchestration/index.py`, `router.py`; gated by `ROUTING_ENABLED` (`app/config.py`) |
| Simple stickiness | **Implemented** | `Router.route(sticky=...)`, checkpointer; D-18 |
| `RoutingSettings` subset (`enabled`, `embedding_model`, `embedding_dim`, `sim_threshold`, `k`) | **Done** | `app/config.py` |
| Embeddings service over LiteLLM `/v1/embeddings` | **Done** | `app/services/embeddings.py`; D-17 |
| Eval harness + labelled cases | **Done** | `scripts/routing_eval.py`, `tests/eval/routing_cases.yaml`; 70 cases (67 scored, 15 holdout, 6 multi-turn, 6 collision); 61/67 overall = train 52/52, holdout 9/15; Tier-0 57/67, 2026-12-11 |
| pgvector Tier 1 | **Not started** | 3-B; hybrid plan Step B |
| Kev/Laya classifier (LLM intent classification) | **Not started** | 3-B; D-19 |
| Decision policy: `ABS_MIN`/`MARGIN`/`TTL_TURNS`/drift/sampling, hysteresis | **Not started** | 3-B; D-22 |
| Knob calibration from eval | **Not started** | 3-B |
| Multi-agent workflows + complexity gate | **Not started** | 3-C; D-21 defers the gate until these exist |

> 3-A is code-complete and covered by passing unit tests; verify the
> `hybrid-sticky-routing.md` Phase A DoD and tick it in that doc when confirmed.

## Scope

In (whole phase):
- Tiered routing ladder: rules → embedding similarity → (classifier when
  justified) → fallback, with stickiness and a cheap re-evaluation gate.
- Explicit agent selection that cannot be clobbered by the client (D-18/D-24).
- Confidence thresholds and degradation to a safe fallback.
- Multi-agent workflows as first-class routable units (D-10), selected two-gate so
  a simple request never wins a multi-agent workflow (D-11/D-21).

Out (later phases):
- Live tool/RAG execution and MCP client — **Phase 4**. (Routing is independent of
  it; 3-C is only *meaningful* once tools make agents actually do work.)
- Authn/authz, admin management, admin write path — **Phase 6** /
  [`../specs/admin-control-plane.md`](../specs/admin-control-plane.md).
- Prompt evals/scoring, conversation analytics — **Phase 5**.

## Design summary

### Routing ladder (architecture §8.1)

```
Tier 0  rules: explicit id → keyword on latest user turn
Tier 1  embedding similarity over workflow specs (in-memory now → pgvector in 3-B)
Tier 2  LLM/Kev-Laya classifier for the ambiguous tail        (3-B, D-19)
Tier 3  general assistant / clarify (safe fallback)
```

- Precedence is a ladder, not a cross-type score: `explicit > rule trigger >
  semantic match > general`.
- Multi-agent workflows require a complexity signal plus
  `confidence > ABS_MIN`, so single-agent wins by default (D-11, D-21).

### Sticky + cheap re-evaluation gate (3-B)

The classifier does not run every turn. A cheap gate decides whether to
re-evaluate (architecture §8.1):

1. Hard overrides (explicit/command) — switch, no classifier.
2. No current agent — run classifier.
3. Cheap gate (rules/embedding only): topic drift vs. centroid, `TTL_TURNS`
   exceeded, original confidence low, last status `out_of_scope`/`failed`,
   periodic sampling — otherwise stay sticky.
4. Gate fired — classifier decides; switch only on hysteresis
   (`new.confidence > current.confidence + MARGIN` and `> ABS_MIN`).

### Multi-agent workflows (3-C)

Workflows are the only routable abstraction (D-10); single-node agent workflows
are the degenerate case. A multi-agent workflow is a `kind: workflow` card with a
**closed node vocabulary** — `agent | branch | parallel | approval | transform` —
compiled to a LangGraph subgraph. Design and the card schema live in
[`../research/workflow-abstraction.md`](../research/workflow-abstraction.md); this
phase makes them loadable, selectable and executable. See also architecture §8
(multi-agent workflow), §14 advanced orchestration.

```
START → route → resolve_dependencies → (run_agent | run_workflow) → aggregate → respond → END
```

- `run_agent` stays the single-agent path; `run_workflow` executes a compiled
  multi-node subgraph and accumulates `agent_results` for aggregation/synthesis.
- Selection stays two-gate: a cheap task-shape gate routes simple requests to
  agent-derived workflows and only complex/cross-domain requests to multi-agent
  workflows (D-21, once 3-C exists).
- Config lives under `config/workflows/`; load → validate (schema, refs exist,
  graph acyclic/reachable, resources registered) → compile → atomic swap, fail
  closed and keep last-good on error. Fresh checkpoint per `config_version`.

## Sequencing

- **3-A is done now.**
- **3-B and 3-C are gated** and should not be built ahead of evidence:
  - 3-B triggers when the eval shows misroutes Tier 0/1 cannot fix, or confusable
    specialists appear.
  - 3-C triggers when there are real cross-domain tasks that benefit from multiple
    agents, and it needs the tool loop (Phase 4) to be worth much.
- **Open question (not yet decided):** whether to run **Phase 4 (live MCP/tools)**
  before **3-B/3-C**. The routing ladder is independent of tools, but agents are
  prompt-only today, so tools deliver user value sooner and make routing evals
  outcome-based. If adopted, record a decision and update the §15 roadmap; until
  then the roadmap order stands (Phase 3 → Phase 4).

## Milestones

### Phase 3-A — Routing foundations (now, implemented)

Detailed steps: [`hybrid-sticky-routing.md`](hybrid-sticky-routing.md) "Phase A".

- **A1** `RoutingSettings` subset + `ROUTING_*` env prefix.
- **A2** `Embeddings` service (prefix handling, dimension validation, fail-closed).
- **A3** In-memory card index behind the `EmbeddingIndex` protocol.
- **A4** `Router` with `RoutingDecision`: Tier 0 (explicit → keyword on latest
  turn), Tier 1 (in-memory nearest-card above `SIM_THRESHOLD`), fallback, and
  simple stickiness. `router=None` keeps the legacy Tier-0 path.
- **A5** State + graph wiring: `explicit_agent_id` seam; `build_graph(router=...)`;
  lifespan builds the index when `routing.enabled`, degrades to Tier 0 on failure.
- **A6** Eval harness: `tests/eval/routing_cases.yaml` + `scripts/routing_eval.py`;
  record accuracy as the 3-B trigger.
- **A7** Tests: config, embeddings, router tiers, graph explicit/sticky.

### Phase 3-B — Routing hardening (eval-gated)

Detailed steps: [`hybrid-sticky-routing.md`](hybrid-sticky-routing.md) "Phase B".

- **B1 — pgvector Tier 1.** `routing_embeddings` (`workflow_id`, `embedding
  vector(<dim>)`, HNSW `vector_cosine_ops`) behind the same `EmbeddingIndex`
  protocol; idempotent `setup()` at startup; `top_k` via `1 - (embedding <=> $1)`;
  direct `-rw` CNPG service (not PgBouncer). No caller changes.
- **B2 — Classifier tier (D-19).** `app/services/classifier.py` calling Kev/Laya
  via direct llama.cpp `POST /v1/systemone` (structured choice → confidence);
  validate the id against candidates; timeout/parse failure → `None` (stay
  sticky). A LiteLLM chat classifier can sit behind the same protocol.
- **B3 — Decision policy.** Centroid + drift gate, `TTL_TURNS`, low-confidence and
  `last_status` triggers, periodic sampling, hysteresis (`MARGIN`); persist
  centroid and `turns_since_route` in the checkpointer.
- **B4 — Knobs + calibration.** Add `abs_min`, `margin`, `ttl_turns`,
  `sample_every`, `classifier_model` (D-22); calibrate from the eval and record
  measured values.

### Phase 3-C — Multi-agent workflows (feature-gated; needs Phase 4 tools)

- **C1 — Workflow registry + loader.** `config/workflows/*.yaml`, schema and
  validation (refs exist/enabled, acyclic/reachable, resources registered),
  compile to `{workflow_id: CompiledGraph}`, atomic swap + last-good on error,
  `config_version` hash on runs/checkpoints.
- **C2 — Composition.** Closed node kinds `agent | branch | parallel | approval |
  transform`; `run_workflow` node in the outer graph; `agent_results`
  accumulation; aggregation/synthesis step; streaming preserved (D-16).
- **C3 — Two-gate selection + complexity gate.** Task-shape gate routes simple
  requests to agent-derived workflows; multi-agent workflows need the complexity
  signal and `confidence > ABS_MIN` (D-21, D-11).
- **C4 — Human-in-the-loop.** `approval` node for sensitive/destructive steps
  (ties to §11; realized with Phase 4 tool execution).
- **C5 — Eval.** Multi-agent routing + workflow outcome eval (extends the routing
  harness); record accuracy.

## Test

- Unit: routing config/env; embeddings (prefix, dimension, fail-closed); router
  tiers (explicit, keyword-on-latest-turn, vector hit/miss, sticky, degraded);
  graph (`explicit_agent_id`, two-turn stickiness, `router=None` regression).
- 3-B: pgvector index parity with in-memory; classifier mapping/timeout/parse;
  gate + hysteresis decisions; calibrated knobs.
- 3-C: workflow schema validation (bad ref, cycle, unknown node kind); compiled
  subgraph execution; complexity-gate precedence; aggregation output.
- Keep: `uv run pytest -q && uv run ruff check . && uv run mypy app`.

## Acceptance — definition of done

Phase 3-A (verify + tick in `hybrid-sticky-routing.md`):
- [x] Tier 0 explicit/keyword routing unchanged for existing tests.
- [x] Keyword scoring uses the latest user turn only.
- [x] In-memory Tier 1 selects a specialist above `SIM_THRESHOLD`.
- [x] Sticky agent persists across turns; explicit/keyword/vector override it.
- [x] Embedding outage → Tier-0 fallback; service stays up.
- [x] Routing eval run and accuracy logged (23/26, 2026-12-09).
- [x] Lint, types, tests green.

Phase 3-B:
- [ ] pgvector Tier 1 replaces in-memory with no caller changes.
- [ ] Kev/Laya classifier resolves the ambiguous tail; failures degrade to
      sticky/fallback.
- [ ] Drift/TTL/low-confidence/last-status trigger re-evaluation; hysteresis
      prevents flapping.
- [ ] Knobs calibrated from the eval; values recorded.
- [ ] Lint, types, tests green.

Phase 3-C:
- [ ] Multi-agent workflow cards load, validate and fail closed.
- [ ] Compiled subgraphs execute in the outer graph; results aggregate/synthesize;
      streaming preserved.
- [ ] Complexity gate keeps simple requests on single-agent workflows.
- [ ] Approval node gates sensitive steps.
- [ ] Lint, types, tests green.

## Risks & mitigations

- **Over-building routing** → gate 3-B/3-C on eval evidence and agent count
  (D-20/D-21/D-22); A is already enough for a handful of agents.
- **Dimension mismatch** (alias points at another model) → validate at
  `Embeddings`, fail closed to Tier 0.
- **Classifier latency/cost** → runs only when the gate fires; timeout → stay
  sticky; prefer Kev/Laya over a chat model (D-19).
- **pgvector/HNSW availability** → CNPG ships pgvector; fall back to sequential
  scan if the index cannot be created.
- **Checkpointer overwrite** → the `explicit_agent_id` seam prevents clients from
  resetting the sticky agent (D-18).
- **Workflow config drift / bad schema** → validate + fail closed + last-good;
  refuse to resume a checkpoint across a changed state schema.
- **3-C before tools** → multi-agent workflows are thin until Phase 4 gives agents
  real capabilities; sequence accordingly.
