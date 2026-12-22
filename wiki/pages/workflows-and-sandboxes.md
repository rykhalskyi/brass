---
created: 2026-12-14
type: overview
status: implemented
summary: Practical guide to Brass multi-agent workflows and sandboxed code execution — workflow cards, sandbox lifecycle, tool calls, context handoffs, sandbox image building, and a bug-fix factory example.
---

# Workflows & sandboxes — how it works

This is the practical guide to Phase 4.5 v1. It explains both the **workflow
orchestration** that happens inside Brass and the **ephemeral sandbox** that holds
code and runs commands. Design rationale lives in
[`plans/phase-4-5-multiagent-workflows-v1.md`](plans/phase-4-5-multiagent-workflows-v1.md)
and [`research/workflow-abstraction.md`](research/workflow-abstraction.md).

## Mental model

- **Agents always run in Brass.** Prompting, LLM calls, tool loop, authorization,
  audit, citations and streaming happen in the Brass pod.
- **A sandbox is a disposable code workspace.** It holds the repo/files and runs
  commands. It has no LLM credentials and no agent harness.
- **One sandbox per workflow run** (not per agent). Sequential agents in a
  workflow share the same workspace.
- **No sandbox is created unless requested** by the workflow card (`sandbox:
  <profile>`) or an agent card (`resources.sandbox: <profile>`).

```mermaid
flowchart LR
    U["User / Open WebUI"] -->|"OpenAI-compatible API"| B["Brass pod<br/>router + workflow graph"]
    B -->|"run node"| A1["Agent loop<br/>developer (Brass)"]
    B -->|"run node"| A2["Agent loop<br/>reviewer (Brass)"]
    A1 -->|"sandbox__* tools<br/>HTTP :8080 + token"| S["Sandbox Pod<br/>/workspace + runner"]
    A2 -->|"sandbox__* tools<br/>HTTP :8080 + token"| S
    B -->|"Kubernetes API<br/>create/get/delete"| K["brass-sandboxes namespace"]
    K -.->|"Pod per workflow run"| S
    S -->|"git / gh / tests"| G["Git host / GitHub"]
```

## Workflow anatomy

A workflow is a YAML card in `config/workflows/*.yaml`. It is validated
fail-closed (refs, acyclic graph, reachability, sandbox profile) and compiled to a
LangGraph subgraph. It is routable as a first-class unit: explicit selection by
model id, or routed when it matches keywords/embeddings **and** the request passes
the complexity gate and confidence floor (`ROUTING_ABS_MIN`).

Any enabled agent card can be referenced by a workflow node, regardless of its
`routable` setting. `routable: true` is only required to expose an agent for direct
selection as a single-agent `agent:<id>` workflow; workflow-only agents leave it
false (the default), so they never appear in `/v1/models`, embeddings, or router
candidates (D-46).

### Closed node vocabulary

| Node kind | What it does |
|---|---|
| `agent` | Runs an agent card (`ref: <agent-id>`) in Brass; gets compact workflow context and sandbox tools if a sandbox is active. |
| `branch` | Chooses a next node from `cases` expressions, else `default`, else `END`. |
| `parallel` | Runs several agents concurrently. In a sandboxed workflow mutating parallel nodes are rejected; set `read_only: true` to expose read-only sandbox tools. |
| `approval` | Calls the `Approver` seam; denied/unavailable fails closed and stops downstream nodes. |
| `transform` | Deterministic state/template mapping, e.g. `template: "risk=$state.develop.risk"`. |
| `script` | Deterministic command in the workflow sandbox — no LLM. Uses a reusable registry script (`ref: <script-id>`), a static `command` plus rendered/shell-quoted `args`, or an inline POSIX `script` body receiving positional `args`. Requires a sandbox profile; ungated `sandbox:exec` policy/approval applies. |

Edges can be unconditional or carry a `when` expression.
Expressions safely read `$state.<node>.<field>` and support comparisons, boolean
operators and `in`:

```yaml
edges:
  - { from: develop, to: review }
  - { from: review, to: summarize, when: "'APPROVED' in $state.review.output" }
```

### Deterministic script nodes

`script` nodes run one bounded command in the workflow's shared sandbox and
return its stdout as `output` (so edges and agent handoffs work like agent
results). `script`/`command`/`ref` are static workflow config; only `args` and
`cwd` are rendered from `$state` and positional `args` are shell-quoted, so model
output cannot inject shell syntax. Non-zero exits or timeouts mark the node
failed and stop downstream nodes; secret redaction and output caps come from the
sandbox profile. Script nodes follow the same `sandbox:exec` authorization and
approval policy as agents.

Reusable scripts live in `config/scripts/<id>.yaml` and can be referenced from
any workflow node via `ref`, avoiding duplicated inline script bodies:

```yaml
# config/scripts/git_publish.yaml
id: git_publish
name: Git Publish
description: Commit, push, and open/reuse a pull request.
enabled: true
version: 1
shell: /bin/sh        # /bin/sh, /bin/bash, sh, or bash
timeout_seconds: 180
body: |
  set -eu
  exec brass-git-publish "$1" "$2"
```

```yaml
nodes:
  - id: intake
    kind: agent
    ref: intake_local
  - id: git_prep
    kind: script
    ref: git_prep        # resolves config/scripts/git_prep.yaml
    args:
      - "$state.intake.output"
    cwd: /workspace
  - id: git_publish
    kind: script
    ref: git_publish
    args: ["Fix: automated fix", "Automated fix from Brass workflow"]
    cwd: /workspace
```

Script references are validated fail-closed: workflows referencing an unknown
or disabled script are rejected, and disabling/deleting a referenced script is
blocked. Node `timeout_seconds` overrides the script's timeout; omitted timeout
falls back to the script, then the sandbox profile. Scripts are managed through
the Admin API (`/api/scripts`) and `brassctl scripts validate|apply|list|get|
enable|disable|delete`.

Workflow state tracks `agent_results`, structured handoffs, citations and
`sandbox_id`; large code/log payloads stay in the sandbox or are returned as
bounded artifact/patch refs.

## Sandbox lifecycle

```mermaid
sequenceDiagram
    autonumber
    participant U as User
    participant B as Brass workflow
    participant K as Kubernetes API
    participant P as Sandbox Pod
    participant A as Agent in Brass
    participant M as LLM / tools loop

    U->>B: POST /v1/chat/completions (model: bug_fix_factory)
    B->>B: route -> run_workflow
    B->>K: create Pod brass-sbx-<id> in brass-sandboxes
    K->>P: start sandbox runner (:8080)
    B->>P: GET /health (Bearer session token)
    B->>A: build fresh agent with system + user + workflow context
    A->>M: model turn
    M->>A: tool call sandbox__exec / read_file / apply_patch ...
    A->>P: POST /exec (HTTP + session bearer token)
    P->>P: run in /workspace, cap output/time
    P-->>A: JSON exit_code/stdout/stderr
    A->>M: tool result -> next turn
    M-->>A: final answer / structured result
    A-->>B: AgentResult stored in workflow state
    B->>B: next node gets compact handoff, same sandbox
    B-->>U: aggregate -> SSE chunks / JSON response
    B->>K: DELETE Pod brass-sbx-<id>
    K->>P: Pod + emptyDir workspace removed
```

### How context is set

Each node starts a **fresh agent instance and fresh LLM conversation** — there is
no hidden cross-agent chat history. Brass builds the messages from:

1. the original request messages;
2. a compact workflow-context message from prior node results (`_context_messages`
   caps the handoff to ~6k chars, with structured fields and bounded outputs);
3. the agent's own system prompt/tools;
4. its own tool results during this node's loop.

`ModelRef.context_tokens` / `max_output_tokens` enable deterministic context
compaction: old tool results are elided first, older turns dropped, oversized
content truncated. This is how a 4K local model can work alongside remote large
models in the same workflow.

### How results come back to Brass

1. Sandbox runner returns JSON over HTTP for each tool call.
2. Brass adds it as a tool message and continues the agent loop.
3. The agent returns `{agent_id, output, status, citations, ...}` to the workflow.
4. Workflow state accumulates results; the next node sees a compact handoff.
5. The outer graph aggregates/synthesizes the final answer and sends it to the
   client (SSE preserves the OpenAI chunk envelope; `data: [DONE]`).

## Adding a sandbox

### To a workflow

```yaml
id: bug_fix_factory
kind: workflow
name: Bug Fix Factory
sandbox: python-dev       # one Pod for the whole workflow run
nodes:
  - { id: develop, kind: agent, ref: developer }
  - { id: review, kind: agent, ref: reviewer }
edges:
  - { from: develop, to: review }
```

### To a single agent

```yaml
resources:
  sandbox: python-dev
```

That creates a sandbox for that agent invocation and exposes sandbox tools. If
neither place declares a sandbox, no Pod is created and the agent runs with only
its MCP/skill tools.

### Sandbox tool surface

| Tool | Purpose |
|---|---|
| `sandbox__exec` | Run shell commands/tests/builds in `/workspace` (timeout + output cap). |
| `sandbox__read_file` | Read bounded line ranges. |
| `sandbox__write_file` | Create/overwrite a file (size capped). |
| `sandbox__apply_patch` | Apply a unified diff with `git apply`. |
| `sandbox__list_dir` | Compact directory listing. |
| `sandbox__grep` | Regex content search, capped matches. |
| `sandbox__git_status` / `sandbox__git_diff` | Inspect workspace changes. |
| `sandbox__extract_patch` | Return the working-tree diff as a patch. |

Tools go through the existing authorization/approval/audit path. Paths are
confined to `/workspace`; writes/execs can be gated by `approval_required` policy.

## Sandbox profiles and image creation

Profiles live in `config/sandbox.yaml` (image, workdir, command timeout, session
lifetime, output/file/patch caps, network, CPU/memory). In Kubernetes, homelab
overrides `SANDBOX_BACKEND=kubernetes`, `SANDBOX_NAMESPACE`, `SANDBOX_IMAGE`,
`SANDBOX_RUNNER_PORT`, `SANDBOX_STARTUP_TIMEOUT_SECONDS`.

### What the image must contain

The image does **not** contain the agent or LLM credentials. It only needs:

- Python 3 to run `sandbox_runner.py`;
- `git`, `curl` (and `ca-certificates`);
- pinned GitHub CLI (`gh`) for branches/PRs/reviews with the injected `GH_TOKEN`;
- shell/coreutils for `exec`;
- whatever language/build/test toolchains the repo needs (`pytest`, compilers,
  Node);
- a non-root user matching the Pod security context (UID `10001`).

The shipped minimum definition is `Dockerfile.sandbox` (downloads a pinned `gh`
release `.deb`, verifies its SHA-256, and checks `gh --version` at build time):

```dockerfile
FROM python:3.12-slim
ARG GH_VERSION=2.104.0
ARG GH_LINUX_AMD64_SHA256=f90d578cbc4c3b067dfc4a1a540cef41faef64eebfb280b548ab32455977a21f
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 HOME=/tmp
RUN apt-get update \
    && apt-get install -y --no-install-recommends git ca-certificates curl \
    && curl -fsSL -o /tmp/gh.deb \
       "https://github.com/cli/cli/releases/download/v${GH_VERSION}/gh_${GH_VERSION}_linux_amd64.deb" \
    && echo "${GH_LINUX_AMD64_SHA256}  /tmp/gh.deb" | sha256sum -c - \
    && apt-get install -y --no-install-recommends /tmp/gh.deb \
    && rm -f /tmp/gh.deb \
    && rm -rf /var/lib/apt/lists/* && gh --version \
    && useradd --system --uid 10001 --no-create-home --shell /usr/sbin/nologin sandbox
COPY app/sandbox_runner.py /sandbox_runner.py
USER sandbox
EXPOSE 8080
CMD ["python", "/sandbox_runner.py"]
```

Pods run with read-only rootfs; only `/workspace` (emptyDir) and `/tmp` are
writable. Install dependencies at build time or create a venv in
`/workspace/.venv`. Never bake secrets, git tokens, or LLM keys into the image.
The workspace starts empty: the agent clones/copies source into `/workspace`
(`network: true` profile needed for remote git/package installs).

### Build and pin

```mermaid
flowchart LR
    D["Dockerfile.sandbox<br/>+ app/sandbox_runner.py"] --> W["Actions →<br/>Build sandbox image"]
    W -->|"push sha-<commit> + latest"| R["ghcr.io/rykhalskyi/<br/>brass-sandbox"]
    R -->|"record digest"| C["homelab<br/>apps/brass/configmap.yaml<br/>SANDBOX_IMAGE=sha-...@sha256:..."],
    C --> B["Brass creates Pods<br/>with pinned image"]
```

1. Run **Build sandbox image** in GitHub Actions from the Brass repo.
2. It prints `sha-<commit>@sha256:<digest>`.
3. Pin that digest in homelab `infra/clusters/talos/apps/brass/configmap.yaml`
   as `SANDBOX_IMAGE`.
4. Rebuild/bump the Brass image when backend code changes.

## Example: bug-fix factory flow

Requirement: user reports a bug; **developer** clones the repo in the sandbox,
fixes it, pushes a branch and opens a PR; **reviewer** reviews the PR and writes
remarks; developer reads remarks, fixes relevant points, pushes again; reviewer
checks again; repeats until satisfied; **user merges manually**.

```mermaid
flowchart TD
    U["User: fix bug in repo X"] --> D1["Developer agent (Brass)<br/>fresh context"]
    D1 -->|"sandbox__exec: git clone<br/>edit + test + commit + push<br/>gh pr create"| PR["GitHub branch + PR"]
    PR --> R1["Reviewer agent (Brass)<br/>fresh context + developer summary"]
    R1 -->|"sandbox__exec: gh pr view/diff<br/>gh pr review / gh api comments"| REM["Review remarks on PR"]
    REM --> G{"Approved?"}
    G -->|"CHANGES_REQUESTED"| D2["Developer agent<br/>fresh context + review remarks"]
    D2 -->|"read remarks, fix, test, push"| PR
    G -->|"APPROVED"| FIN["Aggregate final answer<br/>PR URL + summary"]
    FIN --> U2["User reviews and merges PR manually"]
```

### Is this possible today?

| Capability | Status |
|---|---|
| Agents run in Brass, share one sandbox workspace | Yes |
| Each node starts with clean agent context | Yes — a new agent instance/conversation is built per node; only compact workflow handoffs are passed |
| Clone/edit/test/push/open PR via sandbox `exec` | Yes, if image has `git`/`gh`/`curl` and sandbox has network + scoped token |
| Reviewer writes PR review comments | Yes via `gh pr review` / `gh api` in sandbox; or local review notes file |
| Developer reads reviewer remarks | Yes via `gh pr view --comments` / `gh api` (or a note/artifact in workflow state) |
| **Repeat until happy loop** | **Needs bounded-loop support** — v1 workflow graphs must be acyclic. Today duplicate nodes for finite rounds; add loop/back-edge + max-steps support for unbounded until-happy |
| Secret injection for GitHub tokens | **v1 implemented:** profiles reference Kubernetes Secret keys via `secret_env`; `github-dev` / `github-review` profiles inject `GH_TOKEN`/`GITHUB_TOKEN` from `brass-sandbox-github` on the Kubernetes backend. Per-run GitHub App token brokering remains the v2 follow-up. Never put tokens in `config/sandbox.yaml`; user merges manually — agents should never merge |

### Flow configuration — v1-compatible finite version

This works with the current acyclic validator (two review rounds). For more
rounds, duplicate the `develop_N` / `review_N` / `decide_N` triplet.

```yaml
id: bug_fix_factory
kind: workflow
name: Bug Fix Factory
enabled: true
activation:
  description: Fix a repository bug with implementation and review rounds.
  keywords: [bugfix, bug, pull-request]
  intent_categories: [development, workflow]
  priority: 40
sandbox: python-dev
nodes:
  - { id: develop_1, kind: agent, ref: developer }
  - { id: review_1, kind: agent, ref: reviewer }
  - id: decide_1
    kind: branch
    cases:
      - when: "'CHANGES_REQUESTED' in $state.review_1.output"
        to: develop_2
      - when: "'APPROVED' in $state.review_1.output"
        to: END
    default: END
  - { id: develop_2, kind: agent, ref: developer }
  - { id: review_2, kind: agent, ref: reviewer }
  - id: decide_2
    kind: branch
    cases:
      - when: "'APPROVED' in $state.review_2.output"
        to: END
    default: END
edges:
  - { from: develop_1, to: review_1 }
  - { from: review_1, to: decide_1 }
  - { from: develop_2, to: review_2 }
  - { from: review_2, to: decide_2 }
execution:
  max_steps: 8
  timeout_seconds: 1800
```

### Target "until happy" configuration (needs bounded loops)

The desired loop is a back-edge from the decision node to `develop`:

```yaml
id: bug_fix_factory_loop
kind: workflow
name: Bug Fix Factory (loop)
sandbox: python-dev
nodes:
  - { id: develop, kind: agent, ref: developer }
  - { id: review, kind: agent, ref: reviewer }
  - id: decide
    kind: branch
    cases:
      - when: "'CHANGES_REQUESTED' in $state.review.output"
        to: develop
      - when: "'APPROVED' in $state.review.output"
        to: END
    default: END
edges:
  - { from: develop, to: review }
  - { from: review, to: decide }
execution:
  max_steps: 20
  timeout_seconds: 3600
```

This requires a bounded-loop extension (allow a cycle, count loop steps, stop at
`max_steps`/timeout). Until then, use the unrolled finite config above.

### Agent cards and prompts

- `developer` agent: instructions to clone/fetch the repo, inspect, implement,
  test, commit, push a branch, open/update a PR, read review comments, and fix
  relevant ones. Final output should include the PR URL, branch, changed files,
  tests run and open questions.
- `reviewer` agent: instructions to inspect the PR diff, run checks if needed,
  leave specific review comments on GitHub, and output a final line containing
  exactly `APPROVED` or `CHANGES_REQUESTED` (the branch conditions above match
  those markers). For reviewer-only safety, add a read-only/review profile or
  restrict the tool surface.
- Both can use small context budgets (`context_tokens: 4096`,
  `max_output_tokens: 600`); the sandbox holds the repo, and each node's handoff
  is compact. The developer can read review comments from GitHub/workspace via
  `sandbox__exec`; the reviewer reads the PR diff via `sandbox__exec` too.

Example agent cards:

```yaml
id: developer
kind: generic
name: Developer
model: {name: llama3.2-3b-cpp, context_tokens: 4096, max_output_tokens: 600}
resources: {mcp: [ragatool, pullini], skills: [haiku]}
execution: {max_iterations: 12, timeout_seconds: 120, citations: "off"}

id: reviewer
kind: generic
name: Reviewer
model: {name: llama3.2-3b-cpp, context_tokens: 4096, max_output_tokens: 600}
resources: {mcp: [ragatool, pullini], skills: [haiku]}
execution: {max_iterations: 8, timeout_seconds: 120, citations: "off"}
```

(Each card goes in its own `config/agents/<id>.yaml`; prompts are resolved from
Langfuse or `config/prompts/<id>.md`.)

**Local-model tool protocol (`execution.tool_protocol`).** The default `native`
uses OpenAI function calling (`tools` schemas in the request and `tool_calls` in
the response), which for local llama.cpp models goes through the chat template
and PEG tool-call parser. If that parser rejects a small model's output (for
example multiple concatenated calls or `peg-native` HTTP 500s), set:

```yaml
execution:
  tool_protocol: text_json
```

Brass then omits `tools` from the provider request, injects the exact tool names
and JSON schemas into the system prompt, and parses one
`<tool_call>{"name": "...", "arguments": {...}}</tool_call>` block (or fenced
JSON) from the model's text content. Tool execution still goes through the same
authorization, approval, audit and sandbox paths; malformed or unknown calls
are returned to the model as tool errors instead of failing the provider call.
In streaming mode, `text_json` buffers each turn before deciding whether it is
a tool call, so final answers are emitted as a single content chunk rather than
token-streamed.

## Credentials, bot identity and merge safety

Factory-style workflows that clone private repos, push branches, open PRs or post
review comments need GitHub credentials — but **never use a personal account or
personal PAT**. Create a dedicated bot identity.

### Recommended: GitHub App installation token

- Install the App only on the target repo(s).
- Grant minimum permissions:
  - developer role: `Contents: read/write`, `Pull requests: read/write`,
    `Metadata: read`;
  - reviewer role (optional separate identity): `Contents: read`,
    `Pull requests: read/write`, `Metadata: read`.
- No `Administration` permission and no merge/bypass rights.
- Mint short-lived tokens (about 1 hour) per workflow run; commits, branches,
  PRs and reviews are attributed to the bot, and revoking the installation
  revokes access everywhere.

### Simpler v1: fine-grained PAT on a separate bot user

- Create a dedicated GitHub user (for example `brass-factory-bot`); do not use
  the maintainer's user.
- Fine-grained PAT limited to selected repositories with only:
  - `Contents: read/write` (developer) or `Contents: read` (reviewer)
  - `Pull requests: read/write`
  - `Metadata: read`
- Set an expiry and rotate it; scope one bot/token per trust boundary if
  possible.

With separate developer/reviewer identities the reviewer cannot push code even
if a prompt is ignored; with a single bot, enforce separation via prompts and
policy and keep the token unprivileged.

### Current implementation state

- **v1 implemented (Kubernetes Secret refs):** `config/sandbox.yaml` has
  `allowed_secrets: [brass-sandbox-github]` and `github-dev` / `github-review`
  profiles with `secret_env` maps. Brass turns those into Pod `secretKeyRef`
  entries (never plain values) and the runner redacts configured secret env
  values (single- and multi-line, length >= 4 chars) from returned exec/file/
  grep/list output. Values shorter than 4 chars are not redacted by design to
  avoid mangling ordinary output.
- Store the bot PAT in the SOPS-managed `brass-sandbox-github` Secret in
  namespace `brass-sandboxes` (`developer-token`, optional `reviewer-token`);
  never put PATs or tokens in YAML, prompts, logs or checkpoints.
- **v2 follow-up:** per-run GitHub App installation tokens minted by Brass,
  ephemeral per-run Secrets with cleanup, and role-scoped approval/policy.
- Treat code running in the sandbox as untrusted: it can technically read token
  material available to it. The protections are least privilege, short TTL, no
  merge/admin rights, branch protection and an auditable bot identity — not
  hiding the token from sandbox commands.

### Bot git identity

Set a bot commit identity in the sandbox environment or workspace git config:

```yaml
env:
  GIT_AUTHOR_NAME: brass-factory-bot
  GIT_COMMITTER_NAME: brass-factory-bot
  GIT_AUTHOR_EMAIL: brass-factory-bot@users.noreply.github.com
  GIT_COMMITTER_EMAIL: brass-factory-bot@users.noreply.github.com
```

### Keep merging human

- Agents must never run `gh pr merge` or enable auto-merge.
- Protect the target branch: require review/approval and disallow the bot from
  bypassing protection.
- The workflow ends with `APPROVED` and returns the PR URL; the user reviews and
  merges manually.

## Operational checklist

- Homelab: `brass-sandboxes` namespace, RBAC, NetworkPolicy and Brass
  ServiceAccount applied; `SANDBOX_BACKEND=kubernetes` in `brass-config`.
- Pin `SANDBOX_IMAGE` to the built runner digest.
- Set `network: true` on profiles that need `git clone`/`pip install`/GitHub API.
- Put the bot PAT in the SOPS-managed `brass-sandbox-github` Secret in
  `brass-sandboxes` and allow-list it via `allowed_secrets`; never hardcode
  tokens in YAML. GitHub App per-run token brokering is the v2 follow-up.
- Keep `max_steps`/`timeout_seconds` bounded and rely on per-command timeouts and
  output caps.
