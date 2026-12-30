---
created: 2026-12-24
type: plan
status: implemented
summary: Phase 5 / A6 Brass Section Web UI implementation plan — Angular SPA + local Talos BFF, AWS-Console-style Config/Monitor/Chat service shell, delivered Config Console first, Monitor next, native Chat last (implemented; optional enhancements postponed).
---

# Brass Section Web UI (Phase 5 / A6) — implementation plan

Status: implemented — Brass Section Web UI v1 is considered ready in its current state. Phases 0–2, Phase 3 Monitor and Phase 4 Chat are complete, including admin approvals, audit feed, Langfuse trace links, user-scoped conversation history, streaming chat and inline approvals. Remaining Talos deployment verification and Phase 5 optional enhancements are postponed as future improvements and are not required for v1 readiness. See [`brass-section-web-ui-phase-2.md`](brass-section-web-ui-phase-2.md), [`brass-section-web-ui-phase-3.md`](brass-section-web-ui-phase-3.md) and [`brass-section-web-ui-phase-4-chat.md`](brass-section-web-ui-phase-4-chat.md).
Architecture analysis, stack choices, open-question answers and API gap details live in
[`../research/brass-section-web-ui.md`](../research/brass-section-web-ui.md).

Implements the Web UI concept from [`../../raw/02-brass-section.md`](../../raw/02-brass-section.md)
against the control plane in
[`../specs/admin-control-plane.md`](../specs/admin-control-plane.md) §6, D-07,
D-27, D-28, D-45, and decisions D-56/D-57.

Related: [`../research/brass-section-web-ui.md`](../research/brass-section-web-ui.md);
[`../specs/admin-control-plane.md`](../specs/admin-control-plane.md);
[`admin-api-read.md`](admin-api-read.md);
[`admin-api-write.md`](admin-api-write.md);
[`workflow-cancellation.md`](workflow-cancellation.md);
[`../brassctl.md`](../brassctl.md);
[`../approvals.md`](../approvals.md);
[`../../decisions.md`](../../decisions.md) D-07, D-13, D-27, D-28, D-45, D-56, D-57.

## Goal

Deliver a local-only web UI for Brass on the Talos cluster: an Angular SPA behind a
thin BFF, presented as AWS-Console-style services (`Config`, `Monitor`, `Chat`) over
the single Brass backend. Implementation starts with the **Config Console** — a left
pane listing all component types (Workflows, Agents, Scripts, Skills, MCP Servers,
Sandbox Profiles, plus extended settings) and a right pane with list, detail tabs and
settings — followed by Monitor and finally native Chat.

## Scope

In scope:

- Angular SPA (standalone components, Signals, typed Reactive Forms, lazy routes,
  centralized theme tokens) with a shared shell: header, service switcher, health
  indicator, user/role menu.
- Local-only `brass-web` BFF pod: serves static SPA, local accounts from a Kubernetes
  Secret, `HttpOnly; Secure; SameSite=Lax` cookie sessions, CSRF header, server-side
  Brass token + identity injection, unbuffered SSE passthrough, NetworkPolicy keeping
  Brass cluster-internal (D-56).
- `Config` service (built first): status/registry overview, left component-type pane,
  right generic list/table (search, `enabled` filter, client pagination, `Actions`
  dropdown, role-gated buttons), per-kind detail/edit tabs with structured forms,
  synchronized CodeMirror YAML tab, typed-ID delete confirmation, enable/disable,
  global Reload Registry, `persisted`/`applied` error handling.
- `Monitor` service: active/recent runs with cancel (A5.5), pending approvals queue,
  health/reload errors, audit/ops feed, Langfuse deep links.
- `Chat` service (built last): conversation sidebar/history, streaming chat over
  existing `POST /v1/chat/completions` SSE, markdown/code rendering, agent/workflow/
  model picker, inline Approve/Deny (D-45) or fallback link, per-message trace links.
- Minimal Brass API additions: `GET /api/me`, conversation list/messages, routable
  picker metadata, approvals queue/decision + push/poll, `GET /api/<kind>/{id}/history`,
  `POST /api/<kind>/validate`, admin monitor/run endpoints.

Out of scope (later/optional):

- OIDC/SSO, internet exposure, multi-replica session persistence.
- Draft/publish or multi-resource batch staging beyond `enabled: false`.
- Rebuilding Langfuse trace/eval UI inside Angular.
- Server-side `?q=&limit=&offset=` pagination until lists exceed ~200 items.
- Native Chat attachments/tool-call richness and the Open WebUI replace/coexist
  decision.

## Architecture

- **One backend, one API owner:** all endpoints stay in Brass (`/api/*` admin,
  `/v1/*` chat, later `/api/monitor/*`); services are UI/UX areas only, not separate
  backends (D-56, D-57).
- **Local-only deployment:** LAN ingress with internal TLS → `brass-web` pod
  (Angular static + BFF) → cluster-internal Brass Service; no internet access.
- **One session → both identities:** BFF maps local login to chat actor
  (`UserContext.user_id`) and admin role (`AdminPrincipal`) so regular chat users
  never receive admin tokens.
- **Stack:** Angular + Material/CDK (or PrimeNG) theme tokens, CodeMirror 6 YAML tab,
  fetch-stream SSE chat client, generated TypeScript client from `/openapi.json`,
  DAG viewer via `@xyflow/angular` or Dagre/SVG.

## Phases

### Phase 0 — Foundations (~1 week)

- Add `GET /api/me` returning `{ id, role, actor }` (`AdminRole.VIEWER`).
- Add `GET /api/<kind>/{id}/history` exposing `RegistryStore.history()` (used Phase 2).
- Add `POST /api/<kind>/validate` dry-run candidate validation (for YAML tab).
- Angular workspace + shell (header, service switcher with Config active and
  Monitor/Chat placeholders, theme tokens) + typed OpenAPI client.
- `brass-web` BFF pod on Talos: static serving, local login/session cookie, token
  injection, SSE passthrough, network policy; initially admin/operator accounts only.
- Dependency: A4 admin write API must be in place before Phase 1 CRUD.

Exit: local admin logs in via BFF, sees the shell with identity/role, and a proxied
request reaches Brass.

### Phase 1 — Config Console MVP (A6.1, ~2–3 weeks)

- `/config/*` admin-gated AWS-style layout: persistent left pane with component types
  (`Workflows`, `Agents`, `Scripts`, `Skills`, `MCP Servers`, `Sandbox Profiles`, plus
  `Prompts`, `Model Aliases`, Routing/Sandbox/Security Settings); right pane for the
  selected type.
- Overview from `/api/status` + `/api/registries`.
- Reusable generic table: search, `enabled` filter, client pagination, `Actions`
  dropdown, role-gated buttons (`viewer` read-only, `operator` enable/disable/reload,
  `admin` CRUD).
- Drill-down detail view tabs: structured forms/settings per kind + CodeMirror YAML tab
  + typed resource-ID delete confirmation; warn when disabling referenced items;
  `persisted`/`applied` banner, `409 reload_failed` handling, global Reload Registry.

Exit: admins manage all core and extended configs in the UI with role-correct behavior.

### Phase 2 — Rich Config Console (A6.2 config part, ~1–2 weeks)

- Workflow DAG visualizer alongside node/edge forms (branch conditions, parallel
  `read_only`, approval nodes).
- **Versions** history/rollback tab using `GET /api/<kind>/{id}/history`.
- "Used by" dependency links and disable/delete impact warnings.
- Markdown editor/preview with runtime caps for Skills, Prompts and Scripts.
- Agent resolved-resource chips and routing metadata.

Exit: DAG, history, dependency checks and markdown editing work from Config.

### Phase 3 — Monitor Service (A6.2 monitor part, ~1 week)

- Dependency: A5.5 workflow cancellation & active-runs API/CLI
  ([`workflow-cancellation.md`](workflow-cancellation.md)), admin approvals endpoints
  (`AdminRole.OPERATOR`), recent runs endpoints (`AdminRole.VIEWER`).
- `/monitor/*`: active/recent runs with cancel, pending approvals queue, system
  health/reload errors, audit/ops feed, Langfuse trace deep links.

Exit: operator can inspect and cancel active runs and see pending approvals from the UI.

### Phase 4 — Chat Service (later, ~2 weeks)

- Dependency: conversation list/messages read endpoints, routable agents/workflows/
  models metadata, approvals queue/decision + push/poll mechanism (D-45,
  [`../approvals.md`](../approvals.md)).
- `/chat/*` user-facing route: conversation sidebar, streaming chat over existing
  `POST /v1/chat/completions` SSE, markdown/code rendering, error and cancellation
  states, agent/workflow/model picker.
- Inline Approve/Deny (or Brass-hosted fallback link), per-message Langfuse trace
  links; extend BFF login to regular local chat users.

Exit: a local user holds a real conversation with Brass end-to-end without Open WebUI,
with history persisting per user and approvals resolvable in the UI.

### Phase 5 — Postponed / later improvements

Postponed — not part of Web UI v1 readiness; treat these as future improvements.

- Chat attachments, richer tool-call rendering, decide whether Chat replaces or
  coexists with Open WebUI.
- Delete chat conversation from the Chat UI sidebar with confirmation (the
  backend `DELETE /api/conversations/{conversation_id}` endpoint and typed
  `ApiClient.deleteConversation()` already exist; the sidebar action is not
  wired yet).
- Server-side `?q=&limit=&offset=` pagination/search when lists exceed ~200 items.
- OIDC/SSO if an IdP is added to the cluster; possible backend split per service.
- Remaining Talos deployment verification for the Config, Monitor and Chat
  services (tracked in the Phase 3 and Phase 4 plans).

## Verification

- Wiki lint + tests for each new Brass API addition (RBAC, error envelope, audit).
- BFF integration checks: login cookie attributes, CSRF rejection, token never exposed
  to browser, SSE chunk streaming + disconnect cancellation, NetworkPolicy isolation.
- UI role smoke tests (`viewer`/`operator`/`admin`) and create/edit/delete/YAML
  round-trips against a test registry; Playwright visual check of key screens.
- Talos deploy check (postponed): LAN ingress → `brass-web` → Brass reachable,
  Brass not directly reachable from LAN.
