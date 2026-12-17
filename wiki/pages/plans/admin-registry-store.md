---
created: 2026-12-17
type: plan
status: implemented
summary: Phase 5 / A2.1 core persistent registry store — PostgreSQL records + version history for agents, workflows, MCP servers, skills and sandbox profiles, YAML seeding, validated runtime loading and atomic reload with last-good retention.
---

# Core registry store (Phase 5 / A2.1) — implementation plan

Status: implemented 2026-12-17 — PostgreSQL registry store/schema+history+seed
state, YAML collection/validation/seeding, runtime snapshot manager with live
proxies and last-good reload, lifespan `REGISTRY_BACKEND` wiring and tests.

Implements the A2.1 slice from
[`../specs/admin-control-plane.md`](../specs/admin-control-plane.md) §7/§8.
Replaces read-only image-baked registries with a PostgreSQL-backed store seeded
from the current YAML/git files, while keeping YAML mode for local dev/tests.

Related: [`../specs/admin-control-plane.md`](../specs/admin-control-plane.md);
[`../architecture.md`](../architecture.md) §15;
[`../../decisions.md`](../../decisions.md) D-07, D-42, D-43;
[`admin-control-plane-rbac.md`](admin-control-plane-rbac.md).

## Goal

Store the core registry kinds in PostgreSQL, validate them through the existing
models, seed current YAML into the store once, boot/reload runtime registries
from the store without an image rebuild, and retain the last-good snapshot if a
reload fails.

A2.1 kinds: `agent`, `workflow`, `mcp`, `skill`, `sandbox_profile`.

## Configuration

- `REGISTRY_BACKEND=yaml|postgres` (default `yaml` preserves local/tests and
  current behavior). `postgres` requires `DATABASE_URL` and fails startup if
  missing.
- Startup with `postgres`: `ensure_schema()` → validate/seed current YAML once
  via a seed marker (`brass_registry_seed_state`) → load validated runtime
  snapshot from the store.
- Explicit seed/import helpers remain idempotent (`INSERT ... ON CONFLICT DO
  NOTHING`); reruns insert missing records and never overwrite existing DB edits.
- Sandbox profiles come from the store; global `config/sandbox.yaml` settings
  and env overrides remain the A2.1 bootstrap/global configuration (global
  runtime settings move in A2.2).

## Store schema

Generic PostgreSQL schema in the existing `brass` database, additive startup
DDL in the approvals pattern (advisory transaction lock + `brass_schema_meta`):

```text
brass_registry_records
  kind text, id text, spec jsonb, enabled boolean, version integer,
  source text, updated_by text, created_at timestamptz, updated_at timestamptz
  PRIMARY KEY (kind, id)

brass_registry_record_versions
  kind text, id text, version integer, spec jsonb, enabled boolean,
  source text, updated_by text, created_at timestamptz
  PRIMARY KEY (kind, id, version)

brass_registry_seed_state
  name text PRIMARY KEY, seeded_at timestamptz
```

Store API: `ensure_schema`, `get`, `list_records`, `create`, `update` (new version +
history row), `set_enabled`, `delete`, `history`, `count`, `has_seed`, idempotent `seed`,
and once-only `seed_once(name, records)`.

## Seeding (current YAML → DB)

Collect all current core records, including disabled ones:
- `config/agents/*.yaml` → `agent`
- `config/workflows/*.yaml` → `workflow`
- `config/registries/mcp.yaml` → `mcp`
- `config/registries/skills.yaml` + skill markdown bodies → `skill`
- `config/sandbox.yaml` profiles → `sandbox_profile`

Validate the whole seed set with the existing Pydantic models and cross-refs
before writing. On first `postgres` boot `seed_once("yaml_initial", records)`
runs in one transaction with its marker; repeat calls skip; explicit `seed()`
is per-record idempotent. Invalid seed config fails startup and rolls back.

## Runtime loading and reload

- Read store records, parse models, build `McpRegistry`, `SkillRegistry`,
  `AgentRegistry`, `SandboxConfig` (global YAML/env + DB profiles) and compile
  `WorkflowRegistry` with the existing validation.
- Runtime proxies (`LiveAgentRegistry` / `LiveMcpRegistry` /
  `LiveSkillRegistry`) delegate to the current validated snapshot; the existing
  `WorkflowRegistryManager` installs reloaded workflows and keeps last-good on
  failure; `SandboxManager.config` is updated for new sessions.
- `RegistryManager.load()` / `reload()` builds the next snapshot fully before
  swapping anything; failure keeps the last-good snapshot and records
  `last_error`. Successful reload triggers the existing routing-index rebuild
  callback when routing is enabled.

## Milestones

1. **Store + schema:** `app/persistence/registry.py` with DDL, versioning,
   history, `seed`/`seed_once`, `create/update/delete/set_enabled/list/get`.
2. **Models/loaders:** add `from_servers`/`from_skills`/`from_cards` and
   `include_disabled` support; keep existing YAML loaders/tests unchanged.
3. **Bootstrap/runtime:** YAML record collection + validation + seed helper;
   `app/services/registry_runtime.py` snapshot builder, live proxies and
   `RegistryManager` with atomic reload.
4. **Startup wiring:** `REGISTRY_BACKEND` switch in `Settings`; lifespan loads
   from PostgreSQL when selected, seeds once, wires proxies/router/graph/index
   reload callback; YAML path unchanged by default.
5. **Tests + docs:** unit tests for collection/validation/snapshot/reload;
   fake-store tests for idempotent seeding and persistence; PostgreSQL tests
   gated by `TEST_DATABASE_URL` for schema/versioning/seed-once/restart;
   `.env.example` and wiki updates.

## Acceptance — definition of done

- [x] `REGISTRY_BACKEND=postgres` boots agents/workflows/MCP/skills/sandbox
      profiles from PostgreSQL without rebuilding the image; YAML remains the
      default mode for local/tests.
- [x] Existing YAML seed imports once atomically and repeatably; invalid refs
      fail closed; existing DB edits are not overwritten by seeding.
- [x] Edits persist across restarts and produce a new version + history row.
- [x] Reload validates the whole next snapshot before swapping; failures keep
      the last-good registry; routing index rebuild is triggered on success.
- [x] Existing full test suite, ruff and mypy stay green; PostgreSQL tests
      cover schema/versioning/seed-once/persistence.
