## [2026-11-27] init | Wiki created
## [2026-11-27] init | Docs integrated (agent interface §4.3, single-agent workflow §8.1, open decisions §18); wiki initialized
## [2026-11-27] update | Added architecture diagrams page (structural, interaction sequence, hybrid routing)
## [2026-11-27] research | Added Langfuse evals guide (trace evals, dataset experiments, metric matrix, CI gate)
## [2026-11-27] research | Added self-tuning skills research (runtime vs tuning loop, tuner roles, prior art, guardrails)
## [2026-11-27] research | Added agent registration and brassctl CLI pages
## [2026-11-27] research | Added serverless container agents page (Harbor + Knative/OpenFaaS + Cilium, sandbox, phased plan)
## [2026-12-01] research | Added workflow-abstraction research (auto-lift, closed node set, two-gate selection, Langfuse prompts+tracing in Phase 1) and decisions D-10..D-12
## [2026-12-01] plan | Added Phase 1 core orchestration implementation plan (scaffold, deploy, first agent, tests)
## [2026-12-06] update | Consolidated docs/brass-section.md into wiki/pages/architecture.md; reconciled with decisions D-10..D-16
## [2026-12-07] plan | Added ready-to-implement plans: llama.cpp embedding deployment and hybrid sticky routing (M5)
## [2026-12-08] update | Document llama.cpp aux models: embedding-default usage (in-cluster + LAN) and Laya/Kev decision models via /v1/systemone; mark embedding plan in-progress
## [2026-12-08] update | Split hybrid sticky routing (M5) into Phase A (rules + in-memory embedding nearest-card + simple stickiness) and eval-gated Phase B (pgvector + Kev/Laya classifier + drift/hysteresis); record D-19..D-22
## [2026-12-08] implementation | Implemented routing Phase A: RoutingSettings, Embeddings service, in-memory card index, tiered Router (explicit/keyword/vector/fallback), explicit_agent_id seam + lifespan wiring, eval harness (Tier-0 baseline 19/26; semantic misses are Tier-1 work)
## [2026-12-08] docs | Document that Open WebUI needs a Filter/Pipe add-in to forward conversation_id + user identity for correct Langfuse session/user tracing (M8, build-deploy, D-23)
