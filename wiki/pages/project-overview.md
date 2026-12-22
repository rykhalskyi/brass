---
created: 2026-11-27
type: overview
status: in-progress
summary: What Brass Section is, its stack, architecture and repo layout.
---

# Brass Section — Project Overview

A self-hosted, modular **multi-agent orchestration platform**. It sits between a chat
interface (Open WebUI) and an existing local AI stack, routing each request to the
most suitable specialist agent, binding the right prompts/models/tools/knowledge, and
streaming one unified response back.

Central principle: **agents specialize, resources are shared, orchestration stays
centralized.**

Full design (source of truth): [`architecture.md`](architecture.md).
Diagrams (target): [`architecture-diagrams.md`](architecture-diagrams.md).
As-built (current code): [`as-built-architecture.md`](as-built-architecture.md).
Agent testing: [`research/langfuse-evals.md`](research/langfuse-evals.md).
Self-tuning skills: [`research/self-tuning-skills.md`](research/self-tuning-skills.md).
Agent onboarding: [`research/agent-registration.md`](research/agent-registration.md).
CLI: [`research/brassctl-cli.md`](research/brassctl-cli.md).
Serverless agents: [`research/serverless-agents.md`](research/serverless-agents.md).

## Tech stack

| Area | Choice |
| ---- | ------ |
| Language / API | Python, FastAPI |
| Orchestration | LangGraph (StateGraph + PostgreSQL checkpoints) |
| Model gateway | LiteLLM → llama.cpp |
| Prompts / tracing | Langfuse |
| Tools | MCP servers |
| Knowledge | MCP retrieval servers (RAG via MCP) |
| Persistence | PostgreSQL (Redis optional) |
| Chat integration | OpenAI-compatible API + SSE, consumed by Open WebUI |
| Vector routing | pgvector over workflow specs (routable agents auto-lifted) |

## Architecture at a glance

```
Open WebUI  ──(OpenAI-compatible / SSE)──►  Brass Section
                                              ├─ Request Router (rules → embeddings → LLM)
                                              ├─ Agent Runtime / Factory (by card kind)
                                              ├─ Agent Registry (YAML cards)
                                              ├─ MCP / RAG registries
                                              ├─ Workflow Engine (LangGraph)
                                              └─ Prompt Integration (Langfuse)
                                                  │
                                LiteLLM · RAG API · MCP · Langfuse · PostgreSQL
```

Agents are logical units inside one runtime (not one service each). Everything they
use is registered centrally and referenced by logical id; authorization is enforced
separately per request.

## Key concepts

- **Agent card** — YAML manifest for every agent (`generic` | `python` | `container`),
  the only source of truth. No agent ids hardcoded in the kernel.
- **Agent interface** — one `Agent` protocol (`run`/`astream`) for config- and
  code-authored agents. See [`research/agent-interface-and-single-agent-workflow.md`](research/agent-interface-and-single-agent-workflow.md).
- **Registries** — Agent, MCP (tools + RAG), Skill, (optional) Model. Registration ≠ assignment ≠ authorization.
- **Workflow is the routable unit** — every `routable: true` agent card auto-lifts
  into a single-node `agent:<id>` workflow (D-10, D-46), so multi-agent is purely
  additive; workflow-only agents stay unselectable directly.
- **Hybrid routing** — rule pre-filter → embedding similarity → LLM classifier →
  fallback, with sticky per-conversation selection.
- **MVP scope** — router + single agent-derived workflow; multi-agent workflows are
  additive later.

## Repo layout (target)

```
brass/
├── app/            # FastAPI app: api, orchestration, agents, registries, services, security, persistence
├── config/         # agents, registries, workflows (YAML)
├── docs/           # legacy pointer to the wiki architecture page
├── wiki/           # this knowledge base (architecture source of truth)
├── scripts/        # wiki tooling
├── tests/
└── pyproject.toml, Dockerfile, docker-compose.yml
```

Phase 1 (walking skeleton) is implemented in `app/`: the FastAPI app, YAML agent
registry with auto-lift, keyword/priority routing, `GenericAgent`, SSE streaming,
Langfuse tracing and PostgreSQL checkpointing. The full architecture is
[`architecture.md`](architecture.md).
