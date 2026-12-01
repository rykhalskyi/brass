---
created: 2026-11-27
type: research
status: proposed
summary: Serverless container agents — Harbor + Knative/OpenFaaS on a Cilium cluster, sandboxing, gotchas, and the recommended phased plan.
---

# Serverless Container Agents

How to run `kind: container` agents as serverless workloads with **Harbor** (images),
**Knative Serving** or **OpenFaaS** (runtime), and **Cilium** (CNI + security +
observability) — plus the recommended plan.

Serverless only replaces *how a container agent is executed and scaled*. Routing,
registries, prompts, state and orchestration stay in Brass — the card just points at an
`endpoint`.

## Reference architecture

```mermaid
flowchart LR
    subgraph CLUSTER["Kubernetes (Cilium CNI)"]
        BRASS["Brass orchestrator"] -->|"HTTP /run (cluster-local)"| KSVC["Knative Service<br/>container agent"]
        BRASS --> LITE["LiteLLM"]
        KSVC --> LITE
        KSVC --> RAG["RAG API"]
        KSVC --> MCP["MCP servers"]
        CNP["CiliumNetworkPolicy<br/>default-deny egress"] -. enforces .-> KSVC
        HUB["Hubble<br/>flows · cold starts"] -. observes .-> KSVC
    end
    HARBOR["Harbor<br/>scan · sign · immutable"] -->|"image pull by kubelet"| KSVC
    KOURIER["Kourier ingress<br/>(or cluster-local only)"] -.-> KSVC
```

## Harbor — image store

Full OCI registry; use its security features as the supply-chain gate:

- **Trivy scanning** on push, **cosign/Notation signing**, **immutable tags**.
- **Projects per trust tier**, RBAC, **robot accounts** for pull secrets.
- Replication, proxy cache, retention.
- Image pulls are done by the **kubelet/node**, so agent pods need **no Harbor egress**.

## Runtime — Knative vs OpenFaaS

| | Knative Serving | OpenFaaS |
| --- | --- | --- |
| Model | HTTP service (container listens) | Function (watchdog wraps handler) |
| Scale-to-zero | Yes (`min-scale`/`max-scale`) | Yes (`com.openfaas.scale.min: "0"` + Prometheus/idler) |
| Versioning / canary | **Revisions + traffic split %** | limited |
| Streaming (SSE) | good (Kourier/Istio, chunked) | only **of-watchdog `http` mode** (classic buffers) |
| Ops weight | heavier (CRDs + networking layer) | lighter, self-contained |
| Sweet spot | canary/rollouts, many agents | simple functions, homelab |

**Differentiator for Brass:** Knative **revisions + percentage traffic split** pairs
directly with self-tuning / agent-version promotion (canary 5% → measure → promote).

### Decision matrix

| Situation | Choose |
| --- | --- |
| MVP, few agents | **plain Deployment** (no serverless) |
| Many agents, canary needed, already on k8s | **Knative Serving + Kourier** |
| Simplest homelab, async functions | **OpenFaaS** |
| GPU / local model / very long jobs | **plain Deployment**, not serverless |

## Cilium — CNI, security, observability

- **Is:** CNI, L3/L4 + L7 CiliumNetworkPolicy, Gateway API, eBPF kube-proxy, mTLS,
  Hubble.
- **Isn't:** Knative's ingress. Pair Cilium with **Kourier** (simplest); avoid stacking
  Istio unless necessary; treat Knative `net-gateway-api` + Cilium Gateway as
  experimental.
- **Brass→agent calls need no external ingress.** Mark Knative services
  `networking.knative.dev/visibility: cluster-local` and call
  `http://agent.agents.svc.cluster.local`.

### Agent sandbox (the real win)

Default-deny egress; allow only DNS + shared LiteLLM (+ its registered RAG/MCP):

```yaml
apiVersion: cilium.io/v2
kind: CiliumNetworkPolicy
metadata:
  name: agent-sandbox
  namespace: agents
spec:
  endpointSelector:
    matchLabels: { app.kubernetes.io/part-of: brass-agent }
  ingress:
    - fromEndpoints:
        - matchLabels: { app.kubernetes.io/name: brass }
      toPorts:
        - ports: [{ port: "8080", protocol: TCP }]
  egress:
    - toEndpoints:
        - matchLabels: { k8s:io.kubernetes.pod.namespace: kube-system, k8s-app: kube-dns }
      toPorts:
        - ports: [{ port: "53", protocol: UDP }]
    - toEndpoints:
        - matchLabels: { app.kubernetes.io/name: litellm }
      toPorts:
        - ports: [{ port: "4000", protocol: TCP }]
    # + explicit allows for RAG API / MCP servers
```

Add an explicit **default-deny egress** for the `agents` namespace (policies only bind
where selected). Use L7 rules to pin method/path if needed.

## Agent HTTP contract

A container agent is a **thin stateless HTTP adapter**:

```
POST /run   { AgentContext }  →  { AgentResult }  (or SSE stream)
GET  /health
```

- **Stateless** — no conversation state in the pod (state lives in Brass).
- **Model-free** — call **LiteLLM**; never load a model in the function.
- **Streaming** — emit SSE; verify the gateway preserves chunked responses.
- Semantically the same `Agent` contract (`run`/`astream`), just over HTTP.

## Operational gotchas

- **Cold start** — image pull + boot on first request; keep images small/distroless,
  use Harbor proxy cache, **`min-scale: 1`** for latency-critical agents.
- **Timeouts** — agent tasks run 30–120s; configure Knative revision timeout /
  OpenFaaS read timeout (defaults are too short).
- **Streaming + autoscaling** — long SSE keeps requests open; tune concurrency/timeouts;
  OpenFaaS needs of-watchdog `http` mode.
- **Concurrency** — agents are IO-bound (LLM calls); high `containerConcurrency` is fine,
  set it deliberately.
- **No GPU/stateful work** in serverless; keep that on LiteLLM or a Deployment.
- **Complexity** — Knative adds CRDs + networking; don't adopt before it's justified.

## Best plan (phased)

1. **Phase 0 — MVP, no serverless.** `generic` agents + plain Deployments for any
   `container` agents. Harbor for images (scan/sign/immutable). Cilium default-deny
   sandbox for agent namespaces.
2. **Phase 1 — hardening.** Full Harbor policy (robot pull accounts, retention,
   replication), Hubble dashboards, cluster-local service endpoints.
3. **Phase 2 — adopt Knative + Kourier.** Move `container` agents to Knative Services;
   set `min-scale` per criticality, tune timeouts, validate SSE end-to-end.
4. **Phase 3 — canary & promotion.** Use Knative revisions + traffic split to canary new
   agent/skill versions, gated by Langfuse evals (see
   [`self-tuning-skills.md`](self-tuning-skills.md)).
5. **Phase 4 — optional.** OpenFaaS for simple functions, or Knative `net-gateway-api`
   with Cilium Gateway, only if a real need appears.

**Rule:** serverless is an optimization layer, never the MVP foundation. Keep agents
stateless, model-free, streaming-capable, sandboxed by Cilium, and imaged via Harbor.

See also: [`agent-registration.md`](agent-registration.md),
[`../architecture-diagrams.md`](../architecture-diagrams.md),
[`../../../docs/brass-section.md`](../../../docs/brass-section.md) §6.2, §11, §13.
