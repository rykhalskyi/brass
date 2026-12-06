---
created: 2026-11-27
type: build-deploy
status: in-progress
summary: Build, test, lint, run and deploy commands for the scaffolded application.
---

# Build & Deploy

## Wiki

```
npm run wiki index      # regenerate wiki/index.md
npm run wiki log <action> "<description>"
npm run wiki decision "<decision> — because <reason>"
npm run wiki lint
```

## Application

```
uv sync                              # install deps (pyproject.toml)
uv run uvicorn app.main:app --reload # run locally
uv run pytest                        # tests
uv run ruff check .                  # lint
uv run ruff format .                 # format
uv run mypy app                      # types
```

## Services

Required backing services: PostgreSQL (with pgvector), LiteLLM, the custom RAG API,
MCP servers, Langfuse.

```
docker compose up -d                 # local stack
docker build -t brass-section .      # image
```

Initial deployment: one container / Kubernetes Pod. Scale later by running multiple
orchestrator instances behind a load balancer with shared PostgreSQL state.
