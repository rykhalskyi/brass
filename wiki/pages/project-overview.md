---
created: 2026-11-27
type: overview
status: proposed
summary: What Brass Section is, its stack, architecture and repo layout.
---

# Brass Section — Project Overview

A self-hosted, modular **multi-agent orchestration platform**. It sits between a chat
interface (Open WebUI) and an existing local AI stack, routing each request to the
most suitable specialist agent, binding the right prompts/models/tools/knowledge, and
streaming one unified response back.

Central principle: **agents specialize, resources are shared, orchestration stays
centralized.**

Full design (source of truth): [`../../docs/brass-section.md`](../../docs/brass-section.md).
Diagrams: [`architecture-diagrams.md`](architecture-diagrams.md).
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
| Knowledge | Shared custom RAG API |
| Persistence | PostgreSQL (Redis optional) |
| Chat integration | OpenAI-compatible API + SSE, consumed by Open WebUI |
| Vector routing | pgvector over agent cards |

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
- **Registries** — Agent, MCP, RAG, (optional) Model. Registration ≠ assignment ≠ authorization.
- **Hybrid routing** — rule pre-filter → embedding similarity → LLM classifier →
  fallback, with sticky per-conversation selection.
- **MVP scope** — router + single agent; multi-agent workflows are additive later.

## Repo layout (target)

```
brass/
├── app/            # FastAPI app: api, orchestration, agents, registries, services, security, persistence
├── config/         # agents, registries, workflows (YAML)
├── docs/           # architecture documents
├── wiki/           # this knowledge base
├── scripts/        # wiki tooling
├── tests/
└── pyproject.toml, Dockerfile, docker-compose.yml
```

Only `docs/`, `wiki/` and `scripts/` exist so far; application code is not started.
