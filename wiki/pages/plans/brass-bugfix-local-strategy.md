---
created: 2026-12-22
type: plan
status: proposed
summary: Curated implementation strategy for small-model bug fixing in Brass — triage of the raw bug-fix-local ideas, three-layer roadmap around Brass Context Capsule, discarded approaches, and sequencing by phase.
---

# Brass bug-fix-local strategy (curated ideas and implementation order)

This is the **curated planning reference** for improving `bug_fix_local` with
small local models. It replaces the sprawling raw brainstorm
[`../../raw/03-bug-fix-local-ideas.md`](../../raw/03-bug-fix-local-ideas.md) as
the source to work from. The raw file stays as historical notes; this page
decides what is worth doing, what is absorbed into other concepts, what is
deferred, and what should be discarded.

Related: [`../specs/brass-context-capsule.md`](../specs/brass-context-capsule.md),
[`brass-context-capsule.md`](brass-context-capsule.md),
[`phase-4-5-multiagent-workflows-v1.md`](phase-4-5-multiagent-workflows-v1.md),
[`phase-6-evaluations.md`](phase-6-evaluations.md) (eval-first gate for 3B–7B
bug-fix viability),
[`../workflows-and-sandboxes.md`](../workflows-and-sandboxes.md),
[`../specs/admin-control-plane.md`](../specs/admin-control-plane.md),
[`../../decisions.md`](../../decisions.md) D-34…D-40, D-49, D-50.

## Core thesis

**Don't try to make a 3B model behave like a senior developer with a large
context window. Design a workflow where it never needs to.**

Instead of asking the model to understand a repository, Brass constructs a
small, verifiable engineering task from the repository:

1. deterministic tooling knows the repository and narrows the location,
2. a **Brass Context Capsule** supplies bounded evidence for one reasoning step,
3. the model returns checkable structured claims/plans,
4. deterministic validation and tests decide whether the work succeeded.

Three abstractions anchor this:

- **`SymbolGraph` / language adapters** — deterministic knowledge of code.
- **`Capsule`** — bounded, evidence-backed context for one task.
- **`FixPlan`** — structured, verifiable contract describing an intended change.

## What Brass already has

| Capability | Current state |
|---|---|
| Deterministic script nodes and registry scripts | Implemented (`config/scripts/*.yaml`, `app/orchestration/workflows.py`) — used by `git_prep`/`git_publish` |
| Sandbox workspace + bounded tools | Implemented (`read_file`, `grep`, `apply_patch`, `exec`, patch/git tools) |
| Fresh isolated context per workflow node | Implemented (D-40) — no hidden cross-agent transcript |
| Compact state / artifact refs discipline | Decided (D-36); state holds compact results, repo stays in sandbox |
| Workflow node kinds | `agent`, `branch`, `parallel`, `approval`, `transform`, `script`; acyclic v1 |
| Local 4K model support | Implemented via `context_tokens`, `max_output_tokens`, `text_json` protocol |
| Run cancellation + approvals | Implemented (A5.5 ready) |
| Capsule concept + plan | Documented (D-49, D-50); not implemented yet |
| Symbol/AST extraction, tests in bug-fix workflow, structured step output | Not implemented |

## The three layers

Do not treat the raw ideas as independent features. Group them into three
layers and build in order.

```mermaid
flowchart LR
    subgraph L1["Layer 1 — Evidence"]
        FL["Fault localization / target resolution"] --> CB["Brass Context Capsule builder"]
        AD["Language adapter / symbol extraction"] --> CB
    end
    subgraph L2["Layer 2 — Checkable reasoning"]
        CB --> INV["Investigation pass<br/>(root cause / hypothesis)"]
        INV --> VAL["Evidence + schema validation"]
    end
    subgraph L3["Layer 3 — Verified edits"]
        VAL --> FP["FixPlan + regression test plan"]
        FP --> TEST["Regression test first<br/>(must fail for expected reason)"]
        TEST --> PATCH["Constrained patch<br/>(hash / symbol / scope)"]
        PATCH --> DET["Deterministic validation<br/>syntax + targeted + existing tests + diff scope"]
    end
```

### Layer 1 — Give the model the right evidence (Phase 5 / A5.6)

Scope: **Capsule v1 vertical slice**.

- **Language adapters + minimal symbol extraction** (Python via stdlib `ast` and
  Free Pascal via Tree-sitter `tree-sitter-pascal` in v1; generic textual
  fallback): exact source span, enclosing scope, imports/`uses`/fields,
  syntactic dependencies/callers, test candidates.
- **Fault localization / target resolution**: rank candidate locations from
  stack traces, failing tests, recent diff, test discovery, symbol/text search
  and the bug description. Scores are search-priority heuristics, not
  probabilities.
- **Brass Context Capsule builder**: resolve target, gather evidence, dedupe,
  rank by priority, fit model budget, record provenance/confidence/omissions,
  write artifact + digest, expose compact ref in workflow state.
- **Deterministic scripts for repo work**: file discovery, git status/diff, test
  discovery/execution, syntax checks, patch apply/scope checks. The LLM never
  decides whether these operations succeeded.
- **Minimal eval fixture**: one or more seeded bugs with expected evidence/cause
  and success metrics, growing into a benchmark later.

### Layer 2 — Make the model return checkable claims (A5.6 → Phase 6)

- **Structured step outputs**: e.g. root cause + evidence IDs + confidence;
  fix plan + target symbols/files + constraints; hypothesis with supporting and
  contradicting evidence + verification method + status.
- **Evidence validation**: every cited file/line/symbol/evidence ID must exist in
  the capsule; malformed or out-of-scope outputs are rejected deterministically.
- **Specialized isolated passes** (start with 2–3, not five): investigation,
  fix planning, adversarial plan review. Each pass gets its own capsule or
  bounded view; **pass summaries with source references, never summaries alone**.
- **Hypothesis-driven debugging** and a **counterexample pass** once structured
  claims exist. Absence of a counterexample is not proof; tests remain
  authoritative.

### Layer 3 — Verify edits deterministically (Phase 6)

- **Regression-test-first workflow**: write a test demonstrating the bug → run
  it and confirm it fails for the expected reason → apply minimal patch → test
  passes → existing tests pass → inspect diff scope.
- **Constrained editing contract**: expected original content hash, target
  symbol, permitted file/symbol scope, preserved signatures/exception types,
  patch not whole-file rewrite.
- **Two-step editing**: semantic fix plan first, diff generation second (can use
  different models).
- **Bounded failure-specific recovery**: missing symbol → rebuild capsule;
  patch fail → refresh source; syntax error → return parser diagnostics; test
  fail → return failure output + relevant source; existing test breaks → expand
  to affected caller; repeated failure → stop and escalate to larger model/human.
  No unlimited retries. Note v1 workflows are acyclic, so use unrolled recovery
  branches until bounded-loop support exists.

## Raw idea triage

Every numbered idea from the raw doc, with a verdict:

| Raw idea | Verdict | Where it lands / why |
|---|---|---|
| 1. Hierarchical decomposition by splitting files into methods | **Adapt, don't implement literally** | Naive method splits destroy class/state context. Capsule + symbol scope supplies hierarchy safely. |
| 2. Hierarchy of context + AST/symbol graph | **Keep** | Absorbed into `LanguageAdapter`/minimal symbol graph + capsule builder. Start on-demand, not a giant indexer. |
| 3. Dedicated fault-localization phase | **Keep — high priority** | Part of Capsule v1 target resolution; rule-based candidates + evidence. |
| 4. Multiple specialized planner passes | **Keep — Phase 6** | Maps to isolated workflow nodes + capsules. Start with investigation + plan/review; summaries + source refs. |
| 5. Hypothesis-driven loop + counterexamples | **Keep — Phase 6** | Requires structured claims/evidence validation first. |
| 6. Aggressive edit constraints + two-step patch | **Keep — Phase 6** | Extends existing `apply_patch`; add hash/symbol/scope/syntax/test checks. |
| 7. Deterministic tools do repo work | **Keep — already aligned** | Expand script-node use; enforce "LLM never decides deterministic success". |
| 8. Context capsules | **Keep — now** | Documented and scheduled (A5.6); centerpiece of Layer 1. |
| 9. Test-driven bug fixing | **Keep — high value, Phase 6** | Brass currently doesn't verify tests in `bug_fix_local`; regression-test-first is the next big reliability gain. |
| 10. Multiple small models as specialized agents | **Keep with restraint — Phase 6** | Use role-specialized workflow agents/prompts with isolated contexts; avoid independent full-problem agents. |
| 11. Proposed Brass architecture + bounded retries | **End-state reference** | Implement incrementally through Layers 1–3; don't build the whole pipeline at once. |
| 12. What to implement first | **Use, reordered** | Order: capsule + adapter → fault localization → validation → test-first/constrained patch → specialized passes. |
| 13. How to measure | **Keep — start small** | Seed fixtures in CI now; grow to 30–50 tasks when there is a comparison to run. Measure verified fix rate, hallucinations, tokens, calls, time. |
| 14. Capability escalation by task complexity | **Defer — evidence-gated** | Useful once evals show where local models fail; overlaps existing model/workflow selection. |

## Discarded / not recommended

These ideas or interpretations should be explicitly avoided:

1. **Naive file → method text splitting.** It destroys class/state/configuration
   context and produces subtle model errors. Use symbol-aware capsule scopes.
2. **Asking the LLM whether a deterministic operation succeeded.** Patch
   application, parsing, tests and scope checks are decided by Brass/scripts.
3. **Passing summaries without source references between planning stages.**
   Always carry evidence IDs and file:line/source references so later stages can
   verify claims independently.
4. **Running multiple independent agents solving the whole problem.** Expensive
   and amplifies hallucinations. Specialize roles instead; keep the adversarial
   reviewer isolated from the patch generator's reasoning.
5. **Whole-file rewrites or full-repo dumps.** Violates small-model constraints
   and the capsule idea; prefer constrained patches and bounded evidence.
6. **Unlimited retries with the same prompt/model.** Repeated failure under the
   same conditions makes small models worse; use failure-specific recovery and
   bounded retries, then escalate.
7. **Treating a ranking score as a probability** or absence of a counterexample
   as proof. Scores are search priorities; tests/checks are authoritative.
8. **Building a universal multi-language index upfront.** Start with one language
   adapter and textual fallback; add languages behind one interface with
   fixtures and confidence labels.
9. **Turning capsules into transcripts, handoffs or long-term memory.** A Brass
   Context Capsule is a bounded evidence artifact for one step, not conversation
   history or user memory.

## Recommended implementation sequence

| Step | Phase | Scope | Raw ideas covered |
|---|---|---|---|
| 1 | A5.6 | Capsule schema + Python and Free Pascal adapters + artifact ref + builder script CLI | 2, 7, 8 |
| 2 | A5.6 | Fault localization / target resolution with ranked candidates | 3 |
| 3 | A5.6 | Capsule-bound `bug_fix_local` planner with structured root-cause/evidence validation + small fixture eval + minimal Free Pascal fixture | 4 (first pass), 8, 13 (minimal) |
| 4 | Phase 6 | Constrained patch contract + deterministic syntax/scope checks + regression-test-first workflow | 6, 7, 9 |
| 5 | Phase 6 | Specialized passes (investigation/plan/review), hypothesis ledger, counterexample check | 4, 5, 10 |
| 6 | Phase 6 | Bounded recovery/rebuild loops, token-budget hardening, multi-language adapters; grow benchmark and add capability escalation if justified | 11, 13, 14 |

## Target `bug_fix_local` flow (directional)

```mermaid
flowchart TD
    A["Bug report + repo URL"] --> B["intake + git_prep scripts"]
    B --> C["deterministic scan + fault localization<br/>(candidates + evidence)"]
    C --> D["Brass Context Capsule build"]
    D --> E["investigation pass<br/>(capsule only)"]
    E --> F{"schema + evidence valid?"}
    F -->|no| R["rebuild/expand capsule<br/>bounded recovery"]
    R --> D
    F -->|yes| G["FixPlan + regression test plan"]
    G --> H["test-first: write failing test,<br/>deterministically confirm failure reason"]
    H --> I["constrained patch generation"]
    I --> J{"deterministic validation:<br/>apply, syntax, target tests,<br/>existing tests, diff scope"}
    J -->|fail| R
    J -->|pass| K["review + publish"]
```

The exact flow will be refined by eval evidence. In the current acyclic workflow
engine, retry/recovery edges are unrolled as explicit branches/nodes; bounded
loops come later.

## Measuring success

Track at every milestone, comparing against the current `bug_fix_local` flow:

- correct root-cause identification / candidate ranking quality,
- regression test correctness and that it fails for the expected reason,
- patch apply rate, syntax validity, scope compliance,
- verified fix rate (primary metric — not model-claimed success),
- regressions introduced in existing tests,
- hallucinated file/symbol references,
- token consumption, LLM calls and total time.

Start with a few deterministic seeded-bug fixtures (CI-friendly); grow to a
30–50-task benchmark only after Layers 1–2 exist so there is a meaningful A/B
comparison.

## Non-goals for now

- Full compiler-grade multi-language index.
- Autonomous merge/deploy; humans remain the merge authority.
- Replacing larger/remote models for broad reasoning; local models do scoped
  tasks, remote models/humans handle escalation.
- Storing repo contents or full transcripts in workflow state (D-36).
