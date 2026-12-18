---
created: 2026-12-18
type: plan
status: implemented
summary: Phase 5 / A5 brassctl implementation plan — Python console CLI reusing Brass Pydantic models for offline validation and calling the Admin API for authoritative remote operations, with safe credential resolution and CI-friendly output/exit codes.
---

# brassctl (Phase 5 / A5) — implementation plan

Status: implemented 2026-12-18 — `app/brassctl/` package (`cli`, `client`,
`config`, `validate`, `commands`), shared validation extracted to
`app/services/registry_validation.py`, `brassctl`/`brass` console scripts,
optional `keyring` extra, tests and usage docs.

Implements the A5 `brassctl` slice from
[`../specs/admin-control-plane.md`](../specs/admin-control-plane.md) §5/§8 on
top of the A3/A4 Admin API. The CLI is a thin client over the Admin API and an
offline validator that reuses Brass's schema and reference validation; the API
remains the only authoritative writer (D-07).

Related: [`../specs/admin-control-plane.md`](../specs/admin-control-plane.md);
[`../research/brassctl-cli.md`](../research/brassctl-cli.md);
[`../research/agent-registration.md`](../research/agent-registration.md);
[`admin-api-read.md`](admin-api-read.md);
[`admin-api-write.md`](admin-api-write.md);
[`../architecture.md`](../architecture.md) §10/§14/§15;
[`../../decisions.md`](../../decisions.md) D-07, D-08, D-13, D-27, D-28.

## Goal

Operators and CI have a scriptable `brassctl` command (with `brass` alias,
D-08) that can:

- validate entity/config YAML/JSON offline using the same Pydantic and
  cross-reference rules as Brass, for fast pre-flight and CI;
- apply/list/get/enable/disable/delete records against the A3/A4 Admin API
  using an admin bearer token, with clear output and stable exit codes;
- manage endpoint/credential configuration without storing tokens in the repo
  or logs.

## Current state

- A1-A4 are implemented: admin RBAC (`app/security/admin.py`), Admin API read
  routes (`app/api/admin_read.py`), write routes (`app/api/admin_write.py`) and
  shared schemas/error envelope (`app/api/admin_models.py`).
- Write validation lives in `RegistryAdminService`
  (`app/services/registry_admin.py`); entity models live in
  `app/agents/registry.py`, `app/orchestration/workflows.py`,
  `app/registries/mcp_registry.py`, `app/registries/skill_registry.py`,
  `app/services/sandbox.py`, `app/services/prompts.py`,
  `app/services/model_aliases.py` and `app/security/policy.py`.
- Brass is a Python 3.11+ project managed with `uv`; `httpx` and `pyyaml` are
  existing dependencies. There is no CLI package or `brassctl` console script
  yet; the research design lives in `wiki/pages/research/brassctl-cli.md`.

## Scope

In scope:

- `brassctl` (and `brass` alias) Python console entry point shipped with the
  Brass repo/package.
- Offline `validate` for core records, prompts/model aliases and fixed config
  records, reusing the existing models and validation logic (no duplicated
  schema definitions).
- Remote operations over the existing A3/A4 JSON API: list/get/apply/delete,
  enable/disable, reload, registry summary/status, fixed config edits.
- Endpoint/token configuration: env vars, OS Secret Service keyring, and a
  `0600` config-file fallback; no tokens in CLI args or output.
- CI-friendly `--output json|table`, deterministic exit codes, no secret/body
  dumps in errors.
- Tests and docs.

Out of scope:

- `eval run|scores` (later; no stable eval API yet).
- Web UI (A6), direct YAML/DB writes, token provisioning on the server,
  approval API migration, and new admin endpoints (small validation-extraction
  refactors are allowed).
- Multi-profile complex config; v1 supports one active endpoint/profile with
  env overrides.

## Technology and layout

- **Python 3.11+**, packaged in this repo with `[project.scripts]`
  `brassctl = "app.brassctl.cli:main"` and `brass = "app.brassctl.cli:main"`.
- **argparse** for the command tree (stdlib; no CLI framework dependency);
  **httpx** (existing) for the API client; **tomllib** for read-only TOML
  config; JSON/TOML writer stays small and local.
- Optional `keyring` dependency under an extra (`brassctl`) for desktop Secret
  Service integration; if unavailable, use `secret-tool` when present, then
  `0600` config-file fallback. Env-token path never requires keyring.
- Package layout:
  - `app/brassctl/cli.py` — parser, dispatch, exit codes.
  - `app/brassctl/client.py` — Admin API HTTP client and error mapping.
  - `app/brassctl/config.py` — config path, endpoint/token resolution, login.
  - `app/brassctl/validate.py` — offline parsing and validation facade.
  - `app/brassctl/commands.py` — command handlers and output formatting.
- Shared pure validation helpers are factored out of
  `RegistryAdminService` (e.g. `app/services/registry_validation.py`) so CLI
  and API call the same payload parser/validator; behavior of the existing
  write endpoints must not change.

## Command surface

Core entity commands (`agents`, `workflows`, `mcp`, `skills`,
`sandbox-profiles`):

| Subcommand | Behaviour |
|---|---|
| `validate -f FILE...` | Offline schema/local validation (YAML or JSON; one document per file). Exit non-zero on error. |
| `apply -f FILE` | Upsert one entity: parse/validate offline, then API `GET`; `PUT` if exists, `POST` if 404. Prints created/updated record (`version`, `enabled`, `updated_by`). |
| `list [--enabled true\|false]` | `GET /api/<resource>`, table or JSON. |
| `get ID` | `GET /api/<resource>/{id}`. |
| `enable ID` / `disable ID` | `POST /api/<resource>/{id}/enable\|disable`. |
| `delete ID [--yes]` | `DELETE /api/<resource>/{id}`; interactive confirmation unless `--yes`/`--output json` non-interactive. |

Extended/operational commands:

- `prompts`, `model-aliases`: same CRUD/toggle surface as core entities.
- `config security-policy|routing-settings|sandbox-settings get`
  and `... apply -f FILE`: fixed `default` records via
  `GET /api/registries/<kind>` + `PUT /api/config/...` (no create/delete;
  `validate -f FILE` works offline).
- `registry list`: `GET /api/registries` summary table/JSON.
- `status`: `GET /api/status` (version/backend/load state/counts/sanitized
  last reload error).
- `reload`: `POST /api/registry/reload` (operator token).
- `config set-endpoint URL`, `config login [--token-stdin]`,
  `config logout`, `config show` (token redacted).
- Global flags: `--output table|json` (default `table`; JSON output uses the
  API record/error schema), `--endpoint`, `--insecure` (opt-in TLS verification
  off for local LAN testing; default verifies), `--timeout`, `--version`.

Example:

```bash
brassctl agents validate -f config/agents/general_assistant.yaml
brassctl agents apply -f my-agent.yaml --output json
brassctl skills list --enabled false
brassctl skills disable talos-smoke-skill
brassctl reload --output json
```

### Exit codes

- `0` — success.
- `1` — input/offline validation/usage error (including local JSON decode or
  missing file) or API domain failure (`400`/`404`/`409`/`422`, including
  `409 reload_failed`, which also prints `persisted`/`applied` flags).
- `2` — authentication/authorization failure (`401`/`403`).
- `3` — transport/server failure (connection error, timeout, `503`, `5xx`,
  malformed response).

## Offline validation design

- Parse YAML with `yaml.safe_load` or JSON; reject non-mapping/multi-document
  files unless an explicit multi-document mode is added later.
- Reuse the exact write payload parsers from `RegistryAdminService`:
  - agent → `AgentCard` + execution/resource rules;
  - workflow → `WorkflowCard` + graph/expression/ref rules;
  - MCP → `McpServer` + transport/auth-ref rules;
  - skill → `SkillWrite` (non-empty inline body, optional `file` metadata);
  - sandbox profile → `SandboxProfile` (reserved env/secret-ref rules);
  - prompt/model alias/security policy/routing settings/sandbox settings →
    their existing Pydantic models.
- Default `validate -f FILE...` checks schema and card-local rules (workflow
  graph/expressions, MCP transport, skill body, sandbox profile rules). It
  prints field-path + safe message/type errors and never echoes secret values,
  env maps, secret refs or endpoints.
- Full candidate/reference validation (`agent→mcp/skills/sandbox`,
  `workflow→agents/sandbox`, enabled-ref checks, sandbox default/last profile
  rules, allowed secrets) runs when `--config-dir DIR` is supplied: collect
  the existing YAML config snapshot (`collect_yaml_records`) and overlay the
  validated file(s) in memory, applying the same candidate validator as the
  API without touching a server or store.
- The CLI performs local `apply` pre-validation only as a convenience; the API
  always re-validates and is authoritative.

## API client and apply semantics

- One `httpx.Client` with base URL, bearer auth, configured timeout, and
  standard error handling; no retry on mutating requests (`POST`/`PUT`/
  `DELETE`) to avoid duplicate side effects.
- Decode the shared error envelope
  `{"error","detail","persisted","applied"}`; human output prints a concise
  message to stderr, and `--output json` also emits the JSON error envelope on
  stderr so stdout remains clean for pipelines.
  `401`/`403` includes a hint to run `brassctl config login`/check the token
  role. Never print request bodies or tokens.
- `apply` flow: offline parse/validate → `GET` target id (if 200 `PUT`, if 404
  `POST`) → print response record. A create race (`409`) is reported as a
  conflict, not silently retried. For sandbox profiles, create includes the
  entity id in the POST body (the A4 create contract) while stored spec remains
  profile-fields-only.
- `delete` requires confirmation unless `--yes`; response prints
  `{"deleted": true}`.
- `list` maps `--enabled` to the A3 query parameter; table columns keep
  `id`, `enabled`, `version`, `updated_by`, `updated_at`; `--output json`
  returns the raw API response.

## Credentials and configuration

- Config file path: `$XDG_CONFIG_HOME/brassctl/config.toml`, falling back to
  `~/.config/brassctl/config.toml` (atomic writes, mode `0600`).
- Endpoint resolution: `--endpoint` > `BRASS_API_URL` > config `api_url`.
- Token resolution: `BRASS_ADMIN_TOKEN` (or `--token-env VAR`) > OS Secret
  Service via `keyring`/`secret-tool` > config-file fallback. Do not accept
  bearer tokens as normal CLI positional/flag arguments (they leak via
  `ps`/shell history); `--token-stdin` is supported for scripted setup only.
- `brassctl config login` prompts via `getpass` (or reads stdin with
  `--token-stdin`) and stores the token in the keyring when available,
  otherwise writes the config file with a warning and mode `0600`.
- `config show` prints endpoint and token source (`env`, `keyring`, `file`)
  with the token redacted; `config logout` removes stored keyring/config
  tokens. `config set-endpoint` stores only the non-secret URL.
- Never log tokens; HTTP client debug logging is off by default.

## Milestones

### M1 — Shared validation seam and package skeleton

- Extract pure payload parsing/candidate validation helpers from
  `RegistryAdminService` into a reusable module; keep A4 behavior/tests green.
- Add `app/brassctl/` skeleton, `[project.scripts]` entries, optional
  `keyring` extra, version/help plumbing.
- Unit tests for parser reuse and offline validation of core/extended models.

### M2 — API client and remote core commands

- Implement `client.py` (auth header, error envelope, status mapping) and
  `apply/list/get/enable/disable/delete` for agents/workflows/mcp/skills/
  sandbox-profiles plus `reload` and `status`.
- Add tests with `httpx.MockTransport` for upsert mapping, error codes/flags,
  RBAC/401/403 guidance, and JSON/table output.

### M3 — Offline validate and CI behavior

- Implement `validate -f FILE...` across all entity/config kinds and
  `--config-dir` full-snapshot reference validation.
- Ensure deterministic exit codes and safe error rendering; add tests for good
  and bad fixtures (missing fields, bad workflow expressions, MCP transport
  errors, empty skill body, disabled/unknown refs, sandbox defaults/secrets).

### M4 — Config, credentials and extended commands

- Implement config path, env/keyring/file resolution, `config
  set-endpoint|login|logout|show`, token redaction and 0600 permissions.
- Add prompt/model-alias CRUD/toggles and fixed-config
  `get`/`apply`/`validate`; `registry list`.
- Tests for credential precedence, keyring fake/fallback, config permissions,
  and no token leakage.

### M5 — Docs and verification

- Document `brassctl` install/usage, command examples, exit codes, credential
  sources, TLS/`--insecure`, and no-direct-write rule in
  [`../build-deploy.md`](../build-deploy.md); mark A5 implemented in
  [`../specs/admin-control-plane.md`](../specs/admin-control-plane.md) and this
  plan.
- Regenerate wiki index, append log entry, update research page status/links.
- Run `uv run pytest -q && uv run ruff check . && uv run mypy app`; add CLI
  smoke coverage against the local `TestClient`/mock transport.
- Optional Talos smoke: after image rollout, run `brassctl status`, `list`,
  and a create/disable/enable/delete cycle against
  `https://brass.lan.otakeessen.com` with an admin/operator token.

## Acceptance — definition of done

- [x] `brassctl`/`brass` console script is packaged and supports
      `validate|apply|list|get|enable|disable|delete` for core entities plus
      prompts/model-aliases and fixed config apply/get, `registry list`,
      `status`, and `reload`.
- [x] Offline `validate` reuses Brass's existing Pydantic/reference validation
      rules (no duplicated schema) and fails CI on invalid files without
      contacting a server.
- [x] Remote commands use the A3/A4 Admin API only, map the shared error
      envelope, preserve `persisted`/`applied` on reload failures, and never
      write YAML/DB directly.
- [x] Credentials resolve from env, OS keyring/Secret Service, or a `0600`
      config fallback; tokens are never printed/logged or required as CLI
      value arguments; config show/logout redacts/removes them.
- [x] `--output json|table` and deterministic exit codes are covered by tests,
      with validation/auth/transport/domain failure separation documented.
- [x] Tests, ruff, mypy and wiki lint are green; build-deploy and spec/plan
      statuses updated.
