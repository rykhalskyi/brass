---
created: 2026-12-13
type: plan
status: proposed
summary: Plan for a 30-minute external-team presentation on Brass Section — thesis, slide outline, time budget, two demo storyboards, risks and next steps.
---

# Brass Section — external presentation (plan)

Working plan for a 30-minute talk to an external technical team, with a short live
demo. Absorbs the seed outline in
[`../../raw/01-presentation.md`](../../raw/01-presentation.md); this page is the
living plan.

Grounding: [`../project-overview.md`](../project-overview.md),
[`../architecture.md`](../architecture.md),
[`../architecture-diagrams.md`](../architecture-diagrams.md) (target),
[`../as-built-architecture.md`](../as-built-architecture.md) (current code),
[`../../decisions.md`](../../decisions.md).

## Constraints

- **Audience:** external peer team (relationship TBD — evaluating reuse/contribution
  vs. mostly curious peers; this decides how much roadmap/lessons vs. demo).
- **Length:** 30 min — target ~25 min content + ~5 min Q&A.
- **Format:** slides + short live demo (one anchor demo, one stretch demo).
- **Reusable assets:** the as-built mermaid diagrams in
  `as-built-architecture.md` (slides 4 and 6); the rationale in `decisions.md` is
  the "why" source for slides.

## Thesis and core principle

One-liner: **Brass turns a pile of AI infrastructure modules into one orchestrated
system — specialists do the work, the platform owns the wiring.**

Core principle (refined): *"Capabilities stay decentralized and composable;
orchestration, identity, and configuration stay centralized."*

- Slide tagline: **"Specialize the work, centralize the wiring."**
- Metaphor (opener, use sparingly): a brass section — many instruments, one
  conductor. Conductor = router/orchestrator; instruments = specialist agents.

Refinement vs. the original "agents specialize, resources are shared, orchestration
stays centralized": name *what* is centralized (control plane: orchestration,
identity, configuration) so the talk reads as a control-plane/data-plane split and
sets up the per-request authorization story (D-13, D-28).

## Narrative arc

Problem → idea/principle → architecture → capabilities → dataflow → knowledge/tools →
state/observability → demo → status/lessons → takeaway.

The deck is built **backward from the demo**: the demo is the payoff; every earlier
slide earns the concepts the demo shows.

## Slide outline + time budget

| # | Slide | Min |
|---|---|---|
| 1 | Title + one-liner + metaphor | — |
| 2 | The problem: a pile of parts | 4 (2–3) |
| 3 | What it should be + core principle | |
| 4 | Architecture at a glance (structural diagram) | 3 |
| 5 | Building blocks: agents, workflows, registries, skills | 4 |
| 6 | Dataflow: hybrid sticky routing + LangGraph/SSE | 4 |
| 7 | Knowledge & tools: MCP, progressive-disclosure skills | 2 |
| 8 | State & observability: PostgreSQL + Langfuse | 2 |
| 9 | Demo (see storyboards below) | 6 |
| 10 | Status, roadmap, lessons | 3 |
| 11 | Takeaway + Q&A | 2 (+3 buffer) |

## Why it exists (slides 2–3)

**Slide 2 — "The problem: a pile of parts":** LLMs, embedding servers, RAG, tools,
prompts, skills are wired separately per project; every new use case adds glue and
config drift; one general model does everything with no specialist routing; knowledge
lives across domains/branches with no consistent collect/manage/transform path; no
single front door; no traceability, so prompt/model changes are guesswork.

**Slide 3 — "What it should be" + principle:** one system that integrates those
modules instead of replacing them; centralized entry points (OpenAI-compatible API +
Open WebUI); specialist agents bound to the right prompt/model/tools/knowledge;
per-domain knowledge that can be collected, managed, transformed; observable and
reproducible by default. Close with the refined core principle and tagline.

Speaker-note anchor: "In a homelab you end up with a working pile — llama.cpp here,
an embedding server there, a RAG index, tools, prompts copy-pasted into configs. It
works until the second use case, then every new case re-does the wiring and the front
door leaks internals. Brass is the integration and control layer, not another model."

## Demo storyboards

### Demo 1 — specialist agent with RAG + skills (anchor, low risk)

- **Setup:** one domain agent card with `resources.mcp` (retrieval) and
  `resources.skills`; a small, pre-warmed knowledge index for one narrow topic.
- **Flow:** ask in Open WebUI via the `brass` gateway model (D-24) → router selects
  the agent → agent loads its skill via `brass__load_skill` (D-33) → retrieval over
  MCP (D-25) → answer with citations → open the Langfuse trace.
- **Success criteria:** correct agent chosen, at least one visible citation, one trace
  showing prompt version + retrieval/tool spans.
- **Prep:** pre-seed 3–5 questions; warm the index; keep the domain narrow; confirm
  the card and refs validate before the talk.

### Demo 2 — multi-agent code/review/fix workflow (stretch, high risk)

- **Caveat to state out loud:** multi-agent workflows are deferred (D-32); present
  this as a *preview/prototype*, not shipped behavior.
- **Flow:** code → review → fix nodes on a tiny bounded task (a function with a
  seeded bug or one failing test).
- **Risks:** weak local code model, latency, 4K context, non-determinism.
- **Mitigations:** tiny deterministic task; low temperature; cap iterations; pin
  models; pre-run to warm caches; **recorded fallback** (screen capture or saved
  Langfuse trace) if live stalls. Show the graph + trace as proof even if the live
  output is imperfect.
- **Fallback ladder:** live → live with pre-computed inputs → recorded
  trace/screen capture → static graph + narration.

## Homelab constraint as a design strength

Say it, don't apologize for it: local-LLM limits (4K context, one GPU, llama.cpp)
*forced* good architecture — routing instead of one mega-model (D-20), a dedicated
embedding instance (D-17), a purpose-built decision model instead of a chat model
emitting JSON (D-19), and progressive-disclosure skills to fit the window (D-33).
Also note: homelab-first but containerized/k8s-ready — portable beyond the homelab.

## Lessons for slide 10 (credibility)

Use the decision log to show deliberate, evidence-gated scope: superseded decisions
(D-03→D-20, D-11→D-21, D-15→D-22) and deferral (D-32) demonstrate "complexity is
earned by eval evidence," not speculation. Status: Phase 1 implemented, 3-A done,
Phase 4 (knowledge/tools) current; routing hardening and multi-agent workflows
deferred.

## Risks / open questions

- External team relationship (reuse/contribution vs. curious) — shapes slide 10 weight.
- Is Demo 2 feasible by the talk date, or recorded-only?
- Demo environment readiness (k8s cluster, Open WebUI, Langfuse reachable)?
- Keep internal decision ids (D-xx) visible on slides or hide them?

## Next steps

1. Confirm audience relationship and Demo 2 feasibility (recorded vs. live).
2. Build/anchor Demo 1; storyboard Demo 2 with its fallback ladder.
3. Draft slides 4–6 against the existing diagrams.
4. Draft the status/lessons slide from D-20/D-22/D-30/D-32.
5. Write speaker notes per slide + a one-page handout.
6. Dry run and cut to 25 minutes.
