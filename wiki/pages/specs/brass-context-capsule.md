---
created: 2026-12-22
type: spec
status: proposed
summary: Brass Context Capsule — a deterministic, bounded, evidence-backed context package built per workflow step for one agent pass, including concept, diagrams, workflow declaration and lifecycle.
---

# Brass Context Capsule

This page defines **Brass Context Capsule** as a Brass-specific concept. The name
is intentionally distinct from external projects that also use "context capsule"
(agent handoff files, task/acceptance gates, documentation packs or MCP retrieval
servers). In Brass, a context capsule is **not** conversation memory, a session
handoff, a task checklist or a repo index.

> **Definition.** A **Brass Context Capsule** is a small, self-contained,
> evidence-backed package of context that Brass builds deterministically for
> **one reasoning step**, fits to that step's token budget, and hands to one
> agent pass.

> **On-demand principle.** Brass Context Capsules are an on-demand context
> strategy for reasoning steps that benefit from bounded, evidence-backed input —
> mandatory where the model/task needs it, optional where the model can handle
> broader context, and skipped where deterministic scripts or open-ended
> exploration are the right tools.

Capsules are not mandatory for every workflow node or every model. Match the
context strategy to model capability and task ambiguity; a local 4K model doing
a localized bug fix needs a capsule, while a large-context model exploring a
new feature design may do better with broader tools/context. Deterministic
`git_prep`/`git_publish` scripts need no capsule at all.

Target workflow control (proposed):

| Mode | Behaviour |
|---|---|
| `required` | Capsule must be built and consumed by the step; no free repo exploration (local 4K agents or high-precision tasks). |
| `auto` | Brass chooses from the model context budget and task kind: capsule for small models / localized edits; broader context or tools for large models / exploratory tasks. |
| `off` | No capsule; agent gets the raw request plus configured context/tools (deterministic scripts, open-ended exploration/design). |

MVP implementation note (BC2): `required` loads the bound capsule and fails
closed if it is missing/invalid; `auto` consumes the capsule when `capsule` is
bound and otherwise keeps the generic context path; `off` always keeps the
generic path and may not name a `capsule` node.

Even when a capsule is used, the model needs an escape hatch: the capsule records
omissions, and missing-evidence/symbol failures trigger a deterministic
rebuild/expand or bounded retrieval fallback rather than trapping the agent in a
bad capsule.

Related: [`../plans/brass-context-capsule.md`](../plans/brass-context-capsule.md),
[`../plans/brass-bugfix-local-strategy.md`](../plans/brass-bugfix-local-strategy.md),
[`../workflows-and-sandboxes.md`](../workflows-and-sandboxes.md),
[`../plans/phase-4-5-multiagent-workflows-v1.md`](../plans/phase-4-5-multiagent-workflows-v1.md),
[`../specs/admin-control-plane.md`](admin-control-plane.md),
[`../research/brass-section-web-ui.md`](../research/brass-section-web-ui.md),
[`../../decisions.md`](../../decisions.md).

## In one minute (plain-language explanation)

Imagine a very busy specialist with a tiny desk — a local 3B model with a 4K
context window. It cannot read the whole repository or remember a long chat.

Before asking the specialist a question, an assistant does the boring
deterministic work:

- finds the one function that is probably relevant,
- copies the exact source lines with line numbers,
- copies the class fields and imports it needs,
- notes what it calls and who calls it,
- finds related tests and expected behavior,
- adds the bug report and the rules ("do not change public interfaces"),
- checks everything fits on the small desk.

The assistant hands over a labelled folder containing only those pages. The
specialist reads that folder and answers one explicit question.

**That folder is a Brass Context Capsule.**

The important split:

- **Brass (deterministic scripts, adapters, builder)** decides *what* evidence
  exists, gathers it, ranks it, budgets it and validates answers against it.
- **The agent (small LLM)** only reasons over the supplied evidence and returns
  a structured answer.
- **The workflow card** declares when a capsule is needed, for what task, and
  which agent consumes it.

A capsule is **not** the agent's system prompt. The prompt supplies the role and
output contract; the capsule supplies the task and the evidence.

## What is inside a capsule

| Field | Meaning |
|---|---|
| `capsule_id` / `version` | Stable identity and schema version of this capsule artifact. |
| `provenance` | Repo commit, `workflow_id`, `node_id`, config version, builder version, adapter versions and parser/grammar package versions (`parser_versions`). Deterministic fields only (no timestamps) so identical inputs/versions produce the same artifact digest. |
| `task` | What this step must answer: kind (`investigate_bug`, `explain`, `propose_patch`, ...), question/objective, expected output contract. |
| `problem` | User bug report / issue excerpt / failing test / stack trace (bounded). |
| `target` | Canonical symbol id, language, kind, file, line span. Optional candidate list with scores. |
| `evidence` | Numbered items (`E1`, `E2`, ...) with kind, file, line span, optional symbol, bounded text, producer (`ast`, `tree_sitter`, `lsp`, `ctags`, `ripgrep`, `textual`, `manual`), confidence (`semantic`, `syntactic`, `textual`). |
| `scope` | Enclosing class/module/namespace, fields, imports, public signature. |
| `relations` | Direct dependencies (callees/types) and callers/references, each with relation, target id, confidence and provenance. |
| `tests` | Related test symbols/files, failing-test output, and how they were associated. |
| `contracts` | Expected behavior inferred from docstrings, type signatures, annotations, tests, issue text. |
| `constraints` | Allowed edit scope, do-not-change rules, token/output limits for this step. |
| `budget` | Requested/used tokens, truncation flags, omitted items. |

Example shape:

```json
{
  "capsule_id": "cap_01J...",
  "version": 1,
  "provenance": {
    "repo_commit": "abc1234",
    "workflow_id": "bug_fix_capsule",
    "node_id": "bug_context",
    "builder": "brass-capsule/0.1",
    "adapters": ["python-ast/0.1"],
    "config_version": "sha256:...",
    "parser_versions": {"python-ast": "stdlib"}
  },
  "task": {
    "kind": "investigate_bug",
    "question": "Why does an empty username pass validation?",
    "output_contract": "root_cause_v1"
  },
  "problem": {
    "text": "Creating a user with an empty username succeeds.",
    "source": "user_request"
  },
  "target": {
    "id": "py:app/users/service.py#UserService.validate",
    "language": "python",
    "kind": "method",
    "file": "app/users/service.py",
    "span": {"start": 40, "end": 52}
  },
  "evidence": [
    {
      "id": "E1",
      "kind": "source",
      "symbol": "py:app/users/service.py#UserService.validate",
      "file": "app/users/service.py",
      "lines": "40-52",
      "text": "40: def validate(self, username: str):\n41:     if not username:\n42:         return\n43:     self._check_length(username)",
      "producer": "ast",
      "confidence": "syntactic"
    }
  ],
  "scope": {"class": "UserService", "imports": ["..."], "fields": ["..."]},
  "relations": [
    {
      "relation": "called_by",
      "target": "py:app/api/user_controller.py#UserController.register",
      "confidence": "syntactic",
      "producer": "ast"
    }
  ],
  "tests": [
    {
      "id": "py:tests/test_users.py#test_create_user_empty_username",
      "relation": "mentions",
      "evidence": "E2"
    }
  ],
  "contracts": ["empty username raises ValueError"],
  "constraints": ["do not modify public interfaces"],
  "budget": {
    "max_tokens": 1200,
    "used_tokens": 940,
    "truncated": false,
    "omitted": []
  }
}
```

### What a capsule deliberately excludes

- the whole repository or unbounded file dumps,
- full chat transcripts and old agent reasoning,
- raw tool logs and unbounded test output,
- credentials, tokens or secret values,
- claims with no source location when a source location is required.

## When and how a capsule is created

A capsule is created **per workflow step, per run** — not once per chat and not
once per repository. It is built after the repository is prepared (for example
after `git_prep`) and before the agent step that needs it. A workflow can create
several capsules with different targets, questions and budgets.

```mermaid
sequenceDiagram
    autonumber
    participant U as User
    participant W as Brass workflow engine
    participant S as Sandbox (repo at commit)
    participant CB as Capsule builder
    participant A as Agent (small model)
    participant V as Output validator

    U->>W: bug report + repository request
    W->>S: script node: git_prep clones repo, creates branch
    W->>CB: node: build capsule (task, target, budget)
    CB->>S: adapter extracts target source, scope, deps, callers, tests
    CB->>CB: dedupe, rank, fit token budget
    CB->>S: write capsule artifact + digest
    CB-->>W: artifact ref + compact metadata
    W->>A: prompt = task frame + rendered capsule evidence
    A-->>W: structured answer citing evidence ids
    W->>V: validate schema + citations exist in capsule
    alt answer invalid or evidence missing
        V-->>W: rejected with concrete reason
        W->>CB: rebuild or expand capsule (bounded retry)
    else answer valid
        V-->>W: accepted
        W->>W: continue to next node (e.g. develop)
    end
```

Example placement in a bug-fix workflow:

```mermaid
flowchart LR
    I["intake<br/>agent"] --> G["git_prep<br/>script"]
    G -->|BRANCH_NAME present| C["bug_context<br/>capsule node"]
    C --> P["plan<br/>agent consumes capsule"]
    P --> D["develop<br/>agent applies validated plan"]
    D --> GP["git_publish<br/>script"]
    GP --> R["review<br/>agent"]
```

The exact nodes are workflow-defined. The key condition is: **the capsule is
built only after the code state it describes exists, and only when the step that
needs it is about to run.**

## How the capsule is built

The **builder is language-independent**. Only extraction is language-specific,
through a small `LanguageAdapter` interface.

```mermaid
flowchart TD
    T["Workflow capsule declaration<br/>task + target + includes + budget"] --> R["Resolve target<br/>(symbol / file / stack trace / candidates)"]
    R --> AD{"Language adapter"}
    AD -->|"Python AST / tree-sitter / LSP"| X["Extract source, scope,<br/>deps, callers, tests, contracts"]
    AD -->|"unsupported language fallback"| F["ctags + ripgrep<br/>(lower confidence)"]
    X --> M["Merge + dedupe + attach<br/>provenance + confidence"]
    F --> M
    M --> RK["Rank by priority<br/>target source → contracts → deps →<br/>callers → tests → broader context"]
    RK --> B{"Fits budget?"}
    B -->|yes| J["Write capsule JSON artifact<br/>+ digest + summary metadata"]
    B -->|no| TR["Drop/condense lowest-priority items<br/>record omissions; never blind cut target"]
    TR --> J
    J --> RN["Render capsule for prompt<br/>keep evidence ids + file:line"]
    RN --> AG["Agent reasoning step"]
```

Priorities for fitting a budget (from the original idea):

1. Target source lines.
2. Contracts / expected behavior / constraints.
3. Direct dependencies.
4. Relevant callers.
5. Related tests.
6. Broader architectural context.

If something is dropped, the capsule records it in `budget.omitted` /
`budget.truncated`; it does not silently slice arbitrary text.

### Language adapters

`LanguageAdapter` in `adapters/base.py` is language-agnostic: concrete adapters
declare their own `aliases`, target-ID `prefixes`, file `extensions`,
`languages` and fallback flag, and `AdapterRegistry` builds alias/prefix/file
detection maps from those declarations. Adding a language means adding a
concrete adapter (and registering it in the adapter registry), not editing the
base class or builder vocabulary.

One small interface, implemented per language ecosystem:

- resolve a symbol by name/location,
- read exact source span,
- identify enclosing scope/class/module/imports,
- list direct dependencies and references/callers,
- find related tests,
- extract contract hints (signatures, docstrings, annotations).

Implementation tiers:

| Tier | Technology | Confidence | Notes |
|---|---|---|---|
| Semantic | LSP (`definition`, `references`, `callHierarchy`, `documentSymbol`) | `semantic` | Most accurate; requires a running language server and setup. |
| Syntax | Python `ast`, Tree-sitter queries, language-native parsers | `syntactic` | Fast, cheap, exact spans/symbols; call edges are name-based/approximate. |
| Textual fallback | bounded stdlib text scan (v1); `universal-ctags` + bounded `ripgrep` optional later | `textual` | Works broadly; never presented as resolved semantics. |

Start with Python (stdlib `ast`) and Free Pascal (Tree-sitter grammar) in v1;
adding another language should mean adding an adapter, not changing the capsule
schema or workflow engine.

### Ready analyzers by target stack

Most target languages already have a usable parser, symbol extractor, compiler
API or language server, so an adapter is mostly glue and queries (map output to
capsule fields, add fixtures) rather than a new analyzer. Feasibility survey for
the current repo stacks:

| Language / stack | Ready syntax/native | Ready semantic/LSP | Notes |
|---|---|---|---|
| **Free Pascal** | `tree-sitter-pascal` (and Delphi grammars), `universal-ctags`, `fpdoc`/`pasdoc`, FPC line info/DWARF (`-gl`, `-g`) | `pasls` (Lazarus codetools) | v1 uses Tree-sitter (`syntactic`) with ctags/ripgrep fallback (`textual`); compiler line info helps stack-trace targets; `pasls` optional later (`semantic`) |
| **Python** | stdlib `ast`, `tokenize`, `tree-sitter-python`, ctags | `pyright`/`basedpyright`, `pylsp`, `jedi-language-server` | v1 uses `ast`; adapter is a thin wrapper |
| **Rust** | `syn`, `tree-sitter-rust`, ctags | `rust-analyzer` | Language server is heavier; strong semantic references |
| **Go** | stdlib `go/parser`, `go/ast`, `go/types`, `tree-sitter-go`, ctags | `gopls` | Strong native AST story |
| **TypeScript / Angular** | TypeScript compiler API/`tsserver`, `tree-sitter-typescript`, ctags | `typescript-language-server`, Angular Language Service | Angular templates need Angular LS/`@angular/compiler` |
| **HTML / CSS / JS** | `tree-sitter-html/css/javascript`, `postcss`, `acorn`/ESTree, ctags | `vscode-html/css-language-server`, `typescript-language-server` | Good textual/syntactic context |
| **C# / .NET** | `tree-sitter-c-sharp`, ctags | Roslyn (`Microsoft.CodeAnalysis`), OmniSharp, `csharp-ls` | Roslyn gives full semantic analysis |
| **PHP** | `nikic/php-parser`, `php -l`, `token_get_all`, `tree-sitter-php`, ctags | `phpactor`, Intelephense | Mature parser ecosystem |
| **Vue** | `@vue/compiler-sfc`, `tree-sitter-vue` | Volar/Vue Language Server (delegates script to TS) | Extract `<script>` to the TS path |
| **Bash** | `bash -n`, `shellcheck`, `shfmt`, `tree-sitter-bash`, ctags | `bash-language-server` | Mostly textual/syntactic; ShellCheck is high value |
| **Dart / Flutter** | Dart SDK `analyzer`, `dart analyze` | Dart Analysis Server | Built-in AST and resolution |
| **Kotlin / Android** | Kotlin compiler PSI, `tree-sitter-kotlin`, `detekt`/`ktlint` | `kotlin-language-server`, IntelliJ LSP | Compiler/PSI for real semantics; XML resources textual |

Tiering guidance: use Textual (`ctags`/`ripgrep`) as the universal fallback,
Tree-sitter grammars for broad lightweight `syntactic` coverage, and LSP only
where semantic precision matters and the server is cheap enough to ship and
index in the sandbox (for example `gopls`, `pyright`, `rust-analyzer`, Roslyn,
Dart analysis server, `pasls`). Confidence and producer stay explicit per
evidence item; LSP in the sandbox adds image size and indexing friction, so it
remains an optional higher tier.

## How a capsule is declared in a workflow

Target workflow-card interface (not implemented yet; see the
[implementation plan](../plans/brass-context-capsule.md) for the script-node MVP
first):

```yaml
id: bug_fix_capsule
kind: workflow
name: Bug Fix (Capsule)
sandbox: github-dev

nodes:
  - id: intake
    kind: agent
    ref: intake_local

  - id: git_prep
    kind: script
    ref: git_prep
    args:
      - "$state.intake.output"
    cwd: /workspace

  - id: bug_context
    kind: capsule
    task:
      kind: investigate_bug
      problem_from: user_messages   # bounded original bug report / stack trace
      target: auto                   # auto | symbol | file | stack_trace
      hints: "$state.intake.output"
      output_contract: root_cause_v1
    include:
      source: true
      enclosing_scope: true
      dependencies: 1                # hop depth
      callers: 1
      tests: true
      contracts: true
    adapters: auto                   # python ast / pas tree-sitter / ctags+rg fallback
    budget:
      max_tokens: 1200
      reserve_output_tokens: 400
    artifact: /workspace/.brass/capsules/bug_context.json

  - id: plan
    kind: agent
    ref: planner_local
    context:
      mode: required               # required | auto | off
      capsule: bug_context
      template: capsule_investigate_v1

  - id: develop
    kind: agent
    ref: developer_local
    context:
      capsule: bug_context
      prior_node: plan               # receives the validated structured plan

edges:
  - from: intake
    to: git_prep
  - from: git_prep
    to: bug_context
    when: "'BRANCH_NAME:' in $state.git_prep.output"
  - from: bug_context
    to: plan
  - from: plan
    to: develop
```

Declaration rules:

- **`kind: capsule`** is a deterministic node (like `script`/`transform`): no
  model call, no free-form generation. It requires an active sandbox/repo.
- A capsule node must appear **after** the node that establishes its code state
  (`git_prep`, a script node, or an artifact import step) and **before** the
  agent node that consumes it.
- An agent node with `context.capsule: <node-id>` gets that capsule as its
  primary evidence, rendered with the step's prompt template. It does **not** get
  the generic "all prior node outputs" concatenation for that binding.
- Multiple capsule nodes are allowed; use a different capsule for a different
  reasoning task (for example one for investigation and one for review).
- Card validation fails closed for: unknown task kind/adapter, invalid budget,
  capsule reference to a nonexistent/not-upstream node, or missing sandbox when
  the capsule needs repo extraction.
- **MVP shortcut:** until the native node exists, the same builder can be
  invoked through an existing `script` node running a `brass-capsule` CLI inside
  the sandbox. The agent binding can pass the capsule artifact path as a
  bounded input. Promote to `kind: capsule` when the contract stabilizes.
- **MVP binding validation:** `context` is allowed only on agent nodes;
  `mode: required` requires `capsule`; `mode: off` forbids `capsule`; the
  `capsule` node must be an upstream deterministic script node with
  `ref: capsule_build`. The registered `capsule_build` script prints a strict
  `CapsuleRef` JSON object which the workflow engine stores as
  `nodes_state[node].capsule_ref`; malformed refs fail the script node closed.

### CLI contract (v1 MVP)

The sandbox wrapper `/usr/local/bin/brass-capsule` inserts the bundled package
root (`/opt/brass-capsules`, overridable via `BRASS_CAPSULE_HOME`) first on
`sys.path`, so a target repository containing its own `app` package cannot
shadow the capsule builder even when the script node runs in `/workspace/repo`.

```sh
brass-capsule build \
  --repo "$SANDBOX_WORKDIR/repo" \
  --out "$SANDBOX_WORKDIR/.brass/capsules/bug_context.json" \
  --task-kind investigate_bug \
  --problem "<bounded bug report>" \
  --question "<step question>" \
  --hints "<intake/issue hints>" \
  --output-contract root_cause_v1 \
  --target auto \
  --adapters auto \
  --include "source,scope,deps=1,callers=1,tests,contracts" \
  --max-tokens 1200 \
  --constraint "do not modify public interfaces" \
  --workflow-id bug_fix_capsule \
  --node-id bug_context \
  --config-version "<digest/version>"
```

Defaults and behavior:

- `--repo` defaults to `$SANDBOX_WORKDIR/repo`; `--out` defaults to
  `$SANDBOX_WORKDIR/.brass/capsules/<node-id>.json`. `node_id` is validated as
  `[A-Za-z0-9][A-Za-z0-9_.-]{0,127}` (no `/` or `..`) before becoming a path.
- `--target` accepts `auto`, `symbol`, `file`, `stack_trace`, or an explicit
  target such as `py:app/users.py#UserService.validate` or
  `pas:src/userservice.pas#TUserService.Validate`. Stack-trace mode does not
  silently fall back to generic hint matching; explicit language prefixes, file
  extensions and trace provenance select the adapter deterministically.
- `--include` is a comma list (`source`, `scope`, `deps=N`, `callers=N`,
  `tests`, `contracts`; `source=0`, `deps=0`, `callers=0`, `tests=0`,
  `contracts=0` disable parts).
- `--adapters` is `auto` or a comma list (`python`, `pascal`, `textual`);
  explicit unknown/unavailable adapters fail closed, while `auto` skips an
  unavailable optional grammar and downgrades visibly to textual fallback
  (including prefixed targets and stack traces for the unavailable language).
  Local dev needs the `brass-capsule` entry point or `app.capsules` importable
  (`uv sync --extra dev`); the script fallback prepends `BRASS_CAPSULE_HOME`
  (default `/opt/brass-capsules`) to `PYTHONPATH`.
- stdout is a compact `CapsuleRef` JSON object (also written into node
  state/output); errors go to stderr and exit non-zero. `--print-capsule` prints
  the full artifact instead. Artifacts can be loaded through the accessor with
  `expected_sha256` so resume/rebuild can verify the digest.

### Structured output contract (`root_cause_v1`)

Capsule-bound steps are validated against `task.output_contract`. For v1 the
only contract is `root_cause_v1`, returned as one JSON object:

```json
{
  "root_cause": "Validate returns True when the username is empty.",
  "evidence_ids": ["E1"],
  "proposed_edits": [
    {
      "file": "app/users.py",
      "lines": "4-5",
      "symbol": "py:app/users.py#UserService.validate",
      "find": "        if not username:\n            return True",
      "replace": "        if not username:\n            return False",
      "description": "Reject empty usernames."
    }
  ],
  "constraints": ["do not modify public interfaces"]
}
```

Validation rules: root_cause non-empty and bounded; `evidence_ids` non-empty and
all present in the capsule; `proposed_edits` 1-5 items within the target file and
capsule target span; `find` must exactly match capsule source evidence for those
lines (without `N: ` prefixes); optional symbols must exist in the capsule;
constraints bounded; unknown fields, malformed JSON, out-of-scope edits and
oversized plans are rejected fail-closed. A valid plan renders into the bounded
`PLAN_READY` STEP/FIND/REPLACE handoff consumed by the unchanged developer
step.

## How a capsule is managed in the flow

```mermaid
stateDiagram-v2
    [*] --> Declared: workflow card loaded and validated
    Declared --> Building: prerequisite node succeeded
    Building --> Built: evidence extracted and budget fitted
    Building --> Failed: target or repo unavailable
    Built --> Attached: agent node binds capsule
    Attached --> Consumed: prompt rendered, model called
    Consumed --> Validated: check output schema and cited evidence ids
    Validated --> Retained: accepted, workflow continues
    Validated --> Rebuilding: invalid claim or missing symbol
    Rebuilding --> Building: rebuild/expand with concrete failure
    Retained --> [*]: run ends, artifact follows retention policy
    Failed --> [*]
```

Management rules:

- **Storage:** the full capsule JSON is an artifact (sandbox/artifact store);
  workflow/checkpointer state stores only a compact record:
  `capsule_id`, artifact ref, digest, target ids, token counts, truncation flags,
  builder/adapter versions (D-36). The engine loads the artifact when rendering
  the consuming agent's prompt.
- **Inspectability:** emit capsule lifecycle events and tracing metadata
  (`capsule_build_started`, `capsule_built`, `capsule_failed`,
  `capsule_truncated`, `capsule_validated`) and keep the artifact retrievable for
  the run. This makes debugging Brass as easy as inspecting what the agent saw.
- **Rendering:** render from the artifact using a versioned prompt template.
  Keep evidence ids and `file:line` visible. Never let the renderer silently
  drop the target source. MVP uses the deterministic `capsule_v1` renderer
  (`app/capsules/renderer.py`) and replaces the generic prior-node context
  message for capsule-bound agent nodes; artifact loading verifies the
  `CapsuleRef` digest (`sha256`), capsule id, schema version and target ids in
  `nodes_state[node].capsule_ref` before rendering.
- **Output validation:** for capsule-bound steps, parse the agent result as the
  declared output contract and validate that every cited evidence/symbol exists
  in the capsule. Invalid results go through bounded recovery, not silent
  acceptance.
- **Approval / resume:** while a run is paused for approval, the sandbox and
  capsule artifact are retained with the approval record. On resume, verify the
  digest/commit; if the artifact is missing, rebuild deterministically from the
  same recorded inputs and provenance.
- **Cancellation:** workflow run cancellation (A5.5, ready now) cancels the
  owning task, cleans up sandboxes and pending approvals, and makes the run
  non-resumable. Capsule artifacts follow the run's retention/cleanup policy.
- **Configuration management:** workflow cards, prompt templates and scripts are
  managed through the existing registry store/Admin API/`brassctl` path (and
  later the Web UI), so capsule declarations are versioned, validated and
  audited like other flow config.
- **Recovery:** when validation fails due to a missing symbol or test failure,
  rebuild or expand the capsule deterministically with the failure signal as a
  hint. Retries are bounded; exhausted retries stop and escalate instead of
  letting a small model wander the repo.

## Relationship to current Brass implementation

| Area | Current Brass | Capsule change |
|---|---|---|
| Workflow orchestration | `app/orchestration/workflows.py` node kinds `agent/branch/parallel/approval/transform/script`, LangGraph compile, fail-closed validation | Add target `capsule` node + `context.capsule` agent binding; MVP via script node first. |
| Handoff/context | `_context_messages()` concatenates prior node outputs (capped ~6k chars); agent tools explore repo | Capsule-bound agent gets selected capsule artifact instead of generic concatenation; generic path stays fallback. |
| Prompt/model config | Prompt registry (Langfuse/local), `context_tokens`, `max_output_tokens` | Capsule renderer sizes to model budget; prompts keep role/protocol and reference capsule evidence ids. |
| Sandbox | Shared per-workflow sandbox, bounded file/grep/exec/patch tools, K8s/Docker/local backends | Builder and language adapters run inside the sandbox against `/workspace/repo`; no repo copied into Brass state. |
| Agent runtime | `GenericAgent._fit_context()` compacts tool results; output is text; edges match markers like `PLAN_READY` | Structured output contracts for capsule steps; validate cited evidence; derive branches from validated fields. |
| State/runs/observability | Compact node results, run registry/cancellation (A5.5 ready), Langfuse tracing, durable approvals | Store capsule ref/digest metadata; trace capsule events; retain artifact across approvals; clean up with run cancellation. |
| Admin/UI | Phase 5 registry/Admin API/`brassctl` implemented; Web UI A6 planned | Workflow schema/forms/DAG later include capsule nodes; optional read-only capsule artifact inspection. |

## Phase placement

- **A5.5 workflow run cancellation:** ready now (pre-UI baseline).
- **Phase 5 / A5.6 — Brass Context Capsule v1 (before A6 Web UI):** schema,
  deterministic builder, Python and Free Pascal adapters, script-node MVP
  integration, `bug_fix_local` vertical slice, evidence validation, small eval.
  Do this before the Web UI so workflow node vocabulary/schema is stable for
  forms and DAG views.
- **Phase 6 — Advanced prompt/context and evals:** multi-language adapters,
  LSP/tree-sitter optimization, retry/rebuild loops, capsule benchmarks,
  deeper UI/artifact inspection and prompt tuning.

See the [implementation plan](../plans/brass-context-capsule.md).

## Open questions

- Where persistent capsule artifacts live after sandbox destruction (object
  store vs PostgreSQL artifact table) and their retention/expiry.
- Token estimator calibration for local llama.cpp models with tools/skills
  present.
- Target-selection heuristic when there is no stack trace (issue text + tests +
  symbol search ranking).
- How contract/schema declarations are shared with the future structured
  `AgentResult` contract.
- Whether capsule artifacts should be readable through the Admin API/Web UI by
  default or only as traces/links.
- Redaction rules for code snippets and bug reports before cross-model use.
