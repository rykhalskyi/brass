---
created: 2026-12-15
type: plan
status: in-progress
summary: Sandbox GitHub credential injection — Kubernetes Secret references for a dedicated bot PAT first, then a per-run GitHub App installation-token broker, with role-scoped profiles, least privilege, cleanup, audit and tests.
---

# Sandbox GitHub credentials — implementation plan

Status: Phase 1 (Kubernetes Secret refs + bot PAT profiles) implemented
2026-12-15; Phase 2 (per-run GitHub App token broker) proposed.

Redaction note: returned tool output redacts configured secret env values of
length >= 4 chars (single- and multi-line) before truncation; shorter values are
intentionally not redacted to avoid mangling ordinary output.

Related: [`../../decisions.md`](../../decisions.md) D-41;
[`../workflows-and-sandboxes.md`](../workflows-and-sandboxes.md);
[`phase-4-5-multiagent-workflows-v1.md`](phase-4-5-multiagent-workflows-v1.md).

## Goal

Give sandboxed factory workflows scoped GitHub access (clone private repo, push
branch, open PR, post review comments) without putting credentials in
`config/sandbox.yaml`, prompts, logs, tool output, workflow state or
checkpoints.

Recommended rollout is incremental:

1. **v1 — Kubernetes Secret references + dedicated bot PAT.** Ship secure
   injection and operator-managed rotation now.
2. **v2 — GitHub App installation-token broker.** Brass mints short-lived,
   per-run, role-scoped tokens and cleans them up.

Both phases use a dedicated least-privilege bot identity; never a personal PAT,
admin permission or merge/auto-merge right (D-41).

## Current state / gap

- `SandboxProfile` supports static non-secret `env` values only
  (`app/services/sandbox.py`).
- Kubernetes Pod generation writes plain `env: [{name, value}]` entries
  (`app/services/kubernetes_sandbox.py`). It has no `secretKeyRef`/Secret mount
  support and sets `automountServiceAccountToken: false`.
- Local and Docker backends pass profile `env` values directly; Docker currently
  puts them on the `docker run` command line.
- Homelab has `brass-sandboxes` namespace, RBAC and NetworkPolicy, but no
  sandbox credential Secret yet.
- Docs describe the bot identity/scoping rules and record this as a gap.

## Security constraints (from D-41)

- Tokens live only in Kubernetes Secrets / Brass-held App keys — never in YAML,
  prompts, logs, audit payloads, checkpoints or tool results.
- Run sandbox code as untrusted: it can read any credential made available to it.
  Protection comes from least privilege, short TTL, repo allowlists, no
  merge/admin rights, branch protection and auditable bot identity.
- Reviewer/read-only operations should use a read-scoped credential where
  separate identities are practical.
- Agents must never merge; the workflow ends with a PR URL for human review.
- Only profiles with `network: true` may receive GitHub credentials.
- Fail closed when a credential reference is invalid/missing; never silently
  fall back to an unauthenticated or over-privileged path.

## Credential model

| Role | GitHub permissions (minimum) | Used by |
|---|---|---|
| developer bot | `Contents: read/write`, `Pull requests: read/write`, `Metadata: read` | implement/edit/push/open PR |
| reviewer bot (optional separate identity) | `Contents: read`, `Pull requests: read/write`, `Metadata: read` | inspect diff / post review comments |

Git identity is non-secret profile environment:

```yaml
env:
  GIT_AUTHOR_NAME: brass-factory-bot
  GIT_COMMITTER_NAME: brass-factory-bot
  GIT_AUTHOR_EMAIL: brass-factory-bot@users.noreply.github.com
  GIT_COMMITTER_EMAIL: brass-factory-bot@users.noreply.github.com
```

`gh` and `git` accept the token through `GH_TOKEN` / `GITHUB_TOKEN` env; the
workflow/prompt configures the git credential helper or uses `gh auth
git-credential` without writing the token into the workspace.

## Phase 1 — Kubernetes Secret references + bot PAT

Operator creates a dedicated bot user and fine-grained PAT(s), stores them in a
SOPS-managed Kubernetes Secret in namespace `brass-sandboxes`, and profiles
reference the Secret by name/key. Brass never sees or logs the value.

### Milestones

1. **Profile schema (`app/services/sandbox.py`)**
   - Add `SecretEnvRef {secret, key}` and
     `SandboxProfile.secret_env: dict[str, SecretEnvRef]`.
   - Validate env var names (`^[A-Z_][A-Z0-9_]*$`), reject duplicates with
     `env`, reject reserved names (`BRASS_SANDBOX_TOKEN`, `SANDBOX_*`).
   - Add `SandboxConfig.allowed_secrets: list[str]` (default empty = no sandbox
     secrets allowed) and reject references not in the allowlist.
   - Reject `secret_env` on `local` and `docker` backends in v1 (fail closed;
     no secrets on process command lines). Kubernetes only.
   - Validate `network: true` when `secret_env` is non-empty.
2. **Kubernetes Pod manifest (`app/services/kubernetes_sandbox.py`)**
   - Emit `valueFrom.secretKeyRef` entries for `secret_env`
     (`optional: false`) alongside plain env; never emit a value.
   - Keep secrets out of Pod labels, annotations, logs and error messages.
   - kubelet resolves Secret refs from the `brass-sandboxes` namespace; the
     Sandbox Pod keeps `automountServiceAccountToken: false`.
   - Add a `sanitize`/redaction check for error strings so manifest-creation
     failures cannot include secret values.
3. **Runner and git usage (`app/sandbox_runner.py`)**
   - Confirm Pod env (including `GH_TOKEN`) reaches sandbox commands; keep
     `BRASS_SANDBOX_TOKEN` filtered from child env.
   - Add optional redaction of configured secret env values from returned
     exec/file/grep output when echoed accidentally (document that sandbox code
     can still read env).
   - Document `GIT_TERMINAL_PROMPT=0` and git identity setup in workflow prompts.
4. **Profiles (`config/sandbox.yaml`)**
   - Add reference-only profiles, e.g. `github-dev` and `github-review`:
     `network: true`, bot git identity `env`, and `secret_env` mappings
     (`GH_TOKEN` / `GITHUB_TOKEN`).
   - Reference only secret names/keys; no token literals, no real values in
     committed config.
   - Wire factory agent cards/workflow nodes to the appropriate profile via
     `resources.sandbox` / workflow `sandbox`.
5. **Homelab secrets (separate repo)**
   - Add SOPS-managed `brass-sandbox-github` Secret in `brass-sandboxes`
     namespace (e.g. keys `developer-token`, `reviewer-token`) via
     `infra/clusters/talos/apps/secrets/`, applied out of band like
     `brass-mcp`.
   - Allowlist the secret name in Brass config; keep expiry/rotation noted in
     the homelab runbook.
   - No Brass RBAC to read the Secret is required for `secretKeyRef`; verify
     NetworkPolicy allows egress for `network: true` profiles. If cleanup/token
     broker in v2 creates Secrets, add narrow `create/delete` Secret RBAC then.
6. **Tests**
   - Config validation: env name/duplicate/reserved checks, allowlist failure,
     `network: false` rejection, local/docker rejection.
   - `build_pod_manifest`: `secretKeyRef` shape and no token/value anywhere in
     the manifest, logs or labels.
   - Fake Kubernetes API test captures the submitted manifest and checks
     `secretName`/`key`.
   - Runner test confirms child env passthrough and redaction behavior.
   - Regression: existing plain `env` profiles and runner HTTP auth unchanged.
7. **Docs**
   - Update `wiki/pages/workflows-and-sandboxes.md` implementation gap and
     operational checklist with the concrete v1 flow, Secret names/keys, bot
     token scopes, rotation and revocation steps.
8. **Sandbox image tooling (`Dockerfile.sandbox`)**
   - Install a pinned **GitHub CLI (`gh`)** in the sandbox image (official
     GitHub CLI apt repo or pinned release `.deb` with checksum), since the
     image currently ships only `git` and `ca-certificates`. `gh` reads
     `GH_TOKEN`/`GITHUB_TOKEN` from the profile `secret_env`; no token belongs
     in image layers or command arguments.
   - Add a build-time `gh --version` sanity check in `Dockerfile.sandbox` /
     `build-sandbox-image.yml`; keep the image free of credentials.
   - Rebuild and pin the sandbox image (`SANDBOX_IMAGE` in homelab
     `brass-config`).
   - Verify via `sandbox__exec`: `gh auth status`, `gh pr create`,
     `gh pr view --comments`, `gh pr review` work with the injected token and
     none of those commands leak the token into returned output.

### Phase 1 acceptance

- [x] `secret_env` refs work on Kubernetes without any secret value appearing
      in config, logs, state, checkpoints, Pod manifest `value` fields or tests.
- [x] Invalid/oversized/over-privileged profiles fail closed; local/docker
      reject secret refs.
- [x] Developer and reviewer profiles use least-privilege tokens and bot git
      identity; sandbox can `git clone` and push.
- [x] Sandbox image definition ships pinned `gh` CLI (checksum verified +
      `gh --version` build check).
- [ ] Sandbox image rebuilt/pinned and `gh` PR/review commands verified with
      the injected token.
- [x] Existing sandbox tests plus new secret/config/manifest tests pass;
      `uv run pytest -q && uv run ruff check . && uv run mypy app` green.

## Phase 2 — per-run GitHub App installation tokens (preferred end state)

Replace static PAT injection with short-lived tokens minted by Brass, scoped to
the workflow run and role.

### Milestones

1. **GitHub App setup + Brass secret**
   - Create dedicated GitHub App installed only on target repo(s); no
     Administration permission, no merge/bypass rights.
   - Store App ID + private key in a Brass Secret (`brass-secrets` or dedicated
     `brass-github` Secret in `brass` namespace), mounted into Brass only —
     never into `brass-sandboxes` or sandbox Pods.
   - Add config for repo allowlist and role → permission mapping (non-secret
     YAML/env), plus whether a workflow/role requires approval before minting
     write credentials.
2. **Token broker service**
   - Add `app/services/github_credentials.py` (protocol + GitHub HTTP client)
     that mints an installation access token with short TTL for the configured
     repo/permissions, validates repo allowlist and fails closed on errors.
   - Emit audit/lifecycle events with metadata only (`app_id`,
     `installation_id`, repo, permissions, expiry, workflow/run ids) — never the
     token.
   - Cache only within a run; revoke/expire at run end where API supports it.
3. **Per-run injection**
   - On sandbox start for a profile requiring broker credentials, mint the token
     and create an ephemeral Kubernetes Secret (e.g.
     `brass-sbx-<session-id>-creds`) owned/managed by Brass; Pod references it
     via `secretKeyRef`.
   - Delete the ephemeral Secret on normal stop, start failure, timeout and
     cancellation; bound lifetime by Pod `activeDeadlineSeconds` and token TTL.
   - Extend the `brass-sandbox-manager` Role with narrow `create/delete` (and
     cleanup `get`) permissions for Secrets in `brass-sandboxes` only.
   - Prefer short-lived Secret over writing token into Pod spec `value` (which
     would persist in etcd/API audit beyond cleanup).
4. **Role scoping + approval**
   - `github-dev` mints contents/pull-requests write; `github-review` mints
     contents read + pull-requests write (or read-only if comments use a
     separate token/identity).
   - Require workflow `approval` node or explicit policy for write-scoped
     credentials when configured; deny merge/admin permissions by construction.
5. **Tests**
   - Mock GitHub API: JWT creation, installation-token request/response,
     permission scoping, repo allowlist rejection, timeout/HTTP error fail
     closed.
   - Sandbox lifecycle: ephemeral Secret created before Pod start, Pod uses
     `secretKeyRef`, Secret deleted on success/failure/timeout.
   - Assert token never appears in logs, audit events, prompts, state,
     checkpoints or test-visible output; cleanup runs on cancellation.
   - Real-use storyboard: developer clone/push/PR and reviewer diff/comment
     requires no static PAT in the sandbox profile.

### Phase 2 acceptance

- [ ] Each workflow run gets a least-privilege GitHub installation token with
      TTL bounded by the run; no long-lived sandbox token in YAML or Pod specs.
- [ ] Ephemeral Secret/credential material is deleted on every exit path;
      cleanup failures are logged and bounded.
- [ ] Audit records credential mint/use metadata without token values; merge
      and admin permissions are impossible.
- [ ] Fail-closed behavior covered by tests; full suite/lint/types green.

## Files likely touched

- `app/services/sandbox.py` — profile schema, validation, allowlist/backend
  guards, lifecycle hooks.
- `app/services/kubernetes_sandbox.py` — `secretKeyRef`, error sanitization,
  ephemeral Secret create/delete in v2.
- `app/sandbox_runner.py` — child env passthrough/redaction behavior.
- `app/services/github_credentials.py` — new broker (v2).
- `app/security/audit.py` — credential lifecycle events (v2, metadata only).
- `config/sandbox.yaml` — reference-only `github-dev` / `github-review` profiles.
- `Dockerfile.sandbox` / `.github/workflows/build-sandbox-image.yml` — install
  and validate `gh` CLI; rebuild/pin sandbox image.
- `config/security.yaml` — approval/policy entries if credential-minting tools or
  workflow steps need gating.
- `tests/test_sandbox.py`, `tests/test_sandbox_runner.py`, new
  `tests/test_github_credentials.py`.
- Homelab: `infra/clusters/talos/apps/secrets/` SOPS Secret(s) and
  `apps/brass-sandboxes/rbac.yaml` only when v2 adds ephemeral Secret writes.

## Rollout and verification

1. Land Phase 1 code + tests + profile docs; create bot PAT off-repo and add
   SOPS Secret(s) in homelab; pin/rebuild Brass image; verify with a dry-run
   workflow that `sandbox__exec` can run `gh auth status` / clone a private test
   repo without token values appearing in logs or returned output.
2. Run developer → reviewer storyboard on a test repository; inspect PR
   permissions and audit logs; confirm reviewer cannot push if separate token is
   configured and human merge remains required.
3. Open Phase 2 when PAT rotation becomes a burden or broader repo access is
   needed; keep Phase 1 Secret-ref plumbing as the injection transport.

## Open questions

- Whether v1 uses one Secret with `developer-token`/`reviewer-token` keys or two
  role-scoped Secrets (two secrets simplify namespace policy and rotation).
- Whether to add a lightweight credential broker HTTP service or keep minting
  inside Brass process for v2; in-process is fewer moving parts for a
  single-replica Brass, external broker scales better.
- Whether to block workflow starts without a GitHub credential or allow
  read-only/no-credential runs to continue; recommended: fail closed only when a
  profile declares `secret_env`/broker credentials.
