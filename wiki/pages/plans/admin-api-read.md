---
created: 2026-12-17
type: plan
status: implemented
summary: Phase 5 / A3 Admin API read slice — viewer-authenticated inspection of agents, workflows, MCP servers, skills, sandbox profiles, registry summaries and status, backed by the persistent store and fail-closed RBAC.
---

# Admin API read (Phase 5 / A3) — implementation plan

Status: implemented 2026-12-17 — `RegistryRecordView`/list/summary/status
schemas and shared error envelope (`app/api/admin_models.py`), read service with
role-aware `env` redaction (`app/services/registry_read.py`), viewer-guarded
read routes (`app/api/admin_read.py`), lifespan `registry_backend` wiring, tests
and docs.

Implements the A3 read-only slice from
[`../specs/admin-control-plane.md`](../specs/admin-control-plane.md) §3/§8.
Exposes authenticated `viewer` inspection over the PostgreSQL registry store
with the existing admin RBAC guard, no writes and no successful-read auditing.

Related: [`../specs/admin-control-plane.md`](../specs/admin-control-plane.md);
[`admin-control-plane-rbac.md`](admin-control-plane-rbac.md);
[`admin-registry-store.md`](admin-registry-store.md);
[`admin-extended-config-store.md`](admin-extended-config-store.md);
[`admin-api-write.md`](admin-api-write.md);
[`../architecture.md`](../architecture.md) §10/§11/§15;
[`../../decisions.md`](../../decisions.md) D-07, D-28, D-42, D-43.

## Goal

Authenticated admin `viewer`s (and operator/admin) can inspect stored core and
extended registry records plus Brass status without image rebuilds. All routes
live on the admin router with an explicit role dependency; unauthenticated and
under-privileged callers get 401/403; store-backed reads fail closed when the
persistent store is not configured.

## Current state

- Admin RBAC foundation (A1) is implemented in `app/security/admin.py` and
  `app/api/admin.py`: `AdminRole`, bearer authenticator, `require_admin(...)`,
  `AdminRouter`/`admin_route` structural role guard, 401/403 handlers and admin
  audit events. `app/api/admin.py` currently registers **no** routes.
- A2.1/A2.2 implement `PostgresRegistryStore`
  (`app/persistence/registry.py`) with versioned records for all `RegistryKind`
  values, and `RegistryManager` (`app/services/registry_runtime.py`) with
  `current`, `last_error` and live registries.
- `app/main.py` wires `app.state.registry_store` and
  `app.state.registry_manager` only when `REGISTRY_BACKEND=postgres`; in `yaml`
  mode both are `None`.
- Request-time `/v1/models` and `/health` are not admin endpoints; admin
  inspection must not reuse end-user auth or forwarded `UserContext` roles.
- The approvals admin bypass `_is_admin()` in `app/api/approvals.py` remains on
  end-user auth (tracked follow-up, not part of A3).

## Scope

In scope:

- Read endpoints for core kinds (list + detail) and read-only registry
  inspection for every `RegistryKind` (core + extended configs).
- `GET /api/status` with version, backend, store/manager availability, load
  state, last reload error and record counts.
- RBAC: all A3 routes require `AdminRole.VIEWER` (hierarchy grants operator and
  admin too); explicit role declaration via `admin_route`.
- Fail-closed behavior when `REGISTRY_BACKEND != postgres` (store unavailable).
- Response models, error shapes and tests.

Out of scope (A4):

- Create/update/delete, enable/disable, `/api/registry/reload`.
- Extended config write endpoints and the approvals auth migration.

## Endpoints

All routes are registered on the existing `create_admin_router()` in
`app/api/admin.py` (or a small `app/api/admin_read.py` mounted on the same
admin router) with `role=AdminRole.VIEWER`.

| Method | Path | Role | Notes |
|---|---|---|---|
| `GET` | `/api/agents` | viewer | List stored agent records |
| `GET` | `/api/agents/{id}` | viewer | Single agent record |
| `GET` | `/api/workflows` | viewer | List stored workflow records |
| `GET` | `/api/workflows/{id}` | viewer | Single workflow record |
| `GET` | `/api/mcp` | viewer | List stored MCP servers |
| `GET` | `/api/mcp/{id}` | viewer | Single MCP server |
| `GET` | `/api/skills` | viewer | List stored skills |
| `GET` | `/api/skills/{id}` | viewer | Single skill |
| `GET` | `/api/sandbox-profiles` | viewer | List stored sandbox profiles |
| `GET` | `/api/sandbox-profiles/{id}` | viewer | Single sandbox profile |
| `GET` | `/api/registries` | viewer | Per-kind totals/enabled counts |
| `GET` | `/api/registries/{kind}` | viewer | Stored records for any `RegistryKind` |
| `GET` | `/api/status` | viewer | Service/registry health summary |

Semantics:

- **Source of truth:** store records, not the live snapshot. Reads include
  disabled records by default and expose `kind`, `id`, `spec`, effective
  `enabled` (the record's `enabled` column), `version`, `source`, `updated_by`,
  `created_at`, `updated_at`. Do **not** promise `spec.enabled`: not every spec
  model has that field (`SandboxProfile`, `SecurityPolicy`, etc.); individual
  specs are returned as stored alongside the effective record `enabled`.
- **Secret-bearing spec fields:** stored specs are not a secret vault, but
  free-form env maps can contain literals (`McpServer.env`, `SandboxProfile.env`).
  Reads are role-aware: `admin` gets the raw stored spec; `viewer`/`operator`
  get the same spec with `env` values redacted to `"***"` (keys preserved) for
  `mcp` and `sandbox_profile` records. Ref-only secret fields (`auth.*`,
  `secret_env.*`) are returned as references; values are never resolved or
  fetched from env/Secrets. A4 validation keeps secrets out of specs in favor of
  those refs.
- **List response:** `{"kind": "<kind>", "items": [<record>...], "total": N}`;
  optional `enabled: true|false` query filter; deterministic id ordering from the
  store. No pagination in v1 (registries are small); add later if needed.
- **Detail response:** the record object; 404 for an unknown id/kind.
- **`/api/registries`:** `{"backend": "postgres", "items": [{"kind": ...,
  "total": N, "enabled": M}]}` across every `RegistryKind` (extended configs
  included). Counts come from one `list_records(kind, include_disabled=True)`
  call per kind (registries are small), which yields both total and enabled;
  no seed summary in v1 because the store exposes only `has_seed(name)` (no
  timestamp/listing), and no new aggregate query is required.
- **`/api/status`:** `status`, `version`, `registry_backend`,
  `registry_store` (bool), `registry_loaded` (bool), `last_reload_error`
  (sanitized message or null) and `counts`.
  - `postgres` mode: `registry_store: true`; `registry_loaded` is true once
    `app.state.registry_manager.current` is available (snapshot installed);
    `counts` is the per-kind `{total, enabled}` map from the store;
    `last_reload_error` is the manager's sanitized last error.
  - `yaml` mode: `registry_store: false`; `registry_loaded` is true when the
    live YAML runtime registries are present (`app.state.registry` is set);
    `counts` is `null` (no store; do not fabricate store counts from live
    registries); `last_reload_error` is `null`.
  - status works in both modes so operators can diagnose a misconfigured
    deployment.
- **Store unavailable:** every store-backed endpoint returns 503 when
  `app.state.registry_store` is `None`; never silently falls back to
  image-baked YAML as an authoritative admin view.
- **Error envelope (shared with A4):** non-2xx JSON bodies are
  `{"error": "<machine_code>", "detail": "<optional human message>"}` — e.g.
  `{"error":"not_found","detail":"agent 'x' not found"}`,
  `{"error":"registry_store_unavailable"}`, `{"error":"validation_failed",
  "detail":"..."}`, `{"error":"conflict","detail":"..."}`. A4 apply/reload
  failures may add `persisted`/`applied` booleans. Existing 401/403 admin
  handlers keep their `{"error": "<message>"}` shape (no `detail`). Successful
  reads are not audited; denials are audited by A1.

## Milestones

### M1 — Read service and response schemas

- Add Pydantic response models (in `app/api/admin.py` or
  `app/api/admin_models.py`) for `RegistryRecordView`, list envelope,
  registry summary and status. Serialize timestamps as ISO-8601 UTC.
- Add a thin read service/helper that maps API resource names to
  `RegistryKind`, reads from `app.state.registry_store`, and produces record
  views. Validate `{kind}` path values against `RegistryKind` (unknown → 404).
- Pass the authenticated `AdminPrincipal` into the read service for role-aware
  spec redaction (`admin` raw; `viewer`/`operator` redact `env` values for
  `mcp`/`sandbox_profile`); never resolve secret refs.
- Defensive handling when the manager is absent or not loaded (`registry_loaded:
  false`) and when `last_error` is set; sanitize/truncate error text. Define
  YAML-mode status as above (`counts: null`, `registry_loaded` from live
  runtime presence).
- Keep one error-envelope helper so A3/A4 return the same
  `{"error","detail"}` shape and codes.

### M2 — Routes and RBAC wiring

- Register the core-kind list/detail routes, `/api/registries`,
  `/api/registries/{kind}` and `/api/status` on the admin router using
  `admin_route(..., role=AdminRole.VIEWER)`.
- Ensure `/api/status` does not require a store (useful in `yaml` mode) while
  store-backed routes return 503 when unavailable.
- Verify the existing app-level admin route guard test enumerates every new
  `/api/*` route and sees the viewer role dependency.

### M3 — Tests, docs and verification

- API tests (fake store and real app/TestClient where practical):
  - viewer/operator/admin can read; missing/invalid token 401; unset admin auth
    401; forwarded `X-OpenWebUI-User-*` headers are ignored; wrong token 401.
  - list includes disabled records and metadata (`version`, `source`,
    `updated_by`, timestamps) and effective record `enabled`; `enabled` filter
    works; detail 404 for unknown id; sandbox-profile/security policy specs
    without an `enabled` field still read correctly.
  - role redaction: admin sees `env` values for `mcp`/`sandbox_profile`;
    viewer/operator see masked values with keys preserved; secret refs are
    returned as references only.
  - `/api/registries` includes all `RegistryKind` values with total/enabled
    counts; `/api/registries/{kind}` works for core and extended kinds; unknown
    kind 404.
  - `/api/status` shape in postgres mode (`counts` map, loaded semantics) and
    yaml/no-store mode (`registry_store: false`, `counts: null`, loaded from live
    runtime); `last_error` surfaced when set and sanitized.
  - store-backed routes return 503 in yaml mode; error envelope consistent;
    successful reads emit no `admin_action` audit record; denied reads still
    emit A1 denial events.
- Document the read endpoints and roles in [`../build-deploy.md`](../build-deploy.md)
  and mark A3 status in the spec after implementation.
- Run `uv run pytest -q && uv run ruff check . && uv run mypy app`; regenerate
  the wiki index and append a log entry.

## Acceptance — definition of done

- [x] `GET /api/agents`, `/api/workflows`, `/api/mcp`, `/api/skills`,
      `/api/sandbox-profiles` (list + detail), `/api/registries`,
      `/api/registries/{kind}` and `/api/status` exist and are guarded by the
      admin RBAC (`viewer` minimum).
- [x] Authenticated viewers can inspect stored records (including disabled and
      version metadata, effective `enabled`) with secret-capable env values
      redacted below `admin`; unauthenticated callers get 401 and insufficient
      roles get 403.
- [x] Store-backed endpoints fail closed with 503 when the persistent store is
      unavailable; `/api/status` reports backend/store/load state accurately in
      both `postgres` and `yaml` modes, and A3/A4 share one error envelope.
- [x] No writes, no file uploads and no successful-read audit noise.
- [x] Tests, ruff, mypy and wiki lint green.
