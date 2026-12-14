---
created: 2026-12-14
type: plan
status: implemented
summary: Phase 4.5 v1 multi-agent workflows — Brass-side agent loops with a shared ephemeral sandbox workspace, model-aware context budgets, subphase split, and security/audit contract.
---

# Phase 4.5 — Multi-agent workflows v1 (design & decisions)

This page tracks the agreed design for the **multi-agent workflow part (old 3-C)** of the
post-Phase-4 deferred track. The broader track — including routing hardening (old 3-B) —
stays in [`phase-4-5-routing-hardening-workflows.md`](phase-4-5-routing-hardening-workflows.md).
Workflow-as-routable rationale lives in
[`../research/workflow-abstraction.md`](../research/workflow-abstraction.md); target graph
shape in [`../architecture.md`](../architecture.md) §8.1.

Status: v1 implemented — workflow foundation/execution, selection/authz, approval/eval, sandbox runtime and context budgets. Routing hardening (4.5-A) remains deferred and evidence-gated.

## V1 decisions

- **Agent loop stays in Brass.** `GenericAgent` keeps model calls, tool loop, authz/audit,
  citations, approvals and streaming. Code work happens through sandbox tools.
- **Sandbox holds the code, not the agent.** One ephemeral sandbox session per workflow
  run has an isolated workspace (e.g. `/workspace`), source checkout, commands/tests and
  file tools. It needs no LLM credentials and no agent harness.
- **Sequential nodes share the sandbox.** Developer → reviewer operates on the same
  workspace so the reviewer inspects the exact changes/tests produced. Mutating parallel
  nodes need isolated sandboxes (handoff via patches/artifacts) or read-only restrictions.
- **State holds refs, not payloads.** Workflow/checkpointer state keeps compact structured
  results, `sandbox_id`, changed-file lists, patch/commit/artifact refs, test summaries
  and citations. The repository and raw logs stay in the sandbox/artifact store.
- **Model-aware context budgets.** Every model profile declares context/output limits;
  Brass assembles each agent prompt within budget. Local 4K agents receive small,
  task-scoped slices via sandbox retrieval tools; remote large models handle planning,
  broad review and synthesis over compact handoffs.
- **Security is enforced by Brass and the sandbox boundary.** Path confinement to the
  workspace, command timeouts, bounded outputs, approval policy support for
  write/exec/destructive tools, audit records carrying `sandbox_id`/`workflow_id`/`node_id`/`agent_id`, scoped
  repo credentials only inside the sandbox, no secrets in prompts/logs/checkpoints.

## Execution model

```
workflow run
  → open sandbox session (profile/image + ephemeral workspace)
  → route / run_workflow
      → node agent (Brass loop) calls sandbox tools
      → node branch / parallel / approval / transform
      → agent_results + structured handoffs + artifact refs
  → aggregate / synthesize final answer (streamed)
  → extract patch/artifacts, destroy sandbox
```

Agent card/workflow metadata selects a sandbox **profile** (for example `python-dev`,
`node-dev`, `review`, `k8s-ops`). Backend preference for this cluster is a Kubernetes
Pod/Job per session (or a dedicated runner service); a Docker socket inside Brass is a
fallback, not the security boundary.

## V1 sandbox tool surface

| Tool | Purpose |
|---|---|
| `sandbox__exec` | bounded command/test/build execution with timeout and output cap |
| `sandbox__read_file` | bounded line-range reads |
| `sandbox__write_file` | create/overwrite a workspace file |
| `sandbox__apply_patch` | apply a unified diff safely inside the workspace |
| `sandbox__list_dir` | compact directory/tree view |
| `sandbox__grep` | capped content/symbol search |
| `sandbox__git_status` / `diff` | inspect working tree and changes |
| `sandbox__extract_patch` | return final diff/artifact ref to workflow state |

Tools go through the existing local tool-binding path (like `brass__load_skill`), tool
authorization/approval/audit and result truncation. A sandbox-as-dynamic-MCP-server
variant can reuse the MCP loop later without changing the tool contract.

## Local 4K + remote model collaboration

- **Local 4K agents**: focused tool-driven work — read specific slices, apply small
  patches, run targeted tests, inspect one diff hunk. Minimal tool set and compact system
  prompt; lazy-loaded skills stay in place.
- **Remote large models**: planning, cross-file reasoning, review of larger diffs,
  synthesis/final answer.
- **Handoff contract**: developer returns summary, changed files, patch/artifact ref,
  tests run and risks. Reviewer prompt is built from that summary plus bounded diff/file
  slices; review returns structured findings (`file`, `line`, `severity`, `issue`), which
  can feed a bounded revision loop back to the developer.
- **Context control**: token estimator + per-model input budget, evict oldest tool
  results first while pinning task/plan/changed-files/latest result, and emit a
  `context_compacted` lifecycle event; deterministic pruning is the v1 default.
- **Role assignment** follows model strengths: local for focused edits/tests, remote for
  planning/review/synthesis; workflow nodes reference the appropriate agent cards.

## Subphase split

1. **4.5-B — Workflow foundation (C1)**: card schema, loader/validation, compiler,
   `config_version`, atomic reload with last-good on error.
2. **4.5-C — Workflow execution (C2)**: outer `run_workflow`/`aggregate`, node kinds
   (`agent | branch | parallel | approval | transform`), context passing, citations,
   streaming preservation.
3. **4.5-F — Sandbox runtime (v1)**: sandbox service/session lifecycle, profile images,
   tool bindings, workspace/git/patch contract, limits and audit.
4. **4.5-D — Selection + complexity gate (C3)**: explicit workflow selection, workflow
   activation/index integration, complexity signal + `ABS_MIN`, workflow authz (all
   referenced agents authorized).
5. **4.5-E — Approval + eval (C4/C5)**: approval node behavior and multi-agent
   routing/outcome eval.
6. **4.5-A — Routing hardening (3-B)**: pgvector, Kev/Laya classifier,
   drift/hysteresis/TTL and calibration — independent, evidence-gated.

Deferred beyond v1: `kind: container` self-contained agent harness inside the sandbox,
isolated-per-node sandboxes, persistent workspaces, and LLM-based compaction unless a
remote summarizer is explicitly configured.

## Implementation map (v1)

- Workflow cards/expressions/compiler/manager: `app/orchestration/workflows.py`,
  `app/orchestration/expressions.py`; example `config/workflows/infra_remediation.yaml`.
- Outer graph + sandbox lifecycle per workflow run: `app/orchestration/graph.py`,
  `app/orchestration/router.py`, `app/orchestration/index.py`, `app/orchestration/state.py`.
- Sandbox runtime/tools/backends: `app/services/sandbox.py`, `app/services/kubernetes_sandbox.py`,
  `app/sandbox_runner.py` (`Dockerfile.sandbox` + `Build sandbox image` workflow),
  `config/sandbox.yaml`; sandbox bindings in `app/agents/generic.py`; profiles
  `default`, `python-dev`, `review`.
- Context budgets and compact structured handoffs: `ModelRef` + `GenericAgent._fit_context`,
  workflow `_context_messages`.
- Approval/authz/config-version wiring: `app/orchestration/graph.py`,
  `app/api/chat.py`, `app/main.py`, `config/security.yaml`.
- Eval: `scripts/routing_eval.py` now indexes workflows and reads
  `tests/eval/workflow_cases.yaml`.
- Tests: `tests/test_workflows.py`, `tests/test_sandbox.py`.

## Validation & acceptance for v1

- [x] Workflow cards fail closed on bad refs, cycles, unknown node kinds, unreachable nodes.
- [x] Compiled subgraphs execute in the outer graph; results aggregate and synthesize;
      streamed chunks concatenate to the final answer.
- [x] Complexity gate keeps simple requests on agent-derived workflows.
- [x] Approval node denies by default without an approver; allowed/denied paths tested.
- [x] Shared sandbox supports developer → reviewer handoff; parallel mutation conflicts are
      rejected or isolated.
- [x] Local 4K test proves bounded context assembly with sandbox slices and compact handoffs.
- [x] Sandbox tools enforce path confinement, timeouts, output caps, authz, approval and
      audit; no credentials leak into prompts/state/logs.
- [x] Keep: `uv run pytest -q && uv run ruff check . && uv run mypy app`.

## Open risks / follow-ups

- Sandbox backends: `local` (dev/tests ephemeral workspace; not a security boundary),
  `docker` (container per run via Docker CLI), and `kubernetes` (Pod per run + HTTP sandbox
  runner, restricted PSA, RBAC, NetworkPolicy; homelab manifests under
  `apps/brass-sandboxes` plus Brass ServiceAccount/config). Image digest pinning and repo
  credential injection remain deployment follow-ups after the first sandbox image build.
- Token counting for local llama.cpp models needs a measured estimator; verify the real
  usable 4K budget with tools/skills present.
- 4K tool-calling reliability with multi-step patches: keep roles/tools narrow and add
  evals for coding/review outcomes.
- Sandbox output/artifact storage growth; cap logs and retain only referenced patches.
- Workflow config changes across checkpoints: refuse stale resume via `config_version`.
