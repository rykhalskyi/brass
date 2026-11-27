# Wiki Schema

Full conventions for this project wiki. Keep `AGENTS.md` short; read this on demand.

## Location

`<project-root>/wiki/`

```
wiki/
├── AGENTS.md      # short, always-loaded summary
├── SCHEMA.md      # this file
├── index.md       # generated — never edit by hand
├── log.md         # append-only activity log
├── decisions.md   # append-only decision record (ADR-lite)
└── pages/
    ├── project-overview.md
    ├── build-deploy.md
    ├── debugging.md          (optional)
    ├── epics/                (optional)
    ├── tickets/              (default per work item)
    ├── specs/                (large/ambiguous epics only)
    ├── plans/                (large/ambiguous epics only)
    └── research/             (investigations, analysis)
```

Helper: `scripts/wiki.mjs` (run via `npm run wiki <cmd>`).

## Token discipline

1. Git is the history — no `## Updates` sections, no dates in index entries.
2. One page per work item (`tickets/`) with `## Spec`, `## Plan`, `## Outcome`.
   Separate `specs/` + `plans/` only for large epics.
3. Decisions are one-liners in `decisions.md`, referenced as `D-nn`.
4. Minimal frontmatter: `created`, `type`, `status`, `summary`. No `tags`/`related`.
5. Never hand-edit `index.md`; regenerate it.
6. `AGENTS.md` stays short; detail lives here.
7. Batch writes at the end of a session.

## Frontmatter

```yaml
---
created: YYYY-MM-DD
type: overview | build-deploy | epic | ticket | spec | plan | research
status: proposed | in-progress | implemented | superseded
summary: One-line description used to build index.md
---
```

`created` never changes. `summary` is required on new pages.

## Links (relative markdown, never wikilinks)

| From | To | Link |
|---|---|---|
| `wiki/index.md` | any page | `pages/<folder>/<slug>.md` |
| `pages/<sub>/x.md` | `pages/<other>/y.md` | `../<other>/y.md` |
| `pages/<sub>/x.md` | `pages/root-page.md` | `../root-page.md` |
| `pages/root-page.md` | `pages/<folder>/y.md` | `<folder>/y.md` |
| any page | repo docs | `../../docs/<file>.md` |

## Slugs

- Tickets: `<ticket-id>-<brief>` (e.g. `ticket-1-core-orchestration`).
- Specs/plans share one `<feature-slug>`.
- Research: lowercase hyphenated topic.

## Operations

- `npm run wiki index` — regenerate `index.md`.
- `npm run wiki log <action> "<description>"` — append to `log.md`.
- `npm run wiki decision "<decision> — because <reason>"` — append `D-nn`.
- `npm run wiki lint` — check frontmatter, dangling links, index coverage.

## Workflow

- **Ticket**: create `pages/tickets/<slug>.md` with Spec/Plan/Outcome; flip
  `status` to `implemented`; regenerate index; log.
- **Spec/Plan** (large epics only): `pages/specs|plans/<slug>.md`, cross-link.
- **Research**: `pages/research/<slug>.md` — context, findings, conclusions,
  recommended actions.
- **Update**: edit in place; no Updates section; regenerate index if summary changed.
