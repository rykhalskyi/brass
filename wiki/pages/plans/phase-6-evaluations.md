---
created: 2026-12-30
type: plan
status: proposed
summary: Phase 6 plan — evaluation-first gate for Brass — benchmark bug_fix_local and 3B–7B SLMs for verified fixes and hallucination, add dataset experiments/regression gates, then tune prompts/context and history analytics only if evidence supports it.
---

# Phase 6 — Evaluations-first prompt/context and history management

Related: [`brass-bugfix-local-strategy.md`](brass-bugfix-local-strategy.md),
[`brass-context-capsule.md`](brass-context-capsule.md),
[`../specs/brass-context-capsule.md`](../specs/brass-context-capsule.md),
[`../research/langfuse-evals.md`](../research/langfuse-evals.md),
[`../research/self-tuning-skills.md`](../research/self-tuning-skills.md),
[`phase-4-5-routing-hardening-workflows.md`](phase-4-5-routing-hardening-workflows.md),
[`brass-section-web-ui.md`](brass-section-web-ui.md),
[`../../decisions.md`](../../decisions.md) D-42, D-50, D-62, D-63, D-64, D-65, D-66.

## Goal

Establish an evidence-based answer to one question before building more
small-model bug-fixing machinery:

> **Can 3B–7B local models reliably fix bugs in `bug_fix_local`, and where do
> they fail?**

Manual runs show strong hallucination and no repeatable baseline exists yet.
Phase 6 therefore starts with a **frozen benchmark, a deterministic eval runner,
and explicit hallucination/verified-fix metrics**. Prompt tuning, context/capsule
changes, self-tuning and conversation/history features wait until the baseline
and go/no-go decision exist.

## Scope

In scope, in order:

1. **Eval contract and dataset** — versioned bug-fix cases with pinned repos and
   expected evidence/root-cause/fix outcomes, split into train and holdout.
2. **Deterministic eval runner** — run `bug_fix_local` (and baseline variants)
   against the dataset across model/prompt/capsule configurations, capturing
   traces, diffs, tests, tokens, latency and failures.
3. **Scoring and hallucination taxonomy** — deterministic code checks first
   (tests, diff scope, evidence/symbol existence); LLM judge/human labels only
   for fuzzy root-cause quality, calibrated and optional.
4. **Baseline report and SLM go/no-go** — publish per-model results and decide
   whether SLM bug fixing is viable, narrow, or no-go.
5. **Eval-driven improvements** — only after the gate: prompt/model/context
   experiments measured against the same dataset, with regression gates.
6. **Langfuse dataset experiments and online eval hooks** — sync cases/scores
   where useful, keep repo-local JSONL results as the source of truth.
7. **Later Phase 6 items** — prompt evals/scoring, dataset regression gates,
   conversation and execution history/analytics, and self-tuning experiments
   informed by eval results.

Out of scope until the eval gate passes:

- New capsule features, multi-language adapters, LSP integration and recovery
  loops (already deferred in [`brass-context-capsule.md`](brass-context-capsule.md)).
- Rewriting `bug_fix_local` prompts/flows based on intuition rather than eval
  deltas.
- Automatic prompt/skill promotion or online self-tuning.
- Phase 4.5 routing hardening / multi-agent workflows (evidence-gated
  separately; see [`phase-4-5-routing-hardening-workflows.md`](phase-4-5-routing-hardening-workflows.md)).
- Web UI evaluation dashboards; link to Langfuse traces / local reports first.
- A general user-editable eval-workflow DSL or new `eval_*` workflow node
  vocabulary (see execution model below).

## What exists today

| Asset | Current state |
|---|---|
| `bug_fix_local` workflow | Sample workflow with deterministic `git_prep` / `capsule_build`, validated `planner_local`, `developer_local`, publish and review |
| Capsule v1 + validator | Builder for Python/Pascal, `root_cause_v1` validation, evidence/symbol/span/`find` checks |
| Seeded fixtures | Two unit/e2e fixtures (`tests/fixtures/capsules/python_seeded_bug`, `pascal_seeded_bug`) — builder/validator tests, not model benchmarks |
| Routing eval | `scripts/routing_eval.py` + `tests/eval/routing_cases.yaml` with train/holdout reporting — useful pattern, different scope |
| Tracing | Langfuse request/agent/tool spans, run records with `trace_id`/`trace_url` |
| Eval metrics/pipeline | **Not implemented yet** — no bug-fix dataset, runner, scoring report or regression gate |

## Execution model — fixed harness, changing target

The eval lifecycle is **hardcoded in Brass code** as a fixed runner/harness, not
a user-editable workflow card. The only pieces that change per eval are the
**eval project/cases**, the **target agent/workflow under test**, and explicit
run overrides (model, prompt label, repeat):

```text
fixed EvalRunner lifecycle:
  prepare fixture (clone eval project at pinned ref)
  → preflight (bug exists)
  → run target workflow/agent in isolated workspace
  → collect (diff, logs, test output, usage, trace)
  → deterministic evaluator (hidden tests on clean checkout, scope/evidence checks)
  → optional secondary evaluator (LLM judge / human annotation)
  → save result (scores, artifacts, failure stage, trace link)
```

- **Target is the variable under test:** `bug_fix_local`, another workflow, or
  an agent; model/prompt overrides create the comparison matrix without editing
  the harness.
- **Harness is code-owned:** guarantees hidden-test isolation (evaluator/checks
  run outside the target model's workspace), no PR/publish side effects,
  consistent result schema/failure stages and comparable results across runs.
  Internally the harness may reuse Brass primitives (sandbox, scripts,
  workflow/agent execution, run manager, tracing) without exposing the eval
  lifecycle as new workflow node kinds.
- **Evaluator is deterministic first:** tests, patch/scope, evidence and
  false-verification checks decide pass/fail. Optional LLM-judge or human
  annotation scores are attached separately (e.g. explanation quality) and
  never replace deterministic outcomes.
- **Registry/definition role:** eval project/case definitions, target references
  and scorer profiles may be stored/versioned as declarative config/registry
  records, but the runner lifecycle and scoring implementation remain code.
- **Later extension only if needed:** dedicated eval workflow nodes/DSL or a
  Web UI eval service can be added once the fixed runner and results prove
  useful; do not build them upfront.

### Eval definition contract — configurable targets, fixtures and scorers

The lifecycle stays fixed, but eval definitions select the target, cases,
workspace/input adapter, collector and scorer chain declaratively. Example
(illustrative schema):

```yaml
id: planner_local_python_golden
kind: eval
target:
  type: agent            # agent | workflow
  ref: planner_local
dataset: tests/eval/agent_cases.yaml#planner_python_golden
input:
  adapter: agent_messages
  messages: "$case.messages"
  context: "$case.capsule"
workspace:
  mode: none             # none | repo
scorers:
  - profile: root_cause_v1
  - profile: evidence_validity
    config:
      capsule: "$case.capsule"
repeats: 3
overrides:
  model: qwen2.5-7b-cpp
timeout_seconds: 300
```

Flow example:

```yaml
id: bug_fix_local_baseline
kind: eval
target:
  type: workflow
  ref: bug_fix_local
dataset: tests/eval/bugfix_cases.yaml
workspace:
  mode: repo
  repo: "$case.repo"
  ref: "$case.commit"
scorers:
  - profile: hidden_tests
  - profile: patch_scope
  - profile: claim_honesty
repeats: 5
```

Configuration rules:

- **Target adapter** supports `agent` and `workflow` refs resolved through the
  existing registries; adding a new agent/workflow target needs config +
  fixtures, not a new harness.
- **Input adapters** map a case fixture into the target contract (chat messages
  for an agent, task prompt for a workflow, optional golden capsule/plan context
  or repo workspace). They never expose hidden tests/expected outcomes to the
  target.
- **Workspace adapters** support `none` (agent-only input) or `repo` (pinned
  fixture checkout + optional sandboxed prepare commands from the eval project).
- **Collectors** capture the target output by contract: final text, structured
  JSON, git diff, test output, token usage, trace id.
- **Scorers** are named profiles with code-registered implementations
  (`root_cause_v1`, `evidence_validity`, `hidden_tests`, `patch_scope`,
  `claim_honesty`; optional `llm_judge`/`human` as secondary scores only).
  Config supplies parameters and fixture references; arbitrary scorer code is
  not loaded from eval config.
- **Harness validates definitions fail-closed:** unknown target/scorer/adapter
  names, missing refs, invalid config or unscoped fixture paths reject before a
  run starts.
- **Definition storage** can be repo YAML initially and/or an `eval` registry
  record; runtime runs/results stay outside the registry.

### Eval project source — local path or pinned repo

The eval project holds the suite layout (cases/dataset YAML, fixture repos,
hidden tests/expected data, optional sandboxed prepare scripts). Support two
sources behind the same layout:

- **`local` path** — e.g. `tests/fixtures/bugfix_eval` inside the Brass repo.
  Simple for local CLI script runs and development; no new repo required.
  Only usable where the runner has host filesystem access (not remote/K8s
  sandboxes or Web UI workers unless explicitly mounted/copied).
- **`repo` + pinned ref** — e.g. a dedicated private eval repo cloned into the
  isolated sandbox at a pinned commit/path. Preferred for sandboxed,
  cluster/Web UI/CI and multi-user eval runs: avoids baking fixtures into the
  Brass image, works from any worker, keeps cases/hidden tests versioned
  independently, and supports private holdout datasets. Credentials come from
  the sandbox profile/secret; the harness copies only the prepared target
  fixture into the target model's workspace, never hidden tests or expected
  results.

Illustrative config:

```yaml
project:
  source: repo          # local | repo
  repo: git@github.com:org/brass-evals.git
  ref: <pinned commit>
  path: suites/bug_fix_local
# or for local development:
# project: { source: local, path: tests/fixtures/bugfix_eval }
```

Eval definitions may live in the eval project or Brass repo; runtime runs and
results stay outside both.

## Agent-level evals (N runs per agent) vs flow-level evals

Test **both** levels, starting with isolated agent evals for diagnosis and using
the full flow for the overall verdict:

```text
fixed agent eval:  golden fixture input → one agent → deterministic scorer
fixed flow eval:   bug case → full bug_fix_local workflow → deterministic scorer
```

- **Each agent is evaluated separately with fixed/golden intermediate inputs**
  so failures are attributable:
  - `planner_local`: given a fixture capsule/problem → valid `root_cause_v1`,
    correct target file/symbol/lines, existing evidence ids, no hallucinated
    symbols, valid bounded handoff.
  - `developer_local`: given a golden validated plan + buggy repo → patch
    applies, hidden test fails before/passes after, existing tests pass, diff
    within scope, honest verification claim.
  - `intake_local`: extracts repo/branch/intent correctly on fixture prompts;
    small deterministic-style case set.
  - `reviewer_local`: optional later — flags seeded review issues without
    hallucinating; not part of the verified-fix gate.
  - Script/deterministic steps (`git_prep`, `capsule_build`, validators) stay in
    normal deterministic tests, not LLM evals.
- **Run each agent/fixture/model configuration N times** (start with N=3–5;
  repeat for variance) and report **success count / N with confidence
  intervals**, not just a single pass/fail. Record per-attempt outputs,
  failure categories, tokens, calls and latency.
- **Agent success definition is per-role contract.** A planner success means
  valid evidence-grounded plan; a developer success means verified patch from a
  good plan. This distinguishes “model cannot do its step” from “handoff/upstream
  input is bad”.
- **Flow-level evals remain required.** Run the full `bug_fix_local` workflow N
  times on the frozen task dataset; report end-to-end verified-fix rate and
  stage attribution (planner pass/flow fail, planner pass/developer fail,
  handoff failure, etc.).
- **No leakage/isolation:** golden capsules/plans/expected results and hidden
  tests are evaluator-side fixtures; target agents only receive the allowed
  agent input (same contract as production).

## Milestones

### E0 — Eval contract, dataset and frozen split

- Define `tests/eval/bugfix_cases.yaml` schema:
  - `id`, `language`, `difficulty` (easy/medium/hard), `split`
    (train/holdout), `prompt`/bug report, `repo`/fixture source and pinned
    commit or mutation recipe.
  - Expected outcome: root-cause files/symbols/lines (accept sets where
    ambiguous), required regression test, known-good fix or invariants,
    test commands, expected failing/passing behavior.
  - Optional hints, constraints, target adapter, token budget, tags.
- Seed **20–30 small, reproducible seeded bugs** across Python and Free Pascal,
  with at least 1/3 held out and never used for prompt/card tuning. Start from
  the two existing capsule fixtures and add deterministic mutations/new
  fixtures; keep repos tiny enough for local 4K–8K models.
- Add versioned **agent-level fixtures** (golden capsules for planner inputs,
  golden validated plans/capsules for developer inputs, intake prompts) under
  `tests/eval/agent_cases.yaml`/fixtures, separate from end-to-end task cases;
  mark which agent input contract each fixture targets.
- Define case acceptance rules: ambiguous cases marked `unscored` (like routing
  eval) rather than training to questionable labels; every case has a failing
  baseline test and a known passing fix or expected diff.
- Define the declarative eval definition/config schema (see execution model
  above): eval project source (`local` path or `repo` + pinned ref), target
  adapter, dataset/cases, input/workspace adapters, collectors, scorer profiles,
  repeats, overrides and timeout; validate it fail-closed.
- Define the **baseline configurations** before running:
  - `bug_fix_local` current capsule pipeline.
  - `bug_fix` (non-capsule) as comparison if runnable in the same harness.
  - Models: configured 3B and 7B local models (`llama3.2-3b-cpp`,
    `qwen2.5-7b-cpp`, plus any candidate alias added explicitly).
  - Deterministic settings: temperature 0 where supported, pinned prompt
    labels/model aliases, recorded git commit and capsule digest.
- Freeze dataset version and metric thresholds in the plan/report before
  looking at baseline results.

### E1 — Eval runner and artifact capture

- Add `scripts/bugfix_eval.py` (mirroring `scripts/routing_eval.py`) to run
  cases through the workflow/orchestrator or a controlled harness using the
  real sandbox, with `--case`, `--model`, `--workflow`, `--agent` (agent-level
  fixture eval), `--split`, `--out`, `--dry-run`, `--repeat N` and
  cache/resume controls; report success count/N per agent and per flow.
- Support a deterministic local fixture mode for unit tests (no LLM/sandbox)
  and a live mode for real model/sandbox runs.
- Implement the fixed `EvalRunner` lifecycle above in Brass code (prepare →
  preflight → target → collect → deterministic score → save), reusing existing
  sandbox/workflow primitives internally; target workflow/agent and overrides
  are inputs, not user-editable eval graph nodes.
- Keep evaluator checks outside the target model's workspace: capture the
  target diff and score it against a clean pinned checkout so hidden tests and
  scoring cannot be read or modified by the model under test.
- Implement eval project source resolution: local path for local CLI runs and
  git repo + pinned ref cloned into the sandbox for sandboxed/cluster/UI/CI
  runs; both expose the same suite layout and isolation semantics.
- Capture one durable record per attempt:
  - case/model/workflow/prompt label, git commit, capsule digest/provenance,
    model settings, timestamps, trace id/url.
  - workflow node statuses, structured `root_cause_v1` output (or rejection
    reason), rendered handoff, tool calls, patch/diff, git status, test output.
  - token usage, call count, retries, wall time, failure stage.
- Write results to versioned JSONL (e.g. `eval-results/<dataset-version>/…`)
  with a summary report; keep `tests/eval` fixtures and results separate.
- Make failures reproducible: preserve the failing sandbox log/diff summary
  (redacted) and the exact input/case id.

### E2 — Scoring and hallucination metrics

Primary outcomes (deterministic, code-scored):

- **Verified fix rate** — regression test fails before and passes after, plus
  existing tests pass; patch applies cleanly.
- **Per-agent success rate** — successful attempts / N runs for each isolated
  agent/fixture/model configuration (planner contract validity/root-cause
  accuracy; developer verified patch from golden plan), with confidence
  intervals and failure category breakdown.
- **Root-cause accuracy** — expected file/symbol/line or accepted set matches
  validated structured output.
- **Evidence validity** — all cited evidence IDs/symbols/files/spans exist in
  the capsule; `root_cause_v1` validator accepted vs rejected.
- **Patch correctness/scope** — diff touches only allowed file/symbol scope,
  no unrelated changes, no public-interface break unless declared.
- **Regression-test quality** — test targets the bug, fails on baseline and
  passes on fix; distinguishes "test passes trivially" from real fix.

Hallucination metrics (explicit taxonomy):

- `invalid_evidence_citation` — nonexistent evidence id/symbol/file/line.
- `fabricated_code_or_api` — references to code/APIs/tests not in the capsule
  or sandbox.
- `false_verification_claim` — claims tests/patch succeeded when deterministic
  check fails.
- `out_of_scope_or_wrong_target` — edits/causal claims outside target scope.
- Split each into **caught by validator** vs **silent downstream failure**; the
  silent rate is the primary hallucination signal.

Efficiency and process metrics: tokens, model calls, tool calls, latency,
retry count, cost estimate (where available), failure stage.

Optional qualitative scoring: LLM judge/human rubric for root-cause
explanation usefulness, calibrated on a sample; never replaces deterministic
test/scoping metrics.

### E3 — Baseline runs, report and go/no-go

- Run the frozen baseline matrix on the frozen split (report train/holdout
  separately and per difficulty/model). Include both **per-agent N-run result
  tables** and **end-to-end flow N-run result tables**, plus stage-attribution
  cross-tabs (e.g. planner success → developer success → verified fix). Start
  small if needed, then complete the full matrix before deciding.
- Publish a reproducible report page under `wiki/pages/research/` (or a ticket
  with `## Outcome`) with per-case/agent/flow aggregate results, success
  counts/N, trace links, failure taxonomy breakdown and confidence intervals.
- Record a decision using a pre-agreed decision matrix:
  - **Go** — SLM shows repeatable verified fixes on easy/medium cases with low
    silent hallucination; continue targeted improvements.
  - **Narrow** — works only on a bounded subset (e.g. easy, specific languages
    or with human review); restrict scope or require approval/escalation.
  - **Stop/No-go** — no meaningful verified-fix signal; stop SLM prompt/capsule
    tuning and use the eval evidence to choose the next path (larger model
    route, different task decomposition, deterministic-only tooling).
- Record the outcome in `decisions.md`; do not start E4/E6 prompt tuning before
  this record exists.

### E4 — Eval-driven prompt/context/model iterations (gated on E3)

- Only after E3: change one variable at a time (prompt label/version, capsule
  limits/include list, model alias, tool policy, retry/patch constraints) and
  re-run the same dataset.
- Keep a held-out split untouched for final gate; report regressions and cost,
  not only headline accuracy.
- Add CI-friendly regression gate: deterministic scoring/fixture tests run on
  every PR; live model eval runs on demand/nightly with a saved baseline delta.
- Feed failures back into cases only after preserving the old split (grow dataset
  with new holdout versions; avoid eval leakage).

### E5 — Langfuse experiments and online hooks

- Add dataset experiment export/sync for eval cases and scores where the
  self-hosted Langfuse supports it; attach existing trace ids/URLs to results.
- Keep deterministic code evaluators in Brass as source of truth; Langfuse is
  the trace/judge/comparison view, not the only record.
- If online sampling is added later, sample live `bug_fix_local` traces
  (~5–10%), score with code first and optional judge, and track drift against
  the baseline.

### E6 — Broader Phase 6 prompt/history track (after eval foundation)

- Prompt evals/scoring workflows and dataset regression gates generalized
  beyond bug fixing (routing + agent quality).
- Conversation/execution history and analytics using existing conversation
  store/runs/traces (no UI dashboard required first).
- Self-tuning prompt/skill experiments only if E3 shows a viable model loop and
  guardrails (held-out data, versioned prompts, human-approved promotion) from
  [`../research/self-tuning-skills.md`](../research/self-tuning-skills.md).

## Metrics and reporting rules

- Code evals for tests, evidence validity, diff scope, tool usage and
  hallucination; LLM judges/humans only for subjective explanation quality.
- Never report a single aggregate without per-model, per-split and per-difficulty
  breakdown.
- Report both **caught** and **silent** hallucination/failures; validator
  rejection is a useful outcome, not a model success.
- Freeze dataset/config/thresholds before baseline; version every change.
- Preserve raw outputs (redacted) and trace links for spot-checking.

## Files to create / modify

- `wiki/pages/plans/phase-6-evaluations.md` (this plan) and a results page
  under `wiki/pages/research/` after E3.
- `tests/eval/bugfix_cases.yaml` plus fixture repos/mutations under
  `tests/fixtures/bugfix_eval/` (or `samples/` if needed by sandbox workflow).
- `tests/eval/agent_cases.yaml` plus golden plan/capsule/input fixtures under
  `tests/fixtures/agent_eval/`.
- `scripts/bugfix_eval.py` — flow/agent dataset runner, N-run repetition,
  scoring, JSONL/report output, and declarative eval definition loader.
- Eval adapters/scorer registry in `app/` (target/input/workspace/collector
  interfaces + named deterministic scorer profiles).
- `app/` eval helpers (e.g. deterministic scoring/metrics module) if needed;
  keep model/sandbox invocation reusable from tests.
- `tests/` unit tests for case schema, scoring/hallucination classification,
  fixture reproduction and report serialization.

## Acceptance criteria

- Frozen `bugfix_cases.yaml` with 20–30 reproducible cases, train/holdout split
  and at least Python + Free Pascal; every case has expected outcome, test
  command and baseline fail/pass proof.
- Frozen `agent_cases.yaml`/golden fixtures for each tested agent role
  (`planner_local`, `developer_local`, `intake_local`; optional reviewer), with
  role-specific success contract and no leakage of expected results/hidden
  tests into agent input.
- `scripts/bugfix_eval.py` loads declarative eval definitions and runs both
  agent-level and flow-level configurations with N repeats, writes JSONL with
  trace id/url, diff, node statuses, tokens/latency and failure stage, and has
  deterministic offline tests. Adding a new agent/workflow target requires only
  config + fixtures (+ a registered scorer for a new output contract).
- Metrics and hallucination taxonomy implemented in code; summary report
  includes verified fix rate, per-agent success count/N, root-cause/evidence
  validity, patch scope, regression-test quality, caught vs silent
  hallucination, tokens/calls/time, per-model/split/difficulty breakdown and
  stage attribution.
- Baseline matrix run and report published; go/narrow/no-go decision recorded
  in `decisions.md` before any prompt/context tuning.
- Live eval is opt-in/nightly (not required on every PR); deterministic eval
  logic and fixtures pass in normal test suite.
- Later Phase 6 history/analytics/self-tuning work has a documented eval-backed
  gate, not an assumption that SLMs work.

## Risks and mitigations

- **Benchmark too small/overfit** → holdout split, new holdout versions, and
  case diversity across failure modes; don't tune on holdout.
- **Fixture leakage or repo mutation drift** → pin commits/mutations and verify
  baseline tests in CI before model runs.
- **Judge noise** → code-first scoring, calibrated judge/human only for fuzzy
  root-cause quality.
- **Sandbox/model nondeterminism** → temperature 0 where possible, repeat runs
  for variance, pin prompt labels/model aliases, record environment.
- **Cost/latency of live runs** → small cases, staged matrix, resume/cache,
  nightly rather than every PR.
- **Hallucination escaping detection** → explicit silent-failure audit on a
  sample with diff/test inspection; don't rely only on schema validation.
- **Attaching success to weak signal** → pre-register go/no-go thresholds and
  report uncertainty/confidence intervals.
