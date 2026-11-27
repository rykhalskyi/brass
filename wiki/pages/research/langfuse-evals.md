---
created: 2026-11-27
type: research
status: proposed
summary: How to use Langfuse evaluations to test Brass Section agents — trace evals, dataset experiments, metrics per agent aspect.
---

# Testing Agents with Langfuse Evals

Langfuse doubles as the tracer (§3.5, §12) and the evaluation store. Because every
request already produces a trace (routing → agent → LLM → tools → retrieval), evals
can score that trace directly. Two modes for two jobs:

## 1. Online (trace) evals — continuous quality

Scores attached to live traces by **LLM-as-a-judge** or **custom code** evaluators,
optionally filtered by trace name / tags / metadata (e.g. only
`agent_id = infrastructure_expert`).

- **LLM-as-a-judge** — judge prompt + model scores a trace. For subjective quality
  (groundedness, helpfulness, instruction-following).
- **Code evaluator** — deterministic check on trace fields. For exact assertions
  (right agent? right tool called? citation present?).
- **Human annotation** — sample traces into queues to label and calibrate judges.

## 2. Offline (dataset) evals — regression before changes

Create a **Dataset**, run the orchestrator over it as an **experiment**, score each
run. Compare across **prompt versions** (Langfuse labels), **models** (LiteLLM
aliases), or **routing thresholds**.

```
dataset item = { input: "why are my pods crashlooping?",
                 expected_output: { agent: infrastructure_expert,
                                    tools: [describe_pod] } }
```

## What to evaluate

| Aspect | Eval type | Signal |
| --- | --- | --- |
| Routing accuracy | code (or judge) | `picked_agent == expected_agent` |
| Tool selection | code | expected tools ⊆ `trace.tool_calls`, no disallowed tools |
| Tool-arg validity | code | args match schema / expected values |
| Answer groundedness | LLM-judge | claims supported by retrieved chunks/citations |
| Task completion | LLM-judge | rubric vs. the request |
| Citation accuracy | code or judge | cited sources exist in RAG results |
| Prompt/version regression | dataset experiment | score delta vs. baseline label |
| Cost / latency | numeric score | tokens & ms per trace, SLO tracking |
| Stickiness behavior | code | agent unchanged on follow-ups, switches on drift |

Rule of thumb: **code evals for orchestration mechanics** (routing, tools,
citations); **LLM-judges for answer quality**; **datasets for regression**.

## Pipeline

```mermaid
flowchart LR
    INSTR["Instrument traces<br/>agent_id, route.confidence,<br/>prompt.version, tool_calls, citations"]
    INSTR --> ONLINE["Online evals<br/>code + LLM-judge<br/>on sampled live traces"]
    INSTR --> DS["Dataset of cases<br/>input + expected agent/tools"]
    DS --> EXP["Experiment run<br/>orchestrator over dataset"]
    EXP --> SCORE["Scores per run"]
    SCORE --> CMP{"Compare vs baseline<br/>/ other prompt label"}
    CMP -->|regression| FAIL["Fail CI gate"]
    CMP -->|improved| PROMOTE["Promote label to production"]
```

## Workflow

1. **Instrument first** — put what evals need on the trace as metadata/tags:
   `agent_id`, `route.confidence`, `prompt.version`, `tool_calls`, `citations`,
   `conversation_id`, `user_id`. Without this, judges/code evals can't see it.
2. **Prefer code evals where deterministic** — cheaper and stable; reserve judges
   for fuzzy quality.
3. **Seed a small dataset** (~20–50 cases: each agent + ambiguous + out-of-scope)
   and grow it from failures.
4. **Run experiments** on any prompt label / model alias / routing-knob change.
5. **Gate CI** — fail the build if `routing_accuracy` or `groundedness` drops below
   the baseline.
6. **Sample online evals** (~5–10% of traces) to watch production drift.

Sketch (SDK v3-ish; names vary by version):

```python
from langfuse import observe, get_client
lf = get_client()

@observe()
def run_agent(request, user):
    route = router.route(request)
    lf.update_current_span(metadata={"agent_id": route.agent,
                                     "confidence": route.confidence})
    ...  # run agent, tool calls, retrieval
    return result

for item in lf.get_dataset("routing-cases").items:
    with item.observe() as trace:
        r = run_agent(item.input, user=item.input.get("user"))
        lf.score(trace_id=trace.id, name="routing_accuracy",
                 value=int(r.agent == item.expected_output["agent"]))
        lf.score(trace_id=trace.id, name="has_citation",
                 value=int(bool(r.citations)))
```

## Caveats

- **Judges cost money and drift** — calibrate against human labels, keep rubrics
  tight, pin the judge model/version.
- **Don't judge what you can assert** — routing/tool/citation checks are exact.
- **Traces hold internal detail** — operator-only; never surface to users (§12).
- **Self-hosted Langfuse** — LLM-as-judge needs a connected model; code evaluators
  depend on the instance version.
- **Sample** online evals to control cost; run the full dataset only in CI.

See also: [`../architecture-diagrams.md`](../architecture-diagrams.md) (interaction
trace path) and [`../../../docs/brass-section.md`](../../../docs/brass-section.md)
§3.5 / §7 / §12.
