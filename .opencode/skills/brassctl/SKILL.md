---
name: brassctl
description: Use when inspecting or managing Brass Admin API records with brassctl (or its brass alias) — agents, workflows, MCP servers, skills, sandbox profiles, prompts, model aliases, registry status/reload, offline validate/apply, and endpoint/token setup including Talos https://brass.lan.otakeessen.com.
---

# brassctl — Brass Admin API CLI

`brassctl` is the thin CLI over the Brass Admin API and offline validator.
The Admin API is the only authoritative writer: never edit the PostgreSQL
registry, YAML files, or DB rows directly for control-plane changes. YAML
files are inputs to `validate`/`apply` only.

## Configuration and auth

```bash
brassctl config set-endpoint https://brass.lan.otakeessen.com
brassctl config login            # token prompt; keyring/secret-tool or 0600 file
brassctl config show             # endpoint + token source (token redacted)
```

- Talos endpoint: `https://brass.lan.otakeessen.com`.
- Local tunnel alternative:
  ```bash
  kubectl -n brass port-forward svc/brass 8000:8000
  brassctl --endpoint http://localhost:8000 status
  ```
- Env/CI alternative: `BRASS_API_URL` and `BRASS_ADMIN_TOKEN` (or `--token-env NAME`).
- Roles: `viewer` reads; `operator` enable/disable/reload; `admin` create/update/delete/config edits.
- Never print, echo, commit, or record token values. If auth is missing, ask the
  user to configure `config login`/env themselves rather than reading secret stores.

## Common commands

```bash
# reads (viewer)
brassctl status
brassctl status --output json
brassctl registry list
brassctl agents list
brassctl agents list --enabled false --output json
brassctl agents get general_assistant
brassctl skills get k8s-triage
brassctl config security-policy get --output json

# offline validation (no server needed)
brassctl agents validate -f my-agent.yaml
brassctl agents validate -f my-agent.yaml --config-dir ./config

# create or edit (admin): apply is upsert — POST if missing, PUT if existing
brassctl agents apply -f my-agent.yaml
brassctl prompts apply -f prompt.yaml
brassctl model-aliases apply -f alias.yaml
brassctl config security-policy apply -f policy.json

# enable / disable / reload (operator)
brassctl agents disable my-agent
brassctl agents enable my-agent
brassctl skills disable k8s-triage
brassctl reload

# delete (admin; confirm first, use --yes only when intended)
brassctl agents delete my-agent --yes

# labels and selectors (metadata only; not ownership/GC)
brassctl agents list -l brass.io/flow=bug_fix
brassctl agents label my-agent --set brass.io/flow=bug_fix --set env=dev
brassctl agents label -l brass.io/flow=bug_fix --set owner=platform --dry-run
brassctl agents disable -l env=dev --dry-run
brassctl agents disable -l env=dev --yes

# safe workflow teardown (dependency-aware; skips shared/protected records)
brassctl workflows deps bug_fix_local
brassctl workflows disable bug_fix_local --cascade --dry-run
brassctl workflows disable bug_fix_local --cascade --yes
brassctl workflows delete bug_fix_local --cascade --dry-run
```

Entity groups: `agents`, `workflows`, `mcp`, `skills`, `scripts`,
`sandbox-profiles`, `prompts`, `model-aliases`. Fixed config groups: `config security-policy`,
`config routing-settings`, `config sandbox-settings` (`get`, `validate`,
`apply` only).

## Editing workflow

1. Inspect current state with `list`/`get` (use `--output json` for structured data).
2. Read/edit a local YAML/JSON spec file keeping the same `id`.
3. Validate offline:
   ```bash
   brassctl agents validate -f file.yaml --config-dir ./config
   ```
4. Apply remote (`admin` role):
   ```bash
   brassctl agents apply -f file.yaml --output json
   ```
5. Verify with `get`, and confirm `version`/`updated_by`/`enabled` in output.
6. Delete only when the user explicitly asks; confirm the exact kind/id and use
   `--yes` for non-interactive runs.

Notes:

- `apply` preserves `enabled` on PUT when the body omits it; include
  `enabled: true|false` explicitly or use `enable`/`disable`.
- Sandbox profile create JSON/YAML must include `id`; stored spec is profile fields.
- Skills persist inline `body` (non-empty); `file` is optional metadata and is
  never read from disk by API writes.
- `config ... get --output json` returns a record view; `apply -f` accepts that
  wrapper or a raw spec.
- Full reference/default-profile validation runs server-side and with
  `--config-dir`; invalid refs, missing/disabled targets, deleting referenced
  records, or disabling the default/last sandbox profile fail with `422`.
- Labels are optional top-level metadata (`labels: {key: value}`) and selectors
  support `key=value`, `key!=value` and bare `key`; repeated `-l` terms are
  ANDed. Bulk mutations and `--cascade` require `--dry-run` review and either
  interactive confirmation or `--yes`; stale plan digests fail with
  `409 plan_changed`.
- `workflows disable|delete --cascade` derives an exclusive/shared/protected
  dependency plan from registry references; use it instead of deleting all
  agents by label. Labels do not control routing, authorization or ownership.

## Output, errors, exit codes

- `--output table` (default) or `--output json`.
- Errors (including JSON error envelopes) go to **stderr**; stdout stays clean for data.
- Exit codes: `0` success; `1` input/validation/domain error (`400/404/409/422`,
  including `409 reload_failed`); `2` auth/RBAC (`401/403`); `3`
  transport/server failure (`503/5xx`/connection/timeout).
- `409 reload_failed` includes `persisted` and `applied`: validation failures
  change nothing; post-persist reload failures keep last-good live state and
  report `persisted: true`, `applied: false`.
- For Talos/self-signed HTTPS testing only, `--insecure` disables TLS verification.

See also `wiki/pages/brassctl.md` and `wiki/pages/build-deploy.md`.
