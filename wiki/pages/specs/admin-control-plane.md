---
created: 2026-12-09
type: spec
status: proposed
summary: Single plan for the admin/management side — ordered as authn/authz → Admin API → brassctl → Web UI, with a two-layer authorization model and API/CLI/UI scope.
---

# Admin control plane — single plan

This is the **single source of truth** for Brass's management/admin side. Other
documents link here instead of restating it.

Related: [`../architecture.md`](../architecture.md) §10 (API), §11 (security),
§14 (extensibility); [`../research/agent-registration.md`](../research/agent-registration.md);
[`../research/brassctl-cli.md`](../research/brassctl-cli.md); decisions D-07, D-13,
D-27, D-28.

## 0. Does the Admin API need authentication and authorization?

**Yes — both.**
- **Authentication** = *who* is calling (identity).
- **Authorization** = *is this caller allowed to perform this admin action* (RBAC).

The Admin API is the only authoritative write path (D-07), so it must reject
unauthenticated callers and forbid non-admin mutations. This is distinct from the
*what operations exist* question (config CRUD vs operational actions, §4):
authentication/authorization are the gate; the operations are the content.

## 1. The plan (order)

1. **Authentication + authorization** (two layers; §2). *First* — nothing else is
   safe to expose before this.
2. **Admin API** — the authoritative write path (§3). *Second* — the CLI and UI
   are clients of it.
3. **`brassctl`** — thin CLI over the Admin API + offline validate (§5).
4. **Brass Section Web UI** — separate management app over the same API (§6).

Why this order: `brassctl` and the UI are *clients*; they need a safe API beneath
them. YAML + git stays the source of truth now; the API becomes the write path
once registries are DB-backed.

## 2. Authorization — two layers

### 2.1 Request-time (end user)
- **Identity**: D-13 — Open WebUI forwarded `X-OpenWebUI-User-*` + shared bearer →
  `UserContext`; shaped so OIDC can feed it later.
- **Authorization**: is this user allowed to use this agent / MCP tool / RAG
  source? Enforced in the request path *before* tool execution or retrieval.
- Today: request-time bearer auth + agent/tool policy are implemented (Phase 4.5,
  see [`../plans/phase-4-knowledge-tools.md`](../plans/phase-4-knowledge-tools.md));
  admin RBAC/Admin API (§2.2/§3) are still planned.

### 2.2 Control plane (admin/operator)
- **Authentication**: admin clients present a bearer token (later OIDC).
- **RBAC roles**: `viewer` (read), `operator` (enable/disable, reload),
  `admin` (create/edit/delete, policy).
- **Enforced on every `/api/*` mutation** and audited (who, what, when).

Both layers share one policy vocabulary but apply to different actors: end users
(§2.1) vs admins (§2.2).

## 3. Admin API

- **Authoritative write path (D-07)**: validate → resolve references → write/enable
  → embed (for agents) → audit. Versioned. **No arbitrary code upload.**
- **Entities**: agents, MCP servers, skills (later: model aliases); plus
  registry/status inspection.
- **Endpoints (sketch)** — names, not final:
  - `GET/POST/PUT/DELETE /api/agents`, `/api/agents/{id}/enable|disable`
  - `GET/POST/PUT/DELETE /api/mcp`, `.../enable|disable`
  - `GET/POST/PUT/DELETE /api/skills`, `.../enable|disable`
  - `GET /api/registries` (read-only inspection)
  - `POST /api/registry/reload`
  - `GET /api/status`
- **Requires authentication + authorization** (§2.2).
- **Storage**: YAML in git now (read-only at boot); PostgreSQL when registries
  are DB-backed — then the API is the writer and git becomes seed/GitOps.

## 4. "Manage configs" vs "manage Brass itself"

This is the *scope* of operations (the content behind the auth gate):

- **Config CRUD**: create/edit/enable/disable/delete agents, MCP servers, skills.
- **Operational**: registry reload, enable/disable agents (runtime), later
  reconcile/sync.
- **Inspection (read-only)**: health, registries, routes, traces/evals (later).

"Manage Brass itself" = the operational + inspection set, not just config files.

## 5. `brassctl`

- Thin client over the Admin API; **offline `validate`** for CI/pre-commit
  (D-08, [`../research/brassctl-cli.md`](../research/brassctl-cli.md)).
- Commands: `agents|mcp|skills validate|apply|list|get|enable|disable|delete`,
  `registry list`, `status`, `config set-endpoint|login`.
- Authenticates with the admin credential; the API re-validates and is the only
  component that commits state.

## 6. Brass Section Web UI (new app)

- A **separate** management app (not Open WebUI); a thin client over the Admin API.
- Forms over **validated records only** — never arbitrary code.
- Scope: browse/edit agents/MCP/skills, enable/disable, view status/registries;
  later traces/evals. No direct DB or YAML writes.

## 7. Source of truth & GitOps

- **Now**: YAML in git (`config/agents`, `config/registries`, `config/skills`),
  loaded at boot; registries are implemented but not yet wired (Phase 2 M1–M3).
- **Later**: DB-backed registries; the Admin API is authoritative; the file
  watcher / git remain a declarative path; `brassctl` offline validate in CI.
- Always preserve **registration ≠ assignment ≠ authorization** (§11).

## 8. Milestones

- **A0 — Enforce request identity.** Shared-bearer check + `UserContext` from
  `X-OpenWebUI-User-*` (D-13). *Acceptance:* unauthenticated calls rejected;
  identity available in state/traces.
- **A1 — Authorization.** Request-time policy (§2.1) + admin RBAC (§2.2).
  *Acceptance:* non-admin `/api/*` mutations rejected; per-user agent/tool rules
  enforced; decisions audited.
- **A2 — Admin API (read).** `GET /api/agents`, `/api/registries`, `/api/status`.
  *Acceptance:* authenticated viewers can inspect; others 401/403.
- **A3 — Admin API (write).** Agents/MCP/skills create/edit/enable/disable/delete
  with validate → resolve → audit. *Acceptance:* invalid refs fail closed;
  changes versioned and audited; (embed on agent apply).
- **A4 — `brassctl`.** Thin client + offline validate. *Acceptance:* apply/list/
  enable/disable work against the API; CI validate passes/fails correctly.
- **A5 — Web UI.** Forms over the API. *Acceptance:* no code upload path; all
  writes go through the authorized API.

## 9. Non-goals / timing

- **Roadmap phase: Phase 6 — Production readiness** (§15: "Add authentication and
  authorization" + "Add administrative management capabilities"). Request-time
  *resource* authorization is Phase 4 ("Implement resource authorization"); this
  spec covers the control-plane slice.
- **Not part of Phase 1/2 core.** Admin is its own track, taken after the runtime
  is alive. This resolves the MVP-vs-Phase-6 wording in
  [`../research/agent-registration.md`](../research/agent-registration.md): its
  "MVP" column means *first surface to build within the admin track*, not
  platform Phase 1.
- No arbitrary code upload; no direct DB/YAML writes from CLI/UI; no admin
  endpoints before A0/A1.
