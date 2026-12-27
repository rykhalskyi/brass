---
created: 2026-12-27
type: plan
status: in-progress
summary: Phase 3 of the Brass Section Web UI — Monitor service with active/recent runs and cancellation, approvals queue, health/reload status, and remaining audit/Langfuse API gaps.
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
- [ ] **Audit/ops feed API.** Brass emits structured audit records to its logger
  only; add an admin read endpoint/ring buffer or log-backed source and wire it
  into the health/audit tab.
- [ ] **Langfuse trace links.** Add trace ID/URL metadata to run records (and a
  configured Langfuse base URL) so Monitor can deep-link to trace trees.
- [ ] **Talos deployment.** The Talos `brass-web` override currently has no chat
  token, so the approvals bridge needs either an admin approvals endpoint in
  Brass or a configured trusted identity client before approvals work there.
- [x] **Verification.** Angular build/tests and BFF tests.

## Outcome

Implemented Monitor runs, approvals and health tabs in `web/src/app/pages/monitor.*`,
added typed API client methods and BFF `/api/approvals*` identity forwarding, and
covered pure status helpers with tests. Audit feed, Langfuse trace links and the
Talos approvals auth path remain tracked above.
