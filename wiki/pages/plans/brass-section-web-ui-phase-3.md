---
created: 2026-12-27
type: plan
status: implemented
summary: Phase 3 of the Brass Section Web UI — Monitor service with active/recent runs and cancellation, approvals queue, health/reload status, and remaining audit/Langfuse API gaps (Talos deployment verification postponed).
---

# Brass Section Web UI Phase 3 — Monitor Service

Parent plan: [`brass-section-web-ui.md`](brass-section-web-ui.md).

## Goal

Replace the Monitor placeholder with a working operations service over the existing
admin run API and approvals API, keeping role gating consistent with Config:
viewers read, operators cancel runs, admins decide approvals.

## Plan

- [x] **Service shell and tabs.** Build `/monitor` with Runs, Approvals and
  Health/audit tabs, refresh controls, status pills and role-aware action buttons.
- [x] **Runs tab.** List active/recent runs from `GET /api/runs?status=active|all`,
  open run detail from `GET /api/runs/{request_id}`, and add Cancel / Cancel all
  using `POST /api/runs/{request_id}/cancel` and `/api/runs/cancel-all` for
  operators/admins.
- [x] **Approvals tab.** List approvals from `GET /api/approvals?status=…&scope=…`,
  show tool preview/metadata, and add admin Approve/Deny actions with an optional
  reason via `POST /api/approvals/{id}/decision`.
- [x] **Approvals identity bridge (local BFF).** Route `/api/approvals*` through
  the BFF chat/user-context token with forwarded session identity, because the
  approvals routes use end-user `UserContext` auth rather than admin tokens.
- [x] **Health tab.** Surface `/api/status` health, version, registry backend,
  loaded flag, last reload error, signed-in role and active-run count.
- [x] **Audit/ops feed API.** Keep the last 500 structured audit records in a
  process-local ring buffer and expose `GET /api/audit?limit=&event=` (viewer
  role); the Health/audit tab renders the feed with event filtering.
- [x] **Langfuse trace links.** Run records now carry `trace_id`/`trace_url`
  (built from the configured Langfuse base URL), captured from the request trace
  and shown on run rows and run detail.
- [x] **Admin approvals API.** Add `/api/admin/approvals` list/get (viewer) and
  `/api/admin/approvals/{id}/decision` (admin) on the admin router so approvals
  work with admin bearer tokens, including the Talos `brass-web` setup; Monitor
  calls these admin routes.
- [ ] **Talos deployment (postponed).** Deploy the updated Brass + `brass-web`
  images to Talos and verify the Monitor tabs against the cluster. This is
  deferred as a future improvement and is not required for Web UI v1 readiness.
- [x] **Verification.** Angular build/tests, BFF tests and backend API tests.

## Outcome

Implemented Monitor runs, approvals and health/audit tabs in
`web/src/app/pages/monitor.*`, added typed API client methods, the admin
approvals API, the in-process audit feed endpoint, Langfuse trace IDs/URLs on
runs, and BFF `/api/approvals*` identity forwarding. The remaining Talos
deployment verification is postponed as a future improvement; Monitor is
complete for Web UI v1.
