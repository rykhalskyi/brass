---
created: 2026-12-09
type: spec
status: proposed
summary: Single plan for the admin/management side — ordered as authn/authz → persistent registry store (prerequisite) → Admin API → brassctl → workflow run cancellation (A5.5) → Web UI, with a two-layer authorization model and API/CLI/UI scope.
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
2. **Persistent registry store** — PostgreSQL-backed store seeded from YAML/git
   (§7), split into two slices:
   - **A2.1 core registry store** — agents, workflows, MCP servers, skills and
     sandbox profiles. *Prerequisite* — the Admin API write path cannot exist
     while registries are read-only files baked into the image.
   - **A2.2 extended config store** — security/approval policy, local prompts,
     model aliases, routing settings and sandbox global runtime settings, landed
     as a follow-up slice/PR after A2.1.
3. **Admin API** — the authoritative read/write path (§3). *Next* — the CLI and
   UI are clients of it.
4. **`brassctl`** — thin CLI over the Admin API + offline validate (§5).
5. **Workflow run cancellation & active-run control (A5.5)** — operator API/CLI
   to list, cancel, and cancel-all in-flight runs with sandbox/approval cleanup
   ([`../plans/workflow-cancellation.md`](../plans/workflow-cancellation.md)).
   Inserted before the UI so stuck runs can be stopped immediately without
   restarting Brass, and so A6's Monitor view has active-run control endpoints
   to call.
6. **Brass Section Web UI** — separate management app over the same API (§6).

Why this order: `brassctl` and the UI are *clients*; they need a safe API beneath
them, and the API needs a durable registry store. Run cancellation is an
operational control needed before exposing active-run/monitor controls in the
UI. YAML + git stays the source of
truth until the store lands; after that the API is the writer and git/YAML remain
seed/export/GitOps.

## 2. Authorization — two layers

### 2.1 Request-time (end user)
- **Identity**: D-13 — Open WebUI forwarded `X-OpenWebUI-User-*` + shared bearer →
  `UserContext`; shaped so OIDC can feed it later.
- **Authorization**: is this user allowed to use this agent / MCP tool / RAG
  source? Enforced in the request path *before* tool execution or retrieval.
- Today: request-time bearer auth + agent/tool policy are implemented (Phase 4.5,
  see [`../plans/phase-4-knowledge-tools.md`](../plans/phase-4-knowledge-tools.md));
  admin RBAC foundation is implemented (Phase 5 / A1, see
  [`../plans/admin-control-plane-rbac.md`](../plans/admin-control-plane-rbac.md));
  Admin API read/write endpoints (§2.2/§3) are implemented (A3/A4).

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
- **Entities**: agents, workflows, MCP servers, skills, sandbox profiles (later: model aliases);
  plus registry/status inspection.
- **Endpoints (sketch)** — names, not final:
  - `GET/POST/PUT/DELETE /api/agents`, `/api/agents/{id}/enable|disable`
  - `GET/POST/PUT/DELETE /api/workflows`, `.../enable|disable`
  - `GET/POST/PUT/DELETE /api/mcp`, `.../enable|disable`
  - `GET/POST/PUT/DELETE /api/skills`, `.../enable|disable`
  - `GET/POST/PUT/DELETE /api/sandbox-profiles`, `.../enable|disable`
  - `GET /api/registries` (read-only inspection)
  - `POST /api/registry/reload`
  - `GET /api/status`
- **Requires authentication + authorization** (§2.2) and the persistent
  registry store (A2.1; extended configs in A2.2).
- **Storage**: YAML in git now (read-only at boot); PostgreSQL-backed registry
  store is the prerequisite (A2.1, extended by A2.2) — the API is then the writer and git/YAML
  become seed/export/GitOps.

## 4. "Manage configs" vs "manage Brass itself"

This is the *scope* of operations (the content behind the auth gate):

- **Config CRUD**: create/edit/enable/disable/delete agents, workflows, MCP servers, skills, sandbox profiles.
- **Operational**: registry reload, enable/disable agents (runtime), later
  reconcile/sync.
- **Inspection (read-only)**: health, registries, routes, traces/evals (later).

"Manage Brass itself" = the operational + inspection set, not just config files.

## 5. `brassctl`

- Thin client over the Admin API; **offline `validate`** for CI/pre-commit
  (D-08, [`../research/brassctl-cli.md`](../research/brassctl-cli.md)).
- Commands: `agents|workflows|mcp|skills validate|apply|list|get|enable|disable|delete`,
  `registry list`, `status`, `config set-endpoint|login`.
- Authenticates with the admin credential; the API re-validates and is the only
  component that commits state.

## 6. Brass Section Web UI (new app)

- A **separate** management app (not Open WebUI); a thin client over the Admin API.
- Forms over **validated records only** — never arbitrary code.
- Scope: browse/edit agents/workflows/MCP/skills/sandbox profiles, enable/disable, view status/registries;
  later traces/evals. No direct DB or YAML writes.

## 7. Source of truth & GitOps

- **Now**: YAML in git (`config/agents`, `config/workflows`, `config/registries`,
  `config/skills`, `config/sandbox.yaml`) copied into the Brass image and loaded
  at boot — so card/profile changes require rebuilding the image.
- **Prerequisite (A2.1 core)**: PostgreSQL-backed registry store (use the
  existing CNPG database): versioned tables/records for agents, workflows, MCP
  servers, skills and sandbox profiles; schema migrations; idempotent
  import/seed from the current YAML/git files; validation through the existing
  registry models; atomic reload with last-good on error; rebuild routing index
  when agents/workflows change. Keep a YAML mode/config switch for local
  dev/tests.
- **Follow-up (A2.2 extended configs)**: extend the same store/Admin API to
  security/approval policy, local prompt definitions, model aliases, routing
  settings and sandbox global runtime settings. Keep secrets in env/Secret and
  preserve env overrides for deployment/bootstrap knobs.
- **Then**: the Admin API is authoritative; YAML/git remain seed, export and
  declarative GitOps paths; `brassctl` offline validate in CI.
- Always preserve **registration ≠ assignment ≠ authorization** (§11).

## 8. Milestones

- **A0 — Enforce request identity.** Shared-bearer check + `UserContext` from
  `X-OpenWebUI-User-*` (D-13). *Status:* implemented (request path).
  *Acceptance:* unauthenticated calls rejected; identity available in
  state/traces.
- **A1 — Authorization.** Request-time policy (§2.1) + admin RBAC (§2.2).
  *Status:* request-time policy implemented; admin RBAC foundation implemented
  ([`../plans/admin-control-plane-rbac.md`](../plans/admin-control-plane-rbac.md));
  Admin API routes must enforce it in A3/A4.
  *Acceptance:* non-admin `/api/*` mutations rejected; per-user agent/tool rules
  enforced; decisions audited.
- **A2.1 — Core registry store (prerequisite).** PostgreSQL-backed store for
  agents, workflows, MCP servers, skills and sandbox profiles, seeded from
  YAML/git; validation, versioning/audit, atomic reload and routing-index
  rebuild; YAML mode retained for local/tests. *Status:* implemented
  ([`../plans/admin-registry-store.md`](../plans/admin-registry-store.md)).
  *Acceptance:* Brass boots from and reloads the core store without image
  rebuild; invalid refs fail closed; last-good registry preserved on failed
  reload; admin edits persist across restarts; migration/seed is repeatable.
- **A2.2 — Extended config store (separate slice/PR after A2.1).** Add
  security/approval policy, local prompt definitions, model aliases, routing
  settings and sandbox global runtime settings to the persistent store. Same
  validation/versioning/audit/atomic-reload semantics; secrets stay in
  env/Secret; YAML/git remains seed/export. *Status:* store implemented
  ([`../plans/admin-extended-config-store.md`](../plans/admin-extended-config-store.md));
  Admin API write endpoints land in A4 M4
  ([`../plans/admin-api-write.md`](../plans/admin-api-write.md)).
  *Acceptance:* these configs load from the store with YAML fallback, can be
  edited through the Admin API without rebuilding the image, and failed reloads
  preserve last-good state.
- **A3 — Admin API (read).** `GET /api/agents`, `/api/workflows`,
  `/api/mcp`, `/api/skills`, `/api/sandbox-profiles`, `/api/registries`,
  `/api/registries/{kind}`, `/api/status`. *Status:* implemented
  ([`../plans/admin-api-read.md`](../plans/admin-api-read.md)).
  *Acceptance:* authenticated viewers can inspect; others 401/403.
- **A4 — Admin API (write).** Agents/workflows/MCP/skills/sandbox profiles
  and extended configs create/edit/enable/disable/delete with
  validate → resolve → persist → reload/apply → audit. *Status:* implemented
  ([`../plans/admin-api-write.md`](../plans/admin-api-write.md)).
  *Acceptance:* invalid refs fail closed with no store/live change; changes
  versioned (including delete tombstones) and audited; agent apply updates
  embeddings/index; apply failures keep last-good and are explicit; changes
  take effect without image rebuild.
- **A5 — `brassctl`.** Thin client + offline validate. *Status:* implemented
  ([`../plans/brassctl.md`](../plans/brassctl.md)). *Acceptance:* apply/list/
  enable/disable work against the API; CI validate passes/fails correctly.
- **A5.5 — Workflow run cancellation & active-run control (pre-UI).** Operator
  API + CLI to list active runs, cancel one, or cancel-all in-flight runs with
  sandbox/approval cleanup, audit and streaming-safe termination. *Status:*
  implemented ([`../plans/workflow-cancellation.md`](../plans/workflow-cancellation.md)).
  *Acceptance:* cancelling stops LLM/tool work promptly, deletes the sandbox
  Pod, prevents stale approval resume, is idempotent/audited, and leaves SSE
  OpenAI-compatible.
- **A6 — Web UI.** Forms over the API. *Acceptance:* no code upload path; all
  writes go through the authorized API.

Proposed lifecycle-management follow-ups (after the A5 control-plane slices):

- **Step 1 — workflow dependency teardown.**
  [`../plans/workflow-dependency-teardown.md`](../plans/workflow-dependency-teardown.md):
  derive a workflow's exclusive/shared/protected components from existing
  references, preview a cascade disable/delete plan, and apply it atomically
  through the Admin API and `brassctl` before any label-based bulk operations.
- **Step 2 — registry labels, selectors and bulk operations.**
  [`../plans/registry-labels-selectors.md`](../plans/registry-labels-selectors.md):
  add optional key/value labels to named records, label selector filtering and
  editing, and per-kind bulk enable/disable/delete/label actions with dry-run,
  plan digest, RBAC, atomic persistence and audit. Labels are metadata/selection
  only; ownership/safety remains reference-derived from step 1.

## 9. Non-goals / timing

- **Roadmap phase: Phase 5 — Production readiness & admin control plane**
  (D-42; §15: "Add control-plane authentication and authorization" + "Add
  administrative management capabilities"). Request-time *resource*
  authorization is Phase 4 ("Implement resource authorization"); this spec covers
  the control-plane slice.
- **Not part of Phase 1/2 core.** Admin is its own track, taken after the runtime
  is alive. This resolves the MVP-vs-Phase-6 wording in
  [`../research/agent-registration.md`](../research/agent-registration.md): its
  "MVP" column means *first surface to build within the admin track*, not
  platform Phase 1.
- **A4 prerequisite:** the core registry store (A2.1) must land before the
  Admin API read/write (A3/A4) so card/config changes do not require rebuilding
  the Brass image. A2.2 extends the store with additional configs in a separate
  slice/PR.
- No arbitrary code upload; no direct DB/YAML writes from CLI/UI; no admin
  endpoints before A0/A1.
