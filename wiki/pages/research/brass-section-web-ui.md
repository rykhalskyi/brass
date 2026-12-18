---
created: 2026-12-17
type: research
status: proposed
summary: Feasibility analysis, Angular architecture, open-question answers, API/UX gaps, and phased roadmap for the Brass Section Web UI (Phase 5 / A6).
---

# Brass Section Web UI — Angular Architecture & Feasibility

Analysis of the Web UI concept in [`../../raw/02-brass-section.md`](../../raw/02-brass-section.md) against the Brass Section control-plane architecture ([`../specs/admin-control-plane.md`](../specs/admin-control-plane.md) §6, D-07, D-27).

Related: [`../specs/admin-control-plane.md`](../specs/admin-control-plane.md); [`../plans/admin-api-read.md`](../plans/admin-api-read.md); [`../plans/admin-api-write.md`](../plans/admin-api-write.md); [`brassctl-cli.md`](brassctl-cli.md); [`../as-built-architecture.md`](../as-built-architecture.md); [`../../decisions.md`](../../decisions.md) D-07, D-27, D-45.

## 1. Feasibility & Estimate

**Verdict: Very doable.** The AWS-Console mental model (single service shell, left entity navigation, searchable/paginated tables with an `Actions` menu, and multi-tab drill-down views with a synchronized YAML pane) fits Brass's persistent registry model (`A2.1`/`A2.2`) and Admin API (`A3`/`A4`) without architectural friction.

Assuming A4 (Admin API write endpoints) is in place:
- **MVP (A6.1 — Config Console):** ~2–3 weeks for one developer (shell, auth, RBAC guards, status dashboard, list/detail/create/edit/enable/delete + YAML tab across core and extended configs).
- **Rich Console + Monitor (A6.2):** +2–3 weeks (workflow DAG viewer, version history/rollback tab, cross-reference "Used by" view, Monitor service switch with approvals queue & active runs, Langfuse deep links).

## 2. Recommended Stack: Separate Angular SPA + Thin BFF/Proxy

Per [`../specs/admin-control-plane.md`](../specs/admin-control-plane.md) §6 and D-07, **Brass remains the single backend and authoritative write path**. The Web UI must never write directly to PostgreSQL or YAML files.

```mermaid
flowchart LR
    Browser["Browser (Angular SPA)"] -->|HTTPS + HttpOnly Session Cookie| Proxy["Thin BFF / Reverse Proxy<br/>(NGINX or lightweight auth proxy)"]
    Proxy -->|Authorization: Bearer admin-token<br/>/api/*| Brass["Brass Section API<br/>(FastAPI · AdminRouter)"]
    Brass -->|validate · persist · reload · audit| PG["PostgreSQL<br/>(brass_registry_records)"]
    Browser -.->|Deep links to traceId| Langfuse["Langfuse UI"]
```

### Angular Stack Choices
- **Framework:** Modern **Angular** (standalone components, Signals for local/filter/tab state, strict typed Reactive Forms, lazy-loaded feature routes per entity/service).
- **UI Component Library & Design System:** **Angular Material + CDK** (or **PrimeNG**) with a centralized CSS custom-property theme tokens file (`styles/tokens.scss`) for consistent spacing, density, status badges, and dark/light modes site-wide.
- **YAML Editor Tab:** **CodeMirror 6** (`@codemirror/lang-yaml`) or Monaco Editor, paired with `yaml` (`js-yaml` / `yaml` package) to keep form state and YAML view synchronized cleanly.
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

### Q2: Two Services in One UI ("Brass Config" + "Monitor")?
**Use one Angular application with a top-level Service Switcher** (mirroring AWS Console's Services menu):

- **Shared shell:** Single header (app name, global search, service switcher, `GET /api/status` health indicator, logged-in principal/role menu), unified theme, and shared auth session.
- **Lazy-loaded feature areas:**
  - `/config/*` — **Brass Config** (Agents, Workflows, MCP Servers, Skills, Sandbox Profiles, Prompts, Model Aliases, Routing/Sandbox/Security Settings, Registry Summary).
  - `/monitor/*` — **Brass Monitor** (Active/Recent Runs, Pending Approvals Queue, System Health/Reload Errors, Audit/Ops feed, deep links to Langfuse traces).
- **Backend boundary:** Keep **Brass** as the single API behind the proxy (add `/api/monitor/*` endpoints to Brass later). Do **not** rebuild Langfuse's trace/prompt-eval UI inside Angular — link directly to Langfuse for trace trees and token-level debugging.

## 4. Gaps Identified in the Initial Concept

### 4.1 Control-Plane & Security Gaps
1. **RBAC-aware UI (`viewer` / `operator` / `admin`):** Brass enforces three admin roles (`app/security/admin.py`). `viewer` sees read-only views; `operator` can only `enable`/`disable`/reload; `admin` can CRUD. Buttons (`Create`, `Edit`, `Delete`, `Enable/Disable`) must adapt to the caller's role.
2. **Missing `GET /api/me` (whoami) endpoint:** Currently neither A3 nor A4 returns the authenticated `AdminPrincipal` (`id`, `role`, `actor`). Add `GET /api/me` so the Angular app knows the caller's role and identity on load.
3. **Secret redaction in YAML view/edit:** A3 masks `env` values to `"***"` for `viewer` and `operator` (`app/services/registry_read.py`). Below `admin`, the YAML/form view must show read-only masked indicators; even for `admin`, forms should steer users toward `auth` / `secret_env` Kubernetes Secret references instead of inline `env` credentials.
4. **Browser session security:** Avoid storing long-lived `BRASS_ADMIN_TOKENS` bearer tokens in `localStorage` (XSS exposure). Place a thin BFF or auth proxy in front of Brass that exchanges credentials/OIDC into an `HttpOnly; Secure; SameSite=Lax` cookie, or adopt OIDC PKCE once Brass adds OIDC admin auth.

### 4.2 Missing Entities & System Views
The raw notes list `workflows, agents, skills, tools`, whereas Brass actually manages:
- **Core kinds:** Agents, Workflows, MCP Servers (`tools`), Skills, **Sandbox Profiles** (`/api/sandbox-profiles`).
- **Extended configs (A2.2 / A4 M4):** Prompts, Model Aliases, Security Policy, Routing Settings, Sandbox Global Settings.
- **Home / Overview view:** Surface `GET /api/status` (`status: ok | degraded`, `registry_backend`, `last_reload_error`) and `GET /api/registries` counts prominently in the header/dashboard.

### 4.3 Missing Admin API Support for Requested UI Features
| UI Feature in `02-brass-section.md` | Current A3/A4 API State | Suggested Addition |
|---|---|---|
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

1. **Pre-A6 API small additions (end of A4 / early A6):**
   - Add `GET /api/me` returning `{ id, role, actor }` (`AdminRole.VIEWER`).
   - Add `GET /api/<kind>/{id}/history` exposing `RegistryStore.history()` (`AdminRole.VIEWER`).
   - Add `POST /api/<kind>/validate` (dry-run candidate validation without persisting, optional but great for the YAML edit tab).
   - Add the A5.5 workflow run cancellation & active-runs API/CLI
     ([`../plans/workflow-cancellation.md`](../plans/workflow-cancellation.md))
     so the Monitor view can list and cancel active runs before A6 starts.
2. **A6.1 — Angular Core Console (Config MVP):**
   - Angular workspace + Material/PrimeNG theme tokens + BFF/NGINX reverse-proxy auth.
   - Left nav (`Overview`, `Agents`, `Workflows`, `MCP`, `Skills`, `Sandbox Profiles`, `Extended Config`).
   - Reusable generic table component (search, `enabled` filter, client pagination, `Actions` dropdown, role gating).
   - Detail/edit views with structured panels + CodeMirror YAML tab + typed Delete confirmation.
3. **A6.2 — Rich Inspection & Monitor Service:**
   - Workflow DAG visualizer, **Versions** history tab, and "Used by" dependency links.
   - Top-level **Service Switcher** (`Config` | `Monitor`), admin Approvals queue, recent runs view, and Langfuse trace links.
