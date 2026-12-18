---
created: 2026-12-18
type: plan
status: proposed
summary: Phase 5 / A5.5 workflow run cancellation and active-run control — operator API/CLI to list, cancel, and cancel-all in-flight runs with sandbox/approval cleanup, audit, and streaming-safe termination before the Web UI.
---

# Workflow run cancellation (Phase 5 / A5.5) — implementation plan

Status: proposed 2026-12-18 — pre-UI operational improvement inserted between A5
(`brassctl`) and A6 (Web UI) in
[`../specs/admin-control-plane.md`](../specs/admin-control-plane.md).

Adds an operator control to inspect active runs and cancel a stuck or unwanted
run — or all active runs — without restarting the Brass pod.

Related: [`../specs/admin-control-plane.md`](../specs/admin-control-plane.md);
[`approvals-implementation.md`](approvals-implementation.md);
[`../workflows-and-sandboxes.md`](../workflows-and-sandboxes.md);
[`../brassctl.md`](../brassctl.md);
[`../research/brass-section-web-ui.md`](../research/brass-section-web-ui.md);
[`../../decisions.md`](../../decisions.md) D-07, D-14, D-27, D-28, D-45.

## Goal

When a workflow loops, stalls on a slow model, waits on an approval, or was
started by mistake, an operator can stop it immediately and deterministically:

- list active runs with enough context to identify the culprit;
- cancel a single run by `request_id` (or filter by conversation/workflow);
- cancel all active runs with one operator action;
- clean up sandbox pods, approval retention, and in-flight tasks;
- leave an auditable trail and terminate client streams cleanly.

Today `kubectl rollout restart deployment/brass` stops everything but is a blunt
instrument: it interrupts unrelated chats, restarts the control plane, and can
leave retained sandbox pods orphaned. Disabling a workflow with
`brassctl workflows disable <id>` only blocks new runs; it does not stop
in-flight runs.

## Current state

- Request handlers own in-flight `asyncio` tasks; workflows and agents run
  inside the chat request and are bounded only by `execution.max_iterations`
  and `timeout_seconds`.
- `SandboxManager` (`app/services/sandbox.py`) keeps a process-local session
  map plus `retain_until` tasks for paused approvals; Kubernetes sandboxes are
  Pods in `brass-sandboxes`.
- Durable approvals (`brass_approvals`) can pause a run and resume it from a
  later `POST /api/approvals/{id}/decision`; a pending approval also retains its
  sandbox until TTL expiry.
- There is no run registry, no active-run inspection/control API, and no
  `runs` command group in `brassctl`.

## Scope

In scope (v1, single Brass replica):

- In-process `RunManager` registry of active runs registered at request entry
  and removed in `finally`.
- Operator-authenticated run inspection/cancellation API.
- Cooperative cancellation of the request/workflow/agent task, including
  in-flight LLM/tool calls.
- Cleanup of sandbox sessions/pods, approval retention tasks, and pending
  approval records owned by the cancelled run.
- Streaming-safe termination (D-14: no custom SSE event protocol) and
  structured lifecycle/audit events.
- `brassctl runs list|cancel|cancel-all` commands and usage docs.

Out of scope:

- Persisting run history across Brass restarts or multi-replica routing (v2;
  see below).
- Pausing/resuming arbitrary runs (existing approval pause/resume remains the
  only pause mechanism).
- Disabling workflows for new traffic (already covered by `workflows disable`).
- Cancelling completed side effects (a pushed branch or opened PR is not
  rolled back; it is reported as already-performed).
- Web UI implementation (A6); A5.5 exposes the API the Monitor view will call.

## API sketch

All routes live under the Admin API, require authentication/authorization, and
use the existing JSON error envelope. `viewer` may list; `operator` or above may
cancel.

- `GET /api/runs?status=active[&workflow_id=...&conversation_id=...]`
  - Returns active (and optionally recent) runs.
- `GET /api/runs/{request_id}`
  - Returns one run record.
- `POST /api/runs/{request_id}/cancel`
  - Requests cancellation of one run; idempotent.
- `POST /api/runs/cancel-all`
  - Cancels every active run; idempotent.

Suggested run record:

```json
{
  "request_id": "chatcmpl-...",
  "conversation_id": "...",
  "workflow_id": "bug_fix",
  "agent_id": "developer",
  "actor": "user:...",
  "status": "running | waiting_approval | cancelling | cancelled | completed | failed | timeout",
  "sandbox_id": "...",
  "approval_id": null,
  "started_at": "...",
  "updated_at": "...",
  "cancel_requested": false
}
```

Cancel responses report what was actually cancelled:

```json
{"cancelled": 1, "request_ids": ["chatcmpl-..."], "skipped": []}
```

## Run tracking

- Add a small `RunManager` on `app.state` (created in lifespan, cleared on
  shutdown) holding `RunRecord` objects plus the owning `asyncio.Task`.
- Register a run as soon as a chat request resolves to an agent/workflow, before
  the graph starts; update status on approval pause/resume and terminal events;
  remove or mark terminal in `finally`.
- Track the sandbox session id returned by `SandboxManager.open` and the active
  approval id (if paused) on the run record.
- Keep v1 process-local. For multi-replica deployments, add a PostgreSQL
  `brass_runs` table with `cancel_requested` and a cooperative check
  (poll/LISTEN/NOTIFY); a pod-local API can only cancel tasks on its own
  replica.

## Cancellation semantics

- `cancel` marks the record `cancelling` and cancels the owning asyncio task;
  `cancel-all` iterates all active records.
- The request/graph/agent/workflow stack handles `asyncio.CancelledError`:
  - stop awaiting LLM/tool calls (httpx/OpenAI clients are async and
    cancellable);
  - close the sandbox session (delete the Kubernetes Pod) and cancel its
    `retain_until` task;
  - cancel or deny any pending approval records for the run so a later click
    cannot resume a cancelled run;
  - clear in-process continuation/retention state;
  - emit a terminal lifecycle event and audit action with `request_id`,
    `conversation_id`, `workflow_id`, `sandbox_id`, `approval_id`, actor, and
    outcome (no raw arguments or secrets).
- Cancellation is best-effort for external effects: local tool results are
  discarded, but a GitHub push/PR already completed remains and should be
  reported truthfully.
- Non-stream requests return a normal JSON response marked cancelled; streaming
  requests end with a normal terminal chunk + `data: [DONE]` (no custom SSE
  event, D-14). Cancellation details go to structured logs/Langfuse; the final
  content is a short "Run cancelled." message where content can still be sent.
- Concurrent cancel/decision races are idempotent: the approval store/run
  manager ensures a cancelled run cannot be resumed and a consumed approval
  cannot run twice.

## RBAC, audit and CLI

- RBAC: `viewer` can `GET /api/runs`; `operator` (and `admin`) can cancel; all
  actions go through `AdminRouter` role enforcement.
- Audit: `admin_action` or dedicated `run_cancel`/`run_cancelled` records include
  actor, request/conversation/workflow/sandbox ids and outcome.
- `brassctl`:
  - `brassctl runs list [--output json]`
  - `brassctl runs cancel <request_id>`
  - `brassctl runs cancel-all --yes`
  - reuse the same endpoint/token/exit-code conventions as existing commands.
- CLI prints a clear summary and exits non-zero on auth/transport/not-found
  errors; `run` commands use the Admin API only (no DB access).

## Pre-UI value

The Web UI research already lists active runs and a Monitor service
([`../research/brass-section-web-ui.md`](../research/brass-section-web-ui.md)
§4.3/§5). A5.5 provides the API those screens need before A6 starts:
active-run list, per-run cancel and cancel-all, with the same operator RBAC and
audit as the rest of the control plane.

## Milestones and acceptance

1. **M1 — Run registry + tracking.** Register/update/remove runs from chat,
   workflow, agent, sandbox and approval paths; unit tests for lifecycle state
   and cleanup.
2. **M2 — Cancel API + cleanup.** Implement `GET /api/runs`,
   `GET /api/runs/{request_id}`, `POST /api/runs/{request_id}/cancel`,
   `POST /api/runs/cancel-all`; RBAC + audit; cancel in-flight LLM/tool tasks;
   delete sandbox Pods; cancel approval retention/pending approvals; verify
   streaming and non-stream clients terminate cleanly.
3. **M3 — `brassctl` + docs.** Add `runs` command group, tests and wiki/CLI
   usage docs.

Acceptance:

- An operator can list active runs with workflow/sandbox/approval context.
- Cancelling a run stops further model/tool calls promptly, deletes its sandbox
  Pod, cancels its pending approval retention, and records an audit event.
- `cancel-all` cancels all active runs and returns the cancelled ids; repeated
  calls are idempotent and safe.
- A cancelled run cannot be resumed by approving a stale approval record.
- Streams remain OpenAI-compatible and terminate with `[DONE]`.
- `viewer` cannot cancel; unauthenticated/unauthorized callers get 401/403.
- Tests cover single cancel, cancel-all, approval race, sandbox cleanup, CLI
  exit codes and audit payloads.
