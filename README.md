# Brass Section

A self-hosted, modular multi-agent orchestration platform. It sits between a chat
interface (Open WebUI) and an existing local AI stack, routing requests to specialist
agents and coordinating prompts, models, tools and knowledge through one central
orchestration layer.

**Different specialists. One coordinated intelligence.**

- Architecture: [`wiki/pages/architecture.md`](wiki/pages/architecture.md)
- Project wiki: [`wiki/index.md`](wiki/index.md) (start at
  [`wiki/pages/project-overview.md`](wiki/pages/project-overview.md))
- Wiki tooling: `npm run wiki <index|log|decision|lint>`

Status: Phase 1 walking skeleton implemented (FastAPI + LangGraph + generic agents);
see the Phase 1 plan for the remaining milestones.
