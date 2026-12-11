---
created: 2026-12-09
type: ticket
status: implemented
summary: Executed 2026-12-11 — enriched general activation and hardened Tier-0 keywords (whole-word scoring, specialist tie-break, collision cases), ambiguous prompts unscored, eval grown to 70 cases (67 scored, 15 holdout, 6 multi-turn); embeddings 61/67 (train 52/52, holdout 9/15), Tier-0 baseline 57/67. Holdout misses (semantic infra + vector-over-sticky flapping) are Phase B evidence.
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

Executed 2026-12-11 on branch `feat/ticket-1-routing-eval-hardening`.

- **Activation (step 1).** `general_assistant` now carries everyday-task keywords
  and intent categories.
- **Tier-0 keyword hardening (review follow-up).** Keyword scoring is now
  whole-word (optional plural) instead of substring, so `pod` no longer matches
  inside "podcast" and nested keywords are not double-counted (`write`/`rewrite`,
  `story`/`history`). On a keyword tie the specialist beats the priority fallback,
  because `priority` is the fallback rank, not keyword specificity
  (`app/orchestration/router.py`). Added `talosctl` to the infra keywords.
- **Labels (step 2).** The three ambiguous prompts are recorded but `unscored`
  (D-29): with two agents a permissive label cannot fail, so they only assert a
  registered agent is returned and no longer inflate accuracy.
- **Eval set (step 3).** 26 → 70 cases (67 scored); 15 `split: holdout`, six
  multi-turn stickiness/drift cases, six keyword-collision regressions.
- **Re-run (step 4).** Requires the live embedder (Tier 1): **61/67 (91%)**
  scored — **train 52/52 (100%)**, **holdout 9/15 (60%)**; tier0=53, tier1=14.
  - Tier-0-only baseline (`--no-embeddings`): **57/67 (85%)** — train 46/52,
    holdout 11/15. The headline number is manual, not CI-enforced; the unit test
    only validates case schema/refs. Record both when quoting accuracy.
  - All three original residuals are fixed; ambiguous prompts are unscored.
  - Holdout misses are semantic infra coverage (`evicted`, expired certificate,
    taints, Netflix) and two multi-turn cases where a Tier-1 vector hit overrides
    the sticky agent (flapping).

**Phase B go/no-go (D-30):** no pgvector yet (two cards). The holdout evidence
now argues for the **Kev/Laya classifier + hysteresis/drift gate (B2/B3)** before
further card tuning, but hold until Brass is confirmed live end to end (D-20).
The conversation/sticky flapping is the strongest Phase B trigger so far.
