---
created: 2026-11-27
type: research
status: implemented
summary: brassctl CLI design — thin client over the Admin API with an offline validate mode, command surface and GitOps relationship.
---

# brassctl (CLI)

A thin operator CLI over the Brass **Admin API**, so there is one authoritative write
path (the registry behind the API) and many surfaces (CLI, UI, CI, curl).

> Part of the ordered admin track — see
> [`../specs/admin-control-plane.md`](../specs/admin-control-plane.md)
> (authn/authz → Admin API → brassctl → Web UI). Implemented in
> [`../plans/brassctl.md`](../plans/brassctl.md) with usage examples in
> [`../brassctl.md`](../brassctl.md).

**Name:** `brassctl` (kubectl/argocd convention), shipped with `brass` as a short
alias/symlink.

## Two modes

| Mode | Command | Talks to server? | Purpose |
| --- | --- | --- | --- |
| Offline | `brassctl agents validate -f x.yaml` | No | schema + reference pre-flight for CI/pre-commit |
| Remote | `brassctl agents apply -f x.yaml` | Yes → API | authoritative validate, write, enable, embed, audit |

The CLI keeps a local schema copy for fast feedback, but the **API re-validates and is
the only thing that commits state**.

## Command surface

```
brassctl agents   validate|apply|list|get|enable|disable|delete
brassctl skills   validate|apply|list|enable|disable
brassctl registry list   # MCP / RAG / models / collections
brassctl eval     run|scores  # later: trigger dataset experiments
brassctl config   set-endpoint|login
```

## Apply sequence

```mermaid
sequenceDiagram
    autonumber
    participant Dev
    participant CLI as brassctl
    participant API as Admin API
    participant REG as Agent Registry

    Dev->>CLI: brassctl agents apply -f agent.yaml
    CLI->>CLI: offline schema validate
    CLI->>API: POST /api/agents
    API->>API: authoritative validate + resolve refs
    API->>REG: write + enable (versioned)
    REG-->>API: ok
    API->>API: embed card + audit log
    API-->>CLI: applied (v1)
    CLI-->>Dev: ✓ refs resolved, embedded
```

## Configuration

- `BRASS_API_URL` / `~/.config/brassctl/config`
- Auth token (the same admin credential the API enforces — see §11).
- `--output json|table`, sensible exit codes for CI.

## Relationship to GitOps

Not mutually exclusive:

- **CLI remote apply** — imperative, immediate (good for experiments/ops).
- **git push → file watcher** — declarative reconcile (good for the norm).
- **CLI offline validate** — used in CI *and* by developers before either path.

Both converge on the same registry; the router re-embeds the card either way.

## Why a CLI at all

- Best operator UX and clear errors (refs that don't resolve, bad `kind`).
- Offline `validate` for CI/pre-commit catches mistakes before they reach the API.
- Scriptable and local-homelab friendly; UI can come later over the same API.

See also: [`agent-registration.md`](agent-registration.md),
[`../architecture.md`](../architecture.md) §10, §14.
