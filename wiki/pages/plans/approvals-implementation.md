---
created: 2026-12-15
type: plan
status: in-progress
summary: Implementation plan for durable approvals across Brass and homelab — PostgreSQL approval store, graph pause/resume, decision API, Open WebUI inline buttons as primary UX with configurable hosted-page fallback, and cluster rollout wiring.
---

# Approvals — implementation plan

Implements the design in [`../approvals.md`](../approvals.md) with decisions D-44
(PostgreSQL startup DDL, no interim store) and D-45 (Open WebUI inline buttons
primary, configurable hosted link/page fallback).

> **Implementation status (2026-12-16):** M0–M4 implemented on
> `feat/durable-approvals` (PG store, pause/resume, decision API, fallback page,
> Open WebUI plugin, tests); homelab M5 manifests/runbook on
> `feat/brass-approvals`. Remaining: build/pin the new Brass image, install the
> Open WebUI plugin in the cluster, and run the cluster smoke test.

Scope: durable human approval for `approval_required` tool calls and workflow
`approval` nodes. Authorization stays in `config/security.yaml` / `Authorizer`;
approval is the second, per-call human gate. Phase 5 moving security policy into
the Admin API/store is explicitly out of scope.

## 1. Target flow

1. An agent tool call or workflow approval node hits
   `Authorizer.requires_approval()`.
2. Brass creates a durable `pending` approval record (sanitized preview), emits
   `approval_requested` and `tool_execution_failed`/audit metadata, and pauses
   the run with `status: approval_required` without executing the tool.
3. The chat response carries:
   - **inline metadata** (`brass.approval` on non-stream JSON, plus a harmless
     content marker for streams) for the Open WebUI plugin (primary UX);
   - optionally a human-readable message and fallback link to
     `https://brass.lan.otakeessen.com/approvals/<id>#token=...&csrf=...` when
     `APPROVAL_FALLBACK_LINK=true` (tokens stay in the URL fragment, are never
     sent to server logs, and are scrubbed from traces/checkpoints; id-only GET
     returns no token values).
4. The user clicks **Approve**/**Deny** inline in Open WebUI (plugin) or on the
   fallback Brass page. Either path calls the same Brass decision API.
5. Brass validates auth/actor/expiry/single-use, records the decision, emits
   `approval_decided` + audit, consumes the decision, and resumes the run:
   - approved → the tool executes and the agent/workflow continues;
   - denied → the tool receives a clean "approval denied" error (or the
     workflow stops with `approval_required`).
6. Pending approvals expire after `APPROVAL_TTL_SECONDS` (default 600s); expired
   or already-decided requests fail closed and cannot be replayed.

## 2. Configuration and contract

### Brass settings (`app/config.py`, `.env.example`)

| Setting | Default | Purpose |
|---|---|---|
| `APPROVAL_BACKEND` | `durable` | `durable` = new store/flow; `webhook` = legacy synchronous `WebhookApprover` |
| `APPROVAL_TTL_SECONDS` | `600` | Pending approval lifetime |
| `APPROVAL_INLINE_BUTTONS` | `true` | Emit inline button metadata/marker for Open WebUI |
| `APPROVAL_FALLBACK_LINK` | `true` | Include hosted-page link in approval message |
| `APPROVAL_HTML_ENABLED` | `true` | Serve fallback HTML page |
| `APPROVAL_PUBLIC_URL` | `http://localhost:8000` | Base URL for fallback links (homelab: `https://brass.lan.otakeessen.com`) |
| `APPROVAL_URL` / `APPROVAL_TOKEN` | unset | Retained optional external webhook when `APPROVAL_BACKEND=webhook` |

### Response contract

- Non-stream chat JSON: add under `brass.approval`:
  `{id, status, server, tool, preview, expires_at, fallback_url, conversation_id, workflow_id, node_id}`.
- Stream SSE: keep OpenAI-compatible chunks; append a stable parseable marker
  in content (e.g. `<!-- brass:approval:<json> -->`) and optional human
  message/link. The plugin strips/replaces the marker before display.
- Approval detail API omits raw arguments and resume state; only sanitized
  `preview`, metadata, status, expiry, decision actor/reason.

### HTTP API (`app/api/approvals.py`)

| Route | Auth | Purpose |
|---|---|---|
| `GET /api/approvals?status=pending` | bearer + `UserContext` | Current actor's approvals (admin may inspect all) |
| `GET /api/approvals/{id}` | bearer + actor binding | Sanitized detail |
| `POST /api/approvals/{id}/decision` | bearer + actor binding (or admin role) | `{decision: approve\|deny, reason?}`; 409 already decided/expired; returns approval + resumed result summary |
| `GET /approvals/{id}?token=...` | link capability token | Minimal HTML fallback page (Approve/Deny forms) |
| `POST /approvals/{id}/decision` | link token + CSRF token | Form submission from fallback page; same decision/resume path |

Actor binding: the requesting actor (`user:<id>` / `service:<id>`) is stored on
the record; only that actor or an admin role may decide. Any API decision is
audited (`approval_decided`, no raw arguments/secrets).

## 3. Milestones

### M0 — Contract, config, sanitization

- Add settings above; update `.env.example` and deployment docs.
- Implement shared argument redaction in `app/security/approval.py` (or
  `app/services/redaction.py`): redact keys matching
  token/secret/password/key/auth/credential, mask `ghp_`/`github_pat_`/`pln_`/
  `ragt_`/Bearer-looking strings, truncate preview strings and total size.
- Define approval metadata serializer + marker format used by JSON, SSE and
  plugin; add unit tests for redaction/truncation/marker round-trip.
- Add DDL fixture and `TEST_DATABASE_URL` test pattern (follows
  `tests/test_persistence.py`).

### M1 — Persistent approval store (Brass)

- New `app/persistence/approvals.py`:
  - `ApprovalRecord` model and `ApprovalStore` interface.
  - `PostgresApprovalStore` using `DATABASE_URL` with one idempotent
    `ensure_schema()`: transaction + `pg_advisory_xact_lock`, additive table
    `approvals` and schema-version marker (D-44), called from `lifespan` and
    tests; no SQLite/in-memory production store.
  - Columns: `id` (UUID), `request_id`, `conversation_id`, `actor`,
    `agent_id`, `workflow_id`, `node_id`, `sandbox_id`, `server`, `tool`,
    `args_preview` JSONB, `args_digest`, `status`
    (`pending|approved|denied|expired|cancelled`), `created_at`, `expires_at`,
    `decided_by`, `decided_at`, `reason`, `consumed_at`, `continuation` JSONB
    (minimal resume snapshot), `link_token` hash/token metadata.
  - Atomic transitions: decide only `pending -> approved|denied` with expiry
    check and row lock; consume once; lazy expiry plus optional sweep;
    idempotent lookup by request signature for resumed runs.
- Wire store into `app/main.py` lifespan; build durable approver instead of
  fail-closed when `APPROVAL_BACKEND=durable`; keep `WebhookApprover` tests.
- Tests: schema repeatable/idempotent, create/list/get, actor scoping, expiry,
  double-decision conflict, single-use consume, redaction/no secret leakage.

### M2 — Pause/resume runtime (Brass)

- `DurableApprover` (or graph-aware wrapper) implements the existing `Approver`
  seam: on approval-required request, create/reuse pending record and raise an
  `ApprovalPending` signal instead of returning allowed/denied.
- `app/agents/generic.py` tool loop: catch/let `ApprovalPending` propagate (do
  not swallow as a tool error); do not execute tool; record tool audit outcome
  `approval_required`; pause with pending approval id.
- `app/orchestration/workflows.py`: workflow `approval` nodes use the same
  approver; `ApprovalPending` aborts the inner workflow cleanly after sandbox
  cleanup.
- `app/orchestration/graph.py`:
  - Catch `ApprovalPending` in `run_agent_node` / `run_workflow_node`; persist a
    minimal continuation snapshot (messages, route/explicit ids, user context,
    workflow id/node, stream flag) in the approval record; return
    `status="approval_required"`, `approval` payload, human message.
  - Resume helper builds a graph invocation on the same actor-scoped
    `thread_id` with the stored continuation and consumes the decided approval;
    approved runs execute the tool/continue, denied runs pass a tool error to
    the model (workflow stops with `approval_required`). Continuation carries an
    agent tool-loop cursor and workflow node progress so resumed runs skip
    already-completed steps; consumed/replayed signatures raise a conflict
    instead of creating another pending approval, and failed resumes are
    retryable via the same decision request.
  - Rationale for ending the run with continuation rather than relying solely
    on LangGraph `interrupt()`: the checkpointer deliberately drops `messages`
    (`CompactingCheckpointer`), so a resumed node would lose conversation state;
    the continuation snapshot keeps pause/resume robust for multi-step tool
    loops and inner workflow graphs. Keep the graph lifecycle/thread ids intact.
- `app/api/chat.py`: surface `approval` in non-stream `brass` object; for streams
  emit the marker/fallback text as the final chunk cleanly; include `status`
  metadata in traces. Do not treat `approval_required` as an error/403.
- Tests: tool loop pauses without calling tool; approve resumes and executes
  once; deny returns clean denial + model continuation; workflow approval node
  pauses/resumes; expiry between pause/decide; second approval after resume;
  event/audit fields; no secret in records/stream.

### M3 — Decision API + fallback page (Brass)

- Implement `app/api/approvals.py` routes and register router in `app/main.py`.
- Actor/role binding, expiry/409 handling, idempotent decisions, CSRF-safe HTML
  form with capability token (`link_token`) and escaped preview rendering
  (no raw HTML injection); decide endpoint triggers resume and returns a compact
  result (`status`, `final`, next approval if another pause occurs).
- Link tokens live only in the approval record/URL and are never logged; audit
  stores only actor/decision/reason/digest metadata.
- Tests: auth required on `/api/*`, actor mismatch 403, admin allowed, expired
  409, double decision 409, HTML escapes arguments, token/CSRF validation,
  link fallback toggle, resume response.

### M4 — Open WebUI inline buttons plugin (primary UX, Brass repo)

- New `integrations/openwebui/brass_approval_buttons.py` (Filter, companion to
  `brass_conversation_id.py`), plus docs in the file header matching existing
  install instructions.
- Spike first (timeboxed): verify Open WebUI v0.14 renders an HTML form/button
  block inside an assistant message without stripping it. The plugin renders an
  inline `<form method="post">` that submits directly to the Brass fallback
  decision endpoint (`/approvals/<id>/decision`) with the per-approval link and
  CSRF capability tokens included in the marker — no Brass bearer token is
  exposed to the browser or stored in Open WebUI. If stock v0.14 strips forms,
  keep the hosted fallback link (and consider an optional server-side function
  action in a follow-up).
- Plugin behaviour:
  - parse `brass.approval` marker from streamed/non-stream assistant content and
    strip the marker; render Approve/Deny buttons plus tool/server/sanitized
    preview/expiry; buffer split markers per stream key and flush/clear on
    completion;
  - preserve the hosted fallback link when `APPROVAL_FALLBACK_LINK=true`;
  - when `APPROVAL_INLINE_BUTTONS=false` or marker is absent, leave the Brass
    message/fallback link intact;
  - handle streamed markers split across chunks.
- Tests for marker parsing/rendering/stream transforms (pure helpers) and
  redaction; manual/cluster smoke for button click/resume; verify no secret
  values rendered.
### M5 — Homelab rollout (homelab repo)

- `infra/clusters/talos/apps/brass/configmap.yaml`: add
  `APPROVAL_BACKEND=durable`, `APPROVAL_TTL_SECONDS=600`,
  `APPROVAL_INLINE_BUTTONS=true`, `APPROVAL_FALLBACK_LINK=true`,
  `APPROVAL_HTML_ENABLED=true`,
  `APPROVAL_PUBLIC_URL=https://brass.lan.otakeessen.com`; update comments
  (webhook `brass-approval` is now optional legacy mode; no secret needed for
  durable approvals).
- `infra/clusters/talos/apps/brass/deployment.yaml`: bump pinned Brass image
  `sha-<commit>@sha256:<digest>` after release; keep optional webhook
  secretRef; update rollout notes. Existing CNPG `brass` DB/DATABASE_URL is
  reused; startup `ensure_schema()` creates the approvals table (no new DB,
  Service, or Ingress needed; fallback page uses existing LAN ingress).
- No new Open WebUI env/secret is required for the inline form path (the form
  posts directly to the Brass LAN URL with per-approval capability/CSRF tokens).
- Install `brass_approval_buttons.py` in Open WebUI Admin -> Functions (same
  workflow as the conversation-id filter; functions persist in the Open WebUI
  data PVC). If the spike confirms a supported filesystem/seed mechanism, add a
  ConfigMap/sync job instead; otherwise document the manual install in the
  homelab wiki.
- Rollout/verification: apply Brass config/image, confirm startup creates the
  approvals schema in CNPG; run a `sandbox__exec` approval smoke request via the
  `github_smoke`/sandbox path; test inline Approve/Deny, fallback link page,
  expiry, restart persistence, audit logs, and secret redaction. Update homelab
  docs/wiki with the operational runbook.
### M6 — Follow-ups (not required for first rollout)

- Risk-scoped approval policy (auto-allow read-only sandbox tools, per-agent/
  workflow scopes) and Phase 5 Admin API/store-managed policy edits.
- Optional approval lifetime UI/list for admins, expiry reminders, multi-approver
  roles, Slack/Telegram bots using the same decision API.

## 4. PR / branch sequence

1. **Brass PR 1:** M0 + M1 (config, redaction, Postgres approval store,
   `ensure_schema`, tests; keep legacy webhook path green).
2. **Brass PR 2:** M2 + M3 (pause/resume runtime, decision API, fallback HTML,
   chat metadata/stream marker, tests).
3. **Brass PR 3:** M4 Open WebUI plugin + docs/tests.
4. **Homelab PR:** M5 configmap/deployment/secret wiring, pin image, plugin
   install runbook; verify in cluster; no merge to `main` by agent.

## 5. Risks and mitigations

- **Open WebUI v0.14 inline-button support** — spike gated in M4; fallback link
  works standalone; do not weaken CSRF/actor checks to make buttons easy.
- **Message persistence/compaction** — continuation snapshot is stored in the
  approvals row and cleared on resume; test restart/resume and ensure no
  credentials enter snapshots or public payloads.
- **Replayed model calls on resume** — approval signature
  (`request_id/actor/agent/server/tool/args_digest/workflow/node`) is idempotent
  and single-use; approved action executes at most once; test double decisions
  and repeated resume calls.
- **Open WebUI strips inline HTML forms** — spike in M4; the hosted fallback
  link always remains and is LAN-only. Capability/CSRF tokens are per-approval,
  single-use and never logged; actor/expiry checks stay server-side.
- **No DB in local tests** — keep unit tests DB-free for non-approval paths;
  Postgres integration tests gated by `TEST_DATABASE_URL` per existing
  persistence tests; do not introduce a second persistent store (D-44).
