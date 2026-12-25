---
created: 2026-12-17
type: research
status: proposed
summary: Feasibility analysis, Config-first Angular architecture (Config/Monitor/Chat service shell), AWS-style left component pane, local BFF auth, API/UX gaps, and phased roadmap for the Brass Section Web UI (Phase 5 / A6).
---

# Brass Section Web UI — Angular Architecture & Feasibility

Analysis of the Web UI concept in [`../../raw/02-brass-section.md`](../../raw/02-brass-section.md) against the Brass Section control-plane architecture ([`../specs/admin-control-plane.md`](../specs/admin-control-plane.md) §6, D-07, D-27).

**Config Console first, native Chat last.** Implementation starts with the Config Console — an AWS-Console-style layout with a left pane listing all component types (Workflows, Agents, Scripts, Skills, MCP, Sandbox Profiles, etc.) and a right pane with list, detail tabs, and settings. Monitor and native Chat (the long-term goal of replacing Open WebUI) follow in later phases.

Related: [`../plans/brass-section-web-ui.md`](../plans/brass-section-web-ui.md); [`../specs/admin-control-plane.md`](../specs/admin-control-plane.md); [`../plans/admin-api-read.md`](../plans/admin-api-read.md); [`../plans/admin-api-write.md`](../plans/admin-api-write.md); [`brassctl-cli.md`](brassctl-cli.md); [`../as-built-architecture.md`](../as-built-architecture.md); [`../../decisions.md`](../../decisions.md) D-07, D-13, D-27, D-45, D-56, D-57.

## 1. Feasibility & Estimate

**Verdict: Very doable.** The AWS-Console mental model (single service shell, left entity navigation, searchable/paginated tables with an `Actions` menu, and multi-tab drill-down views with a synchronized YAML pane) fits Brass's persistent registry model (`A2.1`/`A2.2`) and Admin API (`A3`/`A4`) without architectural friction.

Assuming A4 (Admin API write endpoints) and the small Phase 0 API additions (§5) are in place:
- **Phase 0 — Foundations:** ~1 week (Angular workspace + shell + local BFF/auth, Config service scaffolding, typed OpenAPI client, `/api/me`).
- **Phase 1 — Config Console MVP (A6.1):** ~2–3 weeks for one developer (left component-type pane, AWS-style right pane with list tabs, detail/settings forms, create/edit/enable/delete + YAML tab across core and extended configs, role gating).
- **Phase 2 — Rich Config Console (A6.2 config part):** ~1–2 weeks (workflow DAG viewer, version history/rollback tab, cross-reference "Used by" view, Markdown editors).
- **Phase 3 — Monitor Service (A6.2 monitor part):** ~1 week (active/recent runs + cancel, approvals queue, health/reload errors, audit feed, Langfuse deep links).
- **Phase 4 — Chat Service (later):** ~2 weeks (conversation sidebar/history, streaming `/v1/chat/completions` chat pane, agent/workflow picker, inline approvals or fallback link).

## 2. Recommended Stack: Separate Angular SPA + Thin BFF/Proxy

Per [`../specs/admin-control-plane.md`](../specs/admin-control-plane.md) §6 and D-07, **Brass remains the single backend and authoritative write path**. The Web UI must never write directly to PostgreSQL or YAML files.

**Deployment is local-only** on the Talos cluster (LAN ingress, no internet access). One `brass-web` pod (Angular static assets + thin BFF) sits in front of the cluster-internal Brass Service; Brass is not exposed directly.

```mermaid
flowchart LR
    Browser["Browser (Angular SPA)<br/>LAN only"] -->|HTTPS + HttpOnly Session Cookie| BFF["brass-web BFF<br/>(static SPA + local login + auth proxy)"]
    BFF -->|Authorization: Bearer admin/api-token<br/>identity headers| Brass["Brass Section API<br/>(FastAPI · AdminRouter · Chat)"]
    Brass -->|validate · persist · reload · audit| PG["PostgreSQL<br/>(brass_registry_records)"]
    Browser -.->|Deep links to traceId| Langfuse["Langfuse UI"]
    BFF -.->|SSE passthrough, no buffering| Brass
```

**One backend, one API owner.** All endpoints stay in Brass (`/api/*` admin, `/v1/chat/completions` chat); the "services" are UI/UX areas in one Angular app, not separate backends or auth systems. Within Brass the API surfaces remain logically distinct:
- `/api/*` — admin control plane (`viewer`/`operator`/`admin` roles).
- `/v1/*` — OpenAI-compatible chat/orchestration API (end-user identity via trusted forwarded headers).
- Future `/api/monitor/*` — monitoring/approvals/run endpoints.

### 2.1 Local BFF Auth & Session Design

Brass currently has no browser login: `/v1` accepts static bearer tokens plus allowlisted Open WebUI forwarded identity headers (D-13), and `/api/*` accepts static `BRASS_ADMIN_TOKENS` (`principal:role:token`). No IdP exists, and none is needed for a local-only deployment.

**Choice: thin BFF with local accounts and an HttpOnly cookie session** (rejecting tokens-in-UI as unsafe):
- **Accounts:** local users in a Kubernetes Secret (`username`, password hash, role, display name) — e.g. one `admin` and optional regular chat users. No user-management UI in v1.
- **Login/session:** BFF login route sets `HttpOnly; Secure; SameSite=Lax` session cookie (session stored BFF-side, in-memory is acceptable for a single replica). CSRF token header on state-changing requests.
- **Token injection:** BFF looks up the session and attaches the Brass bearer token(s) server-side — chat API token plus trusted identity headers for `/v1/*`, and an admin token matching the user's role for `/api/*`. Regular chat users never get admin tokens.
- **Mapping:** one session resolves to both the Chat actor (`UserContext.user_id`, used for `actor:conversation_id` checkpoints/audit/Langfuse) and the admin role (`AdminPrincipal` for Config/Monitor UI gating).
- **Streaming:** BFF must pass SSE through unbuffered and propagate client disconnect so Brass cancellation works (`proxy_buffering off` / `X-Accel-Buffering: no` if NGINX-based).
- **Network boundary:** restrict the Brass Service to cluster-internal access (NetworkPolicy) so LAN clients cannot bypass the BFF. Internal ingress TLS for `*.lan.otakeessen.com` gives `Secure` cookies without internet exposure.
- **Future:** if an OIDC/IdP is ever added to the cluster, the BFF either grows OIDC support or is replaced by `oauth2-proxy`/Authelia without changing Brass.

### Angular Stack Choices
- **Framework:** Modern **Angular** (standalone components, Signals for local/filter/tab state, strict typed Reactive Forms, lazy-loaded feature routes per entity/service).
- **UI Component Library & Design System:** **Angular Material + CDK** (or **PrimeNG**) with a centralized CSS custom-property theme tokens file (`styles/tokens.scss`) for consistent spacing, density, status badges, and dark/light modes site-wide.
- **YAML Editor Tab:** **CodeMirror 6** (`@codemirror/lang-yaml`) or Monaco Editor, paired with `yaml` (`js-yaml` / `yaml` package) to keep form state and YAML view synchronized cleanly.
- **Chat Streaming & Markdown:** fetch-stream parsing of `POST /v1/chat/completions` SSE, Markdown + code rendering, conversation sidebar.
- **Workflow DAG Visualization:** **`@xyflow/angular`** or **Dagre + custom SVG / Cytoscape.js** for read-only (and later interactive) rendering of `WorkflowCard` nodes (`agent | branch | parallel | approval | transform`) and `$state` edges.
- **Typed API Client:** Generate TypeScript models/services directly from Brass's FastAPI OpenAPI schema (`/openapi.json`) via `openapi-typescript` or `ng-openapi-gen` so UI forms and DTOs (`RegistryRecordView`, `AdminStatusResponse`, `AdminErrorResponse`) never drift from `app/api/admin_models.py`.

### Why Separate Angular App (Not Django or FastAPI Monolith)
- **No duplicate backend:** Adding Django introduces a second Python backend and tempts ORM access to `brass_registry_records`, violating D-07.
- **Independent lifecycle:** UI assets can be rebuilt/deployed without restarting the agent orchestrator runtime.
- **Better fit for complex client state:** Synchronized structured form tabs + YAML edit pane + workflow graph rendering + future Monitor polling/SSE are natural in Angular and awkward in server-rendered templates.

## 3. Answers to Open Questions

### Q1: "Save" vs. "Save and Deploy"?
In [`../plans/admin-api-write.md`](../plans/admin-api-write.md), **every write validates, persists, and reloads live (`manager.reload()`) immediately** — there is no separate draft/staging table in PostgreSQL.

- **Recommendation for v1:** Use **Save (Validate & Apply Live)** combined with the **Enable / Disable** toggle (`enabled: false` lets admins stage a disabled agent/workflow/MCP/profile without exposing it to routing) and a global **Reload Registry** button.
- **Error clarity:** Surface A4's explicit `persisted` / `applied` flags in the UI toast/banner if a post-persistence reload fails (`409 reload_failed` — record saved in DB, last-good snapshot still running).
- **Future option (post-v1):** If multi-resource edits (e.g., creating an MCP server + skill + agent together) need staging before go-live, introduce an explicit draft/publish workflow or batch-apply endpoint later rather than complicating v1.

### Q2: Multiple Services in One UI?
**Use one Angular application with a top-level Service Switcher** (mirroring AWS Console's Services menu). The separation is UI/UX information architecture only — all services call the same Brass backend behind the BFF:

- **Shared shell:** Single header (app name, global search, service switcher, `GET /api/status` health indicator, logged-in principal/role menu), unified theme, and shared auth session.
- **Config Console layout (AWS-Console-style):** a persistent **left pane** listing all component types (Workflows, Agents, Scripts, Skills, MCP Servers, Sandbox Profiles, plus extended settings: Prompts, Model Aliases, Routing/Sandbox/Security Settings) and a **right main pane** that opens the selected type as a paginated/searchable list with an `Actions` menu; clicking an item drills down into tabs (settings/form, YAML, Versions, Used by).
- **Lazy-loaded feature areas (implementation order):**
  - `/config/*` — **Brass Config** (admin-gated, built first): the left component-type pane + right list/detail/tabs/settings described above, Registry Summary, and status from `/api/status`.
  - `/monitor/*` — **Brass Monitor** (admin-gated): Active/Recent Runs, Pending Approvals Queue, System Health/Reload Errors, Audit/Ops feed, deep links to Langfuse traces.
  - `/chat/*` — **Brass Chat** (user-facing, built last): conversation sidebar/history, streaming chat with markdown rendering, explicit agent/workflow/model picker, inline Approve/Deny for approvals (D-45), per-message trace links. Uses the existing `POST /v1/chat/completions` SSE.
- **Backend boundary:** Keep **Brass** as the single API behind the BFF (add `/api/monitor/*` endpoints to Brass later). Do **not** rebuild Langfuse's trace/prompt-eval UI inside Angular — link directly to Langfuse for trace trees and token-level debugging. A backend split per service remains possible later without changing the Angular shell, but is not part of v1.

## 4. Gaps Identified in the Initial Concept

### 4.1 Control-Plane & Security Gaps
1. **RBAC-aware UI (`viewer` / `operator` / `admin`):** Brass enforces three admin roles (`app/security/admin.py`). `viewer` sees read-only views; `operator` can only `enable`/`disable`/reload; `admin` can CRUD. Buttons (`Create`, `Edit`, `Delete`, `Enable/Disable`) must adapt to the caller's role.
2. **Missing `GET /api/me` (whoami) endpoint:** Currently neither A3 nor A4 returns the authenticated `AdminPrincipal` (`id`, `role`, `actor`). Add `GET /api/me` so the Angular app knows the caller's role and identity on load.
3. **Secret redaction in YAML view/edit:** A3 masks `env` values to `"***"` for `viewer` and `operator` (`app/services/registry_read.py`). Below `admin`, the YAML/form view must show read-only masked indicators; even for `admin`, forms should steer users toward `auth` / `secret_env` Kubernetes Secret references instead of inline `env` credentials.
4. **Browser session security:** Resolved by the local BFF design in §2.1 (HttpOnly cookie, server-side token injection, no Brass tokens in browser storage).

### 4.2 Missing Entities & System Views
The raw notes list `workflows, agents, skills, tools`, whereas Brass actually manages:
- **Core kinds:** Agents, Workflows, MCP Servers (`tools`), Skills, **Scripts**, **Sandbox Profiles** (`/api/sandbox-profiles`) — all listed in the Config Console left pane.
- **Extended configs (A2.2 / A4 M4):** Prompts, Model Aliases, Security Policy, Routing Settings, Sandbox Global Settings.
- **Home / Overview view:** Surface `GET /api/status` (`status: ok | degraded`, `registry_backend`, `last_reload_error`) and `GET /api/registries` counts prominently in the header/dashboard.

### 4.3 Missing Admin API Support for Requested UI Features
| UI Feature in `02-brass-section.md` | Current A3/A4 API State | Suggested Addition |
|---|---|---|
| **Chat conversation history** | Chat is stateless OpenAI-compatible SSE; LangGraph checkpoints exist but no list/messages read API | Add user-scoped conversation list + message-history endpoints for the Chat sidebar |
| **Chat agent/workflow picker** | Explicit-selection seam exists; no UI metadata endpoint | Expose routable agents/workflows/models list for the picker |
| **In-chat approvals** | Durable approvals proposed in [`../approvals.md`](../approvals.md); no push/poll channel to a Brass-hosted client | Add approvals queue/decision endpoints + SSE/poll for the Chat Approve/Deny UI |
| **Workflow run cancellation** | Runs in progress not listable/cancellable from UI | Add A5.5 workflow cancellation & active-runs API ([`../plans/workflow-cancellation.md`](../plans/workflow-cancellation.md)) |
| **Server-side pagination & search** | A3 returns full lists (`no pagination in v1`) | Client-side search/pagination works fine for <200 items; add `?q=&limit=&offset=` to A3 later if lists grow. |
| **YAML view & edit tab** | Admin API speaks JSON (`spec` dicts) | Convert YAML↔JSON in Angular, map `422 validation_failed` field paths back to form/YAML lines, and optionally add `POST /api/<kind>/validate` dry-run endpoint. |
| **Version history & rollback** | `brass_registry_record_versions` + `RegistryStore.history()` exist in DB layer, not exposed over HTTP | Add `GET /api/<kind>/{id}/history` (and optional rollback) in A4/A6 so each detail view can include a **Versions** tab. |
| **"Used by" / impact check before Delete** | A4 rejects referenced deletes with `409 conflict` | Add a lightweight references summary (or compute from `/api/agents` + `/api/workflows`) so the detail view shows dependencies before clicking Delete. |
| **Monitor: runs, approvals, logs** | Checkpoints (`checkpoints.py`), `brass_approvals`, and `brass.audit` logs exist, but have no admin read/queue endpoints (`approvals.py` uses end-user auth) | Add admin endpoints for pending/recent approvals (`AdminRole.OPERATOR`), recent workflow/checkpoint runs (`AdminRole.VIEWER`), and link traces to Langfuse. |

### 4.4 Entity-Specific Detail View Requirements
- **Workflows:** Render a read-only DAG graph alongside structured node/edge forms (`branch` conditions, `parallel` `read_only` flag, `approval` nodes).
- **Agents:** Show resolved resource links (clickable chips to MCP servers, skills, sandbox profile, prompt) and routing metadata (`keywords`, `examples`).
- **Skills & Prompts:** Provide a Markdown editor/preview with live character count against runtime caps (`_MAX_SKILL_CHARS = 4000`).
- **Destructive actions:** Require typed resource-ID confirmation (AWS Console style) for `Delete`, and warn when disabling an item referenced by enabled agents/workflows.

## 5. Suggested Delivery Roadmap (A6)

Ordered by dependency and delivery preference: Config Console first, Monitor next, Chat last.

1. **Phase 0 — Foundations (shell + local BFF + Config prerequisites):**
   - Add `GET /api/me` returning `{ id, role, actor }` (`AdminRole.VIEWER`).
   - Add `GET /api/<kind>/{id}/history` exposing `RegistryStore.history()` (`AdminRole.VIEWER`) (used from Phase 2).
   - Add `POST /api/<kind>/validate` (dry-run candidate validation without persisting) for the YAML edit tab.
   - Angular workspace + shell (header, service switcher with Config enabled and Monitor/Chat placeholders, theme tokens) + typed OpenAPI client.
   - `brass-web` BFF pod on Talos: static SPA serving, local login/session cookie, token injection, SSE passthrough, network policy keeping Brass cluster-internal (§2.1). Initially admin/operator accounts only.
   - **Dependency:** A4 admin write API must be in place before Phase 1 CRUD works.
2. **Phase 1 — Config Console MVP (A6.1):**
   - `/config/*` admin-gated with AWS-style layout: persistent **left pane** listing all component types (`Workflows`, `Agents`, `Scripts`, `Skills`, `MCP Servers`, `Sandbox Profiles`, plus extended `Prompts`, `Model Aliases`, Routing/Sandbox/Security Settings) and a **right pane** showing the selected type.
   - Right pane list view: Overview from `/api/status` + `/api/registries`; reusable generic table component (search, `enabled` filter, client pagination, `Actions` dropdown, role gating).
   - Drill-down detail view with tabs: structured settings/form panels per entity kind + CodeMirror YAML tab + typed Delete confirmation; `persisted`/`applied` banner, `409 reload_failed` handling, and global Reload Registry.
3. **Phase 2 — Rich Config Console (A6.2 config part):**
   - Workflow DAG visualizer alongside node/edge forms.
   - **Versions** history/rollback tab (uses `GET /api/<kind>/{id}/history`).
   - "Used by" dependency links and warnings before Delete/Disable.
   - Markdown editor/preview with runtime caps for Skills, Prompts, and Scripts.
4. **Phase 3 — Monitor Service (A6.2 monitor part):**
   - **Dependency:** A5.5 workflow cancellation & active-runs API/CLI
     ([`../plans/workflow-cancellation.md`](../plans/workflow-cancellation.md))
     plus admin endpoints for pending/recent approvals (`AdminRole.OPERATOR`) and recent runs (`AdminRole.VIEWER`).
   - `/monitor/*`: Active/Recent Runs with cancel, admin Approvals queue, System Health/Reload Errors, Audit/Ops feed, and Langfuse trace links.
5. **Phase 4 — Chat Service (later):**
   - **Dependency:** conversation list/messages read endpoints, routable agents/workflows/models metadata for the picker, and approvals queue/decision endpoints + push/poll mechanism (per [`../approvals.md`](../approvals.md), D-45).
   - `/chat/*` user-facing route: conversation sidebar, streaming chat pane over existing `POST /v1/chat/completions` SSE, markdown/code rendering, error and cancellation states.
   - Agent/workflow/model picker; inline Approve/Deny for approvals (D-45) or Brass-hosted fallback link; per-message Langfuse trace links.
   - Extend BFF login to regular local chat users (no admin role required).
6. **Phase 5 — Later / Optional:**
   - Chat attachments, richer tool-call rendering, and deciding whether native Chat replaces Open WebUI or coexists.
   - Server-side `?q=&limit=&offset=` pagination/search if lists exceed ~200 items.
   - OIDC/SSO if an IdP is added to the cluster; possible backend split per service if a service outgrows Brass's API.
