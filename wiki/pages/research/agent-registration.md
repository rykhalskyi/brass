---
created: 2026-11-27
type: research
status: proposed
summary: How agents are added — manifest-first cards applied through one validated registry, with CLI/API/UI as surfaces and an MVP→UI roadmap.
---

# Agent Registration (Adding Agents)

**Manifests are the source of truth; the CLI, API and UI are just surfaces over the
same registry.** Adding an agent is an *apply a validated card* operation — never
"upload code into the running process" (see §14).

> Admin/management sequencing and auth live in
> [`../specs/admin-control-plane.md`](../specs/admin-control-plane.md)
> (authn/authz → Admin API → brassctl → Web UI). "MVP" below means the first
> surface in that track, not platform Phase 1.

## What "adding" means depends on the kind

| Kind | What you actually add | Deploy needed? |
| --- | --- | --- |
| `generic` | A YAML card referencing existing prompt/model/MCP/RAG/skills | No — apply and enable |
| `python` | Code shipped in the image (or plugin dir) + card with `entrypoint` | Yes — build/redeploy (or plugin reload) |
| `container` | Deploy the agent container separately, then apply a card with `endpoint` | Deploy container, then register |

Only `generic` agents are pure data. Code/container agents add an out-of-band deploy
step before registration.

## Apply pipeline (identical for every surface)

```mermaid
flowchart LR
    MF["agent.yaml"] --> VAL["schema validate"]
    VAL --> REF["resolve references<br/>prompt · model · mcp · rag · skills"]
    REF --> TRUST["assign trust + policy"]
    TRUST --> DRY["dry-run / health check"]
    DRY --> EN["enable"]
    EN --> EMB["embed card → pgvector"]
    EMB --> AUD["audit log"]
```

1. **Schema validate** — required fields, allowed `kind`.
2. **Resolve references** — Langfuse prompt, LiteLLM alias, MCP server, RAG
   collection and each skill must exist and be enabled.
3. **Trust + policy** — owner and trust tier (user-built code/container = untrusted).
4. **Dry-run** — `container`: ping `/health`; `python`: import/instantiate;
   `generic`: validate template compiles.
5. **Enable** → active.
6. **Embed** the card for routing (no code change needed).
7. **Audit** who applied what, when.

## Surfaces

```mermaid
flowchart TD
    UI["Admin UI (later)"] --> API
    CLI["brassctl"] --> API
    CI["CI / scripts"] --> API
    API["Admin API<br/>validated, authoritative"] --> REG["Agent Registry"]
    GIT["git push config/agents"] --> WATCH["file watcher"] --> REG
    REG --> EMB["router embeds card"]
```

| Surface | Role | When |
| --- | --- | --- |
| **GitOps manifests + watcher** | declarative source of truth | MVP |
| **`brassctl` CLI** | operator UX; offline validate + remote apply | MVP |
| **Admin API** | authoritative write path; automation/UI backend | MVP |
| **Admin UI** | forms over the API (validated records only) | later (§14) |
| **Kubernetes CRD + operator** | k8s-native reconcile | optional |

## Example card

```yaml
id: infrastructure_expert
kind: generic
name: Infrastructure Expert
description: Kubernetes, Docker, networking, Linux, deployments.
activation: { keywords: [kubernetes, docker], intent_categories: [infra], priority: 80 }
prompt:  { provider: langfuse, name: infrastructure-expert, label: production }
model:   { provider: litellm, name: local-reasoning }
resources: { mcp: [kubernetes], rag: [infrastructure_docs], skills: [k8s-triage] }
execution: { max_iterations: 5, timeout_seconds: 120, allow_delegation: false }
trust: internal
```

## Security & rollout

- Only admins may apply/enable; RBAC on the Admin API.
- No secrets in YAML — references resolved at runtime.
- Code/container agents are **untrusted** until promoted: sandboxed, allowlisted,
  approval required.
- Versioned cards + `enabled` flag for canary/rollback (same discipline as skills).

## MVP → UI roadmap

1. File-based cards + startup loader + `brassctl agents validate/apply`.
2. Admin API for automation.
3. File watcher for GitOps reconcile.
4. Admin UI over the API.

The router needs zero changes to pick up a new agent — it reads the newly embedded card.

See also: [`brassctl-cli.md`](brassctl-cli.md),
[`../architecture-diagrams.md`](../architecture-diagrams.md),
[`../architecture.md`](../architecture.md) §3.2, §6.1, §14.
