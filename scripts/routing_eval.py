"""Phase-A routing eval: label accuracy + per-tier + per-split mismatch report.

Runs the router over ``tests/eval/routing_cases.yaml``. By default it builds the
in-memory index against the live LiteLLM ``embedding-default`` alias (port-forward
the embedder in dev); pass ``--no-embeddings`` to evaluate Tier 0 only.

A case's ``expected`` may be a single agent id or a list (either answer accepted).
``split: holdout`` marks cases held back from card-text tuning; ``unscored: true``
records ambiguous cases that only assert a registered agent is returned (with two
agents a list cannot fail, so it must not inflate accuracy). Accuracy is over
scored cases only and is reported overall, per split, and per tier.

Accuracy requires the live embedder by default (Tier 1); ``--no-embeddings`` is
the Tier-0-only baseline and gives a different, lower number.

Usage:
    uv run python scripts/routing_eval.py
    uv run python scripts/routing_eval.py --no-embeddings
    uv run python scripts/routing_eval.py --threshold 0.4
"""

import argparse
import asyncio
from collections import Counter
from pathlib import Path

import yaml

from app.agents.registry import AgentRegistry
from app.config import get_settings
from app.orchestration.index import InMemoryIndex, index_registry
from app.orchestration.router import Router
from app.orchestration.workflows import WorkflowRegistry
from app.services.embeddings import Embeddings
from app.services.litellm import make_client

EVAL_DIR = Path(__file__).resolve().parent.parent / "tests" / "eval"
CASES_PATH = EVAL_DIR / "routing_cases.yaml"
WORKFLOW_CASES_PATH = EVAL_DIR / "workflow_cases.yaml"


def _messages(case: dict) -> list[dict[str, str]]:
    if "messages" in case:
        return case["messages"]
    return [{"role": "user", "content": case["prompt"]}]


def _expected(case: dict) -> list[str]:
    expected = case["expected"]
    return [expected] if isinstance(expected, str) else list(expected)


def _accuracy(correct: int, total: int) -> str:
    return f"{correct}/{total} ({correct / total:.0%})" if total else "0/0"


async def evaluate(use_embeddings: bool, threshold: float | None) -> int:
    settings = get_settings()
    if threshold is not None:
        settings.routing.sim_threshold = threshold

    registry = AgentRegistry.load(settings.agents_dir)
    workflows = WorkflowRegistry.load(settings.workflows_dir, agents=registry)
    client = None
    embeddings = None
    index = None

    if use_embeddings:
        client = make_client()
        embeddings = Embeddings(client, settings.routing)
        index = InMemoryIndex(embeddings)
        try:
            await index_registry(registry, embeddings, index, workflows=workflows)
            print(f"indexed {len(index)} card(s) via {settings.routing.embedding_model}")
        except Exception as exc:  # noqa: BLE001 - report and degrade
            print(f"embeddings unavailable ({exc}); evaluating Tier 0 only")
            embeddings, index = None, None

    router = Router(registry, embeddings, index, settings.routing, workflows=workflows)
    cases = yaml.safe_load(CASES_PATH.read_text()) or []
    if WORKFLOW_CASES_PATH.exists():
        cases.extend(yaml.safe_load(WORKFLOW_CASES_PATH.read_text()) or [])
    valid_ids = {card.id for card in registry.all()} | {
        card.id for card in workflows.all()
    }

    correct = 0
    scored = 0
    unscored = 0
    unscored_invalid = 0
    by_tier: Counter[int] = Counter()
    matrix: Counter[tuple[str, str]] = Counter()
    split_total: Counter[str] = Counter()
    split_correct: Counter[str] = Counter()
    mismatches: list[str] = []

    for case in cases:
        split = case.get("split", "train")
        decision, _ = await router.route(_messages(case), explicit=None, sticky=case.get("sticky"))
        expected = _expected(case)
        expected_label = "|".join(expected)
        actual = (
            decision.workflow_id
            if decision.workflow_id and not decision.workflow_id.startswith("agent:")
            else decision.agent_id or "<none>"
        )

        if case.get("unscored"):
            unscored += 1
            if actual not in valid_ids:
                unscored_invalid += 1
                mismatches.append(
                    f"  [{split}/unscored] {case['id']!r}: returned unregistered {actual}"
                )
            continue

        ok = actual in expected
        scored += 1
        correct += int(ok)
        by_tier[decision.tier] += 1
        split_total[split] += 1
        split_correct[split] += int(ok)
        matrix[(expected_label, actual)] += 1
        if not ok:
            prompt = case.get("prompt") or case.get("messages")
            mismatches.append(
                f"  [{split}/{decision.tier}/{decision.reason}] {prompt!r}: "
                f"expected {expected_label}, got {actual} ({decision.confidence:.2f})"
            )

    total = scored
    print(f"\naccuracy: {_accuracy(correct, total)} (scored)")
    if unscored:
        print(f"unscored (ambiguous): {unscored}, unregistered: {unscored_invalid}")
    print(
        "by split: "
        + ", ".join(
            f"{split}={_accuracy(split_correct[split], split_total[split])}"
            for split in sorted(split_total)
        )
    )
    print("by tier: " + ", ".join(f"tier{tier}={n}" for tier, n in sorted(by_tier.items())))
    print("confusion (expected -> actual):")
    for (expected, actual), count in sorted(matrix.items()):
        print(f"  {expected} -> {actual}: {count}")
    if mismatches:
        print("\nmismatches:")
        print("\n".join(mismatches))

    if client is not None:
        await client.close()
    return 0 if correct == total and unscored_invalid == 0 else 1


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--no-embeddings", action="store_true", help="evaluate Tier 0 only")
    parser.add_argument("--threshold", type=float, default=None, help="override SIM_THRESHOLD")
    args = parser.parse_args()
    return asyncio.run(evaluate(not args.no_embeddings, args.threshold))


if __name__ == "__main__":
    raise SystemExit(main())
