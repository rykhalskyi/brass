---
created: 2026-12-18
type: build-deploy
status: implemented
summary: OpenCode skill for brassctl usage — endpoint/token setup, read/write/toggle/reload commands, offline validation, editing workflow, safety rules, output and exit codes.
---

# brassctl — OpenCode skill

This page documents the project OpenCode skill at
[`.opencode/skills/brassctl/SKILL.md`](../../.opencode/skills/brassctl/SKILL.md).
OpenCode loads it automatically for tasks involving `brassctl` / Brass Admin
API operations.

## When it triggers

Use for inspecting or managing Brass control-plane records with `brassctl` (or
the `brass` alias): agents, workflows, MCP servers, skills, sandbox profiles,
prompts, model aliases, config records, status/reload, offline validation, and
endpoint/token configuration.

## Core usage

```bash
brassctl config set-endpoint https://brass.lan.otakeessen.com
brassctl config login
brassctl config show

brassctl status
brassctl registry list
brassctl agents list --enabled false --output json
brassctl agents get general_assistant

brassctl agents validate -f my-agent.yaml --config-dir ./config
brassctl agents apply -f my-agent.yaml        # upsert: POST new / PUT existing
brassctl agents disable my-agent              # operator
brassctl reload                               # operator
brassctl agents delete my-agent --yes         # admin; destructive
```

Local tunnel alternative for Talos:

```bash
kubectl -n brass port-forward svc/brass 8000:8000
brassctl --endpoint http://localhost:8000 status
```

Env/CI auth alternative: `BRASS_API_URL` + `BRASS_ADMIN_TOKEN` (or
`--token-env NAME`). Never print or commit token values; ask the user to
configure credentials rather than reading secret stores.

## Safety and workflow

- The Admin API is the only authoritative writer; do not edit DB rows or YAML
  files directly as a control-plane mutation.
- Inspect with `get --output json`, edit the spec file keeping the same `id`,
  run offline `validate`, then `apply` and verify with `get`.
- `apply` preserves the existing `enabled` column when the body omits `enabled`;
  use explicit `enabled` or `enable`/`disable`.
- Delete only when explicitly requested; confirm kind/id and pass `--yes` only
  for intentional non-interactive deletes.
- Validation failures (`422`) change neither store nor live snapshot; reload
  failures (`409 reload_failed`) include `persisted`/`applied` flags.
- Errors (including `--output json` error envelopes) go to stderr. Exit codes:
  `0` success, `1` input/validation/domain error, `2` auth/RBAC, `3`
  transport/server failure.

See [`brassctl.md`](brassctl.md) for the full command examples and
[`build-deploy.md`](build-deploy.md) for deployment/credential setup.
