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
## [2026-12-09] eval | Routing eval run against live `embedding-default`: 23/26 (88%), Tier-0 15 / Tier-1 11, vs 19/26 Tier-0 baseline. `SIM_THRESHOLD=0.35` confirmed optimal (0.40→81%, 0.45→73%). 3 residual misses are card-activation quality, not thresholdable: general→infra (`summarize this article` 0.40, `translate hello into Spanish` 0.36) and infra→general (`how do I scale my service under load` 0.40). Phase B not yet warranted; enrich general card activation first
## [2026-12-09] ticket | Captured Phase-A routing eval follow-ups (ticket-1-routing-eval-hardening): card activation, label reconciliation, eval growth, Phase B gate; deferred until system is live
## [2026-12-09] plan | Added phase-2-registries plan (MCP + Skill registries, typed resources, dependency resolution; RAG via MCP) with a done/partial/todo audit
## [2026-12-09] spec | Central admin/management spec (specs/admin-control-plane.md): order authn/authz -> Admin API -> brassctl -> Web UI; D-27/D-28; linked from architecture, research, phase-2
## [2026-12-09] implementation | Phase 2 M1-M3: MCP registry loader (config/registries/mcp.yaml) and Skill registry loader (skills.yaml + config/skills/*.md), with tests (49 passed)
## [2026-12-10] implementation | Phase 2 M4-M5: typed agent Resources (mcp/skills) with fail-closed reference validation, resolve_dependencies/ResourceBundle wired into run_agent; registry loaders hardened via shared helper (duplicate-key detection, inline-id rejection, skill-file path containment)
## [2026-12-10] implementation | Phase 2 M6: agent runtime enforces execution.timeout_seconds (clean timeout status) and validates iteration limits at load; §12 agent_started/completed/failed events to logs + Langfuse. Phase 2 done: architecture reconciled with §6.5 Skill Registry
## [2026-12-10] fix | Phase 2 M6 hardening: distinguish policy deadline from upstream TimeoutError, emit agent_failed for non-timeout errors, add an in-band terminal chunk + trace ERROR on stream timeout, close the upstream stream on cancellation; reword DoD (max_iterations validated, cap deferred to the tool loop)
## [2026-12-11] implementation | Ticket 1 routing-eval hardening: enriched general_assistant activation; review follow-up fixed Tier-0 keyword collisions (whole-word scoring + specialist tie-break, D-31), added 6 collision cases, marked 3 ambiguous prompts unscored (D-29); eval now 70 cases (67 scored, 15 holdout, 6 multi-turn, 6 collision). Live embeddings 61/67 (91%, train 52/52, holdout 9/15); Tier-0 baseline 57/67. Holdout misses = semantic infra coverage + vector-over-sticky flapping; Phase B stays gated, B2/B3 before B1 (D-30)
