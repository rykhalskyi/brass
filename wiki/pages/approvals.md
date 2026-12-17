---
created: 2026-12-15
type: overview
status: in-progress
summary: Approval architecture — current fail-closed webhook seam and policy, its limitations, and a proposed durable in-chat approve/deny flow with buttons and resume.
---

# Approval architecture

This page documents how approvals work in Brass today, what is missing, and a
pragmatic target design that lets a user approve or deny a sensitive tool call
from chat (with buttons where possible).

Related: [`workflows-and-sandboxes.md`](workflows-and-sandboxes.md),
[`as-built-architecture.md`](as-built-architecture.md),
[`specs/admin-control-plane.md`](specs/admin-control-plane.md),
[`plans/phase-4-knowledge-tools.md`](plans/phase-4-knowledge-tools.md),
[`plans/approvals-implementation.md`](plans/approvals-implementation.md).

## 1. Authorization vs approval

Brass has two distinct controls:

| Control | Question | Source of truth | Current behaviour |
|---|---|---|---|
| Authorization | May this caller use this agent/tool? | `config/security.yaml` + `Authorizer` | Implemented; layered allow/deny policy, default deny, 403/tool error, audited |
| Approval | The tool is allowed, but should this specific call run now? | `approval_required` patterns + `Approver` | Minimal seam; external webhook only; fail closed |

Authorization rules come from `SecurityPolicy` (`app/security/policy.py`) and are
evaluated for model listing, routing/agent selection, tool discovery and before
every tool execution. `approval_required` is a separate glob list of
`server:tool` patterns; `Authorizer.requires_approval()` is checked after
authorization passes.

Shipped policy (`config/security.yaml`):

```yaml
authenticated:
  agents: ["*"]
  tools:
    - "ragatool:*"
    - "pullini:list_artifacts"
    - "pullini:get_artifact"
    - "pullini:get_page"
    - "pullini:list_pages"
    - "pullini:store_artifact"
    - "pullini:update_artifact"
    - "sandbox:exec"
    - "sandbox:read_file"
    - "sandbox:write_file"
    - "sandbox:apply_patch"
    - "sandbox:list_dir"
    - "sandbox:grep"
    - "sandbox:git_status"
    - "sandbox:git_diff"
    - "sandbox:extract_patch"

approval_required:
  - "pullini:*delete*"
  - "ragatool:*delete*"
  - "sandbox:exec"
  - "sandbox:write_file"
  - "sandbox:apply_patch"
  - "sandbox:extract_patch"
```

## 2. Current approval flow (as built)

### Tool-call approval

```mermaid
sequenceDiagram
    participant U as User / Open WebUI
    participant B as Brass graph / GenericAgent
    participant P as Policy (config/security.yaml)
    participant A as External approver webhook
    participant T as Tool / Sandbox

    U->>B: chat request -> tool call
    B->>P: authorized? requires_approval?
    alt not approval_required
        B->>T: execute tool
    else approval_required
        B->>A: POST APPROVAL_URL (ApprovalRequest JSON)
        alt allowed:true
            A-->>B: {"allowed": true}
            B->>T: execute tool
        else denied / timeout / error / no approver
            A-->>B: {"allowed": false} or failure
            B-->>U: tool error "approval required"
        end
    end
    B-->>U: final answer or streamed chunks
```

- Implementation: `app/security/approval.py` defines `ApprovalRequest`,
  `ApprovalDecision`, `Approver` protocol, `WebhookApprover` and
  `build_approver`.
- `GenericAgent._execute_tool_call` (`app/agents/generic.py`) checks
  `Authorizer.requires_approval(server_id, tool)` before executing a tool.
- If an approver is configured (`APPROVAL_URL` set), Brass POSTs the request as
  JSON with an optional bearer token (`APPROVAL_TOKEN`) and waits up to **10
  seconds**.
- Expected response: JSON object with boolean `allowed` and optional `reason`.
  HTTP errors, timeouts, transport errors and invalid payloads all **deny**.
- If no approver is configured, the decision defaults to denied
  (`ApprovalDecision(allowed=False, reason="approval required")`).
- Denied/approval-required calls return a tool-error message to the model,
  emit `tool_execution_failed` with `reason="approval_required"`, and write a
  `brass.audit` record with outcome `approval_required`.
- Arguments are sent raw to the external approver webhook; audit records store
  only an argument digest (never raw arguments/tokens).

### Workflow `approval` node

Workflow cards support `kind: approval` nodes (`app/orchestration/workflows.py`):

- Calls the same `Approver` seam with `server="workflow"`, `tool=<node.id>` and
  arguments `{workflow_id, node_id, reason}`.
- Without an approver, denied fails closed and downstream nodes stop; workflow
  status becomes `approval_required` (`approval_denied: true`).
- There is no pause/resume: the workflow run ends at that decision point.

### Configuration and deployment

- Policy file: `config/security.yaml` (`Settings.security_policy_file`), loaded
  at startup from the Brass image (`COPY config ./config`).
- Approver configuration: optional environment variables `APPROVAL_URL` and
  `APPROVAL_TOKEN`, injected into Brass from the optional `brass-approval`
  Secret in the homelab `brass` namespace (see brass Deployment `envFrom`).
- Homelab currently has no `brass-approval` Secret, so approval-required tools
  fail closed.

## 3. Limitations of the current implementation

1. **No user interface or approval API.** There are no pending-approval records,
   list/get/decide endpoints, or UI. The user has to supply an entire external
   service; without one every approval-required tool is denied.
2. **Synchronous short timeout.** `WebhookApprover` waits 10 seconds; a human
   cannot realistically review and click in time. A slow response fails closed.
   There is no durable “approve later then resume” flow.
3. **No chat/OpenWebUI integration.** Open WebUI only consumes the
   OpenAI-compatible API (`data: [DONE]` per D-14). Standard OpenAI frames have
   no approve/deny card or tool-call confirmation event, so Open WebUI cannot
   render Brass approvals out of the box.
4. **Workflow approval nodes stop rather than pause.** A denied/unavailable
   approval stops the run (`status: approval_required`); there is no checkpoint
   interrupt/resume path for approving mid-workflow and continuing.
5. **Coarse, global policy.** `approval_required` is one global pattern list
   with no per-agent, per-role, per-workflow or risk-scope override. Gating
   every `sandbox:exec` / `write_file` / `apply_patch` makes autonomous coding
   workflows unusable unless an approver auto-approves or the policy is weakened.
6. **Policy changes require a Brass image rebuild.** `config/security.yaml` is
   baked into the image; the Phase 5 persistent store/Admin API does not cover
   security policy yet (A2.1 scopes agents/workflows/MCP/skills/sandbox profiles;
   security/approval policy moves in A2.2).
7. **Raw arguments reach the approver.** The webhook receives full tool
   arguments (which may include sensitive data). Audit logs digest them, but the
   approver payload itself needs redaction/preview rules.
8. **No approval lifecycle metadata.** No approval id, expiry, single-use
   enforcement, actor binding beyond the request context, idempotent decision,
   or record of which approver/user decided (beyond audit events/outcome).

## 4. Recommended UX: Open WebUI inline buttons, hosted page as configurable fallback

The preferred experience is **inline Approve/Deny buttons in Open WebUI**, with a
**configurable Brass-hosted approval page/link as fallback** when inline buttons
are unavailable. Both use the same durable backend and decision API.

### Option B — Inline buttons in Open WebUI (primary UX)

Open WebUI already has a custom Filter/Pipe precedent
(`integrations/openwebui/brass_conversation_id.py`). Add an Open WebUI
Filter/Pipe plugin that:

- detects a Brass approval marker/metadata (e.g. a structured
  `brass.approval` field on non-stream JSON or a marker parsed from the assistant
  content/stream),
- renders authentic-looking **Approve** / **Deny** buttons on the message,
- calls Brass `POST /api/approvals/{id}/decision` when clicked,
- resumes the run and injects/appends the continuation (or tells the user a new
  message will arrive) in the same chat.

Keep SSE payloads OpenAI-compatible; put approval metadata in the JSON response
`brass` object and/or a harmless content marker parsed by the plugin. The
approval payload carries id, status, tool/server preview, expiry and the
optional fallback URL.

### Option A — Brass-hosted approval link/page (configurable fallback)

Enabled by configuration (for example `APPROVAL_UI_MODE=inline|link|both`, or a
fallback-link toggle); the default prefers inline buttons and can include the
link as a fallback. When enabled:

1. Brass persists a pending approval record and returns a normal assistant
   message in the chat:

   > **Approval required:** `sandbox__exec` wants to run `gh auth status`.
   > [Review and approve](https://brass.lan/approvals/<id>)

2. The link opens a tiny Brass-hosted page (plain HTML or a minimal FastAPI
   route) showing agent, tool, sanitized arguments/command preview, workflow and
   expiry, with **Approve** and **Deny** buttons.
3. Clicking a button POSTs to Brass (session/bearer protected, CSRF-safe),
   records the decision and resumes the paused run; the page shows the resumed
   answer/status.
4. No Open WebUI plugin is required, so this works in any chat client and acts
   as the fallback path.

### Shared backend design (prerequisite for either UX)

1. **Persistent approval store.** Add a PostgreSQL table (or store abstraction;
   SQLite/in-memory for tests) with: approval id, request/conversation/thread
   ids, actor, agent id, workflow/node/sandbox ids, server/tool,
   redacted/sanitized argument preview, status (`pending|approved|denied|
   expired|cancelled`), created/expiry timestamps, decided_by/decided_at/reason.
   Single-use, expire pending requests (e.g. 10 minutes), bind decisions to the
   requesting actor/conversation.
2. **Interrupt/resume the run.** Use the existing LangGraph checkpointer:
   - when `requires_approval` matches, create the pending approval and
     `interrupt()` the graph at the tool execution point (or a dedicated
     approval node wrapping the tool call); do not execute the tool;
   - return a pending-approval state to the API/client;
   - `POST /api/approvals/{id}/decision` with `{decision: "approve"|"deny",
     "reason": "..."}` validates authz/actor/expiry, records the decision, and
     resumes the graph (`Command(resume=...)` / updated checkpoint) with the
     decision; if approved the tool runs, if denied the agent receives a tool
     error and continues or the workflow stops;
   - emit `approval_requested` / `approval_decided` lifecycle events and audit
     records with metadata only (no raw secrets).
   - Keep the synchronous `WebhookApprover` as an optional external integration
     (e.g. auto-approver/Slack bot) behind the same `Approver` seam.
3. **API endpoints.** Sketch:
   - `GET /api/approvals?status=pending` (current actor's pending approvals)
   - `GET /api/approvals/{id}` (sanitized detail)
   - `POST /api/approvals/{id}/decision` (`approve|deny`, optional reason)
   - `GET /approvals/{id}` (minimal HTML page for Option A)
   - Auth: same request auth/`UserContext`; enforce that only the requesting
     actor (or a policy-authorized approver role) can decide; CSRF protection on
     the HTML form.
4. **Safe argument display.** Redact secret env values/tokens and truncate long
   arguments before storing in approval records or rendering in chat/UI; show a
   clear command/tool preview. Never include credentials in the approver
   payload/log.
5. **Policy refinement (alongside Phase 5).** Replace the global all-sandbox
   gate with risk scopes, for example:
   - auto-allow read-only sandbox tools (`read_file`, `list_dir`, `grep`,
     `git_status`, `git_diff`);
   - `approval_required` by pattern plus optional scope (`agent:`, `workflow:`)
     or a per-tool mode (`never | human | webhook`);
   - make security policy part of the Phase 5 persistent store/Admin API in A2.2
     (sandbox profiles are included in A2.1) so approval rules can change
     without rebuilding the image.
6. **Optional later features.** Multi-approver/role approval, command preview
   diffing, auto-approval for low-risk commands, approval expiry reminders,
   Telegram/Slack bots using the same decision API.

## 5. Suggested implementation order

1. **Decide policy scope:** which tools truly require human approval (recommended:
   keep approval for destructive/network/publish/merge actions; auto-allow
   read-only sandbox tools).
2. **Backend durable approvals:** Postgres-backed approvals + LangGraph
   interrupt/resume + decision API + tests (including expiry, actor mismatch,
   double-decision, denial path, audit redaction).
3. **Open WebUI inline buttons (Option B, primary):** add a Filter/Pipe plugin
   in `integrations/openwebui/` that renders buttons and calls the decision API;
   verify end-to-end `sandbox__exec` approval → resume.
4. **Option A fallback UI:** minimal FastAPI approval page + chat message with
   link, gated by configurable mode/fallback setting; verify it works without the
   plugin.
5. **Phase 5 integration:** move security policy/approval rules into the
   persistent store/Admin API in A2.2 (sandbox profiles are part of A2.1) so
   policy edits no longer need image rebuilds.

## 6. Files and verification

Likely files:
- `app/security/approval.py` — approval models, `Approver` implementations,
  webhook compatibility.
- New `app/services/approvals.py` / `app/persistence/approvals.py` — store and
  decision lifecycle.
- `app/agents/generic.py`, `app/orchestration/graph.py` /
  `app/orchestration/workflows.py` — interrupt handling and resume with decision.
- New `app/api/approvals.py`, `app/main.py` — endpoints + minimal fallback HTML page.
- `config/security.yaml` — risk-scoped approval policy (and Phase 5 store seed).
- `integrations/openwebui/` — primary approval inline-buttons plugin (and shared
  metadata/marker contract).
- Tests: approval store lifecycle, API authz/actor binding/expiry/double
  decision, graph pause/resume approve/deny, workflow approval node, redaction,
  no secret leakage in chat/approver payloads.

Acceptance:
- A chat request that hits an approval-required tool stops without executing it,
  shows a sanitized approval request with Approve/Deny inline buttons in Open
  WebUI (with the hosted link/page as a configurable fallback), and resumes
  correctly on approval or returns a clean denial on deny.
- Inline-button mode and link-fallback mode are both configurable and use the
  same approval records/decision API.
- Pending approvals expire safely; only the authorized actor can decide; every
  decision is audited; credentials never appear in approval records/UI/logs.
- Existing synchronous webhook approval tests stay green and the seam remains
  optional/pluggable.
