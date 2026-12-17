---
created: 2026-12-17
type: research
status: proposed
summary: Analysis of Brass agent and workflow guardrails as built, identified gaps, best practices, and a proposed layered guardrail architecture.
---

# Agent and Workflow Guardrails — Analysis, Gaps, and Proposals

An audit of the current Brass Section implementation (`app/`, `config/`) to document what guardrail mechanisms already exist, where gaps remain, and how to evolve them into a cohesive guardrail architecture.

Related context: [`../as-built-architecture.md`](../as-built-architecture.md), [`../approvals.md`](../approvals.md), [`../workflows-and-sandboxes.md`](../workflows-and-sandboxes.md), [`langfuse-evals.md`](langfuse-evals.md).

## 1. Context

In agentic systems, **guardrails** are deterministic and/or model-based control layers around inputs, routing, tool calls, workflow transitions, and outputs that enforce safety, authorization, reliability, and cost bounds outside the LLM prompt.

Brass does **not** currently integrate a semantic/content guardrail engine (such as NeMo Guardrails, Guardrails AI, or PII/prompt-injection classifiers). While `app/services/tracing.py` includes `"guardrail"` in its Langfuse `SpanType` literal, nothing currently emits guardrail spans. Instead, Brass implements a substantial **deterministic and architectural safety layer** across orchestration, security, and sandboxing.

## 2. Findings — Current Guardrails (As-Built)

```mermaid
flowchart LR
    REQ["Incoming Request"] --> AUTH["Auth & Actor Scope<br/>(off by default)"]
    AUTH --> RBAC["Default-Deny RBAC<br/>config/security.yaml"]
    RBAC --> ROUTE["Router Gates<br/>latest-turn · abs_min · complexity"]
    ROUTE --> EXEC["Agent / Workflow Loop<br/>max_iterations · max_steps · timeouts"]
    EXEC --> TOOL["Tool Gate<br/>authz · approval_required"]
    TOOL --> SBX["Hardened Sandbox / MCP<br/>caps · netpol · path bounds"]
    SBX --> OUT["Redaction · Audit · Citations"]
```

### 2.1 Execution and Resource Bounds
- **Agent tool loop** (`app/agents/registry.py`, `app/agents/generic.py`, `app/agents/runtime.py`):
  - `Execution.max_iterations` (default `5`, validated `>= 1`); on exhaustion, runs one final tool-free completion and returns status `"max_iterations"`.
  - `Execution.timeout_seconds` (default `120`), enforced via `asyncio.timeout`.
  - Single tool call per turn (`parallel_tool_calls=False` and `tool_calls[:1]`), soft context compaction (`_fit_context`) from `context_tokens`/`max_output_tokens`, and skill body cap (`_MAX_SKILL_CHARS = 4_000`).
- **Workflow execution** (`app/orchestration/workflows.py`, `app/orchestration/graph.py`):
  - `WorkflowExecution.max_steps` (default `8`, checked against node count) and `timeout_seconds` (default `300`, enforced via `asyncio.timeout`).
  - Bounded cross-node context injection (`_context_messages` `max_chars=6000`, `_brief_result` `limit=2000`).
- **MCP client** (`app/services/mcp.py`): `_DISCOVERY_TIMEOUT_SECONDS = 30.0`, `_CALL_TIMEOUT_SECONDS = 60.0`, `_MAX_RESULT_CHARS = 20_000`.

### 2.2 Fail-Closed Workflow & Expression Validation
- **Closed schema and DAG checks** (`app/orchestration/workflows.py`):
  - Closed node vocabulary (`agent | branch | parallel | approval | transform`) with Pydantic `extra="forbid"`.
  - `_validate_graph` rejects cycles, self-loops, unreachable nodes, dead ends that cannot reach `END`, duplicate/reserved IDs, and missing agent/sandbox references. Failed reloads retain the last-good registry (`WorkflowRegistryManager`).
  - `_validate_refs` blocks concurrent mutation in sandboxed workflows (forbids multiple roots, implicit fan-out, and non-`read_only` `parallel` nodes; `read_only: true` strips mutating sandbox tools).
  - Downstream execution halts on `_STOP_STATUSES = {"failed", "forbidden", "timeout", "error"}` or `approval_denied`; stale checkpoint `config_version` values return `HTTP 409`.
- **Safe condition/template AST evaluator** (`app/orchestration/expressions.py`): `$state.<path>` conditions are parsed with Python `ast` and restricted to an explicit `_ALLOWED_NODES` allowlist (never `eval`).

### 2.3 Identity, Default-Deny RBAC, and Routing Gates
- **Authentication & isolation** (`app/security/auth.py`, `app/api/chat.py`): Constant-time bearer comparison (`secrets.compare_digest`), allowlisted `BRASS_FORWARDED_IDENTITY_CLIENTS`, and actor-scoped checkpoint thread IDs (`actor:conversation_id`).
- **Authorization** (`config/security.yaml`, `app/security/policy.py`): `default: deny` with layered `authenticated -> service -> role -> user` rules where `deny_*` accumulates and always wins. Checked at model listing, routing, workflow entry, tool catalog discovery, and pre-execution.
- **Routing gates** (`app/orchestration/router.py`, `app/config.py`): Keywords evaluate only the latest user turn (`_latest_user_text`), and multi-agent workflows require complexity cues (`is_complex_request`) plus `ROUTING_ABS_MIN` (`0.5`).

### 2.4 Human-in-the-Loop (HITL) Approvals
- `approval_required` patterns in `config/security.yaml` (`pullini:*delete*`, `ragatool:*delete*`, `sandbox:exec`, `sandbox:write_file`, `sandbox:apply_patch`, `sandbox:extract_patch`) and workflow `kind: approval` nodes.
- Implemented in `app/security/approval.py`, `app/api/approvals.py`, and `app/services/approval_crypto.py`:
  - Fail-closed `WebhookApprover` (`10s` timeout) and PostgreSQL-backed `DurableApprover` (`approval_ttl_seconds = 600`, single-use `ApprovalConflict` guard, actor/admin check in `_may_decide`, fragment link + CSRF tokens, Fernet-encrypted continuation state).

### 2.5 Sandbox Isolation
- Configured in `config/sandbox.yaml` and enforced by `app/services/sandbox.py`, `app/services/kubernetes_sandbox.py`, and `app/sandbox_runner.py`:
  - `allow_local_backend: false` by default.
  - **Docker**: `--read-only`, `--tmpfs /tmp:rw,noexec,nosuid,size=64m`, `--cap-drop ALL`, `--security-opt no-new-privileges`, `--pids-limit 256`, CPU/memory limits, `--network none` when `network: false`.
  - **Kubernetes**: non-root UID `10001`, `RuntimeDefault` seccomp, `allowPrivilegeEscalation: false`, `readOnlyRootFilesystem: true`, `capabilities.drop: ["ALL"]`, `automountServiceAccountToken: false`, `activeDeadlineSeconds`, and per-session egress-deny `NetworkPolicy`.
  - Path traversal containment (`resolve_path`), safe regex bounds, output/file/patch caps, `allowed_secrets` allowlist, and `SANDBOX_REDACT_ENV` output redaction.

### 2.6 Secret Redaction, Auditing, and Provenance
- `app/services/redaction.py`: `sanitize_arguments` (key/secret-pattern redaction and depth/size caps) and `scrub_approval_secrets`.
- `app/services/audit.py`: `brass.audit` structured logging and Langfuse spans storing SHA-256 `args_digest` instead of raw sensitive payloads.
- `app/services/citations.py`: deterministic `[S1]` provenance tracking (`MAX_CITATIONS = 12`).

## 3. Identified Gaps

| Area | Gap | Risk / Impact |
|---|---|---|
| **Auth posture** | `BRASS_AUTH_ENABLED=false` by default (`app/config.py`) | RBAC and actor isolation are bypassed unless explicitly enabled in deployment. |
| **Input & output content checks** | No prompt-injection/jailbreak screening, PII/DLP scanning, toxicity/topic boundaries, or response schema validation | Sensitive data can enter prompts or leave in responses; no pre-LLM rejection of obvious attacks. |
| **Untrusted tool data isolation** | MCP/sandbox outputs go straight into `chat_messages` as tool results | Indirect prompt injection inside retrieved docs, wiki pages, or repo files can steer subsequent tool calls. |
| **Coarse tool & approval policy** | `approval_required` is global (`server:tool` globs only); no per-agent/role/workflow overrides or argument rules | Cannot allow safe subcommands/paths (e.g., `pytest` vs `rm`/`curl`) without approving every `sandbox:exec` or weakening policy globally. |
| **Loop & cost controls** | No cumulative token/cost ceiling, request rate limit, or repeated-tool-call circuit breaker | A stuck agent can burn up to `max_iterations` every turn or spam failing identical tool calls. |
| **Guardrail observability** | `"guardrail"` exists in `SpanType`, but no guardrail decision events/metrics or eval gates are wired | Hard to measure false-positive rates, policy blocks, or regressions over time. |

## 4. Best Practices Summary

1. **Enforce critical rules in code, not prompts.** Never rely on system prompt text for permissions, budgets, or destructive-action blocks.
2. **Fail closed everywhere.** Timeouts, malformed configs, unavailable approvers, or guardrail errors should deny or stop execution rather than passing through.
3. **Preserve defense in depth.** Keep authorization ("may this actor use this tool?"), approval ("may this call run now?"), argument validation, and sandbox isolation as independent layers.
4. **Scope policies to least privilege.** Support per-agent, per-role, and per-workflow tool/approval rules plus argument-level constraints (allowed paths, read-only methods, command/domain allowlists).
5. **Treat external data as untrusted.** Frame retrieved chunks, wiki text, and repo contents clearly as data, and scrub secrets/PII on both ingress and egress.
6. **Bound cost and detect loops.** Pair iteration/step/time limits with token/cost budgets and circuit breakers on repeated identical or failing tool calls.
7. **Instrument and evaluate.** Emit structured guardrail telemetry and test changes against offline datasets before rollout.

## 5. Proposed Guardrail Architecture

Rather than adopting a heavy external framework immediately, Brass can add a lightweight, composable **guardrail pipeline** around its existing LangGraph and `GenericAgent` lifecycle, leaving room for optional model-based classifiers where deterministic checks are insufficient.

```mermaid
flowchart TB
    IN["1. Input Guardrails<br/>size limits · PII/secret redaction · optional injection/topic check"]
    R["2. Auth, RBAC & Routing Gates<br/>default-on auth · actor scope · complexity/abs_min"]
    LOOP["3. Loop & Circuit Breakers<br/>max_iterations · token/cost cap · repeat-call breaker"]
    ARGS["4. Argument & Policy Guard<br/>per-agent/workflow policy · path/cmd/domain rules · HITL approval"]
    DATA["5. Untrusted Data Framing<br/>delimiter wrapping · secret redaction · max chars"]
    OUT["6. Output Guardrails<br/>secret/PII scrub · JSON/schema check · citation verification"]
    OBS["Telemetry & Evals<br/>Langfuse guardrail spans · brass.audit · dataset regression"]

    IN --> R --> LOOP --> ARGS --> DATA --> LOOP
    LOOP --> OUT
    IN -.-> OBS
    ARGS -.-> OBS
    OUT -.-> OBS
```

### 5.1 Core Abstraction
Introduce a small `Guardrail` protocol (e.g., `app/security/guardrails.py`) with explicit `allow | modify | block | require_approval` verdicts, emitting both `brass.audit` events and Langfuse `as_type="guardrail"` spans:
- **Deterministic guardrails** run synchronously/in-process with near-zero latency (regex/entropy secret detection, byte/token limits, tool-argument validators, loop detection).
- **Optional semantic guardrails** (prompt-injection or groundedness/toxicity classifiers via LiteLLM or a dedicated small model) are configured per agent/workflow card with explicit `fail_mode: closed | open` and timeouts.

### 5.2 Recommended Actions

#### Quick Wins (Deterministic, Low Latency)
1. **Repeated-call & error circuit breaker in `GenericAgent._tool_loop`:** Track `(tool_name, args_digest)` and consecutive tool errors per run; halt or force a summary response if the model repeats an identical call or fails N times consecutively.
2. **Egress secret/PII scrubbing on final responses:** Reuse and extend `app/services/redaction.py` (`_SECRET_VALUE_RE` plus configurable PII patterns) on `final` output before returning/streaming to clients.
3. **Untrusted tool-result framing:** Wrap `ragatool`, `pullini`, and `sandbox` outputs with explicit data-only delimiters in `_tool_message` and reinforce instruction/data separation in `_tool_system_section`.
4. **Emit `as_type="guardrail"` spans:** Instrument authorization denials, approval gates, context compaction, iteration exhaustion, and future input/output checks with `span(..., as_type="guardrail")`.
5. **Safer deployment defaults:** Require explicit opt-out (e.g., `BRASS_ENV=dev`) before allowing `BRASS_AUTH_ENABLED=false` in non-local environments.

#### Medium-Term (Policy & Budget Depth)
6. **Scoped and argument-aware tool policies:** Extend `config/security.yaml` (and Phase 5 admin extended config store) with per-agent/role/workflow `approval_required` overrides and declarative argument rules (e.g., path globs for `sandbox:write_file`, read-only command allowlists for `sandbox:exec`, domain allowlists when `network: true`).
7. **Token & cost budgets:** Track cumulative `prompt_tokens` / `completion_tokens` across workflow nodes and agent retries against configurable per-request and per-workflow caps (`max_total_tokens`).
8. **Input guardrails & payload bounds:** Add configurable max message/prompt size checks, secret/PII redaction on ingress, and optional lightweight classifier hooks before routing.

#### Longer-Term (Model-Assisted & Continuous Verification)
9. **Structured output & citation verification:** For workflow nodes feeding downstream `branch`/`transform` steps, validate outputs against declared JSON Schemas (`output_schema` on `AgentCard` or `WorkflowNode`) and verify `[S#]` citations map to retrieved `Citation` IDs.
10. **Langfuse regression suite for guardrails:** Build a dedicated adversarial dataset (prompt injection, unauthorized tool coercion, secret exfiltration, runaway loops) and run it in CI alongside routing evals (see [`langfuse-evals.md`](langfuse-evals.md)).
