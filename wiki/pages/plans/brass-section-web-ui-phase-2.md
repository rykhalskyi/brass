---
created: 2026-12-27
type: plan
status: implemented
summary: Phase 2 of the Brass Section Web UI — rich Config Console with workflow DAG, version history and rollback, dependency views, Markdown editors and agent resource insights.
---

# Brass Section Web UI Phase 2 — Rich Config Console

Parent plan: [`brass-section-web-ui.md`](brass-section-web-ui.md).

## Goal

Finish the Phase 2 Config Console features without adding new Brass API surface:
use the existing history, validation, registry read and write endpoints.

## Plan

- [x] **Workflow DAG visualizer.** Add a read-only SVG graph component for
  workflow payloads (agent, branch, parallel, approval, transform and script nodes
  with edge conditions), rendered live above the structured node/edge forms.
- [x] **Versions tab and rollback.** Fetch `GET /api/<kind>/{id}/history` for
  persisted non-fixed records, show version metadata and YAML preview, and allow
  admins to restore a previous non-deleted version through the existing PUT write
  path (using the standard validation/apply flow).
- [x] **Used by tab and delete impact.** Load referrers through
  `DependenciesService`, show clickable dependency links in a Used by tab, and
  surface the same referrer warning in the typed delete confirmation dialog.
- [x] **Markdown editor/preview with runtime caps.** Add a Markdown/code editor
  with preview toggle and live character count to Skills, Prompts and Scripts;
  show the 4000-character runtime cap for Skill bodies (`_MAX_SKILL_CHARS`).
- [x] **Agent resource chips and routing metadata.** Render a panel on agent
  records with clickable resolved links for prompt, model alias, MCP servers,
  skills and sandbox profile, plus routable state, priority, keywords, intent
  categories and activation description.
- [x] **Verification.** Angular production build and unit/spec coverage for the
  new pure helpers.

## Outcome

Implemented in `web/src/app/config/` (`workflow-dag.component.ts`,
`agent-overview.component.ts`, `markdown-editor.component.ts`, `markdown.ts`) and
`config-detail.page`. Restores go through the existing validated PUT path and
create a new version, preserving history. `ng build` and `ng test --watch=false`
pass (12 tests).
