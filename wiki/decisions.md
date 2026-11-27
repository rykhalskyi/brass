# Decisions

Append-only decision record. The "why" lives here; the full change history lives in git.

- [2026-11-27] D-01 — All agents implement one Agent protocol (run/astream), resolved by card kind — because it gives config- and code-authored agents a uniform runtime with no hardcoded agent ids
- [2026-11-27] D-02 — MVP routes to a single agent; multi-agent workflows are additive — because it ships value early while keeping the graph/state seams multi-agent-ready
- [2026-11-27] D-03 — Routing is hybrid rules to embeddings to LLM classifier with sticky per-conversation selection and hysteresis — because it minimizes classifier cost/latency and avoids flapping
- [2026-11-27] D-04 — Every agent requires a YAML card in the Agent Registry — because registration is the source of truth and keeps routing/factory data-driven
