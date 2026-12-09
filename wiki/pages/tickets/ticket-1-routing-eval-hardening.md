---
created: 2026-12-09
type: ticket
status: proposed
summary: Follow-ups from the 2026-12-09 Phase-A routing eval — enrich card activation and grow the eval set, then re-assess Phase B; deferred until Brass runs end to end.
---

# Ticket 1 — Routing eval hardening (post Phase-A)

## Spec

The Phase-A routing eval ran on 2026-12-09 against the live `embedding-default`
alias and scored **23/26 (88%)**, tier0=15 / tier1=11 (baseline 19/26 Tier-0).
`SIM_THRESHOLD=0.35` is optimal; raising it trades errors rather than fixing them
(0.40→81%, 0.45→73%). The three residual misses are card-activation overlap, not
thresholdable:

- general → infra: `summarize this article for me` (0.40),
  `translate hello into Spanish` (0.36)
- infra → general: `how do I scale my service under load` (0.40)

Root cause is the bland `general_assistant` activation (no keywords) losing cosine
contests to the rich `infrastructure_expert` card — a representation problem, not
a router-mechanism problem. Conclusion: **do not build Phase B yet** (no separable
boundary, near-binary choice). The work below is deferred until the system answers
end to end; captured so it is not lost.

References: [hybrid sticky routing](../plans/hybrid-sticky-routing.md),
[Phase 1 plan](../plans/phase-1-core-orchestration.md),
[architecture](../architecture.md) §8; decisions D-19..D-22.

Non-goals: build Phase B, tune `SIM_THRESHOLD` further, touch the router mechanism.

## Plan

1. **Enrich `general_assistant` activation.** Add intent examples/keywords
   (summarize, translate, explain, write, plan, recommend, brainstorm) so generic
   prompts win their own cosine contests. One-file change
   (`config/agents/general_assistant.yaml`).
2. **Reconcile the ambiguous labels.** The three "ambiguous" cases are all labelled
   `infrastructure_expert`, but `database is slow` / `scale under load` are arguably
   general. Decide: accept either agent, or re-label — otherwise we tune to a
   questionable target.
3. **Grow the eval set** to ~50+ cases with a held-out split (26 cases ≈ 3.8%/case is
   too coarse and invites overfitting card text to the eval). Keep confusable pairs
   and keyword-less phrasings.
4. **Re-run and record** (`scripts/routing_eval.py`), logging accuracy + threshold in
   [`../../log.md`](../../log.md). Target: ≥ 96% on the enlarged set with no
   threshold sweep.
5. **Decide Phase B** only if steps 1–4 plateau below target with genuinely
   confusable specialists: add the Kev/Laya classifier (Tier 2, D-19) first;
   pgvector only when the agent corpus grows; drift/hysteresis/TTL only when real
   multi-turn usage shows flapping (D-20, D-22).

Acceptance: enlarged eval recorded; card and label decisions documented; Phase B
go/no-go recorded as a decision.

## Outcome

Pending — revisit once Brass is alive end to end (Open WebUI → Brass → agent,
streaming, traced). Not a blocker for M8/M9.
