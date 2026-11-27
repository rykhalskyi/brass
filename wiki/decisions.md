# Decisions

Append-only decision record. The "why" lives here; the full change history lives in git.

- [2026-11-27] D-01 — All agents implement one Agent protocol (run/astream), resolved by card kind — because it gives config- and code-authored agents a uniform runtime with no hardcoded agent ids
- [2026-11-27] D-02 — MVP routes to a single agent; multi-agent workflows are additive — because it ships value early while keeping the graph/state seams multi-agent-ready
- [2026-11-27] D-03 — Routing is hybrid rules to embeddings to LLM classifier with sticky per-conversation selection and hysteresis — because it minimizes classifier cost/latency and avoids flapping
- [2026-11-27] D-04 — Every agent requires a YAML card in the Agent Registry — because registration is the source of truth and keeps routing/factory data-driven
- [2026-11-27] D-05 — Agent evals: code evals for routing/tools/citations, LLM-judges for answer quality, dataset experiments for prompt/model regression — because deterministic checks are cheaper and stabler, judges reserved for fuzzy quality
- [2026-11-27] D-06 — Self-tuning skills: versioned skill registry cards + offline tuner (analyze→propose→validate→promote) gated by Langfuse evals — because tuning must stay out of the request path and never self-deploy
- [2026-11-27] D-07 — Agent onboarding is manifest-first through one validated registry, with brassctl/API/UI as surfaces — because a single authoritative write path is GitOps-friendly and forbids arbitrary code upload
- [2026-11-27] D-08 — CLI named brassctl with a brass alias — because it follows the kubectl convention and reads as the control-plane client
