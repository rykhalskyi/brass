---
created: 2026-12-18
type: build-deploy
status: implemented
summary: Planned brassctl CLI usage examples — configure endpoint/auth, list/get agents, validate and apply new or edited agents, toggle/delete, JSON output and troubleshooting.
---

# brassctl — usage examples

`brassctl` is a thin client over the Brass Admin API with an offline
`validate` mode. The Admin API remains the authoritative validator and writer.
A `brass` alias is installed as well (D-08). See
[`plans/brassctl.md`](plans/brassctl.md) for the implementation plan.

## Configuration

Point the CLI at the Brass ingress (or a local port-forward for testing) and
store an admin token in the OS keyring:

```bash
brassctl config set-endpoint https://brass.lan.otakeessen.com
brassctl config login
# prompts for the token; stores it in KDE Wallet / Secret Service when available
```

Non-interactive/CI usage can pass the endpoint and token via environment
variables instead:

```bash
export BRASS_API_URL="https://brass.lan.otakeessen.com"
export BRASS_ADMIN_TOKEN="<admin-token>"
```

Check the endpoint/token source without printing the token:

```bash
brassctl config show
```

For local testing through a tunnel:

```bash
kubectl -n brass port-forward svc/brass 8000:8000
brassctl --endpoint http://localhost:8000 status
```

Use `--insecure` only when testing against an HTTPS endpoint with an
untrusted/self-signed certificate.

## List and get agents

```bash
# table output (default)
brassctl agents list

# JSON output (raw API response)
brassctl agents list --output json

# only enabled or disabled agents
brassctl agents list --enabled true
brassctl agents list --enabled false

# one agent
brassctl agents get general_assistant
brassctl agents get general_assistant --output json
```

`list`/`get` need at least the `viewer` role.

## Add a new agent

Create a YAML file using the same shape as a stored agent card. The `id` is
required for create:

```yaml
# my-agent.yaml
id: my_new_agent
kind: generic
name: My New Agent
description: Agent created with brassctl
enabled: true
routable: true  # expose to direct routing; omit/false for workflow-only agents
resources:
  mcp:
    - ragatool
  skills:
    - k8s-triage
  sandbox: default
```

Pre-flight it offline, then apply it (requires the `admin` role):

```bash
brassctl agents validate -f my-agent.yaml
brassctl agents apply -f my-agent.yaml
# apply upserts: POST when the id is new, PUT when it already exists

brassctl agents get my_new_agent
```

`apply` prints the stored record including `version`, `enabled`, `source` and
`updated_by`. Use `--output json` for scripting:

```bash
brassctl agents apply -f my-agent.yaml --output json
```

Offline validation checks the agent schema and execution/resource rules. For
full cross-reference validation without contacting a server, supply the Brass
config directory as a snapshot:

```bash
brassctl agents validate -f my-agent.yaml --config-dir ./config
```

The API always re-validates references against the live store (including
disabled records), so referencing an unknown or disabled MCP server/skill/
sandbox profile fails with `422 validation_failed` and changes nothing.

## Edit an existing agent

Change the YAML file while keeping the same `id`, validate, and apply again.
`apply` detects the existing record and sends `PUT`:

```bash
$EDITOR my-agent.yaml
brassctl agents validate -f my-agent.yaml
brassctl agents apply -f my-agent.yaml
```

PUT preserves the record's current `enabled` state when the body omits
`enabled`; include `enabled: true|false` explicitly (or use
`enable`/`disable`) to change it.

## Enable, disable, delete

`enable`/`disable` require the `operator` role; `delete` requires `admin`:

```bash
brassctl agents disable my_new_agent
brassctl agents enable my_new_agent

# interactive confirmation; use --yes for CI/scripts
brassctl agents delete my_new_agent
brassctl agents delete my_new_agent --yes
```

## Labels and selectors

Records support optional top-level `labels: {key: value}` metadata. Labels are
for grouping/filtering only — not ownership, routing, authorization or garbage
collection.

```bash
# filter lists (repeat -l for ANDed selectors; key=value, key!=value, bare key)
brassctl agents list -l brass.io/flow=bug_fix
brassctl agents list -l brass.io/flow=bug_fix -l env=dev --output json

# edit labels on one record (admin)
brassctl agents label planner --set brass.io/flow=bug_fix --set env=dev
brassctl agents label planner --remove env

# bulk label or enable/disable/delete by selector (preview with --dry-run first)
brassctl agents label -l brass.io/flow=bug_fix --set owner=platform --dry-run
brassctl agents disable -l env=dev --dry-run
brassctl agents disable -l env=dev --yes
brassctl agents delete -l env=dev --dry-run --yes
```

Bulk enable/disable requires `operator`; bulk delete and bulk label edits require
`admin`. Execution requires the digest from the preview; if matched records
change in between, the API returns `409 plan_changed`. Bulk deletion or
disabling still fails closed with `422` when it would break workflow/resource
references — use workflow cascade teardown for flow-wide changes.

## Safe workflow teardown

Workflow teardown derives exclusive, shared and protected components from the
registry reference graph. Shared agents and protected MCP/skills/sandbox
profiles are reported but never modified.

```bash
brassctl workflows deps bug_fix_local
brassctl workflows disable bug_fix_local --cascade --dry-run
brassctl workflows disable bug_fix_local --cascade --yes
brassctl workflows delete bug_fix_local --cascade --dry-run --yes
```

Cascade disable requires `operator`; cascade delete requires `admin`. Always
review `--dry-run` first; JSON output includes the plan digest, exclusive and
shared/protected items, and actions.

## Other entities and operations

The same command groups exist for workflows, MCP servers, skills, scripts,
sandbox profiles, prompts and model aliases:

```bash
brassctl workflows list
brassctl mcp get ragatool
brassctl skills apply -f skill.yaml
brassctl scripts apply -f git_prep.yaml
brassctl sandbox-profiles disable python-dev

brassctl prompts list
brassctl model-aliases list
```

Operational commands:

```bash
brassctl status
brassctl registry list
brassctl registry list --output json

# operator role
brassctl reload
```

Fixed config records are edited in place with `get`/`apply`:

```bash
brassctl config security-policy get --output json > security-policy.json
$EDITOR security-policy.json
brassctl config security-policy validate -f security-policy.json
brassctl config security-policy apply -f security-policy.json

brassctl config routing-settings get
brassctl config sandbox-settings get
```

## Output, errors and exit codes

Global flags: `--output table|json`, `--endpoint URL`, `--insecure`,
`--timeout SECONDS`, `--version`.

```bash
brassctl agents list --output json
brassctl --output json agents get general_assistant
```

Errors use the Admin API error envelope (`error`, optional `detail`, plus
`persisted`/`applied` on reload failures) and are always printed to stderr
(including `--output json` error envelopes, keeping stdout clean for
pipelines). Tokens and request bodies are never printed.

Exit codes:

| Code | Meaning |
|---|---|
| `0` | Success |
| `1` | Input/offline validation/usage error, or API domain failure (`400`/`404`/`409`/`422`, including `409 reload_failed`) |
| `2` | Authentication/authorization failure (`401`/`403`) |
| `3` | Transport/server failure (connection/timeout/`503`/`5xx`/malformed response) |

Common failures:

- `401` — no/invalid token, or `BRASS_ADMIN_TOKENS` not configured on the
  server; check `brassctl config show` and the token source.
- `403` — valid token but insufficient role (`admin` for `apply`/`delete`,
  `operator` for `enable`/`disable`/`reload`).
- `409 conflict` — create raced with an existing id; re-check with `get` and
  re-apply to update.
- `409 reload_failed` — persistence succeeded (`persisted: true`) or reload
  endpoint (`persisted: false`), but live apply failed (`applied: false`);
  last-good live state is retained and the record is reloaded on the next
  successful reload.
- `422 validation_failed` — schema/reference/default-profile rule rejected the
  change; neither store nor live snapshot changed.
- `503 registry_store_unavailable` — server is in `yaml` mode or the registry
  store is unavailable.
