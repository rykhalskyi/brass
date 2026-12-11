---
created: 2026-12-10
type: plan
status: implemented
summary: Phase 3 — Routing foundations (3-A). Rules (explicit/keyword) → in-memory embedding Tier 1 → fallback, with simple stickiness and an eval harness. 3-B (hardening) and 3-C (multi-agent workflows) were split out to the post-Phase-4 deferred track (D-32).
---

# Phase 3 — Routing foundations (3-A)

Goal: turn the walking-skeleton selector (`explicit → keyword → priority fallback`)
into a routing layer that stays correct as the agent set grows — cheap rules first,
then semantic matching — without building the full hybrid ladder before the eval
justifies it.

> **Phase scope (D-32).** Phase 3 closed at **3-A**. Routing hardening (old 3-B:
> pgvector, Kev/Laya classifier, drift/hysteresis/TTL, calibration) and multi-agent
> workflows (old 3-C) were moved to the **post-Phase-4 deferred track**:
> [`phase-4-5-routing-hardening-workflows.md`](phase-4-5-routing-hardening-workflows.md).
> Phase 4 (knowledge and tools) runs next because tools deliver user value sooner
> and make routing evals outcome-based.

Source of truth: [`../architecture.md`](../architecture.md) §5 (routing),
§8.1 (graph + hybrid sticky routing), §15 (roadmap). Decisions:
D-10 (workflow is the only routable unit), D-16 (streaming), D-17 (embeddings),
D-18 (sticky state), D-20 (Phase A/B split), D-22 (routing knobs),
D-24 (gateway vs. pinned agent), D-29/D-31 (eval + keyword hardening),
D-32 (3-B/3-C deferred). Research:
[`../research/workflow-abstraction.md`](../research/workflow-abstraction.md),
[`../research/agent-interface-and-single-agent-workflow.md`](../research/agent-interface-and-single-agent-workflow.md).

## Relationship to existing plans

- [`hybrid-sticky-routing.md`](hybrid-sticky-routing.md) is the detailed routing
  ladder spec: Phase A (shipped here) and Phase B (deferred, D-32).
- [`phase-4-5-routing-hardening-workflows.md`](phase-4-5-routing-hardening-workflows.md)
  owns the deferred 3-B/3-C work: pgvector, classifier, decision policy,
  calibration, multi-agent workflows and their evals.
- Phase 1 M5 built Tier 0; Phase 2 (registries, typed resources, runtime) is done
  and is the substrate the deferred work builds on.

Roadmap Phase 3 items (as originally scoped):

| Roadmap item (§15) | Where it landed |
|---|---|
| Rule-based routing | **3-A — done** |
| Explicit agent selection | **3-A — done** (seam + D-24) |
| LLM-based intent classification | 3-B → deferred track (D-32) |
| Confidence thresholds and fallback | fallback in 3-A; policy deferred (3-B) |
| Multi-agent workflows | 3-C → deferred track (D-32) |

## Status audit

| Phase 3-A item | Status | Where |
|---|---|---|
| Tier 0 — explicit + keyword on latest user turn | **Done** | `app/orchestration/router.py` (`select_rules`); `tests/test_router.py` |
| Explicit-selection seam (`explicit_agent_id`) | **Done** | `app/orchestration/state.py`, `app/api/chat.py`; D-24 |
| Tier 1 — in-memory embedding nearest-card | **Implemented** | `app/orchestration/index.py`, `router.py`; gated by `ROUTING_ENABLED` |
| Simple stickiness | **Implemented** | `Router.route(sticky=...)`, checkpointer; D-18 |
| `RoutingSettings` subset | **Done** | `app/config.py` |
| Embeddings service over LiteLLM `/v1/embeddings` | **Done** | `app/services/embeddings.py`; D-17 |
| Eval harness + labelled cases | **Done** | `scripts/routing_eval.py`, `tests/eval/routing_cases.yaml`; 70 cases (67 scored, 15 holdout, 6 multi-turn, 6 collision); 61/67 live = train 52/52, holdout 9/15; Tier-0 57/67 |

## Scope

In (3-A, shipped):
- Tiered routing: rules → in-memory embedding similarity → fallback.
- Explicit agent selection that cannot be clobbered by the client (D-18/D-24).
- Simple per-conversation stickiness.
- Routing eval harness and regression tests.

Out (deferred, D-32):
- pgvector Tier 1, Kev/Laya classifier, drift/hysteresis/TTL/sampling, calibration
  — see [`phase-4-5-routing-hardening-workflows.md`](phase-4-5-routing-hardening-workflows.md).
- Multi-agent workflows and the complexity gate — same deferred plan.
- Live tool/RAG execution and MCP client — **Phase 4**
  ([`phase-4-knowledge-tools.md`](phase-4-knowledge-tools.md)).
- Authn/authz, admin management — **Phase 6** /
  [`../specs/admin-control-plane.md`](../specs/admin-control-plane.md).
- Prompt evals/scoring, conversation analytics — **Phase 5**.

## Design summary (as shipped)

```
Tier 0  rules: explicit id → keyword on latest user turn (whole-word, D-31)
Tier 1  in-memory embedding nearest-card above SIM_THRESHOLD
Tier 3  highest-priority fallback (general assistant)
```

- Precedence is a ladder: `explicit > rule trigger > semantic match > fallback`.
- `Router.route` already accepts `prior_confidence`/`turns`/`centroid`/`last_status`
  (ignored in 3-A) so the deferred 3-B is additive.
- Stickiness persists `agent_id`; explicit, keyword, or a vector hit can override it.
- Embedding outage or `ROUTING_ENABLED=false` degrades to Tier 0 and stays up.

## Sequencing

- **3-A: done** (2026-12-11; hardened by Ticket 1).
- **Next: Phase 4 — knowledge and tools** (D-32).
- **Deferred: 3-B/3-C** in the post-Phase-4 track. Triggers:
  - 3-B opens when real usage/evals show misroutes Tier 0/1 cannot fix, confusable
    specialists appear, or multi-turn flapping is observed.
  - 3-C opens when there are real cross-domain tasks and Phase 4 tools exist.
  - Keep the observed vector-over-sticky flapping as a targeted bug-fix exception.

## Milestones (3-A, shipped)

Detailed steps: [`hybrid-sticky-routing.md`](hybrid-sticky-routing.md) "Phase A".

- **A1** `RoutingSettings` subset + `ROUTING_*` env prefix.
- **A2** `Embeddings` service (prefix handling, dimension validation, fail-closed).
- **A3** In-memory card index behind the `EmbeddingIndex` protocol.
- **A4** `Router` with `RoutingDecision`: Tier 0, Tier 1, fallback, simple stickiness.
- **A5** State + graph wiring: `explicit_agent_id` seam; lifespan builds the index.
- **A6** Eval harness: `tests/eval/routing_cases.yaml` + `scripts/routing_eval.py`.
- **A7** Tests: config, embeddings, router tiers, graph explicit/sticky.

## Test

- Unit: routing config/env; embeddings (prefix, dimension, fail-closed); router
  tiers (explicit, keyword-on-latest-turn, whole-word/tie-break, vector hit/miss,
  sticky, degraded); graph (`explicit_agent_id`, two-turn stickiness, `router=None`).
- Eval: `uv run python scripts/routing_eval.py` (live embedder) and
  `--no-embeddings` (Tier-0 baseline).
- Keep: `uv run pytest -q && uv run ruff check . && uv run mypy app`.

## Acceptance — definition of done (3-A)

- [x] Tier 0 explicit/keyword routing unchanged for existing tests.
- [x] Keyword scoring uses the latest user turn only, whole-word (D-31).
- [x] In-memory Tier 1 selects a specialist above `SIM_THRESHOLD`.
- [x] Sticky agent persists across turns; explicit/keyword/vector override it.
- [x] Embedding outage → Tier-0 fallback; service stays up.
- [x] Routing eval run and accuracy logged (61/67 live, 2026-12-11).
- [x] Lint, types, tests green.

## Risks & mitigations (3-A)

- **Over-building routing** → 3-B/3-C deferred until evidence (D-20/D-22/D-32).
- **Dimension mismatch** (alias points at another model) → validate at
  `Embeddings`, fail closed to Tier 0.
- **Checkpointer overwrite** → the `explicit_agent_id` seam prevents clients from
  resetting the sticky agent (D-18).
- **Keyword collisions** → whole-word scoring + specialist tie-break (D-31) and
  collision regression cases.
