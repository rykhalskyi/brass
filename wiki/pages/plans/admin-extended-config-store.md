---
created: 2026-12-17
type: plan
status: implemented
summary: Phase 5 / A2.2 extended config store — PostgreSQL records + validation/seeding/reload for security/approval policy, local prompt definitions, model aliases, routing settings and sandbox global runtime settings.
---

# Extended config store (Phase 5 / A2.2) — implementation plan

Status: implemented 2026-12-17 — extended `RegistryKind` values + seed/load/
fallback/reload for security policy, local prompts, model aliases, routing
settings and sandbox global settings; live prompt/policy/routing updates;
unit/fake-store and PostgreSQL coverage.

Implements the A2.2 slice from
[`../specs/admin-control-plane.md`](../specs/admin-control-plane.md) §7/§8.
Extends the A2.1 generic registry store with the remaining runtime-editable
configs; secrets and bootstrap env overrides stay outside the DB.

Related: [`../specs/admin-control-plane.md`](../specs/admin-control-plane.md);
[`admin-registry-store.md`](admin-registry-store.md);
[`../architecture.md`](../architecture.md) §15;
[`../../decisions.md`](../../decisions.md) D-07, D-42, D-43.

## New kinds

Add `RegistryKind` values and seed/load records using the same versioned store:

| Kind | Record id | Spec | Source |
|---|---|---|---|
| `security_policy` | `default` | `SecurityPolicy` | `config/security.yaml` |
| `prompt` | file stem (e.g. `general_assistant`) | local prompt body/metadata | `config/prompts/*.md` |
| `model_alias` | alias id | provider / limits / metadata | current agent/workflow model refs + default model |
| `routing_settings` | `default` | `RoutingSettings` | current `ROUTING_*` settings snapshot |
| `sandbox_settings` | `default` | global sandbox fields (no profiles) | `config/sandbox.yaml` globals |

`sandbox_profile` remains the A2.1 kind; A2.2 adds the global sandbox settings
record. YAML/env fallback applies when a kind has no stored record.

## Runtime model

- **Security policy:** snapshot carries validated `SecurityPolicy`; the live
  `Authorizer.policy` is updated on load/reload.
- **Prompts:** `PromptDefinition` model + `PromptRegistry`; `resolve_prompt` checks
  the live registry (by agent id / prompt name) before file fallback; threaded
  through resolver/graph/workflow runner.
- **Model aliases:** `ModelAlias` + `ModelAliasRegistry` in the snapshot;
  seeded from current model references (`default_model` included).
- **Routing settings:** snapshot carries `RoutingSettings`; a mutable live
  object shared with Router/Embeddings is updated on reload. `enabled` is a
  boot gate for building embeddings/index/router: disabling takes effect on the
  next request via the Router gate, while re-enabling requires a restart.
- **Sandbox settings:** DB globals + profiles reconstruct `SandboxConfig`;
  existing deployment env overrides (`SANDBOX_*`) still apply on top.

## Seeding, reload and safety

- `collect_yaml_records` collects all core + extended records; validation
  builds the full snapshot before `seed_once("yaml_initial_v2", records)`.
- A2.2 uses the versioned marker `yaml_initial_v2`: existing A2.1 installs
  (`yaml_initial`) are seeded for missing extended kinds via `ON CONFLICT DO
  NOTHING`, preserving A2.1 edits; later restarts with the v2 marker skip stale
  YAML validation entirely.
- `RegistryManager._install` updates dependents before publishing the snapshot;
  load/reload failures set `last_error`, keep last-good on reload, and restore
  the previous sandbox config on install failure.
- Explicit store `update`/`delete` remains the path for future Admin API edits;
  no new Admin endpoints in A2.2.

## Tests

- Collect/seed includes all extended kinds and derives model aliases.
- Fallback when extended records are absent (YAML/env defaults).
- Reload updates live policy, prompt registry, routing settings, model aliases
  and sandbox settings; invalid updates keep last-good and record `last_error`.
- Prompt resolution uses DB prompt body over file (empty sources fall through);
  security policy updates real authorization/approval decisions after reload;
  a pre-existing `yaml_initial` marker still seeds extended kinds while keeping
  A2.1 edits.
- Existing A2.1/core, full suite, ruff, mypy, wiki lint stay green; PostgreSQL
  gated tests include an extended kind.

## Acceptance — definition of done

- [x] `security_policy`, `prompt`, `model_alias`, `routing_settings` and
      `sandbox_settings` seed from current YAML/env, persist/version in the
      store, and load into runtime snapshots.
- [x] Missing extended records fall back to current YAML/env behavior.
- [x] Reload updates live policy/prompts/routing/sandbox behavior atomically and
      preserves last-good on failure.
- [x] Secrets remain env/Kubernetes Secrets; deployment env overrides still win.
- [x] Tests, ruff, mypy and wiki lint green.
