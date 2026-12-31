---
created: 2026-12-22
type: plan
status: in-progress
summary: Implementation plan for Brass Context Capsule v1 — deterministic builder, Python and Free Pascal adapters, script-node MVP, bug-fix vertical slice and evidence validation before the A6 Web UI; multi-language adapters and evals follow in Phase 6.
---

# Brass Context Capsule — implementation plan

Companion to [`../specs/brass-context-capsule.md`](../specs/brass-context-capsule.md).
This plan covers Phase 5 / A5.6 (**Capsule v1**, pre-UI) and the Phase 6
follow-ups.

Related: [`../specs/brass-context-capsule.md`](../specs/brass-context-capsule.md),
[`brass-bugfix-local-strategy.md`](brass-bugfix-local-strategy.md),
[`phase-6-evaluations.md`](phase-6-evaluations.md) (eval-first gate),
[`../workflows-and-sandboxes.md`](../workflows-and-sandboxes.md),
[`../plans/phase-4-5-multiagent-workflows-v1.md`](phase-4-5-multiagent-workflows-v1.md),
[`../specs/admin-control-plane.md`](../specs/admin-control-plane.md),
[`../research/brass-section-web-ui.md`](../research/brass-section-web-ui.md).

## Goal

Prove the Brass Context Capsule concept with one deterministic vertical slice:
build a bounded evidence capsule from a real repository in the workflow sandbox,
give it to a local small-model agent, validate its structured answer against the
capsule's evidence ids, and measure whether this improves bug-fix reliability
over the current repo-exploration flow.

## Phase placement

- **A5.5 workflow run cancellation** is ready now (pre-UI operator control).
- **A5.6 Brass Context Capsule v1** runs before **A6 Brass Section Web UI**.
  A5.6 is scoped to a script-node MVP so it does not block A6 or require a new
  workflow node kind immediately.
- **Phase 6 follow-ups** (after A6 or alongside A6.2): native `kind: capsule`
  node, multi-language adapters, LSP integration, retry/rebuild loops,
  capsule benchmarks and artifact inspection in the UI.

## Milestones

### BC0 — Schema + docs

- Define the `Capsule` artifact schema in one place (task, target, problem,
  evidence items with stable ids, scope, relations, tests, contracts,
  constraints, budget, provenance).
- Define `context.mode` policy (`required` / `auto` / `off`) so capsules are
  applied only when the model/task needs them, not to every workflow node.
- Document declaration/management contract and mermaid flows in the spec.
- Define confidence/provenance vocabulary (`semantic`, `syntactic`, `textual`).

### BC1 — Deterministic builder + Python and Free Pascal adapters + artifact ref

- Add a `brass-capsule` builder package/CLI usable inside the sandbox:
  - resolve target (explicit file/symbol, or bounded candidate search from
    problem hints; stack-trace parsing if present, including FPC line info),
  - Python adapter (stdlib `ast`) extracting source span, enclosing scope,
    imports/fields, syntactic dependencies/callers and test candidates,
  - Free Pascal adapter (Tree-sitter `tree-sitter-pascal` grammar) extracting
    source span, enclosing unit/class/routine scope, `uses` clauses/symbols,
    syntactic dependencies/callers and test candidates (fpcunit/text search),
  - generic textual fallback (v1 bounded stdlib scan; ctags/ripgrep optional
    later) marked lower confidence for other languages,
  - dedupe, priority ranking, token budget fit with recorded omissions,
  - write JSON artifact + digest + compact summary metadata.
- Add the shared Tree-sitter runtime + pinned Pascal grammar behind the
  `LanguageAdapter` interface; pin PyPI `tree-sitter-pascal==0.11.0` with the
  tested compatible `tree-sitter` wheel in the sandbox image and host extra;
  keep parser/builder versions in provenance (D-53).
- Make the builder and bundled grammar available in the sandbox image (or as a
  copied script in `/workspace/.brass/`), pinned by image/version; keep the
  capsule package stdlib-first with the grammar as the only optional dependency
  in v1.
- Write artifact to `$SANDBOX_WORKDIR/.brass/capsules/<node-id>.json`, use the
  compact `CapsuleRef`/artifact accessor contract (D-52), validate/sanitize node
  IDs, verify `expected_sha256` on accessor reads, and expose CLI args for
  script-node invocation (documented in the spec's CLI contract).
- Record parser/grammar package versions in `provenance.parser_versions`
  (`tree-sitter`, `tree-sitter-pascal`), validate schema confidence/producer
  vocabulary fail-closed, and ship the `scripts/brass-capsule` wrapper that
  inserts `/opt/brass-capsules` ahead of any target-repo `app` package.
- Ensure no secrets or unbounded logs are copied into the artifact.
- **Release follow-up:** after `Dockerfile.sandbox` changes, run the manual
  **Build sandbox image** GitHub workflow and re-pin the printed digest in
  `config/sandbox.yaml` profiles and homelab `SANDBOX_IMAGE` before relying on
  `brass-capsule` in real sandboxes (BC2 e2e must use the new digest).

### BC2 — Workflow integration (MVP first)

- **MVP:** register `config/scripts/capsule_build.yaml` (wraps
  `brass-capsule build "$@"` / CLI fallback) and invoke it as a deterministic
  `script` node after `git_prep`; stdout is a strict `CapsuleRef` JSON parsed
  into `nodes_state[node].capsule_ref` (and `script_results`); malformed refs
  fail the script node closed with `invalid_capsule_ref`.
- Add minimal agent node config `context: {mode, capsule}` (D-54):
  - only valid on `agent` nodes; `required` needs `capsule`; `off` forbids
    `capsule`; `auto` without `capsule` keeps the generic path;
  - `capsule` must reference an upstream deterministic `script` node whose
    `ref` is `capsule_build`; unknown/downstream/wrong-kind bindings fail
    workflow validation closed;
  - a capsule-bound agent gets `render_capsule` (`capsule_v1`) as its primary
    evidence message instead of generic `_context_messages()` concatenation;
    artifact loading goes through `SandboxArtifactAccessor` + raw
    `sandbox.read_text`, requires `.brass/capsules/<name>.json` paths and
    verifies `sha256`, capsule id, schema version, target ids, task kind,
    builder, adapters and budget fields against the ref; any
    load/digest/schema/consistency failure fails the agent node closed.
  - local/docker/kubernetes sandboxes expose a consistent `SANDBOX_WORKDIR` so
    capsule CLI defaults and sandbox reads agree.
- **After MVP validation:** promote to a first-class `kind: capsule` workflow
  node and `context.capsule` agent binding if it proves useful; validate refs,
  upstream ordering, adapter names, budget and sandbox requirements fail-closed.
- Keep the existing context path for non-capsule workflows so nothing regresses.

### BC3 — `bug_fix_local` vertical slice + validation

- Update `samples/bug_fix_local`:
  - add a capsule-build step after `git_prep` (`task` transform extracts the
    current user content into a readable `problem` plus concise `question` and
    `hints`; `bug_context` script node with `ref: capsule_build` receives those
    values, target `root_cause_v1`, constraints, 1200-token budget),
  - give the planner/investigator the rendered capsule only (no repo discovery
    tools, or strictly bounded fallback),
  - **planner card updated (D-55):** `planner_local` now has `tools: []`,
    `mcp: []`, `skills: []`, and a capsule-only prompt that outputs the
    `root_cause_v1` JSON contract; no sandbox repo tools or discovery prompts
    remain for this step,
  - define a structured output contract for the step (root cause, evidence ids,
    proposed target edits/constraints) and validate it deterministically:
    `root_cause_v1` requires root_cause, existing evidence_ids, 1-5 edits with
    target-file/inside-target-span lines, exact `find` matching capsule source
    evidence, known symbols and bounded constraints.
- Add a validator (`app/capsules/validation.py`): reject citations to
  symbols/files/spans absent from the capsule, reject malformed JSON, unknown
  fields, out-of-scope files/spans, hallucinated symbols, mismatched `find`
  text, all four handoff markers inside `find`/`replace`, and plans whose
  rendered handoff exceeds the bounded size.
- Keep developer patch application unchanged in v1; the validated plan renders
  to the existing `PLAN_READY` STEP/FIND/REPLACE bounded handoff for the
  developer's generic `[plan]` context. Invalid planner output fails the plan
  node closed and stops downstream nodes.
- Add seeded-bug eval/test fixtures: Python (`tests/fixtures/capsules/
  python_seeded_bug`) and minimal Free Pascal (`tests/fixtures/capsules/
  pascal_seeded_bug`, unit + program + fpcunit test) with expected
  evidence/cause/relations, exercising both adapters end-to-end.

### BC4 — Multi-language adapters and budget hardening

- Extend Tree-sitter/language query support behind the `LanguageAdapter`
  interface beyond Python and Free Pascal for the next target languages
  (TypeScript/JS/Angular/Vue, Go, Rust, C#/.NET, PHP, Dart, Kotlin, Bash, etc.;
  see the spec's ready-analyzers table). New adapters declare their own aliases,
  prefixes and extensions; `adapters/base.py` stays language-agnostic and
  `AdapterRegistry` owns detection/alias dispatch.
- Add optional LSP tier for semantic references/call hierarchy where servers are
  available (e.g. `pasls`, `gopls`, `pyright`, `rust-analyzer`, Roslyn, Dart
  analysis server); record `confidence: semantic`.
- Add a real token estimator for local llama.cpp context/output budgets and
  prove the capsule + prompt + tools fit the 4K model profile.
- Keep textual/ctags fallback explicit and lower confidence.

### BC5 — Recovery, evals, observability and UI exposure

- Bounded failure-specific recovery: rebuild/expand capsule when a symbol is
  missing, a patch fails or a test regresses; stop and escalate after the retry
  limit.
- Add capsule lifecycle events + Langfuse metadata and artifact retention.
- Benchmark current workflow vs capsule workflow on 30–50 small bug-fix tasks:
  root-cause accuracy, regression-test correctness, patch apply rate, verified
  fix rate, regressions introduced, hallucinated symbols, tokens, calls, time.
- Expose capsule workflow node/forms and optional read-only artifact inspection
  in the A6 Web UI (A6.2) and Admin API if needed.

## Files to create / modify

Likely v1 touch points (final names decided during implementation):

- `app/capsules/` (new): schema models, builder orchestration, adapters
  (`base.py`, `python.py`, `pascal.py`; shared `treesitter.py`, later `lsp.py`),
  budget/ranking, renderers, artifact store/ref helpers.
- `scripts/brass-capsule`: safe wrapper around the bundled `app.capsules.cli`
  entrypoint (avoids target-repo `app` package shadowing).
- `Dockerfile.sandbox` / sandbox image build: install builder/adapters and
  pinned `tree-sitter-pascal` grammar (optional `pasls`/other LSP servers later).
- `app/orchestration/workflows.py`: context binding for capsule-bound agents;
  later `kind: capsule` node validation/compiler and capsule metadata in
  `nodes_state`.
- `app/orchestration/state.py` / `app/services/runs.py`: capsule refs/digests in
  run state, tracing events, cancellation/approval cleanup alignment.
- `app/services/sandbox.py`: artifact refs/reads or path contract if needed.
- `app/agents/generic.py`: structured output contract support/evidence citation
  validation hooks; keep `_fit_context` as safety net.
- `config/prompts/*` and `samples/bug_fix_local/*`: capsule prompt templates and
  workflow/agent cards for the vertical slice.
- `tests/`: schema/builder/adapter tests, workflow binding tests, fake adapter
  fixture, evidence validation tests, sandbox image/CLI tests, eval harness.

## Acceptance criteria (v1)

- A deterministic builder produces a valid capsule JSON artifact for Python and
  Free Pascal targets from actual sandbox repo checkouts (Pascal via pinned
  Tree-sitter grammar, `confidence: syntactic`; generic fallback stays for other
  languages). Provenance records parser/grammar package versions.
- The capsule includes target source with line numbers, scope, direct
  dependencies, callers, tests, contracts, constraints, budget metadata and
  provenance; malformed artifacts fail schema validation with `ValueError`, and
  digest verification catches tampered artifacts.
- Budget overflow drops lowest-priority evidence first, records omissions, and
  never silently cuts the target source.
- A capsule-bound agent step receives the rendered capsule with evidence ids and
  produces a structured result; validation rejects nonexistent evidence ids and
  out-of-scope edits.
- `bug_fix_local` has a working capsule vertical slice and a reproducible eval
  case; existing non-capsule workflows/tests stay green.
- Capsule refs/digests are visible in run state/events; cancellation (A5.5 and
  approval resume) cleans/retains artifacts consistently.
- `uv run pytest -q`, `uv run ruff check .`, `uv run mypy app` pass.

## Risks and mitigations

- **Scope creep into a full indexer/compiler** → keep the capsule schema simple;
  adapters are thin; `semantic`/`syntactic`/`textual` confidence is explicit.
- **State/checkpoint bloat** → artifact payload stays in sandbox/artifact store;
  state holds refs/digests only (D-36).
- **Token budget mismatch on local 4K models** → model-aware budget passed to
  builder; measure real usable context with tools/skills; protect latest target
  evidence.
- **Sandbox lifetime / approval resume** → retain artifact with run/approval
  record; verify digest/commit on resume; deterministic rebuild if missing.
- **Language adapter maintenance** → one interface; start Python and Free Pascal
  in v1; add further languages only with fixtures and confidence labeling.
- **Small-model still needs discovery** → v1 removes planner repo tools for the
  capsule-bound step; expose `omitted`/candidate info so failure produces a
  deterministic rebuild/expand step, not free exploration.
- **UI coupling** → ship as script-node MVP first; decide on native node before
  A6 workflow forms/DAG are implemented.
- **Secrets/PII in code/bug text** → bounded excerpts, redaction, run-scoped
  retention, no cross-user cache without isolation. Redaction is restricted to
  high-confidence token shapes, auth/private-key headers and literal-looking
  quoted/key-value secrets so normal code expressions (`token = os.environ[...]`,
  `self.password = get_password()`, type annotations, conditionals) stay exact
  for patch/find matching.
