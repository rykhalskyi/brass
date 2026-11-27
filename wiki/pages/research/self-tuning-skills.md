---
created: 2026-11-27
type: research
status: proposed
summary: Self-tuning skills — registry of versioned skills plus an offline evaluate-and-rewrite tuner loop gated by Langfuse evals.
---

# Self-Tuning Skills

A post-stability improvement: skills become a **registered, versioned resource**, and a
background **tuner** improves them from observed usage. Two loops that must not be
conflated.

## Runtime loop (per request)

1. Agent is selected and loads its **allowed skills** from the registry.
2. It picks the relevant skill (embedding match on description, or explicit).
3. Skill is injected — usually instructions/procedure (SKILL.md-style), sometimes
   code or a tool sequence; progressive disclosure, load only when needed.
4. Agent executes with the skill's procedure + its authorized tools.
5. Answer streams to the user; Langfuse records the trace and **scores**.

The agent does **not** tune anything here — it uses the current version.

## Tuning loop (offline)

`evaluate → mine failures → propose version → validate → promote/rollback`.

```mermaid
flowchart TD
    subgraph RT["Runtime loop (per request)"]
        A["Agent selected"] --> B["Load allowed skills<br/>from registry"]
        B --> C["Pick skill<br/>embedding / explicit"]
        C --> D["Inject procedure<br/>+ authorized tools"]
        D --> E["Execute → stream answer"]
        E --> F["Trace + scores<br/>to Langfuse"]
    end

    F --> G["Analyzer<br/>mine low-score / failing traces"]
    subgraph TL["Tuning loop (offline, not in request path)"]
        G --> H["Proposer<br/>rewrite skill v(n+1)"]
        H --> I["Validator<br/>dataset experiment + canary"]
        I --> J{"Better and safe?"}
        J -->|yes| K["Promote new version"]
        J -->|no| L["Keep / rollback"]
    end
    K --> B
```

## Who does what

| Role | Responsibility |
| --- | --- |
| Analyzer | Cluster failure modes from low-score traces ("missed tool", "no citation") |
| Proposer | Rewrite the skill (LLM reflection / GEPA / DSPy) into candidate v(n+1) |
| Validator | Dataset experiment vs. baseline + canary + cost/safety guardrails |
| Promoter | Flip the version label / registry pointer, or roll back |

A single "tuner agent" may do analyze→propose, but **promotion is a separate gate** —
the tuner must never deploy its own output blindly.

## Prior art

| Approach | What it contributes |
| --- | --- |
| Voyager (2023) | Skill library as code; grows and retrieves by embedding |
| Agent Workflow Memory | Induces reusable workflows from past trajectories |
| Anthropic Agent Skills | Curated, versioned `SKILL.md` with progressive disclosure |
| DSPy / MIPRO / COPRO | Compile programs against a metric |
| GEPA (2025) | Reflective prompt evolution; strong with few rollouts |
| Reflexion / Self-Refine | Self-critique from failures → rewrite |
| TextGrad | Natural-language "gradients" through prompts/code |
| Darwin Gödel Machine / AlphaEvolve | Self-modifying code (frontier, high-risk) |

## Fit with Brass Section

- The doc already treats skills as a resource (§3.2 "permitted skills", §3.3 "skill
  library"). Make **skill = registry card**, like agents:
  `id, version, description, activation, inputs/outputs, kind (prompt | code |
  tool-composition), owner, trust, metrics`. Agents reference allowed skills by id.
- **Langfuse evals are the fitness function** (see
  [`langfuse-evals.md`](langfuse-evals.md)); prompt version labels are
  the promotion substrate.
- Keep the tuner **offline/batch**; it writes candidates, never serves traffic.

## Guardrails

- Version everything; instant rollback (Langfuse labels / registry pointer).
- **Held-out test set** — never tune on the cases used to gate (no eval leakage).
- Online sampled evals for drift/regression.
- Reward-hacking checks: cost, latency, safety scores alongside quality.
- Sandbox code skills; tuning must never alter authorization, tool allowlists, or
  safety policies.
- Human approval for code / high-risk skill changes.
- Budget caps on optimizer rollouts.

## Phased adoption

1. **Prompt-level tuning only** — instruction skills optimized via GEPA/DSPy against
   Langfuse evals, auto-promote when baseline+canary improve (human-approved at first).
2. **Tool-composition skills** — tune ordering/choice of tools, still gated.
3. **Code skills (later)** — sandboxed, approval-required, separate trust tier.

## One-liner

The agent *consumes* skills; a separate evaluate-and-rewrite loop produces better
versions between rounds. "Learning" lives in the registry's version history, not in
mid-conversation adaptation.

See also: [`../architecture-diagrams.md`](../architecture-diagrams.md),
[`../../../docs/brass-section.md`](../../../docs/brass-section.md) §3.2–3.3.
