---
created: 2026-12-22
type: plan
status: implemented
summary: Dependency-aware workflow inspection and safe cascade teardown — reverse-reference plans separating exclusive, shared and protected resources, with dry-run preview, atomic batch disable/delete, Admin API and brassctl support before generic label selection.
---

# Workflow dependency inspection and safe teardown — implementation plan

Status: implemented 2026-12-22 — `app/services/registry_dependencies.py`,
`app/services/registry_lifecycle.py`, `app/api/admin_lifecycle.py`, atomic
`RegistryStore.apply_changes()`, `brassctl workflows deps` and
`disable|delete --cascade`, tests and documentation.

First step toward safe lifecycle management for multi-component workflows such as
the `bug_fix` and `bug_fix_local` flows. Second step:
[`registry-labels-selectors.md`](registry-labels-selectors.md).

Related: [`../specs/admin-control-plane.md`](../specs/admin-control-plane.md);
[`admin-api-read.md`](admin-api-read.md);
[`admin-api-write.md`](admin-api-write.md);
[`brassctl.md`](brassctl.md);
[`../brassctl.md`](../brassctl.md);
[`../workflows-and-sandboxes.md`](../workflows-and-sandboxes.md);
[`../../decisions.md`](../../decisions.md) D-07, D-27, D-28, D-46.

## Goal

Provide a safe way to disable or delete one workflow together with the
components that belong only to it — without manually finding every agent,
prompt and script and without touching anything shared with another workflow.

Membership is derived from existing registry references, not from hand-applied
tags. Before any mutation, an admin or operator gets a deterministic preview
that lists:

- the target workflow;
- **exclusive** components that would be disabled/deleted;
- **shared** components that are referenced elsewhere and will be left alone;
- **protected** global resources (MCP servers, skills, sandbox profiles, model
  aliases, fixed configs) that are reported but never changed in v1;
- **missing** or **external** references (for example a Langfuse prompt).

Execution re-checks the preview against current state, validates the final
candidate registry, applies all changes atomically, reloads the live registry
once, and audits the result.

## Current state

- Registry records exist for `agent`, `workflow`, `mcp`, `skill`, `script`,
  `sandbox_profile`, `prompt` and `model_alias` (plus fixed config kinds).
  `RegistryRecord` stores `kind`, `id`, `spec`, `enabled`, `version`, `source`,
  `updated_by` and timestamps; the PostgreSQL store keeps a version/history
  table with delete tombstones.
- `app/services/registry_validation.py` already builds a full candidate record
  set and validates cross-references via `validate_candidate_records` /
  `_validate_workflows`. `app/orchestration/workflows.py` provides
  `workflow_agent_ids`, `workflow_script_ids` and `workflow_sandbox_profile`.
- `_validate_workflows` checks references for **all** workflow records,
  including disabled ones: deleting an agent/script still referenced by a
  disabled workflow fails validation too. Enabling/disabling rules are checked
  only for enabled records.
- Local prompt resolution (`PromptRegistry.resolve`) tries `card.id` first,
  then `card.prompt.name`. Prompt references are therefore looser than typed
  refs: a local prompt record can match either candidate, and `provider:
  langfuse` prompts may live outside Brass. Prompt deletion is not currently
  cross-checked by registry validation.
- The Admin API has single-record CRUD and `enable`/`disable` only. There is no
  reverse-reference inspection, cascade operation or multi-record transaction:
  each `create`/`update`/`delete` call opens its own store connection, and
  `write_lock()` only serializes operations across replicas.
- `brassctl` exposes single-id `enable|disable|delete`; users must already
  know every component id.

## Scope

In scope:

- A pure reverse-reference/dependency planner over all registry records
  (enabled and disabled), with stable classification and plan digest.
- Dependency inspection and teardown-plan read endpoints.
- Cascade disable (operator) and cascade delete (admin) endpoints.
- An atomic batch persistence primitive on `RegistryStore` (shared with the
  labels/bulk-ops follow-up plan).
- `brassctl workflows deps`, `workflows disable --cascade` and
  `workflows delete --cascade` with `--dry-run` / confirmation and JSON output.
- Audit events, tests and documentation.

Out of scope:

- Labels, selectors and generic bulk operations — see
  [`registry-labels-selectors.md`](registry-labels-selectors.md).
- Bundles/manifests that own and auto-label resources (possible later slice).
- Automatically modifying MCP servers, skills, sandbox profiles, model aliases
  or fixed configuration records. They are reported as protected references
  and left unchanged in v1, even when only this workflow uses them.
- Deleting other workflows that share components; shared resources are skipped
  and shown to the caller instead.
- Cancelling already-running workflow executions. Teardown affects future runs;
  use the active-run cancellation API/CLI for in-flight runs.

## Reference model

The planner walks references from the target workflow using the same rules as
validation/runtime. All records are considered, including disabled ones.

| From | To | Rule |
|---|---|---|
| workflow | agent | `node.kind == "agent"` → `node.ref`; `node.kind == "parallel"` → `node.refs` |
| workflow | script | `node.kind == "script"` → `node.ref` |
| workflow | sandbox profile | explicit `card.sandbox`, otherwise inherited via referenced agents (`workflow_sandbox_profile`) |
| agent | MCP | `resources.mcp` plus concrete `resources.tools` server prefixes (skip wildcard prefixes, `sandbox:` and `brass:`) |
| agent | skill | `resources.skills` |
| agent | sandbox profile | `resources.sandbox` |
| agent | local prompt | local prompt record whose id matches `agent.id` or `agent.prompt.name` (mirrors `PromptRegistry.resolve`); external Langfuse-only prompts are `external` |
| any record | reverse edge | `referenced_by` list used for shared/impact detection |

Model aliases are derived at runtime from agent/workflow model names and are
not explicit references; treat them as protected/derived, never cascade them.

### Classification and safety rules

- Build the reachable closure from the target workflow, stopping traversal
  through shared or protected nodes.
- **Exclusive** candidates are workflow/agent/script/prompt records referenced
  only by records inside the target closure. Only `workflow`, `agent`, `script`
  and `prompt` kinds are cascade-eligible in v1.
- **Shared** means referenced by any record outside the target closure
  (including disabled workflows and agents), an ambiguous local-prompt match
  (for example a non-local provider with a colliding local prompt id), or a
  workflow/agent used by another workflow. Shared records are not modified.
- **Protected** means `mcp`, `skill`, `sandbox_profile`, `model_alias`,
  fixed config kinds, and any sandbox profile named as the default/global
  profile. Report them in the plan; never disable/delete them automatically.
- **External / missing** references are reported without inventing records.
- A `disable` plan skips exclusive records that are already disabled; a
  `delete` plan removes all exclusive records (enabled or disabled) and writes
  tombstones through the existing versioned delete path.
- Compute a canonical SHA-256 `plan_digest` over the target, mode, matched
  record ids/enabled flags/versions and planned actions. Any change to the
  affected records between preview and execution invalidates the plan.

## API design

All routes use the existing admin router, RBAC roles and JSON error envelope.
Read routes are available to `viewer`; cascade disable requires `operator`;
cascade delete requires `admin`.

| Method | Path | Role | Behaviour |
|---|---|---|---|
| `GET` | `/api/workflows/{id}/dependencies` | viewer | Reference graph for the workflow plus `referenced_by` / shared info for reachable records |
| `GET` | `/api/workflows/{id}/teardown-plan?mode=disable\|delete` | viewer | Deterministic plan: target, exclusive, shared, protected, missing, external, actions, `plan_digest` |
| `POST` | `/api/workflows/{id}/disable-cascade` | operator | Recompute/compare `plan_digest`, then atomically disable target + exclusive enabled records; reload once |
| `POST` | `/api/workflows/{id}/delete-cascade` | admin | Recompute/compare `plan_digest`, then atomically delete target + exclusive records; reload once |

Plan response shape (sketch):

```json
{
  "workflow_id": "bug_fix_local",
  "mode": "disable",
  "plan_digest": "sha256:...",
  "target": {"kind": "workflow", "id": "bug_fix_local", "enabled": true},
  "exclusive": [
    {"kind": "agent", "id": "intake_local", "enabled": true, "action": "disable"},
    {"kind": "script", "id": "git_prep", "enabled": true, "action": "disable"}
  ],
  "shared": [
    {"kind": "agent", "id": "planner_local", "referenced_by": [{"kind": "workflow", "id": "other_flow"}]}
  ],
  "protected": [
    {"kind": "sandbox_profile", "id": "github-dev"}
  ],
  "missing": [],
  "external": [
    {"kind": "prompt", "id": "planner-prompt", "provider": "langfuse"}
  ]
}
```

Mutation request body:

```json
{"plan_digest": "sha256:..."}
```

Errors extend the shared envelope: `404 not_found` (workflow missing),
`422 validation_failed` (bad id/mode), `409 plan_changed` (state or digest
changed since preview), `409 reload_failed` with `persisted`/`applied` flags,
`503 registry_store_unavailable`, `500 internal_error`.

## Execution and persistence

- Add an atomic batch primitive to `RegistryStore`, e.g. `apply_changes()`
  accepting a list of set-enabled and delete operations with `source` and
  `updated_by`. PostgreSQL executes all operations in one transaction under the
  existing advisory write lock, inserts one version/history row per changed
  record (delete tombstones included), updates current rows, and rolls back
  completely on any error. The fake/in-memory store applies the batch
  atomically with rollback-on-failure. Return affected records keyed by
  `(kind, id)`.
- Add a teardown service (or methods on `RegistryAdminService`) that holds
  `write_lock()` across: load all records → recompute plan → compare digest →
  build the final candidate record set → run `validate_candidate_records` →
  `store.apply_changes()` → `manager.reload()` → inspect `last_error`.
- Validation failures change neither store nor live snapshot. Apply/reload
  failures follow the existing A4 contract: keep last-good live state, return
  `409 reload_failed` with `persisted: true, applied: false` if records were
  committed.
- Shared/protected classification must be conservative: if a reference cannot
  be resolved unambiguously (especially prompts), mark it shared/ambiguous and
  skip it rather than deleting it.
- Audit one `admin_action` event per teardown with actor/role, resource
  `workflow:<id>`, method/path, outcome and safe details (`mode`, action item
  ids/count; no specs/secrets). Per-record version history also records the
  actor for each changed/deleted record.

## CLI design

`brassctl workflows` additions:

- `brassctl workflows deps ID` — human table or JSON dependency/reference view.
- `brassctl workflows disable ID --cascade --dry-run` — print the plan only.
- `brassctl workflows disable ID --cascade [--yes]` — fetch plan, confirm
  interactively unless `--yes` (refuse in non-interactive mode without `--yes`),
  then execute with the plan digest.
- `brassctl workflows delete ID --cascade --dry-run`
- `brassctl workflows delete ID --cascade [--yes]`
- Keep existing single-record `enable|disable|delete` and `get|list|apply`
  behaviour unchanged when `--cascade` is absent.
- Output shows `exclusive`, `shared`, `protected` and `action` per item; JSON
  output returns the plan/mutation response verbatim. A `409 plan_changed`
  surfaces the refreshed-plan hint; `reload_failed` preserves the
  `persisted`/`applied` flags in both table and JSON modes.

Example:

```bash
brassctl workflows deps bug_fix_local
brassctl workflows disable bug_fix_local --cascade --dry-run
brassctl workflows disable bug_fix_local --cascade --yes
brassctl workflows delete bug_fix_local --cascade --dry-run --output json
```

## Milestones

### M1 — Dependency graph and planner

- Add a pure module (e.g. `app/services/registry_dependencies.py`) with
  reference extraction, reverse edges, closure/classification and canonical
  plan digest; reuse existing helpers (`workflow_agent_ids`,
  `workflow_script_ids`, `workflow_sandbox_profile`).
- Unit tests covering the `bug_fix` / `bug_fix_local` shapes, shared agents,
  disabled referrers, shared/protected infra resources, local vs Langfuse
  prompts, missing refs and digest stability.

### M2 — Atomic batch store primitive

- Extend `RegistryStore` / PostgreSQL store / fake store with the transactional
  batch set-enabled/delete operation, version/history and tombstone handling,
  `source`/`updated_by` attribution and rollback behavior.
- Add fake-store and PostgreSQL-gated tests for atomic success and rollback.

### M3 — Teardown service, validation and audit

- Implement recompute → digest compare → candidate validation → batch persist
  → reload/last_error → audit flow under `write_lock()`.
- Tests for exclusive disable/delete, shared/protected skip, already-disabled
  records, plan-changed rejection, validation failure leaving state unchanged,
  reload failure contract and audit details.

### M4 — Admin API routes and RBAC

- Register dependency/plan reads (`viewer`) and disable/delete cascade routes
  (`operator`/`admin`) on the admin router with response models and shared
  errors.
- Add route-role matrix tests, app-level admin route guard coverage and
  `plan_changed` error mapping.

### M5 — `brassctl` and documentation

- Add `workflows deps` and `--cascade` support to the CLI/client with
  `--dry-run`, confirmation/`--yes`, JSON output and exit codes.
- Add mock-transport and command tests; document usage in
  [`../brassctl.md`](../brassctl.md), [`../build-deploy.md`](../build-deploy.md)
  and the admin control-plane spec; regenerate the wiki index and log.
- Run `uv run pytest -q && uv run ruff check . && uv run mypy app` and wiki
  lint.

## Acceptance — definition of done

- [x] `GET /api/workflows/{id}/dependencies` and
      `GET /api/workflows/{id}/teardown-plan` show exclusive, shared,
      protected, missing and external references with a stable digest.
- [x] Cascade disable (operator) and cascade delete (admin) only touch
      exclusive workflow/agent/script/prompt records; shared and protected
      records are skipped and reported.
- [x] Execution re-checks the digest, validates the full candidate registry,
      persists all changes atomically, reloads live registries once, and
      preserves the existing fail-closed/reload-failure contract.
- [x] `brassctl workflows deps` and `disable|delete --cascade` support dry-run,
      confirmation/`--yes`, JSON output and clear plan/error display.
- [x] Audit events and version history attribute every teardown to the actor;
      no specs or secrets are logged.
- [x] Tests, ruff, mypy, wiki index/lint and docs are green.
