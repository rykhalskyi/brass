---
created: 2026-12-17
type: plan
status: implemented
summary: Phase 5 / A4 Admin API write slice — validated, versioned, audited CRUD/enable/disable/delete and reload for agents, workflows, MCP servers, skills, sandbox profiles and extended configs, applied to the live registry without image rebuilds.
---

# Admin API write (Phase 5 / A4) — implementation plan

Status: implemented 2026-12-18 — `RegistryAdminService` validation/persist/
reload/audit pipeline (`app/services/registry_admin.py`), write routes and RBAC
(`app/api/admin_write.py`), cross-process `write_lock()`, versioned delete
tombstones, `SkillWrite`/optional `Skill.file`, candidate validation seam and
fail-closed profile loading, tests and docs.

Implements the A4 write slice from
[`../specs/admin-control-plane.md`](../specs/admin-control-plane.md) §3/§8 on
top of the A1 RBAC foundation, the A2.1/A2.2 persistent store and the A3 read
surface. The API is the authoritative write path (D-07):
validate → resolve → persist → reload/apply → audit, versioned, with **no
arbitrary code upload**.

Related: [`../specs/admin-control-plane.md`](../specs/admin-control-plane.md);
[`admin-control-plane-rbac.md`](admin-control-plane-rbac.md);
[`admin-registry-store.md`](admin-registry-store.md);
[`admin-extended-config-store.md`](admin-extended-config-store.md);
[`admin-api-read.md`](admin-api-read.md);
[`../architecture.md`](../architecture.md) §10/§11/§15;
[`../research/brassctl-cli.md`](../research/brassctl-cli.md);
[`../../decisions.md`](../../decisions.md) D-07, D-28, D-42, D-43, D-44.

## Goal

Admins can create/edit/delete and operators can enable/disable/reload core
registry configs and extended configs through authenticated JSON HTTP endpoints.
Every write is schema- and cross-reference-validated (including disabled
records) against a candidate snapshot before it touches the store, persisted
with version history and actor attribution, reloaded into live registries (with
routing index rebuild for agents/workflows), and audited. Validation failures
fail closed with no store or live-snapshot change.

## Current state

- A1 provides `AdminRole` (`viewer < operator < admin`), `AdminPrincipal`,
  `AdminAuthenticator`, `require_admin` and the `AdminRouter`/`admin_route`
  structural guard with admin audit events (`admin_auth`,
  `admin_authorization`, `admin_action`).
- A2.1/A2.2 provide `RegistryStore` (`get`, `list_records`, `create`, `update`,
  `set_enabled`, `delete`, `history`, `count`) for all `RegistryKind` values and
  `RegistryManager` with `reload()`, last-good retention, `last_error`, live
  registry proxies and the `on_reload` index-rebuild hook wired in
  `app/main.py`.
- A3 (implemented, [`admin-api-read.md`](admin-api-read.md)) provides reader
  routes and shared response/error schemas.
- There are no write endpoints yet; YAML seeding and store updates are the only
  writers.
- `build_core_snapshot(...)` only cross-ref-validates **enabled** agents and
  workflows, does not check `SandboxConfig.default_profile`, and falls back to
  YAML sandbox profiles when no profile records exist. `RegistryManager.reload()`
  swallows failures and returns the last-good snapshot when one exists, setting
  `last_error`. `RegistryStore.delete()` removes the current row with no history
  row or actor. The write path must add explicit validation/store semantics
  rather than relying on `build_core_snapshot` alone.

## Scope

In scope (spec A4 + extended configs):

- `POST`/`PUT`/`DELETE` plus `enable`/`disable` for agents, workflows, MCP
  servers, skills and sandbox profiles; `POST /api/registry/reload`.
- Extended config write endpoints (`security_policy`, `prompt`, `model_alias`,
  `routing_settings`, `sandbox_settings`) in the same slice (M4) so A2.2's
  "editable through the Admin API" acceptance is met by a named delivery slice.
- RBAC: `admin` = create/edit/delete/policy/config edits; `operator` =
  enable/disable/reload; `viewer` = read only (A3 routes).
- Dedicated candidate validator beyond `build_core_snapshot`, version/history +
  tombstone store semantics, cross-replica write serialization, actor
  attribution (`updated_by = admin:<id>`), atomic runtime apply and auditing.
- Structured JSON request bodies only; **no multipart/file upload, no code
  upload, no direct YAML/DB writes**.

Out of scope:

- `brassctl` (A5), Web UI (A6), approvals admin-path auth migration.
- Rollback of a persisted record after an unexpected post-validation apply
  failure (explicit contract below: validation failures never persist; apply
  failures keep last-good live state and report `persisted: true`).
- Multi-replica conflict resolution beyond the registry write lock/row locks
  (no ETags yet).

## Endpoints and roles

All routes are registered on the admin router with `admin_route(...)` and an
explicit role; none rely on implicit admin.

| Method | Path | Role | Action |
|---|---|---|---|
| `POST` | `/api/agents` | admin | Create agent |
| `PUT` | `/api/agents/{id}` | admin | Replace agent spec |
| `DELETE` | `/api/agents/{id}` | admin | Delete agent |
| `POST` | `/api/agents/{id}/enable` \| `/disable` | operator | Set enabled |
| `POST` | `/api/workflows` | admin | Create workflow |
| `PUT` | `/api/workflows/{id}` | admin | Replace workflow spec |
| `DELETE` | `/api/workflows/{id}` | admin | Delete workflow |
| `POST` | `/api/workflows/{id}/enable` \| `/disable` | operator | Set enabled |
| `POST` | `/api/mcp` | admin | Create MCP server |
| `PUT` | `/api/mcp/{id}` | admin | Replace MCP server spec |
| `DELETE` | `/api/mcp/{id}` | admin | Delete MCP server |
| `POST` | `/api/mcp/{id}/enable` \| `/disable` | operator | Set enabled |
| `POST` | `/api/skills` | admin | Create skill |
| `PUT` | `/api/skills/{id}` | admin | Replace skill spec |
| `DELETE` | `/api/skills/{id}` | admin | Delete skill |
| `POST` | `/api/skills/{id}/enable` \| `/disable` | operator | Set enabled |
| `POST` | `/api/sandbox-profiles` | admin | Create sandbox profile |
| `PUT` | `/api/sandbox-profiles/{id}` | admin | Replace sandbox profile |
| `DELETE` | `/api/sandbox-profiles/{id}` | admin | Delete sandbox profile |
| `POST` | `/api/sandbox-profiles/{id}/enable` \| `/disable` | operator | Set enabled |
| `POST` | `/api/registry/reload` | operator | Reload from store |

Extended configs (M4):

| Method | Path | Role | Action |
|---|---|---|---|
| `PUT` | `/api/config/security-policy` | admin | Edit `default` policy record |
| `POST`/`PUT`/`DELETE` | `/api/prompts`, `/api/prompts/{id}` | admin | Prompt CRUD |
| `POST` | `/api/prompts/{id}/enable` \| `/disable` | operator | Toggle prompt |
| `POST`/`PUT`/`DELETE` | `/api/model-aliases`, `/api/model-aliases/{id}` | admin | Alias CRUD |
| `POST` | `/api/model-aliases/{id}/enable` \| `/disable` | operator | Toggle alias |
| `PUT` | `/api/config/routing-settings` | admin | Edit `default` routing settings |
| `PUT` | `/api/config/sandbox-settings` | admin | Edit `default` sandbox globals |

Reads for extended configs use the A3 `/api/registries/{kind}` endpoints.

Request/response conventions:

- **Body:** JSON entity spec (same shape as stored YAML/card). Create requires
  `id`; update takes `id` from the path and rejects a mismatched body `id`
  (422). Unknown/extra fields follow model rules (workflows already use
  `extra="forbid"`).
- **Enabled semantics (resolved):** the record `enabled` column is
  authoritative; `spec.enabled` is never the source of truth.
  - Agent/workflow/MCP/skill models have `enabled`: **create** defaults to
    `true` when omitted; **PUT** (`admin`) preserves the existing column when
    `enabled` is omitted and updates it only when explicitly provided (detected
    via Pydantic `model_fields_set`/raw payload), so a full replacement cannot
    silently re-enable a disabled record; `enable`/`disable` endpoints only
    change the column.
  - `SandboxProfile` has no `enabled` field: create defaults the column to
    `true`; enable/disable is only through the record endpoints (operator);
    PUT preserves the current column. This adds sandbox-profile enable/disable
    routes to match spec A4 acceptance and the runtime snapshot (which already
    filters profile records by `record.enabled`).
  - Extended records with `enabled` (prompt, model_alias) follow the same
    create/PUT/enable/disable rules; fixed-id config records
    (`security_policy`, `routing_settings`, `sandbox_settings`) stay enabled
    (`PUT` does not toggle them; no enable/disable endpoints).
- **Skill write shape (resolved):** change `Skill.file` to optional metadata
  (default `""`) while `SkillRegistry.load` still requires a valid file for YAML
  seed/load. API writes use a `SkillWrite` schema (`id`, `name`, `description`,
  `version`, `enabled`, non-empty `body`, optional metadata `file`) and persist
  the `Skill` model shape; `file`/`body` are never read from disk by API writes.
- **Responses:** `201` created record, `200` updated/enabled/disabled record,
  `200` `{"deleted": true}` after delete, `200` `{"reloaded": true, ...}` for
  reload.
- **Reload failure:** `POST /api/registry/reload` and write applies call
  `await manager.reload()` **under the shared write lock**, handling both raised
  exceptions (when no last-good snapshot exists, i.e. `_snapshot is None`) and
  `manager.last_error` (`reload()` swallows failures when a last-good snapshot
  exists). `last_error is None` and no exception → success; otherwise → 409
  `{"error":"reload_failed","detail":...,"persisted":<bool>,"applied":false}`
  with last-good retained (or no snapshot loaded).
- **Errors (shared envelope with A3):** non-2xx JSON bodies are
  `{"error": "<machine_code>", "detail": "<optional safe message>"}` plus
  optional `persisted`/`applied` booleans on write/apply failures: 404
  `not_found`; 409 `conflict` (create exists / delete-referenced) or
  `reload_failed`; 422 `validation_failed` (schema/reference validation); 503
  `registry_store_unavailable` (YAML mode or DB/store unavailable); 500
  `internal_error` (unexpected store/runtime error, generic). Auth/RBAC 401/403
  keep the existing `{"error": "<message>"}` shape.
- **Error sanitization:** build validation errors from field path + safe
  message/type only (never Pydantic `input`/`ctx`, raw body, env values, secret
  refs or endpoints). Map store errors by type: `RegistryNotFound` → 404,
  `RegistryConflict` → 409, connection/availability failures → 503, anything
  else → 500 generic; log exception details server-side only. Reload status
  details are sanitized/truncated with `sanitize_text` and never include raw
  values.

## Design

### 1. Candidate validation service

Add a write service (e.g. `app/services/registry_admin.py`) plus a public
validation seam on `RegistryManager` factoring record-set→snapshot construction
out of `_load_snapshot` (reusing the manager's factory, authorizer, approver,
base configs, prompts, routing and default model **without installing**).
`build_core_snapshot` is necessary but not sufficient; the service adds
explicit validation that applies regardless of `enabled`:

1. Load all store records (all kinds, including disabled) and apply the proposed
   change in memory to form the candidate record set.
2. Validate the changed payload with its Pydantic/write model:
   - `AgentCard`: execution limits, resources (`mcp`, `skills`, `sandbox`),
     duplicate ids.
   - `WorkflowCard`: node/edge structure, expressions, agent/sandbox refs.
   - `McpServer`: remote endpoint vs stdio command rules, `token_env` →
     `env_name`, auth refs; credentials belong in `auth` refs.
   - `SkillWrite`: non-empty inline `body`; metadata `file` never dereferenced.
   - `SandboxProfile`: `secret_env`/network/backend rules, `allowed_secrets`,
     reserved env names; credentials belong in `secret_env` refs (A3 read path
     redacts `env` values below `admin`).
3. Explicit candidate validation beyond `build_core_snapshot`:
   - validate **every** record (enabled and disabled) for duplicate ids and
     reference existence: agent → MCP/skill/sandbox profile; workflow → agent
     refs/sandbox profile + expression/graph validation;
   - enabled records may only reference enabled targets where runtime requires
     it; unknown refs fail closed regardless of `enabled`; enabling a record
     whose references are disabled fails;
   - sandbox: at least one enabled profile must exist and
     `sandbox_settings.default_profile` must name an enabled profile; deleting
     or disabling the default or last enabled profile fails; deleting a profile
     referenced by any agent/workflow fails; deleting an agent/MCP/skill still
     referenced fails.
   - Make `RegistryManager`'s postgres load fail closed when the store has zero
     `sandbox_profile` records instead of silently falling back to YAML
     profiles (YAML mode and extended-kind fallbacks unchanged).
4. Validate id format for API writes (safe slug, e.g.
   `^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$`); seed-only records keep working.
5. Only after validation passes, persist.

### 2. Persist, apply and audit pipeline

**Locking / TOCTOU:** extend `RegistryStore` with a cross-process
`write_lock()` async context manager (PostgreSQL session advisory lock on a
dedicated connection with a fixed registry-write key; in-memory lock for fake
stores). Hold it across the entire validate → persist → reload sequence for
every write and `/api/registry/reload`, so candidate validation and persistence
are serialized across Brass replicas and cannot race; existing store row locks
(`FOR UPDATE`/unique constraints) remain the last line of defence. External
direct DB writers are out of scope.

- **Create:** `store.create(RegistryRecord(kind, id, spec=validated_dump,
  enabled=..., source="api", updated_by=principal.actor))`; conflict → 409.
- **Update:** preserve `enabled` when omitted; `store.update(kind, id,
  spec=..., enabled=..., source="api", updated_by=principal.actor)`; missing →
  404; store increments `version` and writes a history row.
- **Enable/disable:** `store.set_enabled(kind, id, enabled=..., source="api",
  updated_by=principal.actor)`; candidate validation runs first so disabling a
  record that breaks live refs/defaults is rejected.
- **Delete (versioned/attributed):** extend store API to
  `delete(kind, id, *, source="api", updated_by=...)` and add an additive schema
  migration (`deleted boolean NOT NULL DEFAULT false` on
  `brass_registry_record_versions`, schema version bump): lock the current row,
  insert a tombstone version (next version, last spec/enabled, actor/source,
  `deleted=true`), then remove the current row. `history()` returns the
  tombstone as the final entry; deletion is therefore versioned and attributed,
  not just audited.
- **Apply:** after persistence call `await registry_manager.reload()` while
  holding `write_lock()`. The existing `_install` updates live agent/MCP/skill/
  prompt proxies, authorizer policy, routing settings, sandbox config and
  workflow manager atomically (and rolls back partial installs);
  `on_reload` triggers routing-index rebuild for agent/workflow changes.
  Catch reload exceptions (when no last-good snapshot exists) **and** inspect
  `manager.last_error` after `reload()` to detect a swallowed failure (do not
  rely on exceptions alone). If reload failed: keep last-good, record/audit
  failure, return 409 with `persisted: true`, `applied: false` — the persisted
  record remains authoritative for the next successful reload. This contract is
  explicit: **validation failures change neither store nor live snapshot;
  post-validation apply failures keep last-good live but persist the change and
  say so in the response.**
- **Extended config validation (M4):** validate through `SecurityPolicy`,
  `PromptDefinition`, `ModelAlias`, `RoutingSettings` and sandbox globals; fixed
  ids (`default`) cannot be created/deleted; routing `enabled` keeps its
  documented boot-gate semantics (disabling takes effect on the next request;
  re-enabling requires a restart); sandbox globals `default_profile` and
  `allowed_secrets` must be consistent with profiles/secret refs.
- **Audit:** `audit_admin_action(...)` on every mutation outcome: `allowed`
  after successful persist+apply; `denied` on validation, conflict, not-found,
  store-unavailable, apply/reload failures and internal errors, with
  `actor=principal.actor`, `role=principal.role.value`,
  `resource="<kind>:<id>"` (or `registry:reload`), `method`, `path`, and a
  sanitized reason code. Never include request bodies, raw models, tokens or
  secrets; RBAC denials stay audited by A1. Audit allowed only after apply is
  confirmed; persist-then-apply-failure audits denied with `persisted=true`
  reflected in the reason/outcome.
- **No file/code upload:** JSON only; never write filesystem or execute
  submitted content. Skills/prompts store instruction text; sandbox profiles
  store images and secret references, not secret values.

### 3. Wiring and route layer

- Keep handlers thin in `app/api/admin.py` (or `app/api/admin_write.py` using
  the admin router): `admin_route`, map resource names to `RegistryKind`, call
  `RegistryAdminService`, map domain errors with the shared sanitized error
  builder.
- Resolve `app.state.registry_store` and `app.state.registry_manager`; return
  503 `registry_store_unavailable` if missing. Never fall back to YAML.
- Reuse A3 record DTOs/status on responses so `brassctl` consumes one schema.

## Milestones

### M1 — Store/schema prerequisites

- Add `write_lock()` to `RegistryStore`/fake store and PostgreSQL advisory-lock
  implementation.
- Add `delete(..., source, updated_by)` tombstone/history support + additive
  schema migration and history coverage.
- Add `Skill.file` optional metadata default and `SkillWrite` validation.
- Add public candidate validation seam on `RegistryManager`; make postgres
  manager fail closed on zero sandbox-profile records instead of YAML fallback.
- Unit tests for lock/tombstone/skill/candidate seam.

### M2 — Core validation and write service

- Implement `RegistryAdminService` with create/update/set_enabled/delete/reload,
  `write_lock()` spanning validate→persist→reload, post-reload
  `manager.last_error` inspection, explicit all-record ref/default/profile
  validation, safe error construction, actor attribution and audit hooks.
- Tests with `FakeRegistryStore`: every core kind validates schema, refs
  (including disabled records), delete/enable constraints, default/last-profile
  rules; repeated validation never mutates; versions/history/tombstones and
  `updated_by` recorded; omitted `enabled` preserved on PUT; candidate build
  never installs/mutates the live snapshot; reload failure inspected via
  `last_error` and contract flags returned.

### M3 — Core write routes and RBAC

- Register create/update/delete (`ADMIN`), enable/disable/reload (`OPERATOR`)
  including sandbox-profile enable/disable, and JSON error mapping on the admin
  router.
- Ensure all routes are covered by the app-level admin route guard test;
  401/403 from existing handlers.
- Verify post-apply reload updates live registries and schedules index rebuild;
  disabling an agent/workflow excludes it from routing; disabling/deleting
  profiles obeys default/last restrictions.

### M4 — Extended config write endpoints

- Register `/api/config/security-policy`, `/api/prompts(...)`,
  `/api/model-aliases(...)`, `/api/config/routing-settings`,
  `/api/config/sandbox-settings` with explicit admin/operator roles and
  fixed-id/CRUD rules above.
- Reuse validation/persist/reload/audit pipeline; test live reload of policy,
  prompts, aliases, routing settings and sandbox globals, invalid updates
  fail-closed, and routing boot-gate semantics documented.
- This closes A2.2's Admin API edit acceptance; update spec/plan status links
  accordingly.

### M5 — Tests, docs and verification

- API tests:
  - role matrix: viewer/operator cannot create/update/delete (403); operator
    can enable/disable/reload; admin can CRUD; unauthenticated 401; YAML mode
    and store unavailable return 503.
  - create/update/delete/enable/disable for all five core kinds (plus extended
    M4 configs); version increments, history/tombstone, source/`updated_by`;
    conflict 409; missing 404; body/path id mismatch 422; PUT without `enabled`
    preserves disabled state.
  - fail closed: unknown/disabled refs (including disabled agents/workflows),
    bad workflow expressions, MCP transport errors, empty skill body, invalid
    sandbox refs, deleting/disabling default/last profile or referenced records
    — store and live snapshot unchanged and denied audit emitted.
  - reload success and induced failure via `last_error` (409, `persisted`/
    `applied` flags, last-good still served); reload and writes serialized by
    `write_lock`.
  - sanitization: validation/store/internal errors never echo inputs/env/secret
    refs/endpoints/exception internals; last_error sanitized.
  - audit allowed/denied includes actor, role, resource, method, path; no
    bodies/tokens/secrets leak.
  - PostgreSQL-gated tests for tombstone/history, advisory lock and app-state
    reload where available.
- Document endpoints, roles, error envelope/codes, apply-failure contract and
  no-upload rule in [`../build-deploy.md`](../build-deploy.md); update spec
  milestone/status links after implementation.
- Run `uv run pytest -q && uv run ruff check . && uv run mypy app`; regenerate
  wiki index and append a log entry.

## Acceptance — definition of done

- [x] Agents/workflows/MCP/skills/sandbox profiles can be created/edited/
      deleted (admin) and enabled/disabled (operator), and
      `POST /api/registry/reload` works (operator), all with explicit RBAC;
      extended configs are writable through the M4 endpoints.
- [x] Writes follow the shared-lock validate → resolve → persist → reload/apply
      → audit path; validation failures fail closed with no store or live
      snapshot change (including disabled-record refs and sandbox default/last
      profile rules).
- [x] Reload failures are detected via `manager.last_error` under the shared
      lock and return 409 with explicit `persisted`/`applied` flags; last-good
      live snapshot is retained.
- [x] Create/update/enable/disable/delete are versioned and attributed
      (tombstone history for deletes), audited with no secrets/raw bodies, and
      use one sanitized error envelope shared with A3.
- [x] Omitted `enabled` is preserved on PUT; sandbox-profile enable/disable is
      resolved; skill write shape matches the model; agent/workflow applies
      update live registries and trigger routing index rebuild.
- [x] JSON-only API with no file upload / arbitrary code path; store-unavailable
      deployments fail closed with 503; tests, ruff, mypy and wiki lint green.
