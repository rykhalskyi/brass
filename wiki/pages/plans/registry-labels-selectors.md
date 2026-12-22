---
created: 2026-12-22
type: plan
status: implemented
summary: Generic optional labels on registry records plus label selectors, label editing and safe dry-run bulk enable/disable/delete in the Admin API and brassctl — metadata/selection layer complementing dependency-aware workflow teardown.
---

# Registry labels, selectors and bulk operations — implementation plan

Status: implemented 2026-12-22 — registry labels schema v4 (`labels` on records
and version history), label validation/selectors (`app/services/registry_labels.py`),
label PATCH/list filters, per-kind bulk enable/disable/delete/labels routes,
`brassctl -l`/`label`/bulk flags, tests and docs.

Second step toward safe multi-resource management, after
[`workflow-dependency-teardown.md`](workflow-dependency-teardown.md).

Related: [`../specs/admin-control-plane.md`](../specs/admin-control-plane.md);
[`admin-api-read.md`](admin-api-read.md);
[`admin-api-write.md`](admin-api-write.md);
[`brassctl.md`](brassctl.md);
[`../brassctl.md`](../brassctl.md);
[`workflow-dependency-teardown.md`](workflow-dependency-teardown.md);
[`../../decisions.md`](../../decisions.md) D-07, D-27, D-28.

## Goal

Let admins attach optional key/value labels to registry records (Kubernetes-like
metadata) and use them to:

- filter lists by label;
- set/remove labels on one record or a selected set;
- preview and execute bulk enable, disable, delete or label changes for a
  selector, with dry-run, plan digest, validation and audit.

Labels are metadata and selection only. They are **not** used for ownership,
routing, authorization or garbage collection; safe flow teardown remains
reference-derived via
[`workflow-dependency-teardown.md`](workflow-dependency-teardown.md).

## Current state

- `RegistryRecord` and `RegistryRecordView` have a common envelope (`kind`,
  `id`, `spec`, `enabled`, `version`, `source`, `updated_by`, timestamps) with
  no labels. `spec` is per-kind parsed JSON; several models ignore extras while
  `WorkflowCard` uses `extra="forbid"`.
- PostgreSQL tables `brass_registry_records` and
  `brass_registry_record_versions` have no labels column; `_SCHEMA_VERSION` is
  `3`. Schema changes are additive startup DDL (`ensure_schema()`).
- A3 lists support only `enabled=true|false`; A4 writes are single-record
  create/update/delete/enable/disable with per-record audit/versioning and live
  reload.
- `brassctl` validates/apply/list/get/enable/disable/delete per record; `list`
  supports `--enabled`, not label filters, and output has no labels column.
- The batch store primitive from the teardown plan (or this plan's M1 if
  implemented independently) is needed so bulk mutations are atomic.

## Scope

In scope:

- Optional top-level `labels: {key: value}` on named registry entity kinds:
  `agent`, `workflow`, `mcp`, `skill`, `script`, `sandbox_profile`, `prompt`,
  `model_alias`.
- Label validation, persistence, version/history/tombstone retention, seeding
  from YAML and API/CLI exposure.
- Label selector filtering on list endpoints and `brassctl list -l`.
- Label edit endpoint/CLI for one record and selected records.
- Per-kind bulk enable, disable, delete and label actions with dry-run/plan
  digest, RBAC, validation, atomic batch persistence, reload and audit.
- Tests, docs and CLI output updates.

Out of scope:

- Labels on fixed/config kinds (`security_policy`, `routing_settings`,
  `sandbox_settings`): they are singleton global configs and must not become
  bulk-selectable/deletable.
- Cross-kind bulk operations or cross-kind selector queries. Use workflow
  dependency teardown for flow-wide operations; future bundles can apply
  labels across kinds.
- Label-based routing, authorization, metrics or policy decisions; labels
  remain admin metadata in this slice.
- Full Kubernetes selector grammar (`in`, `notin`, set expressions) in v1;
  start with equality and existence/inequality if simple, with a documented
  extension point.
- Ownership/garbage collection via labels; shared-reference safety comes from
  dependency plans.

## Data model and validation

- Extend `RegistryRecord` with `labels: dict[str, str] = field(default_factory=dict)`
  (and include it in equality/view conversion/history). Add the same field to
  `RegistryRecordView` with default `{}` for backward-compatible JSON.
- Schema migration (bump `_SCHEMA_VERSION` to 4 with additive DDL):

  ```sql
  ALTER TABLE brass_registry_records
    ADD COLUMN IF NOT EXISTS labels jsonb NOT NULL DEFAULT '{}'::jsonb;
  ALTER TABLE brass_registry_record_versions
    ADD COLUMN IF NOT EXISTS labels jsonb NOT NULL DEFAULT '{}'::jsonb;
  ```

  Update `_COLUMNS`, inserts, selects, version/history rows and tombstone rows
  so labels are versioned and preserved on delete. An optional GIN index on
  `labels` can be added if filtering warrants it; small registries can filter
  in Python.
- Store methods accept/persist labels on create/update; `set_enabled` leaves
  labels unchanged; delete tombstone retains labels. YAML seed records carry
  labels from the source documents.
- Label rules (documented once in validation and reused offline):
  - map of string key → string value, not nested/list/null;
  - key regex: optional DNS-like prefix + `/` plus name segment, or simple
    `^[a-z0-9][a-z0-9._/-]{0,62}$` with no empty segment/trailing slash; keep
    the exact chosen rule in tests and docs;
  - value: empty string allowed only if existence semantics are supported, or
    require `^[A-Za-z0-9][A-Za-z0-9._-]{0,62}$` (decide and enforce
    consistently); cap label count (e.g. 64) and key/value length;
  - reserved `brass.io/` prefix documented for system/bundle labels (future
    auto-labeling); users may set it but docs reserve conventions;
  - reject invalid labels with the shared `validation_failed` envelope
    (field path + safe message only).
- Parsing: extract top-level `labels` from YAML/API record documents **before**
  kind-specific Pydantic validation, then pass only the remaining payload to
  the kind model. This avoids `WorkflowCard` `extra="forbid"` rejecting labels
  and prevents models from silently dropping them. Keep labels out of stored
  `spec` (common envelope only) and out of `record_spec_payload()`.
- Update shared validation seam:
  `parse_write_payload`/`validate_payload_local` return/store labels alongside
  spec/enabled; `ValidatedDocument` carries labels; `_unwrap_record_document`
  preserves labels on wrapped record documents; `brassctl apply` sends labels
  in the top-level request body.
- Write semantics:
  - create defaults labels to `{}`;
  - `PUT` without `labels` preserves existing labels (metadata is not wiped by
    a spec-only edit); explicit `"labels": {}` clears; `"labels": null` is
    rejected or treated as clear (choose one and test);
  - `changed` labels do not affect runtime behavior, so label-only changes are
    versioned/audited but need not trigger a registry reload; spec+label writes
    and all other lifecycle writes keep the existing reload behavior.

## Selectors and read API

- Add repeated query parameter `label=<key>=<value>` to entity list routes
  (`/api/agents`, `/api/workflows`, `/api/mcp`, `/api/skills`, `/api/scripts`,
  `/api/sandbox-profiles`, `/api/prompts`, `/api/model-aliases`) and
  `/api/registries/{kind}`.
- v1 selector semantics: repeated `key=value` terms are ANDed; matching uses
  exact key/value equality. Add optional bare `key` (exists) and `key!=value`
  only if it does not complicate parsing; reject malformed terms with `422`.
  Never interpret selector input as SQL or code.
- Filter after the existing `enabled` filter, preserve deterministic id order,
  include labels in every record view and list item; document that labels are
  not secret and must not hold credentials (read views expose them below admin
  too).
- Add a single-record label mutation endpoint with admin role:
  - `PATCH /api/{path}/{id}/labels` body
    `{"set": {"env": "dev"}, "remove": ["old"]}` (partial merge; empty lists
    allowed; unknown removal key is a no-op or 422 — choose and test).
  - Return the updated record view, increment version, write history, set
    `updated_by`/`source="api"`, audit, and skip runtime reload for label-only
    changes. Keep `PUT` full-record label semantics above.
- `brassctl`:
  - `list -l key=value -l env=dev` (repeatable; wire into list client);
  - show labels in table output (compact `k=v,...` column optional; JSON always
    includes `labels`) and in `get`/`get --output json`;
  - `label <id> -l key=value` sets, `unlabel <id> key...` removes (or one
    `label` subcommand with repeated `-l` and `--remove`), using the label
    endpoint; keep offline validate/apply label-aware.

## Bulk operations

Per-kind bulk actions on entity routes, with explicit route roles so RBAC stays
enforced by `AdminRouter`:

| Method | Path | Role | Action |
|---|---|---|---|
| `POST` | `/api/{path}/bulk/enable` | operator | Enable matched records |
| `POST` | `/api/{path}/bulk/disable` | operator | Disable matched records |
| `POST` | `/api/{path}/bulk/delete` | admin | Delete matched records |
| `POST` | `/api/{path}/bulk/labels` | admin | Set/remove labels on matched records |

Request shape (sketch):

```json
{
  "selector": ["brass.io/flow=bug_fix", "env=dev"],
  "dry_run": true,
  "plan_digest": "sha256:...",
  "labels": {"set": {"owner": "platform"}, "remove": ["old"]}
}
```

- `dry_run` defaults to `true`; a dry run returns matched records, action, count
  and a canonical SHA-256 `plan_digest` over kind/action/selector/matched
  ids+versions+enabled state, without mutating. Execution requires
  `"dry_run": false` plus the `plan_digest` from a preview; the server
  recomputes the match/digest under `write_lock()` and returns `409 plan_changed`
  if anything differs.
- Refuse execution on an empty selector or zero matches (`422`/`409`); include
  matched count/ids and warnings in the response. Add a safety cap with an
  explicit opt-in if needed later; start with explicit digest confirmation.
- Dry-run warnings should use the dependency graph (from the teardown plan) to
  flag records referenced by enabled workflows or other records, so users know
  why a disable/delete would fail validation or break references. Validation
  remains authoritative at execution: for example bulk-disabling all agents of
  a flow while its workflow is enabled fails closed with `validation_failed` —
  use `workflows disable --cascade` for flow-wide disable instead.
- Bulk label edits validate label rules and match semantics, version/audit each
  changed record and skip reload (labels do not affect runtime).
- Bulk enable/disable/delete use the atomic batch store primitive from
  [`workflow-dependency-teardown.md`](workflow-dependency-teardown.md) (or add
  it here if this plan lands first): build final candidate record set, run
  `validate_candidate_records`, persist all changes in one transaction with
  version/history/tombstones and actor attribution, reload once, inspect
  `last_error`, and follow the existing `persisted`/`applied` reload-failure
  contract.
- Audit one summary `admin_action` per bulk request with kind, action, safe
  selector terms, matched count and (capped) affected ids; per-record history
  retains actor/source. Label PATCH audits resource `kind:id`; no secrets or
  arbitrary payloads in audit details.

### CLI bulk surface

- `brassctl agents list -l brass.io/flow=bug_fix`
- `brassctl agents disable -l brass.io/flow=bug_fix --dry-run`
- `brassctl agents disable -l brass.io/flow=bug_fix --yes`
- `brassctl agents delete -l brass.io/flow=bug_fix --dry-run`
- `brassctl agents delete -l brass.io/flow=bug_fix --yes`
- `brassctl agents label -l brass.io/flow=bug_fix -l owner=platform --dry-run`
  (or per-id `label`/`unlabel` commands) with the same dry-run/digest/
  confirmation flow.
- `--yes` is required for non-interactive execution; interactive mode prompts
  with the matched count and id list. `--output json` returns preview/result
  payloads and preserves error envelope fields/exit codes.
- Keep bulk operations per kind in v1; document `workflows --cascade` as the
  cross-kind, reference-safe alternative and labels as the ad-hoc grouping
  mechanism.

## Milestones

### M1 — Label model, schema migration and parsing

- Add labels to `RegistryRecord`, store schema/columns/version history/seed,
  view model, payload parsing/extraction and shared validation.
- Add additive PostgreSQL migration (schema version 4), fake-store updates and
  tests for label validation, versioning/tombstones, seed round-trip and
  Pydantic extra-field interaction (including `WorkflowCard`).

### M2 — CRUD/label API and CLI support

- Implement label PATCH route and update create/update/enable/disable/delete
  contracts to preserve/return labels; audit and skip reload for label-only
  changes.
- Update `brassctl validate/apply/get/list/output` for labels; add
  label/unlabel commands and tests.

### M3 — List selectors

- Add repeated `label=` query filtering to per-kind list endpoints
  (combined with `enabled`), CLI `-l`, filtered table/JSON output and API/CLI
  tests for AND semantics, encoding, malformed selectors and deterministic
  ordering.

### M4 — Bulk operations

- Add per-kind bulk enable/disable/delete/label routes with roles, dry-run,
  plan digest, dependency warnings, empty-selection guards, batch store reuse,
  reload/error contract and audit.
- Add CLI bulk flags (`-l`, `--dry-run`, `--yes`) and tests for RBAC, digest
  mismatch, validation failures, atomic rollback, reload failure flags, label
  bulk edits and output/exit codes.

### M5 — Docs and verification

- Update [`../build-deploy.md`](../build-deploy.md),
  [`../brassctl.md`](../brassctl.md), [`../brassctl-skill.md`](../brassctl-skill.md)
  and [`../specs/admin-control-plane.md`](../specs/admin-control-plane.md) with
  label syntax, selector examples, bulk safety rules and refs to both plans.
- Regenerate wiki index, append log entry, run `uv run pytest -q && uv run ruff
  check . && uv run mypy app` and wiki lint.

## Acceptance — definition of done

- [x] Named registry records support validated optional top-level labels,
      persisted/versioned with the common record envelope and preserved by
      enables/disables/tombstones and spec-only updates.
- [x] Label selectors filter lists (equality AND semantics with `enabled`
      filters), are exposed through Admin API and `brassctl list -l`, and labels
      appear in record/list output and offline validation/apply.
- [x] Admins can set/remove labels on one record via a versioned/audited label
      endpoint; `brassctl` exposes label editing.
- [x] Per-kind bulk enable/disable/delete/label operations require explicit
      dry-run + digest confirmation, enforce roles (operator for
      enable/disable, admin for delete/labels), fail closed on validation
      errors, apply atomically with one reload, preserve reload-failure flags,
      and audit the actor/selector/affected ids.
- [x] Labels do not affect runtime routing/authz or ownership; shared-reference
      safety remains with workflow dependency teardown; no secrets in labels.
- [x] Tests, ruff, mypy, wiki index/lint and docs are green.
