# Brass Section — wiki

Project knowledge base. Full conventions: `SCHEMA.md`.

- **index.md** — generated catalog (never edit by hand; run `npm run wiki index`).
- **log.md** / **decisions.md** — append-only via `npm run wiki log` / `npm run wiki decision`.
- **pages/** — `project-overview`, `build-deploy`, and work items under
  `tickets/`, `specs/`, `plans/`, `research/`, `epics/`.
- Architecture source of truth: [`../docs/brass-section.md`](../docs/brass-section.md).

Rules: git is the history (no "Updates" sections); one page per work item;
decisions are one-liners referenced as `D-nn`; minimal frontmatter
(`created`, `type`, `status`, `summary`).
