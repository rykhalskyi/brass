---
created: 2026-12-11
type: plan
status: proposed
summary: Post-Phase-4 deferred track (old 3-B/3-C) — routing hardening (pgvector on CNPG, Kev/Laya classifier, drift/hysteresis/TTL, calibration) and multi-agent workflows (workflow cards, composition, complexity gate, approval, eval), opened by evidence after Phase 4.
---

# Phase 4.5 — Routing hardening & multi-agent workflows (deferred 3-B/3-C)

This is the **post-Phase-4 deferred track** for the routing work that used to be
Phase 3-B/3-C. It was split out of Phase 3 by **D-32**: Phase 3 closed at 3-A
(rules + in-memory embeddings + simple stickiness), and Phase 4 (knowledge and
tools) now runs next.

Why defer:
- **3-C needs Phase 4.** Multi-agent workflows are a thin shell until agents have
  real tools and knowledge.
- **3-B benefits from being later.** It is evidence-gated (D-20/D-22): after
  Phase 4, evals become outcome-based and there may be more than two agents. With
  two near-binary agents, 3-A is enough; building the classifier/pgvector now is
  speculative.
- **No dependency from Phase 4 back to this track.**
- **Exception:** the observed vector-over-sticky flapping is a targeted bug-fix
  candidate if real multi-turn usage exposes it; it does not require the whole
  track.

Source of truth: [`../architecture.md`](../architecture.md) §8.1, §15; decisions
D-10, D-17, D-18, D-19, D-20, D-21, D-22, D-24, D-30, D-31, D-32. Step-level
routing detail: [`hybrid-sticky-routing.md`](hybrid-sticky-routing.md) "Phase B".

## Scope

In:
- pgvector Tier 1 on CNPG (the running image already ships `vector 0.8.6`).
- Kev/Laya classifier tier (`POST /v1/systemone`).
- Decision policy: centroid/drift, `TTL_TURNS`, low-confidence/last-status
  triggers, periodic sampling, hysteresis (`MARGIN`, `ABS_MIN`).
- Knob calibration from the eval.
- Multi-agent workflows as first-class routable units (D-10), selected two-gate
  (D-21), with a complexity gate and human approval.
- Multi-agent routing/outcome evals.

Out:
- Live tool/RAG execution — Phase 4 (prerequisite, not part of this track).
- Authn/authz, admin management — Phase 5.
- Prompt evals/scoring, conversation analytics — Phase 6.

## Design summary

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
compiled to a LangGraph subgraph. Design and card schema live in
[`../research/workflow-abstraction.md`](../research/workflow-abstraction.md).

```
START → route → resolve_dependencies → (run_agent | run_workflow) → aggregate → respond → END
```

- `run_agent` stays the single-agent path; `run_workflow` executes a compiled
  multi-node subgraph and accumulates `agent_results` for aggregation/synthesis.
- Selection stays two-gate: simple requests to agent-derived workflows, only
  complex/cross-domain requests to multi-agent workflows (D-21).
- Config lives under `config/workflows/`; load → validate (schema, refs exist,
  graph acyclic/reachable, resources registered) → compile → atomic swap, fail
  closed and keep last-good on error. Fresh checkpoint per `config_version`.

## Triggers to open this track

- **3-B:** real usage/evals show misroutes Tier 0/1 cannot fix, confusable
  specialists appear, or multi-turn flapping is observed.
- **3-C:** real cross-domain tasks exist and Phase 4 tools are working.
- Reassess after Phase 4; record the go/no-go.

## Milestones

### 3-B — Routing hardening

- **B1 — pgvector Tier 1.** `routing_embeddings` (`workflow_id`, `embedding
  vector(<dim>)`, HNSW `vector_cosine_ops`) behind the same `EmbeddingIndex`
  protocol; idempotent `setup()` at startup (`CREATE EXTENSION vector`); `top_k`
  via `1 - (embedding <=> $1)`; direct `-rw` CNPG service (not PgBouncer). No
  caller changes.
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

### 3-C — Multi-agent workflows (needs Phase 4 tools)

- **C1 — Workflow registry + loader.** `config/workflows/*.yaml`, schema and
  validation (refs exist/enabled, acyclic/reachable, resources registered),
  compile to `{workflow_id: CompiledGraph}`, atomic swap + last-good on error,
  `config_version` hash on runs/checkpoints.
- **C2 — Composition.** Closed node kinds `agent | branch | parallel | approval |
  transform`; `run_workflow` node in the outer graph; `agent_results`
  accumulation; aggregation/synthesis step; streaming preserved (D-16).
- **C3 — Two-gate selection + complexity gate.** Task-shape gate routes simple
  requests to agent-derived workflows; multi-agent workflows need the complexity
  signal and `confidence > ABS_MIN` (D-21).
- **C4 — Human-in-the-loop.** `approval` node for sensitive/destructive steps
  (ties to architecture §11; realized with Phase 4 tool execution).
- **C5 — Eval.** Multi-agent routing + workflow outcome eval (extends the routing
  harness); record accuracy.

## Test

- 3-B: pgvector index parity with in-memory; classifier mapping/timeout/parse;
  gate + hysteresis decisions; calibrated knobs.
- 3-C: workflow schema validation (bad ref, cycle, unknown node kind); compiled
  subgraph execution; complexity-gate precedence; aggregation output.
- Keep: `uv run pytest -q && uv run ruff check . && uv run mypy app`.

## Acceptance — definition of done

3-B:
- [ ] pgvector Tier 1 replaces in-memory with no caller changes.
- [ ] Kev/Laya classifier resolves the ambiguous tail; failures degrade to
      sticky/fallback.
- [ ] Drift/TTL/low-confidence/last-status trigger re-evaluation; hysteresis
      prevents flapping.
- [ ] Knobs calibrated from the eval; values recorded.
- [ ] Lint, types, tests green.

3-C:
- [ ] Multi-agent workflow cards load, validate and fail closed.
- [ ] Compiled subgraphs execute in the outer graph; results aggregate/synthesize;
      streaming preserved.
- [ ] Complexity gate keeps simple requests on single-agent workflows.
- [ ] Approval node gates sensitive steps.
- [ ] Lint, types, tests green.

## Risks & mitigations

- **Over-building routing** → open only on evidence (D-20/D-21/D-22/D-32).
- **Dimension mismatch** → validate at `Embeddings`, fail closed to Tier 0.
- **Classifier latency/cost** → runs only when the gate fires; timeout → stay
  sticky; prefer Kev/Laya over a chat model (D-19).
- **pgvector/HNSW availability** → CNPG ships `vector 0.8.6`; fall back to
  sequential scan if the index cannot be created.
- **Workflow config drift / bad schema** → validate + fail closed + last-good;
  refuse to resume a checkpoint across a changed state schema.
- **3-C before tools** → do not start C1-C5 until Phase 4 gives agents real
  capabilities.
