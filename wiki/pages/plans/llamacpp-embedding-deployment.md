---
created: 2026-12-07
type: plan
status: in-progress
summary: Deploy a dedicated llama.cpp embedding server (bge-m3) and expose it through LiteLLM as embedding-default for Brass routing.
---

> **Implementation (2026-12-08):** the ready-to-apply manifests now live in the
> homelab repo at `infra/clusters/talos/apps/llamacpp/embed-{pvc,deployment,service}.yaml`
> (local-path PVC, node-three, bge-m3 `ggml-org/bge-m3-Q8_0-GGUF` @
> `9eba04c`, `--embeddings --pooling cls`), plus the `embedding-default` alias in
> `litellm/configmap.yaml`. The operational runbook (install, usage, verify) is
> the homelab wiki page `docs/wiki/pages/llamacpp-talos.md`.

# llama.cpp embedding endpoint (deployment plan)

Goal: a stable, authenticated-by-proxy OpenAI-compatible `POST /v1/embeddings`
reachable from Brass as the LiteLLM alias `embedding-default`, returning
**1024-dim** vectors (bge-m3), used by Tier-1 routing and drift detection.

This is a separate infra step and a prerequisite for
[hybrid sticky routing](hybrid-sticky-routing.md). It is deliberately independent
of the chat llama.cpp deployment. Recorded as D-17.

## Why a separate server

The existing `apps/llamacpp` Deployment runs **router mode** with
`--models-max 1`: one model resident at a time. Adding an embedding preset there
would make every embedding call evict the chat model (and vice versa), and
pooling is a per-process flag, so it cannot be shared with chat.

A dedicated 1-replica Deployment for the embedding model is small (bge-m3 Q8 is
~600 MB of weights) and isolates load and failure domains.

## Model choice

- **Primary:** `BAAI/bge-m3`, GGUF Q8_0 → **1024-dim**, **CLS pooling**, no query/
  document prefixes. Strong multilingual retrieval and good separation of
  short, similar descriptions. Pinned build: `ggml-org/bge-m3-Q8_0-GGUF` @
  `9eba04c5d75ba5a1595e45de734d36bef4e5cb98`, file `bge-m3-q8_0.gguf`
  (634,553,760 bytes).
- **Fallback:** `nomic-embed-text-v1.5` GGUF (official) → **768-dim**, mean
  pooling, requires `search_query:` / `search_document:` prefixes. Use only if
  bge-m3 GGUF provenance is unacceptable; it changes the pgvector dimension.

Verify pooling once the server is up: if bge-m3 vectors look degenerate (all
near-identical similarities), retry with `--pooling mean` and compare on a few
known pairs before committing.

## Changes in the homelab repo

Base directory: `~/Source/homelab/infra/clusters/talos/apps/llamacpp/`.

### 1. `embed-pvc.yaml`

```yaml
apiVersion: v1
kind: PersistentVolumeClaim
metadata:
  name: llamacpp-embed-models
  namespace: llamacpp
spec:
  storageClassName: local-path
  accessModes:
    - ReadWriteOnce
  resources:
    requests:
      storage: 2Gi
```

### 2. `embed-deployment.yaml`

Reuse the **same pinned llama.cpp image digest** as the chat deployment
(`apps/llamacpp/deployment.yaml`) and the same `curlimages/curl` digest for the
init container.

```yaml
# Dedicated embedding server (single model, not router mode).
#
# bge-m3 = 1024-dim, CLS pooling, no prefixes. Kept separate from the chat
# router because --models-max 1 would evict the chat model and --pooling is
# per-process. Runs on node-three with the other llama.cpp servers (least loaded,
# most RAM; node-one is near its CPU-request ceiling); the embedder is tiny
# (<=2 GiB), so CPU contention with the chat router is negligible.
apiVersion: apps/v1
kind: Deployment
metadata:
  name: llamacpp-embed
  namespace: llamacpp
  labels:
    app: llamacpp-embed
spec:
  replicas: 1
  strategy:
    type: Recreate
  selector:
    matchLabels:
      app: llamacpp-embed
  template:
    metadata:
      labels:
        app: llamacpp-embed
    spec:
      nodeSelector:
        kubernetes.io/hostname: node-three
      securityContext:
        seccompProfile:
          type: RuntimeDefault
      initContainers:
        - name: download-model
          image: curlimages/curl:8.16.0@sha256:463eaf6072688fe96ac64fa623fe73e1dbe25d8ad6c34404a669ad3ce1f104b6
          imagePullPolicy: IfNotPresent
          securityContext:
            runAsUser: 0
          command:
            - /bin/sh
            - -c
          args:
            - |
              set -eu
              fetch() {
                name="$1"
                url="$2"
                out="/models/$name"
                if [ -s "$out" ]; then
                  echo "model already present: $name"
                  return 0
                fi
                echo "downloading: $name"
                curl -fL --retry 5 --retry-delay 10 --connect-timeout 20 \
                  -o "$out.part" "$url"
                mv "$out.part" "$out"
              }
              # Pinned HF repo + commit (never `main`). File: 634553760 bytes,
              # lfs sha256 aa473d51f451a22f0fcf39ba3330c14bed38a385712b1113440f69df4047a173.
              fetch bge-m3-q8_0.gguf \
                "https://huggingface.co/ggml-org/bge-m3-Q8_0-GGUF/resolve/9eba04c5d75ba5a1595e45de734d36bef4e5cb98/bge-m3-q8_0.gguf"
          volumeMounts:
            - name: models
              mountPath: /models
          resources:
            requests:
              cpu: 100m
              memory: 128Mi
            limits:
              cpu: "1"
              memory: 512Mi
      containers:
        - name: llama-server
          image: ghcr.io/ggml-org/llama.cpp:server@sha256:10a38e6cc91760ab157f0a0a8546218d35f4a314432a70298abfa3d096829ad7
          imagePullPolicy: IfNotPresent
          args:
            - -m
            - /models/bge-m3-q8_0.gguf
            - --embeddings
            - --pooling
            - cls
            - -c
            - "2048"
            - --host
            - "0.0.0.0"
            - --port
            - "8080"
            - --no-webui
          ports:
            - name: http
              containerPort: 8080
          volumeMounts:
            - name: models
              mountPath: /models
              readOnly: true
          readinessProbe:
            httpGet:
              path: /health
              port: http
            initialDelaySeconds: 5
            periodSeconds: 10
          startupProbe:
            httpGet:
              path: /health
              port: http
            periodSeconds: 5
            failureThreshold: 60
          livenessProbe:
            httpGet:
              path: /health
              port: http
            initialDelaySeconds: 30
            periodSeconds: 30
          resources:
            requests:
              cpu: 500m
              memory: 1Gi
            limits:
              cpu: "2"
              memory: 2Gi
      volumes:
        - name: models
          persistentVolumeClaim:
            claimName: llamacpp-embed-models
```

### 3. `embed-service.yaml`

```yaml
# In-cluster OpenAI-compatible endpoint (LiteLLM is the only client):
#   http://llamacpp-embed.llamacpp.svc.cluster.local:8080/v1
apiVersion: v1
kind: Service
metadata:
  name: llamacpp-embed
  namespace: llamacpp
  labels:
    app: llamacpp-embed
spec:
  selector:
    app: llamacpp-embed
  ports:
    - name: http
      port: 8080
      targetPort: http
```

### 4. `kustomization.yaml`

Add the three resources:

```yaml
resources:
  - namespace.yaml
  - pvc.yaml
  - configmap.yaml
  - deployment.yaml
  - service.yaml
  - embed-pvc.yaml
  - embed-deployment.yaml
  - embed-service.yaml
```

### 5. LiteLLM alias

In `~/Source/homelab/infra/clusters/talos/apps/litellm/configmap.yaml`, add:

```yaml
      - model_name: embedding-default
        litellm_params:
          model: openai/bge-m3
          api_base: http://llamacpp-embed.llamacpp.svc.cluster.local:8080/v1
          api_key: dummy
          timeout: 60
```

Then bump `homelab/litellm-config-version` in
`apps/litellm/deployment.yaml` (currently `"7"` → `"8"`) so Flux rolls the pod
and LiteLLM reloads the ConfigMap.

### 6. Brass config

In the Brass deployment env / `apps/secrets/brass-secrets.sops.yaml`:

```
ROUTING_ENABLED=true
ROUTING_EMBEDDING_MODEL=embedding-default
ROUTING_EMBEDDING_DIM=1024
```

## Verification (once the cluster is back up)

```bash
kubectl -n llamacpp get pods -l app=llamacpp-embed
kubectl -n llamacpp port-forward svc/llamacpp-embed 8080:8080

# Direct: expect a 1024-length array.
curl -s localhost:8080/v1/embeddings \
  -H 'content-type: application/json' \
  -d '{"model":"bge-m3","input":["kubernetes cluster troubleshooting"]}' \
  | jq '.data[0].embedding | length'

# Through LiteLLM: expect the same.
curl -s http://litellm.litellm.svc.cluster.local:4000/v1/embeddings \
  -H 'Authorization: Bearer sk-litellm' \
  -d '{"model":"embedding-default","input":["kubernetes cluster troubleshooting"]}' \
  | jq '.data[0].embedding | length'
```

Sanity-check quality with a few pairs: two infra sentences should be closer than
an infra sentence and a cooking sentence (cosine similarity ≈ 1 − distance).

## Rollback

- Remove the three resources from `apps/llamacpp/kustomization.yaml` and revert
  the LiteLLM config + version bump; Flux prunes the Deployment/Service/PVC.
- Brass degrades to Tier-0 (rules + fallback) when `ROUTING_ENABLED=false` or the
  embedding alias is unreachable.

## Acceptance

- [ ] `llamacpp-embed` pod Ready; `/health` green.
- [ ] `/v1/embeddings` returns 1024-dim vectors directly and via LiteLLM
      `embedding-default`.
- [ ] bge-m3 pooling confirmed (CLS; revisit mean only if quality is poor).
- [ ] Chat llama.cpp and embeddings run concurrently without model eviction.
- [ ] Brass env has the three `ROUTING_*` settings.

The cluster is currently down, so verification is deferred until it is back.
